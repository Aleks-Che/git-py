"""Read-only views for an SSH checkout, independent of all local checkout actions."""
from __future__ import annotations

from PySide6.QtCore import QDateTime, Qt, Signal
from PySide6.QtGui import QFontDatabase, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from src.ui.widgets.diff_view_widget import DiffViewWidget
from src.ui.widgets.graph_panel import GraphTableWidget
from src.viewmodels.remote_repository_viewmodel import RemoteRepositoryViewModel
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
    item.setExpanded(True)
    return item


def _tree() -> QTreeWidget:
    tree = QTreeWidget()
    tree.setIndentation(14)
    tree.header().setStretchLastSection(False)
    tree.header().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    tree.setUniformRowHeights(True)
    return tree


class _ReadOnlyGraphWidget(GraphTableWidget):
    """Keep row selection, scrolling, tooltips and column resizing."""

    def __init__(self, vm) -> None:
        super().__init__(vm)
        self.set_divider_positions([160, 320])
        self.setAcceptDrops(False)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)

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
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        top = QHBoxLayout()
        top.addWidget(_label("SSH · Read only", bold=True))
        self._server = QLineEdit(readOnly=True, accessibleName="SSH server")
        self._directory = QLineEdit(readOnly=True, accessibleName="Directory")
        top.addWidget(self._server, 1)
        top.addWidget(self._directory, 2)
        copy = QPushButton("Copy path")
        copy.clicked.connect(lambda: self.copy_requested.emit(self._directory.text()))
        top.addWidget(copy)
        self._refresh = QPushButton("Refresh")
        self._refresh.clicked.connect(vm.refresh)
        self._refresh.setShortcut(QKeySequence.StandardKey.Refresh)
        top.addWidget(self._refresh)
        layout.addLayout(top)
        self._notice = _label()
        layout.addWidget(self._notice)

        splitter = QSplitter()
        layout.addWidget(splitter, 1)
        self._refs = _tree()
        self._refs.setHeaderLabel("References")
        self._refs.itemClicked.connect(self._navigate)
        self._refs.itemActivated.connect(self._navigate)
        splitter.addWidget(self._refs)
        self._center = QStackedWidget()
        self._graph = _ReadOnlyGraphWidget(vm.graph)
        self._center.addWidget(self._graph)
        self._center.addWidget(self._build_preview())
        splitter.addWidget(self._center)
        splitter.addWidget(self._build_details())
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([205, 680, 320])
        splitter.setChildrenCollapsible(False)
        vm.snapshot_changed.connect(self._snapshot)
        vm.selection_changed.connect(self._selection)
        vm.preview_changed.connect(self._preview)
        vm.busy_changed.connect(self._loading)
        vm.error_occurred.connect(self._error)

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
        self._toggle = QPushButton("View file")
        self._toggle.clicked.connect(self._toggle_content)
        header.addWidget(self._toggle)
        layout.addLayout(header)
        self._preview_stack = QStackedWidget()
        self._diff = DiffViewWidget()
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
        self._changes = QPushButton()
        self._changes.clicked.connect(self._vm.show_workdir)
        layout.addWidget(self._changes)
        self._details = QPlainTextEdit(readOnly=True)
        self._details.setMaximumHeight(175)
        self._details.setAccessibleName("Commit details")
        layout.addWidget(self._details)
        self._files = _tree()
        self._files.setHeaderHidden(True)
        self._files.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self._files.itemClicked.connect(self._open_file)
        self._files.itemActivated.connect(self._open_file)
        layout.addWidget(self._files, 1)
        return panel

    def set_tab(self, tab: RepoTab) -> None:
        for field, text in ((self._server, tab.target.label), (self._directory, tab.path)):
            field.setText(text)
            field.setCursorPosition(0)
        self._snapshot()
        self._selection()

    def _loading(self, busy: bool) -> None:
        self._refresh.setEnabled(not busy)
        self._refresh.setText("Loading…" if busy else "Refresh")
        self._notice.hide()

    def _error(self, message: str) -> None:
        self._notice.setText(message)
        self._notice.show()
        if not self._vm.snapshot:
            self._refresh.setText("Retry")

    def _snapshot(self) -> None:
        self._refs.clear()
        snap = self._vm.snapshot
        self._changes.setVisible(bool(snap and not snap.manager.is_bare))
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
        if snap.operation:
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
                    item.setData(0, _DATA, entry.target_sha)
        if refs.stash_list():
            group = _group(self._refs, "Stash")
            for stash in refs.stash_list():
                item = QTreeWidgetItem(group, [f"{stash.index} · {stash.message}"])
                item.setData(0, _DATA, stash.sha)
        if refs.remotes():
            group = _group(self._refs, "Remotes")
            for remote in refs.remotes():
                QTreeWidgetItem(group, [f"{remote.name} · {remote.url}"])

    def _navigate(self, item: QTreeWidgetItem) -> None:
        sha = item.data(0, _DATA)
        if sha:
            self._vm.graph.scroll_to_commit(sha)
            self._vm.graph.select_commit(sha)

    def _selection(self) -> None:
        self._files.clear()
        commit = self._vm.commit
        self._details.setVisible(commit is not None)
        if self._vm.pending_sha:
            self._details.clear()
            self._graph.set_selected_sha(self._vm.pending_sha)
            QTreeWidgetItem(self._files, ["Loading commit…"])
            return
        if commit:
            self._graph.set_selected_sha(commit.sha)
            date = QDateTime.fromSecsSinceEpoch(commit.author_time).toString("yyyy-MM-dd hh:mm")
            self._details.setPlainText(
                f"{commit.message.rstrip()}\n\n{commit.author_name} <{commit.author_email}>\n"
                f"{date}\n{commit.sha}",
            )
        else:
            self._details.clear()
            self._graph.set_selected_sha("WIP" if self._vm.groups else None)
        if not self._vm.groups and self._vm.snapshot and self._vm.snapshot.rows:
            QTreeWidgetItem(self._files, ["Select a commit to view changes."])
        for name, changes in self._vm.groups.items():
            group = _group(self._files, f"{name} ({len(changes)})")
            for change in changes:
                status = change.status.value.replace("_", " ").capitalize()
                item = QTreeWidgetItem(group, [f"{status}  ·  {change.path}"])
                item.setData(0, _DATA, (change.path, name == "Staged"))

    def _open_file(self, item: QTreeWidgetItem) -> None:
        data = item.data(0, _DATA)
        if data:
            self._vm.open_file(*data)

    def _toggle_content(self) -> None:
        preview = self._vm.preview
        if preview:
            self._vm.open_file(preview.path, preview.staged, content=preview.content is None)

    def _preview(self) -> None:
        preview = self._vm.preview
        if preview is None:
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
