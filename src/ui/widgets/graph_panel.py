"""Paint visible history rows, references and the commit graph from a single snapshot.

Each scrollable column has its own horizontal offset. References move below
the subject in compact mode. Hit rectangles use column content coordinates.
Click a reference to trace its history, double-click a branch to check it
out or drag one branch onto another to start a merge or rebase.
"""

from __future__ import annotations

import json
from bisect import bisect_left
from dataclasses import dataclass, replace
from datetime import date, datetime
from html import escape

from PySide6.QtCore import (
    QEvent,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSignalBlocker,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QDrag,
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QFont,
    QFontMetrics,
    QKeyEvent,
    QPainter,
    QPainterPath,
    QPen,
    QRegion,
)
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QScrollBar,
    QSizePolicy,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from src.core.graph_v2 import BRANCH_PALETTE, UNCOMMITTED_COLOR_INDEX, _pick_branch_color
from src.ui.icons import toolbar_icon
from src.ui.widgets.branch_drag import (
    BRANCH_MIME as _CHIP_MIME,  # noqa: F401 - compatibility for callers
)
from src.ui.widgets.branch_drag import (
    LOCAL_BRANCH,
    REMOTE_BRANCH,
    branch_mime_data,
    read_branch_mime,
)
from src.ui.widgets.button_motion import make_animation, transition
from src.ui.widgets.graph_actions import GraphActionsMixin, _row_kind
from src.ui.widgets.graph_footer import GraphFooterWidget, history_date
from src.utils.theme import DARK_THEME, Theme, current_theme, watch_theme
from src.viewmodels.commit_panel_viewmodel import CommitPanelViewModel
from src.viewmodels.graph_viewmodel import GraphViewModel
from src.viewmodels.revision_compare_viewmodel import RevisionCompareViewModel
from src.viewmodels.worktree_viewmodel import WorktreeViewModel

# Custom MIME type for branch-chip drags. Using a non-empty custom
# type alongside the plain-text fallback lets the drop handler tell a
# chip drag from any other drag the widget might one day accept (a
# future "drag a file from a commit row to the terminal" gesture, for
# example). The plain text is also set so external consumers — the
# OS clipboard, an ``xdnd`` listener in another app — still get a
# useful payload.

# Press-to-drag promotion threshold, in widget pixels. Anything
# shorter is treated as a click (single / double), anything longer
# starts a :class:`QDrag`. ``QStyle`` exposes ``startDragDistance``
# which is the platform default, but the cell-sized chips benefit
# from a slightly lower threshold so the user does not have to
# fling the cursor to start a drag.
_DRAG_START_THRESHOLD_PX = 6

# Delay (ms) between the cursor parking on a multi-branch chip and
# the branch-stack popup appearing. A non-zero value prevents the
# popup from flickering on / off when the cursor whips across a
# column of chips; ``QStyle.PM_ToolTipLabelDelay`` (typically 700ms)
# is too sluggish for a list the user expects to scan quickly, so
# we pick a snappier default.
_HOVER_POPUP_DELAY_MS = 220
_COMPACT_WIDTH = 470


@dataclass(frozen=True)
class RenderConfig:
    """Visual constants for the graph table."""

    row_height: int = 40
    node_radius: int = 6
    lane_width: int = 20
    edge_width: int = 2
    selection_ring_width: int = 1
    subject_max_chars: int = 80
    wip_node_radius: int = 6
    branch_icon_size: int = 14
    chip_height: int = 23
    ref_chip_height: int = 13
    ref_chip_padding: int = 5
    ref_chip_gap: int = 3
    header_height: int = 39
    divider_width: int = 1
    graph_left_padding: int = 14
    background_color: str = DARK_THEME.bg
    header_bg_color: str = DARK_THEME.graph_header
    text_color: str = DARK_THEME.text
    dim_text_color: str = DARK_THEME.text_dim
    accent_color: str = DARK_THEME.accent
    selection_color: str = DARK_THEME.graph_selection
    edge_color: str = DARK_THEME.graph_edge
    wip_color: str = DARK_THEME.graph_wip
    stash_color: str = DARK_THEME.graph_stash
    divider_color: str = DARK_THEME.border
    hover_bg_color: str = DARK_THEME.graph_hover
    selected_bg_color: str = DARK_THEME.graph_selected


def _config_for_theme(theme: Theme | None) -> RenderConfig:
    theme = theme or current_theme()
    return RenderConfig(
        background_color=theme.bg,
        header_bg_color=theme.graph_header,
        divider_color=theme.border,
        hover_bg_color=theme.graph_hover,
        selected_bg_color=theme.graph_selected,
        text_color=theme.text,
        dim_text_color=theme.text_dim,
        accent_color=theme.accent,
        selection_color=theme.graph_selection,
        edge_color=theme.graph_edge,
        wip_color=theme.graph_wip,
        stash_color=theme.graph_stash,
    )


def _icon_pen(color: QColor, width: float) -> QPen:
    pen = QPen(color, width)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    return pen


def _checkmark_path(size: int) -> QPainterPath:
    path = QPainterPath()
    path.moveTo(0, size * 0.55)
    path.lineTo(size * 0.32, size * 0.92)
    path.lineTo(size, size * 0.08)
    return path


def _monitor_path(size: int) -> QPainterPath:
    path = QPainterPath()
    path.addRoundedRect(0, 0, size, size * 0.7, 1.2, 1.2)
    path.moveTo(size / 2, size * 0.7)
    path.lineTo(size / 2, size * 0.88)
    path.moveTo(size * 0.18, size * 0.88)
    path.lineTo(size * 0.82, size * 0.88)
    return path


# Mapping from CellType integer to cell-type name (for debugging).
_CELL_TYPE_NAMES: dict[int, int] = {
    0: "EMPTY",
    1: "PIPE",
    2: "COMMIT",
    3: "BRANCH_RIGHT",
    4: "BRANCH_LEFT",
    5: "MERGE_RIGHT",
    6: "MERGE_LEFT",
    7: "HORIZONTAL",
    8: "HORIZONTAL_PIPE",
    9: "TEE_RIGHT",
    10: "TEE_LEFT",
    11: "TEE_UP",
    12: "CROSS",
}

# Cell types as local constants for readability.
_T_EMPTY = 0
_T_PIPE = 1
_T_COMMIT = 2
_T_BRANCH_RIGHT = 3
_T_BRANCH_LEFT = 4
_T_MERGE_RIGHT = 5
_T_MERGE_LEFT = 6
_T_HORIZONTAL = 7
_T_HORIZONTAL_PIPE = 8
_T_TEE_RIGHT = 9
_T_TEE_LEFT = 10
_T_TEE_UP = 11
_T_CROSS = 12


def _cell_color(index: int, theme: Theme | None = None) -> QColor:
    """Keep the original lane assignment, even for short custom palettes."""
    theme = theme or current_theme()
    if index == UNCOMMITTED_COLOR_INDEX:
        return QColor(theme.graph_wip)
    colors = theme.branch_colors or BRANCH_PALETTE
    if not 0 <= index < len(BRANCH_PALETTE):
        index = 0
    return QColor(colors[index % len(colors)])


def _graph_font(base: QFont, theme: Theme) -> QFont:
    font = QFont(base)
    if theme.graph_font_size:
        font.setPointSize(theme.graph_font_size)
    return font


