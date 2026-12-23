"""Modeless, read-only view of the changes between two pinned commits."""

from __future__ import annotations

from PySide6.QtCore import QAbstractListModel, QSignalBlocker, QSortFilterProxyModel, Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from src.core.revision_diff import RevisionFile, TouchedPath
from src.ui.diff_preferences import bind_diff_preferences
from src.ui.widgets.diff_view_widget import DiffViewMode, DiffViewWidget
from src.ui.widgets.image_diff_widget import ImageDiffWidget
from src.utils.config import normalize_config
from src.viewmodels.diff_preferences_viewmodel import DiffPreferencesViewModel
from src.viewmodels.revision_compare_viewmodel import RevisionCompareViewModel


class _RevisionFileModel(QAbstractListModel):
    """Keep the rendered status and arrow out of the filename filter."""

    def __init__(self, parent):
        super().__init__(parent)
        self._files: tuple[RevisionFile | TouchedPath, ...] = ()

    def set_files(self, files: tuple[RevisionFile | TouchedPath, ...]) -> None:
        if self._files is files:
            return
        self.beginResetModel()
        self._files = files
        self.endResetModel()

    def rowCount(self, parent=None):  # noqa: N802 - Qt override
        return 0 if parent is not None and parent.isValid() else len(self._files)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self._files):
            return None
        item = self._files[index.row()]
        if isinstance(item, TouchedPath):
            if role == Qt.ItemDataRole.DisplayRole:
                return f"{len(item.occurrences)}×   {item.path}"
            if role in (Qt.ItemDataRole.ToolTipRole, Qt.ItemDataRole.UserRole):
                return item.path
            return None
        paths = [item.new_path or item.old_path]
        if item.old_path and item.new_path and item.old_path != item.new_path:
            paths = [item.old_path, item.new_path]
        if role == Qt.ItemDataRole.DisplayRole:
            return f"{item.status}   {' → '.join(paths)}"
        if role in (Qt.ItemDataRole.ToolTipRole, Qt.ItemDataRole.UserRole):
            return "\n".join(paths)
        return None


