"""Settings pages for graph colours, readability and keyboard shortcuts."""
from __future__ import annotations

from functools import partial

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontDatabase, QKeySequence
from PySide6.QtWidgets import (
    QColorDialog,
    QComboBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QKeySequenceEdit,
    QLabel,
    QPushButton,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from src.core.graph_v2 import BRANCH_PALETTE
from src.ui.widgets.repo_bar_widget import RepoTabLabelWidget
from src.utils.config import HOTKEY_LABELS, normalize_config
from src.utils.settings_transfer import HOTKEY_ACTIONS, validate_hotkeys
from src.utils.theme import contrast_text, theme_from_config
from src.viewmodels.repo_tabs_viewmodel import RepoTab

_FONT_SIZES = [("Default", 0), *((f"{i} pt", i) for i in range(8, 25))]
_FIELDS = {
    "theme": ("Theme", [("Dark", "dark"), ("Light", "light")]),
    "graph_font_size": ("Graph text", _FONT_SIZES),
    "diff_font_size": ("Diff & conflict text", _FONT_SIZES),
    "diff_split": ("Text layout", [("Unified", False), ("Split", True)]),
    "diff_view_mode": ("Main diff", [
        ("Changes only", "changes_only"), ("Full document", "full_document"),
    ]),
    "image_diff_mode": ("Image comparison", [
        ("Two up", "two_up"), ("Swipe", "swipe"), ("Onion skin", "onion_skin"),
    ]),
    "branch_view_mode": ("Local branches", [("By folder", "folders"), ("Flat list", "flat")]),
    "repo_tab_layout": ("Repository tabs", [("One line", "inline"), ("Two lines", "stacked")]),
}


def changed_preferences(before: dict, after: dict) -> list[tuple[str, str, str]]:
    """Describe only portable fields, with separate rows for keys and palette slots."""
    rows = []
    for key, (title, items) in _FIELDS.items():
        if before[key] != after[key]:
            names = {value: name for name, value in items}
            rows.append((title, names[before[key]], names[after[key]]))
    if before["branch_colors"] != after["branch_colors"]:
        for index, (old, new) in enumerate(zip(
            theme_from_config(before).branch_colors,
            theme_from_config(after).branch_colors, strict=True,
        )):
            if new != old:
                rows.append((_slot_name(index), old, new))
        if not before["branch_colors"] or not after["branch_colors"]:
            rows.append(("Branch palette", *(
                "Custom" if c["branch_colors"] else "Theme default" for c in (before, after)
            )))
    for key in HOTKEY_ACTIONS:
        old, new = before["hotkeys"][key], after["hotkeys"][key]
        if old != new:
            rows.append((HOTKEY_LABELS[key], old, new))
    return rows


def _slot_name(index: int) -> str:
    branch = {0: " · develop / dev", 1: " · main / master"}.get(index, "")
    return f"Branch colour {index + 1}{branch}"


def _heading(text: str) -> QLabel:
    label = QLabel(text)
    font = label.font()
    font.setBold(True)
    label.setFont(font)
    return label


class _PreviewWidget(QFrame):
    def __init__(self):
        super().__init__()
        self.setObjectName("appearancePreview")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(3)
        row = QHBoxLayout()
        self._lane = QLabel("●")
        self._chip = QLabel("main")
        self._subject = QLabel("Update the checkout totals")
        self._subject.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        row.addWidget(self._lane)
        row.addWidget(self._chip)
        row.addWidget(self._subject, 1)
        layout.addLayout(row)
        self._old = QLabel("−  total = price")
        self._new = QLabel("+  total = price * quantity")
        for label in (self._old, self._new):
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            layout.addWidget(label)

    def render_sample(self, theme, slot: int) -> None:
        self.setStyleSheet(
            f"QFrame#appearancePreview {{background: {theme.bg};"
            f"border: 1px solid {theme.border}; border-radius: 5px;}}",
        )
        graph = QFont(self.font())
        if theme.graph_font_size:
            graph.setPointSize(theme.graph_font_size)
        mono = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        if theme.diff_font_size:
            mono.setPointSize(theme.diff_font_size)
        color = theme.branch_colors[slot]
        self._chip.setText({0: "develop", 1: "main"}.get(slot, f"Lane {slot + 1}"))
        for label in (self._lane, self._chip, self._subject):
            label.setFont(graph)
        self._lane.setStyleSheet(f"color: {color};")
        fill, fg = theme.ref_colors(QColor(color))
        self._chip.setStyleSheet(
            f"color: {fg}; background: {fill.name()};"
            "border-radius: 3px; padding: 1px 6px;",
        )
        self._subject.setStyleSheet(f"color: {theme.text};")
        for label, bg, fg in (
            (self._old, theme.bg_removed, theme.diff_removed_text),
            (self._new, theme.bg_added, theme.diff_added_text),
        ):
            label.setFont(mono)
            label.setStyleSheet(f"color: {fg}; background: {bg}; padding: 2px 6px;")


class AppearancePanel(QWidget):
    """Edit a draft. The preview has its own colours until Settings is saved."""

    def __init__(self, config: dict, parent=None):
        super().__init__(parent)
        self._colors = []
        self._slot = 1
        self._fields = {}
        self._swatches = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(10)
        grid = QGridLayout()
        for i, (key, (title, choices)) in enumerate(_FIELDS.items()):
            field = QComboBox()
            field.setAccessibleName(title)
            for name, value in choices:
                field.addItem(name, value)
            field.currentIndexChanged.connect(self._preview)
            self._fields[key] = field
            label = QLabel(title.replace("&", "&&"))
            label.setBuddy(field)
            row, col = divmod(i, 3)
            grid.addWidget(label, 2 * row, col)
            grid.addWidget(field, 2 * row + 1, col)
            grid.setColumnStretch(col, 1)
        self._fields["branch_view_mode"].setToolTip(
            "Group branches by folder or show full names such as feature/checkout in a flat list.",
        )
        self._tab_frame = QFrame()
        self._tab_frame.setObjectName("repositoryTabPreview")
        preview_layout = QHBoxLayout(self._tab_frame)
        preview_layout.setContentsMargins(0, 4, 10, 4)
        self._tab_label = RepoTabLabelWidget(
            RepoTab("orchard"), "feature/checkout", self._tab_frame,
        )
        preview_layout.addWidget(self._tab_label)
        grid.addWidget(self._tab_frame, 4, 2, 2, 1, Qt.AlignmentFlag.AlignLeft)
        layout.addLayout(grid)
        self._sample = _PreviewWidget()
        layout.addWidget(self._sample)
        header = QHBoxLayout()
        header.addWidget(_heading("Branch colours"))
        self._palette_label = QLabel()
        self._palette_label.setProperty("role", "hint")
        header.addWidget(self._palette_label, 1)
        self._reset = QPushButton("Reset palette")
        self._reset.setAutoDefault(False)
        self._reset.clicked.connect(self._reset_colors)
        header.addWidget(self._reset)
        layout.addLayout(header)
        palette = QGridLayout()
        palette.setSpacing(4)
        for i in range(len(BRANCH_PALETTE)):
            button = QToolButton()
            button.setAccessibleName(_slot_name(i))
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            button.setFixedHeight(24)
            button.clicked.connect(partial(self._choose_color, i))
            self._swatches.append(button)
            palette.addWidget(button, *divmod(i, 20))
        layout.addLayout(palette)
        tip = QLabel(
            "Select a colour to edit it. The first two slots are shared by develop / dev "
            "and main / master. Other branches share slots by name.",
        )
        tip.setProperty("role", "hint")
        tip.setWordWrap(True)
        layout.addWidget(tip)
        layout.addStretch()
        self.load(config)

    def load(self, config: dict) -> None:
        self._colors = list(config["branch_colors"])
        self._slot = 1
        for key, field in self._fields.items():
            field.blockSignals(True)
            field.setCurrentIndex(field.findData(config[key]))
            field.blockSignals(False)
        self._preview()

    def values(self) -> dict:
        return {key: field.currentData() for key, field in self._fields.items()} | {
            "branch_colors": list(self._colors),
        }

    def _choose_color(self, index: int) -> None:
        colors = theme_from_config(self.values()).branch_colors
        color = QColorDialog.getColor(QColor(colors[index]), self, _slot_name(index))
        if color.isValid():
            self._slot = index
            self._colors = list(colors)
            self._colors[index] = color.name().upper()
            self._preview()

    def _reset_colors(self) -> None:
        self._colors = []
        self._slot = 1
        self._preview()

    def _preview(self) -> None:
        values = self.values()
        theme = theme_from_config(values)
        stacked = values["repo_tab_layout"] == "stacked"
        self._tab_label.configure(stacked, preview_theme=theme)
        self._tab_frame.setStyleSheet(
            f"QFrame#repositoryTabPreview {{background: {theme.bg if stacked else theme.bg_panel};"
            f"border: 1px solid {theme.link if stacked else theme.border}; border-radius: 8px;}}",
        )
        self._sample.render_sample(theme, self._slot)
        self._reset.setEnabled(bool(self._colors))
        self._palette_label.setText("Custom" if self._colors else "Theme default")
        for i, (button, color) in enumerate(zip(self._swatches, theme.branch_colors, strict=True)):
            button.setToolTip(f"{_slot_name(i)}  ·  {color}")
            button.setStyleSheet(
                f"QToolButton {{ background: {color}; border: 2px solid transparent;"
                "padding: 0px; border-radius: 3px; }"
                f"QToolButton:focus, QToolButton:hover {{ border-color: {contrast_text(color)}; }}",
            )


class ShortcutsPanel(QWidget):
    validity_changed = Signal(bool)

    def __init__(self, config: dict, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        heading = QHBoxLayout()
        heading.addWidget(_heading("Keyboard shortcuts"), 1)
        self._reset = QPushButton("Restore defaults")
        self._reset.setAutoDefault(False)
        self._reset.clicked.connect(lambda: self.load(normalize_config({})))
        heading.addWidget(self._reset)
        layout.addLayout(heading)
        intro = QLabel(
            "Click a field and press the new keys. Pause between shortcuts. "
            "Open and Quit use the system shortcuts.",
        )
        intro.setWordWrap(True)
        intro.setProperty("role", "hint")
        layout.addWidget(intro)
        layout.addSpacing(8)
        row = QHBoxLayout()
        row.setSpacing(20)
        forms = (QFormLayout(), QFormLayout())
        for form in forms:
            form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
            form.setVerticalSpacing(12)
            row.addLayout(form, 1)
        self._editors = {}
        for i, key in enumerate(HOTKEY_ACTIONS):
            editor = QKeySequenceEdit()
            editor.setAccessibleName(HOTKEY_LABELS[key])
            editor.setMinimumWidth(95)
            editor.keySequenceChanged.connect(self._sequence_changed)
            editor.editingFinished.connect(self._validate)
            forms[i // ((len(HOTKEY_ACTIONS) + 1) // 2)].addRow(HOTKEY_LABELS[key], editor)
            self._editors[key] = editor
        layout.addLayout(row)
        self._error = QLabel()
        self._error.setProperty("role", "danger")
        self._error.setTextFormat(Qt.TextFormat.PlainText)
        self._error.setWordWrap(True)
        layout.addWidget(self._error)
        layout.addStretch()
        self.load(config)

    def load(self, config: dict) -> None:
        for key, editor in self._editors.items():
            editor.blockSignals(True)
            editor.setKeySequence(QKeySequence(config["hotkeys"][key]))
            editor.blockSignals(False)
        self._validate()

    def values(self) -> dict[str, str]:
        return validate_hotkeys({
            key: field.keySequence().toString(QKeySequence.SequenceFormat.PortableText)
            for key, field in self._editors.items()
        })

    def _sequence_changed(self, sequence: QKeySequence) -> None:
        # Qt clears the old sequence before recording the first stroke.
        if sequence.isEmpty() and self.sender().hasFocus():
            self._error.clear()
            self.validity_changed.emit(False)
            return
        self._validate()

    def _validate(self) -> None:
        try:
            self.values()
        except ValueError as exc:
            self._error.setText(str(exc))
            self.validity_changed.emit(False)
        else:
            self._error.clear()
            self.validity_changed.emit(True)
