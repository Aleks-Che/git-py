"""Reuse an exact history count across page requests for the same checkout."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.core.repository import RepositoryManager


@dataclass(frozen=True)
class HistoryRoots:
    directory: Path
    tips: frozenset[str]
    packed_refs: tuple[int, int, int] | None

    @classmethod
    def read(cls, manager: RepositoryManager, tips: frozenset[str]) -> HistoryRoots | None:
        from src.core.worktree_inventory import common_git_dir

        common = Path(common_git_dir(manager))
        # Deepening a shallow clone, grafts and replacement refs can all change
        # reachability without moving a branch. Count afresh in these cases.
        if any((common / name).exists() for name in ("shallow", "info/grafts", "refs/replace")):
            return None
        try:
            stat = (common / "packed-refs").stat()
        except FileNotFoundError:
            packed = None
        else:
            packed = stat.st_ino, stat.st_size, stat.st_mtime_ns
        return cls(common, tips, packed)


class HistoryCountCache:
    """Keep one immutable entry. Readers never share repository handles."""

    def __init__(self) -> None:
        self._entry: tuple[HistoryRoots, int] | None = None

    def lookup(self, roots: HistoryRoots | None) -> int | None:
        entry = self._entry
        return entry[1] if entry and entry[0] == roots else None

    def remember(self, manager: RepositoryManager, roots: HistoryRoots | None, total: int) -> None:
        if roots and HistoryRoots.read(manager, roots.tips) == roots:
            self._entry = (roots, total)
