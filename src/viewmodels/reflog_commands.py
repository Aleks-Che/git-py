"""Recover a local reflog commit through the ordinary branch history contract."""
from __future__ import annotations

from src.core.exceptions import GitError
from src.core.reflog_recovery import RecoveryVersion, recover_branch, undo_recovery
from src.core.repository import RepositoryManager
from src.viewmodels.commands import CreateBranchCommand


class RecoverBranchCommand(CreateBranchCommand):
    background = True

    def __init__(self, repo: RepositoryManager, name: str, sha: str) -> None:
        super().__init__(repo, name, sha.lower() if isinstance(sha, str) else sha)
        self._version: RecoveryVersion | None = None
        self._path = repo.path

    @property
    def branch_name(self) -> str:
        return self._name

    @property
    def sha(self) -> str:
        return self._created_sha or self._target_sha

    @property
    def name(self) -> str:
        return f"recover branch {self.branch_name} from reflog"

    def _resolve_target(self) -> str:
        # Never pass a reflog selection through a revision parser. The worker
        # verifies the exact object on each execution, including Redo.
        return self.sha

    def _create_at(self, target: str) -> None:
        if self._repo.path != self._path:
            raise GitError("The selected repository changed before recovery.")
        self._version = recover_branch(self._repo, self.branch_name, target)

    def _delete_at(self, expected_sha: str) -> None:
        if self._version is None or self._repo.path != self._path:
            raise GitError("The recovery repository changed before Undo.")
        undo_recovery(self._repo, self.branch_name, expected_sha, self._version)
