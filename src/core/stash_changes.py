"""Reversible local stash changes pinned to the original stash commit."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass

import pygit2

from src.core import operations
from src.core.discard import DiscardSnapshot, capture_file_change, checkout_selection
from src.core.exceptions import GitError, MergeConflictError
from src.core.repository import RepositoryManager, unwrap


@contextmanager
def _stash_repo(repo: RepositoryManager | pygit2.Repository):
    with unwrap(repo) as r:
        try:
            yield r
        except (pygit2.GitError, OSError, KeyError, ValueError) as exc:
            raise GitError(f"Stash operation failed: {exc}") from exc


@dataclass(frozen=True)
class StashEntry:
    oid: str
    message: str

    @classmethod
    def select(cls, repo: RepositoryManager, index: int, action: str) -> StashEntry:
        with _stash_repo(repo) as r:
            entries = r.listall_stashes()
            if not 0 <= index < len(entries):
                raise GitError(f"Stash {action} failed: no stash at index {index}.")
            entry = entries[index]
            return cls(str(entry.commit_id), entry.message.strip())

    def index(self, repo: pygit2.Repository, *, absent: bool = False) -> int | None:
        matches = [
            i for i, entry in enumerate(repo.listall_stashes())
            if str(entry.commit_id) == self.oid
        ]
        if absent and not matches:
            return None
        if absent or len(matches) != 1:
            raise GitError("The selected stash is missing, duplicated or already restored.")
        return matches[0]

    def restore(self, repo: pygit2.Repository) -> None:
        self.index(repo, absent=True)
        operations.restore_stash(repo, self.oid, self.message)
        self.index(repo)

    def drop(self, repo: pygit2.Repository) -> None:
        operations.stash_drop(repo, self.index(repo))


def _stash_files(
    repo: pygit2.Repository, oid: str, selection: set[str] | None = None,
) -> dict[str, pygit2.IndexEntry | None]:
    """Include staged, unstaged, deleted and third-parent untracked paths."""
    commit = repo[oid].peel(pygit2.Commit)
    parents = commit.parents
    if len(parents) not in (2, 3):
        raise GitError("Invalid stash commit.")
    entries = {}
    for tree in (parents[1].tree, commit.tree):
        for delta in repo.diff(parents[0].tree, tree).deltas:
            for side in (delta.old_file, delta.new_file):
                path = side.path
                if selection is not None and path not in selection:
                    continue
                if side.mode not in (0, 0o100644, 0o100755):
                    raise GitError(f"Cannot restore a symlink or submodule: {side.path!r}.")
                if path in entries:
                    continue
                try:
                    blob = commit.tree[path]
                except KeyError:
                    entries[path] = None
                else:
                    entries[path] = pygit2.IndexEntry(path, blob.id, blob.filemode)
    if len(parents) == 3:
        for delta in parents[2].tree.diff_to_tree(swap=True).deltas:
            item = delta.new_file
            if selection is not None and item.path not in selection:
                continue
            if item.mode not in (0o100644, 0o100755):
                raise GitError(f"Cannot restore a symlink or submodule: {item.path!r}.")
            entries[item.path] = pygit2.IndexEntry(item.path, item.id, item.mode)
    return entries


def apply_stash_files(
    repo: RepositoryManager | pygit2.Repository, oid: str, paths: tuple[str, ...],
    *, previous: DiscardSnapshot | None = None, undo: bool = False,
) -> DiscardSnapshot:
    with _stash_repo(repo) as r:
        StashEntry(oid, "").index(r)
        if previous is not None:
            previous.apply(r, undo=undo)
            return previous
        entries = _stash_files(r, oid, set(paths))
        for path in paths:
            if path not in entries:
                raise GitError(f"Path {path!r} not found in stash {oid[:8]!r}.")
        return checkout_selection(r, {path: entries[path] for path in paths})


def apply_stash(
    repo: RepositoryManager, entry: StashEntry, *, pop: bool,
    previous: DiscardSnapshot | None = None,
) -> DiscardSnapshot:
    with _stash_repo(repo) as r:
        if previous is not None:
            previous.verify(r, undo=False)
        paths = tuple(_stash_files(r, entry.oid))

        def apply() -> None:
            operations.stash_apply(r, entry.index(r))
            if conflicts := operations.conflicting_paths(r):
                raise MergeConflictError(
                    "Stash apply produced conflicts.", conflicting_paths=conflicts,
                )

        snapshot = capture_file_change(r, paths, apply)
        if pop:
            try:
                entry.drop(r)
            except GitError as exc:
                # The reflog may already have changed despite an I/O failure.
                # Never remove the applied files without a known-good archive.
                try:
                    entry.index(r)
                except GitError as check:
                    raise GitError(
                        f"{exc} Could not verify the stash. Applied files have been kept."
                    ) from check
                snapshot.apply(r, undo=True)
                raise
        return snapshot


def restore_stash_apply_state(
    repo: RepositoryManager, entry: StashEntry, snapshot: DiscardSnapshot, *, pop: bool,
) -> None:
    with _stash_repo(repo) as r:
        if not pop:
            entry.index(r)
            snapshot.apply(r, undo=True)
            return
        # Restore the reflog only after all files have passed validation. The
        # transaction repeats the checks under index.lock before publishing.
        snapshot.verify(r, undo=True)
        entry.restore(r)
        try:
            snapshot.apply(r, undo=True)
        except GitError as exc:
            try:
                snapshot.verify(r, undo=True)
                entry.drop(r)
            except GitError as rollback:
                raise GitError(
                    f"{exc} Could not roll back the restored stash: {rollback}"
                ) from exc
            raise


def change_stash_entry(repo: RepositoryManager, entry: StashEntry, *, undo: bool) -> None:
    with _stash_repo(repo) as r:
        if undo:
            entry.restore(r)
        else:
            entry.drop(r)
