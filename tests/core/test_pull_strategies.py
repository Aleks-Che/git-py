"""Use real unpublished local commits and an isolated bare upstream, without a network."""

from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path

import pygit2
import pytest
from src.core import operations as ops
from src.core.exceptions import (
    DirtyWorkTreeError,
    GitError,
    MergeConflictError,
    RebaseConflictError,
)
from src.core.repository import RepositoryManager

_REF = "refs/heads/team/topic"
_TRACKING = "refs/remotes/mirror/team/topic"


@pytest.fixture
def routes(tmp_path, committed_repo):
    repo = committed_repo.repo
    upstream = pygit2.init_repository(str(tmp_path / "общая папка.git"), bare=True)
    remote = repo.remotes.create("mirror", upstream.path)
    remote.push([f"refs/heads/main:{_REF}"])
    remote.fetch()
    repo.branches.local["main"].upstream = repo.branches.remote["mirror/team/topic"]
    repo.config["user.name"] = "Local Test"
    repo.config["user.email"] = "test@example.com"
    repo.config["branch.main.pushRemote"] = "fork"
    other = pygit2.init_repository(str(tmp_path / "fork"), bare=True)
    repo.remotes.create("fork", other.path)
    return committed_repo, upstream, Path(repo.workdir)


def _advance(server, name="incoming", text=b"incoming\n"):
    parent = server.lookup_reference(_REF).peel()
    builder = server.TreeBuilder(parent.tree)
    builder.insert(name, server.create_blob(text), pygit2.GIT_FILEMODE_BLOB)
    return server.create_commit(
        _REF, parent.author, parent.author, "upstream", builder.write(), [parent.id],
    )


def _local(manager, name="local", text=b"local\n", subject="local"):
    repo = manager.repo
    parent = repo.head.peel()
    path = Path(repo.workdir) / name
    if text is not None:
        path.write_bytes(text)
        repo.index.add(name)
    else:
        path.unlink()
        repo.index.remove(name)
    repo.index.write()
    return repo.create_commit(
        "HEAD", parent.author, parent.author, subject, repo.index.write_tree(), [parent.id],
    )


@pytest.mark.parametrize("strategy", ["ff-only", "merge", "rebase"])
def test_one_exact_fetch_and_fast_forward_for_every_strategy(routes, monkeypatch, strategy):
    manager, server, root = routes
    repo = manager.repo
    head = repo.head.target
    fetched = _advance(server)
    calls = []
    callbacks = pygit2.RemoteCallbacks()
    original = ops.fetch

    def observe(*args, **kwargs):
        calls.append((args, kwargs))
        original(*args, **kwargs)

    monkeypatch.setattr(ops, "fetch", observe)
    preview = ops.prepare_pull(manager, "mirror", _REF, callbacks, "selected key")
    assert calls == [
        ((manager, "mirror", [f"+{_REF}:{_TRACKING}"]),
         {"callbacks": callbacks, "ssh_key_path": "selected key"}),
    ]
    assert preview.repository == str(root.resolve())
    assert (preview.branch, preview.remote, preview.upstream) == ("main", "mirror", "team/topic")
    assert (preview.head, preview.fetched) == (str(head), str(fetched))
    assert (preview.ahead, preview.behind, preview.rebase_error) == (0, 1, "")
    assert server.path not in repr(preview)
    assert repo.head.target == head and not (root / "incoming").exists()
    _advance(server, "later")
    assert ops.apply_pull(manager, preview, strategy) is False
    assert len(calls) == 1
    assert repo.head.target == fetched and repo.status() == {}
    assert (root / "incoming").read_bytes() == b"incoming\n"
    assert not (root / "later").exists()


