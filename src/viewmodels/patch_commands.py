"""A reversible patch, or one history entry for an entire mailbox import."""
from __future__ import annotations

from typing import TYPE_CHECKING

from src.core.exceptions import GitError
from src.core.rebase_plan import restore_rebase_snapshot
from src.core.repository import RepositoryManager
from src.viewmodels.git_command import GitCommand

if TYPE_CHECKING:
    from src.core.patch_apply import PatchCheck, PatchSnapshot
    from src.core.patch_series import PatchSeriesState, SeriesPlan


class _PatchCommand(GitCommand):
    background = True

    def __init__(self, repo: RepositoryManager, data: bytes):
        self._repo = repo
        self._path = repo.path
        self._data = data

    def _check_repository(self) -> None:
        if not self._repo.is_open or self._repo.path != self._path:
            raise GitError("The repository changed since the patch was opened.")


class ApplyPatchCommand(_PatchCommand):
    """Apply the exact reviewed bytes. History restores only the approved paths."""

    def __init__(self, repo: RepositoryManager, data: bytes, check: PatchCheck):
        super().__init__(repo, data)
        self.check = check
        self.snapshot: PatchSnapshot | None = None

    @property
    def name(self) -> str:
        return f"Apply patch · {self.check.target} ({len(self.check.paths)} paths)"

    def execute(self) -> None:
        from src.core.patch_apply import apply_patch, restore_patch

        self._check_repository()
        if self.snapshot is None:
            self.snapshot = apply_patch(self._repo, self._data, self.check)
            self._data = b""
        else:
            restore_patch(self._repo, self.snapshot, undo=False)

    def undo(self) -> None:
        from src.core.patch_apply import restore_patch

        self._check_repository()
        if self.snapshot is None:
            raise GitError("The patch has not been applied.")
        restore_patch(self._repo, self.snapshot, undo=True)


class PatchSeriesCommand(_PatchCommand):
    """Run one git am step. Only a successfully finished series enters history."""

    def __init__(
        self, repo: RepositoryManager, data: bytes, plan: SeriesPlan, *,
        state: PatchSeriesState | None = None, abort: bool = False,
    ):
        super().__init__(repo, data)
        self.plan = plan
        self.state = state
        self.abort = abort
        self.is_noop = True

    @property
    def name(self) -> str:
        return f"Import series · {self.plan.branch} ({len(self.plan.subjects)} patches)"

    @property
    def result_sha(self) -> str:
        return self.state.result_sha if self.state else ""

    @property
    def resuming(self) -> bool:
        return self.state is not None and not self.result_sha

    def execute(self) -> None:
        from src.core.patch_series import (
            abort_patch_series,
            continue_patch_series,
            start_patch_series,
        )

        self._check_repository()
        if self.state is not None and self.state.plan != self.plan:
            raise GitError("The patch series changed. Refresh the repository.")
        if self.abort:
            if not self.resuming:
                raise GitError("There is no patch series to abort.")
            abort_patch_series(self._repo, self.state)
            return
        if self.result_sha:
            restore_rebase_snapshot(
                self._repo, self.plan.branch, self.plan.original_sha, self.result_sha,
            )
            return
        if self.state is None:
            self.state = start_patch_series(self._repo, self._data, self.plan)
            self._data = b""
        else:
            self.state = continue_patch_series(self._repo, self.state)
        self.is_noop = not self.result_sha or self.result_sha == self.plan.original_sha

    def undo(self) -> None:
        self._check_repository()
        if not self.result_sha:
            raise GitError("Finish or abort the patch series first.")
        restore_rebase_snapshot(
            self._repo, self.plan.branch, self.result_sha, self.plan.original_sha,
        )
