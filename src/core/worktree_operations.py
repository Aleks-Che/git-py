"""Guarded operations on registered checkouts, shared by SHA-1 and SHA-256."""
from __future__ import annotations

import hashlib
import os
import re
import stat
import threading
import uuid
import weakref
from contextlib import contextmanager
from dataclasses import replace
from functools import lru_cache
from pathlib import Path

from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.core.sha256_repository import _git
from src.core.worktree_inventory import WorktreeInfo, common_git_dir, list_worktrees

_STALE = "The worktree, its HEAD or its lock changed. Refresh the worktree list."
_UNSAFE = "This worktree contains changes or local data. Keep it and review the files first."
_LOCKS = weakref.WeakValueDictionary()
_LOCKS_GUARD = threading.Lock()


def _run(root: str, args: list[str]) -> bytes:
    return _git(root, args, env={
        "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
    })


def common_worktree_lock(manager: RepositoryManager) -> threading.RLock:
    """Serialize writers across tabs, including tabs opened on different linked roots."""
    key = os.path.normcase(os.path.realpath(common_git_dir(manager)))
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.RLock())


@contextmanager
def _mutation(manager: RepositoryManager):
    try:
        with common_worktree_lock(manager):
            root = manager.storage.workdir
            if not root:
                raise GitError("Worktree changes require a non-bare repository.")
            yield root
    except (OSError, ValueError, RuntimeError) as exc:
        raise GitError(f"Cannot change worktree: {exc}") from exc


def _find(manager: RepositoryManager, path: str, *, inspect: bool = False) -> WorktreeInfo:
    entries = list_worktrees(manager, inspect=inspect, inspect_path=path)
    found = [e for e in entries if Path(e.path) == Path(path)]
    if len(found) != 1:
        raise GitError(_STALE)
    return found[0]


def _checked(
    manager: RepositoryManager, expected: WorktreeInfo, *, inspect: bool = False,
) -> WorktreeInfo:
    entry = _find(manager, expected.path, inspect=inspect)
    if entry.is_main:
        raise GitError("The primary worktree cannot be removed or locked.")
    if (not entry.available or not entry.root_id or not entry.git_dir_id
            or entry.prunable or entry.missing):
        raise GitError(entry.error or "The linked worktree is missing or unavailable.")
    fields = ("path", "branch", "sha", "locked", "lock_reason", "git_dir", "common_dir",
              "root_id", "git_dir_id", "is_current", "is_main")
    if any(getattr(entry, key) != getattr(expected, key) for key in fields):
        raise GitError(_STALE)
    return entry


def _change_lock(
    root: str, entry: WorktreeInfo, lock: bool, reason: str = "",
) -> WorktreeInfo:
    if entry.locked == lock:
        raise GitError(_STALE)
    reason = reason.strip() if lock else ""
    if "\0" in reason:
        raise GitError("The lock reason contains a NUL character.")
    args = ["worktree", "lock" if lock else "unlock"]
    if reason:
        args += ["--reason", reason]
    _run(root, [*args, "--", entry.path])
    return replace(entry, locked=lock, lock_reason=reason)


def lock_worktree(
    manager: RepositoryManager, entry: WorktreeInfo, reason: str = "",
) -> WorktreeInfo:
    with _mutation(manager) as root:
        return _change_lock(root, _checked(manager, entry), True, reason)


def unlock_worktree(manager: RepositoryManager, entry: WorktreeInfo) -> WorktreeInfo:
    with _mutation(manager) as root:
        return _change_lock(root, _checked(manager, entry), False)


def _verify_source(
    root: str, entries: list[WorktreeInfo], branch: str | None, sha: str,
) -> None:
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha):
        raise GitError("Select a complete commit ID.")
    if branch is not None:
        if not branch or branch.startswith("-") or branch in ("HEAD", "@"):
            raise GitError("Choose an existing local branch.")
        if any(e.branch == branch for e in entries):
            raise GitError(f"Branch {branch!r} is already checked out in a worktree.")
        ref = f"refs/heads/{branch}"
        _run(root, ["check-ref-format", ref])
        current = _run(root, ["show-ref", "--hash", "--verify", ref])
    else:
        current = _run(root, ["rev-parse", "--verify", "--end-of-options", sha + "^{commit}"])
    if current.strip() != sha.encode("ascii"):
        raise GitError("The selected branch or commit changed. Refresh the worktree list.")


