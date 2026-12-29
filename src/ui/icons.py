"""Themed toolbar icons drawn programmatically with ``QPainter``.

No asset files: every glyph is a small vector drawing on a 16×16
or 20×20 grid rendered into a 2× device-pixel-ratio pixmap, so the
icons stay crisp on high-DPI screens and recolour themselves by
re-rendering (no SVG engine dependency).

Each :func:`toolbar_icon` returns a :class:`QIcon` with three mode
pixmaps so Qt picks the right colour automatically:

* **Normal** — the action colour or the theme's text colour.
* **Disabled** — the theme's disabled text colour.
* **Active** — the action colour or the theme's hover accent.

Toggle buttons may supply a separate colour for the checked state.
"""
from __future__ import annotations

from collections.abc import Callable
from time import monotonic_ns

from PySide6.QtCore import QObject, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QStyle

from src.utils.theme import current_theme

_ICON_SIZE = 16
_DPR = 2
_STROKE = 1.5
_SPINNER_PERIOD_NS = 960_000_000  # One clockwise revolution in 960 ms.

DrawFn = Callable[[QPainter], None]


def _head_down(p: QPainter, tip: QPointF, wing: float = 2.8) -> None:
    p.drawLine(tip, QPointF(tip.x() - wing, tip.y() - wing))
    p.drawLine(tip, QPointF(tip.x() + wing, tip.y() - wing))


def _head_up(p: QPainter, tip: QPointF, wing: float = 2.8) -> None:
    p.drawLine(tip, QPointF(tip.x() - wing, tip.y() + wing))
    p.drawLine(tip, QPointF(tip.x() + wing, tip.y() + wing))


def _tray(p: QPainter) -> None:
    """Open-top tray (U shape) used by the pull / push glyphs."""
    path = QPainterPath(QPointF(2.5, 9.5))
    path.lineTo(2.5, 13.5)
    path.lineTo(13.5, 13.5)
    path.lineTo(13.5, 9.5)
    p.drawPath(path)


def _draw_undo(p: QPainter) -> None:
    # Elbow: vertical tail up from the bottom right, bending left.
    path = QPainterPath(QPointF(13.5, 13.5))
    path.lineTo(13.5, 10.0)
    path.quadTo(QPointF(13.5, 8.0), QPointF(11.5, 8.0))
    path.lineTo(4.5, 8.0)
    p.drawPath(path)
    tip = QPointF(4.5, 8.0)
    p.drawLine(tip, QPointF(7.5, 5.0))
    p.drawLine(tip, QPointF(7.5, 11.0))


def _draw_redo(p: QPainter) -> None:
    path = QPainterPath(QPointF(2.5, 13.5))
    path.lineTo(2.5, 10.0)
    path.quadTo(QPointF(2.5, 8.0), QPointF(4.5, 8.0))
    path.lineTo(11.5, 8.0)
    p.drawPath(path)
    tip = QPointF(11.5, 8.0)
    p.drawLine(tip, QPointF(8.5, 5.0))
    p.drawLine(tip, QPointF(8.5, 11.0))


def _cloud(p: QPainter) -> None:
    path = QPainterPath(QPointF(4, 11))
    path.cubicTo(0.2, 11, 0.1, 5.8, 3.8, 5.6)
    path.cubicTo(4.5, 0.5, 11.6, 0.5, 12.2, 6)
    path.cubicTo(15.8, 6.1, 15.6, 10.9, 12.1, 11)
    p.drawPath(path)


def _draw_fetch(p: QPainter) -> None:
    _cloud(p)
    p.drawLine(QPointF(8, 7), QPointF(8, 14))
    _head_down(p, QPointF(8, 14), 2.3)


def _draw_publish(p: QPainter) -> None:
    _cloud(p)
    p.drawLine(QPointF(8, 14), QPointF(8, 7))
    _head_up(p, QPointF(8, 7), 2.3)


def _draw_pull(p: QPainter) -> None:
    _tray(p)
    p.drawLine(QPointF(8.0, 2.0), QPointF(8.0, 10.5))
    _head_down(p, QPointF(8.0, 10.5))


def _draw_push(p: QPainter) -> None:
    _tray(p)
    p.drawLine(QPointF(8.0, 11.5), QPointF(8.0, 2.5))
    _head_up(p, QPointF(8.0, 2.5))


def _archive(p: QPainter) -> None:
    p.drawRoundedRect(QRectF(1.5, 2.5, 13, 3), 0.8, 0.8)
    p.drawRoundedRect(QRectF(2.5, 5.5, 11, 8), 0.9, 0.9)
    p.drawLine(QPointF(6.1, 9.5), QPointF(9.9, 9.5))


