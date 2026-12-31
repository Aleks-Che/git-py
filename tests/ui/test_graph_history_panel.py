"""Visible history controls, responsive geometry and table interaction."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from PySide6.QtCore import QAbstractAnimation, QPoint, Qt, QTimer
from PySide6.QtWidgets import QToolButton, QWidget
from src.core.line_stats import PanelLineStats
from src.ui.widgets.button_motion import ButtonMotion
from src.ui.widgets.graph_footer import history_date
from src.ui.widgets.graph_panel import GraphTableWidget
from src.ui.widgets.remote_repository_panel import _RemoteGraphWidget
from src.utils.theme import DARK_THEME
from src.viewmodels.commit_panel_viewmodel import CommitPanelViewModel
from src.viewmodels.graph_viewmodel import GraphViewModel

_LEFT = Qt.MouseButton.LeftButton


def _rows(n=24):
    rows = []
    for i in range(n):
        parents = [f"c{i + 1}"] if i + 1 < n else []
        if i == 0:
            parents.append("c2")
        if i == 1:
            parents = ["c3"]
        data = {
            "sha": f"c{i}", "subject": f"Commit {i}",
            "parents": parents, "author_name": "Ada Lovelace", "author_time": 1_700_000_000,
        }
        rows.append({
            **data, "commit": data, "cells": [{"t": 2, "c": 1}], "lane": 0,
            "color_index": 1, "refs": [], "branch_refs": [],
        })
    rows[0].update(
        refs=["HEAD"], head_sha="c0",
        branch_refs=[{"name": "main", "is_head": True}, {"name": "origin/main", "is_remote": True}],
    )
    rows[1]["branch_refs"] = [{"name": "feature"}, {"name": "review"}, {"name": "topic"}]
    rows[2]["refs"] = ["v1.0"]
    return rows


def _show(qtbot, rows, *, width=820, height=510, panel=None):
    vm = GraphViewModel()
    table = GraphTableWidget(vm, commit_panel=panel)
    qtbot.addWidget(table)
    table.resize(width, height)
    table.show()
    vm.graph_updated.emit(rows)
    table.grab()
    return table


def _chip(table, key):
    return table._branch_chip_rects[key]["rect"].translated(-table._h_scrolls[0], 0)


@pytest.mark.parametrize("widget", [GraphTableWidget, _RemoteGraphWidget])
def test_click_updates_summary_and_shift_range(qtbot, widget):
    vm = GraphViewModel()
    table = widget(vm)
    qtbot.addWidget(table)
    table.resize(780, 500)
    table.show()
    vm.graph_updated.emit(_rows())
    footer = table._footer
    assert footer._summary == "Commit 0"
    qtbot.mouseClick(table, _LEFT, pos=QPoint(320, int(table._row_y(1)) + 15))
    assert footer._summary == "Commit 1" and footer._parents == ["c3"]
    qtbot.mouseClick(
        table, _LEFT, Qt.KeyboardModifier.ShiftModifier,
        pos=QPoint(320, int(table._row_y(3)) + 15),
    )
    assert table.selected_shas() == ["c1", "c2", "c3"]
    assert footer._summary == "Commit 3" and footer._parents == ["c4"]


def test_merge_parents_head_and_keyboard_navigate_without_toggling(qtbot):
    table = _show(qtbot, _rows())
    selected = []
    table.commit_selected.connect(selected.append)
    footer = table._footer
    assert footer.head.isEnabled()
    assert all(b.isVisible() for b in footer.parent_buttons)
    assert all(b.findChild(ButtonMotion) for b in table.findChildren(QToolButton))
    qtbot.mouseClick(footer.parent_buttons[1], _LEFT)
    assert table.selected_sha() == "c2" and selected == ["c2"]
    qtbot.mouseClick(footer.head, _LEFT)
    qtbot.mouseClick(footer.head, _LEFT)
    assert table.selected_sha() == "c0" and selected == ["c2", "c0"]
    qtbot.keyClick(table, Qt.Key.Key_Down)
    assert table.selected_sha() == "c1"
    qtbot.keyClick(table, Qt.Key.Key_Up)
    assert table.selected_sha() == "c0"
    assert footer._metadata.startswith("Ada Lovelace")
    assert footer._metadata.endswith("main") and "origin/main" not in footer._metadata


def test_working_changes_and_pager_count_only_actual_commits(qtbot):
    rows = _rows(50)
    work = {
        "is_uncommitted": True, "sha": "WIP", "commit": None, "parents": ["c0"],
        "uncommitted_count": 3, "truncated_count": 20, "head_sha": "c0",
    }
    stash = {
        "sha": "stash0", "kind": "stash", "subject": "Stash @{0}: save draft",
        "parents": ["c0"],
    }
    panel = CommitPanelViewModel()
    table = _show(qtbot, [work, stash, *rows], panel=panel)
    footer = table._footer
    first = table._visible_rows()
    assert footer._range == f"1–{len(first) - 2} of 70 commits"
    assert table._truncation_label.toolTip() == "Showing 50 of 70 commits"
    assert footer._summary == "3 changed files"
    assert ("WIP", "WIP") in table._ref_rects and ("stash0", "stash@{0}") in table._ref_rects
    panel._set_line_stats(PanelLineStats(staged=(6, 2), unstaged=(4, 1)))
    assert footer._metadata.endswith("+10 −3")
    panel._set_line_stats(None)
    assert "+10" not in footer._metadata
    table.set_selected_sha("stash0")
    assert footer._summary == "save draft" and footer._parent_label == "Base"
    qtbot.mouseClick(footer.parent_buttons[0], _LEFT)
    assert table.selected_sha() == "c0"
    assert not footer.newer.isEnabled()
    qtbot.mouseClick(footer.older, _LEFT)
    assert table.scrollbar().value() > 0 and footer.newer.isEnabled()
    assert table.selected_sha() == table._rows[table._visible_rows().start]["sha"]
    assert table._hit_test_commit(15, 5) is None
    assert table._hit_test_commit(15, footer.y() + 2) is None
    qtbot.mouseClick(footer.newer, _LEFT)
    assert not table.scrollbar().value()
    assert footer._range.startswith("1–")


def test_short_panel_keeps_load_more_with_one_row(qtbot):
    rows = _rows(4)[:1]
    rows[0]["truncated_count"] = 20
    table = _show(qtbot, rows, width=350, height=198)
    footer = table._footer
    assert table.scrollbar().maximum() == 0
    assert footer.load_more.isVisible()
    assert footer.rect().contains(footer.load_more.geometry())
    assert not footer.parent_buttons[0].isVisible()
    assert table._body_bottom >= table._cfg.header_height + table._cfg.row_height
    table.resize(350, 520)
    assert footer.parent_buttons[0].isVisible()


def test_large_font_in_compact_panel_preserves_space_for_branch_and_message(qtbot):
    table = _show(qtbot, _rows(), width=330, height=520)
    assert table._metadata_columns()[1] < table._metadata_columns()[2]
    table._apply_theme(replace(DARK_THEME, graph_font_size=24))
    table.grab()
    _, day, end = table._metadata_columns()
    assert day == end
    assert _chip(table, ("c0", "main")).width() == table._label_width("main", suffixes=1)
    assert table._footer._metadata.startswith("Ada Lovelace")
    table.resize(960, 520)
    assert table._metadata_columns()[1] < table._metadata_columns()[2]


@pytest.mark.parametrize("width", [300, 410, 520, 820])
def test_responsive_columns_keep_hit_boxes_and_saved_sizes(qtbot, width):
    table = _show(qtbot, _rows())
    table.set_divider_positions([166, 266])
    table.resize(width, 510)
    table.grab()
    meta, day, end = table._metadata_columns()
    box = _chip(table, ("c0", "main"))
    assert table._branch_chip_at(box.center().x(), box.center().y())["full_name"] == "main"
    graph = table._col_ranges()[1]
    if width < 470:
        assert graph[0] == 0 and box.left() > graph[1]
        assert box.top() >= table._row_y(0) + table._cfg.row_height / 2 - 1
        assert meta == day
    else:
        assert box.right() < graph[0] < graph[1]
    if width == 820:
        assert meta < day < end
    for button in table._footer.parent_buttons:
        assert button.isVisible() and table._footer.rect().contains(button.geometry())
    assert not table._footer.parent_buttons[0].geometry().intersects(
        table._footer.parent_buttons[1].geometry(),
    )
    table.resize(900, 520)
    table.grab()
    assert table._dividers == table.divider_positions() == [166, 266]


def test_ref_trace_crosses_merges_without_changing_selection(qtbot):
    rows = _rows()
    table = _show(qtbot, rows)
    table.set_selected_sha("c3")
    chip = _chip(table, ("c1", "feature"))
    assert table._branch_chip_rects[("c1", "feature")]["hidden_count"] == 2
    assert table._branch_chip_rects[("c1", "topic")]["rect"].isEmpty()
    assert table._branch_chip_rects[("c0", "main")]["hidden_count"] == 0
    with qtbot.assertNotEmitted(table.commit_selected):
        qtbot.mouseClick(table, _LEFT, pos=chip.center())
        assert "c1" in table._trace_shas and "c3" in table._trace_shas
        assert "c0" not in table._trace_shas and "c2" not in table._trace_shas
        assert table._footer.clear.isVisible()
        qtbot.mouseClick(table._footer.clear, _LEFT)
        assert not table._footer.clear.isVisible()
        qtbot.mouseClick(table, _LEFT, pos=_chip(table, ("c0", "main")).center())
        assert len(table._trace_shas) == len(rows)
        qtbot.keyClick(table, Qt.Key.Key_Escape)
        assert not table._trace_branch
        qtbot.mouseClick(table, _LEFT, pos=table._ref_rects[("c2", "v1.0")].center())
        assert table._trace_ref == ("c2", "v1.0")
        assert "c2" in table._trace_shas and "c1" not in table._trace_shas
        rows[2]["refs"].clear()
        table._view_model.graph_updated.emit(rows)
        assert not table._footer.clear.isVisible()
    assert table.selected_sha() == "c3"


def test_traced_lane_crosses_dimmed_rows_with_both_endpoints_offscreen(qtbot):
    rows = _rows(40)
    rows[0]["parents"][:] = ["c30"]
    for row in rows[1:30]:
        row.update(lane=1, color_index=2, cells=[{"t": 1, "c": 1}, {}, {"t": 2, "c": 2}])
    table = _show(qtbot, rows)
    qtbot.mouseClick(table, _LEFT, pos=_chip(table, ("c0", "main")).center())
    qtbot.waitUntil(lambda: table._trace_motion.currentValue() == 1)
    table.scrollbar().setValue(10 * table._cfg.row_height)
    assert 0 not in table._visible_rows() and 30 not in table._visible_rows()
    x = int(table._column_left_x())
    y = int(table._row_y(12)) + table._cfg.row_height // 2
    image = table.grab().toImage()
    scale = image.devicePixelRatio()

    def color(at):
        return image.pixelColor(round(at * scale), round(y * scale)).name()

    palette = table._theme.branch_colors
    assert color(x) == palette[1].lower()
    assert color(x + table._cfg.lane_width + 2) != palette[2].lower()
    qtbot.keyClick(table, Qt.Key.Key_Escape)
    qtbot.waitUntil(lambda: not table._trace_spans)


def test_counter_opens_only_visible_refs_without_checkout(qtbot):
    rows = _rows()
    rows[1]["branch_refs"] = [
        {"name": "feature"},
        {"name": "origin/review", "is_remote": True},
        {"name": "upstream/review", "is_remote": True},
    ]
    table = _show(qtbot, rows)
    badge = table._branch_chip_rects[("c1", "feature")]["count_rect"]
    with qtbot.assertNotEmitted(table.checkout_branch_requested):
        qtbot.mouseClick(table, _LEFT, pos=badge.center())
        assert table._branch_popup is not None
        assert table._branch_popup_row_sha == "c1"
        assert not table._trace_branch
        popup = table._branch_popup
        items = {r.accessibleName(): r for r in popup.findChildren(popup._Row)}
        assert set(items) == {"feature", "origin/review", "upstream/review"}
        remote = items["upstream/review"]
        qtbot.mouseMove(remote, pos=remote.rect().center())
        qtbot.waitUntil(lambda: popup._hover_motion.currentValue() == 1)
        assert popup._hovered_row is remote
        assert len(popup.findChildren(QAbstractAnimation)) == 1
        table._hide_branch_popup()
    assert table.selected_sha() is None


def test_hover_leaves_row_when_pointer_enters_footer_or_scrollbar(qtbot):
    table = _show(qtbot, _rows())
    for control in (table._footer.head, table.scrollbar()):
        qtbot.mouseMove(table, pos=_chip(table, ("c1", "feature")).center())
        assert table._hovered_sha == "c1"
        qtbot.mouseMove(control, pos=control.rect().center())
        assert table._hovered_sha is None
        assert not table._popup_show_timer.isActive()


def test_motion_settles_and_does_not_scale_with_history(qtbot):
    table = _show(qtbot, _rows())
    children = len(table.findChildren(QWidget))
    animations = len(table.findChildren(QAbstractAnimation))
    table._view_model.graph_updated.emit(_rows(5000))
    table.grab()
    assert len(table.findChildren(QWidget)) == children
    assert len(table.findChildren(QAbstractAnimation)) == animations
    assert table._hover_motion.duration() == table._chip_motion.duration() == 150
    assert table._press_motion.duration() == 75
    qtbot.mouseMove(table, pos=_chip(table, ("c0", "main")).center())
    qtbot.waitUntil(lambda: table._hover_motion.currentValue() == 1)
    assert table._hovered_sha == "c0"
    pt = QPoint(340, int(table._row_y(1)) + 15)
    qtbot.mouseClick(table, _LEFT, pos=pt)
    stopped = QAbstractAnimation.State.Stopped
    qtbot.waitUntil(lambda: table._press_motion.state() == stopped)
    assert table._press_motion.currentValue() == 0
    assert not any(timer.isActive() for timer in table.findChildren(QTimer))
    table.scrollbar().setValue(table.scrollbar().maximum())
    table.grab()
    assert table._visible_rows().start > 4900
    assert not table._branch_chip_rects and not table._ref_rects
    table._set_hover("c4999", None)
    table.hide()
    assert all(a.state() == stopped for a in table.findChildren(QAbstractAnimation))


def test_history_dates_use_local_author_time():
    now = datetime(2026, 1, 1, 16, 5)
    previous = now - timedelta(days=1)
    assert history_date(now.timestamp(), now.date()) == "16:05"
    assert history_date(previous.timestamp(), now.date()) == "Yesterday"
    assert history_date(previous.timestamp(), now.date(), detailed=True) == "Yesterday 16:05"
    assert history_date(0, now.date()) == history_date(10**50, now.date()) == ""
