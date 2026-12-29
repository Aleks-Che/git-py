"""Use real Git only for local fixtures. SSH is always intercepted before launch."""
from __future__ import annotations

import os
import shlex
import socket
import stat
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
from src.core.exceptions import (
    AuthError,
    GitError,
    GitNotInstalledError,
    MergeConflictError,
    NetworkError,
    RebaseConflictError,
    RemoteTransportError,
    RepositoryNotFoundError,
    SshConnectionError,
)
from src.core.remote.target import SshTarget
from src.core.remote.transport import (
    OPERATION_INFO,
    CompletedRemoteCommand,
    LocalTransport,
    SshTransport,
    raise_for_status,
)


@pytest.fixture
def ssh_run(monkeypatch):
    run = Mock(return_value=subprocess.CompletedProcess([], 0, b"\0\xffoutput", b"warn\xff"))
    monkeypatch.setattr("src.core.remote.transport.subprocess.run", run)
    return run


def test_local_binary_round_trip_and_repository_isolation(tmp_git_repo, monkeypatch):
    monkeypatch.setenv("GIT_DIR", str(tmp_git_repo / "wrong"))
    monkeypatch.setenv("GIT_SSH_COMMAND", "should not run")
    assert LocalTransport().run(["--version"]).stdout.startswith(b"git version ")
    with LocalTransport(tmp_git_repo) as session:
        for data in (b"", b"line1\r\nline2\0\xff\xfe\n" * 10000):
            written = session.run(["hash-object", "-w", "--stdin"], stdin_bytes=data)
            sha = written.stdout.strip().decode("ascii")
            read = session.run(["cat-file", "blob", sha])
            assert read == CompletedRemoteCommand(data, b"", 0)
        failed = session.run(["rev-parse", "--verify", "missing"], check=False)
        assert failed.returncode and failed.stderr
        with pytest.raises(GitError):
            session.run(["rev-parse", "--verify", "missing"])
    with pytest.raises(RemoteTransportError, match="closed"):
        session.run(["status"])


def test_local_and_remote_git_argv_match_for_explicit_path(ssh_run, monkeypatch):
    monkeypatch.setenv("SSH_AUTH_SOCK", "local-agent")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "9")
    monkeypatch.setenv("SENSITIVE_SECRET", "not-for-server")
    args = ["apply", "--cached", "--"]
    path = "/srv/o'connor/repo 1"
    data = b"\0\xffpatch\r\n"
    local = LocalTransport(path).run(args, stdin_bytes=data)
    local_argv = ssh_run.call_args.args[0]
    with SshTransport(SshTarget("host"), path, control_master=False) as remote:
        assert local == remote.run(args, timeout=1.5, stdin_bytes=data)
        argv, options = ssh_run.call_args.args[0], ssh_run.call_args.kwargs
        command = shlex.split(argv[-1])
        assert command[command.index("git"):] == local_argv == ["git", "-C", path, *args]
        assert "ConnectTimeout=2" in argv and options["timeout"] == 1.5
        assert "ControlMaster=auto" not in argv
        assert options["shell"] is False and options["capture_output"] and not options["check"]
        assert options["input"] == data and options["stdin"] is None
        assert options["env"]["SSH_AUTH_SOCK"] == "local-agent"
        assert options["env"]["GIT_TERMINAL_PROMPT"] == "0" and options["env"]["LC_ALL"] == "C"
        assert not {"GIT_CONFIG_COUNT", "SENSITIVE_SECRET"} & options["env"].keys()
        assert "local-agent" not in repr(argv) and "not-for-server" not in repr(argv)
        if os.name == "nt":
            assert options["creationflags"] == subprocess.CREATE_NO_WINDOW
        assert remote.run(["--version"]) == CompletedRemoteCommand(b"\0\xffoutput", b"warn\xff", 0)
        default = ssh_run.call_args
        assert "ConnectTimeout=10" in default.args[0] and default.kwargs["timeout"] == 30
        assert default.kwargs["stdin"] == subprocess.DEVNULL and default.kwargs["input"] is None
    assert ssh_run.call_count == 3


def test_operation_info_shell_preserves_names_lengths_and_nuls(tmp_git_repo, ssh_shell):
    """Execute the generated POSIX program and inspect raw frames, including a zero length."""
    root = tmp_git_repo.parent / "repo 'quoted' [abc] $(echo literal)"
    tmp_git_repo.rename(root)
    admin = root / ".git"
    (admin / "rebase-merge").mkdir()
    files = [
        ("MERGE_HEAD", b""),
        ("rebase-merge/head-name", "refs/heads/ветка-'%s'\n".encode()),
        ("rebase-merge/git-rebase-todo", b"x" * (1024 * 1024)),
    ]
    for name, value in files:
        (admin / name).write_bytes(value)
    (admin / "rebase-merge/unlisted").write_bytes(b"not in the response")
    expected = b"".join(
        name.encode() + b"\0" + str(len(value)).encode() + b"\0" + value
        for name, value in files
    )
    with SshTransport(SshTarget("example.invalid"), str(root), control_master=False) as remote:
        actual = remote.run_batch([OPERATION_INFO, ["rev-parse", "--is-inside-work-tree"]])
    assert len(ssh_shell) == 1
    assert actual == [
        CompletedRemoteCommand(expected, b"", 0), CompletedRemoteCommand(b"true\n", b"", 0),
    ]
    assert actual[:1] == LocalTransport(root).run_batch([OPERATION_INFO])


