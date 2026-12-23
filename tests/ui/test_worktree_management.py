"""Worktree inventory, guarded folder actions and read-only WIP previews."""
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QDialog, QFileDialog, QInputDialog, QMessageBox
from src.core.worktree_inventory import WorktreeBranch, WorktreeFile, WorktreeInfo
from src.ui.dialogs.worktree_dialog import AddWorktreeDialog, WorktreeDialog
from src.utils.theme import DARK_THEME, stylesheet_for_theme
from src.viewmodels.main_viewmodel import MainViewModel


class _Inventory(QObject):
    """Fixed presentation inputs, including statuses hard to reproduce together."""

    state_changed = Signal()

    def __init__(self, base: Path):
        super().__init__()
        sha = "a" * 40
        self.items = (
            WorktreeInfo(str(base / "repo"), "main", sha, True, True, count=0),
            WorktreeInfo(str(base / "linked"), "topic", sha, count=0),
            WorktreeInfo(str(base / "gone"), None, sha, missing=True, prunable=True),
            WorktreeInfo(
                str(base / "review"), "review", sha, count=2,
                locked=True, lock_reason="Review in progress",
            ),
        )
        self.branches = (
            WorktreeBranch("main", sha, self.items[0].path),
            WorktreeBranch("topic", sha, self.items[1].path),
            WorktreeBranch("feature/fix", "b" * 40),
        )
        self.free_branches = self.branches[-1:]
        self.selected = self.items[1]
        self.busy = self.files_busy = self.patch_busy = self.mutating = False
        self.error = self.message = self.patch = ""
        self.files = ()
        self.selected_file = None
        self.is_open = Mock(side_effect=lambda item: item.is_current or item.locked)
        self.disabled_reason = Mock(return_value="")
        self.refresh = Mock()
        self.select_worktree = Mock()
        self.select_file = Mock()
        self.open_worktree = Mock()
        self.add_worktree = Mock()
        self.lock_worktree = Mock()
        self.unlock_worktree = Mock()
        self.remove_worktree = Mock()


@pytest.fixture
def manager(qtbot, tmp_path):
    vm = _Inventory(tmp_path)
    dialog = WorktreeDialog(vm, {"worktree_window_size": [960, 650]})
    qtbot.addWidget(dialog)
    dialog.setStyleSheet(stylesheet_for_theme(DARK_THEME))
    dialog.open()
    qtbot.waitExposed(dialog)
    return dialog, vm


def test_inventory_uses_current_and_open_states_and_stays_compact(manager):
    dialog, vm = manager
    tree = dialog._tree
    assert tree.topLevelItemCount() == 4
    main, linked, missing, review = (tree.topLevelItem(i) for i in range(4))
    assert "Main" in main.text(2) and "Current" in main.text(2)
    assert linked.text(0) == "topic" and linked.text(1) == "Clean"
    assert missing.text(0) == "Detached HEAD" and missing.text(1) == "Missing"
    assert review.text(1) == "Dirty (2)  ·  Locked"
    assert "Open tab" in review.text(2)
    assert review.toolTip(3) == vm.items[3].sha
    assert review.text(4) == vm.items[3].path
    assert dialog._path.text() == linked.text(4)
    assert dialog._open.text() == "Open in tab"
    dialog._open.click()
    vm.open_worktree.assert_called_once_with()
    tree.setCurrentItem(review)
    vm.select_worktree.assert_called_once_with(3)
    vm.selected = vm.items[3]
    vm.disabled_reason.side_effect = lambda a, _: "Blocked while open" if a == "remove" else ""
    vm.state_changed.emit()
    assert dialog._open.text() == "Switch to tab"
    assert not dialog._remove.isEnabled()
    assert "Blocked while open" in dialog._restriction.text()
    assert vm.selected.lock_reason in dialog._restriction.text()
    assert dialog.width() == 960 and dialog.height() == 650
    assert dialog.minimumSizeHint().width() <= 800
    assert dialog.minimumSizeHint().height() < 600
    config = {}
    dialog.save_layout(config)
    assert config["worktree_window_size"] == [960, 650]
    assert config["splitter_sizes"]["worktree"] == dialog._splitter.sizes()
    assert config["splitter_sizes"]["worktree_vertical"] == dialog._vertical.sizes()


