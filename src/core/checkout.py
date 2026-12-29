"""Guard a local checkout and its history against changes to both endpoints."""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import pygit2

from src.core.amend import _run
from src.core.exceptions import DirtyWorkTreeError, GitError, InvalidRefError
from src.core.head_state import HeadState, read_head, require_idle
from src.core.index_batch import run_index_git
from src.core.operations import _dirty_paths, ensure_safe_tree_update
from src.core.pull_strategy import _hidden_entries
from src.core.repository import RepositoryManager
from src.core.sha256_repository import Sha256Repository

_Repo = RepositoryManager | pygit2.Repository
_Storage = pygit2.Repository | Sha256Repository
_ERRORS = (KeyError, ValueError, OSError, TypeError, pygit2.GitError)


@dataclass(frozen=True)
class CheckoutChange:
    workdir: Path
    before: HeadState
    after: HeadState


def _destination(storage: _Storage, name: str, detached: bool) -> HeadState:
    try:
        if detached:
            if isinstance(storage, Sha256Repository):
                return HeadState(storage.resolve(name), "HEAD")
            return HeadState(str(storage.revparse_single(name).peel(pygit2.Commit).id), "HEAD")
        ref = f"refs/heads/{name}"
        if not pygit2.reference_is_valid_name(ref):
            raise InvalidRefError(f"Invalid branch: {name!r}")
        if isinstance(storage, Sha256Repository):
            data = storage.text(
                "for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)%00%(worktreepath)",
                ref,
            )
            if not data.startswith(ref + "\0"):
                raise InvalidRefError(f"Unknown branch: {name!r}")
            _, sha, symbolic, path = data.rstrip("\n").split("\0", 3)
            occupied = path and Path(path).resolve() != Path(storage.workdir).resolve()
        else:
            branch = storage.lookup_branch(name)
            if branch is None:
                raise InvalidRefError(f"Unknown branch: {name!r}")
            symbolic = not isinstance(branch.target, pygit2.Oid)
            occupied = not branch.is_head() and branch.is_checked_out()
            sha = str(branch.target)
        if symbolic:
            raise InvalidRefError(f"Cannot check out a symbolic branch: {name!r}")
        if occupied:
            raise GitError(f"Branch {name!r} is checked out in another worktree.")
        return HeadState(sha, ref)
    except _ERRORS as exc:
        raise InvalidRefError(f"Cannot resolve {name!r}: {exc}") from exc


def _verify(storage: _Storage, source: HeadState, target: HeadState) -> None:
    require_idle(storage)
    if read_head(storage) != source:
        raise GitError("HEAD or the current branch changed. Review the checkout again.")
    if target.branch and _destination(storage, target.branch, False) != target:
        raise GitError("The destination branch changed. Review the checkout again.")


def _switch(storage: Sha256Repository, target: HeadState, force: bool) -> None:
    flags = ["--discard-changes"] if force else ["--no-overwrite-ignore"]
    if not target.branch:
        flags.append("--detach")
    with TemporaryDirectory() as empty:
        _run(
            storage, "-c", f"core.hooksPath={Path(empty).as_posix()}", "switch",
            "--no-guess", "--no-recurse-submodules", *flags, "--", target.branch or target.oid,
        )


