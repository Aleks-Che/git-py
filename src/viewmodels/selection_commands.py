"""One UI selection maps to one operation and one entry in local history."""
from __future__ import annotations

from collections.abc import Sequence

from src.core import partial_patch
from src.core.diff_parser import ParsedDiffLine
from src.core.repository import RepositoryManager
from src.viewmodels.git_command import GitCommand


class _SelectionCommand(GitCommand):
    background = True

    action: partial_patch.Action

    def __init__(
        self, repo: RepositoryManager, snapshot: partial_patch.SelectionSnapshot,
        lines: Sequence[ParsedDiffLine], *, max_backup_bytes: int | None = None,
    ) -> None:
        self._repo = repo
        self._snapshot = snapshot
        self._lines = tuple(lines)
        if self.action == "discard" and max_backup_bytes is None:
            from src.utils.config import default_config_path, load_config

            max_backup_bytes = load_config(default_config_path())["discard_file_max_backup_bytes"]
        self._limit = max_backup_bytes
        self._edit: partial_patch.SelectionEdit | None = None

    @property
    def name(self) -> str:
        return f"{self.action} selection in {self._snapshot.path}"

    def execute(self) -> None:
        self._edit = partial_patch.apply_selection(
            self._repo, self._snapshot, self._lines, self.action, max_backup_bytes=self._limit,
        )

    def undo(self) -> None:
        if self._edit is not None:
            partial_patch.undo_selection(self._repo, self._edit)


class StageSelectionCommand(_SelectionCommand):
    action = "stage"


class UnstageSelectionCommand(_SelectionCommand):
    action = "unstage"


class DiscardSelectionCommand(_SelectionCommand):
    action = "discard"
