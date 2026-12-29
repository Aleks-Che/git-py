"""Reference rows render distinct, theme-aware glyphs at both UI sizes."""
import pytest
from PySide6.QtCore import QSize
from PySide6.QtGui import QIcon
from src.ui.icons import toolbar_icon
from src.utils.theme import DARK_THEME, LIGHT_THEME


@pytest.mark.parametrize("size", [14, 16])
@pytest.mark.parametrize("theme", [DARK_THEME, LIGHT_THEME], ids=["dark", "light"])
def test_reference_glyphs(qapp, size, theme):
    seen = []
    for key in (
        "fold_groups", "unfold_groups", "star", "star_filled", "folder",
        "cloud", "cloud_off", "tag", "layers", "check", "archive", "arrow_up", "arrow_down",
    ):
        icon = toolbar_icon(key, color=theme.link)
        glyph = icon.pixmap(QSize(size, size), 1.0).toImage()
        disabled = icon.pixmap(QSize(size, size), 1.0, QIcon.Mode.Disabled).toImage()
        assert not glyph.isNull() and glyph != disabled, key
        assert glyph not in seen, key
        seen.append(glyph)
