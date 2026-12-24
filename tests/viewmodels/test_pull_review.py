"""A user acts only on the two commits shown after Fetch."""
from pathlib import Path
from threading import get_ident

import pygit2
import pytest
from src.core import operations
from src.utils.config import save_config
from src.viewmodels.main_viewmodel import MainViewModel


def _write(repo, ref, filename, content):
    parent = repo.lookup_reference(ref).peel()
    tree = repo.TreeBuilder(parent.tree)
    tree.insert(filename, repo.create_blob(content), pygit2.GIT_FILEMODE_BLOB)
    return repo.create_commit(
        ref, parent.author, parent.author, content.decode(), tree.write(), [parent.id],
    )


@pytest.fixture
def upstream(tmp_path, committed_repo, qapp):
    repo = committed_repo.repo
    repo.config["user.name"] = "Lee"
    repo.config["user.email"] = "lee@example.org"
    server = pygit2.init_repository(str(tmp_path / "mirror"), bare=True, initial_head="team/topic")
    remote = repo.remotes.create("mirror", server.path)
    remote.push(["refs/heads/main:refs/heads/team/topic"])
    remote.fetch()
    repo.branches.local["main"].upstream = repo.branches.remote["mirror/team/topic"]
    _write(server, "HEAD", "invoice.txt", b"upstream")
    yield server
    server.free()


def _vm(tmp_path, manager, *, background=False):
    config = tmp_path / "settings.json"
    save_config(config, {"auto_fetch_enabled": False})
    vm = MainViewModel(config_path=config, async_enabled=background)
    vm.set_repository(manager)
    vm.stop_worktree_refresh()
    reports, errors = [], []
    vm.pull_preview_ready.connect(reports.append)
    vm.error_occurred.connect(errors.append)
    return vm, reports, errors


def _diverge(repo, filename="cart.txt"):
    _write(repo, "HEAD", filename, b"local")
    repo.reset(repo.head.target, pygit2.GIT_RESET_HARD)


@pytest.mark.parametrize("strategy", ["ff-only", "merge", "rebase"])
def test_fetch_once_and_replay_same_commit_offline(
    tmp_path, committed_repo, upstream, monkeypatch, strategy,
):
    repo = committed_repo.repo
    if strategy != "ff-only":
        _diverge(repo)
    old, fetched = repo.head.target, upstream.head.target
    vm, reports, errors = _vm(tmp_path, committed_repo)
    fetch = operations.fetch
    calls = []

    def spy(*args, **kwargs):
        calls.append(args[1:])
        return fetch(*args, **kwargs)

    monkeypatch.setattr(operations, "fetch", spy)
    vm.set_selected_commit(str(old))
    vm.run_remote_action("pull", vm.remote_targets())
    assert len(reports) == 1, errors
    preview = reports[0]
    assert (preview.branch, preview.remote, preview.upstream) == ("main", "mirror", "team/topic")
    assert (preview.ahead, preview.behind) == (int(strategy != "ff-only"), 1)
    assert preview.head == str(old) and preview.fetched == str(fetched)
    assert not vm.command_processor().can_undo and repo.head.target == old
    _write(upstream, "HEAD", "late.txt", b"not reviewed")
    vm._on_auto_fetch_tick()
    assert len(calls) == 1
    vm.apply_pull(preview, strategy)
    assert not errors
    pulled = repo.head.target
    assert vm.selected_commit_sha() == str(pulled)
    assert (Path(repo.workdir) / "invoice.txt").read_bytes() == b"upstream"
    if strategy == "ff-only":
        assert pulled == fetched
    else:
        assert repo[pulled].parent_ids == ([fetched] if strategy == "rebase" else [old, fetched])
        assert (Path(repo.workdir) / "cart.txt").read_bytes() == b"local"
    proc = vm.command_processor()
    assert strategy in proc.peek_undo_command().name
    vm.undo()
    assert repo.head.target == old and proc.can_redo
    assert vm.selected_commit_sha() == str(old)
    vm.redo()
    assert repo.head.target == pulled and not errors
    assert vm.selected_commit_sha() == str(pulled)
    assert len(calls) == 1 and not (Path(repo.workdir) / "late.txt").exists()
    vm.apply_pull(preview, strategy)
    assert "expired" in errors[-1]


@pytest.mark.parametrize("action", ["cancel", "switch", "move", "edit", "change_url"])
def test_cancel_stale_or_changed_inputs_cannot_update_head(
    tmp_path, committed_repo, upstream, action,
):
    repo = committed_repo.repo
    before = repo.head.target
    vm, reports, errors = _vm(tmp_path, committed_repo)
    vm.request_pull(vm.remote_targets())
    assert reports, errors
    assert repo.branches.remote["mirror/team/topic"].target == upstream.head.target
    preview = reports[0]
    file = Path(repo.workdir) / "hello.txt"
    if action == "cancel":
        vm.cancel_pull(preview)
    elif action == "switch":
        vm.set_repository(committed_repo)
    elif action == "move":
        _write(upstream, "HEAD", "later.txt", b"late edit")
        repo.remotes["mirror"].fetch()
    elif action == "change_url":
        repo.remotes.set_url("mirror", str(tmp_path / "other"))
    else:
        file.write_bytes(b"edited")
    vm.apply_pull(preview, "merge")
    assert errors and not vm.command_processor().can_undo
    assert repo.head.target == before
    if action == "edit":
        assert file.read_bytes() == b"edited"


