"""Guards around libgit2's whole-tree cleanup and verified restoration."""

import subprocess
from pathlib import Path

import pygit2
import pytest
from src.core.exceptions import GitError, StashSaveError
from src.core.reviewed_stash import review_stash, save_reviewed_wip, undo_reviewed_wip
from src.core.status import read_status


def _review(manager):
    return review_stash(manager, *manager.head_info(), tuple(read_status(manager.repo).items()))


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_hidden_worktree_edits_are_never_reset(committed_repo, flag):
    root = Path(committed_repo.path)
    subprocess.run(["git", "update-index", flag, "hello.txt"], cwd=root, check=True)
    (root / "hello.txt").write_bytes(b"hidden")
    (root / "visible.txt").write_bytes(b"visible")
    review = _review(committed_repo)
    assert dict(review.status) == {"visible.txt": pygit2.GIT_STATUS_WT_NEW}
    with pytest.raises(GitError, match="skip-worktree"):
        save_reviewed_wip(committed_repo, review, None)
    assert not committed_repo.stash_list
    assert (root / "hello.txt").read_bytes() == b"hidden"
    assert (root / "visible.txt").read_bytes() == b"visible"


def test_intent_to_add_cannot_silently_change_staging(committed_repo):
    root = Path(committed_repo.path)
    path = root / "new"
    path.write_bytes(b"partial addition")
    subprocess.run(["git", "add", "-N", "new"], cwd=root, check=True)
    before = read_status(committed_repo.repo)
    with pytest.raises(GitError, match="intent-to-add"):
        save_reviewed_wip(committed_repo, _review(committed_repo), None)
    assert path.read_bytes() == b"partial addition"
    assert read_status(committed_repo.repo) == before
    assert not committed_repo.stash_list


@pytest.mark.parametrize("staged", [False, True])
def test_whole_stash_restores_deletion_and_untracked_files(committed_repo, staged):
    root = Path(committed_repo.path)
    path = root / "hello.txt"
    path.unlink()
    if staged:
        committed_repo.stage_file("hello.txt")
    other = root / "новый [1].txt"
    other.write_bytes(b"\0binary\xff")
    review = _review(committed_repo)
    saved = save_reviewed_wip(committed_repo, review, None)
    assert path.exists() and not other.exists()
    undo_reviewed_wip(committed_repo, review, saved)
    assert not path.exists()
    assert other.read_bytes() == b"\0binary\xff"
    assert read_status(committed_repo.repo) == dict(review.status)
    assert not committed_repo.stash_list


def test_failed_check_after_save_reports_archive_and_keeps_remaining_work(
    committed_repo, monkeypatch,
):
    path = Path(committed_repo.path) / "hello.txt"
    path.write_bytes(b"archive")
    review = _review(committed_repo)
    original = pygit2.Repository.stash

    def save_then_edit(repo, *args, **kwargs):
        oid = original(repo, *args, **kwargs)
        path.write_bytes(b"later edit")
        return oid

    monkeypatch.setattr(pygit2.Repository, "stash", save_then_edit)
    with pytest.raises(StashSaveError) as error:
        save_reviewed_wip(committed_repo, review, None)
    assert error.value.saved_oid == committed_repo.stash_list[0].sha
    assert path.read_bytes() == b"later edit"


def test_restore_never_drops_unverified_stash(committed_repo, monkeypatch):
    path = Path(committed_repo.path) / "hello.txt"
    path.write_bytes(b"archive")
    review = _review(committed_repo)
    saved = save_reviewed_wip(committed_repo, review, None)
    original = pygit2.Repository.stash_apply

    def apply_then_edit(repo, *args, **kwargs):
        original(repo, *args, **kwargs)
        path.write_bytes(b"concurrent edit")

    monkeypatch.setattr(pygit2.Repository, "stash_apply", apply_then_edit)
    with pytest.raises(GitError, match="Undo stopped"):
        undo_reviewed_wip(committed_repo, review, saved)
    assert path.read_bytes() == b"concurrent edit"
    assert committed_repo.stash_list[0].sha == saved.oid
