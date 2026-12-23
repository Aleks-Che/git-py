"""Compare two already decoded images using one viewport transform."""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, QSignalBlocker, QSizeF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QImage, QPainter, QPen
from PySide6.QtWidgets import (
    QBoxLayout,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from src.utils.image_preview import ImageDiff, ImageSide
from src.utils.theme import Theme, current_theme, watch_theme

_MODES = {"two_up": "Two up", "swipe": "Swipe", "onion_skin": "Onion skin"}


def _image(side: ImageSide) -> QImage | None:
    if side.path is None or side.error or side.preview is None or side.preview.image.isNull():
        return None
    return side.preview.image


def _unavailable(side: ImageSide) -> str:
    if side.path is None:
        return "File not present"
    return side.error or "Image preview is unavailable."


class _CaptionWidget(QLabel):
    """Keep long filenames and refs out of the parent splitter's minimum width."""

    def __init__(self) -> None:
        super().__init__()
        self._compact = ""
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def display(self, text: str, compact: str = "") -> None:
        self._compact = compact
        self.setToolTip(text)
        self.setAccessibleName(text)
        self._elide()

    def _elide(self) -> None:
        width = self.contentsRect().width()
        text = self.toolTip()
        if self._compact and self.fontMetrics().horizontalAdvance(text) > width:
            text = self._compact
        self.setText(self.fontMetrics().elidedText(text, Qt.TextElideMode.ElideMiddle, width))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._elide()


class _SideHeaderWidget(QWidget):
    def __init__(self, label: str) -> None:
        super().__init__()
        self._label = label
        self.version = _CaptionWidget()
        font = self.version.font()
        font.setBold(True)
        self.version.setFont(font)
        self.path = _CaptionWidget()
        self.info = _CaptionWidget()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        for caption in (self.version, self.path, self.info):
            layout.addWidget(caption)

    def display(self, side: ImageSide | None) -> None:
        if side is None:
            for caption in (self.version, self.path, self.info):
                caption.display("")
            return
        self.version.display(f"{self._label} · {side.version}")
        self.path.display(side.path or "—")
        image = _image(side)
        if image is None:
            self.info.display(_unavailable(side))
            return
        size = side.preview.byte_size
        amount = f"{size / 1024:.1f} KiB" if size < 1024**2 else f"{size / 1024**2:.1f} MiB"
        dimensions = f"{image.width()} × {image.height()} px"
        self.info.display(f"{dimensions} · {amount}", dimensions)


class _ComparisonCanvasWidget(QWidget):
    """An image pixel has the same scale and origin in both versions."""

    zoom_changed = Signal(float)
    split_changed = Signal(int)

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumSize(1, 1)
        self.setMouseTracking(True)
        self.setAccessibleName("Image comparison")
        self.setAccessibleDescription("Scroll to zoom. Drag to pan both images.")
        self.pair: ImageDiff | None = None
        self.mode = "two_up"
        self.zoom = 1.0
        self.pan = QPointF()
        self.split = self.opacity = 50
        self._fit = True
        self._extent = QSizeF(0, 0)
        self._drag = ""
        self._last = QPointF()

    def display(self, pair: ImageDiff | None, mode: str) -> None:
        self.pair = pair
        self.mode = mode
        self._extent = QSizeF(0, 0)
        if pair:
            for side in (pair.before, pair.after):
                image = _image(side)
                if image is not None:
                    self._extent = self._extent.expandedTo(QSizeF(image.size()))
        self._drag = ""
        self.unsetCursor()
        self.fit_image()

    def set_mode(self, mode: str) -> None:
        self.mode = mode
        self._drag = ""
        self.unsetCursor()
        self._update_transform()

    def _pane(self, right: bool) -> QRectF:
        if self.mode != "two_up":
            return QRectF(self.rect())
        width = (self.width() - 1) // 2
        return QRectF(self.width() - width if right else 0, 0, width, self.height())

    def _fit_zoom(self) -> float:
        if self._extent.isEmpty():
            return 1.0
        pane = self._pane(False)
        return min(1.0, max(1, pane.width() - 24) / self._extent.width(),
                   max(1, pane.height() - 24) / self._extent.height())

    def _update_transform(self) -> None:
        if self._fit:
            self.zoom = self._fit_zoom()
            self.pan = QPointF()
        else:
            pane = self._pane(False)
            dx = max(0.0, (self._extent.width() * self.zoom - pane.width()) / 2)
            dy = max(0.0, (self._extent.height() * self.zoom - pane.height()) / 2)
            self.pan = QPointF(max(-dx, min(dx, self.pan.x())), max(-dy, min(dy, self.pan.y())))
        self.zoom_changed.emit(self.zoom)
        self.update()

    def fit_image(self) -> None:
        self._fit = True
        self._update_transform()

    def set_zoom(self, factor: float, anchor: QPointF | None = None) -> None:
        if self._extent.isEmpty():
            return
        self._fit = False
        factor = max(min(0.01, self._fit_zoom()), min(32.0, factor))
        offset = QPointF()
        if anchor is not None:
            offset = anchor - self._pane(anchor.x() >= self.width() / 2).center()
        self.pan = offset - (offset - self.pan) * (factor / self.zoom)
        self.zoom = factor
        self._update_transform()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_transform()

    def wheelEvent(self, event) -> None:  # noqa: N802
        delta = event.angleDelta().y() or event.pixelDelta().y()
        if not delta or self._extent.isEmpty():
            event.ignore()
            return
        self.set_zoom(self.zoom * (1.25 if delta > 0 else 0.8), event.position())
        event.accept()

    def _near_divider(self, point: QPointF) -> bool:
        return self.mode == "swipe" and abs(self.width() * self.split / 100 - point.x()) <= 10

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.MouseButton.LeftButton or self._extent.isEmpty():
            super().mousePressEvent(event)
            return
        self._last = event.position()
        self._drag = "divider" if self._near_divider(self._last) else "pan"
        self.setCursor(Qt.CursorShape.SplitHCursor if self._drag == "divider"
                       else Qt.CursorShape.ClosedHandCursor)
        event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        point = event.position()
        if self._drag == "divider":
            self.split_changed.emit(max(0, min(100, round(100 * point.x() / self.width()))))
        elif self._drag == "pan":
            self.pan += point - self._last
            self._last = point
            self._update_transform()
        elif self._near_divider(point):
            self.setCursor(Qt.CursorShape.SplitHCursor)
        else:
            self.unsetCursor()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self._drag:
            self._drag = ""
            self.unsetCursor()
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def _checkerboard(self) -> QBrush:
        tile = QImage(20, 20, QImage.Format.Format_RGB32)
        theme = current_theme()
        tile.fill(QColor(theme.bg))
        accent = QColor(theme.text)
        accent.setAlpha(38)
        painter = QPainter(tile)
        painter.fillRect(0, 0, 10, 10, accent)
        painter.fillRect(10, 10, 10, 10, accent)
        painter.end()
        return QBrush(tile)

    def _layer(self, painter: QPainter, image: QImage, area: QRectF, checker: QBrush) -> None:
        # Clip in image coordinates too. Zooming a large image never allocates
        # a scaled copy or submits a giant target rectangle to Qt's rasterizer.
        origin = area.topLeft()
        target = QRectF(origin, QSizeF(image.size()) * self.zoom)
        clip = painter.clipBoundingRect()
        visible = target.intersected(clip)
        background = visible if self.mode == "two_up" else area.intersected(clip)
        # Identical transparent pixels must have identical checker colours.
        painter.setBrushOrigin(origin)
        painter.fillRect(background, checker)
        if visible.isEmpty():
            return
        source = QRectF((visible.topLeft() - origin) / self.zoom, visible.size() / self.zoom)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, self.zoom < 1)
        painter.drawImage(visible, image, source)

    def _area(self, pane: QRectF) -> QRectF:
        size = self._extent * self.zoom
        center = pane.center() + self.pan
        return QRectF(round(center.x() - size.width() / 2),
                      round(center.y() - size.height() / 2), size.width(), size.height())

    def _paint_pane(
        self, painter: QPainter, side: ImageSide, right: bool, checker: QBrush,
    ) -> None:
        pane = self._pane(right)
        painter.setClipRect(pane)
        image = _image(side)
        if image is None:
            flags = Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWrapAnywhere
            painter.setPen(QColor(current_theme().text))
            painter.drawText(pane.adjusted(10, 8, -10, -8), flags, _unavailable(side))
            return
        area = self._area(pane)
        if self.mode == "swipe":
            x = round(self.width() * self.split / 100)
            if right:
                pane.setLeft(x)
            else:
                pane.setRight(x)
            painter.setClipRect(pane)
        self._layer(painter, image, area, checker)

    def _paint_onion(self, painter: QPainter, checker: QBrush) -> None:
        pane = self._pane(False)
        area = self._area(pane)
        painter.setClipRect(pane)
        if self.opacity < 100:
            self._layer(painter, _image(self.pair.before), area, checker)
        if self.opacity == 0:
            return
        after = _image(self.pair.after)
        if self.opacity == 100:
            self._layer(painter, after, area, checker)
            return
        # Flatten the second layer over the same checkerboard before mixing.
        # Transparent pixels then fade to the background instead of retaining
        # the previous image. The temporary buffer is bounded by the viewport.
        visible = area.intersected(pane).toAlignedRect()
        if visible.isEmpty():
            return
        ratio = self.devicePixelRatioF()
        buffer = QImage(visible.size() * ratio, QImage.Format.Format_ARGB32_Premultiplied)
        buffer.setDevicePixelRatio(ratio)
        buffer.fill(Qt.GlobalColor.transparent)
        overlay = QPainter(buffer)
        overlay.translate(-visible.topLeft())
        overlay.setClipRect(visible)
        self._layer(overlay, after, area, checker)
        overlay.end()
        painter.setOpacity(self.opacity / 100)
        painter.drawImage(visible.topLeft(), buffer)

    def paintEvent(self, event) -> None:  # noqa: N802
        if not self.pair:
            return
        painter = QPainter(self)
        theme = current_theme()
        checker = self._checkerboard()
        if self.mode == "onion_skin":
            self._paint_onion(painter, checker)
        else:
            self._paint_pane(painter, self.pair.before, False, checker)
            self._paint_pane(painter, self.pair.after, True, checker)
            painter.setClipping(False)
            if self.mode == "swipe":
                x = round(self.width() * self.split / 100)
                y = self.height() // 2
                color = QColor(theme.accent)
                painter.setPen(QPen(color, 2))
                painter.drawLine(x, 0, x, self.height())
                painter.setBrush(color)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                painter.drawRoundedRect(x - 8, y - 15, 16, 30, 5, 5)
                painter.setPen(QColor(theme.text_on_accent))
                for dx in (-2, 2):
                    painter.drawLine(x + dx, y - 6, x + dx, y + 6)
            else:
                color = QColor(theme.text)
                color.setAlpha(64)
                painter.fillRect(self.width() // 2, 0, 1, self.height(), color)
        painter.end()


class ImageDiffWidget(QWidget):
    """Show an immutable before/after preview. The VM owns file reads and decoding."""

    mode_changed = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._mode = "two_up"
        self._canvas = _ComparisonCanvasWidget()
        self._canvas.zoom_changed.connect(self._show_zoom)
        self._mode_box = QComboBox()
        self._mode_box.setAccessibleName("Image comparison mode")
        for key, title in _MODES.items():
            self._mode_box.addItem(title, key)
        self._mode_box.currentIndexChanged.connect(
            lambda index: self.set_mode(self._mode_box.itemData(index)),
        )
        self._zoom_label = QLabel()
        self._zoom_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._zoom_label.setMinimumWidth(self.fontMetrics().horizontalAdvance("3200%"))
        zoom = QHBoxLayout()
        zoom.setSpacing(2)
        self._buttons = []
        for text, tip, action in (
            ("−", "Zoom out", lambda: self._canvas.set_zoom(self._canvas.zoom * 0.8)),
            ("+", "Zoom in", lambda: self._canvas.set_zoom(self._canvas.zoom * 1.25)),
            ("100%", "Actual size", lambda: self._canvas.set_zoom(1)),
            ("Fit", "Fit both images", self._canvas.fit_image),
        ):
            button = QToolButton()
            button.setText(text)
            button.setToolTip(tip)
            button.setAccessibleName(tip)
            button.clicked.connect(action)
            self._buttons.append(button)
            zoom.addWidget(button)
            if text == "−":
                zoom.addWidget(self._zoom_label)
        toolbar = QWidget()
        toolbar.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._tools = QBoxLayout(QBoxLayout.Direction.LeftToRight, toolbar)
        self._tools.setContentsMargins(0, 0, 0, 0)
        self._tools.addWidget(self._mode_box)
        self._tools.addStretch()
        self._tools.addLayout(zoom)
        self._adjustment = QWidget()
        self._slider = QSlider(Qt.Orientation.Horizontal)
        self._slider.setRange(0, 100)
        self._canvas.split_changed.connect(self._slider.setValue)
        self._slider.valueChanged.connect(self._adjust)
        self._amount = QLabel()
        row = QHBoxLayout(self._adjustment)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self._amount)
        row.addWidget(self._slider, 1)

        self._before = _SideHeaderWidget("Before")
        self._after = _SideHeaderWidget("After")
        headers = QHBoxLayout()
        headers.setSpacing(16)
        headers.addWidget(self._before, 1)
        headers.addWidget(self._after, 1)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(toolbar)
        layout.addWidget(self._adjustment)
        layout.addLayout(headers)
        layout.addWidget(self._canvas, 1)
        status = QWidget()
        self._message = QLabel()
        self._message.setWordWrap(True)
        self._message.setTextFormat(Qt.TextFormat.PlainText)
        self._message.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._message.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._progress = QProgressBar()
        self._progress.setRange(0, 0)
        self._progress.setTextVisible(False)
        self._progress.setMaximumHeight(5)
        status_layout = QVBoxLayout(status)
        status_layout.addStretch()
        status_layout.addWidget(self._message)
        status_layout.addWidget(self._progress)
        status_layout.addStretch()
        self._stack = QStackedWidget()
        self._stack.addWidget(status)
        self._stack.addWidget(content)
        QVBoxLayout(self).addWidget(self._stack)
        self.clear()
        self._apply_theme(current_theme())
        watch_theme(self._apply_theme)

    def _apply_theme(self, theme: Theme) -> None:
        # A new display() would reset pan, zoom and the user's comparison position.
        size = f"font-size: {theme.diff_font_size}pt;" if theme.diff_font_size else ""
        for side in (self._before, self._after):
            for caption in (side.version, side.path, side.info):
                caption.setStyleSheet(size)
                caption._elide()
        self._message.setStyleSheet(size)
        self._canvas.setStyleSheet(size)
        self._canvas.update()
        self.update()

    def mode(self) -> str:
        """Return the preference, retained when a missing side requires Two up."""
        return self._mode

    def set_mode(self, mode: str) -> None:
        if mode not in _MODES or mode == self._mode:
            return
        self._mode = mode
        self._configure_controls()
        self.mode_changed.emit(mode)

    def pair(self) -> ImageDiff | None:
        return self._canvas.pair

    def clear(self) -> None:
        self._stack.setCurrentIndex(0)
        self._canvas.display(None, "two_up")
        self._before.display(None)
        self._after.display(None)
        self._message.clear()
        self._progress.hide()

    def show_loading(self, path: str) -> None:
        self.clear()
        self._message.setText(f"Loading images…\n{path}")
        self._progress.show()

    def show_error(self, message: str) -> None:
        self.clear()
        self._message.setText(message)

    def set_pair(self, pair: ImageDiff) -> None:
        self._progress.hide()
        self._message.clear()
        self._before.display(pair.before)
        self._after.display(pair.after)
        self._canvas.display(pair, "two_up")
        self._configure_controls()
        self._stack.setCurrentIndex(1)

    def _configure_controls(self) -> None:
        pair = self.pair()
        if pair is None:
            return
        available = [_image(side) is not None for side in (pair.before, pair.after)]
        for button in self._buttons:
            button.setEnabled(any(available))
        mode = self._mode if all(available) else "two_up"
        self._mode_box.setEnabled(all(available))
        self._mode_box.setToolTip(
            "Compare versions" if all(available) else "Both images are needed to blend or swipe.",
        )
        with QSignalBlocker(self._mode_box):
            self._mode_box.setCurrentIndex(self._mode_box.findData(mode))
        self._canvas.set_mode(mode)
        self._adjustment.setVisible(mode != "two_up")
        if mode != "two_up":
            value = self._canvas.split if mode == "swipe" else self._canvas.opacity
            with QSignalBlocker(self._slider):
                self._slider.setValue(value)
            self._adjust(value)

    def _show_zoom(self, zoom: float) -> None:
        label = f"{zoom:.0%}" if zoom >= 0.01 else f"{zoom:.2%}"
        self._zoom_label.setText(label if zoom >= 0.0001 else "<0.01%")

    def _adjust(self, amount: int) -> None:
        if self._canvas.mode == "swipe":
            self._canvas.split = amount
            label = "Split"
        else:
            self._canvas.opacity = amount
            label = "After opacity"
        self._amount.setMinimumWidth(self._amount.fontMetrics().horizontalAdvance(f"{label}  100%"))
        self._amount.setText(f"{label}  {amount}%")
        self._slider.setAccessibleName(label)
        self._canvas.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(current_theme().bg))
        painter.end()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        controls = self._mode_box.sizeHint().width() + self._zoom_label.sizeHint().width()
        controls += sum(button.sizeHint().width() for button in self._buttons)
        direction = QBoxLayout.Direction
        self._tools.setDirection(
            direction.TopToBottom if self.width() < controls + 48 else direction.LeftToRight,
        )