def _restore_written_paths(
    storage: _Storage, source: HeadState, target: HeadState, index: Path,
) -> None:
    """Reverse only files that still match the attempted checkout, even before index write."""
    # libgit2 may have updated earlier files before a later file was locked.
    # The real index then still describes the old tree. Build the tree that
    # actually reached disk in a private index, excluding concurrent edits.
    diff = [
        "diff", "-z", "--name-only", "--no-renames", "--no-ext-diff", "--no-textconv",
        "--ignore-submodules=all",
    ]
    run_index_git(storage, index, ["read-tree", target.oid])
    # --name-only must compare file contents even though the temporary index
    # has no stat data. Disabling autoRefreshIndex can report every path.
    changed = run_index_git(storage, index, ["-c", "diff.autoRefreshIndex=true", *diff, "--"])
    # A path removed by the checkout is absent from the target index. If a
    # file has since appeared there it must not be overwritten on rollback.
    transitions = run_index_git(
        storage, index,
        ["diff", "-z", "--name-status", "--no-renames", "--diff-filter=AD",
         "--no-ext-diff", "--no-textconv", source.oid, target.oid, "--"],
    ).split(b"\0")
    changes = dict(zip(transitions[1::2], transitions[:-1:2], strict=True))
    skipped = {p for p in changed.split(b"\0") if p}
    # A removed file may now be a directory introduced by the target tree.
    # Let Git check for additional local files before undoing that transition.
    new_dirs = {
        p[:i] for p, status in changes.items() if status == b"A"
        for i, char in enumerate(p) if char == ord("/")
    }
    for path, status in changes.items():
        if status != b"D":
            continue
        try:
            info = (Path(storage.workdir) / os.fsdecode(path)).lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        if (path not in new_dirs or not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            skipped.add(path)
    if skipped:
        run_index_git(
            storage, index,
            ["reset", "--quiet", source.oid, "--pathspec-from-file=-", "--pathspec-file-nul"],
            data=b"\0".join(sorted(skipped)) + b"\0",
        )
    written = run_index_git(storage, index, ["write-tree"]).decode("ascii").strip()
    run_index_git(storage, index, ["update-index", "-q", "--refresh"])
    if read_head(storage) != source:
        raise GitError("HEAD changed while restoring the worktree.")
    # A two-tree merge checks the live worktree again before writing files.
    run_index_git(storage, index, ["read-tree", "-m", "-u", written, source.oid])


def _rollback(storage: _Storage, source: HeadState, target: HeadState) -> None:
    """Reverse only a known tree transition. Preserve edits made during the checkout."""
    current = read_head(storage)
    if current not in (source, target) or not source.oid:
        raise GitError("HEAD changed. Inspect the worktree before retrying.")
    if current == target:
        _verify(storage, target, source)
        if isinstance(storage, Sha256Repository):
            _switch(storage, source, False)
            return
        storage.set_head(source.ref if source.branch else pygit2.Oid(hex=source.oid))
    diff = (
        "diff", "--cached", "--name-only", "-z", "--no-renames", "--no-ext-diff",
        "--no-textconv", "--ignore-submodules=none",
    )
    published = bool(_run(storage, *diff, source.oid, "--"))
    if published and _run(storage, *diff, target.oid, "--"):
        raise GitError("The index changed during checkout. Inspect the worktree before retrying.")
    with TemporaryDirectory(dir=storage.path, prefix="checkout-") as directory:
        _restore_written_paths(storage, source, target, Path(directory) / "index")
        if published:
            # Merge only the index. The working files were handled above,
            # and a later edit must remain unstaged against the original tree.
            _run(
                storage, "-c", f"core.hooksPath={Path(directory).as_posix()}",
                "read-tree", "-i", "-m", target.oid, source.oid,
            )
    if isinstance(storage, pygit2.Repository):
        storage.index.read(force=True)


def _apply(
    repo: _Repo, storage: _Storage, source: HeadState, target: HeadState, strategy: int,
) -> None:
    force = bool(strategy & pygit2.GIT_CHECKOUT_FORCE)
    if not force:
        ensure_safe_tree_update(repo, target.oid, "check out")
        if isinstance(storage, Sha256Repository) or not isinstance(repo, RepositoryManager):
            entries = _run(storage, "ls-files", "-v", "-z")
            hidden = any(row and not row.startswith(b"H ") for row in entries.split(b"\0"))
        else:
            hidden = _hidden_entries(repo)
        if hidden:
            raise DirtyWorkTreeError("Cannot check out with hidden index entries.")
        strategy |= pygit2.GIT_CHECKOUT_DONT_OVERWRITE_IGNORED
    _verify(storage, source, target)
    try:
        if isinstance(storage, Sha256Repository):
            _switch(storage, target, force)
            status = repo.get_raw_status()
            dirty = [path for path, flags in status.items() if flags & ~pygit2.GIT_STATUS_WT_NEW]
        else:
            # SAFE needs the old HEAD as its baseline. Move HEAD only when
            # the index and files have been updated and both refs still match.
            storage.checkout_tree(storage[target.oid], strategy=strategy)
            _verify(storage, source, target)
            storage.set_head(target.ref if target.branch else pygit2.Oid(hex=target.oid))
            storage.index.read(force=True)
            dirty = _dirty_paths(storage)
        if read_head(storage) != target:
            raise GitError("The checkout changed during the operation.")
        if dirty:
            raise DirtyWorkTreeError(f"Files still differ: {', '.join(dirty[:10])}")
    except (GitError, *_ERRORS) as exc:
        message = f"Cannot check out {target.branch or target.oid!r}: {exc}"
        try:
            _rollback(storage, source, target)
        except (GitError, *_ERRORS) as error:
            message += f" Cannot safely restore the worktree: {error}"
        raise DirtyWorkTreeError(message) from exc


def checkout(
    repo: _Repo, name: str, *, detached: bool, strategy: int = pygit2.GIT_CHECKOUT_SAFE,
    change: CheckoutChange | None = None, undo: bool = False,
) -> CheckoutChange:
    """Pin endpoints on first execution. Redo never re-resolves a relative revision."""
    try:
        storage = repo.storage if isinstance(repo, RepositoryManager) else repo
        if not storage.workdir:
            raise GitError("Checkout requires a working directory.")
        workdir = Path(storage.workdir).resolve()
        if change is None:
            change = CheckoutChange(
                workdir, read_head(storage), _destination(storage, name, detached),
            )
        if workdir != change.workdir:
            raise GitError("Cannot check out in a different working directory.")
        source, target = (change.after, change.before) if undo else (change.before, change.after)
        if not target.oid:
            raise GitError("Cannot restore an unborn HEAD.")
        _apply(repo, storage, source, target, strategy)
        return change
    except _ERRORS as exc:
        raise GitError(f"Cannot check out {name!r}: {exc}") from exc
