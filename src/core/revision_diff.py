"""Compare two immutable commit trees, independent of ancestry and local staging."""
from __future__ import annotations

import os
import re
from collections import defaultdict, deque
from collections.abc import Iterator
from dataclasses import dataclass

import pygit2

from src.core.exceptions import GitError
from src.core.sha256_repository import _git

_COMMIT = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")
_READ_ONLY = {
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_ALLOW_PROTOCOL": "",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_TERMINAL_PROMPT": "0",
}
_DIFF_OPTIONS = [
    "--no-color", "--no-ext-diff", "--no-textconv", "--no-relative",
    "--ignore-submodules=none", "--submodule=short", "--find-renames",
]


@dataclass(frozen=True)
class RevisionPair:
    """The original selections stay pinned even in merge-base mode."""

    left: str | None
    right: str
    left_ref: str = ""
    right_ref: str = ""


@dataclass(frozen=True)
class RevisionFile:
    status: str
    old_path: str | None
    new_path: str | None
    old_gitlink: str = ""
    new_gitlink: str = ""


@dataclass(frozen=True)
class FileOccurrence:
    commit: str
    parents: tuple[str, ...]
    file: RevisionFile


@dataclass(frozen=True)
class TouchedPath:
    path: str
    occurrences: tuple[FileOccurrence, ...]


@dataclass(frozen=True)
class RevisionComparison:
    """Only the effective diff base changes when selecting a different mode."""

    base: str | None
    files: tuple[RevisionFile | TouchedPath, ...]
    parent_count: int = 0
    commits: tuple[tuple[str, str, str], ...] = ()


def _commit_id(sha: str) -> str:
    if not isinstance(sha, str) or not _COMMIT.fullmatch(sha):
        raise GitError("Compare requires full commit IDs.")
    return sha.lower()


def _verify(root: str, *commits: str) -> str:
    # A 40-character prefix also resolves in many SHA-256 repositories. Require
    # exact commit IDs, rejecting prefixes, trees, blobs and annotated tag IDs.
    ids = [_commit_id(sha) for sha in commits]
    resolved = _git(root, [
        "rev-parse", "--show-prefix", "--revs-only", "--end-of-options",
        *(f"{sha}^{{commit}}" for sha in ids),
    ], env=_READ_ONLY)
    prefix, *actual = resolved.removesuffix(b"\n").rsplit(b"\n", len(ids))
    if actual != [sha.encode() for sha in ids]:
        raise GitError("Compare requires full commit IDs from this repository.")
    # Git pathspecs are relative to the invocation directory, including when
    # the application opened a subdirectory. Name-status always lists root paths.
    return os.path.join(root, *(".." for _ in range(prefix.count(b"/"))))


def _require_root(root: str, sha: str) -> None:
    # rev-list/log may hide the parents of a shallow boundary. Check the actual
    # commit header so that boundary is never presented as a new project.
    raw = _git(root, ["cat-file", "commit", sha], env=_READ_ONLY)
    if b"\nparent " in raw.partition(b"\n\n")[0]:
        raise GitError("Only a root commit can be compared with the empty tree.")


def _diff(
    root: str, left: str | None, right: str, options: list[str], paths: tuple[str, ...] = (),
    max_bytes: int | None = None,
) -> bytes:
    if left is None:
        cwd = _verify(root, right)
        # A series starting at the root also uses the empty tree against its tip.
        # No -w: Git computes the format-specific ID without creating an object.
        left = os.fsdecode(_git(
            cwd, ["hash-object", "-t", "tree", "--stdin"], env=_READ_ONLY, input_data=b"",
        ).strip())
    else:
        cwd = _verify(root, left, right)
    return _git(cwd, [
        "-c", "core.quotePath=false", "diff", *_DIFF_OPTIONS, *options, left, right, "--", *paths,
    ], env=_READ_ONLY, output_limit=max_bytes)


def _fields(data: bytes) -> deque[bytes]:
    if data and not data.endswith(b"\0"):
        raise GitError("Incomplete revision comparison.")
    return deque(data.split(b"\0")[:-1])


