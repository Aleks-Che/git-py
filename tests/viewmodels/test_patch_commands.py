"""Patch command ownership and resolution of interrupted mailbox imports."""
from threading import Event

import pytest
from src.core import patch_apply
from src.core.exceptions import GitError
from src.core.operations import abort_rebase, complete_rebase_continue
from src.core.patch_apply import check_patch
from src.core.patch_series import STATE_FILENAME, check_patch_series
from src.core.repository import RepositoryManager
from src.viewmodels.commands import ApplyPatchCommand, CreateBranchCommand, PatchSeriesCommand
from src.viewmodels.main_viewmodel import MainViewModel

PATCH = b"diff --git a/one b/one\n--- a/one\n+++ b/one\n@@ -1 +1 @@\n-modify one\n+patched\n"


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


@pytest.mark.parametrize("target", ["index", "worktree"])
@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_apply_targets_only_checked_side_with_reversible_history(qapp, interactive_history, target):
    root, git = interactive_history
    vm, errors = _session(root)
    check = check_patch(vm.repository_manager(), PATCH, target)
    before = git("rev-parse", "HEAD")
    assert vm.apply_patch(PATCH, check), errors
    history = vm.command_processor()
    assert isinstance(history.peek_undo_command(), ApplyPatchCommand)
    contents = "patched" if target == "worktree" else "modify one"
    staged = "patched" if target == "index" else "modify one"
    assert (root / "one").read_text().strip() == contents
    assert git("show", ":one") == staged
    (root / "later").write_bytes(b"keep")
    vm.undo()
    assert git("show", ":one") == "modify one"
    assert (root / "one").read_bytes() == b"modify one\n"
    vm.redo()
    assert (root / "one").read_text().strip() == contents
    assert git("show", ":one") == staged
    assert (root / "later").read_bytes() == b"keep"
    assert git("rev-parse", "HEAD") == before and not errors
    _close(vm)


def test_late_change_rejected_and_failed_undo_retains_entry(qapp, interactive_history):
    root, git = interactive_history
    vm, errors = _session(root)
    check = check_patch(vm.repository_manager(), PATCH, "worktree")
    assert not vm.apply_patch(PATCH.replace(b"+patched", b"+different"), check)
    assert errors and not vm.command_processor().can_undo
    assert vm.apply_patch(PATCH, check)
    current = vm.command_processor().peek_undo_command()
    (root / "one").write_bytes(b"more work\n")
    errors.clear()
    vm.undo()
    assert errors and vm.command_processor().peek_undo_command() is current
    assert (root / "one").read_bytes() == b"more work\n"
    assert git("show", ":one") == "modify one"
    _close(vm)


def test_patch_runs_on_private_handle_and_rejects_reentry(qtbot, interactive_history, monkeypatch):
    root, _ = interactive_history
    vm, errors = _session(root, background=True)
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=10000)
    check = check_patch(vm.repository_manager(), PATCH, "worktree")
    allow = Event()
    handles = []
    apply = patch_apply.apply_patch

    def slow(repo, data, check):
        handles.append(repo)
        assert allow.wait(10)
        return apply(repo, data, check)

    monkeypatch.setattr(patch_apply, "apply_patch", slow)
    try:
        assert vm.apply_patch(PATCH, check)
        qtbot.waitUntil(lambda: bool(handles))
        assert vm.patch_mutating and vm.is_busy() and handles[0] is not vm.repository_manager()
        assert not vm.apply_patch(PATCH, check)
        assert errors.pop()
    finally:
        allow.set()
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=20000)
    assert not vm.patch_mutating and not errors
    assert len(handles) == 1 and not handles[0].is_open
    assert vm.command_processor().can_undo
    _close(vm)


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_restart_on_multiple_letters_retain_author_and_exact_redo(qapp, patch_mailbox):
    root, git, mailbox = patch_mailbox
    vm, errors = _session(root)
    data = mailbox.read_bytes()
    plan = check_patch_series(vm.repository_manager(), data)
    assert plan.notice and plan.branch == "recipient"
    assert vm.start_patch_series(data, plan), errors
    assert vm.conflict_state()["patch_series"].step == 1
    assert not vm.command_processor().can_undo
    _close(vm)
    mailbox.unlink()
    vm, errors = _session(root)
    assert vm.conflict_state()["operation"] == "am"
    assert vm.resolve_conflict_bytes("one", b"first resolution\n"), errors
    assert vm.conflict_state()["patch_series"].step == 2, errors
    _close(vm)
    vm, errors = _session(root)
    (root / "two").write_bytes(b"second resolution\n")
    git("add", "two")
    vm.continue_operation()
    assert not errors and vm.conflict_state() is None
    assert not (root / ".git" / STATE_FILENAME).exists()
    assert git("log", "-2", "--format=%an %cn") == "Test Recipient\nTest Recipient"
    result = git("rev-parse", "HEAD")
    proc = vm.command_processor()
    assert isinstance(proc.peek_undo_command(), PatchSeriesCommand)
    assert len(proc.undo_stack_snapshot()) == 1
    vm.undo()
    assert git("rev-parse", "HEAD") == plan.original_sha and not errors
    vm.redo()
    assert git("rev-parse", "HEAD") == result
    assert (root / "one").read_bytes() == b"first resolution\n"
    assert (root / "two").read_bytes() == b"second resolution\n"
    assert not errors and not git("status", "--porcelain")
    _close(vm)


def test_corrupt_series_cannot_fall_back_to_rebase_or_destroy_history(qapp, patch_mailbox):
    root, git, mailbox = patch_mailbox
    vm, errors = _session(root)
    data = mailbox.read_bytes()
    proc, repo = vm.command_processor(), vm.repository_manager()
    proc.execute(CreateBranchCommand(repo, "prior"))
    proc.execute(CreateBranchCommand(repo, "later"))
    assert proc.undo()
    history = proc.undo_stack_snapshot(), proc.redo_stack_snapshot()
    plan = check_patch_series(repo, data)
    assert vm.start_patch_series(data, plan), errors
    assert proc.sequence_active and not proc.undo() and not proc.redo()
    assert vm.resolve_conflict_bytes("one", b"first resolution\n")
    assert vm.conflict_state()["patch_series"].step == 2
    marker = root / ".git" / STATE_FILENAME
    saved = marker.read_bytes()
    marker.write_bytes(b"{}")
    vm.refresh_state()
    assert vm.conflict_state()["patch_series_error"]
    assert not vm.resolve_conflict_bytes("two", b"do not stage")
    vm.abort_patch_series()
    assert marker.is_file() and errors
    for operation in (complete_rebase_continue, abort_rebase):
        with pytest.raises(GitError, match="patch series"):
            operation(repo)
    marker.write_bytes(saved)
    vm.refresh_state()
    errors.clear()
    vm.abort_patch_series()
    assert not vm.conflict_state() and not errors
    assert git("rev-parse", "HEAD") == plan.original_sha
    assert not git("status", "--porcelain")
    assert (proc.undo_stack_snapshot(), proc.redo_stack_snapshot()) == history
    _close(vm)
