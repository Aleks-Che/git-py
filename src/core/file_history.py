"""Read a file's committed history without checkout or index changes."""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import PurePosixPath

import pygit2

from src.core.exceptions import GitError, GitNotInstalledError
from src.core.repository import RepositoryManager
from src.core.sha256_repository import Sha256Repository


@dataclass(frozen=True)
class FileRevision:
    sha: str
    path: str
    old_path: str
    status: str
    author: str
    timestamp: int
    message: str


@dataclass(frozen=True)
class FileHistoryPage:
    anchor: str
    revisions: tuple[FileRevision, ...]
    next_offset: int | None


@dataclass(frozen=True)
class FileRevisionPreview:
    text: str
    diff: str
    message: str = ""
    can_blame: bool = True


def validate_file_path(path: str) -> str:
    if os.name == "nt":
        path = path.replace("\\", "/")
    parts = PurePosixPath(path)
    if (not path or "\0" in path or parts.is_absolute() or ".." in parts.parts
            or path in (".", "/") or re.match(r"^[A-Za-z]:", path)):
        raise GitError("File history requires a repository-relative file path.")
    return path


def run_history_git(
    repo: pygit2.Repository | Sha256Repository, args: list[str], timeout: int = 60,
) -> bytes:
    """Run a readonly Git query with explicit repository identity and raw output."""
    env = os.environ.copy()
    for key in (
        "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
        "GIT_EXTERNAL_DIFF", "GIT_DIFF_OPTS",
    ):
        env.pop(key, None)
    command = ["git", "--no-pager", "--no-optional-locks", "--literal-pathspecs",
               "-c", "core.quotePath=false", f"--git-dir={repo.path}"]
    if repo.workdir:
        command.append(f"--work-tree={repo.workdir}")
    try:
        result = subprocess.run(
            [*command, *args], cwd=repo.workdir or repo.path, env=env,
            capture_output=True, check=False, timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except FileNotFoundError as exc:
        raise GitNotInstalledError("`git` CLI is not in PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"File history query timed out after {timeout}s.") from exc
    except OSError as exc:
        raise GitError(f"Cannot read file history: {exc}") from exc
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise GitError(f"Cannot read file history: {detail}")
    return result.stdout


def _parse_history(output: bytes) -> list[FileRevision]:
    """Consume fixed-size metadata before name-status, including empty messages."""
    if output and not output.endswith(b"\0"):
        raise GitError("Incomplete file history output.")
    tokens = output.split(b"\0")
    records: list[FileRevision] = []
    seen: set[str] = set()
    index = 0
    sha, author, timestamp, subject = "", "", 0, ""
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token:
            continue
        if re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", token):
            sha = token.decode("ascii")
            if index + 3 > len(tokens):
                raise GitError("Incomplete file history metadata.")
            name, when, message = tokens[index:index + 3]
            index += 3
            author = name.decode("utf-8", "replace")
            try:
                timestamp = int(when)
            except ValueError as exc:
                raise GitError("Invalid file history timestamp.") from exc
            subject = message.partition(b"\n")[0].removesuffix(b"\r").decode("utf-8", "replace")
            continue
        status = token.lstrip(b"\r\n").decode("ascii", errors="replace")
        if not sha or not re.fullmatch(r"[ACDMRTUXB][0-9]*", status):
            raise GitError("Invalid file history record.")
        count = 2 if status[0] in "RC" else 1
        if index + count > len(tokens) or not all(tokens[index:index + count]):
            raise GitError("Incomplete file history path.")
        paths = [p.decode("utf-8", errors="surrogateescape")
                 for p in tokens[index:index + count]]
        index += count
        if sha not in seen:
            seen.add(sha)
            records.append(FileRevision(
                sha, paths[-1], paths[0], status[0], author, timestamp, subject,
            ))
    return records


def read_file_history(
    repo_path: str, path: str, revision: str = "HEAD", *, offset: int = 0, limit: int = 100,
) -> FileHistoryPage:
    path = validate_file_path(path)
    if offset < 0 or not 1 <= limit <= 1000:
        raise GitError("Invalid file history page size or offset.")
    manager = RepositoryManager(repo_path)
    try:
        repo = manager.storage
        if revision == "HEAD" and manager.head_info()[0] is None:
            return FileHistoryPage("", (), None)
        anchor = repo.resolve(revision) if manager.cli else manager.get_commit(revision).sha
        output = run_history_git(repo, [
            "log", "--no-show-signature", "--no-notes", "--no-color", "--no-ext-diff",
            "--no-textconv", "--root", "--follow", "--diff-merges=first-parent", "--name-status",
            "-z", "-M", "--encoding=UTF-8", "--format=%x00%H%x00%an%x00%at%x00%B",
            f"--skip={offset}", f"--max-count={limit + 1}",
            anchor, "--", path,
        ])
        rows = _parse_history(output)
        return FileHistoryPage(
            anchor, tuple(rows[:limit]), offset + limit if len(rows) > limit else None,
        )
    except (pygit2.GitError, KeyError, ValueError, OSError) as exc:
        raise GitError(f"Cannot read file history: {exc}") from exc
    finally:
        manager.close()


def revision_blob(
    repo: pygit2.Repository | Sha256Repository, sha: str, path: str, max_bytes: int,
) -> bytes:
    """Read a regular file at an immutable revision, with a pre-allocation size limit."""
    if isinstance(repo, Sha256Repository):
        return repo.blob(sha, path, max_bytes)
    commit = repo.revparse_single(sha).peel(pygit2.Commit)
    entry = commit.tree[path]
    if entry.filemode not in (0o100644, 0o100755):
        raise GitError("History preview supports regular files, not symlinks or submodules.")
    blob = repo[entry.id]
    if blob.size > max_bytes:
        raise GitError(f"File exceeds the history preview limit ({max_bytes} bytes).")
    return bytes(blob.data)


def read_file_revision(
    repo_path: str, revision: FileRevision, *, max_bytes: int = 2 * 1024 * 1024,
) -> FileRevisionPreview:
    path = validate_file_path(revision.path)
    old_path = validate_file_path(revision.old_path)
    manager = RepositoryManager(repo_path)
    try:
        repo = manager.storage
        commit = manager.get_commit(revision.sha)
        data = b"" if revision.status == "D" else revision_blob(
            repo, commit.sha, path, max_bytes,
        )
        previous = b""
        if commit.parents:
            try:
                previous = revision_blob(repo, commit.parents[0], old_path, max_bytes)
            except KeyError:
                pass
        binary = b"\0" in data or b"\0" in previous
        diff = run_history_git(repo, [
            "show", "--format=", "--no-notes", "--no-color", "--no-ext-diff",
            "--no-textconv", "--diff-merges=first-parent", "--root", "-M",
            commit.sha, "--", old_path, path,
        ]).decode("utf-8", errors="replace")
        if len(diff.encode("utf-8")) > max_bytes * 4:
            raise GitError("Diff exceeds the history preview limit.")
        message = ""
        if revision.status == "D":
            message = "File deleted in this commit. Select an older revision for content and blame."
        elif binary:
            message = "Binary file. Text preview and blame are unavailable."
        return FileRevisionPreview(
            "" if binary else data.decode("utf-8", errors="replace"), diff, message,
            not binary and revision.status != "D",
        )
    except (pygit2.GitError, KeyError, ValueError, OSError) as exc:
        raise GitError(f"Cannot read file revision: {exc}") from exc
    finally:
        manager.close()
