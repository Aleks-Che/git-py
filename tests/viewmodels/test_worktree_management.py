"""Verify the manager through the application mutation pool and shared history."""
from pathlib import Path
from threading import Event, get_ident

import pytest
from src.viewmodels import worktree_viewmodel
from src.viewmodels.main_viewmodel import MainViewModel
from src.viewmodels.worktree_commands import AddWorktreeCommand


@pytest.fixture
def application(qtbot, committed_repo, tmp_path):
    main = MainViewModel(async_enabled=True, config_path=tmp_path / "test.json")
    main.set_repository(committed_repo)
    main.stop_worktree_refresh()
    yield main
    main.worktrees.close()
    qtbot.waitUntil(lambda: not main.is_busy())


def _settled(qtbot, vm):
    qtbot.waitUntil(lambda: not (vm.busy or vm.files_busy or vm.patch_busy), timeout=12_000)


def test_async_add_history_uses_worker_and_protects_active_paths(
    qtbot, application, committed_repo, monkeypatch, tmp_path,
):
    main = application
    vm = main.worktrees
    branch = "side"
    committed_repo.repo.create_branch(branch, committed_repo.repo.head.peel())
    target = tmp_path / "linked checkout"
    vm.refresh()
    _settled(qtbot, vm)
    sha = vm.free_branches[0].sha
    ran = []
    errors = []
    main.error_occurred.connect(errors.append)
    original = AddWorktreeCommand.execute

    def observe(command):
        ran.append((get_ident(), command._repo is committed_repo))
        original(command)

    monkeypatch.setattr(AddWorktreeCommand, "execute", observe)
    vm.add_worktree(str(target), branch, sha)
    assert vm.mutating and main.is_busy()
    vm.add_worktree(str(tmp_path / "duplicate"), None, sha)
    _settled(qtbot, vm)
    assert len(ran) == 1 and ran[0][0] != get_ident() and not ran[0][1]
    assert not (tmp_path / "duplicate").exists()
    assert vm.selected.branch == branch and vm.selected.clean
    assert not vm.free_branches
    assert "Open in tab" in vm.message
    vm.close()
    processor = main.command_processor()
    command = processor.peek_undo_command()
    assert isinstance(command, AddWorktreeCommand)
    for path in (target, target / "subdirectory"):
        vm.set_open_paths([str(path)])
        main.undo()
        assert "tab" in errors[-1] and target.exists()
        assert processor.peek_undo_command() is command
    vm.set_open_paths([])
    vm.set_terminal_active(True)
    main.undo()
    assert "shell" in errors[-1] and target.exists()
    vm.set_terminal_active(False)
    extra = target / "untracked.txt"
    extra.write_text("keep")
    main.undo()
    _settled(qtbot, vm)
    assert extra.read_text() == "keep"
    assert processor.peek_undo_command() is command
    extra.unlink()
    main.undo()
    _settled(qtbot, vm)
    assert not target.exists() and processor.peek_redo_command() is command
    main.redo()
    _settled(qtbot, vm)
    assert target.is_dir() and processor.peek_undo_command() is command
    assert main.repository_manager() is committed_repo
    assert str(committed_repo.repo.head.target) == sha


def test_async_failure_leaves_history_and_new_destination_alone(
    qtbot, application, tmp_path,
):
    vm = application.worktrees
    vm.refresh()
    _settled(qtbot, vm)
    target = tmp_path / "destination"
    target.mkdir()
    protected = target / "notes"
    protected.write_text("keep")
    with qtbot.waitSignal(application.error_occurred, timeout=8000):
        vm.add_worktree(str(target), None, vm.selected.sha)
    assert vm.error and not vm.mutating and not vm.busy
    assert protected.read_text() == "keep"
    assert not application.command_processor().can_undo
    assert not application.command_processor().can_redo


def test_refresh_rejects_stale_confirmation_and_new_tab_blocks_redo(
    qtbot, tmp_path, committed_repo, linked_worktree,
):
    main = MainViewModel(config_path=tmp_path / "test.json")
    target = Path(linked_worktree.path)
    linked_worktree.close()
    main.set_repository(committed_repo)
    vm = main.worktrees
    vm.refresh(str(target))
    stale = vm.selected
    vm.refresh()
    assert stale == vm.selected and stale is not vm.selected
    with qtbot.waitSignal(main.error_occurred):
        vm.remove_worktree(stale)
    assert target.exists() and not main.command_processor().can_undo
    vm.remove_worktree(vm.selected)
    assert not target.exists(), vm.error
    vm.close()
    main.undo()
    assert target.exists()
    vm.set_open_paths([str(target)])
    with qtbot.waitSignal(main.error_occurred):
        main.redo()
    assert target.exists() and main.command_processor().can_redo


@pytest.mark.parametrize("action", ["select", "close", "switch"])
def test_late_diff_never_overwrites_new_selection(
    qtbot, application, linked_worktree, monkeypatch, action,
):
    target = Path(linked_worktree.path)
    (target / "hello.txt").write_text("one")
    (target / "next.txt").write_text("two")
    vm = application.worktrees
    original = worktree_viewmodel._read
    started, release = Event(), Event()

    def delayed(path, operation, *args):
        result = original(path, operation, *args)
        if operation is worktree_viewmodel.read_worktree_diff and args[-1].path == "hello.txt":
            started.set()
            release.wait(10)
        return result

    monkeypatch.setattr(worktree_viewmodel, "_read", delayed)
    vm.refresh(str(target))
    try:
        qtbot.waitUntil(started.is_set, timeout=8000)
        if action == "select":
            vm.select_file("next.txt", False)
            _settled(qtbot, vm)
        elif action == "close":
            vm.close()
        else:
            application.set_repository(linked_worktree)
            application.stop_worktree_refresh()
    finally:
        release.set()
    qtbot.waitUntil(lambda: not vm._preview._workers)
    if action == "select":
        assert vm.selected_file.path == "next.txt"
        assert "+two" in vm.patch and "+one" not in vm.patch
    else:
        assert not vm.patch and not vm.files and vm.selected is None


def test_refuse_open_after_head_changed(qtbot, committed_repo, linked_worktree, tmp_path):
    main = MainViewModel(config_path=tmp_path / "test.json")
    main.set_repository(committed_repo)
    vm = main.worktrees
    vm.refresh(linked_worktree.path)
    opened = []
    main.open_worktree_requested.connect(opened.append)
    linked_worktree.repo.set_head(linked_worktree.repo.head.target)
    with qtbot.waitSignal(main.error_occurred):
        vm.open_worktree()
    assert vm.error and not opened and not main.is_busy()
