"""Checked application of one complete diff to either disk or the index."""
from __future__ import annotations

import hashlib
import logging
import os
import shutil
import stat
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import pygit2

from src.core.discard import _publish, _rollback, _version
from src.core.exceptions import GitError
from src.core.patch_paths import patch_parents, patch_paths, safe_patch_path
from src.core.patch_simulation import LIMIT, REGULAR, Files, PatchFile, read_blobs, simulate
from src.core.patches import MAX_PATCH_BYTES
from src.core.rebase_plan import _run
from src.core.reflog import _is_link
from src.core.repository import RepositoryManager
from src.core.worktree_inventory import WorktreeInfo, _locate, common_git_dir
from src.core.worktree_operations import _windows_delete_check, common_worktree_lock

_LOG = logging.getLogger(__name__)
_STALE = "The patch, repository, index or files changed. Check the patch again."
_OPTIONS = ("-c", f"core.hooksPath={os.devnull}", "-c", "core.splitIndex=false",
            "-c", "core.untrackedCache=false", "-c", "submodule.recurse=false")


@dataclass(frozen=True)
class PatchCheck:
    target: str
    paths: tuple[str, ...]
    identity: tuple
    patch_digest: bytes
    index_digest: bytes
    before: tuple
    after: tuple


@dataclass(frozen=True)
class _State:
    files: Files
    other: tuple  # fingerprints of the untouched side for these paths

    @property
    def key(self) -> tuple:
        return tuple(_key(file) for file in self.files), self.other


@dataclass(frozen=True)
class PatchSnapshot:
    check: PatchCheck
    before: _State
    after: _State
    directories: tuple[str, ...]


@contextmanager
def _errors():
    try:
        yield
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, IndexError, StopIteration,
            pygit2.GitError) as exc:
        raise GitError(f"Cannot apply the patch safely: {exc}") from exc


def _key(file: PatchFile | None) -> tuple | None:
    if file is None:
        return None
    return file.mode, hashlib.sha256(file.data).digest()


def _root(repo: RepositoryManager) -> Path:
    if not repo.storage.workdir:
        raise GitError("Apply a patch in a non-bare checkout.")
    return Path(repo.storage.workdir).resolve(strict=True)


def _identity(repo: RepositoryManager) -> tuple:
    root = _root(repo)
    admin = Path(repo.storage.path)
    common = common_git_dir(repo)
    worktree = _locate(WorktreeInfo(
        path=str(root), common_dir=common, is_main=admin == Path(common),
    ), check_operation=False)
    if Path(worktree.git_dir) != admin:
        raise GitError("Cannot patch a redirected Git directory.")
    markers = ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD",
               "REVERT_HEAD", "sequencer", "BISECT_LOG", "BISECT_START", "HEAD.lock",
               "MERGE_AUTOSTASH", "AUTOSTASH")
    if any(os.path.lexists(admin / name) for name in markers):
        raise GitError("Finish the current Git operation before applying patches.")
    for path in (admin / "HEAD", admin / "index"):
        if os.path.lexists(path):
            info = path.lstat()
            if _is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise GitError(f"Cannot patch with a redirected {path.name}.")
    sha, _ = repo.head_info()
    if sha and not (admin / "index").is_file():
        raise GitError("The Git index is missing.")
    return (root, worktree.root_id, admin, worktree.git_dir_id, common,
            (admin / "HEAD").read_bytes(), sha)


def _entries(repo: RepositoryManager, index: Path | None = None) -> dict[str, bytes]:
    records = _run(repo, *_OPTIONS, "ls-files", "-v", "--stage", "-z", index=index)
    entries = {}
    for row in records.split(b"\0"):
        if row:
            meta, path = row.split(b"\t", 1)
            if not meta.endswith(b" 0"):
                raise GitError("Resolve all index conflicts before applying patches.")
            entries[os.fsdecode(path)] = meta
    # An intent-to-add placeholder and a staged empty file share an object ID.
    # Include the difference in the preview digest and reject changes to placeholders.
    empty = hashlib.new("sha256" if repo.cli else "sha1", b"blob 0\0").hexdigest().encode()
    if empty in records:
        diff = (*_OPTIONS, "diff", "--cached", "--name-only", "-z", "--no-renames",
                "--no-ext-diff", "--no-textconv")
        visible = _run(repo, *diff, "--ita-visible-in-index", index=index)
        staged = _run(repo, *diff, "--ita-invisible-in-index", index=index)
        for path in set(visible.split(b"\0")).difference(staged.split(b"\0")):
            name = os.fsdecode(path)
            entries[name] = b"I" + entries[name][1:]
    return entries


