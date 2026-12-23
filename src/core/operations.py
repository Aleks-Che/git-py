"""High-level Git operation wrappers.

Each function takes either a :class:`RepositoryManager` or a raw
``pygit2.Repository`` (see :func:`src.core.repository.unwrap`) and
returns either the resulting object (e.g. an OID, a Commit) or a
serialisable dataclass. Every operation translates ``pygit2.GitError``
into the appropriate domain exception from :mod:`src.core.exceptions`.

Per ``docs/DEVELOPMENT_RULES.md`` (section 2), every mutating operation
will eventually be wrapped in a ``GitCommand`` subclass by the ViewModel
layer and routed through ``CommandProcessor`` so the toolbar Undo/Redo
buttons keep working. The functions here are the *implementation*
behind those commands — they know nothing about the undo machinery.

Note on rebase: pygit2 1.x does not expose a high-level ``rebase()``
method. ``rebase_branch`` therefore shells out to the ``git`` CLI
(``git rebase <upstream>``); it raises
:class:`src.core.exceptions.GitNotInstalledError` if ``git`` is not
in ``PATH``.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import subprocess
import time
from collections import Counter
from enum import Enum
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

import pygit2

from src.core.diff_parser import (
    DiffLineType,
    ParsedDiffLine,
    diff_line_action_key,
    filter_staged_diff_lines,
    parse_diff_lines,
)
from src.core.discard import DiscardScope, DiscardSnapshot, discard_files
from src.core.exceptions import (
    AuthError,
    DirtyWorkTreeError,
    GitError,
    GitNotInstalledError,
    InvalidRefError,
    MergeConflictError,
    NetworkError,
    RebaseConflictError,
    StashSaveError,
)
from src.core.file_diff import MAX_PATCH_CONTEXT, extract_file_patch
from src.core.models import BranchAttribution, CommitInfo, RemoteInfo
from src.core.repository import RepositoryManager, unwrap

if TYPE_CHECKING:
    from collections.abc import Sequence


DEFAULT_PUSH_TIMEOUT_SECONDS = 30 * 60


# Status flags that block a ``GIT_CHECKOUT_SAFE`` operation.  These
# reflect the *conflicting* subset of libgit2's status flags — changes
# that real ``git checkout`` would refuse to overwrite.  In particular
# ``GIT_STATUS_WT_NEW`` (untracked files in the worktree) and
# ``GIT_STATUS_IGNORED`` (gitignored files) are **not** in this mask:
# untracked files do NOT block ``git checkout`` (the user can safely
# ``git checkout`` between branches while leaving brand-new files in
# place — the file would only block a later ``git clean`` /
# ``git status`` would just report it).  Mirrors git's actual semantics
# rather than the stricter "everything that isn't CURRENT" reading.
_CONFLICTING_STATUS_FLAGS = (
    pygit2.GIT_STATUS_INDEX_NEW
    | pygit2.GIT_STATUS_INDEX_MODIFIED
    | pygit2.GIT_STATUS_INDEX_DELETED
    | pygit2.GIT_STATUS_INDEX_RENAMED
    | pygit2.GIT_STATUS_INDEX_TYPECHANGE
    | pygit2.GIT_STATUS_WT_MODIFIED
    | pygit2.GIT_STATUS_WT_DELETED
    | pygit2.GIT_STATUS_WT_RENAMED
    | pygit2.GIT_STATUS_WT_TYPECHANGE
    # INTENTIONALLY EXCLUDED:
    # - GIT_STATUS_WT_NEW    (untracked — git checkout doesn't block)
    # - GIT_STATUS_IGNORED   (gitignored  — git checkout doesn't block)
    # - GIT_STATUS_CONFLICTED (merge in progress — caller already handles)
    # - GIT_STATUS_WT_UNREADABLE (worktree entry is unreadable; not a
    #   "tracked file modified" conflict per se; also excluded for
    #   parity with `git status` UX.)
)


# ----- helpers --------------------------------------------------------------


def _now_signature(name: str = "git-py", email: str = "git-py@localhost") -> pygit2.Signature:
    return pygit2.Signature(name, email, int(time.time()), 0)


def _to_commit_info(commit: pygit2.Commit) -> CommitInfo:
    author = commit.author
    committer = commit.committer
    return CommitInfo(
        sha=str(commit.id),
        short_sha=str(commit.short_id),
        message=commit.message,
        author_name=author.name,
        author_email=author.email,
        author_time=author.time,
        committer_name=committer.name,
        committer_email=committer.email,
        committer_time=committer.time,
        parents=[str(p) for p in commit.parent_ids],
    )


# ----- commit ---------------------------------------------------------------


def commit_changes(
    repo: RepositoryManager | pygit2.Repository,
    message: str,
    author: pygit2.Signature | None = None,
    committer: pygit2.Signature | None = None,
    stage_all: bool = True,
) -> CommitInfo:
    """Stage all tracked changes and create a commit on ``HEAD``.

    If ``stage_all`` is ``True`` (default), every modified/deleted tracked
    file is added to the index first. Untracked files are *not* staged
    — add them explicitly via the ViewModel layer.

    Read the index from disk before committing: another Git client or a
    worker may have changed it since this repository handle was opened.
    Unless supplied explicitly, the committer uses the author's signature.

    Returns the :class:`CommitInfo` of the new commit.
    """
    if not message or not message.strip():
        raise GitError("Commit message must not be empty.")
    author = author or _now_signature()
    committer = committer or author
    if isinstance(repo, RepositoryManager) and repo.cli:
        env = {}
        for role, signature in (("AUTHOR", author), ("COMMITTER", committer)):
            prefix = f"GIT_{role}_"
            env[prefix + "NAME"] = signature.name
            env[prefix + "EMAIL"] = signature.email
            minutes = abs(signature.offset)
            sign = "+" if signature.offset >= 0 else "-"
            env[prefix + "DATE"] = f"@{signature.time} {sign}{minutes // 60:02}{minutes % 60:02}"
        args = ["--all"] if stage_all else []
        # The SHA-256 fallback uses Git even when the worktree has no hook
        # grant. Keep that path equivalent to the native create_commit.
        with TemporaryDirectory() as empty:
            repo.cli.git(
                "-c", f"core.hooksPath={Path(empty).as_posix()}", "commit", *args,
                "--allow-empty", "--file=-", input_data=message.encode("utf-8"), env=env,
            )
        return repo.head_commit
    with unwrap(repo) as r:
        try:
            index = r.index
            index.read(force=True)
            if stage_all:
                # ``Index.add_all()`` without a pathspec also stages WT_NEW
                # entries. Build an explicit pathspec so "stage all" means
                # all changes to paths Git already tracks, not every file in
                # the worktree. INDEX_NEW does not need adding again: it was
                # already staged explicitly by the caller.
                tracked_change_flags = _CONFLICTING_STATUS_FLAGS & ~pygit2.GIT_STATUS_INDEX_NEW
                excluded_flags = pygit2.GIT_STATUS_WT_NEW | pygit2.GIT_STATUS_IGNORED
                tracked_paths = [
                    path
                    for path, flags in r.status().items()
                    if flags & tracked_change_flags and not flags & excluded_flags
                ]
                if tracked_paths:
                    index.add_all(tracked_paths)
                index.write()
            tree_oid = index.write_tree()
            parents = [] if r.head_is_unborn else [r.head.target]
            commit_oid = r.create_commit(
                "HEAD",
                author,
                committer,
                message,
                tree_oid,
                parents,
            )
            return _to_commit_info(r[commit_oid])
        except (KeyError, TypeError, ValueError, OSError, pygit2.GitError) as exc:
            raise GitError(f"Commit failed: {exc}") from exc


# ----- branches -------------------------------------------------------------


def create_branch(
    repo: RepositoryManager | pygit2.Repository,
    name: str,
    target_sha: str | None = None,
) -> str:
    """Create a local branch at ``target_sha`` (default: ``HEAD``). Returns the new branch name."""
    if isinstance(repo, RepositoryManager) and repo.cli:
        repo.cli.git("branch", "--", name, repo.cli.resolve(target_sha or "HEAD"))
        return name
    with unwrap(repo) as r:
        if target_sha is None:
            if r.head_is_unborn:
                raise GitError("Cannot create a branch: HEAD is unborn.")
            target = r.head.target
            target_obj = r[target]
        else:
            try:
                target_obj = r.revparse_single(target_sha).peel(pygit2.Commit)
            except (KeyError, pygit2.GitError, ValueError) as exc:
                raise InvalidRefError(f"Unknown target revision: {target_sha!r}") from exc
        try:
            r.create_branch(name, target_obj)
        except (pygit2.GitError, pygit2.AlreadyExistsError, ValueError, OSError) as exc:
            raise GitError(f"Failed to create branch {name!r}: {exc}") from exc
    return name


def delete_branch(
    repo: RepositoryManager | pygit2.Repository,
    name: str,
    force: bool = False,
    *,
    expected_sha: str | None = None,
) -> str:
    """Delete a local branch and return its old tip for Undo.

    Force acknowledges commits outside HEAD, never an occupied branch
    or a branch that moved after confirmation.
    """
    from src.core.branch_deletion import inspect_local_branch

    tip = inspect_local_branch(repo, name)
    if expected_sha is not None and expected_sha != tip.sha:
        raise GitError(f"Branch {name!r} changed. Review it again before deleting.")
    if tip.unmerged and not force:
        raise GitError(f"Branch {name!r} has {tip.unmerged} commit(s) not merged into HEAD.")
    if isinstance(repo, RepositoryManager) and repo.cli:
        # -d would check the upstream instead of the HEAD shown in the dialog.
        # -D still rejects branches checked out in any worktree.
        repo.cli.git("branch", "-D", "--", name)
        return tip.sha
    with unwrap(repo) as r:
        try:
            branch = r.lookup_branch(name)
            if branch is None or str(branch.target) != tip.sha:
                raise GitError(f"Branch {name!r} changed before deletion.")
            if branch.is_checked_out():
                raise GitError(f"Cannot delete checked out branch {name!r}.")
            branch.delete()
        except (pygit2.GitError, KeyError, ValueError) as exc:
            raise GitError(f"Failed to delete branch {name!r}: {exc}") from exc
    return tip.sha


def checkout_branch(
    repo: RepositoryManager | pygit2.Repository,
    name: str,
    strategy: int = pygit2.GIT_CHECKOUT_SAFE,
) -> dict | None:
    """Switch ``HEAD`` to local branch ``name``.

    ``strategy`` defaults to ``GIT_CHECKOUT_SAFE`` which refuses to
    overwrite local changes; pass ``GIT_CHECKOUT_FORCE`` to override.

    Returns ``None`` on success. When ``GIT_CHECKOUT_SAFE`` is used and
    the working tree has uncommitted changes, returns a dict
    ``{"dirty_files": [str, ...]}`` so the caller can surface the exact
    file list to the user.

    Implementation:
    1. Pre-check: if SAFE and dirty, return dirty list without touching
       any files.
    2. ``set_head`` — atomically move HEAD to the target branch.
    3. ``checkout_head`` — update the working tree to match HEAD.
    4. Post-verify: if the working tree is still dirty after step 3,
       HEAD is rolled back. This catches the Windows edge case where
       ``checkout_head(FORCE)`` silently skips locked files.
    """
    if isinstance(repo, RepositoryManager) and repo.cli:
        if strategy == pygit2.GIT_CHECKOUT_SAFE:
            dirty = list(repo.get_raw_status())
            if dirty:
                return {"dirty_files": dirty}
        options = ["--discard-changes"] if strategy == pygit2.GIT_CHECKOUT_FORCE else []
        repo.cli.git("switch", "--no-guess", *options, "--", name)
        return None
    with unwrap(repo) as r:
        refname = f"refs/heads/{name}"
        try:
            branch = r.lookup_branch(name)
        except (KeyError, ValueError) as exc:
            raise InvalidRefError(f"Unknown branch: {name!r}") from exc
        if branch is None:
            raise InvalidRefError(f"Unknown branch: {name!r}")

        if strategy == pygit2.GIT_CHECKOUT_SAFE:
            dirty = _dirty_paths(r)
            if dirty:
                return {"dirty_files": dirty}
            strategy = pygit2.GIT_CHECKOUT_FORCE

        # Snapshot HEAD before any movement so we can roll back both
        # the symbolic/detached state AND the worktree on failure.
        was_unborn, previous_symbolic, previous_oid = _capture_head_state(r)

        try:
            r.set_head(refname)
        except pygit2.GitError as exc:
            raise GitError(f"Cannot switch HEAD to {name!r}: {exc}") from exc

        try:
            r.checkout_head(strategy=strategy)
        except pygit2.GitError as exc:
            _rollback_head_state(r, was_unborn, previous_symbolic, previous_oid)
            raise DirtyWorkTreeError(
                f"Cannot update working tree for {name!r}: {exc}",
            ) from exc

        remaining = _dirty_paths(r)
        if remaining:
            _rollback_head_state(r, was_unborn, previous_symbolic, previous_oid)
            n = len(remaining)
            preview = ", ".join(remaining[:10])
            suffix = f" and {n - 10} more" if n > 10 else ""
            raise DirtyWorkTreeError(
                f"Checkout to {name!r} did not fully update the working tree "
                f"({n} file(s) still differ): {preview}{suffix}",
            )
    return None


def _rollback_head(
    repo: pygit2.Repository,
    previous_head: str | None,
) -> None:
    """Restore HEAD to *previous_head* after a failed checkout.

    *previous_head* is the symbolic refname captured *before* the
    checkout was attempted (``r.head.name``); ``None`` means HEAD was
    unborn and there is nothing to roll back to.  The caller is
    responsible for also restoring the worktree (see
    :func:`_rollback_head_state`).
    """
    if previous_head is None:
        return
    try:
        repo.set_head(previous_head)
    except pygit2.GitError:
        pass


def _capture_head_state(repo: pygit2.Repository) -> tuple[bool, str | None, str | None]:
    """Snapshot the parts of HEAD we need to roll a checkout back.

    Returns ``(was_unborn, symbolic_name, oid_hex)``:

    - ``was_unborn``: ``True`` when HEAD points to no commit yet.
    - ``symbolic_name``: ``r.head.name`` (e.g. ``"refs/heads/main"``) when
      HEAD is symbolic; ``None`` when detached or unborn.
    - ``oid_hex``: ``str(r.head.target)`` when HEAD points at a commit;
      ``None`` when unborn.
    """
    if repo.head_is_unborn:
        return True, None, None
    symbolic = None if repo.head_is_detached else repo.head.name
    oid_hex = str(repo.head.target)
    return False, symbolic, oid_hex


def _rollback_head_state(
    repo: pygit2.Repository,
    was_unborn: bool,
    symbolic: str | None,
    oid_hex: str | None,
) -> None:
    """Best-effort restore of HEAD **and** the worktree.

    Used as the rollback for any checkout path that may have moved
    HEAD (branch checkout, detached checkout).  Performs three
    independent, exception-swallowing steps so a partial failure does
    not leave the caller worse off:

    1. Restore the symbolic HEAD reference (or set HEAD directly to the
       captured OID when HEAD was detached before the move).
    2. Re-read the index (``force=True``) so any stale in-memory state
       is dropped.
    3. ``checkout_head(FORCE)`` so the worktree matches the restored
       HEAD — this is the part the original code was missing and is the
       reason R1.2 calls for a worktree-level rollback.
    """
    if was_unborn:
        return  # nothing to restore to
    try:
        if symbolic is not None:
            repo.set_head(symbolic)
        elif oid_hex is not None:
            # HEAD was detached (or about to become so); restore by OID
            # rather than by refname — ``set_head`` expects a refname.
            repo.set_head(repo[oid_hex].id)
    except (KeyError, pygit2.GitError):
        pass
    try:
        repo.index.read(force=True)
    except (KeyError, pygit2.GitError, OSError):
        pass
    try:
        repo.checkout_head(strategy=pygit2.GIT_CHECKOUT_FORCE)
    except (KeyError, pygit2.GitError, OSError):
        pass  # best-effort — at worst the worktree lags HEAD


def _dirty_paths(repo: pygit2.Repository) -> list[str]:
    """Return the list of paths with CONFLICTING changes (blocks SAFE checkout).

    Excludes ``GIT_STATUS_WT_NEW`` (untracked files) and
    ``GIT_STATUS_IGNORED`` (gitignored files): real ``git checkout``
    does not refuse to switch branches when such files are present
    in the worktree.  Index/staged changes (``GIT_STATUS_INDEX_*``)
    and modifications/deletions of *tracked* worktree files
    (``GIT_STATUS_WT_MODIFIED/DELETED/RENAMED/TYPECHANGE``) are
    considered conflicts and remain in the returned list.
    """
    out: list[str] = []
    for path, flags in repo.status().items():
        if flags & _CONFLICTING_STATUS_FLAGS:
            out.append(path)
    return out


def checkout_commit(
    repo: RepositoryManager | pygit2.Repository,
    sha: str,
    strategy: int = pygit2.GIT_CHECKOUT_SAFE,
) -> dict | None:
    """Switch ``HEAD`` to a specific commit (detached HEAD mode).

    Resolves ``sha`` to a commit and switches ``HEAD`` to it directly,
    leaving the repository in detached-HEAD state. ``strategy`` defaults
    to ``GIT_CHECKOUT_SAFE`` which refuses to overwrite local changes;
    pass ``GIT_CHECKOUT_FORCE`` to override.

    Returns ``None`` on success. When ``GIT_CHECKOUT_SAFE`` is used and
    the working tree has uncommitted changes, returns a dict
    ``{"dirty_files": [str, ...]}`` so the caller can surface the exact
    file list to the user.
    """
    if isinstance(repo, RepositoryManager) and repo.cli:
        if strategy == pygit2.GIT_CHECKOUT_SAFE:
            dirty = list(repo.get_raw_status())
            if dirty:
                return {"dirty_files": dirty}
        options = ["--discard-changes"] if strategy == pygit2.GIT_CHECKOUT_FORCE else []
        repo.cli.git("switch", "--detach", *options, "--", repo.cli.resolve(sha))
        return None
    with unwrap(repo) as r:
        try:
            commit = r.revparse_single(sha).peel(pygit2.Commit)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(f"Unknown revision: {sha!r}") from exc

        if strategy == pygit2.GIT_CHECKOUT_SAFE:
            dirty = _dirty_paths(r)
            if dirty:
                return {"dirty_files": dirty}
            strategy = pygit2.GIT_CHECKOUT_FORCE

        # Snapshot HEAD before any movement.  ``_capture_head_state``
        # records *both* the symbolic refname and the underlying OID so
        # the rollback can restore a detached HEAD too (the previous
        # code only restored by refname, which silently did nothing
        # when HEAD was detached or unborn — see R1.2 finding C2).
        was_unborn, previous_symbolic, previous_oid = _capture_head_state(r)

        try:
            r.create_reference_direct('HEAD', commit.id, force=True)
        except pygit2.GitError as exc:
            raise GitError(f"Cannot switch HEAD to {sha[:7]!r}: {exc}") from exc

        try:
            r.checkout_head(strategy=strategy)
        except pygit2.GitError as exc:
            _rollback_head_state(r, was_unborn, previous_symbolic, previous_oid)
            raise DirtyWorkTreeError(
                f"Cannot update working tree for {sha[:7]!r}: {exc}",
            ) from exc

        remaining = _dirty_paths(r)
        if remaining:
            _rollback_head_state(r, was_unborn, previous_symbolic, previous_oid)
            n = len(remaining)
            preview = ", ".join(remaining[:10])
            suffix = f" and {n - 10} more" if n > 10 else ""
            raise DirtyWorkTreeError(
                f"Checkout to {sha[:7]!r} did not fully update the working tree "
                f"({n} file(s) still differ): {preview}{suffix}",
            )
    return None


def checkout_fetched_branch(
    repo: RepositoryManager | pygit2.Repository,
    remote_branch: str,
    *,
    force: bool = False,
) -> bool:
    """Check out a fetched local tracking branch; return whether it diverged.

    A forced reset updates the requested local ref, even when a different
    branch is currently checked out. Ordinary checkout preserves local work.
    """
    if "/" not in remote_branch:
        raise InvalidRefError(f"Not a remote branch: {remote_branch!r}")
    local_name = remote_branch.split("/", 1)[1]
    with unwrap(repo) as r:
        try:
            remote = r.lookup_branch(remote_branch, pygit2.GIT_BRANCH_REMOTE)
            if remote is None:
                raise InvalidRefError(f"Unknown remote branch: {remote_branch!r}")
            local = r.lookup_branch(local_name)
            diverged = bool(
                local is not None and local.target != remote.target
                and not r.descendant_of(remote.target, local.target)
            )
            destination = local.target if diverged and not force else remote.target
            destructive = force and local is not None
            if not destructive:
                ensure_safe_tree_update(r, str(destination), f"check out {remote_branch}")
            # Update the worktree before moving either ref. On checkout failure,
            # the original branch tips and HEAD still describe the old state.
            r.checkout_tree(r[destination], strategy=pygit2.GIT_CHECKOUT_FORCE)
            if local is None:
                local = r.create_branch(local_name, r[destination])
            elif local.target != destination:
                local.set_target(destination, f"update from {remote_branch}")
            local.upstream = remote
            r.set_head(local.name)
            return diverged and not force
        except (KeyError, ValueError, pygit2.GitError) as exc:
            raise GitError(f"Cannot check out {remote_branch!r}: {exc}") from exc


def rename_branch(
    repo: RepositoryManager | pygit2.Repository,
    old_name: str,
    new_name: str,
    force: bool = False,
) -> str:
    """Rename local branch ``old_name`` to ``new_name``. Returns ``new_name``.

    If ``force`` is ``False`` (default) the rename will fail when the
    target name already exists, matching ``git branch -m``'s default
    safety check. Pass ``force=True`` to overwrite a colliding branch
    (matches ``git branch -M``).
    """
    if isinstance(repo, RepositoryManager) and repo.cli:
        repo.cli.git("branch", "-M" if force else "-m", "--", old_name, new_name)
        return
    with unwrap(repo) as r:
        try:
            branch = r.lookup_branch(old_name)
        except (KeyError, ValueError) as exc:
            raise InvalidRefError(f"Unknown branch: {old_name!r}") from exc
        if branch is None:
            raise InvalidRefError(f"Unknown branch: {old_name!r}")
        try:
            branch.rename(new_name, force)
        except pygit2.AlreadyExistsError as exc:
            raise GitError(
                f"Branch {new_name!r} already exists (pass force=True to overwrite).",
            ) from exc
        except pygit2.GitError as exc:
            raise GitError(f"Failed to rename branch {old_name!r}: {exc}") from exc
    return new_name


# ----- merge / rebase / cherry-pick / revert --------------------------------


def merge_branch(
    repo: RepositoryManager | pygit2.Repository,
    source: str,
    target: str | None = None,
    message: str | None = None,
    no_ff: bool = False,
    *,
    previous_merge_oid: str | None = None,
) -> bool:
    """Merge ``source`` (branch name, SHA, or ref) into the current HEAD.

    - If ``source`` is a fast-forward of ``HEAD`` **and** ``no_ff`` is
      ``False`` (the default), the ref is simply moved and the
      function returns ``False``.
    - If the merge is up-to-date, returns ``False`` and does nothing.
    - If ``source`` is a fast-forward **and** ``no_ff`` is ``True``, the
      merge is forced through the three-way path so a real merge
      commit with two parents is created (matches
      ``git merge --no-ff``).
    - Otherwise a three-way merge is performed and (when there are no
      conflicts) a merge commit is created with two parents: HEAD and
      ``source``. The function returns ``True``.

    The ``no_ff`` flag is what the user invokes through the UI: when
    a branch is dragged onto another, or when the left-panel
    "Merge X into current…" / drag-and-drop menu is used, the user
    expects to see a merge commit in the history even if the
    branches haven't diverged — that's the only way the merge is
    visible in the graph. Without ``no_ff``, fast-forwards silently
    move the ref and the user sees "no commit" on the target
    branch.

    Raises :class:`MergeConflictError` if conflicts were left in the
    index; in that case no merge commit is created — the caller is
    expected to resolve the conflicts and finish the merge.
    """
    with unwrap(repo) as r:
        if r.head_is_unborn:
            raise GitError("Cannot merge: HEAD is unborn.")
        current_branch = None if r.head_is_detached else r.head.shorthand
        target_branch = target or current_branch
        if target_branch is None:
            raise GitError("merge_branch requires a target branch (HEAD is detached).")
        if current_branch is None:
            raise GitError("Cannot merge with a detached HEAD; check out a local branch first.")

        try:
            source_oid = r.revparse_single(source).peel(pygit2.Commit).id
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(
                f"Unknown source: {source!r}. "
                f"If this is a remote branch, fetch it first "
                f"(Push/Pull toolbar → Fetch, or right-click the remote branch in the left panel).",
            ) from exc

        target_name = target_branch
        target_ref_name = f"refs/heads/{target_name}"
        try:
            r.lookup_reference(target_ref_name)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise GitError(f"Unknown target branch: {target_name!r}.") from exc

        # ``merge_analysis`` always analyses against HEAD.  A caller may
        # explicitly name another local branch (for example, merging X into
        # Y while currently on Z), so move HEAD to that branch before doing
        # any analysis or writing the merge commit.
        previous_head_name = None if r.head_is_detached else r.head.name
        previous_head_oid = None if r.head_is_unborn else str(r.head.target)
        if current_branch != target_name:
            try:
                # ``set_head`` alone changes the symbolic ref but does not
                # reliably refresh the worktree when the target ref has a
                # different tree.  Use checkout(refname) so both HEAD and
                # index/worktree are moved atomically.
                r.checkout(target_ref_name, strategy=pygit2.GIT_CHECKOUT_SAFE)
                r.index.read(force=True)
            except pygit2.GitError as exc:
                _rollback_head(r, previous_head_name)
                raise GitError(
                    f"Cannot check out merge target {target_name!r}: {exc}",
                ) from exc

        analysis, _ = r.merge_analysis(source_oid)
        if analysis & pygit2.GIT_MERGE_ANALYSIS_UP_TO_DATE:
            return False
        is_fastforward = bool(analysis & pygit2.GIT_MERGE_ANALYSIS_FASTFORWARD)
        if is_fastforward and not no_ff:
            ref = r.lookup_reference(target_ref_name)
            previous_oid = str(ref.target)
            try:
                # Preflight the worktree before moving refs.  In particular,
                # this catches SAFE refusal for a modified tracked file while
                # the old target tip is still intact.
                r.checkout_tree(r[source_oid].tree, strategy=pygit2.GIT_CHECKOUT_SAFE)
                ref.set_target(source_oid)
                r.head.set_target(source_oid)
                r.checkout(target_ref_name, strategy=pygit2.GIT_CHECKOUT_SAFE)
            except pygit2.GitError as exc:
                # The ref is moved before checkout so that checkout sees the
                # new tree.  Restore both the ref and the original HEAD when
                # checkout refuses the worktree; otherwise a failed merge
                # would silently lose the old target tip.
                try:
                    ref.set_target(previous_oid)
                except Exception:
                    pass
                try:
                    if previous_head_name is not None:
                        r.set_head(previous_head_name)
                    elif previous_head_oid is not None:
                        r.create_reference_direct("HEAD", previous_head_oid, force=True)
                except Exception:
                    pass
                raise GitError(f"Fast-forward merge failed: {exc}") from exc
            return False
        # Real three-way merge — either because the branches diverged
        # or because the caller asked for ``no_ff`` and forced a
        # merge commit even on a fast-forwardable history.
        head_oid = r.head.target
        if is_fastforward:
            # Update the index/worktree while HEAD still names the old
            # target. After create_commit moves HEAD, SAFE checkout treats
            # the old index entries as staged edits and preserves them,
            # leaving reverse changes for every modified/deleted file.
            # SAFE also refuses overlapping local edits before HEAD moves.
            try:
                source_tree = r[source_oid].tree
                r.checkout_tree(source_tree, strategy=pygit2.GIT_CHECKOUT_SAFE)
                tree_oid = source_tree.id
            except pygit2.GitError as exc:
                raise GitError(f"Fast-forward no-ff merge failed: {exc}") from exc
        else:
            try:
                r.merge(source_oid)
            except pygit2.GitError as exc:
                # Restore only the symbolic HEAD.  Do not checkout: libgit2's
                # conflict markers, index, and MERGE_HEAD must remain for the
                # resolve_conflict -> complete_merge workflow.
                if previous_head_name is not None:
                    r.set_head(previous_head_name)
                raise GitError(f"Merge failed: {exc}") from exc
            conflicts = _collect_conflicts(r)
            if conflicts:
                # Keep HEAD on the *target* branch (the checkout above
                # already moved it there when the merge was requested for
                # a non-current branch).  MERGE_HEAD, the conflicted
                # index and the worktree conflict markers all belong to
                # the target, so resolve -> complete_merge and
                # ``git merge --abort`` must also run with HEAD on the
                # target.  This mirrors the clean-merge outcome, which
                # likewise ends with HEAD on the target branch, and
                # prevents the merge commit from being created on the
                # unrelated branch the user started from.
                raise MergeConflictError(
                    f"Merge of {source!r} produced conflicts in {len(conflicts)} file(s).",
                    conflicting_paths=conflicts,
                    source_oid=str(source_oid),
                    target_branch=target_name,
                    target_oid=str(head_oid),
                )
            try:
                tree_oid = r.index.write_tree()
            except pygit2.GitError as exc:
                raise GitError(f"Failed to write merge tree: {exc}") from exc
        # Clean merge: create the merge commit and point the
        # target ref at it. The two-parent shape is what makes
        # the commit a real merge in the history — a single-parent
        # commit would just look like a fast-forward.
        try:
            merge_msg = message or f"Merge {source} into {target_name}"
            # Redo can run seconds later. Reuse an identical merge instead
            # of changing its identity just because the clock advanced.
            previous = r.get(previous_merge_oid) if previous_merge_oid else None
            parents = [head_oid, source_oid]
            if (isinstance(previous, pygit2.Commit) and previous.parent_ids == parents
                    and previous.tree_id == tree_oid and previous.message == merge_msg):
                merge_oid = previous.id
            else:
                merge_oid = r.create_commit(
                    "HEAD", _now_signature(), _now_signature(), merge_msg, tree_oid, parents,
                )
            ref = r.lookup_reference(f"refs/heads/{target_name}")
            ref.set_target(merge_oid)
            r.checkout_head(
                strategy=pygit2.GIT_CHECKOUT_SAFE | pygit2.GIT_CHECKOUT_RECREATE_MISSING,
            )
        except pygit2.GitError as exc:
            raise GitError(f"Failed to create merge commit: {exc}") from exc
        # ``r.merge()`` leaves MERGE_HEAD/MERGE_MSG/MERGE_MODE behind;
        # the merge is fully committed now, so clear the in-progress
        # state.  Otherwise ``is_merge_in_progress()`` keeps returning
        # True and every later operation sees a phantom merge.
        _clear_merge_state(r)
    return True


def _collect_conflicts(repo: pygit2.Repository) -> list[str]:
    """Return the list of paths currently in conflict in the index.

    Each ``repo.index.conflicts`` entry is a 3-tuple ``(ancestor, ours,
    theirs)`` of ``IndexEntry``; we use the "ours" entry's path because
    it is always present when there is a conflict.
    """
    conflicts: list[str] = []
    conflicts_attr = getattr(repo.index, "conflicts", None)
    if not conflicts_attr:
        return conflicts
    for entry in conflicts_attr:
        # ``entry`` is (ancestor, ours, theirs); pick the first non-None side.
        for side in entry:
            if side is not None:
                conflicts.append(side.path)
                break
    return conflicts


def conflicting_paths(repo: RepositoryManager | pygit2.Repository) -> list[str]:
    """Public wrapper around the index conflict scan.

    Used by the ViewModel layer to populate the conflict state with the
    real conflicting paths (after a merge, rebase step, cherry-pick or
    stash apply stopped with conflicts).
    """
    if isinstance(repo, RepositoryManager) and repo.cli:
        if repo.is_bare:
            return []
        data = repo.cli.git("diff", "--name-only", "--diff-filter=U", "-z")
        return [p.decode("utf-8", "surrogateescape") for p in data.split(b"\0") if p]
    with unwrap(repo) as r:
        try:
            r.index.read(force=True)
            return _collect_conflicts(r)
        except (OSError, pygit2.GitError) as exc:
            raise GitError(f"Cannot read index conflicts: {exc}") from exc


def ensure_safe_tree_update(
    repo: RepositoryManager | pygit2.Repository,
    target: str,
    action: str,
) -> None:
    """Refuse a forced checkout/reset that would destroy local files.

    Untracked and ignored files are allowed unless a path in the destination
    tree would overwrite them (including file/directory collisions).
    """
    try:
        _ensure_safe_tree_update(repo, target, action)
    except (KeyError, ValueError, OSError, pygit2.GitError) as exc:
        raise GitError(f"Cannot verify worktree safety before {action}: {exc}") from exc


def _untracked_tree_collision(
    r: pygit2.Repository, path: str, destinations: set[str], directories: set[str],
) -> str | None:
    """Find the actual obstruction inside a possibly collapsed status directory.

    libgit2 can report an ignored directory as one entry even with
    ``untracked_files='all'``. Existing directories may contain unrelated files;
    inspect only destination paths and their ancestors, without following links.
    """
    normalized = os.path.normcase(path).replace("\\", "/").rstrip("/")
    ancestors = {normalized[:i] for i, char in enumerate(normalized) if char == "/"}
    if normalized in destinations or ancestors & destinations:
        return path
    if normalized not in directories:
        return None
    if not path.endswith("/"):
        return path  # A local file occupies a required directory.
    for destination in sorted(destinations):
        if not destination.startswith(normalized + "/"):
            continue
        current = Path(r.workdir)
        parts = destination.split("/")
        for index, part in enumerate(parts):
            current = current / part
            try:
                info = current.lstat()
            except FileNotFoundError:
                break  # Neither the destination nor any deeper ancestor exists.
            is_reparse = getattr(info, "st_file_attributes", 0) & getattr(
                stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0,
            )
            if index == len(parts) - 1 or not stat.S_ISDIR(info.st_mode) or is_reparse:
                return "/".join(parts[:index + 1])
    return None


def _ensure_safe_tree_update(
    repo: RepositoryManager | pygit2.Repository, target: str, action: str,
) -> None:
    with unwrap(repo) as r:
        r.index.read(force=True)
        dirty = _dirty_paths(r)
        tree = r.revparse_single(target).peel(pygit2.Commit).tree
        destinations: set[str] = set()

        def collect(node: pygit2.Tree, prefix: str = "") -> None:
            for entry in node:
                path = prefix + entry.name
                if entry.type == pygit2.GIT_OBJECT_TREE:
                    collect(r[entry.id], path + "/")
                else:
                    destinations.add(os.path.normcase(path).replace("\\", "/"))

        collect(tree)
        directories = {
            path[:i]
            for path in destinations
            for i, char in enumerate(path)
            if char == "/"
        }
        for path, flags in r.status(untracked_files="all", ignored=True).items():
            if flags & (pygit2.GIT_STATUS_CONFLICTED | pygit2.GIT_STATUS_WT_UNREADABLE):
                dirty.append(path)
            if not flags & (pygit2.GIT_STATUS_WT_NEW | pygit2.GIT_STATUS_IGNORED):
                continue
            collision = _untracked_tree_collision(r, path, destinations, directories)
            if collision is not None:
                dirty.append(collision)
        if dirty:
            raise DirtyWorkTreeError(
                f"Cannot {action}: uncommitted changes or untracked/ignored files "
                f"would be lost. Commit, stash or move them first: {', '.join(sorted(set(dirty)))}",
            )


def _clear_merge_state(repo: pygit2.Repository) -> None:
    """Remove the in-progress merge state files from the git dir.

    Clears ``MERGE_HEAD``, ``MERGE_MSG``, ``MERGE_MODE`` and
    ``MERGE_AUTO`` so :func:`is_merge_in_progress` returns ``False``
    and subsequent operations (both in this app and via the Git CLI)
    see a consistent, non-merging repository.
    """
    gd = _git_dir(repo)
    for state_file in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE", "MERGE_AUTO"):
        path = gd / state_file
        if path.is_file():
            try:
                path.unlink()
            except OSError as exc:
                raise GitError(
                    f"Failed to clear {state_file}: {exc}",
                ) from exc


def rebase_branch(
    repo: RepositoryManager | pygit2.Repository,
    upstream: str,
) -> None:
    """Rebase the current branch onto ``upstream``.

    Implemented via the ``git rebase`` CLI because pygit2 1.x does not
    expose a high-level rebase. Requires ``git`` in ``PATH``.

    Detached HEAD is rejected up front (R1.3 / finding C3): the CLI's
    ``git rebase`` would either fail with a confusing message or, worse,
    silently re-attach HEAD to whatever ref happens to be checked out
    (``HEAD`` is not a branch refname). Switch to a branch first.
    """
    with unwrap(repo) as r:
        if r.head_is_unborn:
            raise GitError("Cannot rebase: HEAD is unborn.")
        if r.head_is_detached:
            raise GitError(
                "Cannot rebase in detached HEAD state. "
                "Switch to a branch first.",
            )
        if r.workdir is None:
            raise GitError("Cannot rebase a bare repository.")
        try:
            completed = _run_git_in_workdir(
                r,
                ["rebase", upstream],
                timeout=300.0,
            )
        except GitError as exc:
            text = str(exc)
            if "conflict" in text.lower():
                raise RebaseConflictError(
                    "Rebase stopped with conflicts. Resolve and run `git rebase --continue`.\n"
                    f"{text}",
                ) from exc
            raise
    if completed.returncode != 0:
        if "conflict" in (completed.stderr + completed.stdout).lower():
            raise RebaseConflictError(
                f"Rebase stopped with conflicts. Resolve and run `git rebase --continue`.\n"
                f"{completed.stderr}",
            )
        raise GitError(f"Rebase failed: {completed.stderr.strip() or completed.stdout.strip()}")


# ----- merge / rebase state checks, abort, and finalize --------------------


def _git_dir(repo: RepositoryManager | pygit2.Repository) -> Path:
    """Return the path to the repository's git directory.

    For a normal repo this is ``<workdir>/.git``; for a bare repo it is
    the repo's own directory. ``pygit2.Repository.path`` is the git dir
    in both cases. Worktrees are not supported yet (Stage 5+).
    """
    return Path(repo.storage.path if isinstance(repo, RepositoryManager) else repo.path)


def is_merge_in_progress(repo: RepositoryManager | pygit2.Repository) -> bool:
    """Return ``True`` if a merge is in progress (``.git/MERGE_HEAD`` exists)."""
    return (_git_dir(repo) / "MERGE_HEAD").is_file()


def merge_head_oid(repo: RepositoryManager | pygit2.Repository) -> str | None:
    """Return the OID recorded in ``.git/MERGE_HEAD``, or ``None``.

    This is the *source* commit of the in-progress merge — the second
    parent of the future merge commit.  Reading it back lets callers
    recover the merge context after an app restart (or after an
    exception that lost the original operation context) without
    relying on ref names that a fetch could have moved since.
    """
    path = _git_dir(repo) / "MERGE_HEAD"
    if not path.is_file():
        return None
    try:
        first_line = path.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    return first_line or None


def is_rebase_in_progress(repo: RepositoryManager | pygit2.Repository) -> bool:
    """Return ``True`` if a rebase is in progress.

    Checks both ``.git/rebase-apply/`` (interactive rebase / ``git am``)
    and ``.git/rebase-merge/`` (non-interactive rebase) directories. A
    bare repo is never in a rebase.
    """
    if repo.is_bare:
        return False
    gd = _git_dir(repo)
    return (gd / "rebase-apply").is_dir() or (gd / "rebase-merge").is_dir()


def _refresh_index(repo: pygit2.Repository) -> None:
    """Reload the in-memory index after an external Git mutation."""
    repo.index.read(force=True)


def _run_git_in_workdir(
    repo: pygit2.Repository,
    args: list[str],
    *,
    timeout: float = 60.0,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``git <args>`` in ``repo.workdir``; raise domain errors on failure.

    *timeout* (seconds) guards against a hung ``git`` process — the
    :class:`subprocess.TimeoutExpired` exception is surfaced as a
    :class:`GitError` so the UI always gets a clean domain error
    instead of a raw stack trace.
    """
    workdir = repo.workdir
    if workdir is None:
        raise GitError("Cannot run git in a bare repository.")
    git = shutil.which("git")
    if git is None:
        raise GitNotInstalledError("`git` CLI is not in PATH.")
    try:
        completed = subprocess.run(
            [git, *args],
            cwd=workdir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
            env=env,
        )
        _refresh_index(repo)
        return completed
    except subprocess.TimeoutExpired as exc:
        raise GitError(
            f"git {' '.join(args)} timed out after {timeout:.0f}s",
        ) from exc
    except OSError as exc:
        raise GitError(f"Failed to spawn git: {exc}") from exc


