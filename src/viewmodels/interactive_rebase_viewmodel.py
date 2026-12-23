"""Edit an immutable sequence of existing commits; only MainViewModel starts Git."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from functools import partial
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Signal

from src.core.exceptions import DirtyWorkTreeError, GitError
from src.core.rebase_editor import replay_message
from src.core.rebase_plan import (
    MAX_REBASE_STEPS,
    RebasePlan,
    RebaseStep,
    read_rebase_plan,
    validate_rebase_plan,
)
from src.core.repository import RepositoryManager
from src.utils.latest_worker import LatestWorker

if TYPE_CHECKING:
    from src.viewmodels.main_viewmodel import MainViewModel


@dataclass(frozen=True)
class PlannedCommit:
    """A message preview and its sources. Rewritten commit IDs are not yet known."""

    message: str
    steps: tuple[RebaseStep, ...]


def planned_commits(plan: RebasePlan) -> tuple[PlannedCommit, ...]:
    groups: list[list[RebaseStep]] = []
    for step in plan.steps:
        if step.action == "drop":
            continue
        if step.action in ("squash", "fixup"):
            if not groups:
                return ()  # invalid intermediate drag or action choice
            groups[-1].append(step)
        else:
            groups.append([step])

    return tuple(
        PlannedCommit(replay_message([asdict(step) for step in group]), tuple(group))
        for group in groups
    )


def _read(path: str, first_sha: str, count: int) -> RebasePlan:
    repo = RepositoryManager(path)
    try:
        return read_rebase_plan(repo, first_sha, count=count)
    finally:
        repo.close()


class InteractiveRebaseViewModel(QObject):
    """The editable proposal is separate from the submitted operation and its Undo."""

    state_changed = Signal()
    submitted = Signal()
    error_occurred = Signal(str)

    def __init__(
        self, main: MainViewModel, *, async_enabled: bool = True, count: int = 5,
    ) -> None:
        super().__init__(main)
        self._main = main
        self._async_enabled = async_enabled
        self._loader = LatestWorker(self)
        self._loader.finished.connect(self._loaded)
        self._loader.failed.connect(self._failed)
        self._visible = self._submitted = self.loading = False
        self._dirty = False
        self.count = max(1, min(count, MAX_REBASE_STEPS))
        self.first_sha = ""
        self._original: RebasePlan | None = None
        self.plan: RebasePlan | None = None
        self.selected_index = -1
        self._drafts: dict[str, str] = {}
        self.error = self.validation = ""
        self.error_occurred.connect(main.error_occurred)
        main.repository_changed.connect(self.close)
        main.busy_changed.connect(self._availability_changed)
        main.conflict_state_changed.connect(self._availability_changed)
        panel = main.commit_panel_view_model()
        panel.file_editor.state_changed.connect(self._availability_changed)
        panel.file_changes_changed.connect(self._status_changed)

    def _availability_changed(self) -> None:
        if self._visible:
            self.state_changed.emit()

    def _status_changed(self) -> None:
        if self._visible:
            self._dirty = bool(self._main.commit_panel_view_model().file_changes())
            self.state_changed.emit()

    @property
    def busy(self) -> bool:
        return self.loading or self._submitted or self._main.is_busy()

    @property
    def steps(self) -> tuple[RebaseStep, ...]:
        return self.plan.steps if self.plan else ()

    @property
    def selected(self) -> RebaseStep | None:
        if 0 <= self.selected_index < len(self.steps):
            return self.steps[self.selected_index]
        return None

    @property
    def changed(self) -> bool:
        return self.plan != self._original

    @property
    def blocked_reason(self) -> str:
        manager = self._main.repository_manager()
        if manager is None or not manager.is_open:
            return "Open a repository first."
        if manager.is_bare:
            return "Interactive rebase requires a working folder."
        if self._main.conflict_state():
            return "Finish or abort the current Git operation, then refresh."
        if self._main.commit_panel_view_model().file_editor.active:
            return "Finish editing the file before starting a rebase."
        if self._dirty:
            return "Commit or stash all changes, including untracked files, then refresh."
        return ""

    @property
    def can_submit(self) -> bool:
        return (
            self._visible and not self.busy and self.plan is not None and self.changed
            and not self.validation and not self.blocked_reason
        )

    def _clear(self) -> None:
        self._loader.invalidate()
        self.plan = self._original = None
        self._drafts.clear()
        self.error = self.validation = ""
        self.loading = self._submitted = self._dirty = False
        self.selected_index = -1

    def close(self) -> None:
        self._visible = False
        self.first_sha = ""
        self._clear()
        self.state_changed.emit()

    def open(self, first_sha: str = "") -> None:
        self._visible = True
        self.first_sha = first_sha
        self.refresh()

    def refresh(self, count: int | None = None) -> None:
        """An explicit count replaces a graph-anchored range with the latest N commits."""
        if not self._visible or self._submitted:
            return
        if count is not None:
            self.count = max(1, min(count, MAX_REBASE_STEPS))
            self.first_sha = ""
        self._clear()
        if self._main.is_busy() or self.blocked_reason:
            self.state_changed.emit()
            return
        manager = self._main.repository_manager()
        read = partial(_read, manager.path, self.first_sha, self.count)
        self.loading = True
        key = (manager.path, self.first_sha, self.count)
        if self._async_enabled:
            self._loader.submit(key, read)
            self.state_changed.emit()
        else:
            try:
                result = read()
            except GitError as exc:
                self._failed(key, exc)
            else:
                self._loaded(key, result)

    def _failed(self, _key, exc: Exception) -> None:
        self.loading = False
        self.error = str(exc)
        if isinstance(exc, DirtyWorkTreeError):
            self.error += " Then refresh the plan."
        self.error_occurred.emit(self.error)
        self.state_changed.emit()

    def _loaded(self, _key, plan: RebasePlan) -> None:
        self.loading = False
        self._original = self.plan = plan
        self.selected_index = 0 if self.steps else -1
        self._validate()

    def select_step(self, index: int) -> None:
        if not self.busy and index != self.selected_index and 0 <= index < len(self.steps):
            self.selected_index = index
            self.state_changed.emit()

    def move_step(self, source: int, destination: int) -> None:
        """Both indices refer to rows, not insertion gaps."""
        if (
            self.busy or self.plan is None or source == destination
            or not 0 <= source < len(self.steps) or not 0 <= destination < len(self.steps)
        ):
            return
        steps = list(self.steps)
        steps.insert(destination, steps.pop(source))
        self.plan = replace(self.plan, steps=tuple(steps))
        self.selected_index = destination
        self._validate()

    def set_action(self, index: int, action: str) -> None:
        if (
            self.busy or not 0 <= index < len(self.steps)
            or action not in ("pick", "reword", "drop", "squash", "fixup")
        ):
            return
        step = self.steps[index]
        if step.action == action:
            return
        message = self._drafts.get(step.sha, step.message) if action == "reword" else ""
        self._update(index, replace(step, action=action, new_message=message))

    def reword(self, index: int, message: str) -> None:
        if self.busy or not 0 <= index < len(self.steps):
            return
        step = self.steps[index]
        if step.action == "reword" and message != step.new_message:
            self._drafts[step.sha] = message
            self._update(index, replace(step, new_message=message))

    def _update(self, index: int, step: RebaseStep) -> None:
        steps = (*self.steps[:index], step, *self.steps[index + 1:])
        self.plan = replace(self.plan, steps=steps)
        self.selected_index = index
        self._validate()

    def reset_plan(self) -> None:
        if self.busy or self._original is None:
            return
        sha = self.selected.sha if self.selected else ""
        self.plan = self._original
        self.selected_index = next((i for i, step in enumerate(self.steps) if step.sha == sha), 0)
        self._drafts.clear()
        self._validate()

    def _validate(self) -> None:
        self.error = self.validation = ""
        try:
            validate_rebase_plan(self.plan)
        except GitError as exc:
            self.validation = str(exc)
        self.state_changed.emit()

    def submit(self, confirmed: RebasePlan) -> None:
        # A modal review may have run a refresh, tab switch or another operation.
        # The command performs the final on-disk verification under its mutation lock.
        if not self._visible or self.busy:
            return
        if confirmed is not self.plan:
            self.error = "The plan changed during confirmation. Review the current plan again."
            self.error_occurred.emit(self.error)
            self.state_changed.emit()
            return
        if not self.can_submit:
            self.state_changed.emit()
            return
        self._submitted = True
        if self._main.start_interactive_rebase(confirmed):
            self.submitted.emit()
        else:
            self._submitted = False
            self.error = "Rebase did not start. Check the repository and refresh the plan."
            self.state_changed.emit()
