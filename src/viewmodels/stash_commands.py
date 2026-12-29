"""Apply, pop and drop commands for existing stash entries."""
from __future__ import annotations

from src.core.discard import DiscardSnapshot
from src.core.repository import RepositoryManager
from src.core.stash_changes import (
    StashEntry,
    apply_stash,
    apply_stash_files,
    change_stash_entry,
    restore_stash_apply_state,
)
from src.viewmodels.git_command import GitCommand
from src.viewmodels.remote_stash_commands import StashCommand


class SelectedStashCommand(StashCommand):
    background = True
    action: str

    def __init__(self, repo, index: int = 0) -> None:
        self._repo = repo
        self._index = index
        self._entry: StashEntry | None = None
        self._snapshot: DiscardSnapshot | None = None
        if self.is_remote:
            self._expected_oid = next((s.sha for s in repo.stash_list if s.index == index), "")

    @property
    def name(self) -> str:
        return f"stash {self.action} @{{{self._index}}}"

    def pin_local_entry(self) -> None:
        """Resolve the selection before handing the command to a worker."""
        if self._entry is None:
            self._entry = StashEntry.select(self._repo, self._index, self.action)

    def execute(self) -> None:
        if self.is_remote:
            self._execute_remote_stash(
                self.action, index=self._index, expected_oid=self._expected_oid,
            )
            return
        self.pin_local_entry()
        if self.action == "drop":
            change_stash_entry(self._repo, self._entry, undo=False)
        else:
            self._snapshot = apply_stash(
                self._repo, self._entry, pop=self.action == "pop", previous=self._snapshot,
            )

    def undo(self) -> None:
        if self.is_remote:
            self._undo_remote_stash()
        elif self.action == "drop":
            change_stash_entry(self._repo, self._entry, undo=True)
        else:
            restore_stash_apply_state(
                self._repo, self._entry, self._snapshot, pop=self.action == "pop",
            )


class StashApplyCommand(SelectedStashCommand):
    action = "apply"


class StashPopCommand(SelectedStashCommand):
    action = "pop"


class StashDropCommand(SelectedStashCommand):
    action = "drop"


class ApplyStashFilesCommand(GitCommand):
    background = True
    preserve_redo = True

    def __init__(self, repo: RepositoryManager, oid: str, paths: list[str]) -> None:
        self._repo = repo
        self._oid = oid
        self._paths = tuple(dict.fromkeys(paths))
        self._snapshot: DiscardSnapshot | None = None

    @property
    def name(self) -> str:
        return f"Apply {len(self._paths)} file(s) from stash {self._oid[:8]}"

    def execute(self) -> None:
        self._snapshot = apply_stash_files(
            self._repo, self._oid, self._paths, previous=self._snapshot,
        )
        self.is_noop = not self._snapshot.changed

    def undo(self) -> None:
        apply_stash_files(self._repo, self._oid, self._paths, previous=self._snapshot, undo=True)
