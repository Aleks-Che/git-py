"""Worker-owned Git repository with an immutable snapshot for display."""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace

from src.core.exceptions import GitError, InvalidRefError, RepositoryNotFoundError
from src.core.models import (
    BranchInfo,
    CommitInfo,
    FileChange,
    FileStatus,
    RemoteInfo,
    StashInfo,
    TagInfo,
)
from src.core.remote import parsers
from src.core.remote.files import RemoteFilesMixin
from src.core.remote.transport import (
    MARKERS,
    CommandTransport,
    CompletedRemoteCommand,
    raise_for_status,
)
from src.core.repository import RepositoryManager

_LOG_OPTIONS = (
    "--no-show-signature", "--no-notes", "--no-decorate", "--no-patch", "--encoding=UTF-8",
    "--abbrev=7", "-z",
)
REMOTE_CONFIG = (
    "config", "--null", "--get-regexp",
    r"^(remote\..*\..*|remote\.pushdefault|branch\..*\.(remote|merge|pushremote)|"
    r"push\.default|url\..*\.(insteadof|pushinsteadof))$",
)
_OPEN = (
    ("rev-parse", "--is-bare-repository", "--is-inside-work-tree", "--show-prefix"),
    ("rev-parse", "--verify", "--quiet", "HEAD"),
    ("status", "--porcelain=v2", "-z", "--branch", "--no-renames", "--untracked-files=all",
     "--ignore-submodules=dirty"),
    ("for-each-ref", f"--format={parsers.BRANCH_FORMAT}", "refs/heads", "refs/remotes"),
    ("for-each-ref", f"--format={parsers.TAG_FORMAT}", "refs/tags"),
    ("stash", "list", *_LOG_OPTIONS, f"--format={parsers.STASH_FORMAT}"),
    REMOTE_CONFIG,
    ("remote", "-v"),
    MARKERS,
)
_FULL_SHA = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")


@dataclass(frozen=True)
class _Snapshot:
    bare: bool
    head: str | None
    branch: str | None
    branches: list[BranchInfo]
    tags: list[TagInfo]
    stashes: list[StashInfo]
    config: parsers.RemoteConfig
    status: dict[str, int]
    markers: frozenset[bytes]
    head_branch: str | None
    index_signature: tuple[bytes, ...]

    def tips(self) -> list[str]:
        # Pin the graph and its count to this snapshot, excluding stash parents,
        # notes, worktree-private refs and refs created after the last refresh.
        tips = [
            self.head, *(b.target_sha for b in self.branches), *(t.target_sha for t in self.tags),
        ]
        return list(dict.fromkeys(tip for tip in tips if tip))


def _copy(commit: CommitInfo) -> CommitInfo:
    return replace(commit, parents=commit.parents.copy())


def _log_args(limit: int) -> list[str]:
    return [
        "log", *_LOG_OPTIONS, "--date-order", f"--max-count={limit}",
        f"--format={parsers.LOG_FORMAT}",
    ]


def _count(data: bytes) -> int:
    if not re.fullmatch(rb"[0-9]{1,20}\n?", data):
        raise GitError("Invalid history count from the server.")
    return int(data)


