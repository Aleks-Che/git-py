"""Image snapshot selection is independent of text diff preferences."""
from __future__ import annotations

from pathlib import Path

import pygit2
import pytest
from src.core import image_diff
from src.core.image_diff import read_file_image_diff, read_revision_image_diff
from src.core.repository import RepositoryManager


def _stage(manager, name, data):
    repo = manager.repo
    path = Path(repo.workdir) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if data is None:
        path.unlink()
        repo.index.remove(name)
    else:
        path.write_bytes(data)
        repo.index.add(name)
    repo.index.write()
    return path


def _commit(manager, parents=None):
    repo = manager.repo
    author = pygit2.Signature("Tester", "test@example.com")
    if parents is None:
        parents = [] if repo.head_is_unborn else [repo.head.target]
    return str(repo.create_commit(
        "HEAD", author, author, "picture", repo.index.write_tree(), parents,
    ))


def test_staged_and_worktree_pairs_are_distinct_and_read_only(committed_repo):
    mgr = committed_repo
    name = "folder/image [1].png"
    _stage(mgr, name, b"A")
    _commit(mgr)
    file = _stage(mgr, name, b"B")
    file.write_bytes(b"C")
    index = Path(mgr.repo.path) / "index"
    initial = index.read_bytes()
    staged = read_file_image_diff(mgr.path, name, staged=True)
    working = read_file_image_diff(mgr.path, name)
    assert (staged.before.data, staged.after.data) == (b"A", b"B")
    assert (working.before.data, working.after.data) == (b"B", b"C")
    assert index.read_bytes() == initial and file.read_bytes() == b"C"
    file.unlink()
    deleted = read_file_image_diff(mgr.path, name)
    assert deleted.before.data == b"B"
    assert deleted.after.path is None and not deleted.after.error


def test_addition_deletion_and_replacement_do_not_fall_back(tmp_git_repo):
    mgr = RepositoryManager(str(tmp_git_repo))
    file = _stage(mgr, "image.png", b"first")
    added = read_file_image_diff(mgr.path, file.name, staged=True)
    assert added.before.path is None and added.after.data == b"first"
    root = _commit(mgr)
    first = read_file_image_diff(mgr.path, file.name, sha=root)
    assert first.before.path is None and first.after.data == b"first"
    _stage(mgr, file.name, None)
    file.write_bytes(b"recreated")
    staged = read_file_image_diff(mgr.path, file.name, staged=True)
    working = read_file_image_diff(mgr.path, file.name)
    assert staged.before.data == b"first" and staged.after.path is None
    assert working.before.path is None and working.after.data == b"recreated"
    deleted = _commit(mgr)
    at_delete = read_file_image_diff(mgr.path, file.name, sha=deleted)
    assert at_delete.before.data == b"first" and at_delete.after.path is None


def test_rename_detected_for_either_selected_path_and_explicit_revisions(committed_repo):
    mgr = committed_repo
    old, new = "before.png", "new folder/after.png"
    _stage(mgr, old, b"image")
    base = _commit(mgr)
    _stage(mgr, old, None)
    _stage(mgr, new, b"image")
    staged = read_file_image_diff(mgr.path, new, staged=True)
    head = _commit(mgr)
    for pair in (
        staged,
        read_file_image_diff(mgr.path, old, sha=head),
        read_file_image_diff(mgr.path, new, sha=head),
        read_revision_image_diff(mgr.path, base, head, old, new),
    ):
        assert pair.before.path == old and pair.after.path == new
        assert pair.before.data == pair.after.data == b"image"
    reversed_pair = read_revision_image_diff(mgr.path, head, base, new, old)
    assert reversed_pair.before.path == new and reversed_pair.after.path == old
    file = Path(mgr.path) / new
    file.rename(file.parent / "moved.png")
    unstaged = read_file_image_diff(mgr.path, "new folder/moved.png", old_path=new)
    assert unstaged.before.data == unstaged.after.data == b"image"


