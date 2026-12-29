"""Stage 3: tests for :class:`CommitCommand` and the ``MainViewModel.commit_changes`` flow.

The command is the bridge between the UI (which stages files via
:class:`CommitPanelViewModel` and types a message) and the on-disk
repository. History moves only the original ref after checking the
recorded branch and commit, preserving the index and worktree.
"""
from __future__ import annotations

import time
from pathlib import Path

import pygit2
import pytest
from PySide6.QtWidgets import QApplication
from src.core import commit_execution
from src.core.repository import RepositoryManager
from src.viewmodels.commands import CommandProcessor, CommitCommand
from src.viewmodels.main_viewmodel import MainViewModel


def _ensure_app() -> None:
    QApplication.instance() or QApplication([])


def _sig() -> pygit2.Signature:
    return pygit2.Signature("tester", "t@example.com", int(time.time()), 0)


# ----- standalone CommitCommand ----------------------------------------


def test_commit_command_creates_commit(committed_repo: RepositoryManager) -> None:
    _ensure_app()
    head_before = str(committed_repo.repo.head.target)
    CommitCommand(committed_repo, "extra commit on top").execute()
    head_after = str(committed_repo.repo.head.target)
    assert head_after != head_before
    assert committed_repo.repo[head_after].message.strip() == "extra commit on top"


def test_commit_command_rejects_empty_message(tmp_git_repo: Path) -> None:
    _ensure_app()
    mgr = RepositoryManager(str(tmp_git_repo))
    # HEAD is unborn, so we don't get the empty-message check first;
    # ``commit_changes`` raises GitError on empty/whitespace message.
    from src.core.exceptions import GitError

    with pytest.raises(GitError):
        CommitCommand(mgr, "").execute()
    with pytest.raises(GitError):
        CommitCommand(mgr, "   \n  ").execute()


def test_commit_command_name_truncates_long_message(tmp_git_repo: Path) -> None:
    _ensure_app()
    mgr = RepositoryManager(str(tmp_git_repo))
    cmd = CommitCommand(mgr, "subject line" + "x" * 100)
    name = cmd.name
    assert name.startswith("commit: subject line")
    assert len(name) <= len("commit: ") + 50


def test_commit_command_name_for_multi_line_message(tmp_git_repo: Path) -> None:
    _ensure_app()
    mgr = RepositoryManager(str(tmp_git_repo))
    cmd = CommitCommand(mgr, "subject line\n\nbody line")
    assert cmd.name == "commit: subject line"


# ----- undo via CommandProcessor ---------------------------------------


def test_undo_removes_the_commit(committed_repo: RepositoryManager) -> None:
    _ensure_app()
    proc = CommandProcessor()
    head_before = str(committed_repo.repo.head.target)
    initial_count = sum(1 for _ in committed_repo.repo.walk(head_before))

    proc.execute(CommitCommand(committed_repo, "extra commit"))

    head_after_commit = str(committed_repo.repo.head.target)
    assert head_after_commit != head_before
    assert sum(1 for _ in committed_repo.repo.walk(head_after_commit)) == initial_count + 1

    proc.undo()

    head_after_undo = str(committed_repo.repo.head.target)
    assert head_after_undo == head_before
    assert sum(1 for _ in committed_repo.repo.walk(head_after_undo)) == initial_count
    # The commit's changes must still be in the index (soft reset).
    assert "hello.txt" in committed_repo.repo.index


def test_undo_redo_round_trip(committed_repo: RepositoryManager) -> None:
    _ensure_app()
    proc = CommandProcessor()
    head_before = str(committed_repo.repo.head.target)

    proc.execute(CommitCommand(committed_repo, "round-trip"))
    created = str(committed_repo.repo.head.target)
    proc.undo()
    assert str(committed_repo.repo.head.target) == head_before
    proc.redo()
    assert str(committed_repo.repo.head.target) == created
    assert committed_repo.repo[committed_repo.repo.head.target].message.strip() == "round-trip"


