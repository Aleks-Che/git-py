"""Read-only staged snapshots for commit-message generation, including unborn HEAD."""

from __future__ import annotations

import hashlib
import json
import os
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import PurePosixPath

import pygit2

from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.core.sha256_repository import Sha256Repository


@dataclass(frozen=True)
class StagedSnapshot:
    identity: str
    branch: str
    diff: str


@dataclass(frozen=True)
class _ContextChange:
    summary: str
    patch: Callable[[int], str] | None = None
    added: bool = False


_OMITTED_PATCH = "[Patch omitted: context size limit.]\n"
# Some assets (SVG, PPM, PDF, RAW exports) can look like text to libgit2.
# Keep this classification independent of Qt and installed image plugins.
_ASSET_EXTENSIONS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg", ".svgz", ".ico",
    ".tif", ".tiff", ".avif", ".heic", ".heif", ".raw", ".psd", ".dds", ".exr",
    ".hdr", ".pbm", ".pgm", ".ppm", ".pnm", ".xbm", ".xpm", ".pdf", ".eps",
    ".mp3", ".wav", ".flac", ".ogg", ".mp4", ".mov", ".avi", ".mkv", ".webm",
    ".zip", ".gz", ".bz2", ".xz", ".7z", ".rar", ".tar", ".woff", ".woff2",
    ".ttf", ".otf", ".bin", ".exe", ".dll", ".so", ".dylib", ".pyc",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".glb", ".gltf", ".fbx",
})


def _is_asset(repo: pygit2.Repository, path: str, oid: pygit2.Oid, mode: int) -> bool:
    if not mode or mode == pygit2.GIT_FILEMODE_COMMIT:
        return False
    return PurePosixPath(path).suffix.lower() in _ASSET_EXTENSIONS or repo[oid].is_binary


def _pack_context(changes: list[_ContextChange], max_chars: int) -> str:
    """Reserve every file operation before spending the remaining budget on patches."""
    chunks = [change.summary + (_OMITTED_PATCH if change.patch else "") for change in changes]
    remaining = max_chars - sum(map(len, chunks))
    if remaining < 0:
        raise GitError("Staged file list is too large. Split the changes into smaller commits.")
    # Real edits take priority over entire newly added files. A large patch must
    # not stop smaller changes later in the list from reaching the model.
    for position in sorted(range(len(changes)), key=lambda i: changes[i].added):
        change = changes[position]
        if change.patch is None:
            continue
        allowance = remaining + len(_OMITTED_PATCH)
        patch = change.patch(allowance)
        if patch and len(patch) <= allowance:
            chunks[position] = change.summary + patch
            remaining += len(_OMITTED_PATCH) - len(patch)
    return "".join(chunks)


def _quoted_path(path: str) -> str:
    return json.dumps(path, ensure_ascii=False)


def _move_summary(old: pygit2.DiffFile, new: pygit2.DiffFile) -> str:
    details = "content unchanged" if old.id == new.id else "content changed"
    if old.mode != new.mode:
        details += f"; mode {old.mode:o} -> {new.mode:o}"
    return f"Moved: {_quoted_path(old.path)} -> {_quoted_path(new.path)} ({details})\n"


def _new_file_patch(repo: pygit2.Repository, entry: pygit2.IndexEntry, allowance: int) -> str:
    if entry.mode == pygit2.GIT_FILEMODE_COMMIT:
        return f"+Subproject commit {entry.id}\n"
    blob = repo[entry.id]
    # Even four-byte UTF-8 characters cannot make this text addition fit.
    if blob.size > 4 * allowance:
        return ""
    patch = pygit2.Patch.create_from(
        None, blob, old_as_path=entry.path, new_as_path=entry.path
    )
    return patch.text.replace("new file mode 100644", f"new file mode {entry.mode:o}", 1)


def _added_change(repo: pygit2.Repository, entry: pygit2.IndexEntry) -> _ContextChange:
    summary = f"Added: {_quoted_path(entry.path)} (mode {entry.mode:o})\n"
    if _is_asset(repo, entry.path, entry.id, entry.mode):
        return _ContextChange(summary)
    return _ContextChange(
        summary, lambda limit: _new_file_patch(repo, entry, limit), added=True
    )