def test_selected_parent_empty_tree_and_unavailable_side(committed_repo):
    mgr = committed_repo
    _stage(mgr, "pic.png", b"older")
    older = _commit(mgr)
    _stage(mgr, "pic.png", b"newer")
    newer = _commit(mgr)
    _stage(mgr, "pic.png", b"result")
    head = _commit(mgr, [pygit2.Oid(hex=newer), pygit2.Oid(hex=older)])
    parent = read_file_image_diff(mgr.path, "pic.png", sha=head, parent_index=1)
    assert (parent.before.data, parent.after.data) == (b"older", b"result")
    missing_parent = read_file_image_diff(mgr.path, "pic.png", sha=head, parent_index=2)
    assert missing_parent.before.error and missing_parent.after.data == b"result"
    empty = read_revision_image_diff(mgr.path, None, head, None, "pic.png")
    assert empty.before.path is None and not empty.before.error
    assert empty.after.data == b"result"
    for missing, path in (("f" * 40, "pic.png"), (older, "missing.png")):
        pair = read_revision_image_diff(mgr.path, missing, head, path, "pic.png")
        assert pair.before.error and pair.before.path == path
        assert pair.after.data == b"result"


def test_input_limits_precede_blob_read_and_worktree_paths_are_confined(
    committed_repo, monkeypatch,
):
    mgr = committed_repo
    file = _stage(mgr, "big.png", b"oversized")
    file.write_bytes(b"new")
    git = image_diff._git

    def bounded(root, args, **kwargs):
        assert args[:2] != ["cat-file", "blob"]
        return git(root, args, **kwargs)

    monkeypatch.setattr(image_diff, "_git", bounded)
    pair = read_file_image_diff(mgr.path, "big.png", max_bytes=4)
    assert "limit" in pair.before.error and pair.after.data == b"new"
    file.write_bytes(b"too big")
    assert "limit" in read_file_image_diff(mgr.path, "big.png", max_bytes=4).after.error
    outside = Path(mgr.path).parent / "outside.png"
    outside.write_bytes(b"secret")
    assert read_file_image_diff(mgr.path, "../outside.png").after.error
    assert read_file_image_diff(mgr.path, ".git/config").after.error


@pytest.mark.parametrize("oversized", ["before", "after"])
def test_oversized_rename_side_keeps_the_other_version(committed_repo, oversized):
    mgr = committed_repo
    _stage(mgr, "old.png", b"before" if oversized == "before" else b"old")
    base = _commit(mgr)
    _stage(mgr, "old.png", None)
    _stage(mgr, "new.png", b"after" if oversized == "after" else b"new")
    sha = _commit(mgr)
    pair = read_revision_image_diff(mgr.path, base, sha, "old.png", "new.png", max_bytes=4)
    error, valid = (pair.before, pair.after) if oversized == "before" else (pair.after, pair.before)
    assert "limit" in error.error and error.data is None
    assert not valid.error and valid.data in (b"old", b"new")


def test_unreadable_worktree_preserves_index_image(committed_repo, monkeypatch):
    mgr = committed_repo
    file = _stage(mgr, "image.png", b"staged")
    original = Path.open

    def blocked(path, *args, **kwargs):
        if path == file:
            raise PermissionError("locked by another application")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", blocked)
    pair = read_file_image_diff(mgr.path, file.name)
    assert pair.before.data == b"staged"
    assert pair.after.path == file.name and "locked" in pair.after.error


def test_sha256_wip_and_arbitrary_revisions(repo256):
    mgr = RepositoryManager(str(repo256))
    path = repo256 / "pic.png"
    git = mgr.cli.git
    path.write_bytes(b"one")
    git("add", "pic.png")
    git("commit", "-m", "root")
    left = mgr.head_info()[0]
    git("mv", "pic.png", "renamed.png")
    git("commit", "-m", "rename")
    right = mgr.head_info()[0]
    assert len(right) == 64
    pair = read_revision_image_diff(str(repo256), left, right, "pic.png", "renamed.png")
    assert pair.before.data == pair.after.data == b"one"
    renamed = repo256 / "renamed.png"
    renamed.write_bytes(b"two")
    git("add", "renamed.png")
    renamed.write_bytes(b"three")
    staged = read_file_image_diff(str(repo256), "renamed.png", staged=True)
    working = read_file_image_diff(str(repo256), "renamed.png")
    assert (staged.before.data, staged.after.data) == (b"one", b"two")
    assert (working.before.data, working.after.data) == (b"two", b"three")
