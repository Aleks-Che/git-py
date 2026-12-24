"""R6. SSH stash through the production worker and per-session command processor."""
from __future__ import annotations

import threading

import pytest
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport
from src.utils.config import save_config
from src.viewmodels.main_viewmodel import MainViewModel
from src.viewmodels.repo_tabs_viewmodel import RepoTab


@pytest.fixture
def session(ssh_diverged, tmp_path, qtbot, monkeypatch):
    file, _ = ssh_diverged
    threads = []

    def transport(*args, **kwargs):
        threads.append(threading.get_ident())
        return LocalTransport(file.parent)

    monkeypatch.setattr("src.viewmodels.remote_repository_viewmodel.SshTransport", transport)
    config = tmp_path / "settings.json"
    save_config(config, {"auto_fetch_enabled": False})
    main = MainViewModel(config_path=config)
    errors = []
    main.error_occurred.connect(errors.append)

    def wait():
        qtbot.waitUntil(lambda: not (main.is_busy() or main.remote.busy), timeout=60000)

    main.remote.activate(RepoTab("~/repo", SshTarget("example.invalid")))
    wait()
    assert main.remote.snapshot and not errors
    yield main, wait, errors
    wait()
    main.remote.deactivate()
    assert threads and threading.get_ident() not in threads


def test_push_undo_preserves_index_and_redo_rejects_external_edits(ssh_diverged, session):
    file, git = ssh_diverged
    main, wait, errors = session
    stack = main.command_processor()
    file.write_bytes(b"index\n")
    git("add", file.name)
    file.write_bytes(b"work\n")
    main.remote.refresh()
    wait()
    assert main.stash_push("keep all")
    assert main.is_busy() and main.remote.writing
    assert not main.stash_push("duplicate")
    wait()
    assert len(errors) == 1 and "Wait" in errors.pop()
    oid = git("rev-parse", "stash")
    assert main.is_stash_sha(oid) and stack.can_undo
    main.undo()
    wait()
    assert stack.can_redo and git("show", ":story.txt") == "index"
    assert file.read_bytes() == b"work\n" and not git("stash", "list")
    file.write_bytes(b"edited later\n")
    main.redo()
    wait()
    assert errors and stack.can_redo and not main.remote.can_write
    assert file.read_bytes() == b"edited later\n" and not git("stash", "list")
    file.write_bytes(b"work\n")
    main.remote.refresh()
    wait()
    main.redo()
    wait()
    assert git("rev-parse", "stash") == oid and not git("status", "--short")
    assert stack.can_undo and not stack.can_redo


def test_stale_stash_position_never_drops_replacement(ssh_diverged, session):
    file, git = ssh_diverged
    main, wait, errors = session
    file.write_bytes(b"pending\n")
    main.remote.refresh()
    wait()
    assert main.stash_push("original")
    wait()
    file.write_bytes(b"from elsewhere\n")
    git("stash", "push", "-m", "external")
    entries = git("stash", "list")
    assert main.stash_drop(0)
    wait()
    assert "changed" in errors[-1] and not main.remote.can_write
    assert git("stash", "list") == entries and not git("status", "--short")
    main.remote.refresh()
    wait()
    assert main.stash_drop(1)
    wait()
    assert "original" not in git("stash", "list") and "external" in git("stash", "list")
    main.undo()
    wait()
    assert len(main.remote.snapshot.manager.stash_list) == 2


def test_noop_preserves_redo_and_stage_only_round_trip(ssh_diverged, session):
    file, git = ssh_diverged
    main, wait, errors = session
    stack = main.command_processor()
    file.write_bytes(b"stage it\n")
    git("add", file.name)
    main.remote.refresh()
    wait()
    assert main.stash_push_staged("staged")
    wait()
    assert not git("status", "--short") and stack.can_undo
    assert main.stash_apply(0)
    wait()
    assert file.read_bytes() == b"stage it\n" and git("stash", "list")
    main.undo()
    wait()
    assert stack.can_redo
    assert main.stash_push()
    wait()
    assert stack.can_redo and not errors
    main.redo()
    wait()
    assert file.read_bytes() == b"stage it\n" and not errors


def test_ssh_selected_files_are_one_history_step(ssh_diverged, session):
    file, git = ssh_diverged
    main, wait, errors = session
    extra = file.parent / "extra"
    file.write_bytes(b"changes\n")
    extra.write_bytes(b"new\n")
    main.remote.refresh()
    wait()
    main.stash_push()
    wait()
    oid = git("rev-parse", "stash")
    main.apply_stash_files(oid, [file.name, extra.name])
    wait()
    assert git("diff", "--cached", "--name-only").splitlines() == [extra.name, file.name]
    extra.write_bytes(b"outside\n")
    main.undo()
    wait()
    assert errors and main.command_processor().can_undo and not main.remote.can_write
    assert extra.read_bytes() == b"outside\n" and file.read_bytes() == b"changes\n"
    extra.write_bytes(b"new\n")
    main.remote.refresh()
    wait()
    main.undo()
    wait()
    assert not extra.exists() and not git("status", "--short")
    assert git("rev-parse", "stash") == oid
