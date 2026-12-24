"""Legacy commit graph widget.

# DEPRECATED: replaced by GraphPanel. Kept temporarily for compatibility
# with older integrations; new UI code must use GraphTableWidget.

Stage 2 implementation. The widget subscribes to a
:class:`src.viewmodels.graph_viewmodel.GraphViewModel` and rebuilds
its :class:`QGraphicsScene` whenever the layout changes.

Rendering layout (per commit at row ``r``, lane ``l``):

* The node is an ellipse of radius :data:`NODE_RADIUS`, centred at
  ``(LANE_OFFSET + l * LANE_WIDTH, ROW_HEIGHT * r + ROW_HEIGHT/2)``.
* The commit subject and short SHA are drawn to the right of the
  node, starting at ``x = lane_centre + LABEL_OFFSET``.
* Ref labels (``HEAD``, branch names, tags) are drawn as small
  rounded chips above the subject line, in the commit's colour.
* Edges to parents are drawn as straight vertical lines when the
  child and parent share a lane, otherwise as an L-shaped path
  that drops down, jogs across at the row midpoint, and continues
  down to the parent.

Selection is purely visual: clicking a node calls
:meth:`GraphViewModel.select_commit`, which propagates as a Qt
signal. The widget keeps a local ``_selected_sha`` so it can
re-paint the selection ring when the layout is rebuilt.
"""
from __future__ import annotations

from dataclasses import dataclass, replace

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QGraphicsEllipseItem,
    QGraphicsItem,
    QGraphicsPathItem,
    QGraphicsPixmapItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsSimpleTextItem,
    QGraphicsView,
)

from src.core.graph_v2 import _pick_branch_color
from src.ui.widgets.graph_panel import (
    _cell_color,
    _checkmark_path,
    _graph_font,
    _icon_pen,
    _monitor_path,
    _row_color,
    _row_kind,
)
from src.utils.avatar import make_avatar_pixmap
from src.utils.theme import DARK_THEME, Theme, current_theme, watch_theme
from src.viewmodels.graph_viewmodel import GraphViewModel


@dataclass(frozen=True)
class RenderConfig:
    """Geometry and colours used by the graphics scene."""

    lane_width: int = 30
    lane_offset: int = 30
    branch_label_width: int = 130
    row_height: int = 43
    node_radius: int = 12
    label_offset: int = 18
    ref_chip_height: int = 14
    ref_chip_padding: int = 6
    ref_chip_gap: int = 4
    background_color: str = DARK_THEME.bg
    text_color: str = DARK_THEME.text
    dim_text_color: str = DARK_THEME.text_dim
    accent_color: str = DARK_THEME.accent
    selection_color: str = DARK_THEME.graph_selection
    edge_color: str = DARK_THEME.graph_edge
    edge_width: int = 2
    selection_ring_width: int = 2
    subject_max_chars: int = 60
    wip_color: str = DARK_THEME.graph_wip
    wip_node_radius: int = 12
    branch_icon_size: int = 12


def _config_for_theme(theme: Theme | None) -> RenderConfig:
    theme = theme or current_theme()
    return RenderConfig(
        background_color=theme.bg,
        text_color=theme.text,
        dim_text_color=theme.text_dim,
        accent_color=theme.accent,
        selection_color=theme.graph_selection,
        edge_color=theme.graph_edge,
        wip_color=theme.graph_wip,
    )


