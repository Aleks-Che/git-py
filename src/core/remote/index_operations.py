"""Literal, reversible index changes for one SSH checkout."""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from io import BytesIO

import pygit2

from src.core.diff_parser import (
    DiffLineType,
    ParsedDiffLine,
    filter_staged_diff_lines,
    parse_diff_lines,
)
from src.core.exceptions import GitError
from src.core.remote.files import _DIFF, _patch_text
from src.core.remote.mutation import ensure_writable, run
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.transport import FILE_LIMIT, check_file_path

Entry = tuple[str, int] | None
Entries = dict[str, Entry]
_OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
_MODES = (0o100644, 0o100755)
_EMPTY_BLOBS = {hashlib.new(kind, b"blob 0\0").hexdigest() for kind in ("sha1", "sha256")}
_WORKTREE = (
    pygit2.GIT_STATUS_WT_NEW | pygit2.GIT_STATUS_WT_MODIFIED
    | pygit2.GIT_STATUS_WT_DELETED | pygit2.GIT_STATUS_WT_TYPECHANGE
)
_STAGED = (
    pygit2.GIT_STATUS_INDEX_NEW | pygit2.GIT_STATUS_INDEX_MODIFIED
    | pygit2.GIT_STATUS_INDEX_DELETED | pygit2.GIT_STATUS_INDEX_TYPECHANGE
)


def _paths(paths: Iterable[str]) -> list[str]:
    if isinstance(paths, str):
        raise GitError("Select a list of files.")
    result = {}
    for path in paths:
        check_file_path(path)
        try:
            path.encode("utf-8")
        except UnicodeError:
            raise GitError("Index changes require UTF-8 file names.") from None
        result[path] = None
    if not result:
        raise GitError("Select at least one file.")
    if any(parent in result for path in result for parent in _parents(path)):
        raise GitError("The selection contains both a directory and a file inside it.")
    return list(result)


def _parents(path: str) -> Iterable[str]:
    while "/" in path:
        path = path.rsplit("/", 1)[0]
        yield path


def _entry(raw_oid: bytes, mode: bytes, *, links: bool) -> tuple[str, int]:
    oid = raw_oid.decode("ascii", "replace")
    if not _OID.fullmatch(oid) or not oid.strip("0"):
        raise GitError("Invalid index object from the server.")
    if mode not in (b"100644", b"100755") and not (links and mode == b"120000"):
        raise GitError("Select a regular file, not a directory, symbolic link or submodule.")
    return oid, int(mode, 8)


def _reject_intent(repo: RemoteRepositoryManager, entries: Entries) -> None:
    # git add -N and a staged empty file share the same mode and OID. Status
    # alone cannot tell them apart once the working file has been deleted.
    empty = [p.encode() for p, entry in entries.items() if entry and entry[0] in _EMPTY_BLOBS]
    if not empty:
        return
    diff = [
        "diff", "--cached", "--raw", "--no-abbrev", "-z", "--no-renames",
        "--no-ext-diff", "--no-textconv",
    ]
    visible, hidden = repo._batch([
        [*diff, "--ita-visible-in-index", "--"], [*diff, "--ita-invisible-in-index", "--"],
    ])

    def changes(data: bytes) -> dict[bytes, bytes]:
        fields = data[:-1].split(b"\0") if data else []
        if (data and not data.endswith(b"\0")) or len(fields) % 2:
            raise GitError("Incomplete staged changes from the server.")
        return dict(zip(fields[1::2], fields[::2], strict=True))

    visible.raise_for_status()
    hidden.raise_for_status()
    first, second = changes(visible.stdout), changes(hidden.stdout)
    if any(first.get(path) != second.get(path) for path in empty):
        raise GitError("Cannot safely update an intent-to-add entry.")