class RemoteRepositoryManager(RemoteFilesMixin):
    """Load metadata in one batch. Only open/refresh replace the current snapshot.

    Use reader(new_transport) to take the snapshot into a separate worker. The
    previous transport can already have been closed. Never share a live socket.
    """

    def __init__(self, transport: CommandTransport, *, timeout: float = 30) -> None:
        if not transport.path:
            raise RepositoryNotFoundError("Specify the repository root on the server.")
        self.transport = transport
        self.timeout = timeout
        self.path = transport.path
        self._closed = False
        self._snapshot: _Snapshot | None = None
        self._commits: dict[str, CommitInfo] = {}
        self._count: int | None = None
        self.write_verified = False
        self.defer_refresh = False
        # One worker's completed Git operation, pinned before a later refresh.
        # A new reader must never inherit another command's result.
        self.history_result: tuple[str, str] | None = None
        # Git writes no operation marker for a conflicted stash apply.
        # Retain only the stages witnessed by the session that started it.
        self.stash_conflict: tuple[str, tuple[str, str], frozenset[bytes]] | None = None

    def __enter__(self) -> RemoteRepositoryManager:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self.transport.close()

    def reader(
        self, transport: CommandTransport, *, timeout: float | None = None,
    ) -> RemoteRepositoryManager:
        if self._snapshot is None:
            raise GitError("No repository snapshot is available.")
        if (transport.path != self.path
                or getattr(transport, "target", None) != getattr(self.transport, "target", None)):
            raise GitError("The new reader must use the same server and repository.")
        other = RemoteRepositoryManager(
            transport, timeout=self.timeout if timeout is None else timeout,
        )
        other._snapshot = self._snapshot
        other._commits = self._commits.copy()
        other._count = self._count
        other.stash_conflict = self.stash_conflict
        return other

    @property
    def is_open(self) -> bool:
        return self._snapshot is not None and not self._closed

    @property
    def is_bare(self) -> bool:
        return self.is_open and self._state.bare

    @property
    def _state(self) -> _Snapshot:
        if self._closed or self._snapshot is None:
            raise GitError("No repository is open.")
        return self._snapshot

    def _git(
        self, args: list[str], *, stdin_bytes: bytes | None = None, check: bool = True,
    ) -> CompletedRemoteCommand:
        if not self.is_open:
            raise GitError("No repository is open.")
        return self.transport.read(args, timeout=self.timeout, stdin_bytes=stdin_bytes, check=check)

    def _batch(self, commands: Sequence[Sequence[str]]) -> list[CompletedRemoteCommand]:
        if self._closed:
            raise GitError("The repository session has closed.")
        results = self.transport.run_batch(commands, timeout=self.timeout)
        if len(results) != len(commands):
            raise GitError("Incomplete batch response from the server.")
        return results

    def open(self) -> None:
        """Publish the complete snapshot only after validating all batch responses."""
        results = self._batch(_OPEN)
        location, oid, status, refs, tags, stash, config, verbose, markers = results
        raise_for_status(location)
        bare = location.stdout == b"true\nfalse\n\n"
        if not bare and location.stdout != b"false\ntrue\n\n":
            raise RepositoryNotFoundError("Open the repository root directory on the server.")
        for args, result in zip(_OPEN, results, strict=True):
            if bare and (result is status or result is stash):
                continue
            if (result is oid or result is config) and result.returncode == 1 and not result.stdout:
                continue  # unborn HEAD, or no matching remote settings
            raise_for_status(result, args)
        head = oid.stdout.removesuffix(b"\n").decode("ascii", "replace") or None
        if (head and not _FULL_SHA.fullmatch(head)) or (not head and not oid.returncode):
            raise GitError("Invalid HEAD in repository response.")
        branches = parsers.parse_branches(refs.stdout)
        current = next((b for b in branches if b.is_head), None)
        name = current.name if current else "HEAD" if head else None
        worktree = None if bare else parsers.parse_status(status.stdout)
        if (current and current.target_sha != head) or (worktree and (
            worktree.head != head or (head and worktree.branch != name)
        )):
            raise GitError("HEAD changed while loading the repository. Refresh to try again.")
        stashes, commits = parsers.parse_stashes(stash.stdout if not bare else b"")
        self._snapshot = _Snapshot(
            bare, head, name, branches, parsers.parse_tags(tags.stdout), stashes,
            parsers.parse_remote_config(config.stdout, verbose.stdout),
            worktree.raw if worktree else {},
            frozenset(markers.stdout.splitlines()),
            worktree.branch if worktree else name,
            worktree.index_signature if worktree else (),
        )
        self._commits = {commit.sha: commit for commit in commits}
        if self.stash_conflict and not any(
            item.status == FileStatus.CONFLICTED for item in self.get_status()
        ):
            self.stash_conflict = None
        self._count = None

    def refresh(self) -> None:
        self.open()

    def refresh_after_write(self) -> None:
        """Direct callers see their changes. The UI worker refreshes after saving Undo state."""
        if not self.defer_refresh:
            self.refresh()

    def head_info(self) -> tuple[str | None, str | None]:
        return self._state.head, self._state.branch

    @property
    def head_branch(self) -> str | None:
        """Include the symbolic branch even when HEAD is unborn."""
        return self._state.head_branch

    @property
    def index_signature(self) -> tuple[bytes, ...]:
        return self._state.index_signature

    @property
    def write_blocker(self) -> str:
        if self.is_bare:
            return "A working tree is required for this operation."
        # Some Git versions retain REBASE_HEAD after the last --continue.
        # Only the rebase directory (or an unmerged index) denotes a pause.
        if self._state.markers - {b"REBASE_HEAD"} or any(
            item.status == FileStatus.CONFLICTED for item in self.get_status()
        ):
            return "Finish the operation in progress on the server and refresh first."
        return ""

    @property
    def head_commit(self) -> CommitInfo:
        if not self._state.head:
            raise GitError("HEAD is unborn (repository has no commits yet).")
        return self.get_commit(self._state.head)

    @property
    def branches(self) -> list[BranchInfo]:
        return [replace(item) for item in self._state.branches]

    @property
    def tags(self) -> list[TagInfo]:
        return [replace(item) for item in self._state.tags]

    @property
    def stash_list(self) -> list[StashInfo]:
        return [replace(item) for item in self._state.stashes]

    def list_remotes(self) -> list[RemoteInfo]:
        return [replace(item) for item in self._state.config.remotes]

    def remote_config(self) -> dict[str, list[str]]:
        return {key: items.copy() for key, items in self._state.config.values.items()}

    def remote_signature(self, name: str) -> bytes:
        return self._state.config.signatures.get(name, b"")

    def remote_has_credentials(self, name: str) -> bool:
        return name in self._state.config.credentials

    def remote_tracking(self, name: str) -> tuple[tuple[str, str], ...]:
        return tuple(sorted(
            (b.name, b.target_sha) for b in self._state.branches
            if b.is_remote and b.name.startswith(name + "/")
        ))

    def is_merge_in_progress(self) -> bool:
        return b"MERGE_HEAD" in self._state.markers

    def is_rebase_in_progress(self) -> bool:
        return not self.is_bare and bool({b"rebase-merge", b"rebase-apply"} & self._state.markers)

    def get_raw_status(self) -> dict[str, int]:
        return self._state.status.copy()

    def get_status_from_raw(self, raw_status: dict[str, int]) -> list[FileChange]:
        return [FileChange(path, RepositoryManager._map_status(flags))
                for path, flags in raw_status.items()]

    def get_status(self) -> list[FileChange]:
        return self.get_status_from_raw(self._state.status)

    def _history(self, data: bytes) -> list[CommitInfo]:
        history = parsers.parse_log(data)
        self._commits.update((commit.sha, _copy(commit)) for commit in history)
        return history

    def cached_commit(self, sha: str) -> CommitInfo | None:
        """Return a graph record without ever starting a remote command."""
        commit = self._commits.get(sha)
        return _copy(commit) if commit is not None else None

    def get_commit(self, sha: str) -> CommitInfo:
        snapshot = self._state
        if sha == "HEAD":
            return self.head_commit
        if sha in self._commits:
            return _copy(self._commits[sha])
        if not sha or sha.startswith(("-", "^")) or ".." in sha or any(c in sha for c in "\0\r\n:"):
            raise InvalidRefError("Invalid revision.")
        revision = next(
            (b.target_sha for b in snapshot.branches if b.name == sha and not b.is_remote),
            sha,
        )
        if revision in self._commits:
            return _copy(self._commits[revision])
        args = [*_log_args(1), f"{revision}^{{commit}}", "--"]
        result = self._git(args, check=False)
        if result.returncode == 128:
            raise InvalidRefError("Unknown or unavailable revision.")
        raise_for_status(result, args)
        commits = self._history(result.stdout)
        if len(commits) != 1:
            raise InvalidRefError("Expected a single commit.")
        return commits[0]

    def get_history(self, branch: str | None = None, max_count: int = 100) -> list[CommitInfo]:
        if max_count <= 0:
            return []
        if branch is None:
            sha = self._state.head
            if not sha:
                return []
        else:
            sha = next((b.target_sha for b in self._state.branches
                        if b.name == branch and not b.is_remote), None)
            if not sha:
                raise InvalidRefError("Unknown branch.")
        return self._history(self._git([*_log_args(max_count), sha, "--"]).stdout)

    def get_all_history(
        self, max_count: int = 500, *, extra_tips: list[str] | None = None,
    ) -> list[CommitInfo]:
        if max_count <= 0:
            return []
        tips = self._state.tips()
        extra = extra_tips or []
        if not all(_FULL_SHA.fullmatch(value) for value in extra):
            raise InvalidRefError("Expected full commit IDs for extra history tips.")
        if not tips:
            self._count = 0
            if not extra:
                return []
        log = _log_args(max_count)
        # Avoid OS command-line limits even with thousands of distinct branches.
        # Git accepts the same full object IDs on stdin in one call per query.
        if len(tips) + len(extra) > 100:
            data = "\n".join([*tips, *extra]) + "\n"
            result = self._git([*log, "--stdin", "--"], stdin_bytes=data.encode())
            return self._history(result.stdout)
        commands = [[*log, *tips, *extra, "--"]]
        if self._count is None:
            commands.append(["rev-list", "--count", *tips, "--"])
        results = self._batch(commands)
        for result, args in zip(results, commands, strict=True):
            raise_for_status(result, args)
        if len(results) == 2:
            self._count = _count(results[1].stdout)
        return self._history(results[0].stdout)

    def count_all_history(self) -> int:
        tips = self._state.tips()
        if self._count is None:
            self._count = _count(self._git(
                ["rev-list", "--count", "--stdin"], stdin_bytes=("\n".join(tips) + "\n").encode(),
            ).stdout) if tips else 0
        return self._count
