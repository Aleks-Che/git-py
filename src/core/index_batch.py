"""Literal, all-or-nothing worktree file selections for Stage and Unstage."""
from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
from collections.abc import Sequence
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from typing import BinaryIO

import pygit2

from src.core.exceptions import GitError, GitNotInstalledError
from src.core.repository import RepositoryManager
from src.core.sha256_repository import Sha256Repository

Storage = pygit2.Repository | Sha256Repository


def run_index_git(
    repo: Storage, index: Path, args: list[str], *, data: bytes | None = None,
    output: BinaryIO | None = None,
) -> bytes:
    env = os.environ.copy()
    for key in (
        "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_LITERAL_PATHSPECS",
        "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS",
    ):
        env.pop(key, None)
    env["GIT_INDEX_FILE"] = str(index)
    try:
        result = subprocess.run(
            [
                "git", "--no-optional-locks", "--literal-pathspecs",
                "-c", "core.splitIndex=false", "-c", "core.fsmonitor=false",
                "-c", "core.hooksPath=/dev/null", f"--git-dir={repo.path}",
                f"--work-tree={repo.workdir}", *args,
            ],
            cwd=repo.workdir, env=env, input=data, check=False, timeout=30,
            stdout=output if output is not None else subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except FileNotFoundError as exc:
        raise GitNotInstalledError("Git CLI is not in PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError("Index operation timed out after 30s.") from exc
    except OSError as exc:
        raise GitError(f"Cannot update index: {exc}") from exc
    if result.returncode:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise GitError(f"Cannot update index: {message}")
    return result.stdout or b""


def _unselected(
    repo: Storage, index: Path, selected: set[bytes], directories: set[bytes],
) -> tuple[bytes, set[bytes]]:
    """Compare every possible ancestor or descendant, including conflict stages."""
    # A literal pathspec still matches a directory. Restrict reads to the
    # affected top-level paths, falling back to one full scan for large argv.
    roots = {p.partition(b"/")[0] for p in selected}
    args = ["ls-files", "-v", "--stage", "-z", "--"]
    if sum(len(p) + 3 for p in roots) <= 8192:
        args.extend(os.fsdecode(p) for p in sorted(roots))
    digest = hashlib.sha256()
    tracked = set()
    gitlinks = set()
    # Avoid retaining two lists of the entire index in Python. A single
    # selected directory can still have hundreds of thousands of siblings.
    with TemporaryFile() as output:
        run_index_git(repo, index, args, output=output)
        output.seek(0)
        tail = b""
        while chunk := output.read(128 * 1024):
            records = (tail + chunk).split(b"\0")
            tail = records.pop()
            for record in records:
                details, _, path = record.partition(b"\t")
                if not path:
                    raise GitError("Incomplete index entry.")
                if path not in selected:
                    digest.update(record)
                    digest.update(b"\0")
                elif not details.endswith(b" 0"):
                    raise GitError(f"Resolve the conflict in {os.fsdecode(path)!r} first.")
                elif not details.startswith(b"H "):
                    raise GitError(f"Hidden index entry for {os.fsdecode(path)!r}.")
                else:
                    tracked.add(path)
                    if details.startswith(b"H 160000 "):
                        gitlinks.add(path)
        if tail:
            raise GitError("Incomplete index listing.")
    if directories - gitlinks:
        raise GitError("Select individual files instead of a directory.")
    return digest.digest(), tracked


def _update(
    repo: Storage, index: Path, selected: set[bytes], tracked: set[bytes], stage: bool,
) -> None:
    """Prepare a single candidate index, keeping ignored untracked files out of it."""
    # Git add -A can reject explicitly named tracked files under an ignored
    # directory. Updating tracked paths separately avoids --force, which would
    # also stage newly ignored files in a mixed selection.
    groups = (
        [(["add", "-u"], tracked), (["add", "-A"], selected - tracked)]
        if stage else [(["reset", "--quiet"], selected)]
    )
    for cmd, paths in groups:
        if paths:
            # With no revision reset uses HEAD or the empty tree on an unborn branch.
            run_index_git(
                repo, index, [*cmd, "--pathspec-from-file=-", "--pathspec-file-nul"],
                data=b"\0".join(sorted(paths)) + b"\0",
            )


def _snapshot(path: Path, copy: Path | None = None) -> tuple[int, int, int, bytes] | None:
    """Read the real index in bounded chunks, including a possible missing initial index."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise GitError("The Git index is not a regular file.")
    digest = hashlib.sha256()
    stream = copy.open("xb") if copy is not None else nullcontext()
    with stream as destination, path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
            if destination is not None:
                destination.write(chunk)
    return info.st_dev, info.st_ino, info.st_mtime_ns, digest.digest()


def _validate(
    root: Path, paths: Sequence[str], stage: bool,
) -> tuple[set[bytes], set[bytes], int | None]:
    selected: set[bytes] = set()
    directories: set[bytes] = set()
    earliest = None
    for path in paths:
        relative = Path(path)
        if (not relative.parts or relative.anchor or relative.as_posix() != path
                or "\0" in path or any(p.lower() in ("..", ".git") for p in relative.parts)):
            raise GitError(f"Invalid worktree path: {path!r}.")
        name = os.fsencode(path)
        selected.add(name)
        if not stage:
            continue
        file = root / relative
        try:
            info = file.lstat()
        except FileNotFoundError:
            continue  # An explicit deletion of a tracked file.
        if stat.S_ISDIR(info.st_mode):
            # Only an already tracked submodule can be selected as one entry.
            directories.add(name)
        elif stat.S_ISREG(info.st_mode):
            if earliest is None or info.st_mtime_ns < earliest:
                earliest = info.st_mtime_ns
    return selected, directories, earliest


def change_index(
    manager: RepositoryManager | pygit2.Repository, paths: Sequence[str], *, stage: bool,
) -> None:
    """Hold the real index lock while Git prepares all entries in a private index."""
    repo = manager.storage if isinstance(manager, RepositoryManager) else manager
    if not repo.workdir or not paths:
        raise GitError("Select files in a working copy.")
    target = Path(repo.path) / "index"
    lock_path = target.with_name("index.lock")
    owned = None
    try:
        selected, directories, earliest = _validate(Path(repo.workdir), paths, stage)
        with lock_path.open("xb") as lock:
            owned = lock_path.lstat()
            with TemporaryDirectory(prefix="stage-", dir=repo.path) as temp:
                index = Path(temp) / "index"
                original = _snapshot(target, index)
                if original:
                    # Preserve Git's racy-clean check for unselected entries
                    # on both operations. For add, also recheck selected edits
                    # even with a coarse filesystem clock and identical sizes.
                    stamp = original[2] if earliest is None else min(original[2], earliest)
                    os.utime(index, ns=(stamp, stamp))
                before, tracked = _unselected(repo, index, selected, directories)
                _update(repo, index, selected, tracked, stage)
                after, _ = _unselected(repo, index, selected, directories)
                if before != after:
                    raise GitError("Another index entry overlaps the selected paths.")
                if not index.exists():
                    if stage:
                        raise GitError("Git did not prepare the new index.")
                    return
                stamp = index.stat().st_mtime_ns
                with index.open("rb") as source:
                    shutil.copyfileobj(source, lock, length=1024 * 1024)
                lock.flush()
                os.fsync(lock.fileno())
        if original != _snapshot(target) or not os.path.samestat(owned, lock_path.lstat()):
            raise GitError("The index changed during staging. Refresh and retry.")
        os.utime(lock_path, ns=(stamp, stamp))
        os.replace(lock_path, target)
        owned = None
        if isinstance(repo, pygit2.Repository):
            repo.index.read(force=True)
    except FileExistsError as exc:
        raise GitError("Git index locked. Wait for the other operation and try again.") from exc
    except (OSError, ValueError, KeyError, pygit2.GitError) as exc:
        raise GitError(f"Cannot update index: {exc}") from exc
    finally:
        if owned is not None:
            try:
                if os.path.samestat(owned, lock_path.lstat()):
                    lock_path.unlink(missing_ok=True)
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise GitError(f"Cannot remove index lock: {exc}") from exc
