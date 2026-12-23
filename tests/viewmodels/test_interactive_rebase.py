"""Interactive history ownership across command boundaries and application sessions."""
from dataclasses import replace
from threading import Event

import pytest
from src.core.exceptions import GitError
from src.core.interactive_rebase import STATE_FILENAME
from src.core.operations import abort_rebase, complete_rebase_continue
from src.core.rebase_plan import read_rebase_plan
from src.core.repository import RepositoryManager
from src.utils.config import normalize_config
from src.viewmodels import interactive_rebase_command
from src.viewmodels.commands import CreateBranchCommand, InteractiveRebaseCommand
from src.viewmodels.main_viewmodel import MainViewModel


def _session(root, *, background=False):
    vm = MainViewModel(config_path=root.parent / "config.json", async_enabled=background,
                       auto_fetch_enabled=False)
    vm.set_repository(RepositoryManager(str(root)))
    vm.stop_worktree_refresh()
    errors = []
    vm.error_occurred.connect(errors.append)
    return vm, errors


def _close(vm):
    repo = vm.repository_manager()
    vm.set_repository(None)
    repo.close()


def _plan(vm):
    plan = read_rebase_plan(vm.repository_manager())
    first, second, third = plan.steps
    return replace(plan, steps=(
        replace(first, action="drop"),
        replace(second, action="reword", new_message="First manual change\n\nBody"),
        third,
    ))


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_two_conflicts_across_restarts_one_undo_exact_redo(qapp, interactive_history):
    root, git = interactive_history
    vm, errors = _session(root)
    plan = _plan(vm)
    proc = vm.command_processor()
    prior = CreateBranchCommand(vm.repository_manager(), "previous")
    proc.execute(prior)
    assert vm.start_interactive_rebase(plan), errors
    assert vm.conflict_state()["interactive_rebase"].step == 2, errors
    assert not proc.can_undo and not proc.undo() and proc.peek_undo_command() is prior
    vm.undo()
    assert git("branch", "--list", "previous")
    assert not vm.start_interactive_rebase(plan)
    assert not errors[:-1]
    vm.rebase_branch("previous")
    assert vm.conflict_state()["interactive_rebase"].plan == plan
    _close(vm)

    vm, errors = _session(root)
    assert vm.conflict_state()["conflicting_paths"] == ["one"]
    editor = vm.conflict_editor("one")
    assert editor.snapshot.ours == b"initial\n" and editor.snapshot.theirs == b"modify one\n"
    hook = root / ".git" / "hooks" / "post-index-change"
    hook.parent.mkdir(exist_ok=True)
    hook.write_bytes(b"#!/bin/sh\necho changed > .git/hook-ran\n")
    hook.chmod(0o755)
    assert vm.resolve_conflict_bytes("one", b"first resolution\n", snapshot=editor.snapshot)
    assert not (root / ".git" / "hook-ran").exists()
    hook.unlink()
    assert vm.conflict_state()["interactive_rebase"].step == 3, errors
    assert not vm.has_conflict_editor(editor)
    assert not vm.command_processor().undo_stack_snapshot()
    assert not errors
    _close(vm)

    vm, errors = _session(root)
    assert vm.conflict_state()["conflicting_paths"] == ["two"]
    (root / "two").write_bytes(b"second resolution\n")
    git("add", "two")
    vm.continue_operation()
    assert not errors and vm.conflict_state() is None
    assert not (root / ".git" / STATE_FILENAME).exists()
    assert git("log", "-1", "--format=%B", "HEAD~1") == "First manual change\n\nBody"
    proc = vm.command_processor()
    assert len(proc.undo_stack_snapshot()) == 1
    cmd = proc.peek_undo_command()
    assert isinstance(cmd, InteractiveRebaseCommand)
    result = git("rev-parse", "HEAD")
    assert cmd.result_sha == result != plan.original_sha and cmd.plan == plan
    assert git("branch", "--show-current") == "main"
    assert not git("status", "--porcelain")
    vm.undo()
    assert git("rev-parse", "HEAD") == plan.original_sha, errors
    assert not proc.can_undo and proc.can_redo
    assert (root / "one").read_bytes() == b"modify one\n"
    vm.redo()
    assert git("rev-parse", "HEAD") == result, errors
    assert (root / "one").read_bytes() == b"first resolution\n"
    assert (root / "two").read_bytes() == b"second resolution\n"
    assert not git("status", "--porcelain") and not errors
    _close(vm)


