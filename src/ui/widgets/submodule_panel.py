"""Inspect direct gitlinks, compare pinned commits and review Init and Update."""
from __future__ import annotations

from html import escape
from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from src.core.submodules import SubmoduleInfo, display_url
from src.utils.config import normalize_config
from src.utils.theme import Theme, current_theme, watch_theme

if TYPE_CHECKING:
    from src.viewmodels.submodule_viewmodel import SubmoduleViewModel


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


def _checkout(item: SubmoduleInfo) -> str:
    if item.detached:
        return "Detached HEAD"
    return item.branch or "—"


def _notice(item: SubmoduleInfo) -> str:
    if item.conflict:
        return "Conflicting gitlinks. Compare the commits here and resolve the conflict externally."
    if item.issue:
        return item.issue
    if item.url_changed:
        return "The repository addresses differ. Check the URLs before updating."
    if not item.enabled:
        return "This submodule is inactive in the local configuration."
    if item.operation:
        return "Finish the current Git operation before updating this submodule."
    if item.dirty or item.ignored:
        return "Preserve local and ignored files in this checkout and any nested worktrees."
    if not item.initialized:
        return "Init registers the URL locally. Use Update next to check out the index commit."
    if item.missing_target:
        return "The index commit is missing locally. Update may download it."
    if item.can_update:
        return "Update checks out the parent index commit as a detached HEAD."
    return ""


class ReviewSubmoduleDialog(QDialog):
    """Show only display-safe addresses and the exact operation awaiting consent."""

    def __init__(self, item: SubmoduleInfo, action: str, parent=None):
        super().__init__(parent)
        self.resize(555, 330)
        layout = QVBoxLayout(self)
        layout.setSpacing(9)
        details = [f"Submodule\n{item.path}"]
        if action == "init":
            verb = "Initialize"
            text = (
                "Register the URL from .gitmodules in the parent repository's local Git "
                "configuration. This step does not download files or check out a commit."
            )
            resolved = display_url(item.resolved_url)
            if resolved and resolved != item.display_url:
                details.append(f"Declared URL\n{item.display_url}")
            details.append(f"URL to register\n{resolved or item.display_url}")
        else:
            verb = "Update"
            text = (
                "Git may download objects from this address. It will check out the exact "
                "parent index commit as a detached HEAD. Nested submodules stay unchanged."
            )
            details.append(f"Configured URL\n{item.display_config_url}")
            if item.display_origin_url and item.display_origin_url != item.display_config_url:
                details.append(f"Child origin\n{item.display_origin_url}")
            if item.child_sha:
                details.append(f"Current checkout   ·   {_checkout(item)}\n{item.child_sha}")
            details.append(f"Target commit   ·   Parent index\n{item.index_sha}")
        self.setWindowTitle(f"{verb} submodule?")
        self._description = _label(text)
        layout.addWidget(self._description)
        self._details = QPlainTextEdit()
        self._details.setReadOnly(True)
        self._details.setTabChangesFocus(True)
        self._details.setAccessibleName("Submodule operation details")
        self._details.setPlainText("\n\n".join(details))
        layout.addWidget(self._details, 1)
        self._warning = _label("Undo is unavailable for this action.")
        self._warning.setProperty("role", "warning")
        layout.addWidget(self._warning)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self._confirm = buttons.addButton(verb, QDialogButtonBox.ButtonRole.AcceptRole)
        self._confirm.setAutoDefault(False)
        self._cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        self._cancel.setDefault(True)
        self._cancel.setFocus()
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class _InventoryWidget(QTreeWidget):
    """Keep path and status in view when the user narrows the splitter."""

    def __init__(self):
        super().__init__()
        self.setMinimumWidth(225)
        self.setRootIsDecorated(False)
        self.setAccessibleName("Direct submodules")
        self.setHeaderLabels(["Path", "Status", "Checkout"])
        self.setUniformRowHeights(True)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.setStyleSheet("QTreeWidget::item { padding: 5px 3px; }")
        self.header().setStretchLastSection(False)
        self.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.setColumnWidth(1, 135)
        self.setColumnWidth(2, 123)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.setColumnHidden(2, self.width() < 395)


