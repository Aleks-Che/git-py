"""Central :class:`MainViewModel` dispatching UI state to the panels.

Per ``docs/architecture/ARCHITECTURE.md`` this is the only ViewModel that owns the
:class:`src.core.repository.RepositoryManager` and the
:class:`CommandProcessor`. Sub-ViewModels (:class:`GraphViewModel`,
:class:`CommitPanelViewModel`) and widgets either receive their
repository reference from here, or look it up via a public
:meth:`repository_manager` accessor. The toolbar Undo/Redo buttons
bind to :meth:`undo` / :meth:`redo` so they go through the same
processor as every other mutating command.

Signals
-------
repository_changed(str | None)
    Emitted whenever a repository is opened, initialised, cloned, or
    closed. The payload is the new repository path, or ``None`` on
    close.
conflict_state_changed(dict)
    Emitted whenever the repository enters or leaves a merge / rebase /
    cherry-pick / revert conflict state. The dict payload has the
    keys ``in_progress`` (bool), ``conflicting_paths`` (``list[str]``),
    ``operation`` (``"merge" | "rebase" | "cherry-pick" | "revert" | None``),
    and operation-specific context (``source``, ``target``, ``upstream``,
    ``sha``).
busy_changed(bool)
    Emitted when a long-running operation (rebase, large merge, push,
    pull, fetch, clone) starts or finishes. UI uses this to show a
    spinner and disable buttons.
error_occurred(str)
    Emitted instead of raising; payload is a human-readable error
    message (always already wrapped by :mod:`src.core.exceptions`).
"""
from __future__ import annotations

import functools
from collections import OrderedDict
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import pygit2
from PySide6.QtCore import QAbstractEventDispatcher, QObject, QThreadPool, QTimer, Signal, Slot
from shiboken6 import isValid

from src.core.bisect import BisectState, has_bisect, read_bisect_state
from src.core.branch_deletion import BranchDeletion, inspect_branch_deletion
from src.core.branch_publication import PublicationSource, publication_source, validate_publication
from src.core.diff_parser import ParsedDiffLine
from src.core.discard import DiscardScope
from src.core.exceptions import (
    GitError,
    MergeConflictError,
    RebaseConflictError,
    RepositoryNotFoundError,
    StashSaveError,
)
from src.core.models import BranchAttribution, FileStatus, RemoteInfo
from src.core.partial_patch import SelectionSnapshot
from src.core.patch_apply import PatchCheck
from src.core.patch_series import SeriesPlan
from src.core.rebase_plan import RebasePlan
from src.core.remote.target import SshTarget
from src.core.remote_targets import RemoteTargets, remote_targets
from src.core.repository import RepositoryManager
from src.core.reviewed_stash import StashReview, review_stash
from src.core.worktree_operations import common_worktree_lock
from src.core.worktree_status import (
    read_branch_worktrees,
    read_conflict_state,
    read_other_worktree_changes,
    read_worktree_status,
)
from src.utils.async_worker import AsyncWorker
from src.utils.config import (
    default_config_path,
    load_author_signature,
    load_config,
    load_push_timeout,
    save_ssh_key_paths,
)
from src.utils.debug_mode import debug_print
from src.utils.image_preview import ImageDiff, ImagePreview, decode_image
from src.utils.latest_worker import LatestWorker
from src.viewmodels.bisect_commands import BisectCommand
from src.viewmodels.bisect_viewmodel import BisectViewModel
from src.viewmodels.branch_panel_viewmodel import BranchPanelViewModel
from src.viewmodels.commands import (
    AbortRebaseCommand,
    AmendCommitCommand,
    ApplyPatchCommand,
    CommandProcessor,
    CommitCommand,
    ContinueRebaseCommand,
    DiscardSelectionCommand,
    FetchCommand,
    GitCommand,
    InteractiveRebaseCommand,
    PatchSeriesCommand,
    PreparePullCommand,
    PublishBranchCommand,
    PullCommand,
    PushCommand,
    StageSelectionCommand,
    StashAllCommand,
    UnstageSelectionCommand,
)
from src.viewmodels.commit_hooks_viewmodel import CommitHooksViewModel
from src.viewmodels.commit_panel_viewmodel import AmendRequest, CommitPanelViewModel
from src.viewmodels.conflict_editor_viewmodel import ConflictEditorViewModel
from src.viewmodels.diff_preferences_viewmodel import DiffPreferencesViewModel
from src.viewmodels.file_history_viewmodel import FileHistoryViewModel
from src.viewmodels.graph_viewmodel import GraphViewModel
from src.viewmodels.image_diff_viewmodel import load_file_image_diff
from src.viewmodels.interactive_rebase_viewmodel import InteractiveRebaseViewModel
from src.viewmodels.patch_viewmodel import PatchViewModel
from src.viewmodels.reflog_commands import RecoverBranchCommand
from src.viewmodels.reflog_viewmodel import ReflogViewModel
from src.viewmodels.remote_clone_command import RemoteCloneCommand
from src.viewmodels.remote_repository_viewmodel import RemoteRepositoryViewModel
from src.viewmodels.submodule_commands import SubmoduleCommand
from src.viewmodels.submodule_viewmodel import SubmoduleViewModel
from src.viewmodels.worktree_commands import WorktreeCommand
from src.viewmodels.worktree_viewmodel import WorktreeViewModel

if TYPE_CHECKING:
    from src.core.operations import PullPreview

_ReviewedCommand = (
    InteractiveRebaseCommand | ApplyPatchCommand | PatchSeriesCommand
    | BisectCommand | SubmoduleCommand
)
_HIDDEN_WORKTREE_INTERVAL_MS = 15_000


