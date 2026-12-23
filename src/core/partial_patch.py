"""Apply selected rows of one exact, already displayed tracked-file patch."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import stat
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

import pygit2

from src.core.diff_alignment import align_diff
from src.core.diff_parser import DiffLineType, ParsedDiffLine, parse_diff_lines
from src.core.discard import _target
from src.core.exceptions import GitError
from src.core.file_diff import workdir_file_diff
from src.core.file_edit import replace_text_file
from src.core.repository import RepositoryManager
from src.core.sha256_repository import _git

Action = Literal["stage", "unstage", "discard"]
_REGULAR = (pygit2.GIT_FILEMODE_BLOB, pygit2.GIT_FILEMODE_BLOB_EXECUTABLE)
_ACTIONS = (DiffLineType.ADDITION, DiffLineType.DELETION)
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_STALE = "The file, index, HEAD or displayed diff changed. Refresh and select the changes again."
_ERRORS = (OSError, KeyError, ValueError, IndexError, pygit2.GitError)
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Source:
    git_dir: str
    head_ref: str
    head_sha: str
    index_oid: str
    index_mode: int
    worktree_mode: int
    worktree_size: int
    worktree_digest: bytes


@dataclass(frozen=True)
class SelectionSnapshot:
    path: str
    staged: bool
    context_lines: int
    patch_digest: bytes
    source: _Source

    @property
    def worktree_size(self) -> int:
        return self.source.worktree_size

    def same_source(self, other: SelectionSnapshot | None) -> bool:
        return (
            other is not None and self.path == other.path and self.staged == other.staged
            and self.source == other.source
        )


@dataclass(frozen=True)
class SelectionEdit:
    snapshot: SelectionSnapshot
    after: _Source
    backup: bytes | None = None  # Discard only. Index history needs just the two blob IDs.


def _read_source(
    manager: RepositoryManager, path: str, *, read_size: int | None = None,
) -> tuple[_Source, bytes]:
    if manager.cli:
        raise GitError("Selection editing requires a SHA-1 repository.")
    repo = manager.repo
    if repo.is_bare or repo.head_is_unborn or repo.state() != pygit2.GIT_REPOSITORY_STATE_NONE:
        raise GitError("Select a tracked file with an existing HEAD and no pending Git operation.")
    head = repo.head
    index = repo.index
    index.read(force=True)
    if index.conflicts is not None or path not in index:
        raise GitError("Selection editing requires an existing conflict-free index entry.")
    entry = index[path]
    original = head.peel(pygit2.Commit).tree[path]
    if entry.path != path or entry.mode not in _REGULAR or original.filemode not in _REGULAR:
        raise GitError("Select a regular tracked text file.")
    target = _target(Path(repo.workdir).resolve(), path)
    mode = target.lstat().st_mode
    if not stat.S_ISREG(mode):
        raise GitError("Only regular files support selection editing.")
    if any(repo.get_attr(path, k) for k in ("filter", "ident", "working-tree-encoding")):
        raise GitError("Selection editing does not support custom Git content filters.")
    # Staged diffs may have a completely different, very large worktree
    # version. Only a command that needs these bytes may retain them.
    digest = hashlib.sha256()
    size = 0
    chunks = []
    with target.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            if b"\0" in chunk:
                raise GitError("Binary files do not support selection editing.")
            size += len(chunk)
            digest.update(chunk)
            if read_size is not None:
                if size > read_size:
                    raise GitError(_STALE)
                chunks.append(chunk)
    if original.is_binary or repo[entry.id].is_binary:
        raise GitError("Binary files do not support selection editing.")
    return _Source(
        os.path.normcase(os.path.realpath(repo.path)), head.name, str(head.target),
        str(entry.id), entry.mode, stat.S_IMODE(mode), size, digest.digest(),
    ), b"".join(chunks)


def _digest(text: str) -> bytes:
    return hashlib.sha256(text.encode("utf-8")).digest()


def capture_selection_snapshot(
    repo: RepositoryManager, path: str, staged: bool, context_lines: int, text: str,
) -> SelectionSnapshot | None:
    """Unsupported changes remain readable but have no edit capability."""
    if not text or "\n@@ " not in text:
        return None
    try:
        source, _ = _read_source(repo, path)
        return SelectionSnapshot(path, staged, context_lines, _digest(text), source)
    except (GitError, *_ERRORS):
        return None


def read_selection_diff(
    repo_path: str, path: str, staged: bool, context_lines: int = 3,
) -> tuple[str, SelectionSnapshot | None]:
    """Worker entry point. Bind the exact patch to its source, never to a later selection."""
    manager = RepositoryManager(repo_path)
    try:
        text = workdir_file_diff(manager, path, staged, context_lines)
        return text, capture_selection_snapshot(manager, path, staged, context_lines, text)
    finally:
        manager.close()


def _filtered(repo: pygit2.Repository, path: str, data: bytes, *, smudge: bool) -> bytes:
    """Apply Git's configured newline conversion, rejecting other transformations."""
    if not data:
        return data
    modes = getattr(getattr(pygit2, "enums", None), "FilterMode", None)
    if modes is not None and getattr(repo, "load_filter_list", None):
        filters = repo.load_filter_list(path, modes.TO_WORKTREE if smudge else modes.TO_ODB)
        if not filters:
            return data
        result = filters.apply_to_buffer(data)
    elif smudge:
        # Older pygit2 lacks filter lists. The index blob is already stored.
        result = _git(repo.workdir, ["cat-file", "--filters", f"--path={path}",
                                     str(pygit2.hash(data))])
    else:
        # Ask Git which newline representation it would stage, without writing.
        oid = _git(repo.workdir, ["hash-object", f"--path={path}", "--stdin"],
                   input_data=data).strip().decode("ascii")
        for value in (data, data.replace(b"\r\n", b"\n")):
            if str(pygit2.hash(value)) == oid:
                return value
        raise GitError("Selection editing cannot preserve this file's Git filters.")
    if result.replace(b"\r\n", b"\n") != data.replace(b"\r\n", b"\n"):
        raise GitError("Selection editing cannot preserve this file's Git filters.")
    return result


