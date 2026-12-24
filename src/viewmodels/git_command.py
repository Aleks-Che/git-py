"""Shared command contract for Git operations and the undo history."""
from __future__ import annotations

from abc import ABC, abstractmethod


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
    # Commands that have no effect (or whose undo has no effect) are not
    # entered into the undo/redo history. Subclasses may set this during
    # ``execute`` when the outcome is known (for example, an up-to-date
    # merge).
    is_noop = False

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