def test_wrapper_compatibility_up_to_date_ahead_and_unborn(routes, tmp_path):
    manager, _, _ = routes
    repo = manager.repo
    assert ops.pull(repo, "mirror", f"+{_REF}:{_TRACKING}") is False
    local = _local(manager)
    preview = ops.prepare_pull(repo)
    assert (preview.ahead, preview.behind) == (1, 0)
    assert ops.pull(manager, strategy="rebase") is False
    assert repo.head.target == local
    empty = pygit2.init_repository(str(tmp_path / "empty"), initial_head="empty")
    assert ops.pull(empty) is False
    with pytest.raises(GitError):
        ops.prepare_pull(empty)


@pytest.mark.parametrize("diverged", [True, False])
def test_native_fast_forward_and_merge_without_git_cli(routes, monkeypatch, diverged):
    manager, server, _ = routes
    before = _local(manager) if diverged else manager.repo.head.target
    remote = _advance(server)
    monkeypatch.setenv("PATH", "")
    preview = ops.prepare_pull(manager)
    assert bool(preview.rebase_error) == diverged
    assert ops.apply_pull(manager, preview, "merge") == diverged
    if diverged:
        assert manager.repo.head.peel().parent_ids == [before, remote]
    else:
        assert manager.repo.head.target == remote


def test_divergence_ff_only_refuses_and_merge_keeps_both_parents(routes):
    manager, server, root = routes
    local = _local(manager)
    remote = _advance(server)
    (root / "notes").write_bytes(b"keep")
    preview = ops.prepare_pull(manager)
    assert (preview.ahead, preview.behind, preview.rebase_error) == (1, 1, "")
    with pytest.raises(GitError, match="Fast-forward"):
        ops.apply_pull(manager, preview, "ff-only")
    assert manager.repo.head.target == local and not (root / "incoming").exists()
    assert ops.apply_pull(manager, preview, "merge") is True
    assert manager.repo.head.peel().parent_ids == [local, remote]
    assert manager.repo.head.peel().message.strip() == "Merge mirror/team/topic into main"
    assert (root / "notes").read_bytes() == b"keep"


def _hostile_options(root, repo):
    for key in ("rebase.autoStash", "rebase.updateRefs", "rebase.autoSquash",
                "rebase.rebaseMerges", "commit.gpgSign", "rerere.enabled"):
        repo.config[key] = True
    hooks = root / ".git" / "custom hooks"
    hooks.mkdir()
    for name in ("pre-rebase", "pre-commit", "post-rewrite", "post-checkout", "post-commit"):
        hook = hooks / name
        hook.write_bytes(b"#!/bin/sh\necho unexpected >> .git/hook-ran\nexit 1\n")
        hook.chmod(0o755)
    repo.config["core.hooksPath"] = hooks.as_posix()


def test_rebase_preserves_private_commits_unrelated_refs_and_local_notes(routes):
    manager, server, root = routes
    repo = manager.repo
    first = _local(manager)
    repo.create_branch("backup", repo[first])
    _local(manager, "one-more", subject="fixup! local")
    remote = _advance(server)
    (root / "notes").write_bytes(b"do not stage")
    _hostile_options(root, repo)
    assert ops.pull(manager, strategy="rebase") is False
    tip = repo.head.peel()
    assert repo.head.shorthand == "main" and tip.message.strip() == "fixup! local"
    assert tip.parents[0].message.strip() == "local"
    assert tip.parents[0].parent_ids == [remote]
    assert repo.branches.local["backup"].target == first
    assert not (root / ".git/hook-ran").exists()
    assert not (root / ".git/refs/stash").exists()
    assert (root / "notes").read_bytes() == b"do not stage"
    assert set(repo.status()) == {"notes"}


@pytest.mark.parametrize("change", ["branch", "head", "upstream", "url", "tracking", "preview"])
def test_stale_preview_never_applied(routes, change):
    manager, server, root = routes
    repo = manager.repo
    _advance(server)
    preview = ops.prepare_pull(manager)
    if change == "branch":
        repo.create_branch("other", repo.head.peel())
        repo.set_head("refs/heads/other")
    elif change == "head":
        _local(manager)
    elif change == "upstream":
        repo.config["branch.main.merge"] = "refs/heads/other"
    elif change == "url":
        repo.remotes.set_url("mirror", repo.remotes["fork"].url)
    elif change == "tracking":
        repo.lookup_reference(_TRACKING).set_target(repo.head.target)
    else:
        preview = replace(preview, ahead=8)
    head = repo.head.target
    with pytest.raises(GitError):
        ops.apply_pull(manager, preview, "merge")
    assert repo.head.target == head and not (root / "incoming").exists()