def _new_path(manager: RepositoryManager, entries: list[WorktreeInfo], path: str) -> Path:
    target = Path(path)
    if (not target.is_absolute() or ".." in target.parts or not target.name
            or target.resolve() != target or not target.parent.is_dir()):
        raise GitError("Choose an absolute path in an existing directory without symbolic links.")
    if os.path.lexists(target):
        raise GitError("The worktree path is already occupied. Choose a new directory.")
    others = [Path(e.path) for e in entries] + [Path(common_git_dir(manager))]
    if any(target.is_relative_to(p) or p.is_relative_to(target) for p in others):
        raise GitError("Choose a path outside the existing worktrees and Git directory.")
    return target


@lru_cache(maxsize=1)
def _windows_api():
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.restype = wintypes.HANDLE
    open_file.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    return kernel, wintypes.HANDLE(-1).value


def _windows_delete_check(path: Path) -> None:
    """Probe DELETE sharing before Git can start removing any neighbouring files."""
    if os.name != "nt":
        return
    kernel, invalid = _windows_api()
    # DELETE, FILE_SHARE_READ | WRITE | DELETE, OPEN_EXISTING, BACKUP_SEMANTICS
    handle = kernel.CreateFileW(str(path), 0x10000, 7, None, 3, 0x02000000, None)
    if handle == invalid:
        raise GitError(f"Close files and terminals using {path!s} before removing this worktree.")
    kernel.CloseHandle(handle)


def _check_path(path: Path) -> bool:
    info = path.lstat()
    if (not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise GitError(f"Cannot safely remove a link or special file: {path!s}.")
    _windows_delete_check(path)
    return stat.S_ISDIR(info.st_mode)


def _check_admin(entry: WorktreeInfo) -> None:
    """Removing a linked worktree also deletes its private Git directory."""
    admin = Path(entry.git_dir)
    if (admin.parent != Path(entry.common_dir) / "worktrees" or not _check_path(admin)
            or admin.resolve() != admin):
        raise GitError(_STALE)
    files = {"HEAD", "ORIG_HEAD", "index", "commondir", "gitdir", "logs/HEAD"}
    pending = [admin]
    while pending:
        for path in pending.pop().iterdir():
            directory = _check_path(path)
            allowed = {"logs", "refs", "refs/worktree"} if directory else files
            if path.relative_to(admin).as_posix() not in allowed:
                raise GitError(f"The worktree has local Git data or an active lock: {path.name}.")
            if directory:
                pending.append(path)


def _verify_file(path: Path, oid: bytes) -> None:
    """Detect stat-cache hits, lossy clean filters and edits hidden from status."""
    size = path.stat().st_size
    algorithm = "sha1" if len(oid) == 40 else "sha256"
    digest = hashlib.new(algorithm, f"blob {size}\0".encode())
    newlines = 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 256), b""):
            digest.update(chunk)
            newlines += chunk.count(b"\n")
    if digest.hexdigest().encode() == oid:
        return
    # CRLF checkouts may legitimately differ from the stored LF blob.
    # Only accept a byte-exact match after this one reversible conversion.
    digest = hashlib.new(algorithm, f"blob {size - newlines}\0".encode())
    pending = b""
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 256), b""):
            chunk = pending + chunk
            pending = b"\r" if chunk.endswith(b"\r") else b""
            chunk = chunk.removesuffix(pending)
            if chunk.count(b"\r\n") != chunk.count(b"\n"):
                raise GitError(_UNSAFE)
            digest.update(chunk.replace(b"\r\n", b"\n"))
    digest.update(pending)
    if digest.hexdigest().encode() != oid:
        raise GitError(_UNSAFE)


