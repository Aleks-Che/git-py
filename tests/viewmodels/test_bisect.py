"""Step-by-step bisect through the shared command processor and worker pool."""
from __future__ import annotations

from dataclasses import replace
from threading import Event
from unittest.mock import Mock

import pytest
from src.core import bisect
from src.core.bisect import BisectPlan, BisectState
from src.core.exceptions import DirtyWorkTreeError, GitError
from src.core.repository import RepositoryManager
from src.viewmodels.bisect_commands import (
    MarkBisectCommand,
    ResetBisectCommand,
    StartBisectCommand,
)
from src.viewmodels.main_viewmodel import MainViewModel


def _session(root, *, background=False):
    main = MainViewModel(
        config_path=root.parent / "config.json", async_enabled=background, auto_fetch_enabled=False,
    )
    errors = []
    main.error_occurred.connect(errors.append)
    main.set_repository(RepositoryManager(str(root)))
    main.stop_worktree_refresh()
    main.bisect.open()
    return main, errors


def _close(main):
    repo = main.repository_manager()
    main.bisect.close()
    main.set_repository(None)
    repo.close()


def _plan():
    return BisectPlan("main", "a" * 40, "b" * 40, "c" * 40)


def _state():
    return BisectState(_plan(), "d" * 40, "current", ())


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_find_first_bad_restore_session_and_reset(qapp, interactive_history):
    root, git = interactive_history
    main, errors = _session(root)
    vm = main.bisect
    original = git("rev-parse", "HEAD")
    good = git("rev-parse", "HEAD~3")
    first_bad = git("rev-parse", "HEAD~1")
    vm.open(good=good)
    vm.prepare()
    assert vm.can_start and vm.plan.bad_sha == original, errors
    assert not (root / ".git/BISECT_LOG").exists()
    assert vm.start(vm.plan) and vm.can_mark, errors
    started = vm.state
    assert git("rev-parse", "HEAD") == started.current_sha
    assert not main.command_processor().can_undo
    _close(main)
    main, errors = _session(root)
    vm = main.bisect
    assert vm.state == started and vm.can_mark, errors
    answers = []
    while vm.can_mark:
        assert len(answers) < 3
        sha = vm.state.current_sha
        verdict = "bad" if sha == first_bad else "good"
        answers.append((sha, verdict))
        assert vm.mark(verdict, vm.state), errors
        assert vm.state.answers == tuple(answers)
    assert vm.state.result_sha == first_bad and vm.can_reset
    assert not vm.mark("good", vm.state)
    assert vm.reset(vm.state)
    assert vm.state is None and not vm.can_reset
    assert git("branch", "--show-current") == "main" and git("rev-parse", "HEAD") == original
    assert not main.command_processor().can_undo and not errors
    _close(main)


def test_skip_can_end_ambiguously_and_keeps_history(qapp, interactive_history):
    root, git = interactive_history
    main, errors = _session(root)
    processor = main.command_processor()
    main.create_branch("keep")
    main.undo()
    redo = processor.peek_redo_command()
    assert redo is not None
    vm = main.bisect
    vm.set_bounds(git("rev-parse", "HEAD~2"), "HEAD")
    vm.prepare()
    assert vm.start(vm.plan), errors
    assert vm.mark("skip", vm.state), errors
    assert vm.state.candidates and not vm.state.result_sha and not vm.can_mark
    assert vm.can_reset and not processor.can_redo
    assert vm.reset(vm.state), errors
    assert processor.can_redo and processor.peek_redo_command() is redo
    assert not errors
    _close(main)


