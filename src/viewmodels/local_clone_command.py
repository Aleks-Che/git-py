"""Local clone creates an independent checkout and never owns its lifetime."""
from __future__ import annotations

from dataclasses import dataclass, field

from src.core.repository import RepositoryManager
from src.viewmodels.git_command import GitCommand


@dataclass
class LocalCloneCommand(GitCommand):
    url: str = field(repr=False)
    path: str
    ssh_key: str | None = field(repr=False)
    is_noop = True
    preserve_redo = True
    background = True

    @property
    def name(self) -> str:
        return f"Clone into {self.path}"

    def execute(self) -> None:
        manager = RepositoryManager()
        try:
            manager.clone(self.url, self.path, ssh_key_path=self.ssh_key)
        finally:
            manager.close()

    def undo(self) -> None:
        """Never remove the destination from the source session."""
