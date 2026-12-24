"""Squash and Drop on SSH checkouts, including the 2026-09-05 regression cases."""
from __future__ import annotations

import pytest
from src.core.exceptions import DirtyWorkTreeError, GitError, RebaseConflictError
from src.core.remote import rewrite
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport, SshTransport


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_squash_tip_excludes_unrelated_staged_and_dirty_changes(interactive_history):
    root, git = interactive_history
    tip, older, base, _ = git("rev-list", "HEAD").splitlines()
    git("branch", "keep", tip)
    git("config", "user.name", "Server committer")
    git("config", "commit.gpgSign", "true")
    (root / "unrelated.txt").write_bytes(b"selected\n")
    git("add", "unrelated.txt")
    (root / "unrelated.txt").write_bytes(b"working\n")
    (root / "two").write_bytes(b"modified\n")
    index = (root / ".git/index").read_bytes()
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        changes = repo.get_raw_status()
        result = rewrite.squash_commits(repo, [tip, older], "Both changes\n\nДетали")
        assert repo.head_info() == (result.sha, "main")
        assert result.parents == [base] and len(result.sha) == len(tip)
        assert result.author_name == "Test" and result.committer_name == "Server committer"
        assert repo.get_raw_status() == changes
    assert (root / ".git/index").read_bytes() == index
    assert (root / "two").read_bytes() == b"modified\n"
    assert (root / "unrelated.txt").read_bytes() == b"working\n"
    assert git("show", ":unrelated.txt") == "selected"
    assert git("rev-parse", "HEAD^{tree}") == git("rev-parse", "keep^{tree}")
    assert git("rev-parse", "keep") == tip


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_middle_range_with_abbrev_12_reconnects_children_and_merge(interactive_history):
    root, git = interactive_history
    tip, newer, older, base = git("rev-list", "HEAD").splitlines()
    git("config", "core.abbrev", "12")
    git("checkout", "-q", "-b", "side", base)
    (root / "third").write_bytes(b"independent\n")
    git("add", "third")
    git("commit", "-q", "-m", "side branch")
    side = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    git("merge", "--no-ff", "-m", "combine", "side")
    tree = git("rev-parse", "HEAD^{tree}")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        result = rewrite.squash(repo, [newer[:12], older[:12]], "shared")
        assert result.message == "shared" and result.parents == [base]
        assert repo.head_commit.message.strip() == "combine"
        assert repo.head_commit.parents[1] == side
        assert git("rev-parse", "HEAD~2") == result.sha != git("rev-parse", "HEAD")
        assert git("rev-parse", "HEAD~1^{tree}") == git("rev-parse", f"{tip}^{{tree}}")
        assert git("log", "-1", "--format=%s", "HEAD~1") == "modify two"
        assert git("rev-parse", "HEAD^{tree}") == tree
        assert not repo.get_raw_status()


def test_server_shell_uses_literal_stdin_and_no_editors(interactive_history, ssh_shell):
    root, git = interactive_history
    tip, newer, older, base = git("rev-list", "HEAD").splitlines()
    git("config", "core.editor", "touch ran-editor")
    git("config", "sequence.editor", "touch ran-sequence-editor")
    hooks = root / ".git/hooks"
    hooks.mkdir(exist_ok=True)
    hook = hooks / "reference-transaction"
    hook.write_bytes(b"#!/bin/sh\ntouch ran-hook\nexit 1\n")
    hook.chmod(0o755)
    git("config", "core.hooksPath", ".git/hooks")
    text = "Squashed title\n\nсуммы '$(touch injected)' $HOME\n--help"
    transport = SshTransport(SshTarget("example.invalid"), root.name, control_master=False)
    with RemoteRepositoryManager(transport) as repo:
        repo.open()
        result = rewrite.squash(repo, [newer, older], text)
        assert result.message == text and result.parents == [base]
        assert repo.head_commit.parents == [result.sha]
        assert repo.head_commit.sha != tip
        rewrite.drop(repo, repo.head_commit.sha)
        assert repo.head_info() == (result.sha, "main")
    assert not any("Squashed title" in cmd for cmd in ssh_shell)
    assert not any(root.glob("ran-*")) and not (root / "injected").exists()


@pytest.mark.parametrize("mode", ["switch", "move", "offline"])
def test_squash_cannot_publish_after_external_change(interactive_history, mode, monkeypatch):
    root, git = interactive_history
    head, top, older, base = git("rev-list", "HEAD").splitlines()
    git("branch", "other", head)
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        original = rewrite.run

        def intercept(repo, args, **kwargs):
            result = original(repo, args, **kwargs)
            if args[0] == "hash-object":
                if mode == "switch":
                    git("symbolic-ref", "HEAD", "refs/heads/other")
                elif mode == "move":
                    git("update-ref", "refs/heads/main", base)
                else:
                    raise GitError("offline")
            return result

        monkeypatch.setattr(rewrite, "run", intercept)
        with pytest.raises(GitError, match="HEAD|offline"):
            rewrite.squash_commits(repo, [top, older], "Do not publish")
        assert git("rev-parse", "main") == (base if mode == "move" else head)
        assert git("rev-parse", "other") == head


def test_squash_cannot_publish_truncated_stdin(interactive_history, monkeypatch):
    root, git = interactive_history
    head, older, *_ = git("rev-list", "HEAD").splitlines()
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        original = rewrite.run

        def truncate(repo, args, **kwargs):
            if args[0] == "hash-object":
                kwargs["stdin_bytes"] = kwargs["stdin_bytes"][:-1]
            return original(repo, args, **kwargs)

        monkeypatch.setattr(rewrite, "run", truncate)
        with pytest.raises(GitError, match="complete commit"):
            rewrite.squash_commits(repo, [head, older], "full message")
    assert git("rev-parse", "HEAD") == head