def test_add_free_branch_or_explicit_detached_commit(manager, qtbot, tmp_path, monkeypatch):
    _, vm = manager
    form = AddWorktreeDialog(vm)
    qtbot.addWidget(form)
    form.show()
    path, branch, sha = form.choice()
    assert (branch, sha) == ("feature/fix", vm.free_branches[0].sha)
    assert Path(path) == tmp_path / "repo-feature-fix"
    assert form._sha.isReadOnly() and form._confirm.isEnabled()
    for taken in ("main", "topic"):
        i = form._checkout.findData(taken)
        assert i >= 0 and not form._checkout.model().item(i).isEnabled()
        form._checkout.setCurrentIndex(i)
        assert not form._confirm.isEnabled()
    form._checkout.setCurrentIndex(form._checkout.findData(branch))
    parent = tmp_path / "Other directory"
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_: str(parent))
    form._browse.click()
    assert Path(form.choice()[0]) == parent / Path(path).name
    form._checkout.setCurrentIndex(0)
    assert not form._sha.isReadOnly()
    form._sha.setText("abc123")
    assert not form._confirm.isEnabled()
    form._sha.setText("a" * 64)
    assert form._confirm.isEnabled()
    assert form.choice() == (str(parent / Path(path).name), None, "a" * 64)
    form._path.setText("relative/path")
    assert not form._confirm.isEnabled()


def test_branch_move_preserves_the_original_commit_in_detached_mode(manager, qtbot):
    _, vm = manager
    requested = "d" * 40
    form = AddWorktreeDialog(vm, "feature/fix", requested)
    qtbot.addWidget(form)
    assert form.choice()[1:] == (None, requested)
    assert form._confirm.isEnabled()


@pytest.mark.parametrize("ref", ["main", "feature/fix", None])
def test_add_from_a_menu_keeps_commit_without_forcing_an_occupied_branch(
    manager, ref, tmp_path, monkeypatch,
):
    dialog, vm = manager
    target = tmp_path / "new checkout"
    sha = "c" * 40 if ref is None else None

    def approve(form):
        form._path.setText(str(target))
        assert form._confirm.isEnabled()
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(AddWorktreeDialog, "exec", approve)
    dialog.show_add(branch=ref, sha=sha)
    expected_branch = ref if ref == "feature/fix" else None
    expected_sha = sha or (vm.branches[-1] if expected_branch else vm.branches[0]).sha
    vm.add_worktree.assert_called_once_with(str(target), expected_branch, expected_sha)


def test_lock_reason_unlock_and_safe_remove_confirmation(manager, monkeypatch):
    dialog, vm = manager
    target = vm.selected
    monkeypatch.setattr(QInputDialog, "getText", lambda *_: (" skipped ", False))
    dialog._lock.click()
    vm.lock_worktree.assert_not_called()
    monkeypatch.setattr(QInputDialog, "getText", lambda *_: (" keep build ", True))
    dialog._lock.click()
    vm.lock_worktree.assert_called_once_with(target, "keep build")
    vm.selected = vm.items[3]
    vm.state_changed.emit()
    assert dialog._lock.text() == "Unlock"
    dialog._lock.click()
    vm.unlock_worktree.assert_called_once_with(vm.selected)
    vm.selected = target
    vm.state_changed.emit()
    question = Mock(return_value=QMessageBox.StandardButton.No)
    monkeypatch.setattr(QMessageBox, "question", question)
    dialog._remove.click()
    vm.remove_worktree.assert_not_called()
    args = question.call_args.args
    assert args[-1] == QMessageBox.StandardButton.No
    assert target.path in args[2] and target.branch in args[2] and target.sha in args[2]
    question.return_value = QMessageBox.StandardButton.Yes
    dialog._remove.click()
    vm.remove_worktree.assert_called_once_with(target)


def test_add_cannot_be_redirected_to_a_new_inventory_during_confirmation(manager, monkeypatch):
    dialog, vm = manager

    def replace_inventory(_):
        vm.items = (vm.selected,)
        vm.state_changed.emit()
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(AddWorktreeDialog, "exec", replace_inventory)
    dialog._add.click()
    vm.add_worktree.assert_not_called()


