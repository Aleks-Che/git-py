"""Shared layout preferences and the transient WIP review filter."""
from __future__ import annotations

from PySide6.QtCore import QObject, Signal

from src.utils.config import IMAGE_DIFF_MODES


class DiffPreferencesViewModel(QObject):
    """Keep the text layout and image mode consistent across open viewers."""

    split_changed = Signal(bool)
    image_mode_changed = Signal(str)
    wip_filtered_changed = Signal(bool)

    def __init__(self, config: dict, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.split = config.get("diff_split") is True
        self.image_mode = config.get("image_diff_mode", IMAGE_DIFF_MODES[0])
        self.wip_filtered = False

    def set_split(self, enabled: bool) -> None:
        if self.split != enabled:
            self.split = enabled
            self.split_changed.emit(enabled)

    def set_image_mode(self, mode: str) -> None:
        if mode in IMAGE_DIFF_MODES and self.image_mode != mode:
            self.image_mode = mode
            self.image_mode_changed.emit(mode)

    def set_wip_filtered(self, filtered: bool) -> None:
        """A read-only comparison must never change the WIP action guard."""
        if self.wip_filtered != filtered:
            self.wip_filtered = filtered
            self.wip_filtered_changed.emit(filtered)

    def save_to(self, config: dict) -> None:
        config["diff_split"] = self.split
        config["image_diff_mode"] = self.image_mode
