"""Guarded file changes in an SSH checkout. No server path touches the local filesystem."""
from __future__ import annotations

import os
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

import pygit2

from src.core.discard import DiscardScope
from src.core.exceptions import GitError
from src.core.remote.files import _blob_record
from src.core.remote.index_operations import IndexChange, snapshot_index_entries
from src.core.remote.mutation import ensure_writable
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.transport import (
    FILE_LIMIT,
    CompletedRemoteCommand,
    LocalTransport,
    WorktreeFile,
    check_file_path,
)

_Entry = tuple[str, int] | None
_Identity = tuple[object, str, str | None, str | None]
_DEFAULT_LIMIT = 1024 * 1024


def _identity(repo: RemoteRepositoryManager) -> _Identity:
    return getattr(repo.transport, "target", None), repo.path, repo.head_info()[0], repo.head_branch


def _check(repo: RemoteRepositoryManager, identity: _Identity) -> None:
    ensure_writable(repo)
    if _identity(repo) != identity:
        raise GitError("The SSH checkout, HEAD or branch changed. Review the files again.")


def _paths(path: str | Sequence[str]) -> tuple[str, ...]:
    paths = (path,) if isinstance(path, str) else tuple(dict.fromkeys(path))
    for name in paths:
        check_file_path(name)
    return paths


def _read(repo: RemoteRepositoryManager, path: str) -> WorktreeFile | None:
    return repo.transport.read_worktree_snapshot(path, timeout=repo.timeout)


def _supports_executable(repo: RemoteRepositoryManager) -> bool:
    return os.name != "nt" or not isinstance(repo.transport, LocalTransport)


def _new_mode(repo: RemoteRepositoryManager, executable: bool = False) -> int:
    if not _supports_executable(repo):
        return 0o666  # NT only honours the read-only attribute.
    return 0o755 if executable else 0o644


@dataclass(frozen=True)
class _Change:
    path: str
    before: WorktreeFile | None
    after: WorktreeFile | None
    index: _Entry = None
    head: _Entry = None

    def reversed(self) -> _Change:
        return _Change(self.path, self.after, self.before, self.head, self.index)


@dataclass(frozen=True)
class FileSnapshot:
    """The reviewed worktree versions and, for discard, the exact index entries."""

    identity: _Identity
    operation: str
    changes: tuple[_Change, ...]

    @property
    def paths(self) -> tuple[str, ...]:
        return tuple(f.path for f in self.changes)

    @property
    def backup_bytes(self) -> int:
        return sum(len(f.before.data) for f in self.changes if f.before is not None)

    def apply(self, repo: RemoteRepositoryManager, *, undo: bool) -> None:
        _check(repo, self.identity)
        changes = tuple(c.reversed() for c in self.changes) if undo else self.changes
        expected = {c.path: c.index for c in changes}
        updates = {c.path: c.head for c in changes if c.index != c.head}
        if self.operation in ("discard", "stash"):
            if snapshot_index_entries(repo, self.paths) != expected:
                raise GitError("The index changed since review. Refresh before continuing.")
        # Validate the entire selection before publishing even its first file.
        # A single replacement already compares bytes and mode on the server.
        if len(changes) > 1 or updates:
            for change in changes:
                if _read(repo, change.path) != change.before:
                    raise GitError("A file changed on disk. Your changes have been kept.")

        def replace(change: _Change) -> None:
            repo.transport.replace_worktree_file(
                change.path, change.before, change.after, timeout=repo.timeout,
            )

        applied = []
        try:
            for change in changes:
                if change.before != change.after:
                    replace(change)
                    applied.append(change)
            if updates:
                # Check that every index blob still exists, including otherwise
                # unreachable objects saved before a previous discard.
                prior = {path: expected[path] for path in updates}
                IndexChange(self.identity[2:], prior, updates).restore(
                    repo, undo=False, refresh=False,
                )
        except GitError:
            # Never overwrite concurrent edits during rollback either.
            failed = False
            for change in reversed(applied):
                try:
                    replace(change.reversed())
                except GitError:
                    failed = True
            if failed:
                raise GitError(
                    "Some files could not be restored. Check the SSH working tree before retrying."
                ) from None
            raise

        repo.refresh_after_write()


def _file_queries(
    repo: RemoteRepositoryManager, commands: list[list[str]],
) -> Iterator[CompletedRemoteCommand]:
    # Each query also adds shell quoting and two SSH batch delimiters. Keep
    # individual requests below the Windows OpenSSH command-line length limit.
    batch = []
    size = 0
    for args in commands:
        length = 200 + sum(len(arg.encode()) + 8 * arg.count("'") for arg in args)
        if batch and size + length > 16000:
            yield from repo._batch(batch)
            batch, size = [], 0
        batch.append(args)
        size += length
    if batch:
        yield from repo._batch(batch)


