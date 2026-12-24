"""Reversible SSH stash operations, pinned to a checkout, entry and exact file versions."""
from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass

import pygit2

from src.core.exceptions import GitError, StashSaveError
from src.core.models import StashInfo
from src.core.remote import stash
from src.core.remote.file_operations import FileSnapshot, _Change, _identity, _read
from src.core.remote.index_operations import Entry, snapshot_index_entries
from src.core.remote.mutation import ensure_writable, verify_snapshot
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.stash_files import apply_files_from_stash, stash_paths
from src.core.remote.transport import FILE_LIMIT, WorktreeFile

_PUSH = ("push", "staged", "single")
_REMOVE = ("drop", "pop")
_CHANGED = "The stash list changed. Refresh and review the selected stash."
_Versions = dict[str, tuple[WorktreeFile | None, Entry]]


def _capture(repo: RemoteRepositoryManager, paths: Sequence[str], limit: int) -> _Versions:
    if not paths:
        return {}
    entries = snapshot_index_entries(repo, paths)
    versions = {}
    remaining = min(limit, FILE_LIMIT)
    for path, entry in entries.items():
        file = _read(repo, path)
        if file:
            remaining -= len(file.data)
            if remaining < 0:
                raise GitError("The selected files exceed the stash backup limit.")
        versions[path] = file, entry
    return versions


def _verify_files(
    repo: RemoteRepositoryManager, snapshot: FileSnapshot, *, undo: bool,
) -> None:
    ensure_writable(repo)
    if _identity(repo) != snapshot.identity:
        raise GitError("The SSH checkout, HEAD or branch changed since the stash operation.")
    if not snapshot.changes:
        return
    entries = snapshot_index_entries(repo, snapshot.paths)
    for change in snapshot.changes:
        if entries[change.path] != (change.head if undo else change.index):
            raise GitError("The index changed since the stash operation. Your edits were kept.")
        if _read(repo, change.path) != (change.after if undo else change.before):
            raise GitError("A file changed since the stash operation. Your edits were kept.")


def _entry(entries: list[StashInfo], oid: str, message: str | None = None) -> StashInfo:
    # A stash may have moved down the reflog. Never guess which of two
    # identical entries belongs to this command.
    matches = [s for s in entries if s.sha == oid]
    if len(matches) != 1 or (message is not None and matches[0].message != message):
        raise GitError(_CHANGED)
    return matches[0]


@dataclass(frozen=True)
class StashChange:
    action: str
    oid: str
    message: str
    files: FileSnapshot

    def _remove(self, repo: RemoteRepositoryManager) -> None:
        entry = _entry(stash.list_stashes(repo), self.oid, self.message)
        stash.stash_drop(repo, entry.index, expected_oid=self.oid)

    def replay(self, repo: RemoteRepositoryManager, *, undo: bool) -> None:
        """Replay the recorded versions, never run another merge or stash push."""
        _verify_files(repo, self.files, undo=undo)
        store = (self.action in _REMOVE if undo else self.action in _PUSH)
        remove = (self.action in _PUSH if undo else self.action in _REMOVE)
        if store:
            if any(s.sha == self.oid for s in repo.stash_list):
                raise GitError(_CHANGED)
            # Make the archived copy reachable before removing working files.
            stash.restore_stash(repo, self.oid, self.message)
        else:
            _entry(repo.stash_list, self.oid, self.message)
        if self.files.changes:
            try:
                self.files.apply(repo, undo=undo)
            except GitError:
                if store:
                    # Only roll back the ref once all working copies and index
                    # entries are confirmed intact, including after a lost reply.
                    try:
                        _verify_files(repo, self.files, undo=undo)
                        self._remove(repo)
                    except GitError:
                        raise GitError(
                            "Cannot confirm the rollback. Review the stash and files on the server."
                        ) from None
                raise
        if remove:
            try:
                self._remove(repo)
            except GitError:
                if self.files.changes:
                    try:
                        # If the drop actually succeeded, keep the restored files.
                        _entry(stash.list_stashes(repo), self.oid, self.message)
                        self.files.apply(repo, undo=not undo)
                    except GitError:
                        raise GitError(
                            "Cannot confirm the drop. Review the stash and files on the server."
                        ) from None
                raise


def _push_paths(
    repo: RemoteRepositoryManager, action: str, paths: Sequence[str], include_untracked: bool,
) -> list[str]:
    if action == "single":
        if len(paths) != 1:
            raise GitError("Select exactly one file to stash.")
        return list(paths)
    if action == "staged":
        return [row.split(b" ", 2)[2].decode("utf-8", "surrogateescape")
                for row in repo.index_signature]
    return [
        path for path, flags in repo.get_raw_status().items()
        if include_untracked or flags != pygit2.GIT_STATUS_WT_NEW
    ]


