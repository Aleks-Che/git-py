"""Parity of command history on a local checkout and a simulated SSH server."""
from __future__ import annotations

from pathlib import Path

import pygit2
import pytest
from src.core.exceptions import DirtyWorkTreeError, GitError, InvalidRefError
from src.core.remote.mutation import verify_snapshot
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.transport import LocalTransport
from src.viewmodels.commands import (
    CheckoutCommand,
    CheckoutCommitCommand,
    CommandProcessor,
    CommitCommand,
    CreateBranchCommand,
    DeleteBranchCommand,
    RenameBranchCommand,
)
from src.viewmodels.remote_reset_command import ResetCommand


@pytest.fixture
def remote(committed_repo):
    with RemoteRepositoryManager(LocalTransport(committed_repo.path)) as manager:
        manager.open()
        yield manager


def test_command_constructors_only_read_cached_snapshot(remote, monkeypatch):
    class NoTransport:
        def __getattr__(self, name):
            pytest.fail(f"Constructor tried to access the transport via {name}")

    with monkeypatch.context() as patch:
        patch.setattr(remote, "transport", NoTransport())
        sha, branch = remote.head_info()
        commands = [
            CommitCommand(remote, "draft"),
            CheckoutCommand(remote, branch),
            CheckoutCommitCommand(remote, sha),
            CreateBranchCommand(remote, "new", sha),
            DeleteBranchCommand(remote, branch),
            RenameBranchCommand(remote, branch, "other"),
            ResetCommand(remote, sha),
        ]
        assert all(command.is_remote and command.name for command in commands)


@pytest.mark.parametrize("ssh", [False, True])
def test_local_and_remote_commit_checkout_branch_history(qapp, committed_repo, remote, ssh):
    repo = remote if ssh else committed_repo
    sha, branch = repo.head_info()
    previous = repo.head_commit.parents[0]
    processor = CommandProcessor()
    processor.execute(CreateBranchCommand(repo, "feature/a", previous))
    processor.execute(RenameBranchCommand(repo, "feature/a", "feature/b"))
    processor.execute(CheckoutCommand(repo, "feature/b"))
    assert repo.head_info() == (previous, "feature/b")
    assert processor.undo() and repo.head_info() == (sha, branch)
    assert processor.redo() and repo.head_info() == (previous, "feature/b")
    processor.execute(CheckoutCommitCommand(repo, sha))
    assert repo.head_info() == (sha, "HEAD")
    assert processor.undo() and repo.head_info() == (previous, "feature/b")
    assert processor.undo() and repo.head_info() == (sha, branch)
    processor.execute(DeleteBranchCommand(repo, "feature/b"))
    assert not any(b.name == "feature/b" for b in repo.branches)
    assert processor.undo() and repo.get_commit("feature/b").sha == previous
    assert processor.redo() and not any(b.name == "feature/b" for b in repo.branches)
    author = pygit2.Signature("Example", "author@example.org", 1690000000, 330)
    committer = pygit2.Signature("Second", "second@example.org", 1700000000, -300)
    text = "Суммы по счетам\n\nDetails: 'quote' $PATH ; & | $(pwd)"
    processor.execute(CommitCommand(repo, text, author, committer))
    tip = repo.head_commit
    assert tip.message.rstrip() == text and tip.parents == [sha]
    assert (tip.author_name, tip.author_time) == ("Example", author.time)
    assert (tip.committer_email, tip.committer_time) == (committer.email, committer.time)
    assert processor.undo() and repo.head_info() == (sha, branch)
    assert processor.redo() and repo.head_info() == (tip.sha, branch)


@pytest.mark.parametrize("mode", ["soft", "mixed", "hard"])
def test_reset_undo_redo_preserves_exact_index_and_worktree(qapp, remote, mode):
    start, branch = remote.head_info()
    previous = remote.head_commit.parents[0]
    file = Path(remote.path) / "hello.txt"
    original = file.read_bytes()
    processor = CommandProcessor()
    processor.execute(ResetCommand(remote, previous, mode))
    assert remote.head_info() == (previous, branch)
    assert bool(remote.index_signature) == (mode == "soft")
    assert file.read_bytes() == (original.replace(b", world", b"") if mode == "hard" else original)
    assert processor.undo() and remote.head_info() == (start, branch)
    assert file.read_bytes() == original and not remote.get_raw_status()
    assert processor.redo() and remote.head_info() == (previous, branch)
    if mode == "hard":
        file.write_bytes(b"written after reset\n")
        assert not processor.undo() and processor.can_undo
        assert file.read_bytes() == b"written after reset\n"


def test_reject_undo_after_external_branch_change_at_same_commit(qapp, remote, committed_repo):
    manager = committed_repo.repo
    processor = CommandProcessor()
    processor.execute(CommitCommand(remote, "a new commit"))
    new = manager.head.peel()
    manager.create_branch("elsewhere", new)
    manager.set_head("refs/heads/elsewhere")
    remote.refresh()
    assert not processor.undo() and processor.can_undo
    assert manager.head.shorthand == "elsewhere" and manager.head.target == new.id


def test_reject_commit_redo_with_changed_index(qapp, remote, committed_repo):
    processor = CommandProcessor()
    processor.execute(CommitCommand(remote, "a new commit"))
    assert processor.undo()
    repo = committed_repo.repo
    (Path(remote.path) / "hello.txt").write_bytes(b"another edit")
    repo.index.add("hello.txt")
    repo.index.write()
    assert not processor.redo() and processor.can_redo
    assert repo[repo.index["hello.txt"].id].data == b"another edit"