def abort_merge(repo: RepositoryManager | pygit2.Repository) -> None:
    """Abort the in-progress merge via ``git merge --abort``.

    Raises :class:`GitError` if there is no merge in progress or the
    command fails. The caller is expected to verify
    :func:`is_merge_in_progress` first; calling ``abort_merge`` on a
    clean tree is an error.
    """
    with unwrap(repo) as r:
        if not is_merge_in_progress(r):
            raise GitError("No merge in progress.")
        completed = _run_git_in_workdir(r, ["merge", "--abort"])
    if completed.returncode != 0:
        raise GitError(
            f"git merge --abort failed: "
            f"{completed.stderr.strip() or completed.stdout.strip()}",
        )


def _require_plain_rebase(repo: RepositoryManager | pygit2.Repository) -> None:
    """Keep legacy commands from bypassing the interactive plan checks."""
    from src.core.interactive_rebase import STATE_FILENAME
    from src.core.rebase_editor import OWNER

    directory = _git_dir(repo)
    if (directory / "rebase-apply").is_dir():
        from src.core.patch_series import STATE_FILENAME as SERIES_STATE

        if any(os.path.lexists(directory / name) for name in (
            SERIES_STATE, "rebase-apply/git-py-series-owner", "rebase-apply/applying",
        )):
            raise GitError("Finish or abort the patch series before running a rebase command.")
    marker = directory / STATE_FILENAME
    if os.path.lexists(marker) or os.path.lexists(marker.parent / OWNER):
        raise GitError("Refresh the interactive rebase before continuing or aborting.")


