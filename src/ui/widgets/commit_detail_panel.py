"""Right-panel commit-detail view: read-only summary for a selected commit.

Shown when the user clicks a real (non-WIP) commit in the graph.
The header identifies the revision and its attributed branch. The message
and expandable author details share a scrollable pane above the file list.
The list reuses the WIP delegate in read-only mode.

Clicking a file in the **Changed Files** list emits
:attr:`selected_file_changed` and :attr:`diff_ready` so the
:class:`MainWindow` can swap the graph for a diff view in place.
Clicking the same file again deselects it (toggle behaviour, mirroring
the WIP panel). **Shift** and **Ctrl** clicks build a multi-selection
for the right-click context menu (*Apply N stashed files* /
*Copy Diff of N files*) without disturbing the diff view — the
selection set is what gets acted on, while the last plain-clicked
file keeps driving the centre-column diff.

The widget is bound to :class:`MainViewModel`: commit details and
per-file diffs are requested via :meth:`MainViewModel.request_commit_detail`
/ :meth:`MainViewModel.request_commit_file_diff`, which serve results
asynchronously from a worker (or inline for a synchronous VM) so a
click on a commit never freezes the UI on a large repository.
"""
from __future__ import annotations

import html
from math import ceil

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QFontMetrics, QTextOption
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from src.core.models import BranchAttribution, CommitInfo, FileChange
from src.ui.icons import toolbar_icon
from src.ui.widgets.commit_controls import (
    ChangeHeaderWidget,
    CommitBarWidget,
    panel_button,
    set_chevron,
)
from src.ui.widgets.file_list_model import (
    STATUS_TOOLTIP,
    FileChangeRole,
    FileLineStatsRole,
    FileListDelegate,
    line_column_digits,
)
from src.utils.avatar import make_avatar_pixmap
from src.utils.image_preview import is_image_path
from src.utils.theme import Theme, current_theme, watch_theme
from src.viewmodels.main_viewmodel import MainViewModel

# When generating the "full document" variant of a diff we want
# enough context on either side of every change to span the entire
# file. ``2**31 - 1`` is the maximum value libgit2 will accept for
# ``context_lines`` and is large enough for any realistic file size.
_FULL_DOCUMENT_CONTEXT_LINES = 2**31 - 1

# Older file-list clients import this name directly.
_FILE_CHANGE_ROLE = FileChangeRole


