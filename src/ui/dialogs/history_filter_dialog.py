"""Edit a commit search and save named queries for later use."""
from __future__ import annotations

from PySide6.QtCore import QDate, QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from src.core.exceptions import GitError
from src.core.history_query import MAX_SEARCH_LIMIT, HistoryQuery


class HistoryFilterDialog(QDialog):
    """Keep edits local until Search. Save and Delete explicitly update presets."""

    preset_changed = Signal(str, object)

    def __init__(self, query: HistoryQuery, refs: list[str], presets: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Search commits")
        self.setMinimumWidth(440)
        self._query = query
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        self._preset = self._combo()
        self._preset.lineEdit().setPlaceholderText("Preset name")
        self._preset.activated.connect(self._load_preset)
        self._save = QPushButton("Save")
        self._save.setAutoDefault(False)
        self._save.clicked.connect(self._save_preset)
        self._delete = QPushButton("Delete")
        self._delete.setAutoDefault(False)
        self._delete.clicked.connect(self._delete_preset)
        self._preset.editTextChanged.connect(self._update_delete)
        preset_row = QHBoxLayout()
        preset_row.addWidget(self._preset, 1)
        preset_row.addWidget(self._save)
        preset_row.addWidget(self._delete)
        form.addRow("Preset", preset_row)
        self._text = QLineEdit()
        self._text.setPlaceholderText("SHA, message, author or email")
        self._author = QLineEdit()
        self._author.setPlaceholderText("Name or email contains…")
        form.addRow("Text", self._text)
        form.addRow("Author", self._author)
        self._since_on, self._until_on = QCheckBox("From"), QCheckBox("To")
        self._since, self._until = QDateEdit(), QDateEdit()
        dates = QHBoxLayout()
        for enabled, field in ((self._since_on, self._since), (self._until_on, self._until)):
            field.setDisplayFormat("yyyy-MM-dd")
            field.setCalendarPopup(True)
            enabled.toggled.connect(field.setEnabled)
            dates.addWidget(enabled)
            dates.addWidget(field, 1)
        form.addRow("Author date", dates)
        self._path = QLineEdit()
        self._path.setPlaceholderText("Repository-relative file or folder")
        self._path.setToolTip("Literal path from the repository root, including deleted files.")
        form.addRow("Path", self._path)
        self._ref = self._combo()
        self._ref.addItem("All branches and tags")
        self._ref.addItem("Current branch (HEAD)")
        self._ref.addItems(refs)
        self._ref.setToolTip("Choose one reference or type several names separated by spaces.")
        form.addRow("Reachable from", self._ref)
        self._limit = QSpinBox()
        self._limit.setRange(1, MAX_SEARCH_LIMIT)
        self._limit.setGroupSeparatorShown(True)
        self._limit.setSuffix(" commits per page")
        form.addRow("Scan up to", self._limit)
        help_text = QLabel(
            "All fields must match. Dates include both days in local time. "
            "Use More to search older commits, even if a page has no matches.",
        )
        help_text.setWordWrap(True)
        layout.addWidget(help_text)
        self._feedback = QLabel()
        self._feedback.setTextFormat(Qt.TextFormat.PlainText)
        self._feedback.setWordWrap(True)
        layout.addWidget(self._feedback)
        buttons = QDialogButtonBox.StandardButton
        self._buttons = QDialogButtonBox(buttons.Ok | buttons.Cancel | buttons.Reset)
        self._buttons.button(buttons.Reset).setAutoDefault(False)
        self._buttons.button(buttons.Cancel).setAutoDefault(False)
        self._buttons.button(buttons.Ok).setText("Search")
        self._buttons.button(buttons.Ok).setDefault(True)
        self._buttons.button(buttons.Reset).clicked.connect(self._clear_fields)
        self._buttons.accepted.connect(self.accept)
        self._buttons.rejected.connect(self.reject)
        layout.addWidget(self._buttons)
        self.set_presets(presets)
        self._set_fields(query)
        self._text.setFocus()
        self._text.selectAll()

    @staticmethod
    def _combo() -> QComboBox:
        combo = QComboBox()
        combo.setEditable(True)
        combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        combo.setMinimumContentsLength(12)
        return combo

    def set_presets(self, presets: dict, selected: str = "") -> None:
        with QSignalBlocker(self._preset):
            self._preset.clear()
            for name in sorted(presets, key=str.casefold):
                self._preset.addItem(name, HistoryQuery.from_dict(presets[name]))
            self._preset.setCurrentIndex(self._preset.findText(selected))
        self._update_delete()

    def show_feedback(self, message: str) -> None:
        self._feedback.setText(message)

    def _update_delete(self) -> None:
        self._delete.setEnabled(self._preset.findText(self._preset.currentText().strip()) >= 0)

    def _load_preset(self, index: int) -> None:
        query = self._preset.itemData(index)
        if query is not None:
            self._set_fields(query)

    def _save_preset(self) -> None:
        name = self._preset.currentText().strip()
        if not name:
            self.show_feedback("Enter a preset name.")
            return
        try:
            query = self._read_fields()
        except GitError as exc:
            self.show_feedback(str(exc))
            return
        if not query.text and not query.has_filters:
            self.show_feedback("Enter search text or choose a filter first.")
            return
        self.preset_changed.emit(name, query)

    def _delete_preset(self) -> None:
        self.preset_changed.emit(self._preset.currentText().strip(), None)

    def _clear_fields(self) -> None:
        self._preset.setCurrentIndex(-1)
        self._set_fields(HistoryQuery())

    def _set_fields(self, query: HistoryQuery) -> None:
        self.show_feedback("")
        self._text.setText(query.text)
        self._author.setText(query.author)
        self._path.setText(query.path)
        for enabled, field, day in (
            (self._since_on, self._since, query.since),
            (self._until_on, self._until, query.until),
        ):
            enabled.setChecked(day is not None)
            field.setEnabled(day is not None)
            field.setDate(QDate(day.year, day.month, day.day) if day else QDate.currentDate())
        if not query.refs:
            self._ref.setCurrentIndex(0)
        elif query.refs == ("HEAD",):
            self._ref.setCurrentIndex(1)
        else:
            self._ref.setCurrentText(" ".join(query.refs))
        self._limit.setValue(query.limit)

    def _read_fields(self) -> HistoryQuery:
        scope = self._ref.currentText().strip()
        if scope == self._ref.itemText(0):
            refs = ()
        elif scope == self._ref.itemText(1):
            refs = ("HEAD",)
        else:
            refs = tuple(scope.split())
        return HistoryQuery(
            text=self._text.text().strip(), author=self._author.text().strip(),
            path=self._path.text(), refs=refs,
            since=self._since.date().toPython() if self._since_on.isChecked() else None,
            until=self._until.date().toPython() if self._until_on.isChecked() else None,
            limit=self._limit.value(),
        )

    def accept(self) -> None:
        try:
            self._query = self._read_fields()
        except GitError as exc:
            self.show_feedback(str(exc))
            return
        super().accept()

    def query(self) -> HistoryQuery:
        return self._query
