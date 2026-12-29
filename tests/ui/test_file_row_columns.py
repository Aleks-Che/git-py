"""Rendering and pointer behavior of the WIP file list, without Git I/O."""

from dataclasses import replace
from unittest.mock import patch

import pytest
from PySide6.QtCore import QAbstractAnimation, QPoint, Qt, QVariantAnimation
from PySide6.QtWidgets import QToolTip
from src.core.models import FileChange, FileStatus
from src.ui.widgets import file_list_model
from src.ui.widgets.commit_panel import FileListView
from src.ui.widgets.file_list_model import FileLineStatsRole, FileListDelegate
from src.utils.theme import DARK_THEME, LIGHT_THEME, apply_theme, current_theme


def _view(qtbot, staged=False, *, width=398, rows=2):
    view = FileListView(staged=staged)
    qtbot.addWidget(view)
    view.resize(width, 2 * FileListDelegate.ROW_HEIGHT)
    view.populate([
        FileChange(f"src/widgets/subfolder/filename_{n}.py", FileStatus.MODIFIED)
        for n in range(rows)
    ])
    view.show()
    qtbot.waitExposed(view)
    return view


def _button(view, row=0):
    rect = view.visualRect(view.model().index(row))
    return view._delegate.button_rect(rect)


def _columns(view, counts):
    """Measure the first and last painted pixels of each signed count."""
    path = view.model().change_at(0).path
    view.set_line_stats({path: counts}, (4, 3))
    image = view.viewport().grab().toImage()
    scale = image.devicePixelRatio()

    def bounds(**mask):
        # Subpixel antialiasing can put red fringes on green digits and vice
        # versa. Hide one column at a time without changing the text or layout.
        theme = replace(current_theme(), **mask)
        with patch.object(file_list_model, "current_theme", return_value=theme):
            hidden = view.viewport().grab().toImage()
        xs = [
            x for x in range(round(_button(view).left() * scale))
            if any(image.pixel(x, y) != hidden.pixel(x, y)
                   for y in range(round(FileListDelegate.ROW_HEIGHT * scale)))
        ]
        assert xs
        return xs[0], xs[-1]

    added = bounds(path_added="transparent")
    removed = bounds(path_removed="transparent")
    assert added[1] < removed[0]
    return added, removed


@pytest.mark.parametrize("theme", [DARK_THEME, LIGHT_THEME])
@pytest.mark.parametrize("width", [230, 398])
def test_counts_keep_both_signs_and_units_aligned_across_lists(qtbot, qapp, theme, width):
    old = current_theme()
    try:
        apply_theme(qapp, theme)
        working = _view(qtbot, width=width, rows=50)
        staged = _view(qtbot, staged=True, width=width, rows=1)
        assert working.verticalScrollBar().isVisible()
        assert not staged.verticalScrollBar().isVisible()
        assert _button(working).x() == _button(staged).x()
        # Identical final digits make the right edge independent of glyph shape.
        short = _columns(staged, (2, 5))
        assert _columns(working, (1342, 125)) == short
        assert _columns(working, (42, 5)) == short
    finally:
        apply_theme(qapp, old)


def test_stats_update_keeps_selection_and_scroll_and_never_treats_binary_as_zero(qtbot):
    view = _view(qtbot, rows=1000)
    model = view.model()
    view.setCurrentIndex(model.index(90))
    old = view.verticalScrollBar().value()
    assert old > 0
    path = model.change_at(90).path
    view.set_line_stats({path: (0, 0), model.change_at(2).path: None}, (2, 2))
    assert model.index(90).data(FileLineStatsRole) == (0, 0)
    assert model.index(2).data(FileLineStatsRole) is None
    assert model.index(0).data(FileLineStatsRole) is None
    assert view.selected_paths() == [path]
    assert view.verticalScrollBar().value() == old
    assert len(view._delegate.findChildren(QVariantAnimation)) == 2


@pytest.mark.parametrize("staged", [False, True])
def test_only_matching_left_press_and_release_can_stage(qtbot, staged):
    view = _view(qtbot, staged)
    action = _button(view).center()
    events, clicks = [], []
    view.stage_file_requested.connect(events.append)
    view.clicked.connect(clicks.append)
    qtbot.mouseClick(view.viewport(), Qt.MouseButton.RightButton, pos=action)
    qtbot.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=action)
    qtbot.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=_button(view, 1).center())
    assert not events
    qtbot.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=action)
    assert events == [view.model().change_at(0).path]
    assert not clicks
    qtbot.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=action)
    view.populate([FileChange("other.py", FileStatus.NEW)])
    qtbot.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=action)
    view.set_staging_enabled(False)
    qtbot.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=action)
    assert len(events) == 1


def test_hover_and_press_animate_without_moving_hit_area_and_stop_when_idle(qtbot):
    view = _view(qtbot)
    button = _button(view)
    hover = view._delegate._hover
    press = view._delegate._press
    qtbot.mouseMove(view.windowHandle(), view.viewport().mapTo(view, button.center()))
    qtbot.waitUntil(lambda: hover.currentValue() == 1)
    qtbot.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=button.center())
    qtbot.waitUntil(lambda: press.currentValue() == 1)
    assert _button(view) == button
    qtbot.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(5, 5))
    qtbot.waitUntil(lambda: hover.currentValue() == press.currentValue() == 0)
    assert hover.state() == press.state() == QAbstractAnimation.State.Stopped


def test_tooltip_exposes_full_path_and_changes_over_action(qtbot, monkeypatch):
    view = _view(qtbot, width=210)
    index = view.model().index(0)
    path = index.data()
    view.set_line_stats({path: (23, 5)}, (2, 2))
    tips = []
    monkeypatch.setattr(QToolTip, "showText", lambda pos, text, widget: tips.append(text))
    view._tooltip_timer.setInterval(10)
    view._schedule_tooltip(index, QPoint(32, 12))
    qtbot.waitUntil(lambda: len(tips) == 1)
    assert path in tips[0] and "23 added, 5 removed" in tips[0]
    view._schedule_tooltip(index, _button(view).center())
    qtbot.waitUntil(lambda: len(tips) == 2)
    assert f"Stage {path}" in tips[1]
