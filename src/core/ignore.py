"""Reversible additions to a local working copy's root .gitignore."""
from __future__ import annotations

import stat
from dataclasses import dataclass
from pathlib import Path

import pygit2

from src.core.exceptions import GitError
from src.core.file_edit import replace_text_file
from src.core.head_state import HeadState, read_head
from src.core.repository import RepositoryManager, unwrap

_Repo = RepositoryManager | pygit2.Repository


def _read(path: Path) -> bytes | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise GitError("Only a regular .gitignore file can be edited.")
    return path.read_bytes()


@dataclass(frozen=True)
class IgnoreSnapshot:
    workdir: Path
    head: HeadState
    before: bytes | None
    after: bytes

    def apply(self, manager: _Repo, *, undo: bool) -> None:
        expected, target = (self.after, self.before) if undo else (self.before, self.after)
        try:
            with unwrap(manager) as repo:
                if (not repo.workdir or Path(repo.workdir).resolve() != self.workdir
                        or read_head(repo) != self.head):
                    raise GitError("The working copy or HEAD changed. Review .gitignore again.")
            path = self.workdir / ".gitignore"
            if _read(path) != expected:
                raise GitError(".gitignore changed on disk. Your edits have been kept.")
            if target is None:
                path.unlink()
            elif expected is None:
                with path.open("xb") as stream:
                    stream.write(target)
            else:
                replace_text_file(str(self.workdir), ".gitignore", expected, target)
        except (OSError, ValueError, pygit2.GitError) as exc:
            raise GitError(f"Cannot update .gitignore: {exc}") from exc


def add_to_gitignore(repo: _Repo, pattern: str) -> IgnoreSnapshot | None:
    """Add exactly one pattern and preserve the original bytes and file existence."""
    if not pattern.strip() or any(char in pattern for char in "\r\n\0"):
        raise GitError("Enter one non-empty ignore pattern.")
    try:
        with unwrap(repo) as native:
            if not native.workdir:
                raise GitError("Cannot write .gitignore in a bare repository.")
            workdir = Path(native.workdir).resolve()
            head = read_head(native)
        before = _read(workdir / ".gitignore")
        data = before or b""
        line = pattern.encode("utf-8")
        if line in data.splitlines():
            return None
        newline = b"\r\n" if b"\r\n" in data else b"\n"
        separator = newline if data and not data.endswith(b"\n") else b""
        snapshot = IgnoreSnapshot(workdir, head, before, data + separator + line + newline)
        snapshot.apply(repo, undo=False)
        return snapshot
    except (OSError, ValueError, pygit2.GitError) as exc:
        raise GitError(f"Cannot update .gitignore: {exc}") from exc
