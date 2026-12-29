"""Left references panel: local/remote branches, tags, stash.

The widget is a passive view bound to
:class:`src.viewmodels.branch_panel_viewmodel.BranchPanelViewModel`
for data and to :class:`src.viewmodels.main_viewmodel.MainViewModel`
for the mutating verb methods. It owns zero Git state and never
talks to ``pygit2`` directly.

The pinned toolbar controls the local and remote branch groups. Folders
show path components while leaves carry the unabridged reference name,
so graph navigation, drag and drop and Git actions share one identity.
Worktrees and Submodules load lazily when the user expands their section.

Context menu (right-click):

* On a local branch: **Checkout**, **Merge into current…**,
  **Rebase onto current…**, **Create Branch from here…**,
  **Rename…**, **Delete**, **Cherry-pick HEAD…** (a placeholder —
  real cherry-pick is in Stage 5+).
* On a remote branch: **Create Branch from here…**.
* On a tag: **Create Branch from here…**, **Cherry-pick {tag}…**.
* On empty space (or top-level group): **Create Branch from HEAD…**.

Drag-and-drop: dragging a local branch onto another local branch
opens a small menu with **Merge {source} into {target}** and
**Rebase {source} onto {target}**. The actual operations are
invoked on :class:`MainViewModel`; the panel never touches Git
state directly. Dropping a branch on itself is ignored. The same
payload supports transfers to and from the graph.

All actions ultimately call the corresponding verb method on
:class:`MainViewModel`; the panel never raises Git errors itself,
the ViewModel forwards them to its ``error_occurred`` signal.
"""
from __future__ import annotations

from html import escape
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import (
    QAction,
    QDrag,
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QFont,
)
from PySide6.QtWidgets import (
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QMenu,
    QMessageBox,
    QStyle,
    QTreeWidget,
    QTreeWidgetItem,
)
from shiboken6 import isValid

from src.core.exceptions import GitError
from src.core.models import BranchInfo
from src.ui.icons import chevron_icon
from src.ui.widgets.branch_drag import LOCAL_BRANCH as _KIND_LOCAL_BRANCH
from src.ui.widgets.branch_drag import REMOTE_BRANCH as _KIND_REMOTE_BRANCH
from src.ui.widgets.branch_drag import (
    branch_mime_data,
    read_branch_mime,
)
from src.ui.widgets.branches_bar import BranchesBarWidget
from src.ui.widgets.reference_tree import (
    _GROUP_BRANCHES,
    _GROUP_LOCAL,
    _GROUP_REMOTE,
    _GROUP_STASH,
    _GROUP_SUBMODULES,
    _GROUP_TAGS,
    _GROUP_WORKTREES,
    _ROLE_BRANCH,
    _ROLE_COUNT,
    _ROLE_FOLDER,
    _ROLE_IS_GROUP,
    _ROLE_KIND,
    _ROLE_NAME,
    ReferenceDelegate,
)
from src.utils.theme import Theme, watch_theme
from src.viewmodels.branch_panel_viewmodel import BranchPanelViewModel
from src.viewmodels.main_viewmodel import MainViewModel
from src.viewmodels.revision_compare_viewmodel import RevisionCompareViewModel

_KIND_TAG = "tag"
_KIND_STASH = "stash"
_KIND_WORKTREE = "worktree"
_KIND_SUBMODULE = "submodule"

_PLACEHOLDER_TEXT = "No repository opened"


