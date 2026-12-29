"""Commands that change selected worktree paths or index entries."""
from __future__ import annotations

from src.core.exceptions import GitError
from src.core.file_deletion import Deletion, delete_files
from src.core.index_batch import change_index
from src.core.repository import RepositoryManager
from src.viewmodels.git_command import GitCommand


class DeleteFilesCommand(GitCommand):
    """Confirmed deletion has no persistent backup or history entry."""

    undoable = False
    background = True

    def __init__(self, repo: RepositoryManager, selection: Deletion):
        self._repo = repo
        self.selection = selection

    @property
    def name(self) -> str:
        return f"Delete {len(self.selection.files)} files from disk"

    def execute(self) -> None:
        delete_files(self._repo, self.selection)

    def undo(self) -> None:
        pass


class ChangeIndexCommand(GitCommand):
    """Stage or reset exactly one selection, then read the updated index once."""

    undoable = False
    preserve_redo = True
    background = True

    def __init__(self, repo: RepositoryManager, paths: list[str], stage: bool):
        self._repo = repo
        self.paths = tuple(dict.fromkeys(paths))
        self.stage = stage
        self.status: dict[str, int] | None = None
        self.refresh_error = ""

    @property
    def name(self) -> str:
        action = "stage" if self.stage else "unstage"
        return f"{action} {len(self.paths)} file(s)"

    def execute(self) -> None:
        try:
            change_index(self._repo, self.paths, stage=self.stage)
        except GitError as exc:
            raise GitError(f"Failed to {self.name}: {exc}") from exc
        try:
            self.status = self._repo.get_raw_status()
        except GitError as exc:
            self.refresh_error = f"Index updated. Cannot read status: {exc}"

    def undo(self) -> None:
        pass
