"""Right-panel commit-input view: WIP / staging area for the next commit.

The header links to HEAD and keeps discard behind a confirmation menu.
Two collapsible lists share aligned line counters. The draft stays pinned
below them, including the message generator, hooks and amend controls.

Both the unstaged and staged file lists have right-click context menus
with actions: Stage/Unstage, Discard Changes, Ignore (with sub-menu),
Stash File, Show in Folder, Copy File Path, Copy Diff, Delete File.

The widget is bound to :class:`MainViewModel` for verbs
(``stage_file`` / ``unstage_file`` / ``stage_all_unstaged`` /
``commit_changes``) and to :class:`CommitPanelViewModel` for state
(staged set, commit message, file list). It is a passive view: it
never holds Git state and never calls ``pygit2`` directly.
"""
from __future__ import annotations

import os as _os
from collections.abc import Callable
from html import escape
from itertools import chain

from PySide6.QtCore import (
    QEvent,
    QItemSelectionModel,
    QModelIndex,
    QPoint,
    QRect,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QAction, QColor, QIcon, QKeySequence, QPainter, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QListView,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from src.core.models import FileChange, FileStatus
from src.ui.dialogs.amend_dialog import AmendDialog
from src.ui.icons import spinner_angle, spinner_icon, spinner_timer, toolbar_icon
from src.ui.widgets.commit_controls import (
    ChangeHeaderWidget,
    CommitBarWidget,
    CommitButtonWidget,
    PanelSplitterWidget,
    panel_button,
    set_chevron,
)
from src.ui.widgets.file_list_model import (
    FileChangeRole,
    FileLineStatsRole,
    FileListDelegate,
    FileListModel,
    line_column_digits,
)
from src.utils.theme import Theme, current_theme, watch_theme
from src.viewmodels.commit_panel_viewmodel import AmendRequest, CommitPanelViewModel
from src.viewmodels.main_viewmodel import MainViewModel

_FILTERED_HINT = "Turn off Ignore spaces to stage, unstage or discard changes."


def _file_count(count: int, qualifier: str = "") -> str:
    return f"{count} {qualifier}{'file' if count == 1 else 'files'}"


def confirm_discard(
    parent: QWidget, vm: MainViewModel, paths: list[str] | None = None,
) -> None:
    """Use the same explicit scope for the WIP menu and both file lists."""
    request = vm.prepare_discard(paths)
    if request is None:
        return
    title = "Discard all tracked changes" if request.all_tracked else "Discard selected changes"
    preview = "<br>".join(escape(path) for path in request.paths[:8])
    if len(request.paths) > 8:
        preview += f"<br>… and {len(request.paths) - 8} more"
    extra = (
        f"Remove {_file_count(len(request.untracked), 'selected untracked ')}."
        if request.untracked else "Untracked files will be kept."
    )
    prompt = QMessageBox(
        QMessageBox.Icon.Warning, title, "", QMessageBox.StandardButton.Cancel, parent,
    )
    prompt.setObjectName("discardChangesDialog")
    prompt.setTextFormat(Qt.TextFormat.RichText)
    prompt.setText(
        f"<b>{escape(request.repository)}</b><br>"
        f"{escape(request.branch)} · {request.head[:12]}<br><br>"
        f"Discard changes to <b>{_file_count(len(request.paths))}</b>?<br>{preview}<br><br>"
        f"Discard restores the working files and index to HEAD ({len(request.staged)} staged). "
        f"New staged files in this group will be removed. {extra}<br><br>"
        "Undo restores this group while its backup is in history and files are unchanged."
    )
    prompt.setInformativeText(
        "<b>Stash All</b> saves and clears the entire WIP "
        f"({_file_count(len(request.stash.status))}), "
        "including staged, unstaged and untracked files outside the selection. "
        "Ignored files stay in place."
        if request.stash else f"<b>Stash All unavailable.</b> {escape(request.stash_error)}"
    )
    stash = prompt.addButton("Stash All", QMessageBox.ButtonRole.ActionRole)
    stash.setObjectName("stashAllButton")
    stash.setEnabled(request.stash is not None)
    discard = QPushButton(
        "Discard All Tracked" if request.all_tracked else "Discard Selected", prompt,
    )
    discard.setObjectName("discardChangesButton")
    discard.setProperty("role", "danger")
    prompt.addButton(discard, QMessageBox.ButtonRole.DestructiveRole)
    prompt.setDefaultButton(QMessageBox.StandardButton.Cancel)
    prompt.setEscapeButton(QMessageBox.StandardButton.Cancel)
    prompt.exec()
    clicked = prompt.clickedButton()
    prompt.deleteLater()
    if clicked is stash:
        vm.stash_all(request)
    elif clicked is discard:
        vm.apply_discard(request)


# ---------------------------------------------------------------------------
# Trash icon — painted programmatically (no image resources)
# ---------------------------------------------------------------------------


def _trash_icon(theme: Theme, size: int = 14) -> QIcon:
    """Paint a simple trash-can icon onto a QPixmap and return a QIcon."""
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)

    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    w, h = size, size
    margin = 2
    lid_y = margin
    lid_h = max(2, h // 8)
    lid_w = w - margin * 2

    body_y = lid_y + lid_h + 1
    body_h = h - body_y - margin
    body_w = max(4, w - margin * 2 - 2)

    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(theme.discard.text))

    body_x = (w - body_w) // 2
    painter.drawRoundedRect(QRect(body_x, body_y, body_w, body_h), 1, 1)

    lid_x = (w - lid_w) // 2
    painter.drawRoundedRect(QRect(lid_x, lid_y, lid_w, lid_h), 1, 1)

    handle_x = w // 2 - lid_w // 4
    handle_y = 0
    handle_w = lid_w // 2
    handle_h = max(2, lid_y + 1)
    painter.drawRect(QRect(handle_x, handle_y, handle_w, handle_h))

    # vertical lines inside the body
    painter.setPen(QColor(theme.discard.bg if theme.name == "light" else "#505050"))
    line_margin = 3
    for lx in (body_x + line_margin, body_x + body_w // 2, body_x + body_w - line_margin - 1):
        painter.drawLine(lx, body_y + 2, lx, body_y + body_h - 2)

    painter.end()
    return QIcon(pix)


# ---------------------------------------------------------------------------
# Commit panel
# ---------------------------------------------------------------------------


class _DescriptionWidget(QPlainTextEdit):
    """Start with a compact draft, but allow a taller editor on demand."""

    def sizeHint(self) -> QSize:  # noqa: N802
        hint = super().sizeHint()
        hint.setHeight(56)
        return hint

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        hint = super().minimumSizeHint()
        hint.setHeight(self.minimumHeight())
        return hint


class CommitPanel(QWidget):
    """WIP / commit-input view bound to :class:`MainViewModel`."""

    def __init__(self, view_model: MainViewModel, parent=None) -> None:
        super().__init__(parent)
        self._main_vm = view_model
        self._main_vm.deletion_requested.connect(self._confirm_deletion)
        self._vm: CommitPanelViewModel = view_model.commit_panel_view_model()

        self._build_ui()
        self._wire_signals()
        self._refresh_all()
        watch_theme(self._apply_theme)

    def set_commit_shortcut(self, sequence: QKeySequence) -> None:
        self._commit_shortcut.setKey(sequence)
        self._commit_button.set_sequence(sequence)

    def _apply_theme(self, theme: Theme) -> None:
        self._discard_action.setIcon(_trash_icon(theme))
        self._history.setIcon(toolbar_icon("history", color=theme.text_dim))
        self._more.setIcon(toolbar_icon("more", color=theme.text_dim))
        self._unstaged_header.apply_theme(theme, "plus")
        self._staged_header.apply_theme(theme, "minus")
        self._commit_button.setIcon(toolbar_icon("commit", color=theme.text_on_accent))
        set_chevron(self._toggle_description)
        self._refresh_line_stats()
        self._refresh_commit_button()
        if not self._generation_timer.isActive():
            self._generate_action.setIcon(toolbar_icon("sparkles", color=theme.stash_text))

    def _build_ui(self) -> None:
        self.setObjectName("changesPanel")
        # A newly shown splitter pane can be zero-width until its first layout pass.
        self.setMinimumWidth(200)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(self._build_header())

        self._unstaged_header = ChangeHeaderWidget("Unstaged", "Stage", self)
        self._staged_header = ChangeHeaderWidget("Staged", "Unstage", self)
        self._stage_all_button = self._unstaged_header.action
        self._unstage_all_button = self._staged_header.action
        self._unstaged_line_stats = self._unstaged_header.stats
        self._staged_line_stats = self._staged_header.stats
        self._stage_all_button.clicked.connect(self._on_stage_all_clicked)
        self._unstage_all_button.clicked.connect(self._on_unstage_all_clicked)

        self._unstaged_list = FileListView(
            staged=False, parent=self, can_stop_tracking=self._main_vm.can_stop_tracking,
        )
        self._staged_list = FileListView(
            staged=True, parent=self, can_stop_tracking=self._main_vm.can_stop_tracking,
        )
        self._unstaged_list.clicked.connect(self._on_unstaged_index_clicked)
        self._staged_list.clicked.connect(self._on_staged_index_clicked)
        self._unstaged_list.stage_file_requested.connect(self._on_stage_file)
        self._staged_list.stage_file_requested.connect(self._on_unstage_file)
        self._unstaged_list.context_action_requested.connect(self._on_unstaged_context_action)
        self._staged_list.context_action_requested.connect(self._on_staged_context_action)

        # Changing the draft height must not overwrite the split between the lists.
        self._files_splitter = PanelSplitterWidget()
        self._files_splitter.addWidget(self._unstaged_header.with_list(self._unstaged_list))
        staged = self._staged_header.with_list(self._staged_list)
        self._spacer = QWidget()
        self._spacer.hide()
        staged.layout().addWidget(self._spacer, 1)
        self._files_splitter.addWidget(staged)
        self._unstaged_header.expander.toggled.connect(self._sync_lists)
        self._staged_header.expander.toggled.connect(self._sync_lists)

        self._splitter = PanelSplitterWidget()
        self._splitter.addWidget(self._files_splitter)
        self._commit_container = self._build_editor()
        self._splitter.addWidget(self._commit_container)
        self._splitter.setStretchFactor(0, 1)
        outer.addWidget(self._splitter, 1)
        self._commit_shortcut = QShortcut(self._commit_container)
        self._commit_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._commit_shortcut.setAutoRepeat(False)
        self._commit_shortcut.activated.connect(self._commit_button.click)
        self._apply_theme(current_theme())

    def _sync_lists(self) -> None:
        unstaged = self._unstaged_header.expander.isChecked()
        staged = self._staged_header.expander.isChecked()
        self._files_splitter.handle(1).setEnabled(unstaged and staged)
        self._spacer.setVisible(not (unstaged or staged))

    def _build_header(self) -> QWidget:
        self._history = panel_button("View latest commit")
        self._history.clicked.connect(self._open_head)
        self._more = panel_button("More actions")
        menu = QMenu(self._more)
        menu.setToolTipsVisible(True)
        self._discard_action = menu.addAction("Discard All Tracked")
        self._discard_action.triggered.connect(self._on_discard_all_clicked)
        self._more.setMenu(menu)
        self._more.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._bar = CommitBarWidget("Changes", self._history, self._more)
        self._branch = self._bar.branch
        self._main_vm.branch_panel_view_model().references_changed.connect(self._refresh_branch)
        self._main_vm.busy_changed.connect(self._refresh_branch)
        self._refresh_branch()
        return self._bar

    def _refresh_branch(self) -> None:
        branches = self._main_vm.branch_panel_view_model()
        name = branches.current_branch_name() or ""
        if name == "HEAD" and branches.head_sha:
            name = f"HEAD · {branches.head_sha[:8]}"
        self._bar.set_branch(name)
        self._history.setEnabled(bool(branches.head_sha) and not self._main_vm.is_busy())

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._fit_options()

    def _fit_options(self) -> None:
        # Leave room for the published warning and keep hook settings reachable.
        target = self._vm.amend_preview
        caption = "Amend last commit"
        if target is not None:
            caption = f"Amend {target.sha[:8]}"
            if target.published:
                caption += "  ·  Published"
                if self._amend.fontMetrics().horizontalAdvance(caption) + 82 > self.width():
                    caption = "Amend · Published"
        self._amend.setText(caption)
        style = Qt.ToolButtonStyle
        width = self._hooks.fontMetrics().horizontalAdvance(self._hooks.text()) + 40
        compact = self.width() < self._amend.sizeHint().width() + width + 24
        desired = style.ToolButtonIconOnly if compact else style.ToolButtonTextBesideIcon
        if self._hooks.toolButtonStyle() != desired:
            self._hooks.setToolButtonStyle(desired)

    def _open_head(self) -> None:
        sha = self._main_vm.branch_panel_view_model().head_sha
        if sha and not self._main_vm.is_busy():
            self._main_vm.set_selected_commit(sha)

    def _build_editor(self) -> QWidget:
        container = QWidget(self)
        container.setObjectName("commit-block")
        layout = QVBoxLayout(container)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetMinAndMaxSize)
        # Leave room for both wrapped change headers in a 650 px window.
        layout.setContentsMargins(12, 6, 12, 6)
        layout.setSpacing(0)
        editor = QWidget()
        editor.setObjectName("commitEditor")
        fields = QVBoxLayout(editor)
        fields.setSizeConstraint(QLayout.SizeConstraint.SetMinAndMaxSize)
        fields.setContentsMargins(1, 1, 1, 1)
        fields.setSpacing(0)
        summary_row = QHBoxLayout()
        summary_row.setContentsMargins(4, 3, 4, 3)
        summary_row.setSpacing(2)
        self._summary = QLineEdit()
        self._summary.setPlaceholderText("Commit summary")
        self._summary.setAccessibleName("Commit summary")
        self._summary.setClearButtonEnabled(True)
        self._generate_action = QAction("Generate commit message with AI", self)
        self._generate_action.setToolTip("Generate summary and description from staged changes")
        self._generate_action.triggered.connect(self._main_vm.generate_commit_message)
        self._generate = panel_button(self._generate_action.text())
        self._generate.setDefaultAction(self._generate_action)
        self._generation_timer = spinner_timer(self, self._animate_generation)
        self._generation_status = QLabel()
        self._generation_status.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed,
        )
        self._generation_status.setWordWrap(True)
        self._generation_status.setTextFormat(Qt.TextFormat.PlainText)
        self._generation_status.hide()

        self._toggle_description = panel_button("Hide description")
        self._toggle_description.setCheckable(True)
        self._toggle_description.setChecked(True)
        self._toggle_description.toggled.connect(self._set_description_visible)
        summary_row.addWidget(self._summary, 1)
        summary_row.addWidget(self._generate)
        summary_row.addWidget(self._toggle_description)
        fields.addLayout(summary_row)
        self._description = _DescriptionWidget()
        self._description.setPlaceholderText("Description")
        self._description.setAccessibleName("Description")
        self._description.setTabChangesFocus(True)
        self._description.setMinimumHeight(self._description.fontMetrics().lineSpacing() + 12)
        fields.addWidget(self._description)
        layout.addWidget(editor)
        layout.addWidget(self._generation_status)

        options = QHBoxLayout()
        options.setContentsMargins(0, 4, 0, 4)
        self._amend = QCheckBox("Amend last commit")
        self._amend.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._amend.setToolTip(
            "Edit the latest commit and include staged changes. Your ordinary draft is kept.",
        )
        self._amend.clicked.connect(self._vm.set_amend_mode)
        self._hooks = panel_button("Configure Git hooks for commit and amend", text="Hooks off")
        self._hooks.setObjectName("commitHooks")
        self._hooks.clicked.connect(lambda: self._main_vm.commit_hooks.settings_requested.emit())
        options.addWidget(self._amend, 1)
        options.addWidget(self._hooks)
        layout.addLayout(options)
        self._commit_button = CommitButtonWidget(container)
        self._commit_button.clicked.connect(self._on_commit_clicked)
        layout.addWidget(self._commit_button)
        return container

    def _set_description_visible(self, visible: bool) -> None:
        self._description.setVisible(visible)
        self._splitter.handle(1).setEnabled(visible)
        # A non-stretching pane keeps its last dragged height even when collapsed.
        self._splitter.setStretchFactor(1, 0 if visible else 1)
        label = "Hide description" if visible else "Show description"
        self._toggle_description.setToolTip(label)
        self._toggle_description.setAccessibleName(label)
        set_chevron(self._toggle_description)

    def _wire_signals(self) -> None:
        self._summary.textChanged.connect(self._on_summary_changed)
        self._description.textChanged.connect(self._on_description_changed)
        self._vm.file_changes_changed.connect(self._refresh_file_lists)
        self._vm.line_stats_changed.connect(self._refresh_line_stats)
        self._vm.commit_summary_changed.connect(self._on_summary_from_vm)
        self._vm.commit_description_changed.connect(self._on_description_from_vm)
        self._vm.commit_message_changed.connect(self._refresh_commit_button)
        self._vm.generation_busy_changed.connect(self._on_generation_busy)
        self._vm.generation_status_changed.connect(self._show_generation_status)
        self._vm.amend_changed.connect(self._refresh_commit_button)
        self._vm.amend_loading_changed.connect(self._refresh_commit_button)
        self._vm.amend_confirmation_requested.connect(self._confirm_amend)
        self._main_vm.busy_changed.connect(self._refresh_commit_button)
        self._main_vm.commit_hooks.changed.connect(self._refresh_commit_button)
        self._main_vm.commit_hooks.settings_changed.connect(self._refresh_commit_button)
        self._main_vm.busy_changed.connect(self._on_selection_changed)
        self._main_vm.diff_preferences.wip_filtered_changed.connect(self._on_selection_changed)
        self._vm.selected_file_changed.connect(self._on_selected_file_changed)

        # Track multi-selection changes for the counter badge.
        unstaged_sel = self._unstaged_list.selectionModel()
        staged_sel = self._staged_list.selectionModel()
        if unstaged_sel is not None:
            unstaged_sel.selectionChanged.connect(self._on_selection_changed)
        if staged_sel is not None:
            staged_sel.selectionChanged.connect(self._on_selection_changed)

        # Batch context actions.
        self._unstaged_list.batch_context_action_requested.connect(
            self._on_unstaged_batch_context_action,
        )
        self._staged_list.batch_context_action_requested.connect(
            self._on_staged_batch_context_action,
        )

        # Selection model cleared after repopulate.
        self._unstaged_list.model().modelReset.connect(self._on_selection_changed)
        self._staged_list.model().modelReset.connect(self._on_selection_changed)

    # ----- VM -> UI ---------------------------------------------------

    def _on_generation_busy(self, busy: bool) -> None:
        if busy:
            self._generation_timer.start()
            self._animate_generation()
        else:
            self._generation_timer.stop()
            icon = toolbar_icon("sparkles", color=current_theme().stash_text)
            self._generate_action.setIcon(icon)
        self._refresh_commit_button()

    def _animate_generation(self) -> None:
        if self._generate.isVisible():
            self._generate_action.setIcon(spinner_icon(spinner_angle()))

    def _show_generation_status(self, text: str) -> None:
        self._generation_status.setText(text)
        self._generation_status.setVisible(bool(text))

    def _refresh_all(self) -> None:
        """Populate every section from the current VM state."""
        self._refresh_file_lists()
        self._refresh_line_stats()
        self._refresh_commit_button()

    def _refresh_line_stats(self) -> None:
        stats = self._vm.line_stats
        unstaged = stats.unstaged_by_path if stats else {}
        staged = stats.staged_by_path if stats else {}
        digits = line_column_digits(chain(unstaged.values(), staged.values()))
        self._unstaged_list.set_line_stats(unstaged, digits)
        self._staged_list.set_line_stats(staged, digits)
        self._unstaged_header.set_totals(stats.unstaged if stats else None)
        self._staged_header.set_totals(stats.staged if stats else None)

    def _refresh_file_lists(self) -> None:
        """Rebuild the Unstaged / Staged lists from the VM."""
        unstaged = self._vm.unstaged_files()
        staged = self._vm.staged_files_detailed()

        self._unstaged_list.populate(unstaged)
        self._staged_list.populate(staged)

        self._unstaged_header.set_count(len(unstaged))
        self._staged_header.set_count(len(staged))
        self._highlight_selected_file()
        self._on_selection_changed()
        self._refresh_commit_button()

    def _on_summary_changed(self, text: str) -> None:
        self._vm.set_commit_summary(text)
        self._refresh_commit_button()

    def _on_description_changed(self) -> None:
        self._vm.set_commit_description(self._description.toPlainText())
        self._refresh_commit_button()

    def _on_summary_from_vm(self, text: str) -> None:
        if self._summary.text() == text:
            return
        self._summary.blockSignals(True)
        try:
            self._summary.setText(text)
        finally:
            self._summary.blockSignals(False)

    def _on_description_from_vm(self, text: str) -> None:
        if self._description.toPlainText() == text:
            return
        if text:
            self._toggle_description.setChecked(True)
        self._description.blockSignals(True)
        try:
            self._description.setPlainText(text)
        finally:
            self._description.blockSignals(False)

    # ----- UI -> VM ---------------------------------------------------

    def _on_discard_all_clicked(self) -> None:
        selected = (
            self._unstaged_list.selected_paths()
            + self._staged_list.selected_paths()
        )
        confirm_discard(self, self._main_vm, selected or None)

    def _on_stage_all_clicked(self) -> None:
        paths = self._unstaged_list.selected_paths()
        if len(paths) >= 2:
            self._main_vm.stage_files(paths, True)
        else:
            self._main_vm.stage_all_unstaged()

    def _on_stage_file(self, path: str) -> None:
        self._main_vm.stage_file(path)

    def _on_unstage_file(self, path: str) -> None:
        self._main_vm.unstage_file(path)

    def _on_unstaged_index_clicked(self, index: QModelIndex) -> None:
        change = index.data(FileChangeRole) if index.isValid() else None
        if change is None:
            return
        path = change.path
        modifiers = QApplication.keyboardModifiers()
        if modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier):
            return
        current = self._vm.selected_file()
        if current == path and not self._vm.selected_file_is_staged():
            if self._vm.select_file(None):
                self._unstaged_list.clearSelection()
                self._staged_list.clearSelection()
        else:
            self._vm.select_file(path)
        self._highlight_selected_file()

    def _on_staged_index_clicked(self, index: QModelIndex) -> None:
        change = index.data(FileChangeRole) if index.isValid() else None
        if change is None:
            return
        path = change.path
        modifiers = QApplication.keyboardModifiers()
        if modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier):
            return
        current = self._vm.selected_file()
        if current == path and self._vm.selected_file_is_staged():
            if self._vm.select_file(None):
                self._unstaged_list.clearSelection()
                self._staged_list.clearSelection()
        else:
            self._vm.select_file(path, staged=True)
        self._highlight_selected_file()

    def _on_unstage_all_clicked(self) -> None:
        paths = self._staged_list.selected_paths()
        if len(paths) >= 2:
            self._main_vm.stage_files(paths, False)
        else:
            self._main_vm.unstage_all_staged()

    # ----- selection badge / multi-selection --------------------------

    def _on_selection_changed(self) -> None:
        """Update button labels when multi-selection changes."""
        exact = not self._main_vm.diff_preferences.wip_filtered and not self._main_vm.is_busy()
        hint = "Wait for the current operation." if self._main_vm.is_busy() else _FILTERED_HINT
        self._unstaged_list.set_staging_enabled(exact)
        self._staged_list.set_staging_enabled(exact)
        self._stage_all_button.setEnabled(exact and self._unstaged_list.count() > 0)
        self._unstage_all_button.setEnabled(exact and self._staged_list.count() > 0)
        unstaged_selected = self._unstaged_list.selected_paths()
        staged_selected = self._staged_list.selected_paths()
        total = len(set(unstaged_selected).union(staged_selected))
        for button, verb, count in (
            (self._stage_all_button, "Stage", len(unstaged_selected)),
            (self._unstage_all_button, "Unstage", len(staged_selected)),
        ):
            button.setText(f"{verb} {count}" if count >= 2 else f"{verb} all")
            label = f"{verb} {count} Selected Files" if count >= 2 else f"{verb} All Changes"
            button.setToolTip(label if exact else hint)
            button.setAccessibleName(label)
        self._discard_action.setText(
            f"Discard Selected ({total})" if total else "Discard All Tracked",
        )
        working = self._vm.unstaged_files()
        untracked = {item.path for item in working if item.status == FileStatus.UNTRACKED}
        self._discard_action.setToolTip("" if exact else hint)
        self._discard_action.setEnabled(exact and (
            bool(total or self._vm.staged_paths_set() - untracked)
            or any(item.status != FileStatus.UNTRACKED for item in working)
        ))

    # ----- context menu handlers --------------------------------------

    def _on_unstaged_context_action(self, action: str, path: str) -> None:
        if action == "history":
            self._main_vm.request_file_history(path)
        elif action == "repair":
            self._main_vm.repair_file_status([path])
        elif action == "stop_tracking":
            self._main_vm.stop_tracking_files([path])
        elif action == "stage":
            self._main_vm.stage_file(path)
        elif action == "discard":
            confirm_discard(self, self._main_vm, [path])
        elif action == "ignore":
            self._main_vm.ignore_pattern(path)
        elif action == "ignore_dir":
            parent_dir = _os.path.dirname(path.replace("\\", "/"))
            if parent_dir:
                self._main_vm.ignore_pattern(parent_dir + "/")
        elif action == "ignore_parent_dir":
            parts = path.replace("\\", "/").split("/")
            if len(parts) >= 3:
                self._main_vm.ignore_pattern("/".join(parts[:-2]) + "/")
        elif action == "ignore_ext":
            _, ext = _os.path.splitext(path)
            if ext:
                self._main_vm.ignore_pattern("*" + ext)
        elif action == "stash":
            self._main_vm.stash_single_file(path)
        elif action == "show":
            self._main_vm.show_in_folder(path)
        elif action == "copy":
            self._main_vm.copy_file_path(path)
        elif action == "copy_diff":
            self._main_vm.copy_file_diff(path, staged=False)
        elif action == "delete":
            self._main_vm.delete_file_from_disk(path)

    def _on_staged_context_action(self, action: str, path: str) -> None:
        if action == "history":
            self._main_vm.request_file_history(path)
        elif action == "stop_tracking":
            self._main_vm.stop_tracking_files([path])
        elif action == "unstage":
            self._main_vm.unstage_file(path)
        elif action == "discard":
            confirm_discard(self, self._main_vm, [path])
        elif action == "ignore":
            self._main_vm.ignore_pattern(path)
        elif action == "ignore_dir":
            parent_dir = _os.path.dirname(path.replace("\\", "/"))
            if parent_dir:
                self._main_vm.ignore_pattern(parent_dir + "/")
        elif action == "ignore_parent_dir":
            parts = path.replace("\\", "/").split("/")
            if len(parts) >= 3:
                self._main_vm.ignore_pattern("/".join(parts[:-2]) + "/")
        elif action == "ignore_ext":
            _, ext = _os.path.splitext(path)
            if ext:
                self._main_vm.ignore_pattern("*" + ext)
        elif action == "stash":
            self._main_vm.stash_single_file(path)
        elif action == "show":
            self._main_vm.show_in_folder(path)
        elif action == "copy":
            self._main_vm.copy_file_path(path)
        elif action == "copy_diff":
            self._main_vm.copy_file_diff(path, staged=True)
        elif action == "delete":
            self._main_vm.delete_file_from_disk(path)

    def _confirm_deletion(self, request: tuple) -> None:
        _, selection = request
        names = "<br>".join(escape(entry.path) for entry in selection.files)
        answer = QMessageBox.question(
            self, "Delete files from disk",
            f"<b>{escape(str(selection.root))}</b><br><br>"
            f"Delete {_file_count(len(selection.files))} permanently?<br>{names}<br><br>"
            "This cannot be undone. The Git index will not change.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._main_vm.delete_files_from_disk(request)

    def _on_unstaged_batch_context_action(self, action: str, paths: list[str]) -> None:
        if action == "stage":
            self._main_vm.stage_files(paths, True)
            return
        if action == "delete":
            self._main_vm.request_delete_files(paths)
            return
        if action == "discard":
            confirm_discard(self, self._main_vm, paths)
            return
        if action == "repair":
            self._main_vm.repair_file_status(paths)
            return
        if action == "stop_tracking":
            self._main_vm.stop_tracking_files(paths)
            return
        if action == "copy_diff":
            self._main_vm.copy_files_diff(paths, staged=False)
            return
        for path in paths:
            self._on_unstaged_context_action(action, path)

    def _on_staged_batch_context_action(self, action: str, paths: list[str]) -> None:
        if action == "unstage":
            self._main_vm.stage_files(paths, False)
            return
        if action == "delete":
            self._main_vm.request_delete_files(paths)
            return
        if action == "discard":
            confirm_discard(self, self._main_vm, paths)
            return
        if action == "stop_tracking":
            self._main_vm.stop_tracking_files(paths)
            return
        if action == "copy_diff":
            self._main_vm.copy_files_diff(paths, staged=True)
            return
        for path in paths:
            self._on_staged_context_action(action, path)

    def _on_selected_file_changed(self, path: str | None) -> None:
        self._highlight_selected_file()

    def _highlight_selected_file(self) -> None:
        selected = self._vm.selected_file()
        selected_view = (
            self._staged_list
            if self._vm.selected_file_is_staged()
            else self._unstaged_list
        )
        for list_view in (self._unstaged_list, self._staged_list):
            sel_model = list_view.selectionModel()
            if sel_model is None:
                continue
            sel_model.clearSelection()
            if selected is not None and list_view is selected_view:
                model = list_view.model()
                for row in range(model.rowCount()):
                    change = model.change_at(row)
                    if change is not None and change.path == selected:
                        idx = model.index(row, 0)
                        sel_model.select(
                            idx,
                            QItemSelectionModel.SelectionFlag.Select,
                        )
                        break

    def _on_commit_clicked(self) -> None:
        if self._vm.amend_preview is not None:
            self._vm.prepare_amend()
            return
        message = self._vm.combined_commit_message()
        if not message.strip():
            return
        if not self._vm.staged_files():
            return
        self._main_vm.commit_changes(message)

    def _confirm_amend(self, request: AmendRequest) -> None:
        if not self.isVisible() or self._main_vm.is_busy():
            return
        dialog = AmendDialog(request, self, hooks=self._main_vm.commit_hooks.enabled)
        if dialog.exec() == AmendDialog.DialogCode.Accepted:
            self._main_vm.amend_commit(request)
        dialog.deleteLater()

    def _refresh_commit_button(self) -> None:
        staged_count = len(self._vm.staged_files())
        has_input = self._vm.has_commit_input()
        target = self._vm.amend_preview
        hooks = self._main_vm.commit_hooks
        busy = self._main_vm.is_busy() or self._vm.amend_loading or hooks.active
        self._hooks.setText("Hooks on" if hooks.enabled else "Hooks off")
        theme = current_theme()
        color = theme.success if hooks.enabled else theme.text_dim
        self._hooks.setIcon(toolbar_icon("hooks", color=color))
        self._hooks.setEnabled(not busy and hooks.workdir is not None)
        self._staged_list.setDisabled(hooks.active)
        self._unstaged_list.setDisabled(hooks.active)
        self._amend.setChecked(target is not None or self._vm.amend_loading)
        self._amend.setEnabled(
            self._main_vm.branch_panel_view_model().is_open
            and not busy and not self._vm.is_generating,
        )
        self._summary.setReadOnly(
            self._vm.amend_loading or hooks.active or (busy and target is not None),
        )
        self._description.setReadOnly(self._summary.isReadOnly())
        self._fit_options()
        label = f"Commit {_file_count(staged_count)}"
        if self._vm.amend_loading:
            label = "Reading commit and index…"
        elif target is not None:
            detail = f"{staged_count} staged" if staged_count else "message only"
            label = f"Review amend · {detail}…"
        self._commit_button.set_caption(label)
        allowed = staged_count > 0 if target is None else not self._vm.is_generating
        self._commit_button.setEnabled(has_input and allowed and not busy)
        self._generate_action.setEnabled(
            staged_count > 0 and not self._vm.is_generating and not busy,
        )


# ---------------------------------------------------------------------------
# File list view — thin QListView wrapper
# ---------------------------------------------------------------------------


class FileListView(QListView):
    """Thin wrapper around ``QListView`` that owns the model and delegate.

    Replaces the old ``FileListWidget`` (``QListWidget`` + per-row
    ``QWidget``) with a pure data model and ``QPainter``-based delegate.
    Only visible rows are rendered, making it fast even with 28 000 files.

    Provides a right-click context menu with actions forwarded through
    :attr:`context_action_requested`.

    After the cursor rests on a row for :data:`TOOLTIP_DELAY_MS`
    milliseconds, the row's status-badge tooltip (``Qt::ToolTipRole``
    payload from :class:`FileListModel`) is shown next to the cursor.
    Qt's built-in style-driven tooltip mechanism is suppressed so the
    delay is the same on every platform and never fires while the
    user is just gliding the mouse past the row.
    """

    TOOLTIP_DELAY_MS = 1000

    stage_file_requested = Signal(str)
    """A left press and release on the same painted action."""

    context_action_requested = Signal(str, str)
    """Emitted with ``(action, path)`` when a context-menu item is chosen."""

    batch_context_action_requested = Signal(str, list)
    """Emitted with ``(action, [path, ...])`` for multi-file context-menu actions."""

    def __init__(
        self, *, staged: bool, parent=None,
        can_stop_tracking: Callable[[list[str]], bool] | None = None,
    ) -> None:
        super().__init__(parent)
        self._staged = staged
        self._can_stop_tracking = can_stop_tracking
        self._model = FileListModel(self)
        self._delegate = FileListDelegate(staged, self)
        self.setModel(self._model)
        self.setItemDelegate(self._delegate)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setMouseTracking(True)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setUniformItemSizes(True)
        # Show at least one full row. Extra files remain reachable by scrolling.
        self.setMinimumHeight(FileListDelegate.ROW_HEIGHT)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QListView.Shape.NoFrame)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._on_context_menu)
        self.viewport().setAutoFillBackground(False)
        self.viewport().setMouseTracking(True)

        self._tooltip_timer = QTimer(self)
        self._tooltip_timer.setSingleShot(True)
        self._tooltip_timer.setInterval(self.TOOLTIP_DELAY_MS)
        self._tooltip_timer.timeout.connect(self._on_tooltip_timer)
        self._tooltip_index = QModelIndex()
        self._tooltip_pos = QPoint()
        self.verticalScrollBar().valueChanged.connect(self._reset_feedback)
        self._model.modelAboutToBeReset.connect(self._reset_feedback)

    # -- public API -------------------------------------------------------

    def populate(self, changes: list[FileChange]) -> None:
        """Replace all rows with the supplied *changes*."""
        self._model.set_changes(changes)

    def set_line_stats(
        self, by_path: dict[str, tuple[int, int] | None], digits: tuple[int, int],
    ) -> None:
        self._delegate.set_column_digits(digits)
        self._model.set_line_stats(by_path)

    def set_staging_enabled(self, enabled: bool) -> None:
        if enabled != self._delegate.staging_enabled:
            self._delegate.staging_enabled = enabled
            self._reset_feedback()
            self.viewport().update()

    def count(self) -> int:
        return self._model.count()

    def model(self) -> FileListModel:
        return self._model

    def selected_paths(self) -> list[str]:
        """Return list of file paths currently selected in this view."""
        paths: list[str] = []
        sel_model = self.selectionModel()
        if sel_model is None:
            return paths
        for idx in sel_model.selectedIndexes():
            change = idx.data(FileChangeRole)
            if change is not None:
                paths.append(change.path)
        return paths

    # -- context menu -----------------------------------------------------

    def _on_context_menu(self, position: QPoint) -> None:
        index = self.indexAt(position)
        if not index.isValid():
            return

        # Determine which files are selected for the context action.
        selected = self.selected_paths()
        if not selected:
            return

        # If clicked item is not part of the current selection, isolate it.
        clicked_change = index.data(FileChangeRole)
        if clicked_change is None:
            return
        if clicked_change.path not in selected:
            self.selectionModel().clearSelection()
            self.selectionModel().select(
                index, QItemSelectionModel.SelectionFlag.Select,
            )
            selected = [clicked_change.path]

        menu = self._build_context_menu(selected)
        if menu is None:
            return
        try:
            menu.exec(self.viewport().mapToGlobal(position))
        finally:
            menu.deleteLater()

    def _add_stop_tracking_action(self, menu: QMenu, selected: list[str]) -> None:
        if self._can_stop_tracking is None or not self._can_stop_tracking(selected):
            return
        paths = list(selected)
        label = (
            "Stop Tracking (Keep Local File)" if len(paths) == 1
            else f"Stop Tracking {len(paths)} Files (Keep Local Files)"
        )
        action = menu.addAction(label)
        menu.setToolTipsVisible(True)
        action.setToolTip(
            "These files match ignore rules but are already tracked. "
            "Keep them on disk and stage their removal from Git, then commit the removal.",
        )
        if len(paths) == 1:
            action.triggered.connect(
                lambda checked=False: self.context_action_requested.emit("stop_tracking", paths[0]),
            )
        else:
            action.triggered.connect(
                lambda checked=False: self.batch_context_action_requested.emit(
                    "stop_tracking", paths,
                ),
            )

    def _add_repair_action(self, menu: QMenu, selected: list[str]) -> None:
        if self._staged:
            return
        paths = list(selected)
        action = menu.addAction(
            "Repair File Status" if len(paths) == 1 else f"Repair Status of {len(paths)} Files",
        )
        menu.setToolTipsVisible(True)
        action.setToolTip(
            "Clear a false modified status when the file has no actual changes. "
            "Keeps file contents and staged changes; refuses real unstaged changes.",
        )
        action.triggered.connect(
            lambda checked=False: self.batch_context_action_requested.emit("repair", paths),
        )

    def _build_context_menu(self, selected: list[str]) -> QMenu | None:
        """Build (but do not exec) the right-click menu for *selected*.

        Returns ``None`` if the selection is empty. Exposed for tests:
        splitting menu construction from ``QMenu.exec()`` lets the test
        suite inspect the actions synchronously without a modal
        dialog.
        """
        if not selected:
            return None

        is_multi = len(selected) > 1

        menu = QMenu(self)

        def _emit(action: str, p: str) -> None:
            self.context_action_requested.emit(action, p)

        def exact_only(action) -> None:
            if not self._delegate.staging_enabled:
                action.setEnabled(False)
                action.setToolTip(_FILTERED_HINT)
                menu.setToolTipsVisible(True)

        if is_multi:
            n = len(selected)
            staged_action = "Unstage" if self._staged else "Stage"
            act = menu.addAction(f"{staged_action} {n} Files")
            exact_only(act)
            act.triggered.connect(
                lambda checked=False, paths=selected: self.batch_context_action_requested.emit(
                    "unstage" if self._staged else "stage", paths,
                ),
            )

            self._add_repair_action(menu, selected)
            act = menu.addAction(f"Discard {n} Files")
            exact_only(act)
            act.triggered.connect(
                lambda checked=False, paths=selected: self.batch_context_action_requested.emit(
                    "discard", paths,
                ),
            )

            act = menu.addAction(f"Ignore {n} Files")
            act.triggered.connect(
                lambda checked=False, paths=selected: self.batch_context_action_requested.emit(
                    "ignore", paths,
                ),
            )

            self._add_stop_tracking_action(menu, selected)

            act = menu.addAction(f"Delete {n} Files")
            act.triggered.connect(
                lambda checked=False, paths=selected: self.batch_context_action_requested.emit(
                    "delete", paths,
                ),
            )

            act = menu.addAction(f"Stash {n} Files")
            act.triggered.connect(
                lambda checked=False, paths=selected: self.batch_context_action_requested.emit(
                    "stash", paths,
                ),
            )

            act = menu.addAction(f"Copy Diff ({n} Files)")
            act.triggered.connect(
                lambda checked=False, paths=selected: self.batch_context_action_requested.emit(
                    "copy_diff", paths,
                ),
            )
        else:
            path = selected[0]

            history_action = menu.addAction("File History / Blame")
            history_action.triggered.connect(
                lambda checked=False, p=path: _emit("history", p),
            )

            if self._staged:
                stage_action = menu.addAction("Unstage")
                stage_action.triggered.connect(
                    lambda checked=False, p=path: _emit("unstage", p),
                )
            else:
                stage_action = menu.addAction("Stage")
                stage_action.triggered.connect(
                    lambda checked=False, p=path: _emit("stage", p),
                )

            self._add_repair_action(menu, selected)
            exact_only(stage_action)
            discard_action = menu.addAction("Discard Changes")
            exact_only(discard_action)
            discard_action.triggered.connect(
                lambda checked=False, p=path: _emit("discard", p),
            )

            # --- Ignore submenu ---
            ignore_menu = menu.addMenu("Ignore")

            ignore_file = ignore_menu.addAction(f"Ignore this file ({path})")
            ignore_file.triggered.connect(
                lambda checked=False, p=path: _emit("ignore", p),
            )

            normalized = path.replace("\\", "/")
            parts = normalized.split("/")

            if len(parts) >= 2:
                parent_dir = "/".join(parts[:-1]) + "/"
                ignore_parent = ignore_menu.addAction(f"Ignore /{parent_dir}")
                ignore_parent.triggered.connect(
                    lambda checked=False, p=path: _emit("ignore_dir", p),
                )

            if len(parts) >= 3:
                grandparent_dir = "/".join(parts[:-2]) + "/"
                ignore_grandparent = ignore_menu.addAction(f"Ignore /{grandparent_dir}")
                ignore_grandparent.triggered.connect(
                    lambda checked=False, p=path: _emit("ignore_parent_dir", p),
                )

            _, ext = _os.path.splitext(path)
            if ext:
                ignore_ext = ignore_menu.addAction(f"Ignore *{ext}")
                ignore_ext.triggered.connect(
                    lambda checked=False, p=path: _emit("ignore_ext", p),
                )

            self._add_stop_tracking_action(menu, selected)

            menu.addSeparator()

            stash_action = menu.addAction("Stash File")
            stash_action.triggered.connect(
                lambda checked=False, p=path: _emit("stash", p),
            )

            menu.addSeparator()

            show_action = menu.addAction("Show in Folder")
            show_action.triggered.connect(
                lambda checked=False, p=path: _emit("show", p),
            )

            copy_action = menu.addAction("Copy File Path")
            copy_action.triggered.connect(
                lambda checked=False, p=path: _emit("copy", p),
            )

            copy_diff_action = menu.addAction("Copy Diff")
            copy_diff_action.triggered.connect(
                lambda checked=False, p=path: _emit("copy_diff", p),
            )

            menu.addSeparator()

            delete_action = menu.addAction("Delete File")
            delete_action.triggered.connect(
                lambda checked=False, p=path: _emit("delete", p),
            )
        return menu

    # -- painted actions use the same bounds for painting and hit testing --

    def _over_button(self, index: QModelIndex, pos: QPoint) -> bool:
        return index.isValid() and self._delegate.button_rect(self.visualRect(index)).contains(pos)

    def _reset_feedback(self) -> None:
        self._delegate.reset_feedback()
        self._cancel_tooltip()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            index = self.indexAt(pos)
            if self._over_button(index, pos):
                self._cancel_tooltip()
                if self._delegate.staging_enabled:
                    self._delegate.set_pressed_row(index.row())
                return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        pressed = self._delegate.pressed_row
        if event.button() == Qt.MouseButton.LeftButton and pressed is not None:
            pos = event.position().toPoint()
            index = self.indexAt(pos)
            self._delegate.set_pressed_row(None)
            if index.row() == pressed and self._over_button(index, pos):
                self.stage_file_requested.emit(index.data(FileChangeRole).path)
            else:
                self._delegate.set_button_row(None)
            return
        super().mouseReleaseEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        pos = event.position().toPoint()
        index = self.indexAt(pos)
        pressed = self._delegate.pressed_row
        over = self._delegate.staging_enabled and self._over_button(index, pos)
        self._delegate.set_button_row(
            index.row() if over and pressed in (None, index.row()) else None,
        )
        if pressed is None:
            super().mouseMoveEvent(event)
            self._schedule_tooltip(index, pos)

    def leaveEvent(self, event) -> None:  # noqa: N802
        super().leaveEvent(event)
        self._delegate.set_button_row(None)
        self._cancel_tooltip()

    def viewportEvent(self, event) -> bool:  # noqa: N802
        """Suppress Qt's style-driven tooltip — we manage our own delay."""
        if event.type() == QEvent.Type.ToolTip:
            return True
        return super().viewportEvent(event)

    def event(self, event) -> bool:  # noqa: N802
        """Dismiss our manual tooltip on focus loss / window hide."""
        if event.type() in (
            QEvent.Type.WindowDeactivate,
            QEvent.Type.Hide,
            QEvent.Type.FocusOut,
        ):
            self._reset_feedback()
        return super().event(event)

    # -- tooltip helpers --------------------------------------------------

    def _schedule_tooltip(self, index: QModelIndex, pos: QPoint) -> None:
        """Only restart when the hovered row or action changes."""
        if not index.isValid():
            self._cancel_tooltip()
            return
        same_row = (
            self._tooltip_index.isValid()
            and self._tooltip_index.row() == index.row()
            and self._over_button(index, self._tooltip_pos) == self._over_button(index, pos)
        )
        if not same_row:
            self._cancel_tooltip()
            self._tooltip_index = QModelIndex(index)
            self._tooltip_timer.start()
        self._tooltip_pos = pos

    def _cancel_tooltip(self) -> None:
        if not self._tooltip_index.isValid():
            return
        self._tooltip_timer.stop()
        self._tooltip_index = QModelIndex()
        QToolTip.hideText()

    def _on_tooltip_timer(self) -> None:
        if not self._tooltip_index.isValid():
            return
        index = self._tooltip_index
        path = escape(index.data(FileChangeRole).path)
        if self._over_button(index, self._tooltip_pos):
            verb = "Unstage" if self._staged else "Stage"
            text = f"{verb} {path}" if self._delegate.staging_enabled else f"{verb} unavailable"
        else:
            text = f"{path}<br>{index.data(Qt.ItemDataRole.ToolTipRole)}"
            counts = index.data(FileLineStatsRole)
            if counts is not None:
                text += f" · {counts[0]} added, {counts[1]} removed"
        global_pos = self.viewport().mapToGlobal(self._tooltip_pos)
        QToolTip.showText(global_pos, f"<qt>{text}</qt>", self.viewport())


__all__ = ["CommitPanel", "FileListView"]
