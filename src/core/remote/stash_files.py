"""Inspect and restore selected files from the three trees of a Git stash."""
from __future__ import annotations

from collections.abc import Sequence

from src.core.exceptions import DirtyWorkTreeError, GitError
from src.core.remote.file_operations import (
    FileSnapshot,
    _Change,
    _head_files,
    _identity,
    _new_mode,
    _paths,
    _read,
    _supports_executable,
)
from src.core.remote.files import StashFile
from src.core.remote.index_operations import snapshot_index_entries
from src.core.remote.mutation import ensure_writable, verify_snapshot
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.transport import FILE_LIMIT, WorktreeFile


def stash_files(repo: RemoteRepositoryManager, sha: str) -> list[StashFile]:
    return repo.get_stash_files(sha)


def stash_paths(repo: RemoteRepositoryManager, sha: str) -> list[str]:
    return [file.change.path for file in stash_files(repo, sha)]


def apply_files_from_stash(
    repo: RemoteRepositoryManager, sha: str, paths: Sequence[str], *,
    max_backup_bytes: int = 1024 * 1024,
) -> FileSnapshot | None:
    """Stage selected versions without dropping the stash or overwriting local edits."""
    names = _paths(paths)
    if not names or type(max_backup_bytes) is not int or max_backup_bytes < 0:
        raise GitError("Select stash files and a valid backup size.")
    ensure_writable(repo)
    identity = _identity(repo)
    saved = {file.change.path: file.revision for file in stash_files(repo, sha)}
    status = repo.get_raw_status()
    groups: dict[str, list[str]] = {}
    for path in names:
        if path not in saved:
            raise GitError("Select only files changed in this stash.")
        if path in status:
            raise DirtyWorkTreeError("Save the current changes to these files before restoring.")
        groups.setdefault(saved[path], []).append(path)
    entries = snapshot_index_entries(repo, names)
    changes = []
    remaining = min(max_backup_bytes, FILE_LIMIT)
    restored = FILE_LIMIT
    for revision, group in groups.items():
        targets = _head_files(repo, revision, tuple(group))
        for path in group:
            before = _read(repo, path)
            previous = entries[path]
            if bool(before) != bool(previous):
                raise DirtyWorkTreeError("A missing or untracked file blocks this restore.")
            if before is not None:
                remaining -= len(before.data)
                if remaining < 0:
                    raise GitError("The selected files exceed the Undo backup limit.")
            entry, data = targets[path]
            after = None
            if entry is not None:
                restored -= len(data)
                if restored < 0:
                    raise GitError("Select fewer files. The restored versions exceed 16 MiB.")
                executable = entry[1] == 0o100755
                mode = before.mode if before else _new_mode(repo, executable)
                if before and _supports_executable(repo) and previous[1] != entry[1]:
                    mode = mode | ((mode & 0o444) >> 2) if executable else mode & ~0o111
                after = WorktreeFile(data, mode)
            if before != after or previous != entry:
                changes.append(_Change(path, before, after, previous, entry))
    if not changes:
        return None
    # A status check may precede the final file read by several SSH requests.
    # Reject an edit made during that interval, even if its bytes are now
    # part of the backup. FileSnapshot then checks the exact versions again.
    verify_snapshot(repo)
    if not any(item.sha == sha for item in repo.stash_list):
        repo.write_verified = False
        raise GitError("The stash was removed while reading the files.")
    if set(names).intersection(repo.get_raw_status()):
        repo.write_verified = False
        raise DirtyWorkTreeError("The working files changed while reading the stash.")
    snapshot = FileSnapshot(identity, "stash", tuple(changes))
    snapshot.apply(repo, undo=False)
    return snapshot


def apply_file_from_stash(
    repo: RemoteRepositoryManager, stash_sha: str, path: str, *,
    max_backup_bytes: int = 1024 * 1024,
) -> FileSnapshot | None:
    return apply_files_from_stash(repo, stash_sha, [path], max_backup_bytes=max_backup_bytes)