def test_squash_shallow_boundary_does_not_restore_hidden_parent(interactive_history):
    root, git = interactive_history
    tip, older, *_ = git("rev-list", "HEAD").splitlines()
    (root / ".git/shallow").write_bytes(f"{older}\n".encode())
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        with pytest.raises(GitError, match="shallow"):
            rewrite.squash_commits(repo, [tip, older], "Too far")
    assert git("rev-parse", "HEAD") == tip


def test_rewrite_rejects_bad_range_other_branch_and_detached_head(interactive_history):
    root, git = interactive_history
    head, newer, older, base = git("rev-list", "HEAD").splitlines()
    git("checkout", "-q", "-b", "other", older)
    git("commit", "-q", "--allow-empty", "-m", "other")
    other = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        for selected, message in (
            ([newer], "at least two"), ([older, base], "root"), ([head, older], "contiguous"),
            ([other, older], "ancestors"), ([older, newer], "contiguous"),
        ):
            with pytest.raises(GitError, match=message):
                rewrite.squash(repo, selected, "Try")
        with pytest.raises(GitError, match="current branch"):
            rewrite.drop(repo, other)
        for text in ("", " ", "bad\0text", "\udcff"):
            with pytest.raises(GitError, match="message"):
                rewrite.squash(repo, [head, newer], text)
        with pytest.raises(GitError, match="root"):
            rewrite.drop(repo, base)
        assert git("rev-parse", "main") == head
        git("checkout", "-q", "--detach")
        repo.refresh()
        with pytest.raises(GitError, match="detached"):
            rewrite.squash(repo, [head, newer], "Try")
        with pytest.raises(GitError, match="detached"):
            rewrite.drop(repo, head)


def test_merge_edges_inside_rewrite_range_are_not_discarded(interactive_history):
    root, git = interactive_history
    tip, middle, older, _ = git("rev-list", "HEAD").splitlines()
    git("checkout", "-q", "-b", "other", older)
    git("commit", "-q", "--allow-empty", "-m", "branch")
    git("checkout", "-q", "main")
    git("merge", "--no-ff", "-m", "merge other", "other")
    head = git("rev-parse", "HEAD")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        for sha in (head, middle):
            with pytest.raises(GitError, match="merge"):
                rewrite.drop(repo, sha)
        for selected in ([head, tip], [middle, older]):
            with pytest.raises(GitError, match="merge"):
                rewrite.squash(repo, selected, "Try")
    assert git("rev-parse", "main") == head


@pytest.mark.parametrize("staged", [True, False])
def test_drop_tip_refuses_dirty_changes(interactive_history, staged):
    root, git = interactive_history
    tip = git("rev-parse", "HEAD")
    (root / "one").write_bytes(b"keep\n")
    if staged:
        git("add", "one")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        with pytest.raises(DirtyWorkTreeError):
            rewrite.drop_commit(repo, tip)
    assert git("rev-parse", "HEAD") == tip
    assert (root / "one").read_bytes() == b"keep\n"
    if staged:
        assert git("show", ":one") == "keep"


def test_drop_tip_preserves_ignored_collision(interactive_history):
    root, git = interactive_history
    git("rm", "one")
    git("commit", "-m", "delete one")
    tip = git("rev-parse", "HEAD")
    (root / ".git/info/exclude").write_bytes(b"one\n")
    (root / "one").write_bytes(b"keep\n")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        with pytest.raises(DirtyWorkTreeError):
            rewrite.drop_commit(repo, tip)
    assert git("rev-parse", "HEAD") == tip and (root / "one").read_bytes() == b"keep\n"


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_drop_tip_then_middle_replays_children(interactive_history):
    root, git = interactive_history
    tip, middle, older, _ = git("rev-list", "HEAD").splitlines()
    git("commit", "--allow-empty", "-m", "empty")
    (root / "scratch").write_bytes(b"untracked")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        rewrite.drop_commit(repo, repo.head_commit.sha)
        assert repo.head_info() == (tip, "main")
        rewrite.drop_commit(repo, middle)
        assert repo.head_commit.parents == [older]
        assert repo.head_commit.message.strip() == "modify two"
    assert (root / "one").read_bytes() == b"prerequisite\n"
    assert (root / "two").read_bytes() == b"modify two\n"
    assert (root / "scratch").read_bytes() == b"untracked"


def test_drop_preserves_ignored_collision_with_intermediate_commit(interactive_history):
    root, git = interactive_history
    removed = git("rev-parse", "HEAD~1")
    (root / "intermediate").write_bytes(b"added\n")
    git("add", "intermediate")
    git("commit", "-m", "add intermediate file")
    git("rm", "intermediate")
    git("commit", "-m", "remove intermediate file")
    tip = git("rev-parse", "HEAD")
    (root / ".git/info/exclude").write_bytes(b"intermediate\n")
    (root / "intermediate").write_bytes(b"keep\n")
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        with pytest.raises(DirtyWorkTreeError):
            rewrite.drop_commit(repo, removed)
    assert git("rev-parse", "HEAD") == tip and (root / "intermediate").read_bytes() == b"keep\n"


def test_drop_middle_rebase_conflict_lists_actual_paths(interactive_history):
    root, git = interactive_history
    _, _, removed, _ = git("rev-list", "HEAD").splitlines()
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        with pytest.raises(RebaseConflictError) as error:
            rewrite.drop_commit(repo, removed)
        assert error.value.conflicting_paths == ["one"]
        assert repo.is_rebase_in_progress()
