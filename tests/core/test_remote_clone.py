"""Server-side clone validation and protocol, with no SSH server."""
from __future__ import annotations

import pytest
from src.core.exceptions import GitError, GitNotInstalledError
from src.core.remote import transport as git_transport
from src.core.remote.clone import clone_on_server, validate_remote_clone
from src.core.remote.transport import CompletedRemoteCommand, LocalTransport


@pytest.mark.parametrize("source", [
    "git@forge:team/repo.git", "user_name@git.example.org:/srv/git/项目",
    "lab:group/project", "ssh://git@[::1]:2200/project", "https://forge/path%20name.git",
    "ssh://host:2022/org/project", "https://[::1]:8443/repo",
])
def test_server_clone_urls(source):
    validate_remote_clone("/srv/git/заказы 2", source)


@pytest.mark.parametrize("source", [
    "http://forge/p", "git://host/p", "file:///tmp/project", "/home/user/repo",
    "ext::command", "--upload-pack=foo", "-oProxyCommand:repo", "C:/project",
    "ssh://-p/arg", "https://host:65536/p", "ssh://git@host:bad/p",
    "https://secret@host/p", "https://user:secret@host/p", "git:secret@host:path",
    "ssh://user:secret@host/p", "https://host/p?key=secret", "https://host/p#secret",
    "git@forge:repo\nsecret", "ssh://user@host/%0a", "ssh://[wrong/repo",
    "git@host:", "ssh://host/", "https:///project", "",
])
def test_unsupported_sources_are_rejected_without_echoing_credentials(source):
    with pytest.raises(GitError, match="HTTPS") as caught:
        validate_remote_clone("project", source)
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize("path", ["", " ", "~", "~bob/p", "~//srv", "/", "C:/tmp", "a\0", "a\nb"])
def test_invalid_destination_never_reaches_git(path):
    with pytest.raises(GitError, match="directory"):
        clone_on_server(
            None, path, "git@forge:org/project", call_timeout=1, op_timeout=1,
        )


@pytest.mark.parametrize("version", [b"", b"git version 2.9.4", b"2.40", b"not git version 3.0"])
def test_version_is_required_before_clone(version):
    class StubTransport:
        def run(self, args, *, timeout):
            assert args == ["--version"] and timeout == 7
            return CompletedRemoteCommand(version, b"", 0)

    with pytest.raises(GitNotInstalledError, match="Git 2.11"):
        clone_on_server(
            StubTransport(), "project", "git@forge:org/project", call_timeout=7, op_timeout=80,
        )


def test_local_transport_creates_expected_checkout_and_rejects_an_occupied_path(
    committed_repo, tmp_path, monkeypatch,
):
    # Git itself resolves the HTTPS fixture to a local repository. No external
    # network, SSH daemon or global configuration is needed.
    root = tmp_path / "server"
    root.mkdir()
    monkeypatch.chdir(root)
    config = tmp_path / "gitconfig"
    source = (tmp_path / "repo").as_uri()
    url = "https://forge.invalid/org/project.git"
    config.write_text(f'[url "{source}"]\n    insteadOf = {url}\n', encoding="utf-8")
    environment = git_transport._environment() | {
        "GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1", "GIT_ALLOW_PROTOCOL": "file",
    }
    monkeypatch.setattr(git_transport, "_environment", lambda: environment)
    remote_path = "projects/Проект 'A' & B"
    transport = LocalTransport()
    clone_on_server(transport, "~/" + remote_path, url, call_timeout=10, op_timeout=30)
    destination = root / remote_path
    repo = LocalTransport(path=str(destination))
    oid = repo.run(["rev-parse", "HEAD"]).stdout.strip().decode("ascii")
    assert oid == str(committed_repo.repo.head.target)
    assert repo.run(["config", "remote.origin.url"]).stdout.strip().decode() == url
    assert (destination / "hello.txt").read_text() == "hello, world\n"
    sentinel = destination / "keep"
    sentinel.write_bytes(b"untouched")
    with pytest.raises(GitError):
        clone_on_server(transport, remote_path, url, call_timeout=10, op_timeout=30)
    assert sentinel.read_bytes() == b"untouched"
