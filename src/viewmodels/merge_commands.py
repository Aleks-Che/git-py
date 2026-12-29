"""Resume or abort the particular local merge displayed in the conflict panel."""
from __future__ import annotations

from src.core import operations
from src.core.exceptions import GitError
from src.core.merge_context import MergeContext
from src.core.repository import RepositoryManager
from src.viewmodels.git_command import GitCommand


class AbortMergeCommand(GitCommand):
    undoable = False
    preserve_redo = True
    background = True
    name = "AbortMerge"

    def __init__(self, repo: RepositoryManager, context: MergeContext) -> None:
        self._repo = repo
        self.merge_context = context

    def execute(self) -> None:
        operations.abort_merge(self._repo, expected=self.merge_context)

    def undo(self) -> None:
        pass  # Abort cancels the paused command and creates no separate undo step.


class CompleteMergeCommand(GitCommand):
    """Replace the paused merge in history with its resolved two-parent commit."""

    background = True
    name = "CompleteMerge"

    def __init__(
        self, repo_manager: RepositoryManager, source: str, parent_oid: str,
        target: str | None = None, message: str | None = None,
        *, expected: MergeContext | None = None,
    ) -> None:
        self._repo = repo_manager
        self._source = source
        self._target = target
        self._message = message
        self._merge_oid: str | None = None
        self._parent_oid = parent_oid
        if expected is None:
            branch = target or repo_manager.head_info()[1]
            expected = MergeContext(
                repo_manager.storage.path, repo_manager.storage.workdir,
                None if branch == "HEAD" else branch,
                parent_oid, operations.merge_head_oid(repo_manager),
            )
        self.merge_context = expected

    def execute(self) -> None:
        if self._merge_oid is not None:
            self._restore(self._parent_oid, self._merge_oid, "redo")
            return
        if self._parent_oid != self.merge_context.head:
            raise GitError("The merge parent changed. Review the current operation.")
        self._merge_oid = operations.complete_merge(
            self._repo, self._source, target=self._target, message=self._message,
            expected=self.merge_context,
        )

    def undo(self) -> None:
        self._restore(self._merge_oid, self._parent_oid, "undo")

    def _restore(self, expected: str | None, target: str, action: str) -> None:
        context = self.merge_context
        head, branch = self._repo.head_info()
        if (
            self._repo.storage.path != context.git_dir
            or self._repo.storage.workdir != context.workdir
            or branch != (context.branch or "HEAD")
            or (expected is not None and head != expected)
            or operations.is_merge_in_progress(self._repo)
        ):
            raise GitError(f"Cannot {action} the merge completion. HEAD or operation changed.")
        operations.ensure_safe_tree_update(self._repo, target, f"{action} the merge completion")
        operations.reset(self._repo, target=target, mode="hard")
