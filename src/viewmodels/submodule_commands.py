"""Reviewed submodule operations. Downloaded objects are never generic history entries."""
from __future__ import annotations

from abc import abstractmethod
from typing import TYPE_CHECKING

from src.core import submodule_operations
from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.viewmodels.git_command import GitCommand

if TYPE_CHECKING:
    from src.core.submodules import SubmoduleInfo


class SubmoduleCommand(GitCommand):
    """The worker rebinds _repo to its own handle and checks the reviewed item again."""

    is_noop = True
    action: str

    def __init__(self, repo: RepositoryManager, item: SubmoduleInfo):
        self._repo = repo
        self._path = repo.path
        self.item = item
        self._completed = False

    @property
    def name(self) -> str:
        return f"{self.action} submodule · {self.item.path}"

    def execute(self) -> None:
        if self._completed or not self._repo.is_open or self._repo.path != self._path:
            raise GitError("Review this submodule again before continuing.")
        self._run()
        self._completed = True

    @abstractmethod
    def _run(self) -> None:
        """Apply the exact reviewed operation on the current handle."""

    def undo(self) -> None:
        # Never remove a checkout or downloaded objects through generic Undo.
        pass


class InitSubmoduleCommand(SubmoduleCommand):
    action = "Init"

    def _run(self) -> None:
        submodule_operations.init_submodule(self._repo, self.item)


class UpdateSubmoduleCommand(SubmoduleCommand):
    action = "Update"

    def _run(self) -> None:
        submodule_operations.update_submodule(self._repo, self.item)