class LeftPanel(QTreeWidget):
    """References tree (branches, tags, stash) bound to the two ViewModels."""

    comparison_start_requested = Signal(str, str)
    compare_branches_requested = Signal(str, str, str, str)
    manage_worktrees_requested = Signal(str)
    manage_submodules_requested = Signal(str)
    reflog_requested = Signal(str)
    add_worktree_requested = Signal(str, str)

    def __init__(
        self,
        view_model: BranchPanelViewModel,
        main_view_model: MainViewModel,
        parent=None,
        *,
        comparison: RevisionCompareViewModel | None = None,
    ) -> None:
        super().__init__(parent)
        self._vm = view_model
        self._main_vm = main_view_model
        self._comparison = comparison

        self.setObjectName("branchTree")
        self.setHeaderHidden(True)
        self.setRootIsDecorated(False)
        self.setIndentation(0)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QTreeWidget.ScrollMode.ScrollPerPixel)
        self.setMouseTracking(True)
        self.setItemDelegate(ReferenceDelegate(self, self._vm))
        self._bar = BranchesBarWidget(self.header())
        header_layout = QHBoxLayout(self.header())
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.addWidget(self._bar)
        self._bar.add.toggled.connect(self._resize_header)
        self._bar.create_requested.connect(self._create_branch)
        self._bar.fold_requested.connect(self._toggle_groups)
        self._main_vm.busy_changed.connect(self._update_bar)
        self._chevrons = {}
        self._branch_view_mode = "folders"
        self._folders: dict[str, QTreeWidgetItem] = {}
        self._folder_expansion: dict[str, bool] = {}

        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.setSelectionMode(QTreeWidget.SelectionMode.SingleSelection)
        self.setExpandsOnDoubleClick(False)  # we handle double-click ourselves
        self.setAcceptDrops(True)
        self.setDragEnabled(True)
        self.setDragDropMode(QTreeWidget.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.CopyAction)
        self.setDropIndicatorShown(True)

        self._show_placeholder()

        self._group_branches: QTreeWidgetItem | None = None
        self._group_local: QTreeWidgetItem | None = None
        self._group_remote: QTreeWidgetItem | None = None
        self._group_tags: QTreeWidgetItem | None = None
        self._group_stash: QTreeWidgetItem | None = None
        self._group_worktrees: QTreeWidgetItem | None = None
        main_view_model.worktrees.catalog_changed.connect(self._rebuild_worktrees)
        self._group_submodules: QTreeWidgetItem | None = None
        main_view_model.submodules.catalog_changed.connect(self._rebuild_submodules)

        self._vm.references_changed.connect(self._rebuild)
        self.itemDoubleClicked.connect(self._on_double_clicked)
        self.itemClicked.connect(self._on_item_clicked)
        self.customContextMenuRequested.connect(self._on_context_menu)
        watch_theme(self._refresh_chevrons)
        self.itemExpanded.connect(self._on_group_toggled)
        self.itemCollapsed.connect(self._on_group_toggled)

        # R3.4 (M20): remember the user's expansion + selection between
        # rebuilds. The references panel is fully cleared and re-populated
        # whenever ``references_changed`` fires (HEAD switch, fetch, pull,
        # branch create/delete, …). Without this cache the user loses
        # whichever group they had collapsed and whichever leaf they
        # had selected, on every refresh.
        self._expanded_groups = self._default_groups()
        self._selected_kind: str | None = None
        self._selected_name: str | None = None
        # Re-restore the selection after a clear()/rebuild cycle.
        self.itemSelectionChanged.connect(self._on_selection_changed)

    def _on_selection_changed(self) -> None:
        """Cache the currently selected leaf's identity for the next rebuild."""
        items = self.selectedItems()
        if not items:
            return
        item = items[0]
        kind = item.data(0, _ROLE_KIND)
        name = item.data(0, _ROLE_NAME)
        if kind is None or name is None:
            return
        self._selected_kind = str(kind)
        self._selected_name = str(name)

    # ----- build / rebuild --------------------------------------------

    def set_branch_view_mode(self, mode: str) -> None:
        """Switch the local list using the existing snapshot, without asking Git."""
        mode = "flat" if mode == "flat" else "folders"
        if self._branch_view_mode != mode:
            self._branch_view_mode = mode
            if self._group_local is not None:
                self._rebuild()
            else:
                self._expanded_groups = self._default_groups()

    def _default_groups(self) -> set[str]:
        groups = {_GROUP_BRANCHES, _GROUP_LOCAL}
        if self._branch_view_mode == "flat":
            groups.add(_GROUP_REMOTE)
        return groups

    def _show_placeholder(self) -> None:
        self.setHeaderHidden(True)
        self._bar.add.setChecked(False)
        self._placeholder = QTreeWidgetItem(self, [_PLACEHOLDER_TEXT])
        self._placeholder.setDisabled(True)

    def _resize_header(self) -> None:
        self.header().setFixedHeight(self._bar.sizeHint().height())

    def _update_bar(self) -> None:
        self._bar.set_context(
            self._vm.current_branch_name() or "",
            bool(self._vm.head_sha) and not self._main_vm.is_busy(),
        )

    def _create_branch(self, name: str) -> None:
        if not self._vm.head_sha or self._main_vm.is_busy():
            return
        self._main_vm.create_branch(name)
        # The command refreshes references on success. Reveal the new leaf
        # without selecting it or changing the checked-out branch.
        if self._group_local:
            leaf = self._find_child(self._group_local, _KIND_LOCAL_BRANCH, name)
            if leaf:
                self.scrollToItem(leaf)

    def _sections(self) -> list[QTreeWidgetItem]:
        return [item for item in (
            self._group_local, self._group_remote, self._group_tags, self._group_stash,
            self._group_worktrees, self._group_submodules,
        ) if item is not None]

    def _folded(self) -> bool:
        return not any(i.isExpanded() for i in self._sections() if not i.isHidden())

    def _toggle_groups(self) -> None:
        sections = self._sections()
        if not self._folded():
            for group in sections:
                if group.isExpanded():
                    group.setExpanded(False)
        elif self._group_local:
            # Restore the default view. Don't trigger lazy catalogs or network work.
            for key, folder in self._folders.items():
                if key.startswith(_KIND_LOCAL_BRANCH + ":"):
                    folder.setExpanded(True)
            self._group_branches.setExpanded(True)
            self._group_local.setExpanded(True)
            if self._branch_view_mode == "flat" and not self._group_remote.isHidden():
                self._group_remote.setExpanded(True)

    @staticmethod
    def _group(parent, label: str) -> QTreeWidgetItem:
        group = QTreeWidgetItem(parent, [label])
        group.setData(0, _ROLE_IS_GROUP, True)
        group.setFlags(group.flags() & ~(
            Qt.ItemFlag.ItemIsDragEnabled | Qt.ItemFlag.ItemIsSelectable
        ))
        return group

    def _add_branches(
        self, root: QTreeWidgetItem, branches: list[BranchInfo], kind: str,
    ) -> None:
        local = kind == _KIND_LOCAL_BRANCH
        current = self._vm.current_branch_name()
        grouped = not local or self._branch_view_mode == "folders"
        counts: dict[str, int] = {}
        # Put direct children before subfolders, preserving the VM order within
        # each level. Never resolve a branch by its shortened visible label.
        for branch in sorted(branches, key=lambda b: (
            b.name.count("/") if grouped else 0, b.name != current,
        )):
            parent = root
            key = kind + ":"
            parts = branch.name.split("/")[:-1] if grouped else ()
            for part in parts:
                key += part
                if key not in self._folders:
                    folder = self._group(parent, part)
                    folder.setData(0, _ROLE_FOLDER, key)
                    folder.setToolTip(0, escape(key.split(":", 1)[1]))
                    self._folders[key] = folder
                    counts[key] = 0
                counts[key] += 1
                parent = self._folders[key]
                key += "/"

            head = local and branch.name == current
            label = branch.name + ("  (HEAD)" if head else "")
            markers = []
            if branch.ahead:
                markers.append(f"↑{branch.ahead}")
            if branch.behind:
                markers.append(f"↓{branch.behind}")
            if markers:
                label += "  " + " ".join(markers)
            item = QTreeWidgetItem(parent, [label])
            item.setData(0, _ROLE_KIND, kind)
            item.setData(0, _ROLE_NAME, branch.name)
            item.setData(0, _ROLE_BRANCH, branch)
            if head:
                font = QFont()
                font.setBold(True)
                item.setFont(0, font)
            tip = (branch.target_sha or "")[:7]
            if local and branch.upstream:
                tooltip = (
                    f"{branch.name} → {branch.upstream}\n"
                    f"local:   {tip}\nupstream: {(branch.upstream_sha or '')[:7]}"
                )
                if markers:
                    tooltip += "\n" + "  ".join(markers)
            elif local:
                tooltip = f"{branch.name} · No upstream"
            else:
                tooltip = f"{branch.name} @ {tip}"
            item.setToolTip(0, escape(tooltip))
        for key, count in counts.items():
            self._folders[key].setData(0, _ROLE_COUNT, count)
        root.setData(0, _ROLE_COUNT, len(branches) if local else root.childCount())

    def _rebuild(self) -> None:
        """Apply one snapshot without playing an animation for each restored folder."""
        scroll = self.verticalScrollBar().value()
        self._folders.clear()
        self.setAnimated(False)
        self.itemDelegate().reset_feedback()
        self._group_branches = self._group_local = self._group_remote = None
        self._group_tags = self._group_stash = None
        self._group_worktrees = self._group_submodules = None
        self.clear()
        repo = self._vm.repository_manager()
        if repo is None:
            self._show_placeholder()
            self._folder_expansion.clear()
            self._selected_kind = self._selected_name = None
            self._expanded_groups = self._default_groups()
            return

        self.setHeaderHidden(False)
        self._resize_header()
        self._update_bar()
        self._group_branches = self._group(self, _GROUP_BRANCHES)
        self._group_local = self._group(self._group_branches, _GROUP_LOCAL)
        self._group_remote = self._group(self._group_branches, _GROUP_REMOTE)
        self._add_branches(self._group_local, self._vm.local_branches(), _KIND_LOCAL_BRANCH)
        self._add_branches(self._group_remote, self._vm.remote_branches(), _KIND_REMOTE_BRANCH)
        self._group_remote.setHidden(not self._group_remote.childCount())

        self._group_tags = self._group(self, _GROUP_TAGS)
        for tag in self._vm.tags():
            item = QTreeWidgetItem(self._group_tags, [tag.name])
            item.setData(0, _ROLE_KIND, _KIND_TAG)
            item.setData(0, _ROLE_NAME, tag.name)
            item.setToolTip(0, escape(tag.name))
        self._group_stash = self._group(self, _GROUP_STASH)
        for entry in self._vm.stash_list():
            label = f"stash@{{{entry.index}}}: {entry.message}"
            item = QTreeWidgetItem(self._group_stash, [label])
            item.setData(0, _ROLE_KIND, _KIND_STASH)
            item.setData(0, _ROLE_NAME, str(entry.index))
            item.setToolTip(0, escape(label))
        for group in (self._group_tags, self._group_stash):
            group.setData(0, _ROLE_COUNT, group.childCount())
            group.setDisabled(not group.childCount())

        if not repo.is_bare:
            self._group_worktrees = self._group(self, _GROUP_WORKTREES)
            self._rebuild_worktrees()
            self._group_submodules = self._group(self, _GROUP_SUBMODULES)
            self._rebuild_submodules()

        for key in self._folder_expansion.keys() - self._folders.keys():
            if self._branch_view_mode == "folders" or key.startswith(_KIND_REMOTE_BRANCH + ":"):
                del self._folder_expansion[key]
        for key, folder in self._folders.items():
            default = key.startswith(_KIND_LOCAL_BRANCH + ":")
            folder.setExpanded(self._folder_expansion.get(key, default))
            self._set_expand_icon(folder)
        for group in (self._group_branches, *self._sections()):
            group.setExpanded(group.text(0) in self._expanded_groups)
            self._set_expand_icon(group)
        self._bar.set_folded(self._folded())
        if self._selected_kind and self._selected_name:
            self._restore_selection(self._selected_kind, self._selected_name)
        self.verticalScrollBar().setValue(scroll)
        hint = QStyle.StyleHint.SH_Widget_Animation_Duration
        self.setAnimated(bool(self.style().styleHint(hint, None, self)))

    def _restore_selection(self, kind: str, name: str) -> None:
        """Find and re-select the item with ``(kind, name)`` in the new tree."""
        for top_index in range(self.topLevelItemCount()):
            top = self.topLevelItem(top_index)
            match = self._find_child(top, kind, name)
            if match is not None:
                # Qt scrollTo expands the ancestor chain, including folders
                # deliberately closed over the selected branch.
                auto_scroll = self.hasAutoScroll()
                self.setAutoScroll(False)
                try:
                    self.setCurrentItem(match)
                finally:
                    self.setAutoScroll(auto_scroll)
                return
        self._selected_kind = self._selected_name = None

    @staticmethod
    def _find_child(
        item: QTreeWidgetItem, kind: str, name: str,
    ) -> QTreeWidgetItem | None:
        for i in range(item.childCount()):
            child = item.child(i)
            if child.data(0, _ROLE_KIND) == kind and child.data(0, _ROLE_NAME) == name:
                return child
            nested = LeftPanel._find_child(child, kind, name)
            if nested is not None:
                return nested
        return None

    def _refresh_chevrons(self, _theme: Theme) -> None:
        self._chevrons.clear()
        for item in [self._group_branches, *self._sections(), *self._folders.values()]:
            if item is not None:
                self._set_expand_icon(item)
        self.viewport().update()

    def _set_expand_icon(self, item: QTreeWidgetItem) -> None:
        expanded = item.isExpanded()
        if expanded not in self._chevrons:
            self._chevrons[expanded] = chevron_icon(self.style(), expanded)
        item.setIcon(0, self._chevrons[expanded])

    def _rebuild_submodules(self) -> None:
        group = self._group_submodules
        if group is None:
            return
        group.takeChildren()
        manage = QTreeWidgetItem(["Manage submodules…"])
        manage.setData(0, _ROLE_KIND, "manage_submodules")
        group.addChild(manage)
        for info in self._main_vm.submodules.items:
            row = QTreeWidgetItem([f"{info.path} · {info.status}"])
            row.setData(0, _ROLE_KIND, _KIND_SUBMODULE)
            row.setData(0, _ROLE_NAME, info.path)
            row.setToolTip(0, escape("\n".join(filter(None, (
                info.path, info.display_url, info.index_sha, info.status, info.issue,
            )))))
            group.addChild(row)
            if self._selected_kind == _KIND_SUBMODULE and self._selected_name == info.path:
                row.setSelected(True)
        group.setData(0, _ROLE_COUNT, group.childCount() - 1)
        self._set_expand_icon(group)

    def _rebuild_worktrees(self) -> None:
        group = self._group_worktrees
        if group is None:
            return
        group.takeChildren()
        manage = QTreeWidgetItem(["Manage worktrees…"])
        manage.setData(0, _ROLE_KIND, "manage_worktrees")
        group.addChild(manage)
        vm = self._main_vm.worktrees
        for info in vm.items:
            revision = info.branch or f"Detached {info.sha[:8]}"
            status = []
            if info.is_current:
                status.append("current")
            elif vm.is_open(info):
                status.append("open")
            if not info.available:
                status.append("missing" if info.missing else "unavailable")
            elif info.operation:
                status.append(info.operation)
            elif info.dirty:
                status.append(f"{info.count} changed")
            else:
                status.append("ignored" if info.ignored else "clean")
            if info.locked:
                status.append("locked")
            label = " · ".join([revision, *status, Path(info.path).name])
            row = QTreeWidgetItem([label])
            row.setData(0, _ROLE_KIND, _KIND_WORKTREE)
            row.setData(0, _ROLE_NAME, info.path)
            row.setToolTip(0, escape("\n".join(filter(None, [
                label, info.path, info.sha, info.error, info.lock_reason,
            ]))))
            font = row.font(0)
            font.setBold(info.is_current)
            row.setFont(0, font)
            group.addChild(row)
            if self._selected_kind == _KIND_WORKTREE and self._selected_name == info.path:
                row.setSelected(True)
        group.setData(0, _ROLE_COUNT, group.childCount() - 1)
        self._set_expand_icon(group)

    def _on_group_toggled(self, item: QTreeWidgetItem) -> None:
        if not item.data(0, _ROLE_IS_GROUP):
            return
        self._set_expand_icon(item)
        folder = item.data(0, _ROLE_FOLDER)
        if folder:
            self._folder_expansion[folder] = item.isExpanded()
            return
        if item is self._group_worktrees:
            self._main_vm.worktrees.set_expanded(item.isExpanded())
        elif item is self._group_submodules:
            self._main_vm.submodules.set_expanded(item.isExpanded())
        if item.isExpanded():
            self._expanded_groups.add(item.text(0))
        else:
            self._expanded_groups.discard(item.text(0))
        self._bar.set_folded(self._folded())

    def moveCursor(self, action, modifiers):  # noqa: N802
        # The pinned Branches title is outside the scrollable rows. Keep
        # keyboard navigation on visible sections even above the first row.
        index = super().moveCursor(action, modifiers)
        if self._group_branches and self.itemFromIndex(index) is self._group_branches:
            if action == self.CursorAction.MoveLeft:
                return self.currentIndex()
            return self.indexFromItem(self._group_local)
        return index

    def keyPressEvent(self, event) -> None:  # noqa: N802
        item = self.currentItem()
        if item and event.key() == Qt.Key.Key_Space and not event.modifiers():
            if item.data(0, _ROLE_KIND) == _KIND_LOCAL_BRANCH:
                if not event.isAutoRepeat():
                    self._vm.toggle_favorite(item.data(0, _ROLE_NAME))
                return
        super().keyPressEvent(event)

    # ----- user actions ------------------------------------------------

    def _on_double_clicked(self, item: QTreeWidgetItem, _column: int) -> None:
        """Double-click a local branch, remote branch, or tag.

        Double-clicking a remote-tracking branch is the conventional
        "switch to the remote" gesture. When a local tracking
        branch already exists, the user almost always wants to
        abandon any unpushed local work (e.g. an unmerged merge
        commit) and land on whatever the remote is currently
        pointing at — that is the destructive "Reset Local to
        Here?" action.  The local panel pops a confirmation dialog
        for that path because ``reset --hard`` cannot be undone
        through the normal ``CommandProcessor`` undo stack.

        When the local branch does not exist yet, there is nothing
        to lose, so the dialog is skipped and the
        :meth:`MainViewModel.fetch_and_checkout_remote_branch`
        path is used directly (fetch + create + checkout).
        """
        kind = item.data(0, _ROLE_KIND)
        name = item.data(0, _ROLE_NAME)
        if kind is None:
            # Group header (Branches / Local / Remote / Tags / Stash):
            # double-click toggles the expanded state. We can't rely on
            # Qt's default expand-on-double-click because it is disabled
            # in ``__init__`` (so the row text click below is the
            # checkout trigger for leaves).
            item.setExpanded(not item.isExpanded())
            return
        if kind == _KIND_LOCAL_BRANCH and name:
            self._main_vm.request_checkout_branch(name)
        elif kind == _KIND_REMOTE_BRANCH and name:
            self._handle_remote_double_click(name)
        elif kind == _KIND_TAG and name:
            self._main_vm.create_branch(name)
        elif kind == _KIND_WORKTREE:
            self.manage_worktrees_requested.emit(name)
        elif kind == _KIND_SUBMODULE:
            self.manage_submodules_requested.emit(name)

    def _handle_remote_double_click(self, remote_branch_name: str) -> None:
        """Switch to ``remote_branch_name`` — confirm if a local branch exists.

        Splits out the double-click dispatch from
        :meth:`_on_double_clicked` so the test suite can target the
        confirmation flow without going through the whole
        ``itemDoubleClicked`` event channel.  The
        :class:`QMessageBox` is the conventional "are you sure"
        dialog for destructive actions: it shows the user the
        name of the local branch that will be reset and a clear
        statement of the consequence, with ``No`` as the default
        button so an accidental Enter does not discard work.
        """
        # ``origin/feature`` → local branch is ``feature``.
        local_name = remote_branch_name.split("/", 1)[1]
        if not self._local_branch_exists(local_name):
            # No local work to lose — just create it.
            self._main_vm.fetch_and_checkout_remote_branch(remote_branch_name)
            return
        from PySide6.QtWidgets import QMessageBox
        confirm = QMessageBox.question(
            self,
            "Reset Local Branch",
            f"Reset local '{local_name}' to match the remote?\n\n"
            f"This will discard any unpushed commits on '{local_name}' "
            f"(including the merge that is not yet on the remote). "
            f"Working-tree changes will also be lost.\n\n"
            f"Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        self._main_vm.reset_local_branch_to_remote(remote_branch_name)

    def _local_branch_exists(self, name: str) -> bool:
        """Return ``True`` if a local branch named ``name`` exists.

        Used by :meth:`_handle_remote_double_click` to decide
        whether the destructive reset path needs a confirmation
        dialog.  The check is name-only — we do not verify the
        upstream config because a local branch with the right
        name is what the user would reset regardless of where its
        upstream points.
        """
        mgr = self._main_vm.repository_manager()
        if mgr is None:
            return False
        return any(b.name == name and not b.is_remote for b in mgr.branches)

    def _on_item_clicked(self, item: QTreeWidgetItem, _column: int) -> None:
        """Single-click on a group header toggles its expanded state.

        Leaves (branches / tags / stash entries) carry a ``_ROLE_KIND``
        value; group headers do not — that is the discriminator. With
        ``setExpandsOnDoubleClick(False)`` Qt will not expand a row on
        double-click, and the tiny triangle indicator on the left is
        not a discoverable affordance. This makes the whole row
        clickable to toggle, matching GitKraken's behaviour.

        Note: a double-click fires ``itemClicked`` twice (once per
        click) before ``itemDoubleClicked`` fires. Two single-click
        toggles cancel out, so a double-click on a group header ends
        up as a single toggle via the ``itemDoubleClicked`` handler
        above — net effect: the state flips once, as expected.

        Single-click on a **leaf** (local/remote branch or tag) drives
        the graph: the commit the ref points at becomes the selected
        commit in the graph and the graph scrolls to bring it into
        view (both vertically and horizontally on the graph column).
        The double-click handler keeps its old verb (checkout /
        create branch) — the scroll-then-act sequence is what
        GitKraken does. Stash leaves are intentionally left alone on
        single-click: the user double-clicks a stash entry to open
        the apply / pop / drop context menu via the standard
        double-click path.
        """
        kind = item.data(0, _ROLE_KIND)
        if kind is None:
            item.setExpanded(not item.isExpanded())
            return
        if kind in (_KIND_LOCAL_BRANCH, _KIND_REMOTE_BRANCH, _KIND_TAG):
            self._focus_ref_on_graph(kind=kind, name=item.data(0, _ROLE_NAME))
        elif kind == _KIND_WORKTREE:
            self._main_vm.worktrees.focus(item.data(0, _ROLE_NAME))
        elif kind == "manage_worktrees":
            self.manage_worktrees_requested.emit("")
        elif kind == "manage_submodules":
            self.manage_submodules_requested.emit("")

    def _focus_ref_on_graph(self, *, kind: str, name: str | None) -> None:
        """Select the commit pointed to by *name* on the graph and scroll to it.

        Resolves *name* against the :class:`BranchPanelViewModel`
        snapshot to find the target SHA, then asks the
        :class:`MainViewModel` to make it the selected commit and the
        :class:`GraphViewModel` to scroll the graph view to it. The
        two calls go through different paths on purpose: the
        selection drives the right panel (and the selection ring on
        the graph node), the scroll moves the viewport to the commit
        row. Stash entries are filtered out by the caller.

        No-op when the ref cannot be resolved (e.g. the snapshot is
        stale) or the target SHA is empty — the right panel and the
        graph selection would otherwise be set to ``None`` and the
        current selection cleared, which is surprising for a single
        misclick on an outdated row.
        """
        if not name:
            return
        sha = self._resolve_ref_sha(kind=kind, name=name)
        if not sha:
            return
        self._main_vm.set_selected_commit(sha)
        self._main_vm.graph_view_model().scroll_to_commit(sha)

    def _resolve_ref_sha(self, *, kind: str, name: str) -> str | None:
        """Look up the commit SHA a branch / tag leaf points at.

        Branches and tags both expose ``target_sha`` on the
        :class:`BranchInfo` / :class:`TagInfo` dataclasses, so the
        lookup is uniform. Returns ``None`` if *name* is no longer
        in the panel's snapshot — that happens after a ``refresh()``
        races with a click and the user clicked the old row.
        """
        if kind == _KIND_LOCAL_BRANCH:
            for branch in self._vm.local_branches():
                if branch.name == name:
                    return branch.target_sha
        elif kind == _KIND_REMOTE_BRANCH:
            for branch in self._vm.remote_branches():
                if branch.name == name:
                    return branch.target_sha
        elif kind == _KIND_TAG:
            for tag in self._vm.tags():
                if tag.name == name:
                    return tag.target_sha
        return None

    def _on_context_menu(self, position) -> None:  # noqa: ANN001 - QPoint
        item = self.itemAt(position)
        if item is None:
            return
        existing = set(self.children())
        actions = self._context_menu_actions(item)
        if not actions:
            return
        menu = QMenu(self)
        for action in actions:
            # The builders create both actions and target pickers on this panel.
            # Adopt only unshared items for the lifetime of this popup.
            if action.parent() is self and action not in existing:
                action.setParent(menu)
                submenu = action.menu()
                if submenu is not None and submenu.parent() is self and submenu not in existing:
                    submenu.setParent(menu, submenu.windowFlags())
            menu.addAction(action)
        menu.exec(self.viewport().mapToGlobal(position))
        if isValid(menu):
            menu.deleteLater()

    def _context_menu_actions(self, item: QTreeWidgetItem) -> list[QAction]:
        """Return the list of actions a context menu would show for ``item``.

        Exposed for tests: building a real :class:`QMenu` and
        ``.exec()``ing it would require a running event loop and a
        mouse position, so we split the action-building logic out so
        the menu can be inspected synchronously.
        """
        kind = item.data(0, _ROLE_KIND)
        name = item.data(0, _ROLE_NAME)
        if item is self._group_submodules or kind in (_KIND_SUBMODULE, "manage_submodules"):
            manage = QAction("Manage submodules…", self)
            repository = self._vm.repository_manager()
            manage.setEnabled(not self._main_vm.is_busy())

            def show_submodule() -> None:
                if self._vm.repository_manager() is repository and not self._main_vm.is_busy():
                    self.manage_submodules_requested.emit(name or "")

            manage.triggered.connect(show_submodule)
            return [manage]
        if item is self._group_worktrees or kind in (_KIND_WORKTREE, "manage_worktrees"):
            manage = QAction("Manage worktrees…", self)
            manage.triggered.connect(lambda: self.manage_worktrees_requested.emit(name or ""))
            return [manage]
        if not kind or not name:
            return []
        actions: list[QAction] = []
        if kind == _KIND_LOCAL_BRANCH:
            actions.extend(self._local_branch_actions(name))
        elif kind == _KIND_REMOTE_BRANCH:
            actions.extend(self._remote_branch_actions(name))
        elif kind == _KIND_TAG:
            create_from = QAction(f"Create Branch from {name}…", self)
            create_from.triggered.connect(lambda: self._prompt_create_branch(from_name=name))
            actions.append(create_from)
            actions.extend(self._tag_cherry_pick_actions(name))
        elif kind == _KIND_STASH:
            apply = QAction("Apply Stash", self)
            apply.triggered.connect(
                lambda checked=False, i=int(name): self._apply_stash(i),
            )
            actions.append(apply)
            pop = QAction("Pop Stash", self)
            pop.triggered.connect(
                lambda checked=False, i=int(name): self._pop_stash(i),
            )
            actions.append(pop)
            drop = QAction("Drop Stash", self)
            drop.triggered.connect(
                lambda checked=False, i=int(name): self._drop_stash(i),
            )
            actions.append(drop)
        return actions

    def _comparison_actions(self, ref: str) -> list[QAction]:
        if self._comparison is None:
            return []
        tips = self._vm.branch_tips()
        manager = self._vm.repository_manager()
        if ref not in tips or manager is None:
            return []
        sha = tips[ref]

        def select():
            if manager is self._vm.repository_manager():
                self.comparison_start_requested.emit(sha, ref)

        start = QAction("Select for comparison", self)
        start.triggered.connect(select)
        actions = [start]
        first = self._comparison.first_sha
        first_ref = self._comparison.first_ref if first else ""
        branch = self._vm.current_branch_name()
        current = f"refs/heads/{branch}" if branch else None
        if first and (first, first_ref) != (sha, ref):
            label = f"Compare with selected ({first[:12]})"
        elif current in tips and current != ref:
            first, first_ref = tips[current], current
            label = "Compare with current branch"
        else:
            return actions

        def compare():
            if manager is self._vm.repository_manager():
                self.compare_branches_requested.emit(first, sha, first_ref, ref)

        pair = QAction(label, self)
        pair.triggered.connect(compare)
        actions.append(pair)
        return actions

    def _reflog_action(self, ref: str) -> QAction:
        action = QAction("View reflog…", self)
        manager = self._main_vm.repository_manager()
        action.setEnabled(manager is not None and not self._main_vm.is_busy())

        def show_log():
            if manager is self._main_vm.repository_manager():
                self.reflog_requested.emit(ref)

        action.triggered.connect(show_log)
        return action

    def _local_branch_actions(self, name: str) -> list[QAction]:
        """Build the context-menu actions for a local branch leaf."""
        actions: list[QAction] = []
        mgr = self._main_vm.repository_manager()
        is_current = (
            mgr is not None
            and mgr.head_info()[1] == name
        )
        upstream_name = self._get_upstream_remote_name(name)
        target_sha = self._resolve_local_branch_sha(name)

        # ----- push / pull (current branch only) ------------------------

        targets = self._main_vm.remote_targets()
        labels = self._main_vm.remote_action_labels(targets)
        pull = QAction(labels["pull"].replace("&", "&&") if is_current else "Pull", self)
        pull.triggered.connect(lambda: self._main_vm.run_remote_action("pull", targets))
        pull.setEnabled(is_current and mgr.cli is None)
        actions.append(pull)

        push = QAction(labels["push"].replace("&", "&&") if is_current else "Push", self)
        push.triggered.connect(lambda: self._main_vm.run_remote_action("push", targets))
        push.setEnabled(is_current)
        actions.append(push)

        # ----- checkout / merge / rebase --------------------------------

        checkout = QAction("Checkout", self)
        checkout.triggered.connect(lambda: self._main_vm.request_checkout_branch(name))
        actions.append(checkout)

        actions.extend(self._merge_rebase_against_current(name))
        actions.extend(self._comparison_actions(f"refs/heads/{name}"))
        actions.append(self._reflog_action(f"refs/heads/{name}"))

        # ``Merge into…`` / ``Rebase onto…`` submenus mirroring the
        # graph drag-and-drop UX: a one-shot target picker so the user
        # does not have to first ``checkout`` the target branch.
        merge_into = self._merge_into_submenu(name, _KIND_LOCAL_BRANCH)
        if merge_into is not None:
            actions.append(merge_into)
        rebase_onto = self._merge_into_submenu(
            name, _KIND_LOCAL_BRANCH, rebase=True,
        )
        if rebase_onto is not None:
            actions.append(rebase_onto)

        actions.append(QAction(self))
        actions[-1].setSeparator(True)

        # ----- create / rename / delete ---------------------------------

        create_from = QAction(f"Create Branch from {name}…", self)
        create_from.triggered.connect(lambda: self._prompt_create_branch(from_name=name))
        actions.append(create_from)

        rename = QAction(f"Rename {name}…", self)
        rename.triggered.connect(lambda: self._prompt_rename(old_name=name))
        actions.append(rename)

        can_delete = not is_current and name not in (
            self._main_vm.graph_view_model().branch_worktrees()
        )
        actions.append(self._delete_action(name, enabled=can_delete))

        if upstream_name:
            actions.append(self._delete_action(None, upstream_name))
            actions.append(self._delete_action(name, upstream_name, enabled=can_delete))

        actions.append(QAction(self))
        actions[-1].setSeparator(True)

        # ----- copy -----------------------------------------------------

        copy_name = QAction("Copy branch name", self)
        copy_name.triggered.connect(lambda: self._main_vm.copy_to_clipboard(name))
        actions.append(copy_name)

        if target_sha:
            copy_sha = QAction("Copy commit sha", self)
            copy_sha.triggered.connect(lambda: self._main_vm.copy_to_clipboard(target_sha))
            actions.append(copy_sha)

        actions.append(QAction(self))
        actions[-1].setSeparator(True)

        # ----- tag ------------------------------------------------------

        if target_sha:
            create_tag = QAction("Create tag here…", self)
            create_tag.triggered.connect(
                lambda checked=False, s=target_sha, n=name: (
                    self._prompt_create_tag(annotated=False, sha=s, from_name=n)
                ),
            )
            actions.append(create_tag)

            create_annotated = QAction("Create annotated tag here…", self)
            create_annotated.triggered.connect(
                lambda checked=False, s=target_sha, n=name: (
                    self._prompt_create_tag(annotated=True, sha=s, from_name=n)
                ),
            )
            actions.append(create_annotated)
            worktree = QAction("Add worktree…", self)
            worktree.triggered.connect(
                lambda: self.add_worktree_requested.emit(name, target_sha),
            )
            actions.append(worktree)

        return actions

    def _remote_branch_actions(self, name: str) -> list[QAction]:
        """Build the context-menu actions for a remote branch leaf.

        ``name`` is like ``origin/main``. The leading segment is the
        remote name; the rest is the branch name on the remote.
        """
        actions: list[QAction] = []
        remote_name = self._vm.get_remote_for_branch(name)
        # Resolve the SHA of this remote-tracking branch.
        target_sha = None
        for b in self._vm.remote_branches():
            if b.name == name:
                target_sha = b.target_sha
                break

        # ----- checkout (create local tracking branch) ------------------

        checkout = QAction(f"Checkout {name} as local branch", self)
        checkout.triggered.connect(
            lambda n=name: self._handle_remote_double_click(n),
        )
        actions.append(checkout)
        actions.extend(self._comparison_actions(f"refs/remotes/{name}"))
        actions.append(self._reflog_action(f"refs/remotes/{name}"))

        # ``Merge into…`` / ``Rebase onto…`` submenus so the user can
        # merge a remote-tracking tip straight into any local branch
        # without first checking it out. :meth:`_merge_drop` /
        # :meth:`_rebase_drop` transparently run fetch+checkout for
        # the remote source before the actual merge/rebase.
        merge_into = self._merge_into_submenu(name, _KIND_REMOTE_BRANCH)
        if merge_into is not None:
            actions.append(merge_into)
        rebase_onto = self._merge_into_submenu(
            name, _KIND_REMOTE_BRANCH, rebase=True,
        )
        if rebase_onto is not None:
            actions.append(rebase_onto)

        actions.append(QAction(self))
        actions[-1].setSeparator(True)

        # ----- create local branch from here ----------------------------

        create_from = QAction(f"Create Branch from {name}…", self)
        create_from.triggered.connect(lambda: self._prompt_create_branch(from_name=name))
        actions.append(create_from)

        # ----- delete remote branch -------------------------------------

        actions.append(self._delete_action(None, name))

        actions.append(QAction(self))
        actions[-1].setSeparator(True)

        # ----- copy -----------------------------------------------------

        copy_name = QAction("Copy branch name", self)
        copy_name.triggered.connect(lambda: self._main_vm.copy_to_clipboard(name))
        actions.append(copy_name)

        if target_sha:
            copy_sha = QAction("Copy commit sha", self)
            copy_sha.triggered.connect(lambda: self._main_vm.copy_to_clipboard(target_sha))
            actions.append(copy_sha)

        actions.append(QAction(self))
        actions[-1].setSeparator(True)

        # ----- fetch ----------------------------------------------------

        if remote_name:
            fetch_action = QAction(f"Fetch from {remote_name}", self)
            fetch_action.triggered.connect(
                lambda checked=False, r=remote_name: self._main_vm.fetch_changes(r),
            )
            actions.append(fetch_action)

        return actions

    def _merge_rebase_against_current(self, name: str) -> list[QAction]:
        """Add Merge / Rebase / Cherry-pick actions that target the current HEAD.

        If ``name`` *is* the current branch the actions are added but
        disabled — merging a branch into itself is a no-op. Cherry-pick
        is a placeholder for now; the real dialog is in Stage 5+.

        The merge action passes ``no_ff=True`` so the merge commit
        is always visible in the graph, even on a fast-forward.
        The user explicitly asked for a merge through the context
        menu; the history should reflect that explicitly instead of
        silently moving the ref.
        """
        actions: list[QAction] = []
        mgr = self._main_vm.repository_manager()
        is_current = (
            mgr is not None
            and mgr.head_info()[1] == name
        )
        merge = QAction(f"Merge {name} into current…", self)
        merge.triggered.connect(
            lambda: self._main_vm.merge_branch(
                name, target=self._current_branch_name(), no_ff=True,
            ),
        )
        merge.setEnabled(not is_current)
        actions.append(merge)
        rebase = QAction(f"Rebase {name} onto current…", self)
        rebase.triggered.connect(
            lambda: self._rebase_source_onto_target(name, self._current_branch_name()),
        )
        rebase.setEnabled(not is_current)
        actions.append(rebase)
        return actions

    def _tag_cherry_pick_actions(self, tag_name: str) -> list[QAction]:
        actions: list[QAction] = []
        cherry = QAction(f"Cherry-pick {tag_name}…", self)
        cherry.triggered.connect(lambda: self._prompt_cherry_pick(label=tag_name))
        actions.append(cherry)
        return actions

    def _merge_into_submenu(
        self,
        source_name: str,
        source_kind: str = _KIND_LOCAL_BRANCH,
        rebase: bool = False,
    ) -> QAction | None:
        """Build a ``QAction`` whose submenu merges ``source_name`` into each local branch.

        Returns ``None`` if there is no other local branch to merge
        *into* (the one branch repo never gets a submenu — there's
        nothing to choose from). The returned action carries a
        :class:`QMenu` set via :meth:`QAction.setMenu` so the parent
        context menu (built in :meth:`_on_context_menu`) shows a
        proper submenu arrow.

        ``source_kind`` matches the drag-MIME payload and supports
        both local and remote sources. The actual normalisation
        (fetch + checkout tracking branch for remote sources) is
        deferred to the click handler so the menu still builds even
        when the network is offline.
        """
        mgr = self._main_vm.repository_manager()
        if mgr is None:
            return None
        local_names = sorted(
            b.name for b in mgr.branches if not b.is_remote
        )
        candidates = [n for n in local_names if n != source_name]
        if not candidates:
            return None
        label = (
            f"Rebase {source_name} onto..." if rebase
            else f"Merge {source_name} into..."
        )
        parent_action = QAction(label, self)
        submenu = QMenu(self)
        verb = "rebase_drop" if rebase else "merge_drop"
        for target in candidates:
            action = QAction(target, submenu)
            action.triggered.connect(
                lambda checked=False, t=target, v=verb, s=source_name, k=source_kind: (
                    self._invoke_drop_action(v, s, t, k)
                ),
            )
            submenu.addAction(action)
        parent_action.setMenu(submenu)
        return parent_action

    def _invoke_drop_action(
        self,
        verb: str,
        source: str,
        target: str,
        source_kind: str,
    ) -> None:
        """Dispatch a submenu selection to the matching drop helper.

        ``verb`` is one of ``"merge_drop"`` / ``"rebase_drop"`` — the
        routing is just two calls but keeping the verb string around
        makes the menu builder above easier to read.
        """
        if verb == "merge_drop":
            self._merge_drop(source, target, source_kind)
        elif verb == "rebase_drop":
            self._rebase_drop(source, target, source_kind)

    def _current_branch_name(self) -> str:
        mgr = self._main_vm.repository_manager()
        if mgr is None:
            return ""
        return mgr.head_info()[1] or ""

    def _prompt_cherry_pick(self, label: str) -> None:
        """Ask for a SHA and dispatch :meth:`MainViewModel.cherry_pick`."""
        sha, ok = QInputDialog.getText(
            self,
            "Cherry-pick",
            f"Cherry-pick commit SHA for {label}:",
            QLineEdit.EchoMode.Normal,
            "",
        )
        if not ok:
            return
        sha = sha.strip()
        if not sha:
            return
        self._main_vm.cherry_pick(sha)

    # ----- drag-and-drop ---------------------------------------------

    def mimeData(self, items):  # noqa: ANN001, N802 - Qt override + return type
        """Return a :class:`QMimeData` whose text is the bare branch name.

        The default :class:`QTreeWidget` implementation uses the
        item's display text — which for the current branch is
        ``"name  (HEAD)"``. Overriding here gives the drop handler
        a clean identifier to work with.

        Both local and remote branches are eligible as drag sources;
        the source kind discriminator is carried in a custom MIME
        (``_BRANCH_KIND_MIME``) so :meth:`_on_drop` can tell whether
        the source is a local branch (drag → merge/rebase menu) or a
        remote-tracking ref (drag → fetch+merge dialog).

        The plain-text field still receives the bare branch name so
        downstream consumers that only know how to read text (e.g.
        another ``QTreeWidget`` accepting the same drag) keep working.
        """
        if not items:
            return None
        item = items[0]
        kind = item.data(0, _ROLE_KIND)
        if kind not in (_KIND_LOCAL_BRANCH, _KIND_REMOTE_BRANCH):
            return None
        name = item.data(0, _ROLE_NAME)
        return branch_mime_data(str(name), kind) if name else None

    def startDrag(self, _supported_actions) -> None:  # noqa: N802
        mime = self.mimeData(self.selectedItems())
        if mime is None:
            return
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.DropAction.CopyAction, Qt.DropAction.CopyAction)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if read_branch_mime(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:  # noqa: N802
        payload = read_branch_mime(event.mimeData())
        target = self.itemAt(event.position().toPoint())
        if (
            payload and target is not None
            and target.data(0, _ROLE_KIND) == _KIND_LOCAL_BRANCH
            and target.data(0, _ROLE_NAME) != payload[0]
        ):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802 - Qt override
        payload = read_branch_mime(event.mimeData())
        if payload is None:
            event.ignore()
            return
        source_name, source_kind = payload
        target_item = self.itemAt(event.position().toPoint())
        actions = self._on_drop(source_name, source_kind, target_item)
        if not actions:
            event.ignore()
            return
        menu = QMenu(self)
        for action in actions:
            menu.addAction(action)
        # H15: ``QMenu.exec`` expects a *global* screen position; pass
        # the drop point in viewport-relative coordinates and map it
        # up to global screen coordinates so the menu actually
        # appears under the cursor.
        event.acceptProposedAction()
        menu.exec(self.viewport().mapToGlobal(event.position().toPoint()))
        if isValid(menu):
            menu.deleteLater()

    def _on_drop(
        self,
        source_name: str,
        source_kind: str,
        target_item: QTreeWidgetItem | None,
    ) -> list[QAction]:
        """Return the menu actions a drop would show, or ``[]`` to ignore.

        Exposed (single-underscore) so tests can verify the menu
        contents without running a real ``QMenu.exec()``. The drop
        itself is filtered:

        * No target or invalid target → ``[]`` (ignore).
        * ``source == target`` → ``[]`` (merging a branch into itself).
        * Target is not a local branch → ``[]`` (we only allow
          dropping on local branches — merge/rebase rebases history
          onto a working-tree branch).

        ``source_kind`` (``"local_branch"`` or ``"remote_branch"``)
        is read from the :data:`_BRANCH_KIND_MIME` payload that
        :meth:`mimeData` attaches; the resulting menu is the same in
        both cases — a fetch helper transparently takes care of
        upgrading a remote source to its local tracking branch.
        """
        if not source_name or target_item is None:
            return []
        target_kind = target_item.data(0, _ROLE_KIND)
        target_name = target_item.data(0, _ROLE_NAME)
        if not target_kind or not target_name:
            return []
        if source_kind not in (_KIND_LOCAL_BRANCH, _KIND_REMOTE_BRANCH):
            return []
        if source_name == target_name:
            return []
        if target_kind != _KIND_LOCAL_BRANCH:
            return []
        return self._drop_actions(source_name, target_name, source_kind)

    def _drop_actions(
        self,
        source: str,
        target: str,
        source_kind: str = _KIND_LOCAL_BRANCH,
    ) -> list[QAction]:
        """Build the list of actions for a drop on ``target`` of ``source``.

        The merge action passes ``no_ff=True`` so the merge commit
        is always visible in the graph, even on a fast-forward.
        The user asked for a merge by dragging one branch onto
        another; the history should reflect that explicitly.

        ``source_kind`` carries the discriminator (``local_branch`` /
        ``remote_branch``) from the drag source item — needed so a
        remote source is first fetched into a local tracking branch
        before any merge or rebase is attempted. The merge/rebase
        actions themselves only ever speak local branch names.
        """
        actions: list[QAction] = []
        # Both the graph and tree retain this list until their drop menu exits.
        merge = QAction(f"Merge {source} into {target}")
        # ``QAction.triggered`` emits a single ``bool`` argument (the
        # ``checked`` flag); accepting it positionally with a default
        # of ``False`` lets the closure stay pure (no ``checked``
        # leak into our source/target args).
        merge.triggered.connect(
            lambda checked=False, s=source, t=target, k=source_kind: (
                self._merge_drop(s, t, k)
            ),
        )
        actions.append(merge)
        rebase = QAction(f"Rebase {source} onto {target}")
        rebase.triggered.connect(
            lambda checked=False, s=source, t=target, k=source_kind: (
                self._rebase_drop(s, t, k)
            ),
        )
        actions.append(rebase)
        return actions

    def _merge_drop(self, source: str, target: str, source_kind: str) -> None:
        """Run a drop-initiated merge, normalising a remote source first.

        The actual ``merge_branch(source, target)`` call needs a local
        branch — merging ``origin/main`` directly into ``main`` is not
        a meaningful ref in pygit2's terms (remote-tracking refs are
        read-only mirrors). For a remote source we first fetch+create
        a local tracking branch via
        :meth:`MainViewModel.fetch_and_checkout_remote_branch` and
        only then merge with ``no_ff=True``. Failures bubble up
        through ``error_occurred`` as usual; we don't gate this on a
        dialog because dropping a remote branch is an explicit
        ``"merge this remote tip into my local branch"`` action.
        """
        local_source = source
        if source_kind == _KIND_REMOTE_BRANCH:
            local_source = source.split("/", 1)[1]
            self._main_vm.fetch_and_checkout_remote_branch(
                source,
                on_success=lambda: self._main_vm.merge_branch(
                    local_source, target=target, no_ff=True,
                ),
            )
            return
        self._main_vm.merge_branch(local_source, target=target, no_ff=True)

    def _rebase_drop(self, source: str, target: str, source_kind: str) -> None:
        """Run a drop-initiated rebase, normalising a remote source first.

        Same normalisation logic as :meth:`_merge_drop` — for a
        remote source we fetch and create the local tracking branch
        first. After that the existing
        :meth:`_rebase_source_onto_target` helper does the
        checkout + rebase sequence as a two-step undo stack.
        """
        local_source = source
        if source_kind == _KIND_REMOTE_BRANCH:
            local_source = source.split("/", 1)[1]
            self._main_vm.fetch_and_checkout_remote_branch(
                source, on_success=lambda: self._rebase_source_onto_target(local_source, target),
            )
            return
        self._rebase_source_onto_target(local_source, target)

    def _rebase_source_onto_target(self, source: str, target: str) -> None:
        """Issue the two-command sequence: checkout ``source`` then rebase onto ``target``.

        The two commands are pushed onto the undo stack separately
        so the user can undo each step independently. If the user is
        already on ``source`` the checkout is a no-op (the VM still
        calls into the processor, which is fine). If checkout fails
        (e.g. dirty worktree), rebase is skipped.
        """
        mgr = self._main_vm.repository_manager()
        current = None
        if mgr is not None:
            current = mgr.head_info()[1]
        if current != source:
            ok = self._main_vm.checkout_branch(source)
            if not ok:
                return
        self._main_vm.rebase_branch(target)

    # ----- prompts (small dialogs) ------------------------------------

    def _prompt_create_branch(self, from_name: str | None = None) -> None:
        """Ask for a branch name; create it at ``from_name`` (HEAD if ``None``)."""
        name, ok = QInputDialog.getText(
            self,
            "Create Branch",
            f"New branch name (from {'HEAD' if from_name is None else from_name!r}):",
            QLineEdit.EchoMode.Normal,
            "",
        )
        if not ok:
            return
        name = name.strip()
        if not name:
            return
        self._main_vm.create_branch(name, target_sha=from_name)

    def _prompt_rename(self, old_name: str) -> None:
        new_name, ok = QInputDialog.getText(
            self,
            "Rename Branch",
            f"Rename {old_name!r} to:",
            QLineEdit.EchoMode.Normal,
            old_name,
        )
        if not ok:
            return
        new_name = new_name.strip()
        if not new_name or new_name == old_name:
            return
        try:
            self._main_vm.rename_branch(old_name, new_name)
        except GitError as exc:
            QMessageBox.warning(self, "Rename Branch", str(exc))

    def _delete_action(
        self, local: str | None, remote: str | None = None, *, enabled: bool = True,
    ) -> QAction:
        label = " and ".join(name for name in (local, remote) if name)
        action = QAction(f"Delete {label}", self)
        manager = self._main_vm.repository_manager()
        action.setEnabled(enabled and not (remote and remote.endswith("/HEAD")))

        def prompt() -> None:
            if manager is self._main_vm.repository_manager():
                self._prompt_delete(local, remote)

        action.triggered.connect(prompt)
        return action

    def _prompt_delete(self, name: str | None, remote: str | None = None) -> None:
        manager = self._main_vm.repository_manager()
        plan = self._main_vm.preview_branch_deletion(name, remote)
        if plan is None:
            return
        lines = [
            f"Delete the following in <b>{escape(plan.path)}</b>?",
            f"Commits not merged into HEAD ({plan.head[:12]})",
        ]
        if plan.local:
            tip = plan.local
            lines.append(
                f"Local <b>refs/heads/{escape(tip.name)}</b> ({tip.sha[:12]})"
                f" — <b>{tip.unmerged}</b> unmerged"
            )
        if plan.remote:
            target = plan.remote
            tip = target.tracking
            lines.append(
                f"Server <b>{escape(target.remote)}</b> · <b>{escape(target.ref)}</b><br>"
                f"Last known refs/remotes/{escape(tip.name)} ({tip.sha[:12]})"
                f" — <b>{tip.unmerged}</b> unmerged"
            )
            if plan.local:
                lines.append("The local branch is deleted first, even if the server refuses.")
            lines.append("<b>Undo cannot restore a branch on the server.</b>")
        if (plan.local and plan.local.unmerged) or (plan.remote and plan.remote.tracking.unmerged):
            lines.append("<b>Unmerged commits may become unreachable.</b>")
        confirm = QMessageBox.question(
            self,
            "Delete Branch",
            "<p>" + "</p><p>".join(lines) + "</p>",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        if manager is self._main_vm.repository_manager():
            self._main_vm.confirm_branch_deletion(plan)

    # ----- helpers: branch metadata -----------------------------------

    def _get_upstream_remote_name(self, local_name: str) -> str | None:
        """Return the remote-tracking name for *local_name*, e.g. ``origin/main``.

        Returns ``None`` when the branch has no upstream configured or
        the upstream is not a remote-tracking reference (e.g. another
        local branch).
        """
        mgr = self._main_vm.repository_manager()
        if mgr is None:
            return None
        try:
            if mgr.cli:
                ref = mgr.cli.text(
                    "for-each-ref", "--format=%(upstream)", f"refs/heads/{local_name}",
                ).strip()
                if ref.startswith("refs/remotes/"):
                    return ref.removeprefix("refs/remotes/")
                return None
            branch = mgr.repo.lookup_branch(local_name)
            if branch is None:
                return None
            upstream = branch.upstream_name
            if upstream and upstream.startswith("refs/remotes/"):
                return upstream[len("refs/remotes/"):]
        except Exception:
            pass
        return None

    def _resolve_local_branch_sha(self, name: str) -> str | None:
        """Look up the commit SHA a local branch points at."""
        for branch in self._vm.local_branches():
            if branch.name == name:
                return branch.target_sha
        return None

    # ----- prompts (small dialogs) ------------------------------------

    def _prompt_create_tag(self, *, annotated: bool, sha: str, from_name: str) -> None:
        """Ask for a tag name; create it at *sha* (lightweight or annotated)."""
        tag_name, ok = QInputDialog.getText(
            self,
            "Create Annotated Tag" if annotated else "Create Tag",
            f"Tag name (at {from_name!r}):",
            QLineEdit.EchoMode.Normal,
            "",
        )
        if not ok:
            return
        tag_name = tag_name.strip()
        if not tag_name:
            return
        message = None
        if annotated:
            msg, ok = QInputDialog.getText(
                self,
                "Tag Message",
                f"Message for annotated tag {tag_name!r}:",
                QLineEdit.EchoMode.Normal,
                "",
            )
            if not ok:
                return
            message = msg.strip() or None
        self._main_vm.create_tag(tag_name, sha, message=message)

    # ----- stash verb delegations --------------------------------------

    def _apply_stash(self, index: int) -> None:
        """Apply the stash at *index* without dropping it.

        Defers to :meth:`MainViewModel.stash_apply` so the operation
        runs through the ``CommandProcessor`` (Undo / Redo work) and
        the error path goes through the normal VM error signal.
        """
        if not self._has_stash(index):
            return
        self._main_vm.stash_apply(index)

    def _pop_stash(self, index: int) -> None:
        """Apply and drop the stash at *index*."""
        if not self._has_stash(index):
            return
        self._main_vm.stash_pop(index)

    def _drop_stash(self, index: int) -> None:
        """Drop the stash at *index* after a confirm dialog."""
        if not self._has_stash(index):
            return
        confirm = QMessageBox.question(
            self,
            "Drop Stash",
            f"Drop stash@{{{index}}}? This cannot be easily undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        self._main_vm.stash_drop(index)

    def _has_stash(self, index: int) -> bool:
        """Return ``True`` if a stash entry at *index* still exists.

        The stash list is rebuilt on every :attr:`references_changed`
        emission; between the context menu opening and the action
        firing the user could have triggered another stash op (a
        remote-side push trigger, a script, ...) that renumbers the
        entries. We re-read the live list instead of trusting the
        index captured when the menu was built.
        """
        if self._main_vm.repository_manager() is None:
            return False
        try:
            stash_list = self._main_vm.repository_manager().stash_list
        except GitError:
            return False
        return 0 <= index < len(stash_list)


__all__ = ["LeftPanel"]