def test_remove_does_not_follow_selection_changes_in_nested_event_loop(manager, monkeypatch):
    dialog, vm = manager

    def changed(*_):
        vm.selected = vm.items[0]
        vm.state_changed.emit()
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", changed)
    dialog._remove.click()
    vm.remove_worktree.assert_not_called()


def test_detached_removal_warns_that_the_commit_may_become_unreachable(manager, monkeypatch):
    dialog, vm = manager
    vm.selected = replace(vm.items[1], branch=None)
    vm.items = (vm.selected,)
    vm.state_changed.emit()
    question = Mock(return_value=QMessageBox.StandardButton.No)
    monkeypatch.setattr(QMessageBox, "question", question)
    dialog._remove.click()
    message = question.call_args.args[2]
    assert "Detached HEAD" in message and "unreachable" in message
    vm.remove_worktree.assert_not_called()


def test_busy_and_error_states_do_not_reenter_commands_or_emit_selection_changes(manager):
    dialog, vm = manager
    dialog._refresh.click()
    vm.refresh.assert_called_once_with()
    vm.busy = vm.mutating = True
    vm.state_changed.emit()
    assert dialog._progress.isVisible()
    for button in (dialog._refresh, dialog._open, dialog._lock, dialog._remove, dialog._add):
        assert not button.isEnabled()
    assert not dialog._tree.isEnabled() and not dialog._close.isEnabled()
    dialog.reject()
    assert dialog.isVisible()
    vm.busy = vm.mutating = False
    vm.error = "The worktree changed. Refresh and retry."
    vm.selected = vm.items[0]
    vm.state_changed.emit()
    assert vm.error == dialog._status.text()
    assert not dialog._progress.isVisible() and dialog._refresh.isEnabled()
    vm.select_worktree.assert_not_called()
    vm.select_file.assert_not_called()


def test_staged_and_unstaged_share_a_path_but_have_different_read_only_scopes(manager):
    dialog, vm = manager
    vm.files = WorktreeFile("file", True, "M"), WorktreeFile("file", False, "M")
    vm.selected_file = vm.files[0]
    vm.patch = "@@ -1 +1 @@\n-old\n+staged\n"
    vm.state_changed.emit()
    vm.select_file.assert_not_called()
    assert dialog._file_model.index(0, 0).data() == "Staged"
    assert dialog._file_model.index(1, 0).data() == "Unstaged"
    assert "+staged" in dialog._diff.toPlainText()
    assert dialog._diff.line_action_mode() is None
    assert not dialog._diff._toolbar.isVisible()
    assert not dialog._diff._selection_toolbar.isVisible()
    dialog._diff.set_split_enabled(True)
    dialog._files.setCurrentIndex(dialog._file_model.index(1, 1))
    vm.select_file.assert_called_once_with("file", False)
    vm.selected_file = vm.files[1]
    vm.patch_busy = True
    vm.state_changed.emit()
    assert dialog._progress.isVisible()
    assert not dialog._diff.toPlainText()
    vm.patch_busy = False
    vm.patch = "@@ -1 +1 @@\n-staged\n+unstaged\n"
    vm.state_changed.emit()
    assert "+unstaged" in dialog._diff.toPlainText()
    assert "Read only" in dialog._status.text()
    vm.select_file.assert_called_once_with("file", False)
    vm.selected = vm.items[2]
    vm.files = ()
    vm.selected_file = None
    vm.state_changed.emit()
    assert dialog._empty.isVisible() and "unavailable" in dialog._empty.text()
    assert not dialog._diff.toPlainText()
    assert dialog._file_model.rowCount() == 0


def test_missing_and_uninspected_records_are_never_labelled_clean(manager):
    dialog, vm = manager
    vm.items = tuple(
        replace(vm.items[1], **changes)
        for changes in (
            {"count": -1}, {"prunable": True}, {"operation": "merge"}, {"ignored": True},
        )
    )
    vm.selected = vm.items[0]
    vm.state_changed.emit()
    assert all(dialog._tree.topLevelItem(i).text(1) != "Clean" for i in range(4))