@pytest.mark.parametrize("change", ["staged", "unstaged", "untracked", "ignored"])
def test_no_overwrites_or_autostash_when_tree_changes_after_preview(routes, change):
    manager, server, root = routes
    repo = manager.repo
    repo.config["rebase.autoStash"] = True
    local = _local(manager)
    _advance(server)
    preview = ops.prepare_pull(manager)
    if change == "ignored":
        (root / ".git/info").mkdir(exist_ok=True)
        (root / ".git/info/exclude").write_bytes(b"incoming\n")
    name = "incoming" if change in {"ignored", "untracked"} else "local"
    (root / name).write_bytes(b"keep my edit")
    if change == "staged":
        repo.index.add(name)
        repo.index.write()
    index = repo.index.write_tree()
    with pytest.raises(DirtyWorkTreeError):
        ops.apply_pull(manager, preview, "rebase")
    assert repo.index.write_tree() == index and repo.head.target == local
    assert (root / name).read_bytes() == b"keep my edit"
    assert not ops.is_rebase_in_progress(manager) and not (root / ".git/refs/stash").exists()


@pytest.mark.parametrize("reason", ["merge", "published", "transient", "newly-published"])
def test_rebase_refuses_to_flatten_rewrite_or_overwrite(routes, reason):
    manager, server, root = routes
    repo = manager.repo
    local = _local(manager)
    if reason == "merge":
        parent = repo[local]
        side = repo.create_commit(
            None, parent.author, parent.author, "side", parent.tree_id, parent.parent_ids,
        )
        repo.create_commit(
            "HEAD", parent.author, parent.author, "merge", parent.tree_id, [local, side],
        )
    elif reason == "published":
        repo.create_reference("refs/remotes/fork/shared", local)
    elif reason == "transient":
        _local(manager, "transient")
        _local(manager, "transient", None)
        (root / "transient").write_bytes(b"notes")
    _advance(server)
    old = repo.head.target
    preview = ops.prepare_pull(manager)
    if reason == "newly-published":
        assert not preview.rebase_error
        repo.create_reference("refs/remotes/fork/shared", local)
    else:
        assert preview.rebase_error
    with pytest.raises(GitError):
        ops.apply_pull(manager, preview, "rebase")
    assert repo.head.target == old and not ops.is_rebase_in_progress(manager)
    if reason == "transient":
        assert (root / "transient").read_bytes() == b"notes"
    assert ops.apply_pull(manager, ops.prepare_pull(manager), "merge")


def test_merge_conflicts_retain_the_declared_parents(routes):
    manager, server, _ = routes
    local = _local(manager, "hello.txt")
    remote = _advance(server, "hello.txt")
    with pytest.raises(MergeConflictError) as caught:
        ops.pull(manager)
    assert caught.value.source_oid == str(remote)
    assert caught.value.target_oid == str(local)
    assert caught.value.target_branch == "main"
    assert ops.is_merge_in_progress(manager)
    ops.abort_merge(manager)
    assert manager.repo.head.target == local


