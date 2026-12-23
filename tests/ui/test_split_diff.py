"""Split and unified views of the same patch share actions and selection identity."""
import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QFontInfo, QTextCursor
from src.core.diff_parser import parse_diff_lines
from src.ui.widgets.diff_view_widget import (
    ADDITION_INLINE_BG,
    DELETION_INLINE_BG,
    DiffLineActionMode,
    DiffViewMode,
    DiffViewWidget,
)

PATCH = (
    "diff --git a/test b/test\n"
    "@@ -8,4 +8,3 @@\n before\n-😀 Hello world\n-removed\n+😀 Hallo world\n after\n"
    "@@ -30 +29,2 @@\n another context\n+created\n"
)


@pytest.fixture
def view(qtbot):
    widget = DiffViewWidget()
    qtbot.addWidget(widget)
    widget.resize(490, 380)
    widget.set_diff(PATCH)
    widget.show()
    qtbot.waitExposed(widget)
    return widget


@pytest.mark.parametrize("mode", [DiffLineActionMode.STAGE, DiffLineActionMode.UNSTAGE])
def test_gutters_emit_the_exact_same_actions(qtbot, view, mode):
    view.set_line_action_mode(mode)
    seen = []
    view.line_action_requested.connect(seen.append)
    view._editor.request_line_action(2)
    view._editor.request_line_action(4)
    expected = list(seen)
    assert expected == [parse_diff_lines(PATCH)[3], parse_diff_lines(PATCH)[5]]
    view._split_button.click()
    left, right = view._split.left, view._split.right
    assert view.split_enabled() and left.isVisible() and right.isVisible()
    assert (left.source_index(2), right.source_index(2)) == (3, 5)
    assert right.source_index(3) is None
    right.request_line_action(3)  # alignment gap
    left.request_line_action(1)  # context
    for editor in (left, right):
        area = editor._line_number_area
        position = area.action_rect_for_block(2).center()
        qtbot.mouseClick(area, Qt.MouseButton.LeftButton, pos=position)
    assert seen == 2 * expected
    view._unified_button.click()
    assert view._editor.source_index(4) == 5
    assert not view.split_enabled() and view.line_action_mode() == mode


def test_ignore_spaces_disables_even_non_whitespace_actions_and_loading(view):
    patch = "@@ -1,2 +1,2 @@\n-a b\n-old\n+ab\n+new\n"
    view.set_diff(patch)
    view.set_split_enabled(True)
    seen, changes = [], []
    view.line_action_requested.connect(seen.append)
    view.ignore_whitespace_changed.connect(changes.append)
    view.set_line_action_mode(DiffLineActionMode.STAGE)
    view._whitespace_button.click()
    assert view.ignore_whitespace() and view.line_action_mode() is None
    assert view._notice.isVisible() and "disabled" in view._notice.text()
    assert "-a b" not in view.toPlainText()
    view._split.right.request_line_action(2)
    view.set_line_action_mode(DiffLineActionMode.UNSTAGE)
    view.set_split_enabled(False)
    view._editor.request_line_action(2)
    assert not seen and view.line_action_mode() is None
    view.set_ignore_whitespace(False)
    assert changes == [True, False]
    assert view.toPlainText() == patch.rstrip()
    assert view.line_action_mode() == DiffLineActionMode.UNSTAGE
    view.set_loading(True)
    assert view.is_loading() and view.line_action_mode() == DiffLineActionMode.UNSTAGE
    assert view._editor.line_action_mode() is None
    view._editor.request_line_action(1)
    assert not seen
    view.set_loading(False)
    view._editor.request_line_action(1)
    assert seen == [parse_diff_lines(patch)[1]]


def test_selection_and_character_highlights_survive_layout_and_context_switch(view):
    full = "@@ -1,11 +1,10 @@\n" + " prefix\n" * 7 + PATCH.split("\n", 2)[2]
    view.set_diff_pair(PATCH, full)
    editor = view._editor
    cursor = editor.document().find("Hallo")
    editor.setTextCursor(cursor)
    view.set_split_enabled(True)
    left, right = view._split.left, view._split.right
    assert right.textCursor().selectedText() == "Hallo"
    for pane, colour, text in ((left, DELETION_INLINE_BG, "e"), (right, ADDITION_INLINE_BG, "a")):
        highlighted = [s.cursor.selectedText() for s in pane.extraSelections()
                       if s.format.background().color() == colour]
        assert highlighted == [text]
    view.set_view_mode(DiffViewMode.FULL_DOCUMENT)
    assert right.textCursor().selectedText() == "Hallo"
    assert right.textCursor().blockNumber() == 9
    view.set_split_enabled(False)
    assert editor.textCursor().selectedText() == "Hallo"
    view.set_view_mode(DiffViewMode.CHANGES_ONLY)
    assert editor.textCursor().selectedText() == "Hallo"
    assert editor.textCursor().blockNumber() == 4