def _entries(
    repo: RemoteRepositoryManager, paths: list[str], *, tree: bool = False, links: bool = False,
) -> Entries:
    """Check both directions of file/directory conflicts, including missing targets."""
    selected = dict.fromkeys(paths)
    parents = {p for path in paths for p in _parents(path)}
    roots = list(dict.fromkeys(path.partition("/")[0] for path in paths))
    # Fall back to an unfiltered inventory for large batches rather than
    # exceeding the maximum length of the SSH command on Windows.
    if sum(len(path.encode()) + 4 for path in roots) > 8000:
        roots = []
    if tree:
        head = repo.head_info()[0]
        if not head:
            return selected
        args = ["ls-tree", "-r", "-z", head]
    else:
        args = ["ls-files", "-v", "--stage", "-z"]
    data = repo._git(["--literal-pathspecs", *args, "--", *roots]).stdout
    if not data:
        return selected
    if not data.endswith(b"\0"):
        raise GitError("Incomplete index response from the server.")
    for row in data[:-1].split(b"\0"):
        header, _, name = row.partition(b"\t")
        path = name.decode("utf-8", "surrogateescape")
        if not path:
            raise GitError("Invalid index record from the server.")
        if path not in selected:
            if path in parents or any(p in selected for p in _parents(path)):
                raise GitError("A directory conflicts with this file. Refresh and retry.")
            continue
        parts = header.split()
        if selected[path] is not None:
            raise GitError("Ambiguous index record from the server.")
        if tree and len(parts) == 3 and parts[1] == b"blob":
            selected[path] = _entry(parts[2], parts[0], links=links)
        elif not tree and len(parts) == 4 and parts[0] == b"H" and parts[3] == b"0":
            # 'H' excludes conflicts, skip-worktree and assume-unchanged.
            selected[path] = _entry(parts[2], parts[1], links=links)
        else:
            raise GitError("The index entry is not an ordinary, resolved file.")
    if not tree:
        _reject_intent(repo, selected)
    return selected


def snapshot_index_entries(repo: RemoteRepositoryManager, paths: Iterable[str]) -> Entries:
    return _entries(repo, _paths(paths))


def snapshot_index_entry(repo: RemoteRepositoryManager, path: str) -> Entry:
    return snapshot_index_entries(repo, [path])[path]


def _write_entries(repo: RemoteRepositoryManager, entries: Entries, *, links: bool = False) -> None:
    head = repo.head_info()[0]
    # An unborn repository can use SHA-256 too. hash-object without -w does
    # not store anything and works on Git versions predating --show-object-format.
    width = len(head) if head else len(
        repo._git(["hash-object", "--stdin"], stdin_bytes=b"").stdout.strip()
    )
    if width not in (40, 64):
        raise GitError("Unsupported Git object format.")
    records = bytearray()
    for path, entry in entries.items():
        check_file_path(path)
        oid, mode = entry if entry else ("0" * width, 0)
        if entry and (not _OID.fullmatch(oid) or len(oid) != width or not oid.strip("0")
                      or (mode not in _MODES and not (links and mode == 0o120000))):
            raise GitError("Invalid index snapshot.")
        records.extend(f"{mode:o} {oid}\t{path}\0".encode())
    run(repo, ["update-index", "-z", "--index-info"], stdin_bytes=bytes(records))


def _require_blobs(repo: RemoteRepositoryManager, entries: Entries) -> None:
    # --index-info would happily install a dangling reference after GC.
    oids = list(dict.fromkeys(entry[0] for entry in entries.values() if entry))
    if oids:
        if any(not _OID.fullmatch(oid) for oid in oids):
            raise GitError("Invalid index snapshot.")
        result = repo._git(
            ["cat-file", "--batch-check=%(objectname) %(objecttype)"],
            stdin_bytes="".join(f"{oid}\n" for oid in oids).encode(),
        )
        if result.stdout != "".join(f"{oid} blob\n" for oid in oids).encode():
            raise GitError("A saved file version is no longer available on the server.")


def restore_index_entries(repo: RemoteRepositoryManager, entries: Entries) -> None:
    """Restore a previously inspected selection in a single Git index transaction."""
    ensure_writable(repo)
    _require_blobs(repo, entries)
    snapshot_index_entries(repo, entries)
    _write_entries(repo, entries)
    repo.refresh_after_write()


def restore_index_entry(repo: RemoteRepositoryManager, path: str, snapshot: Entry) -> None:
    restore_index_entries(repo, {path: snapshot})


@dataclass(frozen=True)
class IndexChange:
    """Replay exact blobs, never re-stage later edits in the working tree."""

    head: tuple[str | None, str | None]
    before: Entries
    after: Entries

    def restore(
        self, repo: RemoteRepositoryManager, *, undo: bool, refresh: bool = True,
    ) -> None:
        ensure_writable(repo)
        expected, desired = (self.after, self.before) if undo else (self.before, self.after)
        if (repo.head_info()[0], repo.head_branch) != self.head:
            raise GitError("HEAD changed since staging. Refresh and review the changes.")
        _require_blobs(repo, desired)
        current = _entries(repo, list(expected), links=True)
        if current != expected:
            raise GitError("The index changed outside this operation. Refresh and retry.")
        _write_entries(repo, desired, links=True)
        if refresh:
            repo.refresh_after_write()


