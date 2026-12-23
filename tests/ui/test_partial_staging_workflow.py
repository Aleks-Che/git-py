"""Use real Git state, widget selections and the asynchronous command history."""
from pathlib import Path
from threading import Event

import pytest
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QMessageBox
from src.core import partial_patch
from src.ui.main_window import MainWindow
from src.ui.widgets.diff_view_widget import DiffViewMode
from src.utils.config import save_config
from src.viewmodels.graph_viewmodel import WIP_SHA

FILENAME = "hello.txt"
ORIGINAL = b"start\n" + b"context\n" * 12 + b"end\n"
INDEX = ORIGINAL.replace(b"start", b"already staged")
WORKING = INDEX.replace(b"already staged", b"edited again").replace(b"end", b"finish")


@pytest.fixture
def wip(qtbot, tmp_path, committed_repo):
    repo = committed_repo.repo
    tip = repo.head.peel()
    path = Path(repo.workdir) / FILENAME
    path.write_bytes(ORIGINAL)
    committed_repo.stage_file(FILENAME)
    repo.create_commit(
        "HEAD", tip.author, tip.committer, "baseline", repo.index.write_tree(), [tip.id],
    )
    path.write_bytes(INDEX)
    committed_repo.stage_file(FILENAME)
    path.write_bytes(WORKING)
    extra = path.with_name("untouched.txt")
    extra.write_bytes(b"independent staging")
    committed_repo.stage_file(extra.name)
    window = MainWindow(tmp_path / "selection.json")
    window.resize(960, 650)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    window.set_repository(committed_repo)
    vm = window._main_vm
    vm.stop_worktree_refresh()
    vm.set_selected_commit(WIP_SHA)
    panel = vm.commit_panel_view_model()
    panel.select_file(FILENAME)
    _ready(qtbot, window)
    assert panel.selection_snapshot is not None
    yield window
    assert repo[repo.index[extra.name].id].data == b"independent staging"


def _ready(qtbot, window):
    view = window._diff_view
    qtbot.waitUntil(
        lambda: not window._main_vm.is_busy() and view.has_changes_only() and not view.is_loading(),
        timeout=8000,
    )


def _select(editor, start, end=None):
    document = editor.document()

    def block(text):
        i = next(i for i, line in enumerate(editor._line_info) if line.text == text)
        return document.findBlockByNumber(i)

    cursor = QTextCursor(block(start))
    if end is not None:
        last = block(end)
        cursor.setPosition(last.position() + last.length() - 1, QTextCursor.MoveMode.KeepAnchor)
    editor.setTextCursor(cursor)


def _staged(repo):
    return repo[repo.index[FILENAME].id].data


@pytest.mark.parametrize("full", [True, False])
@pytest.mark.parametrize("split", [True, False])
def test_hunk_preserves_other_staging_and_other_hunk(qtbot, wip, committed_repo, split, full):
    repo = committed_repo.repo
    vm = wip._main_vm
    view = wip._diff_view
    view.set_split_enabled(split)
    if full:
        view.set_view_mode(DiffViewMode.FULL_DOCUMENT)
        _ready(qtbot, wip)
    _select(view._split.right if split else view._editor, "+finish")
    assert [line.text for line in view.current_hunk_lines()] == ["-end", "+finish"]
    assert view._selection_button.isVisible() and view._selection_button.isEnabled()
    view._selection_button.click()
    _ready(qtbot, wip)
    assert _staged(repo) == INDEX.replace(b"end", b"finish")
    assert len(vm.command_processor().undo_stack_snapshot()) == 1
    assert "-already staged" in vm.commit_panel_view_model().current_diff()
    vm.commit_panel_view_model().select_file(FILENAME, staged=True)
    _ready(qtbot, wip)
    _select(view._split.right if split else view._editor, "+finish")
    assert view._selection_button.text() == "Unstage hunk"
    assert not view._discard_selection_button.isVisible()
    view._selection_button.click()
    _ready(qtbot, wip)
    assert _staged(repo) == INDEX
    vm.undo()
    _ready(qtbot, wip)
    assert _staged(repo) == INDEX.replace(b"end", b"finish")
    vm.redo()
    _ready(qtbot, wip)
    assert _staged(repo) == INDEX
    assert (Path(repo.workdir) / FILENAME).read_bytes() == WORKING


