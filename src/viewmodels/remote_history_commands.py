"""History and conflict commands executed on a single worker-owned SSH checkout."""
from __future__ import annotations

from dataclasses import dataclass

import pygit2

from src.core.conflict_resolution import ConflictSnapshot
from src.core.exceptions import GitError, MergeConflictError, RebaseConflictError
from src.core.operations import RebaseContinueResult
from src.core.remote import ref_operations
from src.core.remote.mutation import ensure_writable
from src.core.remote.repository import RemoteRepositoryManager
from src.viewmodels.git_command import GitCommand

_Head = tuple[str, str]


@dataclass(frozen=True)
class HistoryOrigin:
    """The target of a merge may differ from the branch active before it."""

    kind: str
    checkout: _Head
    target: _Head
    auto_commit: bool = True
    author: pygit2.Signature | None = None
    source: str = ""
    message: str | None = None

    @classmethod
    def from_state(cls, state: dict) -> HistoryOrigin:
        target = (state["target_oid"], state["target_branch"])
        return cls(state["operation"], target, target)


class HistoryCommand(GitCommand):
    """Common SSH path for local command classes. Replay only the recorded result."""

    remote_origin: HistoryOrigin | None = None
    remote_result: _Head | None = None
    remote_pause: tuple[str, tuple[str, ...]] | None = None
    remote_index: tuple[bytes, ...] = ()
    remote_unstage = None

    def _execute_remote(self, operation: str, *args, **kwargs) -> None:
        if self.remote_result:
            self._restore_remote_result(undo=False)
            return
        repo = self._repo
        checkout = repo.head_info()
        target = checkout
        if branch := kwargs.get("target"):
            target = (ref_operations.branch_tip(repo, branch), branch)
        if not checkout[0] or not target[0]:
            raise GitError("An existing checkout and target commit are required.")
        auto = operation != "revert" and kwargs.get("create_commit", True)
        self.remote_origin = HistoryOrigin(
            operation, checkout, target, auto, kwargs.get("author"),
            args[0] if operation in ("merge_branch", "rebase_branch") else "",
            kwargs.get("message"),
        )
        self.remote_pause = None
        try:
            getattr(self.operations, operation)(repo, *args, **kwargs)
        except (MergeConflictError, RebaseConflictError):
            if not repo.defer_refresh:
                from src.core.remote.conflicts import read_conflict_state

                state = read_conflict_state(repo)
                if state:
                    self.remote_pause = state["operation"], state["identity"]
                    self._had_conflict_in_execute = state["operation"] == "merge"
            raise
        if not repo.defer_refresh:
            self.capture_remote_result()

    def capture_remote_result(self) -> None:
        """Capture a completed operation exactly once, never a partial resolution."""
        if self.remote_result or not self.remote_origin:
            return
        repo = self._repo
        origin = self.remote_origin
        if repo.write_blocker or repo.head_info()[1] != origin.target[1]:
            self.is_noop = True
            return
        self.remote_result = repo.head_info()
        if not origin.auto_commit:
            self.remote_index = repo.index_signature
        self.is_noop = self.remote_result == origin.checkout and not self.remote_index

    def _undo_remote(self) -> None:
        if self.remote_pause:
            origin = self.remote_origin
            operation, identity = self.remote_pause
            _abort(self._repo, self.operations, operation, identity)
            _return_to_checkout(self._repo, origin)
            self.remote_pause = None
            self._had_conflict_in_execute = False
            return
        self._restore_remote_result(undo=True)

    def _restore_remote_result(self, *, undo: bool) -> None:
        origin, end = self.remote_origin, self.remote_result
        if not origin or not end:
            raise GitError("No completed SSH operation to restore.")
        repo = self._repo
        ensure_writable(repo)
        if repo.head_info() != (end if undo else origin.checkout):
            raise GitError("HEAD changed since the operation. Review the current branch.")
        if self.remote_index:
            # Staging-only commands start with a clean index. Undo leaves the
            # edits on disk, as with a local mixed reset. Redo reuses the blobs.
            if undo:
                if repo.index_signature != self.remote_index:
                    raise GitError("The index changed since the operation.")
                paths = [record.split(b" ", 2)[2].decode() for record in self.remote_index]
                self.remote_unstage = self.operations.unstage_files(repo, paths)
            else:
                self.remote_unstage.restore(repo, undo=True)
            return
        if origin.checkout != origin.target:
            if undo:
                _check_checkout(repo, origin.checkout)
            else:
                ref_operations.restore_checkout(repo, origin.checkout, origin.target)
                if repo.defer_refresh:
                    repo.refresh()
        destination = origin.target if undo else end
        if repo.head_info() != destination:
            mode = "soft" if origin.kind == "squash_commits" else "hard"
            self.operations.reset(repo, destination[0], mode)
        if undo:
            _return_to_checkout(repo, origin)