def _draw_stash_push(p: QPainter) -> None:
    _archive(p)
    p.drawLine(QPointF(8, 7.6), QPointF(8, 11.4))


def _draw_stash_pop(p: QPainter) -> None:
    p.drawLine(QPointF(8, 8.5), QPointF(8, 1.5))
    _head_up(p, QPointF(8, 1.5), 2.6)
    _tray(p)
    for x, dx in ((1.5, 3), (14.5, -3)):
        path = QPainterPath(QPointF(x + dx, 7))
        path.lineTo(x, 7)
        path.lineTo(x, 9.5)
        path.lineTo(x + dx, 9.5)
        p.drawPath(path)


def _draw_filters(p: QPainter) -> None:
    for x, y in ((1.5, 4), (4, 8), (6.5, 12)):
        p.drawLine(QPointF(x, y), QPointF(16 - x, y))


def _draw_search(p: QPainter) -> None:
    p.drawEllipse(QRectF(2.5, 2.5, 8.0, 8.0))
    p.drawLine(QPointF(9.2, 9.2), QPointF(13.5, 13.5))


def _draw_copy(p: QPainter) -> None:
    """Two overlapping rectangles — classic clipboard / "copy" glyph.

    The back rectangle is the source page (top-left), the front rectangle
    is the destination page (bottom-right). Both are open-top so the
    inner stroke reads as a page edge.
    """
    # Back rectangle (source page).
    p.drawRect(QRectF(2.5, 3.5, 8.0, 9.0))
    # Front rectangle (destination page) — drawn last so it visually
    # overlaps the back rectangle.
    p.drawRect(QRectF(5.5, 6.0, 8.0, 7.5))


def _draw_sparkles(p: QPainter) -> None:
    for x, y, radius in ((6.0, 9.5, 4.5), (12.0, 4.0, 2.5), (13.0, 13.0, 1.5)):
        path = QPainterPath(QPointF(x, y - radius))
        path.quadTo(QPointF(x, y), QPointF(x + radius, y))
        path.quadTo(QPointF(x, y), QPointF(x, y + radius))
        path.quadTo(QPointF(x, y), QPointF(x - radius, y))
        path.quadTo(QPointF(x, y), QPointF(x, y - radius))
        p.drawPath(path)


def _draw_diff_changes(p: QPainter) -> None:
    for y in (5.5, 14.5):
        p.drawLine(QPointF(2, y), QPointF(8, y))
        p.drawLine(QPointF(11, y), QPointF(18, y))
    p.drawLine(QPointF(5, 2.5), QPointF(5, 8.5))


def _draw_diff_document(p: QPainter) -> None:
    page = QPainterPath(QPointF(11, 2))
    page.lineTo(5, 2)
    page.quadTo(4, 2, 4, 3)
    page.lineTo(4, 17)
    page.quadTo(4, 18, 5, 18)
    page.lineTo(15, 18)
    page.quadTo(16, 18, 16, 17)
    page.lineTo(16, 7)
    page.closeSubpath()
    page.moveTo(11, 2)
    page.lineTo(11, 7)
    page.lineTo(16, 7)
    p.drawPath(page)
    p.drawLine(QPointF(7, 10.5), QPointF(13, 10.5))
    p.drawLine(QPointF(7, 14), QPointF(12, 14))


def _draw_diff_unified(p: QPainter) -> None:
    p.drawRoundedRect(QRectF(2, 3, 16, 14), 1.5, 1.5)
    for y, width in ((7, 9), (10, 6), (13, 8)):
        p.drawLine(QPointF(5.5, y), QPointF(5.5 + width, y))


def _draw_diff_split(p: QPainter) -> None:
    p.drawRoundedRect(QRectF(2, 3, 16, 14), 1.5, 1.5)
    p.drawLine(QPointF(10, 3), QPointF(10, 17))
    for x, y in ((5, 7), (5, 10), (13, 7), (13, 10), (13, 13)):
        p.drawLine(QPointF(x, y), QPointF(x + 2, y))


def _draw_diff_whitespace(p: QPainter) -> None:
    bar = QPainterPath(QPointF(2.5, 9))
    bar.lineTo(2.5, 13)
    bar.lineTo(6.9, 13)
    bar.moveTo(11.4, 13)
    bar.lineTo(17.5, 13)
    bar.lineTo(17.5, 9)
    p.drawPath(bar)
    p.drawLine(QPointF(4, 17), QPointF(16, 3))