def _head_changes(repo: pygit2.Repository, index: pygit2.Index) -> list[_ContextChange]:
    diff = repo.head.peel(pygit2.Commit).tree.diff_to_index(index)
    # Do not let diff.renames=false turn moves into full delete/add patches.
    diff.find_similar(flags=pygit2.GIT_DIFF_FIND_RENAMES)
    deltas = list(diff.deltas)
    deleted = defaultdict(deque)
    for position, delta in enumerate(deltas):
        if delta.status == pygit2.GIT_DELTA_DELETED:
            old = delta.old_file
            deleted[(old.id, old.mode & 0o170000)].append(position)
    # Exact matches need no similarity search and remain cheap with thousands
    # of files, even if libgit2's bounded rename search did not match them.
    moves = {}
    consumed = set()
    for position, delta in enumerate(deltas):
        if delta.status == pygit2.GIT_DELTA_ADDED:
            new = delta.new_file
            candidates = deleted[(new.id, new.mode & 0o170000)]
            if candidates:
                source = candidates.popleft()
                moves[position] = deltas[source].old_file
                consumed.add(source)
    changes = []
    for position, delta in enumerate(deltas):
        if position in consumed:
            continue
        old, new = delta.old_file, delta.new_file
        if position in moves:
            changes.append(_ContextChange(_move_summary(moves[position], new)))
        elif delta.status == pygit2.GIT_DELTA_DELETED:
            changes.append(_ContextChange(
                f"Deleted: {_quoted_path(old.path)} (mode {old.mode:o}; content omitted)\n"
            ))
        elif delta.status == pygit2.GIT_DELTA_ADDED:
            changes.append(_added_change(repo, index[new.path]))
        else:
            if delta.status == pygit2.GIT_DELTA_RENAMED:
                summary = _move_summary(old, new)
            else:
                summary = (
                    f"Modified: {_quoted_path(new.path)} "
                    f"(mode {old.mode:o} -> {new.mode:o})\n"
                )
            changes.append(_ContextChange(
                summary,
                None if (
                    old.id == new.id
                    or _is_asset(repo, old.path, old.id, old.mode)
                    or _is_asset(repo, new.path, new.id, new.mode)
                ) else lambda _, i=position: diff[i].text,
            ))
    return changes


def _identity(repo: pygit2.Repository, index: pygit2.Index) -> str:
    head = repo.lookup_reference("HEAD")
    head_oid = "" if repo.head_is_unborn else str(repo.head.target)
    digest = hashlib.sha256(f"{head.target}\0{head_oid}\0".encode())
    for entry in index:
        digest.update(f"{entry.path}\0{entry.id}\0{entry.mode}\n".encode())
    return digest.hexdigest()


_CACHED_DIFF = (
    "diff", "--cached", "--no-color", "--no-ext-diff", "--no-textconv",
    "--ignore-submodules=none", "--submodule=short", "--no-relative", "--ita-invisible-in-index",
)


def _cli_index_state(repo: Sha256Repository) -> tuple[str, str]:
    ref = repo.git("symbolic-ref", "--quiet", "HEAD", allowed=(0, 1)).rstrip(b"\n")
    head = repo.git("rev-parse", "--verify", "--quiet", "HEAD", allowed=(0, 1)).strip()
    entries = repo.git(*_CACHED_DIFF, "--raw", "--no-abbrev", "--no-renames", "-z", "--")
    # With renames disabled each raw record is exactly a header and one path.
    if any(header.endswith(b" U") for header in entries.split(b"\0")[::2]):
        raise GitError("Resolve staged conflicts before generating a commit message.")
    digest = hashlib.sha256(ref + b"\0" + head + b"\0")
    digest.update(entries)
    return digest.hexdigest(), os.fsdecode(ref.removeprefix(b"refs/heads/")) or "HEAD"


def _cli_patch(repo: Sha256Repository, status: str, paths: list[str], allowance: int) -> str:
    limit = 4 * allowance
    data = repo.git(*_CACHED_DIFF, "--find-renames", "--patch", f"--diff-filter={status}",
                    "--", *paths, output_limit=limit)
    if len(data) > limit or b"\0" in data:
        return ""
    return data.decode("utf-8", "replace")


