"""Editing an immutable rebase proposal must not modify the working repository."""
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest
import src.viewmodels.interactive_rebase_viewmodel as module
from src.core.exceptions import GitError
from src.core.rebase_plan import RebasePlan, RebaseStep
from src.viewmodels.interactive_rebase_viewmodel import InteractiveRebaseViewModel, planned_commits
from src.viewmodels.main_viewmodel import MainViewModel


@pytest.fixture
def main(committed_repo, tmp_path):
    main = MainViewModel(config_path=tmp_path / "rebase.json")
    main.set_repository(committed_repo)
    main.stop_worktree_refresh()
    return main


@pytest.fixture
def editor(main, monkeypatch):
    steps = tuple(RebaseStep(char * 40, f"Original {char}\n") for char in "abcd")
    plan = RebasePlan("main", steps[-1].sha, "e" * 40, steps)
    monkeypatch.setattr(module, "_read", lambda *_: plan)
    vm = main.interactive_rebase
    vm.open()
    return vm


def test_read_commit_count_and_inclusive_first_sha_with_own_repository(main, committed_repo):
    repo = committed_repo.repo
    head = repo.head.peel()
    ids = []
    for i in range(3):
        sha = repo.create_commit(
            "HEAD", head.author, head.committer, f"step {i}\n", head.tree_id, [head.id],
        )
        ids.append(str(sha))
        head = repo[sha]
    vm = main.interactive_rebase
    vm.open(ids[1])
    assert [s.sha for s in vm.steps] == ids[1:], vm.error
    assert vm.plan.base_sha == ids[0] and vm.plan.original_sha == ids[-1]
    assert vm.plan.branch == "main" and not vm.can_submit
    vm.refresh(1)
    assert vm.first_sha == "" and vm.count == 1
    assert [s.sha for s in vm.steps] == ids[-1:]
    assert vm.selected.message == "step 2\n"
    assert repo.head.target == head.id


def test_reorder_validate_and_reset_keep_original_actions_and_messages(editor):
    vm = editor
    original = vm.plan
    assert not vm.can_submit and not vm.changed
    vm.set_action(0, "squash")
    assert "previous" in vm.validation.lower() and not vm.can_submit
    vm.move_step(0, 3)
    assert vm.can_submit and vm.selected_index == 3
    assert vm.steps[3].sha == original.steps[0].sha
    assert vm.steps[3].action == "squash"
    vm.reset_plan()
    assert vm.plan is original and vm.selected_index == 0
    assert not vm.changed and not vm.can_submit
    vm.move_step(2, 0)
    assert vm.changed and vm.can_submit
    vm.move_step(0, 2)
    assert not vm.changed and not vm.can_submit
    vm.set_action(0, "exec")
    vm.move_step(0, -1)
    vm.move_step(1, len(vm.steps))
    assert vm.plan == original


def test_dropped_first_step_does_not_count_as_a_previous_commit(editor):
    vm = editor
    vm.set_action(0, "drop")
    vm.set_action(1, "fixup")
    assert not vm.can_submit and "previous" in vm.validation.lower()
    for i in (1, 2, 3):
        vm.set_action(i, "drop")
    assert not vm.can_submit and "drop" in vm.validation.lower()
    assert planned_commits(vm.plan) == ()


def test_preview_preserves_reword_and_squash_but_omits_fixup_and_drop(editor):
    vm = editor
    first = vm.steps[0]
    vm.set_action(0, "reword")
    assert not vm.can_submit
    assert vm.selected.new_message == first.message
    vm.reword(0, " ")
    assert vm.validation and not vm.can_submit
    vm.reword(0, "Summary\n\n#literal body  \n")
    vm.set_action(1, "drop")
    vm.set_action(2, "squash")
    vm.set_action(3, "fixup")
    assert vm.can_submit and vm.steps[0].message == first.message
    result, = planned_commits(vm.plan)
    assert result.message == "Summary\n\n#literal body  \n\nOriginal c\n"
    assert [s.action for s in result.steps] == ["reword", "squash", "fixup"]
    vm.set_action(0, "pick")
    assert vm.steps[0].new_message == ""
    vm.move_step(0, 1)
    vm.set_action(1, "reword")
    assert vm.selected.new_message == "Summary\n\n#literal body  \n"
    vm.reset_plan()
    vm.set_action(0, "reword")
    assert vm.selected.new_message == first.message


