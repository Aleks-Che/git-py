"""Whole-file staging and exact index history for a remote session."""
from __future__ import annotations

from src.core.remote.index_operations import IndexChange
from src.core.remote.repository import RemoteRepositoryManager
from src.viewmodels.git_command import GitCommand


class StageFilesCommand(GitCommand):
    """Update a selection together. Undo and redo only touch the selected paths."""

    def __init__(
        self, repo: RemoteRepositoryManager, paths: list[str], *, staged: bool,
    ) -> None:
        self._repo = repo
        self._paths = list(dict.fromkeys(paths))
        self._staged = staged
        self._change: IndexChange | None = None

    @property
    def name(self) -> str:
        verb = "stage" if self._staged else "unstage"
        target = self._paths[0] if len(self._paths) == 1 else f"{len(self._paths)} files"
        return f"{verb} {target}"

    def execute(self) -> None:
        if self._change:
            self._change.restore(self._repo, undo=False)
            return
        operation = self.operations.stage_files if self._staged else self.operations.unstage_files
        self._change = operation(self._repo, self._paths)
        self.is_noop = self._change.before == self._change.after

    def undo(self) -> None:
        if self._change:
            self._change.restore(self._repo, undo=True)