def _read_files(fields: deque[bytes]) -> list[RevisionFile]:
    files = []
    while fields and fields[0]:
        raw = fields.popleft().lstrip(b"\n")
        old_link = new_link = ""
        if raw.startswith(b":"):
            metadata = raw[1:].split()
            if len(metadata) != 5:
                raise GitError("Incomplete file metadata in revision comparison.")
            before, after, old, new, raw = metadata
            if before == b"160000":
                old_link = _commit_id(os.fsdecode(old))
            if after == b"160000":
                new_link = _commit_id(os.fsdecode(new))
        if not re.fullmatch(rb"[ADMT]|R[0-9]{1,3}", raw):
            raise GitError("Invalid status in revision comparison.")
        status = chr(raw[0])
        if len(fields) < (2 if status == "R" else 1):
            raise GitError("Incomplete file list in revision comparison.")
        first = fields.popleft()
        last = fields.popleft() if status == "R" else first
        if not first or not last:
            raise GitError("Missing path in revision comparison.")
        files.append(RevisionFile(
            status,
            None if status == "A" else os.fsdecode(first),
            None if status == "D" else os.fsdecode(last),
            old_link, new_link,
        ))
    return files


def compare_revisions(root: str, left: str | None, right: str) -> list[RevisionFile]:
    """Use None for the empty tree when comparing a root or a series starting there."""
    fields = _fields(_diff(root, left, right, ["--raw", "--no-abbrev", "-z"]))
    files = _read_files(fields)
    if fields:
        raise GitError("Unexpected data in revision comparison.")
    return files


def gitlink_commits(root: str, left: str, right: str) -> tuple[tuple[str, str, str], ...]:
    """Summarize both sides, including divergent pins and pure history changes."""
    root = _verify(root, left, right)
    data = _git(root, [
        "log", "--no-show-signature", "--no-notes", "--no-patch", "--no-decorate",
        "--encoding=UTF-8", "--left-right", "--max-count=101", "--format=%m%H%x00%s",
        f"{left}...{right}", "--",
    ], env=_READ_ONLY, output_limit=2 * 1024 * 1024)
    if len(data) > 2 * 1024 * 1024:
        raise GitError("The submodule commit summary exceeds the preview limit.")
    rows = []
    for line in data.split(b"\n"):
        if line:
            sha, _, subject = line[1:].partition(b"\0")
            side = "A" if line.startswith(b"<") else "B"
            rows.append((side, _commit_id(os.fsdecode(sha)), subject.decode("utf-8", "replace")))
    return tuple(rows)


def compare_root(root: str, sha: str) -> RevisionComparison:
    _require_root(root, _commit_id(sha))
    return RevisionComparison(None, tuple(compare_revisions(root, None, sha)))


def merge_base(root: str, left: str, right: str) -> str:
    """Resolve exactly one best common ancestor without picking an arbitrary one."""
    cwd = _verify(root, left, right)
    bases = _git(cwd, ["merge-base", "--all", left, right],
                 env=_READ_ONLY, allowed=(0, 1)).splitlines()
    if not bases:
        raise GitError("No common ancestor found. Compare the two trees directly.")
    if len(bases) != 1:
        raise GitError("Multiple merge bases found. Choose a specific base commit.")
    return _commit_id(os.fsdecode(bases[0]))


def branch_tips(root: str, pair: RevisionPair) -> RevisionPair:
    """Resolve named sides in a single query. Never reinterpret a commit as a ref."""
    refs = {ref for ref in (pair.left_ref, pair.right_ref) if ref}
    for ref in refs:
        if (not ref.startswith(("refs/heads/", "refs/remotes/"))
                or not pygit2.reference_is_valid_name(ref)):
            raise GitError(f"Invalid branch reference: {ref!r}.")
    if not refs:
        return pair
    data = _git(root, ["for-each-ref", "--format=%(refname)%00%(objectname)", "--", *refs],
                env=_READ_ONLY)
    tips = {}
    for line in data.splitlines():
        name, _, sha = line.partition(b"\0")
        tips[os.fsdecode(name)] = _commit_id(os.fsdecode(sha))
    if not refs.issubset(tips):
        raise GitError("A selected branch no longer exists. Showing the pinned commits.")
    return RevisionPair(tips.get(pair.left_ref, pair.left), tips.get(pair.right_ref, pair.right),
                        pair.left_ref, pair.right_ref)


