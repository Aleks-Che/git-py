"""Context menus and action bindings shared by local and SSH graph tables."""

from __future__ import annotations

from PySide6.QtCore import QPoint
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMenu
from shiboken6 import isValid


def _row_kind(row: dict) -> str:
    """Extract kind from a row dict."""
    if row.get("is_uncommitted"):
        return "wip"
    commit = row.get("commit")
    if commit is not None:
        return commit.get("kind", "commit")
    return row.get("kind", "commit")


class GraphActionsMixin:
    """Bind graph actions to view-model snapshots and table signals."""

    def _on_context_menu(self, position) -> None:
        x, y = position.x(), position.y()
        chip = self._branch_chip_at(x, y)
        if chip is not None:
            self._show_branch_context_menu(chip, position)
            return
        sha = self._hit_test_commit(x, y)
        if sha is None:
            return
        if len(self._selected_shas) >= 2:
            if sha in self._selected_shas:
                menu = self._build_multi_select_menu(self._selected_shas)
                self._exec_context_menu(menu, position)
                return
            # Right-click outside the range collapses the selection to
            # the clicked row (predictable escape from multi-select).
            self._selected_shas = [sha]
            self._selection_anchor = sha
            self._selected_sha = sha
            self.update()
        row_data = self._row_by_sha(sha)
        kind = _row_kind(row_data) if row_data else "commit"

        menu = self._build_node_menu(sha, kind)
        self._exec_context_menu(menu, position)

    def _exec_context_menu(self, menu: QMenu, position: QPoint) -> None:
        menu.exec(self.mapToGlobal(position))
        # A triggered action can close the tab during the nested event loop.
        if isValid(menu):
            menu.deleteLater()

    def _build_multi_select_menu(self, shas: list[str]) -> QMenu:
        """Build the :class:`QMenu` for a multi-selected commit range.

        Exposed (single-underscore) for synchronous tests, mirroring
        :meth:`_build_node_menu`. A pair of commits can be compared even
        if the range is not a squashable first-parent chain.
        """
        ok, reason = self._squash_range_validity(shas)
        menu = QMenu(self)
        if len(shas) >= 2 and all(self._is_commit_row(sha) for sha in shas):
            if len(shas) == 2:
                self._add_compare_action(menu, "Compare two commits", shas[-1], shas[0])
                self._add_bisect_action(menu, "Bisect between commits…", shas[-1], shas[0])
            series = list(shas)
            generation = self._view_model.binding_generation

            def compare_series(touched: bool) -> None:
                if self._view_model.binding_generation == generation:
                    self.compare_series_requested.emit(series, touched)

            summary = menu.addAction("Compare series result")
            summary.setToolTip("From the oldest commit’s first parent to the newest commit")
            summary.triggered.connect(lambda: compare_series(False))
            touched = menu.addAction("All touched paths")
            touched.setToolTip("Individual changes in each selected commit, using parent 1")
            touched.triggered.connect(lambda: compare_series(True))
            export = menu.addAction("Export patch series…")
            export.setEnabled(self._squash_range_validity(shas, allow_root=True)[0])
            export.setToolTip("Save the selected, consecutive non-merge commits as a mailbox")

            def export_series() -> None:
                if self._view_model.binding_generation == generation:
                    self.export_patch_requested.emit("series", series[-1], series[0])

            export.triggered.connect(export_series)
            menu.addSeparator()
        squash_action = menu.addAction(f"Squash ({len(shas)}) commits")
        squash_action.setEnabled(ok)
        if not ok:
            squash_action.setToolTip(reason)
        squash_action.triggered.connect(
            lambda checked=False, s=list(shas): self.squash_commits_requested.emit(s),
        )
        return menu

    def _squash_range_validity(
        self, shas: list[str], *, allow_root: bool = False,
    ) -> tuple[bool, str]:
        """Check the selected range against the squash preconditions.

        Returns ``(ok, reason)``; ``reason`` explains a ``False`` and
        mirrors the core ``squash_commits`` rejections so the menu
        item's tooltip matches the eventual domain error.
        """
        if len(shas) < 2:
            return False, "Select at least two commits"
        rows = []
        for sha in shas:
            row_data = self._row_by_sha(sha)
            if row_data is None:
                return False, "Selection is out of date — refresh the graph"
            rows.append(row_data)
        if any(_row_kind(rd) != "commit" for rd in rows):
            return False, "Stash/WIP rows cannot be squashed"
        for i, row_data in enumerate(rows):
            parents = (row_data.get("commit") or {}).get("parents", [])
            if len(parents) > 1:
                return False, "Merge commits cannot be squashed"
            if i + 1 < len(rows):
                next_sha = (rows[i + 1].get("commit") or {}).get("sha")
                if not parents or parents[0] != next_sha:
                    return False, "Selected commits are not a contiguous chain"
        if not allow_root and not (rows[-1].get("commit") or {}).get("parents"):
            return False, "The root commit cannot be squashed"
        return True, ""

    def _is_commit_row(self, sha: str) -> bool:
        row = self._row_by_sha(sha)
        return row is not None and _row_kind(row) == "commit"

    def _add_bisect_action(self, menu: QMenu, label: str, good: str, bad: str) -> None:
        generation = self._view_model.binding_generation
        action = menu.addAction(label)
        action.setToolTip(f"Good: {good} · Bad: {bad}")

        def request() -> None:
            if self._view_model.binding_generation == generation:
                self.bisect_requested.emit(good, bad)

        action.triggered.connect(request)

    def _add_compare_action(
        self, menu: QMenu, label: str, left: str, right: str, *, selected_ref: str = "",
    ) -> None:
        action = menu.addAction(label)
        action.setToolTip(f"{left} → {right}")
        generation = self._view_model.binding_generation

        def compare() -> None:
            if self._view_model.binding_generation == generation:
                self._request_comparison(left, right, selected_ref)

        action.triggered.connect(compare)

    def _request_comparison(self, left: str, right: str, selected_ref: str) -> None:
        if selected_ref:
            self.compare_selected_requested.emit(left, right, selected_ref)
        else:
            self.compare_commits_requested.emit(left, right)

    def _build_node_menu(self, sha: str, kind: str) -> QMenu:
        """Build the :class:`QMenu` for a node row (commit/stash/WIP).

        Exposed (single-underscore) so tests can inspect the menu
        synchronously without running ``QMenu.exec()`` (which would
        block on user input). Mirrors the contract of
        :meth:`_build_branch_menu_actions`: the helper produces a real
        ``QMenu`` parented to ``self`` and tests can read its
        :meth:`QMenu.actions` list (which excludes separators, so
        assertions simply look up the labels they care about).

        ``kind`` is one of ``"stash"``, ``"wip"`` or ``"commit"`` (the
        default). The signal-payload contract per row kind:

        * ``stash`` — :attr:`stash_apply_requested` /
          :attr:`stash_pop_requested` / :attr:`stash_drop_requested` /
          :attr:`copy_diff_requested` /
          :attr:`copy_commit_sha_requested` (the row's real OID —
          stash entries are backed by real commits).
        * ``wip`` — :attr:`stash_push_requested` (new; pushed onto
          the undo stack) / :attr:`discard_changes_requested` /
          :attr:`copy_diff_requested`. The WIP marker has no real
          SHA so the "Copy SHA" verb is intentionally absent.
        * ``commit`` — :attr:`checkout_commit_requested` /
          :attr:`create_tag_requested` /
          :attr:`cherry_pick_commit_requested` /
          :attr:`revert_commit_requested` (SHA and mainline parent, 0 for non-merge) /
          :attr:`drop_commit_requested` (disabled for merge commits) /
          :attr:`edit_commit_message_requested` /
          :attr:`copy_diff_requested` /
          :attr:`copy_commit_sha_requested` (the row's full SHA).
        """
        menu = QMenu(self)
        row = self._row_by_sha(sha)
        if row and row.get("worktree"):
            item = self._view_model.worktree_changes(sha)
            opened = item and self._worktrees and self._worktrees.is_open(item)
            action = menu.addAction("Switch to tab" if opened else "Open worktree in new tab")
            action.triggered.connect(
                lambda checked=False: self.open_worktree_requested.emit(sha),
            )
            return menu
        if kind == "stash":
            apply_action = menu.addAction("Apply Stash")
            apply_action.triggered.connect(
                lambda checked=False, s=sha: self.stash_apply_requested.emit(s),
            )
            pop_action = menu.addAction("Pop Stash")
            pop_action.triggered.connect(
                lambda checked=False, s=sha: self.stash_pop_requested.emit(s),
            )
            menu.addSeparator()
            copy_diff_action = menu.addAction("Copy diff")
            copy_diff_action.triggered.connect(
                lambda checked=False, s=sha: self.copy_diff_requested.emit(s),
            )
            copy_sha_action = menu.addAction("Copy SHA")
            copy_sha_action.triggered.connect(
                lambda checked=False, s=sha: self.copy_commit_sha_requested.emit(s),
            )
            menu.addSeparator()
            drop_action = menu.addAction("Delete Stash")
            drop_action.triggered.connect(
                lambda checked=False, s=sha: self.stash_drop_requested.emit(s),
            )
        elif kind == "wip":
            stash_action = menu.addAction("Stash Changes")
            stash_action.triggered.connect(
                lambda checked=False, s=sha: self.stash_push_requested.emit(s),
            )
            menu.addSeparator()
            discard_action = menu.addAction("Discard changes")
            discard_action.triggered.connect(
                lambda checked=False, s=sha: self.discard_changes_requested.emit(s),
            )
            generation = self._view_model.binding_generation

            def export_wip(source: str) -> None:
                if self._view_model.binding_generation == generation:
                    self.export_patch_requested.emit(source, "", "")

            menu.addAction("Export staged patch…").triggered.connect(lambda: export_wip("staged"))
            menu.addAction("Export unstaged patch…").triggered.connect(
                lambda: export_wip("unstaged"),
            )
            copy_diff_action = menu.addAction("Copy diff")
            copy_diff_action.triggered.connect(
                lambda checked=False, s=sha: self.copy_diff_requested.emit(s),
            )
        else:
            checkout_action = menu.addAction("Checkout this commit")
            checkout_action.triggered.connect(
                lambda checked=False, s=sha: self.checkout_commit_requested.emit(s),
            )
            branch_action = menu.addAction("Create branch here")
            branch_action.triggered.connect(
                lambda checked=False, s=sha: self._open_commit_branch_editor(s),
            )
            worktree_action = menu.addAction("Add worktree here…")
            worktree_action.triggered.connect(
                lambda checked=False, s=sha: self.add_worktree_requested.emit("", s),
            )
            create_tag_action = menu.addAction("Create tag here…")
            create_tag_action.triggered.connect(
                lambda checked=False, s=sha: self.create_tag_requested.emit(s),
            )
            cherry_pick_action = menu.addAction("Cherry-pick commit")
            cherry_pick_action.triggered.connect(
                lambda checked=False, s=sha: self.cherry_pick_commit_requested.emit(s),
            )
            row_data = self._row_by_sha(sha)
            parents = (row_data or {}).get("commit", {}).get("parents", [])
            first = self._comparison.first_sha if self._comparison else None
            start = menu.addAction("Select for comparison")
            generation = self._view_model.binding_generation

            def select_first() -> None:
                if self._view_model.binding_generation == generation:
                    self.comparison_start_requested.emit(sha)

            start.triggered.connect(select_first)
            if first and first != sha:
                self._add_compare_action(
                    menu, f"Compare with selected {first[:8]}", first, sha,
                    selected_ref=self._comparison.first_ref,
                )
            if not parents and row_data:
                root = menu.addAction("Compare with empty tree")

                def compare_root() -> None:
                    if self._view_model.binding_generation == generation:
                        self.compare_root_requested.emit(sha)

                root.triggered.connect(compare_root)
            elif len(parents) == 1:
                self._add_compare_action(menu, "Compare with parent", parents[0], sha)
            elif len(parents) > 1:
                submenu = menu.addMenu("Compare with parent")
                for number, parent in enumerate(parents, start=1):
                    label = f"Parent {number} · {parent[:8]}"
                    self._add_compare_action(submenu, label, parent, sha)
            is_merge = len(parents) > 1
            can_revert = self._view_model.can_revert_commit()
            if is_merge:
                revert_menu = menu.addMenu("Revert commit")
                revert_action = revert_menu.menuAction()
                for number, parent_sha in enumerate(parents, start=1):
                    action = revert_menu.addAction(f"Keep parent {number}: {parent_sha[:7]}")
                    action.setToolTip("Undo the merge changes relative to this parent")
                    action.triggered.connect(
                        lambda checked=False, s=sha, p=number:
                        self.revert_commit_requested.emit(s, p),
                    )
            else:
                revert_action = menu.addAction("Revert commit")
                revert_action.triggered.connect(
                    lambda checked=False, s=sha: self.revert_commit_requested.emit(s, 0),
                )
            revert_action.setEnabled(can_revert)
            revert_action.setToolTip(
                "Create an inverse commit on the current branch" if can_revert else
                "Switch to a local branch and finish any pending Git operation first",
            )
            drop_action = menu.addAction("Drop commit")
            drop_action.setEnabled(not is_merge)
            if is_merge:
                drop_action.setToolTip("Dropping merge commits is not supported")
            drop_action.triggered.connect(
                lambda checked=False, s=sha: self.drop_commit_requested.emit(s),
            )
            edit_msg_action = menu.addAction("Edit commit message…")
            edit_msg_action.triggered.connect(
                lambda checked=False, s=sha: self.edit_commit_message_requested.emit(s),
            )
            rebase_action = menu.addAction("Interactive rebase from here…")
            rebase_action.setEnabled(len(parents) == 1)
            rebase_action.setToolTip(
                "Include this commit and its descendants through the current branch tip"
                if len(parents) == 1 else "Choose a non-root commit with one parent"
            )

            def rebase_from_here() -> None:
                if self._view_model.binding_generation == generation:
                    self.interactive_rebase_requested.emit(sha)

            rebase_action.triggered.connect(rebase_from_here)
            self._add_bisect_action(menu, "Bisect from here…", sha, "HEAD")
            menu.addSeparator()

            def export_commit() -> None:
                if self._view_model.binding_generation == generation:
                    self.export_patch_requested.emit("commit", sha, "")

            menu.addAction("Export patch…").triggered.connect(export_commit)
            copy_diff_action = menu.addAction("Copy diff")
            copy_diff_action.triggered.connect(
                lambda checked=False, s=sha: self.copy_diff_requested.emit(s),
            )
            copy_sha_action = menu.addAction("Copy SHA")
            copy_sha_action.triggered.connect(
                lambda checked=False, s=sha: self.copy_commit_sha_requested.emit(s),
            )
        return menu

    def _show_branch_context_menu(self, chip: dict, position) -> None:
        """Build and show the context menu for a branch chip.

        The menu is the branch-verb equivalent of the left panel's
        local-branch menu: double-click is not the only way to act on
        a branch, the user can also right-click and pick from a list.
        ``Checkout`` and ``Merge X into current`` are always present;
        ``Rebase X onto current`` is added as the symmetric counter-
        operation since the user could plausibly want either.  Actions
        on the current branch are disabled (merging / rebasing a
        branch onto itself is a no-op).
        """
        existing = set(self.children())
        actions = self._build_branch_menu_actions(chip)
        menu = QMenu(self)
        for action in actions:
            # addAction() does not take ownership of an existing QAction.
            if action.parent() is self and action not in existing:
                action.setParent(menu)
            menu.addAction(action)
        self._exec_context_menu(menu, position)

    def _build_branch_menu_actions(self, chip: dict) -> list[QAction]:
        """Build the :class:`QAction` list for a branch chip's context menu.

        Exposed (single-underscore) so tests can inspect the actions
        synchronously without running ``QMenu.exec()`` (which would
        block on user input).

        The same builder is used by :meth:`_show_branch_context_menu`
        for the actual menu; splitting the two lets the tests pin the
        exact label / enabled-state / signal-payload contract without
        poking at the menu lifecycle.

        The trailing ``Create Branch Here`` action opens an inline
        :class:`QLineEdit` anchored to the chip — the action itself
        does not emit a signal because we still need to capture the
        user-typed name. Once the user presses Enter in the editor,
        :meth:`_commit_inline_editor` fires
        :attr:`create_branch_here_requested` and tears the editor down.
        """
        name = chip["display"]
        full_name = chip["full_name"]
        is_remote = chip["is_remote"]
        current = self._view_model.current_branch_name()
        is_current = bool(current) and name == current and not is_remote

        actions: list[QAction] = []

        if is_remote:
            checkout_label = f"Checkout {name} (from {full_name.split('/', 1)[0]})"
        else:
            checkout_label = f"Checkout {name}"
        checkout_action = QAction(checkout_label, self)
        checkout_action.triggered.connect(
            lambda checked=False, n=full_name: self.checkout_branch_requested.emit(n),
        )
        actions.append(checkout_action)

        ref = ("refs/remotes/" if is_remote else "refs/heads/") + full_name
        generation = self._view_model.binding_generation

        def show_reflog() -> None:
            if self._view_model.binding_generation == generation:
                self.reflog_requested.emit(ref)

        reflog_action = QAction("View reflog…", self)
        reflog_action.triggered.connect(show_reflog)
        actions.append(reflog_action)

        if not is_remote:
            merge_label = f"Merge {name} into {current}" if current else f"Merge {name}"
            merge_action = QAction(merge_label, self)
            merge_action.setEnabled(bool(current) and not is_current)
            merge_action.triggered.connect(
                lambda checked=False, s=name, t=current: (
                    self.merge_branch_requested.emit(s, t) if t else None
                ),
            )
            actions.append(merge_action)

            rebase_label = f"Rebase {name} onto {current}" if current else f"Rebase {name}"
            rebase_action = QAction(rebase_label, self)
            rebase_action.setEnabled(bool(current) and not is_current)
            rebase_action.triggered.connect(
                lambda checked=False, s=name, t=current: (
                    self.rebase_branch_requested.emit(s, t) if t else None
                ),
            )
            actions.append(rebase_action)

            actions.append(self._make_separator())
            create_action = QAction("Create branch here", self)
            # Capture the chip on the lambda's closure — the menu
            # builder is called per-context-menu so we don't need the
            # caller to remember which chip was right-clicked.
            create_action.triggered.connect(
                lambda checked=False, c=chip: self._open_inline_editor(c),
            )
            actions.append(create_action)

        row_sha = chip.get("row_sha") or ""
        if row_sha and not is_remote:
            worktree = QAction("Add worktree…", self)
            worktree.triggered.connect(
                lambda: self.add_worktree_requested.emit(full_name, row_sha),
            )
            actions.append(worktree)
        if row_sha:
            create_tag_action = QAction("Create tag here…", self)
            create_tag_action.triggered.connect(
                lambda checked=False, s=row_sha: self.create_tag_requested.emit(s),
            )
            actions.append(create_tag_action)

        # ----- copy (matches the left panel's section) -------------------

        actions.append(self._make_separator())
        copy_name = QAction("Copy branch name", self)
        copy_name.triggered.connect(
            lambda checked=False, n=full_name: (self.copy_branch_name_requested.emit(n)),
        )
        actions.append(copy_name)

        if row_sha:
            copy_sha = QAction("Copy commit sha", self)
            copy_sha.triggered.connect(
                lambda checked=False, s=row_sha: (self.copy_commit_sha_requested.emit(s)),
            )
            actions.append(copy_sha)

        return actions

    def _make_separator(self) -> QAction:
        """Build a disabled QAction used as a visual menu separator."""
        sep = QAction(self)
        sep.setSeparator(True)
        return sep
