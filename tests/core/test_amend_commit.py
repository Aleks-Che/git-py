"""Amend uses the reviewed index, never working files or an implicit staging pass."""
import os
import subprocess
from pathlib import Path

import pygit2
import pytest
from src.core import amend as amend_module
from src.core.amend import amend_commit, preview_amend
from src.core.exceptions import GitError
from src.core.repository import RepositoryManager


def _git(path, *args, env=None):
    return subprocess.check_output(
        ["git", "-C", str(path), *args], env={**os.environ, **(env or {})},
    ).decode("utf-8").strip()


def test_staged_bytes_and_message_use_original_author_and_new_committer(committed_repo):
    manager = committed_repo
    r = manager.repo
    root = Path(manager.path)
    author = pygit2.Signature("Автор", "a@example.org", 1600000000, -210)
    committer = pygit2.Signature("Maintainer", "m@example.org", 1700000000, 330)
    parent = r.head.target
    old = r.create_commit(
        "HEAD", author, r[parent].committer, "old\n\nbody", r.index.write_tree(), [parent],
    )
    file = root / "hello.txt"
    file.write_bytes(b"staged B\n")
    manager.stage_file(file.name)
    file.write_bytes(b"worktree C\n")
    new = root / "ещё один.txt"
    new.write_bytes(b"extra")
    manager.stage_file(new.name)
    (root / "untracked").write_bytes(b"ignored by amend")
    index = Path(r.path) / "index"
    before = index.read_bytes()
    preview = preview_amend(manager)
    assert preview.sha == str(old) and preview.branch == "main"
    assert preview.author_name == author.name and preview.author_email == author.email
    assert preview.message == "old\n\nbody"
    assert set(preview.staged_paths) == {file.name, new.name}
    assert not preview.published and index.read_bytes() == before
    result = amend_commit(manager, "new subject\n\nupdated body", preview, committer=committer)
    commit = r.head.peel(pygit2.Commit)
    assert result.sha == str(commit.id) != str(old)
    assert commit.parent_ids == [parent] and commit.message == "new subject\n\nupdated body"
    assert commit.author == author and commit.author.offset == -210
    assert commit.committer == committer and commit.committer.offset == 330
    assert r[commit.tree[file.name].id].data == b"staged B\n"
    assert r[commit.tree[new.name].id].data == b"extra"
    assert "untracked" not in commit.tree and file.read_bytes() == b"worktree C\n"
    assert index.read_bytes() == before and not (Path(r.path) / "index.lock").exists()


def test_message_only_merge_preserves_all_parents_and_worktree(committed_repo):
    r = committed_repo.repo
    left = r.head.peel(pygit2.Commit)
    right = r.create_commit(
        "refs/heads/topic", left.author, left.committer, "topic", left.tree_id, left.parent_ids,
    )
    parents = [left.id, right]
    r.create_commit("HEAD", left.author, left.committer, "merge", left.tree_id, parents)
    path = Path(committed_repo.path) / "hello.txt"
    path.write_bytes(b"unstaged")
    preview = preview_amend(r)
    assert preview.staged_paths == ()
    result = amend_commit(r, "merge revised", preview)
    assert result.parents == [str(parent) for parent in parents]
    assert r.head.peel(pygit2.Commit).tree_id == left.tree_id
    assert path.read_bytes() == b"unstaged"


def test_root_and_intent_to_add_never_stage_working_copy(tmp_git_repo, make_commit):
    root = make_commit("root", {"tracked": "file"})
    (tmp_git_repo / "future").write_bytes(b"new")
    _git(tmp_git_repo, "add", "-N", "future")
    manager = RepositoryManager(str(tmp_git_repo))
    preview = preview_amend(manager)
    assert preview.sha == str(root) and not preview.staged_paths
    result = amend_commit(manager, "changed", preview)
    assert not result.parents
    assert "future" not in manager.repo.head.peel(pygit2.Commit).tree
    assert (tmp_git_repo / "future").read_bytes() == b"new"


def test_shallow_boundary_never_becomes_a_parentless_commit(committed_repo):
    preview = preview_amend(committed_repo)
    shallow_file = Path(committed_repo.repo.path) / "shallow"
    shallow_file.write_bytes(f"{preview.sha}\n".encode("ascii"))
    reopened = RepositoryManager(committed_repo.path)
    with pytest.raises(GitError, match="parents"):
        preview_amend(reopened)
    with pytest.raises(GitError, match="parents"):
        amend_commit(reopened, "would truncate history", preview)
    assert str(reopened.repo.head.target) == preview.sha


def test_detached_head_never_moves_branch(committed_repo):
    r = committed_repo.repo
    old = r.head.target
    r.set_head(old)
    preview = preview_amend(r)
    assert preview.branch is None
    replacement = amend_commit(r, "detached", preview)
    assert str(r.head.target) == replacement.sha != str(old)
    assert r.head_is_detached and r.references["refs/heads/main"].target == old


def test_publication_detects_contains_and_blocks_new_remote_after_review(committed_repo):
    r = committed_repo.repo
    old = r.head.peel(pygit2.Commit)
    preview = preview_amend(committed_repo)
    child = r.create_commit(
        "refs/remotes/origin/release", old.author, old.committer, "published",
        old.tree_id, [old.id],
    )
    with pytest.raises(GitError, match="Publication"):
        amend_commit(committed_repo, "unconfirmed", preview)
    assert r.head.target == old.id
    reviewed = preview_amend(committed_repo)
    assert reviewed.published and reviewed.published_refs == ("origin/release",)
    result = amend_commit(committed_repo, "confirmed", reviewed)
    assert result.sha != str(old.id)
    assert r.lookup_reference("refs/remotes/origin/release").target == child


