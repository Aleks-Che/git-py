"""R4 ref and commit operations on real local Git and a POSIX login-shell fixture."""
from __future__ import annotations

from pathlib import Path

import pygit2
import pytest
from src.core.exceptions import DirtyWorkTreeError, GitError, InvalidRefError
from src.core.remote import operations as ops
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport, SshTransport


@pytest.fixture
def remote(committed_repo):
    with RemoteRepositoryManager(LocalTransport(committed_repo.path)) as repo:
        repo.open()
        yield repo


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_full_oid_identity_index_only_and_detached_commit(interactive_history):
    root, git = interactive_history
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        git("config", "user.name", "Author on server")
        git("config", "user.email", "author@example.org")
        git("config", "commit.gpgSign", "true")
        (root / "one").write_bytes(b"staged")
        git("add", "one")
        (root / "one").write_bytes(b"unstaged")
        repo.open()
        before = git("rev-parse", "HEAD")
        new = ops.commit_changes(repo, "A new line", stage_all=False)
        assert len(new.sha) == len(before)
        assert new.parents == [before] and new.author_name == "Author on server"
        assert new.committer_email == "author@example.org"
        assert git("show", "HEAD:one") == "staged"
        assert (root / "one").read_bytes() == b"unstaged"
        (root / "new").write_bytes(b"untracked")
        new = ops.commit_changes(repo, "Tracked only")
        assert git("show", "HEAD:one") == "unstaged" and not git("ls-files", "new")
        assert ops.checkout_commit(repo, before) is None
        detached = ops.commit_changes(repo, "Detached", stage_all=False)
        assert repo.head_info() == (detached.sha, "HEAD")
        assert git("rev-parse", "main") == new.sha
        assert ops.checkout_branch(repo, "main") is None
        assert (root / "new").read_bytes() == b"untracked"


def test_real_ssh_shell_initial_commit_hooks_and_literal_names(ssh_shell, tmp_git_repo):
    hooks = tmp_git_repo / ".git/hooks"
    hooks.mkdir(exist_ok=True)
    for name in ("pre-commit", "post-commit", "post-checkout", "reference-transaction"):
        path = hooks / name
        path.write_text("#!/bin/sh\ntouch hook-ran\nexit 1\n", encoding="ascii", newline="\n")
        path.chmod(0o755)
    local = pygit2.Repository(str(tmp_git_repo))
    local.config["core.hooksPath"] = ".git/hooks"
    (tmp_git_repo / "a").write_bytes(b"initial")
    local.index.add("a")
    local.index.write()
    author = pygit2.Signature("Tester", "tester@example.org", 1700000000, -180)
    server = SshTransport(SshTarget("example.invalid"), "repo", control_master=False)
    with RemoteRepositoryManager(server) as repo:
        repo.open()
        text = "Release details\n\n$(touch message-ran) & $PATH\n--help"
        new = ops.commit_changes(repo, text, author=author, stage_all=False)
        assert not new.parents and repo.head_info() == (new.sha, "main")
        assert local.head.peel().message == text
        assert local.head.peel().author.offset == -180
        assert not any("Release details" in cmd for cmd in ssh_shell)
        branch = "team/$HOME;'branch"
        ops.create_branch(repo, branch)
        assert ops.checkout_branch(repo, branch) is None
        assert repo.head_info() == (new.sha, branch)
        assert ops.rename_branch(repo, branch, "team/two") == "team/two"
        assert repo.head_info() == (new.sha, "team/two")
        assert ops.checkout_branch(repo, "main") is None
        assert ops.delete_branch(repo, "team/two") == new.sha
        assert not (tmp_git_repo / "hook-ran").exists()
        assert not (tmp_git_repo / "message-ran").exists()