class GraphWidget(QGraphicsView):
    """Renders a :class:`GraphViewModel`'s commit graph.

    The widget is intentionally passive: it reads
    ``graph_updated`` / ``commit_selected`` and forwards clicks via
    ``view_model.select_commit``. It does **not** query the
    repository on its own.

    The optional ``theme`` keyword lets the caller supply a
    :class:`src.utils.theme.Theme`; the scene background, text
    colours, edge colour, selection ring and WIP node colour are all
    pulled from it. By default the current application theme is used.
    """

    def __init__(
        self,
        view_model: GraphViewModel,
        parent=None,
        *,
        theme: Theme | None = None,
    ) -> None:
        super().__init__(parent)
        self._view_model = view_model
        self._base_font = self.font()
        self._theme = theme or current_theme()
        self._cfg = self._configure_graph(self._theme)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setBackgroundBrush(QColor(self._cfg.background_color))
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        self._node_items: dict[str, QGraphicsEllipseItem] = {}
        self._branch_label_items: dict[str, list[QGraphicsItem]] = {}
        self._selected_sha: str | None = None
        self._highlighted_shas: set[str] = set()
        self._placeholder: QGraphicsSimpleTextItem | None = None
        self._rows: list[dict] = []
        self._avatar_cache: dict[str, QPixmap] = {}

        self._view_model.graph_updated.connect(self._on_graph_updated)
        # Ctrl+Shift+C — copy graph structure to clipboard.
        self._shortcut_copy = QShortcut("Ctrl+Shift+C", self)
        self._shortcut_copy.activated.connect(self._copy_structure)

        self._on_graph_updated([])
        watch_theme(self._apply_theme)

    def _configure_graph(self, theme: Theme) -> RenderConfig:
        self.setFont(_graph_font(self._base_font, theme))
        cfg = _config_for_theme(theme)
        height = self.fontMetrics().height()
        return replace(
            cfg, row_height=max(cfg.row_height, height * 2 + 8),
            ref_chip_height=max(cfg.ref_chip_height, height + 2),
        )

    def _apply_theme(self, theme: Theme) -> None:
        vertical, horizontal = self.verticalScrollBar(), self.horizontalScrollBar()
        top = vertical.value() / self._cfg.row_height
        at_start = vertical.value() == vertical.minimum()
        at_end = vertical.value() == vertical.maximum()
        left = horizontal.value()
        self._theme = theme
        self._cfg = self._configure_graph(theme)
        self.setBackgroundBrush(QColor(self._cfg.background_color))
        # Scene items own brushes and fonts. Rebuild from the cached rows,
        # retaining both the selection and the search highlights.
        self._on_graph_updated(self._rows)
        if at_start:
            vertical.setValue(vertical.minimum())
        elif at_end:
            vertical.setValue(vertical.maximum())
        else:
            vertical.setValue(round(top * self._cfg.row_height))
        horizontal.setValue(left)

    # ----- public API ---------------------------------------------------

    def selected_sha(self) -> str | None:
        """Return the SHA of the currently highlighted commit, if any."""
        return self._selected_sha

    def set_selected_sha(self, sha: str | None) -> None:
        """Force a selection without going through the ViewModel click path.

        Useful for tests and for syncing the highlight when the
        :attr:`GraphViewModel.commit_selected` signal fires from
        elsewhere (e.g. keyboard navigation in Stage 4).
        """
        self._selected_sha = sha
        self._refresh_selection_rings()

    def set_highlighted_shas(self, shas: set[str]) -> None:
        """Highlight the nodes with the given SHAs (search results).

        The highlight is a soft lime border around the node ellipse.
        When a node is both selected and highlighted, the selection
        ring wins (selection is the dominant visual state).
        """
        self._highlighted_shas = set(shas)
        self._refresh_selection_rings()
        # Auto-scroll to the first highlighted node.
        if self._highlighted_shas:
            for sha, node in self._node_items.items():
                if sha in self._highlighted_shas:
                    self.centerOn(node)
                    break

    # ----- signal handlers ---------------------------------------------

    def _on_graph_updated(self, rows: list[dict]) -> None:
        """Rebuild the scene from the ViewModel's new layout payload."""
        self._rows = rows
        self._scene.clear()
        self._node_items.clear()
        self._branch_label_items.clear()
        self._placeholder = None

        if not rows:
            self._draw_placeholder("No commits to display")
            return

        # Measure actual chips first, including commits with multiple refs.
        # Their rightmost edge determines where the lanes can safely start.
        label_width = RenderConfig.branch_label_width
        for row in rows:
            chips = self._draw_branch_labels(row, self._row_y(row["row"]))
            if chips:
                label_width = max(label_width, round(chips[-1].sceneBoundingRect().right()))
        self._cfg = replace(self._cfg, branch_label_width=label_width)

        # Connecting lines are drawn behind nodes.
        row_by_sha: dict[str, dict] = {r["sha"]: r for r in rows}
        for row in rows:
            for parent_sha in row["parents"]:
                parent = row_by_sha.get(parent_sha)
                if parent is None:
                    continue
                self._draw_edge(
                    child=row,
                    parent=parent,
                )

        # Pass 2: nodes, labels, and ref chips.
        for row in rows:
            self._draw_commit(row)

        # Pass 3: extend scene rect to fit everything.
        rect = self._scene.itemsBoundingRect().adjusted(
            -self._cfg.lane_offset, -self._cfg.row_height,
            self._cfg.lane_offset, self._cfg.row_height,
        )
        self._scene.setSceneRect(rect)
        self._refresh_selection_rings()

    # ----- drawing helpers ---------------------------------------------

    def _draw_placeholder(self, message: str) -> None:
        text = QGraphicsSimpleTextItem(message)
        text.setFont(self.font())
        text.setBrush(QColor(self._cfg.dim_text_color))
        self._scene.addItem(text)
        self._placeholder = text
        rect = self.viewport().rect()
        text.setPos(
            (rect.width() - text.boundingRect().width()) / 2,
            (rect.height() - text.boundingRect().height()) / 2,
        )
        self._scene.setSceneRect(self._scene.itemsBoundingRect())

    def _row_y(self, row: int) -> float:
        return self._cfg.row_height * row + self._cfg.row_height / 2

    def _lane_x(self, lane: int) -> float:
        """Return the scene-x of the centre of ``lane``.

        Lane 0 sits to the right of the left-hand branch-label column;
        the gap (``lane_offset``) keeps the leftmost node visually
        clear of the labels.
        """
        return (
            self._cfg.branch_label_width
            + self._cfg.lane_offset
            + lane * self._cfg.lane_width
        )

    def _draw_commit(self, row: dict) -> None:
        x = self._lane_x(row["lane"])
        y = self._row_y(row["row"])
        is_wip = row["sha"] == "WIP"
        color = _row_color(row, self._theme)
        if is_wip:
            radius = self._cfg.wip_node_radius
            pen = QPen(color, 1, Qt.PenStyle.SolidLine)
            brush = QBrush(Qt.BrushStyle.NoBrush)
        else:
            radius = self._cfg.node_radius
            pen = QPen(QColor(self._cfg.background_color), 1)
            brush = QBrush(color)

        # Node ellipse.
        node = QGraphicsEllipseItem(
            x - radius,
            y - radius,
            radius * 2,
            radius * 2,
        )
        node.setBrush(brush)
        node.setPen(pen)
        node.setData(0, row["sha"])  # tag the item with its SHA for hit-testing
        node.setData(1, _row_kind(row))
        node.setCursor(Qt.CursorShape.PointingHandCursor)
        self._scene.addItem(node)
        self._node_items[row["sha"]] = node

        # Author avatar inside the commit node (skip WIP).
        if not is_wip:
            av_size = max(10, radius * 2 - 8)
            av_pix = self._avatar_for(
                row.get("author_email") or row.get("author_name", ""),
                av_size,
                shape="circle",
            )
            av_item = QGraphicsPixmapItem(av_pix)
            av_item.setPos(x - av_size / 2, y - av_size / 2)
            av_item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            self._scene.addItem(av_item)

        # Ref chips (HEAD / tag) — drawn just above the subject.
        # Branches are no longer listed here; they live in the left
        # column. ``HEAD`` is suppressed whenever an ``is_head``
        # branch ref is already shown — the checkmark next to the
        # branch name conveys the same information.
        label_x = x + self._cfg.label_offset
        chip_y = y - self._cfg.ref_chip_height / 2 - 1
        has_head_branch = any(b.get("is_head") for b in row.get("branch_refs", []))
        for ref_label in row["refs"]:
            if ref_label == "HEAD" and has_head_branch:
                continue
            chip = self._draw_ref_chip(ref_label, label_x, chip_y, color)
            label_x += chip.rect().width() + self._cfg.ref_chip_gap

        # Subject line and short SHA.
        text_x = max(
            x + self._cfg.label_offset,
            label_x + (0 if row["refs"] else 0),
        )
        subject = row["subject"]
        if len(subject) > self._cfg.subject_max_chars:
            subject = subject[: self._cfg.subject_max_chars - 1] + "…"
        subject_item = QGraphicsSimpleTextItem(subject)
        subject_color = QColor(self._cfg.dim_text_color) if is_wip else QColor(self._cfg.text_color)
        subject_item.setBrush(subject_color)
        subject_item.setFont(self.font())
        subject_item.setPos(text_x, y - subject_item.boundingRect().height())
        self._scene.addItem(subject_item)

        sha_item = QGraphicsSimpleTextItem(row["short_sha"])
        sha_item.setBrush(QColor(self._cfg.dim_text_color))
        sha_item.setFont(self.font())
        sha_item.setPos(text_x, y + 1)
        self._scene.addItem(sha_item)

    def _draw_branch_labels(self, row: dict, y: float) -> list[QGraphicsItem]:
        """Render the branch-name column to the left of the graph.

        One coloured chip per branch. Inside the chip (left to right):
        checkmark (if active), branch name, monitor (if local), and
        an identicon avatar for the commit author — all in the same
        contrasting colour as the label text.

        When a local branch and one or more remote-tracking refs
        share the same display name (e.g. ``main`` + ``origin/main``
        both pointing at the same commit), the remote refs are
        suppressed so the name appears only once. The monitor icon
        on the local chip already conveys the "local" information.
        """
        items: list[QGraphicsItem] = []
        branch_refs = row.get("branch_refs", [])
        self._branch_label_items[row["sha"]] = items
        if not branch_refs:
            return items

        # Collect the set of local-branch names so we can skip
        # remote-tracking refs whose display name would be a
        # duplicate of a local one already drawn.
        local_names: set[str] = {
            b["name"] for b in branch_refs if not b.get("is_remote")
        }

        icon_size = 10
        pad = 5
        gap = 3
        avatar_size = icon_size + 4

        fm = self.fontMetrics()
        avatar = self._avatar_for(
            row.get("author_email") or row.get("author_name", ""), avatar_size,
        )

        column_margin = 6
        cursor_x = column_margin

        for branch in branch_refs:
            is_head = branch.get("is_head")
            is_remote = branch.get("is_remote")
            display = branch["name"]
            if is_remote:
                parts = display.split("/", 1)
                if len(parts) == 2:
                    display = parts[1]
                if display in local_names:
                    continue  # suppress — local variant already covers this name

            # Elide if needed.
            reserved = pad * 2 + (icon_size + gap if is_head else 0) + \
                       (gap + icon_size if not is_remote else 0) + \
                       gap + avatar_size
            max_text_w = max(
                RenderConfig.branch_label_width - column_margin - reserved,
                fm.horizontalAdvance("M") * 8,
            )
            if fm.horizontalAdvance(display) > max_text_w:
                display = fm.elidedText(
                    display, Qt.TextElideMode.ElideRight, max_text_w,
                )

            text_w = fm.horizontalAdvance(display)

            # Chip layout: [ck?] [name] [mon?] [avatar]
            content_w = pad
            if is_head:
                content_w += icon_size + gap
            content_w += text_w
            if not is_remote:
                content_w += gap + icon_size
            content_w += gap + avatar_size + pad

            chip_h = max(self._cfg.node_radius * 2, fm.height() + 4)
            chip_center_y = chip_h / 2
            lane = _cell_color(_pick_branch_color(branch["name"]), self._theme)
            branch_color, fg = self._theme.ref_colors(lane)
            chip_text_color = QColor(fg)

            # Rounded-rect chip.
            chip_path = QPainterPath()
            chip_path.addRoundedRect(QRectF(0, 0, content_w, chip_h), 4, 4)
            chip = QGraphicsPathItem(chip_path)
            chip.setBrush(QBrush(branch_color))
            chip.setPen(QPen(branch_color, 0))
            chip.setPos(cursor_x, y - chip_center_y)
            self._scene.addItem(chip)
            items.append(chip)

            inner_x = pad

            # Checkmark.
            if is_head:
                ck = QGraphicsPathItem(_checkmark_path(icon_size))
                ck.setBrush(QBrush(Qt.BrushStyle.NoBrush))
                ck.setPen(_icon_pen(chip_text_color, 1.6))
                ck.setParentItem(chip)
                ck.setPos(inner_x, chip_center_y - icon_size / 2)
                inner_x += icon_size + gap

            # Branch name.
            text_item = QGraphicsSimpleTextItem(display)
            text_item.setBrush(chip_text_color)
            text_item.setFont(self.font())
            text_item.setParentItem(chip)
            text_item.setPos(
                inner_x,
                chip_center_y - text_item.boundingRect().height() / 2
                - text_item.boundingRect().top(),
            )
            inner_x += text_w

            # Monitor icon for local branches.
            if not is_remote:
                mn = QGraphicsPathItem(_monitor_path(icon_size))
                mn.setBrush(QBrush(Qt.BrushStyle.NoBrush))
                mn.setPen(_icon_pen(chip_text_color, 1.2))
                mn.setParentItem(chip)
                mn.setPos(inner_x + gap, chip_center_y - icon_size / 2)
                inner_x += gap + icon_size

            # Author identicon.
            av_item = QGraphicsPixmapItem(avatar)
            av_item.setParentItem(chip)
            av_item.setPos(inner_x + gap, chip_center_y - avatar_size / 2)

            cursor_x += content_w + gap

        self._branch_label_items[row["sha"]] = items
        return items

    # ----- avatars ------------------------------------------------------

    def _avatar_for(
        self, seed: str, size: int = 14, *, shape: str = "square",
    ) -> QPixmap:
        """Return a small identicon pixmap (5×5 mirrored-block pattern).

        ``shape`` can be ``"square"`` (rounded rect clip) or
        ``"circle"`` (circular clip).
        """
        if not seed:
            seed = "?"
        cache_key = f"{seed}_{size}_{shape}"
        if cache_key not in self._avatar_cache:
            self._avatar_cache[cache_key] = make_avatar_pixmap(
                seed, size, shape=shape, inner_border=shape != "circle",
            )
        return self._avatar_cache[cache_key]

    def _draw_ref_chip(
        self, label: str, x: float, y: float, color: QColor,
    ) -> QGraphicsRectItem:
        text = QGraphicsSimpleTextItem(label)
        fill, fg = self._theme.ref_colors(color)
        text.setBrush(QColor(fg))
        text.setFont(self.font())
        # First lay out the text to measure it, then place the chip.
        chip_padding = self._cfg.ref_chip_padding
        chip_height = self._cfg.ref_chip_height
        width = text.boundingRect().width() + chip_padding * 2
        chip = QGraphicsRectItem(QRectF(0, 0, width, chip_height))
        chip.setPos(x, y)
        chip.setBrush(QBrush(fill))
        chip.setPen(QPen(fill, 0))
        self._scene.addItem(chip)
        text.setParentItem(chip)
        text.setPos(
            (width - text.boundingRect().width()) / 2,
            (chip_height - text.boundingRect().height()) / 2,
        )
        return chip

    def _draw_edge(self, child: dict, parent: dict) -> None:
        cx, cy = self._lane_x(child["lane"]), self._row_y(child["row"])
        px, py = self._lane_x(parent["lane"]), self._row_y(parent["row"])
        r = self._cfg.node_radius
        straight = abs(cx - px) < 0.5
        is_wip = child["sha"] == "WIP"
        path = QPainterPath()
        # Even a bent edge must start outside a transparent WIP circle.
        start_offset = self._cfg.wip_node_radius if is_wip else (r if straight else 0)
        path.moveTo(cx, cy + start_offset)
        if straight:
            path.lineTo(px, py - r)
        else:
            # Rounded L-shape: from child center, with rounded corners, to parent center.
            mid_y = (cy + py) / 2
            cr = 8
            k = 0.5522847498
            path.lineTo(cx, mid_y - cr)
            if px > cx:
                path.cubicTo(
                    cx, mid_y - cr * (1 - k),
                    cx + cr * (1 - k), mid_y,
                    cx + cr, mid_y,
                )
            else:
                path.cubicTo(
                    cx, mid_y - cr * (1 - k),
                    cx - cr * (1 - k), mid_y,
                    cx - cr, mid_y,
                )
            if px > cx:
                path.lineTo(px - cr, mid_y)
                path.cubicTo(
                    px - cr * (1 - k), mid_y,
                    px, mid_y + cr * (1 - k),
                    px, mid_y + cr,
                )
            else:
                path.lineTo(px + cr, mid_y)
                path.cubicTo(
                    px + cr * (1 - k), mid_y,
                    px, mid_y + cr * (1 - k),
                    px, mid_y + cr,
                )
            path.lineTo(px, py)
        if is_wip:
            edge_color = QColor(self._cfg.wip_color)
        elif parent["sha"] == child["parents"][0]:
            # First parent, same lineage or a branch-off: the child's
            # branch colour is the one that defines this edge.
            edge_color = _row_color(child, self._theme)
        else:
            # Merge from a different branch: the parent's colour
            # represents the branch being merged in.
            edge_color = _row_color(parent, self._theme)
        pen = QPen(edge_color, self._cfg.edge_width)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        item = QGraphicsPathItem(path)
        item.setPen(pen)
        item.setZValue(-1)  # lines below nodes
        self._scene.addItem(item)

    def _copy_structure(self) -> None:
        """Copy a human-readable graph layout to the clipboard (Ctrl+Shift+C)."""
        if not self._rows:
            return
        lines: list[str] = []
        for row in self._rows:
            branch_lines: list[str] = []
            for b in row.get("branch_refs", []):
                flags = ", ".join(
                    f for f in ("head" if b.get("is_head") else None,
                                "local" if not b.get("is_remote") else "remote")
                    if f
                )
                branch_lines.append(f"  {b['name']} ({flags})")
            branch_block = "\n".join(branch_lines) if branch_lines else "  (none)"
            parents = ", ".join(p[:7] for p in row.get("parents", [])) or "(root)"
            lines.append(
                f"Row {row['row']:>3} | {row['sha'][:12]:>12} | lane {row['lane']} | "
                f"{_row_color(row, self._theme).name()} | "
                f"refs={row.get('refs', [])!r} | parents={parents}\n"
                f"{branch_block}"
            )
        text = "\n".join(lines)
        QApplication.clipboard().setText(text)
        parent = self.parentWidget()
        if parent is not None:
            from PySide6.QtWidgets import QToolTip
            QToolTip.showText(
                self.mapToGlobal(self.rect().center()),
                f"Copied {len(self._rows)} rows to clipboard",
                self,
            )

    def _refresh_selection_rings(self) -> None:
        for sha, node in self._node_items.items():
            if sha == self._selected_sha:
                color = (
                    node.brush().color() if node.data(1) == "stash"
                    else QColor(self._cfg.selection_color)
                )
                node.setPen(QPen(color, self._cfg.selection_ring_width))
            elif sha in self._highlighted_shas:
                node.setPen(QPen(QColor(self._theme.success), 2))
            elif sha == "WIP":
                node.setPen(QPen(QColor(self._cfg.wip_color), 1))
            else:
                node.setPen(QPen(QColor(self._cfg.background_color), 1))

    # ----- input --------------------------------------------------------

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if event.button() == Qt.MouseButton.LeftButton:
            scene_pos = self.mapToScene(event.pos())
            # Only accept clicks on the actual node ellipse, not the
            # chip or label, so we can use a generous bounding box
            # based on the node's rect.
            for sha, node in self._node_items.items():
                if node.rect().adjusted(-4, -4, 4, 4).contains(
                    node.mapFromScene(scene_pos),
                ):
                    self._selected_sha = sha
                    self._refresh_selection_rings()
                    self._view_model.select_commit(sha)
                    event.accept()
                    return
        super().mousePressEvent(event)

    # ----- layout on resize --------------------------------------------

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        if self._placeholder is not None:
            rect = self.viewport().rect()
            bounds = self._placeholder.boundingRect()
            self._placeholder.setPos(
                (rect.width() - bounds.width()) / 2,
                (rect.height() - bounds.height()) / 2,
            )


__all__ = ["GraphWidget", "RenderConfig"]
