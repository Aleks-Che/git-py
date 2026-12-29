"""Inspect and update one server checkout without binding a local repository."""
from __future__ import annotations

from html import escape

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QFontDatabase, QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTextEdit,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from src.core.models import CommitInfo, FileStatus, StashInfo
from src.ui.icons import chevron_icon, toolbar_icon
from src.ui.widgets.commit_detail_panel import _format_info
from src.ui.widgets.conflict_editor_widget import ConflictEditorWidget
from src.ui.widgets.conflict_panel import ConflictPanel
from src.ui.widgets.diff_view_widget import DiffLineActionMode, DiffViewWidget
from src.ui.widgets.file_list_model import STATUS_TOOLTIP, FileChangeRole
from src.ui.widgets.graph_panel import GraphTableWidget
from src.ui.widgets.remote_files_widget import RemoteFilesWidget
from src.ui.widgets.search_bar import SearchBar
from src.utils.theme import current_theme, watch_theme
from src.viewmodels.remote_repository_viewmodel import FileReview, RemoteRepositoryViewModel
from src.viewmodels.remote_search import RemoteSearchViewModel
from src.viewmodels.repo_tabs_viewmodel import RepoTab

_DATA = Qt.ItemDataRole.UserRole


def _label(text: str = "", *, bold: bool = False) -> QLabel:
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText(text)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    if bold:
        font = label.font()
        font.setBold(True)
        label.setFont(font)
    return label


def _group(tree: QTreeWidget, name: str) -> QTreeWidgetItem:
    item = QTreeWidgetItem(tree, [name])
    font = item.font(0)
    font.setBold(True)
    item.setFont(0, font)
    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsSelectable)
    item.setExpanded(True)
    return item


def _tree() -> QTreeWidget:
    tree = QTreeWidget()
    tree.setObjectName("sshReferences")
    tree.setIndentation(18)
    tree.header().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    tree.setTextElideMode(Qt.TextElideMode.ElideMiddle)
    tree.setUniformRowHeights(True)
    return tree


class _RemoteGraphWidget(GraphTableWidget):
    """Keep row selection, scrolling, tooltips and column resizing."""

    row_menu_requested = Signal(str, object)
    branch_menu_requested = Signal(object, object)

    def __init__(self, vm) -> None:
        super().__init__(vm)
        self.set_divider_positions([160, 320])
        self.setAcceptDrops(False)

    def _on_context_menu(self, position) -> None:
        # Never route SSH rows through the local graph's Git actions.
        chip = self._branch_chip_at(position.x(), position.y())
        if chip:
            self.branch_menu_requested.emit(chip, self.mapToGlobal(position))
            return
        sha = self._hit_test_commit(position.x(), position.y())
        if sha:
            self.row_menu_requested.emit(sha, self.mapToGlobal(position))

    def _on_branch_popup_select(self, full_name: str) -> None:
        sha = self._branch_popup_row_sha
        self._hide_branch_popup()
        if full_name and sha:
            self._view_model.select_commit(sha)

    def _on_external_select(self, sha: str) -> None:
        self.set_selected_sha(sha)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        super().mousePressEvent(event)
        # A ref can be inspected but never dragged into a Git operation.
        if self._drag_press_chip:
            self._drag_press_chip = None
            self._drag_press_pos = None
            sha = self._hit_test_commit(event.pos().x(), event.pos().y())
            if sha:
                self._view_model.select_commit(sha)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        event.accept()


