"""One owner per checkout and one registration per completed request."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest
from src.core.exceptions import GitError
from src.viewmodels.command_execution import SessionExecutor
from src.viewmodels.commands import CommandProcessor, GitCommand
from src.viewmodels.main_viewmodel import MainViewModel
from src.viewmodels.session_refresh import SnapshotRequest


class _Probe(GitCommand):
    name = "test worker"
    background = True

    def __init__(self, manager):
        self._repo = manager
        self.entered, self.release = Event(), Event()
        self.seen = None
        self.undo_count = 0

    def execute(self):
        self.seen = self._repo
        self.entered.set()
        assert self.release.wait(10)

    def undo(self):
        self.undo_count += 1


@pytest.mark.parametrize("stale", [False, True])
def test_private_binding_and_single_delivery(committed_repo, stale):
    processor = CommandProcessor()
    executor = SessionExecutor(processor)
    command = _Probe(committed_repo)
    request = executor.start(command, "execute", generation=3)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(request.run_local)
        try:
            assert command.entered.wait(5)
            assert command._repo is committed_repo and command.seen is not committed_repo
            with pytest.raises(GitError, match="in progress"):
                executor.start(command, "execute", generation=3)
            assert not processor.can_undo
        finally:
            command.release.set()
        result = future.result()
    assert result.error is None and not command.seen.is_open
    assert executor.finish(result, 4 if stale else 3) is not stale
    assert not executor.finish(result, 3)
    assert processor.can_undo is not stale
    if not stale:
        assert processor.undo() and not processor.can_undo
        assert command.undo_count == 1


def test_wrong_history_tip_cannot_move_a_different_command(committed_repo):
    processor = CommandProcessor()
    executor = SessionExecutor(processor)
    first, second = _Probe(committed_repo), _Probe(committed_repo)
    first.release.set()
    second.release.set()
    processor.execute(first)
    task = executor.start(first, "undo", 1)
    result = task.run_local()
    processor.execute(second)
    with pytest.raises(GitError, match="history changed"):
        executor.finish(result, 1)
    assert processor.peek_undo_command() is second and not processor.can_redo


def test_failed_snapshot_after_commit_keeps_exactly_one_undo(
    qtbot, committed_repo, tmp_path, monkeypatch,
):
    vm = MainViewModel(async_enabled=True, config_path=tmp_path / "cfg.json")
    path = Path(committed_repo.path) / "hello.txt"
    path.write_bytes(b"edited")
    committed_repo.stage_file(path.name)
    vm.set_repository(committed_repo)
    vm.stop_worktree_refresh()
    initial = committed_repo.repo.head.target
    errors, loads = [], []
    vm.error_occurred.connect(errors.append)

    def fail(request):
        loads.append(request)
        raise GitError("snapshot unavailable")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(SnapshotRequest, "read", fail)
            vm.commit_changes("one commit")
            qtbot.waitUntil(lambda: not vm.is_busy())
        assert len(loads) == 1 and len(errors) == 1 and "snapshot unavailable" in errors[0]
        assert committed_repo.repo.head.peel().parent_ids == [initial]
        assert vm.command_processor().can_undo
        vm.undo()
        qtbot.waitUntil(lambda: not vm.is_busy())
        assert committed_repo.repo.head.target == initial
        assert not vm.command_processor().can_undo and vm.command_processor().can_redo
    finally:
        qtbot.waitUntil(lambda: not vm.session_workers_running())
        vm.dispose_session()


def test_file_actions_have_explicit_redo_policy(qtbot, committed_repo):
    vm = MainViewModel()
    vm.set_repository(committed_repo)
    processor = vm.command_processor()
    vm.create_branch("topic")
    vm.undo()
    redo = processor.peek_redo_command()
    assert redo is not None
    root = Path(committed_repo.path)
    (root / "note").write_bytes(b"staged")
    vm.stage_file("note")
    assert processor.peek_redo_command() is redo and not processor.can_undo
    vm.unstage_file("note")
    assert processor.peek_redo_command() is redo and not processor.can_undo
    requests = []
    vm.deletion_requested.connect(requests.append)
    vm.request_delete_files(["note"])
    assert len(requests) == 1 and processor.peek_redo_command() is redo
    vm.delete_files_from_disk(requests[0])
    assert not (root / "note").exists()
    assert not processor.can_redo and not processor.can_undo
    vm.dispose_session()


def test_delete_review_uses_worker_and_expires_on_rebind(
    qtbot, committed_repo, monkeypatch, tmp_path,
):
    from threading import get_ident

    from src.core.file_deletion import review_deletion

    gui = get_ident()
    calls, requested, errors = [], [], []
    vm = MainViewModel(async_enabled=True, config_path=tmp_path / "cfg.json")
    vm.set_repository(committed_repo)
    vm.stop_worktree_refresh()
    vm.deletion_requested.connect(requested.append)
    vm.error_occurred.connect(errors.append)

    def review(manager, paths):
        calls.append((get_ident(), manager is committed_repo))
        return review_deletion(manager, paths)

    monkeypatch.setattr("src.viewmodels.main_viewmodel.review_deletion", review)
    try:
        vm.request_delete_files(["hello.txt"])
        qtbot.waitUntil(lambda: len(requested) == 1)
        assert not vm.is_busy() and not errors
        assert calls[0][0] != gui and not calls[0][1]
        vm.set_repository(committed_repo)
        vm.delete_files_from_disk(requested[0])
        assert errors and "repository changed" in errors[-1]
        assert (Path(committed_repo.path) / "hello.txt").exists()
        vm.deletion_requested.connect(vm.delete_files_from_disk)
        vm.request_delete_files(["hello.txt"])
        qtbot.waitUntil(lambda: not vm.session_workers_running())
        assert len(requested) == 2 and len(errors) == 1
        assert not (Path(committed_repo.path) / "hello.txt").exists()
        assert "hello.txt" in committed_repo.repo.index
    finally:
        qtbot.waitUntil(lambda: not vm.session_workers_running())
        vm.dispose_session()


def test_stage_publishes_worker_result_even_if_gui_index_is_unreadable(
    qtbot, committed_repo, tmp_path, monkeypatch,
):
    path = Path(committed_repo.path) / "hello.txt"
    path.write_bytes(b"worker staged this edit")
    vm = MainViewModel(async_enabled=True, config_path=tmp_path / "cfg.json")
    vm.set_repository(committed_repo)
    vm.stop_worktree_refresh()
    errors = []
    vm.error_occurred.connect(errors.append)

    def fail():
        raise GitError("Cannot refresh index: unavailable")

    monkeypatch.setattr(committed_repo, "refresh_index", fail)
    try:
        vm.stage_file(path.name)
        qtbot.waitUntil(lambda: not vm.is_busy())
        assert errors == ["Operation completed. Cannot refresh index: unavailable"]
        assert vm.commit_panel_view_model().staged_paths_set() == {path.name}
        assert not vm.commit_panel_view_model().unstaged_paths()
    finally:
        qtbot.waitUntil(lambda: not vm.session_workers_running())
        vm.dispose_session()