def _selected(
    root: str, selection: tuple[str, ...], *, paths: bool,
) -> Iterator[tuple[str, tuple[str, ...], list[RevisionFile]]]:
    """Load exact selected IDs in graph order, never inferring a range from rows."""
    ids = tuple(_commit_id(sha) for sha in selection)
    if not ids or len(ids) != len(set(ids)):
        raise GitError("Select distinct commits to compare.")
    # Bounded batches avoid Windows command-line limits and one process per commit.
    for offset in range(0, len(ids), 128):
        batch = ids[offset:offset + 128]
        data = _git(root, [
            "log", "--no-walk=unsorted", "--no-notes", "--no-show-signature",
            "--no-decorate", "--format=%x00%H%x00%P", "-z", "--root",
            "--diff-merges=first-parent", *_DIFF_OPTIONS,
            "--no-abbrev", "--raw" if paths else "--no-patch", *batch, "--",
        ], env=_READ_ONLY)
        fields = _fields(data)
        for sha in batch:
            if len(fields) < 3 or fields.popleft() or fields.popleft() != sha.encode():
                raise GitError("The selection contains a missing or incomplete commit ID.")
            parents = tuple(_commit_id(os.fsdecode(p)) for p in fields.popleft().split())
            if not parents:
                _require_root(root, sha)
            yield sha, parents, _read_files(fields)
        if fields:
            raise GitError("Unexpected data in selected commits.")


def compare_series(
    root: str, selection: tuple[str, ...], *, touched: bool = False,
) -> RevisionComparison:
    """Compare newest-first selections, either the net result or individual edits."""
    if touched:
        by_path: dict[str, list[FileOccurrence]] = defaultdict(list)
        for sha, parents, files in _selected(root, selection, paths=True):
            for file in files:
                occurrence = FileOccurrence(sha, parents, file)
                for path in {file.old_path, file.new_path} - {None}:
                    by_path[path].append(occurrence)
        return RevisionComparison(None, tuple(
            TouchedPath(path, tuple(by_path[path])) for path in sorted(by_path)
        ))

    previous = None
    for sha, parents, _ in _selected(root, selection, paths=False):
        if previous is not None and sha not in previous:
            raise GitError("Select a continuous parent chain or use All touched paths.")
        previous = parents
    base = previous[0] if previous else None
    files = compare_revisions(root, base, selection[0])
    return RevisionComparison(base, tuple(files), len(previous))


def revision_patch(
    root: str, left: str | None, right: str, file: RevisionFile, *,
    max_bytes: int = 2 * 1024 * 1024, full_document: bool = False,
) -> str:
    """Render a single file lazily. Binary changes use Git's textual notice."""
    if type(max_bytes) is not int or max_bytes < 1:
        raise GitError("Invalid revision patch size limit.")
    if (file.status not in {"A", "D", "M", "T", "R"}
            or (file.old_path is None) != (file.status == "A")
            or (file.new_path is None) != (file.status == "D")
            or (file.status in {"M", "T"}) != (file.old_path == file.new_path)):
        raise GitError("Invalid revision file.")
    paths = tuple(dict.fromkeys(p for p in (file.old_path, file.new_path) if p is not None))
    for path in paths:
        if "\0" in path or any(part in ("", ".", "..") for part in path.split("/")):
            raise GitError("Invalid revision file path.")
    # When a file became a directory, a literal path also matches its descendants.
    # Filtering by status isolates that file's deletion from the new children.
    # More context lines than the byte limit cannot fit in a valid preview.
    # Explicit context keeps both variants independent of the user's diff.context.
    context = max_bytes if full_document else 3
    options = ["--patch", f"--unified={context}", f"--diff-filter={file.status}"]
    data = _diff(root, left, right, options, paths, max_bytes)
    if len(data) > max_bytes:
        raise GitError(f"Revision patch exceeds the preview limit ({max_bytes} bytes).")
    if not data:
        raise GitError("This file is not part of the selected comparison.")
    return data.decode("utf-8", errors="replace")
