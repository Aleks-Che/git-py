"""Bind the main view and the modeless revision comparison to the same layouts."""
from src.ui.widgets.diff_view_widget import DiffViewWidget
from src.ui.widgets.image_diff_widget import ImageDiffWidget
from src.viewmodels.diff_preferences_viewmodel import DiffPreferencesViewModel


def bind_diff_preferences(
    preferences: DiffPreferencesViewModel, text: DiffViewWidget,
    image: ImageDiffWidget | None = None,
) -> None:
    text.set_split_enabled(preferences.split)
    text.split_changed.connect(preferences.set_split)
    preferences.split_changed.connect(text.set_split_enabled)
    if image is None:
        return
    image.set_mode(preferences.image_mode)
    image.mode_changed.connect(preferences.set_image_mode)
    preferences.image_mode_changed.connect(image.set_mode)
