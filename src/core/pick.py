"""Guarded local cherry-pick and staging-only revert, including index replay."""
from __future__ import annotations

import logging
import os
import shutil
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import pygit2

from src.core.amend import _locked_index
from src.core.exceptions import GitError, InvalidRefError, MergeConflictError
from src.core.head_state import HeadState, prepared_head_update, read_head, require_idle
from src.core.index_batch import _unselected, run_index_git
from src.core.models import CommitInfo
from src.core.repository import RepositoryManager, unwrap

_Entry = tuple[str, int] | None
_LOG = logging.getLogger(__name__)
_ERRORS = (KeyError, ValueError, OSError, pygit2.GitError)
_CHANGED = "The checkout or Git operation changed. Review the current repository."


@dataclass(frozen=True)
class PendingPick:
    """Only the initiating command may finish this exact libgit2 operation."""

    workdir: Path
    head: HeadState
    source: str
    inverse: bool
    marker_version: tuple[int, int, int]
    index_tree: str
    paths: frozenset[str]

    @property
    def marker(self) -> str:
        return "REVERT_HEAD" if self.inverse else "CHERRY_PICK_HEAD"

    def check(
        self, manager: RepositoryManager | pygit2.Repository, head: HeadState | None = None,
    ) -> None:
        try:
            with unwrap(manager) as repo:
                require_idle(repo, owned_marker=self.marker)
                if (not repo.workdir or Path(repo.workdir).resolve() != self.workdir
                        or read_head(repo) != (head or self.head)
                        or _version(repo, self.marker, self.source) != self.marker_version):
                    raise GitError(_CHANGED)
        except _ERRORS as exc:
            raise GitError(_CHANGED) from exc


class PickConflictError(MergeConflictError):
    def __init__(self, pending: PendingPick, conflicts: list[str]):
        self.pending = pending
        action = "Revert" if pending.inverse else "Cherry-pick"
        super().__init__(
            f"{action} of {pending.source!r} produced conflicts.",
            conflicting_paths=conflicts, source_oid=pending.source,
        )


@dataclass(frozen=True)
class PickSnapshot:
    workdir: Path
    before: HeadState
    after: HeadState
    entries: tuple[tuple[str, _Entry, _Entry], ...]

    @property
    def changed(self) -> bool:
        return self.before != self.after or bool(self.entries)


def _version(repo: pygit2.Repository, marker: str, source: str) -> tuple[int, int, int]:
    path = Path(repo.path) / marker
    info = path.lstat()
    if path.is_symlink() or path.read_text(encoding="ascii").strip() != source:
        raise GitError(_CHANGED)
    return info.st_dev, info.st_ino, info.st_mtime_ns


def begin_pick(repo: pygit2.Repository, sha: str, *, inverse: bool) -> PendingPick:
    """Leave the operation intact on conflict or before a separate revert commit."""
    from src.core.operations import _collect_conflicts, _ensure_pick_paths_safe

    action = "revert" if inverse else "cherry-pick"
    try:
        require_idle(repo)
        head = read_head(repo)
        if not repo.workdir or not head.oid:
            raise GitError(f"Cannot {action} without a working directory and an existing HEAD.")
        try:
            source = repo.revparse_single(sha).peel(pygit2.Commit)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(f"Unknown revision: {sha!r}") from exc
        repo.index.read(force=True)
        if repo.index.conflicts is not None:
            raise GitError("Resolve index conflicts first.")
        _ensure_pick_paths_safe(repo, source, inverse=inverse)
        tree = repo[repo.index.write_tree()]
        require_idle(repo)
        if read_head(repo) != head:
            raise GitError(_CHANGED)
        if inverse:
            repo.revert(source)
        else:
            repo.cherrypick(source.id)
        repo.index.read(force=True)
        conflicts = _collect_conflicts(repo)
        paths = {delta.new_file.path for delta in repo.diff(tree, cached=True).deltas}
        marker = "REVERT_HEAD" if inverse else "CHERRY_PICK_HEAD"
        pending = PendingPick(
            Path(repo.workdir).resolve(), head, str(source.id), inverse,
            _version(repo, marker, str(source.id)), str(tree.id), frozenset(paths.union(conflicts)),
        )
        if conflicts:
            raise PickConflictError(pending, conflicts)
        return pending
    except _ERRORS as exc:
        raise GitError(f"Cannot {action}: {exc}") from exc


def _entry(index: pygit2.Index, path: str) -> _Entry:
    if path not in index:
        return None
    item = index[path]
    return str(item.id), int(item.mode)


def _original(tree: pygit2.Tree, path: str) -> _Entry:
    try:
        item = tree[path]
    except KeyError:
        return None
    if item.filemode == pygit2.GIT_FILEMODE_TREE:
        return None
    return str(item.id), int(item.filemode)