def test_selection_crossing_replacement_projects_to_both_columns(view):
    editor = view._editor
    selection = editor.document().find("Hello")
    stop = editor.document().find("Hallo").position()
    selection.setPosition(stop, QTextCursor.MoveMode.KeepAnchor)
    editor.setTextCursor(selection)
    original = selection.selectedText()
    view.set_split_enabled(True)
    assert view._split.left.textCursor().selectedText() == "Hello world\u2029-removed"
    assert view._split.right.textCursor().selectedText() == "+😀 Hallo"
    view.set_split_enabled(False)
    assert editor.textCursor().selectedText() == original


def test_left_context_selection_keeps_position_after_unequal_replacement(view):
    view.set_split_enabled(True)
    left = view._split.left
    left.setTextCursor(left.document().find("after"))
    view.set_split_enabled(False)
    assert view._editor.textCursor().selectedText() == "after"
    view.set_split_enabled(True)
    assert left.textCursor().selectedText() == "after"


def test_change_navigation_wraps_and_scroll_is_bidirectional(view, qtbot):
    lines = "\n".join(f" {i} " + ("wide " * 60) for i in range(160))
    view.set_diff(f"@@ -1,162 +1,162 @@\n-first\n+one\n{lines}\n-last\n+two\n")
    view.set_split_enabled(True)
    left, right = view._split.left, view._split.right
    qtbot.waitUntil(lambda: left.verticalScrollBar().maximum() > 100)
    left.verticalScrollBar().setValue(45)
    assert right.verticalScrollBar().value() == 45
    right.verticalScrollBar().setValue(75)
    assert left.verticalScrollBar().value() == 75
    qtbot.waitUntil(lambda: right.horizontalScrollBar().maximum() > 20)
    right.horizontalScrollBar().setValue(20)
    assert left.horizontalScrollBar().value() == 20
    view._next_button.click()
    assert right.textCursor().blockNumber() == 1
    view.previous_change()
    assert right.textCursor().blockNumber() == 162
    assert left.verticalScrollBar().value() == right.verticalScrollBar().value()
    assert view._change_label.text() == "2 / 2"
    view.next_change()
    assert right.textCursor().blockNumber() == 1


def test_revision_is_review_only_with_lazy_full_document_and_metadata(view):
    view.set_line_action_mode(DiffLineActionMode.STAGE)
    view.show_revision_patch(PATCH, "")
    view._split_button.click()
    assert not view._toolbar.isVisible() and view._review_toolbar.isVisible()
    assert view._document_button.isVisible() and not view._edit_button.isVisible()
    view._document_button.click()
    assert "showing changes only" in view._notice.text()
    assert view._notice.isVisible() and not view.has_full_document()
    view.show_revision_patch(PATCH, PATCH + " more context\n")
    assert view.has_full_document() and not view._notice.isVisible()
    assert "more context" in view._split.right.toPlainText()
    view.set_line_action_mode(DiffLineActionMode.STAGE)
    view.set_edit_state(True, False, False, False)
    assert view.line_action_mode() is None and not view.is_editing()
    view.show_revision_patch("Binary files a/old and b/new differ")
    assert "Binary files" in view._split.left.toPlainText()
    assert "Binary files" in view._split.right.toPlainText()
    assert not view._next_button.isEnabled() and not view._mode_toolbar.isVisible()


def test_split_edit_state_and_compact_width(view):
    view.set_edit_available(True)
    view.set_split_enabled(True)
    assert view.minimumSizeHint().width() <= 450
    assert view._next_button.width() == view._prev_button.width() == 28
    assert QFontInfo(view._split.left.font()).fixedPitch()
    view.set_edit_state(True, False, False, False)
    assert not view._split.isVisible() and not view._review_toolbar.isVisible()
    assert view._file_editor.isVisible()
    view.set_edit_state(False, False, False, False)
    assert view._split.isVisible() and not view._editor.isVisible()
    assert view._split.right.textCursor().position() == 0


def test_split_truncation_empty_and_eof_marker_do_not_generate_actions(view):
    view.set_split_enabled(True)
    view.set_line_action_mode(DiffLineActionMode.STAGE)
    text = "@@ -1 +1,2 @@\r\n-old\r\n\\ No newline at end of file\r\n+new\r\n+"
    view.set_diff(text + "x" * 20_000)
    left, right = view._split.left, view._split.right
    assert left._line_info[2].text.startswith("\\ No newline")
    assert right.source_index(2) is None
    assert "line too long" in right.toPlainText()
    assert not right.is_actionable_block(3)
    view.set_diff("+" + "x" * 1_100_000)
    assert "diff truncated" in view.toPlainText()
    assert not right.is_actionable_block(0)
    view.set_diff("")
    assert "No diff" in right.placeholderText() and not right.toPlainText()
    view.clear()
    assert not right.placeholderText() and not left._line_info
    assert not view._prev_button.isEnabled()
