"""Guarded index and worktree snapshots for discard and local stash operations."""
from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from tempfile import TemporaryDirectory

import pygit2

from src.core.exceptions import GitError
from src.core.repository import RepositoryManager, unwrap
from src.core.status import read_status, read_status_git

_Version = tuple[int, bytes]  # permissions and digest of the actual worktree bytes
TrackedVersions = tuple[tuple[str, str, int, _Version | None], ...]


@dataclass(frozen=True)
class DiscardScope:
    """Branch and per-path Git status displayed at confirmation time."""

    branch: str
    status: tuple[tuple[str, int], ...]
    versions: TrackedVersions | None = None


@dataclass(frozen=True)
class _File:
    path: str
    index: pygit2.IndexEntry | None
    after_index: pygit2.IndexEntry | None
    mode: int | None
    data: bytes | None  # absence is different from an empty file

    @cached_property
    def before(self) -> _Version | None:
        if self.mode is None:
            return None
        return self.mode, hashlib.sha256(self.data).digest()


@dataclass(frozen=True)
class DiscardSnapshot:
    """Reversible file selection. Native Git merges use apply() only for Undo."""

    identity: tuple[str, str, str]
    files: tuple[_File, ...]
    after: dict[str, _Version | None]

    @property
    def changed(self) -> bool:
        return any(
            file.index != file.after_index or file.before != self.after[file.path]
            for file in self.files
        )

    def apply(self, repo: RepositoryManager | pygit2.Repository, *, undo: bool) -> None:
        with unwrap(repo) as r:
            _apply(r, (), 0, self, undo=undo)

    def verify(self, repo: pygit2.Repository, *, undo: bool) -> None:
        """Validate all paths before a dependent stash operation can mutate the reflog."""
        if self.identity != _identity(repo):
            raise GitError("Repository, branch or HEAD changed.")
        root = Path(repo.workdir).resolve()
        index = repo.index
        index.read(force=True)
        if index.conflicts is not None:
            raise GitError("Resolve conflicts before restoring files.")
        for file in self.files:
            current = index[file.path] if file.path in index else None
            if current != (file.after_index if undo else file.index):
                raise GitError(f"Index changed for {file.path!r}. Changes have been kept.")
            version = _version(_target(root, file.path))
            if version != (self.after[file.path] if undo else file.before):
                raise GitError(f"File changed on disk: {file.path!r}. Changes have been kept.")


def _identity(repo: pygit2.Repository) -> tuple[str, str, str]:
    if repo.is_bare or repo.head_is_unborn:
        raise GitError("Discard requires a working directory and an existing HEAD.")
    if repo.state() != pygit2.GIT_REPOSITORY_STATE_NONE:
        raise GitError("Finish the current Git operation before discarding files.")
    head = repo.head
    return repo.path, head.name, str(head.target)


def _target(root: Path, path: str) -> Path:
    relative = Path(path)
    target = root / relative
    if (not relative.parts or relative.anchor or relative.as_posix() != path
            or any(p.lower() in ("..", ".git") for p in relative.parts)
            or target.is_symlink() or target.resolve() != target):
        raise GitError(f"Unsafe discard path: {path!r}. Select regular worktree files.")
    return target


def _mode(path: Path) -> int | None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise GitError(f"Only regular files can be discarded: {path.name!r}.")
    return stat.S_IMODE(mode)


def _version(path: Path) -> _Version | None:
    mode = _mode(path)
    if mode is None:
        return None
    # A deleted file can have a large HEAD version. Never retain it in history.
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return mode, digest.digest()


def tracked_versions(repo: pygit2.Repository, paths: tuple[str, ...]) -> TrackedVersions:
    """Fingerprint a destructive selection without retaining working files across a fetch."""
    root = Path(repo.workdir).resolve()
    index = repo.index
    result = []
    for path in paths:
        entry = index[path] if path in index else None
        result.append((
            path, str(entry.id) if entry else "", entry.mode if entry else 0,
            _version(_target(root, path)),
        ))
    return tuple(result)


