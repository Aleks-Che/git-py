"""Tests for the stash ``GitCommand`` subclasses.

Each stash operation (``push`` / ``pop`` / ``apply`` / ``drop``) is
exercised for happy path + undo + a representative failure mode.
:func:`src.core.operations.stash_push` returns ``None`` when there is
nothing to stash — that no-op path is *not* pushed onto the undo
stack, and the command's undo is also a no-op.

The :class:`StashDropCommand` and :class:`StashPopCommand` undo paths
shell out to ``git stash store`` to put the entry back.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pygit2
import pytest
from PySide6.QtWidgets import QApplication
from src.core import operations
from src.core.exceptions import GitError, MergeConflictError
from src.core.operations import stash_oid_at, stash_push
from src.core.repository import RepositoryManager
from src.viewmodels.commands import (
    CommandProcessor,
    StashApplyCommand,
    StashDropCommand,
    StashPopCommand,
    StashPushCommand,
)


def _ensure_app() -> None:
    QApplication.instance() or QApplication([])


def _make_dirty(repo: RepositoryManager) -> None:
    """Write a known line into ``hello.txt`` so the worktree is dirty."""
    assert repo.path is not None
    (Path(repo.path) / "hello.txt").write_text("wip line\n")


def _commit_file(repo: RepositoryManager, path: str, content: str) -> None:
    """Add one tracked file to HEAD so tests can keep unrelated dirty state."""
    assert repo.path is not None
    (Path(repo.path) / path).write_text(content)
    repo.repo.index.add(path)
    repo.repo.index.write()
    tree = repo.repo.index.write_tree()
    signature = pygit2.Signature("tester", "tester@example.com", 0, 0)
    repo.repo.create_commit(
        "HEAD",
        signature,
        signature,
        f"add {path}",
        tree,
        [repo.repo.head.target],
    )


def _git(repo, *args):
    repo.release_handles()
    return subprocess.run(
        ["git", "-C", repo.path, "-c", "user.name=Tester",
         "-c", "user.email=t@example.com", *args],
        capture_output=True, check=True, timeout=15,
    ).stdout


def _stashes(repo):
    return [s.sha for s in repo.stash_list]


@pytest.mark.parametrize("command", [StashApplyCommand, StashPopCommand])
def test_undo_stash_keeps_subsequent_index_and_worktree(committed_repo, command):
    repo = committed_repo
    root = Path(repo.path)
    _commit_file(repo, "a.txt", "a before\n")
    file = root / "hello.txt"
    file.write_bytes(b"stashed\n")
    (root / "a.txt").write_bytes(b"a stashed\n")
    assert stash_push(repo, "review")
    processor = CommandProcessor()
    processor.execute(command(repo))
    before = _stashes(repo)
    file.write_bytes(b"subsequent staging\n")
    _git(repo, "add", "hello.txt")
    file.write_bytes(b"subsequent edit\n")
    assert not processor.undo()
    assert _git(repo, "show", ":hello.txt") == b"subsequent staging\n"
    assert file.read_bytes() == b"subsequent edit\n"
    assert (root / "a.txt").read_bytes() == b"a stashed\n"
    assert processor.can_undo and not processor.can_redo
    assert _stashes(repo) == before


@pytest.mark.parametrize("change", ["mode", "index", "deleted", "branch", "stash"])
def test_stash_undo_validates_independent_changes(committed_repo, change):
    repo = committed_repo
    root = Path(repo.path)
    _make_dirty(repo)
    assert stash_push(repo)
    processor = CommandProcessor()
    processor.execute(StashApplyCommand(repo))
    if change == "index":
        _git(repo, "add", "hello.txt")
    elif change == "mode":
        blob = _git(repo, "rev-parse", ":hello.txt").decode().strip()
        _git(repo, "update-index", "--cacheinfo", f"100755,{blob},hello.txt")
    elif change == "deleted":
        (root / "hello.txt").unlink()
    elif change == "branch":
        _git(repo, "switch", "-c", "same-tip")
    else:
        operations.stash_drop(repo)
    before = _git(repo, "ls-files", "--stage")
    assert not processor.undo()
    assert processor.can_undo and not processor.can_redo
    assert _git(repo, "ls-files", "--stage") == before
    if change == "deleted":
        assert not (root / "hello.txt").exists()
    else:
        assert (root / "hello.txt").read_text() == "wip line\n"


@pytest.mark.parametrize("command", [StashApplyCommand, StashPopCommand])
def test_stash_conflict_keeps_entry_and_unmerged_index(committed_repo, command):
    repo = committed_repo
    _make_dirty(repo)
    oid = stash_push(repo)
    _commit_file(repo, "hello.txt", "diverged\n")
    processor = CommandProcessor()
    with pytest.raises(MergeConflictError):
        processor.execute(command(repo))
    assert _stashes(repo) == [oid]
    assert _git(repo, "ls-files", "--unmerged")
    assert not processor.can_undo and not processor.can_redo


@pytest.mark.parametrize("removed", [False, True])
def test_pop_keeps_archive_or_applied_files_on_drop_error(committed_repo, monkeypatch, removed):
    repo = committed_repo
    _make_dirty(repo)
    oid = stash_push(repo)
    processor = CommandProcessor()
    drop = operations.stash_drop

    def fail_drop(*args):
        if removed:
            drop(*args)
        raise GitError("could not drop stash")

    monkeypatch.setattr(operations, "stash_drop", fail_drop)
    with pytest.raises(GitError, match="could not drop stash"):
        processor.execute(StashPopCommand(repo))
    assert not processor.can_undo and not processor.can_redo
    if removed:
        assert not _stashes(repo)
        assert (Path(repo.path) / "hello.txt").read_text() == "wip line\n"
    else:
        assert _stashes(repo) == [oid]
        assert not _git(repo, "status", "--porcelain")


def test_undo_pop_rolls_back_partial_restore_and_can_retry(committed_repo, monkeypatch):
    from src.core import discard

    repo = committed_repo
    root = Path(repo.path)
    _commit_file(repo, "second.txt", "base\n")
    _make_dirty(repo)
    (root / "second.txt").write_bytes(b"stashed\n")
    oid = stash_push(repo)
    processor = CommandProcessor()
    processor.execute(StashPopCommand(repo))
    before = _git(repo, "ls-files", "--stage")
    publish = discard._publish
    attempts = 0

    def fail_second(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise OSError("second file locked")
        return publish(*args, **kwargs)

    monkeypatch.setattr(discard, "_publish", fail_second)
    assert not processor.undo()
    assert processor.can_undo and not processor.can_redo
    assert _stashes(repo) == []
    assert _git(repo, "ls-files", "--stage") == before
    assert (root / "second.txt").read_bytes() == b"stashed\n"
    assert (root / "hello.txt").read_text() == "wip line\n"
    assert processor.undo()
    assert _stashes(repo) == [oid]
    assert not _git(repo, "status", "--porcelain")
    (root / "foreign").write_bytes(b"new entry")
    inserted = stash_push(repo, "foreign")
    assert processor.redo()
    assert _stashes(repo) == [inserted]
    assert (root / "hello.txt").read_text() == "wip line\n"


@pytest.mark.parametrize("extra", ["none", "inserted", "missing", "ambiguous"])
def test_redo_drop_targets_the_same_stash(committed_repo, extra):
    repo = committed_repo
    path = Path(repo.path) / "hello.txt"
    path.write_bytes(b"first\n")
    drop = stash_push(repo, "first")
    path.write_bytes(b"second\n")
    keep = stash_push(repo, "second")
    processor = CommandProcessor()
    processor.execute(StashDropCommand(repo, 1))
    assert _stashes(repo) == [keep]
    assert processor.undo()
    assert _stashes(repo) == [drop, keep]
    if extra == "missing":
        operations.stash_drop(repo)
    elif extra in ("inserted", "ambiguous"):
        path.write_bytes(b"inserted\n")
        assert stash_push(repo, "third")
        if extra == "ambiguous":
            operations.restore_stash(repo, drop, "duplicate")
    before = _stashes(repo)
    if extra in ("missing", "ambiguous"):
        assert not processor.redo()
        assert _stashes(repo) == before
        assert processor.can_redo and not processor.can_undo
    else:
        assert processor.redo()
        assert _stashes(repo) == [s for s in before if s != drop]
        assert processor.can_undo and not processor.can_redo


@pytest.mark.parametrize("command", [StashDropCommand, StashPopCommand])
def test_failed_stash_store_keeps_undo_and_files(committed_repo, command, monkeypatch):
    repo = committed_repo
    _make_dirty(repo)
    assert stash_push(repo)
    processor = CommandProcessor()
    processor.execute(command(repo))
    before = (Path(repo.path) / "hello.txt").read_bytes()
    errors = []
    processor.error_occurred.connect(errors.append)

    def fail_restore(*args):
        raise GitError("failed to restore")

    monkeypatch.setattr(operations, "restore_stash", fail_restore)
    assert not processor.undo()
    assert errors == ["failed to restore"]
    assert processor.can_undo and not processor.can_redo
    assert _stashes(repo) == []
    assert (Path(repo.path) / "hello.txt").read_bytes() == before


# ----- StashPushCommand -------------------------------------------------


def test_stash_push_command_executes_and_pushes(committed_repo: RepositoryManager) -> None:
    _ensure_app()
    _make_dirty(committed_repo)
    proc = CommandProcessor()
    cmd = StashPushCommand(committed_repo, "cmd-test")
    proc.execute(cmd)
    assert len(committed_repo.stash_list) == 1
    assert committed_repo.stash_list[0].message.endswith("cmd-test")
    assert proc.can_undo


def test_stash_push_command_undo_drops_pushed_entry(
    committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    _make_dirty(committed_repo)
    proc = CommandProcessor()
    proc.execute(StashPushCommand(committed_repo, "undo me"))
    assert len(committed_repo.stash_list) == 1
    proc.undo()
    assert committed_repo.stash_list == []
    assert not proc.can_undo
    # With no intervening stash, Undo also reapplies the command's changes.
    assert (Path(committed_repo.path) / "hello.txt").read_text() == "wip line\n"


def test_stash_push_undo_drops_correct_stash(committed_repo: RepositoryManager) -> None:
    _ensure_app()
    _make_dirty(committed_repo)
    command = StashPushCommand(committed_repo, "ours")
    command.execute()
    ours_oid = stash_oid_at(committed_repo, 0)

    (Path(committed_repo.path) / "hello.txt").write_text("someone else's work\n")
    foreign_oid = stash_push(committed_repo, "foreign")
    command.undo()

    assert stash_oid_at(committed_repo, 0) == foreign_oid
    assert ours_oid is not None
    remaining_oids = [str(entry.commit_id) for entry in committed_repo.repo.listall_stashes()]
    assert ours_oid not in remaining_oids


def test_stash_push_undo_recovers_from_intervening_push(
    committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    _make_dirty(committed_repo)
    proc = CommandProcessor()
    proc.execute(StashPushCommand(committed_repo, "original command"))
    original_oid = stash_oid_at(committed_repo, 0)

    (Path(committed_repo.path) / "hello.txt").write_text("intervening work\n")
    intervening_oid = stash_push(committed_repo, "intervening push")
    proc.undo()

    assert original_oid is not None
    assert stash_oid_at(committed_repo, 0) == intervening_oid
    assert len(committed_repo.stash_list) == 1
    assert committed_repo.stash_list[0].message.endswith("intervening push")


def test_stash_push_command_with_no_changes_is_a_noop(
    committed_repo: RepositoryManager,
) -> None:
    """Pushing a clean worktree is a successful no-op (no stash added,
    no command left on the undo stack)."""
    _ensure_app()
    proc = CommandProcessor()
    proc.execute(StashPushCommand(committed_repo, "clean"))
    assert committed_repo.stash_list == []
    # Even though execute() returned cleanly, the command is still on
    # the undo stack — but undo() is a no-op because _pushed_oid is None.
    assert proc.can_undo
    proc.undo()
    assert committed_repo.stash_list == []


def test_stash_push_command_redo_reapplies(committed_repo: RepositoryManager) -> None:
    _ensure_app()
    _make_dirty(committed_repo)
    proc = CommandProcessor()
    proc.execute(StashPushCommand(committed_repo, "redo me"))
    proc.undo()
    assert committed_repo.stash_list == []
    proc.redo()
    assert len(committed_repo.stash_list) == 1


# ----- StashPopCommand --------------------------------------------------


def test_stash_pop_command_executes(committed_repo: RepositoryManager) -> None:
    _ensure_app()
    _make_dirty(committed_repo)
    stash_push(committed_repo, "pop me")
    proc = CommandProcessor()
    proc.execute(StashPopCommand(committed_repo, 0))
    # The stash is gone; the worktree is dirty again.
    assert committed_repo.stash_list == []
    assert (Path(committed_repo.path) / "hello.txt").read_text() == "wip line\n"


def test_stash_pop_command_undo_restores_entry(committed_repo: RepositoryManager) -> None:
    _ensure_app()
    _make_dirty(committed_repo)
    stash_push(committed_repo, "undoable pop")
    proc = CommandProcessor()
    proc.execute(StashPopCommand(committed_repo, 0))
    assert committed_repo.stash_list == []
    proc.undo()
    # Both the pre-pop worktree and the stash entry are back.
    assert len(committed_repo.stash_list) == 1
    assert committed_repo.stash_list[0].message.endswith("undoable pop")
    assert (Path(committed_repo.path) / "hello.txt").read_text() == "hello, world\n"


def test_stash_pop_undo_restores_worktree_and_stash(
    committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    _commit_file(committed_repo, "other.txt", "other base\n")
    root = Path(committed_repo.path)
    (root / "hello.txt").write_text("stashed tracked change\n")
    (root / "stash-only.txt").write_text("stashed untracked file\n")
    popped_oid = stash_push(committed_repo, "dirty pop", include_untracked=True)
    (root / "other.txt").write_text("pre-pop dirty change\n")
    (root / "pre-existing.txt").write_text("pre-pop untracked\n")

    command = StashPopCommand(committed_repo, 0)
    command.execute()
    assert committed_repo.stash_list == []
    assert (root / "hello.txt").read_text() == "stashed tracked change\n"
    assert (root / "stash-only.txt").read_text() == "stashed untracked file\n"

    command.undo()
    assert (root / "hello.txt").read_text() == "hello, world\n"
    assert not (root / "stash-only.txt").exists()
    assert (root / "other.txt").read_text() == "pre-pop dirty change\n"
    assert (root / "pre-existing.txt").read_text() == "pre-pop untracked\n"
    assert stash_oid_at(committed_repo, 0) == popped_oid
    assert len(committed_repo.stash_list) == 1


def test_stash_pop_command_invalid_index_raises(committed_repo: RepositoryManager) -> None:
    _ensure_app()
    proc = CommandProcessor()
    with pytest.raises(GitError, match="Stash pop"):
        proc.execute(StashPopCommand(committed_repo, 99))
    # Failure must not push the command onto the undo stack.
    assert not proc.can_undo


# ----- StashApplyCommand ------------------------------------------------


def test_stash_apply_command_executes(committed_repo: RepositoryManager) -> None:
    _ensure_app()
    _make_dirty(committed_repo)
    stash_push(committed_repo, "apply me")
    proc = CommandProcessor()
    proc.execute(StashApplyCommand(committed_repo, 0))
    # The stash is *still* in the list (apply does not drop).
    assert len(committed_repo.stash_list) == 1
    # The worktree has the stashed content.
    assert (Path(committed_repo.path) / "hello.txt").read_text() == "wip line\n"


def test_stash_apply_command_undo_resets_worktree(committed_repo: RepositoryManager) -> None:
    _ensure_app()
    _make_dirty(committed_repo)
    stash_push(committed_repo, "undoable apply")
    proc = CommandProcessor()
    proc.execute(StashApplyCommand(committed_repo, 0))
    assert (Path(committed_repo.path) / "hello.txt").read_text() == "wip line\n"
    proc.undo()
    # The worktree is back to HEAD (the original committed content).
    assert (Path(committed_repo.path) / "hello.txt").read_text() == "hello, world\n"


def test_stash_apply_undo_restores_worktree(committed_repo: RepositoryManager) -> None:
    _ensure_app()
    _commit_file(committed_repo, "other.txt", "other base\n")
    root = Path(committed_repo.path)
    (root / "hello.txt").write_text("stashed tracked change\n")
    (root / "stash-only.txt").write_text("stashed untracked file\n")
    stash_push(committed_repo, "dirty apply", include_untracked=True)
    (root / "other.txt").write_text("pre-apply dirty change\n")
    (root / "pre-existing.txt").write_text("pre-apply untracked\n")

    command = StashApplyCommand(committed_repo, 0)
    command.execute()
    assert (root / "hello.txt").read_text() == "stashed tracked change\n"
    assert (root / "stash-only.txt").read_text() == "stashed untracked file\n"

    command.undo()
    assert (root / "hello.txt").read_text() == "hello, world\n"
    assert not (root / "stash-only.txt").exists()
    assert (root / "other.txt").read_text() == "pre-apply dirty change\n"
    assert (root / "pre-existing.txt").read_text() == "pre-apply untracked\n"
    assert len(committed_repo.stash_list) == 1


def test_stash_apply_command_invalid_index_raises(committed_repo: RepositoryManager) -> None:
    _ensure_app()
    proc = CommandProcessor()
    with pytest.raises(GitError, match="Stash apply"):
        proc.execute(StashApplyCommand(committed_repo, 99))
    assert not proc.can_undo


# ----- StashDropCommand -------------------------------------------------


def test_stash_drop_command_executes(committed_repo: RepositoryManager) -> None:
    _ensure_app()
    _make_dirty(committed_repo)
    stash_push(committed_repo, "drop me")
    proc = CommandProcessor()
    proc.execute(StashDropCommand(committed_repo, 0))
    assert committed_repo.stash_list == []


def test_stash_drop_command_undo_restores_entry(committed_repo: RepositoryManager) -> None:
    _ensure_app()
    _make_dirty(committed_repo)
    stash_push(committed_repo, "undoable drop")
    proc = CommandProcessor()
    proc.execute(StashDropCommand(committed_repo, 0))
    assert committed_repo.stash_list == []
    proc.undo()
    assert len(committed_repo.stash_list) == 1
    assert committed_repo.stash_list[0].message.endswith("undoable drop")


def test_stash_drop_command_invalid_index_raises(committed_repo: RepositoryManager) -> None:
    _ensure_app()
    proc = CommandProcessor()
    with pytest.raises(GitError, match="Stash drop"):
        proc.execute(StashDropCommand(committed_repo, 99))
    assert not proc.can_undo


# ----- name property ----------------------------------------------------


def test_stash_command_names_are_human_readable(committed_repo: RepositoryManager) -> None:
    _ensure_app()
    push = StashPushCommand(committed_repo, "save work in progress")
    assert "save work in progress" in push.name
    assert "stash push" in push.name

    pop = StashPopCommand(committed_repo, 0)
    assert "stash pop" in pop.name

    apply = StashApplyCommand(committed_repo, 2)
    assert "stash apply" in apply.name
    assert "@{2}" in apply.name

    drop = StashDropCommand(committed_repo, 1)
    assert "stash drop" in drop.name
    assert "@{1}" in drop.name
