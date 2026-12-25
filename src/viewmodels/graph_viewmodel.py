"""ViewModel for the commit graph.

Bridges the pure-Python :mod:`src.core.graph_v2` cell-based layout engine
and the Qt-flavoured UI: holds a reference to a :class:`RepositoryManager`,
recomputes the layout whenever the repository changes, and exposes the
result plus user-driven ``commit_selected`` events as Qt signals.

The active WIP node is handled by :func:`build_graph` using the file count
and HEAD SHA. Sibling-worktree WIP and stash entries are synthesised as
:class:`CommitInfo` objects with their own parents before calling the engine.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

import pygit2
from PySide6.QtCore import QObject, QThreadPool, Signal

from src.core.exceptions import GitError, SshConnectionError
from src.core.graph_v2 import (
    BRANCH_PALETTE,
    _build_branch_refs_map,
    _build_refs_map,
    build_graph,
    graph_to_dicts,
)
from src.core.history_query import HistoryCursor, HistoryPage, HistoryQuery, search_history
from src.core.models import CommitInfo, StashInfo
from src.core.remote.repository import RemoteRepositoryManager
from src.core.repository import RepositoryManager
from src.core.worktree_status import (
    WorktreeChanges,
    read_branch_worktrees,
    read_other_worktree_changes,
)
from src.utils.async_worker import AsyncWorker
from src.utils.config import default_config_path, get_int, load_config
from src.utils.debug_mode import dump_graph, is_debug_mode
from src.utils.latest_worker import LatestWorker

WIP_SHA = "WIP"
WIP_MESSAGE = "WIP: Uncommitted changes"

# R3.1 (P2): default upper bound for the graph's visible history.  The
# constant mirrors the ``graph_history_limit`` config key (see
# :mod:`src.utils.config`) and is used as the fallback when the config
# has not been loaded yet — e.g. inside the background thread that
# opens a worker-owned ``RepositoryManager`` (see
# :meth:`MainViewModel.load_repository_data`).
DEFAULT_GRAPH_HISTORY_LIMIT: int = 500
"""Fallback cap for the graph's visible history.

