"""One SSH session. Only worker-owned transports may start a Git process."""
from __future__ import annotations

from copy import copy
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, Signal

from src.core.discard import DiscardScope
from src.core.exceptions import GitError
from src.core.file_edit import TextFileSnapshot, decode_text_file
from src.core.models import CommitInfo, FileChange, FileContent, FileStatus
from src.core.remote.clone import validate_remote_path
from src.core.remote.file_operations import (
    FileSnapshot,
    ignore_pattern,
    review_delete,
    review_discard,
)
from src.core.remote.mutation import verify_snapshot
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.transport import SshTransport
from src.utils.config import load_author_signature, load_config, normalize_config
from src.utils.latest_worker import LatestWorker
from src.viewmodels.branch_panel_viewmodel import BranchPanelViewModel
from src.viewmodels.commands import (
    CheckoutCommand,
    CheckoutCommitCommand,
    CommitCommand,
    CreateBranchCommand,
    DeleteBranchCommand,
    DiscardFileCommand,
    GitCommand,
    IgnoreCommand,
    RenameBranchCommand,
    RepairFileStatusCommand,
    StageDiffLineCommand,
    StopTrackingCommand,
    UnstageDiffLineCommand,
)
from src.viewmodels.commit_panel_viewmodel import CommitPanelViewModel
from src.viewmodels.graph_viewmodel import WIP_SHA, GraphViewModel
from src.viewmodels.remote_file_commands import DeleteFileCommand, RemoteSaveFileCommand
from src.viewmodels.remote_index_commands import StageFilesCommand
from src.viewmodels.remote_reset_command import ResetCommand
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


@dataclass(frozen=True)
class RemotePreview:
    path: str
    staged: bool
    content: FileContent | None = None
    patch: str = ""


@dataclass(frozen=True)
class WriteResult:
    state: dict
    snapshot: RemoteSnapshot | None
    warning: str = ""


@dataclass(frozen=True)
class FileReview:
    snapshot: RemoteSnapshot
    action: str
    data: FileSnapshot | TextFileSnapshot


class _RemoteGraphViewModel(GraphViewModel):
    """Reuse graph rendering and pagination without binding a local checkout."""

    more_requested = Signal()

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


def _snapshot(repo: RemoteRepositoryManager, limit: int) -> RemoteSnapshot:
    raw = repo.get_raw_status()
    rows, error = GraphViewModel._compute_graph(repo, history_limit=limit, raw_status=raw)
    if error:
        raise GitError(error)
    operation = repo.write_blocker if not repo.is_bare else ""
    if repo.is_rebase_in_progress():
        operation = "Rebase in progress"
    elif repo.is_merge_in_progress():
        operation = "Merge in progress"
    return RemoteSnapshot(
        repo, rows, BranchPanelViewModel._compute_branch_data(repo), _workdir_groups(raw),
        repo.head_info(), operation, repo.count_all_history(), limit,
    )


