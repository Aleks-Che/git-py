"""Own one independent repository VM and mutation queue per open tab."""
from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal

from src.core.repository import RepositoryManager
from src.viewmodels.main_viewmodel import MainViewModel


def _identity(key: str) -> str:
    # SSH paths refer to a different file system and are always case sensitive.
    # The empty key belongs to the initial page before a repository is chosen.
    if not key or key.startswith(("ssh:", "ssh-config:")):
        return key
    return os.path.normcase(os.path.normpath(key))


class RepoSession(QObject):
    """Keep inactive tabs running. Retire closed readers without blocking the GUI."""

    busy_changed = Signal(bool)
    drained = Signal()
    _retiring: set[RepoSession] = set()

    @staticmethod
    def open_local(path: str, *, initialize: bool = False) -> RepositoryManager:
        """Validate a local checkout before creating or activating its tab."""
        manager = RepositoryManager()
        if initialize:
            manager.init(path)
        else:
            manager.open(path)
        return manager

    def __init__(
        self, key: str, parent: QObject | None = None, *, vm: MainViewModel | None = None,
        config_path: Path | str | None = None, async_enabled: bool = True,
    ) -> None:
        super().__init__(parent)
        self.key = key
        self.vm = vm or MainViewModel(self, async_enabled=async_enabled, config_path=config_path)
        self.vm.bind_to_session()
        if vm is not None:
            vm.setParent(self)
        self._closed = False
        self._activity = False
        self._searching = False
        self._busy = False
        self.vm.busy_changed.connect(self._update_busy)
        self.vm.remote.busy_changed.connect(self._update_busy)
        self.vm.activity_changed.connect(self._on_activity)
        self.vm.graph_view_model().search_loading_changed.connect(self._on_search)
        self.vm.submodules.state_changed.connect(self._update_busy)
        self._update_busy()

    @property
    def busy(self) -> bool:
        return self._busy

    @property
    def can_close(self) -> bool:
        return self._closed or self.vm.can_dispose_session

    @property
    def closed(self) -> bool:
        return self._closed

    def _on_activity(self, active: bool) -> None:
        self._activity = active
        self._update_busy()

    def _on_search(self, searching: bool) -> None:
        self._searching = searching
        self._update_busy()

    def _update_busy(self) -> None:
        value = not self._closed and (
            self.vm.is_busy() or self.vm.remote.busy or self._activity
            or self._searching or self.vm.submodules.loading
        )
        if value != self._busy:
            self._busy = value
            self.busy_changed.emit(value)

    def dispose(self) -> bool:
        if self._closed:
            return True
        if not self.can_close:
            return False
        was_busy = self._busy
        self._closed = True
        owner = self.parent()
        if isinstance(owner, RepoSessionRegistry):
            owner._sessions.pop(_identity(self.key), None)
        # A window can be destroyed immediately after a tab closes. Keep this
        # QObject tree alive until its own workers deliver their final signals.
        self.setParent(None)
        self._retiring.add(self)
        self.vm.dispose_session()
        self._update_busy()
        if was_busy:
            # A direct busy_changed handler can close this tab before the
            # initiating slot has registered its reader (e.g. graph paging).
            QTimer.singleShot(0, self._release_when_idle)
        else:
            self._release_when_idle()
        return True

    def _release_when_idle(self) -> None:
        if self.vm.session_workers_running():
            QTimer.singleShot(50, self._release_when_idle)
            return
        self.drained.emit()
        self._retiring.discard(self)
        self.deleteLater()


class RepoSessionRegistry(QObject):
    """Resolve tab keys to sessions, retaining the initial VM on first open."""

    def __init__(
        self, parent: QObject | None = None, *,
        config_path: Path | str | None = None, async_enabled: bool = True,
    ) -> None:
        super().__init__(parent)
        self._config_path = config_path
        self._async_enabled = async_enabled
        self._sessions: dict[str, RepoSession] = {}

    @property
    def sessions(self) -> tuple[RepoSession, ...]:
        return tuple(self._sessions.values())

    def get(self, key: str) -> RepoSession | None:
        return self._sessions.get(_identity(key))

    def get_or_create(self, key: str, *, vm: MainViewModel | None = None) -> RepoSession:
        identity = _identity(key)
        if identity not in self._sessions:
            self._sessions[identity] = RepoSession(
                key, self, vm=vm, config_path=self._config_path, async_enabled=self._async_enabled,
            )
        return self._sessions[identity]

    def rekey(self, old_key: str, new_key: str) -> RepoSession:
        old, new = _identity(old_key), _identity(new_key)
        if old != new and new in self._sessions:
            raise ValueError("A session already exists for the destination.")
        session = self._sessions.pop(old)
        session.key = new_key
        self._sessions[new] = session
        return session

    def close(self, key: str) -> bool:
        session = self.get(key)
        return session is None or session.dispose()

    def close_all(self) -> bool:
        sessions = self.sessions
        if any(not session.can_close for session in sessions):
            return False
        return all(session.dispose() for session in sessions)
