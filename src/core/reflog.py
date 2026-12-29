"""Local Git files-backend reflogs, read newest first without walking commit history."""
from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path, PureWindowsPath
from typing import BinaryIO

import pygit2

from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.core.worktree_inventory import common_git_dir

_BLOCK = 64 * 1024
_PAGE_BYTES = 2 * 1024 * 1024
_MAX_RECORD = 128 * 1024
_CHANGED = "Reflog changed. Refresh the journal before loading more entries."
_ENV = {
    "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0",
    "GIT_NO_REPLACE_OBJECTS": "1",
}


@dataclass(frozen=True)
class ReflogEntry:
    ref: str
    index: int
    sha: str
    old_sha: str
    timestamp: int
    offset_minutes: int
    actor: str
    message: str
    available: bool
    old_available: bool


@dataclass(frozen=True)
class ReflogCursor:
    ref: str
    path: str
    position: int
    index: int
    snapshot: tuple[int, int, int, int, int, bytes]


@dataclass(frozen=True)
class ReflogPage:
    ref: str
    entries: tuple[ReflogEntry, ...]
    next_cursor: ReflogCursor | None
    notice: str = ""


def _is_link(info: os.stat_result) -> bool:
    return bool(
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _directories(manager: RepositoryManager) -> tuple[Path, Path]:
    admin = Path(manager.storage.path)
    common = Path(common_git_dir(manager))
    if admin != common and (admin.parent != common / "worktrees" or _is_link(admin.parent.lstat())):
        raise GitError("Cannot verify the shared Git directory for this reflog.")
    if _is_link(admin.lstat()) or not common.is_dir():
        raise GitError("Cannot verify the Git directory for this reflog.")
    try:
        backend = pygit2.Config(str(common / "config"))["extensions.refStorage"]
    except KeyError:
        backend = "files"
    if backend.lower() != "files":
        raise GitError(f"Cannot read {backend} reflogs. Only Git's files backend is supported.")
    return admin, common


def _valid_ref(ref: str) -> bool:
    if ref in ("HEAD", "refs/stash"):
        return True
    if not ref.startswith(("refs/heads/", "refs/remotes/")) or "\0" in ref or "\\" in ref:
        return False
    return pygit2.reference_is_valid_name(ref) and all(
        part and not part.endswith(".") and not PureWindowsPath(part).is_reserved()
        for part in ref.split("/")
    )


def list_reflog_refs(manager: RepositoryManager) -> tuple[str, ...]:
    """Include refs without logs so an empty/expired journal is explicit to the caller."""
    try:
        _directories(manager)
        if manager.cli:
            data = manager.cli.git(
                "for-each-ref", "--format=%(refname)%00%(symref)", "refs/heads", "refs/remotes",
                "refs/stash", env=_ENV, timeout=15,
            )
            refs = (os.fsdecode(line[:-1]) for line in data.splitlines() if line.endswith(b"\0"))
        else:
            refs = (
                name for name in manager.repo.references
                if not (name.endswith("/HEAD")
                        and isinstance(manager.repo.lookup_reference(name).target, str))
            )
        names = {name for name in refs if name != "HEAD" and _valid_ref(name)}
        return ("HEAD", *sorted(names))
    except (KeyError, OSError, ValueError, RuntimeError, pygit2.GitError) as exc:
        raise GitError(f"Cannot list local reflog references: {exc}") from exc


def _log_stat(root: Path, ref: str) -> tuple[Path, os.stat_result]:
    # Check every component, including logs/ and refs/, before opening the file.
    # A linked checkout has a private HEAD log and shares all the named logs.
    path = root
    parts = ("logs", *ref.split("/"))
    for i, part in enumerate(parts):
        path /= part
        info = path.lstat()
        if _is_link(info):
            raise GitError(f"Refusing a redirected reflog path: {ref}.")
        if i < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
            raise GitError(f"Invalid reflog directory for {ref}.")
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise GitError(f"Expected a regular local reflog file for {ref}.")
    return path, info


def _open_log(path: str, flags: int) -> int:
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


def _snapshot(stream: BinaryIO, expected: os.stat_result) -> tuple[int, int, int, int, int, bytes]:
    info = os.fstat(stream.fileno())
    if (not os.path.samestat(info, expected) or not stat.S_ISREG(info.st_mode)
            or info.st_size != expected.st_size or info.st_mtime_ns != expected.st_mtime_ns):
        raise GitError(_CHANGED)
    # Include the tip even on filesystems with coarse timestamps. No page
    # needs to read the entire file to detect a changed journal.
    stream.seek(max(0, info.st_size - 1024))
    tip = hashlib.sha256(stream.read(1024)).digest()
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, tip)


def _records(stream: BinaryIO, end: int) -> Iterator[tuple[int, bytes]]:
    """Yield physical record offsets, preserving a partial line across block boundaries."""
    start = max(0, end - _PAGE_BYTES)
    position = end
    pending = b""
    terminated = True
    while position > start:
        length = min(_BLOCK, position - start)
        position -= length
        stream.seek(position)
        chunk = stream.read(length)
        if len(chunk) != length:
            raise GitError(_CHANGED)
        if position + length == end:
            terminated = chunk.endswith(b"\n")
            chunk = chunk.removesuffix(b"\n")
        chunk += pending
        boundary = len(chunk)
        while (pos := chunk.rfind(b"\n", 0, boundary)) >= 0:
            yield position + pos + 1, chunk[pos + 1:boundary] if terminated else b""
            boundary = pos
            terminated = True
        pending = chunk[:boundary]
    if start == 0:
        yield 0, pending if terminated else b""