@pytest.mark.parametrize("kind", ["oversized", "directory"])
def test_operation_info_shell_rejects_unsafe_file(tmp_git_repo, ssh_shell, kind):
    path = tmp_git_repo / ".git" / "MERGE_HEAD"
    if kind == "oversized":
        path.write_bytes(b"x" * (1024 * 1024 + 1))
    else:
        path.mkdir()
    with SshTransport(
        SshTarget("example.invalid"), str(tmp_git_repo), control_master=False,
    ) as remote:
        rejected, next_query = remote.run_batch([OPERATION_INFO, ["rev-parse", "--git-dir"]])
    assert len(ssh_shell) == 1
    assert rejected == CompletedRemoteCommand(b"", b"", 65)
    assert next_query.returncode == 0 and next_query.stdout.strip()


def test_missing_identity_cannot_silently_select_another_key(tmp_path, ssh_run):
    key = tmp_path / "secret-key"
    target = SshTarget("test", identity_file=str(key))
    with SshTransport(target) as session:
        with pytest.raises(AuthError, match="private key") as failure:
            session.run(["--version"], check=False)
        assert key.name not in str(failure.value)
        ssh_run.assert_not_called()
        key.write_bytes(b"synthetic fake-key-data")
        session.run(["--version"])
        argv = ssh_run.call_args.args[0]
        assert str(key) in argv and key.name not in argv[-1]
        assert "fake-key-data" not in repr(ssh_run.call_args)


@pytest.mark.parametrize(("exit_code", "stderr", "expected"), [
    (255, b"git@server: Permission denied (publickey).", AuthError),
    (255, b"Host key verification failed.", AuthError),
    (255, b"WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!", AuthError),
    (255, b"Bad configuration option: Example", RemoteTransportError),
    (128, b"fatal: could not read Username for URL: terminal prompts disabled", AuthError),
    (128, b"The requested URL returned error: 403", AuthError),
    (255, b"ssh: Could not resolve hostname", SshConnectionError),
    (255, b"Connection timed out", SshConnectionError),
    (255, b"Connection refused", SshConnectionError),
    (255, b"Unable to negotiate: no matching host key type found", RemoteTransportError),
    (128, b"Failed to connect", NetworkError),
    (127, b"env: 'git': No such file or directory", GitNotInstalledError),
    (128, b"git: command not found", GitNotInstalledError),
    (128, b"fatal: destination path 'secret' already exists", RemoteTransportError),
    (128, b"fatal: could not create work tree dir 'x': Permission denied", RemoteTransportError),
    (128, b"fatal: not a git repository", RepositoryNotFoundError),
    (128, b"fatal: cannot change to '/tmp/conflict'", RepositoryNotFoundError),
    (128, b"fatal: cannot change to '/secret': Permission denied", RepositoryNotFoundError),
    (128, b"fatal: detected dubious ownership in repository at 'secret'", RepositoryNotFoundError),
    (128, b"CONFLICT: merge conflict in file", MergeConflictError),
    (1, b"failure", RemoteTransportError),
])
def test_exceptions_are_identical_for_injected_and_real_transport_results(
    ssh_run, exit_code, stderr, expected,
):
    stderr += b"\nhttps://secret@host\xff"
    ssh_run.return_value = subprocess.CompletedProcess([], exit_code, b"secret", stderr)
    with SshTransport(SshTarget("host")) as session:
        failed = session.run(["status"], check=False)
        assert failed == CompletedRemoteCommand(b"secret", stderr, exit_code)
        assert "secret" not in repr(failed)
        for invoke in (lambda: raise_for_status(failed), lambda: session.run(["status"])):
            with pytest.raises(expected) as info:
                invoke()
            assert type(info.value) is expected
            assert "secret" not in str(info.value)


