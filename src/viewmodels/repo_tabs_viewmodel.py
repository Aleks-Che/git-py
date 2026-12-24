"""ViewModel for the repository tab bar.

Manages local and SSH tabs and the active tab index. The path-based
interface only exposes repositories on the local filesystem.
The :class:`RepoBarWidget` in ``src/ui/widgets/`` consumes this VM.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from PySide6.QtCore import QObject, Signal

from src.core.remote.target import SshTarget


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
    tabs_changed(list[str])
        Emitted on every add / remove / reorder with local paths only.
        Use ``entries`` for the full list indexed by the tab bar.
    """

    active_tab_changed = Signal(int)   # index or -1
    tabs_changed = Signal(object)      # list[str]

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._tabs: list[RepoTab] = []
        self._active_index: int = -1
        self._locked = False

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
        """Freeze tab selection and contents while a clone owns the workspace."""
        self._locked = locked

    def add_tab(self, path: str) -> int:
        """Add a new repository tab and activate it.

        If a tab for *path* already exists it is just activated.
        Returns the index of the (possibly pre-existing) tab, or -1 while locked.
        """
        if self._locked:
            return -1
        path = Path(path).resolve().as_posix()
        return self._activate(RepoTab(path), self._index_of(path))

    def add_remote_tab(self, target: SshTarget, remote_path: str) -> int:
        """Open an SSH clone result. Keep its POSIX path literal on every platform."""
        if self._locked:
            return -1
        tab = RepoTab(remote_path, target)
        existing = next((i for i, other in enumerate(self._tabs) if other.key == tab.key), -1)
        return self._activate(tab, existing)

    def _activate(self, tab: RepoTab, existing: int) -> int:
        if existing >= 0:
            self.set_active_tab(existing)
            return existing
        self._tabs.append(tab)
        self._tabs_changed()
        self.set_active_tab(len(self._tabs) - 1)
        return len(self._tabs) - 1

    def move_tab(self, source: int, destination: int) -> None:
        """Reorder tabs while keeping the same repository active."""
        if not (0 <= source < len(self._tabs) and 0 <= destination < len(self._tabs)):
            return
        if self._locked or source == destination:
            return
        active = self.active_tab
        previous_index = self._active_index
        self._tabs.insert(destination, self._tabs.pop(source))
        self._active_index = self._tabs.index(active) if active is not None else -1
        self._tabs_changed()
        if self._active_index != previous_index:
            self.active_tab_changed.emit(self._active_index)

    def remove_tab(self, index: int) -> None:
        """Remove the tab at *index* (the repo itself is untouched).

        The active index is adjusted so it keeps pointing at the same
        repository whenever possible:

        * if the removed tab was to the left of the active one, the
          active index is decremented;
        * if the removed tab was the active one, the next tab (or the
          previous one, when it was the rightmost) becomes active;
        * if no tabs remain, the active index becomes -1.
        """
        if self._locked or index < 0 or index >= len(self._tabs):
            return
        prev_active = self._active_index
        self._tabs.pop(index)
        if not self._tabs:
            self._active_index = -1
        elif prev_active == index:
            # The active tab was removed. Prefer the next tab if any,
            # otherwise fall back to the (new) rightmost tab.
            if index < len(self._tabs):
                self._active_index = index  # next shifted into removed slot
            else:
                self._active_index = len(self._tabs) - 1
        elif prev_active > index:
            # Removed tab sat to the left of the active one.
            self._active_index = prev_active - 1
        self._tabs_changed()
        self.active_tab_changed.emit(self._active_index)

    def close_others(self, index: int) -> None:
        """Remove every tab except the one at *index*.

        No-op when *index* is out of range or when there is only one
        tab left (the menu disables the action in that case anyway).
        The active index is updated so :attr:`active_tab` keeps
        pointing at a real repository after the rebuild.
        """
        if self._locked or index < 0 or index >= len(self._tabs):
            return
        if len(self._tabs) <= 1:
            return
        target = self._tabs[index]
        self._tabs = [target]
        self._active_index = 0
        self._tabs_changed()
        self.active_tab_changed.emit(self._active_index)

    def close_to_right(self, index: int) -> None:
        """Remove every tab to the right of *index*.

        No-op when *index* is out of range or when *index* is already
        the rightmost tab. The active index is trimmed to the last
        surviving tab so :attr:`active_tab` stays consistent.
        """
        if self._locked or index < 0 or index >= len(self._tabs):
            return
        if index >= len(self._tabs) - 1:
            return
        self._tabs = self._tabs[: index + 1]
        if self._active_index >= len(self._tabs):
            self._active_index = len(self._tabs) - 1
        self._tabs_changed()
        self.active_tab_changed.emit(self._active_index)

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
        """Remove all tabs."""
        if self._locked:
            return
        self._tabs.clear()
        self._active_index = -1
        self._tabs_changed()
        self.active_tab_changed.emit(-1)

    # ----- config persistence -------------------------------------------

    def load_from_state(self, paths: list[str], active_path: str | None) -> None:
        """Restore tab state from config data."""
        if self._locked:
            return
        self._tabs = [RepoTab(Path(p).resolve().as_posix()) for p in paths]
        if active_path is not None:
            idx = self._index_of(active_path)
            self._active_index = idx if idx >= 0 else (len(self._tabs) - 1 if self._tabs else -1)
        else:
            self._active_index = len(self._tabs) - 1 if self._tabs else -1
        self._tabs_changed()
        self.active_tab_changed.emit(self._active_index)

    def save_to_state(self) -> dict[str, Any]:
        """Only local tabs can be restored by the path-based config."""
        return {
            "paths": self.tabs,
            "active_path": self.active_path,
        }

    # ----- internals ----------------------------------------------------

    def _index_of(self, path: str) -> int:
        norm = Path(path).resolve()
        for i, tab in enumerate(self._tabs):
            if tab.kind == "local" and Path(tab.path) == norm:
                return i
        return -1

    def _tabs_changed(self) -> None:
        self.tabs_changed.emit(self.tabs)


__all__ = ["RepoTab", "RepoTabViewModel"]
