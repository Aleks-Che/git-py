"""Review and execute branch changes in one session."""
from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QTimer

from src.core.branch_deletion import BranchDeletion, inspect_branch_deletion
from src.core.exceptions import (
    GitError,
    MergeConflictError,
    RebaseConflictError,
)
from src.utils.config import (
    default_config_path,
    load_config,
    load_push_timeout,
)
from src.viewmodels.mutation_guard import _guard_mutation


class SessionBranches:
    """Review and execute branch changes in one session."""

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
        # A drag-and-drop gesture may immediately rebase or merge. Coalesce
        # its two synchronous commands before starting a blocking refresh.
        if self._async_enabled:
            self._refresh_pending = True
            QTimer.singleShot(0, self._retry_pending_refresh)
        else:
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
            if command.diverged:
                self._log(tag, f"Local branch diverged from {remote_branch_name}; kept its tip",
                          level="warn")
            self._refresh_all_views(on_ready=on_success)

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
        on_ready: Callable[[], None] | None = None,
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
        if on_ready is not None:
            self._refresh_all_views(on_ready=on_ready)
        else:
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

        def delete_remote() -> None:
            command = DeleteRemoteBranchCommand(
                manager, plan, ssh_key_path=self._ssh_key_path(),
                timeout=load_push_timeout(load_config(self._config_path or default_config_path())),
            )
            # Publishing the local step can switch sessions or start another operation.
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

        if plan.local:
            force = bool(confirmed and plan.local.unmerged)
            if plan.remote is not None and self._async_enabled:
                self.delete_branch(
                    plan.local.name, force=force, expected_sha=plan.local.sha,
                    on_ready=delete_remote,
                )
                return
            if not self.delete_branch(plan.local.name, force=force, expected_sha=plan.local.sha):
                return
        if plan.remote is not None:
            delete_remote()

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

    def checked_out_branch_name(self) -> str:
        """Read the live HEAD before a compound checkout and rebase gesture."""
        return self._current_branch_shorthand()

    def _current_branch_shorthand(self) -> str:
        """Return the current branch shorthand, or ``""`` if unborn / no repo."""
        if self._repo_manager is None or not self._repo_manager.is_open:
            return ""
        return self._repo_manager.head_info()[1] or ""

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