def abort_rebase(repo: RepositoryManager | pygit2.Repository) -> None:
    """Abort the in-progress rebase via ``git rebase --abort``."""
    with unwrap(repo) as r:
        if not is_rebase_in_progress(r):
            raise GitError("No rebase in progress.")
        _require_plain_rebase(r)
        completed = _run_git_in_workdir(r, ["rebase", "--abort"])
    if completed.returncode != 0:
        raise GitError(
            f"git rebase --abort failed: "
            f"{completed.stderr.strip() or completed.stdout.strip()}",
        )


def complete_merge(
    repo: RepositoryManager | pygit2.Repository,
    source: str,
    target: str | None = None,
    message: str | None = None,
) -> str:
    """Finalize a resolved merge by creating the merge commit.

    Assumes the index has no more conflicts and contains the resolved
    tree. Returns the new merge commit's SHA.

    - ``source`` is the ref / branch / SHA that was being merged in
      (kept as the second parent of the merge commit).
    - ``target`` defaults to the current branch; the target ref is
      moved to the new commit (matches ``git merge`` semantics for the
      in-progress case).
    - ``message`` defaults to ``"Merge {source} into {target}"``.

    Raises :class:`GitError` if no merge is in progress. The MERGE_HEAD
    / MERGE_MSG state files are cleared on success so the repo leaves
    the in-progress state.
    """
    with unwrap(repo) as r:
        if r.head_is_unborn:
            raise GitError("Cannot complete a merge: HEAD is unborn.")
        if not is_merge_in_progress(r):
            raise GitError("No merge in progress.")
        try:
            source_oid = r.revparse_single(source).peel(pygit2.Commit).id
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(
                f"Unknown source: {source!r}. "
                f"If this is a remote branch, fetch it first "
                f"(Push/Pull toolbar → Fetch, or right-click the remote branch in the left panel).",
            ) from exc
        conflicts = _collect_conflicts(r)
        if conflicts:
            raise MergeConflictError(
                f"Cannot complete merge: conflicts remain in {len(conflicts)} file(s).",
                conflicting_paths=conflicts,
            )
        head_oid = r.head.target
        try:
            tree_oid = r.index.write_tree()
            target_name = target or r.head.shorthand
            merge_msg = message or f"Merge {source} into {target_name}"
            merge_oid = r.create_commit(
                "HEAD",
                _now_signature(),
                _now_signature(),
                merge_msg,
                tree_oid,
                [head_oid, source_oid],
            )
            ref = r.lookup_reference(f"refs/heads/{target_name}")
            ref.set_target(merge_oid)
            r.checkout_head(
                strategy=pygit2.GIT_CHECKOUT_SAFE | pygit2.GIT_CHECKOUT_RECREATE_MISSING,
            )
        except pygit2.GitError as exc:
            raise GitError(f"Failed to create merge commit: {exc}") from exc
        # Clear in-progress state so is_merge_in_progress() returns False
        # and the worktree / status refreshes to "clean".
        _clear_merge_state(r)
    return str(merge_oid)


class RebaseContinueResult(Enum):
    """Outcome of :func:`complete_rebase_continue`.

    Replaces the previous ambiguous ``bool`` return (``True`` meant
    "rebase finished" but the ViewModel read it as "more conflicts",
    leaving a finished rebase in the conflicted UI state).
    """

    COMPLETED = "completed"
    CONFLICTS_REMAIN = "conflicts_remain"


def complete_rebase_continue(
    repo: RepositoryManager | pygit2.Repository,
) -> RebaseContinueResult:
    """Continue an in-progress rebase after the user resolved conflicts.

    Runs ``git rebase --continue`` with ``GIT_EDITOR=true`` so the
    command does not block waiting for input — the original commit
    message is reused (``--continue`` does not change it).

    Returns :attr:`RebaseContinueResult.COMPLETED` when the rebase is
    fully done and :attr:`RebaseContinueResult.CONFLICTS_REMAIN` when
    the next step stopped with new conflicts (the caller should read
    :func:`conflicting_paths` and prompt for resolution again).
    """
    with unwrap(repo) as r:
        if not is_rebase_in_progress(r):
            raise GitError("No rebase in progress.")
        _require_plain_rebase(r)
        if r.workdir is None:
            raise GitError("Cannot continue a rebase in a bare repository.")
        env = {**os.environ, "GIT_EDITOR": "true"}
        completed = _run_git_in_workdir(
            r,
            ["rebase", "--continue"],
            timeout=300.0,
            env=env,
        )
    if completed.returncode != 0:
        if "conflict" in (completed.stderr + completed.stdout).lower():
            # Not an error per se: there are more commits to apply and
            # the next one conflicted.
            return RebaseContinueResult.CONFLICTS_REMAIN
        raise GitError(
            f"git rebase --continue failed: "
            f"{completed.stderr.strip() or completed.stdout.strip()}",
        )
    with unwrap(repo) as r:
        if is_rebase_in_progress(r):
            return RebaseContinueResult.CONFLICTS_REMAIN
    return RebaseContinueResult.COMPLETED


def cherry_pick(
    repo: RepositoryManager | pygit2.Repository,
    sha: str,
    *,
    create_commit: bool = False,
) -> CommitInfo:
    """Cherry-pick ``sha`` onto the current HEAD.

    By default the change is only staged (HEAD does not move) — the
    caller follows up with a regular commit. With ``create_commit``
    the staged result is committed immediately with the original
    message and authorship (committer is the current user).
    """
    with unwrap(repo) as r:
        if r.head_is_unborn:
            raise GitError("Cannot cherry-pick: HEAD is unborn.")
        try:
            commit = r.revparse_single(sha).peel(pygit2.Commit)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(f"Unknown revision: {sha!r}") from exc
        try:
            r.cherrypick(commit.id)
        except pygit2.GitError as exc:
            raise GitError(f"Cherry-pick failed: {exc}") from exc
        conflicts = _collect_conflicts(r)
        if conflicts:
            raise MergeConflictError(
                f"Cherry-pick of {sha!r} produced conflicts.",
                conflicting_paths=conflicts,
            )
        if create_commit:
            return commit_changes(
                r,
                commit.message,
                author=commit.author,
                stage_all=False,
            )
        head = r[r.head.target]
    return _to_commit_info(head)


