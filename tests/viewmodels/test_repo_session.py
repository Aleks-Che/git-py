"""Independent tab ownership, foreground operations and late background reads."""
from __future__ import annotations

from threading import Event, get_ident

import pygit2
import pytest
from PySide6.QtCore import QObject, QThreadPool
from shiboken6 import isValid
from src.core.exceptions import GitError
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport
from src.core.repository import RepositoryManager
from src.utils.config import save_config
from src.viewmodels.main_viewmodel import MainViewModel
from src.viewmodels.remote_clone_command import RemoteCloneCommand
from src.viewmodels.repo_session import RepoSessionRegistry
from src.viewmodels.repo_tabs_viewmodel import RepoTab

_TAB = RepoTab("/srv/Проект", SshTarget("host.invalid", "git"))
_TRANSPORT = "src.viewmodels.remote_repository_viewmodel.SshTransport"


@pytest.fixture
def registry(qtbot, tmp_path):
    settings = tmp_path / "session.json"
    save_config(settings, {
        "auto_fetch_enabled": False, "use_default_git_credentials": False,
        "author_name": "Test", "author_email": "test@example.invalid",
    })
    sessions = RepoSessionRegistry(config_path=settings)
    yield sessions
    active = sessions.sessions
    qtbot.waitUntil(lambda: all(s.can_close for s in active), timeout=10000)
    assert sessions.close_all()
    qtbot.waitUntil(lambda: not any(isValid(s) for s in active), timeout=10000)


def test_placeholder_rekey_identity_and_no_duplicate_instances(registry, committed_repo):
    vm = MainViewModel(config_path=registry._config_path)
    session = registry.get_or_create("", vm=vm)
    key = committed_repo.path
    assert registry.rekey("", key) is session
    assert registry.get_or_create(key + "/.") is session
    assert registry.get("") is None and registry.get(key).vm is vm
    vm.set_repository(committed_repo)
    remote = registry.get_or_create(_TAB.key)
    assert registry.get_or_create(_TAB.key) is remote
    assert registry.get_or_create(_TAB.key.lower()) is not remote
    assert remote.vm is not vm and remote.key == _TAB.key
    assert remote.vm.command_processor() is not vm.command_processor()
    assert remote.vm._mutation_pool is not vm._mutation_pool
    for selected in (vm, remote.vm):
        assert selected._mutation_pool is not QThreadPool.globalInstance()
        assert selected._mutation_pool.maxThreadCount() == 1
    with pytest.raises(ValueError):
        registry.rekey(key, _TAB.key)
    assert registry.get(key) is session and registry.get(_TAB.key) is remote
    assert session.dispose() and registry.get(key) is None
    assert registry.close(key)


def test_search_and_detail_share_a_tab_indicator_without_locking_mutations(registry):
    session = registry.get_or_create("local")
    activity = []
    session.busy_changed.connect(activity.append)
    graph = session.vm.graph_view_model()
    graph.search_loading_changed.emit(True)
    session.vm.activity_changed.emit(True)
    graph.search_loading_changed.emit(False)
    assert session.busy and not session.vm.is_busy() and session.can_close
    session.vm.activity_changed.emit(False)
    assert activity == [True, False]


def test_local_commit_while_slow_remote_loads(
    qtbot, registry, committed_repo, tmp_git_repo, tmp_path, monkeypatch,
):
    remote_root = tmp_path / "remote"
    pygit2.init_repository(str(remote_root), initial_head="main")
    (remote_root / "remote-only").write_bytes(b"draft")
    entered, release = Event(), Event()
    workers = []

    def transport(*args, **kwargs):
        workers.append(get_ident())
        entered.set()
        assert release.wait(10)
        return LocalTransport(remote_root)

    monkeypatch.setattr(_TRANSPORT, transport)
    ssh = registry.get_or_create(_TAB.key)
    activity, errors = [], []
    ssh.busy_changed.connect(activity.append)
    ssh.vm.error_occurred.connect(errors.append)
    ssh.vm.remote.activate(_TAB)
    try:
        qtbot.waitUntil(entered.is_set)
        local = registry.get_or_create(committed_repo.path)
        local.vm.error_occurred.connect(errors.append)
        local.vm.set_repository(committed_repo)
        assert ssh.busy and not local.busy and ssh.can_close
        previous = committed_repo.head_commit.sha
        (tmp_git_repo / "hello.txt").write_bytes(b"independent local change\n")
        committed_repo.repo.index.add("hello.txt")
        committed_repo.repo.index.write()
        local.vm.commit_changes("local commit")
        assert committed_repo.head_commit.sha != previous and not errors
        assert local.vm.command_processor().can_undo and not ssh.vm.command_processor().can_undo
        assert ssh.vm.remote.snapshot is None and ssh.busy
    finally:
        release.set()
    qtbot.waitUntil(lambda: not ssh.busy, timeout=10000)
    assert errors == [] and activity == [True, False]
    assert ssh.vm.remote.snapshot.groups["Unstaged"][0].path == "remote-only"
    assert workers[0] != get_ident() and local.vm.repository_manager() is committed_repo
    assert committed_repo.head_commit.message.strip() == "local commit"
    assert local.vm.command_processor().can_undo