@pytest.mark.parametrize(("stderr", "message"), [
    (b"ssh: Could not resolve hostname secret", "resolve"),
    (b"ssh: connect to host secret port 22: Connection refused", "refused"),
    (b"Connection timed out during banner exchange", "timed out"),
    (b"ssh: connect to host secret port 22: Network is unreachable", "network"),
    (b"client_loop: send disconnect: Broken pipe", "reconnect"),
    (b"Connection to secret closed by remote host.", "reconnect"),
    (b"kex_exchange_identification: read: Connection reset by peer", "reconnect"),
])
def test_ssh_loss_is_distinct_from_the_same_error_on_an_upstream(ssh_run, stderr, message):
    ssh_run.return_value = subprocess.CompletedProcess([], 255, b"", stderr)
    with SshTransport(SshTarget("host"), "~/secret") as session:
        with pytest.raises(SshConnectionError, match=message) as failure:
            session.run_batch([["status"]])
        assert isinstance(failure.value, NetworkError)
        assert "secret" not in str(failure.value)
    for code, ssh in ((128, True), (255, False)):
        with pytest.raises(NetworkError, match="upstream") as upstream:
            CompletedRemoteCommand(b"", stderr, code).raise_for_status(["fetch"], ssh=ssh)
        assert not isinstance(upstream.value, SshConnectionError)
        assert "secret" not in str(upstream.value)


def test_unavailable_directory_is_not_an_ssh_authentication_failure(ssh_shell):
    with SshTransport(SshTarget("example.invalid"), "~/secret missing") as session:
        with pytest.raises(RepositoryNotFoundError, match="directory permissions") as failure:
            session.read(["status"])
    assert len(ssh_shell) == 1
    assert "secret" not in str(failure.value)


def test_streaming_transfer_identifies_the_endpoint_that_failed(monkeypatch):
    run = Mock()
    monkeypatch.setattr("src.core.remote.transport.stream_network", run)
    with SshTransport(SshTarget("host"), "~/secret") as session:
        run.return_value = b"", b"Connection reset by peer", 255
        with pytest.raises(SshConnectionError):
            session.run_network(["push"])
        run.return_value = b"", b"ssh: connect to host secret port 22: Connection refused", 128
        with pytest.raises(NetworkError, match="upstream") as upstream:
            session.run_network(["fetch"])
        assert not isinstance(upstream.value, SshConnectionError)
        run.side_effect = TimeoutError("secret")
        with pytest.raises(NetworkError, match="timed out after 12 s") as deadline:
            session.run_network(["push"], timeout=12)
        assert not isinstance(deadline.value, SshConnectionError)
        assert "secret" not in str(deadline.value)


def test_rebase_conflict_can_be_reported_on_stdout():
    failed = CompletedRemoteCommand(b"CONFLICT (content): file", b"could not apply", 1)
    with pytest.raises(RebaseConflictError):
        failed.raise_for_status(["rebase", "--continue"])
    CompletedRemoteCommand(b"", b"CONFLICT", 0).raise_for_status()


@pytest.mark.parametrize(("error", "ssh_error", "local_error"), [
    (FileNotFoundError("secret"), RemoteTransportError, GitNotInstalledError),
    (subprocess.TimeoutExpired("secret", 1), NetworkError, RemoteTransportError),
    (PermissionError("secret"), RemoteTransportError, RemoteTransportError),
])
def test_start_and_timeout_errors_are_domain_exceptions_even_without_check(
    ssh_run, error, ssh_error, local_error,
):
    ssh_run.side_effect = error
    with SshTransport(SshTarget("host")) as remote, LocalTransport() as local:
        for session, expected in ((remote, ssh_error), (local, local_error)):
            with pytest.raises(expected) as failure:
                session.run(["--version"], timeout=1, check=False)
            assert "secret" not in str(failure.value)
            assert not isinstance(failure.value, SshConnectionError)
            assert failure.value.__suppress_context__


@pytest.mark.parametrize("timeout", [True, -1, 0, float("inf"), float("nan"), "1"])
def test_invalid_timeout_is_rejected_without_launch(ssh_run, timeout):
    with SshTransport(SshTarget("host")) as remote, pytest.raises(RemoteTransportError):
        remote.run(["--version"], timeout=timeout)
    ssh_run.assert_not_called()


@pytest.mark.skipif(os.name != "posix", reason="POSIX OpenSSH control sockets only")
def test_control_master_is_private_reused_and_closed(ssh_run):
    with socket.socket(socket.AF_UNIX) as listener, SshTransport(SshTarget("host")) as session:
        session.run(["--version"])
        argv = ssh_run.call_args.args[0]
        assert "ControlMaster=auto" in argv and "ControlPersist=60" in argv
        path = Path(argv[argv.index("-S") + 1])
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        listener.bind(str(path))
        session.run(["status"])
        assert str(path) in ssh_run.call_args.args[0]
        ssh_run.side_effect = subprocess.TimeoutExpired("close", 3)
    assert not path.parent.exists()
    session.close()
    assert ssh_run.call_count == 3
    assert ssh_run.call_args.args[0][-6:] == ["-S", str(path), "-O", "exit", "--", "host"]


@pytest.mark.skipif(os.name != "nt", reason="Windows OpenSSH lacks ControlMaster")
def test_windows_never_uses_control_master(ssh_run):
    with SshTransport(SshTarget("host"), control_master=True) as session:
        session.run(["--version"])
    argv = ssh_run.call_args.args[0]
    assert "-S" not in argv and "ControlMaster" not in repr(argv)
    assert ssh_run.call_count == 1