class RemoteRepositoryViewModel(QObject):
    """Keep the displayed snapshot separate from the manager used by a writer."""

    snapshot_changed = Signal()
    selection_changed = Signal()
    preview_changed = Signal()
    busy_changed = Signal(bool)
    error_occurred = Signal(str)
    command_requested = Signal(object)
    review_ready = Signal(object)
    commit_created = Signal()
    file_saved = Signal()

    def __init__(
        self, config: dict, parent: QObject | None = None, *, config_path: Path | None = None,
    ) -> None:
        super().__init__(parent)
        self._timeout = config["remote_call_timeout_s"]
        self._multiplex = config["remote_control_master"]
        self._page = config["graph_history_limit"]
        self._config = normalize_config(config)
        self._config_path = config_path
        self._backup_limit = self._config["discard_file_max_backup_bytes"]
        self._editor_limit = self._config["file_editor_max_bytes"]
        self.writing = False
        self._stale = False
        self.graph = _RemoteGraphViewModel(parent=self, history_limit=self._page)
        self.graph.more_requested.connect(self._more)
        self.graph.commit_selected.connect(self.select_commit)
        self.branches = BranchPanelViewModel(self)
        self.tab: RepoTab | None = None
        self.snapshot: RemoteSnapshot | None = None
        self.commit: CommitInfo | None = None
        self.pending_sha: str | None = None
        self.groups: dict[str, list[FileChange]] = {}
        self.preview: RemotePreview | None = None
        self.pending_review: FileReview | None = None
        self.busy = False
        self._history = LatestWorker(self)
        self._detail = LatestWorker(self)
        self._review = LatestWorker(self)
        self._review.finished.connect(self._reviewed)
        self._history.finished.connect(self._apply)
        self._detail.finished.connect(self._show_detail)
        for worker in (self._history, self._detail, self._review):
            worker.failed.connect(self._failed)
            worker.busy_changed.connect(self._activity)

    def _activity(self) -> None:
        busy = self.writing or self._history.busy or self._detail.busy or self._review.busy
        if self.busy != busy:
            self.busy = busy
            self.busy_changed.emit(self.busy)

    def _failed(self, _key, error: Exception) -> None:
        if self.sender() is self._history:
            self._stale = True
        if self.sender() is self._detail and self.pending_sha:
            self.show_workdir()
        # Never surface raw process arguments or a traceback in the window.
        message = str(error) if isinstance(error, GitError) else "Cannot read SSH repository."
        self.error_occurred.emit(message)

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
        self._history.invalidate()
        self._detail.invalidate()
        self._review.invalidate()
        self.tab = None
        self.snapshot = None
        self.pending_review = None
        self.branches.set_repository(None)
        self.graph.apply(None)
        self.show_workdir()
        self.snapshot_changed.emit()

    def refresh(self) -> None:
        if self.tab and not self.writing and not self._history.busy:
            self._review.invalidate()
            self._read_history(self.snapshot.limit if self.snapshot else self._page)

    def _more(self) -> None:
        if self.snapshot and not self.writing and not self._history.busy and not self._stale:
            self._read_history(self.snapshot.limit + self._page, self.snapshot.manager)

    def _read_history(self, limit: int, previous: RemoteRepositoryManager | None = None) -> None:
        tab, timeout, multiplex = self.tab, self._timeout, self._multiplex

        def read() -> RemoteSnapshot:
            validate_remote_path(tab.path)
            with SshTransport(tab.target, tab.path, control_master=multiplex) as transport:
                if previous:
                    repo = previous.reader(transport)
                else:
                    repo = RemoteRepositoryManager(transport, timeout=timeout)
                    repo.open()
                return _snapshot(repo, limit)

        self._history.submit((tab.key, limit, previous is not None), read)

    def _apply(self, key, snapshot: RemoteSnapshot) -> None:
        _, _, more = key
        self._stale = False
        self.snapshot = snapshot
        self.pending_review = None
        self.branches.set_repository(snapshot.manager, refresh=False)
        self.branches._apply_branch_data(snapshot.references)
        self.graph.apply(snapshot)
        self.snapshot_changed.emit()
        if not more:
            self.show_workdir()

    def show_workdir(self) -> None:
        self.pending_sha = None
        self.close_preview()
        self.commit = None
        self.groups = self.snapshot.groups if self.snapshot else {}
        self.selection_changed.emit()

    def select_commit(self, sha: str) -> None:
        if not self.snapshot or self.writing:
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
        self.groups = {}
        self._clear_preview()
        self.selection_changed.emit()
        tab, repo, multiplex = self.tab, self.snapshot.manager, self._multiplex

        def read() -> tuple[CommitInfo, list[FileChange]]:
            with SshTransport(tab.target, tab.path, control_master=multiplex) as transport:
                reader = repo.reader(transport)
                commit = reader.get_commit(sha)
                return commit, reader.get_commit_changes(commit.sha)

        self._detail.submit(sha, read)

    def open_file(self, path: str, staged: bool = False, *, content: bool = False) -> None:
        if not self.snapshot or self.pending_sha or self.writing:
            return
        if self.preview and (self.preview.path, self.preview.staged) != (path, staged):
            self._clear_preview()
        tab, repo, multiplex = self.tab, self.snapshot.manager, self._multiplex
        sha = self.commit.sha if self.commit else None

        def read() -> RemotePreview:
            with SshTransport(tab.target, tab.path, control_master=multiplex) as transport:
                reader = repo.reader(transport)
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
        self.commit, changes = result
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

    def write_task(self, command: GitCommand, action: str):
        """Freeze the UI's exact checkout. History never reuses a closed connection."""
        tab, snap, multiplex = self.tab, self.snapshot, self._multiplex
        if not (tab and snap and command.is_remote and command._repo.path == snap.manager.path
                and getattr(command._repo.transport, "target", None)
                == getattr(snap.manager.transport, "target", None)):
            raise GitError("This command belongs to another repository.")
        current = copy(command)

        def write() -> WriteResult:
            with SshTransport(tab.target, tab.path, control_master=multiplex) as transport:
                repo = snap.manager.reader(transport)
                verify_snapshot(repo)
                repo.defer_refresh = True
                current._repo = repo
                if action == "undo":
                    current.undo()
                else:
                    current.execute()
                # Do not keep the whole cached graph in every history entry.
                state = dict(vars(current), _repo=RemoteRepositoryManager(transport))
                repo.defer_refresh = False
                try:
                    repo.refresh()
                    return WriteResult(state, _snapshot(repo, snap.limit))
                except Exception:
                    return WriteResult(
                        state, None,
                        "Saved on the server, but refresh failed. Refresh before continuing.",
                    )

        return write

    def write_succeeded(self, command: GitCommand, action: str, result: WriteResult) -> None:
        if result.snapshot:
            self._apply((self.tab.key, result.snapshot.limit, False), result.snapshot)
        else:
            self._stale = True
            self.show_workdir()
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
        self.error_occurred.emit(f"{message} Refresh before retrying.")

    def _request(self, command_type, *args, **kwargs) -> None:
        if not self.can_write:
            self.error_occurred.emit("Wait for the current operation or refresh first.")
            return
        try:
            self.command_requested.emit(command_type(self.snapshot.manager, *args, **kwargs))
        except GitError as exc:
            self.error_occurred.emit(str(exc))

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
        tab, snap, multiplex = self.tab, self.snapshot, self._multiplex
        backup, limit, selected = self._backup_limit, self._editor_limit, tuple(paths)

        def read() -> FileReview:
            with SshTransport(tab.target, tab.path, control_master=multiplex) as transport:
                repo = snap.manager.reader(transport)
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
