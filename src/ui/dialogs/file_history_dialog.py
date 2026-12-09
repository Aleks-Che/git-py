"""Modeless, readonly history of a single file pinned to a commit."""
from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
)

from src.ui.widgets.blame_widget import BlameWidget
from src.utils.config import load_splitter_sizes, normalize_config


class FileHistoryDialog(QDialog):
    def __init__(self, view_model, config=None, parent=None):
        super().__init__(parent)
        self._vm = view_model
        config = normalize_config(config or {})
        self.setWindowTitle("File history / Blame")
        self.resize(*config["file_history_window_size"])
        layout = QVBoxLayout(self)
        self._title = QLabel(self)
        self._title.setTextFormat(Qt.TextFormat.PlainText)
        self._title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._title.setWordWrap(True)
        layout.addWidget(self._title)
        self._splitter = QSplitter(Qt.Orientation.Vertical, self)
        self._history = QTableWidget(0, 5, self)
        self._history.setHorizontalHeaderLabels(["Commit", "Date", "Author", "Change", "Message"])
        self._history.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._history.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._history.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._history.verticalHeader().hide()
        self._history.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self._history.horizontalHeader().setStretchLastSection(True)
        self._history.currentCellChanged.connect(
            lambda row, *_: self._vm.select_revision(row),
        )
        self._tabs = QTabWidget(self)
        self._diff = self._text_editor()
        self._content = self._text_editor()
        self._blame = BlameWidget(self)
        self._tabs.addTab(self._diff, "Changes")
        self._tabs.addTab(self._content, "File at revision")
        self._tabs.addTab(self._blame, "Blame")
        self._tabs.currentChanged.connect(lambda tab: self._vm.set_blame_visible(tab == 2))
        self._blame.line_activated.connect(self._vm.show_blame_commit)
        self._splitter.addWidget(self._history)
        self._splitter.addWidget(self._tabs)
        self._splitter.setSizes(load_splitter_sizes(config).get("file_history", [240, 460]))
        layout.addWidget(self._splitter, 1)
        self._message = QLabel(self)
        self._message.setTextFormat(Qt.TextFormat.PlainText)
        self._message.setWordWrap(True)
        layout.addWidget(self._message)
        self._progress = QProgressBar(self)
        self._progress.setRange(0, 0)
        self._progress.setTextVisible(False)
        self._progress.setMaximumHeight(6)
        layout.addWidget(self._progress)
        buttons = QHBoxLayout()
        self._more = QPushButton("Load more", self)
        self._more.clicked.connect(self._vm.load_more)
        self._retry = QPushButton("Retry", self)
        self._retry.clicked.connect(self._vm.retry)
        self._show_commit = QPushButton("Show commit in graph", self)
        self._show_commit.clicked.connect(self._vm.show_selected_commit)
        self._show_line = QPushButton("Show line's commit", self)
        self._show_line.clicked.connect(self._blame.activate_selected_line)
        close = QPushButton("Close", self)
        close.clicked.connect(self.close)
        for button in (self._more, self._retry, self._show_commit, self._show_line):
            button.setAutoDefault(False)
            buttons.addWidget(button)
        buttons.addStretch()
        buttons.addWidget(close)
        layout.addLayout(buttons)
        self._vm.revisions_changed.connect(self._render_history)
        self._vm.preview_changed.connect(self._render_preview)
        self._vm.blame_changed.connect(self._render_blame)
        self._vm.state_changed.connect(self._render_state)
        self.finished.connect(self._vm.reset)
        self._render_history()
        self._render_preview()
        self._render_blame()
        self._render_state()

    def _text_editor(self):
        editor = QPlainTextEdit(self)
        editor.setReadOnly(True)
        editor.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        return editor

    def save_layout(self, config):
        config["file_history_window_size"] = [self.width(), self.height()]
        config.setdefault("splitter_sizes", {})["file_history"] = self._splitter.sizes()

    def _render_history(self):
        self._history.blockSignals(True)
        try:
            self._history.setRowCount(len(self._vm.revisions))
            for index, row in enumerate(self._vm.revisions):
                values = (row.sha[:8], datetime.fromtimestamp(row.timestamp).strftime("%Y-%m-%d"),
                          row.author, row.status, row.message)
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setToolTip(f"{row.sha}\n{row.old_path} → {row.path}\n{row.message}")
                    self._history.setItem(index, column, item)
            self._history.setCurrentCell(self._vm.selected_index, 0)
        finally:
            self._history.blockSignals(False)
        if not self._vm.revisions:
            self._tabs.setCurrentIndex(0)

    def _render_preview(self):
        preview = self._vm.preview
        self._diff.setPlainText(preview.diff if preview else "")
        self._content.setPlainText(preview.text if preview else "")

    def _render_blame(self):
        self._blame.set_result(self._vm.blame)

    def _render_state(self):
        vm = self._vm
        row = vm.selected_revision
        title = f"{vm.path}\nHistory from {vm.anchor}"
        if row:
            title += f"\nRevision {row.sha[:12]} · {row.path} (changes against first parent)"
        self._title.setText(title)
        self._history.blockSignals(True)
        self._history.setCurrentCell(vm.selected_index, 0)
        self._history.blockSignals(False)
        busy = vm.history_busy or vm.preview_busy or vm.blame_busy or vm.navigation_busy
        self._progress.setVisible(busy)
        self._more.setEnabled(vm.next_offset is not None and not vm.history_busy)
        self._show_commit.setEnabled(row is not None and not vm.navigation_busy)
        self._show_line.setVisible(self._tabs.currentIndex() == 2)
        self._show_line.setEnabled(
            vm.blame is not None and bool(vm.blame.lines) and not vm.navigation_busy,
        )
        error = vm.history_error or vm.preview_error or vm.blame_error
        self._retry.setVisible(bool(error))
        self._retry.setEnabled(not busy)
        message = error
        if not message:
            if busy:
                message = "Loading…"
            elif not vm.revisions:
                message = "No committed history for this path at this revision."
            elif vm.preview and vm.preview.message:
                message = vm.preview.message
            else:
                message = "Committed content only. Blame: double-click a line to show its commit."
        self._message.setText(message)
