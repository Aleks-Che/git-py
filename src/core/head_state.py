"""Read exact local HEAD identities for commands that can move them."""
from __future__ import annotations

import os
import subprocess
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Timer
from typing import NamedTuple

import pygit2

from src.core.amend import _run
from src.core.exceptions import GitError
from src.core.sha256_repository import Sha256Repository

_Storage = pygit2.Repository | Sha256Repository


class HeadState(NamedTuple):
    oid: str | None
    ref: str  # Full local ref, or HEAD itself for a detached commit.

    @property
    def branch(self) -> str | None:
        return None if self.ref == "HEAD" else self.ref.removeprefix("refs/heads/")


def read_head(storage: _Storage) -> HeadState:
    """Keep the original ref even on an unborn branch. Reject indirect references."""
    try:
        if isinstance(storage, pygit2.Repository):
            target = storage.lookup_reference("HEAD").target
            if not isinstance(target, str):
                return HeadState(str(target), "HEAD")
            if not target.startswith("refs/heads/"):
                raise GitError("Expected a local branch or detached HEAD.")
            try:
                tip = storage.lookup_reference(target).target
            except KeyError:
                if storage.head_is_unborn:
                    return HeadState(None, target)
                raise
            if isinstance(tip, str):
                raise GitError("Cannot move an indirect symbolic branch.")
            return HeadState(str(tip), target)
        name = _run(storage, "symbolic-ref", "-q", "--no-recurse", "HEAD", allowed=(0, 1))
        ref = os.fsdecode(name.removesuffix(b"\n")) or "HEAD"
        if ref != "HEAD" and not ref.startswith("refs/heads/"):
            raise GitError("Expected a local branch or detached HEAD.")
        if ref != "HEAD" and _run(storage, "symbolic-ref", "-q", ref, allowed=(0, 1)):
            raise GitError("Cannot move an indirect symbolic branch.")
        sha = _run(storage, "rev-parse", "--verify", "--quiet", "HEAD", allowed=(0, 1)).strip()
        if not sha and ref == "HEAD":
            raise GitError("Cannot resolve detached HEAD.")
        return HeadState(sha.decode("ascii") or None, ref)
    except (KeyError, ValueError, OSError, pygit2.GitError) as exc:
        raise GitError(f"Cannot read HEAD: {exc}") from exc


def restore_head_tip(storage: _Storage, expected: HeadState, target: str, message: str) -> None:
    """Undo a ref-only rewrite while preserving index and worktree contents."""
    if not expected.oid:
        raise GitError("Cannot restore an unborn HEAD.")
    try:
        with TemporaryDirectory(dir=storage.path) as hooks:
            with prepared_head_update(
                storage, expected.oid, target, message, options=["-c", f"core.hooksPath={hooks}"],
            ):
                require_idle(storage)
                if read_head(storage) != expected:
                    raise GitError("HEAD changed while restoring the previous branch tip.")
    except OSError as exc:
        raise GitError(f"Cannot restore the original tip: {exc}") from exc


def require_idle(storage: _Storage, *, owned_marker: str | None = None) -> None:
    """Only a verified single-operation completion can allow its own marker."""
    if any((Path(storage.path) / marker).exists() for marker in (
        "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "sequencer", "rebase-apply",
        "rebase-merge", "BISECT_LOG", "BISECT_START",
    ) if marker != owned_marker):
        raise GitError("Finish the current Git operation before changing HEAD.")


@contextmanager
def prepared_head_update(
    storage: _Storage, expected: str, target: str, message: str,
    *, options: list[str], timeout: float = 30,
):
    """Keep HEAD and its resolved branch locked until the caller verifies their identity."""
    command = [
        "git", "--no-pager", "--no-optional-locks", "--literal-pathspecs",
        f"--git-dir={storage.path}", f"--work-tree={storage.workdir}",
        "-c", "core.fsmonitor=false", *options, "update-ref", "--stdin", "-m", message,
    ]
    env = {
        **{key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")},
        "LC_ALL": "C", "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "",
        "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1",
    }
    try:
        with TemporaryFile() as errors, subprocess.Popen(
            command, cwd=storage.workdir, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=errors, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        ) as process:
            timer = Timer(timeout, process.kill)
            timer.start()
            try:
                # Dereferencing HEAD makes Git lock both HEAD and the branch.
                # An OID alone cannot distinguish two branches at the same tip.
                process.stdin.write(f"start\nupdate HEAD {target} {expected}\nprepare\n".encode())
                process.stdin.flush()
                if (process.stdout.readline() != b"start: ok\n"
                        or process.stdout.readline() != b"prepare: ok\n"):
                    errors.seek(0)
                    raise GitError(errors.read(8192).decode("utf-8", "replace").strip()
                                   or "Git could not prepare the HEAD update.")
                yield
                process.stdin.write(b"commit\n")
                process.stdin.flush()
                if process.stdout.readline() != b"commit: ok\n":
                    raise GitError("Cannot confirm the HEAD update. Check the current commit.")
            finally:
                # EOF before commit aborts the transaction and releases Git's locks.
                with suppress(BrokenPipeError):
                    process.stdin.close()
                process.wait()
                timer.cancel()
                timer.join()
    except OSError as exc:
        raise GitError(f"Cannot update HEAD: {exc}") from exc