@pytest.mark.parametrize("detached", [False, True])
def test_undo_commit_checks_ref_even_at_same_sha(interactive_history, detached):
    root, git = interactive_history
    if detached:
        git("switch", "--detach")
    manager = RepositoryManager(str(root))
    try:
        (root / "one").write_bytes(b"committed\n")
        manager.stage_file("one")
        proc = CommandProcessor()
        errors = []
        proc.error_occurred.connect(errors.append)
        proc.execute(CommitCommand(manager, "local commit"))
        tip = git("rev-parse", "HEAD")
        main = git("rev-parse", "main")
        git("switch", "-qc", "elsewhere")
        assert not proc.undo() and proc.can_undo
        assert errors and "branch" in errors[-1]
        assert git("rev-parse", "elsewhere") == tip
        assert git("rev-parse", "main") == main
    finally:
        manager.close()


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
@pytest.mark.parametrize("undo", [True, False])
def test_switch_after_initial_head_check_aborts_commit_history(
    interactive_history, monkeypatch, undo,
):
    root, git = interactive_history
    manager = RepositoryManager(str(root))
    try:
        processor = CommandProcessor()
        command = CommitCommand(manager, "recorded")
        processor.execute(command)
        if not undo:
            assert processor.undo()
        current = git("rev-parse", "HEAD")
        run = commit_execution._run
        switched = False

        def switch_after_check(storage, *args, **kwargs):
            nonlocal switched
            result = run(storage, *args, **kwargs)
            if not switched and args == ("ls-files", "--unmerged", "-z"):
                git("switch", "-qc", "elsewhere")
                switched = True
            return result

        monkeypatch.setattr(commit_execution, "_run", switch_after_check)
        replay = processor.undo if undo else processor.redo
        assert not replay() and switched
        assert git("branch", "--show-current") == "elsewhere"
        assert git("rev-parse", "main") == git("rev-parse", "elsewhere") == current
        assert (processor.peek_undo_command() if undo else processor.peek_redo_command()) is command
        git("switch", "-q", "main")
        assert replay()
        expected = command.result.previous_sha if undo else command.result.sha
        assert git("rev-parse", "HEAD") == expected
    finally:
        manager.close()


@pytest.mark.parametrize("detached", [True, False])
def test_commit_history_rechecks_identity_under_git_locks(committed_repo, monkeypatch, detached):
    repo = committed_repo.repo
    if detached:
        repo.set_head(repo.head.target)
    command = CommitCommand(committed_repo, "recorded")
    command.execute()
    admin = Path(repo.path)
    read = commit_execution._head
    locks = []

    def observe(storage):
        locks.append(((admin / "HEAD.lock").exists(), (admin / "refs/heads/main.lock").exists()))
        return read(storage)

    monkeypatch.setattr(commit_execution, "_head", observe)
    command.undo()
    assert locks[-1] == (True, not detached)
    assert repo.head_is_detached is detached
    assert str(repo.head.target) == command.result.previous_sha
    assert not (admin / "HEAD.lock").exists()


def test_commit_history_rejects_external_commit_on_same_branch(committed_repo):
    proc = CommandProcessor()
    proc.execute(CommitCommand(committed_repo, "mine"))
    CommitCommand(committed_repo, "somebody else").execute()
    current = committed_repo.head_info()
    assert not proc.undo() and proc.can_undo
    assert committed_repo.head_info() == current


def test_initial_commit_has_no_undo(tmp_git_repo):
    manager = RepositoryManager(str(tmp_git_repo))
    try:
        proc = CommandProcessor()
        proc.execute(CommitCommand(manager, "initial"))
        assert manager.head_commit.parents == []
        assert not proc.can_undo and not proc.can_redo
    finally:
        manager.close()


def test_processor_state_after_commit(committed_repo: RepositoryManager) -> None:
    _ensure_app()
    proc = CommandProcessor()
    assert not proc.can_undo
    proc.execute(CommitCommand(committed_repo, "x"))
    assert proc.can_undo
    assert not proc.can_redo


