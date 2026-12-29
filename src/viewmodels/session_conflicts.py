"""Track conflict editors and validated continuations in one session."""
from __future__ import annotations

from src.core.exceptions import GitError
from src.core.merge_context import MergeContext
from src.core.worktree_status import (
    read_conflict_state,
)
from src.utils.config import (
    default_config_path,
    load_author_signature,
    load_config,
)
from src.viewmodels.commands import (
    AbortMergeCommand,
    AbortRebaseCommand,
    CompleteMergeCommand,
    ContinueRebaseCommand,
)
from src.viewmodels.conflict_editor_viewmodel import ConflictEditorViewModel
from src.viewmodels.mutation_guard import _guard_mutation


class SessionConflicts:
    """Track conflict editors and validated continuations in one session."""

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

    def _checked_merge(self) -> MergeContext | None:
        context = (self._conflict_state or {}).get("merge_context")
        try:
            if context is None:
                raise GitError("No merge in progress.")
            context.verify(self._repo_manager)
        except GitError as exc:
            self._restore_in_progress_operation(read_bisect=False)
            self.error_occurred.emit(str(exc))
            return None
        return context

    @_guard_mutation
    def abort_merge(self) -> None:
        """Abort only the merge shown in the conflict panel."""
        if self.remote.tab:
            self.remote.abort_operation("merge")
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        if context := self._checked_merge():
            self._finish_merge(AbortMergeCommand(self._repo_manager, context))

    def _finish_merge(self, command: AbortMergeCommand | CompleteMergeCommand) -> None:
        def finished() -> None:
            self._clear_conflict_state()
            self._refresh_all_views()
            self._log("merge", f"{command.name} succeeded")

        if self._async_enabled:
            self._run_async(command, finished, log_tag="merge")
            return
        try:
            self._command_processor.execute(command)
        except GitError as exc:
            self._on_async_failed(command, exc, log_tag="merge")
            return
        finished()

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
    def resolve_conflict_bytes(
        self, path: str, resolution: bytes | None, *, snapshot=None,
    ) -> bool:
        """Stage exact bytes or a deletion (None) through a command.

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
        if resolution is None and snapshot is None:
            self.error_occurred.emit("Review the file before confirming deletion.")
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

        if self._conflict_state.get("operation") == "merge" and not self._checked_merge():
            return False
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
            if pending := self._conflict_state.get("pending_pick"):
                pending.check(self._repo_manager)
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
            if context := self._checked_merge():
                self.complete_merge_after_conflict(
                    context.source, parent_oid=context.head, target=context.branch,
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
            from src.viewmodels.pick_commands import CherryPickCommand, RevertCommand

            pending = self._conflict_state.get("pending_pick")
            if pending is None:
                self.error_occurred.emit(
                    "This operation was started outside this session. Finish it in Git.",
                )
                return
            command = RevertCommand if pending.inverse else CherryPickCommand

            def resolved() -> None:
                self._clear_conflict_state()
                self._commit_panel_view_model.refresh_status()
                self._log(operation, f"{operation} conflict resolved — staged, ready for commit")

            self._execute_wip_command(
                command(self._repo_manager, pending.source, pending=pending), resolved, operation,
            )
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
        if self._snapshots.pending_continue is not None:
            return
        manager = self._repo_manager
        state = self._conflict_state
        if manager is None or not manager.is_open or state is None:
            return
        if state.get("operation") == "merge" and not self._checked_merge():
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

        self._snapshots.pending_continue = continue_after_load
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
        if self._conflict_state.get("operation") == "merge" and not self._checked_merge():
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
        """Finalize the merge displayed to the user, including after an external git add."""
        if self.remote.tab:
            self.remote.complete_merge_after_conflict(source, parent_oid, target)
            return
        if self._repo_manager is None or not self._repo_manager.is_open:
            self.error_occurred.emit("No repository open.")
            return
        if context := self._checked_merge():
            self._finish_merge(CompleteMergeCommand(
                self._repo_manager, source=source, parent_oid=parent_oid or context.head,
                target=target, expected=context,
            ))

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
            editor.load(
                self._repo_manager, path, background=self._async_enabled,
                identity=self._conflict_state.get("identity"),
            )
        return editor

    def _discard_conflict_editors(self, keep: list[str] | tuple[str, ...] = ()) -> None:
        for path in list(self._conflict_editors):
            if path not in keep:
                editor = self._conflict_editors.pop(path)
                editor.cancel_load()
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
        if state.get("operation") == "merge":
            state["merge_context"] = MergeContext.from_state(self._repo_manager, state)
        identity_fields = (
            "identity", "operation", "merge_context",
            "interactive_rebase", "interactive_rebase_error",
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
        if operation == "merge" and self._repo_manager is not None:
            context["merge_context"] = MergeContext.from_state(self._repo_manager, context)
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
        self._snapshots.pending_continue = None
        self._log(op, "Conflict state cleared")
        self.conflict_state_changed.emit(
            {
                "in_progress": False,
                "conflicting_paths": [],
                "operation": None,
            },
        )
