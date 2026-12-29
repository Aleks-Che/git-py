"""Delete only the regular worktree files the user has confirmed."""
from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import mkdtemp

from src.core.exceptions import GitError
from src.core.repository import RepositoryManager

_CHUNK_SIZE = 256 * 1024


@dataclass(frozen=True)
class _Metadata:
    device: int
    inode: int
    mode: int
    size: int
    modified: int
    changed: int


@dataclass(frozen=True)
class FileVersion:
    path: str
    metadata: _Metadata
    digest: bytes


@dataclass(frozen=True)
class Deletion:
    root: Path
    files: tuple[FileVersion, ...]


def _metadata(info: os.stat_result) -> _Metadata:
    # Windows infers execute bits from a filename suffix. They disappear
    # on fstat and when we move a .exe under its temporary numeric name.
    mode = info.st_mode & ~0o111 if os.name == "nt" else info.st_mode
    return _Metadata(
        info.st_dev, info.st_ino, mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
    )


def _inspect(root: Path, name: str) -> _Metadata:
    relative = Path(name)
    if (not relative.parts or relative.anchor or relative.as_posix() != name
            or any(part.lower() in ("..", ".git") for part in relative.parts)
            or (os.name == "nt" and any(
                ":" in part or part.rstrip(" .") != part for part in relative.parts
            ))):
        raise GitError(f"Invalid worktree file: {name!r}.")
    path = root
    for part in relative.parts:
        path /= part
        info = path.lstat()
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise GitError(f"Cannot delete a linked path: {name!r}.")
    if not stat.S_ISREG(info.st_mode):
        raise GitError(f"Only regular files can be deleted: {name!r}.")
    if os.name == "nt" and path.resolve(strict=True) != path:
        raise GitError(f"Cannot delete a worktree path alias: {name!r}.")
    return _metadata(info)


def _version(root: Path, name: str) -> FileVersion:
    """Hash a bounded stream only while both the path and the open file match."""
    expected = _inspect(root, name)
    # O_NOFOLLOW rejects a late symlink on POSIX. O_NONBLOCK prevents waiting
    # on a replacement FIFO before we can check the opened descriptor.
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(root / name, flags), "rb") as stream:
        # Windows can expose birth time via lstat but change time via fstat.
        # Compare each timestamp to its own baseline at the end of the read.
        opened = _metadata(os.fstat(stream.fileno()))
        baseline = replace(expected, changed=opened.changed) if os.name == "nt" else expected
        if opened != baseline or _inspect(root, name) != expected:
            raise GitError(f"File changed while verifying {name!r}.")
        digest = hashlib.sha256()
        remaining = expected.size
        while remaining:
            chunk = stream.read(min(_CHUNK_SIZE, remaining))
            if not chunk:
                raise GitError(f"File changed while verifying {name!r}.")
            digest.update(chunk)
            remaining -= len(chunk)
        if stream.read(1):
            raise GitError(f"File changed while verifying {name!r}.")
        if _metadata(os.fstat(stream.fileno())) != opened or _inspect(root, name) != expected:
            raise GitError(f"File changed while verifying {name!r}.")
    return FileVersion(name, expected, digest.digest())


def review_deletion(manager: RepositoryManager, paths: list[str]) -> Deletion:
    directory = manager.storage.workdir
    if not directory or not paths:
        raise GitError("Select worktree files to delete.")
    try:
        root = Path(directory).resolve(strict=True)
        return Deletion(root, tuple(_version(root, p) for p in dict.fromkeys(paths)))
    except (OSError, ValueError) as exc:
        raise GitError(f"Cannot inspect selected files: {exc}") from exc


def _restore(target: Path, backup: Path) -> None:
    """Recover a move even if rename reported failure after it took effect."""
    if not os.path.lexists(backup):
        return
    if os.path.lexists(target) or target.parent.resolve(strict=True) != target.parent:
        return  # Keep the backup for manual recovery.
    if os.name == "nt" or stat.S_ISDIR(backup.lstat().st_mode):
        # A directory can only have arrived through a concurrent substitution.
        # Restore it as a unit without inspecting or deleting its contents.
        backup.rename(target)
    else:
        os.link(backup, target, follow_symlinks=False)
        backup.unlink()


def delete_files(manager: RepositoryManager, selection: Deletion) -> None:
    """Delete the reviewed files without changing the index."""
    with pending_deletion(manager, selection):
        pass


@contextmanager
def pending_deletion(manager: RepositoryManager, selection: Deletion) -> Iterator[None]:
    """Keep the original files recoverable until the caller commits its index change."""
    root = selection.root
    paths = [entry.path for entry in selection.files]
    if review_deletion(manager, paths) != selection:
        raise GitError("The selection changed. Review the files again before deleting.")
    try:
        temp = Path(mkdtemp(prefix="delete-", dir=manager.storage.path))
    except OSError as exc:
        raise GitError(f"Cannot prepare file deletion: {exc}") from exc
    attempted: list[tuple[Path, Path]] = []
    moved: list[_Metadata] = []
    try:
        for entry in selection.files:
            if _inspect(root, entry.path) != entry.metadata:
                raise GitError(f"File changed before deletion: {entry.path!r}.")
            source = root / entry.path
            backup = temp / str(len(attempted))
            attempted.append((source, backup))
            source.rename(backup)
            # Rename can advance the change timestamp. Check all other fields,
            # then pin this new timestamp until the entire group is ready.
            snapshot = _inspect(temp, backup.name)
            if snapshot != replace(entry.metadata, changed=snapshot.changed):
                raise GitError(f"File changed during deletion: {entry.path!r}.")
            moved.append(snapshot)
        # Re-read the moved files before unlinking any. This also covers
        # in-place edits that kept the same inode, size and timestamps.
        for (_, backup), snapshot, entry in zip(attempted, moved, selection.files, strict=True):
            if _version(temp, backup.name) != FileVersion(backup.name, snapshot, entry.digest):
                raise GitError(f"File changed during deletion: {entry.path!r}.")
        for (source, backup), snapshot in zip(attempted, moved, strict=True):
            if os.path.lexists(source) or _inspect(temp, backup.name) != snapshot:
                raise GitError(f"File changed during deletion: {source!s}.")
        yield
    except Exception as exc:
        for target, backup in reversed(attempted):
            try:
                _restore(target, backup)
            except OSError:
                continue
        try:
            temp.rmdir()
        except OSError:
            raise GitError(
                f"Deletion stopped: {exc} Recover remaining files from {temp}."
            ) from exc
        raise GitError(f"Deletion cancelled: {exc}") from exc
    try:
        for _, backup in attempted:
            backup.unlink()
        temp.rmdir()
    except OSError as exc:
        raise GitError(f"Files removed from worktree. Check remaining files in {temp}.") from exc