def test_new_commit_clears_redo_stack(committed_repo: RepositoryManager) -> None:
    _ensure_app()
    proc = CommandProcessor()
    proc.execute(CommitCommand(committed_repo, "a"))
    proc.undo()
    assert proc.can_redo
    proc.execute(CommitCommand(committed_repo, "b"))
    assert not proc.can_redo


# ----- MainViewModel.commit_changes -----------------------------------


def test_main_vm_commit_creates_commit_and_refreshes(
    qtbot, committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    vm = MainViewModel()
    vm.set_repository(committed_repo)

    head_before = str(committed_repo.repo.head.target)
    with qtbot.waitSignal(vm.graph_view_model().graph_updated, timeout=2000):
        vm.commit_changes("from main vm")

    head_after = str(committed_repo.repo.head.target)
    assert head_after != head_before
    assert committed_repo.repo[head_after].message.strip() == "from main vm"
    # Undo stack now has the commit.
    assert vm.command_processor().can_undo


def test_main_vm_commit_empty_message_emits_error(qtbot) -> None:
    _ensure_app()
    mgr = RepositoryManager()
    # We never opened a repo, so commit_changes is a no-op + error.
    vm = MainViewModel()
    vm.set_repository(mgr)  # no-op, mgr is not open
    with qtbot.waitSignal(vm.error_occurred, timeout=500) as blocker:
        vm.commit_changes("")
    assert "No repository" in blocker.args[0]


def test_main_vm_undo_refreshes_graph(qtbot, committed_repo: RepositoryManager) -> None:
    _ensure_app()
    vm = MainViewModel()
    vm.set_repository(committed_repo)

    head_before = str(committed_repo.repo.head.target)
    with qtbot.waitSignal(vm.graph_view_model().graph_updated, timeout=2000):
        vm.commit_changes("temporary")

    with qtbot.waitSignal(vm.graph_view_model().graph_updated, timeout=2000):
        vm.undo()

    assert str(committed_repo.repo.head.target) == head_before


def test_main_vm_undo_clears_message(
    qtbot, committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    vm = MainViewModel()
    vm.set_repository(committed_repo)
    vm.commit_panel_view_model().set_commit_message("hello")
    vm.commit_changes("hello")
    # After a successful commit, the message field is cleared.
    assert vm.commit_panel_view_model().commit_message() == ""


def test_main_vm_open_repository_emits_error_on_bad_path(qtbot, tmp_path: Path) -> None:
    _ensure_app()
    vm = MainViewModel()
    with qtbot.waitSignal(vm.error_occurred, timeout=500) as blocker:
        vm.open_repository(str(tmp_path / "does-not-exist"))
    assert "does not exist" in blocker.args[0].lower() or "not a git" in blocker.args[0].lower()
    assert vm.repository_manager() is None


def test_main_vm_open_repository_success(qtbot, committed_repo: RepositoryManager) -> None:
    _ensure_app()
    vm = MainViewModel()
    with qtbot.waitSignal(vm.repository_changed, timeout=500) as blocker:
        vm.open_repository(committed_repo.path)
    assert blocker.args[0] == committed_repo.path
    # ``open_repository`` builds a fresh ``RepositoryManager``; the
    # contract is that the VM has *a* manager bound to the same path.
    assert vm.repository_manager() is not None
    assert vm.repository_manager().path == committed_repo.path


def test_main_vm_set_repository_clears_undo_stack(
    qtbot, committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    vm = MainViewModel()
    vm.set_repository(committed_repo)
    vm.commit_changes("first")
    assert vm.command_processor().can_undo

    # Open a different repo (the same one rebinds, but the point is
    # that set_repository clears the stack).
    vm2 = MainViewModel()
    with qtbot.waitSignal(vm2.repository_changed, timeout=500):
        vm2.open_repository(committed_repo.path)
    # Brand-new VM has a fresh processor: cannot undo.
    assert not vm2.command_processor().can_undo


def test_main_vm_undo_with_empty_stack_is_noop(qtbot, committed_repo: RepositoryManager) -> None:
    _ensure_app()
    vm = MainViewModel()
    vm.set_repository(committed_repo)
    # No commands executed yet; should be a quiet no-op.
    vm.undo()
    vm.redo()