def finish_pick(
    manager: RepositoryManager | pygit2.Repository, pending: PendingPick, *,
    create_commit: bool = False,
) -> tuple[CommitInfo, PickSnapshot]:
    """Capture only paths touched by the pick, even after manual conflict resolution."""
    from src.core.operations import _to_commit_info, commit_changes

    try:
        with unwrap(manager) as repo, _locked_index(repo):
            pending.check(repo)
            repo.index.read(force=True)
            if repo.index.conflicts is not None:
                raise GitError("Resolve all conflicts before completing this operation.")
            tree = repo[pygit2.Oid(hex=pending.index_tree)]
            entries = []
            for path in sorted(pending.paths):
                before, after = _original(tree, path), _entry(repo.index, path)
                if before != after:
                    entries.append((path, before, after))
            if create_commit:
                source = repo[pygit2.Oid(hex=pending.source)]
                result = commit_changes(repo, source.message, author=source.author, stage_all=False)
            else:
                result = _to_commit_info(repo[pygit2.Oid(hex=pending.head.oid)])
            end = HeadState(result.sha, pending.head.ref)
            pending.check(repo, end)
            repo.state_cleanup()
            return result, PickSnapshot(pending.workdir, pending.head, end, tuple(entries))
    except _ERRORS as exc:
        raise GitError(f"Cannot finish the Git operation: {exc}") from exc


def apply_pick(
    manager: RepositoryManager | pygit2.Repository, sha: str, *,
    inverse: bool, create_commit: bool = False,
) -> tuple[CommitInfo, PickSnapshot]:
    with unwrap(manager) as repo:
        pending = begin_pick(repo, sha, inverse=inverse)
        return finish_pick(repo, pending, create_commit=create_commit)


def _prepare_index(
    repo: pygit2.Repository, candidate: Path, snapshot: PickSnapshot, undo: bool,
) -> None:
    paths = {os.fsencode(path) for path, _, _ in snapshot.entries}
    unchanged, _ = _unselected(repo, candidate, paths, set())
    delete, add = [], []
    for path, before, after in snapshot.entries:
        expected, target = (after, before) if undo else (before, after)
        if _entry(repo.index, path) != expected:
            raise GitError(f"Index changed for {path!r}. Changes have been kept.")
        name = os.fsencode(path) + b"\0"
        if target is None:
            delete.append(b"0 " + b"0" * 40 + b"\t" + name)
        else:
            oid, mode = target
            if mode != pygit2.GIT_FILEMODE_COMMIT and oid not in repo:
                raise GitError(f"Saved index object missing for {path!r}.")
            add.append(f"{mode:o} {oid}\t".encode() + name)
    run_index_git(repo, candidate, ["update-index", "-z", "--index-info"],
                  data=b"".join(delete + add))
    if _unselected(repo, candidate, paths, set())[0] != unchanged:
        raise GitError("Another index entry overlaps the selected paths.")


def restore_pick(manager: RepositoryManager, snapshot: PickSnapshot, *, undo: bool) -> None:
    """Restore the saved index delta and optional commit under Git's writer locks."""
    repo = manager.repo
    start, end = snapshot.before, snapshot.after
    if undo:
        start, end = end, start
    try:
        if (not repo.workdir or Path(repo.workdir).resolve() != snapshot.workdir
                or read_head(repo) != start):
            raise GitError(_CHANGED)
        require_idle(repo)
        with _locked_index(repo), TemporaryDirectory(dir=repo.path) as directory:
            index = Path(repo.path) / "index"
            saved, candidate = Path(directory) / "saved", Path(directory) / "prepared"
            repo.index.read(force=True)
            if repo.index.conflicts is not None:
                raise GitError("Resolve index conflicts first.")
            if snapshot.entries:
                shutil.copy2(index, saved)
                shutil.copy2(saved, candidate)
                _prepare_index(repo, candidate, snapshot, undo)
            update = prepared_head_update(
                repo, start.oid, end.oid, "undo cherry-pick" if undo else "redo cherry-pick",
                options=["-c", f"core.hooksPath={Path(directory).as_posix()}"],
            ) if start != end else nullcontext()
            published = False
            try:
                with update:
                    require_idle(repo)
                    if read_head(repo) != start:
                        raise GitError(_CHANGED)
                    if snapshot.entries:
                        os.replace(candidate, index)
                        published = True
            except (GitError, OSError):
                # If only the acknowledgement was lost, keep the published index.
                if not published or read_head(repo) != end:
                    if published:
                        os.replace(saved, index)
                    raise
            try:
                repo.index.read(force=True)
            except _ERRORS:
                # The index and ref are already published. Never repeat the write.
                _LOG.warning("Could not refresh the restored index", exc_info=True)
    except _ERRORS as exc:
        raise GitError(f"Cannot restore the Git operation: {exc}") from exc