def _check_archive(
    repo: RemoteRepositoryManager, action: str, oid: str, before: _Versions,
) -> None:
    """Undo may drop this entry, so first prove it contains the files we captured.

    An editor or another Git client can change content between our reads and
    stash push without changing the porcelain status flags at all.
    """
    commit = repo.get_commit(oid)
    if len(commit.parents) not in (2, 3) or commit.parents[0] != repo.head_info()[0]:
        raise GitError(_CHANGED)
    head, index, *untracked = commit.parents
    diff = ["diff-tree", "-r", "--no-commit-id", "--raw", "--no-abbrev", "-z", *stash._DIFF]
    queries = [[*diff, head, revision, "--"] for revision in (index, oid)]
    if untracked:
        queries.append([*diff, "--root", untracked[0], "--"])
    results = repo._batch(queries)
    for result in results:
        result.raise_for_status()
    staged, working, *extra = (stash._changes(result.stdout) for result in results)
    if extra:
        if extra[0].keys() & (working.keys() | staged.keys()):
            raise GitError(_CHANGED)
        working.update(extra[0])
    if (staged.keys() | working.keys()) != before.keys():
        raise GitError(_CHANGED)

    kind = "sha256" if len(oid) == 64 else "sha1"
    status = repo.get_raw_status()
    for path, (file, entry) in before.items():
        # A path missing from one of the two diffs is identical to HEAD there.
        base = (staged.get(path) or working[path])[0]
        saved = staged[path][1] if path in staged else base
        stored = working[path][1] if path in working else base
        if saved != entry or (action == "staged" and stored != entry):
            raise GitError(_CHANGED)
        if action == "staged":
            continue
        if bool(file) != bool(stored) or path in status:
            raise GitError(_CHANGED)
        if file and stored:
            raw = f"blob {len(file.data)}\0".encode() + file.data
            if hashlib.new(kind, raw).hexdigest() != stored[0]:
                # Git can normalise line endings or working-tree encoding.
                args = ["hash-object", f"--path={path}", "--stdin"]
                blob = repo._git(args, stdin_bytes=file.data)
                if blob.stdout.strip() != stored[0].encode():
                    raise GitError(_CHANGED)


def _finish(
    repo: RemoteRepositoryManager, action: str, oid: str, before: _Versions, identity: tuple,
) -> StashChange:
    if repo.defer_refresh:
        repo.refresh()
    if _identity(repo) != identity or repo.write_blocker:
        raise GitError("The checkout changed during the stash operation.")
    entry = _entry(repo.stash_list, oid)
    if action in _PUSH:
        _check_archive(repo, action, oid, before)
    after = _capture(repo, tuple(before), FILE_LIMIT)
    changes = tuple(
        _Change(path, file, after[path][0], index, after[path][1])
        for path, (file, index) in before.items() if after[path] != (file, index)
    )
    return StashChange(action, oid, entry.message, FileSnapshot(identity, "stash", changes))


def change_stash(
    repo: RemoteRepositoryManager, action: str, *, index: int = 0, expected_oid: str | None = None,
    message: str = "WIP", paths: Sequence[str] = (), max_backup_bytes: int = 1024 * 1024,
    include_untracked: bool = True,
) -> StashChange | None:
    """Capture only affected paths. Suppress history for a no-op or a paused apply."""
    if type(max_backup_bytes) is not int or max_backup_bytes < 0:
        raise GitError("A non-negative stash backup limit is required.")
    ensure_writable(repo)
    identity = _identity(repo)
    if action in _PUSH:
        selected = _push_paths(repo, action, paths, include_untracked)
        if not selected:
            return None
        before = _capture(repo, selected, max_backup_bytes)
        verify_snapshot(repo)
        if _push_paths(repo, action, paths, include_untracked) != selected:
            repo.write_verified = False
            raise GitError("The selection changed before saving. Refresh and retry.")
        if action == "single":
            oid = stash.stash_single_file(repo, selected[0])
        elif action == "staged":
            oid = stash.stash_push_staged(repo, message)
        else:
            oid = stash.stash_push(repo, message, include_untracked=include_untracked)
        if not oid:
            return None
        try:
            return _finish(repo, action, oid, before, identity)
        except GitError as exc:
            raise StashSaveError(
                f"Stash {oid[:12]} was saved, but Undo could not be prepared. Check the files.",
                details=str(exc), saved_oid=oid,
            ) from exc

    if action not in (*_REMOVE, "apply", "files"):
        raise GitError("Unknown stash action.")
    entries = repo.stash_list
    if type(index) is not int or not 0 <= index < len(entries):
        raise GitError(_CHANGED)
    selected_stash = entries[index]
    if expected_oid is not None:
        if action == "files":
            selected_stash = _entry(entries, expected_oid)
        elif selected_stash.sha != expected_oid:
            raise GitError(_CHANGED)
    oid = selected_stash.sha
    entry = _entry(entries, oid)
    if action == "drop":
        stash.stash_drop(repo, index, expected_oid=oid)
        return StashChange(action, oid, entry.message, FileSnapshot(identity, "stash", ()))

    if action == "files":
        snapshot = apply_files_from_stash(repo, oid, paths, max_backup_bytes=max_backup_bytes)
        if not snapshot or not snapshot.changes:
            return None
        return StashChange(action, oid, entry.message, snapshot)

    before = _capture(repo, stash_paths(repo, oid), max_backup_bytes)
    verify_snapshot(repo)
    # Split Pop into Apply and Drop so a conflict or incomplete backup leaves
    # the original stash reachable. Git may also have merged local changes.
    stash.stash_apply(repo, index, expected_oid=oid)
    try:
        change = _finish(repo, action, oid, before, identity)
    except GitError as exc:
        raise GitError(
            "Stash applied, but Undo could not be prepared. Check the files and stash list."
        ) from exc
    if action == "pop":
        try:
            stash.stash_drop(repo, index, expected_oid=oid)
        except GitError as exc:
            raise GitError("Stash applied. Check the stash list before repeating Pop.") from exc
    if action == "apply" and not change.files.changes:
        return None
    return change
