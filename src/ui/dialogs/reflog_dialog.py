"""Browse a local reflog and recover the commit on either side of an operation."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from html import escape
from typing import TYPE_CHECKING

from PySide6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QSignalBlocker,
    QSortFilterProxyModel,
    Qt,
    Signal,
)
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from src.utils.config import normalize_config

if TYPE_CHECKING:
    from src.core.reflog import ReflogEntry
    from src.viewmodels.reflog_viewmodel import ReflogViewModel


def _time(entry: ReflogEntry, *, detail: bool = False) -> str:
    """Use the date and offset recorded by Git, independent of the current time zone."""
    try:
        zone = timezone(timedelta(minutes=entry.offset_minutes))
        stamp = datetime.fromtimestamp(entry.timestamp, zone)
    except (ValueError, OverflowError, OSError):
        return "Unknown date"
    return stamp.strftime("%Y-%m-%d %H:%M:%S") + (f"  {stamp.tzname()}" if detail else "")


def _label(text: str = "") -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    return label


def _button(text: str, action) -> QPushButton:
    button = QPushButton(text)
    button.setAutoDefault(False)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.clicked.connect(action)
    return button


def _reference(ref: str) -> str:
    for prefix, kind in (
        ("refs/heads/", "Local"), ("refs/remotes/", "Remote-tracking"), ("refs/tags/", "Tag"),
    ):
        if ref.startswith(prefix):
            return f"{ref[len(prefix):]}   ·   {kind}"
    return ref


class _EntryModel(QAbstractTableModel):
    HEADERS = ("Entry", "Date", "Before", "After", "Action")
    BEFORE, AFTER = 2, 3

    def __init__(self, parent):
        super().__init__(parent)
        self.entries: tuple[ReflogEntry, ...] = ()

    def update_entries(self, entries: tuple[ReflogEntry, ...]) -> None:
        if self.entries is entries:
            return
        start = len(self.entries)
        if start and len(entries) > start and entries[:start] == self.entries:
            self.beginInsertRows(QModelIndex(), start, len(entries) - 1)
            self.entries = entries
            self.endInsertRows()
        else:
            self.beginResetModel()
            self.entries = entries
            self.endResetModel()

    def rowCount(self, parent=None):  # noqa: N802
        return 0 if parent is not None and parent.isValid() else len(self.entries)

    def columnCount(self, parent=None):  # noqa: N802
        return 0 if parent is not None and parent.isValid() else len(self.HEADERS)

    def headerData(self, section, orientation, role):  # noqa: N802
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.HEADERS[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self.entries):
            return None
        entry = self.entries[index.row()]
        column = index.column()
        if role == Qt.ItemDataRole.UserRole:
            return "\n".join((entry.old_sha, entry.sha, entry.actor, entry.message))
        tooltip = role == Qt.ItemDataRole.ToolTipRole
        if role != Qt.ItemDataRole.DisplayRole and not tooltip:
            return None
        if column == 0:
            return f"{escape(entry.ref) if tooltip else ''}@{{{entry.index}}}"
        if column == 1:
            return _time(entry, detail=tooltip)
        if column in (self.BEFORE, self.AFTER):
            sha = entry.old_sha if column == self.BEFORE else entry.sha
            return (sha if tooltip else sha[:12]) or "—"
        preview = entry.message if len(entry.message) <= 500 else entry.message[:499] + "…"
        return escape(preview) if tooltip else preview


class RecoverBranchDialog(QDialog):
    """Confirm a single full object ID, independent of the current reflog position."""

    def __init__(self, entry: ReflogEntry, before: bool, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Recover as branch")
        self.resize(610, 230)
        sha = entry.old_sha if before else entry.sha
        side = "Before" if before else "After"
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        self._source = _label(f"{side}   ·   {entry.ref}@{{{entry.index}}}   ·   {_time(entry)}")
        layout.addWidget(self._source)
        self._sha = QLineEdit(sha)
        self._sha.setAccessibleName("Commit SHA")
        self._sha.setReadOnly(True)
        self._sha.setCursorPosition(0)
        layout.addWidget(self._sha)
        self._name = QLineEdit(f"recovered/{sha[:12]}")
        name = QLabel("&New local branch")
        name.setBuddy(self._name)
        layout.addWidget(name)
        layout.addWidget(self._name)
        layout.addWidget(_label(
            "Creates a branch at this commit. Your current branch, index and working files "
            "will stay unchanged.",
        ))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self._confirm = buttons.addButton("Create branch", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self._name.textChanged.connect(lambda text: self._confirm.setEnabled(bool(text.strip())))
        layout.addWidget(buttons)
        self._name.selectAll()
        self._name.setFocus()

    def branch_name(self) -> str:
        return self._name.text().strip()


class ReflogPanel(QWidget):
    """Selection, filtering and side choice are presentation of immutable entries."""

    close_requested = Signal()

    def __init__(self, view_model: ReflogViewModel, config=None, parent=None):
        super().__init__(parent)
        self._vm = view_model
        settings = normalize_config(config or {})
        self._shown_refs = ()
        self._active_ref = ""
        self._query = ""
        self._entry: ReflogEntry | None = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        header = QHBoxLayout()
        label = QLabel("&Reference")
        self._ref = QComboBox()
        label.setBuddy(self._ref)
        self._ref.setMinimumContentsLength(16)
        self._ref.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon,
        )
        self._ref.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._filter = QLineEdit()
        self._filter.setPlaceholderText("Filter loaded entries by SHA, action or actor…")
        self._filter.setAccessibleName("Filter loaded entries")
        self._filter.setClearButtonEnabled(True)
        self._refresh = _button("Refresh", lambda: view_model.refresh())
        header.addWidget(label)
        header.addWidget(self._ref, 4)
        header.addWidget(self._filter, 5)
        header.addWidget(self._refresh)
        layout.addLayout(header)

        paging = QHBoxLayout()
        self._count = QLabel()
        self._notice = _label()
        self._progress = QProgressBar()
        self._progress.setAccessibleName("Reflog operation in progress")
        self._progress.setFixedSize(90, 6)
        self._progress.setTextVisible(False)
        self._progress.setRange(0, 0)
        self._more = _button("More", lambda: view_model.load_more())
        self._more.setToolTip("Load older entries from this local reflog")
        paging.addWidget(self._count)
        paging.addWidget(self._notice, 1)
        paging.addWidget(self._progress)
        paging.addWidget(self._more)
        layout.addLayout(paging)

        self._splitter = QSplitter(Qt.Orientation.Vertical)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.addWidget(self._create_table())
        self._splitter.addWidget(self._create_details())
        self._splitter.setSizes(settings["splitter_sizes"].get("reflog", [290, 190]))
        self._body = QStackedWidget()
        self._body.addWidget(self._splitter)
        self._empty = _label()
        self._empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._body.addWidget(self._empty)
        layout.addWidget(self._body, 1)

        actions = QHBoxLayout()
        self._status = _label()
        actions.addWidget(self._status, 1)
        self._copy = _button("Copy SHA", self._copy_sha)
        self._show = _button("Show in graph", self._show_commit)
        self._recover = _button("Recover as branch…", self._recover_branch)
        self._close = _button("Close", lambda: self.close_requested.emit())
        for button in (self._copy, self._show, self._recover, self._close):
            actions.addWidget(button)
        layout.addLayout(actions)

        self._ref.currentIndexChanged.connect(self._select_ref)
        self._filter.textChanged.connect(self._sync)
        self._vm.state_changed.connect(self._sync)
        self._sync()

    def _create_table(self) -> QTableView:
        self._model = _EntryModel(self)
        self._proxy = QSortFilterProxyModel(self)
        self._proxy.setSourceModel(self._model)
        self._proxy.setFilterRole(Qt.ItemDataRole.UserRole)
        self._proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._table = QTableView()
        self._table.setAccessibleName("Reflog entries, newest first")
        self._table.setModel(self._proxy)
        self._table.verticalHeader().hide()
        self._table.verticalHeader().setDefaultSectionSize(26)
        self._table.horizontalHeader().setStretchLastSection(True)
        self._table.horizontalHeader().setDefaultAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
        )
        self._table.setShowGrid(False)
        self._table.setWordWrap(False)
        self._table.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self._table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self._table.setEditTriggers(QTableView.EditTrigger.NoEditTriggers)
        self._table.setTabKeyNavigation(False)
        self._table.setAlternatingRowColors(True)
        self._table.setMinimumHeight(100)
        for column, width in enumerate((76, 158, 113, 113)):
            self._table.setColumnWidth(column, width)
        self._table.selectionModel().currentRowChanged.connect(self._select_entry)
        self._table.clicked.connect(self._choose_column)
        self._table.activated.connect(self._activate)
        self._copy_shortcut = QShortcut(QKeySequence.StandardKey.Copy, self._table)
        self._copy_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        self._copy_shortcut.activated.connect(self._copy_sha)
        return self._table

    def _create_details(self) -> QWidget:
        detail = QWidget()
        layout = QVBoxLayout(detail)
        layout.setContentsMargins(0, 6, 0, 0)
        metadata = QHBoxLayout()
        self._time = QLabel()
        self._actor = _label()
        self._actor.setWordWrap(False)
        metadata.addWidget(self._time)
        metadata.addSpacing(8)
        metadata.addWidget(self._actor, 1)
        layout.addLayout(metadata)
        self._message = QPlainTextEdit()
        self._message.setAccessibleName("Reflog message")
        self._message.setReadOnly(True)
        self._message.setMinimumHeight(50)
        self._message.setTabChangesFocus(True)
        layout.addWidget(self._message, 1)
        self._sides = QButtonGroup(self)
        self._before = QRadioButton()
        self._after = QRadioButton()
        for button in (self._before, self._after):
            self._sides.addButton(button)
            button.setProperty("role", "revision")
            button.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            layout.addWidget(button)
        self._sides.buttonToggled.connect(self._update_actions)
        return detail

    def _select_ref(self) -> None:
        ref = self._ref.currentData()
        if ref and ref != self._vm.ref and not self._vm.busy:
            self._vm.select_ref(ref)

    def _select_entry(self, current) -> None:
        if current.isValid() and not self._vm.busy:
            self._vm.select_entry(self._proxy.mapToSource(current).row())

    def _choose_column(self, index) -> bool:
        if index.column() in (_EntryModel.BEFORE, _EntryModel.AFTER):
            side = self._before if index.column() == _EntryModel.BEFORE else self._after
            if not side.isEnabled():
                return False
            side.setChecked(True)
        return True

    def _activate(self, index) -> None:
        if self._choose_column(index):
            self._show_commit()

    def _sync_refs(self) -> None:
        vm = self._vm
        refs = vm.refs if vm.ref in vm.refs or not vm.ref else (vm.ref, *vm.refs)
        with QSignalBlocker(self._ref):
            if self._active_ref != vm.ref or not vm.refs:
                self._active_ref = vm.ref
                with QSignalBlocker(self._filter):
                    self._filter.clear()
            if refs != self._shown_refs:
                self._shown_refs = refs
                self._ref.clear()
                for ref in refs:
                    self._ref.addItem(_reference(ref), ref)
                    self._ref.setItemData(
                        self._ref.count() - 1, escape(ref), Qt.ItemDataRole.ToolTipRole,
                    )
            self._ref.setCurrentIndex(self._ref.findData(vm.ref))
            self._ref.setToolTip(escape(vm.ref))
        self._ref.setEnabled(not vm.busy and bool(refs))

    def _sync(self) -> None:
        vm = self._vm
        self._sync_refs()
        with QSignalBlocker(self._table.selectionModel()):
            self._model.update_entries(vm.entries)
            if self._query != self._filter.text():
                self._query = self._filter.text()
                self._proxy.setFilterFixedString(self._query)
            source_row = next((i for i, e in enumerate(vm.entries) if e is vm.selected), -1)
            current = self._proxy.mapFromSource(self._model.index(source_row, 0))
            if not current.isValid() and self._proxy.rowCount() and not vm.busy:
                current = self._proxy.index(0, 0)
            if current.row() != self._table.currentIndex().row():
                self._table.setCurrentIndex(current)
        # A proxy can hide the VM's selection. Do not retain its action target,
        # including while waiting for the first matching page to arrive.
        if current.isValid() and self._proxy.mapToSource(current).row() != source_row:
            self._set_entry(None)
            self._select_entry(current)
            return
        self._set_entry(vm.selected if current.isValid() else None)
        self._table.setEnabled(not vm.busy)
        self._more.setEnabled(vm.has_more and not vm.busy)
        self._refresh.setEnabled(not vm.busy)
        self._progress.setVisible(vm.busy)
        self._close.setEnabled(not vm.mutating)
        total, filtered = len(vm.entries), self._proxy.rowCount()
        count = f"{filtered} / {total}" if self._filter.text() else str(total)
        self._count.setText(f"{count} loaded   ·   Newest first")
        notes = []
        if vm.ref.startswith("refs/remotes/"):
            notes.append("Local tracking log only. Fetch does not copy the server’s reflog.")
        if vm.notice and vm.entries:
            notes.append(vm.notice)
        self._notice.setText("   ·   ".join(notes))
        if self._entry is None:
            if vm.busy:
                message = "Reading local reflog…"
            elif vm.entries:
                more = " Load more entries or clear the filter." if vm.has_more else ""
                message = "No loaded entries match the filter." + more
            elif vm.error:
                message = "Could not read the local reflog."
            else:
                message = vm.notice or (
                    "No local entries. Recording may be disabled or entries may have expired."
                )
            self._empty.setText(message)
        self._update_actions()

    def _set_entry(self, entry: ReflogEntry | None) -> None:
        self._body.setCurrentWidget(self._splitter if entry else self._empty)
        if entry is self._entry:
            return
        self._entry = entry
        if entry is None:
            self._actor.clear()
            self._message.clear()
            self._before.setText("")
            self._after.setText("")
            return
        self._time.setText(f"@{{{entry.index}}}   ·   {_time(entry, detail=True)}")
        self._actor.setText(entry.actor)
        self._actor.setToolTip(escape(entry.actor))
        self._message.setPlainText(entry.message)
        self._message.setPlaceholderText("No message recorded.")
        for side, label, sha, available in (
            (self._before, "Before", entry.old_sha, entry.old_available),
            (self._after, "After", entry.sha, entry.available),
        ):
            text = sha or "No commit recorded"
            if sha and not available:
                text += "   ·   Unavailable locally"
            side.setText(f"{label:8}{text}")
            side.setToolTip(text)
        # The lost tip of a reset is the old value, even if the new tip
        # is the only one that remains reachable through the branch.
        reset = entry.message.casefold().startswith("reset:")
        before = entry.old_sha and (reset or not entry.sha)
        (self._before if before else self._after).setChecked(True)

    def _target(self) -> tuple[str, bool]:
        entry = self._entry
        if (
            entry is None or entry is not self._vm.selected or self._vm.busy
            or entry.ref != self._vm.ref or not self._table.currentIndex().isValid()
        ):
            return "", False
        if self._before.isChecked():
            return entry.old_sha, entry.old_available
        return entry.sha, entry.available

    def _update_actions(self) -> None:
        vm, entry = self._vm, self._entry
        reason = vm.recovery_disabled_reason
        self._before.setEnabled(bool(entry and entry.old_sha and not vm.busy))
        self._after.setEnabled(bool(entry and entry.sha and not vm.busy))
        sha, available = self._target()
        self._copy.setEnabled(bool(sha))
        self._show.setEnabled(bool(sha and available))
        self._recover.setEnabled(bool(sha and available and not reason))
        self._recover.setToolTip(escape(reason))
        if vm.error:
            message = vm.error
        elif vm.busy:
            message = "Creating branch…" if vm.mutating else "Reading local reflog…"
        elif entry and not sha:
            message = "Neither side of this entry has a recorded commit ID."
        elif sha and not available:
            message = "Unavailable locally. You can copy this SHA but cannot recover the commit."
        elif entry and reason:
            message = reason
        elif vm.message:
            message = vm.message
        elif entry:
            message = "Choose Before or After. Recovery leaves HEAD and working files unchanged."
        else:
            message = ""
        self._status.setText(message if len(message) <= 240 else message[:237] + "…")
        self._status.setToolTip(escape(message))

    def _copy_sha(self) -> None:
        sha, _ = self._target()
        if sha:
            QApplication.clipboard().setText(sha)

    def _show_commit(self) -> None:
        sha, available = self._target()
        if sha and available:
            self._vm.reveal_commit(self._entry, sha)

    def _recover_branch(self) -> None:
        entry = self._entry
        sha, available = self._target()
        if entry is None or not sha or not available or self._vm.recovery_disabled_reason:
            return
        before = self._before.isChecked()
        form = RecoverBranchDialog(entry, before, self)
        accepted = form.exec() == QDialog.DialogCode.Accepted
        name = form.branch_name()
        form.deleteLater()
        # The confirmation runs a nested event loop. Row numbers can be reused
        # by a refresh or a repository switch, even for an identical-looking log.
        if (
            accepted and name and entry is self._entry and before == self._before.isChecked()
            and self._target() == (sha, True) and not self._vm.recovery_disabled_reason
        ):
            self._vm.recover_branch(entry, sha, name)


class ReflogDialog(QDialog):
    """Modeless container. The main window owns the VM's open and close lifecycle."""

    def __init__(self, view_model: ReflogViewModel, config=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Reflog")
        self._vm = view_model
        settings = normalize_config(config or {})
        self.resize(*settings["reflog_window_size"])
        self.panel = ReflogPanel(view_model, settings, self)
        self.panel.close_requested.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(self.panel)

    def save_layout(self, config: dict) -> None:
        config["reflog_window_size"] = [self.width(), self.height()]
        sizes = self.panel._splitter.sizes()
        if all(sizes):
            config.setdefault("splitter_sizes", {})["reflog"] = sizes

    def reject(self) -> None:
        if not self._vm.mutating:
            super().reject()