def _head_files(
    repo: RemoteRepositoryManager, head: str, paths: tuple[str, ...],
) -> dict[str, tuple[_Entry, bytes | None]]:
    trees = _file_queries(repo, [
        ["--literal-pathspecs", "ls-tree", "-z", "-l", head, "--", path] for path in paths
    ])
    files = dict.fromkeys(paths, (None, None))
    entries = {}
    total = 0
    for path, tree in zip(paths, trees, strict=True):
        tree.raise_for_status()
        if not tree.stdout:
            continue
        oid, size = _blob_record(tree.stdout, path, index=False)
        total += size
        if total > FILE_LIMIT:
            raise GitError("Select fewer files. The restored versions exceed 16 MiB.")
        entries[path] = (oid, int(tree.stdout.split(b" ", 1)[0], 8))
    # Let Git apply its own working-tree encoding and line-ending policy, with
    # configured external filters disabled by the transport.
    blobs = _file_queries(repo, [
        ["cat-file", "--filters", f"--path={path}", oid] for path, (oid, _) in entries.items()
    ])
    converted = 0
    for path, blob in zip(entries, blobs, strict=True):
        blob.raise_for_status()
        converted += len(blob.stdout)
        if converted > FILE_LIMIT:
            raise GitError("Select fewer files. The restored versions exceed 16 MiB.")
        files[path] = (entries[path], blob.stdout)
    return files


def review_discard(
    repo: RemoteRepositoryManager, path: str | Sequence[str], *,
    max_backup_bytes: int = _DEFAULT_LIMIT, expected_head: str | None = None,
    scope: DiscardScope | None = None,
) -> FileSnapshot | None:
    """Capture a bounded selection before showing the confirmation dialog."""
    if type(max_backup_bytes) is not int or max_backup_bytes < 0:
        raise GitError("A non-negative discard backup limit is required.")
    paths = _paths(path)
    ensure_writable(repo)
    head, branch = repo.head_info()
    if not head or (expected_head is not None and head != expected_head):
        raise GitError("Discard requires an existing and unchanged HEAD.")
    status = repo.get_raw_status()
    if scope is not None:
        current = tuple((name, status.get(name, 0)) for name in paths)
        if scope.branch != branch or scope.status != current:
            raise GitError("The branch or file status changed. Review the selection again.")
    paths = tuple(name for name in paths if status.get(name))
    if not paths:
        return None
    index = snapshot_index_entries(repo, paths)
    targets = _head_files(repo, head, paths)
    changes = []
    remaining = min(max_backup_bytes, FILE_LIMIT)
    for name in paths:
        before = _read(repo, name)
        if before is not None:
            if not index[name] and not status[name] & pygit2.GIT_STATUS_WT_NEW:
                raise GitError("An unlisted file blocks discard. Your changes have been kept.")
            remaining -= len(before.data)
            if remaining < 0:
                raise GitError("The selected files exceed the discard backup limit.")
        entry, data = targets[name]
        after = None
        if entry:
            executable = entry[1] == 0o100755
            mode = _new_mode(repo, executable)
            if before is not None:
                mode = before.mode
                if (_supports_executable(repo) and index[name]
                        and bool(mode & 0o100) != executable):
                    mode = mode | ((mode & 0o444) >> 2) if executable else mode & ~0o111
            after = WorktreeFile(data, mode)
        changes.append(_Change(name, before, after, index[name], entry))
    return FileSnapshot(_identity(repo), "discard", tuple(changes))


def discard_file(
    repo: RemoteRepositoryManager, path: str | Sequence[str], *,
    max_backup_bytes: int = _DEFAULT_LIMIT, expected_head: str | None = None,
    scope: DiscardScope | None = None, reviewed: FileSnapshot | None = None,
) -> FileSnapshot | None:
    if reviewed is None:
        reviewed = review_discard(
            repo, path, max_backup_bytes=max_backup_bytes, expected_head=expected_head, scope=scope,
        )
        if reviewed is None:
            return None
    elif (reviewed.operation != "discard" or reviewed.paths != _paths(path)
          or reviewed.backup_bytes > max_backup_bytes
          or (expected_head and reviewed.identity[2] != expected_head)):
        raise GitError("The discard selection changed. Review the files again.")
    reviewed.apply(repo, undo=False)
    return reviewed


def discard_changes(
    repo: RemoteRepositoryManager, *, max_backup_bytes: int = _DEFAULT_LIMIT,
) -> FileSnapshot | None:
    """Discard tracked changes only. Never remove a new untracked replacement."""
    ensure_writable(repo)
    selected = tuple((name, flags) for name, flags in repo.get_raw_status().items()
                     if not flags & pygit2.GIT_STATUS_WT_NEW)
    scope = DiscardScope(repo.head_info()[1], selected)
    return discard_file(repo, [p for p, _ in selected], max_backup_bytes=max_backup_bytes,
                        scope=scope)


