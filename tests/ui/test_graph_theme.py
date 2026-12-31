"""Live theme changes for the table graph, branch stack and legacy graphics scene."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QGraphicsPathItem, QGraphicsSimpleTextItem, QLabel
from src.core.graph_v2 import BRANCH_PALETTE, UNCOMMITTED_COLOR_INDEX, _pick_branch_color
from src.ui.widgets.graph_panel import BranchStackPopup, GraphTableWidget
from src.ui.widgets.graph_widget import GraphWidget
from src.utils.theme import DARK_THEME, LIGHT_THEME, apply_theme, current_theme
from src.viewmodels.graph_viewmodel import GraphViewModel


@pytest.fixture(autouse=True)
def restore_theme(qapp):
    original, palette, sheet = current_theme(), qapp.palette(), qapp.styleSheet()
    apply_theme(qapp, DARK_THEME)
    yield
    apply_theme(qapp, original)
    if qapp.styleSheet() != sheet:
        qapp.setStyleSheet(sheet)
    qapp.setPalette(palette)


_MAIN = _pick_branch_color("main")
_CUSTOM = replace(
    LIGHT_THEME, graph_font_size=24,
    branch_colors=tuple("#FFFF00" if i == _MAIN else "#230044" for i in range(len(BRANCH_PALETTE))),
)


def _rows(n=30):
    rows = []
    for i in range(n):
        commit = {"sha": str(i), "subject": f"Subject {i}", "short_sha": f"short-{i}"}
        row = dict(
            commit, commit=commit, lane=0, row=i, color=BRANCH_PALETTE[_MAIN],
            parents=[str(i + 1)] if i + 1 < n else [], color_index=_MAIN,
            refs=[], branch_refs=[], cells=[{"t": 2, "c": _MAIN}],
        )
        rows.append(row)
    rows[0]["branch_refs"] = [
        {"name": "main", "is_head": True, "worktree_path": "/checkout"},
        {"name": "dev"},
    ]
    rows[0]["refs"] = ["v1"]
    return rows


def _graph(qtbot, cls, rows, **kwargs):
    vm = GraphViewModel()
    widget = cls(vm, **kwargs)
    qtbot.addWidget(widget)
    widget.resize(1020, 340)
    widget.show()
    vm.graph_updated.emit(rows)
    widget.grab()
    return widget


def _pixel(image, x, y):
    scale = image.devicePixelRatio()
    return image.pixelColor(round(x * scale), round(y * scale))


def test_uncommitted_circle_has_a_plus_and_shows_row_highlight(qtbot, qapp):
    rows = _rows(3)
    rows[0].update(
        sha="WIP", commit=None, is_uncommitted=True, color_index=UNCOMMITTED_COLOR_INDEX,
        refs=[], branch_refs=[], cells=[{"t": 2, "c": UNCOMMITTED_COLOR_INDEX}],
    )
    table = _graph(qtbot, GraphTableWidget, rows)
    table.set_divider_positions([280, 500])
    for theme in (LIGHT_THEME, DARK_THEME):
        apply_theme(qapp, theme)
        cfg = table._cfg
        x = int(table._column_left_x())
        y = int(table._row_y(0) + cfg.row_height / 2)
        table.set_selected_sha(None)
        table._set_hover("WIP", None)
        qtbot.waitUntil(lambda: table._hover_motion.currentValue() == 1)
        for selected in (False, True):
            if selected:
                qtbot.mouseClick(table, Qt.MouseButton.LeftButton, pos=QPoint(x, y))
                assert table.selected_sha() == "WIP"
                qtbot.waitUntil(lambda: table._press_motion.currentValue() == 0)
            image = table.grab().toImage()
            bg = QColor(theme.graph_selected if selected else theme.graph_hover)
            assert _pixel(image, 460, y) == bg
            assert _pixel(image, x - 3, y - 3) == bg
            assert _pixel(image, x, y) != bg
            assert _pixel(image, x, y + 2) != bg
            assert _pixel(image, x + 2, y) != bg
            rim = QColor(theme.graph_wip)
            # At fractional scales the outermost pixel may be antialiased.
            assert any(
                _pixel(image, x + dx, y + dy) == rim
                for dx in (cfg.wip_node_radius - 1, cfg.wip_node_radius)
                for dy in range(-4, 5)
            )
            mid = y + cfg.row_height // 2
            assert _pixel(image, x, mid) == QColor(theme.graph_wip)
            assert _pixel(image, x, mid - 4) != QColor(theme.graph_wip)


@pytest.mark.parametrize("index", [0, 2, 4])
def test_stash_has_archive_marker_and_keeps_its_lane_color(qtbot, qapp, index):
    rows = _rows(4)
    rows[1]["commit"]["kind"] = "stash"
    rows[1].update(
        kind="stash", lane=1, color_index=index, color=BRANCH_PALETTE[index],
        cells=[{"t": 1, "c": _MAIN}, {"t": 0}, {"t": 2, "c": index}],
    )
    rows[2]["cells"].extend([{"t": 0}, {"t": 1, "c": index}])
    table = _graph(qtbot, GraphTableWidget, rows)
    table.set_divider_positions([280, 500])
    for theme in (LIGHT_THEME, DARK_THEME):
        apply_theme(qapp, theme)
        cfg = table._cfg
        x = int(table._lane_x(1, cfg.node_radius * 2 + 8))
        y = int(table._row_y(1) + cfg.row_height / 2)
        line_y = y + cfg.row_height // 2
        image = table.grab().toImage()
        lane = _pixel(image, x, line_y)
        assert lane == QColor(theme.branch_colors[index])
        archive = QColor(theme.graph_stash)
        assert _pixel(image, x, y) == QColor(theme.bg)
        ring_x = x + cfg.wip_node_radius - 1
        assert _pixel(image, ring_x, y + 2) == archive

        table._set_hover("1", None)
        qtbot.waitUntil(lambda: table._hover_motion.currentValue() == 1)
        image = table.grab().toImage()
        assert _pixel(image, x, y) == QColor(theme.graph_hover)
        assert _pixel(image, ring_x, y + 2) == archive

        qtbot.mouseClick(table, Qt.MouseButton.LeftButton, pos=QPoint(x, y))
        assert table.selected_sha() == "1"
        qtbot.waitUntil(lambda: table._press_motion.currentValue() == 0)
        image = table.grab().toImage()
        background = _pixel(image, 460, y)
        assert background == QColor(theme.graph_selected)
        assert _pixel(image, x, y) == background
        assert _pixel(image, x - 3, y - 2) != background
        assert _pixel(image, ring_x, y + 2) == archive
        assert _pixel(image, x + 9, y) != background
        assert _pixel(image, x, line_y) == lane
        table._set_hover(None, None)
        qtbot.waitUntil(lambda: table._hover_motion.currentValue() == 1)
        table.set_selected_sha("2")
        image = table.grab().toImage()
        assert _pixel(image, ring_x, y + 2) == archive
        assert _pixel(image, x, y) == QColor(theme.bg)


def test_light_branch_tag_and_popup_have_paler_fills_than_the_lane(qtbot, qapp):
    table = _graph(qtbot, GraphTableWidget, _rows())
    table.set_divider_positions([280, 500])
    apply_theme(qapp, LIGHT_THEME)
    image = table.grab().toImage()
    cfg = table._cfg
    chip = table._branch_chip_rects[("0", "main")]["rect"]
    x = table._column_left_x()
    y = table._row_y(0) + cfg.row_height / 2
    lane = QColor(LIGHT_THEME.branch_colors[_MAIN])
    fill, _ = LIGHT_THEME.ref_colors(lane)
    assert fill.lightness() > lane.lightness()
    assert _pixel(image, x, y + cfg.row_height / 2) == lane
    assert _pixel(image, chip.left() + 3, y) == fill
    tag = table._ref_rects[("0", "v1")]
    assert chip.right() < tag.left() < tag.right() < table._dividers[0]
    assert _pixel(image, tag.left() + 3, y).lightness() > lane.lightness()
    table._show_branch_popup("0", chip)
    rows = table._branch_popup.findChildren(BranchStackPopup._Row)
    main = next(row for row in rows if row._branch["name"] == "main")
    assert main.palette().color(QPalette.ColorRole.Window) == fill
    table._hide_branch_popup()


def test_table_repaints_visible_graph_without_mutating_the_layout(qtbot, qapp):
    rows = _rows()
    expected = deepcopy(rows)
    table = _graph(qtbot, GraphTableWidget, rows)
    table.set_divider_positions([280, 500])
    table.set_selected_sha("0")
    table._set_hover("1", None)
    qtbot.waitUntil(lambda: table._hover_motion.currentValue() == 1)
    with qtbot.assertNotEmitted(table._view_model.graph_updated):
        apply_theme(qapp, _CUSTOM)
        image = table.grab().toImage()
    cfg = table._cfg
    x = table._column_left_x()
    chip = table._branch_chip_rects[("0", "main")]["rect"]
    center = table._row_y(0) + cfg.row_height / 2
    assert _pixel(image, 3, 3) == QColor(_CUSTOM.graph_header)
    assert _pixel(image, 280, cfg.header_height // 2) == QColor(_CUSTOM.border)
    assert _pixel(image, 460, center) == QColor(_CUSTOM.graph_selected)
    assert _pixel(image, 460, center + cfg.row_height) == QColor(_CUSTOM.graph_hover)
    assert _pixel(image, 460, center + 2 * cfg.row_height) == QColor(_CUSTOM.bg)
    assert _pixel(image, chip.left() + 3, center) == QColor("#FFFF00")
    assert _pixel(image, x, center + cfg.row_height / 2) == QColor("#FFFF00")
    assert chip.height() >= table.fontMetrics().height()
    assert table.font().pointSize() == 24
    assert rows == expected


def test_table_font_change_retains_scroll_range_selection_dividers_and_editor(qtbot, qapp):
    rows = _rows()
    rows[6]["commit"]["subject"] = "Long commit message " * 12
    table = _graph(qtbot, GraphTableWidget, rows)
    original = table.font().pointSize()
    table.set_divider_positions([260, 480])
    table._scrollbar.setValue(5 * table._cfg.row_height)
    table._h_scrollbars[2].setValue(42)
    table.set_selected_sha("6")
    table._extend_selection_to("8")
    table._open_commit_branch_editor("6")
    editor = table._inline_editor
    editor.setText("feature/topic")
    for theme in (_CUSTOM, replace(DARK_THEME, graph_font_size=8), DARK_THEME):
        apply_theme(qapp, theme)
        table.grab()
        assert table.divider_positions() == [260, 480]
        assert table._row_y(5) == table._cfg.header_height
        assert table._h_scrolls[2] == 42
        assert table.selected_shas() == ["6", "7", "8"]
        assert table.selected_sha() == "6"
        assert table._inline_editor is editor and editor.text() == "feature/topic"
        assert editor.height() >= editor.fontMetrics().height()
        assert editor.font().pointSize() == table.font().pointSize()
        assert table.font().pointSize() == (theme.graph_font_size or original)


def test_popup_keeps_branch_colors_and_gives_text_and_icon_contrast(qtbot, qapp):
    table = _graph(qtbot, GraphTableWidget, _rows())
    rect = table._branch_chip_rects[("0", "main")]["rect"]
    table._show_branch_popup("0", rect)
    popup = table._branch_popup
    original_height = popup.height()
    apply_theme(qapp, _CUSTOM)
    popup.grab()
    assert popup is table._branch_popup
    assert popup.height() > original_height
    assert _CUSTOM.bg_elevated in popup.styleSheet()
    rows = {r._branch["name"]: r for r in popup.findChildren(BranchStackPopup._Row)}
    for name, bg, fg in [("main", "#FFFF00", "#000000"), ("dev", "#230044", "#FFFFFF")]:
        row = rows[name]
        label = next(child for child in row.findChildren(QLabel) if child.text() == name)
        assert row.palette().color(QPalette.ColorRole.Window) == QColor(bg)
        assert label.palette().color(QPalette.ColorRole.WindowText) == QColor(fg)
        assert label.font().pointSize() == 24
        assert label.height() >= label.fontMetrics().height()
    for role in ("head", "local", "worktree"):
        icon = rows["main"].findChild(QLabel, f"{role}-indicator").pixmap().toImage()
        pixels = (icon.pixelColor(x, y) for x in range(icon.width()) for y in range(icon.height()))
        assert {pixel.name() for pixel in pixels if pixel.alpha() > 128} == {"#000000"}
    table._hide_branch_popup()


def test_table_large_tag_and_last_row_are_scrollable_after_zoom(qtbot, qapp):
    rows = _rows()
    rows[-1]["refs"] = ["release-version-2005"]
    table = _graph(qtbot, GraphTableWidget, rows)
    table.set_divider_positions([280, 500])
    table._scrollbar.setValue(table._scrollbar.maximum())
    apply_theme(qapp, _CUSTOM)
    table.grab()
    bar = table._h_scrollbars[0]
    assert bar.isVisible()
    full_width = table._label_metrics.horizontalAdvance(rows[-1]["refs"][0])
    assert bar.maximum() >= full_width - bar.width()
    assert table._scrollbar.value() == table._scrollbar.maximum()
    assert table._row_y(len(rows)) <= bar.y()


def test_scene_restyles_edges_text_selection_and_labels_in_place(qtbot, qapp):
    rows = _rows()
    del rows[1]["color_index"]  # old GraphViewModel payload
    rows[2]["kind"] = rows[2]["commit"]["kind"] = "stash"
    rows[3].update(sha="WIP", is_uncommitted=True, color_index=UNCOMMITTED_COLOR_INDEX)
    widget = _graph(qtbot, GraphWidget, rows)
    widget.set_selected_sha("0")
    widget.set_highlighted_shas({"1"})
    widget.verticalScrollBar().setValue(6 * widget._cfg.row_height)
    apply_theme(qapp, _CUSTOM)
    widget.grab()
    assert widget.verticalScrollBar().value() == 6 * widget._cfg.row_height
    assert widget.selected_sha() == "0"
    assert widget._node_items["0"].pen().color() == QColor(_CUSTOM.graph_selection)
    assert widget._node_items["1"].pen().color() == QColor(_CUSTOM.success)
    assert widget._node_items["1"].brush().color() == QColor("#FFFF00")
    stash = widget._node_items["2"]
    assert stash.brush().color() == QColor("#FFFF00")
    widget.set_selected_sha("2")
    assert stash.pen().color() == stash.brush().color()
    assert stash.brush().color() == QColor("#FFFF00")
    widget.set_selected_sha("0")
    assert stash.brush().color() == QColor("#FFFF00")
    assert widget._node_items["WIP"].pen().color() == QColor(_CUSTOM.graph_wip)
    assert widget._node_items["WIP"].brush().style() == Qt.BrushStyle.NoBrush
    assert widget.backgroundBrush().color() == QColor(_CUSTOM.bg)
    items = widget.scene().items()
    assert any(isinstance(i, QGraphicsPathItem) and i.zValue() < 0
               and i.pen().color() == QColor("#FFFF00") for i in items)
    texts = {i.text(): i for i in items if isinstance(i, QGraphicsSimpleTextItem)}
    assert texts["main"].brush().color() == QColor("black")
    assert texts["dev"].brush().color() == QColor("white")
    assert texts["v1"].brush().color() == QColor("black")
    assert texts["v1"].parentItem().sceneBoundingRect().contains(texts["v1"].sceneBoundingRect())
    assert texts["Subject 0"].font().pointSize() == 24
    assert texts["Subject 0"].brush().color() == QColor(_CUSTOM.text)
    assert texts["short-0"].brush().color() == QColor(_CUSTOM.text_dim)
    subject_rect = texts["Subject 0"].sceneBoundingRect()
    assert texts["short-0"].sceneBoundingRect().top() >= subject_rect.bottom()
    assert texts["dev"].sceneBoundingRect().right() < widget._node_items["0"].rect().left()


@pytest.mark.parametrize("cls", [GraphWidget, GraphTableWidget])
def test_graph_created_after_switch_uses_current_theme_and_allows_override(qtbot, qapp, cls):
    apply_theme(qapp, _CUSTOM)
    widget = _graph(qtbot, cls, [])
    other = _graph(qtbot, cls, [], theme=DARK_THEME)
    assert widget.font().pointSize() == 24
    assert widget._cfg.background_color == _CUSTOM.bg
    assert other._cfg.background_color == DARK_THEME.bg
    apply_theme(qapp, LIGHT_THEME)
    assert widget._cfg.background_color == other._cfg.background_color == LIGHT_THEME.bg
    if cls is GraphWidget:
        assert widget._placeholder.brush().color() == QColor(LIGHT_THEME.text_dim)