@pytest.mark.parametrize("abort", [False, True])
def test_rebase_conflict_can_continue_or_abort_after_reopen(routes, abort):
    manager, server, root = routes
    local = _local(manager, "hello.txt")
    remote = _advance(server, "hello.txt")
    _hostile_options(root, manager.repo)
    with pytest.raises(RebaseConflictError):
        ops.pull(manager, strategy="rebase")
    assert ops.is_rebase_in_progress(manager)
    assert ops.conflicting_paths(manager) == ["hello.txt"]
    manager.close()
    reopened = RepositoryManager(str(root))
    if abort:
        ops.abort_rebase(reopened)
        assert reopened.repo.head.target == local
        assert (root / "hello.txt").read_bytes() == b"local\n"
    else:
        (root / "hello.txt").write_bytes(b"resolved\n")
        reopened.repo.index.add("hello.txt")
        reopened.repo.index.write()
        assert ops.complete_rebase_continue(reopened) is ops.RebaseContinueResult.COMPLETED
        assert reopened.repo.head.peel().parent_ids == [remote]
        assert (root / "hello.txt").read_bytes() == b"resolved\n"
    assert not (root / ".git/hook-ran").exists()
    assert reopened.repo.head.shorthand == "main" and reopened.repo.status() == {}
    assert not ops.is_rebase_in_progress(reopened)
    assert not (root / ".git/REBASE_HEAD").exists()


def test_reject_invalid_strategy_stale_fetch_or_symbolic_tracking(routes, monkeypatch):
    manager, server, _ = routes
    _advance(server)
    head = manager.repo.head.target
    preview = ops.prepare_pull(manager)
    calls = []
    monkeypatch.setattr(ops, "fetch", lambda *a, **k: calls.append(a))
    with pytest.raises(GitError):
        ops.pull(manager, strategy="unknown")
    assert calls == []
    with pytest.raises(GitError, match="Fetch did not update"):
        ops.prepare_pull(manager)
    assert len(calls) == 1
    manager.repo.create_reference(_TRACKING, "refs/heads/main", force=True)
    with pytest.raises(GitError, match="direct remote-tracking"):
        ops.prepare_pull(manager)
    with pytest.raises(GitError):
        ops.apply_pull(manager, preview, "merge")
    assert len(calls) == 1 and manager.repo.head.target == head


def test_sha256_is_refused_before_network(repo256, monkeypatch):
    manager = RepositoryManager(str(repo256))
    monkeypatch.setattr(ops, "fetch", lambda *_a, **_kw: pytest.fail("unexpected fetch"))
    with pytest.raises(GitError, match="SHA-256"):
        ops.prepare_pull(manager)


@pytest.mark.parametrize("change", ["unstaged", "staged", "todo"])
def test_rebase_does_not_consume_foreign_edits_or_changed_todo(routes, change):
    manager, server, root = routes
    _local(manager, "hello.txt")
    _advance(server, "hello.txt")
    with pytest.raises(RebaseConflictError):
        ops.pull(manager, strategy="rebase")
    repo = manager.repo
    (root / "hello.txt").write_bytes(b"resolution\n")
    repo.index.add("hello.txt")
    repo.index.write()
    if change == "todo":
        todo = root / ".git/rebase-merge/git-rebase-todo"
        todo.write_bytes(b"exec echo not-allowed > unexpected\n")
    else:
        (root / "incoming").write_bytes(b"unrelated\n")
        if change == "staged":
            repo.index.add("incoming")
            repo.index.write()
        else:
            (root / "hello.txt").write_bytes(b"unstaged resolution\n")
    with pytest.raises(GitError):
        ops.complete_rebase_continue(manager)
    if change != "unstaged":
        with pytest.raises(GitError):
            ops.abort_rebase(manager)
    assert ops.is_rebase_in_progress(manager)
    assert not (root / "unexpected").exists()
    if change != "todo":
        assert (root / "incoming").read_bytes() == b"unrelated\n"


