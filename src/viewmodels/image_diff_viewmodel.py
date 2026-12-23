"""Worker-side conversion of independent Git snapshots to Qt image pairs."""
from __future__ import annotations

from src.core.exceptions import GitError
from src.core.image_diff import (
    ImageBytes,
    ImagePair,
    read_file_image_diff,
    read_revision_image_diff,
)
from src.utils.image_preview import ImageDiff, ImagePreview, ImageSide, decode_image


def _decode(side: ImageBytes) -> ImageSide:
    if side.data is None:
        return ImageSide(side.path, side.version, error=side.error)
    try:
        image = decode_image(side.data)
    except (GitError, MemoryError, RuntimeError, ValueError) as exc:
        return ImageSide(side.path, side.version, error=str(exc) or "Cannot decode image.")
    return ImageSide(side.path, side.version, ImagePreview(image, side.version, len(side.data)))


def decode_image_diff(pair: ImagePair) -> ImageDiff:
    return ImageDiff(_decode(pair.before), _decode(pair.after))


def load_revision_image_diff(
    repo_path: str, base: str | None, target: str, old_path: str | None, new_path: str | None,
) -> ImageDiff:
    return decode_image_diff(
        read_revision_image_diff(repo_path, base, target, old_path, new_path),
    )


def load_file_image_diff(
    repo_path: str, path: str, *, staged: bool = False, sha: str | None = None,
    old_path: str | None = None, parent_index: int = 0,
) -> ImageDiff:
    return decode_image_diff(read_file_image_diff(
        repo_path, path, staged=staged, sha=sha, old_path=old_path, parent_index=parent_index,
    ))
