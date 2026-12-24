"""History and conflict commands executed on a single worker-owned SSH checkout."""
from __future__ import annotations

from dataclasses import dataclass

import pygit2

from src.core.conflict_resolution import ConflictSnapshot
from src.core.exceptions import GitError, MergeConflictError, RebaseConflictError
from src.core.operations import RebaseContinueResult
from src.core.remote import ref_operations
from src.core.remote.history import check_history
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
        source = ""
        if operation in ("merge_branch", "rebase_branch"):
            source = args[0]
        elif operation == "apply_pull":
            source = f"{args[0].remote}/{args[0].upstream}"
        self.remote_origin = HistoryOrigin(
            operation, checkout, target, auto, kwargs.get("author"),
            source, kwargs.get("message"),
        )
        self.remote_pause = None
        repo.history_result = None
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
        if auto or not repo.defer_refresh:
            self.capture_remote_result()

    def capture_remote_result(self) -> None:
        """Capture a completed operation exactly once, never a partial resolution."""
        if self.remote_result or not self.remote_origin:
            return
        repo = self._repo
        origin = self.remote_origin
        # A concurrent commit can already be visible in the post-operation
        # snapshot. Only the pinned command result belongs in Undo history.
        if not repo.history_result or repo.history_result[1] != origin.target[1]:
            raise GitError("Cannot verify the completed SSH operation. Check the server.")
        if not origin.auto_commit:
            if repo.write_blocker or repo.head_info() != origin.checkout:
                self.is_noop = True
                return
            self.remote_index = repo.index_signature
        self.remote_result = repo.history_result
        self.is_noop = self.remote_result == origin.checkout and not self.remote_index

    def _undo_remote(self) -> None:
        if self.remote_pause:
            origin = self.remote_origin
            operation, identity = self.remote_pause
            _abort(self._repo, self.operations, operation, identity, origin)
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
        destination = origin.target if undo else end
        switch = origin.checkout != origin.target
        ref_only = origin.kind == "squash_commits"
        check_history(
            repo, end if undo else origin.checkout, destination[0],
            other=(origin.checkout if undo else origin.target) if switch else None,
            ref_only=ref_only,
        )
        if switch and not undo:
            ref_operations.restore_checkout(repo, origin.checkout, origin.target)
            if repo.defer_refresh:
                repo.refresh()
            if repo.head_info() != origin.target:
                raise GitError("The merge target changed during checkout. Review its new tip.")
        if repo.head_info() != destination:
            mode = "soft" if ref_only else "hard"
            self.operations.reset(repo, destination[0], mode)
        if undo:
            _return_to_checkout(repo, origin)


def _abort(repo, ops, operation: str, identity: tuple, origin: HistoryOrigin) -> None:
    abort = {
        "merge": ops.abort_merge, "rebase": ops.abort_rebase,
        "cherry-pick": ops.abort_cherry_pick, "revert": ops.abort_revert,
    }.get(operation)
    if not abort:
        raise GitError("Unsupported Git operation.")
    if origin.checkout != origin.target:
        check_history(repo, origin.target, origin.target[0], other=origin.checkout, abort=True)
    abort(repo, expected_identity=identity)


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
        repo.history_result = None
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
            _abort(repo, ops, op, self._expected, origin)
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
        if op == "stash":
            # The stash stays available. There is no final commit or Undo entry.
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
        if origin.auto_commit or not repo.defer_refresh:
            self.capture_remote_result()

    def undo(self) -> None:
        self._undo_remote()