def _disk_files(files: list[Path]) -> Files:
    remaining = MAX_PATCH_BYTES
    result = []
    for path in files:
        try:
            info = path.lstat()
        except FileNotFoundError:
            result.append(None)
            continue
        if info.st_mode & (stat.S_ISUID | stat.S_ISGID):
            raise GitError("Cannot patch files with special permission bits.")
        if info.st_size > remaining:
            raise GitError(LIMIT)
        with path.open("rb") as stream:
            data = stream.read(remaining + 1)
        remaining -= len(data)
        if remaining < 0:
            raise GitError(LIMIT)
        if b"\0" in data:
            raise GitError("Binary files cannot be edited by a text patch.")
        if not os.path.samestat(info, path.lstat()) or len(data) != info.st_size:
            raise GitError(_STALE)
        result.append(PatchFile(stat.S_IMODE(info.st_mode), data))
    return tuple(result)


def _capture(
    repo: RepositoryManager, paths: tuple[str, ...], target: str, entries: dict[str, bytes],
) -> _State:
    root = _root(repo)
    disk = [safe_patch_path(root, path) for path in paths]
    admin = Path(repo.storage.path)
    common = Path(common_git_dir(repo))
    if any(file.is_relative_to(admin) or file.is_relative_to(common) for file in disk):
        raise GitError("Cannot apply a patch to Git metadata.")
    names = set(paths)
    touched = {p.casefold() for p in paths}
    parents = {parent for p in touched for parent in patch_parents(p)}
    for name in entries:
        key = name.casefold()
        if name not in names and (key in touched or key in parents or any(
                parent in touched for parent in patch_parents(key))):
            raise GitError(f"An existing index path conflicts with this patch: {name!r}.")
    selected = tuple(entries.get(p) for p in paths)
    ids = []
    for meta in selected:
        if meta is not None:
            flag, mode, oid, _ = meta.split()
            if flag != b"H" or int(mode, 8) not in REGULAR:
                raise GitError("Cannot patch links, submodules or special index entries.")
            ids.append(oid)
    if target == "worktree":
        return _State(_disk_files(disk), selected)
    blobs = iter(read_blobs(ids, lambda arg, body: _run(
        repo, *_OPTIONS, "cat-file", arg, input_data=body,
    )))
    files = tuple(PatchFile(int(meta.split()[1], 8), next(blobs)) if meta else None
                  for meta in selected)
    return _State(files, tuple(_version(p) for p in disk))


def _endings(repo: RepositoryManager, paths: tuple[str, ...], source: Files) -> tuple[str, ...]:
    """Keep existing physical EOLs, using Git's checkout policy for new files."""
    data = b"".join(os.fsencode(name) + b"\0" for name in paths)
    attrs = _run(repo, *_OPTIONS, "check-attr", "-z", "--stdin", "filter", "ident",
                 "working-tree-encoding", "text", "eol", input_data=data).split(b"\0")
    settings = {}
    for i in range(0, len(attrs) - 1, 3):
        path, key, value = attrs[i:i + 3]
        settings.setdefault(os.fsdecode(path), {})[key] = value
    config = _run(repo, *_OPTIONS, "config", "-z", "--get-regexp", r"^core\.(autocrlf|eol)$",
                  allowed=(0, 1))
    values = dict(row.lower().split(b"\n", 1) for row in config.split(b"\0") if b"\n" in row)
    auto = values.get(b"core.autocrlf", b"false")
    result = []
    for name, file in zip(paths, source, strict=True):
        attr = settings[name]
        if any(attr[k] not in (b"unset", b"unspecified")
               for k in (b"filter", b"ident", b"working-tree-encoding")):
            raise GitError("Cannot safely apply a patch through custom Git filters.")
        text, eol = attr[b"text"], attr[b"eol"]
        if text == b"unset" or (text == eol == b"unspecified" and auto in (b"false", b"0")):
            result.append("raw")
            continue
        if file and b"\n" in file.data:
            if b"\r\n" in file.data and b"\n" in file.data.replace(b"\r\n", b""):
                raise GitError("Mixed line endings cannot be safely normalized in this patch.")
            crlf = b"\r\n" in file.data
        elif eol in (b"lf", b"crlf"):
            crlf = eol == b"crlf"
        elif auto in (b"true", b"1", b"input"):
            crlf = auto != b"input"
        else:
            crlf = values.get(b"core.eol", b"crlf" if os.name == "nt" else b"lf") == b"crlf"
        result.append("crlf" if crlf else "lf")
    return tuple(result)


