"""Verify rendered pixels as well as native controls for paired image previews."""
import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QWheelEvent
from PySide6.QtWidgets import QApplication
from src.ui.widgets.image_diff_widget import ImageDiffWidget
from src.utils.image_preview import ImageDiff, ImagePreview, ImageSide, decode_image
from src.utils.theme import DARK_THEME, stylesheet_for_theme


def _side(color, width=160, height=140, *, path="new.png", version="Index"):
    image = QImage(width, height, QImage.Format.Format_ARGB32)
    image.fill(QColor(color))
    return ImageSide(path, version, ImagePreview(image, version, 2048))


def _pixel(canvas, point):
    image = canvas.grab().toImage()
    return image.pixelColor((QPointF(point) * image.devicePixelRatio()).toPoint())


@pytest.fixture
def viewer(qtbot):
    widget = ImageDiffWidget()
    qtbot.addWidget(widget)
    widget.resize(720, 440)
    widget.set_pair(ImageDiff(_side("red", path="old.png", version="HEAD"), _side("blue")))
    widget.show()
    qtbot.waitExposed(widget)
    return widget


def test_two_up_paths_dimensions_and_different_sizes(viewer):
    pair = ImageDiff(viewer.pair().before, _side("blue", 100, 100))
    viewer.set_pair(pair)
    assert viewer.mode() == "two_up"
    assert viewer._before.version.text() == "Before · HEAD"
    assert viewer._after.version.text() == "After · Index"
    assert viewer._before.path.text() == "old.png"
    assert viewer._after.path.text() == "new.png"
    assert "160 × 140 px" in viewer._before.info.text()
    assert "100 × 100 px" in viewer._after.info.text()
    assert "2.0 KiB" in viewer._after.info.text()
    canvas = viewer._canvas
    left = canvas._pane(False).center()
    right = canvas._pane(True).center()
    assert _pixel(canvas, left) == QColor("red")
    assert _pixel(canvas, right) == QColor("blue")
    assert _pixel(canvas, left + QPointF(42, 0)) == QColor("red")
    assert _pixel(canvas, right + QPointF(42, 0)) != QColor("blue")


def test_swipe_clips_each_version_and_drag_updates_slider(qtbot, viewer):
    changed = []
    viewer.mode_changed.connect(changed.append)
    viewer._mode_box.setCurrentIndex(viewer._mode_box.findData("swipe"))
    viewer.set_mode("swipe")
    assert changed == ["swipe"]
    canvas = viewer._canvas
    center = canvas.rect().center()
    point = center + QPoint(24, 0)
    assert _pixel(canvas, center - QPoint(24, 0)) == QColor("red")
    assert _pixel(canvas, point) == QColor("blue")
    destination = center + QPoint(54, 0)
    qtbot.mousePress(canvas, Qt.MouseButton.LeftButton, pos=center)
    qtbot.mouseMove(canvas, pos=destination)
    qtbot.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=destination)
    assert viewer._slider.value() > 50
    assert _pixel(canvas, point) == QColor("red")
    viewer._slider.setValue(0)
    assert _pixel(canvas, center) == QColor("blue")
    viewer._slider.setValue(100)
    assert _pixel(canvas, center) == QColor("red")


def test_onion_interpolates_both_images_and_preserves_transparency(viewer):
    viewer.set_mode("onion_skin")
    canvas = viewer._canvas
    center = canvas.rect().center()
    viewer._slider.setValue(0)
    assert _pixel(canvas, center) == QColor("red")
    viewer._slider.setValue(100)
    assert _pixel(canvas, center) == QColor("blue")
    viewer._slider.setValue(50)
    mixed = _pixel(canvas, center)
    assert mixed.red() == pytest.approx(127, abs=2)
    assert mixed.blue() == pytest.approx(127, abs=2)
    assert mixed.green() == 0

    image = decode_image(
        b'<svg xmlns="http://www.w3.org/2000/svg" width="160" height="140">'
        b'<rect width="80" height="140" fill="blue"/></svg>',
    )
    after = ImageSide("renamed.svg", "Index", ImagePreview(image, "Index", 123))
    viewer.set_pair(ImageDiff(viewer.pair().before, after))
    viewer._slider.setValue(100)
    transparent = center + QPoint(20, 0)
    backdrop = _pixel(canvas, transparent)
    assert backdrop != QColor("red")
    assert backdrop != _pixel(canvas, transparent + QPoint(10, 0))
    viewer._slider.setValue(50)
    mixed = _pixel(canvas, transparent)
    assert mixed.green() == pytest.approx(backdrop.green() / 2, abs=2)
    assert mixed.red() == pytest.approx((backdrop.red() + 255) / 2, abs=2)


def test_identical_alpha_pixels_use_matching_checkerboards(viewer):
    side = _side("transparent")
    viewer.resize(748, 420)
    viewer.set_pair(ImageDiff(side, side))
    canvas = viewer._canvas
    left = canvas._area(canvas._pane(False)).topLeft()
    right = canvas._area(canvas._pane(True)).topLeft()
    for offset in (QPointF(4, 4), QPointF(14, 4)):
        assert _pixel(canvas, left + offset) == _pixel(canvas, right + offset)


