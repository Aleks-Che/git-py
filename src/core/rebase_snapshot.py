"""Move a finished interactive rebase between exact, previously recorded tips."""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Timer

import pygit2

from src.core.exceptions import GitError
from src.core.rebase_plan import (
    _FLAGS,
    _STALE,
    _check_branch,
    _check_id,
    _clean,
    _command,
    _errors,
    _head,
    _run,
    rebase_git_env,
    rebase_git_options,
)
from src.core.reflog import _snapshot
from src.core.repository import RepositoryManager
from src.core.worktree_operations import _windows_delete_check, common_worktree_lock

_LOG = logging.getLogger(__name__)


@contextmanager
def _prepared(repo: RepositoryManager, options: list[str], expected: str, target: str):
    """Git locks both HEAD and the resolved branch until the checkout is ready."""
    command = _command(
        repo, *options, "update-ref", "--stdin", "-m", "interactive rebase: restore snapshot",
    )
    with TemporaryFile() as errors, subprocess.Popen(
        command, cwd=repo.storage.workdir, env=rebase_git_env(), creationflags=_FLAGS,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
    ) as process:
        timeout = Timer(180, process.kill)
        timeout.start()
        try:
            process.stdin.write(f"start\nupdate HEAD {target} {expected}\nprepare\n".encode())
            process.stdin.flush()
            if (process.stdout.readline() != b"start: ok\n"
                    or process.stdout.readline() != b"prepare: ok\n"):
                errors.seek(0)
                raise GitError(errors.read(8192).decode("utf-8", "replace").strip() or _STALE)
            yield
            process.stdin.write(b"commit\n")
            process.stdin.flush()
            if process.stdout.readline() != b"commit: ok\n":
                raise GitError("Git could not finish the rebase snapshot transaction.")
        finally:
            # EOF without commit aborts a prepared transaction.
            with suppress(BrokenPipeError):
                process.stdin.close()
            process.wait()
            timeout.cancel()
            timeout.join()


def _version(index: Path) -> tuple:
    with index.open("rb", buffering=0) as stream:
        return _snapshot(stream, index.lstat())


@contextmanager
def _locked_index(index: Path):
    path = index.with_name("index.lock")
    try:
        with path.open("xb") as lock:
            identity = os.fstat(lock.fileno())
    except FileExistsError as exc:
        raise GitError("Git has locked the index. Finish the other operation first.") from exc
    try:
        yield path, identity
    finally:
        try:
            current = path.lstat()
            if os.path.samestat(current, identity) and current.st_size == 0:
                path.unlink()
        except OSError:
            _LOG.warning("Could not release the rebase index lock", exc_info=True)


def _checkout(
    repo: RepositoryManager, options: list[str], candidate: Path, source: str, destination: str,
) -> None:
    # Two-tree merge honours local changes and untracked obstructions.
    # The real index remains locked and unchanged until the checkout succeeds.
    _run(repo, *options, "read-tree", "-m", "-u", source, destination, index=candidate)


def _restore(
    repo: RepositoryManager, branch: str, expected: str, target: str, temporary: Path,
) -> None:
    index = Path(repo.storage.path) / "index"
    saved = temporary / "saved-index"
    candidate = temporary / "checkout-index"
    hooks = temporary / "empty-hooks"
    hooks.mkdir()
    options = [
        *rebase_git_options(repo), "-c", f"core.hooksPath={hooks}", "-c", "core.splitIndex=false",
    ]
    kind = _run(repo, "cat-file", "--batch-check=%(objectname) %(objecttype)",
                input_data=f"{target}\n".encode())
    if kind != f"{target} commit\n".encode():
        raise GitError("The rebase snapshot commit is no longer available locally.")
    paths = _run(
        repo, *options, "diff", "--name-only", "--no-renames", "--no-textconv", "--no-ext-diff",
        "--ignore-submodules=none", "-z", expected, target, "--",
    )
    with _locked_index(index) as (lock, identity):
        checked_out = published = False
        try:
            with _prepared(repo, options, expected, target):
                if _head(repo, locked=True) != (branch, expected):
                    raise GitError(_STALE)
                version = _version(index)
                _clean(repo, options, paths)
                if paths:
                    _windows_delete_check(index)
                    shutil.copyfile(index, saved)
                    shutil.copyfile(saved, candidate)
                    _run(repo, *options, "update-index", "-q", "--refresh", index=candidate)
                    _checkout(repo, options, candidate, expected, target)
                    checked_out = True
                    _run(repo, *options, "diff", "--quiet", "--cached", "--no-ext-diff",
                         "--no-textconv", target, "--", index=candidate)
                    _run(repo, *options, "diff", "--quiet", "--no-ext-diff", "--no-textconv",
                         "--", index=candidate)
                    if _run(repo, *options, "ls-files", "--others", "--exclude-standard",
                            "--directory", "-z", index=candidate):
                        raise GitError("Untracked files appeared while restoring the snapshot.")
                if (_head(repo, locked=True) != (branch, expected)
                        or not os.path.samestat(lock.lstat(), identity)
                        or _version(index) != version):
                    raise GitError(_STALE)
                if paths:
                    os.replace(candidate, index)
                    published = True
        except (GitError, OSError, ValueError, RuntimeError, KeyError, pygit2.GitError) as exc:
            if checked_out:
                # If only the acknowledgement was lost, rolling back a committed
                # transaction would leave the restored ref and checkout out of sync.
                if published:
                    with suppress(GitError, OSError, ValueError, RuntimeError, pygit2.GitError):
                        if _head(repo, locked=True) == (branch, target):
                            _LOG.warning("Git committed the snapshot without acknowledgement.")
                            return
                try:
                    if published:
                        shutil.copyfile(index, candidate)
                    _checkout(repo, options, candidate, target, expected)
                    if published:
                        os.replace(saved, index)
                except (GitError, OSError) as rollback:
                    raise GitError(
                        f"Cannot roll back the checkout safely. Inspect local files: {rollback}",
                    ) from exc
            raise


def restore_snapshot(
    repo: RepositoryManager, branch: str, expected_sha: str, target_sha: str,
) -> None:
    with _errors(), common_worktree_lock(repo):
        _check_branch(branch)
        _check_id(expected_sha)
        _check_id(target_sha, len(expected_sha))
        if _head(repo) != (branch, expected_sha):
            raise GitError(_STALE)
        with TemporaryDirectory(prefix="git-py-restore-", dir=repo.storage.path) as temporary:
            _restore(repo, branch, expected_sha, target_sha, Path(temporary))
