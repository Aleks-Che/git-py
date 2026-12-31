"""One SSH session. Only worker-owned transports may start a Git process."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal

from src.core.conflict_resolution import ConflictSnapshot
from src.core.discard import DiscardScope
from src.core.exceptions import (
    GitError,
    MergeConflictError,
    RebaseConflictError,
    SshConnectionError,
)
from src.core.file_edit import TextFileSnapshot, decode_text_file
from src.core.models import CommitInfo, FileChange, FileContent, FileStatus, RemoteInfo, StashInfo
from src.core.pull_strategy import PullPreview
from src.core.remote.clone import validate_remote_path
from src.core.remote.conflicts import load_conflict, read_conflict_state, remember_stash_conflict
from src.core.remote.file_operations import (
    FileSnapshot,
    ignore_pattern,
    review_delete,
    review_discard,
)
from src.core.remote.mutation import verify_snapshot
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.stash_files import stash_files
from src.core.remote.transport import SshTransport
from src.core.remote_targets import RemoteTargets, remote_targets
from src.utils.config import (
    REMOTE_SETTINGS_KEYS,
    load_author_signature,
    load_config,
    normalize_config,
)
from src.utils.latest_worker import LatestWorker
from src.viewmodels.branch_panel_viewmodel import BranchPanelViewModel
from src.viewmodels.command_execution import CommandRequest, CommandResult
from src.viewmodels.commands import (
    AddRemoteCommand,
    CheckoutCommand,
    CheckoutCommitCommand,
    CherryPickCommand,
    CommitCommand,
    CreateBranchCommand,
    DeleteBranchCommand,
    DiscardFileCommand,
    DropCommitCommand,
    FetchCommand,
    GitCommand,
    IgnoreCommand,
    MergeCommand,
    NetworkCommand,
    PreparePullCommand,
    PublishBranchCommand,
    PullCommand,
    PushCommand,
    RebaseCommand,
    RemoveRemoteCommand,
    RenameBranchCommand,
    RepairFileStatusCommand,
    RevertCommand,
    RevertCommitCommand,
    SquashCommitsCommand,
    StageDiffLineCommand,
    StopTrackingCommand,
    UnstageDiffLineCommand,
)
from src.viewmodels.commit_panel_viewmodel import CommitPanelViewModel
from src.viewmodels.conflict_editor_viewmodel import (
    ConflictEditorViewModel,
    PreparedConflict,
    prepare_conflict,
)
from src.viewmodels.graph_viewmodel import WIP_SHA, GraphViewModel
from src.viewmodels.remote_file_commands import DeleteFileCommand, RemoteSaveFileCommand
from src.viewmodels.remote_history_commands import (
    HistoryCommand,
    HistoryOrigin,
    RemoteConflictCommand,
)
from src.viewmodels.remote_index_commands import StageFilesCommand
from src.viewmodels.remote_reset_command import ResetCommand
from src.viewmodels.remote_stash_commands import RemoteStashCommand, StashCommand
from src.viewmodels.repo_tabs_viewmodel import RepoTab


@dataclass(frozen=True)
class RemoteSnapshot:
    manager: RemoteRepositoryManager
    rows: list[dict]
    references: dict
    groups: dict[str, list[FileChange]]
    head: tuple[str | None, str | None]
    operation: str
    total: int
    limit: int
    conflict: dict | None = None

    @property
    def is_bare(self) -> bool:
        return self.manager.is_bare

    @property
    def stashes(self) -> list[StashInfo]:
        return list(self.references["stash_list"])

    def cached_commit(self, sha: str) -> CommitInfo | None:
        """Only graph records from the loaded snapshot are available to menus."""
        return self.manager.cached_commit(sha)


@dataclass(frozen=True)
class RemotePreview:
    path: str
    staged: bool
    content: FileContent | None = None
    patch: str = ""


@dataclass(frozen=True)
class _PausedConflict:
    """Keep the confirmed operation until its first successful post-write read."""

    operation: str
    source_oid: str | None
    origin: HistoryOrigin | None = None
    stash: tuple[str, tuple[str, str], frozenset[bytes]] | None = None

    @classmethod
    def history(
        cls, command: HistoryCommand, error: MergeConflictError | RebaseConflictError,
    ) -> _PausedConflict:
        if isinstance(error, RebaseConflictError):
            operation = "rebase"
        elif isinstance(command, CherryPickCommand):
            operation = "cherry-pick"
        elif isinstance(command, RevertCommand | RevertCommitCommand):
            operation = "revert"
        else:
            operation = "merge"
        return cls(operation, error.source_oid, command.remote_origin)

    def matching_origin(self, state: dict | None) -> HistoryOrigin | None:
        # Another client may abort and replace the operation while SSH is down.
        if (state and self.origin and self.operation == state["operation"]
                and self.source_oid == state["source_oid"]
                and self.origin.target == (state["target_oid"], state["target_branch"])):
            return self.origin
        return None


@dataclass(frozen=True)
class WriteResult:
    outcome: CommandResult
    binding: RemoteRepositoryManager
    snapshot: RemoteSnapshot | None
    warning: str = ""
    disconnected: bool = False
    paused: _PausedConflict | None = None


@dataclass(frozen=True)
class FileReview:
    snapshot: RemoteSnapshot
    action: str
    data: FileSnapshot | TextFileSnapshot


class _RemoteGraphViewModel(GraphViewModel):
    """Reuse graph rendering and pagination without binding a local checkout."""

    more_requested = Signal()
    reveal_requested = Signal(str)

    def reveal_commit(
        self, sha: str, *, from_search: bool = False, include_head: bool = False,
    ) -> None:
        """A missing graph parent belongs to the SSH snapshot, never a local checkout."""
        self.reveal_requested.emit(sha)

    def load_more_commits(self) -> None:
        if self.truncated_count:
            self.more_requested.emit()

    def apply(self, snapshot: RemoteSnapshot | None) -> None:
        self._history_limit = snapshot.limit if snapshot else self._page_size
        self._truncated_count = max(0, snapshot.total - snapshot.limit) if snapshot else 0
        self._branch_priority_cache = {}
        if snapshot:
            for branch in snapshot.references["local_branches"]:
                if branch.is_head:
                    self._branch_priority_cache[branch.name] = (0, branch.name)
        rows = snapshot.rows if snapshot else []
        self._visible_shas = {row["sha"] for row in rows}
        self.graph_updated.emit(rows)


def _lost_connection(error: Exception) -> bool:
    # A partial result (e.g. creating a stash) can wrap the transport error.
    return isinstance(error, SshConnectionError) or isinstance(error.__cause__, SshConnectionError)


def _workdir_groups(raw: dict[str, int]) -> dict[str, list[FileChange]]:
    groups = {"Conflicts": [], "Unstaged": [], "Staged": []}
    for path, flags in raw.items():
        worktree = CommitPanelViewModel._worktree_status(flags)
        if worktree == FileStatus.CONFLICTED:
            groups["Conflicts"].append(FileChange(path, worktree))
            continue
        if worktree:
            groups["Unstaged"].append(FileChange(path, worktree))
        index = CommitPanelViewModel._index_status(flags)
        if index:
            groups["Staged"].append(FileChange(path, index))
    return {name: changes for name, changes in groups.items() if changes}


def _tip(repo: RemoteRepositoryManager, name: str) -> str | None:
    return next((b.target_sha for b in repo.branches if b.name == name and not b.is_remote),
                next((b.target_sha for b in repo.branches if b.name == name), None))


def _snapshot(repo: RemoteRepositoryManager, limit: int) -> RemoteSnapshot:
    raw = repo.get_raw_status()
    rows, error = GraphViewModel._compute_graph(repo, history_limit=limit, raw_status=raw)
    if error:
        raise GitError(error)
    operation = repo.write_blocker if not repo.is_bare else ""
    conflict = read_conflict_state(repo) if operation else None
    if repo.is_rebase_in_progress():
        operation = "Rebase in progress"
    elif repo.is_merge_in_progress():
        operation = "Merge in progress"
    elif conflict:
        operation = f"{conflict['operation'].capitalize()} in progress"
    if conflict and conflict.get("unsupported"):
        operation = conflict["unsupported"]
    return RemoteSnapshot(
        repo, rows, BranchPanelViewModel._compute_branch_data(repo), _workdir_groups(raw),
        repo.head_info(), operation, repo.count_all_history(), limit, conflict,
    )


class RemoteRepositoryViewModel(QObject):
    """Keep the displayed snapshot separate from the manager used by a writer."""

    _FIRST_RETRY_MS = 5_000
    _MAX_RETRY_MS = 60_000

    connection_changed = Signal()
    recovery_notice = Signal(str)
    snapshot_changed = Signal()
    selection_changed = Signal()
    preview_changed = Signal()
    busy_changed = Signal(bool)
    error_occurred = Signal(str)
    command_requested = Signal(object)
    network_progress = Signal(int)
    review_ready = Signal(object)
    conflict_state_changed = Signal(object)
    conflict_editor_changed = Signal(object)
    commit_created = Signal()
    file_saved = Signal()

    def __init__(
        self, config: dict, parent: QObject | None = None, *, config_path: Path | None = None,
    ) -> None:
        super().__init__(parent)
        self._page = config["graph_history_limit"]
        self._config = normalize_config(config)
        self.connection_error = ""
        self._after_reconnect = ""
        self._retry_ms = self._FIRST_RETRY_MS
        self._reconnect_timer = QTimer(self)
        self._reconnect_timer.setSingleShot(True)
        self._reconnect_timer.timeout.connect(self._auto_refresh)
        self._config_path = config_path
        self._backup_limit = self._config["discard_file_max_backup_bytes"]
        self._editor_limit = self._config["file_editor_max_bytes"]
        self.writing = False
        self._stale = False
        self._origin: HistoryOrigin | None = None
        self._paused: _PausedConflict | None = None
        self._editors: dict[str, ConflictEditorViewModel] = {}
        self._active_editor: ConflictEditorViewModel | None = None
        self.graph = _RemoteGraphViewModel(parent=self, history_limit=self._page)
        self.graph.more_requested.connect(self._more)
        self.graph.reveal_requested.connect(self._more)
        self.graph.commit_selected.connect(self.select_commit)
        self.branches = BranchPanelViewModel(self)
        self.tab: RepoTab | None = None
        self.snapshot: RemoteSnapshot | None = None
        self.commit: CommitInfo | None = None
        self._stash_revisions: dict[str, str] = {}
        self.pending_sha: str | None = None
        self.groups: dict[str, list[FileChange]] = {}
        self.preview: RemotePreview | None = None
        self.pending_review: FileReview | None = None
        self.busy = False
        self._history = LatestWorker(self)
        self._detail = LatestWorker(self)
        self._review = LatestWorker(self)
        self._conflict_read = LatestWorker(self)
        self._conflict_read.finished.connect(self._conflict_loaded)
        self._review.finished.connect(self._reviewed)
        self._history.finished.connect(self._apply)
        self._detail.finished.connect(self._show_detail)
        for worker in (self._history, self._detail, self._review, self._conflict_read):
            worker.failed.connect(self._failed)
            worker.busy_changed.connect(self._activity)

    @property
    def remote_settings(self) -> dict:
        return {key: self._config[key] for key in REMOTE_SETTINGS_KEYS}

    @property
    def auto_reconnect(self) -> bool:
        return self._config["remote_auto_reconnect"]

    @property
    def offline(self) -> bool:
        return bool(self.connection_error)

    def apply_remote_settings(self, settings: dict) -> None:
        """Only newly submitted jobs see the new timeouts and SSH options."""
        previous = self.auto_reconnect
        options = {key: settings[key] for key in REMOTE_SETTINGS_KEYS if key in settings}
        normalized = normalize_config({**self.remote_settings, **options})
        self._config.update({key: normalized[key] for key in REMOTE_SETTINGS_KEYS})
        if self.offline and previous != self.auto_reconnect:
            self._reset_retry()
            self._schedule_retry()
            self.connection_changed.emit()

    def _reset_retry(self) -> None:
        self._reconnect_timer.stop()
        self._retry_ms = self._FIRST_RETRY_MS

    def _connection(self) -> tuple[RepoTab, int, bool]:
        return (
            self.tab, self._config["remote_call_timeout_s"], self._config["remote_control_master"],
        )

    def _schedule_retry(self) -> None:
        if self.tab and self.offline and self.auto_reconnect:
            self._reconnect_timer.start(self._retry_ms)

    def _set_connection_error(self, message: str) -> None:
        changed = self.connection_error != message
        self.connection_error = message
        if self.offline:
            self._stale = True
            self._schedule_retry()
            # Retire reads from before the disconnect. A direct connection
            # listener may immediately retry or activate a different tab.
            self._invalidate_reads()
        else:
            self._reset_retry()
        if changed and self.connection_error == message:
            self.connection_changed.emit()

    def _auto_refresh(self) -> None:
        # A lost response can mean a successful mutation. Never replay the command.
        if not (self.tab and self.offline and self.auto_reconnect):
            return
        if self.busy:
            self._schedule_retry()
            return
        self._retry_ms = min(self._MAX_RETRY_MS, 2 * self._retry_ms)
        self._read_history(self.snapshot.limit if self.snapshot else self._page)

    def _activity(self) -> None:
        busy = (self.writing or self._history.busy or self._detail.busy
                or self._review.busy or self._conflict_read.busy)
        if self.busy != busy:
            self.busy = busy
            self.busy_changed.emit(self.busy)

    def _failed(self, _key, error: Exception) -> None:
        tab = self.tab
        history = self.sender() is self._history
        if history:
            self._stale = True
        # Never surface raw process arguments or a traceback in the window.
        message = str(error) if isinstance(error, GitError) else ""
        message = message or "Cannot read SSH repository."
        if _lost_connection(error):
            self._set_connection_error(message)
        elif history:
            self._set_connection_error("")
        if self.tab is not tab or (self.offline and self._history.busy):
            return
        if self.pending_sha and not self._detail.busy:
            self.show_workdir()
        self.error_occurred.emit(message)

    def _invalidate_reads(self) -> None:
        self._history.invalidate()
        self._detail.invalidate()
        self._review.invalidate()
        self._conflict_read.invalidate()

    def activate(self, tab: RepoTab) -> None:
        if self.writing:
            return
        self.deactivate()
        if tab.target is None:
            return
        self.tab = tab
        self.refresh()

    def deactivate(self) -> None:
        if self.tab is None or self.writing:
            return
        self._set_connection_error("")
        self._after_reconnect = ""
        self._paused = None
        self._invalidate_reads()
        self.tab = None
        self.snapshot = None
        self._update_conflicts(None)
        self.pending_review = None
        self.branches.set_repository(None)
        self.graph.apply(None)
        self.show_workdir()
        self.snapshot_changed.emit()

    def refresh(self) -> None:
        if self.tab and not self.writing and not self._history.busy:
            self._reset_retry()
            if self.pending_sha:
                self.show_workdir()
            else:
                self._detail.invalidate()
            self._review.invalidate()
            self._conflict_read.invalidate()
            self._read_history(self.snapshot.limit if self.snapshot else self._page)

    def _more(self, target: str = "") -> None:
        if (self.snapshot and not self.writing and not self._history.busy and not self._stale
                and not self.snapshot.conflict):
            self._read_history(self.snapshot.limit + self._page, self.snapshot.manager, target)

    def _read_history(
        self, limit: int, previous: RemoteRepositoryManager | None = None, target: str = "",
    ) -> None:
        tab, timeout, multiplex = self._connection()
        stash_conflict = self.snapshot.manager.stash_conflict if self.snapshot else None
        if self._paused and self._paused.stash:
            # The core checks HEAD and each remaining index stage before enabling resolution.
            stash_conflict = self._paused.stash

        def read() -> RemoteSnapshot:
            validate_remote_path(tab.path)
            with SshTransport(tab.target, tab.path, control_master=multiplex) as transport:
                if previous:
                    repo = previous.reader(transport, timeout=timeout)
                else:
                    repo = RemoteRepositoryManager(transport, timeout=timeout)
                    repo.stash_conflict = stash_conflict
                    repo.open()
                snapshot = _snapshot(repo, limit)
                # Only an explicit navigation action can expand beyond one page. Stop
                # at the remote count even if a shallow parent cannot be displayed.
                while (target and snapshot.limit < snapshot.total
                       and not any(row["sha"] == target for row in snapshot.rows)):
                    snapshot = _snapshot(repo, min(snapshot.total, snapshot.limit * 2))
                return snapshot

        self._history.submit((tab.key, limit, previous is not None, target), read)

    def _apply(self, key, snapshot: RemoteSnapshot, origin: HistoryOrigin | None = None) -> None:
        _, _, more, *navigation = key
        previous = self.conflict_state()
        if self._paused:
            origin = self._paused.matching_origin(snapshot.conflict)
            self._paused = None
        self._stale = False
        self.snapshot = snapshot
        self._set_connection_error("")
        if self.snapshot is not snapshot:
            return  # The connection listener retired the tab during delivery.
        self._update_conflicts(previous, origin)
        self.pending_review = None
        self.branches.set_repository(snapshot.manager, refresh=False)
        self.branches._apply_branch_data(snapshot.references)
        self.graph.apply(snapshot)
        self.snapshot_changed.emit()
        if navigation and navigation[0] and self.snapshot is snapshot:
            target = navigation[0]
            if any(row["sha"] == target for row in snapshot.rows):
                self.graph.select_commit(target)
                self.graph.scroll_to_commit_requested.emit(target)
            else:
                self.error_occurred.emit("Commit is unavailable in this repository's graph.")
        if not more:
            self.show_workdir()
            if self._after_reconnect:
                message, self._after_reconnect = self._after_reconnect, ""
                self.recovery_notice.emit(message)

    def show_workdir(self) -> None:
        self.pending_sha = None
        self._stash_revisions.clear()
        self.close_preview()
        self.commit = None
        self.groups = self.snapshot.groups if self.snapshot else {}
        self.selection_changed.emit()

    def select_commit(self, sha: str) -> None:
        if not self.snapshot or self.writing or self.offline:
            return
        if self.can_resolve:
            return
        if sha == WIP_SHA:
            self.show_workdir()
            return
        if sha == self.pending_sha:
            return
        # Selection changes immediately on the graph. Retire the last file
        # list now so a click cannot replace this read with a preview of it.
        self.pending_sha = sha
        self.commit = None
        self._stash_revisions.clear()
        self.groups = {}
        self._clear_preview()
        self.selection_changed.emit()
        tab, timeout, multiplex = self._connection()
        repo = self.snapshot.manager

        def read() -> tuple[CommitInfo, list[FileChange], dict[str, str]]:
            with SshTransport(tab.target, tab.path, control_master=multiplex) as transport:
                reader = repo.reader(transport, timeout=timeout)
                commit = reader.get_commit(sha)
                if any(s.sha == commit.sha for s in reader.stash_list):
                    saved = stash_files(reader, commit.sha)
                    return (commit, [f.change for f in saved],
                            {f.change.path: f.revision for f in saved})
                return commit, reader.get_commit_changes(commit.sha), {}

        self._detail.submit(sha, read)

    def open_file(self, path: str, staged: bool = False, *, content: bool = False) -> None:
        if not self.snapshot or self.pending_sha or self.writing or self.offline:
            return
        if self.preview and (self.preview.path, self.preview.staged) != (path, staged):
            self._clear_preview()
        tab, timeout, multiplex = self._connection()
        repo = self.snapshot.manager
        sha = self._stash_revisions.get(path, self.commit.sha) if self.commit else None

        def read() -> RemotePreview:
            with SshTransport(tab.target, tab.path, control_master=multiplex) as transport:
                reader = repo.reader(transport, timeout=timeout)
                if content:
                    data = reader.read_file_content(path, staged=staged, sha=sha)
                    return RemotePreview(path, staged, content=data)
                if sha:
                    patch = reader.get_commit_file_diff_text(sha, path)
                else:
                    patch = reader.get_workdir_file_diff_text(path, staged=staged)
                return RemotePreview(path, staged, patch=patch)

        self._detail.submit((sha, path, staged, content), read)

    def _show_detail(self, _key, result) -> None:
        if isinstance(result, RemotePreview):
            self.preview = result
            self.preview_changed.emit()
            return
        self.pending_sha = None
        self.commit, changes, self._stash_revisions = result
        self.groups = {"Changed files": changes}
        self.selection_changed.emit()

    def close_preview(self) -> None:
        if not self.pending_sha:
            self._detail.invalidate()
        self._clear_preview()

    def _clear_preview(self) -> None:
        self.preview = None
        self.preview_changed.emit()

    @property
    def can_write(self) -> bool:
        return bool(
            self.tab and self.snapshot and not self.busy and not self._stale
            and not self.snapshot.operation and not self.snapshot.manager.is_bare
        )

    def set_writing(self, writing: bool) -> None:
        self.writing = writing
        self._activity()

    @property
    def tracked_paths(self) -> list[str]:
        """A staged deletion can have an untracked replacement at the same path."""
        untracked = {c.path for c in self.groups.get("Unstaged", ())
                     if c.status == FileStatus.UNTRACKED}
        return list(dict.fromkeys(
            c.path for changes in self.groups.values() for c in changes if c.path not in untracked
        ))

    def can_edit(self, path: str) -> bool:
        for side in ("Unstaged", "Staged"):
            for change in self.groups.get(side, ()):
                if change.path == path:
                    return change.status not in (FileStatus.DELETED, FileStatus.TYPE_CHANGED)
        return False

    def write_task(self, request: CommandRequest):
        """Freeze the UI's exact checkout. History never reuses a closed connection."""
        command, action = request.command, request.action
        tab, timeout, multiplex = self._connection()
        snap = self.snapshot
        if not (tab and snap and command.is_remote and command._repo.path == snap.manager.path
                and getattr(command._repo.transport, "target", None)
                == getattr(snap.manager.transport, "target", None)):
            raise GitError("This command belongs to another repository.")
        progress = self.network_progress.emit
        operation_timeout = self._config["remote_op_timeout_s"]

        def write() -> WriteResult:
            with SshTransport(tab.target, tab.path, control_master=multiplex) as transport:
                repo = snap.manager.reader(transport, timeout=timeout)
                resuming = isinstance(command, RemoteConflictCommand) and action == "execute"
                if not resuming:
                    verify_snapshot(repo)
                    if isinstance(command, MergeCommand | RebaseCommand) and action == "execute":
                        for name in command.reviewed_refs:
                            if _tip(repo, name) != _tip(snap.manager, name):
                                raise GitError("A selected branch changed. Review its new tip.")
                repo.defer_refresh = True
                with command.using_repository(repo):
                    if isinstance(command, NetworkCommand):
                        command.network_progress = progress
                        command.network_timeout = operation_timeout
                    paused = None
                    try:
                        request.invoke()
                    except (MergeConflictError, RebaseConflictError) as error:
                        if action != "execute":
                            raise
                        if (isinstance(command, StashCommand)
                                and isinstance(error, MergeConflictError)):
                            remember_stash_conflict(repo, error)
                            paused = _PausedConflict(
                                "stash", error.source_oid, stash=repo.stash_conflict,
                            )
                        elif isinstance(command, HistoryCommand):
                            paused = _PausedConflict.history(command, error)
                        else:
                            raise
                    finally:
                        if isinstance(command, NetworkCommand):
                            command.network_progress = None
                repo.defer_refresh = False
                warning = getattr(command, "warning", "") or ""
                updated = None
                disconnected = False
                try:
                    repo.refresh()
                    if (isinstance(command, HistoryCommand) and action == "execute"
                            and not paused and (not resuming or command.finished)):
                        with command.using_repository(repo):
                            command.capture_remote_result()
                    updated = _snapshot(repo, snap.limit)
                except Exception as exc:
                    disconnected = _lost_connection(exc)
                    warning = (
                        "Conflict on the server. Refresh to load the operation."
                        if paused else
                        "Saved on the server, but refresh failed. Refresh before continuing."
                    )
                record = not paused and (
                    not isinstance(command, HistoryCommand) or action != "execute"
                    or bool(command.remote_result)
                )
                return WriteResult(
                    CommandResult(request, record=record), RemoteRepositoryManager(transport),
                    updated, warning, disconnected, paused,
                )

        return write

    def write_succeeded(self, command: GitCommand, action: str, result: WriteResult) -> None:
        self._paused = result.paused
        if result.snapshot:
            origin = (command.remote_origin if isinstance(command, HistoryCommand)
                      and not result.warning else None)
            self._apply((self.tab.key, result.snapshot.limit, False), result.snapshot, origin)
        else:
            self._stale = True
            if result.disconnected:
                self._after_reconnect = (
                    "The server processed the previous command. Review the refreshed working copy."
                )
            self._set_connection_error(result.warning if result.disconnected else "")
            self.show_workdir()
        if result.warning:
            self.error_occurred.emit(result.warning)
        if action == "execute":
            if isinstance(command, CommitCommand):
                self.commit_created.emit()
            elif isinstance(command, RemoteSaveFileCommand):
                self.file_saved.emit()

    def write_failed(self, error: Exception) -> None:
        # A timed-out SSH request may already have modified Git on the server.
        self._stale = True
        message = str(error) if isinstance(error, GitError) else "Cannot update SSH repository."
        if _lost_connection(error):
            self._after_reconnect = (
                "The operation may have completed. Check the result before retrying."
            )
            message += f" {self._after_reconnect}"
            self._set_connection_error(message)
        else:
            message += " Refresh before retrying."
        self.error_occurred.emit(message)

    def _request(self, command_type, *args, **kwargs) -> bool:
        if not self.can_write:
            self.error_occurred.emit("Wait for the current operation or refresh first.")
            return False
        try:
            self.command_requested.emit(command_type(self.snapshot.manager, *args, **kwargs))
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            return False
        return self.writing

    def stash_for_sha(self, sha: str) -> StashInfo | None:
        if not self.snapshot:
            return None
        return next((s for s in self.snapshot.manager.stash_list if s.sha == sha), None)

    @property
    def selected_stash(self) -> StashInfo | None:
        return self.stash_for_sha(self.commit.sha) if self.commit else None

    @property
    def can_stash(self) -> bool:
        return bool(self.can_write and self.snapshot.head[0] and self.snapshot.groups)

    def remote_targets(self) -> RemoteTargets:
        return remote_targets(self.snapshot.manager) if self.snapshot else RemoteTargets()

    def list_remotes(self) -> list[RemoteInfo]:
        return self.snapshot.manager.list_remotes() if self.snapshot else []

    def available_remotes(self) -> list[str]:
        return [
            item.name for item in self.list_remotes()
            if not self.snapshot.manager.remote_has_credentials(item.name)
        ]

    def add_remote(self, name: str, url: str) -> bool:
        return self._request(AddRemoteCommand, name, url)

    def remove_remote(self, name: str) -> bool:
        return self._request(RemoveRemoteCommand, name)

    def fetch_changes(self, remote_name: str | None = None, refspec: str | None = None) -> bool:
        name = remote_name or self.remote_targets().fetch
        if not name:
            self.error_occurred.emit("Choose a remote to fetch.")
            return False
        return self._request(FetchCommand, name, refspec)

    def push_changes(self, remote_name: str | None = None, refspec: str | None = None) -> bool:
        shown = self.remote_targets()
        name = remote_name or shown.push_remote
        if not name:
            self.error_occurred.emit(shown.push_error or "Check out a branch before pushing.")
            return False
        return self._request(PushCommand, name, refspec or shown.push_refspec)

    def publish_branch(self, source, remote: str, branch: str, *, set_upstream: bool) -> bool:
        return self._request(
            PublishBranchCommand, source, remote, branch, set_upstream=set_upstream,
            ssh_key_path=None, timeout=self._config["remote_op_timeout_s"],
        )

    def request_pull(self, shown: RemoteTargets) -> bool:
        if not shown.upstream or shown != self.remote_targets():
            self.error_occurred.emit("Review the current branch and upstream before pulling.")
            return False
        return self._request(PreparePullCommand, shown)

    def apply_pull(self, preview: PullPreview, strategy: str) -> bool:
        return self._request(PullCommand, preview.remote, strategy=strategy, preview=preview)

    def pull_changes(
        self, remote_name: str | None = None, refspec: str | None = None,
        *, strategy: str = "merge",
    ) -> bool:
        if strategy not in ("ff-only", "merge", "rebase"):
            self.error_occurred.emit("Choose a Pull strategy before transferring commits.")
            return False
        name = remote_name or self.remote_targets().fetch
        if not name:
            self.error_occurred.emit("Check out a branch with an upstream before pulling.")
            return False
        return self._request(PullCommand, name, refspec, strategy=strategy)

    def _stash(self, action: str, **kwargs) -> bool:
        return self._request(
            RemoteStashCommand, action, max_backup_bytes=self._backup_limit, **kwargs,
        )

    def stash_push(self, message: str = "WIP", *, include_untracked: bool = True) -> bool:
        return self._stash("push", message=message, include_untracked=include_untracked)

    def stash_push_staged(self, message: str = "WIP staged") -> bool:
        return self._stash("staged", message=message)

    def stash_single_file(self, path: str) -> bool:
        return self._stash("single", paths=(path,))

    def stash_apply(self, index: int = 0) -> bool:
        return self._stash("apply", index=index)

    def stash_pop(self, index: int = 0) -> bool:
        return self._stash("pop", index=index)

    def stash_drop(self, index: int = 0) -> bool:
        return self._stash("drop", index=index)

    def apply_stash_files(self, stash_sha: str, paths: list[str]) -> bool:
        if not paths or not self.stash_for_sha(stash_sha):
            self.error_occurred.emit("Select files in an existing stash.")
            return False
        return self._stash("files", expected_oid=stash_sha, paths=paths)

    def apply_stash_file(self, stash_sha: str, path: str) -> bool:
        return self.apply_stash_files(stash_sha, [path])

    def commit_changes(self, message: str) -> None:
        config = load_config(self._config_path) if self._config_path else self._config
        if not self.snapshot or not self.snapshot.groups.get("Staged"):
            self.error_occurred.emit("Stage changes before committing.")
            return
        if not message.strip() or "\0" in message:
            self.error_occurred.emit("Enter a commit message.")
            return
        try:
            author = (None if config["use_default_git_credentials"]
                      else load_author_signature(config))
        except (ValueError, TypeError):
            self.error_occurred.emit("Check the configured Git author.")
            return
        self._request(CommitCommand, message, author=author, committer=author)

    def checkout_branch(self, name: str) -> None:
        self._request(CheckoutCommand, name)

    def checkout_commit(self, sha: str) -> None:
        self._request(CheckoutCommitCommand, sha)

    def create_branch(self, name: str, target_sha: str | None = None) -> None:
        self._request(CreateBranchCommand, name, target_sha)

    def rename_branch(self, old_name: str, new_name: str, *, force: bool = False) -> None:
        self._request(RenameBranchCommand, old_name, new_name, force=force)

    def delete_branch(
        self, name: str, *, force: bool = False, expected_sha: str | None = None,
    ) -> None:
        match = next((b for b in self.branches.local_branches() if b.name == name), None)
        if not match or (expected_sha and match.target_sha != expected_sha):
            self.error_occurred.emit("Branch changed or missing. Refresh and retry.")
            return
        self._request(DeleteBranchCommand, name, force, expected_sha=match.target_sha)

    def reset(self, sha: str, mode: str = "mixed") -> None:
        self._request(ResetCommand, sha, mode)

    def stage_files(self, paths: list[str], *, staged: bool) -> None:
        self._request(StageFilesCommand, paths, staged=staged)

    def stage_file(self, path: str) -> None:
        self.stage_files([path], staged=True)

    def unstage_file(self, path: str) -> None:
        self.stage_files([path], staged=False)

    def stage_all_unstaged(self) -> None:
        self.stage_files([c.path for c in self.groups.get("Unstaged", ())], staged=True)

    def unstage_all_staged(self) -> None:
        self.stage_files([c.path for c in self.groups.get("Staged", ())], staged=False)

    def apply_diff_line(self, line, *, path: str | None = None, staged: bool | None = None) -> None:
        preview = self.preview
        if not preview or not preview.patch or self.commit or self.pending_sha:
            return
        if path is not None and (preview.path, preview.staged) != (path, staged):
            self.error_occurred.emit("Open the corresponding file diff first.")
            return
        command = UnstageDiffLineCommand if preview.staged else StageDiffLineCommand
        self._request(command, preview.path, line, expected_patch=preview.patch)

    def repair_file_status(self, paths: list[str]) -> None:
        self._request(RepairFileStatusCommand, paths)

    def stop_tracking_files(self, paths: list[str]) -> None:
        self._request(StopTrackingCommand, paths)

    def ignore_pattern(self, pattern: str) -> None:
        self._request(IgnoreCommand, pattern)

    def ignore_file(self, path: str) -> None:
        try:
            self._request(IgnoreCommand, ignore_pattern(path))
        except GitError as exc:
            self.error_occurred.emit(str(exc))

    def review_files(self, action: str, paths: list[str]) -> None:
        """Read the exact bytes before presenting an editor or destructive confirmation."""
        if not self.can_write or not paths:
            return
        tab, timeout, multiplex = self._connection()
        snap = self.snapshot
        backup, limit, selected = self._backup_limit, self._editor_limit, tuple(paths)

        def read() -> FileReview:
            with SshTransport(tab.target, tab.path, control_master=multiplex) as transport:
                repo = snap.manager.reader(transport, timeout=timeout)
                if action == "discard":
                    status = repo.get_raw_status()
                    scope = DiscardScope(
                        snap.head[1], tuple((p, status.get(p, 0)) for p in selected),
                    )
                    data = review_discard(
                        repo, selected, max_backup_bytes=backup, expected_head=snap.head[0],
                        scope=scope,
                    )
                elif action == "delete" and len(selected) == 1:
                    verify_snapshot(repo)
                    data = review_delete(repo, selected[0])
                    if data.backup_bytes > backup:
                        raise GitError("This file exceeds the configured backup limit.")
                elif action == "edit" and len(selected) == 1:
                    content = transport.read_worktree_file(selected[0], timeout=repo.timeout)
                    if content is None:
                        raise GitError("The working copy of the file is missing.")
                    data = decode_text_file(repo.path, selected[0], content, limit)
                else:
                    raise GitError("Select one working tree file.")
                if data is None:
                    raise GitError("There are no changes to discard.")
                return FileReview(snap, action, data)

        if action == "discard" and not set(selected).issubset(self.tracked_paths):
            self.error_occurred.emit("Only tracked files can be discarded.")
            return
        if action == "delete" and not set(selected).issubset(
            c.path for c in self.groups.get("Unstaged", ()) if c.status == FileStatus.UNTRACKED
        ):
            self.error_occurred.emit("Only untracked files can be deleted here.")
            return
        self._review.submit((action, selected), read)

    def _reviewed(self, _key, review: FileReview) -> None:
        if self.snapshot is review.snapshot and self.can_write:
            self.pending_review = review
            self.review_ready.emit(review)

    def apply_review(self, review: FileReview, *, text: str | None = None) -> None:
        if review.snapshot is not self.snapshot or not self.can_write:
            self.error_occurred.emit("The repository changed. Open the file again.")
            return
        data = review.data
        if review.action == "discard":
            self._request(
                DiscardFileCommand, data.paths, expected_head=review.snapshot.head[0],
                max_backup_bytes=self._backup_limit, reviewed=data,
            )
        elif review.action == "delete":
            self._request(DeleteFileCommand, data.paths[0], reviewed=data)
        elif review.action == "edit" and isinstance(data, TextFileSnapshot) and text is not None:
            self._request(
                RemoteSaveFileCommand, data.path, data.data, text,
                original=data, limit=self._editor_limit,
            )

    def merge_branch(self, source: str, target: str | None = None, *, no_ff: bool = False) -> None:
        self._request(MergeCommand, source, target=target, no_ff=no_ff)

    def rebase_branch(self, upstream: str) -> None:
        self._request(RebaseCommand, upstream)

    def cherry_pick(self, sha: str, *, auto_commit: bool = False) -> None:
        self._request(CherryPickCommand, sha, auto_commit=auto_commit)

    def revert(self, sha: str) -> None:
        self._request(RevertCommand, sha)

    def revert_commit(self, sha: str, mainline: int = 0) -> None:
        config = load_config(self._config_path) if self._config_path else self._config
        try:
            author = (None if config["use_default_git_credentials"]
                      else load_author_signature(config))
        except (TypeError, ValueError):
            self.error_occurred.emit("Check the configured Git author.")
            return
        self._request(RevertCommitCommand, sha, author=author, mainline=mainline)

    def drop_commit(self, sha: str) -> None:
        self._request(DropCommitCommand, sha)

    def squash_commits(self, shas: list[str], message: str) -> None:
        self._request(SquashCommitsCommand, shas, message)

    @property
    def can_resolve(self) -> bool:
        state = self.snapshot.conflict if self.snapshot else None
        return bool(state and not state.get("unsupported"))

    @property
    def can_resume(self) -> bool:
        return self.can_resolve and not self.busy and not self._stale

    def allows(self, command: GitCommand, action: str) -> bool:
        if action == "execute" and isinstance(command, RemoteConflictCommand):
            return self.can_resume
        return self.can_write

    def conflict_state(self) -> dict | None:
        state = self.snapshot.conflict if self.snapshot else None
        if not state:
            return None
        result = dict(state, conflicting_paths=list(state["conflicting_paths"]))
        result["can_continue"] = self.can_resolve
        result["auto_commit"] = self._origin.auto_commit if self._origin else True
        label = self._origin.source if self._origin else ""
        if state["operation"] == "merge":
            result.update(source=label or state["source_oid"][:12], target=state["target_branch"])
        elif state["operation"] == "rebase":
            result["upstream"] = label or state["onto_oid"][:12]
        return result

    def _update_conflicts(
        self, previous: dict | None, origin: HistoryOrigin | None = None,
    ) -> None:
        state = self.snapshot.conflict if self.snapshot else None
        same = bool(previous and state and previous["identity"] == state["identity"])
        if not same:
            self._origin = origin if state else None
        paths = state["conflicting_paths"] if same else ()
        for path in list(self._editors):
            if path not in paths:
                editor = self._editors.pop(path)
                if self._active_editor is editor:
                    self.close_conflict_editor()
                editor.cancel_ai()
                editor.deleteLater()
        if previous or state:
            self.conflict_state_changed.emit(self.conflict_state() or {
                "in_progress": False, "conflicting_paths": [],
            })

    @property
    def active_editor(self) -> ConflictEditorViewModel | None:
        return self._active_editor

    def has_conflict_editor(self, editor: ConflictEditorViewModel) -> bool:
        return editor in self._editors.values()

    def close_conflict_editor(self) -> None:
        self._conflict_read.invalidate()
        self._active_editor = None
        self.conflict_editor_changed.emit(None)

    def open_conflict(self, path: str, *, reload: bool = False) -> ConflictEditorViewModel | None:
        state = self.conflict_state()
        if not self.can_resume or path not in state["conflicting_paths"]:
            return None
        if not reload and path in self._editors:
            self._conflict_read.invalidate()
            self._active_editor = self._editors[path]
            self.conflict_editor_changed.emit(self._active_editor)
            return self._active_editor
        tab, timeout, multiplex = self._connection()
        snap = self.snapshot

        def read():
            with SshTransport(tab.target, tab.path, control_master=multiplex) as transport:
                repo = snap.manager.reader(transport, timeout=timeout)
                current = read_conflict_state(repo)
                if not current or current["identity"] != state["identity"]:
                    raise GitError("The operation changed. Refresh the checkout.")
                file = load_conflict(repo, path)
            return prepare_conflict(file)

        self._conflict_read.submit((state["identity"], path), read)
        return None

    def _conflict_loaded(self, key, draft: PreparedConflict) -> None:
        file = draft.snapshot
        state = self.conflict_state()
        if not state or key != (state["identity"], file.path):
            return
        editor = ConflictEditorViewModel(self, self._config_path)
        editor.error_occurred.connect(self.error_occurred)
        editor.set_prepared(draft)
        # A failed reload must leave the current draft available for copying.
        previous = self._editors.get(file.path)
        self._editors[file.path] = self._active_editor = editor
        self.conflict_editor_changed.emit(editor)
        if previous:
            previous.cancel_ai()
            previous.deleteLater()

    def _resume(self, action: str, **kwargs) -> bool:
        if not self.can_resume:
            self.error_occurred.emit("Wait for the current operation or refresh first.")
            return False
        command = RemoteConflictCommand(
            self.snapshot.manager, self.conflict_state(), self._origin, action, **kwargs,
        )
        self.command_requested.emit(command)
        return self.writing

    def resolve_conflict_bytes(
        self, path: str, resolution: bytes | None, *, snapshot: ConflictSnapshot | None = None,
        side: str | None = None,
    ) -> bool:
        return self._resume("resolve", path=path, data=resolution, snapshot=snapshot, side=side)

    def continue_operation(self) -> None:
        self._resume("continue")

    def complete_merge_after_conflict(
        self, source: str, parent_oid: str | None, target: str | None,
    ) -> None:
        state = self.conflict_state()
        if (not state or state["operation"] != "merge"
                or parent_oid is not None and parent_oid != state["target_oid"]
                or target is not None and target != state["target_branch"]
                or (source not in (state["source_oid"], state["source_oid"][:12])
                    and _tip(self.snapshot.manager, source) != state["source_oid"])):
            self.error_occurred.emit("The merge changed. Refresh before continuing.")
            return
        self.continue_operation()

    def abort_operation(self, operation: str) -> None:
        state = self.conflict_state()
        if not state or state["operation"] != operation or operation == "stash":
            self.error_occurred.emit("The operation changed. Refresh the checkout.")
            return
        self._resume("abort")