def _lines(data: bytes) -> list[bytes]:
    if b"\0" in data or b"\r" in data.replace(b"\r\n", b"\n"):
        raise GitError("Select UTF-8 text with LF or CRLF line endings.")
    data.decode("utf-8")
    return data.splitlines(keepends=True)


def _check_line(lines: list[bytes], offset: int, line: ParsedDiffLine) -> None:
    if (
        offset >= len(lines) or line.line_number != offset + 1
        or lines[offset].rstrip(b"\r\n").decode("utf-8") != line.text[1:]
    ):
        raise GitError(_STALE)


def _project(
    text: str, selection: Sequence[ParsedDiffLine], old_data: bytes, new_data: bytes,
    *, reverse: bool, restored: bytes | None = None, worktree: bytes | None = None,
) -> bytes:
    """Emit the chosen rows in the same aligned order as the split viewer.

    All coordinates refer to the unchanged input pair. Unselected old rows
    survive a forward edit, unselected new rows survive a reverse edit.
    """
    parsed = parse_diff_lines(text)
    selected = {line for line in selection if line.line_type in _ACTIONS}
    if not selected:
        raise GitError("Select at least one added or deleted line.")
    if not selected.issubset(parsed):
        raise GitError(_STALE)
    old, new = _lines(old_data), _lines(new_data)
    # For Discard the patch uses cleaned bytes, but unchanged worktree rows
    # must keep their actual individual CRLF/LF endings byte for byte.
    old_out = old if restored is None else _lines(restored)
    new_out = new if worktree is None else _lines(worktree)
    result: list[bytes] = []
    i = j = 0

    def unchanged(a: int, b: int) -> None:
        nonlocal i, j
        if not (i <= a <= len(old) and j <= b <= len(new)) or old[i:a] != new[j:b]:
            raise GitError(_STALE)
        result.extend(new_out[j:b] if reverse else old_out[i:a])
        i, j = a, b

    for row in align_diff(parsed).rows:
        left, right = row.left.line, row.right.line
        if left.line_type == DiffLineType.HUNK:
            match = _HUNK.match(left.text)
            if not match:
                raise GitError(_STALE)
            # A zero-length range starts *after* the numbered line.
            a, ac, b, bc = match.groups()
            unchanged(int(a) - (ac != "0"), int(b) - (bc != "0"))
        elif left.line_type == DiffLineType.CONTEXT:
            _check_line(old, i, left)
            unchanged(i + 1, j + 1)
        else:
            if row.left.changed:
                _check_line(old, i, left)
                if (left in selected) == reverse:
                    result.append(old_out[i])
                i += 1
            if row.right.changed:
                _check_line(new, j, right)
                if (right in selected) != reverse:
                    result.append(new_out[j])
                j += 1
    unchanged(len(old), len(new))
    # A formerly terminal line can become an interior row when only one
    # half of a replacement was selected. Never concatenate its neighbours.
    base = worktree if worktree is not None else (new_data if reverse else old_data)
    if b"\n" not in base:
        base = old_data + new_data
    newline = b"\r\n" if base.count(b"\r\n") > base.count(b"\n") // 2 else b"\n"
    for pos in range(len(result) - 1):
        if not result[pos].endswith(b"\n"):
            result[pos] += newline
    return b"".join(result)


