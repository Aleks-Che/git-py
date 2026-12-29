"""One completed interactive rebase owns exactly one reversible history entry."""
from __future__ import annotations

from src.core.exceptions import GitError
from src.core.interactive_rebase import (
    InteractiveRebaseState,
    abort_interactive_rebase,
    continue_interactive_rebase,
    start_interactive_rebase,
)
from src.core.rebase_plan import RebasePlan, restore_rebase_snapshot
from src.core.repository import RepositoryManager
from src.viewmodels.git_command import GitCommand


class InteractiveRebaseCommand(GitCommand):
    """Run one sequencer invocation, or restore pinned tips on Undo/Redo.

    A paused invocation doesn't enter history. A later Continue, even in a
    fresh application session, has the original plan and the final commit
    including any manual resolutions. Redo never replays the sequencer.
    """
    background = True


    def __init__(
        self, repo: RepositoryManager, plan: RebasePlan, *,
        state: InteractiveRebaseState | None = None, abort: bool = False,
    ):
        self._repo = repo
        self._path = repo.path
        self.plan = plan
        self.state = state
        self.abort = abort
        self.is_noop = True

    @property
    def name(self) -> str:
        return f"Interactive rebase · {self.plan.branch} ({len(self.plan.steps)} commits)"

    @property
    def result_sha(self) -> str:
        return self.state.result_sha if self.state else ""

    @property
    def resuming(self) -> bool:
        return self.state is not None and not self.result_sha

    def _check_repository(self) -> None:
        if not self._repo.is_open or self._repo.path != self._path:
            raise GitError("The repository changed since the interactive rebase was opened.")

    def execute(self) -> None:
        self._check_repository()
        if self.state is not None and self.state.plan != self.plan:
            raise GitError("The active rebase plan changed. Refresh the repository.")
        if self.abort:
            if not self.resuming:
                raise GitError("There is no interactive rebase to abort.")
            abort_interactive_rebase(self._repo, self.state)
            return
        if self.result_sha:
            restore_rebase_snapshot(
                self._repo, self.plan.branch, self.plan.original_sha, self.result_sha,
            )
            return
        if self.state is None:
            self.state = start_interactive_rebase(self._repo, self.plan)
        else:
            self.state = continue_interactive_rebase(self._repo, self.state)
        self.is_noop = not self.result_sha or self.result_sha == self.plan.original_sha

    def undo(self) -> None:
        self._check_repository()
        if not self.result_sha:
            raise GitError("Finish or abort the interactive rebase first.")
        restore_rebase_snapshot(
            self._repo, self.plan.branch, self.result_sha, self.plan.original_sha,
        )