def _abort(repo, ops, operation: str, identity: tuple) -> None:
    abort = {
        "merge": ops.abort_merge, "rebase": ops.abort_rebase,
        "cherry-pick": ops.abort_cherry_pick, "revert": ops.abort_revert,
    }.get(operation)
    if not abort:
        raise GitError("Unsupported Git operation.")
    abort(repo, expected_identity=identity)


def _check_checkout(repo, checkout: _Head) -> None:
    sha, branch = checkout
    if branch != "HEAD" and ref_operations.branch_tip(repo, branch) != sha:
        raise GitError("The original branch has changed. Cannot switch back.")


def _return_to_checkout(repo, origin: HistoryOrigin) -> None:
    if origin.checkout != origin.target:
        if repo.defer_refresh:
            repo.refresh()
        ref_operations.restore_checkout(repo, origin.target, origin.checkout)


class RemoteConflictCommand(HistoryCommand):
    """Validate the live operation before resolving, continuing or aborting it."""

    is_noop = True

    def __init__(
        self, repo: RemoteRepositoryManager, state: dict, origin: HistoryOrigin | None,
        action: str, *, path: str = "", data: bytes | None = None,
        snapshot: ConflictSnapshot | None = None, side: str | None = None,
    ):
        self._repo = repo
        self._expected = state["identity"]
        self._operation = state["operation"]
        self._action = action
        self._path = path
        self._data = data
        self._snapshot = snapshot
        self._side = side
        self.remote_origin = origin or HistoryOrigin.from_state(state)
        self.warning = ""
        self.finished = False

    @property
    def name(self) -> str:
        return f"{self._action} {self._operation}"

    def execute(self) -> None:
        if self.remote_result:
            self._restore_remote_result(undo=False)
            return
        repo = self._repo
        ops = self.operations
        repo.refresh()
        state = ops.read_conflict_state(repo)
        if not state or state["identity"] != self._expected:
            self.warning = "The operation changed on the server. Review the refreshed checkout."
            return
        if state.get("unsupported") or state["operation"] != self._operation:
            raise GitError(state.get("unsupported") or "This operation cannot be resumed.")
        guard = {"expected_identity": self._expected}
        op = self._operation
        origin = self.remote_origin
        if self._action == "abort":
            if origin.checkout != origin.target:
                _check_checkout(repo, origin.checkout)
            _abort(repo, ops, op, self._expected)
            _return_to_checkout(repo, origin)
            return
        if self._action == "resolve":
            if self._path not in state["conflicting_paths"]:
                self.warning = "This file was resolved externally. Review before continuing."
                return
            file = self._snapshot or ops.load_conflict(repo, self._path)
            if file.path != self._path:
                raise GitError("The selected conflict changed. Reopen the file.")
            ops.resolve_conflict(repo, file, self._data, side=self._side)
            self._data = self._snapshot = None
            if ops.conflicting_paths(repo):
                return
        elif state["conflicting_paths"]:
            self.warning = "Resolve all conflicting files before continuing."
            return
        source = state["source_oid"]
        if op == "merge":
            # Keep the original label in the message, but use the pinned
            # MERGE_HEAD even if the source ref moved during the conflict.
            target = state["target_branch"]
            message = origin.message or f"Merge {origin.source or source[:12]} into {target}"
            ops.complete_merge(repo, source, target=target, message=message, **guard)
        elif op == "rebase":
            if ops.complete_rebase_continue(repo, **guard) == RebaseContinueResult.CONFLICTS_REMAIN:
                return
        elif op == "cherry-pick":
            ops.complete_cherry_pick(repo, source, create_commit=origin.auto_commit, **guard)
        elif op == "revert":
            ops.complete_revert(
                repo, source, author=origin.author, create_commit=origin.auto_commit, **guard,
            )
        self.finished = True
        if not repo.defer_refresh:
            self.capture_remote_result()

    def undo(self) -> None:
        self._undo_remote()