def _draw_edit(p: QPainter) -> None:
    pencil = QPainterPath(QPointF(3, 13))
    pencil.lineTo(13.1, 2.9)
    pencil.quadTo(14.5, 1.5, 15.9, 2.9)
    pencil.lineTo(17.1, 4.1)
    pencil.quadTo(18.5, 5.5, 17.1, 6.9)
    pencil.lineTo(7, 17)
    pencil.lineTo(2, 18)
    pencil.closeSubpath()
    p.drawPath(pencil)
    p.drawLine(QPointF(11.5, 4.5), QPointF(15.5, 8.5))
    p.drawLine(QPointF(3, 13), QPointF(7, 17))


def _draw_history(p: QPainter) -> None:
    p.drawArc(QRectF(2.7, 2.7, 14.8, 14.8), 163 * 16, -312 * 16)
    path = QPainterPath(QPointF(2.5, 3.5))
    path.lineTo(2.5, 8.5)
    path.lineTo(7.5, 8.5)
    path.moveTo(10, 6)
    path.lineTo(10, 10)
    path.lineTo(13, 12)
    p.drawPath(path)


def _draw_previous_change(p: QPainter) -> None:
    p.drawLine(QPointF(10, 17), QPointF(10, 3))
    _head_up(p, QPointF(10, 3), 6)


def _draw_next_change(p: QPainter) -> None:
    p.drawLine(QPointF(10, 3), QPointF(10, 17))
    _head_down(p, QPointF(10, 17), 6)


def _draw_save(p: QPainter) -> None:
    disk = QPainterPath(QPointF(3, 2.5))
    disk.lineTo(13.5, 2.5)
    disk.lineTo(17, 6)
    disk.lineTo(17, 17.5)
    disk.lineTo(3, 17.5)
    disk.closeSubpath()
    p.drawPath(disk)
    p.drawRect(QRectF(6, 2.5, 6, 5))
    p.drawRect(QRectF(6, 11, 8, 6.5))


def _draw_cancel(p: QPainter) -> None:
    p.drawLine(QPointF(4, 4), QPointF(16, 16))
    p.drawLine(QPointF(4, 16), QPointF(16, 4))


def _draw_branch(p: QPainter) -> None:
    p.drawLine(QPointF(4, 2), QPointF(4, 10))
    p.drawEllipse(QPointF(4, 12), 2, 2)
    p.drawEllipse(QPointF(12, 4), 2, 2)
    path = QPainterPath(QPointF(12, 6))
    path.cubicTo(12, 10, 4, 7, 4, 10)
    p.drawPath(path)


def _draw_commit(p: QPainter) -> None:
    p.drawLine(QPointF(1, 8), QPointF(4.5, 8))
    p.drawEllipse(QPointF(8, 8), 3.5, 3.5)
    p.drawLine(QPointF(11.5, 8), QPointF(15, 8))


def _draw_more(p: QPainter) -> None:
    for x in (3, 8, 13):
        p.drawEllipse(QPointF(x, 8), 0.6, 0.6)


def _draw_minus(p: QPainter) -> None:
    p.drawLine(QPointF(2.5, 8), QPointF(13.5, 8))


def _draw_back(p: QPainter) -> None:
    _draw_minus(p)
    p.drawPolyline([QPointF(7, 3.5), QPointF(2.5, 8), QPointF(7, 12.5)])


def _draw_plus(p: QPainter) -> None:
    _draw_minus(p)
    p.drawLine(QPointF(8, 2.5), QPointF(8, 13.5))


def _draw_hooks(p: QPainter) -> None:
    p.drawPolyline([QPointF(4, 5), QPointF(1, 8), QPointF(4, 11)])
    p.drawPolyline([QPointF(12, 5), QPointF(15, 8), QPointF(12, 11)])
    p.drawLine(QPointF(9.5, 2.5), QPointF(6.5, 13.5))


def _draw_expand(p: QPainter) -> None:
    p.drawPolyline([QPointF(3, 6), QPointF(8, 11), QPointF(13, 6)])


def _draw_collapsed(p: QPainter) -> None:
    p.drawPolyline([QPointF(6, 3), QPointF(11, 8), QPointF(6, 13)])


def _draw_fold_groups(p: QPainter) -> None:
    _head_down(p, QPointF(8, 6), 4)
    _head_up(p, QPointF(8, 10), 4)


def _draw_unfold_groups(p: QPainter) -> None:
    _head_up(p, QPointF(8, 2), 4)
    _head_down(p, QPointF(8, 14), 4)


