"""Alias discovery is purely local: no Include traversal and no command execution."""

import subprocess
from pathlib import Path

import pytest
from src.core.exceptions import GitError
from src.core.remote.ssh_config import SshHostInfo, parse_ssh_config, read_ssh_config


def test_aliases_case_comments_quotes_and_first_obtained_values(tmp_path):
    config = tmp_path / "config"
    config.write_text(r'''
        # Include ignored.conf
        hOsT = build-alt build
            HostName=worker.internal  # local network
            user = "engineer"
            PORT 2222
            IdentityFile "C:\Users\One Two\.ssh\key #1"
            IdentityFile ~/.ssh/also-valid
        Host BUILD
            User later
        Host mirror
            User "deploy"
        Host *
            Port 443
            User default
            IdentityFile ~/.ssh/common
    ''', encoding="utf-8-sig")
    result = parse_ssh_config(str(config))
    assert result == [
        SshHostInfo(alias, "worker.internal", "engineer", 2222, r"C:\Users\One Two\.ssh\key #1")
        for alias in ("build-alt", "build")
    ] + [SshHostInfo("mirror", "mirror", "deploy", 443, "~/.ssh/common")]
    assert "key #1" not in repr(result)
    assert not read_ssh_config(config).has_include


def test_global_values_wildcards_and_exclusions_are_not_choices(tmp_path):
    config = tmp_path / "config"
    config.write_text("""
        Port 2200
        Host ci-* !ci-prod
            User build
        Host ci-prod ci-dev
            User admin
            Port 2222
        Host web? !web2
            User deploy
        Host web1 web2
        Host backup !backup
        Host *
            User fallback
    """, encoding="utf-8")
    assert parse_ssh_config(config) == [
        SshHostInfo("ci-prod", "ci-prod", "admin", 2200),
        SshHostInfo("ci-dev", "ci-dev", "build", 2200),
        SshHostInfo("web1", "web1", "deploy", 2200),
        SshHostInfo("web2", "web2", "fallback", 2200),
    ]


def test_include_match_and_commands_are_never_evaluated(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.write_text("""
        iNcLuDe=servers.conf
        Host work
          ProxyCommand ssh jump -W %h:%p
          ProxyJump jump
        Match exec "echo should-not-run"
          User should-not-apply
        Host independent
          IdentityFile ~/.ssh/id_ed25519
    """, encoding="utf-8")
    (tmp_path / "servers.conf").write_text("Host hidden\n", encoding="utf-8")
    before = config.read_bytes()
    original = Path.read_text

    def read_only_config(path, **kwargs):
        assert path == config
        return original(path, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_only_config)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("unexpected process"))
    result = read_ssh_config(config)
    assert result.has_include
    assert result.hosts == (
        SshHostInfo("work", "work"),
        SshHostInfo("independent", "independent", identity_file="~/.ssh/id_ed25519"),
    )
    assert config.read_bytes() == before


@pytest.mark.parametrize("port", ["0", "-1", "65536", "NaN", "1" * 5000])
def test_malformed_hosts_are_skipped_not_replaced_with_defaults(tmp_path, port):
    config = tmp_path / "config"
    config.write_text(f"""
        Host invalid
            Port {port}
        Host "unterminated
            User nobody
        Host broken
            IdentityFile "unfinished
        Host valid
            Port 65535
    """, encoding="utf-8")
    result = read_ssh_config(config)
    assert result.incomplete
    assert result.hosts == (SshHostInfo("valid", "valid", port=65535),)


def test_missing_empty_and_unreadable_are_distinct(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    config = tmp_path / ".ssh" / "config"
    assert not read_ssh_config().found
    assert parse_ssh_config(config) == []
    config.parent.mkdir()
    config.write_text("# Include another.conf\nHost *\n", encoding="utf-8")
    result = read_ssh_config()
    assert result.found and not result.has_include and not result.hosts
    config.write_bytes(b"Host secret\xff\n")
    with pytest.raises(GitError, match="Cannot read") as error:
        read_ssh_config()
    assert "secret" not in str(error.value)
    with pytest.raises(GitError, match="Cannot read"):
        parse_ssh_config(config.parent)