def revert(
    repo: RepositoryManager | pygit2.Repository,
    sha: str,
) -> CommitInfo:
    """Apply the inverse of ``sha`` to the index and worktree.

    A successful operation returns the current ``HEAD`` commit information;
    it does not create a commit. If the inverse cannot be applied cleanly,
    :class:`MergeConflictError` is raised and the caller must resolve and
    commit the staged result.
    """
    with unwrap(repo) as r:
        if r.head_is_unborn:
            raise GitError("Cannot revert: HEAD is unborn.")
        try:
            commit = r.revparse_single(sha).peel(pygit2.Commit)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(f"Unknown revision: {sha!r}") from exc
        try:
            r.revert(commit)
        except pygit2.GitError as exc:
            raise GitError(f"Revert failed: {exc}") from exc
        conflicts = _collect_conflicts(r)
        if conflicts:
            raise MergeConflictError(
                f"Revert of {sha!r} produced conflicts.",
                conflicting_paths=conflicts,
            )
        head = r[r.head.target]
    return _to_commit_info(head)


def revert_head_oid(repo: RepositoryManager | pygit2.Repository) -> str | None:
    """Return the commit being reverted, including in a linked worktree."""
    marker = _git_dir(repo) / "REVERT_HEAD"
    try:
        return marker.read_text(encoding="ascii").strip() if marker.is_file() else None
    except (OSError, UnicodeError) as exc:
        raise GitError(f"Cannot read revert state: {exc}") from exc


def _commit_revert_result(
    r: pygit2.Repository, sha: str, author: pygit2.Signature | None,
) -> CommitInfo:
    """Commit only the prepared index, retaining operation state on failure."""
    try:
        commit = r.revparse_single(sha).peel(pygit2.Commit)
        r.index.read(force=True)
        if r.index.conflicts:
            raise MergeConflictError(
                "Revert still has unresolved conflicts.", conflicting_paths=_collect_conflicts(r),
            )
        subject = commit.message.splitlines()[0] if commit.message else str(commit.id)[:7]
        message = f'Revert "{subject}"\n\nThis reverts commit {commit.id}.\n'
        result = commit_changes(r, message, author=author, stage_all=False)
        r.state_cleanup()
        return result
    except (KeyError, ValueError, OSError, pygit2.GitError) as exc:
        raise GitError(f"Cannot complete revert: {exc}") from exc


def _ensure_revert_paths_safe(
    r: pygit2.Repository, commit: pygit2.Commit, mainline: int,
) -> None:
    """Protect ignored files too: libgit2's default revert checkout replaces them."""
    if not commit.parent_ids:
        return  # Reverting a root only removes paths; it never restores one.
    parent = commit.parents[mainline - 1 if mainline else 0]
    destinations = {
        os.path.normcase(delta.new_file.path).replace("\\", "/")
        for delta in r.diff(commit.tree, parent.tree).deltas
        if delta.status != pygit2.GIT_DELTA_DELETED
    }
    directories = {
        path[:i] for path in destinations for i, char in enumerate(path) if char == "/"
    }
    for path, flags in r.status(untracked_files="all", ignored=True).items():
        if not flags & (pygit2.GIT_STATUS_WT_NEW | pygit2.GIT_STATUS_IGNORED):
            continue
        collision = _untracked_tree_collision(r, path, destinations, directories)
        if collision is not None:
            raise DirtyWorkTreeError(
                f"Cannot revert: untracked or ignored path {collision!r} would be overwritten. "
                "Move or stash it first.",
            )


def revert_commit(
    repo: RepositoryManager | pygit2.Repository,
    sha: str,
    *,
    author: pygit2.Signature | None = None,
    mainline: int = 0,
) -> CommitInfo:
    """Revert ``sha`` with a new commit on the checked-out local branch.

    Require a clean tracked index/worktree and no unfinished Git operation.
    ``mainline`` is the one-based parent to retain for a merge commit.
    Conflicts leave REVERT_HEAD and the index available for Continue/Abort.
    """
    with unwrap(repo) as r:
        try:
            if r.is_bare or r.head_is_unborn or r.head_is_detached:
                raise GitError("Cannot revert a commit: switch to a local branch first.")
            if r.state() != pygit2.GIT_REPOSITORY_STATE_NONE:
                raise GitError("Finish or abort the current Git operation before reverting.")
            try:
                commit = r.revparse_single(sha).peel(pygit2.Commit)
            except (KeyError, ValueError, pygit2.GitError) as exc:
                raise InvalidRefError(f"Unknown revision: {sha!r}") from exc
            if len(commit.parent_ids) > 1 and not 1 <= mainline <= len(commit.parent_ids):
                raise GitError("Choose the mainline parent when reverting a merge commit.")
            if len(commit.parent_ids) <= 1 and mainline:
                raise GitError("A mainline parent is only supported for merge commits.")
            r.index.read(force=True)
            if any(flags & _CONFLICTING_STATUS_FLAGS for flags in r.status().values()):
                raise DirtyWorkTreeError("Commit or stash local changes before reverting a commit.")
            _ensure_revert_paths_safe(r, commit, mainline)
            if mainline:
                # pygit2.Repository.revert does not expose the mainline option.
                completed = _run_git_in_workdir(
                    r, ["revert", "--no-commit", "-m", str(mainline), str(commit.id)],
                )
                r.index.read(force=True)
                conflicts = _collect_conflicts(r)
                if conflicts:
                    raise MergeConflictError(
                        f"Revert of {sha!r} produced conflicts.", conflicting_paths=conflicts,
                    )
                if completed.returncode:
                    raise GitError(f"Revert failed: {completed.stderr.strip()}")
            else:
                revert(r, str(commit.id))
            if r.index.write_tree() == r.head.peel(pygit2.Commit).tree_id:
                r.state_cleanup()
                raise GitError("The selected commit has no changes to revert on this branch.")
            return _commit_revert_result(r, str(commit.id), author)
        except (KeyError, ValueError, OSError, pygit2.GitError) as exc:
            raise GitError(f"Revert failed: {exc}") from exc


def complete_revert(
    repo: RepositoryManager | pygit2.Repository,
    sha: str,
    *,
    author: pygit2.Signature | None = None,
) -> CommitInfo:
    """Commit a resolved revert, verifying the operation still matches ``sha``."""
    with unwrap(repo) as r:
        if revert_head_oid(r) != sha:
            raise GitError("The revert operation changed; refresh the repository.")
        return _commit_revert_result(r, sha, author)


def abort_revert(repo: RepositoryManager | pygit2.Repository) -> None:
    """Abort a single in-progress revert, preserving unrelated local changes."""
    with unwrap(repo) as r:
        if not revert_head_oid(r):
            raise GitError("No revert in progress.")
        completed = _run_git_in_workdir(r, ["revert", "--abort"])
        if completed.returncode:
            raise GitError(f"Cannot abort revert: {completed.stderr.strip()}")
        try:
            r.index.read(force=True)
        except (OSError, pygit2.GitError) as exc:
            raise GitError(f"Cannot refresh index after aborting revert: {exc}") from exc


def drop_commit(
    repo: RepositoryManager | pygit2.Repository,
    sha: str,
) -> None:
    """Remove ``sha`` from the current branch's history.

    * ``sha`` is the branch tip → ``reset --hard`` to its parent.
      Requires a clean index/worktree: uncommitted changes would be
      destroyed by the hard reset, so :class:`DirtyWorkTreeError` is
      raised instead (dropping a commit and discarding local changes
      are separate, explicitly chosen actions).
    * Otherwise → ``git rebase --onto <sha>^ <sha>`` via the CLI (the
      plain rebase flattens merge commits between ``sha`` and HEAD —
      merge commits in between are not preserved).

    Merge commits and the root commit cannot be dropped. Detached HEAD
    is rejected up front (the rebase CLI would re-attach HEAD
    confusingly). A conflicting replay raises
    :class:`RebaseConflictError` — the caller resolves and continues
    via :func:`complete_rebase_continue` or aborts via
    :func:`abort_rebase`.
    """
    with unwrap(repo) as r:
        if r.head_is_unborn:
            raise GitError("Cannot drop a commit: HEAD is unborn.")
        if r.head_is_detached:
            raise GitError(
                "Cannot drop a commit in detached HEAD state. "
                "Switch to a branch first.",
            )
        try:
            commit = r.revparse_single(sha).peel(pygit2.Commit)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(f"Unknown revision: {sha!r}") from exc
        if len(commit.parent_ids) > 1:
            raise GitError("Cannot drop a merge commit.")
        if not commit.parent_ids:
            raise GitError("Cannot drop the root commit.")
        if r.head.target == commit.id:
            # ``reset --hard`` discards index *and* worktree changes
            # that are not part of the dropped commit.  Refuse while
            # the user has uncommitted work instead of silently
            # deleting it — dropping the tip and discarding local
            # changes are separate, explicitly chosen actions.
            ensure_safe_tree_update(r, str(commit.parent_ids[0]), f"drop {sha[:7]}")
            reset(r, str(commit.parent_ids[0]), mode="hard")
            return
        if not r.descendant_of(r.head.target, commit.id):
            raise GitError(
                f"Commit {sha[:7]} is not an ancestor of HEAD; "
                "only commits on the current branch can be dropped.",
            )
        full_sha = str(commit.id)
        completed = _run_git_in_workdir(
            r,
            ["rebase", "--onto", f"{full_sha}^", full_sha],
            timeout=300.0,
        )
    if completed.returncode != 0:
        if "conflict" in (completed.stderr + completed.stdout).lower():
            raise RebaseConflictError(
                f"Drop of {sha[:7]} stopped with conflicts. "
                "Resolve and run `git rebase --continue`.\n"
                f"{completed.stderr}",
            )
        raise GitError(
            f"Drop commit failed: "
            f"{completed.stderr.strip() or completed.stdout.strip()}",
        )


def edit_commit_message(
    repo: RepositoryManager | pygit2.Repository,
    sha: str,
    message: str,
) -> CommitInfo:
    """Rewrite the message of ``sha`` and return the new commit.

    * ``sha`` is the branch tip → pure-pygit2 amend: a new commit with
      the same tree/parents/authorship replaces the tip (the index and
      worktree are *not* touched, unlike ``git commit --amend``).
    * Otherwise → recreate the target and its descendants with mapped
      parent OIDs, preserving every tree and merge edge. Only the current
      branch ref moves; the index and worktree remain untouched.

    Detached HEAD is rejected up front.
    """
    if not message or not message.strip():
        raise GitError("Commit message must not be empty.")
    with unwrap(repo) as r:
        if r.head_is_unborn:
            raise GitError("Cannot edit a commit message: HEAD is unborn.")
        if r.head_is_detached:
            raise GitError(
                "Cannot edit a commit message in detached HEAD state. "
                "Switch to a branch first.",
            )
        try:
            commit = r.revparse_single(sha).peel(pygit2.Commit)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(f"Unknown revision: {sha!r}") from exc
        if r.head.target == commit.id:
            # ``create_commit("HEAD", ...)`` would trip libgit2's
            # fast-forward check (the old tip is not a parent of the
            # amended commit), so create the commit unattached and
            # move the branch ref explicitly.
            new_oid = r.create_commit(
                None,
                commit.author,
                _now_signature(),
                message,
                commit.tree_id,
                list(commit.parent_ids),
            )
            r.head.set_target(new_oid, "amend: rewrite commit message")
            return _to_commit_info(r[new_oid])
        if not r.descendant_of(r.head.target, commit.id):
            raise GitError(
                f"Commit {sha[:7]} is not an ancestor of HEAD; "
                "only commits on the current branch can be reworded.",
            )
        new_info = _reword_history(r, commit, message)
    return new_info


def _reword_history(
    r: pygit2.Repository,
    commit: pygit2.Commit,
    message: str,
) -> CommitInfo:
    """Rewrite a commit and its descendants, preserving the original DAG.

    The parent-before-child walk creates an explicit old/new OID map. Other
    branches and all trees stay unchanged, including manual merge resolutions.
    Ref movement happens only after every replacement commit has been written.
    """
    head = r.head
    original_head = head.target
    replacements: dict[pygit2.Oid, pygit2.Oid] = {}
    try:
        walk = r.walk(original_head, pygit2.GIT_SORT_TOPOLOGICAL | pygit2.GIT_SORT_REVERSE)
        for current in walk:
            parents = [replacements.get(parent, parent) for parent in current.parent_ids]
            if current.id != commit.id and parents == current.parent_ids:
                continue
            replacements[current.id] = r.create_commit(
                None, current.author, current.committer,
                message if current.id == commit.id else current.message,
                current.tree_id, parents,
            )
        if r.head.name != head.name or r.head.target != original_head:
            raise GitError("HEAD changed while rewriting history; the branch was not updated.")
        head.set_target(replacements[original_head], "reword: rewrite commit message")
        return _to_commit_info(r[replacements[commit.id]])
    except (KeyError, ValueError, pygit2.GitError) as exc:
        raise GitError(f"Cannot rewrite commit message: {exc}") from exc


def is_commit_pushed(
    repo: RepositoryManager | pygit2.Repository,
    sha: str,
) -> bool:
    """Return ``True`` when ``sha`` is reachable from any remote ref.

    Used by the UI to warn before history-rewriting operations (drop,
    reword, squash) on commits that were already published.
    """
    if isinstance(repo, RepositoryManager) and repo.cli:
        return bool(repo.cli.text("for-each-ref", "--count=1", "--format=%(refname)",
                                  f"--contains={repo.cli.resolve(sha)}", "refs/remotes"))
    with unwrap(repo) as r:
        try:
            commit = r.revparse_single(sha).peel(pygit2.Commit)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(f"Unknown revision: {sha!r}") from exc
        for name in r.listall_references():
            if not name.startswith("refs/remotes/"):
                continue
            tip = r.references[name].target
            if tip == commit.id or r.descendant_of(tip, commit.id):
                return True
    return False


def _name_rev(repo: pygit2.Repository, sha: str, refs: str) -> str | None:
    """``git name-rev --name-only`` of ``sha`` against ``refs``.

    Returns the raw name (with any ``~N`` / ``^N`` ancestry suffix) or
    ``None`` when no ref in the pattern contains the commit.
    """
    completed = _run_git_in_workdir(
        repo,
        ["name-rev", "--name-only", "--no-undefined", f"--refs={refs}", sha],
        timeout=10.0,
    )
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() or None


