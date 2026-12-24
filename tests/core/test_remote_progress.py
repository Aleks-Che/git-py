"""Exercise the streaming transfer transport with local Git and stand-in children."""
from __future__ import annotations

import subprocess
import sys
import threading
import time

import pytest
from src.core.exceptions import AuthError, NetworkError, RemoteTransportError
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport, SshTransport


def _program(monkeypatch, script, *args):
    """Use actual pipes and process cleanup, substituting only the executable."""
    command = [sys.executable, "-c", script, *map(str, args)]
    monkeypatch.setattr(LocalTransport, "_network_argv", lambda self, git, t: command)


def test_progress_reaches_owner_before_exit_and_both_pipes_are_drained(tmp_path, monkeypatch):
    ack = tmp_path / "ack"
    _program(monkeypatch, r"""
import os, sys, time
from pathlib import Path
assert os.read(0, 1) == b''
os.write(1, b'\x00out\n' + b'x' * 200000)
os.write(2, b'remote: Counting objects:   7% (1/14)\r')
while not Path(sys.argv[1]).exists():
    time.sleep(0.01)
os.write(2, b'Writing objects:  2')
time.sleep(0.04)
os.write(2, b'3% (4/17)\rWriting objects:  23%\r456%\n')
os.write(2, b'Writing objects: 100%\nResolving deltas: 88%\r\xff')
""", ack)
    events = []
    owner = threading.get_ident()

    def on_progress(value):
        events.append((threading.get_ident(), value))
        if value == 7:
            ack.touch()

    result = LocalTransport().run_network(["push"], progress=on_progress, timeout=8)
    assert result.stdout == b"\0out\n" + b"x" * 200000
    assert result.stderr.endswith(b"88%\r\xff")
    assert events == [(owner, percent) for percent in (7, 23, 88, 100)]


def test_rejected_push_does_not_expose_server_output_or_claim_success(monkeypatch):
    _program(monkeypatch, r"""
import os, sys
os.write(2, b'Writing objects:  57%\rWriting objects: 100%\n')
os.write(2, b'fatal: Authentication failed for https://user:token@private.local/p\n')
sys.exit(128)
""")
    seen = []
    with pytest.raises(AuthError) as failure:
        LocalTransport().run_network(["push"], progress=seen.append)
    assert seen == [57]
    assert "private" not in str(failure.value) and "token" not in str(failure.value)
    result = LocalTransport().run_network(["push"], check=False)
    assert result.returncode == 128 and b"token" in result.stderr
    assert "token" not in repr(result)


def test_slow_process_and_its_child_cannot_hold_the_pipes_open(monkeypatch):
    _program(monkeypatch, r"""
import subprocess, sys, time
subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(12)'])
time.sleep(12)
""")
    start = time.monotonic()
    with pytest.raises(NetworkError, match="timed out"):
        LocalTransport().run_network(["fetch"], timeout=0.6)
    assert time.monotonic() - start < 6


def test_closed_invalid_and_secret_requests_fail_before_launch(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected process launch")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    with LocalTransport() as session:
        for args in (["status"], [], ["fetch", "https://user:secret@host/path"]):
            with pytest.raises(RemoteTransportError) as failure:
                session.run_network(args)
            assert "secret" not in str(failure.value)
        with pytest.raises(RemoteTransportError):
            session.run_network(["push"], timeout=0)
    with pytest.raises(RemoteTransportError, match="closed"):
        session.run_network(["push"])


@pytest.mark.parametrize("ssh", [True, False])
def test_real_push_to_local_bare_uses_progress_and_disables_hooks(
    tmp_path, ssh_diverged, ssh_shell, ssh, monkeypatch,
):
    file, git = ssh_diverged
    name = "origin's $(touch unexpected) directory"
    bare = tmp_path / name
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    hook = file.parent / ".git/hooks/pre-push"
    hook.write_bytes(b"#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    monkeypatch.setenv("GIT_SSH_COMMAND", "local-override")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "")
    if ssh:
        key = tmp_path / "client-key"
        key.touch()
        transport = SshTransport(
            SshTarget("example.invalid", identity_file=str(key)), "~/repo", control_master=False,
        )
    else:
        transport = LocalTransport(file.parent)
    seen = []
    with transport:
        result = transport.run_network(
            ["push", "--progress", "--porcelain", "--", "../" + name, "main"],
            progress=seen.append,
        )
        assert result.returncode == 0 and b"refs/heads/main" in result.stdout
        assert seen[-1] == 100
        assert all(isinstance(v, int) and 0 <= v <= 100 for v in seen)
        with LocalTransport(bare) as upstream:
            tip = upstream.run(["rev-parse", "main"]).stdout.strip().decode()
            assert tip == git("rev-parse", "main")
        assert not (file.parent / "unexpected").exists()
        assert not (tmp_path / "unexpected").exists()
        if ssh:
            assert len(ssh_shell) == 1
            command = ssh_shell[0]
            assert "GIT_TERMINAL_PROMPT=0" in command
            assert "ForwardAgent=no" in command and "StrictHostKeyChecking=yes" in command
            assert "local-override" not in command and "client-key" not in command
            assert "GIT_ALLOW_PROTOCOL=file:git:ssh:http:https" in command


def test_configured_external_protocol_cannot_run(tmp_git_repo):
    with LocalTransport(tmp_git_repo) as session:
        session.run(["config", "protocol.ext.allow", "always"])
        session.run(["config", "remote.bad.url", "ext::invalid-command"])
        result = session.run_network(["fetch", "--progress", "bad"], check=False)
        assert result.returncode and b"not allowed" in result.stderr


def test_observer_failure_does_not_turn_success_into_failed_push(monkeypatch):
    _program(monkeypatch, "import os; os.write(2, b'Writing objects: 9%')")
    seen = []

    def observer(value):
        seen.append(value)
        raise RuntimeError("UI already closed")

    assert not LocalTransport().run_network(["push"], progress=observer).returncode
    assert seen == [9]