def test_selection_across_hunks_is_one_atomic_command(qtbot, wip, committed_repo):
    repo = committed_repo.repo
    vm = wip._main_vm
    panel = vm.commit_panel_view_model()
    view = wip._diff_view
    _select(view._editor, "-already staged", "+finish")
    assert len(view.selected_lines()) == 4 and view._selection_button.text() == "Stage selection"
    view._selection_button.click()
    _ready(qtbot, wip)
    assert _staged(repo) == WORKING and panel.selected_file_is_staged()
    assert len(vm.command_processor().undo_stack_snapshot()) == 1
    vm.undo()
    _ready(qtbot, wip)
    assert _staged(repo) == INDEX and not vm.command_processor().can_undo


@pytest.mark.parametrize("outcome", ["cancel", "success", "changed", "moved", "limit"])
def test_discard_requires_current_approval_and_is_reversible(
    qtbot, wip, committed_repo, monkeypatch, tmp_path, outcome,
):
    vm = wip._main_vm
    repo = committed_repo.repo
    path = Path(repo.workdir) / FILENAME
    view = wip._diff_view
    _select(view._editor, "-already staged", "+edited again")
    errors, dialogs = [], []
    vm.error_occurred.connect(errors.append)
    if outcome == "limit":
        save_config(tmp_path / "selection.json", {"discard_file_max_backup_bytes": 4})

    def ask(_parent, _title, text, _buttons, default):
        dialogs.append((text, default))
        if outcome == "changed":
            path.write_bytes(b"external\n")
        if outcome == "moved":
            vm.commit_panel_view_model().select_file(FILENAME, staged=True)
        if outcome == "cancel":
            return QMessageBox.StandardButton.No
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", ask)
    view._discard_selection_button.click()
    _ready(qtbot, wip)
    assert len(dialogs) == 1 and dialogs[0][1] == QMessageBox.StandardButton.No
    assert FILENAME in dialogs[0][0]
    assert _staged(repo) == INDEX
    if outcome == "success":
        assert path.read_bytes() == INDEX.replace(b"end", b"finish")
        vm.undo()
        _ready(qtbot, wip)
        assert path.read_bytes() == WORKING and _staged(repo) == INDEX
        vm.redo()
        _ready(qtbot, wip)
        assert path.read_bytes() == INDEX.replace(b"end", b"finish")
        assert not errors
    else:
        assert path.read_bytes() == (b"external\n" if outcome == "changed" else WORKING)
        assert not vm.command_processor().can_undo
        assert bool(errors) == (outcome != "cancel")


def test_stale_full_document_disables_edits(qtbot, wip, committed_repo):
    vm = wip._main_vm
    view = wip._diff_view
    errors = []
    vm.error_occurred.connect(errors.append)
    (Path(committed_repo.path) / FILENAME).write_bytes(b"new contents\n")
    view.set_view_mode(DiffViewMode.FULL_DOCUMENT)
    _ready(qtbot, wip)
    assert errors and not view.has_full_document() and view.selection_action_mode() is None
    assert not vm.command_processor().can_undo


def test_inflight_selection_blocks_duplicate_edits_and_releases_ui(qtbot, wip, monkeypatch):
    started, release = Event(), Event()
    original = partial_patch.apply_selection

    def delayed(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(partial_patch, "apply_selection", delayed)
    vm, view = wip._main_vm, wip._diff_view
    panel = vm.commit_panel_view_model()
    _select(view._editor, "-already staged", "+edited again")
    snapshot, lines = panel.selection_snapshot, view.selected_lines()
    errors = []
    vm.error_occurred.connect(errors.append)
    try:
        view._selection_button.click()
        qtbot.waitUntil(started.is_set)
        assert vm.is_busy() and wip._busy_spinner.isVisible()
        assert not view._selection_button.isEnabled() and view.selection_action_mode() is None
        assert not wip._right_panel._commit_input._amend.isEnabled()
        vm.stage_selection(snapshot, lines)
        assert errors and "in progress" in errors[-1]
        assert not vm.command_processor().can_undo
    finally:
        release.set()
        _ready(qtbot, wip)
    assert view.selection_action_mode() == "stage"
    assert len(vm.command_processor().undo_stack_snapshot()) == 1
