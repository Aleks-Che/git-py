"""Recolour open views without reloading the patch, draft or decoded images."""
from dataclasses import replace

import pytest
from PySide6.QtCore import QPointF
from PySide6.QtGui import QColor, QFontInfo, QImage, QTextCursor
from src.core.conflict_resolution import ConflictSnapshot
from src.ui.widgets.conflict_editor_widget import ConflictEditorWidget
from src.ui.widgets.diff_view_widget import DiffLineActionMode, DiffViewWidget
from src.ui.widgets.image_diff_widget import ImageDiffWidget
from src.utils.image_preview import ImageDiff, ImagePreview, ImageSide
from src.utils.theme import DARK_THEME, LIGHT_THEME, apply_theme, current_theme


@pytest.fixture(autouse=True)
def restore_theme(qapp):
    theme, palette, sheet = current_theme(), qapp.palette(), qapp.styleSheet()
    yield
    apply_theme(qapp, theme)
    qapp.setStyleSheet(sheet)
    qapp.setPalette(palette)


def _show(qtbot, widget):
    qtbot.addWidget(widget)
    widget.resize(860, 510)
    widget.show()
    qtbot.waitExposed(widget)


def _backgrounds(editor):
    return {s.format.background().color().name() for s in editor.extraSelections()}


@pytest.mark.parametrize("initial, target", [(DARK_THEME, LIGHT_THEME), (LIGHT_THEME, DARK_THEME)])
@pytest.mark.parametrize("split", [False, True])
def test_large_patch_updates_both_columns_in_place(qapp, qtbot, initial, target, split):
    apply_theme(qapp, replace(initial, diff_font_size=9))
    view = DiffViewWidget()
    view.set_split_enabled(split)
    view.set_line_action_mode(DiffLineActionMode.STAGE)
    patch = ("@@ -1,601 +1,601 @@\n" + " before\n" * 300
             + "-😀 Hello world\n+😀 Hallo world\n" + " after\n" * 300)
    view.set_diff(patch)
    _show(qtbot, view)
    left = view._split.left if split else view._editor
    right = view._split.right if split else view._editor
    right.setTextCursor(right.document().find("Hallo"))
    right.verticalScrollBar().setValue(294)
    assert left.verticalScrollBar().value() == 294
    selection = view.selected_lines()
    assert len(selection) == 1
    assert initial.bg_removed_strong.lower() in _backgrounds(left)
    assert initial.bg_added_strong.lower() in _backgrounds(right)
    assert right.font().pointSize() == 9
    width = right.gutter_width()
    stages = []
    view.stage_selection_requested.connect(stages.append)
    apply_theme(qapp, replace(target, diff_font_size=16))
    qapp.processEvents()
    assert right.textCursor().selectedText() == "Hallo"
    assert view.selected_lines() == selection and not stages
    assert left.verticalScrollBar().value() == right.verticalScrollBar().value() == 294
    assert target.bg_removed_strong.lower() in _backgrounds(left)
    assert target.bg_added_strong.lower() in _backgrounds(right)
    assert target.diff_added_text.lower() in {
        s.format.foreground().color().name() for s in right.extraSelections()
    }
    for editor in (left, right):
        assert editor.font().pointSize() == 16 and QFontInfo(editor.font()).fixedPitch()
        assert editor._line_number_area.width() == editor.gutter_width() > width
        assert editor._line_number_area.grab().toImage().pixelColor(1, 1) == QColor(target.bg_panel)
    assert target.accent in view._split_button.styleSheet()
    assert target.danger in view._discard_selection_button.styleSheet()
    assert view._next_button.size() == view._split_button.size()
    view._selection_button.click()
    assert stages == [selection]
    left.verticalScrollBar().setValue(0)
    assert target.bg_info.lower() in _backgrounds(left)


