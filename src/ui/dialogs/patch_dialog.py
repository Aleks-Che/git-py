"""Local patch export, inspection and explicit confirmation of either import workflow."""
from __future__ import annotations

import codecs
import re
from html import escape
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTabBar,
    QVBoxLayout,
    QWidget,
)

from src.ui.widgets.diff_view_widget import DiffViewWidget
from src.utils.config import normalize_config
from src.utils.theme import current_theme, watch_theme
from src.viewmodels.patch_viewmodel import PatchPreview, PatchViewModel

_EXPORTS = {
    "staged": ("Staged changes", "Changes from HEAD to the index."),
    "unstaged": (
        "Unstaged changes",
        "Changes from the index to tracked files in the working tree. Excludes untracked files.",
    ),
    "commit": ("Single commit", "Changes relative to the first parent, without commit metadata."),
    "compare": ("Compare revisions", "Changes from the base to the end revision."),
    "series": (
        "Commit series (mbox)",
        "One mail file for a linear range, including both ends. Keeps commit messages and authors.",
    ),
}
_TARGETS = {
    "worktree": ("Working tree", "Change only the files on disk. The index stays as it is."),
    "index": ("Index", "Stage changes in the index. Files on disk stay as they are."),
}
_SERIES_INFO = (
    "Create commits with the original authors and messages. Conflicts can pause the import. "
    "Resolve them and continue, or abort the series."
)
_FILTER = "Patch files (*.patch *.diff *.mbox);;All files (*)"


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


def _details(preview: PatchPreview) -> str:
    check = preview.check
    lines = []
    if preview.source == "am":
        lines.append(f"Commits ({len(check.subjects)})")
        for i, subject in enumerate(check.subjects, 1):
            title = subject if len(subject) <= 500 else subject[:500] + "…"
            lines.append(f"{i}. {title}")
        lines.append("")
    lines.append(f"Affected files ({len(check.paths)})")
    lines.extend(check.paths)
    return "\n".join(lines)


def _export_headers(text: str) -> str:
    """List visible diff headers only. Import destinations always come from Core."""
    titles = []
    for line in text.splitlines():
        if not line.startswith("diff --git "):
            continue
        header = line.removeprefix("diff --git ")
        # Collapse an identical pair. Keep both original sides of a rename.
        if same := re.fullmatch(r"a/(.+) b/\1", header):
            header = same[1]
        elif quoted := re.fullmatch(r'"a/(.+)" "b/\1"', header):
            try:
                # Git's core.quotePath uses octal escapes for UTF-8 bytes.
                name = codecs.escape_decode(quoted[1].encode("ascii"))[0].decode("utf-8")
                if name.isprintable():
                    header = name
            except ValueError:
                pass  # The literal header is still useful for non-UTF-8 names.
        titles.append(header)
    if not titles:
        return ""
    return f"File headers in preview ({len(titles)})\n\n" + "\n".join(titles)


def _read_only() -> QPlainTextEdit:
    text = QPlainTextEdit()
    text.setReadOnly(True)
    text.setTabChangesFocus(True)
    text.setAccessibleName("Affected files and commits")
    return text