def _show_dialog(qtbot, manager, tmp_path):
    main = MainViewModel(async_enabled=False, config_path=tmp_path / "worktrees.json")
    main.set_repository(manager)
    main.stop_worktree_refresh()
    dialog = WorktreeDialog(main.worktrees)
    qtbot.addWidget(dialog)
    dialog.finished.connect(main.worktrees.close)
    main.worktrees.refresh()
    dialog.open()
    qtbot.waitExposed(dialog)
    assert not main.worktrees.error
    return main, dialog


def test_real_sibling_preview_keeps_both_indexes_and_working_files(
    qtbot, committed_repo, linked_worktree, tmp_path,
):
    sibling = Path(linked_worktree.path)
    (sibling / "hello.txt").write_bytes(b"staged\n")
    linked_worktree.stage_file("hello.txt")
    (sibling / "hello.txt").write_bytes(b"working\n")
    paths = [
        path for repo in (committed_repo, linked_worktree)
        for path in (Path(repo.repo.path) / "index", Path(repo.path) / "hello.txt")
    ]
    main, dialog = _show_dialog(qtbot, committed_repo, tmp_path)
    before = [p.read_bytes() for p in paths]
    vm = main.worktrees
    assert vm.selected.is_current and vm.selected.is_main
    assert not dialog._remove.isEnabled() and not dialog._open.isEnabled()
    tree = dialog._tree
    other = next(i for i, item in enumerate(vm.items) if not item.is_current)
    pos = tree.visualItemRect(tree.topLevelItem(other)).center()
    qtbot.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=pos)
    assert vm.selected.dirty and Path(vm.selected.path) == sibling
    assert not dialog._remove.isEnabled() and dialog._open.isEnabled()
    assert len(vm.files) == 2, vm.error
    for row, item in enumerate(vm.files):
        index = dialog._file_model.index(row, 1)
        pos = dialog._files.visualRect(index).center()
        qtbot.mouseClick(dialog._files.viewport(), Qt.MouseButton.LeftButton, pos=pos)
        assert item == vm.selected_file
        text = dialog._diff.toPlainText()
        if item.staged:
            assert "+staged" in text and "+working" not in text
        else:
            assert "-staged" in text and "+working" in text
    with qtbot.waitSignal(main.open_worktree_requested) as request:
        dialog._open.click()
    assert Path(request.args[0]) == sibling
    assert [p.read_bytes() for p in paths] == before
    assert not main.command_processor().can_undo
    dialog.reject()


def test_real_manager_add_lock_unlock_remove_keeps_branch(
    qtbot, committed_repo, tmp_path, monkeypatch,
):
    branch = "ui/create"
    sha = str(committed_repo.repo.head.target)
    committed_repo.repo.create_branch(branch, committed_repo.repo.head.peel())
    main, dialog = _show_dialog(qtbot, committed_repo, tmp_path)
    vm = main.worktrees
    target = tmp_path / "test checkout"

    def submit(form):
        form._path.setText(str(target))
        assert form.choice() == (str(target), branch, sha)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(AddWorktreeDialog, "exec", submit)
    dialog._add.click()
    assert target.is_dir() and Path(vm.selected.path) == target, vm.error
    assert vm.selected.clean and dialog._remove.isEnabled()
    monkeypatch.setattr(QInputDialog, "getText", lambda *_: ("saved for review", True))
    dialog._lock.click()
    assert vm.selected.locked and "saved for review" in dialog._restriction.text(), vm.error
    assert not dialog._remove.isEnabled()
    dialog._lock.click()
    assert not vm.selected.locked and dialog._remove.isEnabled(), vm.error
    vm.set_open_paths([str(target)])
    assert not dialog._remove.isEnabled()
    assert "tab" in dialog._restriction.text().lower()
    vm.set_open_paths([])
    vm.set_terminal_active(True)
    assert not dialog._remove.isEnabled()
    vm.set_terminal_active(False)
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    dialog._remove.click()
    assert not target.exists(), vm.error
    assert str(committed_repo.repo.branches.local[branch].target) == sha
    assert len(main.command_processor().undo_stack_snapshot()) == 4
    dialog.reject()
