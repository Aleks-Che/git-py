"""Recover a literal local commit without resolving a revision or moving HEAD."""
from __future__ import annotations

import logging
import os
import re
import stat
import subprocess
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryFile
from threading import Timer

import pygit2

from src.core.branch_deletion import local_branch_settings
from src.core.exceptions import GitError, InvalidRefError
from src.core.reflog import _directories, _is_link, _snapshot, _valid_ref
from src.core.repository import RepositoryManager
from src.core.sha256_repository import _git
from src.core.worktree_inventory import list_worktrees
from src.core.worktree_operations import common_worktree_lock

_LOG = logging.getLogger(__name__)
_ENV = {
    "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0",
    "GIT_NO_REPLACE_OBJECTS": "1",
}
_OID = re.compile(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?")
_Version = tuple[int, int, int, int, int, bytes]


@dataclass(frozen=True)
class RecoveryVersion:
    """Keep enough evidence to reject a branch recreated at the same commit."""

    common: Path
    loose: _Version | None
    log: _Version | None

    def matches(self, other: RecoveryVersion) -> bool:
        if self.common != other.common or self.log != other.log:
            return False
        # Packing can remove an unchanged loose ref. Its own unchanged log
        # still identifies it. With logging disabled, require the loose file.
        if self.log is not None and other.loose is None:
            return True
        return self.loose is not None and self.loose == other.loose


def _file_version(common: Path, ref: str) -> _Version | None:
    path = common
    for part in ref.split("/"):
        path /= part
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if _is_link(info):
            raise GitError(f"Cannot write a redirected reference or reflog: {ref!r}.")
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise GitError(f"Expected a regular reference or reflog at {ref!r}.")
    with path.open("rb", buffering=0) as stream:
        return _snapshot(stream, info)


def _version(common: Path, ref: str) -> RecoveryVersion:
    return RecoveryVersion(common, _file_version(common, ref), _file_version(common, "logs/" + ref))


def _run(repo: RepositoryManager, *args: str, **kwargs) -> bytes:
    storage = repo.storage
    return _git(storage.workdir or storage.path, [
        f"--git-dir={storage.path}", "-c", "core.fsmonitor=false", *args,
    ], env=_ENV, **kwargs)


@contextmanager
def _prepared(repo: RepositoryManager, ref: str, target: str, *, undo: bool):
    """Recheck identity *after* Git locks the ref, before authorizing commit.

    An old OID alone can match a newly substituted symbolic reference to the
    same commit, even with --no-deref. A one-shot update-ref cannot guard this.
    """
    storage = repo.storage
    command = [
        "git", "--no-pager", "--no-optional-locks", f"--git-dir={storage.path}",
        "-c", "core.fsmonitor=false", "update-ref", "--stdin", "--no-deref",
        "-m", "branch: recover from reflog",
    ]
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    action = "delete" if undo else "create"
    with TemporaryFile() as errors, subprocess.Popen(
        command, cwd=storage.workdir, env={**env, **_ENV, "LC_ALL": "C"},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    ) as process:
        # Bound both the initial prepare handshake and the final reply.
        timeout = Timer(20, process.kill)
        timeout.start()
        try:
            process.stdin.write(f"start\n{action} {ref} {target}\nprepare\n".encode())
            process.stdin.flush()
            if (process.stdout.readline() != b"start: ok\n"
                    or process.stdout.readline() != b"prepare: ok\n"):
                errors.seek(0)
                raise GitError(errors.read(8192).decode("utf-8", "replace").strip()
                               or "Git could not prepare the recovery transaction.")
            accepted = False
            try:
                yield
                accepted = True
            finally:
                process.stdin.write(b"commit\n" if accepted else b"abort\n")
                process.stdin.flush()
            if process.stdout.readline() != b"commit: ok\n":
                raise GitError("Git could not commit the recovery transaction.")
        finally:
            with suppress(BrokenPipeError):
                process.stdin.close()
            process.wait()
            timeout.cancel()
            timeout.join()


def _verify_commit(repo: RepositoryManager, sha: str) -> str:
    if not isinstance(sha, str) or not _OID.fullmatch(sha) or not sha.strip("0"):
        raise GitError("Reflog recovery requires a full commit ID.")
    sha = sha.lower()
    # A 40-digit prefix in a SHA-256 repository may resolve. Require exact
    # identity and object type, without peeling tags or accepting replacements.
    result = _run(repo, "cat-file", "--batch-check=%(objectname) %(objecttype)",
                  input_data=f"{sha}\n".encode("ascii"))
    if result != f"{sha} commit\n".encode("ascii"):
        raise GitError(f"Commit {sha} is unavailable locally or has expired.")
    return sha


def _branch_ref(name: str) -> str:
    ref = f"refs/heads/{name}"
    if (not isinstance(name, str) or not name or name.upper() in ("HEAD", "@")
            or name.startswith(("-", "refs/")) or "\0" in name or _OID.fullmatch(name)
            or not _valid_ref(ref)):
        raise InvalidRefError("Enter a valid short local branch name, for example recovered/topic.")
    return ref


def _same_ref(a: str, b: str) -> bool:
    return os.path.normcase(a) == os.path.normcase(b)


def _check_destination(repo: RepositoryManager, ref: str, expected: str | None) -> None:
    # for-each-ref skips dangling symrefs, which must also be left untouched.
    symbolic = _run(repo, "symbolic-ref", "--quiet", "--no-recurse", ref, allowed=(0, 1))
    if symbolic:
        raise GitError(f"Cannot change symbolic reference {ref!r}.")
    rows = _run(repo, "for-each-ref", "--ignore-case", "--format=%(refname)%00%(objectname)",
                ref)
    for row in rows.split(b"\n"):
        raw_name, _, tip = row.partition(b"\0")
        if not _same_ref(os.fsdecode(raw_name), ref):
            continue
        if expected is None:
            raise GitError(f"Branch {ref!r} already exists. Choose a new name.")
        if raw_name == os.fsencode(ref) and tip == expected.encode("ascii"):
            return
        break
    if expected is not None:
        raise GitError(f"Branch {ref!r} changed or was removed. Review it before Undo.")


def _admin_dirs(common: Path) -> tuple[Path, ...]:
    others = common / "worktrees"
    if not others.exists():
        return (common,)
    admins = tuple(sorted(others.iterdir()))
    for path in (others, *admins):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or _is_link(info):
            raise GitError(f"Cannot verify worktree registration {path!s}.")
    return common, *admins


@contextmanager
def _protect_heads(repo: RepositoryManager, name: str, ref: str, common: Path):
    """Keep cooperating Git checkouts from switching to the ref being changed."""
    admins = _admin_dirs(common)
    locks = []
    try:
        for admin in admins:
            lock = admin / "HEAD.lock"
            with lock.open("xb") as stream:
                locks.append((lock, os.fstat(stream.fileno())))
        if any(row.branch and _same_ref(row.branch, name)
               for row in list_worktrees(repo, inspect=False)):
            raise GitError(f"Branch {name!r} is checked out in a worktree.")
        for admin in admins:
            # Unborn HEADs may have no corresponding refs/heads entry.
            # A rebase temporarily detaches HEAD but still owns its branch.
            for marker in ("HEAD", "rebase-merge/head-name", "rebase-apply/head-name",
                           "BISECT_START"):
                file = admin / marker
                if marker != "HEAD" and not file.exists():
                    continue
                info = file.lstat()
                if _is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
                    raise GitError(f"Cannot verify checkout state at {file!s}.")
                value = os.fsdecode(file.read_bytes().strip()).removeprefix("ref: ")
                if _same_ref(value, ref) or (marker == "BISECT_START" and _same_ref(value, name)):
                    raise GitError(f"Branch {name!r} is in use in another worktree.")
        if (admins != _admin_dirs(common)
                or not all(_owned_lock(path, identity) for path, identity in locks)):
            raise GitError("Worktrees changed. Refresh the reflog and try again.")
        yield
    finally:
        for lock, identity in reversed(locks):
            try:
                if _owned_lock(lock, identity):
                    lock.unlink(missing_ok=True)
            except OSError:
                # The ref transaction may have committed. Preserve its Undo entry.
                _LOG.warning("Could not release %s", lock, exc_info=True)


def _owned_lock(path: Path, identity: os.stat_result) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return os.path.samestat(info, identity) and info.st_size == 0


@contextmanager
def _guard(repo: RepositoryManager, name: str, sha: str, *, undo: bool):
    try:
        with common_worktree_lock(repo):
            if not repo.storage.workdir:
                raise GitError("Reflog recovery requires a non-bare checkout.")
            _, common = _directories(repo)
            ref = _branch_ref(name)
            target = _verify_commit(repo, sha)
            if local_branch_settings(repo, name):
                raise GitError(f"Branch {name!r} already has local settings.")
            version = _version(common, ref)
            if not undo and (version.loose or version.log):
                raise GitError(f"Branch or local reflog for {name!r} already exists.")
            _check_destination(repo, ref, target if undo else None)
            with _protect_heads(repo, name, ref, common):
                yield common, ref, target
    except (OSError, ValueError, KeyError, RuntimeError, pygit2.GitError) as exc:
        raise GitError(f"Cannot change recovery branch {name!r}: {exc}") from exc


def recover_branch(repo: RepositoryManager, name: str, sha: str) -> RecoveryVersion:
    """Create one new local branch at a still-available reflog commit."""
    with _guard(repo, name, sha, undo=False) as (common, ref, target):
        with _prepared(repo, ref, target, undo=False):
            current = _version(common, ref)
            if current.log or current.loose:
                raise GitError(f"Branch {name!r} appeared while preparing recovery.")
        try:
            return _version(common, ref)
        except (GitError, OSError):
            # Creation has already committed. Keep the history entry and
            # decline Undo if we could not capture a trustworthy identity.
            _LOG.warning("Could not verify the new recovery branch", exc_info=True)
            return RecoveryVersion(common, None, None)


def undo_recovery(repo: RepositoryManager, name: str, sha: str, version: RecoveryVersion) -> None:
    """Delete only the unoccupied branch that still points to the pinned commit."""
    with _guard(repo, name, sha, undo=True) as (common, ref, target):
        with _prepared(repo, ref, target, undo=True):
            if not version.matches(_version(common, ref)):
                raise GitError(f"Cannot verify that recovery created the current branch {name!r}.")
