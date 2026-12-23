"""Editable bisect bounds and the current, independently restored Git session."""
from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Signal

from src.core.exceptions import DirtyWorkTreeError, GitError
from src.core.repository import RepositoryManager
from src.utils.latest_worker import LatestWorker
from src.viewmodels.bisect_commands import (
    BisectCommand,
    MarkBisectCommand,
    ResetBisectCommand,
    StartBisectCommand,
)

if TYPE_CHECKING:
    from src.core.bisect import BisectPlan, BisectState
    from src.viewmodels.main_viewmodel import MainViewModel


def _read_plan(path: str, good: str, bad: str) -> BisectPlan:
    from src.core.bisect import prepare_bisect

    repo = RepositoryManager(path)
    try:
        return prepare_bisect(repo, good, bad)
    finally:
        repo.close()


class BisectViewModel(QObject):
    """Only explicit confirmation of the displayed snapshot can change HEAD."""

    state_changed = Signal()
    error_occurred = Signal(str)

    def __init__(self, main: MainViewModel, *, async_enabled: bool = True):
        super().__init__(main)
        self._main = main
        self._async_enabled = async_enabled
        self._loader = LatestWorker(self)
        self._loader.finished.connect(self._loaded)
        self._loader.failed.connect(self._failed)
        self.active = self.loading = False
        self._pending = self._dispatching = False
        self._dirty = False
        self.good, self.bad = "", "HEAD"
        self.plan: BisectPlan | None = None
        self.state: BisectState | None = None
        self.error = self.session_error = ""
        self.error_occurred.connect(main.error_occurred)
        main.repository_changed.connect(self._repository_changed)
        main.busy_changed.connect(self._availability_changed)
        main.conflict_state_changed.connect(self._availability_changed)
        panel = main.commit_panel_view_model()
        panel.file_editor.state_changed.connect(self._availability_changed)
        panel.file_changes_changed.connect(self._status_changed)

    @property
    def dirty(self) -> bool:
        return self._dirty or bool(self.state and self.state.dirty)

    @property
    def busy(self) -> bool:
        return (
            self.loading or self._pending or self._dispatching
            or self._main.bisect_mutating or self._main.is_busy()
        )

    @property
    def blocked_reason(self) -> str:
        manager = self._main.repository_manager()
        if not manager or not manager.is_open:
            return "Open a repository first."
        if manager.is_bare:
            return "Bisect requires a working folder."
        if self.session_error:
            return self.session_error
        if self._main.conflict_state():
            return "Finish or abort the current Git operation first."
        if self._main.commit_panel_view_model().file_editor.active:
            return "Finish editing the file before changing revisions."
        if self.dirty:
            if self.state is not None:
                return "Preserve your changes and restore a clean worktree before continuing."
            return "Commit or stash all changes, or start bisect in a separate clean worktree."
        return ""

    @property
    def can_prepare(self) -> bool:
        return (
            self.active and self.state is None and not self.busy and not self.blocked_reason
            and bool(self.good.strip() and self.bad.strip())
        )

    @property
    def can_start(self) -> bool:
        return self.plan is not None and self.can_prepare

    @property
    def can_reset(self) -> bool:
        return self.active and self.state is not None and not self.busy and not self.blocked_reason

    @property
    def can_mark(self) -> bool:
        return self.can_reset and not (self.state.result_sha or self.state.candidates)

    def _cancel_read(self) -> None:
        self._loader.invalidate()
        self.loading = False

    def _clear_plan(self) -> None:
        self._cancel_read()
        self.plan = None
        self.error = self.session_error

    def _repository_changed(self) -> None:
        # Main may already have restored the new checkout's session.
        self._pending = False
        self.good, self.bad = "", "HEAD"
        self._dirty = bool(self._main.commit_panel_view_model().file_changes())
        self._clear_plan()
        self.state_changed.emit()

    def _availability_changed(self) -> None:
        if self.active:
            self.state_changed.emit()

    def _status_changed(self) -> None:
        dirty = bool(self._main.commit_panel_view_model().file_changes())
        if self._dirty != dirty:
            self._dirty = dirty
            self._clear_plan()
            self._availability_changed()

    def set_session(self, state: BisectState | None, error: str = "") -> None:
        """A routine status refresh must preserve the draft and confirmation identity."""
        pending, self._pending = self._pending, False
        if state == self.state and error == self.session_error:
            if pending:
                self.state_changed.emit()
            return
        self.state, self.session_error = state, error
        self._clear_plan()
        self.state_changed.emit()

    def open(self, good: str = "", bad: str = "") -> None:
        self.active = True
        self._status_changed()
        if self.state is None and not self.session_error:
            self.set_bounds(good or self.good, bad or self.bad)
        self.state_changed.emit()

    def close(self) -> None:
        self.active = False
        self._cancel_read()
        self.state_changed.emit()

    def set_bounds(self, good: str, bad: str) -> None:
        if (self.state is not None or self.session_error or self._pending or self._dispatching
                or (good, bad) == (self.good, self.bad)):
            return
        self._clear_plan()
        self.good, self.bad = good, bad
        self.state_changed.emit()

    def prepare(self) -> None:
        if not self.can_prepare:
            return
        self._clear_plan()
        self.loading = True
        key = (self._main.repository_manager().path, self.good.strip(), self.bad.strip())
        read = partial(_read_plan, *key)
        if self._async_enabled:
            self._loader.submit(key, read)
            self.state_changed.emit()
            return
        try:
            plan = read()
        except GitError as exc:
            self._failed(key, exc)
        else:
            self._loaded(key, plan)

    def _loaded(self, _key, plan: BisectPlan) -> None:
        self.loading = False
        self.plan = plan
        self.state_changed.emit()

    def _fail(self, error: str) -> None:
        self.error = error
        self.error_occurred.emit(error)
        self.state_changed.emit()

    def command_failed(self, message: str) -> None:
        """Release a submitted step and require fresh approval of a failed start."""
        self._clear_plan()
        self.set_session(self.state, self.session_error)
        self._fail(message)

    def _failed(self, _key, exc: Exception) -> None:
        self.loading = False
        if isinstance(exc, DirtyWorkTreeError):
            self._dirty = True
        self._fail(str(exc))

    def _submit(self, command: BisectCommand) -> bool:
        # In synchronous mode set_session can fire before this call returns.
        # Async mode keeps the guard until Main publishes the new Git state.
        self._pending = self._dispatching = True
        self.error = ""
        try:
            if not self._main.run_bisect_command(command):
                self._pending = False
                return False
            return True
        finally:
            self._dispatching = False
            self.state_changed.emit()

    def start(self, plan: BisectPlan) -> bool:
        if not self.can_start:
            return False
        if plan is not self.plan:
            self._fail("The bisect plan changed. Review the current bounds again.")
            return False
        return self._submit(StartBisectCommand(self._main.repository_manager(), plan))

    def mark(self, verdict: str, expected_state: BisectState | None = None) -> bool:
        if not self.can_mark:
            return False
        if expected_state is not None and expected_state is not self.state:
            self._fail("The bisect step changed. Check the current revision before answering.")
            return False
        if verdict not in ("good", "bad", "skip"):
            self._fail("Choose Good, Bad or Skip.")
            return False
        return self._submit(MarkBisectCommand(self._main.repository_manager(), self.state, verdict))

    def reset(self, state: BisectState) -> bool:
        if not self.can_reset:
            return False
        if state is not self.state:
            self._fail("The bisect step changed. Review the current session before resetting.")
            return False
        return self._submit(ResetBisectCommand(self._main.repository_manager(), state))
