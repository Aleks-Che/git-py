"""Configuration for executing Git inside an SSH session."""
import json
import os

import pytest
from src.utils.config import load_config, normalize_config, save_config


@pytest.mark.parametrize("bad", [0, -1, 86_401, "600", True, None, 1.5])
def test_invalid_ssh_timeouts_fall_back_to_defaults(bad):
    config = normalize_config({
        "remote_call_timeout_s": bad, "remote_op_timeout_s": bad, "remote_control_master": "yes",
    })
    assert config["remote_call_timeout_s"] == 30
    assert config["remote_op_timeout_s"] == 300
    assert config["remote_control_master"] == (os.name == "posix")


@pytest.mark.parametrize("bad", [1, "true", None, [], {"enabled": True}])
def test_auto_reconnect_requires_a_boolean_opt_in(bad):
    assert normalize_config({"remote_auto_reconnect": bad})["remote_auto_reconnect"] is False


def test_ssh_timeouts_persist_independently_of_local_push(tmp_path):
    path = tmp_path / "settings.json"
    values = {
        "remote_call_timeout_s": 9, "remote_op_timeout_s": 600, "remote_control_master": False,
        "remote_auto_reconnect": True, "push_timeout_seconds": 567,
    }
    save_config(path, values)
    config = load_config(path)
    assert {key: config[key] for key in values} == values


def _remote(**changes):
    return {
        "kind": "remote", "host": "build", "user": "dev", "port": 2222,
        "path": "~/Repo", "from_config": True, **changes,
    }


@pytest.mark.parametrize("record", [
    None, True, 12, "invalid", {}, {"kind": "unknown", "path": "repo"},
    {"kind": "local", "path": {}}, {"kind": "local", "path": "https://name:secret@example/r"},
    _remote(host=None), _remote(host=""), _remote(host="-oOption=value"),
    _remote(host="name:secret@host"), _remote(host=["host"]),
    _remote(user=[]), _remote(user="name:secret"), _remote(user="bad name"),
    _remote(port=True), _remote(port=0), _remote(port="22"), _remote(port=65536),
    _remote(from_config=1), _remote(from_config="true"), _remote(from_config=[]),
    _remote(path=None), _remote(path=""), _remote(path="repo\n"), _remote(path="\ud800"),
    _remote(path="~//repo"), _remote(path=r"C:\repo"),
    _remote(path="git@example:repo.git"), _remote(path="https://name:secret@example/r"),
])
def test_invalid_record_is_skipped_without_selecting_a_neighbouring_server(record):
    local = {"kind": "local", "path": "project"}
    data = {"repo_tabs": [local, record, _remote()], "active_repo_tab": 1}
    config = normalize_config(data)
    assert config["repo_tabs"] == [local, _remote()]
    assert config["active_repo_tab"] == 0
    assert config["recent_repos"] == ["project"] and config["active_repo"] == "project"
    assert normalize_config(config) == config


@pytest.mark.parametrize("index", [None, [], False, True, "1", 1.0, 1000, -2])
def test_invalid_or_missing_selection_never_selects_an_arbitrary_server(index):
    data = {"repo_tabs": [_remote(), _remote(path="~/Other")]}
    if index is not None:
        data["active_repo_tab"] = index
    config = normalize_config(data)
    assert config["active_repo_tab"] == -1
    data["repo_tabs"].insert(1, {"kind": "local", "path": "local"})
    assert normalize_config(data)["active_repo_tab"] == 1


def test_active_index_tracks_the_same_destination_across_filtered_and_duplicate_records():
    alias = _remote()
    manual = _remote(from_config=False)
    second_path = _remote(path="~/repo")
    local = {"kind": "local", "path": "local"}
    records = [None, alias, local, manual, alias, second_path, local]
    normalized = [alias, local, manual, second_path]
    for selected, mapped in [(0, 1), (1, 0), (2, 1), (3, 2), (4, 0), (5, 3), (6, 1), (-1, -1)]:
        config = normalize_config({"repo_tabs": records, "active_repo_tab": selected})
        assert config["repo_tabs"] == normalized
        assert config["active_repo_tab"] == mapped
        assert config["recent_repos"] == ["local"]
        assert config["active_repo"] == ("local" if mapped == 1 else None)


def test_tab_whitelist_applies_on_raw_json_read_and_save_without_mutating_input(tmp_path):
    path = tmp_path / "settings.json"
    private = {
        "identity_file": "/secret/key", "password": "secret", "token": "secret",
        "url": "https://secret@host/r", "command": ["secret"], "custom": {"nested": "secret"},
    }
    data = {
        "repo_tabs": [
            {"kind": "local", "path": "local", **private},
            _remote(**private), _remote(host="ssh://user:secret@example"),
        ],
        "active_repo_tab": 1,
        "recent_repos": ["https://user:secret@host/project"],
        "active_repo": "user:secret@host:path",
        "future": {"enabled": True},
    }
    original = json.dumps(data)
    path.write_text(original, encoding="utf-8")
    from_disk = load_config(path)
    assert "secret" not in json.dumps(from_disk)
    assert from_disk["repo_tabs"] == [{"kind": "local", "path": "local"}, _remote()]
    save_config(path, data)
    assert "secret" not in path.read_text(encoding="utf-8")
    assert json.dumps(data) == original
    assert load_config(path) == from_disk
    assert from_disk["future"] == {"enabled": True}


def test_legacy_config_discards_credential_urls_and_invalid_metadata(tmp_path):
    path = tmp_path / "settings.json"
    save_config(path, {
        "repo_tabs": {"password": "secret"},
        "active_repo_tab": {"password": "secret"},
        "recent_repos": [
            "repo", "git:secret@host:path", " https://user:secret@host/path", r"C:\src\@work",
        ],
        "active_repo": "https://example/repo?secret",
    })
    assert "secret" not in path.read_text(encoding="utf-8")
    config = load_config(path)
    assert config["repo_tabs"] == [] and config["active_repo_tab"] == -1
    assert config["recent_repos"] == ["repo", r"C:\src\@work"]
    assert config["active_repo"] is None
