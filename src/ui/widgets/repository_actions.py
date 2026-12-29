"""Action bindings for a single repository page."""

from __future__ import annotations

from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import QApplication


class RepositoryActionsMixin:
    """Create page actions and route graph requests to this session."""

    def _write_clipboard(self, text: str) -> None:
        QApplication.clipboard().setText(text)

    def _build_actions(self) -> None:
        """Share commands across the page, its toolbars, menus and command palette."""
        self._main_vm.clipboard_requested.connect(self._write_clipboard)
        self._action_open = QAction("&Open Repository…", self)
        self._action_open.setShortcut(QKeySequence.StandardKey.Open)
        self._action_open.triggered.connect(self._open_repository_dialog)
        self._action_open_remote = QAction("Open Remote…", self)
        self._action_open_remote.triggered.connect(self._host._open_remote_dialog)

        self._action_close = QAction("&Close Repository", self)
        self._action_close.setEnabled(False)
        self._action_close.triggered.connect(self._close_current_tab)

        self._action_clone = QAction("&Clone…", self)
        self._action_clone.triggered.connect(self._open_clone_dialog)

        self._action_init = QAction("&Init New Repository…", self)
        self._action_init.triggered.connect(self._open_init_dialog)

        self._action_worktrees = QAction("&Worktrees…", self)
        self._action_worktrees.setEnabled(False)
        self._action_worktrees.triggered.connect(lambda: self._show_worktrees())
        self._action_submodules = QAction("Submodules…", self)
        self._action_submodules.setEnabled(False)
        self._action_submodules.setToolTip("Inspect, compare, initialize or update submodules")
        self._action_submodules.triggered.connect(lambda: self._show_submodules())

        self._action_settings = QAction("&Settings…", self)
        self._action_settings.triggered.connect(self._open_settings_dialog)

        self._action_undo = QAction("&Undo", self)
        self._action_undo.setEnabled(False)
        self._action_undo.triggered.connect(self._on_undo)

        self._action_redo = QAction("&Redo", self)
        self._action_redo.setEnabled(False)
        self._action_redo.triggered.connect(self._on_redo)

        self._action_find_commits = QAction("Find &Commits", self)
        self._action_find_commits.triggered.connect(self._focus_commit_search)
        self._action_filter_history = QAction("Filter &History…", self)
        self._action_filter_history.triggered.connect(self._show_search_filters)
        self._action_compare_branches = QAction("Compare &Branches…", self)
        self._action_compare_branches.triggered.connect(self._choose_branches)
        self._action_amend = QAction("&Amend Last Commit…", self)
        self._action_amend.triggered.connect(self._open_amend)
        self._action_reflog = QAction("Reflog…", self)
        self._action_reflog.setToolTip("View local ref changes and recover a commit as a branch")
        self._action_reflog.triggered.connect(lambda: self._show_reflog())
        self._action_interactive_rebase = QAction("Interactive Rebase…", self)
        self._action_interactive_rebase.setToolTip(
            "Reorder, combine, rename or drop commits on the current branch",
        )
        self._action_interactive_rebase.triggered.connect(lambda: self._show_interactive_rebase())
        self._action_bisect = QAction("Bisect…", self)
        self._action_bisect.setToolTip("Find the first bad commit by testing revisions manually")
        self._action_bisect.triggered.connect(lambda: self._show_bisect())
        self._action_export_patch = QAction("Export Patch…", self)
        self._action_export_patch.triggered.connect(self._export_current_patch)
        self._action_apply_patch = QAction("Apply Patch…", self)
        self._action_apply_patch.triggered.connect(lambda: self._show_patches("import"))
        self._action_apply_series = QAction("Import Patch Series…", self)
        self._action_apply_series.triggered.connect(lambda: self._show_patches("am"))
        for action in self._history_actions():
            action.setEnabled(False)

        self._action_fetch = QAction("&Fetch", self)
        self._action_fetch.setEnabled(False)
        self._action_fetch.triggered.connect(self._fetch_remote)

        self._action_pull = QAction("&Pull", self)
        self._action_pull.setEnabled(False)
        self._action_pull.triggered.connect(
            lambda: self._main_vm.run_remote_action("pull", self._action_pull.data()),
        )

        self._action_push = QAction("&Push", self)
        self._action_push.setEnabled(False)
        self._action_push.triggered.connect(
            lambda: self._main_vm.run_remote_action("push", self._action_push.data()),
        )
        self._main_vm.publication_requested.connect(self._open_publish_dialog)
        self._main_vm.pull_preview_ready.connect(self._open_pull_dialog)
        self._main_vm.branch_published.connect(lambda text: self._status.showMessage(text, 9000))
        self._main_vm.ssh_sync_finished.connect(lambda text: self._status.showMessage(text, 7000))

        self._action_manage_remotes = QAction("&Manage Remotes…", self)
        self._action_manage_remotes.setEnabled(False)
        self._action_manage_remotes.triggered.connect(self._open_remote_manage_dialog)

        self._action_stash_push = QAction("&Stash Changes", self)
        self._action_stash_push.setEnabled(False)
        self._action_stash_push.triggered.connect(self._on_stash_push)

        self._action_stash_pop = QAction("Stash &Pop", self)
        self._action_stash_pop.setEnabled(False)
        self._action_stash_pop.triggered.connect(self._on_stash_pop)

        # The tab strip and search field no longer need matching menu items.
        # Bind their shortcuts only while this repository page is visible.
        self.addActions([self._action_open, self._action_find_commits])
        self._main_vm.command_processor().stack_changed.connect(self._update_undo_redo_actions)

    def _bind_graph_actions(self) -> None:
        # Wire the graph's commit_selected signal to the central
        # VM's select_commit verb. The graph widget already updates
        # its own selection (the highlighted node) and the graph
        # view-model; we just need to make sure the VM tracks the
        # same SHA so the right panel can show it. The toggle-off
        # behaviour (click-same-commit-toggles-off) lives in
        # MainViewModel.select_commit.
        self._graph_table.commit_selected.connect(self._main_vm.select_commit)
        self._graph_table.open_worktree_requested.connect(self._main_vm.open_worktree)
        self._graph_table.reflog_requested.connect(self._show_reflog)
        self._graph_table.interactive_rebase_requested.connect(self._show_interactive_rebase)
        self._graph_table.bisect_requested.connect(self._show_bisect)
        self._graph_table.export_patch_requested.connect(self._show_patches)
        self._graph_table.add_worktree_requested.connect(
            lambda branch, sha: self._show_worktrees(branch=branch or None, sha=sha),
        )

        # Wire context-menu actions from the graph table.
        self._graph_table.checkout_commit_requested.connect(
            self._main_vm.checkout_commit,
        )
        self._graph_table.create_tag_requested.connect(self._on_create_tag_here)
        self._graph_table.cherry_pick_commit_requested.connect(
            self._main_vm.cherry_pick_commit,
        )
        self._graph_table.revert_commit_requested.connect(self._main_vm.revert_commit)
        self._graph_table.drop_commit_requested.connect(self._on_drop_commit)
        self._graph_table.edit_commit_message_requested.connect(
            self._on_edit_commit_message,
        )
        self._graph_table.squash_commits_requested.connect(self._on_squash_commits)
        self._graph_table.copy_diff_requested.connect(self._on_copy_diff)
        self._graph_table.discard_changes_requested.connect(self._on_discard_changes)
        self._graph_table.stash_apply_requested.connect(self._on_stash_apply_graph)
        self._graph_table.stash_pop_requested.connect(self._on_stash_pop_graph)
        self._graph_table.stash_drop_requested.connect(self._on_stash_drop_graph)
        self._graph_table.stash_push_requested.connect(self._on_stash_push_graph)
        # "Create branch here" — emitted after the inline editor
        # commits (Enter pressed); routes to MainViewModel which
        # owns the CreateBranchCommand and undo/redo bookkeeping.
        self._graph_table.create_branch_here_requested.connect(
            self._on_create_branch_here,
        )

        # Branch chip gestures: double-click on a chip checks the
        # branch out; the context menu on a chip can issue a merge or
        # rebase into the current HEAD.  Both signals carry the bare
        # ref name (e.g. ``"main"`` for the local branch, ``"origin/main"``
        # for a remote-tracking ref) and the right pane / merge verb
        # handle the resolution.
        self._graph_table.checkout_branch_requested.connect(
            self._on_graph_branch_checkout,
        )
        self._graph_table.merge_branch_requested.connect(
            self._on_graph_branch_merge,
        )
        self._graph_table.rebase_branch_requested.connect(
            self._on_graph_branch_rebase,
        )
        # Drag-and-drop on a branch chip: dropping one chip on
        # another surfaces a context menu with the same merge / rebase
        # actions, but with the *drop target* as the integration
        # branch (instead of the current HEAD).  Mirrors the left
        # panel's drag-and-drop semantics.
        self._graph_table.branch_dropped_on_branch.connect(
            self._on_graph_branch_dropped,
        )
        # "Copy branch name" / "Copy commit sha" — emitted from the
        # branch-chip context menu (right-click on a chip in the
        # leftmost column). Mirrors the equivalent wiring on the
        # left panel, which calls ``MainViewModel.copy_to_clipboard``
        # directly; here the widget stays passive and the slot
        # below forwards the value.
        self._graph_table.copy_branch_name_requested.connect(
            self._on_copy_branch_name,
        )
        self._graph_table.copy_commit_sha_requested.connect(
            self._on_copy_commit_sha,
        )

        # When the VM clears the selection (toggle-off) the graph
        # widget must also remove its highlight ring.  The reverse
        # direction (VM → graph) for a *new* selection is redundant
        # (the graph already set it on click) but harmless.
        self._main_vm.selection_changed.connect(
            self._graph_table.set_selected_sha,
        )
        # Stash toolbar actions are gated on graph selection: Push
        # and Pop are only enabled when a stash node is selected, so
        # re-evaluate them whenever the user picks / deselects a
        # commit in the graph, the stash list changes, or the
        # working-tree status changes.
        self._main_vm.selection_changed.connect(self._update_stash_actions)
        self._main_vm.branch_panel_view_model().references_changed.connect(
            self._update_repo_actions,
        )
        self._main_vm.commit_panel_view_model().file_changes_changed.connect(
            self._update_stash_actions,
        )
