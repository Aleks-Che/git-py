"""Entry point: create ``QApplication``, show :class:`MainWindow`, run the event loop.

Use as a module (``python -m src.main``) during development. A console
script entry point is intentionally deferred — see
``docs/archive/plans/IMPLEMENTATION_PLAN.md`` Stage 0 notes.
"""
from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication

from src.ui.main_window import MainWindow
from src.utils.config import default_config_path, load_config
from src.utils.theme import apply_theme, theme_from_config


def main() -> int:
    """Create the application, show the main window, and run the Qt event loop."""
    app = QApplication(sys.argv)
    path = default_config_path()
    apply_theme(app, theme_from_config(load_config(path)))
    # Pass the per-user config path so :class:`MainWindow` restores
    # its size and splitter positions from the previous session and
    # writes them back on close. ``default_config_path`` resolves to
    # the Qt AppConfigLocation (``%APPDATA%/git-py/config.json`` on
    # Windows, ``~/.config/git-py/config.json`` on Linux, etc.).
    window = MainWindow(config_path=path)
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
