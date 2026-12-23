"""Bisect steps use the mutation queue and Git's own explicit reset."""
from __future__ import annotations

from abc import abstractmethod
from typing import TYPE_CHECKING

from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.viewmodels.git_command import GitCommand

if TYPE_CHECKING:
    from src.core.bisect import BisectPlan, BisectState


class BisectCommand(GitCommand):
    """A step is never a separate Undo/Redo entry."""

    is_noop = True

    def __init__(self, repo: RepositoryManager, plan: BisectPlan):
        self._repo = repo
        self._path = repo.path
        self.plan = plan
        self.result: BisectState | None = None
        self._completed = False

    def execute(self) -> None:
        if self._completed:
            raise GitError("This bisect step has already run.")
        if not self._repo.is_open or self._repo.path != self._path:
            raise GitError("The repository changed. Review the current bisect step.")
        self.result = self._run()
        self._completed = True

    @abstractmethod
    def _run(self) -> BisectState | None:
        """Perform this step after rebinding to the worker's own repository."""

    def undo(self) -> None:
        # Reset requires the current session, not a snapshot of a previous step.
        pass


class StartBisectCommand(BisectCommand):
    @property
    def name(self) -> str:
        return "Start bisect"

    def _run(self) -> BisectState:
        from src.core.bisect import start_bisect

        return start_bisect(self._repo, self.plan)


class MarkBisectCommand(BisectCommand):
    def __init__(self, repo: RepositoryManager, state: BisectState, verdict: str):
        super().__init__(repo, state.plan)
        self.state = state
        self.verdict = verdict

    @property
    def name(self) -> str:
        return f"Bisect {self.verdict} · {self.state.current_sha[:10]}"

    def _run(self) -> BisectState:
        from src.core.bisect import mark_bisect

        return mark_bisect(self._repo, self.state, self.verdict)


class ResetBisectCommand(BisectCommand):
    def __init__(self, repo: RepositoryManager, state: BisectState):
        super().__init__(repo, state.plan)
        self.state = state

    @property
    def name(self) -> str:
        return "Reset bisect"

    def _run(self) -> None:
        from src.core.bisect import reset_bisect

        reset_bisect(self._repo, self.state)
