"""Read-only, path-literal file and patch queries for remote repositories."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from src.core.exceptions import GitError
from src.core.models import FileChange, FileContent, FileStatus
from src.core.remote.transport import FILE_LIMIT, CommandTransport, check_file_path

_PATCH_LIMIT = 32 * 1024 * 1024
_OID = re.compile(rb"(?:[a-f0-9]{40}|[a-f0-9]{64})")
_DIFF = (
    "--no-ext-diff", "--no-textconv", "--no-color", "--src-prefix=a/", "--dst-prefix=b/",
    "--find-renames", "--ignore-submodules=dirty",
)
_STATUS = {
    b"A": FileStatus.NEW, b"M": FileStatus.MODIFIED, b"D": FileStatus.DELETED,
    b"T": FileStatus.TYPE_CHANGED, b"R": FileStatus.RENAMED, b"C": FileStatus.COPIED,
    b"U": FileStatus.CONFLICTED,
}


@dataclass(frozen=True)
class _Change:
    status: FileStatus
    path: str
    old: str = ""


def _changes(data: bytes) -> list[_Change]:
    """Parse --name-status -z. A rename/copy consumes two NUL-delimited paths."""
    if not data:
        return []
    if not data.endswith(b"\0"):
        raise GitError("Incomplete file list from the server.")
    records = iter(data[:-1].split(b"\0"))
    changes = []
    try:
        for token in records:
            if not re.fullmatch(rb"[AMDTU]|[RC](?:100|0[0-9]{2})", token):
                raise GitError("Invalid change status from the server.")
            status = _STATUS[token[:1]]
            first = next(records).decode()
            check_file_path(first)
            if status in (FileStatus.RENAMED, FileStatus.COPIED):
                second = next(records).decode()
                check_file_path(second)
                changes.append(_Change(status, second, first))
            else:
                changes.append(_Change(status, first))
    except (UnicodeError, StopIteration):
        raise GitError("Invalid file list from the server.") from None
    return changes


def _context(lines: int) -> str:
    if type(lines) is not int or lines < 0:
        raise GitError("Invalid patch context size.")
    return f"-U{min(lines, (1 << 28) - 1)}"


def _patch_text(data: bytes) -> str:
    if len(data) > _PATCH_LIMIT:
        raise GitError("This patch exceeds the 32 MiB preview limit. Select a smaller change.")
    return data.decode("utf-8", "replace")


def _untracked_patch(path: str, data: bytes) -> str:
    """Do not hand a potentially replaced path to diff --no-index outside Git."""
    def label(prefix: str) -> str:
        name = f"{prefix}/{path}"
        return json.dumps(name, ensure_ascii=False) if re.search(r'["\x00-\x1f]', path) else name

    before, after = label("a"), label("b")
    header = f"diff --git {before} {after}\nnew file mode 100644\n"
    if not data:
        return header
    if b"\0" in data[:8000]:
        return header + f"Binary files /dev/null and {after} differ\n"
    count = data.count(b"\n") + int(not data.endswith(b"\n"))
    body = b"+" + data.removesuffix(b"\n").replace(b"\n", b"\n+") + b"\n"
    if not data.endswith(b"\n"):
        body += b"\\ No newline at end of file\n"
    return header + f"--- /dev/null\n+++ {after}\n@@ -0,0 +1,{count} @@\n" + _patch_text(body)


def _blob_record(data: bytes, path: str, index: bool) -> tuple[str, int | None]:
    header, _, name = data.removesuffix(b"\0").partition(b"\t")
    parts = header.split()
    if name != path.encode() or len(parts) != (3 if index else 4):
        raise GitError("Expected one regular file. It may be unmerged or missing.")
    if parts[0] not in (b"100644", b"100755"):
        raise GitError("Cannot preview a symbolic link, submodule or directory.")
    oid = parts[1] if index else parts[2]
    if not _OID.fullmatch(oid) or (index and parts[2] != b"0"):
        raise GitError("Invalid file object from the server.")
    return oid.decode("ascii"), None if index else _size(parts[3])


def _size(raw: bytes) -> int:
    if not re.fullmatch(rb"[0-9]{1,20}", raw):
        raise GitError("Invalid file size from the server.")
    size = int(raw)
    if size > FILE_LIMIT:
        raise GitError("This file exceeds the 16 MiB preview limit.")
    return size


@dataclass(frozen=True)
class StashFile:
    change: FileChange
    revision: str


class RemoteFilesMixin:
    """The repository supplies an open transport and its usual revision resolver."""

    transport: CommandTransport
    timeout: float

    def head_contains_file(self, path: str) -> bool:
        check_file_path(path)
        head, _ = self.head_info()
        if not head:
            return False
        args = ["--literal-pathspecs", "ls-tree", "-z", head, "--", path]
        return bool(self._git(args).stdout)

    def _commit_diff(self, sha: str) -> list[str]:
        commit = self.get_commit(sha)
        # Explicit endpoints avoid combined merge diffs. diff-tree --root also
        # works with SHA-256 without writing the empty-tree object anywhere.
        if commit.parents:
            return ["--literal-pathspecs", "diff", *_DIFF, commit.parents[0], commit.sha]
        return [
            "--literal-pathspecs", "diff-tree", "--root", "--no-commit-id", "-r",
            *_DIFF, commit.sha,
        ]

    def get_commit_changes(self, sha: str) -> list[FileChange]:
        args = [*self._commit_diff(sha), "--name-status", "-z", "--"]
        return [FileChange(c.path, c.status) for c in _changes(self._git(args).stdout)]

    def get_commit_diff_text(self, sha: str, context_lines: int = 3) -> str:
        args = [*self._commit_diff(sha), "-p", _context(context_lines), "--"]
        return _patch_text(self._git(args).stdout)

    def get_stash_files(self, sha: str) -> list[StashFile]:
        """Include saved working files, index-only changes and untracked replacements."""
        if not any(item.sha == sha for item in self.stash_list):
            raise GitError("The selected stash is no longer available. Refresh the repository.")
        commit = self.get_commit(sha)
        if len(commit.parents) not in (2, 3):
            raise GitError("Expected a stash with a base and an index.")
        base, index, *untracked = commit.parents
        # A renamed path has two independent endpoints when restoring one file.
        # An untracked file can reappear at a staged deletion (same path).
        args = [*_DIFF, "--no-renames", "--name-status", "-z"]
        commands = [
            ["diff", *args, base, index, "--"],
            ["diff", *args, base, sha, "--"],
        ]
        if untracked:
            commands.append([
                "diff-tree", "--root", "--no-commit-id", "-r", *args, untracked[0], "--",
            ])
        files = {}
        for revision, result in zip([index, sha, *untracked], self._batch(commands), strict=True):
            result.raise_for_status()
            for change in _changes(result.stdout):
                files[change.path] = StashFile(FileChange(change.path, change.status), revision)
        return [files[path] for path in sorted(files)]

    def get_stash_diff_text(self, sha: str, context_lines: int = 3) -> str:
        commit = self.get_commit(sha)
        context = _context(context_lines)
        commands = [[*self._commit_diff(commit.sha), "-p", context, "--"]]
        if any(item.sha == commit.sha for item in self.stash_list):
            # A file can be edited in the index but match HEAD on disk.
            files = self.get_stash_files(commit.sha)
            base, index = commit.parents[:2]
            paths = [f.change.path for f in files if f.revision == index]
            if paths:
                commands.append([
                    "--literal-pathspecs", "diff", *_DIFF, "--no-renames", "-p",
                    context, base, index, "--", *paths,
                ])
        if len(commit.parents) == 3:
            # The third parent is a separate root containing untracked files.
            commands.append([*self._commit_diff(commit.parents[2]), "-p", context, "--"])
        results = self._batch(commands)
        for result in results:
            result.raise_for_status()
        return _patch_text(b"".join(result.stdout for result in results))

    def get_commit_file_diff_text(
        self, sha: str, path: str, context_lines: int = 3,
    ) -> str:
        check_file_path(path)
        return self._selected_patch(self._commit_diff(sha), path, context_lines)

    def _selected_patch(self, diff: list[str], path: str, context: int) -> str:
        # Limiting Git to one path hides renames. Ask for the cheap name
        # list in the same round trip and include both paths only on a hit.
        patch = [*diff, "-p", _context(context), "--"]
        names, selected = self._batch([[*diff, "--name-status", "-z", "--"], [*patch, path]])
        names.raise_for_status()
        selected.raise_for_status()
        for change in _changes(names.stdout):
            if change.old and path in (change.old, change.path):
                selected = self._git([*patch, change.old, change.path])
                break
        return _patch_text(selected.stdout)

    def _require_worktree(self) -> None:
        if not self.is_open or self.is_bare:
            raise GitError("No working directory is open.")

    def get_workdir_diff_text(self, context_lines: int = 3) -> str:
        self._require_worktree()
        head, _ = self.head_info()
        if not head:
            return ""
        args = ["diff", *_DIFF, _context(context_lines), head, "--"]
        return _patch_text(self._git(args).stdout)

    def get_workdir_file_diff_text(
        self, path: str, *, staged: bool = False, context_lines: int = 3,
    ) -> str:
        self._require_worktree()
        check_file_path(path)
        diff = ["--literal-pathspecs", "diff", *_DIFF]
        if staged:
            head = self.head_info()[0]
            staged_diff = [*diff, "--cached"]
            if head:
                staged_diff.append(head)
            return self._selected_patch(staged_diff, path, context_lines)
        files = ["--literal-pathspecs", "ls-files", "-z"]
        patch = [*diff, _context(context_lines)]
        untracked, conflict, selected = self._batch([
            [*files, "--others", "--exclude-standard", "--", path],
            [*files, "--unmerged", "--", path],
            [*patch, "--", path],
        ])
        for result in (untracked, conflict, selected):
            result.raise_for_status()
        if untracked.stdout == path.encode() + b"\0":
            content = self.transport.read_worktree_file(path, timeout=self.timeout)
            if content is None:
                raise GitError("The untracked file disappeared. Refresh the repository.")
            return _untracked_patch(path, content)
        if conflict.stdout:
            # A combined patch has two columns and is not a unified diff.
            ours = any(row.partition(b"\t")[0].endswith(b" 2")
                       for row in conflict.stdout.split(b"\0"))
            side = "--ours" if ours else "--theirs"
            selected = self._git([*patch, side, "--", path])
        return _patch_text(selected.stdout)

    def read_file_content(
        self, path: str, *, staged: bool = False, sha: str | None = None,
    ) -> FileContent:
        """Preview the selected bytes, falling back only for a deleted file."""
        check_file_path(path)
        index = ["--literal-pathspecs", "ls-files", "-z", "--stage", "--", path]

        def tree(oid: str) -> list[str]:
            return ["--literal-pathspecs", "ls-tree", "-z", "-l", oid, "--", path]

        deleted = False
        if sha is not None:
            commit = self.get_commit(sha)
            queries = [tree(oid) for oid in (commit.sha, *commit.parents[:1])]
        else:
            self._require_worktree()
            queries = [index]
            if staged:
                head, _ = self.head_info()
                if head:
                    queries.append(tree(head))
            else:
                content = self.transport.read_worktree_file(path, timeout=self.timeout)
                if content is not None:
                    return FileContent(content)
                deleted = True
        for i, result in enumerate(self._batch(queries)):
            result.raise_for_status()
            if not result.stdout:
                continue
            oid, size = _blob_record(result.stdout, path, index=sha is None and i == 0)
            if size is None:
                size = _size(self._git(["cat-file", "-s", oid]).stdout.strip())
            data = self._git(["cat-file", "blob", oid]).stdout
            if len(data) != size:
                raise GitError("Incomplete file content from the server.")
            return FileContent(data, before_deletion=deleted or i > 0)
        raise GitError("The file is missing from this version and its previous version.")
