"""Bounded read-only image snapshots for both Git object formats."""
from __future__ import annotations

import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pygit2

from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.core.revision_diff import _READ_ONLY, _fields, _read_files, _verify, compare_revisions
from src.core.sha256_repository import _git

MAX_IMAGE_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class ImageBytes:
    path: str | None
    version: str
    data: bytes | None = None
    error: str = ""


@dataclass(frozen=True)
class ImagePair:
    before: ImageBytes
    after: ImageBytes


def _check_size(size: int, limit: int) -> None:
    if size > limit:
        raise GitError(f"Image exceeds the input limit of {limit:,} bytes.")


def _blob(root: str, path: str, sha: str | None, limit: int) -> bytes | None:
    """Resolve the exact entry first. No fallback from a missing side to another version."""
    if sha is None:
        args = ["ls-files", "--stage", "-z", "--", path]
    else:
        root = _verify(root, sha)
        args = ["ls-tree", "--full-tree", "-z", sha, "--", path]
    entries = []
    for row in _git(root, args, env=_READ_ONLY).split(b"\0"):
        meta, sep, name = row.partition(b"\t")
        if sep and name == os.fsencode(path):
            entries.append(meta.split())
    if not entries:
        return None
    if len(entries) != 1 or len(entries[0]) != 3:
        raise GitError("Cannot display an unresolved index conflict.")
    mode, second, third = entries[0]
    if not mode.startswith(b"100"):
        raise GitError("The selected entry is not a regular file.")
    if sha is None and third != b"0":
        raise GitError("Cannot display an unresolved index conflict.")
    oid = (second if sha is None else third).decode("ascii")
    # Never materialize an oversized blob in Python, even for packed Git objects.
    size = int(_git(root, ["cat-file", "-s", oid], env=_READ_ONLY))
    _check_size(size, limit)
    data = _git(root, ["cat-file", "blob", oid], env=_READ_ONLY)
    if len(data) != size:
        raise GitError("Incomplete image data.")
    return data


def _worktree(root: str, path: str, limit: int) -> bytes | None:
    base = Path(root).resolve()
    relative = Path(path)
    if relative.anchor or any(part.lower() in ("..", ".git") for part in relative.parts):
        raise GitError("Only files inside the working directory can be previewed.")
    file = base / relative
    if file.is_symlink() or not file.resolve().is_relative_to(base):
        raise GitError("Cannot preview a symbolic link or a path outside the working directory.")
    try:
        info = file.stat()
        if not stat.S_ISREG(info.st_mode):
            raise GitError("The selected entry is not a regular file.")
        _check_size(info.st_size, limit)
        with file.open("rb") as stream:
            data = stream.read(limit + 1)
        _check_size(len(data), limit)
        return data
    except FileNotFoundError:
        return None


def _side(
    path: str | None, version: str, read: Callable[[str], bytes | None], *, required: bool = False,
) -> ImageBytes:
    if path is None:
        return ImageBytes(None, version)
    try:
        data = read(path)
        if data is None:
            if required:
                raise GitError(f"File {path!r} is unavailable in {version}.")
            return ImageBytes(None, version)
        return ImageBytes(path, version, data)
    except (GitError, OSError, ValueError, RuntimeError) as exc:
        return ImageBytes(path, version, error=str(exc))


def read_revision_image_diff(
    repo_path: str, base: str | None, target: str, old_path: str | None, new_path: str | None,
    *, max_bytes: int = MAX_IMAGE_BYTES,
) -> ImagePair:
    """F02 knows both paths. A missing named file is an error, not an addition or deletion."""
    before = _side(
        old_path if base else None, base[:7] if base else "Empty tree",
        lambda p: _blob(repo_path, p, base, max_bytes), required=True,
    )
    after = _side(
        new_path, target[:7], lambda p: _blob(repo_path, p, target, max_bytes), required=True,
    )
    return ImagePair(before, after)


def _rename(root: str, path: str, base: str, target: str | None) -> tuple[str, str] | None:
    """A path-filtered Git diff would hide the other end of the rename."""
    if target:
        files = compare_revisions(root, base, target)
    else:
        output = _git(root, [
            "diff", "--cached", "--name-status", "-z", "--find-renames", "--diff-filter=R",
            "--no-ext-diff", "--no-textconv", "--no-relative", base, "--",
        ], env=_READ_ONLY)
        files = _read_files(_fields(output))
    for entry in files:
        if entry.status == "R" and path in (entry.old_path, entry.new_path):
            return entry.old_path, entry.new_path
    return None


def _parent(root: str, sha: str, index: int) -> str | None:
    # Read the actual parent IDs even at a shallow boundary. Missing parents
    # must display a per-side error instead of masquerading as an empty tree.
    _verify(root, sha)
    raw = _git(root, ["cat-file", "commit", sha], env=_READ_ONLY, output_limit=1024 * 1024)
    parents = [line[7:].decode("ascii") for line in raw.partition(b"\n\n")[0].splitlines()
               if line.startswith(b"parent ")]
    if not parents and index == 0:
        return None
    if not 0 <= index < len(parents):
        raise GitError("The selected parent is unavailable.")
    return parents[index]


def read_file_image_diff(
    repo_path: str, path: str, *, staged: bool = False, sha: str | None = None,
    old_path: str | None = None, parent_index: int = 0, max_bytes: int = MAX_IMAGE_BYTES,
) -> ImagePair:
    """Select HEAD → index, index → worktree or the chosen parent → commit."""
    manager = RepositoryManager(repo_path)
    try:
        root = manager.storage.workdir or manager.storage.path
        if not sha and manager.is_bare:
            raise GitError("Repository has no working directory.")
        base = manager.head_info()[0] if staged and not sha else None
    except (KeyError, OSError, ValueError, pygit2.GitError) as exc:
        raise GitError(f"Cannot inspect image versions: {exc}") from exc
    finally:
        manager.close()

    before_path = old_path or path
    if sha:
        after = _side(path, sha[:7], lambda p: _blob(root, p, sha, max_bytes))
        try:
            base = _parent(root, sha, parent_index)
        except GitError as exc:
            return ImagePair(ImageBytes(before_path, "Parent", error=str(exc)), after)
        version = base[:7] if base else "Empty tree"
    elif staged:
        after = _side(path, "Index", lambda p: _blob(root, p, None, max_bytes))
        version = f"HEAD · {base[:7]}" if base else "Empty tree"
    else:
        before = _side(
            before_path, "Index", lambda p: _blob(root, p, None, max_bytes),
            required=old_path is not None,
        )
        after = _side(path, "Working tree", lambda p: _worktree(root, p, max_bytes))
        if before.path is None and after.path is None:
            after = ImageBytes(path, after.version, error="Image is no longer available.")
        return ImagePair(before, after)

    before = _side(
        before_path if base else None, version, lambda p: _blob(root, p, base, max_bytes),
        required=old_path is not None,
    )
    if before.path is None and after.path is None:
        after = ImageBytes(path, after.version, error="Image is no longer available.")
    elif base and not old_path and (before.path is None or after.path is None):
        try:
            renamed = _rename(root, path, base, sha)
        except GitError as exc:
            if before.path is None:
                before = ImageBytes(path, version, error=str(exc))
            else:
                after = ImageBytes(path, after.version, error=str(exc))
        else:
            if renamed:
                old, new = renamed
                if before.path is None:
                    before = _side(
                        old, version, lambda p: _blob(root, p, base, max_bytes), required=True,
                    )
                if after.path is None:
                    after = _side(
                        new, after.version, lambda p: _blob(root, p, sha, max_bytes), required=True,
                    )
    return ImagePair(before, after)
