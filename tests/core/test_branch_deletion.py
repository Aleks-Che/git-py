"""Local branch deletion safety across worktrees and object formats."""

import subprocess

import pytest
from src.core.branch_deletion import inspect_branch_deletion
from src.core.exceptions import GitError
from src.core.operations import delete_branch
from src.core.repository import RepositoryManager


def test_force_cannot_delete_a_checked_out_branch(committed_repo, linked_worktree):
    linked_name = linked_worktree.head_info()[1]
    for manager, current, other in (
        (committed_repo, "main", linked_name),
        (linked_worktree, linked_name, "main"),
    ):
        with pytest.raises(GitError, match="current branch"):
            delete_branch(manager, current, force=True)
        with pytest.raises(GitError, match="worktree"):
            delete_branch(manager, other, force=True)
        assert manager.repo.lookup_branch(current)
        assert manager.repo.lookup_branch(other)


def test_unmerged_and_moved_branch_are_protected(committed_repo):
    repo = committed_repo.repo
    head = repo.head.peel()
    topic = repo.create_branch("topic", head)
    tip = repo.create_commit(topic.name, head.author, head.author, "new", head.tree_id, [head.id])
    preview = inspect_branch_deletion(committed_repo, "topic", None)
    assert preview.local.unmerged == 1
    assert preview.local.sha == str(tip)
    with pytest.raises(GitError, match="not merged"):
        delete_branch(repo, "topic")
    with pytest.raises(GitError, match="changed"):
        delete_branch(repo, "topic", force=True, expected_sha=str(head.id))
    assert repo.lookup_branch("topic").target == tip


def test_sha256_deletion_uses_head_as_base(repo256):
    def git(*args):
        subprocess.run(["git", "-C", str(repo256), *args], check=True)

    git("commit", "--allow-empty", "-m", "root")
    git("checkout", "-b", "topic")
    git("commit", "--allow-empty", "-m", "topic")
    git("checkout", "main")
    manager = RepositoryManager(str(repo256))
    plan = inspect_branch_deletion(manager, "topic", None)
    assert plan.local.unmerged == 1
    with pytest.raises(GitError, match="not merged"):
        delete_branch(manager, "topic")
    with pytest.raises(GitError, match="current branch"):
        delete_branch(manager, "main", force=True)
    assert delete_branch(manager, "topic", force=True) == plan.local.sha
    assert [b.name for b in manager.branches] == ["main"]
