"""Checked local branch and worktree transitions shared by Fetch and Merge."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import pygit2

from src.core.amend import _run
from src.core.checkout import CheckoutChange, _destination, _rollback, checkout
from src.core.exceptions import GitError
from src.core.head_state import HeadState, read_head, require_idle
from src.core.repository import RepositoryManager

_ERRORS = (KeyError, ValueError, OSError, TypeError, pygit2.GitError)
_CHANGED = "The branch, index or working files changed. Review the checkout again."
Upstream = tuple[str | None, str | None]


def upstream(repo: pygit2.Repository, branch: str) -> Upstream:
    def single(key: str) -> str | None:
        values = list(repo.config.get_multivar(f"branch.{branch}.{key}"))
        if len(values) > 1:
            raise GitError(f"Ambiguous upstream for {branch!r}. Check branch configuration.")
        return values[0] if values else None

    return single("remote"), single("merge")


def local_tip(repo: pygit2.Repository, branch: str) -> str | None:
    if repo.lookup_branch(branch) is None:
        return None
    # This also rejects a branch already checked out in a sibling worktree.
    return _destination(repo, branch, False).oid


def _change_ref(repo: pygit2.Repository, branch: str, old: str | None, new: str | None) -> None:
    if local_tip(repo, branch) != old:
        raise GitError(_CHANGED)
    if new == old:
        return
    ref = f"refs/heads/{branch}"
    if new:
        args = [ref, new, old or "0" * len(new)]
    else:
        args = ["-d", ref, old]
    with TemporaryDirectory(dir=repo.path) as hooks:
        _run(repo, "-c", f"core.hooksPath={hooks}", "update-ref", "--no-deref", *args)


def _set_upstream(
    repo: pygit2.Repository, key: str, expected: str | None, value: str | None,
) -> None:
    config = repo.config
    if (config[key] if key in config else None) != expected:
        raise GitError("The branch settings changed during checkout.")
    if value is None:
        del config[key]
    else:
        config[key] = value


def switch_branch(
    manager: RepositoryManager, change: CheckoutChange, name: str,
    old_tip: str | None, new_tip: str | None,
    *, tracking: tuple[Upstream, Upstream] | None = None,
) -> None:
    """Restore our own writes on failure, checking expected values in both directions."""
    repo = manager.repo
    before, after = change.before, change.after
    switched = None
    moved = False
    written = []
    try:
        if read_head(repo) != before or local_tip(repo, name) != old_tip:
            raise GitError(_CHANGED)
        if after.branch and after.branch != name:
            if _destination(repo, after.branch, False) != after:
                raise GitError(_CHANGED)
        # Keep HEAD detached until the ref and any requested upstream are ready.
        transition = CheckoutChange(change.workdir, before, HeadState(after.oid, "HEAD"))
        switched = checkout(manager, after.oid, detached=True, change=transition)
        if tracking and upstream(repo, name) != tracking[0]:
            raise GitError(_CHANGED)
        _change_ref(repo, name, old_tip, new_tip)
        moved = old_tip != new_tip
        if tracking:
            for field, old, new in zip(("remote", "merge"), *tracking, strict=True):
                if old != new:
                    key = f"branch.{name}.{field}"
                    _set_upstream(repo, key, old, new)
                    written.append((key, old, new))
        if read_head(repo) != switched.after or (
            tracking and upstream(repo, name) != tracking[1]
        ):
            raise GitError(_CHANGED)
        if after.branch:
            if _destination(repo, after.branch, False) != after:
                raise GitError(_CHANGED)
            repo.set_head(after.ref)
    except (GitError, *_ERRORS) as exc:
        try:
            for key, old, new in reversed(written):
                _set_upstream(repo, key, new, old)
            if moved:
                _change_ref(repo, name, new_tip, old_tip)
            if switched:
                _rollback(repo, switched.before, switched.after)
        except (GitError, *_ERRORS) as error:
            raise GitError(f"{exc} Cannot safely restore the checkout: {error}") from exc
        if isinstance(exc, GitError):
            raise
        raise GitError(f"Cannot update branch {name!r}: {exc}") from exc


@dataclass(frozen=True)
class MergeOrigin:
    workdir: Path
    head: HeadState
    target: HeadState

    @classmethod
    def capture(cls, manager: RepositoryManager, target: str | None) -> MergeOrigin:
        repo = manager.repo
        require_idle(repo)
        head = read_head(repo)
        branch = target or head.branch
        if not branch or not repo.workdir:
            raise GitError("A local merge requires a target branch and a working directory.")
        return cls(Path(repo.workdir).resolve(), head, _destination(repo, branch, False))

    def verify_return(self, manager: RepositoryManager) -> None:
        if self.head.ref != self.target.ref and self.head.branch:
            if _destination(manager.repo, self.head.branch, False) != self.head:
                raise GitError("Cannot undo the merge: the original branch has moved.")

    def restore(self, manager: RepositoryManager, result: HeadState) -> None:
        if read_head(manager.repo) != result or result.ref != self.target.ref:
            raise GitError("Cannot undo the merge: HEAD or the target branch has moved.")
        self.verify_return(manager)
        transition = CheckoutChange(self.workdir, result, self.head)
        if result.oid == self.target.oid:
            if result != self.head:
                checkout(manager, self.head.branch, detached=False, change=transition)
            return
        switch_branch(manager, transition, self.target.branch, result.oid, self.target.oid)