@pytest.mark.parametrize("change", ["tip", "branch", "detached", "index", "lock"])
def test_confirmation_rejects_stale_context_including_same_path(committed_repo, change):
    r = committed_repo.repo
    root = Path(committed_repo.path)
    file = root / "hello.txt"
    file.write_bytes(b"B")
    committed_repo.stage_file(file.name)
    preview = preview_amend(committed_repo)
    head = r.head.peel(pygit2.Commit)
    if change == "index":
        file.write_bytes(b"another staged version")
        _git(root, "add", file.name)
    elif change == "branch":
        r.create_branch("same-sha", head)
        r.set_head("refs/heads/same-sha")
    elif change == "tip":
        r.create_commit("HEAD", head.author, head.committer, "other", head.tree_id, [head.id])
    elif change == "detached":
        r.set_head(head.id)
    else:
        (Path(r.path) / "index.lock").write_bytes(b"owned elsewhere")
    tip = r.head.target
    file.write_bytes(b"unstaged edits")
    index = Path(r.path) / "index"
    before = index.read_bytes()
    with pytest.raises(GitError, match="HEAD|index"):
        amend_commit(committed_repo, "stale", preview)
    assert r.head.target == tip
    assert file.read_bytes() == b"unstaged edits" and index.read_bytes() == before
    if change == "lock":
        assert (Path(r.path) / "index.lock").read_bytes() == b"owned elsewhere"


@pytest.mark.parametrize("published", [True, False])
def test_tip_race_while_writing_object_keeps_other_commit(committed_repo, monkeypatch, published):
    r = committed_repo.repo
    old = r.head.peel(pygit2.Commit)
    other = r.create_commit(None, old.author, old.committer, "external", old.tree_id, [old.id])
    preview = preview_amend(committed_repo)
    original = amend_module._create_commit

    def create(*args):
        result = original(*args)
        if published:
            r.create_reference("refs/remotes/origin/new", other)
        else:
            r.head.set_target(other)
        return result

    monkeypatch.setattr(amend_module, "_create_commit", create)
    with pytest.raises(GitError, match="Publication" if published else "HEAD"):
        amend_commit(committed_repo, "mine", preview)
    assert r.head.target == (old.id if published else other)
    assert not (Path(r.path) / "index.lock").exists()


def test_rejects_unborn_bare_unmerged_and_empty_message(committed_repo, tmp_path):
    empty = pygit2.init_repository(str(tmp_path / "empty"))
    bare = pygit2.init_repository(str(tmp_path / "bare"), bare=True)
    for r in (empty, bare):
        with pytest.raises(GitError):
            preview_amend(r)
    r = committed_repo.repo
    preview = preview_amend(r)
    with pytest.raises(GitError, match="empty"):
        amend_commit(r, "   \n", preview)
    index = r.index
    entry = index["hello.txt"]
    index.add_conflict(entry, entry, entry)
    index.write()
    with pytest.raises(GitError, match="conflicts"):
        preview_amend(r)
    with pytest.raises(GitError, match="conflicts"):
        amend_commit(r, "conflict", preview)
    assert r.head.target == pygit2.Oid(hex=preview.sha)


@pytest.mark.parametrize("marker", [
    "CHERRY_PICK_HEAD", "REVERT_HEAD", "MERGE_HEAD", "REBASE_HEAD", "rebase-apply",
    "rebase-merge", "sequencer", "BISECT_LOG",
])
def test_operation_started_after_preview_rejected(committed_repo, marker):
    preview = preview_amend(committed_repo)
    path = Path(committed_repo.repo.path) / marker
    if marker.islower():
        path.mkdir()
    else:
        path.write_text(preview.sha + "\n", encoding="ascii")
    with pytest.raises(GitError, match="operation"):
        preview_amend(committed_repo)
    with pytest.raises(GitError, match="operation"):
        amend_commit(committed_repo, "stale", preview)


def test_sha256_preserves_timezone_and_detached_head(repo256):
    file = repo256 / "doc"
    file.write_bytes(b"initial")
    _git(repo256, "add", file.name)
    _git(repo256, "commit", "-m", "root")
    parent = _git(repo256, "rev-parse", "HEAD")
    _git(repo256, "commit", "--allow-empty", "-m", "second", env={
        "GIT_AUTHOR_NAME": "Original", "GIT_AUTHOR_EMAIL": "author@example.org",
        "GIT_AUTHOR_DATE": "@1600000000 -0330",
    })
    tip = _git(repo256, "rev-parse", "HEAD")
    _git(repo256, "checkout", "--detach", "-q")
    file.write_bytes(b"staged")
    _git(repo256, "add", file.name)
    file.write_bytes(b"working")
    manager = RepositoryManager(str(repo256))
    preview = preview_amend(manager)
    assert preview.branch is None and preview.sha == tip
    committer = pygit2.Signature("New", "committer@example.org", 1700000000, 60)
    result = amend_commit(manager, "new\n\nbody", preview, committer=committer)
    assert len(result.sha) == 64 and result.parents == [parent]
    assert result.message == "new\n\nbody" and result.author_name == "Original"
    raw = _git(repo256, "cat-file", "commit", "HEAD")
    assert "author Original <author@example.org> 1600000000 -0330" in raw
    assert "committer New <committer@example.org> 1700000000 +0100" in raw
    assert _git(repo256, "rev-parse", "main") == tip
    assert _git(repo256, "show", "HEAD:doc") == "staged" and file.read_bytes() == b"working"
