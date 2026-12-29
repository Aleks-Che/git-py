"""Synchronize a checkout and publish reviewed branch changes."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from PySide6.QtCore import QTimer

from src.core.branch_publication import PublicationSource, publication_source, validate_publication
from src.core.exceptions import (
    GitError,
    MergeConflictError,
    RebaseConflictError,
)
from src.core.models import RemoteInfo
from src.core.remote.target import SshTarget
from src.core.remote_targets import RemoteTargets, remote_targets
from src.core.repository import RepositoryManager
from src.utils.config import (
    default_config_path,
    load_config,
    load_push_timeout,
)
from src.viewmodels.commands import (
    FetchCommand,
    PreparePullCommand,
    PublishBranchCommand,
    PullCommand,
    PushCommand,
)
from src.viewmodels.local_clone_command import LocalCloneCommand
from src.viewmodels.mutation_guard import _guard_mutation
from src.viewmodels.remote_clone_command import RemoteCloneCommand

if TYPE_CHECKING:
    from src.core.operations import PullPreview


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


class SessionSync:
    """Synchronize a checkout and publish reviewed branch changes."""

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

        def report() -> None:
            if command.warning:
                self.error_occurred.emit(command.warning)
                self._log("push", command.warning, level="warn")
                return
            result = f"Published {request.source.branch} to {remote}/{branch}."
            if set_upstream:
                result += " Upstream set."
            self._log("push", result)
            self.branch_published.emit(result)

        def published() -> None:
            self._refresh_all_views(on_ready=report)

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

        def present_preview() -> None:
            if manager is self._repo_manager and command.preview is not None:
                self._pending_pull = command.preview
                self.pull_preview_ready.emit(command.preview)

        def fetched() -> None:
            # Release the guard before the dialog can immediately request Apply.
            self._refresh_all_views(on_ready=present_preview)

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
        """Clone independently. Session owners open the destination in a new tab."""
        if self._session_disposed:
            return
        if self._is_busy:
            self.error_occurred.emit("Another operation is already in progress.")
            return
        command = LocalCloneCommand(url, path, self._ssh_key_path())

        def cloned() -> None:
            if self._session_bound:
                self.local_cloned.emit(path)
                return
            try:
                manager = RepositoryManager(path)
            except GitError as exc:
                self.error_occurred.emit(f"Clone succeeded but open failed: {exc}")
                return
            self.set_repository(manager, force=True, refresh=not self._async_enabled)
            if self._async_enabled:
                self.load_repository_data()

        self._execute_wip_command(command, cloned, "clone")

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
        # The WIP monitor already polls disk. Fetch never changes local files,
        # so a change since that snapshot can safely wait for the next refresh.
        if self._commit_panel_view_model.file_changes():
            return
        remote = self.remote_targets().fetch
        if remote:
            self.fetch_changes(remote, silent=True)
