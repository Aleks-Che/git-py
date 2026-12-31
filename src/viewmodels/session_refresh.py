"""Read and publish repository snapshots for one session."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from PySide6.QtCore import QThreadPool, QTimer
from shiboken6 import isValid

from src.core.bisect import BisectState, has_bisect, read_bisect_state
from src.core.exceptions import GitError
from src.core.history_count import HistoryCountCache
from src.core.models import FileChange
from src.core.repository import RepositoryManager
from src.core.worktree_operations import common_worktree_lock
from src.core.worktree_status import (
    read_branch_worktrees,
    read_conflict_state,
    read_other_worktree_changes,
    read_worktree_status,
)
from src.utils.async_worker import AsyncWorker
from src.viewmodels.branch_panel_viewmodel import BranchPanelViewModel
from src.viewmodels.commit_panel_viewmodel import CommitPanelViewModel
from src.viewmodels.graph_viewmodel import GraphViewModel

_HIDDEN_WORKTREE_INTERVAL_MS = 15_000


def _read_bisect_session(
    manager: RepositoryManager, previous: BisectState | None = None,
) -> tuple[BisectState | None, str]:
    """Keep the rest of the repository usable even for an unfamiliar Git session."""
    try:
        if not manager.is_bare and has_bisect(manager):
            return read_bisect_state(manager, previous), ""
    except GitError as exc:
        return None, str(exc)
    return None, ""


@dataclass(frozen=True)
class SessionSnapshot:
    rows: list[dict]
    file_changes: list[FileChange]
    staged: set[str]
    raw_status: dict[str, int]
    branches: dict
    conflict_state: dict | None
    bisect_session: tuple[BisectState | None, str]


@dataclass(frozen=True)
class SnapshotRequest:
    path: str
    history_limit: int
    navigation_tip: str | None
    counts: HistoryCountCache | None = None

    def read(self) -> SessionSnapshot:
        """A single worker-owned handle and status scan for every panel."""
        manager = RepositoryManager(self.path)
        try:
            changes, staged, raw = CommitPanelViewModel._compute_status_data(manager)
            references = manager.reference_snapshot()
            rows, error = GraphViewModel._compute_graph(
                manager, history_limit=self.history_limit, raw_status=raw,
                navigation_tip=self.navigation_tip, references=references, counts=self.counts,
            )
            if error is not None:
                raise GitError(str(error))
            return SessionSnapshot(
                rows, changes, staged, raw,
                BranchPanelViewModel._compute_branch_data(manager, references),
                read_conflict_state(manager, head_info=references.head),
                _read_bisect_session(manager),
            )
        finally:
            manager.close()


class SessionRefresh:
    """Read and publish repository snapshots for one session."""

    def _apply_bisect_session(self, state: BisectState | None, error: str = "") -> None:
        vm = self.bisect
        previous = bool(vm.state or vm.session_error)
        current = bool(state or error)
        self._command_processor.set_bisect_active(current)
        vm.set_session(state, error)
        if current and not previous and not self._commit_panel_view_model.file_editor.active:
            vm.open()
        elif previous and not current:
            vm.close()

    def _restore_in_progress_operation(self, *, read_bisect: bool = True) -> None:
        """Re-enter the conflict state when Git reports an unfinished op.

        Covers an app restart (or an external merge, rebase or revert)
        while an operation was unresolved: the conflict
        UI comes back with the real conflicting paths and the merge
        context recovered from ``MERGE_HEAD`` / the current branch, so
        the user can finish or abort the operation they started.
        """
        if self._repo_manager is None or not self._repo_manager.is_open:
            return
        if read_bisect:
            self._apply_bisect_session(*_read_bisect_session(self._repo_manager))
        try:
            self._apply_conflict_state(read_conflict_state(self._repo_manager))
        except GitError:
            # Best-effort recovery — a corrupt state file must not
            # block opening the repository.
            pass

    def load_repository_data(self) -> None:
        """Run heavy graph / status / branch enumeration on a background thread.

        Call this after :meth:`set_repository` with ``refresh=False``
        to populate the panels without freezing the UI. ``busy_changed``
        is set to ``True`` while the worker runs so the status bar
        shows a spinner and mutating toolbar actions are disabled.

        The worker opens a **separate** :class:`RepositoryManager` on
        the same path so it never shares the ``pygit2.Repository``
        object with the main thread — libgit2 repositories are not
        thread-safe and sharing them can deadlock.

        The returned data (pure dataclasses / dicts / sets) is then
        applied on the main thread through the ``result`` signal.
        """
        if self._repo_manager is None or not self._repo_manager.is_open:
            return
        if not self._async_enabled:
            self._refresh_all_views()
            self._restore_in_progress_operation()
            return
        if self._is_busy:
            if self._repo_load_worker is None:
                self._refresh_pending = True
            return
        self._start_repository_load()

    def _start_repository_load(self) -> None:
        """Continue a completed write without briefly enabling another mutation."""
        path = self._repo_manager.path
        if path is None:
            return
        self._refresh_pending = False
        generation = self._async_generation
        graph = self._graph_view_model
        revision = self._snapshots.begin()
        request = SnapshotRequest(
            path, graph.history_limit, graph.navigation_tip, self._snapshots.counts,
        )
        load_succeeded = False

        def current() -> bool:
            return (isValid(self) and generation == self._async_generation
                    and self._repo_load_worker is worker)

        def _on_result(data: SessionSnapshot) -> None:
            nonlocal load_succeeded
            if not current() or revision != self._snapshots.revision:
                return
            graph.graph_updated.emit(data.rows)
            if not current():
                return
            panel = self._commit_panel_view_model
            panel.apply_status_data(data.file_changes, data.staged, data.raw_status)
            if not current():
                return
            panel.recompute_selected_diff()
            self._branch_panel_view_model._apply_branch_data(data.branches)
            if not current():
                return
            self._apply_conflict_state(data.conflict_state)
            self._apply_bisect_session(*data.bisect_session)
            load_succeeded = True
            self._on_repo_load_finished()

        def _on_failure(exc: object) -> None:
            if not current() or revision != self._snapshots.revision:
                # Stale failure — same logic as ``_on_result``.
                return
            self._on_repo_load_failed(str(exc))

        worker = AsyncWorker(request.read)
        worker.signals.finished.connect(_on_result)
        worker.signals.failed.connect(_on_failure)
        self._active_workers.add(worker)
        self._repo_load_worker = worker

        def _on_load_stopped() -> None:
            if not isValid(self):
                self._active_workers.discard(worker)
                return
            pending_continue = after_snapshot = None
            page_requested = False
            if self._repo_load_worker is worker:
                self._repo_load_worker = None
                if generation == self._async_generation:
                    after_snapshot, pending_continue, page_requested = self._snapshots.finish()
            self._on_async_finished(worker)
            if load_succeeded and generation == self._async_generation:
                if after_snapshot:
                    after_snapshot()
                if pending_continue and generation == self._async_generation:
                    pending_continue()
                if page_requested and generation == self._async_generation:
                    graph.load_more_commits()

        worker.signals.lifespan_finished.connect(_on_load_stopped)
        self._update_worker_busy()
        QThreadPool.globalInstance().start(worker)

    def _on_history_loading_changed(self, busy: bool) -> None:
        """Forward the graph's infinite-scroll loading bursts to the UI.

        Drives the same status-bar spinner as repository switches so
        the user gets visible feedback while the next history page is
        being built.
        """
        self._history_busy = busy
        self._update_worker_busy()

    def _update_worker_busy(self) -> None:
        if self._session_disposed:
            return
        busy = (
            self._history_busy or self.worktrees.opening or self._deletion_loader.busy
            or self._reset_loader.busy
            or self._repo_load_worker is not None or self._mutation_worker is not None
        )
        if busy != self._is_busy:
            self._is_busy = busy
            self.busy_changed.emit(busy)

    def refresh_state(self) -> None:
        """Re-read the repository state from disk and refresh every panel.

        Used by the main window when the application becomes active
        so changes made in another Git client (CLI, IDE, GitKraken…)
        show up in this UI without the user having to switch tabs.
        Also a useful escape hatch for manual refresh — the toolbar
        or a keyboard shortcut can be wired to it later.

        No-op when no repository is open. While a long-running async
        operation is in flight, preserve the panel state and defer the
        refresh until that operation completes.

        When ``async_enabled`` is on (production) the refresh is routed
        through :meth:`load_repository_data`, which does the heavy
        graph / status / branch reads on a worker thread. The previous
        synchronous refresh froze the UI for seconds on large repos
        every time the application regained focus — any click (e.g. a
        right-click on the repo tab) queued behind it felt broken.
        Tests construct the VM with ``async_enabled=False`` and keep
        the synchronous behaviour.

        Child ViewModels route expected :class:`GitError` instances through
        :attr:`error_occurred`; this method catches those errors and emits a
        user-facing refresh failure while leaving existing state intact.
        """
        if self._repo_manager is None or not self._repo_manager.is_open:
            return
        # A modal Pull review can regain focus after a pending activation
        # refresh. Do not start a competing worker just before confirmation.
        if self._is_busy or self._pending_pull is not None:
            self._refresh_pending = True
            return
        self._log("refresh", "Refreshing repository state from disk")
        if self._async_enabled:
            self.load_repository_data()
            return
        try:
            self._refresh_all_views()
            self._restore_in_progress_operation()
        except GitError as exc:
            self.error_occurred.emit(f"Failed to refresh: {exc}")
            self._log("refresh", f"Refresh failed: {exc}", level="error")
        finally:
            # A synchronous refresh can finish while the event loop still has
            # queued work. Do not retain shared pack mappings until aboutToBlock.
            self.release_repository_handles()

    def _invalidate_worktree_refresh(self) -> None:
        self._worktree_refresh_revision += 1

    def set_worktree_visible(self, visible: bool) -> None:
        """Slow idle scans on hidden pages, keeping in-flight work and manual stops intact."""
        if self._session_disposed:
            return
        timer = self._worktree_refresh_timer
        if not visible:
            if timer.interval() < _HIDDEN_WORKTREE_INTERVAL_MS:
                self._visible_worktree_interval_ms = timer.interval()
                timer.setInterval(_HIDDEN_WORKTREE_INTERVAL_MS)
        elif self._visible_worktree_interval_ms is not None:
            timer.setInterval(self._visible_worktree_interval_ms)
            self._visible_worktree_interval_ms = None
            if timer.isActive():
                self.refresh_worktree()

    def stop_worktree_refresh(self) -> None:
        """Stop monitoring and discard late reads without waiting for a worker."""
        self._worktree_refresh_timer.stop()
        self._invalidate_worktree_refresh()
        self._refresh_pending = False

    def _on_refresh_busy_changed(self, busy: bool) -> None:
        self._invalidate_worktree_refresh()
        if not busy and self._refresh_pending:
            QTimer.singleShot(0, self._retry_pending_refresh)

    def _retry_pending_refresh(self) -> None:
        if self._refresh_pending:
            self._refresh_pending = False
            self.refresh_state()

    def refresh_worktree(self) -> None:
        """Poll local changes off the GUI thread; never stage files or block commands."""
        manager = self._repo_manager
        if (
            self._is_busy or self._worktree_refresh_worker is not None
            or not self._worktree_refresh_timer.isActive()
            or manager is None or not manager.is_open
        ):
            return
        panel = self._commit_panel_view_model
        path = manager.path
        revision = self._worktree_refresh_revision
        selected = panel.selected_file()
        staged_side = panel.selected_file_is_staged()
        previous_count = len(panel.file_changes())
        previous_worktrees = self._graph_view_model.other_worktrees()
        previous_branch_worktrees = self._graph_view_model.branch_worktrees()
        branch_panel = self._branch_panel_view_model
        previous_head = branch_panel.head_sha, branch_panel.current_branch_name()
        snapshot_revision = self._snapshots.revision
        counts = self._snapshots.counts
        previous_bisect = self.bisect.state
        history_limit = self._graph_view_model.history_limit
        navigation_tip = self._graph_view_model.navigation_tip

        def read():
            worker_manager = RepositoryManager(path)
            try:
                snapshot = read_worktree_status(worker_manager, selected, staged_side)
                changes = worker_manager.get_status_from_raw(snapshot.raw_status)
                staged = CommitPanelViewModel._compute_staged_files_from_raw(snapshot.raw_status)
                # Sibling reads open their own handles. Finish them before
                # another worker starts validating/removing a checkout.
                with common_worktree_lock(worker_manager):
                    other_worktrees = read_other_worktree_changes(worker_manager)
                    branch_worktrees = read_branch_worktrees(worker_manager)
                rows = None
                error = None
                branches = None
                head_changed = snapshot.head != previous_head
                # Rebuild only when a WIP count, checkout, branch or HEAD changes.
                # Ordinary saves and idle ticks must not walk the entire history.
                if (
                    head_changed or len(changes) != previous_count
                    or other_worktrees != previous_worktrees
                    or branch_worktrees != previous_branch_worktrees
                ):
                    references = worker_manager.reference_snapshot(snapshot.head)
                    rows, error = GraphViewModel._compute_graph(
                        worker_manager, history_limit=history_limit,
                        other_worktrees=other_worktrees,
                        raw_status=snapshot.raw_status,
                        branch_worktrees=branch_worktrees,
                        navigation_tip=navigation_tip,
                        references=references, counts=counts,
                    )
                    if head_changed and error is None:
                        branches = BranchPanelViewModel._compute_branch_data(
                            worker_manager, references,
                        )
                return (
                    snapshot, changes, staged, rows, error, branches,
                    read_conflict_state(worker_manager, head_info=snapshot.head),
                    _read_bisect_session(worker_manager, previous_bisect),
                )
            finally:
                worker_manager.close()

        def current(*, status_published: bool = False):
            # Publishing this poll's status emits file_changes_changed synchronously,
            # advancing the revision once. Any further change supersedes this poll.
            expected = revision + int(status_published)
            return (isValid(self) and expected == self._worktree_refresh_revision
                    and snapshot_revision == self._snapshots.revision)

        def apply(result):
            if not current():
                return
            self._worktree_refresh_error = ""
            (snapshot, changes, staged, rows, graph_error, branches,
             conflict_state, bisect_session) = result
            changed = snapshot.raw_status != panel._raw_status
            if changed:
                panel.apply_status_data(changes, staged, snapshot.raw_status)
            elif snapshot.line_stats_version != self._worktree_line_stats_version:
                panel.refresh_line_stats()
            if not current(status_published=changed):
                return
            self._worktree_line_stats_version = snapshot.line_stats_version
            if branches is not None:
                branch_panel._apply_branch_data(branches)
                if not current(status_published=changed):
                    return
            if rows is not None:
                self._graph_view_model.graph_updated.emit(rows)
            if graph_error is not None:
                self._log("refresh", f"WIP graph refresh failed: {graph_error}", level="error")
            self._apply_conflict_state(conflict_state)
            self._apply_bisect_session(*bisect_session)
            if (selected, staged_side) == (
                panel.selected_file(), panel.selected_file_is_staged(),
            ) and selected is not None:
                if changed or snapshot.selected_version != self._worktree_selected_version:
                    self._worktree_selected_version = snapshot.selected_version
                    panel.recompute_selected_diff()

        def fail(error):
            if not current():
                return
            message = f"Working-tree refresh failed: {error}"
            if message != self._worktree_refresh_error:
                self._worktree_refresh_error = message
                self.error_occurred.emit(message)

        def finish():
            if not isValid(self):
                return
            self._worktree_refresh_worker = None
            # Leave a full idle interval after a slow scan instead of polling
            # continuously whenever its duration exceeds the timer interval.
            if self._worktree_refresh_timer.isActive():
                self._worktree_refresh_timer.start()

        worker = AsyncWorker(read)
        self._worktree_refresh_worker = worker
        worker.signals.finished.connect(apply)
        worker.signals.failed.connect(fail)
        worker.signals.lifespan_finished.connect(finish)
        QThreadPool.globalInstance().start(worker)

    def _refresh_all_views(self, *, on_ready: Callable[[], None] | None = None) -> None:
        """Run dependent actions only after this session accepts the refreshed snapshot."""
        if self._async_enabled:
            if on_ready is not None:
                self._snapshots.after_refresh = on_ready
            if self._is_busy:
                self._refresh_pending = True
            else:
                self._refresh_pending = False
                self.load_repository_data()
            return
        self._refresh_bound_views()
        if on_ready is not None:
            on_ready()

    def _refresh_bound_views(self) -> None:
        """Share one status and one set of refs for a synchronous refresh too."""
        manager = self._repo_manager
        references = None
        if manager and manager.is_open:
            try:
                references = manager.reference_snapshot()
            except GitError:
                # Let each panel expose its own error and keep other data visible.
                pass
        panel = self._commit_panel_view_model
        panel.refresh_status(references=references)
        self._graph_view_model.refresh_graph(references=references, raw_status=panel._raw_status)
        self._branch_panel_view_model.refresh(references=references)

    def _on_repo_load_finished(self) -> None:
        """Called on the UI thread after the background repo data load succeeds."""
        self._log("repo", "Repository data loaded")

    def _on_repo_load_failed(self, message: str) -> None:
        """Called on the UI thread when the background repo data load raises."""
        self.error_occurred.emit(f"Failed to load repository data: {message}")
        self._log("repo", f"Repository data load failed: {message}", level="error")