class RevisionCompareDialog(QDialog):
    """Keep the original graph selection and scroll position intact."""

    export_patch_requested = Signal(str, str, str)
    gitlink_requested = Signal(str, str, str)

    def __init__(
        self, view_model: RevisionCompareViewModel, config=None, parent=None, *,
        preferences: DiffPreferencesViewModel | None = None,
    ):
        super().__init__(parent)
        self._vm = view_model
        self.setWindowTitle("Compare commits")
        settings = normalize_config(config or {})
        self.resize(*settings["revision_compare_window_size"])
        outer = QVBoxLayout(self)
        header = QHBoxLayout()
        self._mode = QComboBox()
        self._mode.setObjectName("comparisonMode")
        self._mode.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self._mode.setAccessibleName("Comparison mode")
        self._mode.currentIndexChanged.connect(self._mode_changed)
        header.addWidget(self._mode)
        self._direction = QLabel()
        self._direction.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._direction.setTextFormat(Qt.TextFormat.PlainText)
        self._direction.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._refresh_branches = QPushButton("Refresh branches")
        self._refresh_branches.setAutoDefault(False)
        self._refresh_branches.setToolTip("Update the selected branch snapshots to their tips")
        self._refresh_branches.clicked.connect(lambda: view_model.check_branches(refresh=True))
        self._swap = QPushButton("Swap A and B")
        self._swap.setAutoDefault(False)
        self._swap.clicked.connect(view_model.swap)
        header.addWidget(self._direction, 1)
        header.addWidget(self._refresh_branches)
        header.addWidget(self._swap)
        self._gitlink = QPushButton("Compare submodule…")
        self._gitlink.setAutoDefault(False)
        self._gitlink.setToolTip("Compare these exact commits in the checked-out child repository")
        self._gitlink.clicked.connect(self._compare_gitlink)
        header.addWidget(self._gitlink)
        self._export = QPushButton("Export patch…")
        self._export.setAutoDefault(False)
        self._export.setToolTip("Export the complete comparison, including filtered-out files")
        self._export.clicked.connect(self._export_comparison)
        self._export.setVisible(not view_model.submodule)
        header.addWidget(self._export)
        outer.addLayout(header)
        self._details = QLabel()
        self._details.setTextFormat(Qt.TextFormat.PlainText)
        self._details.setWordWrap(True)
        self._details.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        outer.addWidget(self._details)
        self._commits = QComboBox()
        self._commits.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._commits.setAccessibleName("Commits unique to each submodule revision")
        self._commits.setMaxVisibleItems(12)
        self._displayed_commits = ()
        outer.addWidget(self._commits)

        self._splitter = QSplitter(Qt.Orientation.Horizontal)
        sidebar = QWidget()
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(0, 0, 0, 0)
        self._filter = QLineEdit()
        self._filter.setPlaceholderText("Filter changed files…")
        self._filter.setClearButtonEnabled(True)
        self._model = _RevisionFileModel(self)
        self._proxy = QSortFilterProxyModel(self)
        self._proxy.setSourceModel(self._model)
        self._proxy.setFilterRole(Qt.ItemDataRole.UserRole)
        self._proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._files = QListView()
        self._files.setObjectName("revisionFiles")
        self._files.setModel(self._proxy)
        self._files.setEditTriggers(QListView.EditTrigger.NoEditTriggers)
        self._files.setUniformItemSizes(True)
        self._files.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        side.addWidget(self._filter)
        side.addWidget(self._files)
        preview = QWidget()
        panel = QVBoxLayout(preview)
        panel.setContentsMargins(0, 0, 0, 0)
        self._occurrences = QComboBox()
        self._occurrences.setObjectName("comparisonOccurrences")
        self._occurrences.setAccessibleName("Changes to this path by commit")
        self._occurrences.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._occurrences.currentIndexChanged.connect(view_model.select_occurrence)
        self._displayed_occurrences = ()
        panel.addWidget(self._occurrences)
        self._preview = QStackedWidget()
        self._preview.setMinimumWidth(300)
        self._diff = DiffViewWidget()
        self._diff.show_revision_patch("", "")
        self._image_view = ImageDiffWidget()
        self._preview.addWidget(self._diff)
        self._preview.addWidget(self._image_view)
        panel.addWidget(self._preview, 1)
        self._preferences = preferences or DiffPreferencesViewModel(settings, self)
        bind_diff_preferences(self._preferences, self._diff, self._image_view)
        self._diff.view_mode_changed.connect(self._on_view_mode_changed)
        self._shown_patch = ("", "")
        self._splitter.addWidget(sidebar)
        self._splitter.addWidget(preview)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.setSizes(settings["splitter_sizes"].get("revision_compare", [310, 750]))
        outer.addWidget(self._splitter, 1)
        self._status = QLabel()
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        self._status.setWordWrap(True)
        outer.addWidget(self._status)
        self._files.selectionModel().currentChanged.connect(self._select_file)
        self._filter.textChanged.connect(self._filter_paths)
        self.finished.connect(self._closed)
        view_model.state_changed.connect(self._refresh)
        self._refresh()

    def save_layout(self, config: dict) -> None:
        config["revision_compare_window_size"] = [self.width(), self.height()]
        config.setdefault("splitter_sizes", {})["revision_compare"] = self._splitter.sizes()

    def _closed(self) -> None:
        self._vm.close()
        self._diff.set_ignore_whitespace(False)
        self._filter.clear()

    def _select_file(self, current) -> None:
        if current.isValid():
            self._vm.select_file(self._proxy.mapToSource(current).row())

    def _filter_paths(self, text: str) -> None:
        with QSignalBlocker(self._files.selectionModel()):
            self._proxy.setFilterFixedString(text)
        self._refresh()

    def _mode_changed(self) -> None:
        self._vm.set_mode(self._mode.currentData())

    def set_gitlink_enabled(self, enabled: bool) -> None:
        self._gitlink.setEnabled(enabled)

    def _compare_gitlink(self) -> None:
        if self._files.currentIndex().isValid() and self._vm.selected_gitlink:
            self.gitlink_requested.emit(*self._vm.selected_gitlink)

    def _export_comparison(self) -> None:
        vm = self._vm
        if self._export.isEnabled() and vm.right and vm.mode != "touched":
            self.export_patch_requested.emit("compare", vm.base or "", vm.right)

    def _refresh_header(self) -> None:
        vm = self._vm
        self._commits.setVisible(bool(vm.commits))
        if self._displayed_commits != vm.commits:
            self._displayed_commits = vm.commits
            self._commits.clear()
            if vm.commits:
                count = len(vm.commits)
                label = "First 100 commits" if count > 100 else f"Unique commits ({count})"
                self._commits.addItem(f"{label}   ·   A only / B only")
                for side, sha, subject in vm.commits[:100]:
                    self._commits.addItem(f"{side} only   ·   {sha[:12]}   {subject}", sha)
                    self._commits.setItemData(
                        self._commits.count() - 1, sha, Qt.ItemDataRole.ToolTipRole,
                    )
        self._export.setEnabled(bool(
            not vm.submodule and vm.files and vm.right and not vm.files_busy and not vm.refreshing
            and vm.mode != "touched"
        ))
        self._export.setToolTip(
            "Choose Series result to export a single patch."
            if vm.mode == "touched" else "Export the complete comparison, including hidden files."
        )
        if vm.series:
            choices = (("Series result", "summary"), ("All touched paths", "touched"))
        elif vm.mode == "root":
            choices = (("Root commit", "root"),)
        else:
            choices = (("Two trees", "trees"), ("Branch changes from merge base", "base"))
        with QSignalBlocker(self._mode):
            if self._mode.itemData(0) != choices[0][1]:
                self._mode.clear()
                for label, mode in choices:
                    self._mode.addItem(label, mode)
            self._mode.setCurrentIndex(self._mode.findData(vm.mode))
            self._mode.setEnabled(len(choices) > 1)
        self._swap.setVisible(not vm.series and vm.mode != "root")
        self._swap.setEnabled(bool(vm.left and vm.right and not vm.refreshing))
        self._refresh_branches.setVisible(vm.has_branches)
        self._refresh_branches.setEnabled(not vm.refreshing)
        left, right = vm.left or "", vm.right or ""
        details = []
        tooltip = [f"A   {left or 'Empty tree'}", f"B   {right}"]
        direction = f"A   {left[:12]}    →    B   {right[:12]}"
        if vm.series:
            direction = f"{len(vm.series)} commits selected"
            tooltip = [f"First selected row   {right}", f"Last selected row   {left}"]
            if vm.mode == "touched":
                details.append("Each path is listed once. Merge changes use parent 1.")
            elif not vm.files_busy and (vm.base or vm.files or not vm.error):
                base = vm.base[:12] if vm.base else "Empty tree"
                parent = "Parent 1" if vm.parent_count > 1 else "Parent"
                start = f"{parent} of {left[:12]}  ·  {base}" if vm.base else base
                details.append(f"{start}    →    {right[:12]}")
        elif vm.mode == "root":
            direction = f"Empty tree    →    {right[:12]}"
        elif vm.mode == "base":
            direction = f"A   {left[:12]}    ·    B   {right[:12]}"
            if vm.base:
                details.append(f"Merge base   {vm.base[:12]}    →    B   {right[:12]}")
        if vm.has_branches:
            labels = []
            for name, ref in (("A", vm.pair.left_ref), ("B", vm.pair.right_ref)):
                if ref:
                    tooltip.append(f"{name}   {ref}")
                    label = ref.removeprefix("refs/heads/").removeprefix("refs/remotes/")
                    labels.append(f"{name}   {label}")
            details.append("    ·    ".join(labels))
        if vm.base and vm.mode in ("summary", "base"):
            tooltip.insert(0, f"Base   {vm.base}")
        if vm.branch_notice:
            details.append(vm.branch_notice)
        self._direction.setText(direction)
        self._direction.setToolTip("\n".join(tooltip))
        self._details.setText("\n".join(details))
        self._details.setVisible(bool(details))

    def _refresh_occurrences(self, visible: bool) -> None:
        vm = self._vm
        self._occurrences.setVisible(bool(visible and vm.occurrences))
        with QSignalBlocker(self._occurrences):
            if self._displayed_occurrences is not vm.occurrences:
                self._displayed_occurrences = vm.occurrences
                self._occurrences.clear()
                for i, change in enumerate(vm.occurrences):
                    parent = change.parents[0] if change.parents else "Empty tree"
                    prefix = "Parent 1  " if len(change.parents) > 1 else ""
                    item = change.file
                    label = f"{item.status}    {prefix}{parent[:12]}  →  {change.commit[:12]}"
                    if item.status == "R":
                        label += f"    {item.old_path} → {item.new_path}"
                    self._occurrences.addItem(label)
                    self._occurrences.setItemData(
                        i, f"{prefix}{parent}\n{change.commit}", Qt.ItemDataRole.ToolTipRole,
                    )
            self._occurrences.setCurrentIndex(vm.occurrence_index)
            self._occurrences.setToolTip(
                self._occurrences.currentData(Qt.ItemDataRole.ToolTipRole) or "",
            )

    def _on_view_mode_changed(self, mode: DiffViewMode) -> None:
        if mode == DiffViewMode.FULL_DOCUMENT and self._files.currentIndex().isValid():
            self._vm.request_full_document()

    def _show_preview(self, visible: bool) -> None:
        vm = self._vm
        image = visible and vm.image_path is not None
        patch = (vm.patch, vm.full_patch) if visible and not image else ("", "")
        # Header notices and filter changes must preserve selection and zoom.
        if self._shown_patch != patch:
            self._shown_patch = patch
            if patch[0]:
                self._diff.show_revision_patch(*patch)
            else:
                self._diff.clear()
        self._diff.set_loading(not image and (vm.files_busy or (visible and vm.patch_busy)))
        if image:
            self._preview.setCurrentWidget(self._image_view)
            if vm.patch_busy:
                self._image_view.show_loading(vm.image_path)
            elif vm.error:
                self._image_view.show_error(vm.error)
            elif vm.image_pair is not None and vm.image_pair is not self._image_view.pair():
                self._image_view.set_pair(vm.image_pair)
        else:
            if self._preview.currentWidget() is self._image_view:
                self._image_view.clear()
            self._preview.setCurrentWidget(self._diff)

    def _refresh(self) -> None:
        vm = self._vm
        self._refresh_header()
        with QSignalBlocker(self._files.selectionModel()):
            self._model.set_files(vm.files)
            source = self._model.index(vm.selected_index, 0)
            current = self._proxy.mapFromSource(source)
            if not current.isValid() and self._proxy.rowCount():
                current = self._proxy.index(0, 0)
            self._files.setCurrentIndex(current)
        self._gitlink.setVisible(current.isValid() and bool(vm.selected_gitlink))
        if current.isValid() and self._proxy.mapToSource(current).row() != vm.selected_index:
            self._select_file(current)
            return
        self._refresh_occurrences(current.isValid())
        self._show_preview(current.isValid())
        if vm.error:
            message = vm.error
        elif vm.files_busy:
            message = "Reading changes…"
        elif not vm.files:
            if vm.mode == "touched":
                message = "The selected commits did not touch any files."
            elif vm.mode == "summary":
                message = "No net changes. Choose All touched paths to inspect individual edits."
            else:
                message = "No differences between these trees."
        elif not current.isValid():
            message = "No files match the filter."
        elif vm.patch_busy:
            message = "Loading file changes…"
        else:
            kind = "Touched paths" if vm.mode == "touched" else "Changed files"
            message = f"{kind} shown  {self._proxy.rowCount()} / {len(vm.files)} · Read only"
        self._status.setText(message)
        if current.isValid() and vm.patch and not vm.error:
            self._on_view_mode_changed(self._diff.view_mode())
