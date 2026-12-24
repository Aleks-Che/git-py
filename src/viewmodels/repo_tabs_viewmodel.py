"""ViewModel for the repository tab bar.

Manages local and SSH tabs and the active tab index. The path-based
interface only exposes repositories on the local filesystem.
The :class:`RepoBarWidget` in ``src/ui/widgets/`` consumes this VM.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from PySide6.QtCore import QObject, Signal

from src.core.remote.target import SshTarget
from src.utils.config import load_repo_tabs, save_repo_tabs


@dataclass(frozen=True)
class RepoTab:
    """Display metadata for an open repository, without SSH credentials."""

    path: str
    target: SshTarget | None = None

    def __post_init__(self) -> None:
        if self.target and self.target.identity_file:
            object.__setattr__(self, "target", replace(self.target, identity_file=""))

    @property
    def kind(self) -> Literal["local", "remote"]:
        return "remote" if self.target else "local"

    @property
    def label(self) -> str:
        if self.target:
            return f"{self.target.label}:{self.path}"
        return Path(self.path).name or self.path

    @property
    def key(self) -> str:
        if self.target:
            mode = "ssh-config" if self.target.from_config else "ssh"
            return f"{mode}:{self.target.destination}:{self.target.port}:{self.path}"
        return self.path


class RepoTabViewModel(QObject):
    """Holds the list of open repositories and the active index.

    Signals
    -------
    active_tab_changed(int)
        Emitted when the active tab index changes (or -1 when none).
    entries_changed(tuple[RepoTab, ...], tuple[RepoTab, ...])
        Previous and new tab snapshots, before selection notifications.
    tabs_changed(list[str])
        Emitted on every add / remove / reorder with local paths only.
        Use ``entries`` for the full list indexed by the tab bar.
    """

    active_tab_changed = Signal(int)   # index or -1
    entries_changed = Signal(object, object)
    tabs_changed = Signal(object)      # list[str]

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._tabs: list[RepoTab] = []
        self._tabs_revision = 0
        self._active_index: int = -1
        self._locked = False
        self._close_guard: Callable[[RepoTab], bool] | None = None

    # ----- properties ---------------------------------------------------

    @property
    def tabs(self) -> list[str]:
        return [tab.path for tab in self._tabs if tab.kind == "local"]

    @property
    def entries(self) -> tuple[RepoTab, ...]:
        return tuple(self._tabs)

    @property
    def active_index(self) -> int:
        return self._active_index

    @property
    def active_tab(self) -> RepoTab | None:
        if 0 <= self._active_index < len(self._tabs):
            return self._tabs[self._active_index]
        return None

    @property
    def active_path(self) -> str | None:
        tab = self.active_tab
        return tab.path if tab and tab.kind == "local" else None

    @property
    def count(self) -> int:
        return len(self._tabs)

    @property
    def locked(self) -> bool:
        return self._locked

    # ----- mutations ----------------------------------------------------

    def set_locked(self, locked: bool) -> None:
        """Explicit global freeze. Session operations use the close guard instead."""
        self._locked = locked

    def set_close_guard(self, guard: Callable[[RepoTab], bool] | None) -> None:
        """Allow individual sessions to veto closing without blocking tab switches."""
        self._close_guard = guard

    def add_tab(self, path: str, *, activate: bool = True) -> int:
        """Add a new repository tab and activate it.

        Set *activate* to False for a clone completed in the background.
        Returns the index of the (possibly pre-existing) tab, or -1 while locked.
        """
        if self._locked:
            return -1
        path = Path(path).resolve().as_posix()
        return self._add(RepoTab(path), self._index_of(path), activate)

    def add_remote_tab(
        self, target: SshTarget, remote_path: str, *, activate: bool = True,
    ) -> int:
        """Open an SSH clone result. Keep its POSIX path literal on every platform."""
        if self._locked:
            return -1
        tab = RepoTab(remote_path, target)
        existing = next((i for i, other in enumerate(self._tabs) if other.key == tab.key), -1)
        return self._add(tab, existing, activate)

    def _add(self, tab: RepoTab, existing: int, activate: bool) -> int:
        activate = activate or self.active_tab is None
        if existing >= 0:
            if activate:
                self.set_active_tab(existing)
            return existing
        before = self.entries
        index = len(before)
        self._tabs.append(tab)
        if activate:
            self._active_index = index
        self._tabs_changed(before)
        if activate:
            self.active_tab_changed.emit(index)
        return index

    def move_tab(self, source: int, destination: int) -> None:
        """Reorder tabs while keeping the same repository active."""
        if not (0 <= source < len(self._tabs) and 0 <= destination < len(self._tabs)):
            return
        if self._locked or source == destination:
            return
        before = self.entries
        active = self.active_tab
        previous_index = self._active_index
        self._tabs.insert(destination, self._tabs.pop(source))
        self._active_index = self._tabs.index(active) if active is not None else -1
        self._tabs_changed(before)
        if self._active_index != previous_index:
            self.active_tab_changed.emit(self._active_index)

    def remove_tab(self, index: int) -> None:
        """Close a tab, preferring its right neighbour if it was active."""
        if 0 <= index < self.count:
            self._close_tabs({index})

    def close_others(self, index: int) -> None:
        """Close eligible tabs except the one at *index*."""
        if 0 <= index < self.count:
            self._close_tabs(set(range(self.count)) - {index}, fallback=index)

    def close_to_right(self, index: int) -> None:
        """Close eligible tabs to the right of *index*."""
        if 0 <= index < self.count:
            self._close_tabs(set(range(index + 1, self.count)), fallback=index)

    def set_active_tab(self, index: int) -> None:
        """Switch the active tab. An invalid index drops the selection."""
        if self._locked:
            return
        if index < 0 or index >= len(self._tabs):
            if self._active_index != -1:
                self._active_index = -1
                self.active_tab_changed.emit(-1)
            return
        if index != self._active_index:
            self._active_index = index
            self.active_tab_changed.emit(index)

    def clear(self) -> None:
        """Close all eligible tabs."""
        self._close_tabs(set(range(self.count)))

    def _allowed_closures(self, indices: set[int]) -> set[int]:
        guard = self._close_guard
        if guard is None:
            return indices
        revision = self._tabs_revision
        allowed = set()
        for i in sorted(indices):
            if guard(self._tabs[i]):
                allowed.add(i)
            # A confirmation may run a nested event loop. Never continue with
            # stale positions, even if a tab was closed and reopened by name.
            if self._locked or self._tabs_revision != revision:
                return set()
        return allowed

    def _close_tabs(self, indices: set[int], *, fallback: int | None = None) -> None:
        if self._locked or not indices:
            return
        before = self.entries
        previous = self._active_index
        closing = self._allowed_closures(indices)
        if not closing:
            return
        retained = [i for i in range(len(before)) if i not in closing]
        active = self._active_index
        if active in retained:
            self._active_index = retained.index(active)
        elif previous in retained:
            # The editor may have temporarily activated a tab to ask about saving.
            self._active_index = retained.index(previous)
        elif not retained or active == -1:
            self._active_index = -1
        elif fallback is not None:
            self._active_index = retained.index(fallback)
        else:
            self._active_index = next(
                (i for i, old in enumerate(retained) if old > active), len(retained) - 1,
            )
        self._tabs = [before[i] for i in retained]
        self._tabs_changed(before)
        self.active_tab_changed.emit(self._active_index)

    # ----- config persistence -------------------------------------------

    def load_from_state(self, paths: list[str], active_path: str | None) -> None:
        """Restore a legacy local-only tab list."""
        self.load_from_config({"recent_repos": paths, "active_repo": active_path})

    def load_from_config(self, config: Mapping[str, Any]) -> None:
        """Restore metadata in one update. Only the selected tab is activated."""
        if self._locked:
            return
        entries, active = load_repo_tabs(config)
        tabs: list[RepoTab] = []
        local_indices: dict[Path, int] = {}
        selected = -1
        for i, (path, target) in enumerate(entries):
            index = len(tabs)
            if target is None:
                try:
                    local = Path(path).resolve()
                except (OSError, RuntimeError, ValueError):
                    continue
                index = local_indices.setdefault(local, index)
                path = local.as_posix()
            if index == len(tabs):
                tabs.append(RepoTab(path, target))
            if i == active:
                selected = index
        before = self.entries
        if self._close_guard is not None:
            kept = set(tabs)
            removed = {i for i, tab in enumerate(before) if tab not in kept}
            if self._allowed_closures(removed) != removed:
                return
        self._tabs = tabs
        self._active_index = selected
        self._tabs_changed(before)
        self.active_tab_changed.emit(self._active_index)

    def save_to_config(self, config: dict[str, Any]) -> None:
        """Persist the ordered list and the active position without credentials."""
        save_repo_tabs(config, [(tab.path, tab.target) for tab in self._tabs], self._active_index)

    def save_to_state(self) -> dict[str, Any]:
        """Only local tabs can be restored by the path-based config."""
        return {
            "paths": self.tabs,
            "active_path": self.active_path,
        }

    # ----- internals ----------------------------------------------------

    def _index_of(self, path: str) -> int:
        norm = Path(path)
        for i, tab in enumerate(self._tabs):
            if tab.kind == "local" and Path(tab.path) == norm:
                return i
        return -1

    def _tabs_changed(self, before: tuple[RepoTab, ...]) -> None:
        if before != self.entries:
            self._tabs_revision += 1
            self.entries_changed.emit(before, self.entries)
        self.tabs_changed.emit(self.tabs)


__all__ = ["RepoTab", "RepoTabViewModel"]