class GraphTableWidget(QWidget, GraphActionsMixin):
    """Unified table-like commit graph.

    Renders three columns (branches | graph | commit message) in a
    single paint widget.  The graph column now uses the cell-based
    layout from :mod:`src.core.graph_v2`.
    """

    commit_selected = Signal(str)
    open_worktree_requested = Signal(str)
    reflog_requested = Signal(str)
    add_worktree_requested = Signal(str, str)  # local branch or empty, commit SHA
    checkout_commit_requested = Signal(str)
    comparison_start_requested = Signal(str)
    compare_commits_requested = Signal(str, str)
    compare_selected_requested = Signal(str, str, str)
    compare_root_requested = Signal(str)
    compare_series_requested = Signal(list, bool)  # newest first, show all touched paths
    create_tag_requested = Signal(str)  # target commit SHA
    cherry_pick_commit_requested = Signal(str)
    revert_commit_requested = Signal(str, int)
    drop_commit_requested = Signal(str)
    edit_commit_message_requested = Signal(str)
    interactive_rebase_requested = Signal(str)
    bisect_requested = Signal(str, str)
    export_patch_requested = Signal(str, str, str)
    # Multi-select range verb: payload is the selected SHAs, newest
    # first (graph order), validated squashed-range by the menu.
    squash_commits_requested = Signal(list)
    copy_diff_requested = Signal(str)
    stash_apply_requested = Signal(str)
    stash_pop_requested = Signal(str)
    stash_drop_requested = Signal(str)
    stash_push_requested = Signal(str)
    discard_changes_requested = Signal(str)
    # "Create Branch Here" gesture: the user picked a context-menu
    # item on a branch chip with an optional pre-typed name. The
    # host window (``MainWindow``) routes this to
    # ``MainViewModel.create_branch(name, target_sha=sha)``. ``name``
    # is empty when the user simply picked the menu item and the
    # inline editor is what collects the actual text; the signal
    # fires only when the editor commits (Enter pressed).
    create_branch_here_requested = Signal(str, str)  # sha, name
    branch_chip_hover_changed = Signal(str, bool)  # (row_sha, is_hovered)
    # Branch chip signals — emitted from clicks on the leftmost column's
    # branch chips. ``name`` is the ref name as the user sees it
    # (``"main"`` for ``refs/heads/main``, ``"base_features"`` for
    # ``refs/remotes/origin/base_features``). ``checkout_branch_requested``
    # fires on double-click; ``merge_branch_requested`` and
    # ``rebase_branch_requested`` fire from the context menu and carry
    # the source branch (``name``) and the current HEAD as the target.
    checkout_branch_requested = Signal(str)
    merge_branch_requested = Signal(str, str)  # source, target
    rebase_branch_requested = Signal(str, str)  # source, target
    # "Copy branch name" / "Copy commit sha" — emitted from the
    # branch-chip context menu. ``name`` is the chip's *full* ref
    # name (``"main"`` for a local chip, ``"origin/main"`` for a
    # remote chip) so the receiving slot can route the value to
    # ``MainViewModel.copy_to_clipboard`` without having to re-derive
    # the prefix. ``sha`` is the commit the chip points at (the
    # row's SHA); the slot forwards it through the same clipboard
    # helper. Mirrors the equivalent actions on the left panel.
    copy_branch_name_requested = Signal(str)
    copy_commit_sha_requested = Signal(str)
    # Drop signal — fires when the user drops one branch chip on
    # another.  Both ``source`` and ``target`` carry the chip's
    # *display* name (the user-visible label) so the ``MainWindow``
    # wiring can pass them straight to ``merge_branch`` /
    # ``rebase_branch`` without having to resolve ``refs/heads/`` or
    # ``refs/remotes/`` prefixes first.
    branch_dropped_on_branch = Signal(str, str)  # source, target

    def __init__(
        self,
        view_model: GraphViewModel,
        parent=None,
        *,
        theme: Theme | None = None,
        comparison: RevisionCompareViewModel | None = None,
        worktrees: WorktreeViewModel | None = None,
        commit_panel: CommitPanelViewModel | None = None,
    ) -> None:
        super().__init__(parent)
        self._view_model = view_model
        self._comparison = comparison
        self._worktrees = worktrees
        self._commit_panel = commit_panel
        self._base_font = self.font()
        self._theme = theme or current_theme()
        self._cfg = self._configure_graph(self._theme)

        self._rows: list[dict] = []
        self._row_indices: dict[str, int] = {}
        self._commit_indices: list[int] = []
        self._head_sha = ""
        self._total_commits = 0
        self._body_bottom = self.height()
        self._trace_branch = ""
        self._trace_ref: tuple[str, str] | None = None
        self._trace_shas: set[str] = set()
        self._trace_spans: dict[int, list[tuple[int, int]]] = {}
        self._previous_hover: str | None = None
        self._previous_strength = 0.0
        self._hover_chip: str | None = None
        self._pressed_ref: tuple[str, str] | None = None
        self._pressed_sha: str | None = None
        self._hover_motion = make_animation(self, 150, self._update_motion)
        self._chip_motion = make_animation(self, 150, self._update_motion)
        self._press_motion = make_animation(self, 75, self._update_motion)
        self._press_motion.finished.connect(self._finish_press)
        self._trace_motion = make_animation(self, 150, self.update)
        self._trace_motion.finished.connect(self._finish_trace)
        self._widths_key: tuple | None = None
        self._column_widths = (0, 0, 0)
        self._subject_widths: dict[str, int] = {}
        self._font_key: tuple | None = None
        self._selected_sha: str | None = None
        # Multi-selection for range verbs (Squash N commits). Built by
        # Shift+click: ``_selection_anchor`` is the first clicked row,
        # ``_selected_shas`` the contiguous row range (newest first).
        self._selected_shas: list[str] = []
        self._selection_anchor: str | None = None
        self._hovered_sha: str | None = None
        self._scroll_offset = 0
        self._h_scrolls: list[int] = [0, 0, 0]
        self._active_col: int = 1
        self._press_down = False
        # Rebuild hit targets on each paint. A short branch name can appear
        # on different rows for local and remote tips.
        self._branch_chip_rects: dict[tuple[str, str], dict] = {}
        self._ref_rects: dict[tuple[str, str], QRect] = {}

        # Drag state for press-and-drag on a branch chip. The widget
        # only starts a :class:`QDrag` once the cursor has moved more
        # than ``_DRAG_START_THRESHOLD_PX`` from the press point, so
        # short clicks are still treated as clicks.  When a drag is
        # in flight, ``_drag_active_chip`` carries the chip dict
        # (display + full_name + flags) so the drop handler can read
        # the source without re-running the hit-test.
        self._drag_press_chip: dict | None = None
        self._drag_press_pos: QPoint | None = None
        self._drag_active_chip: dict | None = None
        self._drag_scroll_direction = 0
        self._drag_scroll_timer = QTimer(self)
        self._drag_scroll_timer.setInterval(40)
        self._drag_scroll_timer.timeout.connect(self._scroll_during_drag)

        self._dividers: list[int] = [160, 248]
        self._preferred_dividers = self._dividers.copy()
        self._dragging_divider: int = -1
        self._drag_start_x: int = 0
        self._drag_start_div: int = 0

        # Branches created in the current session — used to rank
        # branches that share a commit (a just-created branch keeps
        # a lower visual priority so the *source* branch keeps the
        # prominent chip). Refreshed via
        # :attr:`MainViewModel.recently_created_changed`. Cleared
        # automatically when the VM emits an empty set on repo change.
        self._recently_created_branches: set[str] = set()

        # Inline branch-name editor that pops up over a chip when
        # the user picks "Create Branch Here". Owned by the widget
        # so we can delete/close it on layout rebuilds.
        self._inline_editor: QLineEdit | None = None
        self._inline_editor_row_sha: str | None = None
        self._inline_editor_anchor: QRect | None = None

        # Hover popup showing all branches at a commit. There is at
        # most one popup at a time; selecting a branch (or clicking
        # outside / moving the cursor away) hides it again. The
        # popup is a separate toplevel window so it can render over
        # the divider and the graph without clipping.
        # Forward reference: ``BranchStackPopup`` is defined further
        # down in the same module. Keep the annotation as a quoted
        # string so the name is resolved lazily — that way the
        # forward reference works under ``from __future__ import
        # annotations`` without needing ``if TYPE_CHECKING``.
        self._branch_popup: "BranchStackPopup | None" = None  # noqa: UP037
        self._branch_popup_row_sha: str | None = None
        self._branch_popup_anchor: QRect | None = None

        # Debounce timer for "self-expanding list" hover behaviour:
        # the popup only opens after the user has paused on a
        # multi-branch chip for ``_HOVER_POPUP_DELAY_MS`` ms.  We
        # store the candidate chip + row while we wait, so the
        # timer slot knows what to show when it fires.
        self._popup_show_timer = QTimer(self)
        self._popup_show_timer.setSingleShot(True)
        self._popup_show_timer.setInterval(_HOVER_POPUP_DELAY_MS)
        self._popup_show_timer.timeout.connect(self._on_hover_popup_timer)
        self._popup_hover_chip: dict | None = None
        self._popup_hover_row_sha: str | None = None

        self._scrollbar = QScrollBar(Qt.Orientation.Vertical, self)
        self._scrollbar.valueChanged.connect(self._on_scroll)
        self._scrollbar.setRange(0, 0)
        # Re-entrancy guard for the infinite scroll: loading the next
        # history page rebuilds the graph and re-ranges the scrollbar,
        # which fires ``valueChanged`` again — the flag prevents a
        # recursive page request while one is already in flight.
        self._loading_more = False

        self._footer = GraphFooterWidget(self, self._theme)
        self._footer.jump_requested.connect(self._jump)
        self._footer.page_requested.connect(self._page)
        self._footer.clear_trace_requested.connect(self._clear_trace)
        self._truncation_label = self._footer.load_more
        self._truncation_label.linkActivated.connect(self._on_load_more_link)
        self._truncation_label.hide()

        self._h_scrollbars: list[QScrollBar] = [
            QScrollBar(Qt.Orientation.Horizontal, self),
            QScrollBar(Qt.Orientation.Horizontal, self),
            QScrollBar(Qt.Orientation.Horizontal, self),
        ]
        for i, bar in enumerate(self._h_scrollbars):
            bar.valueChanged.connect(lambda value, idx=i: self._on_h_scroll(idx, value))
            bar.setRange(0, 0)
            bar.hide()
        for control in (self._footer, self._scrollbar, *self._h_scrollbars):
            control.installEventFilter(self)

        self.setMouseTracking(True)
        self.setMinimumHeight(100)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        # Accept drag-and-drop payloads. ``QWidget`` defaults to
        # ``acceptDrops=False``; without this call Qt's drag pipeline
        # never delivers ``dragEnterEvent`` / ``dropEvent`` to the
        # widget, so the press on a branch chip starts a drag but
        # the drop is silently ignored — the user sees the cursor
        # change but no menu appears on release.  ``setAcceptDrops``
        # must be called before the first drag enters the widget's
        # bounds for the very first time; the constructor is the
        # right place.
        self.setAcceptDrops(True)

        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._on_context_menu)

        self._view_model.graph_updated.connect(self._on_graph_updated)
        self._view_model.commit_selected.connect(self._on_external_select)
        self._view_model.scroll_to_commit_requested.connect(self.scroll_to_commit)
        if self._commit_panel is not None:
            self._commit_panel.line_stats_changed.connect(self._on_line_stats_changed)

        # ``MainViewModel`` notifies us whenever a branch is created
        # so the chip-priority logic can demote it; the signal is
        # forwarded through :class:`GraphViewModel` so this widget
        # does not need a direct reference to ``MainViewModel``.
        rcc_signal = getattr(self._view_model, "recently_created_changed", None)
        if rcc_signal is not None:
            rcc_signal.connect(self._on_recently_created_changed)
        watch_theme(self._apply_theme)

    def _configure_graph(self, theme: Theme) -> RenderConfig:
        self.setFont(_graph_font(self._base_font, theme))
        self._label_font = QFont(self.font())
        self._label_font.setPointSize(max(8, self.font().pointSize() - 1))
        self._label_metrics = QFontMetrics(self._label_font)
        self._initial_font = QFont(self._label_font)
        self._initial_font.setPointSize(min(9, max(7, self._label_font.pointSize() - 2)))
        cfg = _config_for_theme(theme)
        height = self.fontMetrics().height()
        self._compact = self.width() < _COMPACT_WIDTH
        if self._compact:
            cfg = replace(
                cfg, row_height=max(50, height * 2 + 12), chip_height=20,
                graph_left_padding=11, lane_width=15,
            )
        return replace(
            cfg, row_height=max(cfg.row_height, height + 12),
            header_height=max(cfg.header_height, height + 10),
            chip_height=max(cfg.chip_height, self._label_metrics.height() + 4),
            ref_chip_height=max(cfg.ref_chip_height, height + 2),
        )

    def _apply_theme(self, theme: Theme) -> None:
        previous = self._cfg
        font_changed = self._theme.graph_font_size != theme.graph_font_size
        self._theme = theme
        self._cfg = self._configure_graph(theme)
        self._widths_key = None
        self._subject_widths.clear()
        self._footer.apply_theme(theme, self.font())
        if font_changed or previous.lane_width != self._cfg.lane_width:
            # Keep the first visible row and avoid requesting history on a resize.
            top = self._scroll_offset / previous.row_height
            at_end = self._scroll_offset > 0 and self._scroll_offset == self._scrollbar.maximum()
            with QSignalBlocker(self._scrollbar), QSignalBlocker(self._h_scrollbars[0]):
                self._fit_dividers()
                self._update_scrollbar()
                offset = self._scrollbar.maximum() if at_end else round(top * self._cfg.row_height)
                self._scrollbar.setValue(offset)
                self._scroll_offset = self._scrollbar.value()
            self._branch_chip_rects.clear()
            self._realign_overlays()
        self._update_pager()
        self.update()

    def _realign_overlays(self) -> None:
        """Retain the typed branch name and the popup when changing zoom."""
        if self._inline_editor is None and self._branch_popup is None:
            return
        for index, row in enumerate(self._rows):
            sha = _row_sha(row)
            center = int(self._row_y(index) + self._cfg.row_height / 2)
            if self._inline_editor is not None and sha == self._inline_editor_row_sha:
                self._inline_editor.setFont(self.font())
                rect = self._inline_editor.geometry()
                rect.setHeight(max(26, self.fontMetrics().height() + 8))
                rect.moveTop(center - rect.height() // 2)
                self._inline_editor.setGeometry(rect)
                self._inline_editor_anchor = rect
            if self._branch_popup is not None and sha == self._branch_popup_row_sha:
                anchor = QRect(self._branch_popup_anchor)
                anchor.setHeight(self._cfg.chip_height)
                anchor.moveTop(center - anchor.height() // 2)
                self._branch_popup_anchor = anchor
                self._branch_popup._source_anchor_rect = QRect(anchor)

    # ------------------------------------------------------------------
    # public API
    # ------------------------------------------------------------------

    def divider_positions(self) -> list[int]:
        """Persist the user's widths across temporary viewport constraints."""
        return self._preferred_dividers.copy()

    def set_divider_positions(self, positions: list[int]) -> None:
        if len(positions) == 2:
            first = max(80, min(positions[0], positions[1] - 60))
            self._preferred_dividers = [first, max(first + 60, positions[1])]
            self._fit_dividers()
            self._update_scrollbar()
            self.update()

    def _fit_dividers(self) -> None:
        """Reserve a readable subject and share the remaining space with the lanes."""
        first, second = self._preferred_dividers
        available = self.width() - self._scrollbar.sizeHint().width()
        if self._compact:
            self._dividers = [0, 68]
            return
        if self._preferred_dividers == [160, 248] and available < 590:
            first = max(124, available // 4)
            second = first + 88
        desired = max(150, self.fontMetrics().horizontalAdvance("Commit message…") + 24)
        subject = min(desired, max(80, available - 180))
        second = min(second, max(140, available - subject))
        self._dividers = [min(first, second - 60), second]

    def selected_sha(self) -> str | None:
        return self._selected_sha

    def selected_shas(self) -> list[str]:
        """All selected SHAs (multi-select range; newest first)."""
        return list(self._selected_shas)

    def set_selected_sha(self, sha: str | None) -> None:
        sha = sha or None
        if (
            sha is not None
            and sha == self._selected_sha
            and sha in self._selected_shas
        ):
            # VM echo of the widget's own click (or Shift+click) —
            # keep the multi-selection range intact.
            self.update()
            return
        self._selected_sha = sha
        self._selected_shas = [sha] if sha else []
        self._selection_anchor = sha
        self._update_details()
        self.update()

    def row_count(self) -> int:
        return len(self._rows)

    def scrollbar(self) -> QScrollBar:
        return self._scrollbar

    def scroll_to_commit(self, sha: str) -> None:
        """Center the commit in the rows viewport and reveal its lane."""
        idx = self._row_indices.get(sha)
        if idx is None:
            return
        height = self._body_bottom - self._cfg.header_height
        target = idx * self._cfg.row_height - (height - self._cfg.row_height) // 2
        row = self._rows[idx]
        self._scrollbar.setValue(max(0, target))
        self._scroll_horizontal_to_lane(row)
        self.update()

    def _scroll_horizontal_to_lane(self, row: dict) -> None:
        """Adjust the graph column's horizontal scroll so *row*'s lane is visible.

        No-op when the row is a connector (no node, no lane) or when the
        graph column has no horizontal overflow (the bar is hidden, so
        the user can already see the whole column). The new value
        clamps to ``[0, bar.maximum()]`` so a too-narrow viewport never
        lands us in an invalid scroll state.
        """
        commit = row.get("commit")
        is_uncommitted = row.get("is_uncommitted", False)
        if commit is None and not is_uncommitted:
            return
        bar = self._h_scrollbars[1]
        if bar.maximum() <= 0:
            return
        col_ranges = self._col_ranges()
        col1_left, col1_right = col_ranges[1]
        col1_width = col1_right - col1_left
        if col1_width <= 0:
            return
        lane = row.get("lane", 0)
        lane_w = self._cfg.lane_width
        col_left = self._column_left_x()
        node_cx = col_left + lane * lane_w
        margin = self._cfg.node_radius
        # Visible region in *content* coordinates (i.e. accounting for
        # the current horizontal scroll). The painter translates by
        # ``-value``, so a content-x of X appears at widget-x
        # ``col1_left + (X - col1_left - value) = X - value``.
        current_value = self._h_scrolls[1]
        visible_left = col1_left + current_value + margin
        visible_right = col1_left + current_value + col1_width - margin
        if visible_left <= node_cx <= visible_right:
            return
        # Centre the lane in the column. The column's left edge in
        # content coordinates is ``col1_left`` (no padding inside the
        # content), so a scroll value of ``node_cx - col1_center``
        # brings the lane to the middle of the column.
        col1_center = col1_left + col1_width // 2
        new_value = node_cx - col1_center
        new_value = max(0, min(int(bar.maximum()), int(new_value)))
        bar.setValue(new_value)

    # ------------------------------------------------------------------
    # signal handlers
    # ------------------------------------------------------------------

    def _on_graph_updated(self, rows: list[dict]) -> None:
        self._reset_motion()
        self._rows = rows
        self._row_indices = {}
        self._commit_indices = []
        self._head_sha = rows[0].get("head_sha", "") if rows else ""
        trace_tip = ""
        for idx, row in enumerate(rows):
            sha = _row_sha(row)
            if not sha:
                continue
            self._row_indices[sha] = idx
            if _row_kind(row) == "commit":
                self._commit_indices.append(idx)
            if not self._head_sha and ("HEAD" in row.get("refs", ())
                                      or any(b.get("is_head") for b in row.get("branch_refs", ()))):
                self._head_sha = sha
            if self._trace_branch and any(
                b["name"] == self._trace_branch for b in row.get("branch_refs", ())
            ):
                trace_tip = sha
        self._widths_key = None
        self._branch_chip_rects.clear()
        self._ref_rects.clear()
        self._close_inline_editor()
        self._hide_branch_popup()
        if self._trace_ref:
            target, label = self._trace_ref
            row = self._row_by_sha(target)
            if row and any(text == label for text, _ in _other_labels(row)):
                self._trace_ancestors(target)
            else:
                self._clear_trace()
        if self._trace_branch:
            if trace_tip:
                self._trace_ancestors(trace_tip)
            else:
                self._clear_trace()
        self._refresh_truncation_label()
        self._update_scrollbar()
        self._update_details()
        self.update()

    def _refresh_truncation_label(self) -> None:
        try:
            truncated = max(0, int(getattr(self._view_model, "truncated_count", 0) or 0))
        except (TypeError, ValueError):
            truncated = 0
        count = len(self._commit_indices)
        self._total_commits = count + truncated
        self._truncation_label.setVisible(truncated > 0)
        self._truncation_label.setToolTip(f"Showing {count} of {self._total_commits} commits")

    def _visible_rows(self) -> range:
        dh = self._cfg.row_height
        bottom = self._scroll_offset + self._body_bottom - self._cfg.header_height
        return range(self._scroll_offset // dh, min(len(self._rows), (bottom + dh - 1) // dh))

    def _update_pager(self) -> None:
        visible = self._visible_rows()
        start = bisect_left(self._commit_indices, visible.start)
        end = bisect_left(self._commit_indices, visible.stop)
        total = self._total_commits
        if start == end:
            caption = f"{total} commits" if total != 1 else "1 commit"
        else:
            noun = "commits" if total != 1 else "commit"
            caption = f"{start + 1}–{end} of {total}"
            if not self._compact:
                caption += f" {noun}"
        self._footer.set_navigation(
            caption, self._head_sha, newer=self._scroll_offset > 0,
            older=(self._scroll_offset < self._scrollbar.maximum()
                   or total > len(self._commit_indices)),
        )

    def _update_details(self) -> None:
        default = "WIP" if "WIP" in self._row_indices else self._head_sha
        row = self._row_by_sha(self._selected_sha or default)
        if not row:
            self._footer.set_selection(
                "", "Select a commit" if self._rows else "No commits", "", [],
            )
            return
        data = row.get("commit") or row
        refs = [b["name"] for b in _suppress_dup_remotes(row.get("branch_refs", []))]
        refs.extend(ref for ref in row.get("refs", ()) if ref != "HEAD")
        metadata = " · ".join(filter(None, (
            data.get("author_name"), history_date(data.get("author_time"), date.today(),
                                                 detailed=True), *refs,
        )))
        if _row_sha(row) == "WIP" and self._commit_panel is not None:
            counts = self._line_counts()
            staged = len(self._commit_panel.staged_files())
            unstaged = len(self._commit_panel.unstaged_paths())
            metadata = f"{staged} staged · {unstaged} unstaged"
            if counts is not None:
                metadata += f" · +{counts[0]} −{counts[1]}"
        self._footer.set_selection(
            _row_sha(row), _display_subject(row), metadata, _row_parents(row), kind=_row_kind(row),
        )

    def _jump(self, sha: str) -> None:
        if not sha:
            return
        if sha not in self._row_indices:
            self._view_model.reveal_commit(sha)
            return
        self._select_target(sha)
        index = self._row_indices.get(sha)
        if index is None:
            return
        y = self._row_y(index)
        if y < self._cfg.header_height or y + self._cfg.row_height > self._body_bottom:
            self.scroll_to_commit(sha)
        else:
            self._scroll_horizontal_to_lane(self._rows[index])

    def _select_target(self, sha: str) -> None:
        # A second ordinary click toggles the detail panel. Navigation is idempotent.
        if self._selected_sha == sha:
            return
        self.set_selected_sha(sha)
        self._view_model.select_commit(sha)
        self.commit_selected.emit(sha)

    def _page(self, direction: int) -> None:
        self._clear_trace()
        bar = self._scrollbar
        if direction > 0 and bar.value() == bar.maximum():
            if self._total_commits > len(self._commit_indices):
                self._request_more_history()
            return
        step = max(1, bar.pageStep() // self._cfg.row_height)
        bar.setValue(bar.value() + direction * step * self._cfg.row_height)
        rows = self._visible_rows()
        for index in (rows if direction > 0 else reversed(rows)):
            sha = _row_sha(self._rows[index])
            if sha:
                self._select_target(sha)
                break

    def _on_scroll(self, value: int) -> None:
        self._scroll_offset = value
        self._reset_motion()
        self._update_pager()
        self.update()
        self._maybe_request_more_history(value)

    def _maybe_request_more_history(self, value: int) -> None:
        """Ask the ViewModel for the next history page near the bottom.

        GitKraken-style infinite scroll: when the scrollbar comes
        within two rows of the bottom and the ViewModel reports
        truncated history, the next page is loaded so the history
        appears to grow seamlessly.  Rows are appended at the bottom
        (newest-first order), so the scroll position survives the
        page load.
        """
        if self._loading_more or not self._rows:
            return
        bar = self._scrollbar
        if bar.maximum() <= 0:
            return
        if value < bar.maximum() - self._cfg.row_height * 2:
            return
        if getattr(self._view_model, "truncated_count", 0) <= 0:
            return
        self._request_more_history()

    def _on_load_more_link(self, _href: str) -> None:
        self._request_more_history()

    def _request_more_history(self) -> None:
        if self._loading_more:
            return
        load_more = getattr(self._view_model, "load_more_commits", None)
        if load_more is None:
            return
        self._loading_more = True
        try:
            load_more()
        finally:
            self._loading_more = False

    def _on_h_scroll(self, col: int, value: int) -> None:
        self._h_scrolls[col] = value
        # The branch-stack popup is anchored to a chip's content-space
        # rect but is rendered as a toplevel window at widget coords.
        # Once the chip column scrolls, the popup's anchor point is
        # stale — close it rather than render it floating in mid-air.
        if col == 0 and self._branch_popup is not None:
            self._hide_branch_popup()
        # The inline ``Create Branch Here`` editor is also anchored in
        # content coordinates; if the user scrolls the chip column
        # while typing the editor would drift away from the chip.
        # Hide it the moment a horizontal scroll begins — the user
        # can re-open the menu if they still want to create a branch.
        if col == 0 and self._inline_editor is not None:
            self._close_inline_editor()
        self.update()

    def _on_external_select(self, sha: str) -> None:
        if self._selected_sha == sha:
            self._update_details()
        else:
            self.set_selected_sha(sha)

    def _on_recently_created_changed(self, names: set) -> None:
        """Refresh the cached session-creation set and redraw.

        Empty payload (the MainViewModel clears the set on
        ``set_repository``) means "forget everything", which is the
        cue for the chip renderer to fall back to name-based
        ordering for every branch.
        """
        self._recently_created_branches = set(names or set())
        self._widths_key = None
        # Hide any hover-popup we were showing — branches inside
        # may have moved in the priority ordering and the popup
        # contents would now be stale.
        self._hide_branch_popup()
        self._update_scrollbar()
        self.update()

    # ------------------------------------------------------------------
    # layout helpers
    # ------------------------------------------------------------------

    def _update_scrollbar(self) -> None:
        bar_h = self._h_scrollbars[0].sizeHint().height()
        ranges = self._col_ranges()
        overflows = self._compute_column_overflows(ranges, bar_h)
        extra_h = bar_h if any(overflows) else 0
        header = self._cfg.header_height
        footer_h = self._footer.fit(
            self.width(), self.height(), header + extra_h, self._cfg.row_height,
        )
        self._body_bottom = self.height() - footer_h - extra_h
        visible_h = max(1, self._body_bottom - header)
        bar_w = self._scrollbar.sizeHint().width()
        self._scrollbar.setGeometry(self.width() - bar_w, header, bar_w, visible_h)
        total_h = len(self._rows) * self._cfg.row_height
        with QSignalBlocker(self._scrollbar):
            self._scrollbar.setRange(0, max(0, total_h - visible_h))
            self._scroll_offset = self._scrollbar.value()
        self._scrollbar.setPageStep(visible_h)
        self._scrollbar.setSingleStep(self._cfg.row_height // 2)
        self._update_pager()

        for col, (overflow, (left, right)) in enumerate(zip(overflows, ranges, strict=True)):
            visible_w = max(1, right - left)
            bar = self._h_scrollbars[col]
            bar.setRange(0, max(0, overflow))
            bar.setPageStep(max(1, visible_w))
            bar.setSingleStep(20)
            if overflow > 0:
                if self._compact and col != 1 and overflows[0] and overflows[2]:
                    # The stacked text and refs share an x range, but scroll independently.
                    visible_w //= 2
                    if col == 2:
                        left += visible_w
                bar.setGeometry(left, self._body_bottom, visible_w, bar_h)
                bar.show()
            else:
                bar.hide()
            self._h_scrolls[col] = bar.value()
        if self._active_col >= 0 and overflows[self._active_col] == 0:
            self._active_col = next(
                (i for i, o in enumerate(overflows) if o > 0),
                1,
            )

    def _compute_column_overflows(
        self,
        ranges: list[tuple[int, int]],
        bar_h: int,
    ) -> list[int]:
        del bar_h
        font_key = (self.font().key(), self.logicalDpiX(), self.logicalDpiY(),
                    self.devicePixelRatioF())
        if self._font_key != font_key:
            self._subject_widths.clear()
            self._font_key = font_key
        key = (id(self._rows), len(self._rows), font_key)
        if self._widths_key != key:
            self._column_widths = self._measure_columns()
            self._widths_key = key
        needed = list(self._column_widths)
        wip = self._row_by_sha("WIP")
        if wip and (counts := self._line_counts()) is not None:
            stats = self._label_metrics.horizontalAdvance(f"+{counts[0]}  −{counts[1]}")
            needed[2] = max(needed[2], self.fontMetrics().horizontalAdvance(
                _display_subject(wip)) + stats + 32)
        return [
            max(0, width - (right - left))
            for width, (left, right) in zip(needed, ranges, strict=True)
        ]

    def _measure_columns(self) -> tuple[int, int, int]:
        """Only recompute widths when the snapshot, font or label priorities change."""
        lane_w = self._cfg.lane_width
        max_lane = self._rows[0].get("max_lane") if self._rows else 0
        if max_lane is None:
            max_lane = max(
                max(row.get("lane", 0), (len(row.get("cells", [])) - 1) // 2)
                for row in self._rows
            )
        graph_needed = max_lane * lane_w + self._cfg.graph_left_padding * 2
        fm = self.fontMetrics()
        subjects: dict[str, int] = {}
        max_branch_w = 0
        max_text_w = 0
        for row in self._rows:
            branches = row.get("branch_refs", [])
            width = self._measure_branch_row(branches, self._label_metrics) if branches else 0
            for label, _ in _other_labels(row):
                width += self._label_width(label) + 6
            max_branch_w = max(width, max_branch_w)
            subject = _display_subject(row)
            if not subject:
                continue
            width = self._subject_widths.get(subject)
            if width is None:
                width = fm.horizontalAdvance(subject)
            subjects[subject] = width
            if _is_merge(row):
                width += 21
            max_text_w = max(max_text_w, width)
        self._subject_widths = subjects
        return max_branch_w + 6, graph_needed, max_text_w + 20

    def _label_width(self, label: str, *, suffixes: int = 0) -> int:
        return (self._label_metrics.horizontalAdvance(label) + 16
                + (1 + suffixes) * (self._cfg.branch_icon_size + 4))

    def _branch_layout(self, branches: list[dict]) -> tuple[list[dict], list[str], int]:
        visible = sorted(_suppress_dup_remotes(branches), key=self._branch_priority_key)
        if not visible:
            return [], [], 0
        main = visible[0]
        suffixes = []
        if main.get("is_head") and main.get("worktree_path"):
            suffixes.append("folder")
        if not main.get("is_remote") and any(
            b.get("is_remote") and _branch_display_name(b) == main["name"] for b in branches
        ):
            suffixes.append("cloud")
        width = self._label_width(main["name"], suffixes=len(suffixes))
        return visible, suffixes, width

    def _measure_branch_row(self, branch_refs: list, fm) -> int:
        visible, _, width = self._branch_layout(branch_refs)
        if len(visible) > 1:
            width += self._indicator_width(len(visible) - 1) + 4
        return width + 6 if visible else 0

    def _indicator_width(self, count: int) -> int:
        return 12 + self._label_metrics.horizontalAdvance(f"+{count}")

    def _metadata_columns(self) -> tuple[int, int, int]:
        """Right-aligned date and author stay fixed while the subject scrolls."""
        end = self.width() - self._scrollbar.sizeHint().width()
        fm = self._label_metrics
        date_w = max(76, fm.horizontalAdvance("Yesterday") + 16)
        if self._compact:
            minimum = max(120, fm.horizontalAdvance("Commit…") + 36)
            room = end - self._dividers[1]
            date_left = end - date_w if room >= date_w + minimum else end
            return date_left, date_left, end
        author_w = max(98, fm.horizontalAdvance("Author…") + 46)
        space = end - self._dividers[1] - max(160, fm.horizontalAdvance("Commit message…") + 36)
        if space < date_w:
            return end, end, end
        if self.width() < 600:
            author_w = 0
        elif space < date_w + author_w:
            author_w = 36 if space >= date_w + 36 else 0
        return end - date_w - author_w, end - date_w, end

    def _col_ranges(self) -> list[tuple[int, int]]:
        a, b = self._dividers
        if self._compact:
            text = (b, self._metadata_columns()[0])
            return [text, (a, b), text]
        return [(0, a), (a, b), (b, self._metadata_columns()[0])]

    def _line_counts(self) -> tuple[int, int] | None:
        stats = self._commit_panel.line_stats if self._commit_panel is not None else None
        if stats is None:
            return None
        return (stats.staged[0] + stats.unstaged[0], stats.staged[1] + stats.unstaged[1])

    def _on_line_stats_changed(self) -> None:
        if "WIP" in self._row_indices:
            self._update_scrollbar()
            self._update_details()
            self.update()

    def _divider_at(self, x: int) -> int:
        if self._compact:
            return -1
        zone = 6
        for i, dx in enumerate(self._dividers):
            if abs(x - dx) <= zone:
                return i
        return -1

    # ------------------------------------------------------------------
    # inline branch-name editor ("Create branch here")
    # ------------------------------------------------------------------

    def _open_commit_branch_editor(self, sha: str) -> None:
        """Anchor an editor in the branches column even when this commit has no chip."""
        for index, row in enumerate(self._rows):
            if _row_sha(row) == sha and _row_kind(row) == "commit":
                y = int(self._row_y(index))
                if y < self._cfg.header_height or y + self._cfg.row_height > self._body_bottom:
                    self.scroll_to_commit(sha)
                    y = int(self._row_y(index))
                x = self._col_ranges()[0][0] + 4 + self._h_scrolls[0]
                rect = QRect(x, y, 160, self._cfg.row_height)
                self._open_inline_editor({"row_sha": sha, "rect": rect})
                return

    def _open_inline_editor(self, chip: dict) -> None:
        """Show a :class:`QLineEdit` anchored to a branch chip.

        Called from the "Create branch here" menu action. The editor
        is positioned in widget coordinates over (or just below) the
        chip; pressing Enter fires
        :attr:`create_branch_here_requested` with the chip's commit
        SHA and the typed name; pressing Escape or losing focus just
        closes the editor without emitting anything.

        Only one editor can be open at a time — opening a new one
        implicitly closes any prior instance (the typical flow is
        right-click → pick action → type → Enter, but we also handle
        "right-click → pick → right-click another chip" by tearing
        down the previous editor first).
        """
        self._close_inline_editor()
        rect = chip.get("rect")
        if rect is None:
            return
        # Chip rects mix widget-y (the painter's vertical translation
        # is ``0``) with content-x (column 0 is translated by
        # ``-self._h_scrolls[0]``). ``setGeometry`` expects widget
        # coordinates, so convert x by subtracting the current
        # horizontal scroll offset of column 0. Without this the
        # editor appears displaced from the chip by however far the
        # column is scrolled.
        anchor_x = rect.x() - self._h_scrolls[0]
        anchor_y = rect.y()
        anchor_w = max(160, rect.width())
        anchor_h = max(self._cfg.row_height, rect.height())

        # Ensure the anchor stays inside the column on a small
        # viewport; the editor is wider than the chip and should not
        # spill into the graph column.
        col_left, col_right = self._col_ranges()[0]
        anchor_x = max(col_left, min(anchor_x, col_right - anchor_w - 6))
        max_w = max(80, col_right - col_left - (anchor_x - col_left) - 6)
        anchor_w = min(anchor_w, max_w)
        # Drop the editor just below the chip so the cursor stays
        # near the user's right-click point. The row-height slot is
        # 32px so a 26px editor still leaves a few pixels of breathing
        # room above and below.
        editor_h = max(26, self.fontMetrics().height() + 8)
        editor_y = anchor_y + (anchor_h - editor_h) // 2

        editor = QLineEdit(self)
        editor.setFont(self.font())
        editor.setPlaceholderText("New branch name")
        editor.setGeometry(anchor_x, editor_y, anchor_w, editor_h)
        editor.setClearButtonEnabled(True)
        editor.setFrame(True)
        editor.show()
        editor.setFocus(Qt.FocusReason.OtherFocusReason)
        editor.raise_()
        editor.selectAll()

        editor.returnPressed.connect(
            lambda e=editor: self._commit_inline_editor(e),
        )
        # ``editingFinished`` also fires on focus loss, but we use
        # ``returnPressed`` (Enter) for commit and ``Escape`` via
        # an event filter for cancellation so losing focus silently
        # closes the editor without re-firing on every redraw.
        editor.installEventFilter(self)
        self._inline_editor = editor
        self._inline_editor_row_sha = chip.get("row_sha")
        # Cache the *widget-coords* anchor rect for re-positioning
        # if the column scrolls; the editor follows the chip rather
        # than moving with the scrollbar (it would feel jarring to
        # have the input drift while typing).
        self._inline_editor_anchor = QRect(anchor_x, editor_y, anchor_w, editor_h)

    def _commit_inline_editor(self, editor: QLineEdit) -> None:
        """Finalise the inline branch-name editor (Enter pressed).

        Empty / whitespace-only names are treated as cancellation —
        the user might have hit Enter by accident. The check mirrors
        :meth:`src.ui.widgets.left_panel.LeftPanel._prompt_create_branch`,
        where ``name.strip() == ""`` short-circuits as well.
        """
        text = editor.text().strip()
        if not text:
            self._close_inline_editor()
            return
        sha = self._inline_editor_row_sha or ""
        # Detach the editor from the widget before emitting — the
        # receiving slot will rebuild the graph (and we tear down
        # the editor in :meth:`_close_inline_editor` anyway).
        self._close_inline_editor()
        if sha:
            self.create_branch_here_requested.emit(sha, text)

    def _close_inline_editor(self) -> None:
        """Remove the inline editor if one is currently open."""
        editor = self._inline_editor
        if editor is None:
            return
        # ``setParent(None)`` releases the editor from the widget
        # tree before ``deleteLater()`` schedules destruction; doing
        # only the latter would leave a dangling parent pointer in
        # the brief window between calls. Tests that poke at
        # ``self._inline_editor`` directly use the cleared state.
        try:
            editor.removeEventFilter(self)
        except Exception:
            pass
        editor.hide()
        editor.setParent(None)
        editor.deleteLater()
        self._inline_editor = None
        self._inline_editor_row_sha = None
        self._inline_editor_anchor = None

    # ------------------------------------------------------------------
    # branch-stack popup ("self-expanding list" on hover)
    # ------------------------------------------------------------------

    def _branch_group_size(self, row_sha: str) -> int:
        return len(self._branches_at_row_visible(row_sha))

    def _branches_at_row(self, row_sha: str) -> list[dict]:
        row = self._row_by_sha(row_sha)
        return row.get("branch_refs", []) if row else []

    def _branches_at_row_visible(self, row_sha: str) -> list[dict]:
        """Same as :meth:`_branches_at_row` but with same-name-remote
        and ``*/HEAD`` suppression applied.

        Callers that build a user-facing list of branches (the
        hover-popup, the context-menu, …) should consume *this*
        helper so the local-vs-remote de-duplication seen in the
        chip column extends to every other surface; otherwise the
        user sees the redundant remote copy show up only when they
        interact, which is what the ``main, HEAD, main`` report
        was about.
        """
        return _suppress_dup_remotes(self._branches_at_row(row_sha))

    def _branch_priority_key(self, branch: dict) -> tuple:
        """Sort key: lower tuple = more prominent.

        The first component is the priority bucket:

        - ``0``: current HEAD branch (always wins)
        - ``1``: "source" branch — the one the user was on before
          they created their new branches (we approximate this with
          a walk-back from HEAD; for repositories where HEAD is
          detached or where no branch in the group is reachable
          from HEAD's first-parent chain, we fall back to plain
          alphabetical order).
        - ``2``: branches flagged in the session-recent set (these
          were just created in this run of the application and have
          no commits ahead — the user just made them, so they keep
          the lowest priority).
        - ``3``: anything else (rare — for unreachable / detached
          refs the walk-back may fail).

        Ties break by name so the layout is deterministic across
        reloads.

        R3.2 (P7): the bucket-1 result is now read from
        :attr:`GraphViewModel.branch_priority_for` instead of being
        recomputed by walking HEAD's first-parent chain during
        paint.  This keeps the chip column O(chips) instead of
        O(chips * chain_walk) on every paint.
        """
        name = branch.get("name", "")
        if branch.get("is_head"):
            return (0, name)
        # R3.4 regression fix: the recently-created demotion must win
        # over the source-bucket check. A branch the user just created
        # in this session shares the first-parent tip with HEAD (so it
        # would naturally fall in bucket 1) but we still want to demote
        # it below the source — otherwise the prominent chip jumps to
        # the brand-new branch every time ``create_branch`` fires.
        if name in self._recently_created_branches:
            return (2, name)
        # Bucket 1 (source) — read from the VM cache.
        try:
            bucket, _ = self._view_model.branch_priority_for(name)
            if bucket == 1:
                return (1, name)
        except (AttributeError, RuntimeError):
            # Defensive: a custom VM that does not implement the
            # new contract is treated as "no source info", which
            # is the same as the pre-R3.2 behaviour.
            pass
        return (3, name)

    def _show_branch_popup(self, row_sha: str, anchor: QRect) -> None:
        """Open the hover-popup listing all branches at *row_sha*.

        The popup shows even the primary chip — the user can pick
        *any* of the listed branches. Single-clicking an item
        (which Qt's list-widget triggers on activation) emits
        :attr:`checkout_branch_requested` and closes the popup.
        """
        if self._branch_popup is not None:
            self._hide_branch_popup()
        # Apply the same same-name / ``*/HEAD`` suppression the
        # chip column uses — without it the popup would reveal
        # ``origin/main`` (duplicate of the local main) and
        # ``origin/HEAD`` (synthetic fetch marker) right next to
        # the local main row, exactly the "main, HEAD, main"
        # symptom the user reported.
        branches = self._branches_at_row_visible(row_sha)
        if not branches:
            return
        # A popup with a single entry is redundant — the chip
        # itself already shows that one branch. Skipping the
        # popup here also avoids a flash of an empty-feeling
        # dropdown when the filter collapses
        # ``[main, origin/main]`` down to ``[main]``.
        if len(branches) < 2:
            return
        popup = BranchStackPopup(
            parent=self,
            branches=branches,
            anchor_rect=anchor,
            global_pos=self.mapToGlobal(anchor.bottomLeft()),
            theme=self._theme,
        )
        popup.branch_selected.connect(self._on_branch_popup_select)
        popup.show()
        self._branch_popup = popup
        self._branch_popup_row_sha = row_sha
        self._branch_popup_anchor = QRect(anchor)
        # Install a global mouse-move filter as a second line of
        # defence. ``leaveEvent`` on the popup is the primary
        # trigger, but it can fail to fire when the cursor jumps
        # (drag-to-another-screen, focus restore from another
        # app, …) — the ``QEvent.MouseMove`` filter below notices
        # the cursor outside both the popup and the source chip
        # and tears the popup down anyway.
        if QApplication.instance() is not None:
            QApplication.instance().installEventFilter(popup)

    def _hide_branch_popup(self) -> None:
        """Tear down the hover-popup if one is currently visible."""
        popup = self._branch_popup
        if popup is None:
            return
        try:
            popup.close()
        except Exception:
            pass
        # ``BranchStackPopup`` schedules itself for deletion in
        # its own close path; clearing the reference here just
        # releases our handle.
        self._branch_popup = None
        self._branch_popup_row_sha = None
        self._branch_popup_anchor = None

    def _on_branch_popup_select(self, full_name: str) -> None:
        """Handle a branch picked from the hover-popup."""
        self._hide_branch_popup()
        if full_name:
            self.checkout_branch_requested.emit(full_name)

    def _on_hover_popup_timer(self) -> None:
        """Slot invoked when the hover-popup debounce elapses.

        Re-validates the cached chip/row before opening the popup
        — the user may have moved the cursor away in the meantime,
        or the graph may have been rebuilt between the timer
        scheduling and the timer firing.  Both produce a quiet
        no-op so a race never opens a stale popup.
        """
        chip = self._popup_hover_chip
        row_sha = self._popup_hover_row_sha
        if chip is None or not row_sha:
            return
        # The chip's row might have been replaced by a new graph
        # update — confirm the row still exists before opening.
        if self._branch_group_size(row_sha) < 2:
            return
        # No hidden siblings *after* the same-name / ``*/HEAD``
        # filter — the popup would just list the single visible
        # branch the chip already shows. ``hidden_count`` is
        # written by :meth:`_draw_branch_chips` against the
        # filtered list, so it is the right value to consult.
        if chip.get("hidden_count", 0) <= 0:
            return
        # Already showing a popup for the same row — nothing to do.
        if self._branch_popup_row_sha == row_sha:
            return
        anchor = QRect(chip.get("rect") or QRect(0, 0, 0, 0))
        if anchor.isNull():
            return
        anchor = anchor.united(chip.get("count_rect", QRect())).translated(-self._h_scrolls[0], 0)
        self._show_branch_popup(row_sha, anchor)

    # ------------------------------------------------------------------
    # painting
    # ------------------------------------------------------------------

    def paintEvent(self, event) -> None:  # noqa: N802
        self._branch_chip_rects.clear()
        self._ref_rects.clear()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor(self._cfg.background_color))
        hh = self._cfg.header_height
        height = self._body_bottom - hh
        ranges = self._col_ranges()
        self._draw_header(painter, ranges)
        painter.save()
        painter.setClipRect(0, hh, self.width(), height)
        self._draw_row_backgrounds(painter)
        self._draw_metadata(painter)
        painter.restore()
        for col, (left, right) in enumerate(ranges):
            if right <= left:
                continue
            painter.save()
            clip_right = self._metadata_columns()[2] if self._compact and col == 2 else right
            painter.setClipRect(left, hh, clip_right - left, height)
            painter.translate(-self._h_scrolls[col], 0)
            if col == 0:
                self._draw_branch_column(painter, hh, left, right)
            elif col == 1:
                self._draw_graph_column(painter, hh, left, right)
            else:
                for row, cy in self._visible_nodes():
                    shift = self._label_shift(row)
                    self._draw_commit_text(painter, row, left, clip_right if shift else right,
                                           cy - shift)
            painter.restore()
        if self._trace_shas and self._trace_motion.currentValue():
            dim = QColor(self._theme.bg)
            dim.setAlphaF(0.65 * self._trace_motion.currentValue())
            painter.save()
            painter.setClipRegion(self._dimmed_region())
            painter.fillRect(0, hh, self.width(), height, dim)
            painter.restore()
        if self._dragging_divider >= 0:
            x = self._dividers[self._dragging_divider]
            painter.fillRect(x, 0, 1, self._body_bottom, QColor(self._theme.accent))

    def _draw_header(self, painter: QPainter, ranges: list[tuple[int, int]]) -> None:
        hh = self._cfg.header_height
        painter.fillRect(0, 0, self.width(), hh, QColor(self._cfg.header_bg_color))
        painter.fillRect(0, hh - 1, self.width(), 1, QColor(self._theme.border))
        for x in self._dividers[1 if self._compact else 0:]:
            painter.fillRect(x, 11, 1, hh - 22, QColor(self._theme.border))
        painter.setFont(self._label_font)
        painter.setPen(self._secondary_text())
        if not self._compact:
            toolbar_icon("branch", color=painter.pen().color().name()).paint(
                painter, QRect(10, hh // 2 - 8, 16, 16),
            )
        align = Qt.AlignmentFlag
        for i, label in enumerate(("Branches", "Graph", "Commit message")):
            if self._compact and i == 0:
                continue
            start, end = ranges[i]
            offset = 31 if i == 0 else 8
            width = max(0, end - start - offset - 3)
            if i == 2 and width < self._label_metrics.horizontalAdvance(label):
                label = "Commit"
            if i == 1:
                rect = QRect(start, 0, end - start, hh)
                if self._label_metrics.horizontalAdvance(label) + 6 <= rect.width():
                    painter.drawText(rect, align.AlignCenter, label)
                else:
                    icon = toolbar_icon("commit", color=painter.pen().color().name())
                    icon.paint(painter, QRect(rect.center().x() - 9, hh // 2 - 9, 18, 18))
            else:
                painter.drawText(
                    QRect(start + offset, 0, width, hh), align.AlignVCenter,
                    self._label_metrics.elidedText(label, Qt.TextElideMode.ElideRight, width),
                )
        author, day, end = self._metadata_columns()
        if day - author > 36:
            rect = QRect(author + 6, 0, day - author - 6, hh)
            painter.drawText(rect, align.AlignVCenter, "Author")
        if day < end:
            painter.drawText(
                QRect(day, 0, end - day - 8, hh), align.AlignRight | align.AlignVCenter, "Date",
            )

    def _secondary_text(self) -> QColor:
        return _blend(QColor(self._theme.text_dim), QColor(self._theme.text), 0.4)

    def _row_y(self, row: int) -> float:
        return self._cfg.header_height + self._cfg.row_height * row - self._scroll_offset

    def _column_left_x(self) -> float:
        return self._dividers[0] + self._cfg.graph_left_padding

    def _column_center_x(self) -> float:
        return (self._dividers[0] + self._dividers[1]) / 2

    def _column_width(self) -> float:
        return self._dividers[1] - self._dividers[0]

    # ------------------------------------------------------------------
    # cell-based graph rendering
    # ------------------------------------------------------------------

    def _lane_x(self, lane: int, lane_w: float) -> float:
        """X coordinate for *lane* (0-indexed), aligned to the left edge of
        the graph column with ``graph_left_padding`` indent."""
        return self._column_left_x() + lane * lane_w

    def _draw_cells(self, painter: QPainter, header_h: int) -> None:
        """Draw the graph using cell data from each row."""
        dh = self._cfg.row_height
        nr = self._cfg.node_radius
        ew = self._cfg.edge_width
        col_left = self._column_left_x()
        lane_w = self._cfg.lane_width

        # Cells that DO NOT contribute a downward vertical segment. They
        # must be excluded from ``prev_occupied`` (which feeds the next
        # iteration's pipe-drawing check) — otherwise a sibling in the
        # next row at the same lane ends up with a stray pipe dangling
        # into the empty area below.
        #
        # * ``MERGE_RIGHT`` / ``MERGE_LEFT`` / ``TEE_UP`` are drawn with
        #   a vertical segment that goes UP from the commit centre
        #   only. They terminate a connector that arrived from the row
        #   above and do not start a continuation into the row below.
        # * ``HORIZONTAL`` has no vertical at all — it is a pure
        #   horizontal line that crosses a connector mid-flight.
        _downward_strip = (
            _T_MERGE_RIGHT,
            _T_MERGE_LEFT,
            _T_TEE_UP,
            _T_HORIZONTAL,
        )

        # Include the adjacent lanes so bends can enter from outside the clip.
        first_slot, end_slot = 0, None
        if painter.hasClipping():
            clip = painter.clipBoundingRect()
            first_slot = 2 * max(0, int((clip.left() - col_left) // lane_w) - 1)
            end_slot = 2 * (int((clip.right() - col_left) // lane_w) + 2)

        prev_occupied: set[int] = set()
        visible = self._visible_rows()
        for row_idx in range(max(0, visible.start - 1), min(len(self._rows), visible.stop + 1)):
            row_data = self._rows[row_idx]
            y_center = self._row_y(row_idx) + dh / 2
            cells = row_data.get("cells", [])
            lane = row_data.get("lane", 0)

            slots = range(first_slot, len(cells) if end_slot is None else min(end_slot, len(cells)))
            cur_occupied: set[int] = set()
            outgoing: set[int] = set()
            for ci in slots:
                kind = cells[ci].get("t", _T_EMPTY)
                if kind == _T_EMPTY:
                    continue
                cur_occupied.add(ci // 2)
                if kind not in _downward_strip:
                    outgoing.add(ci // 2)
            if row_data.get("commit") is not None or row_data.get("is_uncommitted"):
                cur_occupied.add(lane)
                outgoing.add(lane)

            if row_idx > 0:
                prev_y_center = self._row_y(row_idx - 1) + dh / 2
                common = prev_occupied & cur_occupied
                # The bridge pipe inherits its colour from the lane
                # *above* — the cell in the previous row at the same
                # lane — so a WIP/stash colour that the lane tracks
                # near HEAD flows down toward the root rather than
                # being overwritten by the root's fork-connector
                # colour.  Falls back to the current row's cell
                # colour when the previous row has no cell at this
                # lane (should not happen in practice, but defensive).
                previous = self._rows[row_idx - 1]
                prev_cells = previous.get("cells", [])
                auxiliary = _row_kind(previous) in ("wip", "stash")
                for li in common:
                    x = self._lane_x(li, lane_w)
                    # Two adjacent slots represent a lane. Looking at just those slots
                    # keeps the cost linear even when hundreds of lanes cross a row.
                    clr_idx = row_data.get("color_index", 0) if li == lane else 0
                    start = li * 2
                    for cell in prev_cells[start:start + 2] + cells[start:start + 2]:
                        kind = cell.get("t", _T_EMPTY)
                        if kind == _T_EMPTY:
                            continue
                        clr_idx = cell.get("c", 0)
                        if kind in (_T_HORIZONTAL_PIPE, _T_TEE_RIGHT, _T_TEE_LEFT,
                                    _T_TEE_UP, _T_BRANCH_LEFT) and cell.get("p") is not None:
                            clr_idx = cell["p"]
                        break
                    clr = _cell_color(clr_idx, self._theme)
                    pen = QPen(clr, ew, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap)
                    # The ends of bends already reach the row boundary. Extending a
                    # straight bridge into the bend would leave a short vertical spur.
                    above = prev_cells[start].get("t") if start < len(prev_cells) else None
                    below = cells[start].get("t") if start < len(cells) else None
                    top = dh / 2 if above in (_T_BRANCH_LEFT, _T_BRANCH_RIGHT) else nr
                    bottom = dh / 2 if below in (_T_MERGE_LEFT, _T_MERGE_RIGHT) else nr
                    a = QPointF(x, prev_y_center + top)
                    b = QPointF(x, y_center - bottom)
                    if auxiliary and li == previous.get("lane", 0):
                        # The first segment out of a WIP or stash marker is dashed.
                        # Keep a faint continuous line underneath for lane tracking.
                        faint = QColor(clr)
                        faint.setAlpha(48)
                        pen.setColor(faint)
                        painter.setPen(pen)
                        painter.drawLine(a, b)
                        pen.setColor(clr)
                        pen.setDashPattern([2, 2])
                        pen.setDashOffset(1 - (dh / 2 - top) / ew)
                    painter.setPen(pen)
                    painter.drawLine(a, b)

            prev_occupied = outgoing

            # Bottommost row has no row below; cap the downward
            # extent of every cell so fork connectors (``TEE_RIGHT``,
            # ``TEE_LEFT``, ``HORIZONTAL_PIPE``) and branch starts
            # (``BRANCH_RIGHT``, ``BRANCH_LEFT``) do not draw a stub
            # dangling into the empty space below the root commit.
            bot_half_h = nr if row_idx == len(self._rows) - 1 else None
            hollow = _row_kind(row_data) in ("wip", "stash")
            if hollow:
                # Keep lines and bends out of the transparent WIP and stash circles.
                painter.save()
                clip = QPainterPath()
                clip.addRect(
                    painter.clipBoundingRect() if painter.hasClipping() else QRectF(self.rect())
                )
                radius = self._cfg.wip_node_radius
                center = QPointF(self._lane_x(lane, lane_w), int(y_center))
                clip.addEllipse(center, radius, radius)
                painter.setClipPath(clip, Qt.ClipOperation.IntersectClip)
            _draw_cell_row(
                painter,
                cells,
                col_left,
                lane_w,
                y_center,
                dh,
                ew,
                nr,
                bottom_half_h=bot_half_h,
                theme=self._theme,
                node_lane=lane if _row_sha(row_data) else None,
                slots=slots,
            )
            if hollow:
                painter.restore()

    def _draw_row_backgrounds(self, painter: QPainter) -> None:
        dh = self._cfg.row_height
        amount = self._hover_motion.currentValue()
        for i in self._visible_rows():
            sha = _row_sha(self._rows[i])
            if not sha:
                continue
            y = int(self._row_y(i))
            selected = sha == self._selected_sha or sha in self._selected_shas
            if selected:
                painter.fillRect(0, y, self.width(), dh, QColor(self._cfg.selected_bg_color))
                painter.fillRect(0, y, 3, dh, QColor(self._theme.link))
            elif sha in (self._hovered_sha, self._previous_hover):
                opacity = (amount if sha == self._hovered_sha
                           else (1.0 - amount) * self._previous_strength)
                color = QColor(self._cfg.hover_bg_color)
                color.setAlphaF(opacity)
                painter.fillRect(0, y, self.width(), dh, color)
            if sha == self._pressed_sha:
                pressed = QColor(self._theme.link)
                pressed.setAlphaF(self._press_motion.currentValue() * 0.15)
                painter.fillRect(0, y, self.width(), dh, pressed)

    def _draw_metadata(self, painter: QPainter) -> None:
        author, day, end = self._metadata_columns()
        if day == end:
            return
        today = date.today()
        dim = self._secondary_text()
        align = Qt.AlignmentFlag
        painter.setFont(self._label_font)
        for i in self._visible_rows():
            row = self._rows[i]
            data = row.get("commit") or row
            cy = int(self._row_y(i) + self._cfg.row_height / 2)
            cy += self._label_shift(row)
            when = ("Now" if _row_kind(row) == "wip"
                    else history_date(data.get("author_time"), today))
            painter.setPen(dim)
            painter.drawText(
                QRect(day, cy - 15, end - day - 8, 30), align.AlignRight | align.AlignVCenter, when,
            )
            name = data.get("author_name") or data.get("author_email") or ""
            if author == day or not name.strip():
                continue
            words = name.split()
            initials = (words[0][0] + words[-1][0] if len(words) > 1 else words[0][:2]).upper()
            color = _cell_color(_pick_branch_color(data.get("author_email") or name), self._theme)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(_blend(QColor(self._theme.bg_panel), color, 0.21))
            box = QRect(author + 6, cy - 11, 22, 22)
            painter.drawEllipse(box)
            painter.setFont(self._initial_font)
            painter.setPen(_label_ink(color, self._theme))
            painter.drawText(box, align.AlignCenter, initials)
            painter.setFont(self._label_font)
            if (width := day - author - 36) > 0:
                painter.setPen(dim)
                painter.drawText(
                    QRect(author + 34, cy - 15, width, 30), align.AlignVCenter,
                    self._label_metrics.elidedText(words[0], Qt.TextElideMode.ElideRight, width),
                )

    def _label_shift(self, row: dict) -> int:
        if self._compact and (row.get("branch_refs") or row.get("refs")
                              or _row_kind(row) in ("stash", "wip")):
            return self._cfg.row_height // 4 - 1
        return 0

    def _visible_nodes(self):
        for i in self._visible_rows():
            row = self._rows[i]
            if _row_sha(row):
                yield row, int(self._row_y(i) + self._cfg.row_height / 2)

    def _draw_branch_column(self, painter: QPainter, hh: int, left: int, right: int) -> None:
        for row, cy in self._visible_nodes():
            self._draw_branch_chips(painter, row, cy + self._label_shift(row), right)

    def _draw_graph_column(self, painter: QPainter, hh: int, left: int, right: int) -> None:
        # Leaders sit behind the pipes so they never recolour an unrelated crossing lane.
        for row, cy in self._visible_nodes():
            if not self._compact and (row.get("branch_refs") or row.get("refs")
                                      or _row_kind(row) in ("stash", "wip")):
                cx = int(self._lane_x(row.get("lane", 0), self._cfg.lane_width))
                self._leader(
                    painter, left + self._h_scrolls[1], cx - 7, cy, _marker_color(row, self._theme),
                )
        self._draw_cells(painter, hh)
        for row, cy in self._visible_nodes():
            self._draw_graph_node(painter, row, cy)

    def _draw_branch_chips(self, painter: QPainter, row: dict, cy: int, right: int) -> None:
        sha = _row_sha(row)
        labels = list(_other_labels(row))
        branches = row.get("branch_refs", [])
        if not branches and not labels:
            return
        visible, suffixes, width = self._branch_layout(branches)
        hidden_count = max(0, len(visible) - 1)
        extra = self._indicator_width(hidden_count) if hidden_count else 0
        counter_width = extra + 4 if extra else 0
        start = self._dividers[1] + 8 if self._compact else 6
        if not self._h_scrolls[0]:
            width = min(width, max(36, right - start - counter_width - 7))
        total = width + counter_width + sum(self._label_width(label) + 6 for label, _ in labels)
        x = start if self._compact else max(start, right - total - 7)
        height = self._cfg.chip_height
        top = cy - height // 2
        if visible:
            primary = visible[0]
            is_remote = primary.get("is_remote")
            worktree = primary.get("worktree_path") and not is_remote
            glyph = ("check" if primary.get("is_head") else "cloud" if is_remote
                     else "folder" if worktree else "branch")
            box = QRect(x, top, width, height)
            name = primary["name"]
            color = _cell_color(_pick_branch_color(name), self._theme)
            active = self._trace_branch == name
            hover = self._chip_motion.currentValue() if self._hover_chip == name else 0.0
            self._draw_chip(painter, box, name, glyph, color, suffixes, active, hover)
            x += width
            count_rect = QRect()
            if extra:
                x += 4
                count_rect = QRect(x, top, extra, height)
                self._draw_chip(
                    painter, count_rect, f"+{hidden_count}", "", QColor(self._theme.text_dim),
                    [], False, hover,
                )
                x += extra
            for index, branch in enumerate(visible):
                display = _branch_display_name(branch)
                remote = bool(branch.get("is_remote"))
                key = (sha, display)
                if key in self._branch_chip_rects:
                    key = (sha, branch["name"])
                self._branch_chip_rects[key] = {
                    "rect": box if not index else QRect(),
                    "count_rect": count_rect if not index else QRect(),
                    "is_remote": remote,
                    "is_remote_only": remote,
                    "is_head": bool(branch.get("is_head")),
                    "worktree_path": branch.get("worktree_path") if not remote else None,
                    "full_name": branch["name"],
                    "display": display,
                    "row_sha": sha,
                    "hidden_count": hidden_count if not index else 0,
                }
        for label, icon in labels:
            if x > start or visible:
                x += 6
            tag_w = self._label_width(label)
            if not self._h_scrolls[0] and x + 52 < right:
                tag_w = min(tag_w, right - x - 7)
            box = QRect(x, top, tag_w, height)
            self._ref_rects[sha, label] = box
            color = (QColor(self._theme.graph_stash) if icon in ("tag", "archive")
                     else _row_color(row, self._theme))
            active = self._trace_ref == (sha, label)
            hover = (self._chip_motion.currentValue() if self._hover_chip == label
                     and sha in (self._hovered_sha, self._previous_hover) else 0.0)
            self._draw_chip(painter, box, label, icon, color, [], active, hover)
            x += box.width()
        end = right + self._h_scrolls[0]
        if x < end and not self._compact:
            self._leader(painter, x + 2, end, cy, _marker_color(row, self._theme))

    def _draw_chip(
        self, painter: QPainter, box: QRect, label: str, glyph: str, color: QColor,
        suffixes: list[str], active: bool, hover: float,
    ) -> None:
        painter.save()
        painter.setClipRect(box, Qt.ClipOperation.IntersectClip)
        ink = _label_ink(color, self._theme)
        bg = QColor(self._theme.bg)
        fill = _blend(bg, color, 0.14 + hover * 0.14)
        stroke = _blend(bg, color, 0.45 + hover * 0.4)
        if active:
            stroke = color
        if glyph in ("branch", "cloud", "check", "folder"):
            fill, text = self._theme.ref_colors(color)
            ink = QColor(text)
            fill = _blend(fill, color, hover * 0.12)
        if glyph == "cloud":
            fill.setAlpha(175)
        if self._pressed_sha and hover:
            fill = _blend(fill, color, self._press_motion.currentValue() * 0.2)
        painter.setBrush(fill)
        painter.setPen(QPen(stroke, 1.5 if active else 1.0))
        painter.drawRoundedRect(QRectF(box).adjusted(0.5, 0.5, -0.5, -0.5), 4, 4)
        size = self._cfg.branch_icon_size
        x = box.x() + 8
        iy = box.y() + (box.height() - size) // 2
        if glyph:
            toolbar_icon(glyph, color=ink.name()).paint(painter, QRect(x, iy, size, size))
            x += size + 4
        painter.setFont(self._label_font)
        painter.setPen(ink)
        if glyph:
            available = box.width() - 16 - (1 + len(suffixes)) * (size + 4)
            label = self._label_metrics.elidedText(
                label, Qt.TextElideMode.ElideMiddle, max(0, available),
            )
            painter.drawText(QRect(x, box.y(), max(0, available), box.height()),
                             Qt.AlignmentFlag.AlignVCenter, label)
        else:
            painter.drawText(box, Qt.AlignmentFlag.AlignCenter, label)
        x += self._label_metrics.horizontalAdvance(label) + 4
        for icon in suffixes:
            toolbar_icon(icon, color=ink.name()).paint(painter, QRect(x, iy, size, size))
            x += size + 4
        painter.restore()

    @staticmethod
    def _leader(painter: QPainter, start: int, end: int, cy: int, color: QColor) -> None:
        if start >= end:
            return
        pen = _icon_pen(color, 1.35)
        pen.setDashPattern([1.3, 2.4])
        painter.setPen(pen)
        painter.drawLine(start, cy, end, cy)

    def _draw_graph_node(self, painter: QPainter, row: dict, cy: int) -> None:
        cx = int(self._lane_x(row.get("lane", 0), self._cfg.lane_width))
        sha = _row_sha(row)
        kind = _row_kind(row)
        color = _marker_color(row, self._theme)
        selected = sha == self._selected_sha or sha in self._selected_shas
        center = QPointF(cx, cy)
        bg = QColor(self._cfg.selected_bg_color if selected else self._theme.bg)
        if not selected and sha in (self._hovered_sha, self._previous_hover):
            alpha = self._hover_motion.currentValue()
            strength = (alpha if sha == self._hovered_sha
                        else (1.0 - alpha) * self._previous_strength)
            bg = _blend(bg, QColor(self._cfg.hover_bg_color), strength)
        painter.save()
        if selected:
            painter.setBrush(bg)
            painter.setPen(_icon_pen(color, 1.5))
            painter.drawEllipse(center, 9.0, 9.0)
        painter.setBrush(bg)
        painter.setPen(_icon_pen(color, 2))
        if kind == "stash":
            painter.drawRoundedRect(QRectF(cx - 6, cy - 6, 12, 12), 2, 2)
            painter.setPen(_icon_pen(color, 1.5))
            painter.drawLine(cx - 5, cy - 2, cx + 5, cy - 2)
            painter.drawLine(cx - 1, cy + 2, cx + 1, cy + 2)
        elif kind == "wip":
            painter.drawEllipse(center, 6, 6)
            painter.setPen(_icon_pen(color, 1.6))
            painter.drawLine(cx - 3, cy, cx + 3, cy)
            painter.drawLine(cx, cy - 3, cx, cy + 3)
        elif _is_merge(row):
            painter.translate(center)
            painter.rotate(45)
            painter.drawRoundedRect(QRectF(-4.5, -4.5, 9, 9), 1.2, 1.2)
        else:
            painter.setPen(_icon_pen(bg, 1.2))
            painter.setBrush(color)
            painter.drawEllipse(center, 5.3, 5.3)
            if sha == self._head_sha:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(bg)
                painter.drawEllipse(center, 2.3, 2.3)
        painter.restore()

    def _draw_commit_text(
        self, painter: QPainter, row: dict, left: int, right: int, cy: int,
    ) -> None:
        subject = _display_subject(row)
        if not subject:
            return
        x = left + 8
        if _is_merge(row):
            self._draw_merge_icon(painter, x, cy)
            x += 21
        painter.setPen(QColor(self._cfg.text_color))
        painter.setFont(self.font())
        fm = self.fontMetrics()
        baseline = cy + (fm.ascent() - fm.descent()) // 2
        available = max(0, right - x - 10 + self._h_scrolls[2])
        counts = self._line_counts() if _row_sha(row) == "WIP" else None
        if counts is not None:
            stats = self._label_metrics.horizontalAdvance(f"+{counts[0]}  −{counts[1]}") + 16
            if available >= stats + 54:
                available -= stats
            elif not self._h_scrolls[2]:
                counts = None
        if _row_sha(row) == "WIP" and (self._compact or fm.horizontalAdvance(subject) > available):
            subject = subject.replace(" changed file", " file")
        subject = fm.elidedText(subject, Qt.TextElideMode.ElideRight, available)
        painter.drawText(x, baseline, subject)
        if counts is not None:
            x += fm.horizontalAdvance(subject) + 10
            painter.setFont(self._label_font)
            for label, color in ((f"+{counts[0]}", self._theme.success),
                                 (f"−{counts[1]}", self._theme.danger)):
                painter.setPen(QColor(color))
                painter.drawText(x, baseline, label)
                x += self._label_metrics.horizontalAdvance(label) + 8

    def _draw_merge_icon(self, painter: QPainter, x: int, cy: int) -> None:
        painter.save()
        painter.setPen(_icon_pen(self._secondary_text(), 1.25))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawLine(x + 3, cy - 3, x + 3, cy + 3)
        path = QPainterPath(QPointF(x + 4, cy - 3))
        path.cubicTo(x + 5, cy + 1, x + 12, cy - 2, x + 12, cy + 3)
        painter.drawPath(path)
        for dx, dy in ((3, -5), (3, 5), (12, 5)):
            painter.drawEllipse(QPointF(x + dx, cy + dy), 2, 2)
        painter.restore()

    def _trace_ancestors(self, tip: str) -> None:
        """Index the loaded ancestry and the lanes crossing unrelated rows."""
        self._trace_shas.clear()
        self._trace_spans.clear()
        pending = [tip]
        while pending:
            sha = pending.pop()
            if sha in self._trace_shas or (start := self._row_indices.get(sha)) is None:
                continue
            self._trace_shas.add(sha)
            row = self._rows[start]
            source = row.get("lane", 0)
            for parent in _row_parents(row):
                end = self._row_indices.get(parent)
                if end is None:
                    continue
                pending.append(parent)
                if end <= start + 1:
                    continue
                target = self._rows[end]
                lane = target.get("lane", 0)
                # A merge bend at the bottom carries the source lane all the way
                # to the parent. Otherwise the connection follows the parent lane.
                cells = target.get("cells", ())
                if 2 * source < len(cells) and cells[2 * source].get("t") in (
                    _T_MERGE_LEFT, _T_MERGE_RIGHT,
                ):
                    lane = source
                self._trace_spans.setdefault(lane, []).append((end, start + 1))
        for spans in self._trace_spans.values():
            spans.sort()

    def _dimmed_region(self) -> QRegion:
        """Keep traced edges bright between their endpoints, including while scrolling."""
        visible = self._visible_rows()
        dh = self._cfg.row_height
        region = QRegion()
        for i in visible:
            sha = _row_sha(self._rows[i])
            if (sha and sha not in self._trace_shas and sha != self._hovered_sha
                    and sha != self._selected_sha and sha not in self._selected_shas):
                region |= QRect(0, int(self._row_y(i)), self.width(), dh)
        left, right = self._dividers
        width = self._cfg.edge_width
        for lane, spans in self._trace_spans.items():
            x = int(self._lane_x(lane, self._cfg.lane_width)) - self._h_scrolls[1]
            if not left <= x < right:
                continue
            for idx in range(bisect_left(spans, (visible.start + 1,)), len(spans)):
                end, start = spans[idx]
                if start >= visible.stop:
                    break
                y = int(self._row_y(start))
                region -= QRect(x - width // 2, y, width, (end - start) * dh)
        return region

    def _toggle_trace(self, sha: str, name: str, *, branch: bool) -> None:
        ref = None if branch else (sha, name)
        if self._trace_ref == ref and (not branch or self._trace_branch == name):
            self._clear_trace()
            return
        self._trace_ref = ref
        self._trace_branch = name if branch else ""
        self._trace_ancestors(sha)
        self._footer.set_trace(name)
        transition(self, self._trace_motion, True)
        self.update()

    def _clear_trace(self) -> None:
        self._trace_ref = None
        self._trace_branch = ""
        self._footer.set_trace("")
        transition(self, self._trace_motion, False)
        self._finish_trace()
        self.update()

    def _finish_trace(self) -> None:
        if not self._trace_motion.currentTime():
            self._trace_shas.clear()
            self._trace_spans.clear()

    def _update_motion(self) -> None:
        for sha in (self._hovered_sha, self._previous_hover, self._pressed_sha):
            if sha and (i := self._row_indices.get(sha)) is not None:
                self.update(0, int(self._row_y(i)), self.width(), self._cfg.row_height)

    def _reset_motion(self) -> None:
        self._popup_show_timer.stop()
        self._hover_motion.stop()
        self._chip_motion.stop()
        self._press_motion.stop()
        self._hover_motion.setCurrentTime(0)
        self._chip_motion.setCurrentTime(0)
        self._press_motion.setCurrentTime(0)
        self._previous_hover = self._hovered_sha = self._pressed_sha = None
        self._hover_chip = None
        self._pressed_ref = None
        self._press_down = False

    def _set_hover(self, sha: str | None, chip: dict | None) -> None:
        name = chip["full_name"] if chip else None
        if sha != self._hovered_sha:
            self._update_motion()
            self._previous_strength = self._hover_motion.currentValue()
            self._previous_hover = self._hovered_sha
            self._hovered_sha = sha
            self._hover_motion.stop()
            self._hover_motion.setCurrentTime(0)
            transition(self, self._hover_motion, True)
            self._update_motion()
        if name and self._hover_chip != name:
            self._chip_motion.stop()
            self._chip_motion.setCurrentTime(0)
            self._hover_chip = name
        transition(self, self._chip_motion, bool(name))

    def _start_press(self, sha: str) -> None:
        self._press_down = True
        self._pressed_sha = sha
        self._popup_show_timer.stop()
        transition(self, self._press_motion, True)

    def _finish_press(self) -> None:
        if not self._press_down and self._press_motion.currentTime():
            transition(self, self._press_motion, False)
        elif not self._press_down:
            self._update_motion()
            self._pressed_sha = None

    def _leave_rows(self) -> None:
        self._set_hover(None, None)
        self._popup_show_timer.stop()

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._leave_rows()
        super().leaveEvent(event)

    def event(self, event) -> bool:
        if event.type() == QEvent.Type.ToolTip:
            x, y = event.pos().x(), event.pos().y()
            if sha := self._hit_test_commit(x, y):
                row = self._row_by_sha(sha)
                data = row.get("commit") or row
                names = [b["name"] for b in row.get("branch_refs", ())]
                names.extend(row.get("refs", ()))
                parts = [
                    _display_subject(row), sha, data.get("author_name"), data.get("author_email"),
                    history_date(data.get("author_time"), date.today(), detailed=True),
                    " · ".join(names),
                ]
                if sha == "WIP" and self._line_counts() is not None:
                    parts.append("Added and removed lines across staged and unstaged changes")
                tip = "<br>".join(escape(s) for s in parts if s)
                QToolTip.showText(event.globalPos(), tip, self)
                return True
            QToolTip.hideText()
        return super().event(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        # A left-click anywhere closes the open hover-popup; the
        # chip hit-test below will still emit its signal for chips,
        # so the click is not "swallowed" by the closing gesture.
        if self._branch_popup is not None:
            self._hide_branch_popup()
        x, y = event.pos().x(), event.pos().y()
        hh = self._cfg.header_height

        di = self._divider_at(x)
        if di >= 0:
            self._dragging_divider = di
            self._drag_start_x = x
            self._drag_start_div = self._dividers[di]
            self.setCursor(Qt.CursorShape.SplitHCursor)
            event.accept()
            return

        # A click on a branch chip must not be interpreted as a commit
        # selection — the branch and commit gestures live in different
        # widgets conceptually, even though they share a row.  Stash
        # the press state so :meth:`mouseMoveEvent` can promote a
        # longer move into a branch-chip drag.
        chip = self._branch_chip_at(x, y) if y >= hh else None
        if chip is not None:
            self._start_press(chip["row_sha"])
            if chip["count_rect"].contains(x + self._h_scrolls[0], y):
                self._popup_show_timer.stop()
                anchor = chip["rect"].united(chip["count_rect"]).translated(-self._h_scrolls[0], 0)
                self._show_branch_popup(chip["row_sha"], anchor)
                self._press_down = False
                event.accept()
                return
            self._drag_press_chip = chip
            self._drag_press_pos = event.pos()
            event.accept()
            return

        if (ref := self._ref_at(x, y)) is not None:
            self._pressed_ref = ref
            self._start_press(ref[0])
            event.accept()
            return

        if y >= hh:
            sha = self._hit_test_commit(x, y)
            if sha is not None:
                self._start_press(sha)
                first = self._comparison.first_sha if self._comparison else None
                if (
                    first and first != sha
                    and event.modifiers() == Qt.KeyboardModifier.ControlModifier
                    and self._is_commit_row(sha)
                ):
                    self._request_comparison(first, sha, self._comparison.first_ref)
                    event.accept()
                    return
                if (
                    event.modifiers() & Qt.KeyboardModifier.ShiftModifier
                    and self._selection_anchor is not None
                ):
                    self._extend_selection_to(sha)
                else:
                    self._selection_anchor = sha
                    self._selected_shas = [sha]
                self._selected_sha = sha
                self.update()
                self._view_model.select_commit(sha)
                self.commit_selected.emit(sha)
                event.accept()
                return

        super().mousePressEvent(event)

    def _extend_selection_to(self, sha: str) -> None:
        """Grow the multi-selection to cover ``_selection_anchor``..``sha``.

        The range follows the visible row order (newest first) and
        includes every row between the two ends; squash-side
        validation filters out rows that cannot participate.
        """
        idx_by_sha = {_row_sha(r): i for i, r in enumerate(self._rows)}
        anchor_idx = idx_by_sha.get(self._selection_anchor)
        target_idx = idx_by_sha.get(sha)
        if anchor_idx is None or target_idx is None:
            self._selection_anchor = sha
            self._selected_shas = [sha]
            return
        lo, hi = min(anchor_idx, target_idx), max(anchor_idx, target_idx)
        self._selected_shas = [
            row_sha
            for r in self._rows[lo : hi + 1]
            if (row_sha := _row_sha(r))
        ]

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        """Double-click on a branch chip → checkout the branch.

        Mirrors the left panel's behaviour: a quick double-click on a
        branch label is the conventional way to switch to it.  A
        double-click anywhere else falls through to the default
        press/release pair (commit selection).
        """
        if event.button() != Qt.MouseButton.LeftButton:
            super().mouseDoubleClickEvent(event)
            return
        x, y = event.pos().x(), event.pos().y()
        if y < self._cfg.header_height:
            super().mouseDoubleClickEvent(event)
            return
        chip = self._branch_chip_at(x, y)
        if chip is None:
            super().mouseDoubleClickEvent(event)
            return
        self.checkout_branch_requested.emit(chip["full_name"])
        event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._dragging_divider >= 0:
            dx = event.pos().x() - self._drag_start_x
            new_pos = self._drag_start_div + dx
            self._move_divider(self._dragging_divider, new_pos)
            self.update()
            event.accept()
            return

        # Promote a chip press into a drag once the cursor has moved
        # far enough.  Doing the threshold check here (rather than
        # relying on ``QDrag.start()`` alone) keeps short clicks
        # cheap and ensures the user gets a clear "this is now a
        # drag" affordance before :class:`QDrag` locks the mouse.
        if (
            self._drag_press_chip is not None
            and self._drag_press_pos is not None
            and self._drag_active_chip is None
        ):
            moved = (
                event.pos() - self._drag_press_pos
            ).manhattanLength() >= _DRAG_START_THRESHOLD_PX
            if moved:
                self._begin_chip_drag(self._drag_press_chip, self._drag_press_pos)
                # ``QDrag.exec`` blocks until the drag finishes; once
                # it returns, fall through so the rest of the move
                # handler can finish its bookkeeping.  We don't
                # ``return`` early because the ``exec`` already
                # handled the drag cursor / hotspot.

        x, y = event.pos().x(), event.pos().y()
        self._active_col = self._column_at(x, y)
        chip = self._branch_chip_at(x, y)
        ref = self._ref_at(x, y)
        if self._divider_at(x) >= 0:
            self.setCursor(Qt.CursorShape.SplitHCursor)
        elif chip is not None or ref is not None:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        target = {"full_name": ref[1]} if ref else chip
        self._set_hover(self._hit_test_commit(x, y), target)
        self._schedule_hover_popup(x, y)

        super().mouseMoveEvent(event)

    def _schedule_hover_popup(self, x: int, y: int) -> None:
        """Open the multi-branch popup after a brief hover debounce.

        Only schedules the popup when the cursor is on a chip whose
        row has more than one branch — single-branch chips keep the
        historic "double-click to switch" UX.  A pending timer is
        cancelled the moment the cursor leaves the chip, so the
        popup only opens once the user has actually paused on the
        chip.
        """
        chip = self._branch_chip_at(x, y)
        if chip is None:
            self._popup_show_timer.stop()
            return
        row_sha = chip.get("row_sha", "")
        if self._branch_group_size(row_sha) < 2:
            self._popup_show_timer.stop()
            return
        self._popup_hover_chip = chip
        self._popup_hover_row_sha = row_sha
        if not self._popup_show_timer.isActive():
            self._popup_show_timer.start()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self._dragging_divider = -1
        self._press_down = False
        if self._press_motion.state() == self._press_motion.State.Stopped:
            self._finish_press()
        if event.button() == Qt.MouseButton.LeftButton and self._drag_press_chip is not None:
            chip = self._branch_chip_at(event.pos().x(), event.pos().y())
            if (chip and self._drag_active_chip is None
                    and chip["full_name"] == self._drag_press_chip["full_name"]):
                self._toggle_trace(chip["row_sha"], chip["full_name"], branch=True)
        if self._pressed_ref and event.button() == Qt.MouseButton.LeftButton:
            if self._pressed_ref == self._ref_at(event.pos().x(), event.pos().y()):
                self._toggle_trace(*self._pressed_ref, branch=False)
            self._pressed_ref = None
        self._drag_press_chip = None
        self._drag_press_pos = None
        self._drag_active_chip = None
        self.setCursor(Qt.CursorShape.ArrowCursor)
        super().mouseReleaseEvent(event)

    # ------------------------------------------------------------------
    # branch chip drag-and-drop
    # ------------------------------------------------------------------

    def _begin_chip_drag(self, chip: dict, press_pos: QPoint) -> None:
        """Start a :class:`QDrag` carrying the chip's ref name.

        The drag payload is a :class:`QMimeData` with both a custom
        ``application/x-git-py-branch-chip`` type and the plain-text
        branch name; the custom type lets the drop handler tell a
        chip drag from any other drop the widget might one day
        accept, while the plain text keeps the drag useful when
        dropped onto a different widget that only knows text.

        ``exec`` is called synchronously (the call blocks until the
        drag finishes) so the cursor stays grabbed and the user's
        next move is delivered to the drop target. The post-drag
        cleanup resets the press state so the next press starts
        fresh.
        """
        mime = branch_mime_data(
            chip["full_name"], REMOTE_BRANCH if chip["is_remote"] else LOCAL_BRANCH,
        )
        self._popup_show_timer.stop()
        self._hide_branch_popup()
        drag = QDrag(self)
        drag.setMimeData(mime)
        # The pixmap is what the user sees dragged under the cursor.
        # ``render`` paints the chip's repainted region into a small
        # pixmap; a transparent ``QPixmap`` would also work but the
        # drag looks weird without feedback.
        pix = self.grab(
            QRect(
                chip["rect"].x() - self._h_scrolls[0],
                chip["rect"].y(),
                chip["rect"].width(),
                chip["rect"].height(),
            ),
        )
        if not pix.isNull():
            drag.setPixmap(pix)
            drag.setHotSpot(QPoint(pix.width() // 2, pix.height() // 2))

        self._drag_active_chip = chip
        # ``Qt.DropAction.CopyAction`` is the standard action for
        # payload-only drags where the source is not consumed by
        # the drop.  The user can still move the mouse freely and
        # cancel the drag with Esc.
        try:
            drag.exec(Qt.DropAction.CopyAction, Qt.DropAction.CopyAction)
        finally:
            self._stop_drag_scroll()
            self._reset_motion()
        # After the drag returns the user has released the mouse —
        # treat the press as fully consumed.  ``mouseReleaseEvent``
        # will fire too but the state is already cleared, so the
        # double-clear is a no-op.
        self._drag_press_chip = None
        self._drag_press_pos = None
        self._drag_active_chip = None

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        """Accept the drag if it carries a branch-chip payload."""
        if read_branch_mime(event.mimeData()):
            self._popup_show_timer.stop()
            self._hide_branch_popup()
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:  # noqa: N802
        """Accept the move so Qt shows the drop indicator."""
        if read_branch_mime(event.mimeData()):
            self._update_drag_scroll(event.position().toPoint())
            event.acceptProposedAction()
            return
        self._stop_drag_scroll()
        super().dragMoveEvent(event)

    def _update_drag_scroll(self, position: QPoint) -> None:
        top = self._cfg.header_height
        bottom = self._body_bottom
        margin = min(self._cfg.row_height * 2, max(1, (bottom - top) // 3))
        direction = 0
        if self.rect().contains(position):
            if position.y() < top + margin:
                direction = -1
            elif position.y() >= bottom - margin:
                direction = 1
        self._drag_scroll_direction = direction
        if direction:
            if not self._drag_scroll_timer.isActive():
                self._drag_scroll_timer.start()
        else:
            self._stop_drag_scroll()

    def _scroll_during_drag(self) -> None:
        step = max(1, self._cfg.row_height // 2)
        self._scrollbar.setValue(
            self._scrollbar.value() + self._drag_scroll_direction * step,
        )
        if self._drag_scroll_direction > 0:
            self._maybe_request_more_history(self._scrollbar.value())

    def _stop_drag_scroll(self) -> None:
        self._drag_scroll_timer.stop()
        self._drag_scroll_direction = 0

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        self._stop_drag_scroll()
        super().dragLeaveEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._stop_drag_scroll()
        self._reset_motion()
        self._trace_motion.stop()
        duration = self._trace_motion.duration() if self._trace_branch or self._trace_ref else 0
        self._trace_motion.setCurrentTime(duration)
        self._hide_branch_popup()
        super().hideEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        """Resolve the drop target and either act on it or ignore.

        Only drops that land on **another** branch chip produce a
        menu. Drops on the commit graph, the commit message or empty
        space are accepted (so Qt stops showing the "no drop" cursor)
        but produce no action — the user has to drop on a chip to
        indicate a target branch. The signal ``branch_dropped_on_branch``
        carries ``(source, target)`` so the ``MainWindow`` can wire
        it to the merge / rebase verbs without the widget having to
        know the VM's API.
        """
        self._stop_drag_scroll()
        payload = read_branch_mime(event.mimeData())
        if payload is None:
            super().dropEvent(event)
            return
        source, _kind = payload
        # Scroll updates are deferred paints; hit-test the current chip positions.
        self.repaint()
        target_chip = self._branch_chip_at(event.pos().x(), event.pos().y())
        if target_chip is None or target_chip["is_remote"]:
            event.acceptProposedAction()
            return
        if source == target_chip["display"]:
            # Dropping a chip on itself is a no-op — merging a
            # branch into itself never makes sense and showing a
            # menu would just confuse the user.
            event.acceptProposedAction()
            return
        event.acceptProposedAction()
        self.branch_dropped_on_branch.emit(source, target_chip["full_name"])

    def wheelEvent(self, event) -> None:  # noqa: N802
        mods = event.modifiers()
        delta_y = event.angleDelta().y()
        delta_x = event.angleDelta().x()
        if mods & Qt.KeyboardModifier.ShiftModifier or delta_x != 0:
            col = self._column_at(event.position().x(), event.position().y())
            bar = self._h_scrollbars[col]
            delta = delta_x or delta_y
            bar.setValue(bar.value() - delta // 3)
            event.accept()
            return
        delta = delta_y
        self._scrollbar.setValue(self._scrollbar.value() - delta // 3)

    def _column_at(self, x: float, y: float = 0) -> int:
        if self._compact and x >= self._dividers[1]:
            return 0 if self._branch_chip_at(int(x), int(y)) else 2
        for col, (left, right) in enumerate(self._col_ranges()):
            if left <= x < right:
                return col
        return min(self._active_col, 2)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        key = event.key()
        if key == Qt.Key.Key_Escape and (self._trace_branch or self._trace_ref):
            self._clear_trace()
            event.accept()
            return
        if key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            step = 1 if key == Qt.Key.Key_Down else -1
            index = self._row_indices.get(self._selected_sha, self._visible_rows().start - step)
            index += step
            while 0 <= index < len(self._rows):
                if sha := _row_sha(self._rows[index]):
                    self._select_target(sha)
                    top = self._row_y(index)
                    bottom = top + self._cfg.row_height
                    offset = (min(0, top - self._cfg.header_height)
                              + max(0, bottom - self._body_bottom))
                    self._scrollbar.setValue(self._scroll_offset + int(offset))
                    self._scroll_horizontal_to_lane(self._rows[index])
                    break
                index += step
            event.accept()
            return
        if key in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            col = min(max(self._active_col, 0), 2)
            bar = self._h_scrollbars[col]
            if bar.maximum() == 0:
                col = next(
                    (i for i, b in enumerate(self._h_scrollbars) if b.maximum() > 0),
                    col,
                )
                bar = self._h_scrollbars[col]
            step = 20 if key == Qt.Key.Key_Right else -20
            bar.setValue(bar.value() + step)
            event.accept()
            return
        if key == Qt.Key.Key_Home:
            col = min(max(self._active_col, 0), 2)
            self._h_scrollbars[col].setValue(0)
            event.accept()
            return
        if key == Qt.Key.Key_End:
            col = min(max(self._active_col, 0), 2)
            self._h_scrollbars[col].setValue(self._h_scrollbars[col].maximum())
            event.accept()
            return
        super().keyPressEvent(event)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._compact != (self.width() < _COMPACT_WIDTH):
            self._hide_branch_popup()
            self._apply_theme(self._theme)
            return
        self._fit_dividers()
        self._update_scrollbar()

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        """Child controls take over pointer events without a leave event on the table."""
        if event.type() == QEvent.Type.Enter and watched is not self._inline_editor:
            self._leave_rows()
        if (
            self._inline_editor is not None
            and watched is self._inline_editor
            and event.type() == QEvent.Type.KeyPress
        ):
            key_event = event
            if isinstance(key_event, QKeyEvent) and key_event.key() == Qt.Key.Key_Escape:
                self._close_inline_editor()
                return True
        return super().eventFilter(watched, event)

    def _move_divider(self, index: int, new_x: int) -> None:
        if index == 0:
            self._preferred_dividers[0] = max(80, min(new_x, self._dividers[1] - 60))
        else:
            self._preferred_dividers[0] = self._dividers[0]
            self._preferred_dividers[1] = max(self._dividers[0] + 60, min(new_x, self.width()))
        self._fit_dividers()
        self._update_scrollbar()

    def _hit_test_commit(self, x: int, y: int) -> str | None:
        if not self._cfg.header_height <= y < self._body_bottom:
            return None
        idx = (y - self._cfg.header_height + self._scroll_offset) // self._cfg.row_height
        return (_row_sha(self._rows[idx]) or None) if idx < len(self._rows) else None

    def _ref_at(self, x: int, y: int) -> tuple[str, str] | None:
        left, right = self._col_ranges()[0]
        if left <= x < right and self._cfg.header_height <= y < self._body_bottom:
            for key, rect in self._ref_rects.items():
                if rect.contains(x + self._h_scrolls[0], y):
                    return key
        return None

    def _branch_chip_at(self, x: int, y: int) -> dict | None:
        """Return the branch chip under widget coordinates ``(x, y)``.

        Returns ``None`` when the click is outside column 0 (the
        branch column) or did not land on a chip's rounded rect.  The
        chip dict has the keys ``rect`` (content-space :class:`QRect`),
        ``is_remote`` (bool), ``is_head`` (bool), ``full_name`` (the
        original ref name — e.g. ``"origin/main"`` for a remote ref),
        ``display`` (the chip's visible label — e.g. ``"main"``) and
        ``row_sha`` (the commit the chip is attached to).

        The hit-test iterates the cache values rather than looking up
        a key, because the cache is keyed by ``(row_sha, display)``
        but a click position is a point in widget coordinates — the
        only field that matters for "is the point in this chip's
        rect?" is the rect itself, which is identical regardless of
        the key.

        The hit-test converts the click x from widget coordinates to
        content coordinates by adding the current horizontal scroll
        of column 0; the rects stored by :meth:`_draw_branch_chips`
        are in content space (the painter is translated by
        ``-self._h_scrolls[0]`` before the chip is drawn).
        """
        if not self._cfg.header_height <= y < self._body_bottom:
            return None
        col_left, col_right = self._col_ranges()[0]
        if x < col_left or x >= col_right:
            return None
        content_x = x + self._h_scrolls[0]
        for chip_info in self._branch_chip_rects.values():
            if (chip_info["rect"].contains(content_x, y)
                    or chip_info["count_rect"].contains(content_x, y)):
                return chip_info
        return None

    def _row_by_sha(self, sha: str) -> dict | None:
        idx = self._row_indices.get(sha)
        return self._rows[idx] if idx is not None else None

    def _dump_graph(self) -> None:
        """Save a diagnostic JSON dump of the current graph layout."""
        rows_data: list[dict] = []
        for idx, row_data in enumerate(self._rows):
            commit = row_data.get("commit")
            cells_out: list[dict] = []
            for ci, cell in enumerate(row_data.get("cells", [])):
                t = cell.get("t", 0)
                cells_out.append(
                    {
                        "idx": ci,
                        "lane": ci // 2,
                        "type": t,
                        "color": cell.get("c", 0),
                        "pipe_color": cell.get("p"),
                    }
                )
            rows_data.append(
                {
                    "row": idx,
                    "lane": row_data.get("lane", 0),
                    "color_index": row_data.get("color_index", 0),
                    "branch_names": row_data.get("branch_names", []),
                    "is_head": row_data.get("is_head", False),
                    "is_uncommitted": row_data.get("is_uncommitted", False),
                    "sha": _row_sha(row_data),
                    "short_sha": (commit or {}).get("short_sha") or _row_sha(row_data)[:7],
                    "subject": _display_subject(row_data),
                    "cells": cells_out,
                }
            )

        palette_map = {
            i: _cell_color(i, self._theme).name() for i in range(len(BRANCH_PALETTE))
        }
        palette_map[UNCOMMITTED_COLOR_INDEX] = self._cfg.wip_color

        dump = {
            "timestamp": datetime.now().isoformat(),
            "row_count": len(self._rows),
            "max_lane": max(
                (row_data.get("lane", 0) for row_data in self._rows),
                default=0,
            ),
            "palette": palette_map,
            "wip_color_index": UNCOMMITTED_COLOR_INDEX,
            "stash_color": self._cfg.stash_color,
            "rows": rows_data,
        }

        default_name = f"graph_dump_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Save Graph Dump",
            default_name,
            "JSON (*.json)",
        )
        if not path:
            return
        with open(path, "w", encoding="utf-8") as f:
            json.dump(dump, f, indent=2, ensure_ascii=False)


# --------------------------------------------------------------------------
# Standalone cell drawing (used by _draw_cells and reusable for tests)
# --------------------------------------------------------------------------


def _adjacent_bend(cells: list[dict], node_lane: int | None) -> tuple[int, int] | None:
    """Return a simple fork's corner slot and vertical direction, leaving crossings intact."""
    if node_lane is None or node_lane * 2 >= len(cells):
        return None
    node = node_lane * 2
    tee = cells[node]
    if tee.get("t") == _T_TEE_RIGHT:
        step, branch, merge = 1, _T_BRANCH_LEFT, _T_MERGE_LEFT
    elif tee.get("t") == _T_TEE_LEFT:
        step, branch, merge = -1, _T_BRANCH_RIGHT, _T_MERGE_RIGHT
    else:
        return None
    idx = node + step * 2
    if not 0 <= idx < len(cells) or cells[node + step].get("t", _T_EMPTY) != _T_EMPTY:
        return None
    end = cells[idx]
    if end.get("p") is not None or end.get("c") != tee.get("c"):
        return None
    if end.get("t") in (branch, merge):
        return idx, 1 if end["t"] == branch else -1
    return None


def _draw_cell_row(
    painter: QPainter,
    cells: list[dict],
    col_left: float,
    lane_w: float,
    y_center: float,
    row_height: float,
    edge_width: float,
    node_radius: float,
    *,
    bottom_half_h: float | None = None,
    theme: Theme | None = None,
    node_lane: int | None = None,
    slots: range | None = None,
) -> None:
    """Draw one row of graph cells at *y_center*.

    Vertical lines (PIPE, COMMIT) span *node_radius* above and below
    the centre; the inter-row gap is bridged by ``_draw_cells``.
    """
    half_h = row_height / 2.0
    bot_half_h = bottom_half_h if bottom_half_h is not None else half_h
    bend = _adjacent_bend(cells, node_lane)

    for idx in slots if slots is not None else range(len(cells)):
        cell = cells[idx]
        t = cell.get("t", 0)
        if t == _T_EMPTY or (bend and idx == bend[0]):
            continue
        c = cell.get("c", 0)
        # ``p`` may be missing entirely (fall back to ``color_index``)
        # OR be a legitimate palette index — including 0 (GREEN), which
        # used to be conflated with "missing" because the wire format
        # dropped ``"p"`` whenever the value was falsy.  See
        # ``CellInfo.to_dict`` in ``src/core/graph_v2.py``.
        p = cell.get("p")
        has_pipe_color = p is not None

        lane = idx // 2
        is_even = idx % 2 == 0

        if is_even:
            x = col_left + lane * lane_w
        else:
            x = col_left + lane * lane_w + lane_w / 2

        color = _cell_color(c, theme)
        p_color = _cell_color(p, theme) if has_pipe_color else color

        if t == _T_PIPE:
            _draw_vert_line(painter, x, y_center, node_radius, edge_width, color)
        elif t == _T_COMMIT:
            _draw_vert_line(painter, x, y_center, node_radius, edge_width, color)
        elif t == _T_BRANCH_RIGHT:
            _draw_branch_right(painter, x, y_center, bot_half_h, edge_width, color, lane_w)
        elif t == _T_BRANCH_LEFT:
            if has_pipe_color:
                # Relay-split bend (merge connector owning the trunk
                # left of a fork corridor): the corridor leaving the
                # bend rightward carries the corridor colour, while the
                # 90-degree bend itself (left arm + down pipe) keeps
                # the second parent's colour (kilocode ``1a3c7191``).
                _draw_horiz_line(painter, x, y_center, lane_w / 2, edge_width, color)
                _draw_branch_left(
                    painter, x, y_center, bot_half_h, edge_width, p_color, lane_w
                )
            else:
                _draw_branch_left(painter, x, y_center, bot_half_h, edge_width, color, lane_w)
        elif t == _T_MERGE_RIGHT:
            _draw_merge_right(painter, x, y_center, half_h, edge_width, color, lane_w)
        elif t == _T_MERGE_LEFT:
            _draw_merge_left(painter, x, y_center, half_h, edge_width, color, lane_w)
        elif t == _T_HORIZONTAL:
            _draw_horiz_line(
                painter, x, y_center,
                _horiz_span(cells, idx, cell, lane_w), edge_width, color,
            )
        elif t == _T_HORIZONTAL_PIPE:
            _draw_vert_line(
                painter,
                x,
                y_center,
                half_h,
                edge_width,
                p_color,
                top_half_h=node_radius,
                bottom_half_h=bot_half_h,
            )
            _draw_horiz_line(
                painter, x, y_center,
                _horiz_span(cells, idx, cell, lane_w), edge_width, color,
            )
        elif t in (_T_TEE_RIGHT, _T_TEE_LEFT):
            vert_color = p_color if has_pipe_color else color
            _draw_vert_line(
                painter,
                x,
                y_center,
                half_h,
                edge_width,
                vert_color,
                top_half_h=node_radius,
                bottom_half_h=bot_half_h,
            )
            step = 1 if t == _T_TEE_RIGHT else -1
            if bend and lane == node_lane and is_even:
                end_x = x + step * lane_w
                end_y = y_center + (bot_half_h if bend[1] > 0 else -half_h)
                mid_y = (y_center + end_y) / 2.0
                path = QPainterPath(QPointF(x, y_center))
                path.cubicTo(x, mid_y, end_x, mid_y, end_x, end_y)
                painter.setPen(_icon_pen(color, edge_width))
                painter.drawPath(path)
            else:
                _draw_horiz_line(
                    painter, x, y_center,
                    _tee_horiz_len(cells, idx, step, lane_w), edge_width, color,
                )
        elif t == _T_TEE_UP:
            vert_color = p_color if has_pipe_color else color
            _draw_horiz_line(
                painter, x, y_center,
                _tee_horiz_len(cells, idx, 1, lane_w), edge_width, color,
            )
            _draw_vert_line(
                painter,
                x,
                y_center,
                half_h,
                edge_width,
                vert_color,
                upward_only=True,
                top_half_h=node_radius,
            )
        elif t == _T_CROSS:
            # Cross-junction: the merge commit at its own lane
            # has already drawn a TEE_RIGHT / TEE_LEFT carrying the
            # horizontal connector up to this cell. The CROSS itself
            # therefore draws the vertical pipes - one UP to the
            # child above (in the child's colour) and one DOWN to the
            # second parent below (in the second parent's colour) -
            # and, when ``direction`` is set, an additional
            # horizontal segment one lane wide so the connector
            # reaches the commit-centred vertical pipe without the
            # ``lane_w / 2`` empty gap that the between-lanes
            # horizontal alone would leave.
            vert_down_color = color
            vert_up_color = p_color if has_pipe_color else color
            _draw_vert_line(
                painter,
                x,
                y_center,
                half_h,
                edge_width,
                vert_up_color,
                top_half_h=node_radius,
                bottom_half_h=0,
            )
            _draw_vert_line(
                painter,
                x,
                y_center,
                half_h,
                edge_width,
                vert_down_color,
                top_half_h=0,
                bottom_half_h=bot_half_h,
            )
            direction = cell.get("d", 0)
            if direction:
                _draw_horiz_line(
                    painter,
                    x,
                    y_center,
                    lane_w * direction,
                    edge_width,
                    color,
                )


def _trimmed_horiz_len(cell: dict, lane_w: float) -> float:
    """Horizontal length for HORIZONTAL / HORIZONTAL_PIPE cells.

    ``d == -1`` trims the right half (the segment stops at the next
    lane centre) — used for the incoming cell of an up-bend so the
    track does not protrude half a cell past the bend into the void.
    ``d == +1`` trims the left half (mirror; reserved). Default is the
    full lane width.
    """
    d = cell.get("d", 0)
    if d == -1:
        return lane_w / 2
    if d == 1:
        return -lane_w / 2
    return lane_w


# Corner cell types whose curve endpoint sits half a lane to their
# left (╮/╯) or right (╭/╰).  When such a corner occupies the lane
# immediately next to a tee, the tee's horizontal arm must stop at
# the curve endpoint instead of running flush into the corner's
# vertical pipe — otherwise the straight segment doubles the stroke
# over the bend and the corner reads as a filled rectangle.
_CORNERS_FACING_LEFT = (_T_BRANCH_LEFT, _T_MERGE_LEFT)
_CORNERS_FACING_RIGHT = (_T_BRANCH_RIGHT, _T_MERGE_RIGHT)


def _tee_horiz_len(cells: list, idx: int, direction: int, lane_w: float) -> float:
    """Horizontal span for a TEE cell's connector arm.

    Full ``lane_w`` normally; half that when the next lane over holds
    a corner bend facing this cell — the bend's curve already covers
    the remaining half lane.
    """
    corner_idx = idx + 2 * direction
    facing = _CORNERS_FACING_LEFT if direction > 0 else _CORNERS_FACING_RIGHT
    if (
        0 <= corner_idx < len(cells)
        and cells[corner_idx].get("t", _T_EMPTY) in facing
    ):
        return direction * lane_w / 2
    return direction * lane_w


def _horiz_span(cells: list, idx: int, cell: dict, lane_w: float) -> float:
    """Horizontal span for HORIZONTAL / HORIZONTAL_PIPE cells.

    Odd-index cells sit *between* lanes; when the lane immediately to
    their right is a corner bend, the bend's curve already covers the
    half lane from this cell's centre up to the corner's vertical
    pipe, so nothing may be drawn here (this also overrides the
    core's ``d == -1`` trim, which stops at the pipe — flush under
    the curve).  Even-index cells follow the same rule as
    :func:`_tee_horiz_len`; the explicit ``d`` trim wins otherwise.
    """
    if (
        idx % 2 == 1
        and idx + 1 < len(cells)
        and cells[idx + 1].get("t", _T_EMPTY) in _CORNERS_FACING_LEFT
    ):
        return 0.0
    span = _trimmed_horiz_len(cell, lane_w)
    if span == lane_w:
        span = _tee_horiz_len(cells, idx, 1, lane_w)
    return span


def _draw_vert_line(
    painter: QPainter,
    x: float,
    y_center: float,
    half_h: float,
    width: float,
    color: QColor,
    *,
    upward_only: bool = False,
    top_half_h: float | None = None,
    bottom_half_h: float | None = None,
) -> None:
    """Draw a vertical line segment centred at *y_center*, spanning *half_h*
    pixels above and below (or only above when *upward_only*).

    *top_half_h* overrides the upward span: pass a smaller value when the
    cell has no row above (or the lane above is empty) so the line stops
    at the commit edge instead of leaving a stub that dangles into the
    empty space above the topmost commit.

    *bottom_half_h* overrides the downward span: pass a smaller value
    when the cell has no row below (or the lane below is empty) so the
    line stops at the commit edge instead of leaving a stub dangling
    into the empty space below the bottommost commit.
    """
    pen = QPen(color, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap)
    painter.setPen(pen)
    if top_half_h is None:
        top_half_h = half_h
    if bottom_half_h is None:
        bottom_half_h = half_h
    top = y_center - top_half_h
    bot = y_center + bottom_half_h
    if upward_only:
        bot = y_center
    painter.drawLine(int(x), int(top), int(x), int(bot))


def _draw_horiz_line(
    painter: QPainter,
    x: float,
    y_center: float,
    lane_w: float,
    width: float,
    color: QColor,
) -> None:
    pen = QPen(color, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap)
    painter.setPen(pen)
    if lane_w == 0:
        return
    sign = 1 if lane_w > 0 else -1
    abs_w = abs(lane_w)
    painter.drawLine(int(x), int(y_center), int(x + sign * abs_w), int(y_center))


def _draw_branch_right(
    painter: QPainter,
    x: float,
    y_center: float,
    radius: float,
    width: float,
    color: QColor,
    lane_w: float = 30.0,
) -> None:
    """Branch starting here, going down and right (╭)."""
    pen = QPen(color, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap)
    painter.setPen(pen)
    cr = min(radius, 8.0)
    path = QPainterPath()
    path.moveTo(x, y_center + radius)
    path.lineTo(x, y_center + cr)
    # Extend the curve endpoint to ``x + lane_w / 2`` so the curve
    # meets the next ``HORIZONTAL`` cell (which starts at ``x +
    # lane_w / 2`` from the cell centre). Without this, ``cr = 8``
    # leaves a 7-pixel visible break between the curve endpoint and
    # the horizontal start.
    path.cubicTo(x, y_center, x, y_center, x + lane_w / 2, y_center)
    painter.drawPath(path)


def _draw_branch_left(
    painter: QPainter,
    x: float,
    y_center: float,
    radius: float,
    width: float,
    color: QColor,
    lane_w: float = 30.0,
) -> None:
    """Branch starting here, going down and left (╮)."""
    pen = QPen(color, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap)
    painter.setPen(pen)
    cr = min(radius, 8.0)
    path = QPainterPath()
    path.moveTo(x, y_center + radius)
    path.lineTo(x, y_center + cr)
    # Mirror of ``_draw_branch_right`` — extend the curve endpoint
    # to ``x - lane_w / 2`` so it meets the previous ``HORIZONTAL_PIPE``
    # cell (which extends to ``x`` from its centre).
    path.cubicTo(x, y_center, x, y_center, x - lane_w / 2, y_center)
    painter.drawPath(path)


def _draw_merge_right(
    painter: QPainter,
    x: float,
    y_center: float,
    radius: float,
    width: float,
    color: QColor,
    lane_w: float = 30.0,
) -> None:
    """Merge from below, going up and right (╰)."""
    pen = QPen(color, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap)
    painter.setPen(pen)
    cr = min(radius, 8.0)
    path = QPainterPath()
    path.moveTo(x, y_center - radius)
    path.lineTo(x, y_center - cr)
    # Same curve-extension fix as ``_draw_branch_right`` — extend
    # the curve endpoint to ``x + lane_w / 2``.
    path.cubicTo(x, y_center, x, y_center, x + lane_w / 2, y_center)
    painter.drawPath(path)


def _draw_merge_left(
    painter: QPainter,
    x: float,
    y_center: float,
    radius: float,
    width: float,
    color: QColor,
    lane_w: float = 30.0,
) -> None:
    """Merge from below, going up and left (╯)."""
    pen = QPen(color, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap)
    painter.setPen(pen)
    cr = min(radius, 8.0)
    path = QPainterPath()
    path.moveTo(x, y_center - radius)
    path.lineTo(x, y_center - cr)
    # Same curve-extension fix as ``_draw_branch_left`` — extend
    # the curve endpoint to ``x - lane_w / 2``.
    path.cubicTo(x, y_center, x, y_center, x - lane_w / 2, y_center)
    painter.drawPath(path)


# --------------------------------------------------------------------------
# Row data access helpers
# --------------------------------------------------------------------------


def _blend(a: QColor, b: QColor, fraction: float) -> QColor:
    return QColor(*(round(x + (y - x) * fraction)
                    for x, y in zip(a.getRgb()[:3], b.getRgb()[:3], strict=True)))


def _label_ink(color: QColor, theme: Theme) -> QColor:
    if theme.name == "light":
        return color.darker(190)
    return _blend(color, QColor(theme.text), 0.38)


def _marker_color(row: dict, theme: Theme) -> QColor:
    return QColor(theme.graph_stash) if _row_kind(row) == "stash" else _row_color(row, theme)


def _row_sha(row: dict) -> str:
    """Extract SHA from a row dict (works with both old and new formats)."""
    commit = row.get("commit")
    if commit is not None:
        return commit.get("sha", "")
    # Old format fallback
    return row.get("sha", "")


def _row_subject(row: dict) -> str:
    """Extract subject from a row dict."""
    if row.get("is_uncommitted"):
        return row.get("subject") or "WIP: Uncommitted changes"
    commit = row.get("commit")
    if commit is not None:
        return commit.get("subject", "")
    return row.get("subject", "")


def _row_parents(row: dict) -> list[str]:
    return row.get("parents") or (row.get("commit") or {}).get("parents") or []


def _is_merge(row: dict) -> bool:
    return _row_kind(row) == "commit" and len(_row_parents(row)) > 1


def _display_subject(row: dict) -> str:
    subject = _row_subject(row) or ""
    if _row_sha(row) == "WIP" and row.get("uncommitted_count") is not None:
        count = row["uncommitted_count"]
        return f"{count} changed file" if count == 1 else f"{count} changed files"
    if _row_kind(row) == "stash" and subject.startswith("Stash @{"):
        return subject.partition(": ")[2] or subject
    return subject


def _other_labels(row: dict):
    """Non-branch labels have no checkout or drag action."""
    kind = _row_kind(row)
    if kind == "wip":
        yield "WIP", "edit"
    elif kind == "stash":
        subject = _row_subject(row)
        name = subject.partition(":")[0] if subject.startswith("Stash @{") else "Stash"
        yield name.lower().replace(" ", ""), "archive"
    for ref in row.get("refs", ()):
        if ref != "HEAD":
            yield ref.removeprefix("tag: "), "tag"
        elif not any(b.get("is_head") for b in row.get("branch_refs", ())):
            yield "HEAD", "check"


_COLOR_INDICES = {color.lower(): index for index, color in enumerate(BRANCH_PALETTE)}


def _row_color(row: dict, theme: Theme | None = None) -> QColor:
    """Resolve current and legacy graph rows without editing cached history."""
    theme = theme or current_theme()
    kind = _row_kind(row)
    if kind == "wip" or row.get("sha") == "WIP":
        return QColor(theme.graph_wip)
    if "color_index" in row:
        return _cell_color(row["color_index"], theme)
    if kind == "stash" and "color" not in row:
        # Legacy payloads may lack a lane colour altogether.
        return QColor(theme.graph_stash)
    color = row.get("color", BRANCH_PALETTE[0])
    index = _COLOR_INDICES.get(color.lower())
    return _cell_color(index, theme) if index is not None else QColor(color)


def _branch_display_name(branch: dict) -> str:
    """Return the user-visible chip label for a branch ref dict.

    Local branches keep their bare name (``"main"``); remote-
    tracking refs have the ``origin/``-style prefix stripped so
    the chip matches what the user sees in the left panel. The
    display name is the same key the chip-rect cache uses, so any
    caller that needs to look up a chip rect should go through
    this helper rather than re-implementing the prefix-stripping
    logic.
    """
    name = branch.get("name", "")
    if branch.get("is_remote") and "/" in name:
        return name.split("/", 1)[1]
    return name


def _suppress_dup_remotes(
    branch_refs: list[dict],
    local_display_names: set[str] | None = None,
) -> list[dict]:
    """Drop same-name remote refs and the synthetic ``*/HEAD`` ref.

    Used by both :meth:`GraphTableWidget._draw_branch_chips` (for
    the visible chip column) and :meth:`GraphTableWidget._branches_at_row`
    / the popup builder (for the hover-popup that reveals the
    hidden siblings). Without going through the same helper here
    the popup showed ``main``, ``origin/main``, ``origin/HEAD``
    next to the local main chip — exactly the
    "main, HEAD, main" the user reported.

    Pass *local_display_names* when you already have the set
    computed (the chip-draw path does); otherwise the helper
    derives it from *branch_refs* itself (used by the popup path,
    which has only the row-local data).
    """
    if local_display_names is None:
        local_display_names = {
            _branch_display_name(b) for b in branch_refs if not b.get("is_remote")
        }
    kept: list[dict] = []
    for branch in branch_refs:
        is_remote = branch.get("is_remote")
        if not is_remote:
            kept.append(branch)
            continue
        full_name = branch.get("name", "")
        # Drop the synthetic ``refs/remotes/<remote>/HEAD``
        # pseudo-ref created by ``fetch``.
        if full_name.split("/", 1)[-1] == "HEAD":
            continue
        # Drop same-name remotes when a local branch already
        # covers that display name at this commit.
        if _branch_display_name(branch) in local_display_names:
            continue
        kept.append(branch)
    return kept


# --------------------------------------------------------------------------
# BranchStackPopup: branch-list dropdown for the "two branches at one commit" UX
# --------------------------------------------------------------------------


class BranchStackPopup(QFrame):
    """Compact floating list of branches that share a commit.

    The popup auto-opens when the user hovers a multi-branch chip;
    each row is a coloured, clickable chip. Clicking (or
    double-clicking) a row emits :attr:`branch_selected` with the
    branch's *full* ref name and closes itself. The widget is a
    separate toplevel window (using ``Qt.Tool`` + ``FramelessWindowHint``)
    so it can render above the graph view without clipping at the
    column boundary.

    Visual contract:
    - Width matches the source chip (or falls back to ``min_width``).
    - Height follows the graph font and number of branches.
    - Each row uses its branch colour and a contrasting label.
    """

    branch_selected = Signal(str)  # full ref name

    def __init__(
        self,
        parent: QWidget,
        branches: list[dict],
        anchor_rect: QRect,
        global_pos: QPoint,
        min_width: int = 160,
        *,
        theme: Theme | None = None,
    ) -> None:
        super().__init__(
            parent,
            Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint,
        )
        # H13: Mark for deletion on close so the popup object does not
        # linger after the user dismisses it; the next hover opens a
        # fresh instance instead of colliding with the old one.
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setObjectName("BranchStackPopup")
        # ``Qt.Tool`` pops the window above normal widgets but keeps
        # it out of the task bar (typical behaviour for transient
        # popovers like autocomplete suggestions). ``WA_ShowWithoutActivating``
        # so stealing focus from the graph view does not yank the
        # user's keyboard cursor off whatever they were about to type.
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        # Allow the popup to render on top of the application's main window.
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._base_font = self.font()
        self._min_width = min_width
        self._hovered_row = None
        self._hover_motion = make_animation(self, 150, self._update_hover)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(2)

        for branch in branches:
            row = BranchStackPopup._Row(self, branch)
            row.clicked.connect(self._on_row_clicked)
            row.double_clicked.connect(self._on_row_double_clicked)
            layout.addWidget(row)

        size_policy = QSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Fixed,
        )
        self.setSizePolicy(size_policy)

        # Auto-close timer. Reset on any mouse-move *over the popup
        # itself*, fired once the cursor has left the popup frame
        # for ``_POPUP_LEAVE_CLOSE_MS``. Combined with ``leaveEvent``
        # this guarantees the popup disappears the moment the user
        # moves the cursor off the chip's branches — even when the
        # mouse lands somewhere unrelated (sidebar, another commit
        # row, the window title bar, etc.).
        self._leave_timer = QTimer(self)
        self._leave_timer.setSingleShot(True)
        self._leave_timer.setInterval(160)
        self._leave_timer.timeout.connect(self.close)
        self._source_anchor_rect = QRect(anchor_rect)
        # The chip the popup came from lives in widget-space of
        # *parent*. Track the parent so :meth:`moveEvent` can keep
        # the popup glued to the chip when the application window
        # itself moves (without the auto-close timer firing just
        # because the window was dragged to a different screen).
        self._anchor_widget = parent
        self._anchor_widget_pos_at_show = parent.mapToGlobal(QPoint(0, 0))
        # Watch the parent window for move / activate / focus-out
        # events so the popup can react: dragged windows track the
        # chip, and ``ApplicationActivate`` reset re-runs the
        # timer (the user is unlikely to be hovering the chip
        # immediately after focus comes back from another app).
        parent.installEventFilter(self)
        self._watched_parent = parent
        self._apply_theme(theme or current_theme(), global_pos)
        watch_theme(self._apply_theme)

    # ----- internal helpers ----------------------------------------

    def _apply_theme(self, theme: Theme, global_pos: QPoint | None = None) -> None:
        self.setFont(_graph_font(self._base_font, theme))
        self.setStyleSheet(
            f"#BranchStackPopup {{ background-color: {theme.bg_elevated}; "
            f"border: 1px solid {theme.border}; border-radius: 6px; }}"
        )
        for row in self.findChildren(BranchStackPopup._Row):
            row.apply_theme(theme)
        self.layout().activate()
        if global_pos is None:
            global_pos = self._anchor_widget.mapToGlobal(self._source_anchor_rect.bottomLeft())
        width = max(self._min_width, self.sizeHint().width())
        height = self.sizeHint().height()
        x, y = global_pos.x(), global_pos.y()
        screen = QApplication.screenAt(global_pos)
        if screen is not None:
            avail = screen.availableGeometry()
            y = max(avail.top(), min(y, avail.bottom() - height))
            if x + width > avail.right():
                x = max(avail.left(), x - width)
        self.setGeometry(x, y, width, height)

    def _hover_row(self, row) -> None:
        if row is not None and row is not self._hovered_row:
            self._hover_motion.stop()
            self._hover_motion.setCurrentTime(0)
            self._hovered_row = row
        transition(self, self._hover_motion, row is not None)

    def _update_hover(self) -> None:
        if self._hovered_row is not None:
            self._hovered_row.update()

    def _on_row_clicked(self, full_name: str) -> bool | None:
        """Single-click → switch immediately, then close.

        The user-facing rule is "double-click to switch"; in
        practice users expect a list-popup to activate on the
        first click (autocomplete-style). We honour both: a single
        click is enough to select *and* switch.
        """
        self.branch_selected.emit(full_name)

    def _on_row_double_clicked(self, full_name: str) -> bool | None:
        """Double-click is the documented shortcut — reuses the same path."""
        self.branch_selected.emit(full_name)

    # ----- auto-close ----------------------------------------------------

    def leaveEvent(self, event) -> None:  # noqa: N802
        """Start the close timer when the cursor leaves the popup.

        A short debounce (set up in ``__init__``) lets the user
        cross internal row boundaries without the popup blinking
        closed and back open. ``mouseMoveEvent`` resets the timer,
        so hovering inside the popup keeps it open indefinitely.
        """
        self._leave_timer.start()
        super().leaveEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        """Cancel the close timer while the cursor is inside the popup."""
        self._leave_timer.stop()
        super().mouseMoveEvent(event)

    def enterEvent(self, event) -> None:  # noqa: N802
        """Stop the timer if the cursor re-enters before the debounce fires."""
        self._leave_timer.stop()
        super().enterEvent(event)

    def moveEvent(self, event) -> None:  # noqa: N802
        """Keep the popup glued to the chip when the parent window moves.

        Qt.Tool pop-ups stay where they were placed unless the
        application repositions them. Recompute the chip's new
        global position each time the parent widget moves
        (window drag, resize, screen change, ..) and shift the
        popup by the same delta so the visual link to the chip
        stays intact.
        """
        super().moveEvent(event)
        widget = self._anchor_widget
        if widget is None:
            return
        new_origin = widget.mapToGlobal(QPoint(0, 0))
        delta = new_origin - self._anchor_widget_pos_at_show
        if delta.isNull():
            return
        self._anchor_widget_pos_at_show = new_origin
        geo = self.geometry()
        self.move(geo.topLeft() + delta)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        """React to the parent window's moves / focus changes
        *and* to global mouse moves the application receives.

        Two responsibilities:

        - Parent's ``QEvent.Move`` translates the popup by the
          same delta so the visual link to the chip stays intact
          when the user drags the application window to another
          monitor.
        - Application-level ``MouseMove`` watches the cursor: if
          it is outside both the popup frame and the source chip,
          the popup is dismissed. ``leaveEvent`` alone is not
          enough — the popup is a separate ``Qt.Tool`` window
          and ``leaveEvent`` does not fire reliably when the
          cursor jumps to another screen, when focus is restored
          from another app, or when the user starts dragging the
          window itself.

        ``QEvent.ApplicationDeactivate`` (alt-tab away) also
        closes the popup immediately — the user has clearly
        shifted focus elsewhere.
        """
        if watched is self._watched_parent:
            if event.type() == QEvent.Type.Move:
                new_origin = self._anchor_widget.mapToGlobal(QPoint(0, 0))
                delta = new_origin - self._anchor_widget_pos_at_show
                if not delta.isNull():
                    self._anchor_widget_pos_at_show = new_origin
                    geo = self.geometry()
                    self.move(geo.topLeft() + delta)
            elif event.type() in (
                QEvent.Type.WindowStateChange,
                QEvent.Type.ApplicationActivate,
            ):
                return False
        else:
            # Application-level filter installed in
            # :meth:`GraphTableWidget._show_branch_popup`.
            if event.type() == QEvent.Type.MouseMove:
                cursor = event.globalPosition().toPoint()
                if not self._cursor_inside_popup_or_chip(cursor):
                    self.close()
                    return False
            elif event.type() == QEvent.Type.ApplicationDeactivate:
                self.close()
                return False
        return super().eventFilter(watched, event)

    def _cursor_inside_popup_or_chip(self, global_pos: QPoint) -> bool:
        """True when *global_pos* sits inside the popup or the chip."""
        if self.geometry().contains(global_pos):
            return True
        widget = self._anchor_widget
        chip = self._source_anchor_rect
        if widget is not None and not chip.isEmpty():
            top_left = widget.mapToGlobal(chip.topLeft())
            bottom_right = widget.mapToGlobal(chip.bottomRight())
            chip_global = QRect(top_left, bottom_right)
            return chip_global.contains(global_pos)
        return False

    def hideEvent(self, event) -> None:  # noqa: N802
        """Clean up state and drop the parent's reference when hidden.

        Two paths land here:

        - User picked a row (``branch_selected`` → parent calls
          :meth:`GraphTableWidget._hide_branch_popup` → ``close()``
          on us).
        - The leave-timer fired (``self.close()`` from the timer slot,
          no parent involvement).

        The parent only clears its ``_branch_popup`` reference from
        the first path; without help, the timer path leaves a stale
        ``BranchStackPopup`` referenced on the widget. Detecting that
        this widget is still the parent's current popup and clearing
        the slot makes the widget re-show a fresh popup on the next
        hover without keeping the previous (closed) instance alive.
        """
        self._leave_timer.stop()
        self._hover_motion.stop()
        self._hovered_row = None
        if self._watched_parent is not None:
            try:
                # Only clear the slot if we're still the active
                # popup — otherwise the user clicked a row, the
                # parent already cleared us via ``_hide_branch_popup``
                # and we don't want to clobber the fresh popup that
                # might have replaced us.
                if getattr(self._watched_parent, "_branch_popup", None) is self:
                    self._watched_parent._branch_popup = None
                    self._watched_parent._branch_popup_row_sha = None
                    self._watched_parent._branch_popup_anchor = None
            except Exception:
                pass
            try:
                self._watched_parent.removeEventFilter(self)
            except Exception:
                pass
            self._watched_parent = None
        # Drop the application-level mouse-move filter too. Qt's
        # ``removeEventFilter`` is a no-op when the filter wasn't
        # installed, so this is safe even when the global filter
        # was never set up.
        app = QApplication.instance()
        if app is not None:
            try:
                app.removeEventFilter(self)
            except Exception:
                pass
        super().hideEvent(event)

    class _Row(QFrame):
        """One clickable row inside :class:`BranchStackPopup`.

        Implemented as a tiny coloured chip (mirroring the
        collapsed-mode chip) so the popup reads as "the same
        branch chips stacked vertically". Single- and double-click
        are both forwarded to the parent popup via signals.
        """

        clicked = Signal(str)
        double_clicked = Signal(str)

        def __init__(self, parent: QWidget, branch: dict) -> None:
            super().__init__(parent)
            self._branch = branch
            self.setObjectName("BranchStackPopup.Row")
            self.setFrameShape(QFrame.Shape.NoFrame)
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setAccessibleName(branch.get("name", ""))

            hbox = QHBoxLayout(self)
            hbox.setContentsMargins(8, 2, 8, 2)
            hbox.setSpacing(6)

            if branch.get("is_head"):
                indicator = QLabel(self)
                indicator.setObjectName("head-indicator")
                hbox.addWidget(indicator)

            worktree_path = branch.get("worktree_path") if not branch.get("is_remote") else None
            if worktree_path:
                indicator = QLabel(self)
                indicator.setObjectName("worktree-indicator")
                hbox.addWidget(indicator)
                self.setToolTip(f"Worktree: {worktree_path}")

            name_label = QLabel(branch.get("name") or _branch_display_name(branch), self)
            name_label.setTextFormat(Qt.TextFormat.PlainText)
            hbox.addWidget(name_label, stretch=1)

            source = QLabel(self)
            source.setObjectName(
                "remote-indicator" if branch.get("is_remote") else "local-indicator"
            )
            hbox.addWidget(source)

        def apply_theme(self, theme: Theme) -> None:
            # Stylesheet fonts do not automatically propagate to child labels.
            self.setFont(self.parentWidget().font())
            for label in self.findChildren(QLabel):
                label.setFont(self.font())
            index = _pick_branch_color(self._branch.get("name", ""))
            bg, fg = theme.ref_colors(_cell_color(index, theme))
            self.setStyleSheet(
                f"QFrame {{ background-color: {bg.name()}; border-radius: 4px; }}"
                f"QLabel {{ background-color: transparent; color: {fg}; }}"
            )
            self.setFixedHeight(max(24, self.fontMetrics().height() + 6))
            self._ink = QColor(fg)
            icons = {
                "head-indicator": "check", "worktree-indicator": "folder",
                "local-indicator": "branch", "remote-indicator": "cloud",
            }
            size = max(RenderConfig.branch_icon_size, self.fontMetrics().height() // 2)
            for indicator in self.findChildren(QLabel):
                glyph = icons.get(indicator.objectName())
                if glyph:
                    icon = toolbar_icon(glyph, color=fg)
                    indicator.setPixmap(icon.pixmap(QSize(size, size), self.devicePixelRatioF()))
                    indicator.setFixedSize(size, size)

        def enterEvent(self, event) -> None:  # noqa: N802
            self.parentWidget()._hover_row(self)
            super().enterEvent(event)

        def leaveEvent(self, event) -> None:  # noqa: N802
            self.parentWidget()._hover_row(None)
            super().leaveEvent(event)

        def paintEvent(self, event) -> None:  # noqa: N802
            super().paintEvent(event)
            popup = self.parentWidget()
            if popup._hovered_row is self:
                painter = QPainter(self)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setOpacity(0.16 * popup._hover_motion.currentValue())
                painter.setBrush(self._ink)
                painter.drawRoundedRect(self.rect(), 4, 4)

        def mousePressEvent(self, event) -> None:  # noqa: N802
            if event.button() == Qt.MouseButton.LeftButton:
                self.clicked.emit(self._branch.get("name", ""))
                event.accept()
                return
            super().mousePressEvent(event)

        def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
            if event.button() == Qt.MouseButton.LeftButton:
                self.double_clicked.emit(self._branch.get("name", ""))
                event.accept()
                return
            super().mouseDoubleClickEvent(event)


__all__ = ["GraphTableWidget", "RenderConfig", "BranchStackPopup"]