def _working_result(
    repo: RepositoryManager, paths: tuple[str, ...], before: _State, data: bytes, fmt: str,
) -> Files:
    endings = _endings(repo, paths, before.files)
    source = []
    for file, meta, eol in zip(before.files, before.other, endings, strict=True):
        if not file:
            source.append(None)
            continue
        mode = int(meta.split()[1], 8)
        clean = file.data.replace(b"\r\n", b"\n") if eol != "raw" else file.data
        source.append(PatchFile(mode, clean))
    result = simulate(fmt, data, paths, tuple(source))
    files = []
    for file, old, base, eol in zip(result, before.files, source, endings, strict=True):
        if not file:
            files.append(None)
            continue
        mode = old.mode if old else (0o666 if os.name == "nt" else 0o644)
        if file.mode != (base.mode if base else 0o100644):
            if os.name == "nt":
                raise GitError("Apply executable mode changes to the index on Windows.")
            mode = mode | 0o111 if file.mode == 0o100755 else mode & ~0o111
        content = file.data
        if eol == "crlf":
            content = content.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        files.append(PatchFile(mode, content))
    return tuple(files)


def _prepare(repo: RepositoryManager, data: bytes, target: str) -> PatchSnapshot:
    if target not in ("index", "worktree"):
        raise GitError("Choose the index or worktree as the patch target.")
    paths = patch_paths(data)
    identity = _identity(repo)
    root = _root(repo)
    entries = _entries(repo)
    before = _capture(repo, paths, target, entries)
    directories = set()
    for path in paths:
        destination = root / path
        if path not in entries and destination.exists():
            raise GitError(f"An untracked file blocks the patch: {path!r}.")
        if target == "worktree" and path in entries and not destination.exists():
            raise GitError(f"Locally deleted file blocks the patch: {path!r}.")
        for parent in destination.parents:
            if parent == root or parent.exists():
                break
            directories.add(parent.relative_to(root).as_posix())
    fmt = "sha256" if repo.cli else "sha1"
    files = (simulate(fmt, data, paths, before.files) if target == "index"
             else _working_result(repo, paths, before, data, fmt))
    if sum(len(file.data) for file in files if file) > MAX_PATCH_BYTES:
        raise GitError(LIMIT)
    after = _State(files, before.other)
    if before == after:
        raise GitError("The selected patch has no effect.")
    digest = hashlib.sha256()
    for name, meta in entries.items():
        digest.update(meta + b"\t" + os.fsencode(name) + b"\0")
    check = PatchCheck(target, paths, identity, hashlib.sha256(data).digest(),
                       digest.digest(), before.key, after.key)
    return PatchSnapshot(check, before, after, tuple(sorted(directories, reverse=True)))


@contextmanager
def _index_lock(repo: RepositoryManager):
    _identity(repo)
    lock = Path(repo.storage.path) / "index.lock"
    with lock.open("xb") as stream:
        identity = os.fstat(stream.fileno())
    try:
        yield
    finally:
        try:
            current = lock.lstat()
            if os.path.samestat(identity, current) and not current.st_size:
                lock.unlink()
        except OSError:
            _LOG.warning("Could not release %s", lock, exc_info=True)


def _verify(repo: RepositoryManager, check: PatchCheck, expected: _State) -> dict[str, bytes]:
    if _identity(repo) != check.identity:
        raise GitError(_STALE)
    entries = _entries(repo)
    if _capture(repo, check.paths, check.target, entries) != expected:
        raise GitError(_STALE)
    return entries