def _capture_selection(
    repo: pygit2.Repository, index: pygit2.Index,
    entries: dict[str, pygit2.IndexEntry | None], *, require_clean: bool,
) -> tuple[_File, ...]:
    root = Path(repo.workdir).resolve()
    status = read_status(repo) if require_clean else {}
    files = []
    for path, desired in entries.items():
        target = _target(root, path)
        original = index[path] if path in index else None
        if any(e and e.mode not in (0o100644, 0o100755) for e in (original, desired)):
            raise GitError(f"Only regular files can be restored: {path!r}.")
        mode = _mode(target)
        if require_clean and (status.get(path) or (original is None and mode is not None)):
            raise GitError(f"Local changes to {path!r} block restoring the selection.")
        data = target.read_bytes() if mode is not None else None
        files.append(_File(path, original, desired, mode, data))
    return tuple(files)


def capture_file_change(
    repo: pygit2.Repository, paths: tuple[str, ...], mutate: Callable[[], None],
) -> DiscardSnapshot:
    """Track a Git mutation whose resulting entries cannot be known until it merges."""
    identity = _identity(repo)
    index = repo.index
    index.read(force=True)
    if index.conflicts is not None:
        raise GitError("Resolve conflicts before applying changes.")
    files = _capture_selection(repo, index, dict.fromkeys(paths), require_clean=False)
    _check_index_flags(repo, files, undo=False)
    mutate()
    if _identity(repo) != identity:
        raise GitError("HEAD changed while applying changes. Check the working tree.")
    index.read(force=True)
    files = tuple(replace(f, after_index=index[f.path] if f.path in index else None) for f in files)
    root = Path(repo.workdir).resolve()
    after = {p: _version(_target(root, p)) for p in paths}
    return DiscardSnapshot(identity, files, after)


def checkout_selection(
    repo: pygit2.Repository, entries: dict[str, pygit2.IndexEntry | None],
) -> DiscardSnapshot:
    """Stage selected blobs and check them out using the guarded discard transaction."""
    if not entries:
        raise GitError("No files selected.")
    return _apply(repo, (), 0, selection=entries)


def _capture(
    repo: pygit2.Repository, index: pygit2.Index, paths: tuple[str, ...], limit: int,
    scope: DiscardScope | None,
) -> tuple[_File, ...]:
    tree = repo.head.peel(pygit2.Commit).tree
    root = Path(repo.workdir).resolve()
    status = read_status(repo)
    if scope is not None:
        # Re-read after acquiring index.lock. A stale UI can still claim a
        # newly unstaged, now untracked file is included in "All Tracked".
        current = tuple((path, status.get(path, 0)) for path in paths)
        if scope.branch != repo.head.shorthand or current != scope.status:
            raise GitError("Branch or file status changed. Review the files before discarding.")
    files = []
    remaining = limit
    for path in paths:
        target = _target(root, path)
        if not status.get(path):
            continue
        entry = index[path] if path in index else None
        try:
            blob = tree[path]
        except KeyError:
            head = None
        else:
            head = pygit2.IndexEntry(path, blob.id, blob.filemode)
        for item in (entry, head):
            if item is not None and item.mode not in (0o100644, 0o100755):
                raise GitError(f"Cannot discard symlinks, directories or submodules: {path!r}.")
        mode = _mode(target)
        if (scope is not None and entry is None and mode is not None
                and not status[path] & pygit2.GIT_STATUS_WT_NEW):
            # Ignored replacements can be hidden behind a staged deletion.
            raise GitError(f"An unlisted file blocks restoring {path!r}. Changes have been kept.")
        data = None
        if mode is not None:
            if target.stat().st_size <= remaining:
                # Bound the read too, in case the file grew after stat().
                with target.open("rb") as stream:
                    data = stream.read(remaining + 1)
            if data is None or len(data) > remaining:
                raise GitError(
                    f"Cannot discard {path!r}: the selection exceeds the undo backup "
                    f"limit ({limit} bytes). All files have been kept."
                )
            remaining -= len(data)
        files.append(_File(path, entry, head, mode, data))
    if scope is not None and scope.versions is not None:
        saved = tuple(
            (f.path, str(f.index.id) if f.index else "", f.index.mode if f.index else 0, f.before)
            for f in files
        )
        if saved != scope.versions:
            raise GitError("Index or working files changed. Review the selection again.")
    return tuple(files)


