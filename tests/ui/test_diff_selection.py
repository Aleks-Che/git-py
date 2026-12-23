"""One action per selection or complete compact hunk, independent of presentation."""
import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QTextCursor
from src.core.diff_parser import DiffLineType, parse_diff_lines
from src.ui.widgets.diff_view_widget import DiffLineActionMode, DiffViewMode, DiffViewWidget

HEADER = "diff --git a/file b/file\n--- a/file\n+++ b/file\n"
FIRST = " before\n-old\n-removed\n+same\n after\n"
SECOND = " context\n-old\n+same\n+tail\n\\ No newline at end of file\n"
COMPACT = HEADER + "@@ -1,4 +1,3 @@\n" + FIRST + "@@ -12,2 +11,3 @@\n" + SECOND
FULL = HEADER + "@@ -1,13 +1,13 @@\n" + FIRST + " unchanged\n" * 7 + SECOND
CHANGES = tuple(
    line for line in parse_diff_lines(COMPACT)
    if line.line_type in (DiffLineType.ADDITION, DiffLineType.DELETION)
)


@pytest.fixture
def view(qtbot):
    widget = DiffViewWidget()
    qtbot.addWidget(widget)
    widget.resize(460, 440)
    widget.set_line_action_mode(DiffLineActionMode.STAGE)
    widget.set_diff_pair(COMPACT, FULL)
    widget.show()
    qtbot.waitExposed(widget)
    return widget


def _select(editor, first, last=None, *, exclusive=False):
    document = editor.document()
    start = document.findBlockByNumber(first)
    cursor = QTextCursor(start)
    if last is not None:
        end = document.findBlockByNumber(last)
        stop = end.position() + (0 if exclusive else end.length() - 1)
        cursor.setPosition(stop, QTextCursor.MoveMode.KeepAnchor)
    editor.setTextCursor(cursor)


@pytest.mark.parametrize("split", [True, False])
@pytest.mark.parametrize("full", [True, False])
def test_hunk_at_cursor_is_a_compact_hunk_even_in_full_view(view, split, full):
    calls = []
    view.stage_selection_requested.connect(calls.append)
    view.set_split_enabled(split)
    if full:
        view.set_view_mode(DiffViewMode.FULL_DOCUMENT)
    editor = view._split.right if split else view._editor
    _select(editor, 2)
    assert view.current_hunk_lines() == CHANGES[:3]
    assert view._selection_button.text() == "Stage hunk"
    view._selection_button.click()
    assert calls == [CHANGES[:3]]
    row = max(i for i, line in enumerate(editor._line_info) if line.text == "+same")
    _select(editor, row)
    assert view.current_hunk_lines() == CHANGES[3:]
    assert "2/2" in view._selection_scope.text()
    view._selection_button.click()
    assert calls == [CHANGES[:3], CHANGES[3:]]
    if full:
        context = next(i for i, line in enumerate(editor._line_info) if line.text == " unchanged")
        _select(editor, context)
        assert not view._selection_button.isEnabled() and not view.current_hunk_lines()


def test_unified_mouse_selection_across_hunks_and_exclusive_end(qtbot, view):
    editor = view._editor

    def cursor(i):
        return QTextCursor(editor.document().findBlockByNumber(i))

    start = editor.cursorRect(cursor(3)).center()
    end = editor.cursorRect(cursor(9)).center()
    qtbot.mousePress(editor.viewport(), Qt.MouseButton.LeftButton, pos=start)
    qtbot.mouseMove(editor.viewport(), end)
    qtbot.mouseRelease(editor.viewport(), Qt.MouseButton.LeftButton, pos=end)
    assert view.selected_lines() == CHANGES[1:4]
    staged, discarded = [], []
    view.stage_selection_requested.connect(staged.append)
    view.discard_selection_requested.connect(discarded.append)
    assert view._selection_button.text() == "Stage selection"
    assert view._discard_selection_button.text() == "Discard selection…"
    view._selection_button.click()
    view._discard_selection_button.click()
    assert staged == discarded == [CHANGES[1:4]]
    assert view.minimumSizeHint().width() <= 450
    _select(editor, 4, 5, exclusive=True)
    assert view.selected_lines() == CHANGES[2:3]
    _select(editor, 1, 1)
    assert not view.selected_lines()
    assert not view._selection_button.isEnabled()
    assert not view._discard_selection_button.isEnabled()
    view._apply_selection(discard=True)
    assert discarded == [CHANGES[1:4]]