def test_stale_index_with_unchanged_status_cannot_be_committed(committed_repo):
    repo = committed_repo.repo
    file = Path(committed_repo.path) / "hello.txt"
    file.write_bytes(b"approved")
    repo.index.add("hello.txt")
    repo.index.write()
    before = repo.head.target
    with RemoteRepositoryManager(LocalTransport(committed_repo.path)) as server:
        server.open()
        file.write_bytes(b"unreviewed")
        repo.index.add("hello.txt")
        repo.index.write()
        with pytest.raises(GitError, match="index changed"):
            ops.commit_changes(server, "Do not commit", stage_all=False)
    assert repo.head.target == before


def test_index_change_during_write_tree_is_not_published(remote, committed_repo, monkeypatch):
    repo = committed_repo.repo
    start = repo.head.peel()
    run = remote.transport.run_guarded

    def race(args, **kwargs):
        if args[-1] != "write-tree":
            return run(args, **kwargs)
        (Path(remote.path) / "hello.txt").write_bytes(b"unexpected change")
        repo.index.add("hello.txt")
        repo.index.write()
        result = run(args, **kwargs)
        repo.index.read_tree(start.tree)
        repo.index.write()
        return result

    monkeypatch.setattr(remote.transport, "run_guarded", race)
    with pytest.raises(GitError, match="index changed"):
        ops.commit_changes(remote, "Unreviewed", stage_all=False)
    assert repo.head.target == start.id


def test_reject_occupied_branch_unmerged_and_changed_tip(committed_repo, linked_worktree):
    repo = committed_repo.repo
    head = repo.head.peel()
    unmerged = repo.create_branch("topic", head)
    extra = repo.create_commit(unmerged.name, head.author, head.author, "private",
                               head.tree_id, [head.id])
    with RemoteRepositoryManager(LocalTransport(committed_repo.path)) as server:
        server.open()
        with pytest.raises(GitError, match="not merged"):
            ops.delete_branch(server, "topic")
        with pytest.raises(GitError, match="changed"):
            ops.delete_branch(server, "topic", force=True, expected_sha=str(head.id))
        with pytest.raises(GitError):
            ops.delete_branch(server, linked_worktree.repo.head.shorthand, force=True)
        assert linked_worktree.repo.head.target == head.id
        assert repo.lookup_branch("topic").target == extra
        assert ops.delete_branch(server, "topic", force=True, expected_sha=str(extra)) == str(extra)


def test_hard_reset_and_checkout_preserve_ignored_collision(committed_repo):
    root = Path(committed_repo.path)
    repo = committed_repo.repo
    old = repo.head.peel()
    repo.create_branch("old", old)
    (root / "hello.txt").unlink()
    (root / ".gitignore").write_bytes(b"/hello.txt\n")
    repo.index.remove("hello.txt")
    repo.index.add(".gitignore")
    repo.index.write()
    tip = repo.create_commit("HEAD", old.author, old.author, "ignore",
                             repo.index.write_tree(), [old.id])
    (root / "hello.txt").write_bytes(b"private")
    with RemoteRepositoryManager(LocalTransport(root)) as server:
        server.open()
        with pytest.raises(DirtyWorkTreeError):
            ops.reset(server, str(old.id), "hard")
        with pytest.raises(GitError):
            ops.checkout_branch(server, "old")
    assert repo.head.target == tip
    assert (root / "hello.txt").read_bytes() == b"private"


def test_reject_dirty_reset_invalid_mode_and_literal_branch_options(remote):
    target = remote.head_commit.parents[0]
    file = Path(remote.path) / "hello.txt"
    file.write_bytes(b"local edit")
    with pytest.raises(DirtyWorkTreeError):
        ops.reset(remote, target, "hard")
    with pytest.raises(GitError):
        ops.reset(remote, target, "--hard")
    assert ops.checkout_commit(remote, target) == {"dirty_files": ["hello.txt"]}
    for name in ("--force", "-D", "-", "@{-1}", "HEAD", "with spaces", "x\n"):
        with pytest.raises(InvalidRefError):
            ops.create_branch(remote, name)
    assert file.read_bytes() == b"local edit"