def test_draft_refresh_stale_confirmation_and_new_checkout(qapp, interactive_history, monkeypatch):
    root, git = interactive_history
    main, errors = _session(root)
    vm = main.bisect
    send = Mock(return_value=True)
    monkeypatch.setattr(main, "run_bisect_command", send)
    good = git("rev-parse", "HEAD~3")
    vm.open(good=good)
    assert vm.good == good and vm.bad == "HEAD"
    vm.prepare()
    plan = vm.plan
    assert vm.can_start, errors
    vm.set_session(None)
    main.commit_panel_view_model().refresh_status()
    vm.close()
    assert not vm.active and not vm.start(plan)
    vm.open()
    assert vm.plan is plan and vm.can_start
    vm.open(bad=git("rev-parse", "HEAD~"))
    assert vm.good == good and vm.plan is None
    vm.prepare()
    assert vm.can_start and not vm.start(plan)
    assert "changed" in vm.error and errors.pop() == vm.error and not send.called
    current = vm.plan
    assert vm.start(current) and not vm.start(current)
    command = send.call_args.args[0]
    assert isinstance(command, StartBisectCommand) and command.plan is current
    assert send.call_count == 1 and vm.busy
    vm.set_session(None)
    assert not vm.busy
    main.set_repository(main.repository_manager())
    assert vm.good == "" and vm.bad == "HEAD" and vm.plan is None
    assert not vm.start(current) and not errors
    _close(main)


def test_state_refresh_and_stale_answers(qapp, interactive_history, monkeypatch):
    root, _ = interactive_history
    main, errors = _session(root)
    vm = main.bisect
    send = Mock(return_value=True)
    monkeypatch.setattr(main, "run_bisect_command", send)
    first = _state()
    vm.set_session(first)
    main.repository_changed.emit(str(root))
    vm.set_session(replace(first))
    assert vm.state is first and vm.can_mark
    assert not vm.mark("unknown", first) and errors.pop() == vm.error
    assert vm.mark("good", first)
    assert not vm.mark("bad", first) and not vm.reset(first)
    command = send.call_args.args[0]
    assert isinstance(command, MarkBisectCommand) and command.state is first
    assert command.verdict == "good" and send.call_count == 1
    second = replace(first, current_sha="e" * 40, answers=((first.current_sha, "good"),))
    vm.set_session(second)
    assert not vm.reset(first) and not vm.mark("bad", first)
    assert len(errors) == 2 and send.call_count == 1
    assert vm.reset(second) and not vm.reset(second)
    reset = send.call_args.args[0]
    assert isinstance(reset, ResetBisectCommand) and reset.state is second
    assert send.call_count == 2
    vm.set_session(None, "Foreign bisect")
    vm.open(good="old")
    assert vm.error == vm.session_error == vm.blocked_reason == "Foreign bisect"
    assert not any((vm.can_start, vm.can_prepare, vm.can_mark, vm.can_reset))
    vm.set_session(None)
    assert not vm.error and not vm.session_error
    _close(main)


def test_recheck_dirty_status_and_keep_worktree_contents(qapp, interactive_history):
    root, git = interactive_history
    main, errors = _session(root)
    vm = main.bisect
    vm.close()
    draft = root / "new"
    draft.write_bytes(b"keep me\n")
    panel = main.commit_panel_view_model()
    panel.refresh_status()
    good = git("rev-parse", "HEAD~3")
    vm.open(good)
    assert vm.dirty and "worktree" in vm.blocked_reason and not vm.can_prepare
    draft.unlink()
    panel.refresh_status()
    assert vm.can_prepare
    vm.prepare()
    assert vm.start(vm.plan), errors
    current = vm.state
    draft.write_bytes(b"keep this too\n")
    panel.refresh_status()
    assert vm.dirty and not vm.can_mark and not vm.can_reset
    assert not vm.mark("good", current) and not vm.reset(current)
    assert draft.read_bytes() == b"keep this too\n"
    assert git("rev-parse", "HEAD") == current.current_sha
    draft.unlink()
    panel.refresh_status()
    assert vm.reset(vm.state) and not errors
    _close(main)


