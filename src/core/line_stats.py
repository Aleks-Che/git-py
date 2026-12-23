"""Added and removed text lines in the staging panel's two file lists."""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import pygit2

from src.core.exceptions import GitError
from src.core.status import STAGED_FLAGS, UNSTAGED_FLAGS, read_status_git


@dataclass(frozen=True)
class PanelLineStats:
    unstaged: tuple[int, int] = (0, 0)
    staged: tuple[int, int] = (0, 0)


def _numstat(data: bytes, untracked: set[str]) -> tuple[int, int]:
    added = removed = 0
    fields = iter(data.removesuffix(b"\0").split(b"\0"))
    for record in fields:
        if not record:
            continue
        plus, minus, path = record.split(b"\t", 2)
        if not path:  # -z emits both paths separately for a rename
            next(fields)
            path = next(fields)
        # An intent-to-add entry shows up as new in status and already has a diff.
        untracked.discard(os.fsdecode(path))
        if plus != b"-":
            added += int(plus)
            removed += int(minus)
    return added, removed


def _new_file_lines(path: Path) -> int:
    """Count ordinary untracked files in chunks, using Git's binary probe."""
    try:
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            target = os.fsencode(os.readlink(path))
            return target.count(b"\n") + int(not target.endswith(b"\n"))
        if not stat.S_ISREG(mode):
            return 0
        with path.open("rb") as stream:
            chunk = stream.read(8000)
            if b"\0" in chunk:
                return 0
            lines = 0
            partial_line = False
            while chunk:
                lines += chunk.count(b"\n")
                partial_line = not chunk.endswith(b"\n")
                chunk = stream.read(1024 * 1024)
            return lines + partial_line
    except FileNotFoundError:
        return 0  # Removed between the status scan and this read.
    except OSError as exc:
        raise GitError(f"Cannot count lines in {path}: {exc}") from exc


def read_panel_line_stats(
    git_dir: str, workdir: str, raw_status: dict[str, int],
) -> PanelLineStats:
    """Compare HEAD to index and index to disk, including untracked text files."""
    git = partial(read_status_git, git_dir, workdir)
    diff = ("diff", "--numstat", "-z", "--no-ext-diff", "--no-textconv", "--no-color")
    staged_stats = (0, 0)
    if any(flag & STAGED_FLAGS for flag in raw_status.values()):
        staged_stats = _numstat(git(*diff, "--cached", "--find-renames", "--diff-filter=u"), set())
    if not any(flag & UNSTAGED_FLAGS for flag in raw_status.values()):
        return PanelLineStats(staged=staged_stats)

    untracked = {path for path, flag in raw_status.items() if flag & pygit2.GIT_STATUS_WT_NEW}
    added, removed = _numstat(git(*diff, "--no-renames", "--diff-filter=u"), untracked)
    if untracked:
        # Check attributes in one batch. Only custom diff drivers need a Git
        # process per file. Ordinary new files can be counted directly.
        paths = b"".join(os.fsencode(path) + b"\0" for path in untracked)
        attrs = git("check-attr", "-z", "--stdin", "diff", stdin=paths)
        fields = iter(attrs.removesuffix(b"\0").split(b"\0"))
        for name, _, attr in zip(fields, fields, fields, strict=True):
            path = os.fsdecode(name)
            if attr == b"unspecified":
                added += _new_file_lines(Path(workdir) / path)
            elif attr != b"unset":
                data = git(*diff, "--no-index", "--", "/dev/null", path, allowed=(0, 1))
                added += _numstat(data, set())[0]
    return PanelLineStats((added, removed), staged_stats)