def branch_of_commit(
    repo: RepositoryManager | pygit2.Repository,
    sha: str,
) -> BranchAttribution | None:
    """Return the branch ``sha`` was developed on, or ``None``.

    "Developed on" = *first-parent lineage* semantics: a commit
    belongs to a branch when it sits on that branch's first-parent
    chain (committed there directly, or a merge/squash commit landing
    there).  ``git name-rev`` encodes exactly this in its suffix:
    ``main~10`` is on the chain, while ``main~78^2`` went through a
    merge's second parent (kilocode ``95d4ab67``: developed on
    ``feat/cli-assistant-links``, contained in ``origin/main`` only
    as ``~78^2``).

    The result's ``certain`` flag separates structural facts from
    heuristics:

    * ``certain=True`` — the commit lies on the returned branch's
      first-parent chain (tip or ``name~N``).  Caveat: commits that
      landed via a *fast-forward* merge are indistinguishable from
      direct commits — git records no authorship branch.
    * ``certain=False`` — the commit is reachable from the branch
      only through a merge (``^`` in the suffix); the nearest
      existing ref won, the true source branch may be gone.

    Priority: current branch → ``main``/``master`` (local, then
    ``origin/``) → nearest local branch → nearest remote-tracking
    branch.  Ancestry suffixes are stripped.  A few short-lived
    ``git`` spawns per call — clicking a commit must not walk every
    ref with ``descendant_of`` (that froze the UI on repos with
    hundreds of remote branches).
    """
    if isinstance(repo, RepositoryManager) and repo.cli:
        oid = repo.cli.resolve(sha)
        name = repo.cli.text("name-rev", "--name-only", "--refs=refs/heads/*", oid).strip()
        if name == "undefined":
            name = repo.cli.text("name-rev", "--name-only", "--refs=refs/remotes/*", oid).strip()
        if name == "undefined":
            return None
        branch = re.split(r"[~^]", name)[0].removeprefix("remotes/")
        return BranchAttribution(branch, "^" not in name)
    with unwrap(repo) as r:
        try:
            r.revparse_single(sha).peel(pygit2.Commit)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(f"Unknown revision: {sha!r}") from exc

        priority: list[tuple[str, str]] = []  # (full ref, display name)
        try:
            head_name = r.head.name
        except pygit2.GitError:
            head_name = ""
        if head_name.startswith("refs/heads/"):
            priority.append((head_name, head_name[len("refs/heads/"):]))
        for trunk in ("main", "master"):
            priority.append((f"refs/heads/{trunk}", trunk))
            priority.append((f"refs/remotes/origin/{trunk}", f"origin/{trunk}"))
        seen: set[str] = set()
        for ref, display in priority:
            if ref in seen:
                continue
            seen.add(ref)
            try:
                r.references[ref]
            except KeyError:
                continue
            # Cheap pre-filter: a trunk that does not contain the
            # commit at all can never name it (~20 ms vs ~150 ms for
            # a name-rev that comes back "undefined"). Batching this
            # via ``for-each-ref --contains`` was tried and reverted:
            # the walk over ~1100 refs costs ~140 ms — slower than the
            # two spawns the common case needs.
            contained = _run_git_in_workdir(
                r,
                ["merge-base", "--is-ancestor", sha, ref],
                timeout=10.0,
            )
            if contained.returncode != 0:
                continue
            name = _name_rev(r, sha, ref)
            # ``^`` in the suffix means the path left the first-parent
            # chain (through a merge's non-first parent) — the commit
            # was not developed on this branch.
            if name is not None and "^" not in name:
                return BranchAttribution(display, certain=True)

        for pattern in ("refs/heads/*", "refs/remotes/*"):
            name = _name_rev(r, sha, pattern)
            if name is None:
                continue
            # The nearest branch whose OWN first-parent chain carries
            # the commit (``feature`` / ``feature~3``) is a structural
            # answer; a ``^`` detour marks a reachability-only match.
            certain = "^" not in name
            # name-rev emits e.g. "topic~3^2" or "remotes/origin/topic".
            name = re.split(r"[~^]", name, maxsplit=1)[0]
            if name.startswith("remotes/"):
                name = name[len("remotes/"):]
            return BranchAttribution(name, certain)
    return None


def commit_file_diff_text(
    repo: RepositoryManager | pygit2.Repository,
    sha: str,
    path: str,
    context_lines: int = 3,
) -> str:
    """Return the unified diff for ``path`` in ``sha`` (vs its first parent).

    For a root commit (no parents) the diff is against the empty tree,
    so every file it introduces is reported as ``new file``.  Only the
    patch for ``path`` is materialized; unrelated deltas are inspected
    without loading their file contents.

    ``context_lines`` controls how many unchanged lines surround each
    change: ``3`` produces a compact review diff; a value large enough
    to span the whole file powers the *Full document* viewer mode.

    Runs happily on a worker thread as long as ``repo`` is a
    worker-owned :class:`RepositoryManager` — libgit2 repositories are
    not thread-safe.
    """
    context_lines = min(context_lines, MAX_PATCH_CONTEXT)
    if isinstance(repo, RepositoryManager) and repo.cli:
        return repo.cli.commit_diff(sha, [f"-U{context_lines}"], [path]).decode("utf-8", "replace")
    with unwrap(repo) as r:
        try:
            obj = r.revparse_single(sha).peel(pygit2.Commit)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(f"Unknown revision: {sha!r}") from exc
        if obj.parent_ids:
            try:
                parent_tree = obj.parents[0].tree
            except (KeyError, ValueError):
                parent_tree = r.TreeBuilder().write()
        else:
            parent_tree = r.TreeBuilder().write()
        try:
            diff = r.diff(parent_tree, obj.tree, context_lines=context_lines)
        except (pygit2.GitError, KeyError, ValueError) as exc:
            raise GitError(f"Failed to diff {sha!r}: {exc}") from exc
        return extract_file_patch(diff, path)


def squash_commits(
    repo: RepositoryManager | pygit2.Repository,
    shas: list[str],
    message: str,
) -> CommitInfo:
    """Squash a contiguous first-parent chain of commits into one.

    ``shas`` are ordered newest → oldest (graph order) and must form
    an unbroken chain: every commit's first parent is the next entry.
    Merge commits inside the range are rejected, and the oldest entry
    must have a parent (the squash base).

    * Range top == branch tip → a new commit is created directly from
      the *top commit's tree* with the range base as parent, and the
      branch ref is moved — the index and worktree are **not** touched,
      so unrelated staged/dirty changes the user had stay exactly as
      they were (and cannot leak into the squashed commit).
    * Otherwise → interactive rebase (``squash`` lines) via scripted
      editors; a conflicting replay raises
      :class:`RebaseConflictError`.

    Returns the resulting squashed commit.
    """
    if not message or not message.strip():
        raise GitError("Commit message must not be empty.")
    if len(shas) < 2:
        raise GitError("Squash requires at least two commits.")
    with unwrap(repo) as r:
        if r.head_is_unborn:
            raise GitError("Cannot squash commits: HEAD is unborn.")
        if r.head_is_detached:
            raise GitError(
                "Cannot squash commits in detached HEAD state. "
                "Switch to a branch first.",
            )
        commits: list[pygit2.Commit] = []
        for sha in shas:
            try:
                commits.append(r.revparse_single(sha).peel(pygit2.Commit))
            except (KeyError, pygit2.GitError, ValueError) as exc:
                raise InvalidRefError(f"Unknown revision: {sha!r}") from exc
        for i, commit in enumerate(commits):
            if len(commit.parent_ids) > 1:
                raise GitError(
                    f"Cannot squash merge commit {str(commit.id)[:7]}.",
                )
            if i + 1 < len(commits):
                nxt = commits[i + 1]
                if not commit.parent_ids or commit.parent_ids[0] != nxt.id:
                    raise GitError(
                        "Selected commits do not form a contiguous chain.",
                    )
        oldest = commits[-1]
        if not oldest.parent_ids:
            raise GitError("Cannot squash the root commit.")
        if (
            r.head.target != commits[0].id
            and not r.descendant_of(r.head.target, commits[0].id)
        ):
            raise GitError(
                "Selected commits are not ancestors of HEAD; "
                "only commits on the current branch can be squashed.",
            )
        base_sha = str(oldest.parent_ids[0])
        if r.head.target == commits[0].id:
            # Build the squashed commit from the *top commit's tree*
            # and move the branch ref only.  The previous
            # ``reset --soft`` + commit-from-index approach silently
            # included unrelated staged changes the user happened to
            # have in the index — changes that belong to none of the
            # selected commits.  Creating the commit unattached keeps
            # the user's index and worktree byte-identical: their
            # staged files stay staged, their dirty files stay dirty.
            top = commits[0]
            new_oid = r.create_commit(
                None,
                oldest.author,
                _now_signature(),
                message,
                top.tree_id,
                [oldest.parent_ids[0]],
            )
            r.head.set_target(new_oid, "squash: collapse tip range")
            return _to_commit_info(r[new_oid])
        new_oid = _squash_via_interactive_rebase(
            r,
            [str(c.id) for c in reversed(commits)],
            base_sha,
            message,
        )
        return _to_commit_info(r[new_oid])


def _squash_via_interactive_rebase(
    r: pygit2.Repository,
    range_shas_oldest_first: list[str],
    base_sha: str,
    message: str,
) -> pygit2.Oid:
    """Squash ``range_shas_oldest_first`` via ``git rebase -i``.

    ``GIT_SEQUENCE_EDITOR`` keeps the oldest range commit as ``pick``
    and marks the rest ``squash``; ``GIT_EDITOR`` replaces the
    combined squash message with ``message``. Helper scripts and the
    message payload live in a temp dir (no shell quoting). Returns
    the OID of the squashed commit (the new head of the replayed
    range — found by walking back from the new HEAD by the number of
    commits that followed the range).
    """
    import sys
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="git_py_squash_"))
    try:
        seq_script = tmp / "seq_editor.py"
        seq_script.write_text(
            "import sys\n"
            f"oldest = {range_shas_oldest_first[0]!r}\n"
            f"range_shas = {range_shas_oldest_first!r}\n"
            "path = sys.argv[1]\n"
            "with open(path, encoding='utf-8') as fh:\n"
            "    lines = fh.readlines()\n"
            "with open(path, 'w', encoding='utf-8') as fh:\n"
            "    for line in lines:\n"
            "        parts = line.split()\n"
            "        if len(parts) >= 2 and parts[0] == 'pick':\n"
            "            for full in range_shas:\n"
            "                if full.startswith(parts[1]) and full != oldest:\n"
            "                    line = line.replace('pick', 'squash', 1)\n"
            "                    break\n"
            "        fh.write(line)\n",
            encoding="utf-8",
        )
        msg_file = tmp / "message.txt"
        msg_file.write_text(message, encoding="utf-8")
        msg_script = tmp / "msg_editor.py"
        msg_script.write_text(
            "import shutil\n"
            "import sys\n"
            f"shutil.copyfile({str(msg_file)!r}, sys.argv[1])\n",
            encoding="utf-8",
        )
        python = sys.executable or "python"
        env = {
            **os.environ,
            "GIT_SEQUENCE_EDITOR": f'"{python}" "{seq_script}"',
            "GIT_EDITOR": f'"{python}" "{msg_script}"',
        }
        completed = _run_git_in_workdir(
            r,
            ["rebase", "-i", base_sha],
            timeout=300.0,
            env=env,
        )
        if completed.returncode != 0:
            if "conflict" in (completed.stderr + completed.stdout).lower():
                raise RebaseConflictError(
                    "Squash stopped with conflicts. "
                    "Resolve and run `git rebase --continue`.\n"
                    f"{completed.stderr}",
                )
            raise GitError(
                f"Squash failed: "
                f"{completed.stderr.strip() or completed.stdout.strip()}",
            )
        # The squashed commit is the first commit on the rebased base
        # (the range always starts at the base): walk to the child of
        # the base along first parents.
        tip = r[r.head.target]
        chain = [tip]
        while chain[-1].parent_ids and str(chain[-1].parent_ids[0]) != base_sha:
            chain.append(r[chain[-1].parent_ids[0]])
        if str(chain[-1].parent_ids[0] if chain[-1].parent_ids else "") != base_sha:
            raise GitError("Squash result sanity check failed: base not found.")
        return chain[-1].id
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def snapshot_index_entry(
    repo: RepositoryManager | pygit2.Repository,
    path: str,
) -> tuple[str, int] | None:
    """Return the index OID and mode for ``path``, or ``None`` when absent."""
    with unwrap(repo) as r:
        try:
            entry = r.index[path]
        except KeyError:
            return None
        return str(entry.id), int(entry.mode)


def restore_index_entry(
    repo: RepositoryManager | pygit2.Repository,
    path: str,
    snapshot: tuple[str, int] | None,
) -> None:
    """Restore one index entry from :func:`snapshot_index_entry`."""
    with unwrap(repo) as r:
        try:
            if snapshot is None:
                if path in r.index:
                    r.index.remove(path)
            else:
                oid, mode = snapshot
                entry = pygit2.IndexEntry(
                    path,
                    pygit2.Oid(hex=oid),
                    pygit2.enums.FileMode(mode),
                )
                r.index.add(entry)
            r.index.write()
        except (pygit2.GitError, KeyError, ValueError, OSError) as exc:
            raise GitError(f"Failed to restore index entry for {path!r}: {exc}") from exc


def stage_diff_line(
    repo: RepositoryManager | pygit2.Repository,
    path: str,
    line: ParsedDiffLine,
) -> None:
    """Apply one HEAD-to-worktree diff row to the index."""
    _apply_diff_line(repo, path, line, unstage=False)


def unstage_diff_line(
    repo: RepositoryManager | pygit2.Repository,
    path: str,
    line: ParsedDiffLine,
) -> None:
    """Reverse one HEAD-to-index diff row in the index."""
    _apply_diff_line(repo, path, line, unstage=True)


def _apply_diff_line(
    repo: RepositoryManager | pygit2.Repository,
    path: str,
    line: ParsedDiffLine,
    *,
    unstage: bool,
) -> None:
    if line.line_type not in (DiffLineType.ADDITION, DiffLineType.DELETION):
        raise GitError("Only added or deleted diff lines can be staged individually.")
    with unwrap(repo) as r:
        if r.is_bare:
            raise GitError("Cannot stage individual lines in a bare repository.")
        if r.head_is_unborn:
            raise GitError("Cannot stage individual lines before the first commit.")
        status = r.status().get(path, pygit2.GIT_STATUS_CURRENT)
        required = (
            pygit2.GIT_STATUS_INDEX_MODIFIED
            if unstage
            else pygit2.GIT_STATUS_WT_MODIFIED
        )
        if not status & required:
            side = "staged" if unstage else "unstaged"
            raise GitError(f"{path!r} has no {side} text modification for this line.")
        try:
            index_entry = r.index[path]
            staged_patch = _patch_text_for_path(
                r.diff("HEAD", cached=True, context_lines=3),
                path,
            )
            staged_lines = parse_diff_lines(staged_patch)
            source_patch = (
                staged_patch
                if unstage
                else _patch_text_for_path(r.diff("HEAD", context_lines=3), path)
            )
            source_lines = parse_diff_lines(source_patch)
            if unstage:
                if line not in source_lines:
                    raise GitError(f"The diff for {path!r} changed; select the line again.")
            else:
                resolved_line = (
                    line
                    if line in source_lines
                    else _resolve_stage_source_line(
                        r,
                        path,
                        line,
                        staged_patch,
                        source_patch,
                    )
                )
                if resolved_line is None:
                    raise GitError(f"The diff for {path!r} changed; select the line again.")
                line = resolved_line
            if not unstage:
                staged_counts = Counter(
                    diff_line_action_key(item)
                    for item in staged_lines
                    if item.line_type in (DiffLineType.ADDITION, DiffLineType.DELETION)
                )
                source_counts = Counter(
                    diff_line_action_key(item)
                    for item in source_lines
                    if item.line_type in (DiffLineType.ADDITION, DiffLineType.DELETION)
                )
                key = diff_line_action_key(line)
                if staged_counts[key] >= source_counts[key]:
                    raise GitError("The selected diff line is already staged.")
            index_data = r[index_entry.id].data
            head_data = r.revparse_single(f"HEAD:{path}").data
            worktree_oid = r.create_blob_fromworkdir(path)
            worktree_data = r[worktree_oid].data
            index_lines = index_data.splitlines(keepends=True)
            head_lines = head_data.splitlines(keepends=True)
            worktree_lines = worktree_data.splitlines(keepends=True)
            if unstage:
                _unstage_line_content(index_lines, head_lines, line)
            else:
                _stage_line_content(
                    index_lines,
                    head_lines,
                    worktree_lines,
                    staged_lines,
                    line,
                )
            blob_oid = r.create_blob(b"".join(index_lines))
            r.index.add(pygit2.IndexEntry(path, blob_oid, index_entry.mode))
            r.index.write()
        except GitError:
            raise
        except (pygit2.GitError, KeyError, ValueError, IndexError, OSError) as exc:
            verb = "unstage" if unstage else "stage"
            raise GitError(f"Failed to {verb} line in {path!r}: {exc}") from exc


def _resolve_stage_source_line(
    repo: pygit2.Repository,
    path: str,
    line: ParsedDiffLine,
    staged_patch: str,
    source_patch: str,
) -> ParsedDiffLine | None:
    resolved = _resolve_filtered_diff_line(line, source_patch, staged_patch)
    if resolved is not None:
        return resolved
    full_source_patch = _patch_text_for_path(
        repo.diff("HEAD", context_lines=MAX_PATCH_CONTEXT),
        path,
    )
    return _resolve_filtered_diff_line(line, full_source_patch, staged_patch)


