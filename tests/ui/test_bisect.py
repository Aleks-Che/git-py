"""Manual bisection from the narrow sidebar, including cancellation and stale gestures."""
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
import src.viewmodels.bisect_viewmodel as module
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog
from src.core.bisect import BisectPlan, BisectState
from src.core.repository import RepositoryManager
from src.ui.widgets.bisect_panel import BisectPanel, ReviewBisectDialog
from src.utils.theme import DARK_THEME, stylesheet_for_theme
from src.viewmodels.main_viewmodel import MainViewModel


@pytest.fixture
def main(qtbot, tmp_path, committed_repo):
    main = MainViewModel(config_path=tmp_path / "bisect-ui.json")
    main.set_repository(committed_repo)
    main.stop_worktree_refresh()
    return main


def _panel(qtbot, vm):
    panel = BisectPanel(vm)
    qtbot.addWidget(panel)
    panel.resize(320, 380)
    vm.open()
    panel.show()
    qtbot.waitExposed(panel)
    return panel


@pytest.fixture
def panel(qtbot, main):
    return _panel(qtbot, main.bisect)


@pytest.fixture
def step():
    plan = BisectPlan(
        "feature/исправление", "f" * 64, "a" * 64, "e" * 64, "Known good", "Known bad",
    )
    return BisectState(plan, "c" * 64, "Try this revision", (("b" * 64, "good"),), remaining=2)


def test_draft_check_is_read_only_cancel_and_edit_invalidate_preview(
    qtbot, panel, main, monkeypatch, step,
):
    vm = main.bisect
    assert panel._bad_input.text() == "HEAD"
    assert not panel._check.isEnabled() and not panel._start.isEnabled()
    dispatch = Mock()
    monkeypatch.setattr(main, "run_bisect_command", dispatch)
    read = Mock(return_value=step.plan)
    monkeypatch.setattr(module, "_read_plan", read)
    panel._good_input.setText("HEAD~10")
    assert panel._check.isEnabled() and vm.good == "HEAD~10"
    qtbot.keyClick(panel._good_input, Qt.Key.Key_Return)
    read.assert_called_once_with(main.repository_manager().path, "HEAD~10", "HEAD")
    assert vm.plan is step.plan and panel._start.isEnabled()
    assert panel._log.topLevelItemCount() == 2

    def cancel(review):
        assert review._cancel.isDefault() and not review._confirm.isDefault()
        details = review._details.toPlainText()
        assert step.plan.good_sha in details and step.plan.bad_sha in details
        assert step.plan.original_sha in details and step.plan.branch in details
        assert "Undo" in review._description.text()
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(ReviewBisectDialog, "exec", cancel)
    panel._start.click()
    dispatch.assert_not_called()
    panel._bad_input.setText("new-ref")
    assert vm.plan is None and not panel._start.isEnabled()
    assert panel._log.topLevelItemCount() == 0 and not panel._copy.isEnabled()


def test_stale_start_and_reset_confirmations_do_not_submit(panel, main, monkeypatch, step):
    vm = main.bisect
    dispatch = Mock()
    monkeypatch.setattr(main, "run_bisect_command", dispatch)
    monkeypatch.setattr(module, "_read_plan", lambda *_: replace(step.plan))
    vm.open("first")
    panel._check.click()

    def change_bounds(_review):
        vm.set_bounds("second", "HEAD")
        vm.prepare()
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(ReviewBisectDialog, "exec", change_bounds)
    panel._start.click()
    assert "changed" in panel._status.text().lower()
    vm.set_session(step)

    def advance(review):
        assert step.current_sha in review._details.toPlainText()
        assert step.plan.original_sha in review._details.toPlainText()
        vm.set_session(replace(step, current_sha="d" * 64))
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(ReviewBisectDialog, "exec", advance)
    panel._reset.click()
    assert "changed" in panel._status.text().lower()
    dispatch.assert_not_called()