def test_reject_stale_confirmation_and_repeat_only_after_immediate_refusal(
    editor, main, monkeypatch,
):
    vm = editor
    start = Mock(side_effect=(False, True))
    monkeypatch.setattr(main, "start_interactive_rebase", start)
    submitted = []
    vm.submitted.connect(lambda: submitted.append(True))
    vm.submit(vm.plan)
    vm.set_action(1, "drop")
    stale = vm.plan
    vm.move_step(0, 2)
    vm.submit(stale)
    start.assert_not_called()
    assert vm.error and not submitted
    vm.submit(vm.plan)
    assert not submitted and vm.error and not vm.busy
    vm.submit(vm.plan)
    vm.submit(vm.plan)
    assert submitted == [True] and start.call_count == 2


@pytest.mark.parametrize("blocked", ["busy", "editor", "conflict", "dirty", "closed"])
def test_other_activity_blocks_the_proposal_even_after_confirmation(
    editor, main, monkeypatch, blocked,
):
    vm = editor
    vm.set_action(1, "drop")
    confirmed = vm.plan
    start = Mock()
    monkeypatch.setattr(main, "start_interactive_rebase", start)
    panel = main.commit_panel_view_model()
    if blocked == "busy":
        monkeypatch.setattr(main, "is_busy", lambda: True)
    elif blocked == "editor":
        panel.file_editor.active = True
        panel.file_editor.state_changed.emit()
    elif blocked == "conflict":
        monkeypatch.setattr(main, "conflict_state", lambda: {"operation": "merge"})
    elif blocked == "dirty":
        monkeypatch.setattr(panel, "file_changes", lambda: [object()])
        panel.file_changes_changed.emit()
    else:
        vm.close()
    assert not vm.can_submit
    vm.submit(confirmed)
    start.assert_not_called()


def test_dirty_checkout_has_an_explicit_retry_and_is_never_auto_stashed(main, committed_repo):
    path = Path(committed_repo.path) / "hello.txt"
    original = path.read_bytes()
    path.write_bytes(b"unsaved\n")
    vm = main.interactive_rebase
    errors = []
    vm.error_occurred.connect(errors.append)
    vm.open()
    assert not vm.plan and not vm.can_submit
    assert "stash" in vm.error.lower() and "refresh" in vm.error.lower()
    assert errors == [vm.error] and path.read_bytes() == b"unsaved\n"
    path.write_bytes(original)
    vm.refresh()
    assert vm.plan and not vm.error


@pytest.mark.parametrize("change", ["new", "close", "switch"])
def test_late_plan_result_cannot_replace_the_latest_session(qtbot, main, monkeypatch, change):
    vm = InteractiveRebaseViewModel(main)
    started, release = threading.Event(), threading.Event()

    def delayed(_path, first_sha, _count):
        if first_sha == "a" * 40:
            started.set()
            assert release.wait(5)
            raise GitError("late result")
        return RebasePlan("main", first_sha, "c" * 40, (RebaseStep(first_sha, "current"),))

    monkeypatch.setattr(module, "_read", delayed)
    vm.open("a" * 40)
    try:
        qtbot.waitUntil(started.is_set)
        assert vm.loading and not vm.can_submit
        if change == "new":
            vm.open("b" * 40)
            qtbot.waitUntil(lambda: vm.plan is not None)
        elif change == "close":
            vm.close()
        else:
            main.set_repository(None)
    finally:
        release.set()
        qtbot.waitUntil(lambda: not vm._loader._workers)
    assert not vm.error and not vm.busy
    if change == "new":
        assert vm.plan.original_sha == "b" * 40
    else:
        assert vm.plan is None
