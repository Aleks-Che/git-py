"""Discard must restore the index and worktree independently through command history."""
from pathlib import Path

import pygit2
import pytest
from src.core.exceptions import GitError
from src.viewmodels.commands import CommandProcessor, DiscardFileCommand


def _stage(manager, path: str, data: bytes):
    repo = manager.repo
    (Path(repo.workdir) / path).write_bytes(data)
    repo.index.add(path)
    repo.index.write()
    return repo.index[path]


def test_group_round_trip_independent_index_worktree_and_binary(qtbot, committed_repo):
    repo = committed_repo.repo
    root = Path(repo.workdir)
    tracked = root / "hello.txt"
    original = tracked.read_bytes()
    staged = _stage(committed_repo, "hello.txt", b"staged\x00\x80")
    tracked.write_bytes(b"edited\x00\xff")
    added = _stage(committed_repo, "new.bin", b"added\x00")
    (root / "new.bin").write_bytes(b"new")
    (root / "empty").write_bytes(b"")
    processor = CommandProcessor(max_undo=5)
    processor.execute(DiscardFileCommand(
        committed_repo, ["hello.txt", "new.bin", "empty", "hello.txt"],
        max_backup_bytes=len(b"edited\x00\xffnew"), expected_head=str(repo.head.target),
    ))
    assert len(processor.undo_stack_snapshot()) == 1
    assert tracked.read_bytes() == original
    assert not (root / "new.bin").exists() and "new.bin" not in repo.index
    assert not (root / "empty").exists()
    assert not repo.status()
    unrelated = _stage(committed_repo, "other.txt", b"unrelated")
    for _ in range(2):
        assert processor.undo()
        assert repo.index["hello.txt"] == staged
        assert tracked.read_bytes() == b"edited\x00\xff"
        assert repo.index["new.bin"] == added
        assert (root / "new.bin").read_bytes() == b"new"
        assert (root / "empty").read_bytes() == b"" and "empty" not in repo.index
        assert repo.index["other.txt"] == unrelated
        assert processor.redo()
        assert tracked.read_bytes() == original
        assert repo.index["hello.txt"].id == repo.head.peel().tree["hello.txt"].id
        assert not (root / "new.bin").exists() and "new.bin" not in repo.index
        assert not (root / "empty").exists()
        assert repo.index["other.txt"] == unrelated


@pytest.mark.parametrize("staged", [False, True])
def test_deleted_tracked_file_restores_absence(qtbot, committed_repo, staged):
    repo = committed_repo.repo
    path = Path(repo.workdir) / "hello.txt"
    original = path.read_bytes()
    path.unlink()
    if staged:
        repo.index.remove("hello.txt")
        repo.index.write()
    processor = CommandProcessor(max_undo=5)
    processor.execute(DiscardFileCommand(committed_repo, "hello.txt", max_backup_bytes=0))
    assert path.read_bytes() == original and "hello.txt" in repo.index
    assert processor.undo()
    assert not path.exists()
    assert ("hello.txt" not in repo.index) == staged
    assert processor.redo()
    assert path.read_bytes() == original and "hello.txt" in repo.index


@pytest.mark.parametrize("stage", [False, True])
@pytest.mark.parametrize("undo", [False, True])
def test_changed_file_blocks_whole_undo_or_redo(qtbot, committed_repo, stage, undo):
    repo = committed_repo.repo
    path = Path(repo.workdir) / "hello.txt"
    other = path.with_name("new")
    other.write_bytes(b"before")
    path.write_bytes(b"before")
    processor = CommandProcessor(max_undo=5)
    processor.execute(DiscardFileCommand(committed_repo, ["new", "hello.txt"]))
    if not undo:
        assert processor.undo()
    before = path.read_bytes()
    if stage:
        _stage(committed_repo, "hello.txt", b"external")
        path.write_bytes(before)
    else:
        path.write_bytes(b"external")
    expected = repo.index["hello.txt"]
    errors = []
    processor.error_occurred.connect(errors.append)
    assert not (processor.undo() if undo else processor.redo())
    assert errors and "changed" in errors[-1]
    assert (processor.can_undo if undo else processor.can_redo)
    assert path.read_bytes() == (before if stage else b"external")
    assert repo.index["hello.txt"] == expected
    assert other.exists() != undo


def test_group_rejects_backup_overflow_before_mutation(qtbot, committed_repo):
    repo = committed_repo.repo
    root = Path(repo.workdir)
    (root / "new").write_bytes(b"123")
    staged = _stage(committed_repo, "hello.txt", b"456")
    processor = CommandProcessor(max_undo=5)
    command = DiscardFileCommand(committed_repo, ["new", "hello.txt"], max_backup_bytes=5)
    with pytest.raises(GitError, match="backup limit"):
        processor.execute(command)
    assert (root / "new").read_bytes() == b"123"
    assert (root / "hello.txt").read_bytes() == b"456"
    assert repo.index["hello.txt"] == staged
    assert not processor.can_undo


def test_clean_paths_do_not_create_history(qtbot, committed_repo):
    processor = CommandProcessor(max_undo=5)
    processor.execute(DiscardFileCommand(committed_repo, ["hello.txt", "absent"]))
    assert not processor.can_undo


def test_branch_change_even_without_new_commits_blocks_undo(qtbot, committed_repo):
    repo = committed_repo.repo
    path = Path(repo.workdir) / "hello.txt"
    original = path.read_bytes()
    path.write_bytes(b"local")
    processor = CommandProcessor(max_undo=5)
    processor.execute(DiscardFileCommand(committed_repo, "hello.txt"))
    repo.create_branch("new", repo.head.peel(pygit2.Commit))
    repo.set_head("refs/heads/new")
    assert not processor.undo() and processor.can_undo
    assert path.read_bytes() == original
    repo.set_head("refs/heads/main")
    assert processor.undo()
    assert path.read_bytes() == b"local"
