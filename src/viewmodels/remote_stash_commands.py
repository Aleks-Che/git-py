"""Commands for undoable stash changes on a worker-owned SSH checkout."""
from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from src.core.remote.repository import RemoteRepositoryManager
from src.viewmodels.git_command import GitCommand

if TYPE_CHECKING:
    from src.core.remote.stash_history import StashChange


class StashCommand(GitCommand):
    """The same immutable change is used across SSH connections and worker copies."""

    _remote_change: StashChange | None = None

    def _execute_remote_stash(self, action: str, **kwargs) -> None:
        from src.core.remote.stash_history import change_stash

        if self._remote_change:
            self._remote_change.replay(self._repo, undo=False)
            return
        self._remote_change = change_stash(self._repo, action, **kwargs)
        self.is_noop = self._remote_change is None

    def _undo_remote_stash(self) -> None:
        if self._remote_change:
            self._remote_change.replay(self._repo, undo=True)


class RemoteStashCommand(StashCommand):
    """Pin the selected stash when building a request, before dispatch to a worker."""

    def __init__(
        self, repo: RemoteRepositoryManager, action: str, *, index: int = 0,
        expected_oid: str | None = None, message: str = "WIP", paths: Sequence[str] = (),
        max_backup_bytes: int = 1024 * 1024, include_untracked: bool = True,
    ) -> None:
        self._repo = repo
        self._action = action
        self._index = index
        if expected_oid is None and action in ("apply", "pop", "drop", "files"):
            expected_oid = next((s.sha for s in repo.stash_list if s.index == index), "")
        self._expected_oid = expected_oid
        self._message = message
        self._paths = (paths,) if isinstance(paths, str) else tuple(paths)
        self._max_backup_bytes = max_backup_bytes
        self._include_untracked = include_untracked

    @property
    def name(self) -> str:
        if self._action in ("apply", "pop", "drop"):
            return f"stash {self._action} @{{{self._index}}}"
        if self._action == "files":
            return f"apply {len(self._paths)} file(s) from stash"
        if self._action == "staged":
            return "stash staged changes"
        if self._action == "single" and self._paths:
            return f"stash {self._paths[0]}"
        return "stash push"

    def execute(self) -> None:
        self._execute_remote_stash(
            self._action, index=self._index, expected_oid=self._expected_oid,
            message=self._message, paths=self._paths, max_backup_bytes=self._max_backup_bytes,
            include_untracked=self._include_untracked,
        )

    def undo(self) -> None:
        self._undo_remote_stash()