def test_fit_zoom_and_pan_share_one_transform(qtbot, viewer):
    pair = ImageDiff(_side("red", 800, 540), _side("blue", 800, 540))
    for side in (pair.before, pair.after):
        painter = QPainter(side.preview.image)
        painter.fillRect(390, 260, 20, 20, QColor("yellow"))
        painter.end()
    viewer.set_pair(pair)
    canvas = viewer._canvas
    fit = canvas.zoom
    assert 0 < fit < 1 and fit * 800 <= canvas.width() / 2
    qtbot.mouseClick(viewer._buttons[2], Qt.MouseButton.LeftButton)
    assert canvas.zoom == 1
    left = canvas._pane(False).center().toPoint()
    right = canvas._pane(True).center().toPoint()
    shift = QPoint(50, 25)
    for point in (left, right):
        assert _pixel(canvas, point) == QColor("yellow")
    qtbot.mousePress(canvas, Qt.MouseButton.LeftButton, pos=left)
    qtbot.mouseMove(canvas, pos=left + shift)
    qtbot.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=left + shift)
    for point in (left, right):
        assert _pixel(canvas, point + shift) == QColor("yellow")
    anchor = left + shift
    wheel = QWheelEvent(
        QPointF(anchor), QPointF(canvas.mapToGlobal(anchor)), QPoint(), QPoint(0, 120),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.ScrollUpdate, False,
    )
    QApplication.sendEvent(canvas, wheel)
    assert canvas.zoom > 1
    for point in (left, right):
        assert _pixel(canvas, point + shift) == QColor("yellow")
    qtbot.mouseClick(viewer._buttons[3], Qt.MouseButton.LeftButton)
    assert canvas.zoom == pytest.approx(fit)
    assert canvas.pan.isNull()
    viewer.resize(1024, 800)
    qtbot.waitUntil(lambda: canvas.zoom > fit)


def test_one_missing_or_broken_image_preserves_other_and_preference(viewer):
    original = viewer.pair()
    viewer.set_mode("onion_skin")
    viewer.set_pair(ImageDiff(ImageSide(None, "HEAD"), original.after))
    assert "not present" in viewer._before.info.text()
    assert not viewer._mode_box.isEnabled() and not viewer._slider.isVisible()
    canvas = viewer._canvas
    assert _pixel(canvas, canvas._pane(True).center()) == QColor("blue")
    broken = ImageSide("broken.png", "Index", error="Cannot decode data")
    viewer.set_pair(ImageDiff(original.before, broken))
    assert "Cannot decode" in viewer._after.info.text()
    assert _pixel(canvas, canvas._pane(False).center()) == QColor("red")
    viewer.set_pair(ImageDiff(ImageSide("bad.svg", "HEAD", error="Decode limit"), broken))
    assert "Decode limit" in viewer._before.info.text()
    assert all(not button.isEnabled() for button in viewer._buttons)
    viewer.set_pair(original)
    assert viewer.mode() == "onion_skin" and viewer._slider.isVisible()
    assert viewer._mode_box.isEnabled()


def test_loading_error_and_clear_drop_images(viewer):
    viewer.show_loading("a.png")
    assert viewer.pair() is None and not viewer._canvas.isVisible()
    assert not viewer._before.path.text() and not viewer._after.info.toolTip()
    assert viewer._progress.isVisible() and "a.png" in viewer._message.text()
    viewer.show_error("Missing commit")
    assert viewer._message.text() == "Missing commit" and not viewer._progress.isVisible()
    viewer.clear()
    assert not viewer._message.text() and viewer.pair() is None


def test_dark_theme_narrow_window_keeps_controls_and_dimensions(qtbot, viewer):
    viewer.setStyleSheet(stylesheet_for_theme(DARK_THEME))
    viewer.resize(260, 380)
    viewer.set_mode("swipe")
    qtbot.waitUntil(lambda: viewer._mode_box.y() < viewer._buttons[-1].y())
    assert viewer.width() == 260
    assert viewer._before.info.text().startswith("160 × 140 px")
    for control in [viewer._mode_box, viewer._slider, *viewer._buttons]:
        assert control.isVisible()
        assert viewer.rect().contains(control.mapTo(viewer, control.rect().bottomRight()))
    assert viewer._canvas.height() > 100
    viewer.grab()


def test_extreme_zoom_of_large_image_is_clipped_to_viewport(viewer):
    side = _side("red", 24_000, 256)
    viewer.set_pair(ImageDiff(side, side))
    viewer.set_mode("onion_skin")
    canvas = viewer._canvas
    canvas.set_zoom(32)
    assert canvas.zoom == 32
    assert _pixel(canvas, canvas.rect().center()) == QColor("red")