def test_font_only_change_preserves_worktree_undo_and_redo(qapp, qtbot):
    apply_theme(qapp, LIGHT_THEME)
    view = DiffViewWidget()
    original = "line\n" * 130
    view.set_file_text(original)
    view.set_edit_state(True, True, False, False)
    _show(qtbot, view)
    editor = view._file_editor
    default_size = editor.font().pointSize()
    editor.moveCursor(QTextCursor.MoveOperation.End)
    editor.insertPlainText("manual edit")
    editor.setTextCursor(editor.document().find("manual"))
    editor.verticalScrollBar().setValue(65)
    updates = []
    view.file_text_changed.connect(updates.append)
    apply_theme(qapp, replace(LIGHT_THEME, diff_font_size=17))
    qapp.processEvents()
    assert not updates and view.is_editing() and view.can_undo_edit()
    assert editor.font().pointSize() == 17 and editor.verticalScrollBar().value() == 65
    assert editor.textCursor().selectedText() == "manual"
    assert editor.toPlainText() == original + "manual edit"
    view.undo_edit()
    assert editor.toPlainText() == original
    apply_theme(qapp, DARK_THEME)
    assert editor.font().pointSize() == default_size
    assert view.can_redo_edit()
    view.redo_edit()
    assert editor.toPlainText() == original + "manual edit"


def test_conflict_rows_and_manual_resolution_keep_their_state(qapp, qtbot, tmp_path):
    apply_theme(qapp, DARK_THEME)
    conflict = ConflictEditorWidget(config_path=tmp_path / "conflict.json")
    conflict.viewmodel.set_snapshot(ConflictSnapshot(
        "demo.txt", b"before\nold\n", b"before\nleft one\n", b"before\nright one\n",
    ))
    _show(qtbot, conflict)
    assert DARK_THEME.bg_removed.lower() in _backgrounds(conflict.ours_view)
    assert DARK_THEME.bg_info.lower() in _backgrounds(conflict.theirs_view)
    apply_theme(qapp, replace(LIGHT_THEME, diff_font_size=14))
    assert LIGHT_THEME.bg_removed_strong.lower() in _backgrounds(conflict.ours_view)
    assert LIGHT_THEME.bg_info_strong.lower() in _backgrounds(conflict.theirs_view)
    conflict.ours_check.click()
    assert LIGHT_THEME.bg_added.lower() in _backgrounds(conflict.ours_view)
    editor = conflict._result_view
    assert editor.font().pointSize() == conflict.theirs_view.font().pointSize() == 14
    before = conflict.result_text()
    editor.moveCursor(QTextCursor.MoveOperation.End)
    editor.insertPlainText("manual resolution")
    editor.setTextCursor(editor.document().find("resolution"))
    apply_theme(qapp, DARK_THEME)
    assert conflict.result_text() == before + "manual resolution"
    assert editor.textCursor().selectedText() == "resolution"
    editor.undo()
    assert conflict.result_text() == before


def test_transparent_image_preview_retains_comparison_position(qapp, qtbot):
    apply_theme(qapp, DARK_THEME)
    image = QImage(800, 600, QImage.Format.Format_ARGB32)
    image.fill(QColor("transparent"))
    side = ImageSide("sample.png", "HEAD", ImagePreview(image, "HEAD", 1200))
    pair = ImageDiff(side, side)
    viewer = ImageDiffWidget()
    viewer.set_pair(pair)
    viewer.set_mode("swipe")
    _show(qtbot, viewer)
    canvas = viewer._canvas
    canvas.set_zoom(2)
    canvas.pan = QPointF(24, 35)
    viewer._slider.setValue(28)
    first = canvas.grab().toImage().pixelColor(12, 12)
    apply_theme(qapp, replace(LIGHT_THEME, diff_font_size=15))
    qapp.processEvents()
    second = canvas.grab().toImage().pixelColor(12, 12)
    assert first.lightness() < 100 and second.lightness() > 160
    assert viewer._before.path.font().pointSize() == 15
    assert viewer.pair() is pair and viewer.mode() == "swipe"
    assert canvas.pan == QPointF(24, 35) and canvas.zoom == 2 and canvas.split == 28
