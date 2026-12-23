"""Lossless local patch export and file I/O. Preview text never enters this layer."""
from __future__ import annotations

import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

import pygit2

from src.core.exceptions import GitError
from src.core.rebase_plan import _run, rebase_git_options
from src.core.reflog import _is_link
from src.core.repository import RepositoryManager
from src.core.worktree_inventory import common_git_dir

MAX_PATCH_BYTES = 32 * 1024 * 1024
_DIFF = (
    "diff", "--patch", "--binary", "--full-index", "--find-renames",
    "--no-ext-diff", "--no-textconv", "--no-color", "--no-relative",
    "--src-prefix=a/", "--dst-prefix=b/", "--submodule=short", "--ignore-submodules=none",
    "--unified=3",
)


class PatchFileExistsError(GitError):
    """Keep the original file version while the user confirms an overwrite."""

    def __init__(self, version: tuple) -> None:
        super().__init__("This file already exists. Confirm replacement or choose a new name.")
        self.version = version


@contextmanager
def _errors():
    try:
        yield
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, pygit2.GitError) as exc:
        raise GitError(f"Cannot process the patch: {exc}") from exc


def _validate(data: bytes) -> bytes:
    if not isinstance(data, bytes) or not data.strip():
        raise GitError("There are no changes to export or the patch file is empty.")
    if len(data) > MAX_PATCH_BYTES:
        raise GitError("Patch exceeds the 32 MiB limit. Select a smaller range.")
    return data


def _commit(repo: RepositoryManager, value: str) -> str:
    if not isinstance(value, str) or value.startswith("-") or any(c in value for c in "\0\r\n"):
        raise GitError("Choose a valid commit or branch.")
    raw = _run(repo, "rev-parse", "--verify", "--end-of-options", f"{value or 'HEAD'}^{{commit}}")
    if not re.fullmatch(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?\n", raw):
        raise GitError("Select exactly one local commit.")
    return raw.strip().decode("ascii")


def _empty_tree(repo: RepositoryManager) -> str:
    # Git knows the empty tree without writing it into the object database.
    return _run(repo, "hash-object", "-t", "tree", "--stdin").strip().decode("ascii")


def export_patch(
    repo: RepositoryManager, source: str, first_sha: str = "", last_sha: str = "",
) -> bytes:
    """Return all bytes from Git, including renames, file modes and binary payloads.

    A commit is compared to its first parent. F02 supplies the actual base,
    including an empty tree for root ranges. A mail series includes both ends.
    """
    with _errors():
        if source == "series":
            from src.core.patch_series import export_patch_series

            first = _commit(repo, first_sha)
            last = _commit(repo, last_sha)
            return _validate(export_patch_series(repo, first, last))
        if source in ("staged", "unstaged"):
            if _run(repo, "ls-files", "-u", "-z"):
                raise GitError("Resolve index conflicts before exporting local changes.")
            revisions = ["--cached"] if source == "staged" else []
        elif source == "commit":
            sha = _commit(repo, first_sha)
            # Inspect the object itself. rev-list can report a shallow boundary as a root.
            headers = _run(repo, "cat-file", "commit", sha).partition(b"\n\n")[0]
            parent = next((line[7:].decode("ascii") for line in headers.splitlines()
                           if line.startswith(b"parent ")), None)
            revisions = [_commit(repo, parent) if parent else _empty_tree(repo), sha]
        elif source == "compare":
            if not last_sha:
                raise GitError("Choose the end commit for this comparison.")
            base = _commit(repo, first_sha) if first_sha else _empty_tree(repo)
            revisions = [base, _commit(repo, last_sha)]
        else:
            raise GitError("Choose staged, unstaged, commit, compare or series.")
        options = ["-c", "core.quotePath=true", "-c", "diff.suppressBlankEmpty=false"]
        if source == "unstaged":
            options.extend(rebase_git_options(repo))
        return _validate(_run(repo, *options, *_DIFF, *revisions, "--"))


def _version(path: Path) -> tuple | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or _is_link(info):
        raise GitError("Choose a regular patch file, not a directory or link.")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def read_patch_file(path: str) -> bytes:
    """Read one complete regular file, rejecting changed or oversized input."""
    with _errors():
        file = Path(path)
        before = _version(file)
        if before is None:
            raise GitError("The selected patch file no longer exists.")
        if before[2] > MAX_PATCH_BYTES:
            raise GitError("Patch exceeds the 32 MiB limit.")
        with file.open("rb") as stream:
            data = stream.read(MAX_PATCH_BYTES + 1)
        if _version(file) != before or len(data) != before[2]:
            raise GitError("The patch file changed while reading. Open it again.")
        return _validate(data)


def _destination(repo: RepositoryManager, path: str) -> Path:
    raw = Path(path)
    if not raw.name or raw.name in {".", ".."} or (os.name == "nt" and ":" in raw.name):
        raise GitError("Choose a regular file for the patch.")
    file = raw.parent.resolve(strict=True) / raw.name
    if (any(p.rstrip(". ").lower() == ".git" for p in file.parts)
            or file.is_relative_to(Path(repo.storage.path).resolve())
            or file.is_relative_to(Path(common_git_dir(repo)).resolve())):
        raise GitError("Do not save a patch in Git metadata.")
    if repo.storage.workdir:
        root = Path(repo.storage.workdir).resolve()
        if file.is_relative_to(root):
            relative = file.relative_to(root).as_posix()
            if _run(repo, "ls-files", "--cached", "-z", "--", relative):
                raise GitError("Choose a path outside the tracked project files.")
    return file


def save_patch_file(
    repo: RepositoryManager, path: str, data: bytes, *, overwrite: bool = False,
    expected_version: tuple | None = None,
) -> None:
    """Publish a complete file in one operation without truncating an existing file."""
    with _errors():
        _validate(data)
        file = _destination(repo, path)
        before = _version(file)
        if expected_version is not None and before != expected_version:
            raise GitError("The destination changed during confirmation. Choose the file again.")
        if before and not overwrite:
            raise PatchFileExistsError(before)
        temp = None
        try:
            with NamedTemporaryFile(dir=file.parent, prefix=".git-py-", delete=False) as stream:
                temp = Path(stream.name)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            if _version(file) != before:
                raise GitError("The destination changed. Choose the file again.")
            if before is None:
                # Publishing with a hard link also refuses a last-moment new file.
                os.link(temp, file)
            else:
                os.replace(temp, file)
                temp = None
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