def save_file(
    repo: RemoteRepositoryManager, path: str, expected: bytes, data: bytes,
) -> FileSnapshot | None:
    ensure_writable(repo)
    before = _read(repo, path)
    if before is None or before.data != expected:
        raise GitError("The file changed on disk. Your edits have been kept.")
    if data == expected:
        return None
    change = _Change(path, before, WorktreeFile(data, before.mode))
    snapshot = FileSnapshot(_identity(repo), "save", (change,))
    snapshot.apply(repo, undo=False)
    return snapshot


def review_delete(repo: RemoteRepositoryManager, path: str) -> FileSnapshot:
    ensure_writable(repo)
    before = _read(repo, path)
    if before is None:
        raise GitError("No file to delete. Refresh the repository.")
    return FileSnapshot(_identity(repo), "delete", (_Change(path, before, None),))


def delete_file_from_disk(
    repo: RemoteRepositoryManager, path: str, *, expected: bytes | None = None,
    reviewed: FileSnapshot | None = None,
) -> FileSnapshot:
    snapshot = reviewed if reviewed is not None else review_delete(repo, path)
    if snapshot.operation != "delete" or snapshot.paths != (path,):
        raise GitError("The file selection changed. Review it again.")
    if expected is not None and snapshot.changes[0].before.data != expected:
        raise GitError("The file changed on disk. Review it again.")
    snapshot.apply(repo, undo=False)
    return snapshot


def ignore_pattern(path: str) -> str:
    """Match one exact path in the root .gitignore, including literal glob characters."""
    check_file_path(path)
    if "\r" in path or "\n" in path:
        raise GitError("This file name cannot be represented in .gitignore.")
    return "/" + "".join(("\\" if c in "*?[] " else "") + c for c in path)


def add_to_gitignore(repo: RemoteRepositoryManager, pattern: str) -> FileSnapshot | None:
    if not pattern.strip() or any(c in pattern for c in "\0\r\n"):
        raise GitError("Enter one non-empty ignore pattern.")
    ensure_writable(repo)
    before = _read(repo, ".gitignore")
    old = before.data if before else b""
    try:
        line = pattern.encode()
    except UnicodeError:
        raise GitError("The ignore pattern must be valid UTF-8.") from None
    if line in old.splitlines():
        return None
    newline = b"\r\n" if b"\r\n" in old else b"\n"
    prefix = newline if old and not old.endswith(b"\n") else b""
    new = WorktreeFile(
        old + prefix + line + newline, before.mode if before else _new_mode(repo),
    )
    snapshot = FileSnapshot(_identity(repo), "ignore", (_Change(".gitignore", before, new),))
    snapshot.apply(repo, undo=False)
    return snapshot


@dataclass(frozen=True)
class TrackingSnapshot:
    identity: _Identity
    entries: tuple[tuple[str, tuple[str, int]], ...]


def snapshot_tracking(repo: RemoteRepositoryManager, paths: Sequence[str]) -> TrackingSnapshot:
    if not paths:
        raise GitError("Select files to stop tracking.")
    ensure_writable(repo)
    entries = snapshot_index_entries(repo, _paths(paths))
    if not all(entries.values()):
        raise GitError("Only tracked files can be removed from the index.")
    return TrackingSnapshot(_identity(repo), tuple(entries.items()))


def set_tracking(
    repo: RemoteRepositoryManager, snapshot: TrackingSnapshot, *, tracked: bool,
) -> None:
    """Change only the index, preserving worktree edits on Undo and Redo."""
    _check(repo, snapshot.identity)
    entries = dict(snapshot.entries)
    empty = dict.fromkeys(entries)
    if snapshot_index_entries(repo, entries) != (empty if tracked else entries):
        raise GitError("The index changed. Review the selected files again.")
    if not tracked:
        ignored = repo._git([
            "--literal-pathspecs", "ls-files", "--cached", "--ignored", "-z",
            "--exclude-standard", "--", *entries,
        ])
        if set(ignored.stdout.split(b"\0")) - {b""} != {p.encode() for p in entries}:
            raise GitError("Select only ignored files. Add an ignore rule first.")
    IndexChange(snapshot.identity[2:], entries, empty).restore(repo, undo=tracked)


def stop_tracking(repo: RemoteRepositoryManager, paths: Sequence[str]) -> TrackingSnapshot:
    snapshot = snapshot_tracking(repo, paths)
    set_tracking(repo, snapshot, tracked=False)
    return snapshot
