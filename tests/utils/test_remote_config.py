"""Configuration for executing Git inside an SSH session."""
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


def test_ssh_timeouts_persist_independently_of_local_push(tmp_path):
    path = tmp_path / "settings.json"
    values = {
        "remote_call_timeout_s": 9, "remote_op_timeout_s": 600, "remote_control_master": False,
        "push_timeout_seconds": 567,
    }
    save_config(path, values)
    config = load_config(path)
    assert {key: config[key] for key in values} == values
