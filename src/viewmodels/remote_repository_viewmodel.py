"""Read-only SSH session. Only worker-owned readers may start a Git process."""
from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QObject, Signal

from src.core.exceptions import GitError
from src.core.models import CommitInfo, FileChange, FileContent, FileStatus
from src.core.remote.clone import validate_remote_path
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.transport import SshTransport
from src.utils.latest_worker import LatestWorker
from src.viewmodels.branch_panel_viewmodel import BranchPanelViewModel
from src.viewmodels.commit_panel_viewmodel import CommitPanelViewModel
from src.viewmodels.graph_viewmodel import WIP_SHA, GraphViewModel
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
    operation = ""
    if repo.is_rebase_in_progress():
        operation = "Rebase in progress"
    elif repo.is_merge_in_progress():
        operation = "Merge in progress"
    return RemoteSnapshot(
        repo, rows, BranchPanelViewModel._compute_branch_data(repo), _workdir_groups(raw),
        repo.head_info(), operation, repo.count_all_history(), limit,
    )


class RemoteRepositoryViewModel(QObject):
    """One active SSH tab until R3. Invalidate outstanding reads on every rebind."""

    snapshot_changed = Signal()
    selection_changed = Signal()
    preview_changed = Signal()
    busy_changed = Signal(bool)
    error_occurred = Signal(str)

    def __init__(self, config: dict, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._timeout = config["remote_call_timeout_s"]
        self._multiplex = config["remote_control_master"]
        self._page = config["graph_history_limit"]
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
        self.busy = False
        self._history = LatestWorker(self)
        self._detail = LatestWorker(self)
        self._history.finished.connect(self._apply)
        self._detail.finished.connect(self._show_detail)
        for worker in (self._history, self._detail):
            worker.failed.connect(self._failed)
            worker.busy_changed.connect(self._activity)

    def _activity(self) -> None:
        busy = self._history.busy or self._detail.busy
        if self.busy != busy:
            self.busy = busy
            self.busy_changed.emit(self.busy)

    def _failed(self, _key, error: Exception) -> None:
        if self.sender() is self._detail and self.pending_sha:
            self.show_workdir()
        # Never surface raw process arguments or a traceback in the window.
        message = str(error) if isinstance(error, GitError) else "Cannot read SSH repository."
        self.error_occurred.emit(message)

    def activate(self, tab: RepoTab) -> None:
        self.deactivate()
        if tab.target is None:
            return
        self.tab = tab
        self.refresh()

    def deactivate(self) -> None:
        if self.tab is None:
            return
        self._history.invalidate()
        self._detail.invalidate()
        self.tab = None
        self.snapshot = None
        self.branches.set_repository(None)
        self.graph.apply(None)
        self.show_workdir()
        self.snapshot_changed.emit()

    def refresh(self) -> None:
        if self.tab and not self._history.busy:
            self._read_history(self.snapshot.limit if self.snapshot else self._page)

    def _more(self) -> None:
        if self.snapshot and not self._history.busy:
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
        self.snapshot = snapshot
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
        if not self.snapshot:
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
        if not self.snapshot or self.pending_sha:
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
