"""Strict, versioned and private-by-default transfer of UI preferences."""
from __future__ import annotations

import json
from copy import deepcopy

import pytest
from PySide6.QtGui import QKeySequence
from src.core.graph_v2 import BRANCH_PALETTE
from src.utils.config import normalize_config, save_config
from src.utils.settings_transfer import (
    HOTKEY_ACTIONS,
    SETTINGS_KEYS,
    export_settings,
    import_settings,
    validate_hotkeys,
)


def _write(path, settings, version=1):
    path.write_text(json.dumps({"version": version, "settings": settings}), encoding="utf-8")


def test_export_whitelists_interface_fields_only(tmp_path):
    path = tmp_path / "shared" / "interface.json"
    local = {
        "ai": {"api_key": "private", "prompts": ["private"]},
        "ssh_private_key": "/private/id", "ssh_public_key": "/private/id.pub",
        "author_name": "private", "author_email": "private@example.org",
        "recent_repos": ["private"], "active_repo": "private",
        "history_search_presets": {"private": {"text": "private"}},
        "favorite_branches": {"private": ["feature/private"]},
        "graph_configs": {"private": [260, 100, 50]},
        "splitter_sizes": {"private": [1, 2]}, "window_size": [1234, 567],
        "future": {"password": "private"},
        "theme": "light", "hotkeys": {"undo": "alt+Z", "custom": "private"},
    }
    original = deepcopy(local)
    export_settings(path, local)
    data = path.read_text(encoding="utf-8")
    assert "private" not in data and local == original
    versioned = json.loads(data)
    assert set(versioned) == {"version", "settings"} and versioned["version"] == 1
    fields = versioned["settings"]
    assert set(fields) == set(SETTINGS_KEYS) == {
        "theme", "repo_tab_layout", "branch_view_mode", "branch_colors", "graph_font_size",
        "diff_font_size", "diff_split", "diff_view_mode", "image_diff_mode", "hotkeys",
    }
    assert fields["theme"] == "light"
    assert fields["branch_view_mode"] == "folders"
    assert set(fields["hotkeys"]) == set(HOTKEY_ACTIONS)
    assert fields["hotkeys"]["undo"] == "Alt+Z"
    assert fields["hotkeys"]["redo"] == "Ctrl+Y"
    assert fields["hotkeys"]["commit"] == "Ctrl+Return"


def test_import_preview_never_writes_or_aliases_the_active_configuration(tmp_path):
    incoming = tmp_path / "incoming.json"
    local = tmp_path / "local.json"
    imported = normalize_config({
        "theme": "light", "branch_colors": list(BRANCH_PALETTE), "repo_tab_layout": "stacked",
        "graph_font_size": 24, "diff_font_size": 8, "hotkeys": {"fetch": "Meta+L"},
        "diff_view_mode": "full_document", "diff_split": True, "image_diff_mode": "swipe",
        "branch_view_mode": "flat", "author_name": "Not transferable",
    })
    export_settings(incoming, imported)
    current = {
        "author_name": "Local", "hotkeys": {"future": "Alt+P"},
        "ai": {"api_key": "keep"}, "window_size": [1200, 900],
        "recent_repos": ["private"], "future": {"values": [1, 2]},
    }
    save_config(local, current)
    before = incoming.read_bytes(), local.read_bytes(), deepcopy(current)
    preview = import_settings(incoming, current)
    assert set(normalize_config({})) <= set(preview)
    for key in SETTINGS_KEYS:
        if key == "hotkeys":
            assert preview[key] == {**imported[key], "future": "Alt+P"}
        else:
            assert preview[key] == imported[key]
    for key in current.keys() - {"hotkeys"}:
        assert preview[key] == current[key]
    preview["hotkeys"].clear()
    preview["future"]["values"].append(3)
    preview["recent_repos"].clear()
    assert (incoming.read_bytes(), local.read_bytes(), current) == before


def test_partial_import_validates_against_unchanged_bindings(tmp_path):
    path = tmp_path / "settings.json"
    current = normalize_config({"theme": "light", "hotkeys": {"push": "Ctrl+L"}})
    _write(path, {"hotkeys": {"pull": "Ctrl+L, D"}})
    with pytest.raises(ValueError, match="conflict"):
        import_settings(path, current)
    _write(path, {"hotkeys": {"pull": "Ctrl+E, D"}})
    preview = import_settings(path, current)
    assert preview["theme"] == "light"
    assert preview["hotkeys"] == {**current["hotkeys"], "pull": "Ctrl+E, D"}


@pytest.mark.parametrize("version", [True, 1.0, "1", None, [], {}, 0, 2])
def test_version_is_exactly_the_supported_integer(tmp_path, version):
    path = tmp_path / "settings.json"
    _write(path, {"theme": "light"}, version)
    with pytest.raises(ValueError):
        import_settings(path, {})


@pytest.mark.parametrize("payload", [
    b"[]", b"null", b"\xff", b"{bad", b"{}", b'{"theme":"dark"}',
    b'{"version":1,"settings":{"theme":"light"},"ai":{}}',
    b'{"version":1,"version":1,"settings":{"theme":"light"}}',
    b'{"version":1,"settings":{"theme":"dark","theme":"light"}}',
    b'{"version":1,"settings":{"hotkeys":{"undo":"Alt+X","undo":"Alt+Z"}}}',
    pytest.param(b"[" * 2000 + b"]" * 2000, id="nested"),
    pytest.param(b" " * 65536 + b'{"version":1,"settings":{"theme":"light"}}', id="oversize"),
])
def test_invalid_document_is_rejected_without_adjusting_local_settings(tmp_path, payload):
    path = tmp_path / "settings.json"
    path.write_bytes(payload)
    config = {"theme": "dark"}
    with pytest.raises(ValueError):
        import_settings(path, config)
    assert config == {"theme": "dark"}
    assert path.read_bytes() == payload