def _update_index(
    repo: RepositoryManager, check: PatchCheck, before: _State, after: _State,
) -> None:
    live = Path(repo.storage.path) / "index"
    original = _verify(repo, check, before)
    desired = original.copy()
    with TemporaryDirectory(
        dir=live.parent, prefix="git-py-idx-", ignore_cleanup_errors=True,
    ) as directory:
        candidate = Path(directory) / "candidate"
        backup = Path(directory) / "original"
        if live.exists():
            shutil.copy(live, backup)
            shutil.copyfile(backup, candidate)
        records = bytearray()
        for path, file in zip(check.paths, after.files, strict=True):
            if file:
                oid = _run(repo, *_OPTIONS, "hash-object", "-w", "--no-filters", "--stdin",
                           input_data=file.data).strip()
                record = f"{file.mode:o} ".encode() + oid
                desired[path] = b"H " + record + b" 0"
            else:
                record = b"0 " + b"0" * (64 if repo.cli else 40)
                desired.pop(path)
            records.extend(record + b"\t" + os.fsencode(path) + b"\0")
        _run(repo, *_OPTIONS, "update-index", "-z", "--index-info", index=candidate,
             input_data=bytes(records))
        if backup.exists():
            shutil.copymode(backup, candidate)
        if _entries(repo, candidate) != desired:
            raise GitError("The patch would change unrelated index entries.")
        if _verify(repo, check, before) != original:
            raise GitError(_STALE)
        published = _version(candidate)
        os.replace(candidate, live)
        try:
            if _verify(repo, check, after) != desired:
                raise GitError(_STALE)
        except Exception:
            try:
                if _version(live) != published:
                    raise GitError(_STALE)
                if backup.exists():
                    os.replace(backup, live)
                else:
                    live.unlink()
            except (OSError, GitError) as exc:
                recovery = live.with_name("patch-recovery-" + Path(directory).name)
                Path(directory).rename(recovery)
                raise GitError(f"Cannot restore the index. Recover it from {recovery}.") from exc
            raise
        if not repo.cli:
            try:
                repo.repo.index.read(force=True)
            except (OSError, ValueError, pygit2.GitError):
                _LOG.warning("Cannot refresh the published index", exc_info=True)


def _stage(path: Path, file: PatchFile) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(file.data)
    path.chmod(file.mode)


def _update_worktree(
    repo: RepositoryManager, snapshot: PatchSnapshot, before: _State, after: _State,
) -> None:
    root, check = _root(repo), snapshot.check
    expected = dict(zip(check.paths, map(_key, before.files), strict=True))
    desired = dict(zip(check.paths, map(_key, after.files), strict=True))
    with TemporaryDirectory(
        dir=root, prefix=".git-py-patch-", ignore_cleanup_errors=True,
    ) as directory:
        temp = Path(directory)
        for path, old, new in zip(check.paths, before.files, after.files, strict=True):
            if old:
                _windows_delete_check(safe_patch_path(root, path))
                _stage(temp / "rollback" / path, old)
            if new:
                _stage(temp / "out" / path, new)
        _verify(repo, check, before)
        applied = []
        try:
            for path in check.paths:
                target = safe_patch_path(root, path)
                if _version(target) != expected[path]:
                    raise GitError(_STALE)
                source = temp / "out" / path if desired[path] else None
                _publish(source, target, exists=expected[path] is not None)
                applied.append(path)
                # On POSIX, exclusive publication uses link(2). Drop the staging
                # link before post-checking the target's single-link invariant.
                if os.name != "nt" and source and expected[path] is None:
                    source.unlink()
            _verify(repo, check, after)
        except Exception:
            _rollback(root, temp, applied, desired, expected)
            raise
        finally:
            for name in snapshot.directories:
                with suppress(OSError, RuntimeError):
                    folder = root / name
                    if folder.resolve() == folder:
                        folder.rmdir()


def _write(repo: RepositoryManager, snapshot: PatchSnapshot, undo: bool) -> None:
    check = snapshot.check
    before, after = snapshot.before, snapshot.after
    if (check.target not in ("index", "worktree") or before.key != check.before
            or after.key != check.after
            or set(snapshot.directories).difference(
                parent for path in check.paths for parent in patch_parents(path))):
        raise GitError("Invalid patch snapshot.")
    if undo:
        before, after = after, before
    if snapshot.check.target == "index":
        _update_index(repo, snapshot.check, before, after)
    else:
        _update_worktree(repo, snapshot, before, after)


def check_patch(repo: RepositoryManager, data: bytes, target: str) -> PatchCheck:
    """Simulate all hunks together. Do not write to the real checkout or object store."""
    with _errors(), common_worktree_lock(repo):
        return _prepare(repo, data, target).check


def apply_patch(repo: RepositoryManager, data: bytes, check: PatchCheck) -> PatchSnapshot:
    """Rebuild the candidate under the writer lock and bind it to the checked bytes."""
    with _errors(), common_worktree_lock(repo), _index_lock(repo):
        if not isinstance(check, PatchCheck) or hashlib.sha256(data).digest() != check.patch_digest:
            raise GitError(_STALE)
        snapshot = _prepare(repo, data, check.target)
        if check != snapshot.check:
            raise GitError(_STALE)
        _write(repo, snapshot, False)
        return snapshot


def restore_patch(repo: RepositoryManager, snapshot: PatchSnapshot, *, undo: bool) -> None:
    """Restore one exact side while preserving all unrelated staging and local files."""
    with _errors(), common_worktree_lock(repo), _index_lock(repo):
        _write(repo, snapshot, undo)