def _draw_star(p: QPainter) -> None:
    p.drawPolygon([
        QPointF(8, 1.4), QPointF(10.1, 5.7), QPointF(14.8, 6.4),
        QPointF(11.4, 9.7), QPointF(12.2, 14.3), QPointF(8, 12.1),
        QPointF(3.8, 14.3), QPointF(4.6, 9.7), QPointF(1.2, 6.4), QPointF(5.9, 5.7),
    ])


def _draw_star_filled(p: QPainter) -> None:
    p.setBrush(p.pen().brush())
    _draw_star(p)


def _draw_folder(p: QPainter) -> None:
    path = QPainterPath(QPointF(1.5, 3.5))
    path.quadTo(1.5, 2.5, 2.5, 2.5)
    path.lineTo(6, 2.5)
    path.lineTo(8, 5)
    path.lineTo(13.5, 5)
    path.quadTo(14.5, 5, 14.5, 6)
    path.lineTo(14.5, 12.5)
    path.quadTo(14.5, 13.5, 13.5, 13.5)
    path.lineTo(2.5, 13.5)
    path.quadTo(1.5, 13.5, 1.5, 12.5)
    path.closeSubpath()
    p.drawPath(path)


def _draw_cloud(p: QPainter) -> None:
    # Centre the outline used by Fetch and close the gap left for its arrow.
    p.save()
    p.translate(0, 1.5)
    _cloud(p)
    p.drawLine(QPointF(4, 11), QPointF(12.1, 11))
    p.restore()


def _draw_cloud_off(p: QPainter) -> None:
    _draw_cloud(p)
    start, end = QPointF(1.7, 1.7), QPointF(14.3, 14.3)
    # Clear a narrow gutter so the slash stays legible on any row background.
    p.save()
    p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
    p.setPen(QPen(p.pen().color(), 3.8))
    p.drawLine(start, end)
    p.restore()
    p.drawLine(start, end)


def _draw_tag(p: QPainter) -> None:
    p.drawPolygon([
        QPointF(1.5, 2), QPointF(8, 2), QPointF(14.5, 8.5),
        QPointF(8.5, 14.5), QPointF(1.5, 7.5),
    ])
    p.drawEllipse(QPointF(5.2, 5.6), 0.9, 0.9)


def _draw_layers(p: QPainter) -> None:
    p.drawPolygon([QPointF(8, 1.5), QPointF(14.5, 5), QPointF(8, 8.5), QPointF(1.5, 5)])
    for y in (8, 11):
        p.drawPolyline([QPointF(1.5, y), QPointF(8, y + 3.5), QPointF(14.5, y)])


def _draw_check(p: QPainter) -> None:
    p.drawPolyline([QPointF(2.5, 8), QPointF(6.5, 12), QPointF(13.5, 4)])


def _draw_arrow_up(p: QPainter) -> None:
    p.drawLine(QPointF(8, 13.5), QPointF(8, 2.5))
    _head_up(p, QPointF(8, 2.5), 4.5)


def _draw_arrow_down(p: QPainter) -> None:
    p.drawLine(QPointF(8, 2.5), QPointF(8, 13.5))
    _head_down(p, QPointF(8, 13.5), 4.5)


def spinner_timer(parent: QObject, on_frame: Callable[[], None]) -> QTimer:
    """Request smooth updates only while the owning control is busy."""
    timer = QTimer(parent)
    timer.setTimerType(Qt.TimerType.PreciseTimer)
    timer.setInterval(16)
    timer.timeout.connect(on_frame)
    return timer


def spinner_angle() -> float:
    """Keep all indicators in phase even when the GUI misses a frame."""
    return -360.0 * (monotonic_ns() % _SPINNER_PERIOD_NS) / _SPINNER_PERIOD_NS


def spinner_icon(angle: float) -> QIcon:
    """An animated progress arc on the same high-DPI grid as toolbar icons."""
    pm = _render(
        lambda p: p.drawArc(QRectF(3, 3, 10, 10), round(angle * 16), 270 * 16),
        current_theme().accent_hover,
    )
    icon = QIcon(pm)
    icon.addPixmap(pm, QIcon.Mode.Disabled)
    return icon


_DIFF_DRAWERS: dict[str, DrawFn] = {
    "diff_changes": _draw_diff_changes,
    "diff_document": _draw_diff_document,
    "diff_unified": _draw_diff_unified,
    "diff_split": _draw_diff_split,
    "diff_whitespace": _draw_diff_whitespace,
    "edit": _draw_edit,
    "history": _draw_history,
    "previous_change": _draw_previous_change,
    "next_change": _draw_next_change,
    "save": _draw_save,
    "cancel": _draw_cancel,
}

