"""One local or SSH history step per completed cherry-pick or staging-only revert."""
from __future__ import annotations

from src.core.exceptions import GitError
from src.core.pick import (
    PendingPick,
    PickSnapshot,
    apply_pick,
    finish_pick,
    restore_pick,
)
from src.core.remote.repository import RemoteRepositoryManager
from src.core.repository import RepositoryManager
from src.viewmodels.remote_history_commands import HistoryCommand

_Repository = RepositoryManager | RemoteRepositoryManager


class _PickCommand(HistoryCommand):
    background = True
    inverse = False
    _auto_commit = False

    def __init__(self, repo: _Repository, sha: str, *, pending: PendingPick | None = None):
        self._repo = repo
        self._sha = sha
        self.pending = pending
        self._snapshot: PickSnapshot | None = None

    @property
    def name(self) -> str:
        action = "revert" if self.inverse else "cherry-pick"
        return f"{action} {self._sha[:7]}"

    def execute(self) -> None:
        if self.is_remote:
            if self.inverse:
                self._execute_remote("revert", self._sha)
            else:
                self._execute_remote("cherry_pick", self._sha, create_commit=self._auto_commit)
            return
        if self._snapshot is not None:
            restore_pick(self._repo, self._snapshot, undo=False)
            return
        if self.pending is not None:
            # Conflict resolution always leaves the reviewed changes staged.
            _, self._snapshot = finish_pick(self._repo, self.pending)
            self.pending = None
        else:
            _, self._snapshot = apply_pick(
                self._repo, self._sha, inverse=self.inverse, create_commit=self._auto_commit,
            )
        self.is_noop = not self._snapshot.changed

    def undo(self) -> None:
        if self.is_remote:
            self._undo_remote()
        elif self._snapshot is not None:
            restore_pick(self._repo, self._snapshot, undo=True)
        else:
            raise GitError("No completed operation to undo.")


class CherryPickCommand(_PickCommand):
    """Stage a pick, optionally recording its exact commit for Undo and Redo."""

    def __init__(
        self, repo: _Repository, sha: str, *, auto_commit: bool = False,
        pending: PendingPick | None = None,
    ):
        super().__init__(repo, sha, pending=pending)
        self._auto_commit = auto_commit


class RevertCommand(_PickCommand):
    """Stage an inverse patch without creating a commit."""

    inverse = True
