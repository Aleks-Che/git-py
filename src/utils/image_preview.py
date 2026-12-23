"""Image format recognition and decoding, shared by the ViewModels and UI."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import PurePosixPath

from PySide6.QtCore import QBuffer, QByteArray, QIODevice
from PySide6.QtGui import QImage, QImageReader

from src.core.exceptions import GitError
from src.core.image_diff import MAX_IMAGE_BYTES

MAX_IMAGE_PIXELS = 16 * 1024 * 1024
MAX_DECODED_BYTES = 64 * 1024 * 1024


@lru_cache(maxsize=1)
def _image_extensions() -> frozenset[str]:
    # Keep familiar formats routed to the viewer even if a Qt image plugin is
    # unavailable: the user should see a decode error, not binary text.
    common = {"png", "jpg", "jpeg", "gif", "bmp", "webp", "svg", "svgz", "ico", "tif", "tiff"}
    supported = {bytes(f).decode("ascii") for f in QImageReader.supportedImageFormats()}
    return frozenset(common | supported)


def is_image_path(path: str | None) -> bool:
    return bool(path and PurePosixPath(path).suffix.lower().lstrip(".") in _image_extensions())


@dataclass(frozen=True)
class ImagePreview:
    image: QImage
    version: str
    byte_size: int


@dataclass(frozen=True)
class ImageSide:
    """Absence (path=None) is distinct from a missing object or a decode failure."""

    path: str | None
    version: str
    preview: ImagePreview | None = None
    error: str = ""


@dataclass(frozen=True)
class ImageDiff:
    before: ImageSide
    after: ImageSide


def decode_image(data: bytes) -> QImage:
    """Decode from memory; QImage is safe to produce in a worker thread."""
    if len(data) > MAX_IMAGE_BYTES:
        raise GitError(f"Image exceeds the input limit of {MAX_IMAGE_BYTES:,} bytes.")
    buffer = QBuffer()
    buffer.setData(QByteArray(data))
    buffer.open(QIODevice.OpenModeFlag.ReadOnly)
    reader = QImageReader(buffer)
    reader.setDecideFormatFromContent(True)
    reader.setAutoTransform(True)
    size = reader.size()
    if size.isEmpty():
        raise GitError(f"Cannot display image: {reader.errorString()}")
    # Avoid changing the process-wide QImageReader allocation limit. Check
    # the declared dimensions first, including high-depth PNG and TIFF data.
    pixels = size.width() * size.height()
    depth = max(32, QImage.toPixelFormat(reader.imageFormat()).bitsPerPixel())
    stride = ((size.width() * depth + 31) // 32) * 4
    if pixels > MAX_IMAGE_PIXELS or stride * size.height() > MAX_DECODED_BYTES:
        raise GitError(f"Image {size.width()} × {size.height()} exceeds the decode limit.")
    image = reader.read()
    if image.isNull():
        raise GitError(f"Cannot display image: {reader.errorString()}")
    if image.sizeInBytes() > MAX_DECODED_BYTES or image.width() * image.height() > MAX_IMAGE_PIXELS:
        raise GitError("Image exceeds the decode limit.")
    return image
