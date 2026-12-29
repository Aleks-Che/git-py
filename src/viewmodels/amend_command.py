"""Undoable replacement of the confirmed HEAD commit."""
from __future__ import annotations

import pygit2

from src.core.amend import AmendPreview, amend_commit, restore_amend
from src.core.commit_execution import CommitResult, HookRun
from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.viewmodels.git_command import GitCommand


class AmendCommitCommand(GitCommand):
    """Create the replacement once, then only move the reviewed ref on Undo/Redo."""
    background = True


    def __init__(
        self, repo: RepositoryManager, message: str, preview: AmendPreview,
        *, committer: pygit2.Signature | None = None, hooks: HookRun | None = None,
    ) -> None:
        self._repo = repo
        self._message = message
        self._preview = preview
        self._committer = committer
        self.new_sha: str | None = None
        self.hooks = hooks
        self.hook_result: CommitResult | None = None

    @property
    def old_sha(self) -> str:
        return self._preview.sha

    @property
    def name(self) -> str:
        subject = self._message.splitlines()[0] if self._message else ""
        if self.hook_result:
            subject = self.hook_result.subject
        return f"Amend {self.old_sha[:10]} · {subject[:60]}"

    def execute(self) -> None:
        if self.new_sha is None:
            if self.hooks:
                self.hook_result = self.hooks.run(
                    self._repo, self._message, preview=self._preview, committer=self._committer,
                )
                self.new_sha = self.hook_result.sha
            else:
                self.new_sha = amend_commit(
                    self._repo, self._message, self._preview, committer=self._committer,
                ).sha
            self.is_noop = self.new_sha == self.old_sha
        else:
            restore_amend(self._repo, self._preview, self.new_sha, undo=False)

    def undo(self) -> None:
        if self.new_sha is None:
            raise GitError("No amended commit to undo.")
        restore_amend(self._repo, self._preview, self.new_sha, undo=True)