def _checkout(repo: pygit2.Repository, index: Path, output: Path, paths: list[str]) -> None:
    """Render selected HEAD entries privately, honoring Git filters and line endings."""
    env = os.environ.copy()
    for key in ("GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                "GIT_NAMESPACE"):
        env.pop(key, None)
    env["GIT_INDEX_FILE"] = str(index)
    result = subprocess.run(
        ["git", f"--git-dir={repo.path}", f"--work-tree={repo.workdir}",
         "checkout-index", "-z", "--stdin", f"--prefix={output.as_posix()}/"],
        cwd=repo.workdir, env=env, input=b"".join(os.fsencode(p) + b"\0" for p in paths),
        capture_output=True, check=False, timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    if result.returncode:
        raise GitError(f"Cannot check out files: {result.stderr.decode('utf-8', 'replace')}")


def _check_index_flags(
    repo: pygit2.Repository, files: tuple[_File, ...], *, undo: bool,
) -> None:
    """pygit2.IndexEntry carries a blob and mode, but no special index flags."""
    entries = {
        f.path: f.after_index if undo else f.index for f in files if f.index != f.after_index
    }
    if not any(entries.values()):
        return
    flags = read_status_git(repo.path, repo.workdir, "ls-files", "-v", "-z")
    for row in flags.split(b"\0"):
        if row and not row.startswith(b"H ") and os.fsdecode(row[2:]) in entries:
            raise GitError("Cannot restore skip-worktree or assume-unchanged flags.")
    # git add -N and a staged empty file share the same OID and mode. Git can
    # distinguish them with --ita-invisible-in-index, even after a later edit.
    empty = pygit2.hash(b"")
    candidates = {
        f.path for f in files if f.after_index is None and f.path in entries
        and entries[f.path] is not None and entries[f.path].id == empty
    }
    if candidates:
        staged = read_status_git(
            repo.path, repo.workdir, "diff", "--cached", "--name-only", "-z",
            "--no-renames", "--no-ext-diff", "--no-textconv", "--ita-invisible-in-index",
        )
        if candidates.difference(map(os.fsdecode, staged.split(b"\0"))):
            raise GitError("Cannot discard an intent-to-add entry. Stage or unstage it first.")


def _prepare(
    repo: pygit2.Repository, index_path: Path, index: pygit2.Index, output: Path,
    files: tuple[_File, ...], *, undo: bool,
) -> dict[str, _Version | None]:
    """Build the new index and worktree files before changing any user files."""
    _check_index_flags(repo, files, undo=undo)
    checkout = []
    expected_count = len(index)
    for file in files:
        current = index[file.path] if file.path in index else None
        if current != (file.after_index if undo else file.index):
            raise GitError(f"Index changed for {file.path!r}. Refresh and try again.")
        desired = file.index if undo else file.after_index
        if desired != current:
            if desired is None:
                index.remove(file.path)
            else:
                if desired.id not in repo:
                    raise GitError(f"The original Git object is unavailable for {file.path!r}.")
                index.add(desired)
            expected_count += int(desired is not None) - int(current is not None)
        if undo and file.data is not None:
            target = output / file.path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(file.data)
            target.chmod(file.mode)
        elif not undo and desired is not None:
            checkout.append(file.path)
    # Adding a file can implicitly evict a directory (or an ancestor) from the index.
    if len(index) != expected_count:
        raise GitError("Another index entry blocks the selected path.")
    if any(f.index != f.after_index for f in files):
        index.write()
    if checkout:
        _checkout(repo, index_path, output, checkout)
    versions = {f.path: _version(output / f.path) for f in files}
    if any(versions[path] is None for path in checkout):
        raise GitError("Git skipped a selected file. Check your sparse checkout settings.")
    return versions


def _publish(source: Path | None, target: Path, *, exists: bool) -> None:
    if source is None:
        if exists:
            target.unlink()
    elif exists:
        os.replace(source, target)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        # Exclusive creation protects files recreated between validation and publish.
        if os.name == "nt":
            source.rename(target)
        else:
            os.link(source, target)


def _rollback(
    root: Path, temp: Path, applied: list[str], desired: dict[str, _Version | None],
    expected: dict[str, _Version | None],
) -> None:
    """Preserve recovery files if another process prevents a complete rollback."""
    failed = []
    for path in reversed(applied):
        try:
            target = _target(root, path)
            if _version(target) != desired[path]:
                failed.append(path)
                continue
            source = temp / "rollback" / path if expected[path] is not None else None
            _publish(source, target, exists=desired[path] is not None)
        except (OSError, GitError):
            failed.append(path)
    if failed:
        recovery = temp.with_name("discard-recovery-" + temp.name)
        temp.rename(recovery)
        raise GitError(f"Unable to roll back {failed!r}. Recover files from {recovery}.")


def _apply(
    repo: pygit2.Repository, paths: tuple[str, ...], limit: int,
    snapshot: DiscardSnapshot | None = None, *, undo: bool = False,
    expected_head: str | None = None, scope: DiscardScope | None = None,
    selection: dict[str, pygit2.IndexEntry | None] | None = None,
) -> DiscardSnapshot | None:
    lock = Path(repo.path) / "index.lock"
    live = lock.with_name("index")
    owned = False
    try:
        identity = _identity(repo)
        if expected_head is not None and identity[-1] != expected_head:
            raise GitError("HEAD changed since discard was requested.")
        if snapshot is not None and identity != snapshot.identity:
            raise GitError("Repository, branch or HEAD changed since discard.")
        root = Path(repo.workdir).resolve()
        with TemporaryDirectory(dir=repo.path, ignore_cleanup_errors=True) as temp:
            candidate = Path(temp) / "index"
            output = Path(temp) / "output"
            with lock.open("xb"):
                owned = True
            if not live.is_file():
                raise GitError("Cannot discard changes without an existing Git index.")
            shutil.copyfile(live, candidate)
            index = pygit2.Index(str(candidate))
            if index.conflicts is not None:
                raise GitError("Resolve conflicts before discarding files.")
            if snapshot is None:
                repo.index.read(force=True)
                files = (
                    _capture_selection(repo, index, selection, require_clean=True)
                    if selection is not None else _capture(repo, index, paths, limit, scope)
                )
                if not files:
                    return None
            else:
                files = snapshot.files
            desired = _prepare(repo, candidate, index, output, files, undo=undo)
            if snapshot is None:
                snapshot = DiscardSnapshot(identity, files, desired)
            expected = snapshot.after if undo else {f.path: f.before for f in files}
            if desired != ({f.path: f.before for f in files} if undo else snapshot.after):
                raise GitError("Checkout result changed since the previous operation.")
            write_index = any(f.index != f.after_index for f in files)
            if write_index:
                shutil.copyfile(candidate, lock)
            # Keep rollback copies only while publishing. History stores the bounded
            # original bytes and the index entries, never the entire Git index.
            changes = [p for p in expected if expected[p] != desired[p]]
            for path in expected:
                target = _target(root, path)
                if _version(target) != expected[path]:
                    raise GitError(f"File changed on disk: {path!r}. Changes have been kept.")
                if expected[path] is not None and expected[path] != desired[path]:
                    backup = Path(temp) / "rollback" / path
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(target, backup)
            applied = []
            try:
                for path in changes:
                    target = _target(root, path)
                    if _version(target) != expected[path]:
                        raise GitError(f"File changed on disk: {path!r}.")
                    source = output / path if desired[path] is not None else None
                    _publish(source, target, exists=expected[path] is not None)
                    applied.append(path)
                if identity != _identity(repo):
                    raise GitError("HEAD changed while discarding files.")
                if write_index:
                    os.replace(lock, live)
                    owned = False
            except Exception:
                _rollback(root, Path(temp), applied, desired, expected)
                raise
            repo.index.read(force=True)
            return snapshot
    except (OSError, KeyError, ValueError, pygit2.GitError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"Could not discard or restore files: {exc}") from exc
    finally:
        if owned:
            try:
                lock.unlink(missing_ok=True)
            except OSError as exc:
                raise GitError(f"Cannot remove the discard index lock: {exc}") from exc


def discard_files(
    repo: RepositoryManager | pygit2.Repository, paths: tuple[str, ...], limit: int,
    expected_head: str | None, scope: DiscardScope | None = None,
) -> DiscardSnapshot | None:
    if type(limit) is not int or limit < 0:
        raise GitError("Discard requires a non-negative undo backup limit.")
    with unwrap(repo) as r:
        return _apply(r, paths, limit, expected_head=expected_head, scope=scope)