def test_rebase_pause_advances_through_two_conflicting_picks(routes):
    manager, server, root = routes
    _local(manager, "hello.txt", b"step 1\n", "first")
    _local(manager, "hello.txt", b"step 2\n", "second")
    remote = _advance(server, "hello.txt")
    (root / "notes").write_bytes(b"unrelated\n")
    with pytest.raises(RebaseConflictError):
        ops.pull(manager, strategy="rebase")
    repo = manager.repo
    for step, expected in enumerate((
        ops.RebaseContinueResult.CONFLICTS_REMAIN, ops.RebaseContinueResult.COMPLETED,
    )):
        assert ops.conflicting_paths(manager) == ["hello.txt"]
        (root / "hello.txt").write_bytes(f"combined {step}\n".encode())
        repo.index.add("hello.txt")
        repo.index.write()
        assert ops.complete_rebase_continue(manager) is expected
    assert repo.head.peel().parents[0].parent_ids == [remote]
    assert not (root / ".git/REBASE_HEAD").exists()
    assert (root / "notes").read_bytes() == b"unrelated\n"


def test_fast_forward_rechecks_changes_hidden_by_assume_unchanged(routes):
    manager, server, root = routes
    _advance(server, "hello.txt")
    preview = ops.prepare_pull(manager)
    subprocess.run(
        ["git", "-C", str(root), "update-index", "--assume-unchanged", "--", "hello.txt"],
        check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    (root / "hello.txt").write_bytes(b"unstaged\n")
    with pytest.raises(GitError):
        ops.apply_pull(manager, preview, "ff-only")
    assert (root / "hello.txt").read_bytes() == b"unstaged\n"
    assert str(manager.repo.head.target) == preview.head


def test_restore_pull_uses_recorded_tips_even_after_removing_the_remote(routes):
    manager, server, root = routes
    before = manager.head_commit.sha
    fetched = str(_advance(server))
    ops.pull(manager, strategy="ff-only")
    manager.repo.remotes.delete("mirror")
    (root / "notes").write_bytes(b"keep")
    ops.restore_pull(manager, "refs/heads/main", fetched, before, "undo the pull")
    assert manager.head_commit.sha == before and not (root / "incoming").exists()
    ops.restore_pull(manager, "refs/heads/main", before, fetched, "redo the pull")
    assert manager.head_commit.sha == fetched and (root / "incoming").exists()
    assert (root / "notes").read_bytes() == b"keep"


@pytest.mark.parametrize("reason", [
    "assume-unchanged", "skip-worktree", "HEAD.lock", "refs/heads/main.lock", "index.lock",
    "other-worktree", "other-branch", "wrong-sha", "missing-target",
])
def test_restore_pull_refuses_unsafe_or_foreign_checkouts(routes, reason):
    manager, server, root = routes
    repo = manager.repo
    before = manager.head_commit.sha
    fetched = str(_advance(server, "hello.txt"))
    ops.pull(manager, strategy="ff-only")
    if reason in {"assume-unchanged", "skip-worktree"}:
        subprocess.run(
            ["git", "-C", str(root), "update-index", "--" + reason, "--", "hello.txt"],
            check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        (root / "hello.txt").write_bytes(b"local edit")
    elif reason.endswith(".lock"):
        (root / ".git" / reason).write_bytes(b"owned by Git")
    elif reason == "other-worktree":
        other = root.parent / "other"
        branch = repo.create_branch("secondary", repo.head.peel())
        repo.add_worktree("secondary", str(other), branch)
        # Simulate another tool attaching the same branch despite Git's
        # ordinary worktree checkout guard. Both branches share this tip.
        subprocess.run(
            ["git", "-C", str(other), "symbolic-ref", "HEAD", "refs/heads/main"],
            check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    elif reason == "other-branch":
        repo.create_branch("secondary", repo.head.peel())
        repo.set_head("refs/heads/secondary")
    elif reason == "missing-target":
        before = "a" * 40
    elif reason == "wrong-sha":
        fetched = before
    old = repo.head.target
    content = (root / "hello.txt").read_bytes()
    with pytest.raises(GitError):
        ops.restore_pull(manager, "refs/heads/main", fetched, before, "undo the pull")
    assert repo.head.target == old and (root / "hello.txt").read_bytes() == content
    if reason.endswith(".lock"):
        assert (root / ".git" / reason).read_bytes() == b"owned by Git"