def test_protect_checkout_history_and_detached_origin(qapp, remote, committed_repo):
    processor = CommandProcessor()
    first = remote.head_commit.parents[0]
    processor.execute(CheckoutCommitCommand(remote, first))
    processor.execute(CheckoutCommand(remote, "main"))
    file = Path(remote.path) / "hello.txt"
    saved = file.read_bytes()
    file.write_bytes(b"uncommitted")
    assert not processor.undo() and processor.can_undo
    assert file.read_bytes() == b"uncommitted"
    file.write_bytes(saved)
    assert processor.undo() and remote.head_info() == (first, "HEAD")
    committed_repo.repo.lookup_branch("main").set_target(pygit2.Oid(hex=first))
    remote.refresh()
    assert not processor.redo() and processor.can_redo
    assert remote.head_info() == (first, "HEAD")


def test_branch_settings_round_trip_and_review(qapp, remote, committed_repo):
    processor = CommandProcessor()
    repo = committed_repo.repo
    processor.execute(CreateBranchCommand(remote, "test/with.dots"))
    repo.config["branch.test/with.dots.remote"] = "origin"
    repo.config["branch.test/with.dots.merge"] = "refs/heads/main"
    assert not processor.undo() and processor.can_undo
    processor.execute(DeleteBranchCommand(remote, "test/with.dots"))
    assert not repo.lookup_branch("test/with.dots")
    assert processor.undo() and repo.lookup_branch("test/with.dots")
    assert repo.config["branch.test/with.dots.remote"] == "origin"
    assert repo.config["branch.test/with.dots.merge"] == "refs/heads/main"
    repo.config["branch.test/with.dots.remote"] = "another"
    assert not processor.redo() and processor.can_redo


def test_branch_tip_and_name_guards(qapp, remote, committed_repo):
    processor = CommandProcessor()
    repo = committed_repo.repo
    processor.execute(CreateBranchCommand(remote, "topic"))
    branch = repo.lookup_branch("topic")
    current = repo.head.peel()
    branch.set_target(current.parent_ids[0])
    assert not processor.undo() and processor.can_undo
    assert repo.lookup_branch("topic").target == current.parent_ids[0]
    with pytest.raises(GitError, match="current branch"):
        processor.execute(DeleteBranchCommand(remote, "main", force=True))
    with pytest.raises(InvalidRefError):
        processor.execute(CreateBranchCommand(remote, "-invalid"))
    with pytest.raises(InvalidRefError):
        processor.execute(CheckoutCommand(remote, "missing"))
    with pytest.raises(GitError, match="already exists"):
        processor.execute(RenameBranchCommand(remote, "topic", "main"))
    (Path(remote.path) / "hello.txt").write_bytes(b"uncommitted")
    with pytest.raises(DirtyWorkTreeError):
        processor.execute(CheckoutCommand(remote, "topic"))


def test_force_rename_restores_replaced_branch_and_rejects_reuse(qapp, remote, committed_repo):
    processor = CommandProcessor()
    previous = remote.head_commit.parents[0]
    processor.execute(CreateBranchCommand(remote, "a"))
    processor.execute(CreateBranchCommand(remote, "b", previous))
    processor.execute(RenameBranchCommand(remote, "a", "b", force=True))
    assert remote.get_commit("b").sha == remote.head_info()[0]
    assert processor.undo()
    assert remote.get_commit("b").sha == previous and remote.get_commit("a")
    assert processor.redo()
    committed_repo.repo.create_branch("a", committed_repo.repo.head.peel())
    assert not processor.undo() and processor.can_undo
    assert committed_repo.repo.lookup_branch("a") and committed_repo.repo.lookup_branch("b")


def test_tip_review_survives_worker_refresh(qapp, remote, committed_repo):
    repo = committed_repo.repo
    head = repo.head.peel()
    topic = repo.create_branch("topic", head)
    remote.refresh()
    pending = [
        CheckoutCommand(remote, "topic"),
        RenameBranchCommand(remote, "topic", "new"),
        DeleteBranchCommand(remote, "topic", force=True),
    ]
    topic.set_target(head.parent_ids[0])
    verify_snapshot(remote)
    processor = CommandProcessor()
    for command in pending:
        with pytest.raises(GitError, match="changed"):
            processor.execute(command)
    assert not processor.can_undo
    assert repo.lookup_branch("topic").target == head.parent_ids[0]
    assert repo.head.shorthand == "main"


def test_undo_forced_rename_of_checked_out_branch_with_deferred_refresh(qapp, remote):
    processor = CommandProcessor()
    before = remote.head_info()
    previous = remote.head_commit.parents[0]
    processor.execute(CreateBranchCommand(remote, "older", previous))
    remote.defer_refresh = True
    processor.execute(RenameBranchCommand(remote, "main", "older", force=True))
    remote.refresh()
    assert remote.head_info() == (before[0], "older")
    assert processor.undo()
    remote.refresh()
    assert remote.head_info() == before and remote.get_commit("older").sha == previous


def test_write_history_does_not_depend_on_final_refresh(qapp, remote, committed_repo):
    processor = CommandProcessor()
    repo = committed_repo.repo
    start = repo.head.peel()
    previous = str(start.parent_ids[0])
    repo.create_branch("topic", repo[start.parent_ids[0]])
    remote.refresh()
    remote.defer_refresh = True
    for command in (
        CheckoutCommand(remote, "topic"),
        CheckoutCommitCommand(remote, previous),
        ResetCommand(remote, previous, "hard"),
        CommitCommand(remote, "after refresh"),
    ):
        verify_snapshot(remote)
        processor.execute(command)
        assert repo.head.target != start.id
        # A later reconnect supplies a fresh snapshot, not the one used to write.
        remote.refresh()
        assert processor.undo() and repo.head.target == start.id
        remote.refresh()
        assert processor.redo() and repo.head.target != start.id
        remote.refresh()
        assert processor.undo() and repo.head.target == start.id
        remote.refresh()