class _CommitTextWidget(QTextEdit):
    """Selectable text that wraps even SHA-256 values and scrolls with the summary."""

    height_changed = Signal()

    def __init__(self, name: str) -> None:
        super().__init__()
        self.setObjectName(name)
        self.setReadOnly(True)
        self.setTabChangesFocus(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.document().setDocumentMargin(0)
        self.document().documentLayout().documentSizeChanged.connect(self._fit_height)

    def _fit_height(self, size) -> None:
        height = ceil(size.height())
        if height != self.minimumHeight():
            self.setFixedHeight(height)
            self.height_changed.emit()


class CommitDetailPanel(QWidget):
    """Read-only view of a single commit, bound to :class:`MainViewModel`."""

    selected_file_changed = Signal(object)
    """Emitted with the new selected path (or ``None``)."""

    diff_ready = Signal(str)
    """Emitted with the unified-diff text for the selected file."""

    diff_pair_ready = Signal(str, str)
    """Emitted with the (changes-only, full-document) diff pair.

    Mirrors the WIP-side signal so the :class:`MainWindow` can hand
    both variants to :class:`DiffViewWidget` at once. See
    :attr:`CommitPanelViewModel.diff_pair_ready` for the full
    contract."""

    error_occurred = Signal(str)

    def __init__(self, main_view_model: MainViewModel, parent=None) -> None:
        super().__init__(parent)
        self._main_vm = main_view_model
        self._selected_file: str | None = None
        self._current_sha: str | None = None
        self._manual_split = False
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.timeout.connect(self._fit_summary)
        # Inputs cached so ``request_full_document`` can re-request the
        # full-document variant lazily (R3.2 P4).
        self._current_diff_sha: str | None = None
        self._current_diff_path: str | None = None
        self._current_diff_changes_only: str = ""

        # The VM serves commit details / file diffs asynchronously;
        # results arrive here and are applied only when they still
        # match the commit / file the user is looking at.
        self._main_vm.commit_detail_ready.connect(self._on_commit_detail_ready)
        self._main_vm.commit_file_diff_ready.connect(self._on_commit_file_diff_ready)

        self._build_ui()
        self._render_empty()

    # ----- construction -----------------------------------------------

    def _build_ui(self) -> None:
        self.setObjectName("commitDetail")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setMinimumWidth(200)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self._copy_sha = panel_button("Copy full commit SHA", text="SHA")
        self._copy_sha.setObjectName("copyCommitSha")
        self._copy_sha.clicked.connect(self._copy_revision)
        self._bar = CommitBarWidget("Commit", self._copy_sha)
        layout.addWidget(self._bar)

        self._splitter = QSplitter(Qt.Orientation.Vertical)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.addWidget(self._build_summary())
        self._splitter.addWidget(self._build_files())
        self._splitter.splitterMoved.connect(self._remember_split)
        self._splitter.setStretchFactor(0, 0)
        self._splitter.setStretchFactor(1, 1)
        layout.addWidget(self._splitter, 1)
        self._apply_theme(current_theme())
        watch_theme(self._apply_theme)

    def _build_summary(self) -> QScrollArea:
        # Keep the header and file list reachable even for a long subject,
        # a merge with many parents, or an unusually narrow splitter.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setMinimumHeight(72)
        content = QWidget()
        content.setObjectName("commitSummary")
        top = QVBoxLayout(content)
        top.setContentsMargins(14, 12, 12, 6)
        top.setSpacing(6)
        self._message = _CommitTextWidget("commitSubject")
        self._body = _CommitTextWidget("commitBody")
        self._info = _CommitTextWidget("commitAuthor")
        for text in (self._message, self._body, self._info):
            text.height_changed.connect(self._fit_timer.start)
        top.addWidget(self._message)
        top.addWidget(self._body)
        top.addStretch(1)

        self._avatar_label = QLabel()
        self._avatar_size = 0
        self._avatar_seed = ""
        self._toggle_info = panel_button("Show commit details")
        self._toggle_info.setCheckable(True)
        self._toggle_info.toggled.connect(self._show_info)
        author = QHBoxLayout()
        author.setSpacing(8)
        author.addWidget(self._avatar_label, 0, Qt.AlignmentFlag.AlignTop)
        author.addWidget(self._info, 1, Qt.AlignmentFlag.AlignBottom)
        author.addWidget(self._toggle_info, 0, Qt.AlignmentFlag.AlignTop)
        top.addLayout(author)
        scroll.setWidget(content)
        self._summary_scroll = scroll
        return scroll

    def _build_files(self) -> QWidget:
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self._files_header = ChangeHeaderWidget("Changed files", None, container)
        self._files_header.expander.toggled.connect(self._toggle_files)
        self._expanded_sizes: list[int] = []
        layout.addWidget(self._files_header)
        self._files = QListWidget()
        self._files.setAccessibleName("Changed files")
        self._files.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self._files.setUniformItemSizes(True)
        self._files.setFrameShape(QFrame.Shape.NoFrame)
        self._files.setMouseTracking(True)
        self._files.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._files.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self._delegate = FileListDelegate(staged=None, parent=self._files)
        self._files.setItemDelegate(self._delegate)
        self._files.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._files.customContextMenuRequested.connect(self._on_file_context_menu)
        self._files.itemClicked.connect(
            lambda item: self._on_files_item_clicked(item, QApplication.keyboardModifiers()),
        )
        layout.addWidget(self._files, 1)
        return container

    def _apply_theme(self, theme: Theme) -> None:
        self._copy_sha.setIcon(toolbar_icon("copy", color=theme.link))
        set_chevron(self._toggle_info)
        self._files_header.apply_theme(theme)
        self._files.viewport().update()

    def _copy_revision(self) -> None:
        if self._displayed_sha:
            self._main_vm.copy_to_clipboard(self._displayed_sha)

    def _show_info(self, expanded: bool) -> None:
        label = "Hide commit details" if expanded else "Show commit details"
        self._toggle_info.setToolTip(label)
        self._toggle_info.setAccessibleName(label)
        set_chevron(self._toggle_info)
        self._info.setHtml(self._details if expanded else self._author)
        self._fit_timer.start()

    def _toggle_files(self, expanded: bool) -> None:
        if not expanded:
            self._expanded_sizes = self._splitter.sizes()
        self._files.setVisible(expanded)
        if expanded:
            self._splitter.setSizes(self._expanded_sizes)
            self._fit_timer.start()
        else:
            self._splitter.setSizes([self._splitter.height(), self._files_header.height()])

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._fit_timer.start()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._fit_timer.start()

    def _remember_split(self) -> None:
        if self._files_header.expander.isChecked():
            self._manual_split = True

    def _fit_summary(self) -> None:
        """Fit short messages after layout, leaving room for files until a manual drag."""
        if self._manual_split or not self._files.isVisible():
            return
        available = self._splitter.height() - self._splitter.handleWidth()
        preferred = self._summary_scroll.widget().layout().sizeHint().height()
        limit = available * 2 // 3 if self._toggle_info.isChecked() else available // 2
        height = min(max(90, preferred + 12), limit)
        self._splitter.setSizes([height, available - height])

    # ----- public API --------------------------------------------------

    def selected_file(self) -> str | None:
        """Return the path of the currently selected file, or ``None``."""
        return self._selected_file

    def select_file(self, path: str | None) -> None:
        """Set (or clear) the file whose diff should be displayed.

        Emits :attr:`selected_file_changed` and
        :attr:`diff_ready`. ``path=None`` clears both signals so the
        MainWindow switches back to the graph.
        """
        self._selected_file = path
        self._main_vm.cancel_commit_file_diff()
        self._current_diff_sha = None
        self._current_diff_path = None
        self._current_diff_changes_only = ""
        if path is None:
            self._files.clearSelection()
        else:
            self._highlight_selected_file()
        self.selected_file_changed.emit(path)
        if path is None or self._current_sha is None:
            self.diff_ready.emit("")
            self.diff_pair_ready.emit("", "")
            return
        if is_image_path(path):
            self.diff_ready.emit("")
            self.diff_pair_ready.emit("", "")
            self._main_vm.request_file_image(path, sha=self._current_sha)
            return
        self._main_vm.request_commit_file_diff(
            self._current_sha, path, context_lines=3,
        )

    def show_commit(self, sha: str) -> None:
        """Populate the panel for the commit at ``sha``.

        Any previously selected file is cleared: each commit has its
        own file list, and carrying the selection across would
        highlight a path that no longer exists in the new commit.
        """
        self._current_sha = sha
        self.select_file(None)

        if not self._main_vm.branch_panel_view_model().is_open:
            self._render_empty()
            return
        # The heavy reads (tree diff + branch attribution git calls)
        # run on a worker in production; ``_on_commit_detail_ready``
        # applies the result. With a synchronous VM (tests) the result
        # is delivered inline before this call returns.
        # Old rows must not be actionable with the new SHA while its worker runs.
        self._render_empty("Loading commit…")
        self._main_vm.request_commit_detail(sha)

    def _on_commit_detail_ready(self, sha: str, info: object, changes: list) -> None:
        """Apply the VM's commit-detail payload if it is still current."""
        if sha != self._current_sha:
            return
        if info is None:
            self._render_empty()
            return
        self._populate(info, changes)

    def clear(self) -> None:
        """Reset the panel to the empty state."""
        self._current_sha = None
        self.select_file(None)
        self._render_empty()

    # ----- rendering ---------------------------------------------------

    def _render_empty(self, message: str = "Select a commit") -> None:
        self._displayed_sha = ""
        self._copy_sha.hide()
        self._bar.title.setText("Commit")
        self._bar.set_branch("")
        self._message.setPlainText(message)
        self._body.clear()
        self._body.hide()
        self._author = self._details = ""
        self._info.clear()
        self._info.hide()
        self._fit_timer.start()
        self._toggle_info.hide()
        self._avatar_label.hide()
        self._avatar_label.clear()
        self._avatar_seed = ""
        self._files_header.set_count(0)
        self._files_header.set_totals((0, 0))
        self._files.clear()
        self._summary_scroll.verticalScrollBar().setValue(0)

    def _populate(self, info: CommitInfo, changes: list[FileChange]) -> None:
        subject, body = _split_message(info.message or "")
        branch = self._main_vm.branch_of_commit(info.sha)
        refs = self._main_vm.branch_panel_view_model()
        stash = any(item.sha == info.sha for item in refs.stash_list())
        self._bar.title.setText("Stash" if stash else "Commit")
        self._bar.set_branch(branch.name if branch else "", certain=not branch or branch.certain)
        self._displayed_sha = info.sha
        short = info.short_sha or info.sha[:7]
        self._copy_sha.setText(short)
        self._copy_sha.ensurePolished()
        self._copy_sha.setFixedWidth(self._copy_sha.fontMetrics().horizontalAdvance(short) + 32)
        self._copy_sha.setToolTip(f"Copy full SHA · {info.sha}")
        self._copy_sha.setVisible(bool(info.sha))

        self._message.setPlainText(subject or short)
        self._body.setPlainText(body)
        self._body.setVisible(bool(body))
        self._author = _author_summary(info)
        self._details = _format_info(info, branch)
        self._info.show()
        self._toggle_info.show()
        self._show_info(self._toggle_info.isChecked())
        self._set_avatar_for(info)
        self._summary_scroll.verticalScrollBar().setValue(0)

        self._files.clear()
        self._delegate.set_column_digits(line_column_digits(c.line_stats for c in changes))
        added = removed = 0
        for change in changes:
            self._append_change_item(change)
            if change.line_stats is not None:
                added += change.line_stats[0]
                removed += change.line_stats[1]
        self._files_header.set_count(len(changes))
        self._files_header.set_totals((added, removed))

    def _set_avatar_for(self, info: CommitInfo) -> None:
        """Keep only the current two-line identicon when browsing many authors."""
        seed = info.author_email or info.author_name or "?"
        size = QFontMetrics(self._info.font()).height() * 2
        if (seed, size) != (self._avatar_seed, self._avatar_size):
            self._avatar_seed, self._avatar_size = seed, size
            self._avatar_label.setFixedSize(size, size)
            self._avatar_label.setPixmap(make_avatar_pixmap(seed, size, shape="square"))
        self._avatar_label.show()

    def _append_change_item(self, change: FileChange) -> None:
        item = QListWidgetItem(change.path)
        item.setData(Qt.ItemDataRole.UserRole, change.path)
        item.setData(FileChangeRole, change)
        item.setData(FileLineStatsRole, change.line_stats)
        tip = html.escape(STATUS_TOOLTIP.get(change.status, ""))
        if change.line_stats is not None:
            added, removed = change.line_stats
            tip += f" · {added} added, {removed} removed"
        item.setToolTip(f"<qt>{html.escape(change.path)}<br>{tip}</qt>")
        self._files.addItem(item)

    # ----- file selection (click to show diff in place) ---------------

    def _selected_paths(self) -> list[str]:
        """Return the paths currently selected in the file list.

        Order matches the row order in the list (not the click order)
        so the multi-select menu label is deterministic across
        re-renders. The result is the set the user intends to act on
        for the right-click context menu.
        """
        paths: list[str] = []
        for i in range(self._files.count()):
            item = self._files.item(i)
            if item is None:
                continue
            if not item.isSelected():
                continue
            path = item.data(Qt.ItemDataRole.UserRole)
            if path:
                paths.append(path)
        return paths

    def _collapse_selection_to(self, item: QListWidgetItem) -> None:
        """Replace the current selection with just *item*.

        Used by :meth:`_on_file_context_menu` to mirror the WIP
        panel / standard file-manager behaviour: right-clicking an
        unselected row collapses the selection to that single row
        instead of acting on the previous selection.

        Split out from :meth:`_on_file_context_menu` so the collapse
        can be tested without invoking a modal ``QMenu``.
        """
        self._files.clearSelection()
        item.setSelected(True)

    def _on_file_context_menu(self, position) -> None:
        item = self._files.itemAt(position)
        if item is None or self._current_sha is None:
            return
        clicked_path = item.data(Qt.ItemDataRole.UserRole)
        if not clicked_path:
            return

        selected_paths = self._selected_paths()

        # If the user right-clicked a row that is not part of the
        # current selection, mirror the WIP panel: collapse the
        # selection to just that row. This matches the standard
        # Windows Explorer / GitKraken behaviour — right-clicking an
        # unselected item does not act on the previous selection.
        if clicked_path not in selected_paths:
            self._collapse_selection_to(item)
            selected_paths = [clicked_path]

        menu = self._build_file_context_menu(selected_paths)
        if menu is None:
            return
        try:
            menu.exec(self._files.viewport().mapToGlobal(position))
        finally:
            menu.deleteLater()

    def _build_file_context_menu(self, paths: list[str]) -> QMenu | None:
        """Return the right-click menu for *paths* in the current commit.

        Always exposes *Copy Diff* (works for regular commits and stash
        entries alike). For stash entries it also exposes
        *Apply stashed file*. When several files are selected the
        labels reflect the count — *Copy Diff of N files* and
        *Apply N stashed files* — so the user can confirm what they
        are about to act on.

        Returns ``None`` when no menu is appropriate (no commit
        selected, empty selection).

        Factored out of :meth:`_on_file_context_menu` so tests can
        inspect the menu structure without going through
        :meth:`QMenu.exec`.
        """
        if self._current_sha is None or not paths:
            return None
        is_stash = self._main_vm.is_stash_sha(self._current_sha)
        is_multi = len(paths) > 1

        menu = QMenu(self)

        if is_multi:
            copy_label = f"Copy Diff of {len(paths)} Files"
            copy_action = menu.addAction(copy_label)
            copy_action.triggered.connect(
                lambda checked=False, ps=list(paths): self._main_vm.copy_commit_files_diff(
                    self._current_sha, ps,
                ),
            )
        else:
            history_action = menu.addAction("File History / Blame")
            history_action.triggered.connect(
                lambda checked=False, p=paths[0], sha=self._current_sha:
                self._main_vm.request_file_history(p, sha),
            )
            copy_action = menu.addAction("Copy Diff")
            copy_action.triggered.connect(
                lambda checked=False, p=paths[0]: self._main_vm.copy_commit_file_diff(
                    self._current_sha, p,
                ),
            )

        if is_stash:
            if is_multi:
                apply_label = f"Apply {len(paths)} stashed files"
                apply_action = menu.addAction(apply_label)
                apply_action.triggered.connect(
                    lambda checked=False, ps=list(paths): self._main_vm.apply_stash_files(
                        self._current_sha, ps,
                    ),
                )
            else:
                apply_action = menu.addAction("Apply stashed file")
                apply_action.triggered.connect(
                    lambda checked=False, p=paths[0]: self._main_vm.apply_stash_file(
                        self._current_sha, p,
                    ),
                )

        return menu

    def request_file_history(self) -> None:
        if self._selected_file is not None and self._current_sha is not None:
            self._main_vm.request_file_history(self._selected_file, self._current_sha)

    def _on_files_item_clicked(
        self, item: QListWidgetItem,
        modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
    ) -> None:
        """Update the diff target on plain click; ignore Shift / Ctrl clicks.

        Plain click on the currently-only-selected file toggles the
        diff off (matching the previous behaviour). Shift+click and
        Ctrl+click let the user build a range / toggle selection
        without disturbing the diff view — Qt's ``ExtendedSelection``
        mode handles the actual selection set, and we deliberately do
        *not* call :meth:`select_file` here because that would route
        through :meth:`_highlight_selected_file`, which would wipe
        the user's multi-selection.
        """
        if item is None:
            return
        path = item.data(Qt.ItemDataRole.UserRole)
        if not path:
            return

        if modifiers & (
            Qt.KeyboardModifier.ShiftModifier
            | Qt.KeyboardModifier.ControlModifier
        ):
            # Let Qt manage the selection. The diff view keeps
            # showing whatever file the user last chose with a plain
            # click — matching the WIP panel's behaviour for
            # modifier-driven multi-select.
            return

        selected_paths = self._selected_paths()
        if (
            self._selected_file == path
            and len(selected_paths) == 1
            and selected_paths[0] == path
        ):
            self.select_file(None)
            self._files.clearSelection()
            return
        self.select_file(path)

    def _highlight_selected_file(self) -> None:
        """Sync native selection so the shared delegate draws the highlight."""
        selected = self._selected_file
        for i in range(self._files.count()):
            item = self._files.item(i)
            if item is None:
                continue
            is_match = (
                selected is not None
                and item.data(Qt.ItemDataRole.UserRole) == selected
            )
            item.setSelected(is_match)

    # ----- diff computation -------------------------------------------

    def _on_commit_file_diff_ready(
        self, sha: str, path: str, text: str, context_lines: int,
    ) -> None:
        """Apply the VM's per-file diff payload if it is still current.

        The changes-only variant (``context_lines=3``) is cached and
        re-emitted eagerly; the full-document variant completes the
        ``diff_pair_ready`` pair (R3.2 P4). Stale results — the user
        clicked another file or commit while the worker was running —
        are dropped.
        """
        if context_lines == _FULL_DOCUMENT_CONTEXT_LINES:
            if (
                sha != self._current_sha or path != self._selected_file
                or sha != self._current_diff_sha or path != self._current_diff_path
            ):
                return
            self.diff_pair_ready.emit(self._current_diff_changes_only, text)
            return
        if sha != self._current_sha or path != self._selected_file:
            return
        self._current_diff_sha = sha
        self._current_diff_path = path
        self._current_diff_changes_only = text
        self.diff_ready.emit(text)
        # ``full_document`` is intentionally empty here — the toolbar
        # viewer will call ``request_full_document()`` when the user
        # toggles into full-document mode.
        self.diff_pair_ready.emit(text, "")

    def request_full_document(self) -> None:
        """Request the full-document diff and re-emit ``diff_pair_ready``.

        R3.2 (P4): the expensive 2^31-context-line variant is deferred
        to this explicit request so file clicks are not blocked on it.
        The compute runs on the VM's worker in production; the result
        arrives in :meth:`_on_commit_file_diff_ready`.
        """
        sha = self._current_diff_sha
        path = self._current_diff_path
        if sha is None or path is None or not self._current_diff_changes_only:
            return
        self._main_vm.request_commit_file_diff(
            sha, path, context_lines=_FULL_DOCUMENT_CONTEXT_LINES,
        )

__all__ = ["CommitDetailPanel"]

# ----- module helpers (kept private) ----------------------------------

def _split_message(message: str) -> tuple[str, str]:
    """Split a commit message into ``(subject, body)``.

    The subject is the first non-empty line; the body is everything
    after the first blank line that follows the subject (the standard
    git layout). If there is no body, the second tuple element is
    an empty string.
    """
    text = message.replace("\r\n", "\n")
    lines = text.split("\n")
    # First non-empty line is the subject.
    subject = ""
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx < len(lines):
        subject = lines[idx].rstrip()
        idx += 1
    # Skip the blank line that separates subject from body (if any).
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    body_lines = lines[idx:]
    body = "\n".join(line.rstrip() for line in body_lines).rstrip()
    return subject, body


def _author_summary(info: CommitInfo) -> str:
    name = html.escape(info.author_name or info.author_email or "(unknown)")
    when = info.author_time or info.committer_time
    date = f"<br/>{_format_time(when)}" if when else ""
    return f"<b>{name}</b>{date}"


def _format_info(
    info: CommitInfo,
    branch: BranchAttribution | None = None,
) -> str:
    """Format the info block (author, committer, time, SHA, parents, branch).

    ``branch`` is the commit's branch attribution, supplied by the
    ViewModel; ``None`` omits the line.  A ``certain`` attribution
    (the commit lies on the branch's first-parent chain) renders as
    ``Branch:``; a heuristic nearest-ref reconstruction renders as
    ``Reconstructed branch:`` so the user can tell fact from guess.

    Times are rendered as ``YYYY-MM-DD HH:MM:SS`` from the unix
    timestamp — we don't pull the system locale in here because the
    surrounding UI is intentionally English.

    R3.4 (M21): author / committer names and e-mails come straight
    from the git object and are fully attacker-controlled (a hostile
    commit can put ``<script>...</script>`` in the author field).
    The string template below mixes hard-coded formatting tags
    (``<b>``, ``<code>``, ``<br/>``) with these user values; we
    escape only the user values, never the formatting tags. Branch
    names get the same treatment — git allows ``<``/``>`` in refnames
    only via ``check-ref-format`` loopholes, but we escape anyway.
    """
    parts: list[str] = []
    if info.author_name or info.author_email:
        author = html.escape(info.author_name or "(unknown)")
        email = (
            f" &lt;{html.escape(info.author_email)}&gt;"
            if info.author_email
            else ""
        )
        parts.append(f"<b>Author:</b> {author}{email}")
    if info.committer_name and (
        info.committer_name != info.author_name
        or info.committer_email != info.author_email
    ):
        committer = html.escape(info.committer_name)
        cemail = (
            f" &lt;{html.escape(info.committer_email)}&gt;"
            if info.committer_email
            else ""
        )
        parts.append(f"<b>Committer:</b> {committer}{cemail}")
    if info.author_time and info.author_time != info.committer_time:
        parts.append(f"<b>Authored:</b> {_format_time(info.author_time)}")
    if info.committer_time:
        parts.append(f"<b>Committed:</b> {_format_time(info.committer_time)}")
    if info.sha:
        short = info.short_sha or info.sha[:7]
        # SHA values are hex strings — ``html.escape`` is a no-op on
        # them but we apply it anyway so a future ``info.sha`` schema
        # change can't accidentally re-introduce the XSS.
        parts.append(
            f"<b>SHA:</b> <code>{html.escape(info.sha)}</code> "
            f"({html.escape(short)})",
        )
    if info.parents:
        parents = ", ".join(html.escape(p[:7]) for p in info.parents)
        label = "Parent:" if len(info.parents) == 1 else "Parents:"
        parts.append(f"<b>{label}</b> {parents}")
    else:
        parts.append("<b>Parents:</b> (root commit)")
    if branch:
        label = "Branch:" if branch.certain else "Reconstructed branch:"
        parts.append(f"<b>{label}</b> {html.escape(branch.name)}")
    return "<br/>".join(parts)


def _format_time(unix_ts: int) -> str:
    """Render a unix timestamp as ``YYYY-MM-DD HH:MM:SS`` in UTC.

    We don't need user-local time here — git itself stores and prints
    commit times in the committer's zone, but for the side panel the
    user just needs a recognisable, unambiguous string.
    """
    import datetime

    try:
        dt = datetime.datetime.fromtimestamp(int(unix_ts), tz=datetime.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return str(unix_ts)
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC")