def _publish(
    manager: RepositoryManager, path: str, expected: _Source, *,
    oid: str | None = None, worktree: bytes | None = None,
) -> _Source:
    """Prepare a private index under Git's writer lock and publish once."""
    repo = manager.repo
    live = Path(repo.path) / "index"
    lock = live.with_name("index.lock")
    owned = False
    try:
        with lock.open("xb") as stream:
            owned = True
            initial = live.read_bytes()
            if oid is not None:
                stream.write(initial)
        flags = _git(repo.workdir, ["ls-files", "-v", "-z", "--", path])
        if flags != b"H " + os.fsencode(path) + b"\0":
            raise GitError("Select a regular tracked file without special index flags.")
        if oid is not None:
            # libgit2 writes index.lock.lock, then replaces our private copy.
            # No partial result is ever visible in the live index.
            candidate = pygit2.Index(str(lock))
            entry = pygit2.IndexEntry(path, pygit2.Oid(hex=oid), expected.index_mode)
            candidate.add(entry)
            candidate.write()
        current, data = _read_source(
            manager, path, read_size=expected.worktree_size if worktree is not None else None,
        )
        if current != expected or live.read_bytes() != initial:
            raise GitError(_STALE)
        if worktree is not None:
            replace_text_file(repo.workdir, path, data, worktree)
            return replace(
                expected, worktree_size=len(worktree),
                worktree_digest=hashlib.sha256(worktree).digest(),
            )
        os.replace(lock, live)
        owned = False
        # The operation has committed. Cache/lock housekeeping must not
        # report a failed write and strand the user without an Undo entry.
        try:
            repo.index.read(force=True)
        except _ERRORS:
            _LOG.warning("Could not refresh the published index", exc_info=True)
        return replace(expected, index_oid=oid)
    finally:
        if owned:
            try:
                lock.unlink(missing_ok=True)
            except OSError:
                _LOG.warning("Could not release %s", lock, exc_info=True)


def apply_selection(
    manager: RepositoryManager, snapshot: SelectionSnapshot,
    lines: Sequence[ParsedDiffLine], action: Action, *, max_backup_bytes: int | None = None,
) -> SelectionEdit:
    """Execute one selection against exactly the versions reviewed by the user."""
    if not isinstance(snapshot, SelectionSnapshot):
        raise GitError("This file is unavailable for selection editing.")
    if action not in ("stage", "unstage", "discard") or snapshot.staged != (action == "unstage"):
        raise GitError("This operation is unavailable on the selected side of the diff.")
    discard = action == "discard"
    if discard and (type(max_backup_bytes) is not int or snapshot.worktree_size > max_backup_bytes):
        raise GitError("The file exceeds the configured Discard undo backup limit.")
    path = snapshot.path
    try:
        source, working = _read_source(
            manager, path, read_size=None if snapshot.staged else snapshot.worktree_size,
        )
        if source != snapshot.source:
            raise GitError(_STALE)
        text = workdir_file_diff(manager, path, snapshot.staged, snapshot.context_lines)
        if _digest(text) != snapshot.patch_digest:
            raise GitError(_STALE)
        repo = manager.repo
        index = repo[pygit2.Oid(hex=source.index_oid)].data
        if snapshot.staged:
            old = repo.head.peel(pygit2.Commit).tree[path].data
            new = index
        else:
            old = index
            new = _filtered(repo, path, working, smudge=False)
        result = _project(
            text, lines, old, new, reverse=action != "stage",
            restored=_filtered(repo, path, index, smudge=True) if discard else None,
            worktree=working if discard else None,
        )
        if result == (working if discard else index):
            raise GitError("The selected changes would have no effect.")
        if discard:
            after = _publish(manager, path, source, worktree=result)
            return SelectionEdit(snapshot, after, working)
        oid = str(repo.create_blob(result))
        after = _publish(manager, path, source, oid=oid)
        return SelectionEdit(snapshot, after)
    except _ERRORS as exc:
        raise GitError(f"Cannot {action} selection in {path!r}: {exc}") from exc


def undo_selection(manager: RepositoryManager, edit: SelectionEdit) -> None:
    """Restore only the affected file or index entry while the expected state is intact."""
    snapshot = edit.snapshot
    try:
        oid = snapshot.source.index_oid if edit.backup is None else None
        _publish(manager, snapshot.path, edit.after, oid=oid, worktree=edit.backup)
    except _ERRORS as exc:
        raise GitError(f"Cannot undo selection in {snapshot.path!r}: {exc}") from exc