def test_abort_restores_previous_undo_and_redo_even_after_partial_resolution(
    qapp, interactive_history,
):
    root, git = interactive_history
    vm, errors = _session(root)
    proc, repo = vm.command_processor(), vm.repository_manager()
    proc.execute(CreateBranchCommand(repo, "prior"))
    proc.execute(CreateBranchCommand(repo, "next"))
    assert proc.undo()
    previous = proc.undo_stack_snapshot(), proc.redo_stack_snapshot()
    plan = _plan(vm)
    assert vm.start_interactive_rebase(plan)
    assert not proc.can_undo and not proc.can_redo and not proc.redo()
    vm.continue_operation()
    assert len(errors) == 1 and "resolution" in errors.pop()
    vm.resolve_conflict("one", "manually resolved\n")
    assert vm.conflict_state()["interactive_rebase"].step == 3
    vm.abort_rebase()
    assert not errors and vm.conflict_state() is None
    assert (proc.undo_stack_snapshot(), proc.redo_stack_snapshot()) == previous
    assert proc.can_undo and proc.can_redo
    assert git("rev-parse", "HEAD") == plan.original_sha
    assert git("branch", "--show-current") == "main"
    assert not git("status", "--porcelain")
    _close(vm)


def test_broken_metadata_never_falls_back_to_unchecked_continue(qapp, interactive_history):
    root, git = interactive_history
    vm, errors = _session(root)
    assert vm.start_interactive_rebase(_plan(vm)), errors
    marker = root / ".git" / STATE_FILENAME
    original = marker.read_bytes()
    draft = vm.conflict_editor("one").snapshot
    before_index = git("ls-files", "-u")
    marker.write_bytes(b"{}")
    assert not vm.resolve_conflict_bytes("one", b"stale", snapshot=draft)
    assert (root / "one").read_bytes() == draft.worktree
    assert git("ls-files", "-u") == before_index
    _close(vm)
    vm, errors = _session(root)
    assert vm.conflict_state()["interactive_rebase_error"]
    assert vm.command_processor().interactive_rebase_active
    before = git("rev-parse", "HEAD")
    assert not vm.resolve_conflict_bytes("one", b"forbidden")
    for operation in (complete_rebase_continue, abort_rebase):
        with pytest.raises(GitError, match="interactive rebase"):
            operation(vm.repository_manager())
    vm.abort_rebase()
    assert errors and before == git("rev-parse", "HEAD") and marker.is_file()
    marker.write_bytes(original)
    vm.refresh_state()
    assert vm.conflict_state()["interactive_rebase"].step == 2
    vm.abort_rebase()
    assert not vm.conflict_state()
    _close(vm)


@pytest.mark.parametrize("side", ["undo", "redo"])
def test_external_head_move_refuses_history_and_preserves_command(qapp, interactive_history, side):
    root, git = interactive_history
    vm, errors = _session(root)
    plan = read_rebase_plan(vm.repository_manager(), count=1)
    plan = replace(plan, steps=(replace(plan.steps[0], action="reword", new_message="new"),))
    assert vm.start_interactive_rebase(plan), errors
    proc = vm.command_processor()
    if side == "redo":
        vm.undo()
    top = proc.peek_undo_command if side == "undo" else proc.peek_redo_command
    command = top()
    assert command is not None
    git("commit", "--allow-empty", "-m", "external")
    external = git("rev-parse", "HEAD")
    getattr(vm, side)()
    assert errors and top() is command and git("rev-parse", "HEAD") == external
    assert not git("status", "--porcelain")
    _close(vm)


def test_busy_guard_and_private_worker_handle(qtbot, interactive_history, monkeypatch):
    root, git = interactive_history
    vm, errors = _session(root, background=True)
    plan = _plan(vm)
    start = interactive_rebase_command.start_interactive_rebase
    seen = []
    release = Event()

    def slow(repo, plan):
        seen.append(repo)
        assert release.wait(10)
        return start(repo, plan)

    monkeypatch.setattr(interactive_rebase_command, "start_interactive_rebase", slow)
    assert vm.start_interactive_rebase(plan)
    try:
        qtbot.waitUntil(lambda: len(seen) == 1)
        assert vm.is_busy() and vm.interactive_rebase_mutating
        assert seen[0] is not vm.repository_manager()
        assert not vm.start_interactive_rebase(plan)
        vm.abort_rebase()
        vm.set_repository(None)
        assert vm.repository_manager() is not None and len(errors) == 3
        errors.clear()
    finally:
        release.set()
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=20000)
    assert len(seen) == 1 and not seen[0].is_open and not vm.interactive_rebase_mutating
    assert vm.conflict_state()["interactive_rebase"].step == 2, errors
    vm.abort_rebase()
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=20000)
    assert vm.conflict_state() is None and not errors
    assert git("rev-parse", "HEAD") == plan.original_sha
    _close(vm)


def test_count_and_window_size_bounds():
    config = normalize_config({
        "interactive_rebase_count": -1, "interactive_rebase_window_size": [None],
    })
    assert 1 <= config["interactive_rebase_count"] <= 500
    assert config["interactive_rebase_window_size"] == [980, 600]