class RemoteRepositoryPanel(QWidget):
    copy_requested = Signal(str)

    def __init__(self, vm: RemoteRepositoryViewModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._vm = vm
        self._conflict_editor: ConflictEditorWidget | None = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        bar = QWidget()
        self._toolbar = QVBoxLayout(bar)
        self._toolbar.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(bar)
        top = self._destination = QHBoxLayout()
        self._toolbar.addLayout(top)
        top.addWidget(_label("SSH", bold=True))
        self._server = QLineEdit(readOnly=True, accessibleName="SSH server")
        self._directory = QLineEdit(readOnly=True, accessibleName="Directory")
        top.addWidget(self._server, 1)
        top.addWidget(self._directory, 2)
        self._copy = QToolButton(accessibleName="Copy path", toolTip="Copy path on SSH server")
        self._copy.clicked.connect(lambda: self.copy_requested.emit(self._directory.text()))
        top.addWidget(self._copy)
        actions = QHBoxLayout()
        self._toolbar.addLayout(actions)
        actions.setSpacing(6)
        actions.addStretch(1)
        self._history = QHBoxLayout()
        self._history.setSpacing(1)
        actions.addLayout(self._history)
        self._stash = self._tool_button("stash_push")
        self._stash.setText("Stash")
        self._stash.setToolTip("Save or restore changes on the SSH server")
        self._stash.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._stash_menu = QMenu(self._stash)
        self._stash_menu.aboutToShow.connect(self._populate_stash_menu)
        self._stash.setMenu(self._stash_menu)
        actions.addWidget(self._stash)
        self._search = RemoteSearchViewModel(vm)
        self._search_bar = SearchBar(filters=False)
        self._search_bar.setObjectName("commitSearch")
        self._search_bar.setAccessibleName("Search SSH commits")
        self._search_bar.setMinimumSize(250, 30)
        self._search_bar.setMaximumWidth(398)
        self._search_icon = self._search_bar.addAction(
            toolbar_icon("search"), QLineEdit.ActionPosition.LeadingPosition,
        )
        self._search_bar.textChanged.connect(self._search.clear)
        self._search_bar.search_requested.connect(self._search.search)
        self._search_bar.match_requested.connect(self._search.navigate)
        self._search_bar.more_requested.connect(self._search.more)
        self._search.changed.connect(self._search_status)
        actions.addWidget(self._search_bar, 1)
        self._create = QPushButton("New branch…")
        self._create.clicked.connect(lambda: self._new_branch())
        top.addWidget(self._create)
        self._refresh = QPushButton("Reconnecting…")
        self._refresh.setMinimumWidth(self._refresh.sizeHint().width())
        self._refresh.setText("Refresh")
        self._refresh.clicked.connect(vm.refresh)
        # QPushButton.setText clears its shortcut on every status transition.
        QShortcut(QKeySequence.StandardKey.Refresh, self).activated.connect(self._refresh.click)
        top.addWidget(self._refresh)
        self._progress = QProgressBar(accessibleName="Git transfer on SSH server")
        self._progress.setRange(0, 100)
        self._progress.setFormat("SSH · %p%")
        self._progress.hide()
        layout.addWidget(self._progress)
        vm.network_progress.connect(self._network_progress)
        self._notice = _label()
        layout.addWidget(self._notice)

        splitter = QSplitter()
        layout.addWidget(splitter, 1)
        self._refs = _tree()
        self._refs.setHeaderLabel("References")
        self._refs.itemClicked.connect(self._navigate)
        self._refs.itemActivated.connect(self._navigate)
        self._refs.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._refs.customContextMenuRequested.connect(self._ref_actions)
        splitter.addWidget(self._refs)
        self._center = QStackedWidget()
        self._graph = _RemoteGraphWidget(vm.graph)
        self._graph.row_menu_requested.connect(self._graph_row_menu)
        self._graph.branch_menu_requested.connect(self._graph_branch_menu)
        self._center.addWidget(self._graph)
        self._center.addWidget(self._build_preview())
        splitter.addWidget(self._center)
        splitter.addWidget(self._build_details())
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([205, 680, 320])
        splitter.setChildrenCollapsible(False)
        for tree in (self._refs, self._files):
            tree.setExpandsOnDoubleClick(False)
            tree.itemExpanded.connect(self._group_icon)
            tree.itemCollapsed.connect(self._group_icon)
            tree.itemClicked.connect(self._toggle_group)
        watch_theme(self._refresh_icons)
        self._refresh_icons(current_theme())
        vm.snapshot_changed.connect(self._snapshot)
        vm.selection_changed.connect(self._selection)
        vm.preview_changed.connect(self._preview)
        vm.busy_changed.connect(self._loading)
        vm.connection_changed.connect(self._loading)
        vm.recovery_notice.connect(self._show_notice)
        vm.error_occurred.connect(self._error)
        vm.review_ready.connect(self._review_ready)
        vm.conflict_editor_changed.connect(self._show_conflict_editor)
        vm.commit_created.connect(self._summary.clear)
        vm.commit_created.connect(self._description.clear)
        self._controls()

    def set_references_visible(self, visible: bool) -> None:
        self._refs.setVisible(visible)

    def references_visible(self) -> bool:
        return not self._refs.isHidden()

    @property
    def search_available(self) -> bool:
        return self._search.available

    def focus_search(self) -> None:
        self._search_bar.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self._search_bar.selectAll()

    def _search_status(self) -> None:
        search, snap = self._search, self._vm.snapshot
        if not search.query or not snap:
            self._search_bar.show_status()
        elif search.failed or search.busy:
            self._search_bar.show_status("Search failed" if search.failed else "Searching…")
        else:
            self._search_bar.show_position(
                search.position, len(search.matches), scanned=min(snap.total, snap.limit),
                more=bool(self._vm.graph.truncated_count), limit=self._vm.graph.page_size,
            )

    @staticmethod
    def _toggle_group(item: QTreeWidgetItem) -> None:
        if item.childCount():
            item.setExpanded(not item.isExpanded())

    def _group_icon(self, item: QTreeWidgetItem) -> None:
        item.setIcon(0, chevron_icon(self.style(), item.isExpanded()))

    def _refresh_icons(self, theme) -> None:
        self._search_icon.setIcon(toolbar_icon("search"))
        self._copy.setIcon(toolbar_icon("copy"))
        self._stash.setIcon(toolbar_icon("stash_push", color=theme.stash_text))
        for tree in (self._refs, self._files):
            for i in range(tree.topLevelItemCount()):
                item = tree.topLevelItem(i)
                if item.childCount():
                    self._group_icon(item)

    def _tool_button(self, key: str) -> QToolButton:
        button = QToolButton()
        button.setProperty("gitAction", key)
        button.setProperty("sshCommand", True)
        button.setAutoRaise(True)
        button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        button.setIconSize(QSize(22, 22))
        button.setMinimumSize(48 if key in ("undo", "redo") else 62, 48)
        return button

    def _divider(self) -> None:
        divider = QFrame()
        divider.setObjectName("git-group-divider")
        divider.setFixedSize(1, 30)
        self._history.addSpacing(8)
        self._history.addWidget(divider)
        self._history.addSpacing(8)

    def set_history_actions(self, undo, redo) -> None:
        for key, action in (("undo", undo), ("redo", redo)):
            button = self._tool_button(key)
            button.setDefaultAction(action)
            self._history.addWidget(button)

    def set_sync_actions(self, fetch, pull, push, manage) -> None:
        self._divider()
        for key, action in (("fetch", fetch), ("pull", pull), ("push", push)):
            button = self._tool_button(key)
            button.setDefaultAction(action)
            self._history.addWidget(button)
        self._divider()
        self._manage = QToolButton()
        self._manage.setDefaultAction(manage)
        self._manage.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self._destination.insertWidget(self._destination.indexOf(self._create), self._manage)

    def _network_progress(self, percent: int) -> None:
        if self._vm.writing:
            self._progress.setValue(percent)
            self._progress.show()

    def _build_preview(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        header = QHBoxLayout()
        back = QPushButton("‹ Graph")
        back.clicked.connect(self._vm.close_preview)
        header.addWidget(back)
        shortcut = QShortcut(QKeySequence("Esc"), page)
        shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        shortcut.activated.connect(self._vm.close_preview)
        self._file_path = QLineEdit(readOnly=True, accessibleName="File path")
        header.addWidget(self._file_path, 1)
        self._stage = QPushButton()
        self._stage.clicked.connect(self._stage_preview)
        header.addWidget(self._stage)
        self._edit = QPushButton("Edit working file…")
        self._edit.clicked.connect(self._edit_preview)
        header.addWidget(self._edit)
        self._toggle = QPushButton("View file")
        self._toggle.clicked.connect(self._toggle_content)
        header.addWidget(self._toggle)
        layout.addLayout(header)
        self._preview_stack = QStackedWidget()
        self._diff = DiffViewWidget()
        self._diff.line_action_requested.connect(self._vm.apply_diff_line)
        self._diff.ignore_whitespace_changed.connect(self._controls)
        self._preview_stack.addWidget(self._diff)
        self._file = QPlainTextEdit(readOnly=True)
        self._file.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self._file.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self._preview_stack.addWidget(self._file)
        layout.addWidget(self._preview_stack, 1)
        return page

    def _build_details(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(5, 0, 5, 0)
        self._head = _label(bold=True)
        layout.addWidget(self._head)
        self._conflict_panel = ConflictPanel(self)
        self._conflict_panel.resolve_requested.connect(self._vm.open_conflict)
        self._conflict_panel.continue_requested.connect(self._vm.continue_operation)
        self._conflict_panel.abort_requested.connect(self._abort)
        layout.addWidget(self._conflict_panel, 1)
        self._reload_file = QPushButton("Reload file from server…")
        self._reload_file.clicked.connect(self._reload_conflict)
        self._reload_file.hide()
        layout.addWidget(self._reload_file)
        self._delete_conflict = QPushButton("Resolve by deleting…")
        self._delete_conflict.clicked.connect(self._resolve_deletion)
        self._delete_conflict.hide()
        layout.addWidget(self._delete_conflict)
        self._changes = QPushButton()
        self._changes.clicked.connect(self._vm.show_workdir)
        layout.addWidget(self._changes)
        self._details = QTextEdit(readOnly=True)
        self._details.setMaximumHeight(175)
        self._details.setAccessibleName("Commit details")
        layout.addWidget(self._details)
        self._revision_actions = QPushButton("Commit actions")
        self._revision_menu = QMenu(self._revision_actions)
        self._revision_menu.aboutToShow.connect(self._populate_revision_menu)
        self._revision_actions.setMenu(self._revision_menu)
        layout.addWidget(self._revision_actions)
        self._bulk = QWidget()
        row = QHBoxLayout(self._bulk)
        row.setContentsMargins(0, 0, 0, 0)
        self._stage_all = QPushButton("Stage all")
        self._stage_all.setProperty("role", "stage")
        self._stage_all.clicked.connect(self._vm.stage_all_unstaged)
        self._unstage_all = QPushButton("Unstage all")
        self._unstage_all.setProperty("role", "discard")
        self._unstage_all.clicked.connect(self._vm.unstage_all_staged)
        self._discard = QPushButton("Discard…")
        self._discard.setProperty("role", "discard")
        self._discard.setToolTip("Discard all tracked changes on the server")
        self._discard.clicked.connect(self._discard_tracked)
        for control in (self._stage_all, self._unstage_all, self._discard):
            row.addWidget(control)
        layout.addWidget(self._bulk)
        self._files = RemoteFilesWidget()
        self._files.stage_requested.connect(self._stage_file)
        self._files.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self._files.itemClicked.connect(self._open_file)
        self._files.itemActivated.connect(self._open_file)
        self._files.itemSelectionChanged.connect(self._update_stash_files)
        self._files.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._files.customContextMenuRequested.connect(self._file_actions)
        layout.addWidget(self._files, 1)
        self._apply_files = QPushButton("Apply selected files…")
        self._apply_files.clicked.connect(self._apply_stash_files)
        layout.addWidget(self._apply_files)
        self._form = QWidget()
        form = QVBoxLayout(self._form)
        form.setContentsMargins(0, 0, 0, 0)
        self._summary = QLineEdit(placeholderText="Commit summary")
        self._summary.setClearButtonEnabled(True)
        self._summary.textChanged.connect(self._controls)
        self._description = QPlainTextEdit(placeholderText="Description (optional)")
        self._description.setMaximumHeight(72)
        self._commit_button = QPushButton("Commit staged changes")
        self._commit_button.setProperty("role", "stage")
        self._commit_shortcut = QShortcut(self._form)
        self._commit_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._commit_shortcut.setAutoRepeat(False)
        self._commit_shortcut.activated.connect(self._commit_button.click)
        self._commit_button.clicked.connect(self._commit)
        form.addWidget(self._summary)
        form.addWidget(self._description)
        form.addWidget(self._commit_button)
        layout.addWidget(self._form)
        return panel

    def set_commit_shortcut(self, sequence: QKeySequence) -> None:
        self._commit_shortcut.setKey(sequence)
        shortcut = sequence.toString(QKeySequence.SequenceFormat.NativeText)
        self._commit_button.setToolTip(
            f"Commit on this SSH server ({shortcut}). Git hooks are disabled."
        )

    def set_tab(self, tab: RepoTab) -> None:
        self._search_bar.clear()
        # A clipped port can look like a different, valid port.
        metrics = self._server.fontMetrics()
        width = min(
            metrics.horizontalAdvance(tab.target.label), metrics.horizontalAdvance("M") * 23,
        )
        self._server.setMinimumWidth(width + 24)
        for field, text in ((self._server, tab.target.label), (self._directory, tab.path)):
            field.setText(text)
            field.setToolTip(f"<qt>{escape(text)}</qt>" if "<" in text else text)
            field.setCursorPosition(0)
        self._snapshot()
        self._selection()

    def _loading(self) -> None:
        vm = self._vm
        if not vm.writing:
            self._progress.hide()
        self._refresh.setEnabled(not vm.busy)
        if vm.offline:
            self._refresh.setText("Reconnecting…" if vm.busy and not vm.writing else "Reconnect")
            hint = "Automatic reconnect is on." if vm.auto_reconnect else "Reconnect to refresh."
            self._refresh.setToolTip(hint)
            if vm.busy and not vm.writing:
                self._notice.setText("Checking the working copy on the SSH server…")
        else:
            label = "Writing…" if vm.writing else "Loading…" if vm.busy else "Refresh"
            self._refresh.setText(label)
            self._refresh.setToolTip("")
            if vm.busy:
                self._notice.hide()
        self._controls()

    def _error(self, message: str) -> None:
        self._controls()
        if self._vm.offline:
            message = f"Offline · {message}"
            if self._vm.snapshot:
                message += " Showing the last loaded data."
        self._show_notice(message)
        if not self._vm.snapshot and not self._vm.offline:
            self._refresh.setText("Retry")

    def _show_notice(self, message: str) -> None:
        self._notice.setText(message)
        self._notice.show()

    def _snapshot(self) -> None:
        if not self._vm.offline:
            self._notice.hide()
        self._controls()
        collapsed = {
            entry.text(0)
            for i in range(self._refs.topLevelItemCount())
            if not (entry := self._refs.topLevelItem(i)).isExpanded()
        }
        self._refs.clear()
        snap = self._vm.snapshot
        conflict = self._vm.conflict_state() if self._vm.can_resolve else None
        self._conflict_panel.set_state(conflict)
        self._changes.setVisible(bool(snap and not snap.manager.is_bare and not conflict))
        self._files.setVisible(not conflict)
        if not snap:
            self._head.clear()
            return
        sha, branch = snap.head
        ref = f"Detached HEAD · {sha[:8]}" if sha and branch == "HEAD" else branch
        lines = [ref or "No commits yet"]
        if snap.manager.is_bare:
            lines.append("Bare repository")
        current = self._vm.branches.current_branch()
        if current and current.upstream:
            tracking = current.upstream
            if current.ahead is not None and current.behind is not None:
                tracking += f"  ↑{current.ahead}  ↓{current.behind}"
            lines.append(tracking)
        if snap.operation and not conflict:
            lines.append(snap.operation)
        self._head.setText("\n".join(lines))
        count = len({c.path for group in snap.groups.values() for c in group})
        self._changes.setText(f"Working changes ({count})" if count else "Working tree clean")
        self._changes.setEnabled(count > 0)

        refs = self._vm.branches
        for title, entries in (
            ("Local", refs.local_branches()), ("Remote", refs.remote_branches()),
            ("Tags", refs.tags()),
        ):
            if entries:
                group = _group(self._refs, title)
                for entry in entries:
                    head = title == "Local" and entry.is_head
                    item = QTreeWidgetItem(group, [entry.name + ("  (HEAD)" if head else "")])
                    item.setToolTip(0, escape(entry.name))
                    if head:
                        item.setFont(0, group.font(0))
                    item.setData(0, _DATA, entry.target_sha)
                    if title in ("Local", "Remote"):
                        item.setData(0, _DATA + 1, entry.name)
                        item.setData(0, _DATA + 2, title == "Remote")
        if refs.stash_list():
            group = _group(self._refs, "Stash")
            for stash in refs.stash_list():
                item = QTreeWidgetItem(group, [f"{stash.index} · {stash.message}"])
                item.setToolTip(0, escape(item.text(0)))
                item.setData(0, _DATA, stash.sha)
                item.setData(0, _DATA + 3, stash.index)
        if refs.remotes():
            group = _group(self._refs, "Remotes")
            for remote in refs.remotes():
                item = QTreeWidgetItem(group, [f"{remote.name} · {remote.url}"])
                item.setData(0, _DATA + 4, remote.name)
                item.setToolTip(0, escape(item.text(0)))
        for i in range(self._refs.topLevelItemCount()):
            group = self._refs.topLevelItem(i)
            group.setExpanded(group.text(0) not in collapsed)

    def _navigate(self, item: QTreeWidgetItem) -> None:
        sha = item.data(0, _DATA)
        if sha:
            self._vm.graph.scroll_to_commit(sha)
            self._vm.graph.select_commit(sha)

    def _selection(self) -> None:
        self._controls()
        self._files.clear()
        commit = self._vm.commit
        stash = self._vm.selected_stash
        mode = QTreeWidget.SelectionMode
        self._files.setSelectionMode(mode.ExtendedSelection if stash else mode.SingleSelection)
        self._details.setVisible(commit is not None)
        if self._vm.pending_sha:
            self._details.clear()
            self._graph.set_selected_sha(self._vm.pending_sha)
            QTreeWidgetItem(self._files, ["Loading commit…"])
            return
        if commit:
            self._graph.set_selected_sha(commit.sha)
            subject, _, body = commit.message.rstrip().partition("\n")
            description = escape(body.strip()).replace("\n", "<br>")
            self._details.setHtml(
                f"<b>{escape(subject)}</b>"
                + (f"<p>{description}</p>" if description else "")
                + f"<p>{_format_info(commit)}</p>",
            )
        else:
            self._details.clear()
            self._graph.set_selected_sha("WIP" if self._vm.groups else None)
        if not any(self._vm.groups.values()) and self._vm.snapshot:
            if commit:
                hint = "No file changes in this commit."
            elif self._vm.snapshot.rows:
                hint = "Select a commit to view changes."
            else:
                hint = "No commits yet."
            QTreeWidgetItem(self._files, [hint])
            return
        for name, changes in self._vm.groups.items():
            label = "Stashed files" if stash else name
            group = _group(self._files, f"{label} ({len(changes)})")
            for change in changes:
                item = QTreeWidgetItem(group, [change.path])
                item.setData(0, _DATA, (change.path, name == "Staged"))
                item.setData(0, FileChangeRole, change)
                status = STATUS_TOOLTIP[change.status]
                item.setToolTip(0, f"<qt>{status}<br>{escape(change.path)}</qt>")
                item.setData(0, Qt.ItemDataRole.AccessibleTextRole, f"{status} · {change.path}")

    def _stage_file(self, path: str, staged: bool) -> None:
        if self._files.staging_enabled:
            self._vm.stage_files([path], staged=staged)

    def _open_file(self, item: QTreeWidgetItem) -> None:
        data = item.data(0, _DATA)
        if data:
            self._vm.open_file(*data)

    def _toggle_content(self) -> None:
        preview = self._vm.preview
        if preview:
            self._vm.open_file(preview.path, preview.staged, content=preview.content is None)

    def _preview(self) -> None:
        self._controls()
        preview = self._vm.preview
        if preview is None:
            if not self._vm.active_editor:
                self._center.setCurrentIndex(0)
            self._file.clear()
            self._file_path.clear()
            self._diff.clear()
            return
        self._file_path.setText(preview.path)
        self._center.setCurrentIndex(1)
        if preview.content is None:
            self._toggle.setText("View file")
            self._preview_stack.setCurrentWidget(self._diff)
            if self._line_mode() and preview.patch:
                self._diff.show_worktree_patch(preview.patch, self._line_mode())
            else:
                self._diff.show_revision_patch(preview.patch or "No textual changes.")
            return
        data = preview.content.data
        if preview.content.before_deletion:
            self._file_path.setText(f"{preview.path}  ·  Before deletion")
        self._toggle.setText("View diff")
        self._preview_stack.setCurrentWidget(self._file)
        if b"\x00" in data:
            self._file.setPlainText(f"Binary file · {len(data):,} bytes")
        else:
            # Keep large blobs out of Qt's text layout, including single-line files.
            prefix = data[:1_000_000].decode("utf-8", "replace")
            lines = prefix.split("\n", 20_000)
            text = "\n".join(line[:4000] for line in lines[:20_000])
            if len(data) > 1_000_000 or text != prefix:
                text += "\n… File preview truncated."
            self._file.setPlainText(text)

    def _line_mode(self) -> DiffLineActionMode | None:
        vm, preview = self._vm, self._vm.preview
        if not (vm.can_write and preview and not vm.commit and vm.snapshot.head[0]):
            return None
        side = "Staged" if preview.staged else "Unstaged"
        if any(c.path == preview.path and c.status == FileStatus.MODIFIED
               for c in vm.groups.get(side, ())):
            return DiffLineActionMode.UNSTAGE if preview.staged else DiffLineActionMode.STAGE
        return None

    def _controls(self) -> None:
        vm = self._vm
        snap, preview = vm.snapshot, vm.preview
        worktree = bool(snap and not snap.manager.is_bare and not snap.operation)
        wip = worktree and not vm.commit and not vm.pending_sha
        ready = vm.can_write
        self._search_bar.setEnabled(self._search.available)
        self._stash.setEnabled(bool(ready and (vm.can_stash or snap.manager.stash_list)))
        self._revision_actions.setText("Stash actions" if vm.selected_stash else "Commit actions")
        self._update_stash_files()
        self._conflict_panel.setEnabled(vm.can_resume)
        self._reload_file.setEnabled(vm.can_resume)
        self._delete_conflict.setEnabled(vm.can_resume)
        if self._conflict_editor:
            self._conflict_editor.setEnabled(not vm.busy)
        self._create.setEnabled(bool(ready and snap.head[0]))
        self._revision_actions.setVisible(bool(vm.commit and worktree))
        self._revision_actions.setEnabled(ready)
        self._bulk.setVisible(wip)
        exact = ready and not (preview and not preview.content and self._diff.ignore_whitespace())
        self._files.staging_enabled = bool(exact and wip)
        self._files.viewport().update()
        self._stage_all.setEnabled(exact and bool(vm.groups.get("Unstaged")))
        self._unstage_all.setEnabled(exact and bool(vm.groups.get("Staged")))
        self._discard.setEnabled(bool(exact and snap.head[0] and vm.tracked_paths))
        self._form.setVisible(wip)
        self._summary.setReadOnly(vm.writing)
        self._description.setReadOnly(vm.writing)
        count = len(vm.groups.get("Staged", ()))
        self._commit_button.setEnabled(bool(ready and count and self._summary.text().strip()))
        self._commit_button.setText(f"Commit {count} staged file{'s' if count != 1 else ''}"
                                    if count else "Commit staged changes")
        self._stage.setVisible(bool(wip and preview))
        self._stage.setText("Unstage file" if preview and preview.staged else "Stage file")
        self._stage.setEnabled(exact)
        self._edit.setVisible(bool(wip and preview and vm.can_edit(preview.path)))
        self._edit.setEnabled(ready)
        self._toggle.setEnabled(not vm.busy and not vm.offline)
        self._diff.setEnabled(not vm.busy)

    def _commit(self) -> None:
        body = self._description.toPlainText().strip()
        self._vm.commit_changes(self._summary.text().strip() + (f"\n\n{body}" if body else ""))

    def _stage_preview(self) -> None:
        preview = self._vm.preview
        if preview and not self._vm.commit:
            self._vm.stage_files([preview.path], staged=not preview.staged)

    def _edit_preview(self) -> None:
        if self._vm.preview and not self._vm.commit:
            self._vm.review_files("edit", [self._vm.preview.path])

    def _discard_tracked(self) -> None:
        self._vm.review_files("discard", self._vm.tracked_paths)

    def _confirm(self, title: str, message: str, *, resolving: bool = False) -> bool:
        snapshot = self._vm.snapshot
        dialog = QMessageBox(self)
        dialog.setWindowTitle(title)
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(message)
        dialog.setInformativeText(f"{self._server.text()}  ·  {self._directory.text()}")
        dialog.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        dialog.setDefaultButton(QMessageBox.StandardButton.No)
        return (dialog.exec() == QMessageBox.StandardButton.Yes
                and self._vm.snapshot is snapshot
                and (self._vm.can_resume if resolving else self._vm.can_write))

    def _show_conflict_editor(self, editor) -> None:
        self._reload_file.setVisible(editor is not None)
        self._delete_conflict.hide()
        if not editor:
            if self._conflict_editor:
                self._conflict_editor.set_viewmodel(None)
            self._center.setCurrentWidget(self._graph)
            return
        if not self._conflict_editor:
            self._conflict_editor = ConflictEditorWidget(
                parent=self._center, config_path=editor.config_path,
            )
            self._conflict_editor.close_requested.connect(self._vm.close_conflict_editor)
            self._conflict_editor.save_result = self._save_resolution
            self._center.addWidget(self._conflict_editor)
        self._conflict_editor.set_viewmodel(editor)
        self._center.setCurrentWidget(self._conflict_editor)
        file = editor.snapshot
        self._delete_conflict.setVisible(file.ours_missing or file.theirs_missing)

    def _save_resolution(self, data: bytes) -> bool:
        editor = self._vm.active_editor
        if not editor or not editor.snapshot:
            return False
        file = editor.snapshot
        if side := editor.binary_side:
            if getattr(file, f"{side}_missing"):
                return self._resolve_deletion()
            return self._vm.resolve_conflict_bytes(file.path, None, snapshot=file, side=side)
        return self._vm.resolve_conflict_bytes(file.path, data, snapshot=file)

    def _reload_conflict(self) -> None:
        editor = self._vm.active_editor
        if editor and editor.snapshot:
            path = editor.snapshot.path
            message = f"Discard this draft and reload {path} from the server?"
            if self._confirm("Reload file", message, resolving=True):
                self._vm.open_conflict(path, reload=True)

    def _resolve_deletion(self) -> bool:
        editor = self._vm.active_editor
        if not editor or not editor.snapshot:
            return False
        file = editor.snapshot
        if self._confirm("Resolve by deleting", f"Delete {file.path}?", resolving=True):
            return self._vm.resolve_conflict_bytes(file.path, None, snapshot=file)
        return False

    def _abort(self, operation: str) -> None:
        message = f"Abort {operation} and discard the resolutions made so far?"
        if self._confirm("Abort operation", message, resolving=True):
            self._vm.abort_operation(operation)

    def _new_branch(self, sha: str | None = None) -> None:
        snapshot = self._vm.snapshot
        source = sha[:8] if sha else "HEAD"
        name, ok = QInputDialog.getText(self, "New branch", f"Create branch at {source}")
        if ok and name and self._vm.snapshot is snapshot:
            self._vm.create_branch(name, sha)

    def _populate_stash_menu(self) -> None:
        self._stash_menu.clear()
        if self._vm.can_write:
            self._add_stash_choices(self._stash_menu)
            items = self._vm.snapshot.manager.stash_list
            if items:
                self._stash_menu.addSeparator()
                self._add_stash_actions(self._stash_menu, self._vm.selected_stash or items[0])

    def _add_stash_choices(self, menu: QMenu) -> None:
        all_files = menu.addAction("Stash all changes…", self.stash_changes)
        all_files.setEnabled(self._vm.can_stash)
        staged = menu.addAction("Stash staged changes…", lambda: self.stash_changes(staged=True))
        staged.setEnabled(self._vm.can_stash and bool(self._vm.snapshot.groups.get("Staged")))

    def stash_changes(self, *, staged: bool = False) -> None:
        vm, snap = self._vm, self._vm.snapshot
        if not vm.can_stash:
            return
        scope = "Staged changes only" if staged else "All changes including untracked files"
        message, ok = QInputDialog.getText(
            self, "Stash changes", f"{scope} on {vm.tab.target.label}\nStash message",
            text="WIP staged" if staged else "WIP",
        )
        if ok and vm.snapshot is snap and vm.can_stash:
            (vm.stash_push_staged if staged else vm.stash_push)(message)

    def _add_stash_actions(self, menu: QMenu, stash: StashInfo) -> None:
        for action in ("Apply", "Pop", "Drop"):
            menu.addAction(
                f"{action} stash@{{{stash.index}}}…",
                lambda checked=False, a=action: self.run_stash_action(a, stash),
            )

    def run_stash_action(self, action: str, stash: StashInfo) -> None:
        vm = self._vm
        if not vm.can_write or stash not in vm.snapshot.manager.stash_list:
            return
        method, question = {
            "Apply": (vm.stash_apply, "Apply these changes and keep the stash?"),
            "Pop": (vm.stash_pop, "Apply these changes and remove the stash on success?"),
            "Drop": (vm.stash_drop, "Remove this stash without applying it?"),
        }[action]
        label = f"stash@{{{stash.index}}} · {stash.sha[:12]}\n{stash.message}"
        if self._confirm(f"{action} stash", f"{question}\n\n{label}"):
            method(stash.index)

    def _graph_row_menu(self, sha: str, position) -> None:
        vm, snap = self._vm, self._vm.snapshot
        if not snap:
            return
        menu = QMenu(self)
        if sha == "WIP":
            if vm.can_write:
                self._add_stash_choices(menu)
        else:
            if vm.can_write:
                if stash := vm.stash_for_sha(sha):
                    self._add_stash_actions(menu, stash)
                elif commit := snap.manager.cached_commit(sha):
                    self._add_commit_actions(menu, commit)
            if not menu.isEmpty():
                menu.addSeparator()
            menu.addAction("Copy commit SHA", lambda: QGuiApplication.clipboard().setText(sha))
        if not menu.isEmpty():
            vm.snapshot_changed.connect(menu.close)
            vm.connection_changed.connect(menu.close)
            menu.exec(position)
        menu.deleteLater()

    def _selected_files(self) -> list[str]:
        return [data[0] for item in self._files.selectedItems() if (data := item.data(0, _DATA))]

    def _update_stash_files(self) -> None:
        visible = self._vm.selected_stash is not None
        self._apply_files.setVisible(visible)
        if visible:
            count = len(self._selected_files())
            self._apply_files.setEnabled(self._vm.can_write and count > 0)
            self._apply_files.setText(
                f"Apply {count} stashed files…" if count > 1 else "Apply stashed file…",
            )

    def _apply_stash_files(self) -> None:
        stash = self._vm.selected_stash
        paths = self._selected_files()
        if not stash or not paths or not self._vm.can_write:
            return
        names = "\n".join(paths[:10])
        if len(paths) > 10:
            names += f"\n… and {len(paths) - 10} more"
        message = f"Restore and stage these files from stash@{{{stash.index}}}?\n\n{names}"
        if self._confirm("Apply stashed files", message) and self._vm.selected_stash == stash:
            self._vm.apply_stash_files(stash.sha, paths)

    def _ref_actions(self, pos) -> None:
        item = self._refs.itemAt(pos)
        if item and (remote := item.data(0, _DATA + 4)) and self._vm.can_write:
            snapshot = self._vm.snapshot
            menu = QMenu(self)
            fetch = menu.addAction(f"Fetch from {remote.replace('&', '&&')}")
            fetch.setEnabled(remote in self._vm.available_remotes())
            menu.addAction(self._manage.defaultAction())
            chosen = menu.exec(self._refs.viewport().mapToGlobal(pos))
            menu.deleteLater()
            if chosen is fetch and self._vm.snapshot is snapshot and self._vm.can_write:
                self._vm.fetch_changes(remote)
            return
        if item and item.data(0, _DATA + 3) is not None:
            self._graph_row_menu(item.data(0, _DATA), self._refs.viewport().mapToGlobal(pos))
            return
        name = item.data(0, _DATA + 1) if item else None
        if not name or not self._vm.can_write:
            return
        self._branch_menu(
            name, item.data(0, _DATA), item.data(0, _DATA + 2),
            self._refs.viewport().mapToGlobal(pos),
        )

    def _graph_branch_menu(self, chip: dict, position) -> None:
        refs = self._vm.branches
        remote = chip["is_remote"]
        branches = refs.remote_branches() if remote else refs.local_branches()
        for branch in branches:
            if branch.name == chip["full_name"] and branch.target_sha == chip["row_sha"]:
                self._branch_menu(branch.name, branch.target_sha, remote, position)
                return

    def _branch_menu(self, name: str, sha: str, remote: bool, position) -> None:
        snap = self._vm.snapshot
        if not self._vm.can_write:
            return
        menu = QMenu(self)
        checkout = menu.addAction("Check out branch")
        create = menu.addAction("Create branch here…")
        rename = menu.addAction("Rename branch…")
        delete = menu.addAction("Delete branch…")
        for control in (checkout, rename, delete):
            control.setVisible(not remote)
        checkout.setEnabled(name != snap.head[1])
        delete.setEnabled(name != snap.head[1])
        menu.addSeparator()
        current = snap.head[1]
        label = (current or "").replace("&", "&&")
        merge = menu.addAction(f"Merge into {label}…")
        rebase = menu.addAction(f"Rebase {label} onto this branch…")
        for control in (merge, rebase):
            control.setEnabled(bool(current and current not in (name, "HEAD")))
        menu.addSeparator()
        menu.addAction("Copy branch name", lambda: QGuiApplication.clipboard().setText(name))
        menu.addAction("Copy commit SHA", lambda: QGuiApplication.clipboard().setText(sha))
        action = menu.exec(position)
        menu.deleteLater()
        if self._vm.snapshot is not snap or not self._vm.can_write:
            return
        if action is checkout:
            self._vm.checkout_branch(name)
        elif action is create:
            self._new_branch(sha)
        elif action is rename:
            new, ok = QInputDialog.getText(self, "Rename branch", "New branch name", text=name)
            if ok and new and name != new and self._vm.snapshot is snap:
                self._vm.rename_branch(name, new)
        elif action is delete and self._confirm("Delete branch", f"Delete {name} at {sha[:8]}?"):
            self._vm.delete_branch(name)
        elif action is merge and self._confirm(
            "Merge", f"Merge {name} at {sha[:8]} into {current} with a merge commit?",
        ):
            self._vm.merge_branch(sha if remote else name, no_ff=True)
        elif action is rebase and self._confirm(
            "Rebase", f"Replay {current} onto {name} at {sha[:8]}? This rewrites history.",
        ):
            self._vm.rebase_branch(sha if remote else name)

    def _populate_revision_menu(self) -> None:
        menu = self._revision_menu
        menu.clear()
        if not self._vm.commit or not self._vm.can_write:
            return
        if stash := self._vm.selected_stash:
            self._add_stash_actions(menu, stash)
            return
        self._add_commit_actions(menu, self._vm.commit)

    def _add_commit_actions(self, menu: QMenu, commit: CommitInfo) -> None:
        sha = commit.sha
        menu.addAction("Create branch here…", lambda: self._new_branch(sha))
        menu.addAction("Check out detached HEAD…", lambda: self._detach(sha))
        reset = menu.addMenu(f"Reset to {sha[:8]}")
        for mode, description in (
            ("soft", "Keep index and working files"),
            ("mixed", "Replace index, keep working files"),
            ("hard", "Replace index and working files"),
        ):
            action = reset.addAction(f"{mode.title()} · {description}…")
            action.triggered.connect(
                lambda checked=False, m=mode, d=description: self._reset(sha, m, d),
            )
        menu.addSeparator()
        pick = menu.addAction("Cherry-pick…", lambda: self._pick(sha))
        pick.setEnabled(len(commit.parents) <= 1)
        if len(commit.parents) > 1:
            revert = menu.addMenu("Revert relative to parent")
            for index, parent in enumerate(commit.parents, 1):
                revert.addAction(
                    f"{index} · {parent[:12]}…",
                    lambda checked=False, i=index: self._revert(sha, i),
                )
        else:
            menu.addAction("Revert…", lambda: self._revert(sha))
        shas = self._graph.selected_shas()
        squash = menu.addAction("Squash selected commits…", lambda: self._squash(shas))
        squash.setEnabled(len(shas) > 1 and sha in shas and "WIP" not in shas
                          and not any(self._vm.stash_for_sha(s) for s in shas))
        squash.setToolTip("Shift-click a range in the graph to select commits.")
        menu.addAction("Drop commit…", lambda: self._drop(sha))

    def _pick(self, sha: str) -> None:
        if self._confirm("Cherry-pick", f"Apply {sha[:12]} and commit on this checkout?"):
            self._vm.cherry_pick(sha, auto_commit=True)

    def _revert(self, sha: str, mainline: int = 0) -> None:
        relative = f" relative to parent {mainline}" if mainline else ""
        if self._confirm("Revert", f"Create a commit reversing {sha[:12]}{relative}?"):
            self._vm.revert_commit(sha, mainline)

    def _drop(self, sha: str) -> None:
        if self._confirm("Drop commit", f"Remove {sha[:12]} and rewrite the current branch?"):
            self._vm.drop_commit(sha)

    def _squash(self, shas: list[str]) -> None:
        snap = self._vm.snapshot
        text, ok = QInputDialog.getMultiLineText(
            self, "Squash commits", f"Message for {len(shas)} commits on {snap.head[1]}",
        )
        if ok and text.strip() and snap is self._vm.snapshot and self._confirm(
            "Squash commits", f"Replace {shas[-1][:8]} through {shas[0][:8]} with one commit?",
        ):
            self._vm.squash_commits(shas, text.strip())

    def _detach(self, sha: str) -> None:
        if self._confirm("Detached HEAD", f"Check out {sha[:8]} without a branch?"):
            self._vm.checkout_commit(sha)

    def _reset(self, sha: str, mode: str, description: str) -> None:
        if self._confirm(f"{mode.title()} reset", f"Move HEAD to {sha[:8]}?\n{description}."):
            self._vm.reset(sha, mode)

    def _file_actions(self, pos) -> None:
        item = self._files.itemAt(pos)
        data = item.data(0, _DATA) if item else None
        vm, snap = self._vm, self._vm.snapshot
        if data and vm.can_write and vm.selected_stash:
            if not item.isSelected():
                self._files.setCurrentItem(item)
            menu = QMenu(self)
            restore = menu.addAction(self._apply_files.text())
            chosen = menu.exec(self._files.viewport().mapToGlobal(pos))
            menu.deleteLater()
            if chosen is restore and vm.snapshot is snap:
                self._apply_stash_files()
            return
        if not data or not vm.can_write or vm.commit or not self._stage.isEnabled():
            return
        path, staged = data
        menu = QMenu(self)
        stage = menu.addAction("Unstage file" if staged else "Stage file")
        edit = menu.addAction("Edit working file…")
        edit.setEnabled(vm.can_edit(path))
        stash = menu.addAction("Stash this file…")
        stash.setEnabled(vm.can_stash)
        ignore = menu.addAction("Ignore this path")
        stop = menu.addAction("Stop tracking ignored file…")
        repair = menu.addAction("Repair file status")
        tracked = path in vm.tracked_paths
        stop.setEnabled(tracked)
        repair.setEnabled(tracked)
        menu.addSeparator()
        remove = menu.addAction("Discard changes…" if tracked else "Delete from disk…")
        remove.setEnabled(not tracked or bool(snap.head[0]))
        action = menu.exec(self._files.viewport().mapToGlobal(pos))
        menu.deleteLater()
        if snap is not vm.snapshot or not vm.can_write or vm.commit:
            return
        if action is stage:
            vm.stage_files([path], staged=not staged)
        elif action is edit:
            vm.review_files("edit", [path])
        elif action is stash and self._confirm(
            "Stash file", f"Save staged and working changes to {path} in a new stash?",
        ):
            vm.stash_single_file(path)
        elif action is ignore:
            vm.ignore_file(path)
        elif action is stop and self._confirm("Stop tracking", f"Remove {path} from the index?"):
            vm.stop_tracking_files([path])
        elif action is repair:
            vm.repair_file_status([path])
        elif action is remove:
            vm.review_files("discard" if tracked else "delete", [path])

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._vm.pending_review:
            QTimer.singleShot(0, self, self._show_pending_review)

    def _show_pending_review(self) -> None:
        if self._vm.pending_review:
            self._review_ready(self._vm.pending_review)

    def _review_ready(self, review: FileReview) -> None:
        if not self.isVisible():
            return
        self._vm.pending_review = None
        if self._vm.snapshot is not review.snapshot or not self._vm.can_write:
            return
        if review.action == "edit":
            _RemoteEditorDialog(self._vm, review, self).open()
            return
        data = review.data
        names = "\n".join(data.paths[:10])
        if len(data.paths) > 10:
            names += f"\n… and {len(data.paths) - 10} more"
        title = ("Discard staged and unstaged changes"
                 if review.action == "discard" else "Delete file")
        detail = "Restore to HEAD" if review.action == "discard" else "Delete from disk"
        message = f"{detail}?\n\n{names}\n\nUndo backup · {data.backup_bytes:,} bytes"
        if self._confirm(title, message):
            self._vm.apply_review(review)


class _RemoteEditorDialog(QDialog):
    """Edit the complete file, independently of any truncated read-only preview."""

    def __init__(self, vm: RemoteRepositoryViewModel, review: FileReview, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(f"{review.data.path} · {vm.tab.target.label}")
        self.resize(800, 540)
        self._vm = vm
        self._review = review
        layout = QVBoxLayout(self)
        path = f"{vm.tab.path.rstrip('/')}/{review.data.path}"
        layout.addWidget(_label(f"SSH · {vm.tab.target.label}  ·  {path}", bold=True))
        self._editor = QPlainTextEdit()
        self._editor.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self._editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self._editor.setPlainText(review.data.text)
        self._initial_text = self._editor.toPlainText()
        layout.addWidget(self._editor)
        self._status = _label()
        layout.addWidget(self._status)
        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel,
        )
        self._buttons.accepted.connect(self._save)
        self._buttons.rejected.connect(self.reject)
        self._buttons.button(QDialogButtonBox.StandardButton.Save).setShortcut(
            QKeySequence.StandardKey.Save,
        )
        layout.addWidget(self._buttons)
        vm.busy_changed.connect(self._activity)
        vm.file_saved.connect(self.accept)
        vm.error_occurred.connect(self._status.setText)

    def _save(self) -> None:
        text = self._editor.toPlainText()
        if text == self._initial_text:
            self.accept()
            return
        self._vm.apply_review(self._review, text=text)

    def _activity(self, busy: bool) -> None:
        self._editor.setReadOnly(busy)
        self._buttons.setEnabled(not busy)
        if busy:
            self._status.setText("Saving on the server…")
        elif not self._vm.can_write:
            self._buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(False)

    def reject(self) -> None:
        if not self._vm.writing:
            super().reject()
