"""Structured, readonly attribution of lines in a committed file."""
from __future__ import annotations

import re
from dataclasses import dataclass, replace

import pygit2

from src.core.exceptions import GitError
from src.core.file_history import revision_blob, run_history_git, validate_file_path
from src.core.repository import RepositoryManager


@dataclass(frozen=True)
class BlameHunk:
    sha: str
    path: str
    start: int
    original_start: int
    count: int
    author: str
    email: str
    timestamp: int


@dataclass(frozen=True)
class BlameResult:
    lines: tuple[str, ...]
    hunks: tuple[BlameHunk, ...]


def _decode_path(value: bytes) -> str:
    if not value.startswith(b'"'):
        return value.decode("utf-8", errors="surrogateescape")
    if not value.endswith(b'"'):
        raise GitError("Invalid quoted blame path.")
    data = value[1:-1]
    result = bytearray()
    escapes = {ord("a"): 7, ord("b"): 8, ord("t"): 9, ord("n"): 10,
               ord("v"): 11, ord("f"): 12, ord("r"): 13, ord('"'): 34, ord("\\"): 92}
    i = 0
    while i < len(data):
        char = data[i]
        i += 1
        if char != 92:
            result.append(char)
        elif i < len(data) and data[i] in escapes:
            result.append(escapes[data[i]])
            i += 1
        elif re.fullmatch(rb"[0-7]{3}", data[i:i + 3]):
            result.append(int(data[i:i + 3], 8))
            i += 3
        else:
            raise GitError("Invalid escape in blame path.")
    return result.decode("utf-8", errors="surrogateescape")


def parse_blame(output: bytes) -> BlameResult:
    """Parse --line-porcelain; source text is only read after the tab delimiter."""
    lines: list[str] = []
    hunks: list[BlameHunk] = []
    metadata: dict[bytes, bytes] = {}
    header = None
    for raw in output.split(b"\n"):
        if header is None:
            if not raw:
                continue
            match = re.fullmatch(rb"([0-9a-f]{40}|[0-9a-f]{64}) (\d+) (\d+)(?: \d+)?", raw)
            if match is None:
                raise GitError("Invalid blame header.")
            header = (match[1].decode("ascii"), int(match[2]), int(match[3]))
            metadata = {}
        elif raw.startswith(b"\t"):
            sha, original, final = header
            if final != len(lines) + 1:
                raise GitError("Incomplete or out-of-order blame output.")
            try:
                hunk = BlameHunk(
                    sha, _decode_path(metadata[b"filename"]), final, original, 1,
                    metadata[b"author"].decode("utf-8", errors="replace"),
                    metadata[b"author-mail"].decode("utf-8", errors="replace").strip("<>"),
                    int(metadata[b"author-time"]),
                )
            except (KeyError, ValueError) as exc:
                raise GitError("Incomplete blame metadata.") from exc
            lines.append(raw[1:].decode("utf-8", errors="replace").removesuffix("\r"))
            if (hunks and hunks[-1].sha == sha and hunks[-1].path == hunk.path
                    and hunks[-1].original_start + hunks[-1].count == original):
                hunks[-1] = replace(hunks[-1], count=hunks[-1].count + 1)
            else:
                hunks.append(hunk)
            header = None
        else:
            key, _, value = raw.partition(b" ")
            metadata[key] = value
    if header is not None:
        raise GitError("Incomplete blame output.")
    return BlameResult(tuple(lines), tuple(hunks))


def read_blame(
    repo_path: str, sha: str, path: str, *, max_bytes: int = 2 * 1024 * 1024,
    max_lines: int = 20000,
) -> BlameResult:
    path = validate_file_path(path)
    manager = RepositoryManager(repo_path)
    try:
        repo = manager.storage
        commit = manager.get_commit(sha)
        data = revision_blob(repo, commit.sha, path, max_bytes)
        if b"\0" in data:
            raise GitError("Blame is unavailable for binary files.")
        count = data.count(b"\n") + int(bool(data) and not data.endswith(b"\n"))
        if count > max_lines:
            raise GitError(f"File exceeds the blame limit ({max_lines} lines).")
        result = parse_blame(run_history_git(repo, [
            "blame", "--line-porcelain", "--encoding=UTF-8", commit.sha, "--", path,
        ]))
        if len(result.lines) != count:
            raise GitError("Blame did not return the complete committed file.")
        return result
    except (pygit2.GitError, KeyError, ValueError, OSError) as exc:
        raise GitError(f"Cannot read blame: {exc}") from exc
    finally:
        manager.close()