def test_invalid_bounds_and_dirty_failure_without_stale_plan(
    qapp, interactive_history, monkeypatch,
):
    root, git = interactive_history
    main, errors = _session(root)
    vm = main.bisect
    vm.set_bounds("HEAD", "HEAD")
    vm.prepare()
    assert not vm.can_start and vm.error and errors.pop() == vm.error
    vm.open(good=git("rev-parse", "HEAD~3"))
    monkeypatch.setattr(
        bisect, "prepare_bisect", Mock(side_effect=DirtyWorkTreeError("Local edits")),
    )
    vm.prepare()
    assert vm.dirty and not vm.can_start and errors.pop() == vm.error
    main.commit_panel_view_model().refresh_status()
    assert vm.can_prepare and not vm.error
    _close(main)


def test_commands_are_single_use_and_reject_a_closed_handle(committed_repo, monkeypatch):
    state = _state()
    start = Mock(return_value=state)
    monkeypatch.setattr(bisect, "start_bisect", start)
    command = StartBisectCommand(committed_repo, state.plan)
    assert command.is_noop
    command.execute()
    assert command.result == state
    command.undo()
    with pytest.raises(GitError):
        command.execute()
    start.assert_called_once_with(committed_repo, state.plan)
    mark = MarkBisectCommand(committed_repo, state, "good")
    reset = ResetBisectCommand(committed_repo, state)
    assert mark.is_noop and reset.is_noop
    committed_repo.close()
    for action in (mark, reset):
        with pytest.raises(GitError, match="repository changed"):
            action.execute()


def test_submission_waits_for_completion_and_release_after_failure(
    qapp, interactive_history, monkeypatch,
):
    root, git = interactive_history
    main, errors = _session(root)
    vm = main.bisect
    send = Mock(side_effect=[False, True])
    monkeypatch.setattr(main, "run_bisect_command", send)
    vm.open(git("rev-parse", "HEAD~3"))
    vm.prepare()
    reviewed = vm.plan
    main.bisect_mutating = True
    assert not vm.start(reviewed) and not send.called
    main.bisect_mutating = False
    assert not vm.start(reviewed) and not vm.busy
    assert vm.start(reviewed) and vm.busy
    vm.close()
    vm.open()
    assert vm.busy and not vm.start(reviewed)
    vm.command_failed("Recheck the original branch.")
    assert not vm.busy and vm.plan is None and errors == [vm.error]
    vm.set_session(None)
    assert vm.error and vm.can_prepare
    _close(main)


@pytest.mark.parametrize("interrupt", ["bounds", "close", "repository", "session"])
def test_background_plan_ignores_late_results(
    qtbot, interactive_history, monkeypatch, interrupt,
):
    root, _ = interactive_history
    main, errors = _session(root, background=True)
    vm = main.bisect
    qtbot.waitUntil(lambda: not vm.busy, timeout=10000)
    release = Event()
    handles = []
    latest = _plan()

    def prepare(repo, good, bad):
        handles.append(repo)
        if good == "slow":
            assert release.wait(10)
            if interrupt == "bounds":
                raise GitError("Superseded")
        return latest

    monkeypatch.setattr(bisect, "prepare_bisect", prepare)
    try:
        vm.open("slow")
        vm.prepare()
        vm.prepare()
        qtbot.waitUntil(lambda: bool(handles))
        assert vm.loading and vm.busy and len(handles) == 1
        assert handles[0] is not main.repository_manager()
        if interrupt == "bounds":
            vm.set_bounds("new", "HEAD")
            vm.prepare()
        elif interrupt == "repository":
            main.set_repository(main.repository_manager())
        elif interrupt == "session":
            vm.set_session(_state())
        else:
            vm.close()
    finally:
        release.set()
    qtbot.waitUntil(lambda: not vm._loader._workers, timeout=10000)
    assert not errors and not vm.loading and all(not repo.is_open for repo in handles)
    if interrupt == "bounds":
        assert vm.plan is latest and vm.good == "new" and vm.can_start
    else:
        assert vm.plan is None and not vm.can_start
    _close(main)
