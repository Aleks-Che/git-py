"""Manual bisect through the shared worker queue, poller and Git command history."""
from threading import Event, get_ident

import pytest
from src.core import bisect
from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.viewmodels.commands import CreateBranchCommand
from src.viewmodels.main_viewmodel import MainViewModel


def _idle(qtbot, main):
    qtbot.waitUntil(
        lambda: not main.bisect.busy and not main._activity_count
        and main._worktree_refresh_worker is None, timeout=30000,
    )


@pytest.fixture
def background(qtbot, interactive_history, tmp_path):
    root, git = interactive_history
    main = MainViewModel(
        config_path=tmp_path / "cfg.json", async_enabled=True, auto_fetch_enabled=False,
    )
    errors = []
    main.error_occurred.connect(errors.append)
    repo = RepositoryManager(str(root))
    main.set_repository(repo, refresh=False)
    main.load_repository_data()
    main._worktree_refresh_timer.setInterval(60000)
    _idle(qtbot, main)
    main.bisect.open("HEAD~3", "HEAD")
    main.bisect.prepare()
    _idle(qtbot, main)
    assert main.bisect.can_start, errors
    yield main, repo, root, git, errors
    main.stop_worktree_refresh()
    _idle(qtbot, main)
    main.set_repository(None)
    repo.close()


def test_single_mutation_private_handle_and_locked_history(qtbot, background, monkeypatch):
    main, repo, _, git, errors = background
    vm = main.bisect
    processor = main.command_processor()
    main.create_branch("keep")
    _idle(qtbot, main)  # The branch mutation schedules a background refresh.
    previous = processor.peek_undo_command()
    assert previous is not None
    original = git("rev-parse", "HEAD")
    release = Event()
    calls = []
    start = bisect.start_bisect

    def slow(handle, plan):
        calls.append((handle, get_ident()))
        assert release.wait(10)
        return start(handle, plan)

    monkeypatch.setattr(bisect, "start_bisect", slow)
    try:
        assert vm.start(vm.plan)
        qtbot.waitUntil(lambda: bool(calls))
        assert main.bisect_mutating and main.is_busy() and not vm.start(vm.plan)
        assert calls[0][0] is not repo and calls[0][1] != get_ident()
        main.set_repository(None)
        assert main.repository_manager() is repo and "progress" in errors.pop()
    finally:
        release.set()
    _idle(qtbot, main)
    assert not errors and not calls[0][0].is_open and len(calls) == 1
    assert processor.bisect_active and processor.sequence_active
    assert not processor.can_undo and not processor.undo()
    assert not processor.can_redo and not processor.redo()
    main.create_branch("unexpected")
    assert "bisect" in errors.pop()
    with pytest.raises(GitError, match="bisect"):
        processor.execute(CreateBranchCommand(repo, "unexpected"))
    assert not git("branch", "--list", "unexpected")
    assert vm.reset(vm.state)
    _idle(qtbot, main)
    assert not processor.sequence_active and processor.can_undo
    assert processor.peek_undo_command() is previous
    assert not vm.active and git("rev-parse", "HEAD") == original
    assert not errors


def test_stale_worker_reloads_dirty_step_then_poll_observes_external_reset(qtbot, background):
    main, _, root, git, errors = background
    vm = main.bisect
    assert vm.start(vm.plan)
    _idle(qtbot, main)
    step = vm.state
    assert vm.can_mark and not errors
    path = root / "one"
    contents = path.read_bytes()
    path.write_bytes(b"unsaved test output\n")
    assert vm.mark("bad", step)
    _idle(qtbot, main)
    assert errors.pop() and not vm.can_reset and vm.state.dirty
    assert not vm.state.answers and git("rev-parse", "HEAD") == step.current_sha
    assert path.read_bytes() == b"unsaved test output\n"
    main.commit_panel_view_model().stage_file("one")
    assert "bisect" in errors.pop() and not git("diff", "--cached", "--name-only")
    path.write_bytes(contents)
    main.refresh_worktree()
    _idle(qtbot, main)
    assert vm.can_mark and not vm.busy and not vm.state.dirty
    vm.close()
    main.refresh_worktree()
    _idle(qtbot, main)
    assert not vm.active and main.command_processor().bisect_active
    git("checkout", "--detach", "-q", step.plan.good_sha)
    main.refresh_worktree()
    _idle(qtbot, main)
    assert vm.session_error and main.command_processor().bisect_active
    vm.open()
    assert not vm.can_reset and not vm.can_mark and not vm.can_start
    git("bisect", "reset")
    main.refresh_worktree()
    _idle(qtbot, main)
    assert not vm.active and vm.state is None and not vm.session_error
    assert not main.command_processor().sequence_active and not errors
    assert git("branch", "--show-current") == "main"


def test_external_start_before_poll_blocks_checkout_and_history(qtbot, background):
    main, _, _, git, errors = background
    processor = main.command_processor()
    main.create_branch("keep")
    _idle(qtbot, main)
    previous = processor.peek_undo_command()
    assert previous is not None
    git("bisect", "start", "HEAD", "HEAD~3", "--")
    proposed = git("rev-parse", "HEAD")
    assert not processor.bisect_active
    assert not main.checkout_branch("main") and "bisect" in errors.pop()
    main.undo()
    assert "bisect" in errors.pop()
    assert not processor.undo() and "bisect" in errors.pop()
    assert processor.peek_undo_command() is previous
    assert git("rev-parse", "HEAD") == proposed and git("branch", "--list", "keep")
    main.refresh_state()
    _idle(qtbot, main)
    assert processor.bisect_active and main.bisect.session_error and not errors
    git("bisect", "reset")


def test_late_start_does_not_lock_a_new_binding(qtbot, background, monkeypatch):
    main, repo, _, _, errors = background
    release, started = Event(), Event()
    start = bisect.start_bisect

    def wait_for_rebind(handle, plan):
        started.set()
        assert release.wait(10)
        return start(handle, plan)

    monkeypatch.setattr(bisect, "start_bisect", wait_for_rebind)
    try:
        assert main.bisect.start(main.bisect.plan)
        qtbot.waitUntil(started.is_set)
        main.set_repository(None, force=True)
    finally:
        release.set()
    _idle(qtbot, main)
    assert not main.bisect_mutating and not main.bisect.state
    main.set_repository(repo, refresh=False)
    main.load_repository_data()
    _idle(qtbot, main)
    assert main.bisect.can_mark and not errors
    assert main.bisect.reset(main.bisect.state)
    _idle(qtbot, main)
    assert not main.bisect.state and not errors
