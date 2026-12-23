"""Inspect worktrees and request commands without opening a second repository handle."""
from __future__ import annotations

import re
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QAbstractTableModel, QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTableView,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from src.ui.widgets.diff_view_widget import DiffViewWidget
from src.utils.config import normalize_config

if TYPE_CHECKING:
    from src.core.worktree_inventory import WorktreeFile, WorktreeInfo
    from src.viewmodels.worktree_viewmodel import WorktreeViewModel


def _label(text: str = "") -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    label.setWordWrap(True)
    label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    return label


def _button(text: str, action) -> QPushButton:
    button = QPushButton(text)
    button.setAutoDefault(False)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.clicked.connect(action)
    return button


class AddWorktreeDialog(QDialog):
    """Choose a free branch or detached commit. Branch creation is a separate action."""

    def __init__(
        self, vm: WorktreeViewModel, branch: str | None = None, sha: str | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._vm = vm
        self._inventory = vm.items
        self.setWindowTitle("Add worktree")
        self.resize(620, 250)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        form = QFormLayout()
        layout.addLayout(form)
        self._checkout = QComboBox()
        self._checkout.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon,
        )
        self._checkout.setMinimumContentsLength(24)
        self._checkout.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        checkout = QHBoxLayout()
        checkout.addWidget(self._checkout, 1)
        self._new_branch = _button("Create branch…", self._create_branch)
        checkout.addWidget(self._new_branch)
        form.addRow("&Checkout", checkout)
        form.labelForField(checkout).setBuddy(self._checkout)
        self._checkout.addItem("Detached HEAD", None)
        requested = next((b for b in vm.branches if b.name == branch), None)
        moved = requested and sha and requested.sha.lower() != sha.lower()
        for ref in vm.branches:
            label = ref.name + ("  ·  already checked out" if ref.path else "")
            self._checkout.addItem(label, ref.name)
            index = self._checkout.count() - 1
            self._checkout.setItemData(index, ref.sha, Qt.ItemDataRole.UserRole + 1)
            self._checkout.setItemData(
                index, escape(ref.path or ref.sha), Qt.ItemDataRole.ToolTipRole,
            )
            if ref.path:
                self._checkout.model().item(index).setEnabled(False)
        if not (sha or branch) and vm.free_branches:
            requested = vm.free_branches[0]
        if requested is not None and not requested.path and not moved:
            self._checkout.setCurrentIndex(self._checkout.findData(requested.name))

        self._sha = QLineEdit()
        self._sha.setPlaceholderText("Full commit ID")
        current_sha = vm.selected.sha if vm.selected and not branch else ""
        self._sha.setText(sha or (requested.sha if requested else current_sha))
        form.addRow("Commit &SHA", self._sha)
        main = next((item for item in vm.items if item.is_main), vm.items[0])
        self._root = Path(main.path)
        self._path = QLineEdit()
        self._path.setPlaceholderText("Absolute path to a new folder")
        destination = QHBoxLayout()
        destination.addWidget(self._path, 1)
        self._browse = _button("Choose parent…", self._choose_parent)
        destination.addWidget(self._browse)
        form.addRow("&Destination", destination)
        form.labelForField(destination).setBuddy(self._path)
        self._note = _label()
        layout.addWidget(self._note)
        if branch and (requested is None or requested.path or moved):
            if moved:
                message = f"{branch} moved. Detached HEAD uses the originally selected commit."
            elif requested:
                message = f"{branch} is already checked out in {requested.path}."
            else:
                message = f"{branch} is no longer available."
            layout.addWidget(_label(message))
        self._buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self._confirm = self._buttons.addButton(
            "Add worktree", QDialogButtonBox.ButtonRole.AcceptRole,
        )
        self._buttons.accepted.connect(self.accept)
        self._buttons.rejected.connect(self.reject)
        layout.addWidget(self._buttons)
        self._suggested = ""
        self._checkout.currentIndexChanged.connect(self._checkout_changed)
        self._sha.textChanged.connect(self._suggest_destination)
        self._path.textChanged.connect(self._validate)
        vm.state_changed.connect(self._validate)
        self._checkout_changed()
        self._path.setFocus()

    def _create_branch(self) -> None:
        sha = self._sha.text().strip().lower()
        name, ok = QInputDialog.getText(
            self, "Create local branch",
            f"New branch at {sha}\n"
            "This creates the branch immediately. Cancelling Add will keep the branch.",
        )
        if not ok or not name.strip() or self._vm.items is not self._inventory:
            return
        name = name.strip()
        if not self._vm.create_branch(name, sha):
            self._note.setText(
                self._vm.error or "Could not create the branch. Check its name and SHA.",
            )
            return
        self._checkout.addItem(name, name)
        index = self._checkout.count() - 1
        self._checkout.setItemData(index, sha, Qt.ItemDataRole.UserRole + 1)
        self._checkout.setCurrentIndex(index)

    def _checkout_changed(self) -> None:
        branch = self._checkout.currentData()
        self._sha.setReadOnly(bool(branch))
        if branch:
            self._sha.setText(self._checkout.currentData(Qt.ItemDataRole.UserRole + 1))
        self._sha.setCursorPosition(0)
        self._suggest_destination()

    def _suggest_destination(self) -> None:
        if self._path.text() == self._suggested:
            name = self._checkout.currentData() or self._sha.text()[:10] or "detached"
            suffix = re.sub(r'[\\/:*?"<>|]', "-", name)
            self._suggested = str(self._root.parent / f"{self._root.name}-{suffix}")
            self._path.setText(self._suggested)
        self._validate()

    def _choose_parent(self) -> None:
        target = Path(self._path.text())
        folder = QFileDialog.getExistingDirectory(self, "Choose parent folder", str(target.parent))
        if folder:
            self._path.setText(str(Path(folder) / (target.name or self._root.name + "-worktree")))

    def choice(self) -> tuple[str, str | None, str]:
        return self._path.text(), self._checkout.currentData(), self._sha.text().strip()

    def _validate(self) -> None:
        path, branch, sha = self.choice()
        valid_sha = bool(re.fullmatch(r"[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?", sha))
        destination = Path(path)
        valid_path = (
            destination.is_absolute() and bool(destination.name) and ".." not in destination.parts
        )
        available = self._checkout.model().item(self._checkout.currentIndex()).isEnabled()
        ready = not self._vm.busy and self._vm.items is self._inventory
        self._new_branch.setEnabled(ready and valid_sha)
        self._confirm.setEnabled(ready and available and valid_sha and valid_path)
        if not available:
            note = "This branch is already checked out. Choose a free branch or Detached HEAD."
        elif not valid_sha:
            note = "Enter the full 40- or 64-character commit ID."
        elif not valid_path:
            note = "Enter an absolute path for the new worktree folder."
        elif branch:
            note = "Checks out the existing local branch in a new folder. Its tip will not move."
        else:
            note = "Checks out this commit in a new folder with no branch attached."
        self._note.setText(note)


