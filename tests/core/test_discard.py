"""Filesystem and Git preconditions for reversible selected-path discard."""
import os
import stat
import subprocess
from pathlib import Path

import pygit2
import pytest
from src.core.exceptions import GitError
from src.core.operations import discard_file


def test_literal_paths_checkout_filters_and_binary_restore(committed_repo):
    repo = committed_repo.repo
    root = Path(repo.workdir)
    selected = "docs/список [1].txt"
    other = "docs/список 1.txt"
    (root / "docs").mkdir()
    (root / ".gitattributes").write_bytes(b"*.txt text eol=crlf\n")
    (root / selected).write_bytes(b"first\nsecond\n")
    (root / other).write_bytes(b"other\n")
    for path in (".gitattributes", selected, other):
        repo.index.add(path)
    repo.index.write()
    signature = repo.head.peel().author
    repo.create_commit(
        "HEAD", signature, signature, "paths", repo.index.write_tree(), [repo.head.target],
    )
    (root / selected).write_bytes(b"raw\0\xff")
    (root / other).write_bytes(b"keep")
    snapshot = discard_file(committed_repo, selected)
    assert (root / selected).read_bytes() == b"first\r\nsecond\r\n"
    assert (root / other).read_bytes() == b"keep"
    snapshot.apply(committed_repo, undo=True)
    assert (root / selected).read_bytes() == b"raw\0\xff"
    assert (root / other).read_bytes() == b"keep"


def test_staged_deletion_then_recreated_file(committed_repo):
    repo = committed_repo.repo
    path = Path(repo.workdir) / "hello.txt"
    original = path.read_bytes()
    repo.index.remove("hello.txt")
    repo.index.write()
    path.write_bytes(b"recreated")
    snapshot = discard_file(committed_repo, "hello.txt")
    assert path.read_bytes() == original and "hello.txt" in repo.index
    snapshot.apply(committed_repo, undo=True)
    assert path.read_bytes() == b"recreated" and "hello.txt" not in repo.index


def test_missing_index_blocks_discard(committed_repo):
    repo = committed_repo.repo
    path = Path(repo.workdir) / "hello.txt"
    path.write_bytes(b"keep")
    index = Path(repo.path) / "index"
    index.unlink()
    with pytest.raises(GitError, match="existing Git index"):
        discard_file(committed_repo, "hello.txt")
    assert path.read_bytes() == b"keep"
    assert not index.exists() and not index.with_name("index.lock").exists()


def test_index_mode_and_worktree_mode_restored_independently(committed_repo):
    repo = committed_repo.repo
    path = Path(repo.workdir) / "hello.txt"
    entry = repo.index["hello.txt"]
    repo.index.add(pygit2.IndexEntry("hello.txt", entry.id, pygit2.GIT_FILEMODE_BLOB_EXECUTABLE))
    repo.index.write()
    path.write_bytes(b"worktree")
    path.chmod(0o640)
    mode = stat.S_IMODE(path.stat().st_mode)
    snapshot = discard_file(committed_repo, "hello.txt")
    assert repo.index["hello.txt"].mode == entry.mode
    snapshot.apply(committed_repo, undo=True)
    assert repo.index["hello.txt"].mode == pygit2.GIT_FILEMODE_BLOB_EXECUTABLE
    assert stat.S_IMODE(path.stat().st_mode) == mode
    assert path.read_bytes() == b"worktree"


def test_index_publication_failure_restores_whole_selection(committed_repo, monkeypatch):
    repo = committed_repo.repo
    root = Path(repo.workdir)
    index = Path(repo.path) / "index"
    (root / "hello.txt").write_bytes(b"stage")
    repo.index.add("hello.txt")
    repo.index.write()
    (root / "hello.txt").write_bytes(b"local")
    (root / "new").write_bytes(b"new")
    original = index.read_bytes()
    replace = os.replace

    def fail_index(source, target):
        if target == index:
            raise PermissionError("test: failed to publish")
        replace(source, target)

    monkeypatch.setattr(os, "replace", fail_index)
    with pytest.raises(GitError, match="failed to publish"):
        discard_file(committed_repo, ["new", "hello.txt"])
    assert not (Path(repo.path) / "index.lock").exists()
    assert index.read_bytes() == original
    assert (root / "hello.txt").read_bytes() == b"local"
    assert (root / "new").read_bytes() == b"new"


def test_preconditions_do_not_mutate_disk_or_index(committed_repo):
    repo = committed_repo.repo
    path = Path(repo.workdir) / "hello.txt"
    path.write_bytes(b"local edits")
    before = repo.index["hello.txt"]
    old_head = str(repo.head.peel().parents[0].id)
    with pytest.raises(GitError, match="HEAD changed"):
        discard_file(committed_repo, "hello.txt", expected_head=old_head)
    for other in ("../outside", ".git/config", str(path.resolve())):
        with pytest.raises(GitError, match="Unsafe discard path"):
            discard_file(committed_repo, ["hello.txt", other])
    lock = Path(repo.path) / "index.lock"
    lock.write_bytes(b"owned by another writer")
    with pytest.raises(GitError):
        discard_file(committed_repo, "hello.txt")
    assert lock.read_bytes() == b"owned by another writer"
    assert path.read_bytes() == b"local edits"
    assert repo.index["hello.txt"] == before


def test_linked_worktree_uses_its_own_index(committed_repo, linked_worktree):
    repo = linked_worktree.repo
    path = Path(repo.workdir) / "hello.txt"
    original = path.read_bytes()
    path.write_bytes(b"staged here")
    repo.index.add("hello.txt")
    repo.index.write()
    staged = repo.index["hello.txt"]
    path.write_bytes(b"edits")
    main_index = Path(committed_repo.repo.path) / "index"
    before = main_index.read_bytes()
    snapshot = discard_file(linked_worktree, "hello.txt")
    assert path.read_bytes() == original
    snapshot.apply(linked_worktree, undo=True)
    assert repo.index["hello.txt"] == staged
    assert path.read_bytes() == b"edits"
    assert main_index.read_bytes() == before


def test_intent_to_add_cannot_turn_into_staged_empty_file(committed_repo):
    repo = committed_repo.repo
    path = Path(repo.workdir) / "planned"
    path.write_bytes(b"new")
    subprocess.run(["git", "-C", repo.workdir, "add", "-N", "--", "planned"], check=True)
    index = Path(repo.path) / "index"
    before = index.read_bytes()
    with pytest.raises(GitError, match="intent-to-add"):
        discard_file(committed_repo, "planned")
    assert path.read_bytes() == b"new"
    assert index.read_bytes() == before


def test_staged_empty_file_distinct_from_intent_to_add(committed_repo):
    repo = committed_repo.repo
    path = Path(repo.workdir) / "empty"
    path.write_bytes(b"")
    repo.index.add("empty")
    repo.index.write()
    snapshot = discard_file(committed_repo, "empty", max_backup_bytes=0)
    assert "empty" not in repo.index and not path.exists()
    snapshot.apply(committed_repo, undo=True)
    assert "empty" in repo.index and path.read_bytes() == b""
