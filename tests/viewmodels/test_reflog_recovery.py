"""Reflog branches share the existing command processor and pinned Redo."""
from pathlib import Path

import pytest
from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.core.sha256_repository import _git
from src.viewmodels.commands import CommandProcessor, CreateBranchCommand
from src.viewmodels.reflog_commands import RecoverBranchCommand


def _git_at(repo, *args):
    return _git(repo.path, ["-c", "user.name=Tester", "-c", "user.email=t@example.org",
                            *args]).decode().strip()


def _branch(repo, name="saved"):
    return _git_at(repo, "show-ref", "--hash", "--verify", f"refs/heads/{name}")


@pytest.mark.parametrize("logging_enabled", [True, False])
def test_pinned_redo_preserves_history_and_never_switches_branch(
    qapp, committed_repo, logging_enabled,
):
    repo = committed_repo
    repo.repo.config["core.logAllRefUpdates"] = logging_enabled
    proc = CommandProcessor()
    previous = CreateBranchCommand(repo, "previous")
    proc.execute(previous)
    original = repo.head_info()[0]
    moved = str(repo.repo.head.peel().parents[0].id)
    _git_at(repo, "reset", "--mixed", moved)
    cmd = RecoverBranchCommand(repo, "saved", original)
    assert isinstance(cmd, CreateBranchCommand)
    assert cmd.branch_name == "saved" and cmd.sha == original
    proc.execute(cmd)
    assert _branch(repo) == original and repo.head_info() == (moved, "main")
    assert Path(repo.repo.path, "logs", "refs", "heads", "saved").exists() == logging_enabled
    assert proc.undo() and not repo.repo.lookup_branch("saved")
    assert proc.peek_undo_command() is previous
    _git_at(repo, "switch", "--detach")
    assert proc.redo()
    assert _branch(repo) == original and repo.head_info()[0] == moved
    assert repo.repo.head_is_detached


def test_recovery_after_packing_uses_the_unchanged_branch_log(qapp, committed_repo):
    repo = committed_repo
    repo.repo.config["core.logAllRefUpdates"] = True
    proc = CommandProcessor()
    proc.execute(RecoverBranchCommand(repo, "saved", repo.head_info()[0]))
    _git_at(repo, "pack-refs", "--all")
    assert not Path(repo.repo.path, "refs", "heads", "saved").exists()
    assert proc.undo()
    assert not repo.repo.lookup_branch("saved")


@pytest.mark.parametrize("change", ["moved", "settings", "current", "linked", "symbolic",
                                    "recreated", "recreated-no-log"])
def test_unsafe_undo_preserves_new_owner_and_reports_error(
    qapp, committed_repo, linked_worktree, change,
):
    repo = committed_repo
    repo.repo.config["core.logAllRefUpdates"] = change != "recreated-no-log"
    proc = CommandProcessor()
    errors = []
    proc.error_occurred.connect(errors.append)
    sha = repo.head_info()[0]
    cmd = RecoverBranchCommand(repo, "saved", sha)
    proc.execute(cmd)
    if change == "moved":
        _git_at(repo, "update-ref", "refs/heads/saved", "HEAD~1")
    elif change == "settings":
        repo.repo.config["branch.saved.remote"] = "elsewhere"
    elif change == "current":
        _git_at(repo, "switch", "saved")
    elif change == "linked":
        _git_at(linked_worktree, "switch", "saved")
    elif change == "symbolic":
        _git_at(repo, "symbolic-ref", "refs/heads/saved", "refs/heads/main")
    else:
        _git_at(repo, "update-ref", "-d", "refs/heads/saved", sha)
        _git_at(repo, "branch", "saved", sha)
    before = repo.head_info(), linked_worktree.head_info(), _branch(repo)
    assert not proc.undo() and proc.peek_undo_command() is cmd
    assert errors and before == (repo.head_info(), linked_worktree.head_info(), _branch(repo))
    if change == "settings":
        assert repo.repo.config["branch.saved.remote"] == "elsewhere"
    if change == "symbolic":
        assert _git_at(repo, "symbolic-ref", "refs/heads/saved") == "refs/heads/main"


@pytest.mark.parametrize("redo", [False, True])
def test_unreachable_object_disappeared_before_worker_started(qapp, committed_repo, redo):
    repo = committed_repo
    sha = _git_at(repo, "commit-tree", "HEAD^{tree}", "-m", "unreferenced")
    cmd = RecoverBranchCommand(repo, "saved", sha)
    proc = CommandProcessor()
    if redo:
        proc.execute(cmd)
        assert proc.undo()
    # Keep the read-only Windows object intact, outside this fixture's object store.
    repo.release_handles()
    obj = Path(repo.repo.path, "objects", sha[:2], sha[2:])
    obj.rename(Path(repo.path).parent / "expired-object")
    if redo:
        assert not proc.redo() and proc.peek_redo_command() is cmd
    else:
        with pytest.raises(GitError, match="unavailable"):
            proc.execute(cmd)
        assert proc.peek_undo_command() is None
    assert not repo.repo.lookup_branch("saved")


def test_new_destination_exists_before_redo(qapp, committed_repo):
    repo = committed_repo
    proc = CommandProcessor()
    cmd = RecoverBranchCommand(repo, "saved", repo.head_info()[0])
    proc.execute(cmd)
    assert proc.undo()
    _git_at(repo, "branch", "saved", "HEAD~1")
    new_tip = _branch(repo)
    assert not proc.redo()
    assert _branch(repo) == new_tip and proc.peek_redo_command() is cmd


def test_sha256_undo_redo_and_failed_recovery_are_independent(qapp, repo256):
    repo = RepositoryManager(str(repo256))
    try:
        _git_at(repo, "commit", "--allow-empty", "-m", "init")
        sha = repo.head_info()[0]
        proc = CommandProcessor()
        cmd = RecoverBranchCommand(repo, "saved", sha)
        proc.execute(cmd)
        with pytest.raises(GitError):
            proc.execute(RecoverBranchCommand(repo, "saved", sha))
        assert proc.peek_undo_command() is cmd
        assert proc.undo() and proc.redo()
        assert _branch(repo) == sha
    finally:
        repo.close()
