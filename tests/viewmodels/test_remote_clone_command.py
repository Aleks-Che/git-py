"""SSH clone always runs off-thread, with completion owned by its source VM."""
from __future__ import annotations

from threading import Event, get_ident

import pytest
from src.core.exceptions import AuthError, GitNotInstalledError, NetworkError, RemoteTransportError
from src.core.remote.target import SshTarget
from src.core.remote.transport import CompletedRemoteCommand, SshTransport
from src.utils.config import save_config
from src.viewmodels.commands import GitCommand
from src.viewmodels.main_viewmodel import MainViewModel
from src.viewmodels.remote_clone_command import RemoteCloneCommand

_TARGET = SshTarget(host="build", user="dev", port=2222)
_URL = "git@forge.invalid:team/checkout.git"
_PATH = "~/projects/checkout"


@pytest.fixture
def session(qapp, tmp_path):
    cfg = tmp_path / "r1.json"
    save_config(cfg, {
        "remote_op_timeout_s": 691, "remote_call_timeout_s": 17, "remote_control_master": False,
    })
    vm = MainViewModel(config_path=cfg)
    errors, ready, busy = [], [], []
    vm.error_occurred.connect(errors.append)
    vm.remote_cloned.connect(lambda *args: ready.append(args))
    vm.busy_changed.connect(lambda value: busy.append((value, vm.active_remote_operation)))
    yield vm, errors, ready, busy
    vm._mutation_pool.waitForDone(3000)
    vm.stop_worktree_refresh()


def test_clone_uses_sequential_worker_and_keeps_source_history(
    qtbot, monkeypatch, session, committed_repo,
):
    vm, errors, ready, busy = session
    vm.set_repository(committed_repo)
    vm.stop_worktree_refresh()
    initial_head = committed_repo.repo.head.target
    proc = vm.command_processor()
    vm.create_branch("local")
    vm.undo()
    redo = proc.peek_redo_command()
    assert redo is not None
    calls, recorded = [], []
    record = proc.record_success

    def track(command: GitCommand, action: str) -> None:
        recorded.append((command, action, get_ident()))
        record(command, action)

    def run(self, args, *, timeout):
        calls.append((args, timeout, get_ident()))
        return CompletedRemoteCommand(b"git version 2.45.0.windows.1\n", b"", 0)

    monkeypatch.setattr(proc, "record_success", track)
    monkeypatch.setattr(SshTransport, "run", run)
    busy.clear()
    vm.clone_remote(_TARGET, _PATH, _URL)
    assert vm.is_busy() and vm.active_remote_operation == "clone"
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert not errors
    assert busy == [(True, "clone"), (False, None)]
    assert ready == [(_TARGET, _PATH)]
    assert [(args, t) for args, t, _ in calls] == [
        (["--version"], 17), (["clone", "--", _URL, "projects/checkout"], 691),
    ]
    assert len({thread for _, _, thread in calls}) == 1 and calls[0][2] != get_ident()
    (command, action, thread), = recorded
    assert isinstance(command, RemoteCloneCommand) and command.is_noop
    assert not command.control_master and _URL not in repr(command)
    assert thread == get_ident() and action == "execute"
    assert not proc.can_undo and proc.peek_redo_command() is redo
    assert vm.repository_manager() is committed_repo
    assert committed_repo.repo.head.target == initial_head


@pytest.mark.parametrize("failure,at_clone", [
    (GitNotInstalledError("No git on server"), False),
    (NetworkError("Host unreachable"), False),
    (AuthError("Access denied"), False),
    (RemoteTransportError("Destination exists"), True),
    (NetworkError("Timeout"), True),
])
def test_failure_releases_busy_and_keeps_active_checkout(
    qtbot, session, monkeypatch, committed_repo, failure, at_clone,
):
    vm, errors, ready, busy = session
    vm.set_repository(committed_repo)
    calls = []

    def fail(self, args, **kwargs):
        calls.append(args[0])
        if at_clone and args == ["--version"]:
            return CompletedRemoteCommand(b"git version 2.40", b"", 0)
        raise failure

    monkeypatch.setattr(SshTransport, "run", fail)
    vm.clone_remote(_TARGET, _PATH, _URL)
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert calls == (["--version", "clone"] if at_clone else ["--version"])
    assert errors == [str(failure)]
    assert not ready and vm.repository_manager() is committed_repo
    assert busy == [(True, "clone"), (False, None)]
    assert not vm.checkout_activity and not vm.command_processor().can_undo


def test_reentry_and_forced_switch_do_not_deliver_a_late_result(
    qtbot, monkeypatch, session, committed_repo,
):
    vm, errors, ready, busy = session
    entered, release = Event(), Event()

    def hold(self, args, **kwargs):
        if args == ["--version"]:
            return CompletedRemoteCommand(b"git version 2.40", b"", 0)
        entered.set()
        assert release.wait(5)
        return CompletedRemoteCommand(b"", b"", 0)

    monkeypatch.setattr(SshTransport, "run", hold)
    vm.clone_remote(_TARGET, _PATH, _URL)
    try:
        qtbot.waitUntil(entered.is_set)
        vm.clone_remote(_TARGET, "other", _URL)
        vm.set_repository(committed_repo)
        assert len(errors) == 2 and vm.repository_manager() is None
        vm.set_repository(committed_repo, force=True)
    finally:
        release.set()
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert not ready and busy == [(True, "clone"), (False, None)]
    assert vm.repository_manager() is committed_repo


def test_invalid_url_never_leaves_machine_or_enters_log(session, monkeypatch, qtbot):
    vm, errors, ready, _ = session
    calls, logs = [], []
    monkeypatch.setattr(SshTransport, "run", lambda *a, **kw: calls.append(a))
    vm.log_message.connect(logs.append)
    vm.clone_remote(_TARGET, _PATH, "https://private-token@forge.invalid/repo")
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert not calls and not ready and errors
    assert "private-token" not in str(errors + logs)
