"""Added and removed text lines in the staging panel's two file lists."""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

import pygit2

from src.core.exceptions import GitError
from src.core.status import STAGED_FLAGS, UNSTAGED_FLAGS, read_status_git

_PathStats = dict[str, tuple[int, int] | None]


@dataclass(frozen=True)
class PanelLineStats:
    """Two independent comparisons. None denotes a binary or unavailable file."""

    unstaged: tuple[int, int] = (0, 0)
    staged: tuple[int, int] = (0, 0)
    unstaged_by_path: _PathStats = field(default_factory=dict)
    staged_by_path: _PathStats = field(default_factory=dict)


def _totals(stats: _PathStats) -> tuple[int, int]:
    added = removed = 0
    for counts in stats.values():
        if counts is not None:
            added += counts[0]
            removed += counts[1]
    return added, removed


def _numstat(data: bytes) -> _PathStats:
    stats: _PathStats = {}
    fields = iter(data.removesuffix(b"\0").split(b"\0"))
    for record in fields:
        if not record:
            continue
        plus, minus, path = record.split(b"\t", 2)
        if path:
            stats[os.fsdecode(path)] = None if plus == b"-" else (int(plus), int(minus))
        else:
            # Status uses --no-renames and shows two rows. Split Git's rename
            # counts between them without counting unchanged lines twice.
            old_path, new_path = os.fsdecode(next(fields)), os.fsdecode(next(fields))
            stats[old_path] = None if minus == b"-" else (0, int(minus))
            stats[new_path] = None if plus == b"-" else (int(plus), 0)
    return stats


def _new_file_lines(path: Path) -> int | None:
    """Count ordinary untracked files in chunks, using Git's binary probe."""
    try:
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            target = os.fsencode(os.readlink(path))
            return target.count(b"\n") + int(not target.endswith(b"\n"))
        if not stat.S_ISREG(mode):
            return None
        with path.open("rb") as stream:
            chunk = stream.read(8000)
            if b"\0" in chunk:
                return None
            lines = 0
            partial_line = False
            while chunk:
                lines += chunk.count(b"\n")
                partial_line = not chunk.endswith(b"\n")
                chunk = stream.read(1024 * 1024)
            return lines + partial_line
    except FileNotFoundError:
        return None  # Removed between the status scan and this read.
    except OSError as exc:
        raise GitError(f"Cannot count lines in {path}: {exc}") from exc


def read_panel_line_stats(
    git_dir: str, workdir: str, raw_status: dict[str, int],
) -> PanelLineStats:
    """Compare HEAD to index and index to disk, including untracked text files."""
    git = partial(read_status_git, git_dir, workdir)
    diff = ("diff", "--numstat", "-z", "--no-ext-diff", "--no-textconv", "--no-color")
    staged: _PathStats = {}
    unstaged: _PathStats = {}
    if any(flag & STAGED_FLAGS for flag in raw_status.values()):
        staged = _numstat(git(*diff, "--cached", "--find-renames", "--diff-filter=u"))
    if any(flag & UNSTAGED_FLAGS for flag in raw_status.values()):
        unstaged = _numstat(git(*diff, "--no-renames", "--diff-filter=u"))

    # Intent-to-add paths are reported as new but already have a diff.
    untracked = {
        path for path, flag in raw_status.items()
        if flag & pygit2.GIT_STATUS_WT_NEW and path not in unstaged
    }
    if untracked:
        # Check attributes in one batch. Only custom diff drivers need a Git
        # process per file. Ordinary new files can be counted directly.
        paths = b"".join(os.fsencode(path) + b"\0" for path in untracked)
        attrs = git("check-attr", "-z", "--stdin", "diff", stdin=paths)
        fields = iter(attrs.removesuffix(b"\0").split(b"\0"))
        for name, _, attr in zip(fields, fields, fields, strict=True):
            path = os.fsdecode(name)
            if attr == b"unspecified":
                lines = _new_file_lines(Path(workdir) / path)
                unstaged[path] = (lines, 0) if lines is not None else None
            elif attr == b"unset":
                unstaged[path] = None
            else:
                data = git(*diff, "--no-index", "--", "/dev/null", path, allowed=(0, 1))
                unstaged[path] = _numstat(data).get(path, (0, 0))
    return PanelLineStats(_totals(unstaged), _totals(staged), unstaged, staged)
