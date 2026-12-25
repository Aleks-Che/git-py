"""R4 snapshots, command processing and guards across real worker boundaries."""
from __future__ import annotations

import threading
from pathlib import Path

import pytest
from src.core.exceptions import NetworkError, SshConnectionError
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport
from src.utils.config import save_config
from src.viewmodels.commands import CommandProcessor, CommitCommand
from src.viewmodels.main_viewmodel import MainViewModel
from src.viewmodels.remote_index_commands import StageFilesCommand
from src.viewmodels.repo_tabs_viewmodel import RepoTab


def _wait(qtbot, main):
    qtbot.waitUntil(lambda: not main.is_busy() and not main.remote.busy, timeout=30000)


def test_command_processor_can_commit_immediately_after_stage(qapp, committed_repo):
    root = Path(committed_repo.path)
    (root / "hello.txt").write_bytes(b"selected\n")
    processor = CommandProcessor()
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        tip = repo.head_info()
        processor.execute(StageFilesCommand(repo, ["hello.txt"], staged=True))
        assert repo.index_signature
        processor.execute(CommitCommand(repo, "Save staged changes"))
        assert repo.head_info() != tip and not repo.index_signature and not repo.get_raw_status()
        assert processor.undo() and repo.head_info() == tip and repo.index_signature
        assert processor.undo() and not repo.index_signature and repo.get_raw_status()
        assert processor.redo() and repo.index_signature
        assert processor.redo() and not repo.index_signature and not repo.get_raw_status()


@pytest.fixture
def session(monkeypatch, qtbot, tmp_path, committed_repo):
    root = Path(committed_repo.path)
    path = tmp_path / "settings.json"
    save_config(path, {
        "auto_fetch_enabled": False, "use_default_git_credentials": False,
        "author_name": "Алекс", "author_email": "dev@example.org",
    })
    threads = []

    def transport(*args, **kwargs):
        threads.append(threading.get_ident())
        return LocalTransport(root)

    monkeypatch.setattr("src.viewmodels.remote_repository_viewmodel.SshTransport", transport)
    main = MainViewModel(config_path=path)
    errors = []
    main.error_occurred.connect(errors.append)
    main.remote.activate(RepoTab("~/repo", SshTarget("example.invalid")))
    _wait(qtbot, main)
    assert main.remote.can_write, errors
    yield main, root / "hello.txt", errors
    _wait(qtbot, main)
    assert threads and threading.get_ident() not in threads
    main.remote.deactivate()


def test_index_commit_history_in_one_checkout(qtbot, session, committed_repo):
    main, file, errors = session
    vm = main.remote
    processor = main.command_processor()
    before = vm.snapshot.head
    file.write_bytes(b"staged\n")
    vm.refresh()
    _wait(qtbot, main)
    main.stage_file(file.name)
    assert vm.writing and main.is_busy()
    _wait(qtbot, main)
    assert processor.can_undo and vm.groups["Staged"], errors
    file.write_bytes(b"remaining\n")
    main.commit_changes("Save selected changes\n\nСообщение")
    _wait(qtbot, main)
    after = vm.snapshot.head
    assert not errors and before != after
    assert vm.snapshot.manager.head_commit.author_name == "Алекс"
    head = committed_repo.repo[committed_repo.repo.head.target]
    assert head.message.endswith("Сообщение")
    assert committed_repo.repo[head.tree[file.name].id].data == b"staged\n"
    assert list(vm.groups) == ["Unstaged"]
    main.undo()
    _wait(qtbot, main)
    assert before == vm.snapshot.head and processor.can_redo, errors
    main.undo()
    _wait(qtbot, main)
    assert not processor.can_undo and list(vm.groups) == ["Unstaged"], errors
    for _ in range(2):
        main.redo()
        _wait(qtbot, main)
    assert after == vm.snapshot.head and not processor.can_redo, errors
    assert file.read_bytes() == b"remaining\n" and not errors


def test_replaced_index_same_status_refuses_commit_and_undo(qtbot, session, committed_repo):
    main, file, errors = session
    vm = main.remote
    file.write_bytes(b"first\n")
    main.stage_file(file.name)
    _wait(qtbot, main)
    before = vm.snapshot.head
    command = main.command_processor().peek_undo_command()
    file.write_bytes(b"other writer\n")
    index = committed_repo.repo.index
    index.read()
    index.add(file.name)
    index.write()
    main.commit_changes("Do not include the new version")
    _wait(qtbot, main)
    assert "index changed" in errors[-1] and not vm.can_write
    assert before[0] == str(committed_repo.repo.head.target)
    vm.refresh()
    _wait(qtbot, main)
    main.undo()
    _wait(qtbot, main)
    assert len(errors) == 2 and main.command_processor().peek_undo_command() is command
    assert committed_repo.repo[index[file.name].id].data == b"other writer\n"


