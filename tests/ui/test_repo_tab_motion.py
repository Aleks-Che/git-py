"""Exercise the painted tab transitions without starting repository sessions."""
from __future__ import annotations

import pytest
from PySide6.QtCore import QAbstractAnimation, QPoint, Qt
from PySide6.QtWidgets import QStyle, QTabBar
from src.ui.widgets.repo_bar_widget import RepoBarWidget
from src.utils.theme import DARK_THEME, LIGHT_THEME, apply_theme, current_theme
from src.viewmodels.repo_tabs_viewmodel import RepoTabViewModel


def _move(qtbot, widget, point=None):
    window = widget.window()
    pos = widget.rect().center() if point is None else point
    qtbot.mouseMove(window.windowHandle(), widget.mapTo(window, pos))


def _button(tabs, index):
    return tabs.tabButton(index, QTabBar.ButtonPosition.RightSide)


@pytest.fixture(params=["inline", "stacked"])
def bar(qapp, qtbot, tmp_path, request):
    previous, sheet, palette = current_theme(), qapp.styleSheet(), qapp.palette()
    apply_theme(qapp, LIGHT_THEME)
    vm = RepoTabViewModel()
    for name in ("orchard", "git-py", "docs"):
        vm.add_tab(str(tmp_path / name), activate=False)
    widget = RepoBarWidget(vm)
    widget.set_tab_layout(request.param)
    qtbot.addWidget(widget)
    widget.resize(820, widget.height())
    widget.show()
    qtbot.waitExposed(widget)
    _move(qtbot, widget._add_btn)
    try:
        yield widget
    finally:
        widget.close()
        apply_theme(qapp, previous)
        qapp.setPalette(palette)
        qapp.setStyleSheet(sheet)


@pytest.mark.parametrize("theme", [LIGHT_THEME, DARK_THEME], ids=["light", "dark"])
def test_hover_tints_the_body_reverses_and_survives_entering_close(qapp, qtbot, bar, theme):
    apply_theme(qapp, theme)
    tabs = bar._tab_bar
    button = _button(tabs, 1)
    fade = button.motion.hover
    qtbot.waitUntil(lambda: fade.currentValue() == 0)
    bounds = tabs.tabRect(1)

    def background():
        # Sample the body away from text, glyphs, borders and the close button.
        point = QPoint(bounds.left() + 5, bounds.center().y())
        image = tabs.grab().toImage()
        return image.pixelColor(point * image.devicePixelRatio())

    idle = background()
    _move(qtbot, tabs, bounds.center())
    if tabs.style().styleHint(QStyle.StyleHint.SH_Widget_Animation_Duration, None, tabs):
        fade.setCurrentTime(fade.duration() // 2)
        middle = background()
        assert middle != idle
        _move(qtbot, tabs, tabs.tabRect(2).center())
        assert fade.direction() == QAbstractAnimation.Direction.Backward
        assert 0 < fade.currentValue() < 1
        _move(qtbot, tabs, bounds.center())
        assert fade.direction() == QAbstractAnimation.Direction.Forward
        assert background() == middle
    qtbot.waitUntil(lambda: fade.currentValue() == 1)
    hovered = background()
    assert hovered != idle
    _move(qtbot, button)
    assert fade.currentValue() == 1
    _move(qtbot, bar._add_btn)
    qtbot.waitUntil(lambda: fade.currentValue() == 0)
    assert background() == idle
    assert tabs.tabRect(1) == bounds and bar._vm.active_index == 0


def test_switch_by_click_and_keyboard_has_no_action_delay_or_layout_shift(qtbot, bar):
    tabs = bar._tab_bar
    selected = []
    bar._vm.active_tab_changed.connect(selected.append)
    bounds = [tabs.tabRect(i) for i in range(3)]
    source, target = (_button(tabs, i).motion.selection for i in (0, 1))
    assert source.currentValue() == 1 and target.currentValue() == 0
    qtbot.mouseClick(tabs, Qt.MouseButton.LeftButton, pos=bounds[1].center())
    assert selected == [1] and tabs.currentIndex() == 1
    if tabs.style().styleHint(QStyle.StyleHint.SH_Widget_Animation_Duration, None, tabs):
        start = tabs.grab().toImage()
        for fade in (source, target):
            fade.setCurrentTime(fade.duration() // 2)
        assert source.currentValue() == target.currentValue() == 0.5
        assert tabs.grab().toImage() != start
    qtbot.keyClick(tabs, Qt.Key.Key_Left)
    assert selected == [1, 0]
    qtbot.waitUntil(lambda: source.currentValue() == 1 and target.currentValue() == 0)
    assert bounds == [tabs.tabRect(i) for i in range(3)]


def test_motion_follows_the_tab_and_resets_on_hide(qtbot, bar):
    tabs = bar._tab_bar
    motion = _button(tabs, 1).motion
    _move(qtbot, tabs, tabs.tabRect(1).center())
    qtbot.waitUntil(lambda: motion.hover.currentValue() > 0)
    bar._vm.set_active_tab(1)
    tabs.moveTab(1, 2)
    assert _button(tabs, 2).motion is motion
    bar.hide()
    assert motion.hover.currentValue() == 0 and motion.selection.currentValue() == 1
    assert motion.selection.state() == QAbstractAnimation.State.Stopped


def test_reduced_motion_applies_both_states_immediately(qtbot, bar, monkeypatch):
    tabs = bar._tab_bar
    style = tabs.style()
    original = style.styleHint

    def hint(which, *args):
        if which == QStyle.StyleHint.SH_Widget_Animation_Duration:
            return 0
        return original(which, *args)

    monkeypatch.setattr(style, "styleHint", hint)
    motion = _button(tabs, 1).motion
    _move(qtbot, tabs, tabs.tabRect(1).center())
    assert motion.hover.currentValue() == 1
    bar._vm.set_active_tab(1)
    assert motion.selection.currentValue() == 1
    assert _button(tabs, 0).motion.selection.currentValue() == 0
    tabs.setDisabled(True)
    assert motion.hover.currentValue() == 0