def _change_files(
    repo: RemoteRepositoryManager, paths: Iterable[str], *, staged: bool,
) -> IndexChange:
    names = _paths(paths)
    ensure_writable(repo)
    status = repo.get_raw_status()
    flags = _WORKTREE if staged else _STAGED
    if any(not status.get(path, 0) & flags for path in names):
        raise GitError("The selected files changed. Refresh and select them again.")
    before = _entries(repo, names, links=True)
    if staged:
        # update-index takes exact file names, never recursively stages a
        # directory, and acquires the index lock once for the whole selection.
        data = b"".join(path.encode() + b"\0" for path in names)
        run(repo, ["update-index", "--add", "--remove", "-z", "--stdin"], stdin_bytes=data)
        after = _entries(repo, names, links=True)
    else:
        after = _entries(repo, names, tree=True, links=True)
        _write_entries(repo, after, links=True)
    change = IndexChange((repo.head_info()[0], repo.head_branch), before, after)
    repo.refresh_after_write()
    return change


def stage_files(repo: RemoteRepositoryManager, paths: Iterable[str]) -> IndexChange:
    return _change_files(repo, paths, staged=True)


def unstage_files(repo: RemoteRepositoryManager, paths: Iterable[str]) -> IndexChange:
    return _change_files(repo, paths, staged=False)


def stage_file(repo: RemoteRepositoryManager, path: str) -> IndexChange:
    return stage_files(repo, [path])


def unstage_file(repo: RemoteRepositoryManager, path: str) -> IndexChange:
    return unstage_files(repo, [path])


unstage_changes = unstage_file


def _patch_label(prefix: str, path: str) -> bytes:
    # Git's C-quoted format, including literal spaces, tabs, quotes and UTF-8.
    return json.dumps(f"{prefix}/{path}", ensure_ascii=False).encode()


def _one_line_patch(
    path: str, data: bytes, offset: int, value: bytes, *, insert: bool,
) -> bytes:
    """Supply the exact preimage as context so Git cannot relocate a duplicate line."""
    unterminated = bool(data) and not data.endswith(b"\n")
    before = data.count(b"\n") + int(unterminated)
    if not 0 <= offset <= before or (not insert and offset == before):
        raise GitError("The selected line no longer matches the index.")
    if insert and ((offset == before and unterminated)
                   or (offset < before and not value.endswith(b"\n"))):
        raise GitError("Stage the full file to change an unterminated line.")
    after = before + (1 if insert else -1)
    left, right = _patch_label("a", path), _patch_label("b", path)
    patch = bytearray(b"diff --git " + left + b" " + right + b"\n")
    patch.extend(b"--- " + left + b"\n+++ " + right + b"\n")
    patch.extend(f"@@ -{int(bool(before))},{before} +{int(bool(after))},{after} @@\n".encode())

    def append(prefix: bytes, raw: bytes) -> None:
        patch.extend(prefix)
        patch.extend(raw)
        if not raw.endswith(b"\n"):
            patch.extend(b"\n\\ No newline at end of file\n")

    # Do not materialize a list of millions of rows for a file of short lines.
    for i, raw in enumerate(BytesIO(data)):
        if i == offset:
            if insert:
                append(b"+", value)
            elif raw != value:
                raise GitError("The selected line no longer matches the index.")
            else:
                append(b"-", raw)
                continue
        append(b" ", raw)
    if insert and offset == before:
        append(b"+", value)
    return bytes(patch)


def _line_bytes(patch: bytes, line: ParsedDiffLine) -> bytes:
    parsed = parse_diff_lines(_patch_text(patch))
    raw = patch.split(b"\n")
    if len(raw) != len(parsed) + 1 or line not in parsed:
        raise GitError("The diff changed. Refresh and select the line again.")
    index = parsed.index(line)
    ending = b"" if raw[index + 1] == b"\\ No newline at end of file" else b"\n"
    return raw[index][1:] + ending


def _head_relative_row(
    line: ParsedDiffLine, source: bytes, cached: bytes,
) -> tuple[bytes, int] | None:
    """Translate a local-style HEAD → worktree row to an index insertion cursor."""
    staged = _patch_text(cached)
    visible, rows = filter_staged_diff_lines(_patch_text(source), staged)
    if line not in rows:
        # A caller may have parsed the filtered text (its line numbers exclude
        # hidden rows), or supplied a native index → worktree row instead.
        mapped = dict(zip(parse_diff_lines(visible), rows, strict=True))
        if line not in mapped:
            return None
        line = mapped[line]
    cursor = line.old_line_number
    if cursor is None:
        raise GitError("Select a line in a diff hunk.")
    offset = max(0, cursor - 1)
    for row in parse_diff_lines(staged):
        if row.old_line_number is None:
            continue
        if row.line_type == DiffLineType.ADDITION and row.old_line_number <= cursor:
            offset += 1  # Insert after earlier clicks at this same position.
        elif row.line_type == DiffLineType.DELETION and row.old_line_number < cursor:
            offset -= 1
    return _line_bytes(source, line), offset


