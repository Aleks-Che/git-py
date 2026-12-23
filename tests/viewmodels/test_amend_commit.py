"""Undo and Redo must only restore the reviewed ref, never a saved worktree."""
import subprocess
from pathlib import Path

import pygit2
import pytest
from src.core.amend import preview_amend
from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.viewmodels.commands import AmendCommitCommand, CommandProcessor, GitCommand


def test_exact_roundtrip_keeps_later_staged_and_working_edits(committed_repo):
    repo = committed_repo
    r = repo.repo
    file = Path(repo.path) / "hello.txt"
    file.write_bytes(b"partial")
    repo.stage_file(file.name)
    review = preview_amend(repo)
    file.write_bytes(b"unstaged")
    command = AmendCommitCommand(repo, "amended\n\nbody", review)
    processor = CommandProcessor(max_undo=20)
    assert isinstance(command, GitCommand)
    processor.execute(command)
    assert command.new_sha == str(r.head.target) != command.old_sha == review.sha
    amended = r.head.peel(pygit2.Commit)
    assert r[amended.tree[file.name].id].data == b"partial"
    assert file.read_bytes() == b"unstaged"
    assert review.sha[:10] in command.name and "body" not in command.name
    file.write_bytes(b"new staged")
    repo.stage_file(file.name)
    file.write_bytes(b"new working")
    index = Path(r.path) / "index"
    saved = index.read_bytes()
    for _ in range(2):
        assert processor.peek_undo_command() is command and processor.undo()
        assert str(r.head.target) == review.sha
        assert index.read_bytes() == saved and file.read_bytes() == b"new working"
        assert processor.peek_redo_command() is command and processor.redo()
        assert r.head.target == amended.id
        assert index.read_bytes() == saved and file.read_bytes() == b"new working"


def test_stale_execute_never_enters_history(committed_repo):
    repo = committed_repo
    review = preview_amend(repo)
    cmd = AmendCommitCommand(repo, "rejected", review)
    (Path(repo.path) / "hello.txt").write_bytes(b"new staged")
    repo.stage_file("hello.txt")
    processor = CommandProcessor(max_undo=20)
    with pytest.raises(GitError, match="index"):
        processor.execute(cmd)
    assert not processor.can_undo and not processor.can_redo
    assert cmd.new_sha is None and str(repo.repo.head.target) == review.sha


def test_identical_commit_is_noop(committed_repo):
    repo = committed_repo
    original = repo.repo.head.peel(pygit2.Commit)
    command = AmendCommitCommand(
        repo, original.message, preview_amend(repo), committer=original.committer,
    )
    processor = CommandProcessor(max_undo=20)
    processor.execute(command)
    assert command.new_sha == str(original.id) and not processor.can_undo


@pytest.mark.parametrize("redo", [False, True])
@pytest.mark.parametrize("change", [
    "tip", "branch", "CHERRY_PICK_HEAD", "REVERT_HEAD", "sequencer",
])
def test_changed_context_blocks_history_without_losing_command(committed_repo, change, redo):
    repo = committed_repo
    r = repo.repo
    command = AmendCommitCommand(repo, "mine", preview_amend(repo))
    processor = CommandProcessor(max_undo=20)
    errors = []
    processor.error_occurred.connect(errors.append)
    processor.execute(command)
    if redo:
        assert processor.undo()
    tip = r.head.peel(pygit2.Commit)
    if change == "tip":
        r.create_commit("HEAD", tip.author, tip.committer, "external", tip.tree_id, [tip.id])
    elif change == "branch":
        r.create_branch("same-sha", tip)
        r.set_head("refs/heads/same-sha")
    elif change == "sequencer":
        (Path(r.path) / change).mkdir()
    else:
        (Path(r.path) / change).write_text(f"{tip.id}\n", encoding="ascii")
    expected = r.head.name, r.head.target
    if redo:
        assert not processor.redo() and processor.peek_redo_command() is command
    else:
        assert not processor.undo() and processor.peek_undo_command() is command
    assert errors and (r.head.name, r.head.target) == expected


def test_linked_worktree_undo_does_not_move_main(committed_repo, linked_worktree):
    main = committed_repo.repo.head.target
    processor = CommandProcessor(max_undo=20)
    preview = preview_amend(linked_worktree)
    assert preview.branch == "agents-ide/run/test-worktree"
    with pytest.raises(GitError, match="Repository"):
        processor.execute(AmendCommitCommand(committed_repo, "wrong worktree", preview))
    command = AmendCommitCommand(linked_worktree, "new subject", preview)
    processor.execute(command)
    assert linked_worktree.repo.head.target != main == committed_repo.repo.head.target
    assert processor.undo() and linked_worktree.repo.head.target == main
    assert processor.redo() and str(linked_worktree.repo.head.target) == command.new_sha
    assert committed_repo.repo.head.target == main


def test_sha256_exact_undo_redo_with_staged_delete(repo256):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo256), *args]).decode().strip()

    file = repo256 / "doc"
    file.write_bytes(b"initial")
    git("add", file.name)
    git("commit", "-m", "root")
    git("rm", "--cached", file.name)
    repo = RepositoryManager(str(repo256))
    index = repo256 / ".git" / "index"
    saved = index.read_bytes()
    preview = preview_amend(repo)
    assert preview.staged_paths == ("doc",)
    command = AmendCommitCommand(repo, "amended", preview)
    processor = CommandProcessor(max_undo=20)
    processor.execute(command)
    assert not git("ls-tree", "HEAD")
    assert processor.undo() and git("rev-parse", "HEAD") == preview.sha
    assert processor.redo() and git("rev-parse", "HEAD") == command.new_sha
    assert file.read_bytes() == b"initial" and index.read_bytes() == saved
