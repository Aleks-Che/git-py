"""NUL-delimited paths shared by system Git and SSH commit diffs."""
from __future__ import annotations

import re
from dataclasses import dataclass

from src.core.exceptions import GitError
from src.core.models import FileStatus

_STATUS = {
    b"A": FileStatus.NEW, b"M": FileStatus.MODIFIED, b"D": FileStatus.DELETED,
    b"T": FileStatus.TYPE_CHANGED, b"R": FileStatus.RENAMED, b"C": FileStatus.COPIED,
    b"U": FileStatus.CONFLICTED,
}


@dataclass(frozen=True)
class PathChange:
    status: FileStatus
    path: str
    old: str = ""


def file_pathspecs(path: str) -> list[str]:
    """Match one exact path. Even a literal Git pathspec includes descendants."""
    return [f":(literal){path}", f":(exclude,literal){path}/"]


def patch_pathspecs(changes: list[PathChange], path: str) -> list[str]:
    """Include both ends of a rename without selecting unrelated child files."""
    for change in changes:
        if path not in (change.path, change.old):
            continue
        if not change.old:
            return file_pathspecs(path)
        # A file can move into a new directory bearing its old name, or
        # vice versa. A directory-wide exclusion would hide one endpoint.
        pair = (change.old, change.path)
        prefixes = (change.old + "/", change.path + "/")
        others = {
            name for item in changes for name in (item.old, item.path)
            if name not in pair and name.startswith(prefixes)
        }
        return [f":(literal){name}" for name in pair] + [
            f":(exclude,literal){name}" for name in sorted(others)
        ]
    return []


def parse_name_status(data: bytes) -> list[PathChange]:
    """Parse --name-status -z. A rename/copy consumes two NUL-delimited paths."""
    if not data:
        return []
    if not data.endswith(b"\0"):
        raise GitError("Incomplete file list from Git.")
    records = iter(data[:-1].split(b"\0"))

    def path() -> str:
        value = next(records).decode()
        if not value:
            raise GitError("Missing path from Git.")
        return value

    changes = []
    try:
        for token in records:
            if not re.fullmatch(rb"[AMDTU]|[RC](?:100|0[0-9]{2})", token):
                raise GitError("Invalid change status from Git.")
            status = _STATUS[token[:1]]
            first = path()
            if status in (FileStatus.RENAMED, FileStatus.COPIED):
                changes.append(PathChange(status, path(), first))
            else:
                changes.append(PathChange(status, first))
    except (UnicodeError, StopIteration):
        raise GitError("Invalid file list from Git.") from None
    return changes
