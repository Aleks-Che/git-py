"""Guarded ref/index/worktree resets on a server checkout."""
from __future__ import annotations

from src.core.exceptions import GitError
from src.core.remote.repository import RemoteRepositoryManager
from src.viewmodels.git_command import GitCommand


class ResetCommand(GitCommand):
    """Pin both tips. Undo and Redo must never follow a moving ref."""

    def __init__(
        self, repo: RemoteRepositoryManager, target: str, mode: str = "mixed",
    ) -> None:
        self._repo = repo
        self._target = target
        self._mode = mode
        self._before: str | None = None
        self._after: str | None = None
        self._branch: str | None = None

    @property
    def name(self) -> str:
        return f"reset ({self._mode}) to {self._target[:12]}"

    def execute(self) -> None:
        previous, branch = self._repo.head_info()
        if not previous:
            raise GitError("Cannot reset an unborn HEAD.")
        if self._after and (previous, branch) != (self._before, self._branch):
            raise GitError("HEAD changed since Undo. Refusing to redo the reset.")
        target = self._after or self._repo.get_commit(self._target).sha
        self.operations.reset(self._repo, target, self._mode)
        self._before, self._branch = previous, branch
        self._after = target
        self.is_noop = self._after == self._before

    def undo(self) -> None:
        if not self._before:
            return
        if self._repo.head_info() != (self._after, self._branch):
            raise GitError("HEAD changed since the reset. Refusing to undo it.")
        self.operations.reset(self._repo, self._before, self._mode)
