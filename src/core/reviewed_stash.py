"""Stash the reviewed WIP and restore its index separately from working files."""
from __future__ import annotations

import hashlib
import stat
from dataclasses import dataclass
from pathlib import Path

import pygit2

from src.core.exceptions import GitError, StashSaveError
from src.core.operations import stash_drop, stash_oid_at, stash_push
from src.core.repository import RepositoryManager
from src.core.status import read_status, read_status_git

_Stamp = tuple[int, ...] | None
_Contents = tuple[tuple[str, int, bytes | None], ...]
_ERRORS = (OSError, KeyError, ValueError, pygit2.GitError)
_STALE = "The working files, index or branch changed. Review all changes before stashing."


@dataclass(frozen=True)
class StashReview:
    directory: str
    head: str
    branch: str
    status: tuple[tuple[str, int], ...]
    stamps: tuple[_Stamp, ...]
    entries: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class SavedWip:
    oid: str
    before: _Contents
    after: _Contents


def _stamp(path: Path) -> _Stamp:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise GitError("Stash All requires regular files. Check symlinks and submodules.")
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
    )


def _entry(index: pygit2.Index, path: str) -> tuple[str, int]:
    if path not in index:
        return "", 0
    entry = index[path]
    if entry.mode not in (0o100644, 0o100755):
        raise GitError("Stash All requires regular files. Check symlinks and submodules.")
    return str(entry.id), entry.mode


def review_stash(
    manager: RepositoryManager, head: str, branch: str, status: tuple[tuple[str, int], ...],
) -> StashReview:
    """Capture metadata for every displayed path. Read file contents only on the worker."""
    repo = manager.repo
    try:
        root = Path(repo.workdir)
        if _stamp(Path(repo.path) / "index") is None:
            raise GitError("Stash All requires an existing Git index.")
        # A Git refresh can replace the index solely to update its stat cache.
        # Compare actual entries for the WIP paths, not the index timestamp.
        index = repo.index
        stamps = []
        entries = []
        for path, flags in status:
            entry = _entry(index, path)
            stamp = _stamp(root / path)
            # A staged deletion may hide even an ignored replacement. libgit2 can
            # overwrite that file on cleanup without saving it in any stash tree.
            if flags & pygit2.GIT_STATUS_INDEX_DELETED and stamp is not None:
                raise GitError("A new file replaces a staged deletion. Review it before stashing.")
            if flags & pygit2.GIT_STATUS_INDEX_NEW and stamp is None:
                raise GitError("A newly staged file is missing. Review it before stashing.")
            stamps.append(stamp)
            entries.append(entry)
        return StashReview(repo.path, head, branch, status, tuple(stamps), tuple(entries))
    except _ERRORS as exc:
        raise GitError(f"Cannot inspect files for Stash All: {exc}") from exc


def _check(repo: pygit2.Repository, review: StashReview, *, clean: bool) -> None:
    if (repo.path != review.directory or repo.head_is_unborn
            or repo.head.shorthand != review.branch or str(repo.head.target) != review.head
            or repo.state() != pygit2.GIT_REPOSITORY_STATE_NONE):
        raise GitError("The branch, HEAD or Git operation changed. Review the changes again.")
    if not (Path(repo.path) / "index").is_file():
        raise GitError("Stash All requires an existing Git index.")
    if (Path(repo.path) / "index.lock").exists():
        raise GitError("The Git index is locked. Wait for the other operation to finish.")
    repo.index.read(force=True)
    # libgit2's whole-tree cleanup can silently overwrite changes hidden from
    # status, even on paths unrelated to the stash. Check the complete index.
    flags = read_status_git(repo.path, repo.workdir, "ls-files", "-v", "-z")
    if any(row and not row.startswith(b"H ") for row in flags.split(b"\0")):
        raise GitError("Stash All cannot preserve skip-worktree or assume-unchanged files.")
    if read_status(repo) != ({} if clean else dict(review.status)):
        if clean:
            raise GitError("Undo Stash All needs a clean working tree and index. Stash kept.")
        raise GitError("The list of staged or working files changed. Review the changes again.")


def _contents(repo: pygit2.Repository, review: StashReview) -> _Contents:
    """Compare exact stage entries and bytes without retaining copies of large files."""
    index = repo.index
    root = Path(repo.workdir).resolve()
    result = []
    for path, flags in review.status:
        oid, mode = _entry(index, path)
        if oid and flags & pygit2.GIT_STATUS_WT_NEW:
            raise GitError("Stage or unstage intent-to-add files before using Stash All.")
        target = root / path
        if target.resolve() != target:
            raise GitError("A link blocks Stash All. Review the working folder.")
        digest = None
        if stamp := _stamp(target):
            value = hashlib.sha256()
            value.update(str(stamp[2]).encode())
            with target.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    value.update(block)
            digest = value.digest()
        result.append((oid, mode, digest))
    return tuple(result)


def save_reviewed_wip(
    manager: RepositoryManager, review: StashReview, previous: SavedWip | None,
) -> SavedWip:
    repo = manager.repo
    try:
        _check(repo, review, clean=False)
        before = _contents(repo, review)
        # Undo recreates files. On Redo verify their contents instead of old timestamps.
        if previous is None:
            if review_stash(manager, review.head, review.branch, review.status) != review:
                raise GitError("File or index metadata changed. Review the changes again.")
        elif before != previous.before:
            raise GitError("The restored files or index changed. Redo stopped.")
        # Also consult the backend that will actually write and clean the
        # stash. If it sees additional changes, they were never reviewed.
        if repo.status() != dict(review.status):
            raise GitError(_STALE)
        oid = stash_push(manager, "WIP", include_untracked=True)
    except _ERRORS as exc:
        raise GitError(f"Could not stash changes: {exc}") from exc
    if not oid:
        raise GitError("Nothing was stashed. Review the current changes.")
    try:
        _check(repo, review, clean=True)
        return SavedWip(oid, before, _contents(repo, review))
    except (GitError, *_ERRORS) as exc:
        raise StashSaveError(
            f"Stash {oid[:12]} was saved. Check the remaining files before continuing.",
            details=str(exc), saved_oid=oid,
        ) from exc


def undo_reviewed_wip(manager: RepositoryManager, review: StashReview, saved: SavedWip) -> None:
    repo = manager.repo
    try:
        _check(repo, review, clean=True)
        if _contents(repo, review) != saved.after or stash_oid_at(manager, 0) != saved.oid:
            raise GitError("Stash or working files changed. Undo stopped without dropping a stash.")
    except _ERRORS as exc:
        raise GitError(f"Could not check stash {saved.oid[:12]}: {exc}") from exc
    try:
        # Default stash pop loses the distinction between staged and unstaged
        # edits. Apply first and drop only after both versions are verified.
        repo.stash_apply(0, reinstate_index=True)
        _check(repo, review, clean=False)
        if _contents(repo, review) != saved.before or stash_oid_at(manager, 0) != saved.oid:
            raise GitError("Restored files differ from the original versions.")
        stash_drop(manager, 0)
    except (GitError, *_ERRORS) as exc:
        raise GitError(
            f"Undo stopped while restoring stash {saved.oid[:12]}. "
            f"Check the remaining stash and changes: {exc}"
        ) from exc