def _entry(raw: bytes, ref: str, index: int, width: int) -> ReflogEntry | None:
    if not raw or len(raw) > _MAX_RECORD or b"\0" in raw:
        return None
    metadata, _, message = raw.removesuffix(b"\r").partition(b"\t")
    try:
        before, after, identity = metadata.split(b" ", 2)
        actor, timestamp, zone = identity.rsplit(b" ", 2)
    except ValueError:
        return None
    if (len(before) != width or len(after) != width
            or not re.fullmatch(rb"[0-9a-fA-F]+", before + after)
            or not actor.endswith(b">") or b"<" not in actor
            or not re.fullmatch(rb"[0-9]{1,12}", timestamp) or int(timestamp) > 253402300799
            or not re.fullmatch(rb"[+-][0-9]{2}[0-5][0-9]", zone) or int(zone[1:3]) > 23):
        return None
    offset = int(zone[1:3]) * 60 + int(zone[3:])
    return ReflogEntry(
        ref=ref, index=index,
        sha=after.decode("ascii").lower() if after.strip(b"0") else "",
        old_sha=before.decode("ascii").lower() if before.strip(b"0") else "",
        timestamp=int(timestamp), offset_minutes=-offset if zone.startswith(b"-") else offset,
        actor=actor.decode("utf-8", "replace"), message=message.decode("utf-8", "replace"),
        available=False, old_available=False,
    )


def _available(manager: RepositoryManager, entries: list[ReflogEntry]) -> set[str]:
    """Probe only exact object IDs. A missing object does not hide older events."""
    ids = sorted({oid for row in entries for oid in (row.sha, row.old_sha) if oid})
    if not ids:
        return set()
    if manager.cli:
        output = manager.cli.git(
            "cat-file", "--batch-check=%(objectname) %(objecttype)", env=_ENV,
            input_data="".join(f"{oid}\n" for oid in ids).encode("ascii"), timeout=15,
        )
        lines = output.splitlines()
        if len(lines) != len(ids):
            raise GitError("Incomplete local object information for the reflog.")
        return {oid for oid, line in zip(ids, lines, strict=True)
                if line == f"{oid} commit".encode("ascii")}
    available = set()
    odb = manager.repo.odb
    # The pygit2 series available on Python 3.10 has no Odb.read_header.
    # Stay on the local ODB and discard the payload immediately on that API.
    read_object = getattr(odb, "read_header", None) or odb.read
    for oid in ids:
        try:
            kind = read_object(pygit2.Oid(hex=oid))[0]
        except KeyError:
            continue
        if kind == pygit2.GIT_OBJECT_COMMIT:
            available.add(oid)
    return available


def _read_page(
    manager: RepositoryManager, ref: str, cursor: ReflogCursor | None, limit: int,
) -> ReflogPage:
    admin, common = _directories(manager)
    root = admin if ref == "HEAD" else common
    try:
        path, before = _log_stat(root, ref)
    except FileNotFoundError as exc:
        if cursor:
            raise GitError(_CHANGED) from exc
        return ReflogPage(ref, (), None, "No local reflog. It may be disabled or expired.")

    with open(path, "rb", buffering=0, opener=_open_log) as stream:
        snapshot = _snapshot(stream, before)
        size = before.st_size
        if cursor:
            if (cursor.ref != ref or cursor.path != str(path) or cursor.snapshot != snapshot
                    or type(cursor.position) is not int or not 0 < cursor.position < size
                    or type(cursor.index) is not int or not 0 <= cursor.index <= size):
                raise GitError(_CHANGED)
            stream.seek(cursor.position - 1)
            if stream.read(1) != b"\n":
                raise GitError(_CHANGED)
        if not size:
            return ReflogPage(ref, (), None, "The local reflog is empty or expired.")
        end = cursor.position if cursor else size
        index = cursor.index if cursor else 0
        position = end
        rows = []
        skipped = 0
        for offset, raw in _records(stream, end):
            position = offset
            entry = _entry(raw, ref, index, 64 if manager.cli else 40)
            if entry is None:
                skipped += 1
            else:
                rows.append(entry)
                index += 1
            if len(rows) == limit or skipped >= 1_000:
                break
        present = _available(manager, rows)
        try:
            _, after = _log_stat(root, ref)
        except FileNotFoundError as exc:
            raise GitError(_CHANGED) from exc
        if _snapshot(stream, after) != snapshot:
            raise GitError(_CHANGED)

    entries = tuple(replace(row, available=row.sha in present, old_available=row.old_sha in present)
                    for row in rows)
    notice = ""
    next_cursor = None
    if skipped:
        notice = f"Skipped {skipped} malformed, incomplete or oversized reflog records."
    if position == end:
        notice = "A reflog record exceeds the 2 MiB page limit. Older entries cannot be read."
    elif position:
        next_cursor = ReflogCursor(ref, str(path), position, index, snapshot)
    return ReflogPage(ref, entries, next_cursor, notice)


def read_reflog_page(
    manager: RepositoryManager, ref: str = "HEAD", *, cursor: ReflogCursor | None = None,
    limit: int = 100,
) -> ReflogPage:
    """Read one bounded snapshot. Never derive old values from adjacent records."""
    if type(limit) is not int or not 1 <= limit <= 500:
        raise GitError("Reflog page size must be between 1 and 500.")
    if cursor is not None and not isinstance(cursor, ReflogCursor):
        raise GitError("Invalid reflog cursor.")
    try:
        if not isinstance(ref, str) or not _valid_ref(ref):
            raise GitError("Choose HEAD, a local branch, a remote-tracking ref or refs/stash.")
        return _read_page(manager, ref, cursor, limit)
    except (OSError, ValueError, RuntimeError, pygit2.GitError) as exc:
        raise GitError(f"Cannot read the local reflog for {ref}: {exc}") from exc
