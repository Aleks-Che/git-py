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
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import pygit2
from PySide6.QtCore import QAbstractEventDispatcher, QObject, QThreadPool, QTimer, Signal, Slot
from shiboken6 import isValid

from src.core.diff_parser import ParsedDiffLine
from src.core.discard import DiscardScope
from src.core.exceptions import (
    GitError,
    MergeConflictError,
    RebaseConflictError,
    RepositoryNotFoundError,
    StashSaveError,
)
from src.core.file_deletion import Deletion, review_deletion
from src.core.models import BranchAttribution, FileStatus
from src.core.partial_patch import SelectionSnapshot
from src.core.patch_apply import PatchCheck
from src.core.patch_series import SeriesPlan
from src.core.rebase_plan import RebasePlan
from src.core.repository import RepositoryManager
from src.core.reviewed_stash import StashReview, review_stash
from src.utils.async_worker import AsyncWorker
from src.utils.config import (
    default_config_path,
    load_author_signature,
    load_config,
    save_ssh_key_paths,
)
from src.utils.image_preview import ImageDiff, ImagePreview, decode_image
from src.utils.latest_worker import LatestWorker
from src.viewmodels.bisect_commands import BisectCommand
from src.viewmodels.bisect_viewmodel import BisectViewModel
from src.viewmodels.branch_panel_viewmodel import BranchPanelViewModel
from src.viewmodels.command_execution import Action, CommandResult, SessionExecutor
from src.viewmodels.commands import (
    AbortMergeCommand,
    AbortRebaseCommand,
    AmendCommitCommand,
    ApplyPatchCommand,
    CommandProcessor,
    CommitCommand,
    CompleteMergeCommand,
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
    StashApplyCommand,
    StashDropCommand,
    StashPopCommand,
    UnstageSelectionCommand,
)
from src.viewmodels.commit_hooks_viewmodel import CommitHooksViewModel
from src.viewmodels.commit_panel_viewmodel import AmendRequest, CommitPanelViewModel
from src.viewmodels.conflict_editor_viewmodel import ConflictEditorViewModel
from src.viewmodels.diff_preferences_viewmodel import DiffPreferencesViewModel
from src.viewmodels.file_commands import ChangeIndexCommand, DeleteFilesCommand
from src.viewmodels.file_history_viewmodel import FileHistoryViewModel
from src.viewmodels.graph_viewmodel import GraphViewModel
from src.viewmodels.image_diff_viewmodel import load_file_image_diff
from src.viewmodels.interactive_rebase_viewmodel import InteractiveRebaseViewModel
from src.viewmodels.local_clone_command import LocalCloneCommand
from src.viewmodels.mutation_guard import _guard_mutation
from src.viewmodels.patch_viewmodel import PatchViewModel
from src.viewmodels.reflog_commands import RecoverBranchCommand
from src.viewmodels.reflog_viewmodel import ReflogViewModel
from src.viewmodels.remote_clone_command import RemoteCloneCommand
from src.viewmodels.remote_repository_viewmodel import RemoteRepositoryViewModel
from src.viewmodels.session_branches import SessionBranches
from src.viewmodels.session_conflicts import SessionConflicts
from src.viewmodels.session_refresh import SessionRefresh
from src.viewmodels.session_sync import PublicationRequest as PublicationRequest
from src.viewmodels.session_sync import SessionSync
from src.viewmodels.stash_commands import ApplyStashFilesCommand, SelectedStashCommand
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