def _apply_line(
    repo: RemoteRepositoryManager, path: str, line: ParsedDiffLine,
    *, staged: bool, expected_patch: str | None,
) -> IndexChange:
    _paths([path])
    if line.line_type not in (DiffLineType.ADDITION, DiffLineType.DELETION):
        raise GitError("Select an added or deleted line.")
    ensure_writable(repo)
    head = repo.head_info()[0]
    required = pygit2.GIT_STATUS_WT_MODIFIED if staged else pygit2.GIT_STATUS_INDEX_MODIFIED
    status = repo.get_raw_status().get(path, 0)
    if not head or not status & required:
        raise GitError("Line staging requires a modified tracked text file.")
    before = snapshot_index_entries(repo, [path])
    entry = before[path]
    if not entry:
        raise GitError("The file is no longer in the index.")
    oid, _ = entry
    diff = ["--literal-pathspecs", "diff", *_DIFF, "-U3"]
    args = [*diff, *([] if staged else ["--cached", head]), "--", path]
    queries = [args, ["cat-file", "-s", oid]]
    if staged and expected_patch is None and status & pygit2.GIT_STATUS_INDEX_MODIFIED:
        queries.extend([[*diff, head, "--", path], [*diff, "--cached", head, "--", path]])
    results = repo._batch(queries)
    for response in results:
        response.raise_for_status()
    patch, size, *extra = results
    if not re.fullmatch(rb"[0-9]{1,20}\n?", size.stdout) or int(size.stdout) > FILE_LIMIT:
        raise GitError("This file exceeds the 16 MiB line staging limit.")
    if expected_patch is not None and _patch_text(patch.stdout) != expected_patch:
        raise GitError("The diff changed. Refresh and select the line again.")
    # An unstaged diff is index → worktree. A staged diff is HEAD → index,
    # so both the cursor and the insertion/removal direction are reversed.
    cursor = line.old_line_number if staged else line.new_line_number
    if cursor is None:
        raise GitError("Select a line in a diff hunk.")
    insert = (line.line_type == DiffLineType.ADDITION) == staged
    translated = _head_relative_row(line, extra[0].stdout, extra[1].stdout) if extra else None
    value, offset = translated or (_line_bytes(patch.stdout, line), max(0, cursor - 1))
    data = repo._git(["cat-file", "blob", oid]).stdout
    if len(data) != int(size.stdout) or b"\0" in data or b"\0" in value:
        raise GitError("Select a complete text file.")
    content = _one_line_patch(path, data, offset, value, insert=insert)
    run(
        repo, ["-c", "apply.ignoreWhitespace=no", "apply", "--cached", "--whitespace=nowarn", "-"],
        stdin_bytes=content,
    )
    after = snapshot_index_entries(repo, [path])
    change = IndexChange((head, repo.head_branch), before, after)
    repo.refresh_after_write()
    return change


def stage_diff_line(
    repo: RemoteRepositoryManager, path: str, line: ParsedDiffLine,
    *, expected_patch: str | None = None,
) -> IndexChange:
    return _apply_line(repo, path, line, staged=True, expected_patch=expected_patch)


def unstage_diff_line(
    repo: RemoteRepositoryManager, path: str, line: ParsedDiffLine,
    *, expected_patch: str | None = None,
) -> IndexChange:
    return _apply_line(repo, path, line, staged=False, expected_patch=expected_patch)


def repair_file_status(repo: RemoteRepositoryManager, paths: list[str]) -> None:
    """Refresh stat metadata while preserving blob IDs, modes and worktree contents."""
    names = _paths(paths)
    ensure_writable(repo)
    entries = snapshot_index_entries(repo, names)
    if not all(entries.values()):
        raise GitError("Select existing tracked files for index repair.")
    changed = repo._git([
        "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z", "--",
    ]).stdout.split(b"\0")
    dirty = set(changed)
    if any(path.encode() in dirty for path in names):
        raise GitError("Selected files have real unstaged changes. Use Stage or Discard instead.")
    # A cached CRLF size can survive --refresh. Reinserting the *same* entries
    # zeros those stat fields without reading content from the working tree.
    if snapshot_index_entries(repo, names) != entries:
        raise GitError("The index changed during repair. Refresh and retry.")
    _write_entries(repo, entries)
    # Never append path arguments to --refresh: Git would also stage those
    # files. Exit 1 is normal when another file has real unstaged changes.
    result = run(repo, ["update-index", "--refresh"], check=False)
    if result.returncode not in (0, 1):
        result.raise_for_status()
    if snapshot_index_entries(repo, names) != entries:
        raise GitError("The index changed during repair. Refresh and retry.")
    repo.refresh_after_write()