def test_dirty_before_start_suggests_worktrees_and_dirty_step_blocks_checkout(
    qtbot, panel, main, step,
):
    path = Path(main.repository_manager().path) / "hello.txt"
    original = path.read_bytes()
    path.write_bytes(b"edited outside the application\n")
    main.refresh_state()
    panel._good_input.setText("HEAD~1")
    assert panel._worktrees.isVisible() and "worktree" in panel._status.text().lower()
    assert not panel._check.isEnabled() and not panel._start.isEnabled()
    with qtbot.waitSignal(panel.worktrees_requested, timeout=1000):
        panel._worktrees.click()
    with qtbot.waitSignal(panel.refresh_requested, timeout=1000):
        panel._refresh.click()
    assert path.read_bytes() != original
    path.write_bytes(original)
    main.refresh_state()
    assert panel._check.isEnabled() and panel._worktrees.isHidden()
    main.bisect.set_session(replace(step, dirty=True))
    assert "clean" in panel._status.text()
    assert not any(button.isEnabled() for button in panel._verdicts)
    assert not panel._reset.isEnabled() and panel._worktrees.isHidden()
    main.bisect.set_session(step)
    assert panel._reset.isEnabled() and panel._skip.isEnabled()


def test_foreign_or_invalid_session_only_allows_refresh_and_close(qtbot, panel, main, step):
    vm = main.bisect
    vm.set_session(step)
    vm.set_session(None, "The external checkout changed <HEAD>.")
    assert "<HEAD>" in panel._status.text() and "refresh" in panel._status.text().lower()
    assert panel._status.textFormat() == Qt.TextFormat.PlainText
    assert panel._setup.isHidden() and panel._testing.isHidden()
    assert panel._reset.isHidden() and not panel._start.isEnabled()
    assert not panel._copy.isEnabled() and not panel._show.isEnabled()
    with qtbot.waitSignal(panel.close_requested, timeout=1000):
        panel._close.click()
    assert panel._refresh.isEnabled()


@pytest.mark.parametrize("verdict", ["good", "bad", "skip"])
def test_marks_apply_only_to_the_live_checkout_and_ignore_double_clicks(
    qtbot, main, panel, step, monkeypatch, verdict,
):
    vm = main.bisect
    vm.set_session(step)
    mark = Mock()
    monkeypatch.setattr(vm, "mark", mark)
    button = getattr(panel, "_" + verdict)
    panel._log.setCurrentItem(panel._log.topLevelItem(1))
    with qtbot.waitSignal(panel.show_commit_requested, timeout=1000) as shown:
        panel._show.click()
    assert shown.args == [step.answers[0][0]]
    qtbot.mousePress(button, Qt.MouseButton.LeftButton)
    following = replace(step, current_sha="d" * 64)
    vm.set_session(following)
    qtbot.mouseRelease(button, Qt.MouseButton.LeftButton)
    mark.assert_not_called()
    panel._log.setCurrentItem(panel._log.topLevelItem(1))
    button.click()
    vm.set_session(step)
    button.click()
    mark.assert_called_once_with(verdict, following)
    assert not any(item.isEnabled() for item in panel._verdicts)
    qtbot.waitUntil(button.isEnabled, timeout=QApplication.doubleClickInterval() + 1000)


def test_search_result_is_distinct_from_head_and_ambiguous_results_require_selection(
    qtbot, panel, main, step,
):
    result = replace(step, result_sha=step.plan.bad_sha, result_subject="Regression")
    main.bisect.set_session(result)
    assert "First bad" in panel._step.text() and "Regression" in panel._current.text()
    assert step.current_sha[:10] in panel._instruction.text()
    assert panel._reset.isEnabled() and all(button.isHidden() for button in panel._verdicts)
    panel._copy.click()
    assert QApplication.clipboard().text() == step.plan.bad_sha
    candidates = (step.plan.bad_sha, "d" * 64)
    main.bisect.set_session(replace(step, candidates=candidates))
    assert "2 possible" in panel._step.text() and "Skipped" in panel._instruction.text()
    assert not panel._copy.isEnabled() and not panel._show.isEnabled()
    panel._log.setCurrentItem(panel._log.topLevelItem(1))
    with qtbot.waitSignal(panel.show_commit_requested, timeout=1000) as shown:
        qtbot.keyClick(panel._log, Qt.Key.Key_Return)
    assert shown.args == [candidates[1]]
    panel._copy.click()
    assert QApplication.clipboard().text() == candidates[1]
    assert panel._reset.isEnabled() and not main.bisect.can_mark