class SubmodulePanel(QWidget):
    """A path-filtered inventory with read-only details and explicit commit pairs."""

    close_requested = Signal()

    def __init__(self, vm: SubmoduleViewModel, config=None, parent=None):
        super().__init__(parent)
        self._vm = vm
        watch_theme(self._apply_theme)
        self._shown_rows = ()
        self._shown_pairs = ()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(9)
        header = QHBoxLayout()
        self._title = QLabel()
        self._title.setStyleSheet("font-size: 15px; font-weight: 600;")
        header.addWidget(self._title)
        self._filter = QLineEdit()
        self._filter.setPlaceholderText("Filter paths")
        self._filter.setAccessibleName("Filter submodules by path")
        self._filter.setClearButtonEnabled(True)
        self._filter.setMaximumWidth(360)
        self._filter.textChanged.connect(self._filter_paths)
        header.addWidget(self._filter, 1)
        header.addStretch()
        self._progress = QProgressBar()
        self._progress.setRange(0, 0)
        self._progress.setTextVisible(False)
        self._progress.setFixedSize(75, 6)
        self._progress.setAccessibleName("Submodule operation in progress")
        header.addWidget(self._progress)
        self._refresh = _button("Refresh", lambda: vm.refresh())
        header.addWidget(self._refresh)
        layout.addLayout(header)

        self._splitter = QSplitter(Qt.Orientation.Horizontal)
        self._splitter.setChildrenCollapsible(False)
        self._tree = _InventoryWidget()
        self._tree.itemSelectionChanged.connect(self._select)
        self._tree.itemActivated.connect(self._open_selected)
        self._splitter.addWidget(self._tree)
        self._right = QStackedWidget()
        self._empty = _label()
        self._empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._right.addWidget(self._empty)
        self._details = self._create_details()
        self._right.addWidget(self._details)
        self._splitter.addWidget(self._right)
        settings = normalize_config(config or {})
        self._splitter.setSizes(settings["splitter_sizes"].get("submodule", [510, 430]))
        layout.addWidget(self._splitter, 1)

        footer = QHBoxLayout()
        self._status = _label()
        self._status.setMaximumHeight(76)
        footer.addWidget(self._status, 1)
        self._close = _button("Close", self.close_requested.emit)
        footer.addWidget(self._close)
        layout.addLayout(footer)
        vm.state_changed.connect(self._sync)
        self._sync()

    def save_layout(self, config: dict) -> None:
        if all(sizes := self._splitter.sizes()):
            config.setdefault("splitter_sizes", {})["submodule"] = sizes

    def _create_details(self) -> QWidget:
        panel = QWidget()
        panel.setMinimumWidth(310)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(10, 0, 0, 0)
        layout.setSpacing(8)
        self._path = _label()
        self._path.setWordWrap(False)
        self._path.setStyleSheet("font-size: 14px; font-weight: 600;")
        layout.addWidget(self._path)
        self._summary = _label()
        self._summary.setMaximumHeight(58)
        layout.addWidget(self._summary)

        self._scroll = QScrollArea()
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        content.setObjectName("submoduleDetails")
        body = QVBoxLayout(content)
        body.setContentsMargins(0, 0, 4, 0)
        body.setSpacing(8)
        self._form = QFormLayout()
        self._form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        self._form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self._form.setVerticalSpacing(5)
        self._url = self._field(".gitmodules")
        self._resolved = self._field("Resolved URL")
        self._config_url = self._field("Local config")
        self._origin_url = self._field("Child origin")
        self._head = self._field("Parent HEAD")
        self._index = self._field("Parent index")
        self._base = self._field("Merge base")
        self._ours = self._field("Ours")
        self._theirs = self._field("Theirs")
        self._child = self._field("Child HEAD")
        body.addLayout(self._form)
        self._notice = _label()
        body.addWidget(self._notice)
        body.addStretch()
        self._scroll.setWidget(content)
        layout.addWidget(self._scroll, 1)

        compare = QHBoxLayout()
        self._pairs = QComboBox()
        self._pairs.setAccessibleName("Commits to compare in the submodule")
        self._pairs.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon,
        )
        self._pairs.setMinimumContentsLength(8)
        self._pairs.currentIndexChanged.connect(self._sync_compare)
        self._compare = _button("Compare…", self._compare_selected)
        compare.addWidget(self._pairs, 1)
        compare.addWidget(self._compare)
        layout.addLayout(compare)
        self._compare_note = _label()
        layout.addWidget(self._compare_note)
        actions = QHBoxLayout()
        self._open = _button("Open in tab", self._open_selected)
        self._init = _button("Init…", lambda: self._review("init"))
        self._update = _button("Update…", lambda: self._review("update"))
        for button in (self._open, self._init, self._update):
            button.setStyleSheet("QPushButton { min-width: 0; padding: 5px 8px; }")
            actions.addWidget(button, 1)
        layout.addLayout(actions)
        return panel

    def _field(self, title: str) -> QLineEdit:
        field = QLineEdit()
        field.setReadOnly(True)
        field.setAccessibleName(title)
        field.setStyleSheet("QLineEdit { padding: 3px 4px; }")
        field.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._form.addRow(title, field)
        return field

    def _filter_paths(self) -> None:
        first = self._sync_tree()
        if first is not None and not self._selected() and not self._vm.busy:
            self._vm.select_submodule(first)
        self._sync()

    def _selected(self) -> SubmoduleInfo | None:
        rows = self._tree.selectedItems()
        if not rows or rows[0].isHidden() or not self._vm.active:
            return None
        index = self._tree.indexOfTopLevelItem(rows[0])
        if 0 <= index < len(self._vm.items) and self._vm.items[index] is self._vm.selected:
            return self._vm.selected
        return None

    def _select(self) -> None:
        rows = self._tree.selectedItems()
        if rows and self._tree.isEnabled():
            self._vm.select_submodule(self._tree.indexOfTopLevelItem(rows[0]))
        else:
            self._sync()

    def _open_selected(self) -> None:
        item = self._selected()
        if item and self._vm.can_open and not self._vm.busy:
            self._vm.open_submodule(item)

    def _compare_selected(self) -> None:
        item = self._selected()
        pair = self._pairs.currentData()
        if item and pair and self._compare.isEnabled() and not self._vm.compare_reason(*pair):
            self._vm.compare_submodule(item, *pair)

    def _review(self, action: str) -> None:
        item = self._selected()
        button = self._init if action == "init" else self._update
        if not item or not button.isEnabled():
            return
        review = ReviewSubmoduleDialog(item, action, self)
        result = review.exec()
        review.deleteLater()
        # A modal confirmation can process a tab switch or an inventory refresh.
        if (result != QDialog.DialogCode.Accepted or item is not self._selected()
                or not button.isEnabled()):
            return
        if action == "init":
            self._vm.init_submodule(item)
        else:
            self._vm.update_submodule(item)

    def _apply_theme(self, theme: Theme) -> None:
        self._sync()
        for i, item in enumerate(self._vm.items):
            row = self._tree.topLevelItem(i)
            if item.conflict or item.issue:
                row.setForeground(1, QColor(theme.danger))
            elif item.dirty or item.url_changed or item.missing_target:
                row.setForeground(1, QColor(theme.warning))

    def _sync_tree(self) -> int | None:
        vm = self._vm
        query = self._filter.text().casefold().strip()
        rows = tuple(
            (item.path, item.status, _checkout(item), vm.is_open(item)) for item in vm.items
        )
        first = current = None
        visible = 0
        with QSignalBlocker(self._tree):
            if self._shown_rows != rows:
                self._tree.clear()
                self._shown_rows = rows
                for item, (path, status, checkout, opened) in zip(vm.items, rows, strict=True):
                    title = f"{path}   ·   Open tab" if opened else path
                    row = QTreeWidgetItem(self._tree, [title, status, checkout])
                    for column in range(3):
                        row.setToolTip(column, escape(row.text(column)))
                    if item.conflict or item.issue:
                        row.setForeground(1, QColor(current_theme().danger))
                    elif item.dirty or item.url_changed or item.missing_target:
                        row.setForeground(1, QColor(current_theme().warning))
            for index, info in enumerate(vm.items):
                row = self._tree.topLevelItem(index)
                hidden = query not in info.path.casefold()
                row.setHidden(hidden)
                if not hidden:
                    visible += 1
                    if first is None:
                        first = index
                    if info is vm.selected:
                        current = row
            if self._tree.currentItem() is not current:
                self._tree.setCurrentItem(current)
        count = f"{visible}/{len(rows)}" if query else str(len(rows))
        self._title.setText(f"Submodules ({count})")
        return first

    def _sync(self) -> None:
        vm = self._vm
        if not vm.active or (
            vm.selected and vm.selected.path != self._path.text()
            and self._filter.text().casefold().strip() not in vm.selected.path.casefold()
        ):
            with QSignalBlocker(self._filter):
                self._filter.clear()
        ready = vm.active and not vm.busy
        self._progress.setVisible(vm.active and vm.busy)
        self._close.setEnabled(not vm.mutating)
        self._refresh.setEnabled(ready)
        self._tree.setEnabled(ready)
        self._filter.setEnabled(ready and bool(vm.items))
        first = self._sync_tree()
        item = self._selected()
        self._right.setCurrentWidget(self._details if item else self._empty)
        if item:
            self._sync_details(item)
        elif vm.loading:
            self._empty.setText("Reading submodules…")
        elif not vm.items:
            self._empty.setText("No direct submodules found.")
        elif first is None:
            self._empty.setText("No paths match this filter.")
        else:
            self._empty.setText("Select a submodule to inspect its commits.")
        self._sync_actions(item)
        if vm.mutating:
            status = "Updating submodule configuration or checkout…"
        elif vm.loading:
            status = "Reading submodules…"
        else:
            status = vm.error or vm.blocked_reason or (
                "Direct submodules only. Open a child in a tab to inspect its nested submodules."
            )
        self._status.setText(status[:350] + ("…" if len(status) > 350 else ""))
        self._status.setToolTip(escape(status[:2000]))
        self._status.setStyleSheet(
            f"color: {current_theme().warning};" if vm.error or vm.blocked_reason else "",
        )

    def _sync_details(self, item: SubmoduleInfo) -> None:
        if self._path.text() != item.path:
            self._scroll.verticalScrollBar().setValue(0)
        self._path.setText(item.path)
        self._path.setToolTip(escape(item.path))
        tags = [item.status]
        if item.child_sha:
            tags.append(_checkout(item))
        if item.staged and not item.conflict:
            tags.append("Staged gitlink")
        if item.dirty and item.status != "Local changes":
            tags.append("Dirty")
        if item.nested:
            tags.append("Contains submodules")
        self._summary.setText("   ·   ".join(dict.fromkeys(tags)))
        self._summary.setToolTip(escape(self._summary.text()))
        resolved = display_url(item.resolved_url)
        self._form.setRowVisible(self._resolved, bool(resolved and resolved != item.display_url))
        for field in (self._base, self._ours, self._theirs):
            self._form.setRowVisible(field, item.conflict)
        show_origin = item.url_changed or item.display_origin_url != item.display_config_url
        self._form.setRowVisible(self._origin_url, bool(item.display_origin_url and show_origin))
        for field, value, empty in (
            (self._url, item.display_url, "No URL in .gitmodules"),
            (self._resolved, resolved, ""),
            (self._config_url, item.display_config_url, "Not configured"),
            (self._origin_url, item.display_origin_url, "No origin"),
            (self._head, item.head_sha, "No gitlink in HEAD"),
            (self._index, item.index_sha, "Conflicted" if item.conflict else "No index gitlink"),
            (self._base, item.base_sha, "Absent"),
            (self._ours, item.ours_sha, "Absent"),
            (self._theirs, item.theirs_sha, "Absent"),
            (self._child, item.child_sha, "No checkout"),
        ):
            if field.text() != value:
                field.setText(value)
                field.setCursorPosition(0)
            field.setPlaceholderText(empty)
            field.setToolTip(escape(value or empty))
        notice = _notice(item)
        self._notice.setText(notice)
        self._notice.setVisible(bool(notice))
        warning = item.conflict or item.issue or item.dirty or item.ignored or item.url_changed
        self._notice.setStyleSheet(f"color: {current_theme().warning};" if warning else "")

    def _sync_actions(self, item: SubmoduleInfo | None) -> None:
        vm = self._vm
        self._open.setText("Switch to tab" if item and vm.is_open(item) else "Open in tab")
        for button, allowed, reason, hint in (
            (self._open, vm.can_open, vm.open_disabled_reason, "Open the child repository."),
            (self._init, vm.can_init, vm.init_disabled_reason, "Register the URL locally."),
            (self._update, vm.can_update, vm.update_disabled_reason,
             "Check out the commit recorded in the parent index."),
        ):
            button.setEnabled(bool(item) and allowed and not vm.busy)
            button.setToolTip(escape(reason or hint))
        pairs = vm.pairs if item else ()
        key = (item.path if item else "", pairs)
        if self._shown_pairs != key:
            self._shown_pairs = key
            with QSignalBlocker(self._pairs):
                self._pairs.clear()
                if not pairs:
                    self._pairs.addItem("No distinct commits")
                for name, left, right in pairs:
                    self._pairs.addItem(name, (left, right))
        self._sync_compare()

    def _sync_compare(self) -> None:
        vm = self._vm
        pair = self._pairs.currentData()
        reason = vm.compare_reason(*pair) if pair else vm.compare_disabled_reason
        ready = self._selected() is not None and not vm.busy
        self._pairs.setEnabled(ready and bool(pair))
        self._pairs.setToolTip(" → ".join(pair) if pair else "")
        self._compare.setEnabled(ready and bool(pair) and vm.can_compare and not reason)
        self._compare.setToolTip(escape(reason or "Compare these commits in the child repository."))
        self._compare_note.setText(reason)
        self._compare_note.setVisible(bool(reason and pair and ready))


class SubmoduleDialog(QDialog):
    """Non-modal manager shared between invocations of the application menu."""

    def __init__(self, vm: SubmoduleViewModel, config=None, parent=None):
        super().__init__(parent)
        self._vm = vm
        self.setWindowTitle("Submodules")
        self.resize(*normalize_config(config or {})["submodule_window_size"])
        layout = QVBoxLayout(self)
        self.panel = SubmodulePanel(vm, config, self)
        self.panel.close_requested.connect(self.reject)
        layout.addWidget(self.panel)
        self.finished.connect(vm.dismiss)

    def save_layout(self, config: dict) -> None:
        config["submodule_window_size"] = [self.width(), self.height()]
        self.panel.save_layout(config)

    def setVisible(self, visible: bool) -> None:  # noqa: N802
        if not visible or self._vm.active:
            super().setVisible(visible)

    def reject(self) -> None:
        if not self._vm.mutating:
            super().reject()