@pytest.mark.parametrize("settings", [
    None, [], {}, {"unknown": "value"}, {"theme": "light", "ssh_private_key": "key"},
    {"author_name": "Other"}, {"ai": {}}, {"active_repo": "/other"}, {"window_size": [10, 20]},
    {"theme": "automatic"}, {"theme": []}, {"theme": None}, {"theme": "dark\x00"},
    {"repo_tab_layout": "unsupported"}, {"repo_tab_layout": True},
    {"branch_view_mode": "unsupported"}, {"branch_view_mode": True},
    {"favorite_branches": {}},
    {"branch_colors": ["#001122"]}, {"branch_colors": {}},
    {"branch_colors": [*BRANCH_PALETTE[:-1], "#11223344"]},
    {"branch_colors": [*BRANCH_PALETTE[:-1], "red;"]},
    {"graph_font_size": 25}, {"graph_font_size": 8.0}, {"diff_font_size": False},
    {"diff_font_size": -1}, {"diff_font_size": "10"}, {"diff_split": 0},
    {"diff_split": "true"}, {"diff_view_mode": "unknown"}, {"image_diff_mode": "invalid"},
    {"hotkeys": {"custom": "Ctrl+X"}}, {"hotkeys": {"undo": "Ctrl+Q"}}, {"hotkeys": []},
])
def test_malformed_or_private_fields_reject_the_entire_import(tmp_path, settings):
    path = tmp_path / "settings.json"
    _write(path, settings)
    with pytest.raises(ValueError):
        import_settings(path, {})


@pytest.mark.parametrize("binding, expected", [
    ("F1", "F1"), ("shift+F10", "Shift+F10"), ("Alt+Up", "Alt+Up"),
    ("ctrl + alt + L", "Ctrl+Alt+L"), ("Meta+F8", "Meta+F8"),
    ("Ctrl++", "Ctrl++"), ("Ctrl+,", "Ctrl+,"), ("Ctrl+,, Ctrl+E", "Ctrl+,, Ctrl+E"),
    ("Alt+Delete", "Alt+Del"), ("Num+Ctrl+1", "Ctrl+Num+1"),
    ("Ctrl+E, D", "Ctrl+E, D"), ("Ctrl+E, D, A, B", "Ctrl+E, D, A, B"),
])
def test_portable_shortcuts_are_canonical(binding, expected):
    validated = validate_hotkeys({"rebase_earlier": binding})
    assert validated["rebase_earlier"] == expected
    assert set(validated) == set(HOTKEY_ACTIONS)


@pytest.mark.parametrize("binding", [
    "", " ", True, None, [], {}, 1, "Alt+NoSuchKey", "Alt+Shift", "Ctrl", "Ctrl+",
    "Alt+Ctrl+Ctrl+Z", "Ctrl+E, Unknown", "Ctrl+E, D, A, B, C", "Ctrl+E\n", "\ud800",
    "a", "Shift+A", "5", "Num+3", "Space", "Ctrl+O", "Ctrl+Q, K",
])
def test_invalid_or_reserved_shortcuts_are_rejected(binding):
    with pytest.raises(ValueError):
        validate_hotkeys({"undo": binding})


@pytest.mark.parametrize("mapping", [
    None, [], {"extension": "Ctrl+U"}, {"undo": "ctrl+y"},
    {"redo": "ctrl+alt+f1", "undo": "Alt+Ctrl+F1"},
    {"undo": "Alt+Delete", "redo": "Alt+Del"},
    {"undo": "Ctrl+L", "redo": "Ctrl+L, F"},
    {"undo": "Ctrl+L, F", "redo": "Ctrl+L"},
    {"undo": "Ctrl+L, F, J", "redo": "Ctrl+L, F"},
    {"undo": "Ctrl+Return"}, {"commit": "Ctrl+S"},
])
def test_collisions_check_aliases_both_prefix_directions_and_unchanged_defaults(mapping):
    with pytest.raises(ValueError):
        validate_hotkeys(mapping)


def test_platform_open_and_quit_actions_are_reserved(qapp):
    for action in (QKeySequence.StandardKey.Open, QKeySequence.StandardKey.Quit):
        sequence = QKeySequence(action)
        if not sequence.isEmpty():
            shortcut = sequence.toString(QKeySequence.SequenceFormat.PortableText)
            with pytest.raises(ValueError):
                validate_hotkeys({"undo": shortcut})


def test_export_failure_never_erases_the_previous_file(tmp_path, monkeypatch):
    path = tmp_path / "interface.json"
    export_settings(path, {})
    previous = path.read_bytes()
    with pytest.raises(ValueError):
        export_settings(path, {"hotkeys": {"undo": "Ctrl+Y"}})
    assert path.read_bytes() == previous

    def deny(*args):
        raise PermissionError("test")

    monkeypatch.setattr("src.utils.config.os.replace", deny)
    with pytest.raises(PermissionError):
        export_settings(path, {"theme": "light"})
    assert path.read_bytes() == previous
    assert not list(tmp_path.glob("*.tmp"))