@pytest.mark.parametrize("fail", [False, True])
def test_remote_close_detaches_old_read_and_can_reopen_same_key(
    qtbot, tmp_git_repo, tmp_path, monkeypatch, fail,
):
    owner = QObject()
    sessions = RepoSessionRegistry(owner, config_path=tmp_path / "settings.json")
    old = sessions.get_or_create(_TAB.key)
    errors, changes, drained = [], [], []
    old.drained.connect(lambda: drained.append(True))
    old.vm.error_occurred.connect(errors.append)
    old.vm.remote.snapshot_changed.connect(lambda: changes.append(True))
    entered, release = Event(), Event()

    def transport(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        if fail:
            raise GitError("failure after closing")
        return LocalTransport(tmp_git_repo)

    monkeypatch.setattr(_TRANSPORT, transport)
    old.vm.remote.activate(_TAB)
    try:
        qtbot.waitUntil(entered.is_set)
        assert old.busy and sessions.close(_TAB.key)
        assert not old.busy and not old.vm.remote.busy and old.closed
        assert not drained and old.vm.session_workers_running()
        new = sessions.get_or_create(_TAB.key)
        assert new is not old and not new.busy and not new.vm.remote.snapshot
        assert sessions.close_all()
        owner.deleteLater()
        qtbot.waitUntil(lambda: not isValid(owner))
        assert isValid(old.vm) and not drained
    finally:
        release.set()
    qtbot.waitUntil(lambda: bool(drained), timeout=15000)
    qtbot.waitUntil(lambda: not isValid(old.vm))
    assert errors == changes == [] and drained == [True]


def test_delayed_local_load_cannot_repopulate_session_after_dispose(
    registry, committed_repo, qtbot, monkeypatch,
):
    session = registry.get_or_create(committed_repo.path)
    vm = session.vm
    vm.set_repository(committed_repo, refresh=False)
    vm.set_auto_fetch_enabled(True)
    assert vm._auto_fetch_timer.isActive() and vm._worktree_refresh_timer.isActive()
    entered, release = Event(), Event()
    errors, drained = [], []
    vm.error_occurred.connect(errors.append)
    session.drained.connect(lambda: drained.append(True))

    def block(*args):
        entered.set()
        assert release.wait(10)
        raise GitError("closed session")

    monkeypatch.setattr(type(vm.commit_panel_view_model()), "_compute_status_data", block)
    vm.load_repository_data()
    try:
        qtbot.waitUntil(entered.is_set)
        assert vm.is_busy() and session.can_close
        assert registry.close(session.key)
        assert not drained and vm.repository_manager() is None
        assert not vm._auto_fetch_timer.isActive() and not vm._worktree_refresh_timer.isActive()
    finally:
        release.set()
    qtbot.waitUntil(lambda: bool(drained))
    assert errors == [] and committed_repo.is_open


@pytest.mark.parametrize("when", ["busy-signal", "reading"])
def test_close_cancels_pending_graph_page_or_drains_active_reader(
    registry, committed_repo, make_commit, qtbot, monkeypatch, when,
):
    make_commit("another", parents=[committed_repo.repo.head.target])
    session = registry.get_or_create(committed_repo.path)
    graph = session.vm.graph_view_model()
    graph.history_limit = 1
    session.vm.set_repository(committed_repo)
    assert graph.truncated_count > 0
    entered, release = Event(), Event()
    drained, errors = [], []
    session.drained.connect(lambda: drained.append(True))
    session.vm.error_occurred.connect(errors.append)
    if when == "busy-signal":
        session.busy_changed.connect(lambda busy: busy and session.dispose())

    def block(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        raise GitError("late graph failure")

    monkeypatch.setattr(type(graph), "_compute_graph", block)
    try:
        graph.load_more_commits()
        if when == "reading":
            qtbot.waitUntil(entered.is_set)
            assert graph._page_loader.has_workers
            assert session.dispose()
        else:
            # LatestWorker honours cancellation by a synchronous busy listener.
            assert not graph._page_loader.has_workers
        assert session.closed and not drained and isValid(graph)
    finally:
        release.set()
    qtbot.waitUntil(lambda: not isValid(graph))
    assert entered.is_set() == (when == "reading")
    assert drained == [True] and not errors


def test_background_mutations_are_serial_per_session_and_do_not_block_other_tabs(
    registry, qtbot, monkeypatch,
):
    first, second = registry.get_or_create("first"), registry.get_or_create("second")
    entered, release = Event(), Event()
    ready = []

    def clone(command):
        if command.remote_path == "/first":
            entered.set()
            assert release.wait(10)

    monkeypatch.setattr(RemoteCloneCommand, "execute", clone)
    for session in (first, second):
        session.vm.remote_cloned.connect(lambda _target, path: ready.append(path))
    first.vm.clone_remote(_TAB.target, "/first", "git@forge.invalid:sample/project")
    try:
        qtbot.waitUntil(entered.is_set)
        assert first.busy and not first.can_close and second.can_close
        assert not registry.close(first.key) and not registry.close_all()
        assert registry.sessions == (first, second)
        second.vm.clone_remote(_TAB.target, "/second", "git@forge.invalid:sample/project")
        qtbot.waitUntil(lambda: ready == ["/second"])
        assert first.busy and not second.busy
    finally:
        release.set()
    qtbot.waitUntil(lambda: not first.busy)
    assert ready == ["/second", "/first"] and first.can_close


@pytest.mark.parametrize("asynchronous", [False, True])
def test_local_clone_and_other_open_do_not_replace_source_checkout_or_history(
    qtbot, registry, tmp_path, committed_repo, asynchronous,
):
    vm = MainViewModel(config_path=registry._config_path, async_enabled=asynchronous)
    session = registry.get_or_create(committed_repo.path, vm=vm)
    vm.set_repository(committed_repo)
    vm.create_branch("local")
    qtbot.waitUntil(lambda: not vm.is_busy())
    vm.undo()
    qtbot.waitUntil(lambda: not vm.is_busy())
    redo = vm.command_processor().peek_redo_command()
    assert redo is not None
    source = committed_repo.path
    target = str(tmp_path / "separate")
    cloned, opened, errors = [], [], []
    vm.error_occurred.connect(errors.append)
    vm.local_cloned.connect(lambda path: cloned.append((path, session.busy)))
    vm.open_worktree_requested.connect(opened.append)
    vm.clone_repository(source, target)
    if asynchronous:
        assert not session.can_close and session.busy and not registry.close(source)
    qtbot.waitUntil(lambda: bool(cloned or errors), timeout=10000)
    assert cloned == [(target, False)] and not errors
    assert vm.repository_manager() is committed_repo
    vm.open_repository(target)
    assert opened == [target] and vm.repository_manager() is committed_repo
    assert vm.command_processor().peek_redo_command() is redo
    other = RepositoryManager(target)
    assert other.head_info() == committed_repo.head_info()
    other.close()


def test_unsaved_file_or_patch_write_blocks_dispose(registry, committed_repo):
    vm = MainViewModel(config_path=registry._config_path)
    session = registry.get_or_create(committed_repo.path, vm=vm)
    vm.set_repository(committed_repo)
    editor = vm.commit_panel_view_model().file_editor
    editor.begin_editing(committed_repo.path, "hello.txt", 1024)
    editor.set_text("unsaved")
    assert editor.dirty and not session.can_close and not session.dispose()
    assert editor.dirty and editor.text == "unsaved"
    editor.cancel_editing()
    vm.patches.saving = True
    assert not session.can_close and not registry.close_all()
    vm.patches.saving = False
    assert session.can_close
