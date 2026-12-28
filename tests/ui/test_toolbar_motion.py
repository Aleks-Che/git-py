"""Interaction and painting of the centred Git commands, without running Git."""
from __future__ import annotations

import pytest
from PySide6.QtCore import QAbstractAnimation, QPoint, Qt
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMainWindow, QStyle, QToolBar
from src.ui.widgets.button_motion import ButtonMotion
from src.ui.widgets.git_toolbar import GitToolbarPanel
from src.ui.widgets.search_bar import SearchBar
from src.utils.theme import DARK_THEME, LIGHT_THEME, apply_theme, current_theme


def _move_to(qtbot, widget, point=None):
    # Send window-local positions even when a high-DPI offscreen display is
    # smaller than the toolbar. Moving the system cursor would clip them.
    window = widget.window()
    position = widget.rect().center() if point is None else point
    qtbot.mouseMove(window.windowHandle(), widget.mapTo(window, position))


@pytest.fixture
def panel(qtbot, qapp):
    old = current_theme()
    apply_theme(qapp, LIGHT_THEME)
    window = QMainWindow()
    qtbot.addWidget(window)
    dock = QToolBar(window)
    dock.setObjectName("git-toolbar")
    dock.setMovable(False)
    keys = ("undo", "redo", "fetch", "pull", "push", "stash_push", "stash_pop")
    actions = {key: QAction(key, window) for key in keys}
    bar = GitToolbarPanel(actions, SearchBar(), dock)
    dock.addWidget(bar)
    window.addToolBar(dock)
    window.resize(1280, 100)
    window.show()
    qtbot.waitExposed(window)
    _move_to(qtbot, window, QPoint(4, 80))
    try:
        yield bar
    finally:
        window.close()
        apply_theme(qapp, old)


def test_hover_reverses_in_place_and_repaints_in_both_themes(qtbot, panel, qapp):
    button = panel.buttons["push"]
    motion = button.findChild(ButtonMotion)
    hover = motion._hover
    bounds = [b.geometry() for b in panel.buttons.values()]
    home = QPoint(5, 5)
    idle = button.grab().toImage()
    _move_to(qtbot, button)
    if button.style().styleHint(QStyle.StyleHint.SH_Widget_Animation_Duration, None, button):
        hover.setCurrentTime(hover.duration() // 2)
        middle = button.grab().toImage()
        assert middle != idle
        _move_to(qtbot, panel, home)
        assert hover.direction() == QAbstractAnimation.Direction.Backward
        assert 0 < hover.currentValue() < 1
        _move_to(qtbot, button)
    qtbot.waitUntil(lambda: hover.currentValue() == 1)
    light = button.grab().toImage()
    assert light != idle
    assert light.pixelColor(10, 10).name() == LIGHT_THEME.bg_added.lower()
    apply_theme(qapp, DARK_THEME)
    dark = button.grab().toImage()
    assert dark.pixelColor(10, 10).name() == DARK_THEME.bg_added.lower()
    _move_to(qtbot, panel, home)
    qtbot.waitUntil(lambda: hover.currentValue() == 0)
    assert [b.geometry() for b in panel.buttons.values()] == bounds


def test_press_can_be_cancelled_outside_without_sticking(qtbot, panel):
    button = panel.buttons["pull"]
    motion = button.findChild(ButtonMotion)
    calls = []
    button.defaultAction().triggered.connect(lambda: calls.append(True))
    _move_to(qtbot, button)
    qtbot.waitUntil(lambda: motion._hover.currentValue() == 1)
    before = button.grab().toImage()
    bounds = button.geometry()
    qtbot.mousePress(button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: motion._press.currentValue() == 1)
    assert button.grab().toImage() != before
    assert button.geometry() == bounds
    qtbot.mouseRelease(button, Qt.MouseButton.LeftButton, pos=QPoint(-4, -4))
    qtbot.waitUntil(lambda: motion._press.currentValue() == 0)
    assert not calls and not button.isDown()


def test_quick_click_and_space_trigger_once_with_no_action_delay(qtbot, panel):
    button = panel.buttons["stash_push"]
    motion = button.findChild(ButtonMotion)
    calls, frames = [], []
    button.defaultAction().triggered.connect(lambda: calls.append(True))
    motion._press.valueChanged.connect(frames.append)
    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
    assert len(calls) == 1
    qtbot.waitUntil(lambda: 1 in frames and frames[-1] == 0)
    qtbot.keyPress(button, Qt.Key.Key_Space)
    qtbot.waitUntil(lambda: motion._press.currentValue() == 1)
    qtbot.keyRelease(button, Qt.Key.Key_Space)
    assert len(calls) == 2
    qtbot.waitUntil(lambda: motion._press.currentValue() == 0)
    assert len(calls) == 2


def test_disabling_or_hiding_clears_feedback(qtbot, panel):
    for button in panel.buttons.values():
        motion = button.findChild(ButtonMotion)
        _move_to(qtbot, button)
        qtbot.waitUntil(lambda m=motion: m._hover.currentValue() > 0)
        button.defaultAction().setEnabled(False)
        assert motion._hover.currentValue() == 0
        assert motion._hover.state() == QAbstractAnimation.State.Stopped
    button.defaultAction().setEnabled(True)
    qtbot.waitUntil(lambda: motion._hover.currentValue() == 1)
    panel.hide()
    assert motion._hover.currentValue() == 0


def test_zero_duration_style_keeps_feedback_instant(qtbot, panel, monkeypatch):
    button = panel.buttons["undo"]
    motion = button.findChild(ButtonMotion)
    style = button.style()
    original = style.styleHint

    def hint(which, *args):
        if which == QStyle.StyleHint.SH_Widget_Animation_Duration:
            return 0
        return original(which, *args)

    monkeypatch.setattr(style, "styleHint", hint)
    _move_to(qtbot, button)
    assert motion._hover.currentValue() == 1
    qtbot.mousePress(button, Qt.MouseButton.LeftButton)
    assert motion._press.currentValue() == 1
    qtbot.mouseRelease(button, Qt.MouseButton.LeftButton)
    _move_to(qtbot, panel, QPoint(5, 5))
    assert motion._press.currentValue() == motion._hover.currentValue() == 0