class MainViewModel(
    QObject, SessionRefresh, SessionConflicts, SessionBranches, SessionSync,
):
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
    deletion_requested = Signal(object)
    clipboard_requested = Signal(str)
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
        self._executor = SessionExecutor(self._command_processor)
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
            command_processor=self._command_processor, submit_index=self.stage_files,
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
        self._after_snapshot: Callable[[], None] | None = None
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
        self._deletion_loader = LatestWorker(self)
        self._deletion_loader.busy_changed.connect(self._update_worker_busy)
        self._deletion_loader.finished.connect(self._on_deletion_reviewed)
        self._deletion_loader.failed.connect(self._on_deletion_review_failed)
        self._detail_loader = LatestWorker(self)
        self._detail_loader.busy_changed.connect(self._on_commit_diff_busy)
        self._detail_loader.finished.connect(self._on_detail_loaded)
        self._detail_loader.failed.connect(self._on_detail_failed)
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
        self._after_snapshot = None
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
        self._deletion_loader.invalidate()
        self._detail_loader.invalidate()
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
            self.set_selected_commit(command.result.sha)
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

    def stage_file(self, path: str) -> None:
        self.stage_files([path], True)

    def unstage_file(self, path: str) -> None:
        self.stage_files([path], False)

    def stage_files(self, paths: list[str], stage: bool) -> None:
        """Submit one immutable selection to the session's mutation queue."""
        if self._session_disposed or not paths:
            return
        if self._is_busy:
            self.error_occurred.emit("Another operation is in progress.")
            return
        if self.diff_preferences.wip_filtered:
            self.error_occurred.emit("Show whitespace changes before staging or discarding.")
            return
        if self.remote.tab:
            self.remote.stage_files(paths, staged=stage)
            return
        panel = self._commit_panel_view_model
        if self._repo_manager is None or not self._repo_manager.is_open:
            return
        if panel.file_editor.active:
            self.error_occurred.emit("Finish editing before changing the index.")
            return
        command = ChangeIndexCommand(self._repo_manager, paths, stage)
        self._execute_wip_command(
            command, lambda: panel.apply_index_result(command), "stage" if stage else "unstage",
        )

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

    def stage_all_unstaged(self) -> None:
        paths = ([c.path for c in self.remote.groups.get("Unstaged", ())]
                 if self.remote.tab else self._commit_panel_view_model.unstaged_paths())
        self.stage_files(list(paths), True)

    def unstage_all_staged(self) -> None:
        paths = ([c.path for c in self.remote.groups.get("Staged", ())]
                 if self.remote.tab else self._commit_panel_view_model.staged_files())
        self.stage_files(list(paths), False)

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
            self._refresh_all_views()
        else:
            self._graph_view_model.refresh_graph()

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
        if self._async_enabled and command is not None and command.background:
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
        if self._async_enabled and cmd is not None and cmd.background:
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

    def delete_file_from_disk(self, path: str) -> None:
        self.request_delete_files([path])

    @_guard_mutation
    def request_delete_files(self, paths: list[str]) -> None:
        if not self._repo_manager or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        generation = self._async_generation
        if self._async_enabled:
            root = self._repo_manager.path
            chosen = tuple(paths)

            def read() -> Deletion:
                manager = RepositoryManager(root)
                try:
                    return review_deletion(manager, list(chosen))
                finally:
                    manager.close()

            self._deletion_loader.submit(generation, read)
            return
        try:
            selection = review_deletion(self._repo_manager, paths)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            return
        self._on_deletion_reviewed(generation, selection)

    @Slot(object, object)
    def _on_deletion_reviewed(self, generation: int, selection: Deletion) -> None:
        if generation == self._async_generation and not self._session_disposed:
            self.deletion_requested.emit((generation, selection))

    @Slot(object, object)
    def _on_deletion_review_failed(self, generation: int, error: Exception) -> None:
        if generation == self._async_generation and not self._session_disposed:
            self.error_occurred.emit(str(error))

    @_guard_mutation
    def delete_files_from_disk(self, request: tuple[int, Deletion]) -> None:
        generation, selection = request
        if generation != self._async_generation or not self._repo_manager:
            self.error_occurred.emit("The repository changed. Review the files again.")
            return
        command = DeleteFilesCommand(self._repo_manager, selection)
        self._execute_wip_command(command, self._refresh_all_views, "file")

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
        self.copy_to_clipboard(path)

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
        self.clipboard_requested.emit(text)

    # ----- merge / rebase / cherry-pick / revert -----------------------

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
            self._detail_loader.invalidate()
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

        def _work() -> tuple[object, list, BranchAttribution | None]:
            worker_repo = RepositoryManager(repo_path)
            try:
                return MainViewModel._compute_commit_detail(worker_repo, sha)
            finally:
                worker_repo.close()

        self._detail_loader.submit(sha, _work)

    @Slot(object, object)
    def _on_detail_loaded(self, sha: str, result: tuple) -> None:
        info, changes, attr = result
        self._store_commit_detail(sha, info, changes, attr)
        self.commit_detail_ready.emit(sha, info, changes)

    @Slot(object, object)
    def _on_detail_failed(self, sha: str, error: object) -> None:
        self.error_occurred.emit(str(error))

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
        if self.remote.tab:
            return self.remote.stash_pop(index)
        return self._run_stash_action(StashPopCommand, index)

    def stash_apply(self, index: int = 0) -> bool:
        if self.remote.tab:
            return self.remote.stash_apply(index)
        return self._run_stash_action(StashApplyCommand, index)

    def stash_drop(self, index: int = 0) -> bool:
        if self.remote.tab:
            return self.remote.stash_drop(index)
        return self._run_stash_action(StashDropCommand, index)

    def _run_stash_action(self, action: type[SelectedStashCommand], index: int) -> bool:
        """Pin the selected stash now. The worker rechecks its OID before writing."""
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return False
        if self._is_busy:
            self.error_occurred.emit("Another operation is already in progress.")
            return False
        command = action(self._repo_manager, index)
        try:
            if self._async_enabled:
                command.pin_local_entry()
                self._run_async(command, self._refresh_all_views, log_tag="stash")
                return self._is_busy
            self._command_processor.execute(command)
        except GitError as exc:
            self._on_async_failed(command, exc, log_tag="stash")
            return False
        self._refresh_all_views()
        self._log("stash", f"{command.name} succeeded")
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
        """Apply and stage a single reviewed stash file."""
        if self.remote.tab:
            self.remote.apply_stash_file(stash_sha, path)
            return
        self._apply_local_stash_files(stash_sha, [path])

    @_guard_mutation
    def apply_stash_files(self, stash_sha: str, paths: list[str]) -> None:
        """Apply and stage the entire selection as a single undoable command."""
        if self.remote.tab:
            self.remote.apply_stash_files(stash_sha, paths)
            return
        self._apply_local_stash_files(stash_sha, paths)

    def _apply_local_stash_files(self, stash_sha: str, paths: list[str]) -> None:
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        if not paths:
            return
        command = ApplyStashFilesCommand(self._repo_manager, stash_sha, paths)
        self._execute_wip_command(command, self._refresh_all_views, "stash")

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

    def _run_ssh_command(self, command: GitCommand, action: Action = "execute") -> None:
        """Use the session's mutation queue without ever opening the SSH path locally."""
        if self._session_disposed:
            return
        if self._is_busy or not self.remote.allows(command, action):
            self.remote.error_occurred.emit("Wait for the current operation or refresh first.")
            return
        generation = self._async_generation
        request = None
        try:
            request = self._executor.start(command, action, generation)
            work = self.remote.write_task(request)
        except GitError as exc:
            if request is not None:
                self._executor.finish(CommandResult(request, exc, record=False), generation)
            self.remote.error_occurred.emit(str(exc))
            return

        def finish(result=None, error=None):
            if not isValid(self):
                return
            try:
                outcome = (result.outcome if result is not None
                           else CommandResult(request, error, record=False))
                if not self._executor.finish(outcome, self._async_generation):
                    return
                if error is not None:
                    self.remote.write_failed(error)
                    self._log("ssh", f"{action} failed", level="error")
                    return
                # Do not retain the entire graph through a history entry.
                command._repo = result.binding
                self._log("ssh", f"{action}: {command.name}")
                self.remote.write_succeeded(command, action, result)
            except GitError as exc:
                self.remote.write_failed(exc)
                return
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
        command: GitCommand,
        on_success: Callable[[], None],
        *,
        silent_on_failure: bool = False,
        log_tag: str = "",
        history_action: Action = "execute",
    ) -> None:
        """Hand off the command until the GUI thread receives its typed result."""
        if self._is_busy or self._session_disposed:
            return
        generation = self._async_generation
        try:
            request = self._executor.start(command, history_action, generation)
        except GitError as exc:
            if isinstance(command, WorktreeCommand | RecoverBranchCommand):
                self._on_async_failed(command, exc, silent_on_failure, log_tag=log_tag)
            elif not silent_on_failure:
                self.error_occurred.emit(str(exc))
            return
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

        def _on_result(result: CommandResult) -> None:
            if not isValid(self):
                return
            try:
                accepted = self._executor.finish(result, self._async_generation)
            except GitError as exc:
                self._on_async_finished(worker)
                self.error_occurred.emit(str(exc))
                self._refresh_all_views()
                return
            if not accepted:
                self._on_async_finished(worker)
                if isinstance(command, BisectCommand):
                    self.bisect_mutating = False
                return
            if result.error or isinstance(command, LocalCloneCommand | RemoteCloneCommand):
                self._on_async_finished(worker)
            try:
                if self._session_disposed or generation != self._async_generation:
                    return
                if result.error is not None:
                    self._on_async_failed(command, result.error, silent_on_failure, log_tag=log_tag)
                    return
                _publish()
            finally:
                self._on_async_finished(worker)

        def _publish() -> None:
            # The worker already completed the mutation and history registration.
            # A cache read failure must not suppress the result or invite a retry.
            if manager is not None and not isinstance(
                command, WorktreeCommand | RecoverBranchCommand | FetchCommand
                | PreparePullCommand | PushCommand | PublishBranchCommand,
            ):
                try:
                    manager.refresh_index()
                except GitError as exc:
                    self.error_occurred.emit(f"Operation completed. {exc}")
            if log_tag:
                self._log(log_tag, "Operation succeeded")
            on_success()

        def _on_failure(exc: Exception) -> None:
            _on_result(CommandResult(request, exc))

        worker = AsyncWorker(request.run_local)
        worker.signals.finished.connect(_on_result)
        worker.signals.failed.connect(_on_failure)
        self._active_workers.add(worker)
        worker.signals.lifespan_finished.connect(lambda: self._on_async_finished(worker))
        self._mutation_worker = worker
        if history_action == "execute":
            self.active_remote_operation = {
                FetchCommand: "fetch", PullCommand: "pull", PreparePullCommand: "pull",
                PushCommand: "push", PublishBranchCommand: "push",
                RemoteCloneCommand: "clone", LocalCloneCommand: "clone",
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

    def _run_async_redo(self, command: GitCommand) -> None:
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
        self._refresh_all_views()
        if not self._async_enabled:
            self._restore_in_progress_operation()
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
        elif isinstance(command, CommitCommand) and command.result:
            targets = (command.result.previous_sha, command.result.sha)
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
        if isinstance(command, SelectedStashCommand | ApplyStashFilesCommand):
            self.error_occurred.emit(message)
            self._log("stash", f"{command.name} failed: {message}", level="error")
            self._restore_in_progress_operation(read_bisect=False)
            self._refresh_all_views()
            return
        if isinstance(command, AbortMergeCommand | CompleteMergeCommand):
            self._restore_in_progress_operation(read_bisect=False)
            self.error_occurred.emit(message)
            self._log("merge", f"{command.name} failed: {message}", level="error")
            return
        if isinstance(command, DeleteFilesCommand):
            self.error_occurred.emit(message)
            self.refresh_state()
            return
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

    def _on_async_finished(self, worker: object) -> None:
        if not isValid(self) or worker not in self._active_workers:
            return
        self._active_workers.discard(worker)
        if self._mutation_worker is worker:
            self._mutation_worker = None
            self.active_remote_operation = None
            self.checkout_activity = ""
            if (self._refresh_pending and not self._session_disposed
                    and self._pending_pull is None and self._repo_load_worker is None
                    and self._repo_manager is not None and self._repo_manager.is_open):
                self._start_repository_load()
        self._update_worker_busy()


__all__ = ["MainViewModel"]