def test_busy_and_narrow_layout_keep_controls_safe_and_readable(qtbot, panel, main, step):
    panel.setStyleSheet(stylesheet_for_theme(DARK_THEME) + panel.styleSheet())
    vm = main.bisect
    long = replace(step, current_subject="<b>Test</b> " * 150)
    vm.set_session(long)
    assert panel._current.textFormat() == Qt.TextFormat.PlainText
    qtbot.waitUntil(lambda: panel._scroll.verticalScrollBar().maximum() == 0)
    assert panel.width() == 320 and panel.height() == 380
    assert panel._log.height() >= 65
    assert panel._reset.isVisible() and panel._copy.isVisible()
    main.bisect_mutating = True
    vm.state_changed.emit()
    assert panel._progress.isVisible()
    for control in (*panel._verdicts, panel._reset, panel._refresh, panel._copy, panel._show):
        assert not control.isEnabled()
    main.bisect_mutating = False
    vm.state_changed.emit()
    assert panel._reset.isEnabled() and not panel._progress.isVisible()


@pytest.mark.parametrize("skip", [False, True])
def test_real_history_report_result_cancel_reset_and_restore_original_checkout(
    qtbot, interactive_history, tmp_path, monkeypatch, skip,
):
    root, git = interactive_history
    main = MainViewModel(config_path=tmp_path / "bisect-real.json")
    main.set_repository(RepositoryManager(str(root)))
    main.stop_worktree_refresh()
    vm = main.bisect
    panel = _panel(qtbot, vm)
    original, regression = git("rev-parse", "HEAD"), git("rev-parse", "HEAD~1")
    good = git("rev-parse", "HEAD~2")
    vm.open("HEAD~3")
    panel._check.click()
    assert vm.can_start and git("rev-parse", "HEAD") == original, vm.error
    monkeypatch.setattr(ReviewBisectDialog, "exec", lambda *_: QDialog.DialogCode.Accepted)
    panel._start.click()
    assert vm.state and vm.can_mark, vm.error
    for _ in range(2):
        sha = vm.state.current_sha
        assert git("rev-parse", "HEAD") == sha and sha in (good, regression)
        button = panel._skip if skip else (panel._good if sha == good else panel._bad)
        qtbot.waitUntil(button.isEnabled)
        button.click()
        assert vm.state.answers[-1][0] == sha, vm.error
        if vm.state.result_sha or vm.state.candidates:
            break
    result = vm.state
    assert panel._reset.isEnabled() and not vm.can_mark
    if skip:
        assert not result.result_sha and set(result.candidates) == {original, regression, good}
        assert "3 possible" in panel._step.text() and not panel._copy.isEnabled()
    else:
        assert result.result_sha == regression and "modify one" in panel._current.text()
    monkeypatch.setattr(ReviewBisectDialog, "exec", lambda *_: QDialog.DialogCode.Rejected)
    panel._reset.click()
    assert vm.state is result
    monkeypatch.setattr(ReviewBisectDialog, "exec", lambda *_: QDialog.DialogCode.Accepted)
    panel._reset.click()
    assert vm.state is None and git("rev-parse", "HEAD") == original, vm.error
    assert git("branch", "--show-current") == "main" and not git("status", "--porcelain")
    assert panel._setup.isVisible() and panel._testing.isHidden()