@pytest.mark.parametrize("full", [True, False])
def test_split_selections_are_one_sided_even_after_switching_view(view, full):
    view.set_split_enabled(True)
    view.set_line_action_mode(DiffLineActionMode.UNSTAGE)
    if full:
        view.set_view_mode(DiffViewMode.FULL_DOCUMENT)
    seen = []
    view.unstage_selection_requested.connect(seen.append)
    left, right = view._split.left, view._split.right
    _select(left, 1, 4)
    assert view.selected_lines() == CHANGES[:2]
    assert view._selection_button.text() == "Unstage selection"
    assert "Before" in view._selection_scope.text()
    assert not view._discard_selection_button.isVisible()
    view._selection_button.click()
    view.set_split_enabled(False)
    assert view.selected_lines() == CHANGES[:2]
    view.set_split_enabled(True)
    _select(right, 1, 4)
    assert view.selected_lines() == CHANGES[2:3]
    assert "After" in view._selection_scope.text()
    assert not left.textCursor().hasSelection()
    view._selection_button.click()
    assert seen == [CHANGES[:2], CHANGES[2:3]]
    _select(right, 3)  # gap opposite a deletion
    assert view.current_hunk_lines() == CHANGES[:3]


def test_two_sided_selection_survives_projection_and_ignores_eof(view):
    _select(view._editor, 2, 11)
    assert view.selected_lines() == CHANGES
    view.set_split_enabled(True)
    assert view.selected_lines() == CHANGES
    assert "Both sides" in view._selection_scope.text()
    view.set_split_enabled(False)
    assert view.selected_lines() == CHANGES
    _select(view._editor, 11, 11)
    assert not view.selected_lines()


def test_one_sided_drag_ending_in_a_gap_does_not_expand_to_a_whole_hunk(view):
    view.set_split_enabled(True)
    _select(view._split.right, 2, 3, exclusive=True)
    assert view.selected_lines() == CHANGES[2:3]
    view.set_split_enabled(False)
    assert view.selected_lines() == CHANGES[2:3]
    assert view._selection_button.text() == "Stage selection"


def test_split_selection_crossing_a_clipped_line_stays_blocked_in_unified(view):
    patch = "@@ -1 +1,3 @@\n-old\n+one\n+" + "x" * 4100 + "\n+two\n"
    view.set_diff(patch)
    view.set_split_enabled(True)
    _select(view._split.right, 1, 3)
    assert not view.selected_lines()
    view.set_split_enabled(False)
    assert not view.selected_lines()
    assert not view._selection_button.isEnabled()


def test_selection_availability_is_independent_of_existing_single_line_actions(view):
    old, staged = [], []
    view.line_action_requested.connect(old.append)
    view.stage_selection_requested.connect(staged.append)
    view.set_selection_action_mode(None, "The snapshot is out of date.")
    assert not view._selection_toolbar.isVisible()
    assert "out of date" in view._notice.text()
    view._editor.request_line_action(2)
    assert old == [CHANGES[0]]
    view.set_line_action_mode(None)
    view.set_selection_action_mode("stage")
    assert not view._notice.isVisible()
    assert view._selection_toolbar.isVisible()
    view._editor.request_line_action(2)
    assert old == [CHANGES[0]]
    view._selection_button.click()
    assert staged == [CHANGES[:3]]


@pytest.mark.parametrize("state", ["ignore", "revision", "edit", "loading", "clear"])
def test_blocked_views_never_emit_a_mutation(view, state):
    calls = []
    view.stage_selection_requested.connect(calls.append)
    view.discard_selection_requested.connect(calls.append)
    _select(view._editor, 2, 4)
    if state == "ignore":
        view.set_ignore_whitespace(True)
    elif state == "revision":
        view.show_revision_patch(COMPACT, FULL)
        view.set_selection_action_mode("stage")
    elif state == "edit":
        view.set_edit_state(True, False, False, False)
    elif state == "loading":
        view.set_loading(True)
    else:
        view.clear()
    assert not view._selection_button.isEnabled()
    assert not view._discard_selection_button.isEnabled()
    view._apply_selection()
    view._apply_selection(discard=True)
    assert not calls


def test_incomplete_hunk_and_clipped_selection_are_never_actionable(view):
    patch = "@@ -1 +1,2 @@\n-old\n+" + "x" * 4100 + "\n+new\n"
    view.set_diff_pair(patch, patch)
    assert not view.current_hunk_lines()
    assert not view._selection_button.isEnabled()
    _select(view._editor, 1, 3)
    assert not view.selected_lines() and not view._selection_button.isEnabled()
    _select(view._editor, 3, 3)
    assert [line.text for line in view.selected_lines()] == ["+new"]
    # A full-document projection may end before a later change of the compact hunk.
    view.set_diff_pair(COMPACT, FULL.partition("+tail")[0] + "+" + "x" * 4100)
    view.set_view_mode(DiffViewMode.FULL_DOCUMENT)
    latest = max(i for i, line in enumerate(view._editor._line_info) if line.text == "+same")
    _select(view._editor, latest)
    assert not view.current_hunk_lines()
    assert not view._selection_button.isEnabled()