Matches :data:`src.utils.config._DEFAULT_CONFIG['graph_history_limit']`.
We keep the value duplicated here (instead of importing the private
``_DEFAULT_CONFIG``) so the constant is part of this module's public
contract for callers that do not have a config file on disk.
"""

def _load_graph_history_limit() -> int:
    """Read the ``graph_history_limit`` config value, falling back to the default.

    Centralised here so the limit is sourced from the same JSON the
    rest of the app reads (via :func:`src.utils.config.load_config`)
    and the same fallback path is used everywhere.  Tests that want
    to override the limit can either write a temporary config file
    *or* construct the ViewModel and replace
    :attr:`GraphViewModel.history_limit` directly — see
    :attr:`history_limit` for the per-instance override hook.
    """
    try:
        config = load_config(default_config_path())
    except (OSError, ValueError):
        # No on-disk config (headless tests, fresh install) — use
        # the documented default.  ``load_config`` already swallows
        # malformed files, so the only realistic failure here is an
        # OS-level error from ``QStandardPaths`` on a hostile
        # environment; in that case the default is still the
        # correct answer.
        return DEFAULT_GRAPH_HISTORY_LIMIT
    return get_int(config, "graph_history_limit", DEFAULT_GRAPH_HISTORY_LIMIT)


class GraphViewModel(QObject):
    """Drives the commit graph view.

    Signals
    -------
    graph_updated(list[dict])
        Emitted with the new layout after :meth:`refresh_graph` (or
        :meth:`set_repository`) finishes.  Each payload item is a
        plain dict with keys ``commit``, ``lane``, ``color_index``,
        ``cells``, etc. — safe to consume on any thread.
    commit_selected(str)
        Emitted when the user picks a commit in the view.
    error_occurred(str)
        Emitted when a Core call raises a :class:`GitError`.
    search_results_changed(list[str])
        Emitted with matching SHA values after a search.
    """

    # Share a read-only list snapshot. Signal(list) copies every nested row
    # through QVariantList for each receiver, stalling large graph reveals.
    graph_updated = Signal(object)
    commit_selected = Signal(str)
    error_occurred = Signal(str)
    search_results_changed = Signal(object)
    search_loading_changed = Signal(bool)
    search_failed = Signal()
    history_loading_changed = Signal(bool)
    """``True`` while :meth:`load_more_commits` rebuilds the graph for
    the next history page, ``False`` when it finishes.  Forwarded by
    :class:`MainViewModel` as ``busy_changed`` so the status-bar
    spinner (the one shown on repository switches) also covers
    infinite-scroll page loads.  With ``async_enabled`` the recompute
    runs on a background thread, so the burst stays visible (and the
    spinner animated) instead of freezing the UI for the duration."""
    scroll_to_commit_requested = Signal(str)
    """Emitted by :meth:`scroll_to_commit`; the view scrolls the commit
    (vertically and horizontally) so the user lands on it. Decoupled from
    :attr:`commit_selected` so the view can suppress the visual highlight
    ring (e.g. when the user only navigates from the left panel)."""
    commit_revealed = Signal(str)
    reveal_cancelled = Signal()
    """A navigation target is present in the newly rendered graph."""
    recently_created_changed = Signal(object)
    """Proxy for :attr:`MainViewModel.recently_created_changed`. The
    graph widget listens here so it can demote just-created branches
    (the user-requested "source-branch-first" behaviour for collapse/
    expand). The view model forwards the signal directly; it does not
    own the data — the snapshot lives on the MainViewModel and is
    re-emitted via :meth:`update_recently_created` whenever the
    MainViewModel's bookkeeping changes."""

    def __init__(
        self,
        repo_manager: RepositoryManager | None = None,
        parent=None,
        *,
        history_limit: int | None = None,
        async_enabled: bool = False,
    ) -> None:
        super().__init__(parent)
        self._repo: RepositoryManager | None = repo_manager
        self._other_worktrees: dict[str, WorktreeChanges] = {}
        self._branch_worktrees: dict[str, str] = {}
        self.graph_updated.connect(self._remember_worktrees)
        # R3.1 (P2): cap the visible history.  When ``history_limit``
        # is ``None`` we read the value from the user config; an
        # explicit argument (used by tests, and by the background
        # worker that may not have a config file on disk) wins.
        # ``truncated_count`` is the number of commits *not* shown
        # by the latest ``_compute_graph`` call; ``0`` when the
        # repo is small enough to fit in the cap.  The widget reads
        # it to render a "showing N of M" label.
        self._history_limit: int = (
            history_limit if history_limit is not None else _load_graph_history_limit()
        )
        # GitKraken-style infinite scroll: :meth:`load_more_commits`
        # grows the visible history one page at a time when the user
        # scrolls to the bottom.  ``_page_size`` is the increment —
        # the limit the VM started with — and ``set_repository``
        # resets the limit back to it so a new repo never inherits
        # the previous session's grown window.
        self._page_size: int = self._history_limit
        self._truncated_count: int = 0
        # R3.2 (P7): branch-priority cache, computed once per
        # ``refresh_graph`` instead of being recomputed for every chip
        # during paint.  ``name -> (bucket, name)``.  ``bucket`` is
        # 0 (HEAD) / 1 (reachable from HEAD) / 3 (everything else).
        # The widget reads from this map via
        # :meth:`branch_priority_for` instead of calling pygit2 on
        # the UI thread.
        self._branch_priority_cache: dict[str, tuple[int, str]] = {}
        # ``async_enabled`` moves the ``load_more_commits`` recompute
        # to a background thread (production passes ``True`` via
        # :class:`MainViewModel`; tests default to the synchronous
        # path).  ``_load_more_worker`` keeps a strong reference to
        # the in-flight :class:`AsyncWorker` so it is not garbage
        # collected mid-run; ``_load_more_in_flight`` rejects
        # re-entrant page requests; ``_load_more_generation`` is
        # bumped by :meth:`set_repository` so a result computed for
        # the previous binding is dropped (mirrors R2.2 C7).
        self._async_enabled: bool = async_enabled
        self._load_more_worker: AsyncWorker | None = None
        self._load_more_in_flight: bool = False
        self._load_more_generation: int = 0
        self._navigation_tip: str | None = None
        self._navigation_loading = False
        self._navigation_loader = LatestWorker(self)
        self._navigation_loader.finished.connect(self._on_commit_revealed)
        self._navigation_loader.failed.connect(self._on_reveal_failed)
        self._visible_shas: set[str] = set()
        self.search_query = HistoryQuery()
        self.search_scanned = 0
        self.search_batch_start = 0
        self._search_cursor: HistoryCursor | None = None
        self._search_matches: list[str] = []
        self._search_revealing = False
        self._search_loader = LatestWorker(self)
        self._search_loader.busy_changed.connect(self.search_loading_changed)
        self._search_loader.finished.connect(self._on_search_finished)
        self._search_loader.failed.connect(self._on_search_failed)

    # ------------------------------------------------------------------
    # repository binding
    # ------------------------------------------------------------------

    def set_repository(
        self,
        manager: RepositoryManager | None,
        *,
        refresh: bool = True,
    ) -> None:
        """Bind (or unbind) the repository.

        Passing ``None`` clears the graph (emits an empty list).
        """
        self.reset_search()
        self.cancel_reveal()
        self._repo = manager
        self._visible_shas.clear()
        self._navigation_tip = None
        self._other_worktrees = {}
        self._branch_worktrees = {}
        # Reset the infinite-scroll window: a different repository
        # starts at one page regardless of how far the user scrolled
        # the previous one.  The generation bump also invalidates any
        # async page-load result still in flight — it belongs to the
        # previous binding.
        self._load_more_generation += 1
        self._history_limit = self._page_size
        if refresh:
            self.refresh_graph()

    def can_revert_commit(self) -> bool:
        """Whether a checked-out local branch can accept a new revert operation."""
        manager = self.repository()
        if manager is None or not manager.is_open:
            return False
        try:
            repo = manager.repo
            return (
                not repo.is_bare and not repo.head_is_unborn and not repo.head_is_detached
                and repo.state() == pygit2.GIT_REPOSITORY_STATE_NONE
            )
        except (GitError, pygit2.GitError):
            return False

    def repository(self) -> RepositoryManager | None:
        return self._repo

    def _remember_worktrees(self, rows: list[dict]) -> None:
        self._visible_shas = {row["sha"] for row in rows if row.get("sha")}
        if self._navigation_tip and self._navigation_tip not in self._visible_shas:
            self._navigation_tip = None
        self._branch_worktrees = dict(rows[0].get("branch_worktrees", {})) if rows else {}
        self._other_worktrees = {
            row["sha"]: row["worktree"] for row in rows if row.get("worktree")
        }

    def worktree_changes(self, node_id: str | None) -> WorktreeChanges | None:
        return self._other_worktrees.get(node_id)

    def other_worktrees(self) -> list[WorktreeChanges]:
        return sorted(self._other_worktrees.values(), key=lambda entry: entry.path)

    def branch_worktrees(self) -> dict[str, str]:
        """Latest branch-to-checkout snapshot, including clean and off-screen worktrees."""
        return dict(self._branch_worktrees)

    @property
    def history_limit(self) -> int:
        """Maximum number of commits the graph will render at once.

        R3.1 (P2): configured via the ``graph_history_limit`` config
        key.  Tests (and the background worker that may run without a
        config file on disk) can override the value at construction
        time via the ``history_limit`` keyword argument.
        """
        return self._history_limit

    @history_limit.setter
    def history_limit(self, value: int) -> None:
        if value <= 0:
            return
        self._history_limit = int(value)
        # Keep the infinite-scroll page in sync: a new configured
        # window is also the page ``load_more_commits`` grows by and
        # the size ``set_repository`` resets to.
        self._page_size = int(value)

    @property
    def truncated_count(self) -> int:
        """Number of commits hidden by the history-limit cap (R3.1 P2).

        ``0`` when the repository has fewer commits than the cap.  The
        widget reads this to render a "showing N of M" label.
        """
        return self._truncated_count

    # ------------------------------------------------------------------
    # commands
    # ------------------------------------------------------------------

    def refresh_graph(self) -> None:
        """Recompute the layout and emit :attr:`graph_updated`."""
        if self._repo is None or not self._repo.is_open:
            self._truncated_count = 0
            self._branch_priority_cache = {}
            self.graph_updated.emit([])
            return
        rows, err = self._compute_graph(
            self._repo, self.error_occurred.emit, self._history_limit,
            navigation_tip=self._navigation_tip,
        )
        if err is not None:
            self.error_occurred.emit(err)
            return
        # R3.1 (P2): update the truncation counter so the widget can
        # render a "showing N of M" label.  We compute it here (on
        # the main thread) because the worker path in
        # :meth:`MainViewModel.load_repository_data` calls
        # :meth:`_compute_graph` directly on a background thread
        # without going through this method — see the TODO in
        # ``main_viewmodel.py`` for the async-tracking follow-up.
        self._update_truncated_count()
        # R3.2 (P7): precompute the branch-priority buckets now so
        # the chip renderer can read them in O(1) from a dict during
        # paint instead of walking HEAD's parent chain on the UI
        # thread for every chip.
        self._update_branch_priority_cache()
        self.graph_updated.emit(rows)

    @property
    def page_size(self) -> int:
        """Number of additional commits requested when the graph is expanded."""
        return self._page_size

    def load_more_commits(self) -> None:
        """Grow the visible history by one page and re-emit the layout.

        GitKraken-style infinite scroll: the widget calls this when
        the user scrolls to the bottom of the loaded history (or
        clicks the "Load more" link in the truncation label).  No-op
        when no repository is bound or the full DAG is already
        visible (``truncated_count == 0``).

        With ``async_enabled`` the recompute runs on a background
        thread (:meth:`_load_more_async`) so the UI — and the
        status-bar spinner driven by :attr:`history_loading_changed` —
        stays responsive; :attr:`graph_updated` fires when the worker
        finishes.  Otherwise the graph is rebuilt synchronously before
        the method returns.
        """
        if self._repo is None or not self._repo.is_open:
            return
        if self._truncated_count <= 0:
            return
        if self._load_more_in_flight or self._navigation_loading:
            # An async page load is already running — the scroll
            # trigger re-fires on every scrollbar tick, so without
            # this guard the window would grow unboundedly.
            return
        self._history_limit += self._page_size
        if self._async_enabled:
            self._load_more_async()
            return
        self.history_loading_changed.emit(True)
        try:
            self.refresh_graph()
        finally:
            self.history_loading_changed.emit(False)

    def _load_more_async(self) -> None:
        """Run the page-load recompute on a background thread.

        Mirrors :meth:`MainViewModel.load_repository_data`: the worker
        opens its own :class:`RepositoryManager` on the same path
        (libgit2 repositories are not thread-safe) and the result is
        applied on the UI thread via queued signal delivery.
        """
        repo = self._repo
        repo_path = repo.path
        limit = self._history_limit
        navigation_tip = self._navigation_tip
        generation = self._load_more_generation
        self._load_more_in_flight = True
        self.history_loading_changed.emit(True)

        def _work() -> dict:
            worker_repo = RepositoryManager()
            worker_repo.open(repo_path)
            try:
                rows, err = GraphViewModel._compute_graph(
                    worker_repo, history_limit=limit, navigation_tip=navigation_tip,
                )
                if err is not None:
                    return {"error": err}
                try:
                    total = worker_repo.count_all_history()
                    truncated = total - limit if total > limit else 0
                except (GitError, pygit2.GitError, OSError):
                    truncated = 0
            finally:
                worker_repo.close()
            return {"rows": rows, "truncated_count": truncated}

        def _on_result(result: object) -> None:
            self._load_more_in_flight = False
            try:
                if generation != self._load_more_generation or self._repo is not repo:
                    # Stale — the repository was re-bound while the
                    # worker ran; the fresh binding owns the state now.
                    return
                data: dict = result  # type: ignore[assignment]
                err = data.get("error")
                if err is not None:
                    self.error_occurred.emit(str(err))
                    return
                self._truncated_count = data["truncated_count"]
                self.graph_updated.emit(data["rows"])
            finally:
                self.history_loading_changed.emit(False)

        def _on_failure(exc: object) -> None:
            self._load_more_in_flight = False
            try:
                if generation == self._load_more_generation and self._repo is repo:
                    self.error_occurred.emit(str(exc))
            finally:
                self.history_loading_changed.emit(False)

        worker = AsyncWorker(_work)
        worker.signals.finished.connect(_on_result)
        worker.signals.failed.connect(_on_failure)
        self._load_more_worker = worker
        worker.signals.lifespan_finished.connect(self._clear_load_more_worker)
        QThreadPool.globalInstance().start(worker)

    def _clear_load_more_worker(self) -> None:
        """Drop the strong reference to the finished page-load worker."""
        self._load_more_worker = None

    @property
    def navigation_tip(self) -> str | None:
        return self._navigation_tip

    def clear_navigation_tip(self) -> None:
        """Stop adding an unreferenced history preview after a rewrite."""
        self._navigation_tip = None

    def cancel_reveal(self) -> None:
        self._navigation_loader.invalidate()
        self._search_revealing = False
        if self._navigation_loading:
            self._navigation_loading = False
            self.history_loading_changed.emit(False)
            self.reveal_cancelled.emit()

    def reveal_commit(
        self, sha: str, *, from_search: bool = False, include_head: bool = False,
    ) -> None:
        """Load missing history, optionally keeping HEAD in view for reflog comparison."""
        if (self._repo is None or not self._repo.is_open
                or self._load_more_in_flight or self._navigation_loading):
            return
        if from_search and sha in self._visible_shas:
            self.commit_revealed.emit(sha)
            self.scroll_to_commit_requested.emit(sha)
            return
        path, limit = self._repo.path, self._history_limit
        self._search_revealing = from_search
        self._navigation_loading = True
        self.history_loading_changed.emit(True)

        def read():
            manager = RepositoryManager(path)
            try:
                target = manager.get_commit(sha).sha
                # The reflog target can be newer than HEAD after a reset.
                # Include both so that showing the old tip cannot displace WIP.
                required = {target}
                if include_head and (head := manager.head_info()[0]):
                    required.add(head)
                size = limit
                # Grow the revwalk first; only lay out the required slice once.
                while True:
                    history = manager.get_all_history(max_count=size, extra_tips=[target])
                    if required.issubset(c.sha for c in history):
                        break
                    if len(history) < size:
                        raise GitError("Commit is unavailable in this repository's graph.")
                    size *= 2
                while True:
                    rows, error = GraphViewModel._compute_graph(
                        manager, history_limit=size, navigation_tip=target,
                    )
                    if error:
                        raise GitError(error)
                    if required.issubset(row["sha"] for row in rows):
                        break
                    if len(rows) < size:
                        raise GitError("Commit could not be displayed in the graph.")
                    # Detached sibling-worktree tips may shift the target down.
                    size *= 2
                return target, size, rows, max(0, manager.count_all_history() - size)
            finally:
                manager.close()

        if self._async_enabled:
            self._navigation_loader.submit((path, sha), read)
        else:
            try:
                result = read()
            except Exception as exc:
                self._on_reveal_failed(None, exc)
            else:
                self._on_commit_revealed(None, result)

    def _on_commit_revealed(self, _key, result):
        target, self._history_limit, rows, self._truncated_count = result
        self._navigation_tip = target
        self._search_revealing = False
        self._navigation_loading = False
        self.history_loading_changed.emit(False)
        self.graph_updated.emit(rows)
        self.commit_revealed.emit(target)
        self.scroll_to_commit_requested.emit(target)

    def _on_reveal_failed(self, _key, error):
        self._search_revealing = False
        self._navigation_loading = False
        self.history_loading_changed.emit(False)
        self.error_occurred.emit(str(error))

    def _update_branch_priority_cache(self) -> None:
        """Recompute :attr:`branch_priority_cache` from the current repo.

        R3.2 (P7): this is the only place that walks HEAD's
        first-parent chain.  The widget reads the result via
        :meth:`branch_priority_for` so paint never touches pygit2.
        """
        if self._repo is None or not self._repo.is_open:
            self._branch_priority_cache = {}
            return
        try:
            branches = self._repo.branches
        except (GitError, pygit2.GitError, OSError):
            self._branch_priority_cache = {}
            return
        try:
            head_target = self._head_target_sha()
        except (GitError, pygit2.GitError, OSError):
            head_target = None
        head_ancestor_tips = self._head_ancestor_tips(branches) if head_target else set()
        cache: dict[str, tuple[int, str]] = {}
        for branch in branches:
            name = branch.name
            if branch.is_head:
                bucket = 0
            elif (
                head_target
                and branch.target_sha
                and branch.target_sha in head_ancestor_tips
                and not branch.is_remote
            ):
                bucket = 1
            else:
                bucket = 3
            cache[name] = (bucket, name)
        self._branch_priority_cache = cache

    def _head_target_sha(self) -> str | None:
        """Return HEAD's current tip SHA, or ``None`` for an unborn HEAD."""
        if self._repo is None or not self._repo.is_open:
            return None
        try:
            return self._repo.head_info()[0]
        except (KeyError, pygit2.GitError, ValueError, OSError):
            return None

    def _head_ancestor_tips(
        self, branches: list,
    ) -> set[str]:
        """Walk HEAD's first-parent chain and collect branch tips crossed.

        R3.2 (P7): bounded walk (max 256 hops) that mirrors the
        pre-R3.2 heuristic in
        :meth:`src.ui.widgets.graph_panel.GraphPanel._is_branch_reachable_from_head`.
        """
        if self._repo is None or not self._repo.is_open:
            return set()
        branch_tips = {b.target_sha for b in branches if b.target_sha}
        if self._repo.cli:
            ancestors = self._repo.cli.text("rev-list", "--first-parent", "-n256", "HEAD")
            return branch_tips if branch_tips.intersection(ancestors.splitlines()) else set()
        try:
            cur_oid = str(self._repo.repo.head.target)
        except (KeyError, pygit2.GitError, ValueError, OSError):
            return set()
        seen: set[str] = set()
        hops = 0
        max_hops = 256
        while cur_oid and cur_oid not in seen and hops < max_hops:
            seen.add(cur_oid)
            if cur_oid in branch_tips:
                # Crossed a branch tip on the way back from HEAD —
                # any branch pointing here is a candidate "source".
                return branch_tips
            try:
                commit = self._repo.repo.revparse_single(cur_oid)
            except (KeyError, pygit2.GitError, ValueError, OSError):
                return set()
            parents = commit.parents
            cur_oid = str(parents[0].id) if parents else None
            hops += 1
        return set()

    def branch_priority_for(self, branch_name: str) -> tuple[int, str]:
        """Return the priority bucket for *branch_name* (R3.2 P7).

        The widget calls this during paint instead of walking
        ``HEAD``'s parent chain.  Returns ``(3, name)`` for unknown
        branches so the chip renderer falls back to alphabetical
        order rather than crashing.
        """
        if not branch_name:
            return (3, "")
        cached = self._branch_priority_cache.get(branch_name)
        if cached is not None:
            return cached
        return (3, branch_name)

    def _update_truncated_count(self) -> None:
        """Refresh :attr:`truncated_count` from the bound repository.

        R3.1 (P2): best-effort — a failure here (broken repo,
        OS error) must NOT prevent the layout from being emitted,
        so any exception is logged via :attr:`error_occurred` and
        the counter is left at zero.  A zero counter is the right
        fallback value: it suppresses the truncation indicator
        rather than showing a misleading "showing 0 of 0" label.
        """
        if self._repo is None or not self._repo.is_open:
            self._truncated_count = 0
            return
        try:
            total = self._repo.count_all_history()
        except (GitError, pygit2.GitError, OSError) as exc:
            self._truncated_count = 0
            self.error_occurred.emit(f"Failed to count history: {exc}")
            return
        # ``count_all_history`` walks the full DAG; the visible
        # history is the smaller of the limit and the total.
        # ``len(history)`` is not available here without an extra
        # walk, so we approximate: if the cap was hit, total
        # exceeds the cap, so the difference ``total - limit`` is
        # the (approximate) truncated count.  When ``total <=
        # limit`` the truncation is exactly zero and the value
        # below is the safe lower bound.
        if total <= self._history_limit:
            self._truncated_count = 0
        else:
            self._truncated_count = total - self._history_limit

    @staticmethod
    def _compute_graph(
        repo: RepositoryManager | RemoteRepositoryManager,
        error_callback: Callable[[str], None] | None = None,
        history_limit: int = DEFAULT_GRAPH_HISTORY_LIMIT,
        other_worktrees: list[WorktreeChanges] | None = None,
        raw_status: dict[str, int] | None = None,
        branch_worktrees: dict[str, str] | None = None,
        navigation_tip: str | None = None,
    ) -> tuple[list[dict], str | None]:
        """Pure data-in/data-out — safe for background threads.

        Reads history / branches / stashes from *repo*, inserts stash
        nodes, and passes everything to :func:`build_graph`.

        R3.1 (P2): the visible history is capped at *history_limit*
        (the most recent *N* commits). Search pages have their own
        independent size and can continue past this graph window.
        """
        try:
            # A server path has no meaning on this machine. Linked worktrees
            # are a local-only feature until the SSH API exposes them.
            if isinstance(repo, RemoteRepositoryManager):
                branch_worktrees, other_worktrees = {}, []
            if branch_worktrees is None:
                branch_worktrees = read_branch_worktrees(repo, error_callback)
            if other_worktrees is None:
                other_worktrees = read_other_worktree_changes(repo, error_callback)
            extra_tips = [w.head_sha for w in other_worktrees if w.head_sha and w.branch is None]
            if navigation_tip:
                try:
                    history = repo.get_all_history(
                        max_count=history_limit, extra_tips=[*extra_tips, navigation_tip],
                    )
                except GitError:
                    # A previously revealed commit may have been pruned. Keep
                    # normal repository refresh working without the transient tip.
                    history = repo.get_all_history(max_count=history_limit, extra_tips=extra_tips)
            elif extra_tips:
                history = repo.get_all_history(max_count=history_limit, extra_tips=extra_tips)
            else:
                history = repo.get_all_history(max_count=history_limit)
            branches = repo.branches
            tags = repo.tags
            head_target, head_shorthand = GraphViewModel._head_info_from(repo)
            status = (
                repo.get_status() if raw_status is None else repo.get_status_from_raw(raw_status)
            )
        except SshConnectionError:
            # The SSH session needs the exception type to decide whether to reconnect.
            raise
        except GitError as exc:
            return [], str(exc)

        try:
            stash_entries = repo.stash_list
        except (GitError, pygit2.GitError, OSError) as exc:
            message = f"Stash list failed: {exc}"
            if error_callback is not None:
                error_callback(message)
            # A stale/deleted stash ref must not prevent the rest of the
            # history from being rendered for this refresh.
            stash_entries = []
        # Find HEAD index so stashes based on HEAD can be placed above it.
        head_idx: int = 0
        if head_target is not None:
            for i, c in enumerate(history):
                if c.sha == head_target:
                    head_idx = i
                    break
        for entry in stash_entries:
            stash_ci = GraphViewModel._stash_commit(entry, head_target)
            t = stash_ci.author_time
            idx = 0
            while idx < len(history) and history[idx].author_time > t:
                idx += 1
            while idx < len(history) and history[idx].author_time == t:
                idx += 1
            # Keep children before their parent even with equal/skewed
            # timestamps, so build_graph routes stash edges down to HEAD.
            if stash_ci.parents and stash_ci.parents[0] == head_target:
                idx = min(idx, head_idx)
            history.insert(idx, stash_ci)
            if idx <= head_idx:
                head_idx += 1

        uncommitted_count: int | None = len(status) if status else None

        # Use ordinary DAG edges for sibling WIP nodes: each has its own HEAD,
        # including multiple worktrees at the same commit and detached checkouts.
        worktrees_by_id = {entry.node_id: entry for entry in other_worktrees}
        for entry in other_worktrees:
            label = entry.branch or f"detached HEAD {entry.head_sha[:7] if entry.head_sha else ''}"
            marker = CommitInfo(
                sha=entry.node_id, short_sha="WIP",
                message=f"WIP: {entry.count} files · {label} · {Path(entry.path).name}",
                author_name="", author_email="", author_time=0,
                committer_name="", committer_email="", committer_time=0,
                parents=[entry.head_sha] if entry.head_sha else [], kind="wip",
            )
            parent_index = next(
                (i for i, commit in enumerate(history) if commit.sha == entry.head_sha), 0,
            )
            history.insert(parent_index, marker)

        try:
            layout = build_graph(history, branches, uncommitted_count=uncommitted_count,
                                 head_commit_sha=head_target)
        except GitError as exc:
            return [], str(exc)

        if is_debug_mode():
            stash_sha_set = {e.sha for e in stash_entries}
            dump_graph(layout, stash_sha_set)

        rows = graph_to_dicts(layout)
        # Carry the full snapshot through sync, async and paginated graph updates.
        # Keeping off-screen branches prevents repeated refreshes with a history cap.
        if rows:
            rows[0]["branch_worktrees"] = branch_worktrees

        # Enrich rows with refs and branch_refs for the widget.
        refs_by_sha = _build_refs_map(tags, head_target)
        branch_refs_by_sha = _build_branch_refs_map(branches)
        for idx, row in enumerate(rows):
            commit = row.get("commit")
            sha = commit["sha"] if commit else ""
            row["refs"] = refs_by_sha.get(sha, [])
            row["branch_refs"] = [b.to_dict() for b in branch_refs_by_sha.get(sha, [])]
            for branch in row["branch_refs"]:
                if not branch.get("is_remote") and branch["name"] in branch_worktrees:
                    branch["worktree_path"] = branch_worktrees[branch["name"]]

            # Backward-compatible flat keys.
            if row.get("is_uncommitted") and not commit:
                row["sha"] = "WIP"
            else:
                row["sha"] = sha
            row["row"] = idx
            ci = row.get("color_index", 0)
            if 0 <= ci < len(BRANCH_PALETTE):
                row["color"] = BRANCH_PALETTE[ci]
            else:
                row["color"] = BRANCH_PALETTE[0]  # fallback for UNCOMMITTED_COLOR_INDEX etc.
            if commit:
                row["short_sha"] = commit.get("short_sha", "")
                row["subject"] = commit.get("subject", "")
                row["author_name"] = commit.get("author_name", "")
                row["author_time"] = commit.get("author_time", 0)
                row["parents"] = commit.get("parents", [])
                row["kind"] = commit.get("kind", "commit")
            elif row.get("is_uncommitted"):
                row["short_sha"] = "WIP"
                row["subject"] = "WIP: Uncommitted changes"
                row["author_name"] = ""
                row["author_time"] = 0
                row["parents"] = [head_target] if head_target else []
                row["kind"] = "wip"
            else:
                row["short_sha"] = ""
                row["subject"] = ""
                row["author_name"] = ""
                row["author_time"] = 0
                row["parents"] = []
                row["kind"] = "commit"
            if sha in worktrees_by_id:
                row["worktree"] = worktrees_by_id[sha]
                row["uncommitted_count"] = worktrees_by_id[sha].count
        return rows, None

    def select_commit(self, sha: str) -> None:
        """Forward a user click on a commit."""
        self.commit_selected.emit(sha)

    def scroll_to_commit(self, sha: str) -> None:
        """Ask the view to bring *sha* into view.

        The view (the :class:`GraphTableWidget`) is the only thing that
        knows the current scroll offsets and the per-column overflow
        ranges; the ViewModel just forwards the request. The signal is
        decoupled from :attr:`commit_selected` so callers (the left
        panel, the search bar) can drive the scroll without forcing a
        visual selection on the graph — the caller decides whether to
        pair the scroll with a selection.

        No-op when *sha* is falsy or when no graph is currently loaded
        (e.g. a :attr:`graph_updated` with an empty list is in flight).
        """
        if not sha:
            return
        self.scroll_to_commit_requested.emit(sha)

    def get_commit_details(self, sha: str) -> CommitInfo | None:
        """Resolve *sha* to a :class:`CommitInfo` for the detail panel."""
        if self._repo is None or not self._repo.is_open:
            return None
        try:
            return self._repo.get_commit(sha)
        except GitError:
            return None

    def update_recently_created(self, names: set[str]) -> None:
        """Forward the MainViewModel's session-creation set to listeners.

        Called by :meth:`MainViewModel.create_branch` (and the
        equivalent ``_create_branch_internal``) after the underlying
        Git command succeeds. The graph widget uses this to demote
        the just-created branch in the chip-priority ordering, so the
        "source" branch (the one the user was on when they issued
        the create) keeps the prominent chip.
        """
        self.recently_created_changed.emit(set(names))

    @property
    def search_has_more(self) -> bool:
        return self._search_cursor is not None

    def reset_search(self) -> None:
        self.cancel_search()
        self.search_query = HistoryQuery()

    def cancel_search(self, *, keep_matches: bool = False) -> None:
        """Invalidate both stages of a search without cancelling file-history navigation."""
        self._search_loader.invalidate()
        if self._search_revealing:
            self.cancel_reveal()
        if not keep_matches:
            self._search_matches = []
            self.search_scanned = self.search_batch_start = 0
            self._search_cursor = None

    def search_position(self, sha: str | None) -> tuple[int, int]:
        """Return the one-based position and total. Zero means no match is selected."""
        try:
            current = self._search_matches.index(sha) + 1 if sha else 0
        except ValueError:
            current = 0
        return current, len(self._search_matches)

    def reveal_search_match(
        self, sha: str | None, step: int, *, new_page: bool = False,
    ) -> None:
        """Cycle relative to the actual selection, including after a manual click."""
        current, count = self.search_position(sha)
        if count:
            index = current - 1 + step if current else (0 if step > 0 else -1)
            if new_page:
                index = self.search_batch_start
                if index >= count:
                    return
            self.reveal_commit(self._search_matches[index % count], from_search=True)

    @staticmethod
    def _find_commits(
        manager: RepositoryManager, query: HistoryQuery, cursor: HistoryCursor | None,
    ) -> HistoryPage:
        root = manager.storage.workdir or manager.storage.path
        return search_history(root, query, cursor)

    def search_commits(self, query: str | HistoryQuery) -> list[str]:
        """Search beyond the graph page. Async callers receive results via the signal."""
        self.cancel_search()
        self.search_query = HistoryQuery(text=query.strip()) if isinstance(query, str) else query
        if not self.search_query.text and not self.search_query.has_filters:
            self.search_results_changed.emit([])
            return []
        return self._read_search_page(None)

    def load_more_search_results(self) -> list[str]:
        """Continue the same pinned walk even if the previous page had no hits."""
        if self._search_cursor is None or self._search_revealing:
            return []
        return self._read_search_page(self._search_cursor)

    def _read_search_page(self, cursor: HistoryCursor | None) -> list[str]:
        if self._repo is None or not self._repo.is_open:
            self.search_results_changed.emit([])
            return []
        query = self.search_query
        if self._async_enabled:
            path = self._repo.path

            def read() -> HistoryPage:
                manager = RepositoryManager(path)
                try:
                    return GraphViewModel._find_commits(manager, query, cursor)
                finally:
                    manager.close()

            self._search_loader.submit((path, query, cursor), read)
            return []
        try:
            page = self._find_commits(self._repo, query, cursor)
        except GitError as exc:
            self._on_search_failed(None, exc)
            return []
        self._on_search_finished(None, page)
        return self._search_matches

    def _on_search_finished(self, _key, page: HistoryPage) -> None:
        self.search_batch_start = len(self._search_matches)
        self._search_matches = [*self._search_matches, *page.matches]
        self.search_scanned = page.scanned
        self._search_cursor = page.next_cursor
        self.search_results_changed.emit(self._search_matches)

    def _on_search_failed(self, _key, error) -> None:
        self.search_failed.emit()
        self.error_occurred.emit(str(error))

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    def _head_info(self) -> tuple[str | None, str | None]:
        return self._repo.head_info() if self._repo else (None, None)

    @staticmethod
    def _head_info_from(
        repo: RepositoryManager | RemoteRepositoryManager,
    ) -> tuple[str | None, str | None]:
        return repo.head_info()

    @staticmethod
    def _stash_commit(entry: StashInfo, head_target: str | None) -> CommitInfo:
        """Build a synthetic :class:`CommitInfo` for a stash entry."""
        raw = entry.message
        if ": " in raw:
            raw = raw.split(": ", 1)[1]
        label = f"Stash @{{{entry.index}}}: {raw}"
        parent = entry.parent_sha or head_target
        return CommitInfo(
            sha=entry.sha,
            short_sha=entry.sha[:7],
            message=label,
            author_name="",
            author_email="",
            author_time=entry.author_time if entry.author_time else int(time.time()),
            committer_name="",
            committer_email="",
            committer_time=entry.author_time if entry.author_time else int(time.time()),
            parents=[parent] if parent else [],
            kind="stash",
        )
