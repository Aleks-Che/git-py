"""Shared command contract for Git operations and the undo history."""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.core.remote.repository import RemoteRepositoryManager
    from src.core.repository import RepositoryManager


# A command may be on the history stack while its undo runs. Its GUI binding
# must never point to a worker's libgit2 handle, even temporarily.
_binding: ContextVar[
    tuple[GitCommand, RepositoryManager | RemoteRepositoryManager] | None
] = ContextVar("git_binding", default=None)


class GitCommand(ABC):
    """Base class for all mutating Git operations.

    Subclasses must capture every input they need for ``execute()`` and
    ``undo()`` in ``__init__``; the processor owns no Git state.

    Attributes
    ----------
    _timestamp : float | None
        Set by :class:`CommandProcessor` on successful ``execute()``.
        Used by the action-history panel for display ordering.
    """

    _timestamp: float | None = None
    # A known no-op (e.g. an identical ignore rule) is an execution result.
    # A successful write can independently have no supported inverse.
    is_noop = False
    undoable = True
    # Applies only when the operation does not create an Undo entry.
    preserve_redo = False
    background = False

    @property
    def _repo(self) -> RepositoryManager | RemoteRepositoryManager:
        binding = _binding.get()
        if binding is not None and binding[0] is self:
            return binding[1]
        return self._bound_repo

    @_repo.setter
    def _repo(self, repo: RepositoryManager | RemoteRepositoryManager) -> None:
        self._bound_repo = repo

    @contextmanager
    def using_repository(self, repo: RepositoryManager | RemoteRepositoryManager) -> Iterator[None]:
        token = _binding.set((self, repo))
        try:
            yield
        finally:
            _binding.reset(token)

    @property
    def is_remote(self) -> bool:
        """Only server checkouts use the SSH operation backend."""
        from src.core.remote.repository import RemoteRepositoryManager

        return isinstance(getattr(self, "_repo", None), RemoteRepositoryManager)

    @property
    def operations(self):
        if self.is_remote:
            from src.core.remote import operations
        else:
            from src.core import operations
        return operations

    @abstractmethod
    def execute(self) -> None:
        """Apply the command to the repository."""

    @abstractmethod
    def undo(self) -> None:
        """Reverse the command's effect on the repository."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Human-readable name used in the undo history UI."""

    @property
    def timestamp(self) -> float | None:
        """Wall-clock time when :class:`CommandProcessor` executed this command, or ``None``."""
        return self._timestamp
