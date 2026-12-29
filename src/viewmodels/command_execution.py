"""One mutation per session. Only the GUI accepts a completed command into history."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from src.core.bisect import has_bisect
from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.core.worktree_operations import common_worktree_lock
from src.viewmodels.bisect_commands import BisectCommand
from src.viewmodels.git_command import GitCommand

if TYPE_CHECKING:
    from src.viewmodels.commands import CommandProcessor

Action = Literal["execute", "undo", "redo"]


@dataclass(frozen=True)
class CommandRequest:
    """The queue owns the command's operation-specific result until delivery."""

    command: GitCommand
    action: Action
    generation: int
    path: str | None

    def invoke(self) -> None:
        if self.action == "undo":
            self.command.undo()
        else:
            self.command.execute()

    def run_local(self) -> CommandResult:
        try:
            if self.path is None:  # an independent clone
                self.invoke()
            else:
                manager = RepositoryManager(self.path)
                try:
                    with common_worktree_lock(manager), self.command.using_repository(manager):
                        if not isinstance(self.command, BisectCommand) and has_bisect(manager):
                            raise GitError("Finish or reset the active bisect first.")
                        self.invoke()
                finally:
                    manager.close()
        except Exception as exc:
            return CommandResult(self, exc.with_traceback(None))
        return CommandResult(self)


@dataclass(frozen=True)
class CommandResult:
    request: CommandRequest
    error: Exception | None = None
    record: bool = True


class SessionExecutor:
    """Dispatch on the owner thread. The queue runs only the frozen request."""

    def __init__(self, processor: CommandProcessor):
        self._processor = processor
        self._pending: CommandRequest | None = None

    def start(self, command: GitCommand, action: Action, generation: int) -> CommandRequest:
        if self._pending is not None:
            raise GitError("Another operation is in progress.")
        self._processor.check_allowed(command)
        self._processor.check_history_tip(command, action)
        manager = getattr(command, "_repo", None)
        path = manager.path if manager is not None and not command.is_remote else None
        self._pending = CommandRequest(command, action, generation, path)
        return self._pending

    def finish(self, result: CommandResult, generation: int) -> bool:
        """Consume exactly one response. Stale/duplicate responses have no side effects."""
        request = result.request
        if request is not self._pending:
            return False
        self._pending = None
        if request.generation != generation:
            return False
        if result.record:
            if result.error is None:
                self._processor.record_success(request.command, request.action)
            elif request.action == "execute":
                self._processor.record_failure(request.command, result.error)
        return True
