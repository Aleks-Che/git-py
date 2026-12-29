"""Read optional defaults from Git's effective configuration."""
from __future__ import annotations

import os
import subprocess


def configured_email() -> str:
    """Return Git's default author email, or an empty optional key comment."""
    try:
        result = subprocess.run(
            ["git", "config", "user.email"], capture_output=True, check=False,
            encoding="utf-8", errors="replace", timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""
