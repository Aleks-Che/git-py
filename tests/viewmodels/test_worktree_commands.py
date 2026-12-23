"""Use the real history processor and repositories to test command conflicts."""
from pathlib import Path

import pytest
from src.core.exceptions import GitError
from src.core.worktree_inventory import list_worktrees
from src.core.worktree_operations import lock_worktree, unlock_worktree
from src.viewmodels.commands import CommandProcessor
from src.viewmodels.worktree_commands import (
    AddWorktreeCommand,
    LockWorktreeCommand,
    RemoveWorktreeCommand,
    UnlockWorktreeCommand,
)


@pytest.fixture
def history(qapp, committed_repo, tmp_path):
    repo = committed_repo
    repo.repo.create_branch("topic", repo.repo.head.peel())
    proc = CommandProcessor()
    add = AddWorktreeCommand(repo, str(tmp_path / "topic"), "topic", str(repo.repo.head.target))
    proc.execute(add)
    return repo, proc, add


def _entry(repo):
    return list_worktrees(repo, inspect=False)[1]


def test_whole_sequence_undo_and_redo_across_recreated_directories(history):
    repo, proc, add = history
    lock = LockWorktreeCommand(repo, add.result, "portable drive")
    proc.execute(lock)
    unlock = UnlockWorktreeCommand(repo, lock.result)
    proc.execute(unlock)
    remove = RemoveWorktreeCommand(repo, unlock.result)
    proc.execute(remove)
    assert not Path(add.path).exists()
    assert remove.removes_path() and remove.removes_path("redo") and not remove.removes_path("undo")
    assert not add.removes_path() and add.removes_path("undo")
    assert not lock.removes_path("undo") and not unlock.removes_path()

    assert proc.undo() and _entry(repo).sha == add.result.sha
    assert proc.undo() and _entry(repo).lock_reason == "portable drive"
    assert proc.undo() and not _entry(repo).locked
    assert proc.undo() and not Path(add.path).exists()
    assert proc.peek_undo_command() is None

    assert proc.redo() and _entry(repo).branch == "topic"
    assert proc.redo() and _entry(repo).lock_reason == "portable drive"
    assert proc.redo() and not _entry(repo).locked
    assert proc.redo() and not Path(add.path).exists()
    assert proc.peek_redo_command() is None


def test_dirty_add_undo_and_occupied_redo_keep_command(history):
    _, proc, add = history
    disk = Path(add.path, "new.txt")
    disk.write_bytes(b"keep")
    assert not proc.undo()
    assert proc.peek_undo_command() is add and disk.read_bytes() == b"keep"
    disk.unlink()
    assert proc.undo()
    disk.parent.mkdir()
    assert not proc.redo()
    assert proc.peek_redo_command() is add and disk.parent.exists()


@pytest.mark.parametrize("change", ["branch", "path"])
def test_recreate_only_at_original_sha_in_free_path(history, change):
    repo, proc, add = history
    remove = RemoveWorktreeCommand(repo, add.result)
    proc.execute(remove)
    target = Path(add.path)
    if change == "branch":
        repo.repo.branches.local["topic"].set_target(repo.repo.head.peel().parents[0].id)
    else:
        target.mkdir()
    errors = []
    proc.error_occurred.connect(errors.append)
    assert not proc.undo()
    assert proc.peek_undo_command() is remove and errors
    assert target.exists() == (change == "path")
    assert len(list_worktrees(repo, inspect=False)) == 1


def test_external_lock_conflict_is_retryable(history):
    repo, proc, add = history
    lock = LockWorktreeCommand(repo, add.result, "original")
    proc.execute(lock)
    unlocked = unlock_worktree(repo, lock.result)
    lock_worktree(repo, unlocked, "another program")
    assert not proc.undo()
    assert proc.peek_undo_command() is lock and _entry(repo).lock_reason == "another program"


def test_invalid_add_does_not_enter_history(history):
    repo, proc, add = history
    duplicate = AddWorktreeCommand(repo, add.path + "-other", "topic", add.result.sha)
    with pytest.raises(GitError):
        proc.execute(duplicate)
    assert proc.peek_undo_command() is add


def test_detached_undo_preserves_commit_even_after_main_moved(qapp, committed_repo, tmp_path):
    repo = committed_repo
    proc = CommandProcessor()
    sha = str(repo.repo.head.target)
    add = AddWorktreeCommand(repo, str(tmp_path / "detached"), None, sha)
    proc.execute(add)
    proc.execute(RemoveWorktreeCommand(repo, add.result))
    repo.repo.branches.local["main"].set_target(repo.repo.head.peel().parents[0].id)
    assert proc.undo()
    restored = _entry(repo)
    assert restored.sha == sha and restored.detached