def _cli_changes(repo: Sha256Repository) -> list[_ContextChange]:
    # --raw supplies modes and OIDs. --numstat marks binary files, even when
    # their extension is unknown. Both sections describe the same cached diff.
    output = repo.git(*_CACHED_DIFF, "--find-renames", "--no-abbrev", "--raw", "--numstat",
                      "-z", "--")
    fields = deque(output.split(b"\0"))
    fields.pop()  # trailing NUL (or empty output)
    deltas = []
    while fields and fields[0].startswith(b":"):
        old_mode, new_mode, old_id, new_id, change = fields.popleft()[1:].split()
        status = chr(change[0])
        old = os.fsdecode(fields.popleft())
        new = os.fsdecode(fields.popleft()) if status == "R" else old
        deltas.append((status, old, new, old_mode.decode(), new_mode.decode(), old_id == new_id))
    binary = set()
    while fields:
        additions, _, name = fields.popleft().split(b"\t", 2)
        if not name:  # with -z, a rename has two paths after the empty name
            fields.popleft()
            name = fields.popleft()
        if additions == b"-":
            binary.add(os.fsdecode(name))

    changes = []
    for status, old, new, old_mode, new_mode, unchanged in deltas:
        if status == "D":
            summary = f"Deleted: {_quoted_path(old)} (mode {old_mode}; content omitted)\n"
            changes.append(_ContextChange(summary))
            continue
        if status == "A":
            summary = f"Added: {_quoted_path(new)} (mode {new_mode})\n"
        elif status == "R":
            detail = "content unchanged" if unchanged else "content changed"
            if old_mode != new_mode:
                detail += f"; mode {old_mode} -> {new_mode}"
            summary = f"Moved: {_quoted_path(old)} -> {_quoted_path(new)} ({detail})\n"
        else:
            summary = f"Modified: {_quoted_path(new)} (mode {old_mode} -> {new_mode})\n"
        paths = [old, new] if status == "R" else [new]
        asset = any(PurePosixPath(p).suffix.lower() in _ASSET_EXTENSIONS for p in paths)
        patch = None if unchanged or asset or new in binary else partial(
            _cli_patch, repo, status, paths,
        )
        changes.append(_ContextChange(summary, patch, added=status == "A"))
    return changes


def staged_identity(path: str) -> str:
    """Reopen the repo and index so external staging and branch switches are visible."""
    manager = RepositoryManager()
    try:
        manager.open(path)
        if manager.cli:
            return _cli_index_state(manager.cli)[0]
        repo = manager.repo
        index = repo.index
        index.read()
        if index.conflicts is not None:
            raise GitError("Resolve staged conflicts before generating a commit message.")
        return _identity(repo, index)
    except (pygit2.GitError, KeyError, ValueError, OSError) as exc:
        raise GitError(f"Cannot read the staged index: {exc}") from exc
    finally:
        manager.close()


def read_staged_snapshot(path: str, max_chars: int) -> StagedSnapshot:
    """Build bounded AI context from HEAD/index, with metadata for every operation.

    Deleted files, unchanged moves and assets have no content patch. Other patches
    are included when they fit; working-tree contents are never read.
    """
    manager = RepositoryManager()
    try:
        manager.open(path)
        if manager.cli:
            identity, branch = _cli_index_state(manager.cli)
            changes = _cli_changes(manager.cli)
        else:
            repo = manager.repo
            index = repo.index
            index.read()
            if index.conflicts is not None:
                raise GitError("Resolve staged conflicts before generating a commit message.")
            identity = _identity(repo, index)
            branch = (
                repo.lookup_reference("HEAD").target if repo.head_is_unborn else repo.head.shorthand
            )
            changes = ([_added_change(repo, entry) for entry in index] if repo.head_is_unborn
                       else _head_changes(repo, index))
        text = _pack_context(changes, max_chars)
        if staged_identity(path) != identity:
            raise GitError("Staged changes moved while reading the diff. Please try again.")
        if not text.strip():
            raise GitError("Stage some changes before generating a commit message.")
        return StagedSnapshot(identity, str(branch).removeprefix("refs/heads/"), text)
    except (pygit2.GitError, KeyError, ValueError, OSError) as exc:
        raise GitError(f"Cannot read staged changes: {exc}") from exc
    finally:
        manager.close()