def _check_files(entry: WorktreeInfo) -> None:
    root = Path(entry.path)
    if not _check_path(root) or root.resolve() != root:
        raise GitError(_STALE)
    tracked = {}
    directories = set()
    for record in _run(entry.path, ["ls-files", "-v", "--stage", "-z"]).split(b"\0"):
        if not record:
            continue
        metadata, raw_path = record.split(b"\t", 1)
        flag, mode, oid, stage = metadata.split()
        if flag != b"H" or mode not in (b"100644", b"100755") or stage != b"0":
            raise GitError("Cannot remove submodules, links or entries with special index flags.")
        path = root / os.fsdecode(raw_path)
        if path in tracked or not path.is_relative_to(root) or ".." in path.parts:
            raise GitError("An index entry cannot be represented safely on this filesystem.")
        tracked[path] = oid
        directories.update(path.parents)
    todo = [root]
    while todo:
        for path in todo.pop().iterdir():
            if _check_path(path):
                if path not in directories:
                    raise GitError(_UNSAFE)
                todo.append(path)
            elif path != root / ".git":
                if path not in tracked:
                    raise GitError(_UNSAFE)
                _verify_file(path, tracked.pop(path))
    if tracked:
        raise GitError(_UNSAFE)


def remove_worktree(manager: RepositoryManager, entry: WorktreeInfo) -> None:
    """Only Git removes checkouts. Never force, prune or recurse on failure."""
    with _mutation(manager) as root:
        current = _checked(manager, entry, inspect=True)
        if current.is_current or current.locked or not current.sha:
            raise GitError("Cannot remove a current, locked or unborn worktree.")
        if not current.clean or (entry.count >= 0 and not entry.clean):
            raise GitError(_UNSAFE)
        _check_admin(current)
        _check_files(current)
        manager.release_handles()
        # Git's own remove check ignores ignored files. Recheck after the
        # potentially lengthy sharing/content scan, immediately before removal.
        if not _checked(manager, current, inspect=True).clean:
            raise GitError(_STALE)
        _run(root, ["worktree", "remove", "--", current.path])


def add_worktree(
    manager: RepositoryManager, path: str, branch: str | None, sha: str,
) -> WorktreeInfo:
    """Reserve a new directory and use a temporary Git lock to identify our own add."""
    with _mutation(manager) as root:
        entries = list_worktrees(manager, inspect=False)
        target = _new_path(manager, entries, path)
        _verify_source(root, entries, branch, sha)
        token = f"git-py add {uuid.uuid4().hex}"
        args = ["worktree", "add", "--lock", "--reason", token, "--no-guess-remote"]
        if branch is None:
            args.append("--detach")
        target.mkdir()
        reserved = target.stat()
        try:
            _run(root, [*args, "--", str(target), branch or sha])
            created = _find(manager, str(target), inspect=True)
            if (not created.available or not created.locked or created.lock_reason != token
                    or created.branch != branch or created.sha != sha
                    or not os.path.samestat(reserved, target.stat())):
                raise GitError(_STALE)
            return _change_lock(root, created, False)
        except (GitError, OSError, ValueError) as exc:
            # A failing post-checkout hook can leave a fully registered checkout.
            # Keep anything we cannot prove is ours, or that has acquired local data.
            if os.path.lexists(target):
                try:
                    if not os.path.samestat(reserved, target.lstat()):
                        raise GitError(_STALE)
                    if not any(target.iterdir()):
                        target.rmdir()
                    else:
                        added = _find(manager, str(target), inspect=True)
                        if not added.available or not added.locked or added.lock_reason != token:
                            raise GitError(_STALE)
                        added = _change_lock(root, added, False)
                        if added.branch != branch or added.sha != sha:
                            raise GitError(_STALE)
                        remove_worktree(manager, added)
                except (GitError, OSError, ValueError) as cleanup:
                    raise GitError(
                        f"Add failed: {exc}. Check {target!s} before retrying: {cleanup}"
                    ) from exc
            raise