def test_cancel_keeps_redo_and_dirty_checkout_blocks_replay(tmp_path, committed_repo, upstream):
    repo = committed_repo.repo
    before = repo.head.target
    vm, reports, errors = _vm(tmp_path, committed_repo)
    vm.pull_changes(strategy="ff-only")
    vm.undo()
    vm.request_pull(vm.remote_targets())
    assert reports, errors
    vm.cancel_pull(reports[0])
    assert vm.command_processor().can_redo
    file = Path(repo.workdir) / "invoice.txt"
    file.write_bytes(b"my draft")
    vm.redo()
    assert errors and vm.command_processor().can_redo
    assert repo.head.target == before and file.read_bytes() == b"my draft"


@pytest.mark.parametrize("strategy", ["merge", "rebase"])
@pytest.mark.parametrize("background", [True, False])
def test_conflict_uses_the_right_operation_then_aborts(
    qtbot, tmp_path, committed_repo, upstream, strategy, background,
):
    repo = committed_repo.repo
    _diverge(repo, "invoice.txt")
    old = repo.head.target
    vm, reports, errors = _vm(tmp_path, committed_repo, background=background)
    vm.run_remote_action("pull", vm.remote_targets())
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=10000)
    assert reports, errors
    vm.apply_pull(reports[0], strategy)
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=10000)
    state = vm.conflict_state()
    assert state and state["operation"] == strategy, errors
    assert state["conflicting_paths"] == ["invoice.txt"]
    if strategy == "merge":
        vm.undo()
    else:
        vm.abort_rebase()
        if background:
            assert vm.is_busy() and vm.checkout_activity
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=10000)
    assert not vm.conflict_state() and repo.head.target == old
    assert (Path(repo.workdir) / "invoice.txt").read_bytes() == b"local"
    vm.close_repository()


def test_continue_pull_rebase_then_undo_and_redo_offline(qtbot, tmp_path, committed_repo, upstream):
    repo = committed_repo.repo
    _diverge(repo, "invoice.txt")
    old = repo.head.target
    vm, reports, errors = _vm(tmp_path, committed_repo, background=True)
    vm.request_pull(vm.remote_targets())
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=10000)
    assert reports, errors
    vm.apply_pull(reports[0], "rebase")
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=10000)
    assert vm.conflict_state()["operation"] == "rebase"
    errors.clear()
    file = Path(repo.workdir) / "invoice.txt"
    file.write_bytes(b"resolved")
    committed_repo.stage_file(file.name)
    vm.continue_operation()
    assert vm.is_busy() and vm.checkout_activity
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=10000)
    assert not errors and not vm.conflict_state()
    resolved = repo.head.target
    assert repo.head.peel().parent_ids == [upstream.head.target]
    repo.remotes.delete("mirror")
    vm.undo()
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=10000)
    assert not errors and repo.head.target == old and file.read_bytes() == b"local"
    vm.redo()
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=10000)
    assert not errors and repo.head.target == resolved and file.read_bytes() == b"resolved"
    vm.close_repository()


def test_preview_reloads_ssh_key_on_worker_and_guards_duplicate_requests(
    qtbot, tmp_path, committed_repo, upstream, monkeypatch,
):
    vm, reports, errors = _vm(tmp_path, committed_repo, background=True)
    key = tmp_path / "key file"
    key.write_bytes(b"test key")
    vm.configure_ssh_key(str(key), "")
    fetch = operations.fetch
    calls = []
    owner = get_ident()

    def spy(manager, remote, specs, **kwargs):
        calls.append((get_ident(), manager, remote, specs, kwargs["ssh_key_path"]))
        return fetch(manager, remote, specs)

    monkeypatch.setattr(operations, "fetch", spy)
    shown = vm.remote_targets()
    vm.request_pull(shown)
    assert vm.is_busy() and vm.active_remote_operation == "pull"
    vm.request_pull(shown)
    assert errors and "progress" in errors.pop()
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=10000)
    assert len(calls) == 1 and len(reports) == 1, errors
    thread, manager, remote, specs, used_key = calls[0]
    assert thread != owner and manager is not committed_repo and not manager.is_open
    assert Path(used_key) == key and remote == "mirror"
    assert specs == ["+refs/heads/team/topic:refs/remotes/mirror/team/topic"]
    assert vm.active_remote_operation is None and not vm.checkout_activity
    vm.cancel_pull(reports[0])
    vm.close_repository()
