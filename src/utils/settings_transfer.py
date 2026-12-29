"""Versioned, interface-only settings transfer. Import returns a detached preview."""
from __future__ import annotations

import json
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any

from src.utils.config import _DEFAULT_CONFIG, _known_hotkeys, normalize_config, save_config

SETTINGS_VERSION = 1
SETTINGS_KEYS = (
    "theme", "repo_tab_layout", "branch_view_mode", "branch_colors", "graph_font_size",
    "diff_font_size", "hotkeys", "diff_view_mode", "diff_split", "image_diff_mode",
)
HOTKEY_ACTIONS = tuple(_DEFAULT_CONFIG["hotkeys"])
_MAX_BYTES = 64 * 1024


def validate_hotkeys(mapping: Mapping[str, str]) -> dict[str, str]:
    """Validate all effective shortcuts, using defaults for any omitted actions."""
    return _known_hotkeys(mapping, strict=True)


def _bindings(config: Mapping[str, Any]) -> dict[str, str]:
    shortcuts = config.get("hotkeys", {})
    if not isinstance(shortcuts, Mapping):
        raise ValueError("Expected a mapping of shortcut actions.")
    return {key: shortcuts[key] for key in HOTKEY_ACTIONS if key in shortcuts}


def _checked(values: dict[str, Any], current: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(values, dict) or not values or not values.keys() <= set(SETTINGS_KEYS):
        raise ValueError("Expected only supported interface settings.")
    result = {}
    if "hotkeys" in values:
        changes = values["hotkeys"]
        if not isinstance(changes, Mapping):
            raise ValueError("Expected a mapping of shortcut actions.")
        result["hotkeys"] = validate_hotkeys(_bindings(current) | dict(changes))
    # Reuse the local validators but reject any fallback, including False vs 0.
    fields = {key: value for key, value in values.items() if key != "hotkeys"}
    normalized = normalize_config(fields)
    for key, value in fields.items():
        if type(value) is not type(normalized[key]) or value != normalized[key]:
            raise ValueError(f"Invalid interface setting for {key}.")
        result[key] = normalized[key]
    return result


def export_settings(path: Path | str, config: Mapping[str, Any]) -> None:
    """Atomically export just the allowlisted UI fields and known key bindings."""
    if not isinstance(config, Mapping):
        raise ValueError("Expected a configuration object.")
    fields = {key: config.get(key, _DEFAULT_CONFIG[key]) for key in SETTINGS_KEYS}
    fields["hotkeys"] = _bindings(config)
    save_config(path, {"version": SETTINGS_VERSION, "settings": _checked(fields, {})})


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate key in settings file.")
        result[name] = value
    return result


def _read(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError("Choose a settings JSON file.")
    with path.open("rb") as stream:
        raw = stream.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise ValueError("The settings file exceeds 64 KiB.")
    try:
        payload = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("Invalid UTF-8 settings JSON.") from None
    if not isinstance(payload, dict) or payload.keys() != {"version", "settings"}:
        raise ValueError("Expected a versioned settings file.")
    if type(payload["version"]) is not int or payload["version"] != SETTINGS_VERSION:
        raise ValueError("Unsupported settings version.")
    return payload["settings"]


def import_settings(path: Path | str, config: Mapping[str, Any]) -> dict[str, Any]:
    """Build a full preview, leaving local-only fields, caller and files untouched."""
    if not isinstance(config, Mapping):
        raise ValueError("Expected a configuration object.")
    values = _read(Path(path))
    try:
        preview = normalize_config({key: config[key] for key in SETTINGS_KEYS if key in config})
        preview.update(deepcopy({k: v for k, v in config.items() if k not in SETTINGS_KEYS}))
        changes = _checked(values, preview)
    except RecursionError:
        raise ValueError("Settings data is nested too deeply.") from None
    preview["hotkeys"].update(changes.pop("hotkeys", {}))
    preview.update(changes)
    return preview