class ReviewPatchDialog(QDialog):
    """Make the selected destination visible again before allowing a mutation."""

    def __init__(self, preview: PatchPreview, parent=None, *, whitespace_hidden: bool = False):
        super().__init__(parent)
        self.resize(620, 420)
        check = preview.check
        layout = QVBoxLayout(self)
        layout.setSpacing(9)
        if preview.source == "am":
            title = "Import commit series"
            action = "Import series"
            destination = f"Branch   {check.branch}\nHEAD   {check.original_sha}"
            impact = _SERIES_INFO + "\nCommit signing and Git hooks are disabled for this import."
            if check.notice:
                impact += "\n" + check.notice
        else:
            title = "Apply patch"
            target, impact = _TARGETS[check.target]
            action = f"Apply to {target.lower()}"
            destination = f"Destination   ·   {target}"
        self.setWindowTitle(title)
        self._destination = _label(destination)
        self._destination.setStyleSheet("font-weight: 600;")
        layout.addWidget(self._destination)
        self._impact = _label(impact)
        layout.addWidget(self._impact)
        self._file = _label(f"{preview.path}\n{len(preview.data):,} bytes")
        layout.addWidget(self._file)
        self._warning = _label(
            "The preview hides some content. Git will use the full file, including whitespace.",
        )
        self._warning.setProperty("role", "warning")
        self._warning.setVisible(preview.truncated or whitespace_hidden)
        layout.addWidget(self._warning)
        self._details = _read_only()
        self._details.setPlainText(_details(preview))
        layout.addWidget(self._details, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self._confirm = buttons.addButton(action, QDialogButtonBox.ButtonRole.AcceptRole)
        self._confirm.setAutoDefault(False)
        cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        cancel.setDefault(True)
        cancel.setFocus()
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class PatchDialog(QDialog):
    """Show read-only patches in the shared diff viewer. Save and apply use the VM's bytes."""

    def __init__(self, view_model: PatchViewModel, config=None, parent=None):
        super().__init__(parent)
        self._vm = view_model
        settings = normalize_config(config or {})
        self._directory = settings["last_patch_directory"]
        self._shown_text = ""
        self.setWindowTitle("Patches")
        self.resize(*settings["patch_window_size"])
        layout = QVBoxLayout(self)
        layout.setSpacing(9)
        header = QHBoxLayout()
        self._mode = QTabBar()
        self._mode.setAccessibleName("Patch operation")
        for tab in ("Export", "Apply patch", "Import series"):
            self._mode.addTab(tab)
        self._mode.currentChanged.connect(self._change_mode)
        header.addWidget(self._mode)
        header.addStretch()
        self._progress = QProgressBar()
        self._progress.setRange(0, 0)
        self._progress.setTextVisible(False)
        self._progress.setFixedSize(75, 6)
        self._progress.setAccessibleName("Patch operation in progress")
        header.addWidget(self._progress)
        self._size = QLabel()
        header.addWidget(self._size)
        self._refresh = _button("Refresh", view_model.refresh)
        header.addWidget(self._refresh)
        layout.addLayout(header)

        self._splitter = QSplitter(Qt.Orientation.Horizontal)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.addWidget(self._create_options())
        self._body = QStackedWidget()
        self._empty = _label()
        self._empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._body.addWidget(self._empty)
        self._diff = DiffViewWidget()
        self._diff.show_revision_patch("")
        self._diff.set_split_enabled(settings["diff_split"])
        self._diff.ignore_whitespace_changed.connect(self._sync_status)
        self._body.addWidget(self._diff)
        self._splitter.addWidget(self._body)
        self._splitter.setSizes(settings["splitter_sizes"].get("patch", [280, 680]))
        layout.addWidget(self._splitter, 1)

        footer = QHBoxLayout()
        self._status = _label()
        self._status.setMaximumHeight(76)
        footer.addWidget(self._status, 1)
        self._close = _button("Close", self.reject)
        self._save = _button("Save patch…", self._save_patch)
        self._apply = _button("Apply patch…", self._review)
        footer.addWidget(self._close)
        for button in (self._save, self._apply):
            button.setProperty("role", "primary")
            footer.addWidget(button)
        layout.addLayout(footer)
        view_model.replacement_requested.connect(self._replace)
        view_model.state_changed.connect(self._sync)
        view_model.submitted.connect(self.accept)
        self.finished.connect(view_model.close)
        watch_theme(self._sync_status)
        self._sync()

    def _create_options(self) -> QWidget:
        options = QWidget()
        options.setMinimumWidth(225)
        layout = QVBoxLayout(options)
        layout.setContentsMargins(0, 3, 10, 0)
        layout.setSpacing(7)
        self._source_label = QLabel("Export from")
        self._source = QComboBox()
        for source, (name, _) in _EXPORTS.items():
            self._source.addItem(name, source)
        self._source_label.setBuddy(self._source)
        self._source.currentIndexChanged.connect(self._change_source)
        layout.addWidget(self._source_label)
        layout.addWidget(self._source)
        self._first_label, self._last_label = QLabel(), QLabel()
        self._first, self._last = QLineEdit(), QLineEdit()
        for label, field in ((self._first_label, self._first), (self._last_label, self._last)):
            label.setBuddy(field)
            field.textChanged.connect(self._edited)
            field.returnPressed.connect(self._vm.refresh)
            layout.addWidget(label)
            layout.addWidget(field)
        self._path_label = QLabel()
        self._path = QLineEdit()
        self._path_label.setBuddy(self._path)
        self._path.setPlaceholderText("Local file path")
        self._path.textChanged.connect(self._edited)
        self._path.returnPressed.connect(self._vm.refresh)
        self._browse = _button("Browse…", self._browse_file)
        layout.addWidget(self._path_label)
        row = QHBoxLayout()
        row.addWidget(self._path, 1)
        row.addWidget(self._browse)
        layout.addLayout(row)
        self._target_label = QLabel("Apply to")
        self._target = QComboBox()
        self._target_label.setBuddy(self._target)
        for target, (name, _) in _TARGETS.items():
            self._target.addItem(name, target)
        self._target.currentIndexChanged.connect(self._change_target)
        layout.addWidget(self._target_label)
        layout.addWidget(self._target)
        self._hint = _label()
        layout.addWidget(self._hint)
        self._notice = _label()
        self._notice.setProperty("role", "warning")
        layout.addWidget(self._notice)
        self._details = _read_only()
        self._details.setAccessibleName("Patch contents")
        layout.addWidget(self._details, 1)
        self._space = QWidget()
        layout.addWidget(self._space, 1)
        return options

    def prepare_open(self, source: str = "staged", first_sha: str = "", last_sha: str = "") -> bool:
        if self._vm.saving or self._vm.verifying:
            return False
        self._diff.set_ignore_whitespace(False)
        self._vm.open(source, first_sha, last_sha)
        return True

    def save_layout(self, config: dict) -> None:
        config["patch_window_size"] = [self.width(), self.height()]
        config["last_patch_directory"] = self._directory
        if all(sizes := self._splitter.sizes()):
            config.setdefault("splitter_sizes", {})["patch"] = sizes

    def reject(self) -> None:
        # A tab switch ends this review. A confirmed save still finishes against
        # its original repository and keeps the application's exit guard active.
        if not self._vm.saving or not self._vm.active:
            super().reject()

    def _change_mode(self, index: int) -> None:
        source = (self._source.currentData(), "import", "am")[index]
        if self._vm.importing and index:
            self._vm.open(source, path=self._vm.path)
        else:
            self.prepare_open(source)

    def _change_source(self) -> None:
        self.prepare_open(self._source.currentData())

    def _change_target(self) -> None:
        self._vm.open("import", path=self._path.text(), target=self._target.currentData())

    def _edited(self) -> None:
        vm = self._vm
        vm.open(
            vm.source, self._first.text().strip(), self._last.text().strip(),
            path=self._path.text(), target=vm.target, refresh=False,
        )

    def _browse_file(self) -> None:
        vm = self._vm
        name, _ = QFileDialog.getOpenFileName(self, "Open local patch", self._directory, _FILTER)
        if name and vm.active and vm.importing:
            self._directory = str(Path(name).parent)
            vm.open(vm.source, path=name, target=vm.target)

    def _save_patch(self) -> None:
        preview = self._vm.preview
        if not self._vm.can_save:
            return
        filename = "series.mbox" if preview.source == "series" else f"{preview.source}.patch"
        name, _ = QFileDialog.getSaveFileName(
            self, "Save patch", str(Path(self._directory) / filename), _FILTER,
            options=QFileDialog.Option.DontConfirmOverwrite,
        )
        if name:
            self._directory = str(Path(name).parent)
            self._vm.save(name, preview)

    def _replace(self, path: str, preview: PatchPreview, version: tuple) -> None:
        box = QMessageBox(self)
        box.setWindowTitle("Replace file?")
        box.setIcon(QMessageBox.Icon.Warning)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(f"This file already exists.\n{path}\n\nReplace its contents?")
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        result = box.exec()
        box.deleteLater()
        if result == QMessageBox.StandardButton.Yes:
            self._vm.save(path, preview, version=version)

    def _review(self) -> None:
        preview = self._vm.preview
        if not self._vm.can_apply:
            return
        review = ReviewPatchDialog(preview, self, whitespace_hidden=self._diff.ignore_whitespace())
        result = review.exec()
        review.deleteLater()
        if result == QDialog.DialogCode.Accepted:
            self._vm.submit(preview)

    def _sync_inputs(self) -> None:
        vm = self._vm
        source = vm.source
        mode = {"import": 1, "am": 2}.get(source, 0)
        with QSignalBlocker(self._mode):
            self._mode.setCurrentIndex(mode)
        if not mode:
            with QSignalBlocker(self._source):
                self._source.setCurrentIndex(self._source.findData(source))
        with QSignalBlocker(self._target):
            self._target.setCurrentIndex(self._target.findData(vm.target))
        for field, value in (
            (self._first, vm.first_sha), (self._last, vm.last_sha), (self._path, vm.path),
        ):
            if field.text() != value:
                with QSignalBlocker(field):
                    field.setText(value)
                    field.setCursorPosition(len(value) if field is self._path else 0)
            field.setToolTip(escape(value))
        first = {"commit": "Commit", "compare": "Base revision", "series": "First included"}
        self._first_label.setText(first.get(source, ""))
        self._first.setPlaceholderText("Empty tree" if source == "compare" else "HEAD")
        self._last_label.setText("End revision" if source == "compare" else "Last included")
        self._last.setPlaceholderText("Commit or branch" if source == "compare" else "HEAD")
        self._path_label.setText("Mail file (mbox)" if source == "am" else "Unified patch")
        for show, widgets in (
            (not mode, (self._source, self._source_label)),
            (source in first, (self._first, self._first_label)),
            (source in ("compare", "series"), (self._last, self._last_label)),
            (vm.importing, (self._path_label, self._path, self._browse)),
            (source == "import", (self._target_label, self._target)),
        ):
            for widget in widgets:
                widget.setVisible(show)
        if source == "am":
            hint = _SERIES_INFO
        elif source == "import":
            hint = _TARGETS[vm.target][1]
        else:
            hint = _EXPORTS[source][1]
        self._hint.setText(hint)

    def _sync(self) -> None:
        vm = self._vm
        self._sync_inputs()
        preview = vm.preview
        text = preview.text if preview else ""
        if self._shown_text != text:
            self._shown_text = text
            self._diff.show_revision_patch(text)
        self._size.setText(f"{len(preview.data):,} bytes" if preview else "")
        self._body.setCurrentWidget(self._diff if preview else self._empty)
        self._progress.setVisible(vm.busy)
        self._splitter.widget(0).setEnabled(not vm.saving and not vm.verifying)
        self._mode.setEnabled(not vm.saving and not vm.verifying)
        self._close.setEnabled(not vm.saving)
        self._refresh.setText("Check file" if vm.importing else "Refresh")
        self._refresh.setEnabled(vm.can_refresh)
        self._save.setVisible(not vm.importing)
        self._save.setEnabled(vm.can_save)
        self._save.setText("Save series…" if vm.source == "series" else "Save patch…")
        self._apply.setVisible(vm.importing)
        self._apply.setEnabled(vm.can_apply)
        self._apply.setText("Import series…" if vm.source == "am" else "Apply patch…")

        checked = preview is not None and preview.check is not None
        notice = preview.check.notice if checked and vm.source == "am" else ""
        self._notice.setText(notice)
        self._notice.setVisible(bool(notice))
        if vm.importing:
            details = _details(preview) if checked else ""
        else:
            details = _export_headers(text)
        if self._details.toPlainText() != details:
            self._details.setPlainText(details)
        self._details.setVisible(bool(details))
        self._space.setVisible(not details)
        self._sync_status()

    def _sync_status(self) -> None:
        vm = self._vm
        preview = vm.preview
        reason = vm.blocked_reason or vm.error
        if vm.saving:
            status = "Saving the complete file…"
        elif vm.verifying:
            status = "Checking the file again…"
        elif vm.loading:
            status = "Reading and checking the file…" if vm.importing else "Preparing preview…"
        elif reason:
            status = reason
        elif vm.busy:
            status = "Waiting for the current Git operation…"
        elif vm.message:
            status = vm.message
        elif preview and preview.truncated:
            status = "Partial preview. The complete file will be used."
        elif preview and self._diff.ignore_whitespace():
            status = "Whitespace is hidden in this view. The complete file will be used."
        elif preview and vm.source == "am":
            status = f"Ready to import into {preview.check.branch}."
        elif preview and vm.importing:
            status = f"Check passed for the {_TARGETS[vm.target][0].lower()}."
        elif preview:
            status = "Ready to save the complete patch."
        elif vm.importing and not vm.path:
            status = "Choose a local file to preview it and check whether it applies."
        elif vm.source == "compare" and not vm.last_sha:
            status = "Enter an end revision to compare."
        else:
            status = "Press Enter or refresh to update the preview."
        # Git diagnostics may include a large line from an untrusted patch.
        if len(status) > 2_000:
            status = status[:2_000] + "…"
        self._status.setText(status)
        self._status.setToolTip(escape(status))
        self._status.setStyleSheet(f"color: {current_theme().warning};" if reason else "")
        if not preview:
            self._empty.setText("No preview available" if reason else "Patch preview")