_DRAWERS: dict[str, DrawFn] = {
    **_DIFF_DRAWERS,
    "branch": _draw_branch,
    "commit": _draw_commit,
    "more": _draw_more,
    "plus": _draw_plus,
    "minus": _draw_minus,
    "back": _draw_back,
    "hooks": _draw_hooks,
    "expand": _draw_expand,
    "collapsed": _draw_collapsed,
    "fold_groups": _draw_fold_groups,
    "unfold_groups": _draw_unfold_groups,
    "star": _draw_star,
    "star_filled": _draw_star_filled,
    "folder": _draw_folder,
    "cloud": _draw_cloud,
    "cloud_off": _draw_cloud_off,
    "tag": _draw_tag,
    "layers": _draw_layers,
    "check": _draw_check,
    "archive": _archive,
    "arrow_up": _draw_arrow_up,
    "arrow_down": _draw_arrow_down,
    "sparkles": _draw_sparkles,
    "undo": _draw_undo,
    "redo": _draw_redo,
    "fetch": _draw_fetch,
    "pull": _draw_pull,
    "push": _draw_push,
    "publish": _draw_publish,
    "stash_push": _draw_stash_push,
    "stash_pop": _draw_stash_pop,
    "search": _draw_search,
    "filters": _draw_filters,
    "copy": _draw_copy,
}

_CACHE: dict[tuple[str | None, ...], QIcon] = {}


def _render(draw: DrawFn, color: str) -> QPixmap:
    size, stroke = (20, 1.55) if draw in _DIFF_DRAWERS.values() else (_ICON_SIZE, _STROKE)
    pm = QPixmap(size * _DPR, size * _DPR)
    pm.setDevicePixelRatio(_DPR)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor(color), stroke)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    draw(painter)
    painter.end()
    return pm


def toolbar_icon(
    name: str, *, color: str | None = None, checked_color: str | None = None,
) -> QIcon:
    """Return the themed :class:`QIcon` for ``name`` (see ``_DRAWERS``)."""
    theme = current_theme()
    normal = color or theme.text
    active = color or theme.accent_hover
    key = (name, normal, theme.text_disabled, active, checked_color)
    icon = _CACHE.get(key)
    if icon is None:
        draw = _DRAWERS[name]
        icon = QIcon()
        icon.addPixmap(_render(draw, normal), QIcon.Mode.Normal, QIcon.State.Off)
        disabled = _render(draw, theme.text_disabled)
        icon.addPixmap(disabled, QIcon.Mode.Disabled, QIcon.State.Off)
        icon.addPixmap(_render(draw, active), QIcon.Mode.Active, QIcon.State.Off)
        if checked_color is not None:
            checked = _render(draw, checked_color)
            icon.addPixmap(checked, QIcon.Mode.Normal, QIcon.State.On)
            icon.addPixmap(checked, QIcon.Mode.Active, QIcon.State.On)
            icon.addPixmap(disabled, QIcon.Mode.Disabled, QIcon.State.On)
        _CACHE[key] = icon
    return icon


def chevron_icon(style: QStyle, expanded: bool) -> QIcon:
    """Return a chevron icon tinted with the theme's text color.

    The standard pixmap (SP_ArrowRight / SP_ArrowDown) is drawn in
    the platform's icon color, which on Windows stays near-black
    even when a dark QSS is applied. We walk the source's alpha
    channel and replace every non-transparent pixel with the
    theme's text color, so the chevron reads like the row label
    next to it. A direct pixel walk is more reliable than a
    ``QPainter`` composition pass on the offscreen Qt platform
    used by the test suite.
    """
    standard = (
        QStyle.StandardPixmap.SP_ArrowDown
        if expanded
        else QStyle.StandardPixmap.SP_ArrowRight
    )
    source = style.standardPixmap(standard)
    if source.isNull():
        return QIcon(source)

    image = source.toImage().convertToFormat(QImage.Format.Format_ARGB32)
    text_color = QColor(current_theme().text)
    r, g, b = text_color.red(), text_color.green(), text_color.blue()

    for y in range(image.height()):
        for x in range(image.width()):
            alpha = (image.pixel(x, y) >> 24) & 0xFF
            if alpha:
                image.setPixel(x, y, (alpha << 24) | (r << 16) | (g << 8) | b)

    return QIcon(QPixmap.fromImage(image))


def icon_names() -> list[str]:
    """All glyph names understood by :func:`toolbar_icon`."""
    return sorted(_DRAWERS)