def _resolve_filtered_diff_line(
    line: ParsedDiffLine,
    source_patch: str,
    staged_patch: str,
) -> ParsedDiffLine | None:
    filtered_text, source_line_info = filter_staged_diff_lines(
        source_patch,
        staged_patch,
    )
    visible_line_info = parse_diff_lines(filtered_text)
    for visible, source in zip(visible_line_info, source_line_info, strict=True):
        if visible == line:
            return source
    return None


def _stage_line_content(
    index_lines: list[bytes],
    head_lines: list[bytes],
    worktree_lines: list[bytes],
    staged_lines: list[ParsedDiffLine],
    line: ParsedDiffLine,
) -> None:
    additions = [
        item
        for item in staged_lines
        if item.line_type == DiffLineType.ADDITION
        and item.old_line_number is not None
    ]
    deletions = [
        item
        for item in staged_lines
        if item.line_type == DiffLineType.DELETION
        and item.old_line_number is not None
    ]
    if line.line_type == DiffLineType.ADDITION:
        if line.old_line_number is None:
            raise GitError("The selected diff line has no insertion position.")
        source = _existing_line(worktree_lines, line.new_line_number)
        offset = line.old_line_number - 1
        offset += sum(
            1 for item in additions
            if item.old_line_number <= line.old_line_number
        )
        offset -= sum(
            1 for item in deletions
            if item.old_line_number < line.old_line_number
        )
        index_lines.insert(_validated_insertion_offset(index_lines, offset), source)
        return
    if line.old_line_number is None:
        raise GitError("The selected diff line has no source position.")
    source = _existing_line(head_lines, line.old_line_number)
    offset = line.old_line_number - 1
    offset += sum(
        1 for item in additions
        if item.old_line_number <= line.old_line_number
    )
    offset -= sum(
        1 for item in deletions
        if item.old_line_number < line.old_line_number
    )
    offset = _validated_existing_offset(index_lines, offset)
    if index_lines[offset] != source:
        raise GitError("The selected diff line no longer maps to the index content.")
    index_lines.pop(offset)


def _unstage_line_content(
    index_lines: list[bytes],
    head_lines: list[bytes],
    line: ParsedDiffLine,
) -> None:
    if line.line_type == DiffLineType.ADDITION:
        index_lines.pop(_existing_offset(index_lines, line.new_line_number))
        return
    source = _existing_line(head_lines, line.old_line_number)
    index_lines.insert(_insertion_offset(index_lines, line.new_line_number), source)


def _validated_existing_offset(lines: list[bytes], offset: int) -> int:
    if offset < 0 or offset >= len(lines):
        raise GitError("The selected diff line no longer maps to the file content.")
    return offset


def _validated_insertion_offset(lines: list[bytes], offset: int) -> int:
    if offset < 0 or offset > len(lines):
        raise GitError("The selected diff line no longer maps to the file content.")
    return offset


def _existing_line(lines: list[bytes], line_number: int | None) -> bytes:
    return lines[_existing_offset(lines, line_number)]


def _existing_offset(lines: list[bytes], line_number: int | None) -> int:
    if line_number is None or line_number < 1 or line_number > len(lines):
        raise GitError("The selected diff line no longer maps to the file content.")
    return line_number - 1


def _insertion_offset(lines: list[bytes], line_number: int | None) -> int:
    if line_number is None:
        raise GitError("The selected diff line has no insertion position.")
    offset = max(0, line_number - 1)
    if offset > len(lines):
        raise GitError("The selected diff line no longer maps to the file content.")
    return offset


def _patch_text_for_path(diff: pygit2.Diff, path: str) -> str:
    pieces: list[str] = []
    for patch in diff:
        delta = patch.delta
        normalized_path = path.casefold() if os.name == "nt" else path
        if (
            (delta.new_file.path or "").casefold() == normalized_path
            or (delta.old_file.path or "").casefold() == normalized_path
        ):
            pieces.append(patch.text or "")
    return "".join(pieces)


def unstage_changes(
    repo: RepositoryManager | pygit2.Repository,
    path: str,
) -> None:
    """Reset the index entry for ``path`` to match ``HEAD`` (``git reset HEAD -- <path>``).

    libgit2's :meth:`pygit2.Index.remove` drops a path from the index
    without restoring the ``HEAD`` entry, so a previously-modified
    file becomes "intent-to-delete" (``INDEX_DELETED``) — the opposite
    of what the UI wants. We shell out to ``git reset`` because
    pygit2 1.x has no high-level per-path "reset to HEAD" primitive.

    For files staged for deletion (``INDEX_DELETED`` — in HEAD but not
    in index) the function restores the HEAD entry back into the index,
    moving the file back to the unstaged list.

    On an unborn HEAD (or when the path is not in HEAD at all), the
    call is a no-op so callers can blindly "unstage" anything.
    """
    if isinstance(repo, RepositoryManager) and repo.cli:
        repo.cli.git("reset", "--", path)
        return
    with unwrap(repo) as r:
        if path in r.index:
            if r.head_is_unborn:
                # No HEAD to reset to; just drop the staged entry.
                r.index.remove(path)
                r.index.write()
                return
        else:
            # Path is not in the index — could be INDEX_DELETED
            # (staged for deletion, in HEAD but not in index).
            if r.head_is_unborn:
                return  # No HEAD to restore from.
            try:
                r.revparse_single(f"HEAD:{path}")
            except (KeyError, pygit2.GitError, ValueError):
                return  # Not in HEAD either — nothing to unstage.
        workdir = r.workdir
    if workdir is None:
        raise GitError("Cannot unstage in a bare repository.")
    completed = _run_git_in_workdir(r, ["reset", "HEAD", "--", path], timeout=30.0)
    if completed.returncode != 0:
        raise GitError(
            f"Failed to unstage {path!r}: "
            f"{completed.stderr.strip() or completed.stdout.strip()}",
        )


def reset(
    repo: RepositoryManager | pygit2.Repository,
    target: str,
    mode: str = "mixed",
) -> None:
    """Reset ``HEAD`` to ``target``.

    ``mode`` is one of ``"soft"`` (move HEAD only), ``"mixed"`` (HEAD +
    index, default), ``"hard"`` (HEAD + index + worktree).
    """
    modes = {
        "soft": pygit2.GIT_RESET_SOFT,
        "mixed": pygit2.GIT_RESET_MIXED,
        "hard": pygit2.GIT_RESET_HARD,
    }
    if mode not in modes:
        raise GitError(f"Invalid reset mode: {mode!r}. Use one of {sorted(modes)}.")
    if isinstance(repo, RepositoryManager) and repo.cli:
        if mode == "soft":
            # Undo of a non-hook commit must also skip reference-transaction.
            with TemporaryDirectory() as empty:
                repo.cli.git(
                    "-c", f"core.hooksPath={Path(empty).as_posix()}", "reset", "--soft",
                    repo.cli.resolve(target), "--",
                )
        else:
            repo.cli.git("reset", f"--{mode}", repo.cli.resolve(target), "--")
        return
    with unwrap(repo) as r:
        try:
            commit = r.revparse_single(target).peel(pygit2.Commit)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(f"Unknown target: {target!r}") from exc
        try:
            r.reset(commit.id, modes[mode])
        except pygit2.GitError as exc:
            raise GitError(f"Reset failed: {exc}") from exc


# ----- stash ----------------------------------------------------------------


def _stash_ref_oid(repo: pygit2.Repository) -> str | None:
    """Read the stash tip; distinguish a missing stash from an unreadable ref."""
    try:
        return str(repo.lookup_reference("refs/stash").resolve().target)
    except KeyError:
        return None
    except (pygit2.GitError, ValueError) as exc:
        raise GitError(f"Stash lookup failed: {exc}") from exc


def _file_lock_details(details: str) -> tuple[str | None, bool, bool]:
    """Extract libgit2's path and recognize a sharing/locking violation.

    pygit2 exposes libgit2 filesystem errors as text, without WinError codes.
    Match the OS descriptions for codes 32/33 in the current Windows language,
    as well as English/Russian diagnostics. Access denied alone is not a lock.
    """
    match = re.search(r"could not (rmdir|remove|unlink|open) '(.+)': (.*)", details, re.S)
    path = match[2] if match else None
    reason = (match[3] if match else details).casefold()
    markers = [
        "being used by another process",
        "another process has locked",
        "занят другим процессом",
        "другой процесс заблокировал",
        "sharing violation",
    ]
    if os.name == "nt":
        import ctypes

        markers.extend(ctypes.FormatError(code).strip().casefold() for code in (32, 33))
    locked = any(marker and marker in reason for marker in markers)
    return path, bool(match and match[1] == "rmdir"), locked


def _stash_save_error(
    repo: pygit2.Repository, previous_oid: str | None, details: str,
) -> StashSaveError:
    try:
        current_oid = _stash_ref_oid(repo)
    except GitError:
        # If verification fails, retain the original error and do not claim
        # that an archive has been created.
        current_oid = None
    saved_oid = current_oid if current_oid != previous_oid else None
    path, is_directory, locked = _file_lock_details(details)
    if saved_oid:
        message = (
            f"Stash {saved_oid[:12]} сохранён, но очистка рабочей папки не завершена.\n"
            "Часть изменений осталась в Uncommitted Changes."
        )
    else:
        message = "Не удалось завершить создание stash."
    if locked:
        subject = "Папка занята" if is_directory else "Файл занят" if path else "Путь занят"
        message += f"\n\n{subject} другим процессом."
        if path:
            message += f"\n{path}"
        message += (
            "\n\nЗакройте использующую этот путь программу или перейдите из этой папки "
            "в терминале. Затем проверьте оставшиеся изменения."
        )
    else:
        message += f"\n\nПричина: {details}"
    return StashSaveError(
        message, details=details, saved_oid=saved_oid, blocked_path=path, is_locked=locked,
    )


def stash_push(
    repo: RepositoryManager | pygit2.Repository,
    message: str = "WIP",
    include_untracked: bool = True,
    paths: list[str] | None = None,
) -> str | None:
    """Stash uncommitted changes; returns the stash OID, or ``None`` if there was nothing to stash.

    ``include_untracked`` defaults to ``True``; pass ``False`` to save
    only tracked-file changes. Neither setting keeps staged changes in place.
    ``StashSaveError.saved_oid`` reports a stash saved before cleanup failed.

    ``paths`` is an optional whitelist of working-tree paths to stash.
    When supplied, the list is passed to :meth:`pygit2.Repository.stash` as
    ``paths=``. The exact path-filtering and worktree reset semantics are
    therefore those of the installed pygit2 version.
    """
    with unwrap(repo) as r:
        previous_oid = _stash_ref_oid(r)
        try:
            oid = r.stash(
                _now_signature(),
                message,
                include_untracked=include_untracked,
                paths=paths,
            )
        except (pygit2.GitError, KeyError) as exc:
            msg = str(exc).lower()
            if "nothing to stash" in msg:
                return None
            raise _stash_save_error(r, previous_oid, str(exc)) from exc
    return str(oid) if oid else None


def stash_push_staged(
    repo: RepositoryManager | pygit2.Repository,
    message: str = "WIP staged",
) -> str | None:
    """Stash only the *staged* (index) changes, leaving the worktree alone.

    Implemented via the ``git stash push -- <path>`` CLI because
    :meth:`pygit2.Repository.stash` with ``paths=`` reverts *all*
    worktree changes (not just the listed paths) — it does not match
    the modern ``git stash push`` semantics, which only touches the
    listed paths and leaves the rest of the worktree intact.

    Returns ``None`` when there are no staged changes to stash (the
    CLI prints a "No local changes to save" message, which we
    detect). The CLI's stderr is surfaced as a :class:`GitError` on
    any other failure.
    """
    with unwrap(repo) as r:
        staged_paths: list[str] = []
        for path, flag in r.status().items():
            if flag & _STAGED_FLAGS:
                staged_paths.append(path)
        if not staged_paths:
            return None
        workdir = r.workdir
        if workdir is None:
            raise GitError("Cannot stash in a bare repository.")
        previous_oid = _stash_ref_oid(r)
    args = ["stash", "push", "-m", message, "--"] + staged_paths
    completed = _run_git_in_workdir(r, args, timeout=30.0)
    if completed.returncode != 0:
        stderr = (completed.stderr or completed.stdout or "").strip()
        if "no local changes to save" in stderr.lower():
            return None
        raise _stash_save_error(r, previous_oid, stderr) from None
    return stash_oid_at(repo, 0)


# Bitmask of pygit2 status flags that mean "the change is already
# recorded in the index" (i.e. would be picked up by the next commit).
# Kept module-private — callers that need a similar set should use
# :class:`src.viewmodels.commit_panel_viewmodel.CommitPanelViewModel`'s
# staged-files view instead of duplicating the bitmask.
_STAGED_FLAGS = (
    pygit2.GIT_STATUS_INDEX_NEW
    | pygit2.GIT_STATUS_INDEX_MODIFIED
    | pygit2.GIT_STATUS_INDEX_DELETED
    | pygit2.GIT_STATUS_INDEX_RENAMED
    | pygit2.GIT_STATUS_INDEX_TYPECHANGE
)


def stash_pop(
    repo: RepositoryManager | pygit2.Repository,
    index: int = 0,
) -> None:
    """Apply and drop the stash at ``index`` (0 is the most recent)."""
    with unwrap(repo) as r:
        try:
            r.stash_pop(index)
        except (pygit2.GitError, KeyError) as exc:
            conflicts = _collect_conflicts(r)
            if conflicts:
                raise MergeConflictError(
                    "Stash pop produced conflicts.",
                    conflicting_paths=conflicts,
                ) from exc
            raise GitError(f"Stash pop failed: {exc}") from exc


def stash_apply(
    repo: RepositoryManager | pygit2.Repository,
    index: int = 0,
) -> None:
    """Apply the stash at ``index`` without removing it from the stash list.

    Mirrors :func:`stash_pop` for the conflict path — :class:`MergeConflictError`
    is raised when the application left conflicts in the index.
    """
    with unwrap(repo) as r:
        try:
            r.stash_apply(index)
        except (pygit2.GitError, KeyError) as exc:
            conflicts = _collect_conflicts(r)
            if conflicts:
                raise MergeConflictError(
                    "Stash apply produced conflicts.",
                    conflicting_paths=conflicts,
                ) from exc
            raise GitError(f"Stash apply failed: {exc}") from exc


def stash_drop(
    repo: RepositoryManager | pygit2.Repository,
    index: int = 0,
) -> None:
    """Remove the stash at ``index`` from the stash list (commit object is kept)."""
    with unwrap(repo) as r:
        try:
            r.stash_drop(index)
        except (pygit2.GitError, KeyError) as exc:
            raise GitError(f"Stash drop failed: {exc}") from exc


def stash_oid_at(
    repo: RepositoryManager | pygit2.Repository,
    index: int,
) -> str | None:
    """Return the OID of the stash commit at ``index`` (0 is most recent).

    Returns ``None`` if the index is out of range. The OID is needed by
    :func:`restore_stash` to put a dropped stash back: ``git stash store``
    requires the original commit SHA, not just the message.
    """
    with unwrap(repo) as r:
        try:
            for idx, entry in enumerate(r.listall_stashes()):
                if idx == index:
                    sha = entry.commit_id if hasattr(entry, "commit_id") else entry
                    return str(sha)
        except (pygit2.GitError, KeyError) as exc:
            raise GitError(f"Stash lookup failed: {exc}") from exc
    return None


def find_stash_index_by_oid(
    repo: RepositoryManager | pygit2.Repository,
    oid: str,
) -> int | None:
    """Return the current stash-list index for ``oid``, or ``None`` if absent."""
    wanted = oid.lower()
    with unwrap(repo) as r:
        try:
            for index, entry in enumerate(r.listall_stashes()):
                entry_oid = entry.commit_id if hasattr(entry, "commit_id") else entry
                if str(entry_oid).lower() == wanted:
                    return index
        except (pygit2.GitError, KeyError) as exc:
            raise GitError(f"Stash lookup failed: {exc}") from exc
    return None