def _require_exact_diff(method):
    """Block line, file and batch actions while whitespace edits are hidden."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        if self._session_disposed:
            return None
        if self._is_busy:
            self.error_occurred.emit("Another operation is in progress.")
            return None
        if self._command_processor.bisect_in_progress(self._repo_manager):
            self.error_occurred.emit("Finish or reset the active bisect first.")
            return None
        if self.diff_preferences.wip_filtered:
            self.error_occurred.emit("Show whitespace changes before staging or discarding.")
            return None
        return method(self, *args, **kwargs)

    return wrapper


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


def _guard_mutation(method):
    """Reject the verb with an ``error_occurred`` emission while async busy.

    R2.3 (H7/H8) — every mutating verb must refuse to run while a
    long-running async worker is in flight on the same VM.  Wrapping
    the verb with this decorator keeps the busy-guard check in one
    place instead of being copy-pasted at the top of each call site
    (and silently missed by new verbs).

    The decorator short-circuits the call by emitting
    :attr:`MainViewModel.error_occurred` and returning early; the
    wrapped method is **not** invoked at all.  ``undo`` / ``redo``
    historically had their own inline checks; both are also routed
    through this decorator now (R2.3 refactor).
    """
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        if self._session_disposed:
            return None
        if self._is_busy:
            self.error_occurred.emit(
                "Another operation is in progress — wait until it completes.",
            )
            self._log("busy", f"{method.__name__} rejected: another op in progress", level="warn")
            return None
        if self._command_processor.bisect_in_progress(self._repo_manager):
            self.error_occurred.emit("Finish or reset the active bisect first.")
            return None
        if not self._commit_panel_view_model.file_editor.finish_editing():
            return None
        return method(self, *args, **kwargs)

    return wrapper


@dataclass(frozen=True)
class DiscardRequest:
    """Scope shown to the user before entering a nested confirmation event loop."""

    generation: int
    repository: str
    branch: str
    head: str
    all_tracked: bool
    paths: tuple[str, ...]
    staged: tuple[str, ...]
    untracked: tuple[str, ...]
    scope: DiscardScope
    # Changes outside the selection invalidate Stash All only.
    stash: StashReview | None = field(default=None, compare=False)
    stash_error: str = field(default="", compare=False)


@dataclass(frozen=True)
class PublicationRequest:
    generation: int
    source: PublicationSource

    def validation_error(self, remote: str, branch: str) -> str:
        try:
            validate_publication(self.source, remote, branch)
        except GitError as exc:
            return str(exc)
        return ""


class MainViewModel(QObject):
    """Top-level ViewModel: owns the repository, processor, and child VMs."""

    repository_changed = Signal(object)  # str | None
    local_cloned = Signal(str)  # open a separate session for this checkout
    remote_cloned = Signal(object, str)  # SshTarget, directory on that server
    error_occurred = Signal(str)
    conflict_state_changed = Signal(object)  # dict
    busy_changed = Signal(bool)
    log_message = Signal(str)  # human-readable timestamped log line
    recently_created_changed = Signal(object)  # set[str] — branches newly created in this session
    selection_changed = Signal(object)  # str | None — currently selected SHA, or WIP_SHA, or None
    open_worktree_requested = Signal(str)  # worktree path to open in a repository tab
    publication_requested = Signal(object)  # PublicationRequest
    pull_preview_ready = Signal(object)  # PullPreview
    branch_published = Signal(str)
    ssh_sync_finished = Signal(str)
    # Commit-detail loading (right panel). The payload is the requested
    # SHA, the ``CommitInfo`` (or ``None`` when unknown) and the list of
    # ``FileChange``. Results may arrive synchronously (cache hit /
    # ``async_enabled=False``) or from a worker — the consumer must
    # re-check that the SHA is still the displayed one before applying.
    commit_detail_ready = Signal(str, object, object)
    # Per-file diff for the commit-detail panel:
    # (sha, path, text, context_lines). ``context_lines`` distinguishes
    # the changes-only variant from the full-document one.
    commit_file_diff_ready = Signal(str, str, str, int)
    file_image_ready = Signal(str, object, str)  # path, ImagePreview | None, error
    image_diff_ready = Signal(str, object, str)  # path, ImageDiff | None, request error
    # Lightweight background *reads* (commit detail, per-file diff).
    # Unlike ``busy_changed`` this does NOT engage the mutation guard —
    # it only drives the status-bar spinner so the user sees that a
    # load is in flight while the UI stays responsive.
    activity_changed = Signal(bool)
    file_history_requested = Signal()

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        async_enabled: bool = False,
        merge_async_threshold: int | None = None,
        auto_fetch_enabled: bool | None = None,
        auto_fetch_interval_ms: int | None = None,
        config_path: Path | str | None = None,
    ) -> None:
        super().__init__(parent)
        self._session_bound = False
        self._session_disposed = False
        self._config_path = Path(config_path) if config_path is not None else None
        config = load_config(self._config_path or default_config_path())
        self.remote = RemoteRepositoryViewModel(
            config, self, config_path=self._config_path or default_config_path(),
        )
        self.remote.error_occurred.connect(self.error_occurred)
        self.remote.conflict_state_changed.connect(self.conflict_state_changed)
        self.remote.command_requested.connect(self._run_ssh_command)
        if merge_async_threshold is None:
            merge_async_threshold = config["merge_async_threshold"]
        if auto_fetch_enabled is None:
            auto_fetch_enabled = config["auto_fetch_enabled"]
        if auto_fetch_interval_ms is None:
            auto_fetch_interval_ms = config["auto_fetch_interval_ms"]
        self._repo_manager: RepositoryManager | None = None
        self.commit_hooks = CommitHooksViewModel(self)
        self._command_processor = CommandProcessor(
            self, max_undo=config["command_processor_history_size"],
        )
        # Forward command failures (undo/redo/execute-after-failure
        # retries) to the user-visible error channel.  Without this the
        # processor's ``error_occurred`` went nowhere and a failed undo
        # looked successful in the log (review finding 12).
        self._command_processor.error_occurred.connect(self._on_command_processor_error)
        self._graph_view_model = GraphViewModel(
            None, self, async_enabled=async_enabled, history_limit=config["graph_history_limit"],
        )
        self._graph_view_model.graph_updated.connect(self._on_worktree_graph_updated)
        self._graph_view_model.commit_revealed.connect(self.set_selected_commit)
        self._commit_panel_view_model = CommitPanelViewModel(
            self, config_path=self._config_path, async_enabled=async_enabled,
            command_processor=self._command_processor,
        )
        self.busy_changed.connect(self._commit_panel_view_model.set_editor_busy)
        self.busy_changed.connect(self._commit_panel_view_model.invalidate_generation)
        self._branch_panel_view_model = BranchPanelViewModel(self, config_path=self._config_path)
        self.diff_preferences = DiffPreferencesViewModel(config if self._config_path else {}, self)
        self.file_history = FileHistoryViewModel(self, config=config, async_enabled=async_enabled)
        self.file_history.error_occurred.connect(self.error_occurred)
        self.file_history.commit_requested.connect(self.reveal_file_history_commit)
        self.busy_changed.connect(self.file_history.set_navigation_busy)
        # ``None`` means "no conflict in progress". When a dict is
        # present it carries the operation context (see class docstring).
        self._conflict_state: dict | None = None
        self._conflict_editors: dict[str, ConflictEditorViewModel] = {}
        self._is_busy: bool = False
        # Keep strong references to active :class:`AsyncWorker` objects so
        # they are not garbage collected while the worker thread is running.
        # Removed in :meth:`_on_async_finished`.
        self._active_workers: set[object] = set()
        self._mutation_worker: AsyncWorker | None = None
        self._pending_pull: PullPreview | None = None
        self.checkout_activity = ""
        self.active_remote_operation: str | None = None
        self._history_busy = False
        self._repo_load_worker: AsyncWorker | None = None
        self._continue_after_repo_load: Callable[[], None] | None = None
        # Sequential mutation queue (review finding 10): every
        # *mutating* background operation (push / pull / fetch / merge /
        # rebase / clone / async redo) is started on this pool, which
        # runs at most one worker at a time.  Read-only workers
        # (repository data load, commit details, file diffs) keep using
        # the global pool so reads never queue behind a slow push.
        self._mutation_pool = QThreadPool(self)
        self._mutation_pool.setMaxThreadCount(1)
        # Generation token — bumped on every :meth:`set_repository` so
        # async workers started under the previous repo deliver their
        # result into a VM that no longer holds the right state (R2.2
        # C7).  Stale results are dropped silently in ``_on_result``.
        self._async_generation: int = 0
        self._image_request_id = 0
        self._image_diff_enabled = False
        self._image_diff_loader = LatestWorker(self)
        self._image_diff_loader.finished.connect(self._on_image_diff_loaded)
        self._image_diff_loader.failed.connect(self._on_image_diff_failed)
        self._image_diff_loader.busy_changed.connect(self._on_commit_diff_busy)
        self.selection_changed.connect(self.cancel_file_image)
        self._commit_panel_view_model.selected_file_changed.connect(self.cancel_file_image)
        self._commit_panel_view_model.image_requested.connect(
            lambda path, staged: self.request_file_image(path, staged=staged),
        )
        # ``async_enabled`` lets tests run the VM in pure-sync mode by
        # passing ``async_enabled=False`` in the constructor. In
        # production ``MainWindow`` constructs the VM with the default
        # ``async_enabled=True`` so rebase and large merges run on a
        # background thread per the hard rule in DEVELOPMENT_RULES.md
        # section 3.
        self._async_enabled: bool = async_enabled
        self.bisect_mutating = False
        self.bisect = BisectViewModel(self, async_enabled=async_enabled)
        self.patch_mutating = False
        self.patches = PatchViewModel(self, async_enabled=async_enabled)
        self.interactive_rebase_mutating = False
        self.interactive_rebase = InteractiveRebaseViewModel(
            self, count=config["interactive_rebase_count"], async_enabled=async_enabled,
        )
        self.reflog = ReflogViewModel(
            self, page_size=config["reflog_page_size"], async_enabled=async_enabled,
        )
        self.worktrees = WorktreeViewModel(self, async_enabled=async_enabled)
        self.worktrees.opening_changed.connect(self._update_worker_busy)
        self._graph_view_model.graph_updated.connect(self.worktrees.refresh_catalog)
        self.submodules = SubmoduleViewModel(self, async_enabled=async_enabled)
        self._graph_view_model.graph_updated.connect(self.submodules.refresh_catalog)
        self._merge_async_threshold: int = merge_async_threshold

        # Timer preferences come from the same configuration as the other VMs.
        # Explicit constructor arguments still take precedence for callers/tests.
        self._auto_fetch_enabled: bool = auto_fetch_enabled
        self._auto_fetch_interval_ms: int = 60_000
        self._auto_fetch_timer = QTimer(self)
        self._auto_fetch_timer.setSingleShot(False)
        self._auto_fetch_timer.timeout.connect(self._on_auto_fetch_tick)
        self.set_auto_fetch_interval_ms(auto_fetch_interval_ms)

        self._worktree_refresh_timer = QTimer(self)
        self._worktree_refresh_timer.setInterval(config["worktree_refresh_interval_ms"])
        self._worktree_refresh_timer.timeout.connect(self.refresh_worktree)
        self._visible_worktree_interval_ms: int | None = None
        self._worktree_refresh_worker: AsyncWorker | None = None
        self._worktree_refresh_revision = 0
        self._worktree_selected_version = None
        self._worktree_line_stats_version = None
        self._worktree_refresh_error = ""
        self._refresh_pending = False
        self._commit_panel_view_model.file_changes_changed.connect(
            self._invalidate_worktree_refresh,
        )
        self.busy_changed.connect(self._on_refresh_busy_changed)

        # Forward errors from child VMs so the UI has a single place
        # to listen (e.g. the status bar).
        self._graph_view_model.error_occurred.connect(self.error_occurred)
        self._commit_panel_view_model.error_occurred.connect(self.error_occurred)
        self._commit_panel_view_model.amend_loading_changed.connect(self._on_commit_diff_busy)
        self._branch_panel_view_model.error_occurred.connect(self.error_occurred)
        # Infinite-scroll page loads drive the same status-bar spinner
        # as repository switches.
        self._graph_view_model.history_loading_changed.connect(
            self._on_history_loading_changed,
        )

        # ``selected_commit_sha`` drives the right panel. ``None`` means
        # the panel is hidden; ``WIP_SHA`` means the WIP / commit-input
        # view; any other value means the commit-detail view.
        self._selected_commit_sha: str | None = None

        # Branches created in this session — used by the graph widget to
        # keep the just-created branch visually secondary when several
        # branches share a commit (the user asked for the *source*
        # branch to keep the prominent chip). Cleared on every
        # ``set_repository`` and refreshed via
        # :attr:`recently_created_changed` so widgets can re-pull it.
        self._recently_created_branches: set[str] = set()
        # Memoized ``branch_of_commit`` answers — the git subprocesses
        # behind one lookup add up to ~0.7 s on a large repo, so repeat
        # clicks on the same commit must not re-run them.  Cleared on
        # every repository change.
        self._branch_of_commit_cache: dict[str, BranchAttribution | None] = {}
        # LRU caches for the right panel's commit-detail loads. One
        # uncached click on a large repo costs ~0.6 s of git subprocesses
        # (branch attribution) plus up to seconds for a big tree diff,
        # so repeat views of the same commit / file must be served from
        # memory. Cleared on every repository change.
        self._commit_detail_cache: OrderedDict[
            str, tuple[object, list, BranchAttribution | None]
        ] = OrderedDict()
        self._commit_diff_cache: OrderedDict[tuple[str, str, int], str] = OrderedDict()
        self._commit_diff_loader = LatestWorker(self)
        self._commit_diff_loader.finished.connect(self._on_commit_diff_loaded)
        self._commit_diff_loader.failed.connect(self._on_commit_diff_failed)
        self._commit_diff_loader.busy_changed.connect(self._on_commit_diff_busy)
        # Reference count of in-flight lightweight background reads;
        # drives ``activity_changed`` (spinner only, no mutation guard).
        self._activity_count: int = 0

        # Release libgit2's cached pack mappings whenever GUI work settles.
        # Worker tasks own separate managers and release theirs in close().
        # Connecting a QObject slot also disconnects it when this VM is deleted.
        dispatcher = QAbstractEventDispatcher.instance(self.thread())
        if dispatcher is not None:
            dispatcher.aboutToBlock.connect(self.release_repository_handles)

    def bind_to_session(self) -> None:
        """Route new checkouts to separate tabs without replacing this VM's history."""
        if self._session_bound:
            raise ValueError("This repository VM already belongs to a session.")
        self._session_bound = True

    @property
    def can_dispose_session(self) -> bool:
        """A reader may finish in the background. A write retains its owning tab."""
        return not (
            self._mutation_worker is not None or self.checkout_activity
            or self.commit_hooks.active or self.patches.saving or self.patch_mutating
            or self.interactive_rebase_mutating or self.bisect_mutating
            or self.submodules.mutating or self.worktrees.mutating or self.reflog.mutating
            or self._commit_panel_view_model.file_editor.dirty
        )

    def dispose_session(self) -> None:
        """Invalidate this tab's asynchronous results without waiting on the shared pool."""
        if self._session_disposed:
            return
        if not self.can_dispose_session:
            raise RuntimeError("The repository session still has an active write or edit.")
        self._session_disposed = True
        # Unbinding must not close a second tab or publish obsolete state to an
        # already-reused page. Worker completion signals originate on separate
        # senders, so the existing per-worker cleanup slots still run.
        self.blockSignals(True)
        for child in self.findChildren(QObject):
            if not isinstance(child, LatestWorker):
                child.blockSignals(True)
        self.set_auto_fetch_enabled(False)
        self.stop_worktree_refresh()
        self._commit_panel_view_model.invalidate_generation()
        self.worktrees.close()
        self.submodules.close()
        self.reflog.close()
        self.interactive_rebase.close()
        self.patches.close()
        # The regular unbind invalidates generations, stops remote reads,
        # clears history and selections, and releases libgit2 pack mappings.
        self.set_repository(None, force=True)
        for worker in self.findChildren(LatestWorker):
            worker.invalidate()
        self._is_busy = False

    def session_workers_running(self) -> bool:
        """Include invalidated requests whose last queued signal is still pending."""
        return bool(
            self._active_workers or self._worktree_refresh_worker is not None
            or self._mutation_pool.activeThreadCount()
            or self._graph_view_model._load_more_worker is not None
            or self._commit_panel_view_model.is_generating
            or any(worker.has_workers for worker in self.findChildren(LatestWorker))
        )

    @Slot()
    def release_repository_handles(self) -> None:
        """Let external Git tools replace pack files while the client is idle."""
        if self._repo_manager is not None:
            try:
                self._repo_manager.release_handles()
            except GitError as exc:
                self.error_occurred.emit(str(exc))

    # ----- destructive-action confirmation ------------------------------

    def _confirm_destructive(
        self,
        title: str,
        message: str,
        *,
        default_no: bool = True,
        parent: object | None = None,
    ) -> bool:
        """Show a Yes/No confirmation dialog for a destructive action.

        ``default_no=True`` (the default) makes the *No* button the
        default so an accidental Enter / Return does not destroy data.
        Returns ``True`` iff the user explicitly clicked Yes.

        ``parent`` is forwarded to ``QMessageBox.question``; it may be
        ``None`` in tests where no widget is available.
        """
        # Local import keeps the module importable in environments where
        # QtWidgets is not (yet) loaded — see core/commands doctests.
        from PySide6.QtWidgets import QMessageBox

        flags = QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        default = (
            QMessageBox.StandardButton.No if default_no else QMessageBox.StandardButton.Yes
        )
        button = QMessageBox.question(parent, title, message, flags, default)
        return button == QMessageBox.StandardButton.Yes

    # ----- child ViewModels / processor (read-only accessors) ---------

    def command_processor(self) -> CommandProcessor:
        """Return the shared :class:`CommandProcessor` driving Undo/Redo."""
        return self._command_processor

    def graph_view_model(self) -> GraphViewModel:
        return self._graph_view_model

    def commit_panel_view_model(self) -> CommitPanelViewModel:
        return self._commit_panel_view_model

    def branch_panel_view_model(self) -> BranchPanelViewModel:
        return self._branch_panel_view_model

    def repository_manager(self) -> RepositoryManager | None:
        """Return the currently bound :class:`RepositoryManager`, or ``None``."""
        return self._repo_manager

    def local_branch_exists(self, name: str) -> bool:
        """Return ``True`` if a local branch named ``name`` exists in the open repo."""
        mgr = self._repo_manager
        if mgr is None or not mgr.is_open:
            return False
        return any(b.name == name and not b.is_remote for b in mgr.branches)

    def recently_created_branches(self) -> set[str]:
        """Snapshot of branches created in this session (since last repo change).

        The graph widget uses this set to rank branches that share a
        commit: a branch in this set is treated as "newly created"
        and gets a lower priority for the prominent chip — matching
        the source-branch-first UX requirement.
        """
        return set(self._recently_created_branches)

    # ----- repository binding -----------------------------------------

    def open_repository(self, path: str) -> None:
        """Open the repository at ``path`` and rewire all child ViewModels.

        Domain errors from :class:`RepositoryManager` (``RepositoryNotFoundError``,
        :class:`GitError`) are forwarded to :attr:`error_occurred`; the
        state of the ViewModel is left unchanged on failure.
        """
        if self._session_disposed:
            return
        if self._session_bound:
            self.open_worktree_requested.emit(path)
            return
        self._log("repo", f"Opening repository at {path}")
        manager = RepositoryManager()
        try:
            manager.open(path)
        except (RepositoryNotFoundError, GitError) as exc:
            self.error_occurred.emit(str(exc))
            self._log("repo", f"Open repository {path} failed: {exc}", level="error")
            return
        self.set_repository(manager)
        self._log("repo", f"Repository opened: {path}")

    def close_repository(self) -> None:
        """Close the currently open repository (if any)."""
        self._log("repo", "Closing repository")
        self.set_repository(None)

    def set_repository(
        self,
        manager: RepositoryManager | None,
        *,
        refresh: bool = True,
        force: bool = False,
    ) -> None:
        """Bind a new :class:`RepositoryManager` (or ``None`` to clear).

        The undo/redo stacks are always cleared on a repository change:
        a leftover command from a different repo would have a stale
        ``RepositoryManager`` reference and could corrupt the new repo
        if undone. Any in-progress conflict state is also cleared — it
        would otherwise refer to the old repo's paths.

        The right-panel selection is also cleared: the previously
        selected SHA refers to a commit that may not exist in the new
        repo, and ``WIP_SHA`` no longer makes sense once the WIP
        changes.

        The auto-fetch timer is started when a repository is opened
        (and the user has auto-fetch enabled in the config) and
        stopped when the repository is closed.

        Pass ``refresh=False`` to defer the heavy graph / status /
        branch enumeration. The caller must then invoke
        :meth:`load_repository_data` to populate the panels on a
        background thread.  The default ``refresh=True`` preserves
        the existing synchronous behaviour used by tests — the graph,
        commit panel and branch panel are fully populated before the
        method returns.

        When a long-running async worker is already in flight
        (``self._is_busy``) and the caller asks for a *different*
        repository, the call is refused with an error so the
        running worker's result cannot bleed into the wrong VM
        (R2.2 M8).  Pass ``force=True`` to bypass the guard — this
        is what ``clone_repository``'s success handler uses after
        the worker has already finished, and what tests use when
        they swap repositories out of band.

        An accepted binding invalidates older results. A refused switch
        leaves the active command and its pending Undo snapshot intact.
        Rebinding the same path also clears history, so it must wait
        for an active mutation to finish.
        """
        if self._session_disposed and manager is not None:
            return
        if not self._commit_panel_view_model.file_editor.finish_editing():
            return
        current_path = (
            self._repo_manager.path if self._repo_manager is not None else None
        )
        new_path = manager.path if manager is not None else None
        if (
            not force
            and self._is_busy
            and (self._mutation_worker is not None
                 or (current_path is not None and new_path != current_path))
        ):
            msg = "Another operation is in progress — wait until it completes."
            self.error_occurred.emit(msg)
            self._log("repo", f"set_repository({new_path}) refused: busy", level="warn")
            return

        self._async_generation += 1
        self.remote.deactivate()
        self._pending_pull = None
        self.diff_preferences.set_wip_filtered(False)
        self._continue_after_repo_load = None
        self.stop_worktree_refresh()
        self._worktree_selected_version = None
        self._worktree_line_stats_version = None
        self._worktree_refresh_error = ""
        self.release_repository_handles()
        self._repo_manager = manager
        self.commit_hooks.set_workdir(
            manager.storage.workdir if manager and manager.is_open else None,
            load_config(self._config_path) if self._config_path else self.commit_hooks.settings,
        )
        self.file_history.reset()
        self._command_processor.set_repository(manager)
        self._command_processor.clear()
        self.bisect.close()
        self._apply_bisect_session(None, "")
        self._clear_conflict_state()
        self._update_auto_fetch_timer()
        # A new repository means a brand new history — forget the
        # previous run's "newly created" set so the chip-priority
        # logic doesn't carry stale state across repositories.
        self._recently_created_branches = set()
        self.recently_created_changed.emit(set(self._recently_created_branches))
        self._branch_of_commit_cache.clear()
        self._commit_detail_cache.clear()
        self._commit_diff_loader.invalidate()
        self._commit_diff_cache.clear()
        self.cancel_file_image()
        if self._activity_count:
            self._activity_count = 0
            self.activity_changed.emit(False)
        if self._selected_commit_sha is not None:
            self._selected_commit_sha = None
            self.selection_changed.emit(None)

        if manager is None:
            self._graph_view_model.set_repository(None)
            self._commit_panel_view_model.set_repository(None)
            self._branch_panel_view_model.set_repository(None)
            self.repository_changed.emit(None)
            return

        if refresh:
            self._graph_view_model.set_repository(manager)
            self._commit_panel_view_model.set_repository(manager)
            self._branch_panel_view_model.set_repository(manager)
        else:
            self._graph_view_model.set_repository(manager, refresh=False)
            self._commit_panel_view_model.set_repository(manager, refresh=False)
            self._branch_panel_view_model.set_repository(manager, refresh=False)

        self.repository_changed.emit(manager.path)
        # A deferred open restores the journal in the repository loader.
        self._restore_in_progress_operation(read_bisect=refresh or not self._async_enabled)
        if self._async_enabled and manager.is_open and not manager.is_bare:
            self._worktree_refresh_timer.start()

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
        import time as _time
        if self._repo_manager is None or not self._repo_manager.is_open:
            return
        if not self._async_enabled:
            debug_print("[worker] async disabled, running sync...")
            _t0 = _time.monotonic()
            self._graph_view_model.refresh_graph()
            debug_print(f"[worker] sync refresh_graph took {_time.monotonic() - _t0:.2f}s")
            self._commit_panel_view_model.refresh_status()
            debug_print(f"[worker] sync refresh_status took {_time.monotonic() - _t0:.2f}s")
            self._branch_panel_view_model.refresh()
            self._restore_in_progress_operation()
            debug_print(f"[worker] sync refresh took {_time.monotonic() - _t0:.2f}s")
            return
        if self._is_busy:
            return

        repo_path = self._repo_manager.path
        if repo_path is None:
            return

        # Capture on the main thread: the worker must not touch the
        # GraphViewModel, and the infinite-scroll window the user grew
        # via ``load_more_commits`` must survive background reloads
        # (otherwise every async refresh silently reverts the graph
        # to the default 500-row page).
        history_limit = self._graph_view_model.history_limit
        navigation_tip = self._graph_view_model.navigation_tip

        # Capture the generation token at dispatch time — if the user
        # swaps repositories while the worker runs, the result will be
        # stale and dropped in :meth:`_on_result` (R2.2 C7).
        generation = self._async_generation

        debug_print(f"[worker] load_repository_data: starting worker for {repo_path}")
        load_succeeded = False

        def _work(
            repo_path: str = repo_path,
            history_limit: int = history_limit,
        ) -> dict | None:
            """Open a worker-owned RepositoryManager, read all data,
            and return a result dict.  The worker's pygit2.Repository is
            never accessed from the main thread, avoiding libgit2's
            thread-safety issues."""
            import time as _wt
            debug_print(f"[worker::bg] _work started, opening repo: {repo_path}")
            _t0 = _wt.monotonic()
            worker_repo = RepositoryManager()
            worker_repo.open(repo_path)
            debug_print(f"[worker::bg] open took {_wt.monotonic() - _t0:.2f}s")
            try:
                file_changes, staged, raw_status = (
                    CommitPanelViewModel._compute_status_data(worker_repo)
                )
                debug_print("[worker::bg] _compute_graph...")
                _t1 = _wt.monotonic()
                rows, err = GraphViewModel._compute_graph(
                    worker_repo, history_limit=history_limit, raw_status=raw_status,
                    navigation_tip=navigation_tip,
                )
                _elapsed = _wt.monotonic() - _t1
                _nrows = len(rows) if rows else 0
                debug_print(f"[worker::bg] _compute_graph took {_elapsed:.2f}s, rows={_nrows}")
                if err is not None:
                    return {"error": err}
                # The infinite scroll and the "showing N of M" label
                # read ``truncated_count``; the sync path computes it
                # in ``refresh_graph`` but this worker bypasses that
                # method, so do it here (a full-DAG walk is cheap next
                # to ``_compute_graph`` and happens off the UI thread).
                try:
                    total = worker_repo.count_all_history()
                    truncated_count = (
                        total - history_limit if total > history_limit else 0
                    )
                except (GitError, pygit2.GitError, OSError):
                    truncated_count = 0
                debug_print("[worker::bg] _compute_branch_data...")
                _t3 = _wt.monotonic()
                branch_data = (
                    BranchPanelViewModel._compute_branch_data(worker_repo)
                )
                conflict_state = read_conflict_state(worker_repo)
                bisect_session = _read_bisect_session(worker_repo)
                _elapsed3 = _wt.monotonic() - _t3
                _nbranches = len(branch_data.get("local_branches", []))
                debug_print(
                    f"[worker::bg] _compute_branch_data took {_elapsed3:.2f}s, "
                    f"branches={_nbranches}"
                )
                debug_print(f"[worker::bg] total work time: {_wt.monotonic() - _t0:.2f}s")
            finally:
                worker_repo.close()
                debug_print(f"[worker::bg] worker_repo closed, total: {_wt.monotonic() - _t0:.2f}s")
            return {
                "rows": rows,
                "truncated_count": truncated_count,
                "file_changes": file_changes,
                "staged": staged,
                "raw_status": raw_status,
                "branch_data": branch_data,
                "conflict_state": conflict_state,
                "bisect_session": bisect_session,
            }

        def _on_result(result: object) -> None:
            nonlocal load_succeeded
            if not isValid(self) or generation != self._async_generation:
                # Stale result — the user opened a different repo
                # while the worker was in flight.  Drop silently (R2.2
                # C7/M8).  The lifespan_finished handler still runs
                # below to release the strong reference.
                return
            debug_print("[worker::ui] _on_result called")
            data: dict = result  # type: ignore[assignment]
            error = data.get("error")
            if error is not None:
                self._on_repo_load_failed(str(error))
                return
            # Apply the pre-computed data on the main thread — signal
            # emissions happen here, not in the worker.
            debug_print("[worker::ui] applying data to VMs...")
            rows: list = data["rows"]
            file_changes: list = data["file_changes"]
            staged: set = data["staged"]
            raw_status: dict = data["raw_status"]
            branch_data: dict = data["branch_data"]

            self._graph_view_model._truncated_count = data.get("truncated_count", 0)
            self._graph_view_model.graph_updated.emit(rows)
            self._commit_panel_view_model.apply_status_data(
                file_changes, staged, raw_status,
            )
            self._commit_panel_view_model.recompute_selected_diff()
            self._branch_panel_view_model._apply_branch_data(branch_data)
            self._apply_conflict_state(data["conflict_state"])
            self._apply_bisect_session(*data["bisect_session"])
            load_succeeded = True
            debug_print("[worker::ui] data applied, calling _on_repo_load_finished")
            self._on_repo_load_finished()

        def _on_failure(exc: object) -> None:
            if not isValid(self) or generation != self._async_generation:
                # Stale failure — same logic as ``_on_result``.
                return
            self._on_repo_load_failed(str(exc))

        worker = AsyncWorker(_work)
        worker.signals.finished.connect(_on_result)
        worker.signals.failed.connect(_on_failure)
        self._active_workers.add(worker)
        self._repo_load_worker = worker

        def _on_load_stopped() -> None:
            if not isValid(self):
                self._active_workers.discard(worker)
                return
            pending_continue = None
            if self._repo_load_worker is worker:
                self._repo_load_worker = None
                pending_continue = self._continue_after_repo_load
                self._continue_after_repo_load = None
            self._on_async_finished(worker)
            if load_succeeded and generation == self._async_generation and pending_continue:
                pending_continue()

        worker.signals.lifespan_finished.connect(_on_load_stopped)
        self._is_busy = True
        self.busy_changed.emit(True)
        debug_print("[worker] dispatching to thread pool...")
        QThreadPool.globalInstance().start(worker)
        debug_print("[worker] dispatched")

    # ----- verb commands ----------------------------------------------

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
        self._is_busy = self._history_busy or self.worktrees.opening or bool(self._active_workers)
        self.busy_changed.emit(self._is_busy)

    @_guard_mutation
    def commit_changes(self, message: str) -> None:
        """Create a new commit on ``HEAD`` via :class:`CommitCommand`.

        On success the graph and commit panel are refreshed, the
        commit message is cleared, and the new commit is auto-selected
        so the right panel switches from the commit-input view to the
        commit-detail view of the freshly-created commit.

        On failure the error is surfaced via :attr:`error_occurred` and
        the undo stack is unchanged (the failed command is never
        pushed). The selection is left untouched.

        The author signature is taken from the app config (or from
        ``git config --global`` when ``use_default_git_credentials`` is
        ``True``).
        """
        if self.remote.tab:
            self.remote.commit_changes(message)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("commit", "Commit failed: no repository open", level="error")
            return
        if self._commit_panel_view_model.amend_preview is not None:
            self.error_occurred.emit("Review the amend first, or turn Amend off.")
            return
        self._log("commit", f"Committing staged changes — message: {message[:80]}")
        config = load_config(self._config_path or default_config_path())
        author = load_author_signature(config)
        hooks = self.commit_hooks.prepare(
            config if self._config_path else self.commit_hooks.settings,
        )
        command = CommitCommand(self._repo_manager, message, author=author, hooks=hooks)

        def committed() -> None:
            if command.hook_result:
                self.commit_hooks.complete(command.hook_result)
            self._commit_panel_view_model.clear_commit_input()
            self._refresh_all_views()
            result = command.hook_result
            self.set_selected_commit(result.sha if result else self._repo_manager.head_info()[0])
            self._log("commit", "Commit succeeded")

        if hooks or self._repo_manager.cli:
            self._execute_wip_command(command, committed, "commit")
            return
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("commit", f"Commit failed: {exc}", level="error")
            return
        committed()

    @_guard_mutation
    def amend_commit(self, request: AmendRequest) -> None:
        """Only apply the exact preview confirmed by the user, including the message."""
        panel = self._commit_panel_view_model
        if (
            self._repo_manager is None or not self._repo_manager.is_open
            or panel.amend_preview is not request.preview or panel.amend_loading
            or panel.is_generating or panel.amend_message() != request.message
        ):
            self.error_occurred.emit("Amend details changed. Review them again.")
            return
        config = load_config(self._config_path or default_config_path())
        command = AmendCommitCommand(
            self._repo_manager, request.message, request.preview,
            committer=load_author_signature(config),
            hooks=self.commit_hooks.prepare(
                config if self._config_path else self.commit_hooks.settings,
            ),
        )

        def amended() -> None:
            if command.hook_result:
                self.commit_hooks.complete(command.hook_result)
            panel.cancel_amend()
            panel.select_file(None)
            self._refresh_all_views()
            self.set_selected_commit(command.new_sha)

        self._execute_wip_command(command, amended, "amend")

    def _execute_wip_command(
        self, command: GitCommand, on_success: Callable[[], None], tag: str,
    ) -> None:
        if self._async_enabled:
            self._run_async(command, on_success, log_tag=tag)
            return
        if isinstance(command, CommitCommand | AmendCommitCommand) and command.hooks:
            self.commit_hooks.start(command.hooks, amend=isinstance(command, AmendCommitCommand))
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            if self.commit_hooks.active:
                self._commit_hook_failed(exc, tag)
                return
            self.error_occurred.emit(str(exc))
            self._log(tag, str(exc), level="error")
            return
        on_success()
        self._log(tag, command.name)

    def _commit_hook_failed(self, error: object, tag: str) -> None:
        # A rejected or interrupted hook can edit both the real index and
        # worktree. Keep both drafts, including the pending Amend review.
        message = self.commit_hooks.fail(error)
        self._refresh_all_views()
        self._commit_panel_view_model.recompute_selected_diff()
        self._log(tag, message, level="error")
        self.error_occurred.emit(message)

    def generate_commit_message(self) -> None:
        """Generate a draft from staged changes without mutating Git or its command history."""
        if self._is_busy:
            self.error_occurred.emit(
                "Wait for the current Git operation before generating a message.",
            )
            return
        self._commit_panel_view_model.generate_commit_message()

    @_require_exact_diff
    def stage_file(self, path: str) -> None:
        """Delegate to :meth:`CommitPanelViewModel.stage_file`."""
        if self.remote.tab:
            self.remote.stage_file(path)
            return
        self._commit_panel_view_model.stage_file(path)

    @_require_exact_diff
    def unstage_file(self, path: str) -> None:
        """Delegate to :meth:`CommitPanelViewModel.unstage_file`."""
        if self.remote.tab:
            self.remote.unstage_file(path)
            return
        self._commit_panel_view_model.unstage_file(path)

    @_require_exact_diff
    def stage_diff_line(self, path: str, line: ParsedDiffLine) -> None:
        """Stage one added or deleted row from the index-to-worktree diff."""
        if self.remote.tab:
            self.remote.apply_diff_line(line, path=path, staged=False)
            return
        panel = self._commit_panel_view_model
        if panel.selected_file() == path:
            self.stage_selection(panel.selection_snapshot, (line,))
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        from src.viewmodels.commands import StageDiffLineCommand

        try:
            self._command_processor.execute(
                StageDiffLineCommand(self._repo_manager, path, line),
            )
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("staging", f"Stage line failed: {exc}", level="error")
            return
        self._commit_panel_view_model.refresh_status()
        self._commit_panel_view_model.refresh_selected_diff()
        self._log("staging", f"Staged one line in {path}")

    @_require_exact_diff
    def unstage_diff_line(self, path: str, line: ParsedDiffLine) -> None:
        """Unstage one added or deleted row from the HEAD-to-index diff."""
        if self.remote.tab:
            self.remote.apply_diff_line(line, path=path, staged=True)
            return
        panel = self._commit_panel_view_model
        if panel.selected_file() == path:
            self.unstage_selection(panel.selection_snapshot, (line,))
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        from src.viewmodels.commands import UnstageDiffLineCommand

        try:
            self._command_processor.execute(
                UnstageDiffLineCommand(self._repo_manager, path, line),
            )
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("staging", f"Unstage line failed: {exc}", level="error")
            return
        self._commit_panel_view_model.refresh_status()
        self._commit_panel_view_model.refresh_selected_diff()
        self._log("staging", f"Unstaged one line in {path}")

    def stage_selection(
        self, snapshot: SelectionSnapshot | None, lines: tuple[ParsedDiffLine, ...],
    ) -> None:
        self._apply_selection(StageSelectionCommand, snapshot, lines)

    def unstage_selection(
        self, snapshot: SelectionSnapshot | None, lines: tuple[ParsedDiffLine, ...],
    ) -> None:
        self._apply_selection(UnstageSelectionCommand, snapshot, lines)

    def discard_selection(
        self, snapshot: SelectionSnapshot | None, lines: tuple[ParsedDiffLine, ...],
    ) -> None:
        self._apply_selection(DiscardSelectionCommand, snapshot, lines)

    @_require_exact_diff
    def _apply_selection(
        self, action: type[GitCommand], snapshot: SelectionSnapshot | None,
        lines: tuple[ParsedDiffLine, ...],
    ) -> None:
        panel = self._commit_panel_view_model
        if (
            self._repo_manager is None or not self._repo_manager.is_open
            or panel.file_editor.active or self._conflict_state is not None
            or not lines or snapshot is None or panel.selection_snapshot is not snapshot
            or panel.selected_file() != snapshot.path
            or panel.selected_file_is_staged() != (action is UnstageSelectionCommand)
        ):
            self.error_occurred.emit("Select changes in a current tracked text diff first.")
            return
        kwargs = {}
        if action is DiscardSelectionCommand:
            config = load_config(self._config_path or default_config_path())
            kwargs["max_backup_bytes"] = config["discard_file_max_backup_bytes"]
        command = action(self._repo_manager, snapshot, tuple(lines), **kwargs)

        def refresh() -> None:
            panel.refresh_status()
            panel.recompute_selected_diff()

        self._execute_wip_command(command, refresh, "selection")

    @_require_exact_diff
    def stage_all_unstaged(self) -> None:
        """Stage every currently-unstaged file in one call.

        Used by the right panel's *Stage All Changes* button. Errors
        from individual ``stage_file`` calls are routed through
        :attr:`error_occurred` (the VM's normal error path) so a
        single bad file does not abort the rest of the batch.

        R3.2 (P5): the inner ``stage_file`` calls now share a
        single trailing :meth:`refresh_status`, which keeps a 1000-
        file batch O(n) pygit2 ops instead of O(n²) (each per-file
        ``stage_file`` used to refresh the full status independently).
        """
        if self.remote.tab:
            self.remote.stage_all_unstaged()
            return
        unstaged = self._commit_panel_view_model.unstaged_paths()
        try:
            self._commit_panel_view_model.set_batch_refresh(True)
            for path in unstaged:
                self._commit_panel_view_model.stage_file(path)
        finally:
            self._commit_panel_view_model.set_batch_refresh(False)
        # Single trailing refresh — replaces the N refreshes that
        # ``stage_file`` used to emit (R3.2 P5).
        self._commit_panel_view_model.refresh_status()
        # Re-emit the selected file's diff so the preview pane tracks
        # the new staged/unstaged side once.  Without this the side
        # would remain stale until the user re-selects the file.
        self._commit_panel_view_model.recompute_selected_diff()

    @_require_exact_diff
    def unstage_all_staged(self) -> None:
        """Unstage every currently-staged file in one call.

        Used by the right panel's red *Unstage All Changes* button.
        Each file is reset via :meth:`CommitPanelViewModel.unstage_file`;
        individual errors are surfaced through :attr:`error_occurred`
        but do not abort the batch.

        R3.2 (P5): trailing refresh is hoisted out of the loop (see
        :meth:`stage_all_unstaged` for the same change).
        """
        if self.remote.tab:
            self.remote.unstage_all_staged()
            return
        staged = self._commit_panel_view_model.staged_files()
        try:
            self._commit_panel_view_model.set_batch_refresh(True)
            for path in staged:
                self._commit_panel_view_model.unstage_file(path)
        finally:
            self._commit_panel_view_model.set_batch_refresh(False)
        # Single trailing refresh — replaces the N refreshes.
        self._commit_panel_view_model.refresh_status()
        self._commit_panel_view_model.recompute_selected_diff()

    # ----- commit-graph selection (drives the right panel) ------------

    def select_commit(self, sha: str) -> None:
        """Toggle selection of ``sha`` in the commit graph.

        Re-selecting the currently-selected SHA clears the selection
        (right panel hides). Selecting a different SHA replaces the
        previous one. ``WIP_SHA`` is a valid value — it switches the
        right panel to the commit-input view.

        Emits :attr:`selection_changed` with the new selection (or
        ``None`` when toggled off).
        """
        if self._selected_commit_sha == sha:
            self.set_selected_commit(None)
            return
        self.set_selected_commit(sha)

    def set_selected_commit(self, sha: str | None) -> None:
        """Force-set the selected commit (bypasses toggle behaviour).

        Used internally after a fresh commit is created so the new
        commit becomes the selected node without first clearing it.
        """
        if sha == self._selected_commit_sha:
            return
        if not self._commit_panel_view_model.file_editor.finish_editing():
            return
        self._selected_commit_sha = sha
        self.selection_changed.emit(sha)

    def selected_commit_sha(self) -> str | None:
        """Return the currently selected commit SHA, ``WIP_SHA``, or ``None``."""
        return self._selected_commit_sha

    def request_file_history(self, path: str, sha: str = "HEAD") -> None:
        if self._repo_manager is None or not self._repo_manager.is_open:
            return
        self.file_history.open_file(self._repo_manager.path, path, sha)
        self.file_history_requested.emit()

    def reveal_file_history_commit(self, sha: str) -> None:
        if self._is_busy or not self._commit_panel_view_model.file_editor.finish_editing():
            return
        self._graph_view_model.reveal_commit(sha)

    def _on_worktree_graph_updated(self, _rows: list[dict]) -> None:
        selected = self._selected_commit_sha
        if selected and selected.startswith("WIP:"):
            if self._graph_view_model.worktree_changes(selected) is None:
                self.set_selected_commit(None)
            else:
                self.selection_changed.emit(selected)

    def open_worktree(self, node_id: str | None = None) -> None:
        """Request a repository tab for the selected sibling worktree."""
        if self._is_busy:
            self.error_occurred.emit("Another operation is in progress — wait until it completes.")
            return
        entry = self._graph_view_model.worktree_changes(node_id or self._selected_commit_sha)
        if entry is not None:
            self.worktrees.open_worktree(entry)

    def recover_reflog_branch(self, command: RecoverBranchCommand) -> None:
        """Create a new ref, leaving the current checkout and its index intact."""
        if self._is_busy or self.reflog.mutating or command._repo is not self._repo_manager:
            return
        if self._async_enabled:
            self._run_async(command, lambda: self._recovery_updated(command), log_tag="reflog")
            return
        self.reflog.mutating = True
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self._on_async_failed(command, exc, log_tag="reflog")
            return
        self._recovery_updated(command)
        self._log("reflog", command.name)

    def _recovery_updated(self, command: RecoverBranchCommand, *, undone: bool = False) -> None:
        if undone:
            self._recently_created_branches.discard(command.branch_name)
        else:
            self._recently_created_branches.add(command.branch_name)
        self.recently_created_changed.emit(set(self._recently_created_branches))
        self._graph_view_model.update_recently_created(self._recently_created_branches)
        self.reflog.command_finished(command, undone=undone)
        self.refresh_state()

    def execute_worktree_command(self, command: WorktreeCommand) -> None:
        """Run on the shared mutation queue without changing the active checkout."""
        if self._async_enabled:
            self._run_async(command, lambda: self._worktree_updated(command), log_tag="worktree")
            return
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self._on_async_failed(command, exc, log_tag="worktree")
            return
        self._worktree_updated(command)
        self._log("worktree", command.name)

    def _worktree_updated(self, command: WorktreeCommand) -> None:
        self.worktrees.command_finished(command)
        self._invalidate_worktree_refresh()
        if self._async_enabled:
            self.refresh_worktree()
        else:
            self._graph_view_model.refresh_graph()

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
                # Rebuild only when a WIP count, checkout, branch or HEAD changes.
                # Ordinary saves and idle ticks must not walk the entire history.
                if (
                    len(changes) != previous_count or other_worktrees != previous_worktrees
                    or branch_worktrees != previous_branch_worktrees
                ):
                    rows, error = GraphViewModel._compute_graph(
                        worker_manager, history_limit=history_limit,
                        other_worktrees=other_worktrees,
                        raw_status=snapshot.raw_status,
                        branch_worktrees=branch_worktrees,
                        navigation_tip=navigation_tip,
                    )
                return (
                    snapshot, changes, staged, rows, error,
                    read_conflict_state(worker_manager),
                    _read_bisect_session(worker_manager, previous_bisect),
                )
            finally:
                worker_manager.close()

        def apply(result):
            if not isValid(self) or revision != self._worktree_refresh_revision:
                return
            self._worktree_refresh_error = ""
            snapshot, changes, staged, rows, graph_error, conflict_state, bisect_session = result
            changed = snapshot.raw_status != panel._raw_status
            if changed:
                panel.apply_status_data(changes, staged, snapshot.raw_status)
            elif snapshot.line_stats_version != self._worktree_line_stats_version:
                panel.refresh_line_stats()
            self._worktree_line_stats_version = snapshot.line_stats_version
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
            if not isValid(self) or revision != self._worktree_refresh_revision:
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

    @_guard_mutation
    def undo(self) -> None:
        """Undo the most recent command; refreshes views on success.

        R2.2 M25: when a long-running async worker (push / pull /
        fetch / clone / rebase) is in flight, ``self._repo_manager``
        is the same underlying ``pygit2.Repository`` the worker is
        about to mutate.  Calling ``CommandProcessor.undo`` here
        would launch a UI-thread mutating Git op on the same
        libgit2 state, deadlocking or corrupting the index.  Reject
        the call until the worker has finished.

        R2.3 — the busy-guard is now centralised in
        :func:`_guard_mutation`; the inline check from R2.2 has
        been removed for consistency with the other verbs.
        """
        if not self._command_processor.can_undo:
            return
        command = self._command_processor.peek_undo_command()
        if self.remote.tab:
            self._run_ssh_command(command, "undo")
            return
        if isinstance(command, WorktreeCommand) and not self.worktrees.allow_history(
            command, "undo",
        ):
            return
        if self._async_enabled and self._is_async_redo_candidate(command):
            self._run_async(
                command, lambda: self._after_history_change(command, undone=True),
                history_action="undo", log_tag="undo",
            )
            return
        try:
            ok = self._command_processor.undo()
        except GitError as exc:
            self.error_occurred.emit(f"Undo failed: {exc}")
            self._log("undo", f"Undo failed: {exc}", level="error")
            return
        if not ok:
            # The processor already surfaced the concrete error through
            # its ``error_occurred`` signal (forwarded above); do not
            # log a success line for a failed undo.
            self._log("undo", "Undo failed", level="error")
            # A failed undo can still leave an unfinished operation
            # behind (e.g. a merge the abort could not roll back) —
            # resurface it in the conflict UI instead of hiding it.
            self._restore_in_progress_operation()
            return
        self._after_history_change(command, undone=True)
        self._log("undo", "Undo succeeded")

    @_guard_mutation
    def redo(self) -> None:
        """Redo the most recently undone command; refreshes views on success.

        Same busy-guard rationale as :meth:`undo` (now via
        :func:`_guard_mutation`).

        Special cases:
        - For commands that ran on the worker thread (Push, Pull, Fetch,
          AddRemote, RemoveRemote), the redo also runs via ``_run_async``
          — network re-do cannot block the UI thread.
        - For ``MergeCommand`` / ``PullCommand`` whose previous execute
          left a conflict-state, emit ``error_occurred("Resolve conflicts
          before redoing merge.")`` and skip the redo.
        """
        if not self._command_processor.can_redo:
            return
        cmd = self._command_processor.peek_redo_command()
        if self.remote.tab:
            self._run_ssh_command(cmd, "redo")
            return
        if isinstance(cmd, WorktreeCommand) and not self.worktrees.allow_history(cmd, "redo"):
            return
        # Conflict redo rejection (M6)
        if cmd is not None and getattr(cmd, "_had_conflict_in_execute", False):
            self.error_occurred.emit(
                "Resolve conflicts before redoing merge."
            )
            return
        # Network / long-running commands are redone on the sequential
        # mutation queue (review finding 10): re-running a pull or a
        # rebase must not block the UI thread.
        if (
            cmd is not None
            and self._async_enabled
            and self._is_async_redo_candidate(cmd)
        ):
            self._run_async_redo(cmd)
            return
        try:
            ok = self._command_processor.redo()
        except GitError as exc:
            self.error_occurred.emit(f"Redo failed: {exc}")
            self._log("redo", f"Redo failed: {exc}", level="error")
            return
        if not ok:
            self._log("redo", "Redo failed", level="error")
            # A failed redo typically means the re-attempted merge /
            # pull conflicted again — put the conflict back on screen
            # so the user can resolve or abort it.
            self._restore_in_progress_operation()
            return
        self._after_history_change(cmd)
        self._log("redo", "Redo succeeded")

    # ----- commit checkout (detached HEAD) ----------------------------

    def checkout_commit(self, sha: str) -> bool:
        """Switch ``HEAD`` to a specific commit (detached HEAD) via :class:`CheckoutCommitCommand`.

        Refreshes every view on success. :class:`DirtyWorkTreeError` is
        surfaced through :attr:`error_occurred`.

        Returns ``True`` on success, ``False`` on failure.
        """
        if self.remote.tab:
            self.remote.checkout_commit(sha)
            return self.remote.writing
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("checkout", f"Checkout commit {sha[:7]!r} failed: no repo", level="error")
            return False
        if self._is_busy:
            self.error_occurred.emit("Another operation is already in progress.")
            return False
        if sha == "WIP":
            self.error_occurred.emit("Cannot checkout the WIP node.")
            self._log("checkout", "Checkout WIP node rejected", level="warn")
            return False
        from src.viewmodels.commands import CheckoutCommitCommand  # local import: avoids cycle

        self._log("checkout", f"Checkout commit {sha[:7]!r} — detached HEAD")
        self._is_busy = True
        self.busy_changed.emit(True)
        command = CheckoutCommitCommand(self._repo_manager, sha)
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("checkout", f"Checkout commit {sha[:7]!r} failed: {exc}", level="error")
            return False
        finally:
            self._is_busy = False
            self.busy_changed.emit(False)
        self._refresh_all_views()
        self._log("checkout", f"Checkout commit {sha[:7]!r} succeeded — detached HEAD")
        return True

    def get_commit_diff_text(self, sha: str) -> str:
        """Return the full unified diff for ``sha`` vs its first parent.

        Returns an empty string when no repository is open or the SHA
        cannot be resolved. Used by the graph widget's "Copy diff"
        context-menu action.
        """
        if self._repo_manager is None or not self._repo_manager.is_open:
            return ""
        try:
            return self._repo_manager.get_commit_diff_text(sha)
        except GitError:
            return ""

    def get_stash_diff_text(self, sha: str) -> str:
        """Return the unified diff for a stash commit.

        Returns an empty string when no repository is open or the SHA
        cannot be resolved. Used by the graph widget's "Copy diff"
        context-menu action on stash nodes.
        """
        if self._repo_manager is None or not self._repo_manager.is_open:
            return ""
        try:
            return self._repo_manager.get_stash_diff_text(sha)
        except GitError:
            return ""

    def get_commit_file_diff_text(self, sha: str, path: str) -> str:
        """Return the unified diff of ``path`` in commit (or stash) ``sha``.

        Works for both regular commits and stash entries — both are
        commits whose tree diffs against their first parent's tree.

        Returns the empty string when no repository is open, the SHA
        cannot be resolved, the file was not touched by the commit, or
        computing the diff fails for any other reason. Used by the
        commit-detail panel's "Copy Diff" right-click action.
        """
        if self._repo_manager is None or not self._repo_manager.is_open:
            return ""
        try:
            return self._repo_manager.get_commit_file_diff_text(sha, path)
        except GitError:
            return ""

    def copy_commit_file_diff(self, sha: str, path: str) -> None:
        """Copy the per-file diff of ``path`` in commit (or stash) ``sha``.

        Used by the *Copy Diff* right-click action on a file row in the
        commit-detail panel — the read-only view shown for regular
        commits and stash entries alike. Routes through
        :meth:`get_commit_file_diff_text` so the result is the same
        unified-diff text the user would get by selecting the file in
        the diff view.

        On failure (no repository open, unknown SHA, Git error) the
        clipboard is left untouched and :attr:`error_occurred` is
        emitted — never a raw exception.
        """
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        text = self.get_commit_file_diff_text(sha, path)
        if not text:
            self.error_occurred.emit(
                f"No diff available for {path!r} in {sha[:7]}",
            )
            return
        self.copy_to_clipboard(text)

    def copy_commit_files_diff(self, sha: str, paths: list[str]) -> None:
        """Copy the concatenated diffs of several files in commit ``sha``.

        Multi-file counterpart of :meth:`copy_commit_file_diff`. Each
        per-file patch is preceded by a ``# path: <p>`` header so the
        result stays readable when pasted. Files with no diff are
        silently skipped (the same SHA may legitimately touch a file
        that produces no per-file patch under the current context).

        An empty *paths* list is a no-op. If every file is skipped the
        clipboard is left untouched and :attr:`error_occurred` is
        emitted once with a summary — otherwise the concatenated text
        is copied.
        """
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        if not paths:
            return
        pieces: list[str] = []
        for path in paths:
            try:
                text = self.get_commit_file_diff_text(sha, path)
            except GitError as exc:
                self.error_occurred.emit(f"Failed to diff {path!r}: {exc}")
                return
            if text:
                pieces.append(f"# path: {path}\n{text}")
        if not pieces:
            self.error_occurred.emit(
                f"No diff available for {len(paths)} file(s) in {sha[:7]}",
            )
            return
        self.copy_to_clipboard("\n".join(pieces))

    def get_workdir_diff_text(self) -> str:
        """Return the full unified diff of the working tree vs HEAD.

        Returns an empty string when no repository is open or the
        working tree is clean. Used by the graph widget's "Copy diff"
        context-menu action for the WIP node.
        """
        if self._repo_manager is None or not self._repo_manager.is_open:
            return ""
        try:
            return self._repo_manager.get_workdir_diff_text()
        except GitError:
            return ""

    @_require_exact_diff
    def prepare_discard(self, paths: list[str] | None = None) -> DiscardRequest | None:
        """Freeze only the displayed paths. Never reset additional files after confirmation."""
        manager = self._repo_manager
        panel = self._commit_panel_view_model
        if self._is_busy:
            self.error_occurred.emit("Another operation is already in progress.")
            return None
        if manager is None or not manager.is_open:
            return None
        if panel.file_editor.active or self._conflict_state is not None:
            self.error_occurred.emit("Finish editing or resolve the current operation first.")
            return None
        if manager.cli or manager.is_bare:
            self.error_occurred.emit("Discard is unavailable for this repository.")
            return None
        try:
            head, branch = manager.head_info()
        except (GitError, pygit2.GitError, OSError, KeyError) as exc:
            self.error_occurred.emit(str(exc))
            return None
        if not head:
            self.error_occurred.emit("Discard requires an existing commit.")
            return None
        staged = panel.staged_paths_set()
        working = {item.path: item.status for item in panel.unstaged_files()}
        untracked = {p for p, status in working.items() if status == FileStatus.UNTRACKED}
        # A staged deletion may have a new, untracked replacement at the same path.
        dirty = staged.union(working)
        scope = dirty - untracked if paths is None else set(paths)
        if not scope or not scope.issubset(dirty):
            self.error_occurred.emit("No matching changes. Select untracked files explicitly.")
            return None
        ordered = tuple(sorted(scope))
        stash = None
        stash_error = ""
        try:
            stash = review_stash(
                manager, head, branch or "HEAD",
                tuple((p, panel.status_flags(p)) for p in sorted(dirty)),
            )
        except GitError as exc:
            stash_error = str(exc)
        return DiscardRequest(
            self._async_generation, manager.path or "", branch or "HEAD", head,
            paths is None, ordered, tuple(sorted(scope & staged)),
            tuple(sorted(scope & untracked)),
            DiscardScope(branch or "HEAD", tuple((p, panel.status_flags(p)) for p in ordered)),
            stash, stash_error,
        )

    def apply_discard(self, request: DiscardRequest) -> None:
        """Reject a stale prompt even if another tab has the same branch name."""
        if self._async_generation != request.generation:
            return
        current = self.prepare_discard(None if request.all_tracked else list(request.paths))
        if current == request:
            self.discard_file_changes(
                list(request.paths), expected_head=request.head, scope=request.scope,
            )
        elif current is not None:
            self.error_occurred.emit("The discard scope changed. Review the files again.")

    def stash_all(self, request: DiscardRequest) -> None:
        """Stash the entire reviewed WIP instead of discarding the selected group."""
        if self._async_generation != request.generation:
            return
        current = self.prepare_discard(None if request.all_tracked else list(request.paths))
        if current is None:
            return
        if current != request or request.stash is None or request.stash != current.stash:
            self.error_occurred.emit(
                current.stash_error or "The working files, index or branch changed. Review again."
            )
            return
        command = StashAllCommand(self._repo_manager, request.stash)
        self._invalidate_worktree_refresh()
        if self._async_enabled:
            self._run_async(command, self._refresh_all_views, log_tag="stash")
            return
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self._report_stash_save_error(exc, "Stash All")
            return
        self._refresh_all_views()

    def discard_changes(self) -> None:
        """Discard the displayed tracked changes as one bounded, reversible operation."""
        request = self.prepare_discard()
        if request is not None:
            self.apply_discard(request)

    def repair_file_status(self, paths: list[str]) -> None:
        """Clear false modifications without changing file contents or staging."""
        if self.remote.tab:
            self.remote.repair_file_status(paths)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        if self._is_busy:
            self.error_occurred.emit("Another operation is already in progress.")
            return
        if not self._commit_panel_view_model.file_editor.finish_editing():
            return
        from src.viewmodels.commands import RepairFileStatusCommand

        command = RepairFileStatusCommand(self._repo_manager, paths)

        def repaired() -> None:
            self._refresh_all_views()
            self._commit_panel_view_model.refresh_selected_diff()
            self._log("repair", "File status repaired; file contents and staging preserved.")

        if self._async_enabled:
            self._run_async(command, repaired, log_tag="repair")
            return
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("repair", f"Repair failed: {exc}", level="error")
            return
        repaired()

    @_require_exact_diff
    def discard_file_changes(
        self, path: str | list[str], *, expected_head: str | None = None,
        scope: DiscardScope | None = None,
    ) -> None:
        """Apply one command to the entire selection, including its index entries."""
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        if self._is_busy:
            self.error_occurred.emit("Another operation is already in progress.")
            return
        from src.viewmodels.commands import DiscardFileCommand

        if self._commit_panel_view_model.file_editor.active or self._conflict_state is not None:
            self.error_occurred.emit("Finish editing or resolve the current operation first.")
            return
        self._log("discard", f"Discarding changes for {path!r}")
        config = load_config(self._config_path or default_config_path())
        command = DiscardFileCommand(
            self._repo_manager, path, max_backup_bytes=config["discard_file_max_backup_bytes"],
            expected_head=expected_head, scope=scope,
        )
        if self._async_enabled:
            self._run_async(command, self._refresh_all_views, log_tag="discard")
            return
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("discard", f"Discard {path!r} failed: {exc}", level="error")
            return
        self._refresh_all_views()
        self._log("discard", f"Changes for {path!r} discarded")

    def stash_single_file(self, path: str) -> None:
        """Stash a single file via :class:`StashSingleFileCommand`."""
        if self.remote.tab:
            self.remote.stash_single_file(path)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        if self._is_busy:
            self.error_occurred.emit("Another operation is already in progress.")
            return
        from src.viewmodels.commands import StashSingleFileCommand

        self._log("stash", f"Stashing single file {path!r}")
        command = StashSingleFileCommand(self._repo_manager, path)
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self._report_stash_save_error(exc, f"Stash {path!r}")
            return
        self._refresh_all_views()
        self._log("stash", f"File {path!r} stashed")

    def can_stop_tracking(self, paths: list[str]) -> bool:
        """Expose eligibility for the context menu without giving widgets Git state."""
        if self._is_busy or self._repo_manager is None or not self._repo_manager.is_open:
            return False
        from src.core.tracking import tracked_ignored_paths

        try:
            return bool(paths) and tracked_ignored_paths(self._repo_manager, paths) == set(paths)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            return False

    @_guard_mutation
    def stop_tracking_files(self, paths: list[str]) -> None:
        """Stage removal of ignored files from Git, preserving every working copy."""
        if self.remote.tab:
            self.remote.stop_tracking_files(paths)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        if not self._commit_panel_view_model.file_editor.finish_editing():
            return
        from src.viewmodels.commands import StopTrackingCommand

        command = StopTrackingCommand(self._repo_manager, paths)

        def stopped() -> None:
            self._commit_panel_view_model.refresh_status()
            self._commit_panel_view_model.refresh_selected_diff()
            self._log(
                "tracking",
                "Stopped tracking selected files; local files kept. Commit the removal.",
            )

        if self._async_enabled:
            self._run_async(command, stopped, log_tag="tracking")
            return
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("tracking", f"Stop tracking failed: {exc}", level="error")
            return
        stopped()

    @_guard_mutation
    def ignore_pattern(self, pattern: str) -> None:
        """Add a pattern to ``.gitignore`` via :class:`IgnoreCommand`."""
        if self.remote.tab:
            self.remote.ignore_pattern(pattern)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        from src.viewmodels.commands import IgnoreCommand

        self._log("gitignore", f"Adding ignore pattern {pattern!r}")
        command = IgnoreCommand(self._repo_manager, pattern)
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("gitignore", f"Add ignore {pattern!r} failed: {exc}", level="error")
            return
        self._commit_panel_view_model.refresh_status()
        self._log("gitignore", f"Pattern {pattern!r} added to .gitignore")

    @_guard_mutation
    def delete_file_from_disk(self, path: str) -> None:
        """Delete a file from disk; refreshes the commit panel after."""
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        self._log("file", f"Deleting {path!r} from disk")
        try:
            from src.core.operations import delete_file_from_disk as _delete
            _delete(self._repo_manager, path)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("file", f"Delete {path!r} failed: {exc}", level="error")
            return
        self._commit_panel_view_model.refresh_status()
        self._log("file", f"Deleted {path!r}")

    def show_in_folder(self, path: str) -> None:
        """Open the file explorer at ``path`` (or its parent folder)."""
        import os as _os
        import subprocess as _sp

        if self._repo_manager is None or not self._repo_manager.is_open:
            return
        workdir = self._repo_manager.storage.workdir
        if workdir is None:
            return
        full_path = _os.path.join(workdir, path)
        if not _os.path.exists(full_path):
            full_path = _os.path.dirname(full_path)
        if not _os.path.exists(full_path):
            return
        try:
            _sp.Popen(["explorer", "/select,", _os.path.normpath(full_path)])
        except Exception:
            pass

    def copy_file_path(self, path: str) -> None:
        """Copy ``path`` to the system clipboard."""
        from PySide6.QtWidgets import QApplication

        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(path)

    def show_repo_in_folder(self, path: str) -> None:
        """Open the OS file explorer at the repository root *path*.

        Used by the right-click context menu on a repository tab:
        *Show repo folder* opens Explorer (or the platform equivalent)
        in the directory the tab points at. The path is normalised
        through :func:`os.path.normpath` before being handed to the
        shell so trailing backslashes / mixed separators do not trip
        up ``explorer.exe``.

        Non-existent paths are silently ignored (a tab may briefly
        reference a stale path during config restore). All other
        failures are swallowed for the same reason — surfacing an
        error dialog here would interrupt the user mid-action and the
        OS error from ``explorer`` is rarely actionable anyway.
        """
        import os as _os
        import subprocess as _sp

        if not path:
            return
        normalised = _os.path.normpath(path)
        if not _os.path.isdir(normalised):
            return
        try:
            _sp.Popen(["explorer", normalised])
        except Exception:
            pass

    def copy_repo_path(self, path: str) -> None:
        """Copy *path* (a repository root) to the system clipboard.

        Thin helper paired with :meth:`show_repo_in_folder` — both
        are invoked by the tab-bar context menu. Guards on empty
        input so a stale menu with no selected row cannot clear the
        clipboard by accident.
        """
        if not path:
            return
        self.copy_to_clipboard(path)

    def copy_file_diff(self, path: str, *, staged: bool = False) -> None:
        """Copy the unified diff of a single file to the system clipboard.

        Used by the *Copy Diff* right-click action in the right panel's
        commit-input view. ``staged=True`` produces the index-vs-HEAD
        diff (what ``git commit`` would pick up); ``staged=False`` (the
        default) produces the working-tree-vs-HEAD diff.

        On any failure (no repository open, Git error) the clipboard is
        left untouched and :attr:`error_occurred` is emitted — never a
        raw exception.
        """
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        try:
            text = self._commit_panel_view_model.build_diff_text(path, staged=staged)
        except GitError as exc:
            self.error_occurred.emit(f"Failed to diff {path!r}: {exc}")
            return
        self.copy_to_clipboard(text)

    def copy_files_diff(self, paths: list[str], *, staged: bool = False) -> None:
        """Copy the concatenated diffs of *paths* to the system clipboard.

        Multi-file counterpart of :meth:`copy_file_diff`. Each per-file
        patch is preceded by a ``# path: <p>`` comment header so the
        result stays readable when pasted. An empty list is a no-op.
        """
        if not paths:
            return
        pieces: list[str] = []
        for path in paths:
            try:
                text = self._commit_panel_view_model.build_diff_text(path, staged=staged)
            except GitError as exc:
                self.error_occurred.emit(f"Failed to diff {path!r}: {exc}")
                return
            if text:
                pieces.append(f"# path: {path}\n{text}")
        if not pieces:
            return
        self.copy_to_clipboard("\n".join(pieces))

    def copy_to_clipboard(self, text: str) -> None:
        """Copy arbitrary *text* to the system clipboard."""
        from PySide6.QtWidgets import QApplication

        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(text)

    # ----- branch commands ---------------------------------------------

    @_guard_mutation
    def request_checkout_branch(self, name: str) -> None:
        """Navigate to a branch's worktree, or check it out in the active one.

        User checkout gestures use this entry point. Multi-command workflows
        keep using checkout_branch so their repository cannot change mid-operation.
        """
        from src.core.worktree_status import find_branch_worktree

        manager = self._repo_manager
        if manager is None or not manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        try:
            path = find_branch_worktree(manager, name)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("checkout", f"Cannot locate worktree for {name!r}: {exc}", level="error")
            return
        if path is not None:
            self._log("checkout", f"Opening worktree for {name!r}: {path}")
            self.open_worktree_requested.emit(path)
            return
        self.checkout_branch(name)

    def checkout_branch(self, name: str) -> bool:
        """Switch ``HEAD`` to ``name`` via :class:`CheckoutCommand`.

        Refreshes every view (graph + commit panel + branch panel)
        on success because a checkout changes the working tree, the
        status, and the current branch marker in the left panel all
        at once. :class:`DirtyWorkTreeError` is surfaced through
        :attr:`error_occurred` so the panel can decide whether to
        offer a forced checkout (Stage 5+).

        Returns ``True`` on success, ``False`` on failure.
        """
        if self.remote.tab:
            self.remote.checkout_branch(name)
            return self.remote.writing
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("checkout", f"Checkout {name!r} failed: no repository open", level="error")
            return False
        if self._is_busy:
            self.error_occurred.emit("Another operation is already in progress.")
            return False
        from src.viewmodels.commands import CheckoutCommand  # local import: avoids cycle

        self._log("checkout", f"Checkout {name!r} — switching HEAD to refs/heads/{name}")
        # Log pre-checkout working-tree state for diagnostics.
        try:
            status = self._repo_manager.get_raw_status()
            dirty_pre = [p for p, _ in status.items()]
            if dirty_pre:
                self._log(
                    "checkout",
                    f"Working tree has {len(dirty_pre)} uncommitted change(s) "
                    f"before checkout: {', '.join(dirty_pre[:10])}",
                    level="warn",
                )
            else:
                self._log("checkout", "Working tree clean before checkout")
        except Exception:
            pass  # diagnostic only — never block the actual operation
        self._is_busy = True
        self.busy_changed.emit(True)
        command = CheckoutCommand(self._repo_manager, name)
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("checkout", f"Checkout {name!r} failed: {exc}", level="error")
            return False
        finally:
            self._is_busy = False
            self.busy_changed.emit(False)
        self._refresh_all_views()
        self._log("checkout", f"Checkout {name!r} succeeded — HEAD is now {name}")
        return True

    @_guard_mutation
    def checkout_remote_branch(self, remote_name: str) -> bool:
        """Create a local tracking branch from ``remote_name`` and switch to it.

        ``remote_name`` is in the form ``origin/feature``. The remote prefix
        (e.g. ``origin``) is stripped so the local branch is just ``feature``.
        If a local branch with that name already exists the checkout proceeds
        directly; otherwise a branch is created at the remote-tracking tip
        first.

        Returns ``True`` on success, ``False`` on failure.
        """
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("checkout",
                      f"Checkout remote {remote_name!r} failed: no repo", level="error")
            return False
        if "/" not in remote_name:
            self.error_occurred.emit(f"Not a remote branch: {remote_name!r}")
            return False
        local_name = remote_name.split("/", 1)[1]
        self._log("checkout", f"Checkout remote {remote_name!r} -> local {local_name!r}")

        remote_branches = {
            b.name: b for b in self._repo_manager.branches if b.is_remote
        }
        remote_info = remote_branches.get(remote_name)
        if remote_info is None:
            self.error_occurred.emit(f"Unknown remote branch: {remote_name!r}")
            self._log("checkout",
                      f"Unknown remote branch: {remote_name!r}", level="error")
            return False

        target_sha = remote_info.target_sha

        existing = {b.name for b in self._repo_manager.branches if not b.is_remote}
        if local_name not in existing:
            self._log("checkout",
                      f"Creating local branch {local_name!r} at {target_sha[:7]}")
            if not self._create_branch_internal(local_name, target_sha):
                return False

        return self.checkout_branch(local_name)

    def fetch_and_checkout_remote_branch(
        self, remote_branch_name: str, *, on_success: Callable[[], None] | None = None,
    ) -> None:
        """Fetch, update and check out a tracking branch on the mutation worker.

        ``on_success`` runs on the GUI thread after checkout finishes. Remote
        drag/drop uses this continuation to start a merge/rebase only on success.
        """
        self._run_remote_checkout(remote_branch_name, force=False, on_success=on_success)

    def reset_local_branch_to_remote(self, remote_branch_name: str) -> None:
        """Fetch and reset the requested local branch after the UI confirmation.

        The command records the old branch tips for Undo. Uncommitted changes
        discarded by an explicitly requested hard reset cannot be restored.
        """
        self._run_remote_checkout(remote_branch_name, force=True)

    def _run_remote_checkout(
        self, remote_branch_name: str, *, force: bool,
        on_success: Callable[[], None] | None = None,
    ) -> None:
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        if self._is_busy:
            self.error_occurred.emit("Another operation is already in progress.")
            return
        if "/" not in remote_branch_name:
            self.error_occurred.emit(f"Not a remote branch: {remote_branch_name!r}")
            return
        from src.viewmodels.commands import FetchAndCheckoutCommand

        command = FetchAndCheckoutCommand(
            self._repo_manager, remote_branch_name, force=force,
            ssh_key_path=self._ssh_key_path(),
        )
        tag = "reset" if force else "checkout"

        def finished() -> None:
            self._refresh_all_views()
            if command.diverged:
                self._log(tag, f"Local branch diverged from {remote_branch_name}; kept its tip",
                          level="warn")
            if on_success is not None:
                on_success()

        if self._async_enabled:
            self._run_async(command, finished, log_tag=tag)
            return
        self._is_busy = True
        self.busy_changed.emit(True)
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log(tag, f"Operation failed: {exc}", level="error")
            return
        finally:
            self._is_busy = False
            self.busy_changed.emit(False)
        finished()

    def _is_fast_forward(self, old_sha: str, new_sha: str) -> bool:
        """Return ``True`` if ``new_sha`` is a descendant of ``old_sha``.

        Used to decide whether a remote tracking tip can be applied to
        a local branch as a fast-forward. ``False`` on any error
        (missing commit, repo closed, …) so the caller falls back to
        the safe "leave the local ref alone" path.
        """
        if self._repo_manager is None or not self._repo_manager.is_open:
            return False
        try:
            return bool(
                self._repo_manager.repo.descendant_of(new_sha, old_sha),
            )
        except (KeyError, ValueError, GitError):
            return False

    def _move_branch_ref(self, name: str, target_sha: str) -> bool:
        """Move ``refs/heads/<name>`` to ``target_sha``.

        Pure ref rewrite — no working-tree update. The subsequent
        :meth:`checkout_branch` call updates the worktree. On failure
        the error is surfaced via :attr:`error_occurred`.
        """
        if self._repo_manager is None or not self._repo_manager.is_open:
            return False
        try:
            ref = self._repo_manager.repo.lookup_reference(f"refs/heads/{name}")
        except KeyError as exc:
            self.error_occurred.emit(f"Unknown local branch: {name!r}")
            self._log("branch", f"Cannot fast-forward {name!r}: {exc}", level="error")
            return False
        try:
            ref.set_target(target_sha)
        except GitError as exc:
            self.error_occurred.emit(f"Cannot fast-forward {name!r}: {exc}")
            self._log(
                "branch",
                f"Fast-forward of {name!r} to {target_sha[:7]} failed: {exc}",
                level="error",
            )
            return False
        return True

    @_guard_mutation
    def create_branch(self, name: str, target_sha: str | None = None) -> None:
        """Create a local branch via :class:`CreateBranchCommand`."""
        if self.remote.tab:
            self.remote.create_branch(name, target_sha)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("branch", f"Create branch {name!r} failed: no repo", level="error")
            return
        from src.viewmodels.commands import CreateBranchCommand

        self._log(
            "branch",
            f"Creating branch {name!r}"
            + (f" at {target_sha!r}" if target_sha else " at HEAD"),
        )
        command = CreateBranchCommand(self._repo_manager, name, target_sha)
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("branch", f"Create branch {name!r} failed: {exc}", level="error")
            return
        # Mark the new branch as a session creation so the graph
        # widget can keep it visually secondary when several
        # branches share a commit (the source branch keeps the
        # prominent chip until a later operation re-orders them).
        self._recently_created_branches.add(name)
        self.recently_created_changed.emit(set(self._recently_created_branches))
        # The GraphViewModel forwards the same payload to the graph
        # widget. We emit on both so direct subscribers of either
        # signal observe the update without depending on the chain.
        self._graph_view_model.update_recently_created(
            self._recently_created_branches,
        )
        self._refresh_all_views()
        self._log("branch", f"Branch {name!r} created")

    @_guard_mutation
    def create_worktree_branch(self, name: str, target_sha: str) -> bool:
        """Create just the ref. A subsequent Add has its own confirmation and Undo."""
        if self._repo_manager is None or not self._repo_manager.is_open:
            return False
        if not self._create_branch_internal(name, target_sha):
            return False
        self.refresh_state()
        return True

    def _create_branch_internal(self, name: str, target_sha: str) -> bool:
        """Create a local branch without refreshing views; returns success flag."""
        from src.viewmodels.commands import CreateBranchCommand

        command = CreateBranchCommand(self._repo_manager, name, target_sha)
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("branch", f"Create branch {name!r} failed: {exc}", level="error")
            return False
        # Mirror the bookkeeping done by :meth:`create_branch`: internal
        # callers (e.g. fetch→create) should also mark the new branch
        # as a session creation so the chip-priority logic stays
        # consistent regardless of which entry point built the branch.
        self._recently_created_branches.add(name)
        self.recently_created_changed.emit(set(self._recently_created_branches))
        self._graph_view_model.update_recently_created(
            self._recently_created_branches,
        )
        self._log("branch", f"Branch {name!r} created at {target_sha[:7]}")
        return True

    def preview_branch_deletion(
        self, local: str | None, remote: str | None,
    ) -> BranchDeletion | None:
        """Resolve the exact refs, including the remote before any local change."""
        manager = self._repo_manager
        if manager is None or not manager.is_open:
            self.error_occurred.emit("No repository open.")
            return None
        try:
            return inspect_branch_deletion(manager, local, remote)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            return None

    @_guard_mutation
    def delete_branch(
        self, name: str, force: bool = False, *, expected_sha: str | None = None,
    ) -> bool:
        """Delete a local branch via :class:`DeleteBranchCommand`."""
        if self.remote.tab:
            self.remote.delete_branch(name, force=force, expected_sha=expected_sha)
            return self.remote.writing
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return False
        from src.viewmodels.commands import DeleteBranchCommand

        command = DeleteBranchCommand(
            self._repo_manager, name, force=force, expected_sha=expected_sha,
        )
        self._log("branch", f"Deleting branch {name!r}" + (" (force)" if force else ""))
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("branch", f"Delete branch {name!r} failed: {exc}", level="error")
            return False
        self._refresh_all_views()
        self._log("branch", f"Branch {name!r} deleted")
        return True

    def delete_remote_branch(self, remote_branch_name: str) -> None:
        self._delete_branches(None, remote_branch_name)

    def delete_local_and_remote_branch(self, local_name: str, remote_branch_name: str) -> None:
        self._delete_branches(local_name, remote_branch_name)

    def confirm_branch_deletion(self, plan: BranchDeletion) -> None:
        """Execute only the targets and commit counts shown in the confirmation."""
        self._delete_branches(
            plan.local.name if plan.local else None,
            plan.remote.tracking.name if plan.remote else None,
            confirmed=plan,
        )

    @_guard_mutation
    def _delete_branches(
        self, local: str | None, remote: str | None, *, confirmed: BranchDeletion | None = None,
    ) -> None:
        from src.viewmodels.commands import DeleteRemoteBranchCommand

        plan = self.preview_branch_deletion(local, remote)
        if plan is None:
            return
        if confirmed is not None and plan != confirmed:
            self.error_occurred.emit("The repository or branch changed. Review deletion again.")
            return
        manager = self._repo_manager
        generation = self._async_generation
        if plan.local and not self.delete_branch(
            plan.local.name, force=bool(confirmed and plan.local.unmerged),
            expected_sha=plan.local.sha,
        ):
            return
        if plan.remote is None:
            return
        command = DeleteRemoteBranchCommand(
            manager, plan, ssh_key_path=self._ssh_key_path(),
            timeout=load_push_timeout(load_config(self._config_path or default_config_path())),
        )
        # Refresh after the local step emits signals and can change the active tab.
        if (
            self._async_generation != generation or self._repo_manager is not manager
            or manager is None or manager.path != plan.path or self._is_busy
        ):
            self.error_occurred.emit(command.failure_message(
                f"Repository {plan.path} changed or busy. No deletion request was sent.",
                can_undo=False,
            ))
            return
        if self._async_enabled:
            self._run_async(command, on_success=self._refresh_all_views, log_tag="branch")
        else:
            self._execute_push_sync(command)

    @_guard_mutation
    def create_tag(
        self,
        name: str,
        target_sha: str,
        message: str | None = None,
    ) -> None:
        """Create a tag (lightweight or annotated) via :class:`CreateTagCommand`."""
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("tag", f"Create tag {name!r} failed: no repo", level="error")
            return
        from src.viewmodels.commands import CreateTagCommand

        kind = "annotated tag" if message is not None else "lightweight tag"
        self._log("tag", f"Creating {kind} {name!r} at {target_sha[:7]}")
        command = CreateTagCommand(self._repo_manager, name, target_sha, message)
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("tag", f"Create tag {name!r} failed: {exc}", level="error")
            return
        self._refresh_all_views()
        self._log("tag", f"Tag {name!r} created")

    @_guard_mutation
    def rename_branch(self, old_name: str, new_name: str, force: bool = False) -> None:
        """Rename a local branch via :class:`RenameBranchCommand`."""
        if self.remote.tab:
            self.remote.rename_branch(old_name, new_name, force=force)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        from src.viewmodels.commands import RenameBranchCommand

        self._log("branch", f"Renaming branch {old_name!r} → {new_name!r}")
        command = RenameBranchCommand(
            self._repo_manager,
            old_name,
            new_name,
            force=force,
        )
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log(
                "branch",
                f"Rename branch {old_name!r} -> {new_name!r} failed: {exc}",
                level="error",
            )
            return
        self._refresh_all_views()
        self._log("branch", f"Branch renamed {old_name!r} → {new_name!r}")

    # ----- merge / rebase / cherry-pick / revert -----------------------

    def merge_branch(
        self, source: str, target: str | None = None, *, no_ff: bool = False,
    ) -> None:
        """Merge ``source`` into HEAD (or ``target``) via :class:`MergeCommand`.

        On a conflict the command is **not** pushed onto the undo
        stack and the VM transitions into the conflict state — the
        UI can then drive the user through conflict resolution.

        ``no_ff=True`` forces a merge commit even when the source
        is a fast-forward of HEAD.  The UI uses this for drag-and-
        drop and context-menu merges so the merge is visible in
        the graph (a fast-forward would silently move the ref and
        leave the user with "no commit" on the target branch).

        Large merges (more than ``merge_async_threshold`` files
        between HEAD and ``source``) are routed through
        :class:`AsyncWorker` so the UI stays responsive.
        """
        if self.remote.tab:
            self.remote.merge_branch(source, target, no_ff=no_ff)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("merge", f"Merge {source!r} failed: no repository", level="error")
            return
        if self._is_busy:
            self.error_occurred.emit("Another operation is already in progress.")
            return
        from src.viewmodels.commands import MergeCommand

        self._log(
            "merge",
            f"Merge {source!r}"
            + (f" into {target!r}" if target else " into current")
            + (" (no-ff)" if no_ff else ""),
        )
        command = MergeCommand(
            self._repo_manager, source, target=target, no_ff=no_ff,
        )
        if self._async_enabled and self._estimate_merge_size(source) > self._merge_async_threshold:
            self._run_async(
                command,
                on_success=lambda: self._refresh_all_views(),
                log_tag="merge",
            )
            return
        self._execute_merge_sync(command, source, target)

    def run_submodule_command(self, command: SubmoduleCommand) -> bool:
        vm = self.submodules
        if (command._repo is not self._repo_manager or not vm.active or vm.busy
                or command.item is not vm.selected or vm.blocked_reason):
            self.error_occurred.emit(vm.blocked_reason or "Review the submodule again.")
            return False
        return self._run_reviewed_command(command)

    def run_bisect_command(self, command: BisectCommand) -> bool:
        if command._repo is not self._repo_manager or self._conflict_state is not None:
            self.error_occurred.emit("The repository changed. Review the current bisect step.")
            return False
        if self._commit_panel_view_model.file_editor.active:
            self.error_occurred.emit("Finish editing the file before changing revisions.")
            return False
        return self._run_reviewed_command(command)

    def apply_patch(self, data: bytes, check: PatchCheck) -> bool:
        """Submit the reviewed bytes and target, never the displayed preview."""
        if not self._can_start_patch():
            return False
        return self._run_reviewed_command(ApplyPatchCommand(self._repo_manager, data, check))

    def start_patch_series(self, data: bytes, plan: SeriesPlan) -> bool:
        if not self._can_start_patch():
            return False
        return self._run_reviewed_command(PatchSeriesCommand(self._repo_manager, data, plan))

    def _can_start_patch(self) -> bool:
        repo = self._repo_manager
        if not repo or not repo.is_open or repo.is_bare:
            self.error_occurred.emit("Open a working copy before applying patches.")
            return False
        if (self._conflict_state is not None or self._command_processor.sequence_active
                or self._commit_panel_view_model.file_editor.active):
            self.error_occurred.emit("Finish the current operation or file edit first.")
            return False
        return True

    def abort_patch_series(self) -> None:
        self._resume_patch_series(abort=True)

    def _resume_patch_series(self, *, abort: bool = False) -> None:
        current = self._conflict_state or {}
        session = current.get("patch_series")
        if not session or current.get("patch_series_error"):
            self.error_occurred.emit(
                current.get("patch_series_error") or "Refresh the active patch series first.",
            )
            return
        self._run_reviewed_command(PatchSeriesCommand(
            self._repo_manager, b"", session.plan, state=session, abort=abort,
        ))

    def start_interactive_rebase(self, plan: RebasePlan) -> bool:
        """Submit a reviewed plan. The worker rechecks Git before starting."""
        manager = self._repo_manager
        if not manager or not manager.is_open or manager.is_bare:
            self.error_occurred.emit("Open a working copy before starting an interactive rebase.")
            return False
        if self._conflict_state is not None or self._commit_panel_view_model.file_editor.active:
            self.error_occurred.emit("Finish the current operation or file edit before rebasing.")
            return False
        return self._run_reviewed_command(InteractiveRebaseCommand(manager, plan))

    def _resume_interactive_rebase(self, *, abort: bool = False) -> bool:
        """Return True when the current operation belongs to the plan editor."""
        current = self._conflict_state or {}
        if error := current.get("interactive_rebase_error"):
            self.error_occurred.emit(error)
            return True
        session = current.get("interactive_rebase")
        if session is None:
            if self._command_processor.interactive_rebase_active:
                self.error_occurred.emit("Refresh the interactive rebase before continuing.")
                return True
            return False
        self._run_reviewed_command(InteractiveRebaseCommand(
            self._repo_manager, session.plan, state=session, abort=abort,
        ))
        return True

    def _run_reviewed_command(self, command: _ReviewedCommand) -> bool:
        if (self._is_busy or self.interactive_rebase_mutating or self.patch_mutating
                or self.bisect_mutating or self.submodules.mutating):
            self.error_occurred.emit("Another operation is in progress.")
            return False
        try:
            self._command_processor.check_allowed(command)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            return False
        tag = "rebase" if isinstance(command, InteractiveRebaseCommand) else "patch"
        if isinstance(command, BisectCommand):
            tag = "bisect"
        elif isinstance(command, SubmoduleCommand):
            tag = "submodule"
        self._invalidate_worktree_refresh()
        if self._async_enabled:
            self._run_async(command, lambda: self._after_reviewed_command(command), log_tag=tag)
            return True
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self._on_async_failed(command, exc, log_tag=tag)
            return False
        self._after_reviewed_command(command)
        return True

    def _after_reviewed_command(
        self, command: _ReviewedCommand, *, undone: bool = False,
    ) -> None:
        if isinstance(command, SubmoduleCommand):
            self._log("submodule", f"{command.name} · {command.item.index_sha[:12]}")
            self.submodules.command_finished()
            self.refresh_state()
            return
        if isinstance(command, BisectCommand):
            self.bisect_mutating = False
            state = command.result
            self._graph_view_model.clear_navigation_tip()
            self._apply_bisect_session(state)
            tip = (state.result_sha or state.current_sha) if state else command.plan.original_sha
            self.set_selected_commit(tip)
            self._log("bisect", f"{command.name} · {tip[:12]}")
            self.refresh_state()
            return
        self.interactive_rebase_mutating = False
        self.patch_mutating = False
        if isinstance(command, ApplyPatchCommand):
            from src.viewmodels.graph_viewmodel import WIP_SHA

            self._log("patch", f"{command.name} · {'undone' if undone else 'applied'}")
            if not undone:
                self.set_selected_commit(WIP_SHA)
            self.refresh_state()
            return
        series = isinstance(command, PatchSeriesCommand)
        tag = "patch" if series else "rebase"
        label = "Patch series" if series else "Interactive rebase"
        if command.abort or command.result_sha:
            self._clear_conflict_state()
            tip = command.plan.original_sha if command.abort or undone else command.result_sha
            self._graph_view_model.clear_navigation_tip()
            self.set_selected_commit(tip)
            action = "aborted" if command.abort else "undone" if undone else "completed"
            self._log(tag, f"{label} {action} · {command.plan.branch} · {tip[:12]}")
        else:
            if command.state.error:
                self.error_occurred.emit(command.state.error)
            items = command.plan.subjects if series else command.plan.steps
            self._log(tag, f"Paused at step {command.state.step} of {len(items)}")
        self.refresh_state()

    def rebase_branch(self, upstream: str) -> None:
        """Rebase the current branch onto ``upstream`` via :class:`RebaseCommand`.

        Rebase is always routed through :class:`AsyncWorker` when
        ``async_enabled`` is true — it shells out to the ``git`` CLI
        and can be slow on a long history.
        """
        if self.remote.tab:
            self.remote.rebase_branch(upstream)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("rebase", f"Rebase onto {upstream!r} failed: no repository", level="error")
            return
        if self._is_busy:
            self.error_occurred.emit("Another operation is already in progress.")
            return
        from src.viewmodels.commands import RebaseCommand

        self._log("rebase", f"Rebase current branch onto {upstream!r}")
        command = RebaseCommand(self._repo_manager, upstream)
        if self._async_enabled:
            self._run_async(
                command,
                on_success=lambda: self._refresh_all_views(),
                log_tag="rebase",
            )
            return
        self._execute_rebase_sync(command, upstream)

    def _execute_merge_sync(
        self,
        command: object,
        source: str,
        target: str | None,
    ) -> None:
        try:
            self._command_processor.execute(command)  # type: ignore[arg-type]
        except MergeConflictError as exc:
            n = len(exc.conflicting_paths)
            self._log("merge", f"Merge {source!r} produced conflicts in {n} file(s)", level="warn")
            self._set_conflict_state(
                "merge",
                conflicting_paths=exc.conflicting_paths,
                source=source,
                target=exc.target_branch or target,
                source_oid=exc.source_oid,
                target_oid=exc.target_oid,
            )
            return
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("merge", f"Merge {source!r} failed: {exc}", level="error")
            return
        self._refresh_all_views()
        self._log("merge", f"Merge {source!r} succeeded")

    def _execute_rebase_sync(
        self,
        command: object,
        upstream: str,
    ) -> None:
        try:
            self._command_processor.execute(command)  # type: ignore[arg-type]
        except RebaseConflictError as exc:
            self._log("rebase", f"Rebase onto {upstream!r} produced conflicts", level="warn")
            from src.core.operations import conflicting_paths

            self._set_conflict_state(
                "rebase",
                conflicting_paths=conflicting_paths(self._repo_manager),
                upstream=upstream,
            )
            self.error_occurred.emit(str(exc))
            return
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("rebase", f"Rebase onto {upstream!r} failed: {exc}", level="error")
            return
        self._refresh_all_views()
        self._log("rebase", f"Rebase onto {upstream!r} succeeded")

    def _execute_push_sync(self, command: object) -> None:
        try:
            self._command_processor.execute(command)  # type: ignore[arg-type]
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("push", f"Push failed: {exc}", level="error")
            return
        self._refresh_all_views()
        self._log("push", "Push succeeded")

    def _execute_pull_sync(
        self,
        command: PullCommand,
        remote_name: str,
        refspec: str | None,
    ) -> None:
        try:
            self._command_processor.execute(command)
        except RebaseConflictError as exc:
            self._on_async_failed(command, exc, log_tag="pull")
            return
        except MergeConflictError as exc:
            self._log("pull", "Pull produced merge conflicts", level="warn")
            self._set_conflict_state(
                "merge",
                conflicting_paths=exc.conflicting_paths,
                source=(
                    f"{remote_name}/{refspec.removeprefix('refs/heads/')}"
                    if refspec
                    else f"{remote_name}/{self._current_branch_shorthand()}"
                ),
                target=exc.target_branch,
                source_oid=exc.source_oid,
                target_oid=exc.target_oid,
            )
            return
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("pull", f"Pull failed: {exc}", level="error")
            return
        self._after_pull(command)
        self._log("pull", "Pull succeeded")

    def _after_pull(self, command: PullCommand) -> None:
        self._invalidate_worktree_refresh()
        self._refresh_all_views()
        before, after = command.tips
        if before and after and self._selected_commit_sha == before:
            self.set_selected_commit(after)

    def _execute_fetch_sync(self, command: object, silent: bool) -> None:
        try:
            self._command_processor.execute(command)  # type: ignore[arg-type]
        except GitError as exc:
            if not silent:
                self.error_occurred.emit(str(exc))
                self._log("fetch", f"Fetch failed: {exc}", level="error")
            return
        self._refresh_all_views()
        if not silent:
            self._log("fetch", "Fetch succeeded")

    def _execute_clone_sync(self, url: str, path: str) -> None:
        try:
            manager = RepositoryManager()
            ssh_key = self._ssh_key_path()
            manager.clone(url, path, ssh_key_path=ssh_key)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("clone", f"Clone failed: {exc}", level="error")
            return
        if self._session_bound:
            manager.close()
            self.local_cloned.emit(path)
        else:
            self.set_repository(manager)
        self._log("clone", f"Clone finished: {url} → {path}")

    def configure_ssh_key(self, private_key: str, public_key: str) -> None:
        """Persist a generated key so the next network operation uses it."""
        try:
            save_ssh_key_paths(
                self._config_path or default_config_path(), private_key, public_key,
            )
        except OSError as exc:
            self.error_occurred.emit(f"Could not save SSH key settings: {exc}")

    def _ssh_key_path(self) -> str | None:
        """Return the configured private SSH key path, if any.

        Reloaded for each network operation to forward the key to ``git``
        via ``GIT_SSH_COMMAND``. Returns ``None`` if no key is
        configured (git CLI will fall back to ``~/.ssh/id_*``).
        """
        try:
            config = load_config(self._config_path or default_config_path())
        except OSError:
            return None
        key = str(config.get("ssh_private_key", "") or "").strip()
        return key or None

    def _current_branch_shorthand(self) -> str:
        """Return the current branch shorthand, or ``""`` if unborn / no repo."""
        if self._repo_manager is None or not self._repo_manager.is_open:
            return ""
        return self._repo_manager.head_info()[1] or ""

    @_guard_mutation
    def cherry_pick(self, sha: str) -> None:
        """Cherry-pick ``sha`` onto HEAD via :class:`CherryPickCommand`.

        Cherry-pick only stages the change (it does not create a new
        commit) — the user follows up with a regular :meth:`commit_changes`.
        On a conflict the staging is left as-is and the VM transitions
        into the conflict state.
        """
        if self.remote.tab:
            self.remote.cherry_pick(sha)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("cherry-pick", f"Cherry-pick {sha[:7]!r} failed: no repo", level="error")
            return
        from src.viewmodels.commands import CherryPickCommand

        self._log("cherry-pick", f"Cherry-pick {sha[:7].rstrip()}")
        command = CherryPickCommand(self._repo_manager, sha)
        try:
            self._command_processor.execute(command)
        except MergeConflictError as exc:
            self._log("cherry-pick", f"Cherry-pick {sha[:7]!r} produced conflicts", level="warn")
            self._set_conflict_state(
                "cherry-pick",
                conflicting_paths=exc.conflicting_paths,
                sha=sha,
            )
            return
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("cherry-pick", f"Cherry-pick {sha[:7]!r} failed: {exc}", level="error")
            return
        self._commit_panel_view_model.refresh_status()
        self._log("cherry-pick", f"Cherry-pick {sha[:7]!r} staged")

    @_guard_mutation
    def cherry_pick_commit(self, sha: str) -> None:
        """Cherry-pick ``sha`` and commit the result immediately.

        Graph context-menu variant of :meth:`cherry_pick`: the staged
        result is committed with the original message and authorship.
        On conflict the staging is left as-is and the VM transitions
        into the conflict state.
        """
        if self.remote.tab:
            self.remote.cherry_pick(sha, auto_commit=True)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("cherry-pick", f"Cherry-pick {sha[:7]!r} failed: no repo", level="error")
            return
        from src.viewmodels.commands import CherryPickCommand

        self._log("cherry-pick", f"Cherry-pick+commit {sha[:7].rstrip()}")
        command = CherryPickCommand(self._repo_manager, sha, auto_commit=True)
        try:
            self._command_processor.execute(command)
        except MergeConflictError as exc:
            self._log("cherry-pick", f"Cherry-pick {sha[:7]!r} produced conflicts", level="warn")
            self._set_conflict_state(
                "cherry-pick",
                conflicting_paths=exc.conflicting_paths,
                sha=sha,
            )
            return
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("cherry-pick", f"Cherry-pick {sha[:7]!r} failed: {exc}", level="error")
            return
        self._refresh_all_views()
        self._log("cherry-pick", f"Cherry-pick {sha[:7]!r} committed")

    @_guard_mutation
    def drop_commit(self, sha: str) -> None:
        """Drop ``sha`` from the current branch via :class:`DropCommitCommand`.

        Undoable through the command processor (reset to the captured
        pre-drop HEAD). A conflicting replay surfaces the rebase
        conflict state.
        """
        if self.remote.tab:
            self.remote.drop_commit(sha)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("drop", f"Drop {sha[:7]!r} failed: no repo", level="error")
            return
        from src.viewmodels.commands import DropCommitCommand

        self._log("drop", f"Drop commit {sha[:7].rstrip()}")
        command = DropCommitCommand(self._repo_manager, sha)
        if self._async_enabled:
            self._run_async(command, self._refresh_all_views, log_tag="drop")
            return
        try:
            self._command_processor.execute(command)
        except RebaseConflictError as exc:
            from src.core.operations import conflicting_paths

            self._log("drop", f"Drop {sha[:7]!r} produced conflicts", level="warn")
            self._set_conflict_state(
                "rebase",
                conflicting_paths=conflicting_paths(self._repo_manager),
                op="drop",
                sha=sha,
            )
            self.error_occurred.emit(str(exc))
            return
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("drop", f"Drop {sha[:7]!r} failed: {exc}", level="error")
            return
        self._refresh_all_views()
        self._log("drop", f"Drop {sha[:7]!r} succeeded")

    @_guard_mutation
    def edit_commit_message(self, sha: str, message: str) -> None:
        """Rewrite ``sha``'s message via :class:`EditCommitMessageCommand`."""
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("reword", f"Edit message {sha[:7]!r} failed: no repo", level="error")
            return
        from src.viewmodels.commands import EditCommitMessageCommand

        self._log("reword", f"Edit message of {sha[:7].rstrip()}")
        command = EditCommitMessageCommand(self._repo_manager, sha, message)
        if self._async_enabled:
            self._run_async(command, self._refresh_all_views, log_tag="reword")
            return
        try:
            self._command_processor.execute(command)
        except RebaseConflictError as exc:
            self._on_async_failed(command, exc, log_tag="reword")
            return
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("reword", f"Edit message {sha[:7]!r} failed: {exc}", level="error")
            return
        self._refresh_all_views()
        self._log("reword", f"Edit message {sha[:7]!r} succeeded")

    def is_commit_pushed(self, sha: str) -> bool:
        """Return ``True`` when ``sha`` is reachable from any remote ref.

        Non-mutating query used by the UI to warn before history
        rewrites (drop / reword / squash) on published commits.
        """
        if self._repo_manager is None or not self._repo_manager.is_open:
            return False
        from src.core.operations import is_commit_pushed as _is_pushed

        try:
            return _is_pushed(self._repo_manager, sha)
        except GitError:
            return False

    def branch_of_commit(self, sha: str) -> BranchAttribution | None:
        """Return the branch attribution for ``sha``, or ``None``.

        Non-mutating query for the commit detail panel's "Branch:"
        line; ``None`` when no repository is open or the sha is
        unknown (e.g. the synthetic WIP row).  The ``certain`` flag
        tells the UI whether the name is a structural fact
        (first-parent chain) or a nearest-ref reconstruction.
        """
        if self._repo_manager is None or not self._repo_manager.is_open:
            return None
        if sha in self._branch_of_commit_cache:
            return self._branch_of_commit_cache[sha]
        from src.core.operations import branch_of_commit as _branch_of

        try:
            result = _branch_of(self._repo_manager, sha)
        except GitError:
            result = None
        self._branch_of_commit_cache[sha] = result
        return result

    # ----- commit-detail loading (right panel, R4 perf) ----------------

    _COMMIT_DETAIL_CACHE_SIZE = 32
    _COMMIT_DIFF_CACHE_SIZE = 24

    def _activity_begin(self) -> None:
        """Mark the start of a lightweight background read (spinner only)."""
        self._activity_count += 1
        if self._activity_count == 1:
            self.activity_changed.emit(True)

    def _activity_end(self) -> None:
        if self._activity_count > 0:
            self._activity_count -= 1
        if self._activity_count == 0:
            self.activity_changed.emit(False)

    @staticmethod
    def _compute_commit_detail(
        mgr: RepositoryManager, sha: str,
    ) -> tuple[object, list, BranchAttribution | None]:
        """Read ``(info, changes, attribution)`` for ``sha`` from *mgr*.

        Pure read — safe to run on a worker with a worker-owned manager.
        Errors degrade gracefully: an unknown SHA yields ``None`` info
        (the panel renders its empty state), a failed tree diff yields
        an empty file list, a failed attribution yields ``None``.
        """
        try:
            info = mgr.get_commit(sha)
        except GitError:
            info = None
        if info is None:
            return None, [], None
        try:
            changes = mgr.get_commit_changes(info.sha, include_line_stats=True)
        except GitError:
            changes = []
        from src.core.operations import branch_of_commit as _branch_of

        try:
            attr = _branch_of(mgr, sha)
        except GitError:
            attr = None
        return info, changes, attr

    def _store_commit_detail(
        self,
        sha: str,
        info: object,
        changes: list,
        attr: BranchAttribution | None,
    ) -> None:
        self._commit_detail_cache[sha] = (info, changes, attr)
        self._commit_detail_cache.move_to_end(sha)
        while len(self._commit_detail_cache) > self._COMMIT_DETAIL_CACHE_SIZE:
            self._commit_detail_cache.popitem(last=False)
        # Warm the attribution cache so the panel's ``branch_of_commit``
        # call during ``_populate`` never re-runs the git subprocesses.
        self._branch_of_commit_cache[sha] = attr

    def request_commit_detail(self, sha: str) -> None:
        """Load the right-panel data for ``sha`` and emit ``commit_detail_ready``.

        Serving order: LRU cache (instant) → inline compute when
        ``async_enabled`` is False (tests keep the old synchronous
        contract) → worker thread with a worker-owned
        :class:`RepositoryManager` (production). The worker path keeps
        the ~0.6 s of git subprocesses plus the tree diff off the UI
        thread; ``activity_changed`` drives the status-bar spinner
        while it runs.
        """
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.commit_detail_ready.emit(sha, None, [])
            return
        cached = self._commit_detail_cache.get(sha)
        if cached is not None:
            self._commit_detail_cache.move_to_end(sha)
            info, changes, _attr = cached
            self.commit_detail_ready.emit(sha, info, changes)
            return
        if not self._async_enabled:
            info, changes, attr = self._compute_commit_detail(self._repo_manager, sha)
            self._store_commit_detail(sha, info, changes, attr)
            self.commit_detail_ready.emit(sha, info, changes)
            return

        repo_path = self._repo_manager.path
        generation = self._async_generation
        self._activity_begin()

        def _work(
            repo_path: str = repo_path,
            sha: str = sha,
        ) -> tuple[object, list, BranchAttribution | None]:
            worker_repo = RepositoryManager()
            worker_repo.open(repo_path)
            try:
                return MainViewModel._compute_commit_detail(worker_repo, sha)
            finally:
                worker_repo.close()

        def _on_result(result: object) -> None:
            if not isValid(self):
                return
            self._activity_end()
            if generation != self._async_generation:
                return
            info, changes, attr = result  # type: ignore[misc]
            self._store_commit_detail(sha, info, changes, attr)
            self.commit_detail_ready.emit(sha, info, changes)

        def _on_failure(exc: object) -> None:
            if not isValid(self):
                return
            self._activity_end()
            if generation != self._async_generation:
                return
            self.error_occurred.emit(str(exc))

        worker = AsyncWorker(_work)
        worker.signals.finished.connect(_on_result)
        worker.signals.failed.connect(_on_failure)
        self._active_workers.add(worker)
        worker.signals.lifespan_finished.connect(
            lambda w=worker: self._on_async_finished(w),
        )
        QThreadPool.globalInstance().start(worker)

    def set_image_diff_enabled(self, enabled: bool) -> None:
        """Route existing WIP and commit gestures to a two-sided viewer when available."""
        if self._image_diff_enabled != enabled:
            self.cancel_file_image()
            self._image_diff_enabled = enabled

    @Slot()
    def cancel_file_image(self) -> None:
        """Discard a pending image result when the selection is cleared or replaced."""
        self._image_request_id += 1
        self._image_diff_loader.invalidate()

    def request_image_diff(
        self, path: str, *, staged: bool = False, sha: str | None = None,
        old_path: str | None = None, parent_index: int = 0,
    ) -> None:
        """Read and decode both versions together. Never publish a partial stale pair."""
        self._image_request_id += 1
        manager = self._repo_manager
        if manager is None or not manager.is_open:
            self.image_diff_ready.emit(path, None, "No repository open.")
            return
        key = (self._async_generation, self._image_request_id, path)
        repo_path = manager.path

        def read() -> ImageDiff:
            return load_file_image_diff(
                repo_path, path, staged=staged, sha=sha,
                old_path=old_path, parent_index=parent_index,
            )

        if self._async_enabled:
            self._image_diff_loader.submit(key, read)
            return
        try:
            pair = read()
        except GitError as exc:
            self._on_image_diff_failed(key, exc)
        else:
            self._on_image_diff_loaded(key, pair)

    @Slot(object, object)
    def _on_image_diff_loaded(self, key: tuple, pair: ImageDiff) -> None:
        generation, request_id, path = key
        if generation == self._async_generation and request_id == self._image_request_id:
            self.image_diff_ready.emit(path, pair, "")

    @Slot(object, object)
    def _on_image_diff_failed(self, key: tuple, exc: object) -> None:
        generation, request_id, path = key
        if generation == self._async_generation and request_id == self._image_request_id:
            message = f"Failed to compare {path!r}: {exc}"
            self.image_diff_ready.emit(path, None, message)
            self.error_occurred.emit(message)

    def request_file_image(
        self, path: str, *, staged: bool = False, sha: str | None = None,
        old_path: str | None = None, parent_index: int = 0,
    ) -> None:
        """Read and decode the selected image version off the GUI thread in production."""
        if self._image_diff_enabled:
            self.request_image_diff(
                path, staged=staged, sha=sha, old_path=old_path, parent_index=parent_index,
            )
            return
        self.cancel_file_image()
        request_id = self._image_request_id
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.file_image_ready.emit(path, None, "No repository open.")
            return

        def _read(manager: RepositoryManager) -> ImagePreview:
            content = manager.read_file_content(path, staged=staged, sha=sha)
            version = sha[:7] if sha is not None else ("Staged" if staged else "Working tree")
            if content.before_deletion:
                version += " · before deletion"
            return ImagePreview(decode_image(content.data), version, len(content.data))

        def _publish_error(exc: object) -> None:
            message = f"Failed to preview {path!r}: {exc}"
            self.file_image_ready.emit(path, None, message)
            self.error_occurred.emit(message)

        if not self._async_enabled:
            try:
                preview = _read(self._repo_manager)
            except GitError as exc:
                _publish_error(exc)
            else:
                self.file_image_ready.emit(path, preview, "")
            return

        repo_path = self._repo_manager.path
        generation = self._async_generation
        self._activity_begin()

        def _work() -> ImagePreview:
            manager = RepositoryManager()
            try:
                manager.open(repo_path)
                return _read(manager)
            finally:
                manager.close()

        def _finish_current() -> bool:
            if not isValid(self) or generation != self._async_generation:
                return False
            self._activity_end()
            return request_id == self._image_request_id

        def _on_result(preview: ImagePreview) -> None:
            if _finish_current():
                self.file_image_ready.emit(path, preview, "")

        def _on_failure(exc: object) -> None:
            if _finish_current():
                _publish_error(exc)

        worker = AsyncWorker(_work)
        worker.signals.finished.connect(_on_result)
        worker.signals.failed.connect(_on_failure)
        self._active_workers.add(worker)
        worker.signals.lifespan_finished.connect(
            lambda w=worker: self._on_async_finished(w),
        )
        QThreadPool.globalInstance().start(worker)

    def request_commit_file_diff(
        self, sha: str, path: str, context_lines: int = 3,
    ) -> None:
        """Load the unified diff for ``path`` in ``sha`` and emit
        ``commit_file_diff_ready``.

        Same serving order as :meth:`request_commit_detail`. A failure
        surfaces via :attr:`error_occurred` and an empty diff text —
        matching the panel's previous behaviour of rendering an empty
        diff on :class:`GitError`.
        """
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.commit_file_diff_ready.emit(sha, path, "", context_lines)
            return
        key = (sha, path, context_lines)
        cached = self._commit_diff_cache.get(key)
        if cached is not None:
            self._commit_diff_loader.invalidate()
            self._commit_diff_cache.move_to_end(key)
            self.commit_file_diff_ready.emit(sha, path, cached, context_lines)
            return
        if not self._async_enabled:
            try:
                text = self._compute_file_diff(
                    self._repo_manager, sha, path, context_lines,
                )
            except GitError as exc:
                self.error_occurred.emit(f"Failed to diff {path!r}: {exc}")
                text = ""
            self._store_file_diff(key, text)
            self.commit_file_diff_ready.emit(sha, path, text, context_lines)
            return

        repo_path = self._repo_manager.path

        def _work() -> str:
            worker_repo = RepositoryManager(repo_path)
            try:
                return MainViewModel._compute_file_diff(worker_repo, sha, path, context_lines)
            finally:
                worker_repo.close()

        self._commit_diff_loader.submit(key, _work)

    def cancel_commit_file_diff(self) -> None:
        self._commit_diff_loader.invalidate()

    @Slot(bool)
    def _on_commit_diff_busy(self, busy: bool) -> None:
        if busy:
            self._activity_begin()
        else:
            self._activity_end()

    @Slot(object, object)
    def _on_commit_diff_loaded(self, key: tuple, text: str) -> None:
        sha, path, context_lines = key
        self._store_file_diff(key, text)
        self.commit_file_diff_ready.emit(sha, path, text, context_lines)

    @Slot(object, object)
    def _on_commit_diff_failed(self, key: tuple, error: object) -> None:
        sha, path, context_lines = key
        self.error_occurred.emit(f"Failed to diff {path!r}: {error}")
        self.commit_file_diff_ready.emit(sha, path, "", context_lines)

    @staticmethod
    def _compute_file_diff(
        mgr: RepositoryManager, sha: str, path: str, context_lines: int,
    ) -> str:
        from src.core.operations import commit_file_diff_text

        return commit_file_diff_text(mgr, sha, path, context_lines=context_lines)

    def _store_file_diff(self, key: tuple[str, str, int], text: str) -> None:
        self._commit_diff_cache[key] = text
        self._commit_diff_cache.move_to_end(key)
        while len(self._commit_diff_cache) > self._COMMIT_DIFF_CACHE_SIZE:
            self._commit_diff_cache.popitem(last=False)

    @_guard_mutation
    def squash_commits(self, shas: list[str], message: str) -> None:
        """Squash a contiguous chain of commits via :class:`SquashCommitsCommand`.

        ``shas`` are ordered newest → oldest (graph selection order).
        A conflicting replay surfaces the rebase conflict state.
        """
        if self.remote.tab:
            self.remote.squash_commits(shas, message)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("squash", "Squash failed: no repo", level="error")
            return
        from src.viewmodels.commands import SquashCommitsCommand

        self._log("squash", f"Squash {len(shas)} commits")
        command = SquashCommitsCommand(self._repo_manager, shas, message)
        if self._async_enabled:
            self._run_async(command, self._refresh_all_views, log_tag="squash")
            return
        try:
            self._command_processor.execute(command)
        except RebaseConflictError as exc:
            from src.core.operations import conflicting_paths

            self._log("squash", "Squash produced conflicts", level="warn")
            self._set_conflict_state(
                "rebase",
                conflicting_paths=conflicting_paths(self._repo_manager),
                op="squash",
            )
            self.error_occurred.emit(str(exc))
            return
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("squash", f"Squash failed: {exc}", level="error")
            return
        self._refresh_all_views()
        self._log("squash", f"Squash {len(shas)} commits succeeded")

    @_guard_mutation
    def revert(self, sha: str) -> None:
        """Revert ``sha`` via :class:`RevertCommand`.

        Mirrors :meth:`cherry_pick` — stages the inverse change but
        does not commit.
        """
        if self.remote.tab:
            self.remote.revert(sha)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("revert", f"Revert {sha[:7]!r} failed: no repo", level="error")
            return
        from src.viewmodels.commands import RevertCommand

        self._log("revert", f"Revert {sha[:7].rstrip()}")
        command = RevertCommand(self._repo_manager, sha)
        try:
            self._command_processor.execute(command)
        except MergeConflictError as exc:
            self._log("revert", f"Revert {sha[:7]!r} produced conflicts", level="warn")
            self._set_conflict_state(
                "revert",
                conflicting_paths=exc.conflicting_paths,
                sha=sha,
            )
            return
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("revert", f"Revert {sha[:7]!r} failed: {exc}", level="error")
            return
        self._commit_panel_view_model.refresh_status()
        self._log("revert", f"Revert {sha[:7]!r} staged")

    @_guard_mutation
    def revert_commit(self, sha: str, mainline: int = 0) -> None:
        """Create an inverse commit on the current branch from the graph menu."""
        if self.remote.tab:
            self.remote.revert_commit(sha, mainline)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        from src.viewmodels.commands import RevertCommitCommand

        config = load_config(self._config_path or default_config_path())
        command = RevertCommitCommand(
            self._repo_manager, sha, author=load_author_signature(config), mainline=mainline,
        )
        self._log("revert", f"Revert commit {sha[:7]}")
        self._execute_revert_command(command)

    def _execute_revert_command(self, command: object) -> None:
        from src.viewmodels.commands import AbortRevertCommand

        def succeeded() -> None:
            self._clear_conflict_state()
            self._refresh_all_views()
            message = (
                "Revert aborted" if isinstance(command, AbortRevertCommand) else "Revert completed"
            )
            self._log("revert", message)

        if self._async_enabled:
            self._run_async(command, succeeded, log_tag="revert")
            return
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self._on_async_failed(command, exc, log_tag="revert")
            return
        succeeded()

    @_guard_mutation
    def abort_revert(self) -> None:
        """Cancel the pending revert through the mutation command processor."""
        if self.remote.tab:
            self.remote.abort_operation("revert")
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        from src.viewmodels.commands import AbortRevertCommand

        self._execute_revert_command(AbortRevertCommand(self._repo_manager))

    def abort_merge(self) -> None:
        """Abort the in-progress merge (``git merge --abort``).

        Not a :class:`GitCommand` — this is a runtime escape hatch, not
        a step in the undo history. Clears the conflict state on
        success.
        """
        if self.remote.tab:
            self.remote.abort_operation("merge")
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        from src.core.operations import abort_merge as core_abort_merge

        self._log("merge", "Aborting in-progress merge")
        try:
            core_abort_merge(self._repo_manager)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("merge", f"Abort merge failed: {exc}", level="error")
            return
        self._clear_conflict_state()
        self._refresh_all_views()
        self._log("merge", "Merge aborted")

    def abort_rebase(self) -> None:
        """Abort the in-progress rebase (``git rebase --abort``)."""
        if self.remote.tab:
            self.remote.abort_operation("rebase")
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        if self._is_busy:
            self.error_occurred.emit("Another operation is in progress.")
            return
        if self._resume_interactive_rebase(abort=True):
            return
        self._log("rebase", "Aborting in-progress rebase")

        def aborted() -> None:
            self._clear_conflict_state()
            self._refresh_all_views()
            self._log("rebase", "Rebase aborted")

        self._execute_wip_command(AbortRebaseCommand(self._repo_manager), aborted, "rebase")

    # ----- stash: push / pop / apply / drop -----------------------------

    def _report_stash_save_error(
        self, error: GitError, action: str, *, refresh: bool = False,
    ) -> None:
        if refresh or isinstance(error, StashSaveError):
            # A save can fail after creating a stash and removing some files.
            # Reject an older status worker before publishing the actual state.
            self._invalidate_worktree_refresh()
            try:
                self._refresh_all_views()
            except GitError as refresh_error:
                self._log("stash", f"Refresh after failed stash: {refresh_error}", level="error")
        self.error_occurred.emit(str(error))
        details = error.details if isinstance(error, StashSaveError) else str(error)
        self._log("stash", f"{action} failed: {error}\nDetails: {details}", level="error")

    def stash_push(self, message: str = "WIP") -> bool:
        """Push the current WIP onto the stash list via :class:`StashPushCommand`.

        A no-op (returns ``False``) when there is nothing to stash —
        the command still runs through the processor, but the undo
        path is a no-op so the user does not see a confusing "undo
        did nothing" entry in the history.

        Returns ``True`` on success, ``False`` on failure.
        """
        if self.remote.tab:
            return self.remote.stash_push(message)
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("stash", "Stash push failed: no repository", level="error")
            return False
        if self._is_busy:
            self.error_occurred.emit("Another operation is already in progress.")
            return False
        from src.viewmodels.commands import StashPushCommand

        self._log("stash", f"Stash push — message: {message[:60]!r}")
        command = StashPushCommand(self._repo_manager, message)
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self._report_stash_save_error(exc, "Stash push")
            return False
        self._refresh_all_views()
        self._log("stash", "Stash push succeeded")
        return True

    def stash_pop(self, index: int = 0) -> bool:
        """Apply and drop the stash at ``index`` via :class:`StashPopCommand`."""
        if self.remote.tab:
            return self.remote.stash_pop(index)
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("stash", f"Stash pop @{index} failed: no repository", level="error")
            return False
        if self._is_busy:
            self.error_occurred.emit("Another operation is already in progress.")
            return False
        from src.viewmodels.commands import StashPopCommand

        self._log("stash", f"Stash pop @{{{index}}}")
        command = StashPopCommand(self._repo_manager, index)
        try:
            self._command_processor.execute(command)
        except MergeConflictError as exc:
            # Pop left conflicts — surface them to the user.
            self.error_occurred.emit(str(exc))
            self._log("stash", "Stash pop produced conflicts", level="warn")
            self._refresh_all_views()
            return False
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("stash", f"Stash pop failed: {exc}", level="error")
            return False
        self._refresh_all_views()
        self._log("stash", f"Stash pop @{{{index}}} succeeded")
        return True

    def stash_apply(self, index: int = 0) -> bool:
        """Apply the stash at ``index`` without dropping it via :class:`StashApplyCommand`."""
        if self.remote.tab:
            return self.remote.stash_apply(index)
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("stash", f"Stash apply @{index} failed: no repository", level="error")
            return False
        if self._is_busy:
            self.error_occurred.emit("Another operation is already in progress.")
            return False
        from src.viewmodels.commands import StashApplyCommand

        self._log("stash", f"Stash apply @{{{index}}}")
        command = StashApplyCommand(self._repo_manager, index)
        try:
            self._command_processor.execute(command)
        except MergeConflictError as exc:
            self.error_occurred.emit(str(exc))
            self._log("stash", "Stash apply produced conflicts", level="warn")
            self._refresh_all_views()
            return False
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("stash", f"Stash apply failed: {exc}", level="error")
            return False
        self._refresh_all_views()
        self._log("stash", f"Stash apply @{{{index}}} succeeded")
        return True

    def stash_drop(self, index: int = 0) -> bool:
        """Drop the stash at ``index`` via :class:`StashDropCommand`."""
        if self.remote.tab:
            return self.remote.stash_drop(index)
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("stash", f"Stash drop @{index} failed: no repository", level="error")
            return False
        if self._is_busy:
            self.error_occurred.emit("Another operation is already in progress.")
            return False
        from src.viewmodels.commands import StashDropCommand

        self._log("stash", f"Stash drop @{{{index}}}")
        command = StashDropCommand(self._repo_manager, index)
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("stash", f"Stash drop failed: {exc}", level="error")
            return False
        self._refresh_all_views()
        self._log("stash", f"Stash drop @{{{index}}} succeeded")
        return True

    def stash_push_staged(self, message: str = "WIP staged") -> bool:
        """Stash only the *staged* changes via :class:`StashPushStagedCommand`.

        A successful no-op (returns ``True``) when there are no staged
        files; the command is still pushed onto the undo stack so the
        user can see the attempt in the history. The undo path is
        safe — when no stash was actually created, undo is a no-op.
        """
        if self.remote.tab:
            return self.remote.stash_push_staged(message)
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("stash", "Stash staged failed: no repository", level="error")
            return False
        if self._is_busy:
            self.error_occurred.emit("Another operation is already in progress.")
            return False
        from src.viewmodels.commands import StashPushStagedCommand

        self._log("stash", f"Stash staged — message: {message[:60]!r}")
        command = StashPushStagedCommand(self._repo_manager, message)
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self._report_stash_save_error(exc, "Stash staged")
            return False
        self._refresh_all_views()
        self._log("stash", "Stash staged succeeded")
        return True

    def is_stash_sha(self, sha: str) -> bool:
        """Return ``True`` if ``sha`` corresponds to a stash entry."""
        if self.remote.tab:
            return self.remote.stash_for_sha(sha) is not None
        if self._repo_manager is None or not self._repo_manager.is_open:
            return False
        stash_list = self._repo_manager.stash_list
        return any(s.sha == sha for s in stash_list)

    @_guard_mutation
    def apply_stash_file(self, stash_sha: str, path: str) -> None:
        """Apply a single file from the stash identified by ``stash_sha``.

        Reads the file's content from the stash commit and writes it to
        the working tree. The file is also staged so the user can review
        and commit it.
        """
        if self.remote.tab:
            self.remote.apply_stash_file(stash_sha, path)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        from src.core.operations import apply_file_from_stash

        self._log("stash", f"Apply file {path!r} from stash {stash_sha[:8]!r}")
        try:
            apply_file_from_stash(self._repo_manager, stash_sha, path)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("stash", f"Apply stash file {path!r} failed: {exc}", level="error")
            return
        self._commit_panel_view_model.refresh_status()
        self._log("stash", f"Applied {path!r} from stash {stash_sha[:8]!r}")

    @_guard_mutation
    def apply_stash_files(self, stash_sha: str, paths: list[str]) -> None:
        """Apply several files from the stash in one batch.

        Multi-file counterpart of :meth:`apply_stash_file`. Each path is
        applied in turn; the first failure surfaces through
        :attr:`error_occurred` and the loop stops so the user can react
        before the working tree is half-overwritten. The status is
        refreshed once at the end (instead of once per file) so a
        large batch does not stall the UI.

        The right-click *Apply N stashed files* action in the
        commit-detail panel routes through this verb.
        """
        if self.remote.tab:
            self.remote.apply_stash_files(stash_sha, paths)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        if not paths:
            return
        from src.core.operations import apply_file_from_stash

        self._log(
            "stash",
            f"Apply {len(paths)} file(s) from stash {stash_sha[:8]!r}: "
            f"{', '.join(paths[:6])}"
            + ("…" if len(paths) > 6 else ""),
        )
        applied: list[str] = []
        for path in paths:
            try:
                apply_file_from_stash(self._repo_manager, stash_sha, path)
            except GitError as exc:
                self.error_occurred.emit(str(exc))
                self._log(
                    "stash",
                    f"Apply stash file {path!r} failed after "
                    f"{len(applied)} successful apply(ies): {exc}",
                    level="error",
                )
                return
            applied.append(path)
        self._commit_panel_view_model.refresh_status()
        self._log(
            "stash",
            f"Applied {len(applied)} file(s) from stash {stash_sha[:8]!r}",
        )

    # ----- remotes: push / pull / fetch / add / remove / clone ---------

    def remote_targets(self) -> RemoteTargets:
        """One source of truth for menu labels, toolbar actions and the timer."""
        if self.remote.tab:
            return self.remote.remote_targets()
        if self._repo_manager is None or not self._repo_manager.is_open:
            return RemoteTargets()
        try:
            return remote_targets(self._repo_manager)
        except GitError as exc:
            self._log("remote", str(exc), level="error")
            return RemoteTargets(push_error=str(exc))

    def remote_commit_counts(self, targets: RemoteTargets) -> tuple[int | None, int | None]:
        """Return incoming and outgoing counts only for a matching tracking ref."""
        if not targets.branch or not targets.fetch or not targets.upstream:
            return None, None
        upstream = f"{targets.fetch}/{targets.upstream}"
        panel = self.remote.branches if self.remote.tab else self._branch_panel_view_model
        head = panel.current_branch()
        if not head or head.name != targets.branch or head.upstream != upstream:
            return None, None
        # A fork can pull from upstream/main but push to origin/topic.
        same_target = (targets.push_remote == targets.fetch
                       and targets.push_branch == targets.upstream)
        return head.behind, head.ahead if same_target else None

    @staticmethod
    def remote_action_labels(targets: RemoteTargets) -> dict[str, str]:
        push_label = "Push"
        if targets.push_branch:
            push_label = f"Push to {targets.push_remote}/{targets.push_branch}"
        elif targets.branch and not targets.upstream:
            push_label = "Publish Branch…"
        return {
            "fetch": f"Fetch from {targets.fetch}" if targets.fetch else "Fetch",
            "pull": f"Pull from {targets.fetch}/{targets.upstream}" if targets.upstream else "Pull",
            "push": push_label,
        }

    def run_remote_action(self, action: str, shown: RemoteTargets) -> None:
        """Never silently substitute a different destination after opening a menu."""
        if shown != self.remote_targets():
            self.error_occurred.emit("Remote settings or branch changed. Review the target again.")
            if not self.remote.tab:
                self._branch_panel_view_model.refresh()
            return
        if action == "fetch":
            if not shown.fetch:
                self.error_occurred.emit("Choose a remote or set an upstream before fetching.")
                return
            self.fetch_changes(shown.fetch)
        elif action == "pull":
            if not shown.upstream:
                self.error_occurred.emit("Check out a branch with a configured upstream to pull.")
                return
            self.request_pull(shown)
        elif action == "push":
            if shown.branch and not shown.upstream:
                self.request_branch_publication()
                return
            if not shown.push_remote:
                self.error_occurred.emit(
                    shown.push_error or "Check out a local branch before pushing.",
                )
                return
            self.push_changes(shown.push_remote, shown.push_refspec)

    def request_branch_publication(self) -> None:
        """Ask the UI for an explicit new destination, without making a network request."""
        if self._is_busy:
            self.error_occurred.emit("Another operation is in progress.")
            return
        manager = self._repo_manager
        if self.remote.tab:
            if not self.remote.can_write:
                self.error_occurred.emit("Wait for the current operation or refresh first.")
                return
            manager = self.remote.snapshot.manager
        if manager is None:
            self.error_occurred.emit("No repository open.")
            return
        try:
            source = publication_source(manager)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            return
        self.publication_requested.emit(PublicationRequest(self._async_generation, source))

    @_guard_mutation
    def publish_branch(
        self, request: PublicationRequest, remote: str, branch: str, *, set_upstream: bool = False,
    ) -> None:
        manager = self._repo_manager
        if self.remote.tab and self.remote.snapshot:
            manager = self.remote.snapshot.manager
        if (
            manager is None or not manager.is_open or request.generation != self._async_generation
            or request.source.path != manager.path
        ):
            self.error_occurred.emit("Repository changed. Review publication again.")
            return
        error = request.validation_error(remote, branch)
        if error:
            self.error_occurred.emit(error)
            return
        if self.remote.tab:
            self.remote.publish_branch(request.source, remote, branch, set_upstream=set_upstream)
            return
        command = PublishBranchCommand(
            manager, request.source, remote, branch, set_upstream=set_upstream,
            ssh_key_path=self._ssh_key_path(),
            timeout=load_push_timeout(load_config(self._config_path or default_config_path())),
        )
        self._log("push", f"{command.name} at {request.source.sha[:12]}")

        def published() -> None:
            self._refresh_all_views()
            if command.warning:
                self.error_occurred.emit(command.warning)
                self._log("push", command.warning, level="warn")
                return
            result = f"Published {request.source.branch} to {remote}/{branch}."
            if set_upstream:
                result += " Upstream set."
            self._log("push", result)
            self.branch_published.emit(result)

        if self._async_enabled:
            self._run_async(command, published, log_tag="push")
            return
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("push", str(exc), level="error")
            return
        published()

    def push_changes(
        self,
        remote_name: str | None = None,
        refspec: str | None = None,
    ) -> None:
        """Push ``refspec`` to ``remote_name`` via :class:`PushCommand`.

        Always routed through :class:`AsyncWorker` when
        ``async_enabled`` is true (per DEVELOPMENT_RULES.md §3 — push
        is a network op and must not block the UI thread). On success
        the views are refreshed; on failure the error is surfaced via
        :attr:`error_occurred` and the command is not pushed.
        """
        if self.remote.tab:
            self.remote.push_changes(remote_name, refspec)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("push", f"Push to {remote_name!r} failed: no repository", level="error")
            return
        if self._is_busy:
            self.error_occurred.emit("Another operation is already in progress.")
            return

        if remote_name is None:
            target = self.remote_targets()
            if not target.push_remote:
                self.error_occurred.emit(
                    target.push_error or "Check out a local branch before pushing.",
                )
                return
            remote_name = target.push_remote
            refspec = refspec or target.push_refspec
        spec = refspec or "HEAD"
        destination = spec.rsplit(":", 1)[-1].removeprefix("refs/heads/")
        self._log("push", f"Push to {remote_name}/{destination} ({spec})")
        command = PushCommand(
            self._repo_manager, remote_name, refspec, ssh_key_path=self._ssh_key_path(),
            timeout=load_push_timeout(load_config(self._config_path or default_config_path())),
        )
        if self._async_enabled:
            self._run_async(
                command,
                on_success=lambda: self._refresh_all_views(),
                log_tag="push",
            )
            return
        self._execute_push_sync(command)

    @_guard_mutation
    def request_pull(self, shown: RemoteTargets) -> None:
        """Fetch the displayed source once before asking how to integrate it."""
        if self.remote.tab:
            if self._pending_pull is not None:
                self.error_occurred.emit("Finish reviewing the current pull first.")
                return
            self.remote.request_pull(shown)
            return
        manager = self._repo_manager
        if not manager or not manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        if manager.cli:
            self.error_occurred.emit("Pull is unavailable for SHA-256 repositories.")
            return
        if self._pending_pull is not None:
            self.error_occurred.emit("Finish reviewing the current pull first.")
            return
        if not shown.fetch or not shown.upstream:
            self.error_occurred.emit("Check out a branch with a configured upstream to pull.")
            return
        command = PreparePullCommand(manager, shown, self._ssh_key_path())
        self._log("pull", f"Fetching {shown.fetch}/{shown.upstream} for review")

        def fetched() -> None:
            # Fetch changes the graph and tracking refs even on Cancel.
            self._refresh_all_views()
            if manager is self._repo_manager and command.preview is not None:
                self._pending_pull = command.preview
                self.pull_preview_ready.emit(command.preview)

        if self._async_enabled:
            self._run_async(command, fetched, log_tag="pull")
            return
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("pull", str(exc), level="error")
            return
        fetched()

    def cancel_pull(self, preview: PullPreview) -> None:
        if self._pending_pull is preview:
            self._pending_pull = None
            if self._refresh_pending:
                QTimer.singleShot(0, self._retry_pending_refresh)

    @_guard_mutation
    def apply_pull(self, preview: PullPreview, strategy: str) -> None:
        """Consume this review once. The worker verifies both tips and the checkout again."""
        if (preview is not self._pending_pull or preview is None
                or not (self._repo_manager or self.remote.tab)):
            self.error_occurred.emit("Pull review expired. Review the current branch again.")
            return
        self._pending_pull = None
        if self.remote.tab:
            self.remote.apply_pull(preview, strategy)
            return
        self._start_pull(
            preview.remote, f"refs/heads/{preview.upstream}", strategy, preview=preview,
        )
        if not self._is_busy and self._refresh_pending:
            QTimer.singleShot(0, self._retry_pending_refresh)

    def pull_changes(
        self,
        remote_name: str | None = None,
        refspec: str | None = None,
        *,
        strategy: str = "merge",
    ) -> None:
        """Programmatic Pull. Interactive callers use request_pull and apply_pull."""
        if self.remote.tab:
            if self._pending_pull is not None:
                self.error_occurred.emit("Finish reviewing the current pull first.")
                return
            self.remote.pull_changes(remote_name, refspec, strategy=strategy)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("pull", f"Pull from {remote_name!r} failed: no repository", level="error")
            return
        if self._is_busy:
            self.error_occurred.emit("Another operation is already in progress.")
            return
        if self._pending_pull is not None:
            self.error_occurred.emit("Finish reviewing the current pull first.")
            return
        if self._repo_manager.cli:
            self.error_occurred.emit("Pull is unavailable for SHA-256 repositories.")
            return
        if remote_name is None:
            target = self.remote_targets()
            if not target.fetch or not target.upstream:
                self.error_occurred.emit("Check out a branch with a configured upstream to pull.")
                return
            remote_name = target.fetch
            refspec = refspec or f"refs/heads/{target.upstream}"
        self._start_pull(remote_name, refspec, strategy)

    def _start_pull(
        self, remote_name: str, refspec: str | None, strategy: str,
        *, preview: PullPreview | None = None,
    ) -> None:
        spec = refspec or "HEAD"
        source = f"{remote_name}/{spec.removeprefix('refs/heads/')}"
        self._log("pull", f"Pull from {source} ({strategy})")
        command = PullCommand(
            self._repo_manager, remote_name, refspec, strategy=strategy, preview=preview,
            ssh_key_path=None if preview else self._ssh_key_path(),
        )
        if self._async_enabled:
            self._run_async(
                command,
                on_success=lambda: self._after_pull(command),
                log_tag="pull",
            )
            return
        self._execute_pull_sync(command, remote_name, refspec)

    def fetch_changes(
        self,
        remote_name: str | None = None,
        refspec: str | None = None,
        *,
        silent: bool = False,
    ) -> None:
        """Fetch ``refspec`` from ``remote_name`` via :class:`FetchCommand`.

        Always routed through :class:`AsyncWorker` when
        ``async_enabled`` is true. ``silent=True`` (used by the auto-
        fetch timer) suppresses the error signal — a background fetch
        failure is logged, not flashed in front of the user.
        """
        if self.remote.tab:
            self.remote.fetch_changes(remote_name, refspec)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            if not silent:
                self.error_occurred.emit("No repository open.")
            return
        if self._is_busy:
            if not silent:
                self.error_occurred.emit("Another operation is in progress.")
            return

        if remote_name is None:
            remote_name = self.remote_targets().fetch
            if remote_name is None:
                if not silent:
                    self.error_occurred.emit("Choose a remote or set an upstream before fetching.")
                return
        spec = refspec or "all"
        if not silent:
            self._log("fetch", f"Fetch from {remote_name} ({spec})")
        command = FetchCommand(
            self._repo_manager, remote_name, refspec, ssh_key_path=self._ssh_key_path(),
        )
        if self._async_enabled:
            self._run_async(
                command,
                on_success=lambda: self._refresh_all_views(),
                silent_on_failure=silent,
                log_tag="fetch" if not silent else "",
            )
            return
        self._execute_fetch_sync(command, silent)

    def add_remote(self, name: str, url: str) -> None:
        """Add a remote in the current repository's session."""
        if self.remote.tab:
            self.remote.add_remote(name, url)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        from src.viewmodels.commands import AddRemoteCommand

        self._log("remote", f"Add remote {name!r} → {url}")
        command = AddRemoteCommand(self._repo_manager, name, url)
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("remote", f"Add remote {name!r} failed: {exc}", level="error")
            return
        self._branch_panel_view_model.refresh()
        self._log("remote", f"Remote {name!r} added")

    def remove_remote(self, name: str) -> None:
        """Remove a remote in the current repository's session."""
        if self.remote.tab:
            self.remote.remove_remote(name)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        from src.viewmodels.commands import RemoveRemoteCommand

        self._log("remote", f"Remove remote {name!r}")
        command = RemoveRemoteCommand(self._repo_manager, name)
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._log("remote", f"Remove remote {name!r} failed: {exc}", level="error")
            return
        self._branch_panel_view_model.refresh()
        self._log("remote", f"Remote {name!r} removed")

    def list_remotes(self) -> list[RemoteInfo]:
        """Return a snapshot of the configured remotes, or ``[]`` if none."""
        if self.remote.tab:
            return self.remote.list_remotes()
        if self._repo_manager is None or not self._repo_manager.is_open:
            return []
        from src.core.operations import list_remotes

        try:
            return list_remotes(self._repo_manager)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            return []

    @_guard_mutation
    def clone_remote(self, target: SshTarget, remote_path: str, url: str) -> None:
        """Create a checkout on the chosen host. Only the UI opens the resulting tab."""
        config = self.remote.remote_settings
        command = RemoteCloneCommand(
            target, remote_path, url, config["remote_call_timeout_s"],
            config["remote_op_timeout_s"], config["remote_control_master"],
        )
        self._run_async(
            command, lambda: self.remote_cloned.emit(target, remote_path), log_tag="remote clone",
        )

    def clone_repository(self, url: str, path: str) -> None:
        """Clone ``url`` to ``path`` via :class:`RepositoryManager.clone`.

        Routed through :class:`AsyncWorker` so a slow clone does not
        freeze the UI. On success the new repository is opened
        automatically; on failure the error is surfaced via
        :attr:`error_occurred` and no repository is bound.

        R2.2 C7 — the captured generation token bumps on every
        :meth:`set_repository`; if the user opens a *different*
        repository while the clone is in flight, the worker's late
        result is dropped silently instead of overwriting the new
        VM state.
        """
        if self._session_disposed:
            return
        if self._is_busy:
            self.error_occurred.emit("Another operation is already in progress.")
            return
        self._log("clone", f"Cloning {url} → {path}")
        if not self._async_enabled:
            self._execute_clone_sync(url, path)
            return
        # Capture generation so a late-arriving success/failure does
        # not bleed into the VM after the user opened a different
        # repo (R2.2 C7).
        generation = self._async_generation

        def _work() -> None:
            manager = RepositoryManager()
            ssh_key = self._ssh_key_path()
            try:
                manager.clone(url, path, ssh_key_path=ssh_key)
            finally:
                manager.close()

        def _on_success(_: object) -> None:
            self._on_async_finished(worker)
            if not isValid(self) or generation != self._async_generation:
                # Stale — drop silently.
                return
            if self._session_bound:
                self._log("clone", f"Clone finished: {url} → {path}")
                self.local_cloned.emit(path)
                return
            try:
                manager = RepositoryManager(path)
            except (RepositoryNotFoundError, GitError) as exc:
                self.error_occurred.emit(str(exc))
                self._log("clone", f"Clone succeeded but open failed: {exc}", level="error")
                return
            # The async worker has already returned; pass ``force=True``
            # so the (defensive) busy-guard does not refuse our own
            # success-handler call site.
            self.set_repository(manager, force=True)
            self._log("clone", f"Clone finished: {url} → {path}")

        def _on_failure(exc: object) -> None:
            self._on_async_finished(worker)
            if not isValid(self) or generation != self._async_generation:
                # Stale — drop silently.
                return
            self.error_occurred.emit(str(exc))
            self._log("clone", f"Clone failed: {exc}", level="error")

        worker = AsyncWorker(_work)
        worker.signals.finished.connect(_on_success)
        worker.signals.failed.connect(_on_failure)
        self._active_workers.add(worker)
        worker.signals.lifespan_finished.connect(
            lambda w=worker: self._on_async_finished(w),
        )
        self._mutation_worker = worker
        self.active_remote_operation = "clone"
        self._is_busy = True
        self.busy_changed.emit(True)
        self._mutation_pool.start(worker)

    # ----- auto-fetch timer --------------------------------------------

    def set_auto_fetch_enabled(self, enabled: bool) -> None:
        """Enable / disable the auto-fetch timer at runtime."""
        self._auto_fetch_enabled = enabled
        self._update_auto_fetch_timer()

    def is_auto_fetch_enabled(self) -> bool:
        return self._auto_fetch_enabled

    def set_auto_fetch_interval_ms(self, interval_ms: int) -> None:
        """Update the auto-fetch interval and restart the timer if active."""
        if interval_ms <= 0:
            # Treat as "disabled" — guard against config corruption.
            self._auto_fetch_enabled = False
            self._auto_fetch_interval_ms = 60_000
        else:
            self._auto_fetch_interval_ms = interval_ms
        self._auto_fetch_timer.setInterval(self._auto_fetch_interval_ms)
        self._update_auto_fetch_timer()

    def _update_auto_fetch_timer(self) -> None:
        """Start the timer iff a repository is open and the user opted in."""
        if (
            self._auto_fetch_enabled
            and self._repo_manager is not None
            and self._repo_manager.is_open
            and self._auto_fetch_interval_ms > 0
        ):
            if not self._auto_fetch_timer.isActive():
                self._auto_fetch_timer.start()
        elif self._auto_fetch_timer.isActive():
            self._auto_fetch_timer.stop()

    def _on_auto_fetch_tick(self) -> None:
        """Fetch the upstream remote, or the only configured remote, silently.

        Skipped when the working tree has uncommitted changes — a fetch
        into a dirty tree is pointless (the user cannot see the result
        until they commit or stash) and on large repos the status check
        may be slow enough to cause a UI hiccup.
        """
        if self._repo_manager is None or not self._repo_manager.is_open:
            return
        if (self._is_busy or self._pending_pull is not None
                or self._command_processor.sequence_active):
            return
        try:
            if self._repo_manager.get_raw_status():
                return  # working tree is dirty — skip auto-fetch
        except Exception:
            pass
        remote = self.remote_targets().fetch
        if remote:
            self.fetch_changes(remote, silent=True)

    @_guard_mutation
    def resolve_conflict(self, path: str, resolution: str) -> None:
        """Write ``resolution`` to ``path``, stage it, and check for more conflicts.

        When all conflicts in the current operation are resolved:

        * **merge** — finalize via :func:`complete_merge` (creates the
          merge commit with the standard message).
        * **rebase** — continue via :func:`complete_rebase_continue`.
          If more commits still conflict, the conflict state is left
          in place so the user can resolve the next round.
        * **revert from the graph** — commit the resolved inverse;
          Continue also accepts files resolved with an external editor.
        * **cherry-pick / staging-only revert** — clear the conflict
          state and let the user commit through the normal commit panel.

        On errors the failure is surfaced through
        :attr:`error_occurred` and the conflict state is unchanged.
        """
        self.resolve_conflict_bytes(path, resolution.encode("utf-8"))

    @_guard_mutation
    def resolve_conflict_bytes(self, path: str, resolution: bytes, *, snapshot=None) -> bool:
        """Stage exact bytes through a command, retaining encoding and line endings.

        The editor passes its original snapshot to reject external changes made
        while the draft was open. A failed save leaves that draft in the dialog.
        """
        if self.remote.tab:
            return self.remote.resolve_conflict_bytes(path, resolution, snapshot=snapshot)
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return False
        if self._conflict_state is None:
            self.error_occurred.emit("No conflict in progress.")
            return False
        if self._repo_manager.path is None:
            self.error_occurred.emit("Repository has no working directory.")
            return False
        if error := (self._conflict_state.get("interactive_rebase_error")
                     or self._conflict_state.get("patch_series_error")):
            self.error_occurred.emit(error)
            return False
        if self.interactive_rebase_mutating or self.patch_mutating:
            self.error_occurred.emit("Wait for the current step to finish.")
            return False
        from src.core.conflict_resolution import load_conflict
        from src.viewmodels.commands import ResolveConflictCommand

        self._log("conflict", f"Resolving conflict in {path!r}")

        try:
            if series := self._conflict_state.get("patch_series"):
                from src.core.patch_series import read_patch_series

                if read_patch_series(self._repo_manager) != series:
                    raise GitError("The patch series changed. Refresh the repository.")
            if expected := self._conflict_state.get("interactive_rebase"):
                from src.core.interactive_rebase import read_interactive_rebase

                if read_interactive_rebase(self._repo_manager) != expected:
                    raise GitError("The rebase step changed. Refresh the repository.")
            snapshot = snapshot or load_conflict(self._repo_manager, path)
            if snapshot.path != path:
                raise GitError("The resolution belongs to a different file.")
            self._command_processor.execute(
                ResolveConflictCommand(self._repo_manager, snapshot, resolution),
            )
        except GitError as exc:
            self.error_occurred.emit(f"Failed to resolve {path!r}: {exc}")
            self._log("conflict", f"Failed to write resolution for {path!r}: {exc}", level="error")
            return False

        self._finalize_resolved_path(path)
        return True

    def _finalize_resolved_path(self, path: str) -> None:
        """Drop ``path`` from the conflict list; finish the op when done."""
        from src.core.operations import conflicting_paths

        try:
            paths = conflicting_paths(self._repo_manager)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            return
        self._conflict_state["conflicting_paths"] = paths
        self._discard_conflict_editors(keep=paths)
        self.conflict_state_changed.emit(dict(self._conflict_state))
        if paths:
            self._commit_panel_view_model.refresh_status()
            self._log("conflict", f"Still {len(paths)} conflicting file(s) remaining")
            return

        operation = self._conflict_state.get("operation")
        if operation == "merge":
            # Prefer the recorded source *OID* — a ref name could have
            # been moved by a fetch while the merge sat unresolved.
            source = self._conflict_state.get("source_oid") or self._conflict_state.get(
                "source",
            )
            if not source:
                self.error_occurred.emit(
                    "Merge context is missing; cannot complete the merge. "
                    "Abort the merge and retry the operation.",
                )
                self._log("merge", "Complete merge failed: no source in conflict state",
                          level="error")
                return
            # Route the completion through the CommandProcessor so the
            # finished merge is undoable as its own command (review
            # finding: a merge completed after conflict resolution used
            # to be invisible to Undo).
            parent_oid = self._conflict_state.get("target_oid") or str(
                self._repo_manager.repo.head.target,
            )
            self.complete_merge_after_conflict(
                source,
                parent_oid=parent_oid,
                target=self._conflict_state.get("target"),
            )
            return
        if operation == "am":
            self._resume_patch_series()
            return
        if operation == "rebase":
            if self._resume_interactive_rebase():
                return
            command = ContinueRebaseCommand(self._repo_manager)

            def continued() -> None:
                self._restore_in_progress_operation()
                self._refresh_all_views()
                message = "Rebase continued" if self._conflict_state else "Rebase completed"
                self._log("rebase", message)

            if self._async_enabled:
                self._run_async(command, continued, log_tag="rebase")
                return
            try:
                self._command_processor.execute(command)
            except GitError as exc:
                self._on_async_failed(command, exc, log_tag="rebase")
                return
            continued()
            return
        if operation == "revert" and self._conflict_state.get("auto_commit"):
            from src.viewmodels.commands import RevertCommitCommand

            config = load_config(self._config_path or default_config_path())
            self._execute_revert_command(RevertCommitCommand(
                self._repo_manager, self._conflict_state["sha"], continue_revert=True,
                author=load_author_signature(config),
            ))
            return
        if operation in ("cherry-pick", "revert"):
            self._clear_conflict_state()
            self._commit_panel_view_model.refresh_status()
            self._log(operation, f"{operation} conflict resolved — staged, ready for commit")
            return
        self._clear_conflict_state()
        self._refresh_all_views()

    def request_continue_operation(self) -> None:
        """Keep one Continue click made during the activation refresh.

        Only the read-only repository load can defer this intent. Mutating
        operations still go through the normal busy guard. Bind the request
        to the repository and operation the user saw, and recheck Git before
        executing it so an externally completed merge is never repeated.
        """
        if self._repo_load_worker is None:
            self.continue_operation()
            return
        if self._continue_after_repo_load is not None:
            return
        manager = self._repo_manager
        state = self._conflict_state
        if manager is None or not manager.is_open or state is None:
            return
        from src.core.operations import is_rebase_in_progress, merge_head_oid

        generation = self._async_generation
        try:
            head_sha = manager.head_commit.sha
            merge_source = merge_head_oid(manager)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            return

        def continue_after_load() -> None:
            if (
                generation != self._async_generation
                or manager is not self._repo_manager
                or state is not self._conflict_state
            ):
                return
            try:
                operation = state.get("operation")
                if (
                    manager.head_commit.sha != head_sha
                    or merge_head_oid(manager) != merge_source
                    or (operation == "merge" and merge_source is None)
                    or (operation in ("rebase", "am") and not is_rebase_in_progress(manager))
                ):
                    self._restore_in_progress_operation()
                    self._log("conflict", "Pending Continue cancelled: Git operation changed")
                    return
            except GitError as exc:
                self.error_occurred.emit(str(exc))
                return
            self.continue_operation()

        self._continue_after_repo_load = continue_after_load
        self._log("conflict", "Continue queued until repository refresh completes")

    @_guard_mutation
    def continue_operation(self) -> None:
        """Finish the in-progress conflicted operation (Continue button).

        Re-reads the index first: when the user resolved files with an
        external editor instead of the in-app dialog, the VM's
        ``conflicting_paths`` list is stale.  Any real conflicts left
        in the index replace the list so the panel shows what still
        needs attention; with a clean index the operation is completed
        (merge → merge commit, rebase → ``git rebase --continue``).
        """
        if self.remote.tab:
            self.remote.continue_operation()
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        if self._conflict_state is None:
            self.error_occurred.emit("No conflict in progress.")
            return
        from src.core.operations import conflicting_paths

        try:
            remaining = conflicting_paths(self._repo_manager)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            return
        if remaining:
            self._conflict_state["conflicting_paths"] = remaining
            self.conflict_state_changed.emit(dict(self._conflict_state))
            self.error_occurred.emit(
                f"Cannot continue: {len(remaining)} conflicting file(s) "
                "still need resolution.",
            )
            return
        # The index is clean — every conflict was resolved (possibly
        # externally).  Pretend the last in-app resolution just landed:
        # the shared tail completes / continues the operation.
        self._conflict_state["conflicting_paths"] = []
        self._finalize_resolved_path(path="")

    @_guard_mutation
    def complete_merge_after_conflict(
        self,
        source: str,
        parent_oid: str | None = None,
        target: str | None = None,
    ) -> None:
        """Finalise a resolved merge via :class:`CompleteMergeCommand`.

        Constructs and executes :class:`CompleteMergeCommand`, which
        calls :func:`src.core.operations.complete_merge` to write the
        merge commit. The command captures ``parent_oid`` so undo
        can hard-reset HEAD and the worktree back to the pre-merge
        SHA — making the conflict-resolution flow reversible through
        the standard toolbar Undo.

        ``parent_oid`` defaults to ``self._repo_manager.repo.head.target``
        captured at call time (the pre-merge HEAD). The caller can
        override it (e.g. when the user reopens the dialog and the
        VM has already moved HEAD elsewhere) — passing an explicit
        value keeps the undo path anchored to the SHA the merge
        actually replaced.
        """
        if self.remote.tab:
            self.remote.complete_merge_after_conflict(source, parent_oid, target)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            self._log("merge", "Complete merge failed: no repository open", level="error")
            return
        if parent_oid is None:
            parent_oid = str(self._repo_manager.repo.head.target)
        from src.viewmodels.commands import CompleteMergeCommand

        self._log("merge", f"Complete merge (source={source!r}, parent={parent_oid[:7]})")
        command = CompleteMergeCommand(
            self._repo_manager,
            source=source,
            parent_oid=parent_oid,
            target=target,
        )
        try:
            self._command_processor.execute(command)
        except (GitError, MergeConflictError) as exc:
            self.error_occurred.emit(str(exc))
            self._log("merge", f"Complete merge failed: {exc}", level="error")
            return
        self._clear_conflict_state()
        self._refresh_all_views()
        self._log("merge", "Complete merge succeeded")

    def conflict_state(self) -> dict | None:
        """Return a copy of the current conflict state, or ``None``."""
        if self.remote.tab:
            return self.remote.conflict_state()
        return None if self._conflict_state is None else dict(self._conflict_state)

    def conflict_editor(self, path: str) -> ConflictEditorViewModel | None:
        """Keep each file's draft while navigating within the current operation."""
        if self.remote.tab:
            return self.remote.open_conflict(path)
        if (
            self._repo_manager is None or self._conflict_state is None
            or path not in self._conflict_state["conflicting_paths"]
        ):
            return None
        editor = self._conflict_editors.get(path)
        if editor is None or editor.snapshot is None:
            if editor is None:
                editor = ConflictEditorViewModel(self, self._config_path)
                self._conflict_editors[path] = editor
            editor.load(self._repo_manager, path)
        return editor

    def _discard_conflict_editors(self, keep: list[str] | tuple[str, ...] = ()) -> None:
        for path in list(self._conflict_editors):
            if path not in keep:
                editor = self._conflict_editors.pop(path)
                editor.cancel_ai()
                if not self._session_disposed:
                    editor.deleteLater()

    def has_conflict_editor(self, editor: ConflictEditorViewModel) -> bool:
        if self.remote.tab:
            return self.remote.has_conflict_editor(editor)
        return editor in self._conflict_editors.values()

    def _apply_conflict_state(self, state: dict | None) -> None:
        if state is None:
            self._clear_conflict_state()
            return
        current = self._conflict_state
        identity_fields = (
            "identity", "operation", "interactive_rebase", "interactive_rebase_error",
            "patch_series", "patch_series_error",
        )
        if current and all(current.get(key) == state.get(key) for key in identity_fields):
            paths = state["conflicting_paths"]
            if current["conflicting_paths"] != paths:
                current["conflicting_paths"] = paths
                self._discard_conflict_editors(keep=paths)
                self.conflict_state_changed.emit(dict(current))
            return
        self._set_conflict_state(**state)

    def is_busy(self) -> bool:
        """Return ``True`` while a long-running async operation is in progress."""
        return self._is_busy

    # ----- internals ---------------------------------------------------

    def _log(self, category: str, message: str, level: str = "info") -> None:
        """Emit a timestamped log line via :attr:`log_message`."""
        import datetime

        ts = datetime.datetime.now().strftime("%H:%M:%S")
        level_tag = {"info": "INFO ", "warn": "WARN ", "error": "ERROR"}.get(level, "INFO ")
        prefix = f"[{category}]" if category else ""
        self.log_message.emit(f"{ts} {level_tag}{prefix} {message}")

    def _on_command_processor_error(self, message: str) -> None:
        """Forward a :class:`CommandProcessor` failure to the user channel."""
        self.error_occurred.emit(message)
        self._log("command", f"Command failed: {message}", level="error")

    def _refresh_all_views(self) -> None:
        """Refresh graph, commit panel, and branch panel after a state change."""
        self._graph_view_model.refresh_graph()
        self._commit_panel_view_model.refresh_status()
        self._branch_panel_view_model.refresh()

    def _estimate_merge_size(self, source: str) -> int:
        """Return the number of files that differ between HEAD and ``source``.

        Used to decide whether a merge should run on a background
        thread. Returns 0 on any failure (off-by-default means we
        always run async as a safe default).
        """
        if self._repo_manager is None or not self._repo_manager.is_open:
            return 0
        try:
            r = self._repo_manager.repo
            if r.head_is_unborn:
                return 0
            try:
                source_commit = r.revparse_single(source).peel(__import__("pygit2").Commit)
            except (KeyError, GitError, ValueError):
                return 0
            head_tree = r[r.head.target].tree
            source_tree = source_commit.tree
            diff = r.diff(head_tree, source_tree)
            return sum(1 for _ in diff.deltas)
        except GitError:
            return 0

    def _run_ssh_command(self, command: GitCommand, action: str = "execute") -> None:
        """Use the session's mutation queue without ever opening the SSH path locally."""
        if self._session_disposed:
            return
        if self._is_busy or not self.remote.allows(command, action):
            self.remote.error_occurred.emit("Wait for the current operation or refresh first.")
            return
        processor = self._command_processor
        try:
            processor.check_allowed(command)
            work = self.remote.write_task(command, action)
        except GitError as exc:
            self.remote.error_occurred.emit(str(exc))
            return
        generation = self._async_generation

        def finish(result=None, error=None):
            if not isValid(self):
                return
            try:
                if generation != self._async_generation:
                    return
                if error is not None:
                    self.remote.write_failed(error)
                    self._log("ssh", f"{action} failed", level="error")
                    return
                # The command succeeded even if reloading the graph then failed.
                vars(command).update(result.state)
                if result.record:
                    processor.record_success(command, action)
                self._log("ssh", f"{action}: {command.name}")
                self.remote.write_succeeded(command, action, result)
            finally:
                self.remote.set_writing(False)
                self._on_async_finished(worker)
            # A dialog can immediately dispatch Apply. Release this tab's write
            # guard first and only expose a preview after refreshing its refs.
            if action != "execute" or result.warning or not result.snapshot:
                return
            if generation != self._async_generation or self.remote.snapshot is not result.snapshot:
                return
            if isinstance(command, PreparePullCommand) and command.preview is not None:
                self._pending_pull = command.preview
                self.pull_preview_ready.emit(command.preview)
            elif isinstance(command, PublishBranchCommand):
                self.branch_published.emit(f"Published {command.name.removeprefix('publish ')}")
            elif isinstance(command, PushCommand | FetchCommand):
                self.ssh_sync_finished.emit(f"SSH · {command.name} completed")

        worker = AsyncWorker(work)
        worker.signals.finished.connect(finish)
        worker.signals.failed.connect(lambda error: finish(error=error))
        worker.signals.lifespan_finished.connect(lambda: self._on_async_finished(worker))
        self._active_workers.add(worker)
        self._mutation_worker = worker
        self._is_busy = True
        self.checkout_activity = f"SSH · {command.name}"
        if action == "execute":
            if isinstance(command, PreparePullCommand | PullCommand):
                self.active_remote_operation = "pull"
            elif isinstance(command, PublishBranchCommand | PushCommand):
                self.active_remote_operation = "push"
            elif isinstance(command, FetchCommand):
                self.active_remote_operation = "fetch"
        self.remote.set_writing(True)
        self.busy_changed.emit(True)
        self._mutation_pool.start(worker)

    def _run_async(
        self,
        command: object,
        on_success: object,
        *,
        silent_on_failure: bool = False,
        log_tag: str = "",
        history_action: str = "execute",
    ) -> None:
        """Execute a command with its own repository handle on the mutation pool.

        Only command state and errors cross the thread boundary. History and
        Qt signals are updated on the GUI thread after execution completes.
        """
        import copy

        if self._is_busy or self._session_disposed:
            return
        try:
            self._command_processor.check_allowed(command)
        except GitError as exc:
            if isinstance(command, WorktreeCommand | RecoverBranchCommand):
                self._on_async_failed(command, exc, silent_on_failure, log_tag=log_tag)
            elif not silent_on_failure:
                self.error_occurred.emit(str(exc))
            return
        generation = self._async_generation
        worker_command = copy.copy(command)
        trusted_commit = (
            history_action == "execute"
            and isinstance(command, CommitCommand | AmendCommitCommand) and command.hooks
        )
        if isinstance(command, SubmoduleCommand):
            self.submodules.mutating = True
        if isinstance(command, BisectCommand):
            self.bisect_mutating = True
        if isinstance(command, InteractiveRebaseCommand):
            self.interactive_rebase_mutating = True
        if isinstance(command, ApplyPatchCommand | PatchSeriesCommand):
            self.patch_mutating = True
        if isinstance(command, WorktreeCommand):
            self.worktrees.mutating = True
        elif isinstance(command, RecoverBranchCommand):
            self.reflog.mutating = True
        manager = getattr(command, "_repo", None)
        repo_path = manager.path if manager is not None else None

        def _work() -> tuple[dict, Exception | None]:
            worker_manager = RepositoryManager(repo_path) if repo_path is not None else None
            if worker_manager is not None:
                worker_command._repo = worker_manager
            failure = None
            try:
                lock = common_worktree_lock(worker_manager) if worker_manager else nullcontext()
                with lock:
                    if (worker_manager and not isinstance(worker_command, BisectCommand)
                            and has_bisect(worker_manager)):
                        raise GitError("Finish or reset the active bisect first.")
                    if history_action == "undo":
                        worker_command.undo()
                    else:
                        worker_command.execute()
            except Exception as exc:
                failure = exc.with_traceback(None)
            finally:
                if worker_manager is not None:
                    worker_manager.close()
            state = {key: value for key, value in vars(worker_command).items() if key != "_repo"}
            return state, failure

        def _on_result(result: object) -> None:
            if not isValid(self):
                return
            if generation != self._async_generation:
                self._on_async_finished(worker)
                if isinstance(command, BisectCommand):
                    self.bisect_mutating = False
                return
            state, exc = result
            vars(command).update(state)
            if exc is not None:
                if history_action == "execute":
                    self._command_processor.record_failure(command, exc)
                self._on_async_finished(worker)
                if generation == self._async_generation:
                    self._on_async_failed(command, exc, silent_on_failure, log_tag=log_tag)
                return
            self._command_processor.record_success(command, history_action)
            self._on_async_finished(worker)
            if self._session_disposed:
                return
            # Record a completed operation even if the subsequent view refresh fails.
            try:
                if (manager is not None and not manager.cli
                        and not isinstance(command, WorktreeCommand | RecoverBranchCommand)):
                    manager.repo.index.read(force=True)
            except (OSError, pygit2.GitError) as read_error:
                if isinstance(command, StashAllCommand):
                    self.error_occurred.emit(
                        f"Stash All completed. Cannot refresh index: {read_error}"
                    )
                elif not trusted_commit:
                    self._on_async_failed(command, read_error, silent_on_failure, log_tag=log_tag)
                    return
                else:
                    # The ref already moved. Do not retain an actionable draft
                    # or report a failed commit because a later refresh failed.
                    self.error_occurred.emit(f"Commit created. Cannot refresh index: {read_error}")
            if log_tag:
                self._log(log_tag, "Operation succeeded")
            on_success()

        def _on_failure(exc: object) -> None:
            if not isValid(self):
                return
            self._on_async_finished(worker)
            if generation == self._async_generation:
                self._on_async_failed(command, exc, silent_on_failure, log_tag=log_tag)
            elif isinstance(command, BisectCommand):
                self.bisect_mutating = False

        worker = AsyncWorker(_work)
        worker.signals.finished.connect(_on_result)
        worker.signals.failed.connect(_on_failure)
        self._active_workers.add(worker)
        worker.signals.lifespan_finished.connect(lambda: self._on_async_finished(worker))
        self._mutation_worker = worker
        if history_action == "execute":
            from src.viewmodels.commands import (
                FetchCommand,
                PublishBranchCommand,
                PushCommand,
            )

            self.active_remote_operation = {
                FetchCommand: "fetch", PullCommand: "pull", PreparePullCommand: "pull",
                PushCommand: "push", PublishBranchCommand: "push",
                RemoteCloneCommand: "clone",
            }.get(type(command))
        self._is_busy = True
        if isinstance(command, RemoteCloneCommand):
            self.checkout_activity = f"Cloning on {command.target.destination}…"
        elif isinstance(command, PreparePullCommand):
            self.checkout_activity = "Fetching upstream to compare branches…"
        elif isinstance(command, PullCommand):
            self.checkout_activity = f"Pull ({command.strategy})…"
        elif isinstance(command, AbortRebaseCommand | ContinueRebaseCommand):
            self.checkout_activity = "Updating rebase…"
        elif isinstance(command, StashAllCommand):
            self.checkout_activity = (
                "Restoring changes from stash…" if history_action == "undo"
                else "Saving changes to stash…"
            )
        if trusted_commit:
            self.commit_hooks.start(trusted_commit, amend=isinstance(command, AmendCommitCommand))
        self.busy_changed.emit(True)
        self._mutation_pool.start(worker)

    @staticmethod
    def _is_async_redo_candidate(command: object) -> bool:
        """Return whether executing or undoing a command can block on Git."""
        from src.viewmodels.commands import (
            AbortRevertCommand,
            DiscardFileCommand,
            DropCommitCommand,
            EditCommitMessageCommand,
            FetchAndCheckoutCommand,
            FetchCommand,
            MergeCommand,
            PushCommand,
            RebaseCommand,
            RevertCommitCommand,
            SquashCommitsCommand,
            StopTrackingCommand,
        )

        if isinstance(command, CommitCommand) and command.hooks:
            return True
        return isinstance(
            command,
            ContinueRebaseCommand | DropCommitCommand | EditCommitMessageCommand
            | FetchAndCheckoutCommand | FetchCommand | MergeCommand | PullCommand
            | PushCommand | RebaseCommand | RevertCommitCommand | AbortRevertCommand
            | SquashCommitsCommand | StopTrackingCommand | DiscardFileCommand | StashAllCommand
            | AmendCommitCommand | StageSelectionCommand
            | UnstageSelectionCommand | DiscardSelectionCommand | WorktreeCommand
            | RecoverBranchCommand | InteractiveRebaseCommand
            | ApplyPatchCommand | PatchSeriesCommand,
        )

    def _run_async_redo(self, command: object) -> None:
        """Redo through the same worker dispatch without duplicating history."""
        self._run_async(
            command, lambda: self._after_history_change(command),
            history_action="redo", log_tag="redo",
        )

    def _after_history_change(self, command: object, *, undone: bool = False) -> None:
        if isinstance(command, InteractiveRebaseCommand | ApplyPatchCommand | PatchSeriesCommand):
            self._after_reviewed_command(command, undone=undone)
            return
        if isinstance(command, RecoverBranchCommand):
            self._recovery_updated(command, undone=undone)
            return
        if isinstance(command, WorktreeCommand):
            self._worktree_updated(command)
            return
        self._restore_in_progress_operation()
        self._refresh_all_views()
        if isinstance(
            command, StageSelectionCommand | UnstageSelectionCommand | DiscardSelectionCommand,
        ):
            self._commit_panel_view_model.recompute_selected_diff()
        else:
            self._commit_panel_view_model.refresh_selected_diff()
        if isinstance(command, PullCommand):
            targets = command.tips
        elif isinstance(command, AmendCommitCommand):
            targets = (command.old_sha, command.new_sha)
        elif isinstance(command, CommitCommand) and command.hook_result:
            targets = (command.hook_result.previous_sha, command.hook_result.sha)
        else:
            return
        if (self._repo_manager is not None and self._selected_commit_sha
                and self._selected_commit_sha in targets):
            self.set_selected_commit(self._repo_manager.head_info()[0])

    def _on_async_failed(
        self,
        command: object,
        exc: object,
        silent: bool = False,
        *,
        log_tag: str = "",
    ) -> None:
        """Map a worker exception back into the VM's error/conflict paths.

        ``exc`` is the actual exception object raised inside the worker
        — the previous implementation received a pre-formatted string
        and re-detected the type with :func:`is_merge_in_progress`,
        which raced with the async worker that just finished
        modifying state.  Routing on the actual exception type
        (R2.2) is both faster and race-free.
        """
        message = str(exc)
        if isinstance(command, RemoteCloneCommand):
            # Never infer a local merge/rebase conflict from a remote error.
            self.error_occurred.emit(message)
            self._log(log_tag, f"Remote clone failed: {message}", level="error")
            return
        if isinstance(command, StashAllCommand) and isinstance(exc, GitError):
            # A failed restore can also leave partial changes. Show the real state.
            self._report_stash_save_error(exc, "Stash All", refresh=True)
            return
        if isinstance(command, CommitCommand | AmendCommitCommand) and self.commit_hooks.active:
            self._commit_hook_failed(exc, log_tag)
            return
        if isinstance(command, SubmoduleCommand):
            self._log("submodule", message, level="error")
            # A failed download may leave a registered module or a local object store.
            self.submodules.command_finished(message)
            self.refresh_state()
            return
        if isinstance(command, BisectCommand):
            self.bisect_mutating = False
            self.bisect.command_failed(message)
            self._log("bisect", message, level="error")
            self.refresh_state()
            return
        if isinstance(command, InteractiveRebaseCommand | ApplyPatchCommand | PatchSeriesCommand):
            self.interactive_rebase_mutating = False
            self.patch_mutating = False
            self.error_occurred.emit(message)
            self._log(log_tag or "patch", message, level="error")
            # A failed sequencer invocation can leave a resumable conflict.
            self.refresh_state()
            return
        if isinstance(command, RecoverBranchCommand):
            self.reflog.command_failed(message)
            self._log(log_tag or "reflog", message, level="error")
            return
        if isinstance(command, WorktreeCommand):
            self.worktrees.command_finished(command, message)
            self._log(log_tag or "worktree", message, level="error")
            self.error_occurred.emit(message)
            return
        # Domain exceptions we surface with a dedicated path.
        from src.core.exceptions import MergeConflictError, RebaseConflictError
        from src.core.operations import conflicting_paths, revert_head_oid
        from src.viewmodels.commands import RevertCommitCommand

        if isinstance(command, RevertCommitCommand) and self._repo_manager is not None:
            sha = revert_head_oid(self._repo_manager)
            if sha:
                self._set_conflict_state(
                    "revert", conflicting_paths=conflicting_paths(self._repo_manager),
                    sha=sha, auto_commit=True,
                )
                if not isinstance(exc, MergeConflictError) and not silent:
                    self.error_occurred.emit(message)
                self._log("revert", f"Revert needs attention: {message}", level="warn")
                return

        if isinstance(exc, MergeConflictError):
            if log_tag:
                self._log(log_tag, f"Operation failed (conflicts): {message}", level="warn")
            if self._repo_manager is not None:
                # Carry the typed operation context (source OID, target
                # branch/OID) from the exception — never ``None`` —
                # so ``resolve_conflict`` can finish the merge even
                # though it runs long after the worker failed.
                self._set_conflict_state(
                    "merge",
                    conflicting_paths=exc.conflicting_paths,
                    source=exc.source_oid,
                    target=exc.target_branch,
                    source_oid=exc.source_oid,
                    target_oid=exc.target_oid,
                )
            elif not silent:
                self.error_occurred.emit(message)
            return
        if isinstance(exc, RebaseConflictError):
            if log_tag:
                self._log(log_tag, f"Operation failed (rebase conflicts): {message}", level="warn")
            if self._repo_manager is not None:
                from src.core.operations import conflicting_paths

                self._set_conflict_state(
                    "rebase",
                    conflicting_paths=conflicting_paths(self._repo_manager),
                    upstream=None,
                )
            if not silent:
                self.error_occurred.emit(message)
            return

        if log_tag:
            self._log(log_tag, f"Operation failed: {message}", level="error")
        if self._repo_manager is None:
            if not silent:
                self.error_occurred.emit(message)
            return
        # Fall-through: still consult ``is_merge_in_progress`` to
        # handle the case where the worker raised a non-domain
        # exception after the merge was initiated (e.g. a plain
        # ``RuntimeError`` from pygit2).  This is the only path that
        # still needs a heuristic.
        from src.core.operations import is_merge_in_progress, is_rebase_in_progress

        if is_merge_in_progress(self._repo_manager):
            from src.core.operations import merge_head_oid

            paths = conflicting_paths(self._repo_manager)
            # Recover the operation context from the Git state files:
            # MERGE_HEAD stores the source OID, and HEAD sits on the
            # target branch while the merge is unresolved.
            self._set_conflict_state(
                "merge",
                conflicting_paths=paths,
                source=merge_head_oid(self._repo_manager),
                target=self._current_branch_shorthand(),
            )
            return
        if is_rebase_in_progress(self._repo_manager):
            from src.core.operations import conflicting_paths

            self._set_conflict_state(
                "rebase",
                conflicting_paths=conflicting_paths(self._repo_manager),
                upstream=None,
            )
            if not silent:
                self.error_occurred.emit(message)
            return
        if not silent:
            self.error_occurred.emit(message)

    def _on_repo_load_finished(self) -> None:
        """Called on the UI thread after the background repo data load succeeds."""
        self._log("repo", "Repository data loaded")
        # Keep the busy guard until lifespan_finished removes the worker.
        # Pumping events here could start a queued refresh or Git operation
        # while this result handler still owns the load's lifecycle.

    def _on_repo_load_failed(self, message: str) -> None:
        """Called on the UI thread when the background repo data load raises."""
        self.error_occurred.emit(f"Failed to load repository data: {message}")
        self._log("repo", f"Repository data load failed: {message}", level="error")

    def _on_async_finished(self, worker: object) -> None:
        if not isValid(self) or worker not in self._active_workers:
            return
        self._active_workers.discard(worker)
        if self._mutation_worker is worker:
            self._mutation_worker = None
            self.active_remote_operation = None
            self.checkout_activity = ""
        self._update_worker_busy()

    def _set_conflict_state(
        self,
        operation: str,
        conflicting_paths: list[str],
        **context: object,
    ) -> None:
        """Enter the conflict state and emit :attr:`conflict_state_changed`."""
        self._discard_conflict_editors()
        if "identity" not in context and self._repo_manager is not None:
            try:
                snapshot = read_conflict_state(self._repo_manager)
                if snapshot:
                    context["identity"] = snapshot["identity"]
                    if operation in ("rebase", "am"):
                        for key in ("interactive_rebase", "interactive_rebase_error",
                                    "patch_series", "patch_series_error"):
                            if key in snapshot:
                                context[key] = snapshot[key]
            except GitError:
                pass
        self._conflict_state = {
            "in_progress": True,
            "conflicting_paths": list(conflicting_paths),
            "operation": operation,
            **context,
        }
        sequence = ""
        if "interactive_rebase" in context or "interactive_rebase_error" in context:
            sequence = "rebase"
        if "patch_series" in context or "patch_series_error" in context:
            sequence = "am"
        self._command_processor.set_active_sequence(sequence)
        n = len(conflicting_paths)
        self._log(operation, f"Entered conflict state — {n} conflicting file(s)")
        self.conflict_state_changed.emit(dict(self._conflict_state))

    def _clear_conflict_state(self) -> None:
        """Leave the conflict state and notify listeners."""
        self._command_processor.set_active_sequence("")
        if self._conflict_state is None:
            return
        op = self._conflict_state.get("operation", "unknown")
        self._discard_conflict_editors()
        self._conflict_state = None
        self._continue_after_repo_load = None
        self._log(op, "Conflict state cleared")
        self.conflict_state_changed.emit(
            {
                "in_progress": False,
                "conflicting_paths": [],
                "operation": None,
            },
        )


__all__ = ["MainViewModel"]
