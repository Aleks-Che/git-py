"""R9 read-only smoke. Only the ssh_live parameter uses a real SSH server.

GIT_PY_SSH_TEST_TARGET accepts a configured alias (devbox:~/project or
devbox:/srv/project) or a manual ssh://[user@]host[:port]/absolute/path.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import unquote

import pytest
from src.core.exceptions import GitError
from src.core.remote.clone import validate_remote_path
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.target import SshTarget
from src.core.remote.transport import CommandTransport, LocalTransport, SshTransport

_ENV = "GIT_PY_SSH_TEST_TARGET"


def _destination(value: str) -> tuple[SshTarget, str]:
    if "?" in value or "#" in value:
        raise ValueError
    if "://" in value:
        match = re.fullmatch(
            r"ssh://(?:([^@/:]+)@)?(\[[^]]+\]|[^@/:]+)(?::([0-9]{1,5}))?(/.*)", value,
        )
        if not match:
            raise ValueError
        user, host, port, path = match.groups()
        target = SshTarget(host, user or "", int(port or 22))
        path = unquote(path, errors="strict")
    else:
        alias, _, path = value.partition(":")
        if not path.startswith(("/", "~/")):
            raise ValueError
        target = SshTarget(alias, from_config=True)
    validate_remote_path(path)
    return target, path


def _read_repository(transport: CommandTransport) -> None:
    with RemoteRepositoryManager(transport) as repo:
        repo.open()
        assert repo.is_open
        head, _ = repo.head_info()
        assert {file.path for file in repo.get_status()} == set(repo.get_raw_status())
        history = repo.get_all_history(max_count=10)
        assert len(history) == min(10, repo.count_all_history())
        assert len({commit.sha for commit in history}) == len(history)
        if head:
            assert repo.get_history(max_count=1)[0].sha == head
        else:
            assert not repo.get_history(max_count=1)
    assert not repo.is_open


def _live_transport() -> SshTransport:
    value = os.getenv(_ENV)
    if not value:
        pytest.skip(f"Set {_ENV} to enable the live SSH check")
    try:
        target, path = _destination(value)
    except (ValueError, GitError):
        pass
    else:
        return SshTransport(target, path)
    pytest.fail(f"Expected {_ENV}=alias:~/repo or ssh://user@host:port/path", pytrace=False)


def _live_smoke() -> None:
    try:
        _read_repository(_live_transport())
    except Exception as error:
        reason = type(error).__name__
    else:
        return
    # Fail outside the except clause. Pytest otherwise prints the original exception
    # (including private paths, refs or commit messages) even with pytrace=False.
    pytest.fail(f"SSH repository read failed ({reason})", pytrace=False)


@pytest.mark.parametrize("backend", ["local", pytest.param("ssh", marks=pytest.mark.ssh_live)])
def test_repository_read_smoke(backend, request):
    if backend == "ssh":
        _live_smoke()
    else:
        repo = request.getfixturevalue("committed_repo")
        _read_repository(LocalTransport(repo.path))


@pytest.mark.parametrize(("value", "target", "path"), [
    ("devbox:~/project", SshTarget("devbox", from_config=True), "~/project"),
    ("devbox:/srv/project", SshTarget("devbox", from_config=True), "/srv/project"),
    ("ssh://dev@example.invalid:2222/tmp/a%20b", SshTarget("example.invalid", "dev", 2222),
     "/tmp/a b"),
    ("ssh://[::1]/repo", SshTarget("::1"), "/repo"),
])
def test_live_target_modes(value, target, path):
    assert _destination(value) == (target, path)


@pytest.mark.parametrize("value", [
    "ssh://dev:secret@example.invalid/repo", "ssh://example.invalid/repo?token=secret",
    "https://example.invalid/secret", "ssh://host:99999/secret", "alias:secret",
    "devbox:~/secret\nfolder", "-bad:/secret",
])
def test_invalid_target_fails_before_ssh_without_echoing_input(value, monkeypatch):
    monkeypatch.setenv(_ENV, value)
    with pytest.raises(pytest.fail.Exception) as failure:
        _live_transport()
    assert "Expected" in str(failure.value) and "secret" not in str(failure.value)


def test_live_failure_hides_the_original_diagnostic(monkeypatch):
    def failed(*args, **kwargs):
        raise GitError("private server output")

    monkeypatch.setenv(_ENV, "ssh://dev@example.invalid:2222/srv/project")
    monkeypatch.setattr(SshTransport, "_execute", failed)
    with pytest.raises(pytest.fail.Exception) as failure:
        _live_smoke()
    assert str(failure.value) == "SSH repository read failed (GitError)"
    assert failure.value.__context__ is None


def test_live_smoke_over_local_shell_is_read_only(monkeypatch, committed_repo, ssh_shell):
    root = Path(committed_repo.path)
    index = root / ".git" / "index"
    file = root / "hello.txt"
    file.write_bytes(b"Uncommitted work\n")
    before = index.read_bytes(), committed_repo.head_commit.sha
    monkeypatch.setenv(_ENV, "example.invalid:~/repo")
    _live_smoke()
    assert ssh_shell
    assert (index.read_bytes(), committed_repo.head_commit.sha) == before
    assert file.read_bytes() == b"Uncommitted work\n"