def snapshot_stash_apply_state(
    repo: RepositoryManager | pygit2.Repository,
    index: int,
) -> tuple[dict[str, bytes], set[str], dict[str, str]]:
    """Capture worktree and index paths that applying a stash may change.

    The returned tuple contains existing worktree file contents, paths that
    are currently absent, and serialised index entries. Limiting the
    snapshot to paths represented by the stash is important: undoing an
    apply must not overwrite unrelated dirty files that existed beforehand.
    An empty index-entry string records that a path was absent from the
    pre-apply index.
    """
    with unwrap(repo) as r:
        workdir = r.workdir
        if workdir is None:
            raise GitError("Cannot apply a stash in a bare repository.")
        try:
            oid = stash_oid_at(r, index)
            if oid is None:
                raise GitError(f"Stash apply failed: stash index {index} was not found.")
            stash_commit = r[pygit2.Oid(hex=oid)].peel(pygit2.Commit)
            if not stash_commit.parents:
                raise GitError(f"Stash apply failed: {oid} is not a valid stash commit.")

            paths: set[str] = set()
            for patch in r.diff(stash_commit.parents[0].tree, stash_commit.tree):
                old_path = patch.delta.old_file.path
                new_path = patch.delta.new_file.path
                if old_path:
                    paths.add(old_path)
                if new_path:
                    paths.add(new_path)

            # The stash's second parent is the pre-stash index. Include
            # those paths as well: staged-only changes can be identical in
            # the base-to-worktree diff and would otherwise be missed.
            if len(stash_commit.parents) >= 2:
                for patch in r.diff(
                    stash_commit.parents[0].tree,
                    stash_commit.parents[1].tree,
                ):
                    old_path = patch.delta.old_file.path
                    new_path = patch.delta.new_file.path
                    if old_path:
                        paths.add(old_path)
                    if new_path:
                        paths.add(new_path)

            # A stash made with include_untracked=True stores untracked files
            # in the third parent rather than in the stash commit's own tree.
            if len(stash_commit.parents) >= 3:
                _collect_tree_paths(r, stash_commit.parents[2].tree, paths)

            root = Path(workdir)
            path_contents: dict[str, bytes] = {}
            missing_paths: set[str] = set()
            index_entries: dict[str, str] = {}
            r.index.read(force=True)
            for path in paths:
                full_path = root / path
                if full_path.exists() or full_path.is_symlink():
                    path_contents[path] = full_path.read_bytes()
                else:
                    missing_paths.add(path)
                try:
                    entry = r.index[path]
                except KeyError:
                    index_entries[path] = ""
                else:
                    index_entries[path] = f"{entry.id}:{int(entry.mode)}"
        except GitError:
            raise
        except (pygit2.GitError, KeyError, ValueError, OSError) as exc:
            raise GitError(f"Failed to snapshot stash apply state: {exc}") from exc
    return path_contents, missing_paths, index_entries


def _collect_tree_paths(
    repo: pygit2.Repository,
    tree: pygit2.Tree,
    paths: set[str],
    prefix: str = "",
) -> None:
    """Add every non-tree path below ``tree`` to ``paths``."""
    for entry in tree:
        path = f"{prefix}/{entry.name}" if prefix else entry.name
        obj = repo[entry.id]
        if isinstance(obj, pygit2.Tree):
            _collect_tree_paths(repo, obj, paths, path)
        else:
            paths.add(path)


def restore_stash_apply_state(
    repo: RepositoryManager | pygit2.Repository,
    path_contents: dict[str, bytes],
    missing_paths: set[str],
    index_entries: dict[str, str],
) -> None:
    """Restore a snapshot returned by :func:`snapshot_stash_apply_state`."""
    with unwrap(repo) as r:
        workdir = r.workdir
        if workdir is None:
            raise GitError("Cannot restore stash state in a bare repository.")
        root = Path(workdir)
        try:
            for path, content in path_contents.items():
                full_path = root / path
                if full_path.is_dir() and not full_path.is_symlink():
                    raise GitError(
                        f"Cannot restore {path!r}: a directory now exists at that path."
                    )
                if full_path.is_symlink():
                    full_path.unlink()
                full_path.parent.mkdir(parents=True, exist_ok=True)
                full_path.write_bytes(content)

            for path in missing_paths:
                full_path = root / path
                if full_path.is_dir() and not full_path.is_symlink():
                    raise GitError(
                        f"Cannot remove applied path {path!r}: it is now a directory."
                    )
                if full_path.exists() or full_path.is_symlink():
                    full_path.unlink()

            r.index.read(force=True)
            for path, serialised_entry in index_entries.items():
                if not serialised_entry:
                    if path in r.index:
                        r.index.remove(path)
                    continue
                oid, mode = serialised_entry.rsplit(":", 1)
                r.index.add(
                    pygit2.IndexEntry(
                        path,
                        pygit2.Oid(hex=oid),
                        pygit2.enums.FileMode(int(mode)),
                    )
                )
            r.index.write()
        except GitError:
            raise
        except (pygit2.GitError, KeyError, ValueError, OSError) as exc:
            raise GitError(f"Failed to restore pre-stash worktree state: {exc}") from exc


def restore_stash(
    repo: RepositoryManager | pygit2.Repository,
    sha: str,
    message: str = "WIP (restored)",
) -> None:
    """Restore a previously-dropped stash via ``git stash store``.

    pygit2 has no public API to recreate a stash entry from an existing
    commit — ``git stash`` only ever creates a *new* entry from the
    current worktree. The portable escape hatch is the low-level
    ``git stash store`` plumbing command, which writes a stash ref
    pointing at an existing commit object. We shell out to the
    ``git`` CLI for this, matching the pattern in
    :func:`_fetch_via_cli` / :func:`_push_via_cli`.

    The command raises :class:`GitNotInstalledError` when ``git`` is
    missing and :class:`GitError` on any other failure.
    """
    with unwrap(repo) as r:
        workdir = r.workdir
    if workdir is None:
        raise GitError("Cannot restore stash in a bare repository.")
    git = shutil.which("git")
    if git is None:
        raise GitNotInstalledError("`git` CLI is not in PATH; stash restore requires it.")
    try:
        completed = subprocess.run(
            [git, "stash", "store", "-m", message, sha],
            cwd=workdir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=30.0,
        )
        _refresh_index(r)
    except subprocess.TimeoutExpired as exc:
        raise GitError(
            "git stash store timed out after 30s",
        ) from exc
    except OSError as exc:
        raise GitError(f"Failed to spawn git: {exc}") from exc
    if completed.returncode != 0:
        stderr = (completed.stderr or completed.stdout or "").strip()
        raise GitError(f"git stash store failed: {stderr}")


# ----- remotes: push / pull / fetch ----------------------------------------


def _wrap_remote_error(url: str, exc: pygit2.GitError) -> GitError:
    msg = str(exc).lower()
    if "auth" in msg or "credential" in msg:
        return AuthError(f"Authentication failed for {url}: {exc}")
    if "could not resolve" in msg or "network" in msg or "timed out" in msg or "tls" in msg:
        return NetworkError(f"Network error contacting {url}: {exc}")
    return GitError(f"Remote operation against {url} failed: {exc}")


# SCP-style ``user@host:path`` URLs (the common GitHub / GitLab SSH
# form, e.g. ``git@github.com:foo/bar.git``). We use this regex rather
# than ``urlsplit`` because the colon is not a port separator here.
_SCP_URL_RE = re.compile(r"^[\w.-]+@[\w.-]+:")
# ``ssh://...`` and ``git+ssh://...`` are the URL-style forms.
_SSH_SCHEME_RE = re.compile(r"^(ssh|git\+ssh)://", re.IGNORECASE)


def _extract_repo_name(url: str) -> str | None:
    """Extract the repository directory name from a Git URL.

    Supports:
    - SCP-style: ``git@host:path/repo.git`` → ``repo``
    - SSH URL: ``ssh://git@host/path/repo.git`` → ``repo``
    - HTTPS URL: ``https://host/path/repo.git`` → ``repo``
    - Without ``.git`` suffix: ``https://host/path/repo`` → ``repo``

    Returns ``None`` if the URL cannot be parsed.
    """
    if not url:
        return None
    # SCP-style: everything after the first colon is the path.
    m = _SCP_URL_RE.match(url)
    if m:
        path_part = url[m.end():]
    else:
        # URL-style: take everything after the host.
        # urlsplit handles ssh://, https://, git://, file://.
        from urllib.parse import urlsplit
        try:
            parts = urlsplit(url)
        except ValueError:
            return None
        if not parts.scheme:
            return None
        path_part = parts.path
    if not path_part:
        return None
    # Strip leading slashes and split.
    segments = [s for s in path_part.split("/") if s]
    if not segments:
        return None
    last = segments[-1]
    # Remove ``.git`` suffix if present.
    if last.endswith(".git"):
        last = last[:-4]
    return last or None


def _url_needs_cli_fallback(url: str) -> bool:
    """Return ``True`` if ``url`` is an SSH URL pygit2 may not handle.

    pygit2 is built on libgit2; the prebuilt Windows wheel ships
    **without libssh2 support**, so any SSH URL surfaces as
    ``unsupported URL protocol``. The system ``git`` CLI uses the
    user's own SSH client (OpenSSH on PATH, ``~/.ssh/config``,
    ``SSH_AUTH_SOCK``) which works out of the box. We detect the
    common SSH forms and route those through the CLI; HTTPS URLs
    still go through pygit2 and benefit from its in-process transport.
    """
    if not url:
        return False
    return bool(_SCP_URL_RE.match(url) or _SSH_SCHEME_RE.match(url))


def _ssh_environment(ssh_key_path: str | None) -> dict[str, str] | None:
    """Use the selected identity while retaining the system Git/SSH environment."""
    if not ssh_key_path:
        return None
    key = Path(ssh_key_path).expanduser().absolute()
    if not key.is_file():
        raise AuthError(f"SSH private key not found: {key}. Select a key in Settings.")
    # Git evaluates GIT_SSH_COMMAND through a shell, including on Windows.
    # Forward slashes and shell quoting preserve spaces and literal metacharacters.
    env = os.environ.copy()
    env["GIT_SSH_COMMAND"] = (
        f"ssh -i {shlex.quote(key.as_posix())} "
        "-o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
    )
    env["GIT_SSH_VARIANT"] = "ssh"
    return env


def _fetch_via_cli(
    repo: pygit2.Repository,
    remote_name: str,
    refspec: Sequence[str] | None,
    ssh_key_path: str | None = None,
) -> None:
    """Run ``git fetch <remote> [refspec...]`` in ``repo``'s workdir.

    Used as a fallback for SSH remotes when pygit2 cannot handle the
    transport. Translates non-zero exit codes into the same domain
    errors :func:`_wrap_remote_error` would have produced for a
    pygit2 failure so callers handle one error surface.
    """
    args: list[str] = ["fetch", remote_name]
    if refspec:
        if isinstance(refspec, str):
            args.append(refspec)
        else:
            args.extend(refspec)
    try:
        completed = _run_git_in_workdir(repo, args, env=_ssh_environment(ssh_key_path))
    except GitNotInstalledError:
        raise
    if completed.returncode != 0:
        stderr = (completed.stderr or completed.stdout or "").strip()
        # We don't have a pygit2.GitError to feed into _wrap_remote_error,
        # so the error-class detection is done on the CLI's stderr text.
        # ``git fetch`` reports auth failures as "Permission denied
        # (publickey)" and network problems as "Could not resolve
        # hostname" / "Connection refused" / "Connection timed out".
        low = stderr.lower()
        url = remote_name
        if "permission denied" in low or "publickey" in low or "authentication" in low:
            raise AuthError(
                f"Authentication failed for {url}: {stderr}",
            ) from None
        if (
            "could not resolve" in low
            or "connection refused" in low
            or "connection timed out" in low
            or "network" in low
            or "no route" in low
        ):
            raise NetworkError(
                f"Network error contacting {url}: {stderr}",
            ) from None
        raise GitError(f"git fetch {url} failed: {stderr}") from None


