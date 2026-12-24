"""Protect the argv boundary between the local process and the remote login shell."""
from __future__ import annotations

import os
import shlex
from dataclasses import FrozenInstanceError

import pytest
from src.core.exceptions import RemoteTransportError
from src.core.remote.target import SshTarget, git_argv


@pytest.mark.parametrize("host", [
    "", "-oProxyCommand=invalid", "user@example", "server:2222", "ssh://example",
    "line\nfeed", "x$HOME", "a;echo", "a b", "a/b", "::zz", "[::1]:22", "::1%eth0",
])
def test_host_must_be_one_destination(host):
    with pytest.raises(RemoteTransportError):
        SshTarget(host)


@pytest.mark.parametrize("kwargs", [
    {"user": "a@b"}, {"user": "x y"}, {"user": "-v"}, {"user": "alex\ruser"},
    {"port": "22"}, {"port": 0}, {"port": True}, {"port": 65536},
    {"identity_file": "key\0name"}, {"from_config": "false"},
])
def test_reject_invalid_ssh_fields(kwargs):
    with pytest.raises(RemoteTransportError):
        SshTarget("host", **kwargs)


def test_immutable_ipv6_labels_and_port():
    target = SshTarget("[2001:db8::1]", user="git", port=65535)
    target.validate()
    assert target.host == "2001:db8::1"
    assert target.destination == "git@[2001:db8::1]"
    assert target.label == "git@[2001:db8::1]:65535"
    assert target.argv(["--version"])[-2] == target.host
    with pytest.raises(FrozenInstanceError):
        target.host = "other"


def test_manual_target_uses_literal_fields_and_only_quotes_the_remote_command(tmp_path):
    key = tmp_path / "secret key's $name"
    target = SshTarget("build.example", user="_deploy", port=2222, identity_file=str(key))
    path = "/srv/пробы $x 'chr' \n && echo $(false)"
    args = ["show", "HEAD:README.md", "--", "a\nb", "", "a\"; $x", "it's tricky", "--abc"]
    argv = target.argv(args, path)
    assert argv[:2] == ["ssh", "-T"]
    assert argv[-3:-1] == ["--", "build.example"]
    assert argv[argv.index("-p") + 1] == "2222"
    assert argv[argv.index("-l") + 1] == "_deploy"
    assert argv[argv.index("-i") + 1] == str(key)
    assert argv[argv.index("-F") + 1] == "none"
    assert "IdentitiesOnly=yes" in argv
    assert key.name not in repr(target) and key.name not in argv[-1]
    script = shlex.split(argv[-1])
    assert script[script.index("git"):] == ["git", "-C", path, *args]
    assert script[0] == "env" and "LC_ALL=C" in script and "GIT_TERMINAL_PROMPT=0" in script
    nested = next(s for s in script if s.startswith("GIT_SSH_COMMAND="))
    assert "BatchMode=yes" in nested and "ForwardAgent=no" in nested


def test_config_alias_preserves_all_settings_from_openssh_without_exposing_identity():
    target = SshTarget(
        "dev-alias", "hint", port=2202, identity_file="~/.ssh/private-key", from_config=True,
    )
    argv = target.argv(["--version"])
    assert target.label == "hint@dev-alias:2202"
    assert argv[-2] == "dev-alias"
    assert not set(argv) & {"-p", "-i", "-l", "-F", "2202", "hint", "IdentitiesOnly=yes"}
    assert "private-key" not in repr(argv) and "private-key" not in repr(target)
    assert shlex.split(argv[-1])[-2:] == ["git", "--version"]
    for arg in ("BatchMode=yes", "ForwardAgent=no", "StrictHostKeyChecking=yes",
                "PermitLocalCommand=no", "ClearAllForwardings=yes"):
        assert arg in argv
    if os.name == "nt":
        assert "ControlMaster" not in repr(argv) and "-S" not in argv


def test_home_path_is_relative_to_login_directory_only_on_server():
    path = "~/project with spaces"
    argv = SshTarget("test").argv(["status"], path)
    assert shlex.split(argv[-1])[-4:] == ["git", "-C", "project with spaces", "status"]
    assert git_argv(["status"], path) == ["git", "-C", path, "status"]
    assert git_argv(["--version"]) == ["git", "--version"]


@pytest.mark.parametrize("url", [
    "https://secret@host/repo", "https://user:secret@example.invalid/lib",
    "ssh://git:secret@host/path", "https://host/lib?token=secret", "https://host/lib#secret",
])
def test_url_with_credentials_is_not_sent_or_echoed(url):
    with pytest.raises(RemoteTransportError) as raised:
        SshTarget("test").argv(["clone", "--", url, "/srv/proj"])
    assert "secret" not in str(raised.value)


@pytest.mark.parametrize(("args", "path"), [
    ([], None), ("log", None), ([b"log"], None), (["show", "a\0b"], None),
    (["log"], ""), (["log"], "/path\0"), (["log"], "~//project"),
])
def test_invalid_arguments_rejected_before_launch(args, path):
    with pytest.raises(RemoteTransportError):
        SshTarget("test").argv(args, path)