class _FileModel(QAbstractTableModel):
    """Access individual rows lazily, even for large untracked directories."""

    def __init__(self, parent):
        super().__init__(parent)
        self.files: tuple[WorktreeFile, ...] = ()

    def update_files(self, files: tuple[WorktreeFile, ...]) -> None:
        if files is not self.files:
            self.beginResetModel()
            self.files = files
            self.endResetModel()

    def rowCount(self, parent=None):  # noqa: N802
        return 0 if parent is not None and parent.isValid() else len(self.files)

    def columnCount(self, parent=None):  # noqa: N802
        return 2

    def headerData(self, section, orientation, role):  # noqa: N802
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return ("Side", "Changed files")[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self.files):
            return None
        file = self.files[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            if not index.column():
                return "Staged" if file.staged else "Unstaged"
            return f"{file.status}   {file.path}"
        if role == Qt.ItemDataRole.ToolTipRole:
            return escape(file.path)
        return None


def _status(info: WorktreeInfo) -> str:
    if info.missing:
        text = "Missing"
    elif not info.available:
        text = "Unavailable"
    elif info.dirty:
        text = f"Dirty ({info.count})"
    elif info.ignored:
        text = "Ignored files"
    elif info.operation:
        text = info.operation.title()
    elif info.clean:
        text = "Clean"
    else:
        text = "Unknown"
    return text + ("  ·  Locked" if info.locked else "")


class WorktreeDialog(QDialog):
    """Manage one repository's worktrees, keeping every file preview read-only."""

    def __init__(self, view_model: WorktreeViewModel, config=None, parent=None):
        super().__init__(parent)
        self._vm = view_model
        self.setWindowTitle("Worktrees")
        settings = normalize_config(config or {})
        self.resize(*settings["worktree_window_size"])
        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        header = QHBoxLayout()
        self._title = QLabel()
        self._title.setStyleSheet("font-size: 15px; font-weight: 600;")
        header.addWidget(self._title)
        header.addStretch()
        self._progress = QProgressBar()
        self._progress.setRange(0, 0)
        self._progress.setTextVisible(False)
        self._progress.setFixedSize(110, 6)
        self._progress.setAccessibleName("Worktree operation in progress")
        header.addWidget(self._progress)
        self._refresh = _button("Refresh", lambda: view_model.refresh())
        self._add = _button("Add worktree…", lambda: self.show_add())
        header.addWidget(self._refresh)
        header.addWidget(self._add)
        layout.addLayout(header)

        self._vertical = QSplitter(Qt.Orientation.Vertical)
        self._vertical.setChildrenCollapsible(False)
        self._vertical.addWidget(self._create_inventory())
        self._splitter = QSplitter(Qt.Orientation.Horizontal)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.addWidget(self._create_files())
        self._splitter.addWidget(self._create_preview(settings["diff_split"]))
        self._vertical.addWidget(self._splitter)
        layout.addWidget(self._vertical, 1)
        sizes = settings["splitter_sizes"]
        self._splitter.setSizes(sizes.get("worktree", [280, 650]))
        self._vertical.setSizes(sizes.get("worktree_vertical", [230, 320]))

        footer = QHBoxLayout()
        self._status = _label()
        footer.addWidget(self._status, 1)
        self._close = _button("Close", self.reject)
        footer.addWidget(self._close)
        layout.addLayout(footer)
        self._shown_items = None
        self._shown_patch = ""
        view_model.state_changed.connect(self._sync)
        self._sync()

    def save_layout(self, config: dict) -> None:
        config["worktree_window_size"] = [self.width(), self.height()]
        splitters = config.setdefault("splitter_sizes", {})
        splitters["worktree"] = self._splitter.sizes()
        splitters["worktree_vertical"] = self._vertical.sizes()

    def reject(self) -> None:
        if not self._vm.mutating:
            super().reject()

    def _create_inventory(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 4)
        self._tree = QTreeWidget()
        self._tree.setAccessibleName("Worktrees")
        self._tree.setRootIsDecorated(False)
        self._tree.setUniformRowHeights(True)
        self._tree.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self._tree.setStyleSheet("QTreeWidget::item { padding: 5px 6px; }")
        self._tree.setHeaderLabels(["Branch", "Status", "Worktree", "HEAD", "Folder"])
        self._tree.setColumnWidth(0, 165)
        header = self._tree.header()
        for column in (1, 2, 3):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self._tree.currentItemChanged.connect(self._select_worktree)
        self._tree.itemDoubleClicked.connect(self._open_selected)
        self._tree.setMinimumHeight(98)
        layout.addWidget(self._tree, 1)
        actions = QHBoxLayout()
        self._path = QLineEdit()
        self._path.setAccessibleName("Selected worktree path")
        self._path.setReadOnly(True)
        actions.addWidget(self._path, 1)
        self._open = _button("Open in tab", self._open_selected)
        self._lock = _button("Lock…", self._toggle_lock)
        self._remove = _button("Remove…", self._confirm_remove)
        self._remove.setProperty("role", "danger")
        for button in (self._open, self._lock, self._remove):
            actions.addWidget(button)
        layout.addLayout(actions)
        self._restriction = _label()
        layout.addWidget(self._restriction)
        return panel

    def _create_files(self) -> QTableView:
        self._files = QTableView()
        self._files.setAccessibleName("Working changes, read only")
        self._file_model = _FileModel(self._files)
        self._files.setModel(self._file_model)
        self._files.setEditTriggers(QTableView.EditTrigger.NoEditTriggers)
        self._files.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self._files.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self._files.setShowGrid(False)
        self._files.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self._files.setWordWrap(False)
        self._files.verticalHeader().hide()
        self._files.verticalHeader().setDefaultSectionSize(26)
        self._files.horizontalHeader().setStretchLastSection(True)
        self._files.setColumnWidth(0, 83)
        self._files.setMinimumWidth(175)
        self._files.selectionModel().currentRowChanged.connect(self._select_file)
        return self._files

    def _create_preview(self, split: bool) -> QStackedWidget:
        self._preview = QStackedWidget()
        self._empty = _label()
        self._empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._preview.addWidget(self._empty)
        self._diff = DiffViewWidget()
        self._diff.show_revision_patch("")
        self._diff.set_split_enabled(split)
        self._preview.addWidget(self._diff)
        return self._preview

    def _select_worktree(self, current) -> None:
        if current is not None and not self._vm.busy:
            self._vm.select_worktree(self._tree.indexOfTopLevelItem(current))

    def _select_file(self, current) -> None:
        if current.isValid() and not self._vm.busy:
            file = self._file_model.files[current.row()]
            self._vm.select_file(file.path, file.staged)

    def _open_selected(self) -> None:
        if self._open.isEnabled():
            self._vm.open_worktree()

    def show_add(self, branch: str | None = None, sha: str | None = None) -> None:
        """Also used for adding from a branch or commit in the history graph."""
        if not self._add.isEnabled() or not self._vm.items:
            return
        inventory = self._vm.items
        dialog = AddWorktreeDialog(self._vm, branch, sha, self)
        # A modal form still runs the event loop. Never submit its destination
        # against a different repository or a replaced inventory.
        if (
            dialog.exec() == QDialog.DialogCode.Accepted and self._vm.items is inventory
            and self._add.isEnabled()
        ):
            self._vm.add_worktree(*dialog.choice())
        dialog.deleteLater()

    def _toggle_lock(self) -> None:
        item = self._vm.selected
        if item is None or not self._lock.isEnabled():
            return
        if item.locked:
            self._vm.unlock_worktree(item)
            return
        reason, ok = QInputDialog.getText(
            self, "Lock worktree", "Protect this folder from removal.\nReason (optional)",
        )
        if ok and not self._vm.busy and item is self._vm.selected:
            self._vm.lock_worktree(item, reason.strip())

    def _confirm_remove(self) -> None:
        item = self._vm.selected
        if item is None or not self._remove.isEnabled():
            return
        ref = escape(item.branch) if item.branch else "Detached HEAD"
        detail = (
            "The branch and other worktrees will be kept."
            if item.branch else
            "This detached commit may become unreachable. Create a branch first if you "
            "need to keep it. Other worktrees will be kept."
        )
        answer = QMessageBox.question(
            self, "Remove worktree",
            f"Remove this worktree and delete its folder?<br><br><b>{escape(item.path)}</b>"
            f"<br>{ref} &nbsp;·&nbsp; {escape(item.sha)}<br><br>"
            f"{detail}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if (
            answer == QMessageBox.StandardButton.Yes and self._remove.isEnabled()
            and item is self._vm.selected
        ):
            self._vm.remove_worktree(item)

    def _sync(self) -> None:
        vm = self._vm
        self._progress.setVisible(vm.busy or vm.files_busy or vm.patch_busy)
        self._close.setEnabled(not vm.mutating)
        self._refresh.setEnabled(not vm.busy)
        self._sync_inventory()
        self._sync_actions()
        self._sync_preview()
        if vm.error:
            message = vm.error
        elif vm.busy:
            message = "Updating worktree…" if vm.mutating else "Reading worktrees…"
        elif vm.files_busy:
            message = "Reading working changes…"
        elif vm.patch_busy:
            message = "Reading file changes…"
        elif vm.message:
            message = vm.message
        elif vm.selected_file:
            direction = "HEAD → Index" if vm.selected_file.staged else "Index → Working folder"
            message = f"Read only   ·   {direction}   ·   {vm.selected_file.path}"
        elif vm.selected:
            message = f"{vm.selected.branch or 'Detached HEAD'}   ·   {vm.selected.sha or 'Unborn'}"
        else:
            message = "Select a worktree to inspect its changes."
        self._status.setText(message if len(message) < 280 else message[:276] + "…")
        self._status.setToolTip(escape(message))

    def _sync_inventory(self) -> None:
        vm = self._vm
        self._title.setText(f"Worktrees ({len(vm.items)})")
        self._tree.setEnabled(not vm.busy)
        opened = tuple(vm.is_open(item) for item in vm.items)
        with QSignalBlocker(self._tree):
            if self._shown_items != (vm.items, opened):
                self._tree.clear()
                self._shown_items = (vm.items, opened)
                for info, in_tab in zip(vm.items, opened, strict=True):
                    tags = ["Main" if info.is_main else "Linked"]
                    if info.is_current:
                        tags.append("Current")
                    elif in_tab:
                        tags.append("Open tab")
                    columns = [
                        info.branch or ("Detached HEAD" if info.detached else "—"),
                        _status(info), "  ·  ".join(tags),
                        info.sha[:12] or "Unborn", info.path,
                    ]
                    row = QTreeWidgetItem(columns)
                    for column, text in enumerate(columns):
                        row.setToolTip(column, escape(info.sha if column == 3 else text))
                    if info.lock_reason or info.error:
                        row.setToolTip(1, escape(info.error or info.lock_reason))
                    self._tree.addTopLevelItem(row)
            row_number = next((i for i, item in enumerate(vm.items) if item is vm.selected), -1)
            current = self._tree.topLevelItem(row_number) if row_number >= 0 else None
            if self._tree.currentItem() is not current:
                self._tree.setCurrentItem(current)
        path = vm.selected.path if vm.selected else ""
        if self._path.text() != path:
            self._path.setText(path)
            self._path.setToolTip(escape(path))

    def _sync_actions(self) -> None:
        vm = self._vm
        item = vm.selected
        self._open.setText("Switch to tab" if item and vm.is_open(item) else "Open in tab")
        self._lock.setText("Unlock" if item and item.locked else "Lock…")
        lock_action = "unlock" if item and item.locked else "lock"
        actions = (
            ("add", self._add), ("open", self._open),
            (lock_action, self._lock), ("remove", self._remove),
        )
        reasons = []
        if item and (item.error or item.prune_reason):
            reasons.append(item.error or item.prune_reason)
        for action, button in actions:
            reason = vm.disabled_reason(action, item)
            available = bool(vm.items) if action == "add" else item is not None
            button.setEnabled(not vm.busy and not reason and available)
            button.setToolTip(escape(reason))
            if reason and action == "remove" and item and not vm.busy:
                reasons.append(reason)
        text = "   ·   ".join(dict.fromkeys(reasons))
        if item and item.lock_reason and item.lock_reason not in text:
            text = f"Locked   ·   {item.lock_reason}" + (f"   ·   {text}" if text else "")
        if item and item.operation and item.operation.lower() not in text.lower():
            text = f"{item.operation.title()} in progress" + (f"   ·   {text}" if text else "")
        self._restriction.setText(text if len(text) < 200 else text[:196] + "…")
        self._restriction.setToolTip(escape(text))
        self._restriction.setVisible(bool(text))

    def _sync_preview(self) -> None:
        vm = self._vm
        self._files.setEnabled(not vm.busy and not vm.files_busy)
        with QSignalBlocker(self._files.selectionModel()):
            self._file_model.update_files(vm.files)
            index = -1
            if vm.selected_file is not None:
                index = next((i for i, f in enumerate(vm.files) if f is vm.selected_file), -1)
            if self._files.currentIndex().row() != index:
                self._files.setCurrentIndex(self._file_model.index(index, 0))
        patch = vm.patch if vm.selected_file and not vm.files_busy and not vm.patch_busy else ""
        if self._shown_patch != patch:
            self._shown_patch = patch
            self._diff.show_revision_patch(patch)
        self._diff.set_loading(vm.patch_busy)
        if patch or vm.patch_busy:
            self._preview.setCurrentWidget(self._diff)
            return
        self._preview.setCurrentWidget(self._empty)
        if vm.busy or vm.files_busy:
            message = "Reading changes…"
        elif not vm.selected:
            message = "No worktree selected."
        elif not vm.selected.available:
            message = "This worktree is unavailable."
        elif vm.files:
            message = "No diff to display." if vm.selected_file else "Select a changed file."
        elif vm.error:
            message = "Could not read the changes."
        else:
            message = "No staged or unstaged changes."
        self._empty.setText(message)
