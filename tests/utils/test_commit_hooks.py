"""Commit-hook trust is local, opt-in and scoped to one canonical working copy."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from src.utils.config import (
    commit_hooks_enabled,
    load_author_signature,
    load_config,
    normalize_config,
    save_config,
    set_commit_hooks_enabled,
)
from src.utils.settings_transfer import export_settings, import_settings


def test_default_commit_identity_query_uses_no_console(monkeypatch):
    profile = {"user.name": "User", "user.email": "user@example.org"}
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs["creationflags"]))
        return subprocess.CompletedProcess(command, 0, stdout=profile[command[-1]] + "\n")

    monkeypatch.setattr(subprocess, "run", run)
    signature = load_author_signature({})
    assert signature.name == "User" and signature.email == "user@example.org"
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    assert calls == [(["git", "config", "--global", key], flags) for key in profile]


@pytest.mark.parametrize("value", [True, False, None, "20", 2.0, {}, [], 0, -1, 3601])
def test_invalid_hook_timeout_uses_the_default(value):
    assert normalize_config({"commit_hook_timeout_seconds": value})[
        "commit_hook_timeout_seconds"
    ] == 120


@pytest.mark.parametrize("timeout", [1, 120, 3600])
def test_hook_timeout_round_trip(tmp_path, timeout):
    path = tmp_path / "settings.json"
    save_config(path, {"commit_hook_timeout_seconds": timeout})
    assert load_config(path)["commit_hook_timeout_seconds"] == timeout


def test_specific_worktree_only_aliases_deduplicated_and_revocable(tmp_path):
    primary = tmp_path / "Основная копия"
    linked = tmp_path / "linked"
    submodule = primary / "nested"
    submodule.mkdir(parents=True)
    linked.mkdir()
    alias = linked / ".." / primary.name
    config = normalize_config({"active_repo": str(primary), "future": {"enabled": True}})
    assert not commit_hooks_enabled(config, str(primary))
    for path in (primary, alias, primary):
        set_commit_hooks_enabled(config, str(path), True)
    assert config["commit_hooks_trusted_paths"] == [str(primary.resolve())]
    assert commit_hooks_enabled(config, str(alias))
    for path in (linked, submodule, tmp_path):
        assert not commit_hooks_enabled(config, str(path))
    set_commit_hooks_enabled(config, str(linked), True)
    saved = tmp_path / "config.json"
    save_config(saved, config)
    config = load_config(saved)
    assert commit_hooks_enabled(config, str(primary))
    assert commit_hooks_enabled(config, str(linked))
    set_commit_hooks_enabled(config, str(alias), False)
    assert not commit_hooks_enabled(config, str(primary))
    assert commit_hooks_enabled(config, str(linked))
    assert config["future"] == {"enabled": True}


def test_no_implicit_global_permission_or_relative_fallback(tmp_path):
    file = tmp_path / "file"
    file.write_bytes(b"data")
    for raw in (True, "true", str(tmp_path), {str(tmp_path): True}, [None, 1, ".", "\0"]):
        config = normalize_config({"commit_hooks_trusted_paths": raw})
        assert config["commit_hooks_trusted_paths"] == []
        assert not commit_hooks_enabled(config, str(tmp_path))
    for path in (None, "", ".", "\0", str(file), str(tmp_path / "missing")):
        set_commit_hooks_enabled(config, path, True)
        assert not commit_hooks_enabled(config, path)
    for enabled in (1, "true", [], None):
        set_commit_hooks_enabled(config, str(tmp_path), enabled)
    assert config["commit_hooks_trusted_paths"] == []


def test_never_follow_persisted_paths_when_loading_or_checking_grants(tmp_path, monkeypatch):
    old = tmp_path / "old"
    current = tmp_path / "current"
    current.mkdir()
    original = Path.resolve

    def resolve(path, *args, **kwargs):
        assert path != old, "A stored path may have become a link to another repository"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    config = normalize_config({"commit_hooks_trusted_paths": [str(old)]})
    assert not commit_hooks_enabled(config, str(current))


def test_hook_permissions_and_timeouts_are_never_portable(tmp_path):
    config = normalize_config({"commit_hook_timeout_seconds": 18})
    set_commit_hooks_enabled(config, str(tmp_path), True)
    shared = tmp_path / "interface.json"
    export_settings(shared, config)
    assert "commit_hook" not in shared.read_text(encoding="utf-8")
    preview = import_settings(shared, {})
    assert not commit_hooks_enabled(preview, str(tmp_path))
    assert preview["commit_hook_timeout_seconds"] == 120
    for fields in ({"commit_hooks_trusted_paths": [str(tmp_path)]},
                   {"commit_hook_timeout_seconds": 1}):
        save_config(shared, {"version": 1, "settings": fields})
        with pytest.raises(ValueError):
            import_settings(shared, config)
    assert commit_hooks_enabled(config, str(tmp_path))
    assert config["commit_hook_timeout_seconds"] == 18
