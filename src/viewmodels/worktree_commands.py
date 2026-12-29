"""Reversible worktree actions. Only immutable snapshots cross repository handles."""
from __future__ import annotations

import weakref
from dataclasses import dataclass, replace

from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.core.worktree_inventory import WorktreeInfo, common_git_dir
from src.core.worktree_operations import (
    add_worktree,
    common_worktree_lock,
    lock_worktree,
    remove_worktree,
    unlock_worktree,
)
from src.viewmodels.git_command import GitCommand


@dataclass
class _Checkout:
    """Track only recreations *we* performed when undoing a later Remove.

    Add → Lock → Unlock → Remove must undo in reverse order. A successful
    internal re-creation changes both directory IDs. An external replacement
    never goes through _remember and therefore still fails the identity check.
    """

    entry: WorktreeInfo

    @property
    def key(self):
        return self.entry.common_dir, self.entry.path, self.entry.root_id, self.entry.git_dir_id


_CHECKOUTS = weakref.WeakValueDictionary()


class WorktreeCommand(GitCommand):
    background = True

    _action: str

    def __init__(self, repo: RepositoryManager, path: str) -> None:
        self._repo = repo
        self.path = path
        self.result: WorktreeInfo | None = None
        self._checkout: _Checkout | None = None

    @property
    def name(self) -> str:
        return f"{self._action} worktree {self.path}"

    def removes_path(self, action: str = "execute") -> bool:
        return self._action == ("Add" if action == "undo" else "Remove")

    def _remember(self, entry: WorktreeInfo) -> None:
        if self._checkout is None:
            checkout = _Checkout(entry)
            self._checkout = _CHECKOUTS.setdefault(checkout.key, checkout)
        else:
            _CHECKOUTS.pop(self._checkout.key, None)
            self._checkout.entry = entry
            _CHECKOUTS[self._checkout.key] = self._checkout
        self.result = entry

    def _expected(self, entry: WorktreeInfo) -> WorktreeInfo:
        if self._checkout is None:
            return entry
        current = self._checkout.entry
        return replace(entry, root_id=current.root_id, git_dir_id=current.git_dir_id,
                       git_dir=current.git_dir)

    def _add(self, branch: str | None, sha: str) -> None:
        with common_worktree_lock(self._repo):
            if self.result and common_git_dir(self._repo) != self.result.common_dir:
                raise GitError("Cannot restore this worktree in another repository.")
            self._remember(add_worktree(self._repo, self.path, branch, sha))

    def _remove(self, entry: WorktreeInfo) -> None:
        with common_worktree_lock(self._repo):
            expected = self._expected(entry)
            remove_worktree(self._repo, expected)
            self._remember(expected)


class AddWorktreeCommand(WorktreeCommand):
    _action = "Add"

    def __init__(self, repo: RepositoryManager, path: str, branch: str | None, sha: str) -> None:
        super().__init__(repo, path)
        self._branch = branch
        self._sha = sha

    def execute(self) -> None:
        self._add(self._branch, self._sha)

    def undo(self) -> None:
        if self.result is None:
            raise GitError("No worktree has been created.")
        self._remove(self.result)


class RemoveWorktreeCommand(WorktreeCommand):
    _action = "Remove"

    def __init__(self, repo: RepositoryManager, entry: WorktreeInfo) -> None:
        super().__init__(repo, entry.path)
        self._entry = entry

    def execute(self) -> None:
        self._remove(self._entry)

    def undo(self) -> None:
        self._add(self._entry.branch, self._entry.sha)


class _ChangeLockCommand(WorktreeCommand):
    def __init__(self, repo: RepositoryManager, entry: WorktreeInfo, reason: str = "") -> None:
        super().__init__(repo, entry.path)
        self._entry = entry
        self._reason = reason

    def _set_lock(self, entry: WorktreeInfo, lock: bool, reason: str) -> None:
        with common_worktree_lock(self._repo):
            expected = self._expected(entry)
            if lock:
                self._remember(lock_worktree(self._repo, expected, reason))
            else:
                self._remember(unlock_worktree(self._repo, expected))

    def execute(self) -> None:
        self._set_lock(self._entry, self._action == "Lock", self._reason)

    def undo(self) -> None:
        if self.result is None:
            raise GitError("No worktree lock has been changed.")
        self._set_lock(self.result, self._entry.locked, self._entry.lock_reason)


class LockWorktreeCommand(_ChangeLockCommand):
    _action = "Lock"


class UnlockWorktreeCommand(_ChangeLockCommand):
    _action = "Unlock"