def _clone_via_cli(
    url: str,
    path: str,
    bare: bool = False,
    ssh_key_path: str | None = None,
) -> None:
    """Run ``git clone <url> <path>`` (or ``--bare``) outside any repo.

    Used as a fallback for SSH URLs that pygit2 cannot handle because
    the prebuilt Windows wheels ship without libssh2. The system ``git``
    CLI uses the user's own SSH client (OpenSSH on PATH, ``~/.ssh/config``,
    ``SSH_AUTH_SOCK``) which works out of the box.

    If ``ssh_key_path`` is provided, it is passed to the underlying
    ``ssh`` invocation via the ``GIT_SSH_COMMAND`` environment variable
    (e.g. ``ssh -i /path/to/key -o StrictHostKeyChecking=accept-new``).
    This also selects app-generated keys with nonstandard filenames
    inside ``~/.ssh/``. The parent process environment is preserved.

    On success, the cloned repository lives on disk at ``path``; the
    caller is expected to open it with :class:`pygit2.Repository` (which
    works fine because it is a local-filesystem access).
    """
    git = shutil.which("git")
    if git is None:
        raise GitNotInstalledError("`git` CLI is not in PATH.")
    args: list[str] = ["clone", url, path]
    if bare:
        args.insert(2, "--bare")
    env = _ssh_environment(ssh_key_path)
    try:
        completed = subprocess.run(
            [git, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=300.0,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitError(
            f"git clone {url} -> {path} timed out: {exc}",
        ) from exc
    except OSError as exc:
        raise GitError(
            f"git clone {url} -> {path} failed to start: {exc}",
        ) from exc
    if completed.returncode != 0:
        stderr = (completed.stderr or completed.stdout or "").strip()
        low = stderr.lower()
        # ``git clone`` reports auth failures as "Permission denied
        # (publickey)" / "Repository not found" and network problems
        # similarly to ``git fetch``.
        if "permission denied" in low or "publickey" in low or "authentication" in low:
            raise AuthError(
                f"Authentication failed for {url}: {stderr}",
            ) from None
        if (
            "could not resolve" in low
            or "connection refused" in low
            or "connection timed out" in low
            or "network" in low
            or "no route" in low
        ):
            raise NetworkError(
                f"Network error contacting {url}: {stderr}",
            ) from None
        # "Repository not found" → GitError (the URL is well-formed but
        # the remote doesn't exist; that's neither auth nor network).
        raise GitError(
            f"git clone {url} -> {path} failed: {stderr}",
        ) from None


def add_remote(
    repo: RepositoryManager | pygit2.Repository,
    name: str,
    url: str,
) -> str:
    """Create a new remote called ``name`` pointing at ``url``.

    Returns the remote name. Translates :class:`pygit2.AlreadyExistsError`
    to :class:`GitError` and any other :class:`pygit2.GitError` to
    :class:`GitError` as well — the ViewModel does not need to
    distinguish "name taken" from "bad URL" because both are surfaced
    the same way to the user.
    """
    if not name or not name.strip():
        raise GitError("Remote name must not be empty.")
    if not url or not url.strip():
        raise GitError("Remote URL must not be empty.")
    if isinstance(repo, RepositoryManager) and repo.cli:
        repo.cli.git("remote", "add", "--", name, url)
        return name
    with unwrap(repo) as r:
        try:
            remote = r.remotes.create(name, url)
        except (pygit2.AlreadyExistsError, ValueError) as exc:
            raise GitError(f"Remote {name!r} already exists.") from exc
        except pygit2.GitError as exc:
            raise GitError(f"Failed to add remote {name!r}: {exc}") from exc
    return remote.name


def remove_remote(
    repo: RepositoryManager | pygit2.Repository,
    name: str,
) -> None:
    """Delete the remote called ``name``.

    ``pygit2`` raises :class:`KeyError` when the remote does not exist;
    we re-raise as :class:`InvalidRefError` (the closest domain
    exception — a missing remote is conceptually a missing ref-like
    entry in the config). Other libgit2 errors become :class:`GitError`.
    """
    if isinstance(repo, RepositoryManager) and repo.cli:
        repo.cli.git("remote", "remove", "--", name)
        return
    with unwrap(repo) as r:
        try:
            r.remotes.delete(name)
        except KeyError as exc:
            raise InvalidRefError(f"Unknown remote: {name!r}") from exc
        except pygit2.GitError as exc:
            raise GitError(f"Failed to remove remote {name!r}: {exc}") from exc


def list_remotes(repo: RepositoryManager | pygit2.Repository) -> list[RemoteInfo]:
    """Return a snapshot of every remote configured in ``repo``."""
    if isinstance(repo, RepositoryManager) and repo.cli:
        return repo.cli.remotes()
    with unwrap(repo) as r:
        names = list(r.remotes.names())
        result: list[RemoteInfo] = []
        for remote_name in names:
            remote = r.remotes[remote_name]
            fetch_spec = ""
            push_spec = ""
            try:
                specs = list(remote.fetch_refspecs or ())
                if specs:
                    fetch_spec = "\n".join(specs)
            except (AttributeError, pygit2.GitError):
                fetch_spec = ""
            try:
                push_specs = list(getattr(remote, "push_refspecs", None) or ())
                if push_specs:
                    push_spec = "\n".join(push_specs)
            except (AttributeError, pygit2.GitError):
                push_spec = ""
            result.append(
                RemoteInfo(
                    name=remote.name,
                    url=remote.url or "",
                    fetch_refspec=fetch_spec,
                    push_refspec=push_spec,
                ),
            )
    return result


def push(
    repo: RepositoryManager | pygit2.Repository,
    remote_name: str = "origin",
    refspec: str | None = None,
    callbacks: pygit2.RemoteCallbacks | None = None,
    ssh_key_path: str | None = None,
    timeout: float = DEFAULT_PUSH_TIMEOUT_SECONDS,
) -> None:
    """Push ``refspec`` to ``remote_name`` (default: push ``HEAD``).

    SSH remotes (``git@host:path`` / ``ssh://...``) are routed through
    the system ``git`` CLI because prebuilt pygit2 wheels on Windows
    are built without libssh2 support. HTTPS / ``file://`` / ``git://``
    URLs go through :meth:`pygit2.Remote.push` as before.
    ``timeout`` limits the total SSH push duration in seconds; it does
    not apply to pygit2 transports.
    """
    spec = refspec or "HEAD"
    if isinstance(repo, RepositoryManager) and repo.cli:
        repo.cli.git("remote", "get-url", "--", remote_name)
        repo.cli.git("push", "--", remote_name, spec, env=_ssh_environment(ssh_key_path),
                     timeout=timeout)
        return
    with unwrap(repo) as r:
        try:
            remote = r.remotes[remote_name]
        except KeyError as exc:
            raise InvalidRefError(f"Unknown remote: {remote_name!r}") from exc
        url = remote.push_url or remote.url or ""
        if _url_needs_cli_fallback(url):
            _push_via_cli(
                r, remote_name, refspec, ssh_key_path=ssh_key_path, timeout=timeout,
            )
            return
        try:
            remote.push([spec], callbacks=callbacks)
        except pygit2.GitError as exc:
            raise _wrap_remote_error(url, exc) from exc


def fetch(
    repo: RepositoryManager | pygit2.Repository,
    remote_name: str = "origin",
    refspec: Sequence[str] | None = None,
    callbacks: pygit2.RemoteCallbacks | None = None,
    ssh_key_path: str | None = None,
) -> None:
    """Fetch ``refspec`` from ``remote_name`` (default: fetch all configured refspecs).

    SSH remotes (``git@host:path`` / ``ssh://...``) are routed through
    the system ``git`` CLI because prebuilt pygit2 wheels on Windows
    are built without libssh2 support. HTTPS / ``file://`` / ``git://``
    URLs go through :meth:`pygit2.Remote.fetch` as before.
    """
    if isinstance(repo, RepositoryManager) and repo.cli:
        repo.cli.git("remote", "get-url", "--", remote_name)
        args = [refspec] if isinstance(refspec, str) else list(refspec or [])
        repo.cli.git("fetch", "--", remote_name, *args, env=_ssh_environment(ssh_key_path))
        return
    with unwrap(repo) as r:
        try:
            remote = r.remotes[remote_name]
        except KeyError as exc:
            raise InvalidRefError(f"Unknown remote: {remote_name!r}") from exc
        url = remote.url or ""
        if _url_needs_cli_fallback(url):
            _fetch_via_cli(r, remote_name, refspec, ssh_key_path=ssh_key_path)
            return
        try:
            remote.fetch(refspec, callbacks=callbacks)
        except pygit2.GitError as exc:
            raise _wrap_remote_error(url, exc) from exc


def _push_via_cli(
    repo: pygit2.Repository,
    remote_name: str,
    refspec: str | None,
    ssh_key_path: str | None = None,
    timeout: float = DEFAULT_PUSH_TIMEOUT_SECONDS,
) -> None:
    """Run ``git push <remote> [refspec]`` in ``repo``'s workdir.

    Used as a fallback for SSH remotes when pygit2 cannot handle the
    transport, following the same pattern as :func:`_fetch_via_cli`.
    """
    spec = refspec or "HEAD"
    args: list[str] = ["push", remote_name, spec]
    try:
        completed = _run_git_in_workdir(
            repo, args, timeout=timeout, env=_ssh_environment(ssh_key_path),
        )
    except GitNotInstalledError:
        raise
    if completed.returncode != 0:
        stderr = (completed.stderr or completed.stdout or "").strip()
        low = stderr.lower()
        url = remote_name
        if "permission denied" in low or "publickey" in low or "authentication" in low:
            raise AuthError(
                f"Authentication failed for {url}: {stderr}",
            ) from None
        if "rejected" in low or "non-fast-forward" in low:
            raise GitError(f"Push to {url} rejected: {stderr}") from None
        if (
            "could not resolve" in low
            or "connection refused" in low
            or "connection timed out" in low
            or "network" in low
            or "no route" in low
        ):
            raise NetworkError(
                f"Network error contacting {url}: {stderr}",
            ) from None
        raise GitError(f"git push {url} failed: {stderr}") from None


def pull(
    repo: RepositoryManager | pygit2.Repository,
    remote_name: str | None = None,
    refspec: str | None = None,
    callbacks: pygit2.RemoteCallbacks | None = None,
    ssh_key_path: str | None = None,
) -> bool:
    """Fetch + merge ``remote_name``/``refspec`` into the current branch.

    Returns ``True`` for a real merge, ``False`` for up-to-date/fast-forward.
    Raises :class:`GitError` when the current branch has no configured upstream.
    """
    from src.core.remote_targets import remote_targets

    with unwrap(repo) as r:
        if r.head_is_unborn:
            return False
        before = (r.head.name, r.head.target)
    target = remote_targets(repo)
    if not target.branch:
        raise GitError("Check out a local branch before pulling.")
    if not target.fetch or not target.upstream:
        raise GitError(
            f"No upstream branch configured for {target.branch}. Set upstream with git branch "
            "--set-upstream-to or configure remote tracking."
        )
    source = f"refs/heads/{target.upstream}"
    tracking = f"refs/remotes/{target.fetch}/{target.upstream}"
    mapping = f"{source}:{tracking}"
    if (
        remote_name not in (None, target.fetch)
        or refspec not in (None, source, target.upstream, mapping, "+" + mapping)
    ):
        raise GitError(f"Pull must fetch the configured upstream {target.fetch}/{target.upstream}.")
    fetch(
        repo, target.fetch, ["+" + mapping],
        callbacks=callbacks, ssh_key_path=ssh_key_path,
    )
    with unwrap(repo) as r:
        try:
            if r.head_is_unborn or (r.head.name, r.head.target) != before:
                raise GitError("HEAD changed while fetching. Pull stopped before merging.")
            current = remote_targets(repo)
            if current != target:
                raise GitError("Upstream changed while fetching. Pull stopped before merging.")
            # A missing server ref can leave a stale remote-tracking ref behind.
            # Require the SHA from this exact fetch before merging it.
            oid = str(r.lookup_reference(tracking).target)
            fetched = (Path(r.path) / "FETCH_HEAD").read_bytes().splitlines()
            if not fetched or fetched[0].split(b"\t")[0] != oid.encode("ascii"):
                raise GitError(f"Fetch did not update {tracking}. Nothing was merged.")
        except (pygit2.GitError, OSError, KeyError, ValueError) as exc:
            raise GitError(f"Cannot verify the fetched branch {tracking}: {exc}") from exc
    return merge_branch(repo, oid)


# ----- tags ----------------------------------------------------------------


def create_tag(
    repo: RepositoryManager | pygit2.Repository,
    name: str,
    target_sha: str,
    message: str | None = None,
    tagger: pygit2.Signature | None = None,
) -> str:
    """Create a tag and return its direct reference target OID.

    ``message is None`` creates a lightweight ref; otherwise create an
    annotated tag object. Existing tags are never overwritten.
    """
    ref_name = f"refs/tags/{name}"
    if name.startswith("-") or not pygit2.reference_is_valid_name(ref_name):
        raise InvalidRefError(f"Invalid tag name: {name!r}")
    with unwrap(repo) as r:
        try:
            target = r.get(pygit2.Oid(hex=target_sha))
        except (KeyError, ValueError, pygit2.GitError) as exc:
            raise InvalidRefError(f"Cannot resolve {target_sha[:7]!r}") from exc
        if not isinstance(target, pygit2.Commit):
            raise InvalidRefError(f"Not a commit: {target_sha[:7]!r}")
        try:
            if message is not None:
                tagger = tagger or _now_signature()
                return str(r.create_tag(name, target.id, pygit2.GIT_OBJECT_COMMIT, tagger, message))
            return str(r.create_reference(ref_name, target.id).target)
        except (ValueError, pygit2.GitError) as exc:
            kind = "annotated tag" if message is not None else "lightweight tag"
            raise GitError(f"Failed to create {kind} {name!r}: {exc}") from exc


def delete_tag(
    repo: RepositoryManager | pygit2.Repository,
    name: str,
    *,
    expected_target: str | None = None,
    missing_ok: bool = False,
) -> None:
    """Delete a tag, optionally guarding against external replacement."""
    with unwrap(repo) as r:
        ref_name = f"refs/tags/{name}"
        try:
            ref = r.lookup_reference(ref_name)
        except KeyError as exc:
            if missing_ok:
                return
            raise InvalidRefError(f"Unknown tag: {name!r}") from exc
        except (ValueError, pygit2.GitError) as exc:
            raise GitError(f"Cannot resolve tag {name!r}: {exc}") from exc
        if expected_target is not None and str(ref.target) != expected_target:
            raise GitError(f"Cannot delete tag {name!r}: it changed after creation.")
        try:
            ref.delete()
        except (ValueError, pygit2.GitError) as exc:
            raise GitError(f"Failed to delete tag {name!r}: {exc}") from exc


def discard_changes(
    repo: RepositoryManager | pygit2.Repository,
) -> None:
    """Discard all uncommitted changes (index + workdir) by hard-resetting to HEAD.

    Raises :class:`GitError` if the repository is bare or HEAD is unborn.
    """
    with unwrap(repo) as r:
        if r.is_bare:
            raise GitError("Cannot discard changes in a bare repository.")
        if r.head_is_unborn:
            raise GitError("Cannot discard changes: HEAD has no commits yet.")
    reset(repo, "HEAD", "hard")


def discard_file(
    repo: RepositoryManager | pygit2.Repository,
    path: str | Sequence[str],
    *,
    max_backup_bytes: int = 1024 * 1024,
    expected_head: str | None = None,
    scope: DiscardScope | None = None,
) -> DiscardSnapshot | None:
    """Restore one or more files to HEAD, returning the bounded undo snapshot."""
    paths = (path,) if isinstance(path, str) else tuple(dict.fromkeys(path))
    return discard_files(repo, paths, max_backup_bytes, expected_head, scope)


def add_to_gitignore(
    repo: RepositoryManager | pygit2.Repository,
    pattern: str,
) -> None:
    """Append a pattern to the repository's ``.gitignore`` file.

    Creates the ``.gitignore`` file if it does not exist. The pattern is
    added on a new line. Raises :class:`GitError` on I/O errors.
    """
    with unwrap(repo) as r:
        workdir = r.workdir
        if workdir is None:
            raise GitError("Cannot write .gitignore in a bare repository.")
    gitignore_path = Path(workdir) / ".gitignore"
    try:
        gitignore_path.parent.mkdir(parents=True, exist_ok=True)
        existing = ""
        if gitignore_path.exists():
            existing = gitignore_path.read_text(encoding="utf-8")
        if pattern in existing.splitlines():
            return  # already ignored
        with gitignore_path.open("a", encoding="utf-8") as f:
            if existing and not existing.endswith("\n"):
                f.write("\n")
            f.write(pattern + "\n")
    except OSError as exc:
        raise GitError(f"Failed to write .gitignore: {exc}") from exc


def delete_file_from_disk(
    repo: RepositoryManager | pygit2.Repository,
    path: str,
) -> None:
    """Delete a file from disk. Does not stage the deletion.

    Raises :class:`GitError` on I/O errors or if the file does not exist.
    """
    with unwrap(repo) as r:
        workdir = r.workdir
        if workdir is None:
            raise GitError("Cannot delete a file in a bare repository.")
    full_path = Path(workdir) / path
    if not full_path.exists():
        raise GitError(f"File not found: {path!r}")
    try:
        if full_path.is_dir():
            shutil.rmtree(full_path)
        else:
            full_path.unlink()
    except OSError as exc:
        raise GitError(f"Failed to delete {path!r}: {exc}") from exc


def apply_file_from_stash(
    repo: RepositoryManager | pygit2.Repository,
    stash_sha: str,
    path: str,
) -> None:
    """Apply a single file from a stash commit to the working tree and index.

    Reads the blob for ``path`` from the stash commit's tree, writes it
    to disk, and stages it. Raises :class:`GitError` on failure.
    """
    with unwrap(repo) as r:
        if r.is_bare:
            raise GitError("Cannot apply stash file in a bare repository.")
        workdir = r.workdir
        if workdir is None:
            raise GitError("Cannot apply stash file: no working directory.")
        try:
            oid = pygit2.Oid(hex=stash_sha)
            commit = r.get(oid)
            if commit is None:
                raise GitError(f"Unknown stash commit: {stash_sha[:8]!r}")
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise GitError(f"Unknown stash commit: {stash_sha[:8]!r}") from exc
        tree = commit.tree
        try:
            entry = tree[path]
        except KeyError as exc:
            raise GitError(f"Path {path!r} not found in stash {stash_sha[:8]!r}") from exc
        blob = r.get(entry.id)
        if blob is None:
            raise GitError(f"Cannot read blob for {path!r} in stash")
    full_path = Path(workdir) / path
    try:
        full_path.parent.mkdir(parents=True, exist_ok=True)
        full_path.write_bytes(blob.data)
    except OSError as exc:
        raise GitError(f"Failed to write {path!r}: {exc}") from exc
    with unwrap(repo) as r:
        try:
            r.index.add(path)
            r.index.write()
        except (pygit2.GitError, KeyError) as exc:
            raise GitError(f"Failed to stage {path!r} after apply: {exc}") from exc


__all__ = [
    "DEFAULT_PUSH_TIMEOUT_SECONDS",
    "RebaseContinueResult",
    "abort_merge",
    "branch_of_commit",
    "abort_rebase",
    "abort_revert",
    "add_remote",
    "add_to_gitignore",
    "apply_file_from_stash",
    "cherry_pick",
    "checkout_branch",
    "checkout_commit",
    "commit_changes",
    "complete_merge",
    "complete_rebase_continue",
    "complete_revert",
    "conflicting_paths",
    "create_branch",
    "delete_branch",
    "delete_file_from_disk",
    "discard_changes",
    "discard_file",
    "fetch",
    "is_merge_in_progress",
    "is_rebase_in_progress",
    "list_remotes",
    "merge_branch",
    "merge_head_oid",
    "pull",
    "push",
    "rebase_branch",
    "remove_remote",
    "rename_branch",
    "reset",
    "revert",
    "revert_commit",
    "revert_head_oid",
    "restore_stash",
    "stash_apply",
    "stash_drop",
    "stash_oid_at",
    "stash_pop",
    "stash_push",
    "stash_push_staged",
    "unstage_changes",
]