@pytest.mark.parametrize("disconnect", [False, True])
def test_failed_followup_read_preserves_history(qtbot, session, monkeypatch, disconnect):
    main, file, errors = session
    vm = main.remote
    vm.apply_remote_settings({"remote_auto_reconnect": True})
    file.write_bytes(b"new\n")
    original = RemoteRepositoryManager.refresh
    calls = []

    def refresh(repo):
        calls.append(True)
        if len(calls) == 2:
            if disconnect:
                raise SshConnectionError("SSH disconnected.")
            raise OSError("private details")
        original(repo)

    monkeypatch.setattr(RemoteRepositoryManager, "refresh", refresh)
    vm.stage_file(file.name)
    _wait(qtbot, main)
    assert errors and "Saved" in errors[0] and "private" not in errors[0]
    assert not vm.can_write and main.command_processor().can_undo
    assert vm.offline == vm._reconnect_timer.isActive() == disconnect
    if disconnect:
        vm._reconnect_timer.start(1)
        qtbot.waitUntil(lambda: not vm.offline)
    else:
        vm.refresh()
    _wait(qtbot, main)
    main.undo()
    _wait(qtbot, main)
    assert vm.can_write and main.command_processor().can_redo
    assert list(vm.groups) == ["Unstaged"]


@pytest.mark.parametrize("disconnect", [True, False])
def test_lost_reply_to_write_never_replays_command(qtbot, session, monkeypatch, disconnect):
    main, file, errors = session
    vm = main.remote
    notices = []
    vm.recovery_notice.connect(notices.append)
    vm.apply_remote_settings({"remote_auto_reconnect": True})
    file.write_bytes(b"server-side change\n")
    original = StageFilesCommand.execute
    writes = []

    def lose_reply(command):
        writes.append(command)
        original(command)
        if disconnect:
            raise SshConnectionError("Connection lost.")
        raise NetworkError("Git connection timed out.")

    monkeypatch.setattr(StageFilesCommand, "execute", lose_reply)
    vm.stage_file(file.name)
    _wait(qtbot, main)
    assert len(errors) == 1 and not vm.can_write
    assert vm.offline == vm._reconnect_timer.isActive() == disconnect
    if disconnect:
        vm._reconnect_timer.start(1)
        qtbot.waitUntil(lambda: not vm.offline)
    else:
        vm.refresh()
    _wait(qtbot, main)
    assert len(writes) == 1 and not main.command_processor().can_undo
    assert vm.can_write and list(vm.groups) == ["Staged"]
    if disconnect:
        assert len(notices) == 1 and "may have completed" in notices[0]
    else:
        assert not notices


def test_branch_reset_sequence_reopens_transport_for_history(qtbot, session):
    main, file, errors = session
    vm = main.remote
    tip = vm.snapshot.head[0]
    first = vm.snapshot.rows[-1]["sha"]
    main.create_branch("topic", first)
    _wait(qtbot, main)
    main.rename_branch("topic", "test")
    _wait(qtbot, main)
    assert main.checkout_branch("test"), errors
    _wait(qtbot, main)
    assert vm.snapshot.head == (first, "test"), errors
    vm.reset(tip, "hard")
    _wait(qtbot, main)
    assert vm.snapshot.head == (tip, "test"), errors
    main.undo()
    _wait(qtbot, main)
    assert vm.snapshot.head == (first, "test") and file.read_text() == "hello\n", errors
    main.undo()
    _wait(qtbot, main)
    assert main.delete_branch("test", force=False), errors
    _wait(qtbot, main)
    assert not errors and [b.name for b in vm.branches.local_branches()] == ["main"]


def test_in_progress_or_external_head_blocks_mutations(qtbot, session, committed_repo):
    main, file, errors = session
    vm = main.remote
    marker = Path(committed_repo.repo.path) / "CHERRY_PICK_HEAD"
    marker.write_text(vm.snapshot.head[0] + "\n")
    vm.stage_file(file.name)
    _wait(qtbot, main)
    assert errors and not main.command_processor().can_undo and not vm.can_write
    vm.refresh()
    _wait(qtbot, main)
    assert vm.snapshot.operation and not vm.can_write
    marker.unlink()
    vm.refresh()
    _wait(qtbot, main)
    assert vm.can_write
    committed_repo.repo.set_head(committed_repo.repo.head.target)
    main.create_branch("blocked")
    _wait(qtbot, main)
    assert "HEAD" in errors[-1]
    assert "blocked" not in committed_repo.repo.branches.local


def test_deleted_path_replacement_does_not_enter_discard(qtbot, session, committed_repo):
    main, file, errors = session
    index = committed_repo.repo.index
    index.remove(file.name)
    index.write()
    file.write_bytes(b"replacement\n")
    main.remote.refresh()
    _wait(qtbot, main)
    assert main.remote.tracked_paths == []
    main.remote.review_files("discard", [file.name])
    assert "tracked" in errors[-1] and not main.remote.busy
    assert file.read_bytes() == b"replacement\n"
