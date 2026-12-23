"""Interaction and safety checks for the modeless interactive rebase editor."""
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
import src.viewmodels.interactive_rebase_viewmodel as module
from PySide6.QtCore import QMimeData, QModelIndex, QPointF, Qt
from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox
from src.core.rebase_plan import RebasePlan, RebaseStep
from src.ui.dialogs.interactive_rebase_dialog import InteractiveRebaseDialog, ReviewRebaseDialog
from src.utils.theme import DARK_THEME, stylesheet_for_theme
from src.viewmodels.main_viewmodel import MainViewModel


@pytest.fixture
def editor(qtbot, committed_repo, tmp_path, monkeypatch):
    main = MainViewModel(config_path=tmp_path / "interactive.json")
    main.set_repository(committed_repo)
    main.stop_worktree_refresh()
    steps = tuple(RebaseStep(c * 40, f"Original {c}\n\nDescription {c}\n") for c in "abcde")
    plan = RebasePlan("feature/topic", steps[-1].sha, "f" * 40, steps, published=True)
    monkeypatch.setattr(module, "_read", lambda *args: replace(plan, steps=steps[-args[2]:]))
    vm = main.interactive_rebase
    dialog = InteractiveRebaseDialog(vm)
    qtbot.addWidget(dialog)
    dialog.finished.connect(vm.close)
    vm.submitted.connect(dialog.accept)
    dialog.setStyleSheet(stylesheet_for_theme(DARK_THEME))
    vm.open()
    dialog.show()
    qtbot.waitExposed(dialog)
    return dialog, vm, main


def _action(dialog, action):
    dialog._action.setCurrentIndex(dialog._action.findData(action))


def test_layout_branch_warning_base_and_disabled_unchanged_plan(editor):
    dialog, vm, _ = editor
    assert not dialog.isModal() and dialog._table.isVisible()
    assert dialog._published.isVisible()
    assert "feature/topic" in dialog._branch.text()
    assert vm.plan.original_sha in dialog._branch.toolTip()
    assert vm.plan.base_sha in dialog._branch.toolTip()
    assert dialog._model.rowCount() == 5 and not dialog._earlier.isEnabled()
    assert dialog._message.isReadOnly()
    assert not dialog._review.isEnabled() and not dialog._reset.isEnabled()
    assert "reorder" in dialog._status.text().lower()
    dialog.resize(830, 510)
    assert dialog.minimumSizeHint().width() < 830 and dialog.minimumSizeHint().height() < 510
    config = {}
    dialog.save_layout(config)
    assert config["interactive_rebase_window_size"] == [830, 510]
    assert config["splitter_sizes"]["interactive_rebase"] == dialog._splitter.sizes()


def test_keyboard_move_and_mouse_controls_preserve_selected_commit(qtbot, editor):
    dialog, vm, _ = editor
    table = dialog._table
    original = vm.plan
    pos = table.visualRect(dialog._model.index(1, 3)).center()
    qtbot.mouseClick(table.viewport(), Qt.MouseButton.LeftButton, pos=pos)
    selected = vm.selected
    assert selected is original.steps[1]
    try:
        qtbot.keyClick(table, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)
    finally:
        qtbot.keyRelease(table, Qt.Key.Key_Alt)
    assert vm.selected_index == table.currentIndex().row() == 2
    assert vm.selected is selected and dialog._review.isEnabled()
    qtbot.mouseClick(dialog._earlier, Qt.MouseButton.LeftButton)
    assert vm.selected is selected and vm.plan == original
    assert not dialog._review.isEnabled()


def test_internal_drag_maps_insertion_gaps_and_rejects_stale_drops(editor):
    dialog, vm, _ = editor
    assert dialog._table.dragEnabled() and dialog._table.acceptDrops()
    model = dialog._model
    old = vm.steps
    mime = model.mimeData([model.index(0, c) for c in range(4)])
    target = dialog._table.visualRect(model.index(2, 3)).bottomRight()
    for event_type in (QDragEnterEvent, QDragMoveEvent, QDropEvent):
        point = QPointF(target) if event_type is QDropEvent else target
        event = event_type(point, Qt.DropAction.MoveAction, mime, Qt.MouseButton.LeftButton,
                           Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(dialog._table.viewport(), event)
        assert event.isAccepted()
    assert vm.steps == (old[1], old[2], old[0], old[3], old[4])
    assert dialog._table.currentIndex().row() == vm.selected_index == 2
    assert not model.dropMimeData(mime, Qt.DropAction.MoveAction, 0, 0, QModelIndex())
    other = QMimeData()
    other.setData(model.mimeTypes()[0], mime.data(model.mimeTypes()[0]))
    assert not model.dropMimeData(other, Qt.DropAction.MoveAction, 1, 0, QModelIndex())
    mime = model.mimeData([model.index(2, 0)])
    assert model.dropMimeData(mime, Qt.DropAction.MoveAction, 0, 0, QModelIndex())
    assert vm.steps == old
    mime = model.mimeData([model.index(1, 0)])
    assert model.dropMimeData(mime, Qt.DropAction.MoveAction, -1, 0, QModelIndex())
    assert vm.selected is old[1] and vm.steps[-1] is old[1]


def test_reword_editor_preserves_caret_local_undo_and_full_replay_preview(editor, qtbot):
    dialog, vm, _ = editor
    _action(dialog, "reword")
    message = dialog._message
    assert not message.isReadOnly() and message.textCursor().hasSelection()
    assert not dialog._review.isEnabled()
    qtbot.keyClicks(message, "New title")
    assert message.textCursor().position() == len("New title")
    message.insertPlainText("\n\nNew body")
    assert vm.selected.new_message == "New title\n\nNew body"
    message.undo()
    assert vm.selected.new_message == "New title"
    message.redo()
    assert vm.selected.message == "Original a\n\nDescription a\n"
    for row, action in enumerate(("squash", "fixup", "drop"), 1):
        dialog._table.setCurrentIndex(dialog._model.index(row, 0))
        _action(dialog, action)
        assert dialog._message.isReadOnly()
    dialog._tabs.setCurrentIndex(1)
    result = dialog._preview.toPlainText()
    assert "New title\n\nNew body\n\nOriginal b\n\nDescription b" in result
    assert "Description c" not in result and "fixup" in result
    assert "Dropped (1)" in result and "Original d" in result
    assert dialog._review.isEnabled()


def test_invalid_fold_and_all_drop_are_explained_before_confirmation(editor):
    dialog, vm, _ = editor
    _action(dialog, "fixup")
    assert not dialog._review.isEnabled() and vm.validation == dialog._status.text()
    dialog._later.click()
    assert dialog._review.isEnabled()
    for i in range(len(vm.steps)):
        vm.select_step(i)
        _action(dialog, "drop")
    assert not dialog._review.isEnabled()
    assert "drop" in dialog._status.text().lower()


def test_refresh_range_and_reopening_the_editor_respect_the_draft(editor, monkeypatch):
    dialog, vm, _ = editor
    dialog._later.click()
    draft = vm.plan
    assert not dialog.prepare_open()
    question = Mock(return_value=QMessageBox.StandardButton.No)
    monkeypatch.setattr(QMessageBox, "question", question)
    assert not dialog.prepare_open("a" * 40)
    dialog._count.setValue(2)
    assert not dialog._review.isEnabled()
    dialog._refresh.click()
    assert vm.plan is draft and dialog._count.value() == 5
    assert question.call_args.args[-1] == QMessageBox.StandardButton.No
    assert dialog._review.isEnabled()
    question.return_value = QMessageBox.StandardButton.Yes
    dialog._count.setValue(2)
    dialog._refresh.click()
    assert len(vm.steps) == vm.count == 2
    config = {}
    dialog.save_layout(config)
    assert config["interactive_rebase_count"] == 2
    assert dialog.prepare_open("d" * 40)
    vm.open("d" * 40)
    assert not dialog._count.isVisible()
    assert "inclusive" in dialog._from.text()
    assert dialog._from.toolTip() == "d" * 40
    dialog._refresh.click()
    assert vm.first_sha == "d" * 40


def test_warning_is_pinned_and_default_confirmation_is_cancel(editor, qtbot):
    dialog, vm, _ = editor
    _action(dialog, "drop")
    form = ReviewRebaseDialog(vm.plan, dialog)
    qtbot.addWidget(form)
    form.show()
    qtbot.waitExposed(form)
    assert vm.plan.branch in form._branch.text()
    assert vm.plan.original_sha in form._branch.text()
    assert vm.plan.base_sha in form._branch.text()
    assert form._published.isVisible()
    assert "Dropped" in form._notice.text() and "IDs" in form._notice.text()
    assert "signing" in form._notice.text() and "hooks" in form._notice.text()
    assert vm.steps[0].sha[:12] in form._preview.toPlainText()
    assert not form._confirm.isDefault()
    qtbot.keyClick(form, Qt.Key.Key_Escape)
    assert form.result() == QDialog.DialogCode.Rejected


@pytest.mark.parametrize("event", ["cancel", "move", "refresh", "count", "busy", "accept"])
def test_review_does_not_authorise_a_different_plan_or_range(editor, event, monkeypatch):
    dialog, vm, main = editor
    dialog._later.click()
    original = vm.plan
    start = Mock(return_value=True)
    monkeypatch.setattr(main, "start_interactive_rebase", start)

    def confirm(_):
        if event == "cancel":
            return QDialog.DialogCode.Rejected
        if event == "move":
            vm.move_step(0, 2)
        elif event == "refresh":
            vm.refresh()
            vm.move_step(0, 1)
        elif event == "count":
            dialog._count.setValue(3)
        elif event == "busy":
            monkeypatch.setattr(main, "is_busy", lambda: True)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(ReviewRebaseDialog, "exec", confirm)
    dialog._review.click()
    if event == "accept":
        start.assert_called_once_with(original)
        assert not dialog.isVisible()
    else:
        start.assert_not_called()
        assert dialog.isVisible()


def test_actual_reword_is_one_undoable_command(qtbot, committed_repo, tmp_path, monkeypatch):
    repo = committed_repo.repo
    repo.config["user.name"] = "Test committer"
    repo.config["user.email"] = "test@example.com"
    original = repo.head.target
    path = Path(committed_repo.path) / "hello.txt"
    data = path.read_bytes()
    main = MainViewModel(config_path=tmp_path / "window.json")
    main.set_repository(committed_repo)
    main.stop_worktree_refresh()
    vm = main.interactive_rebase
    dialog = InteractiveRebaseDialog(vm)
    qtbot.addWidget(dialog)
    dialog.finished.connect(vm.close)
    vm.submitted.connect(dialog.accept)
    vm.open(str(original))
    dialog.show()
    qtbot.waitExposed(dialog)
    assert len(vm.steps) == 1, vm.error
    _action(dialog, "reword")
    dialog._message.setPlainText("New title\n\nNew body")
    monkeypatch.setattr(ReviewRebaseDialog, "exec", lambda _: QDialog.DialogCode.Accepted)
    dialog._review.click()
    assert not dialog.isVisible(), vm.error
    new = committed_repo.repo.head.peel()
    assert new.id != original and new.message.rstrip("\n") == "New title\n\nNew body"
    assert path.read_bytes() == data
    assert len(main.command_processor().undo_stack_snapshot()) == 1
    main.undo()
    assert committed_repo.repo.head.target == original
    main.redo()
    assert committed_repo.repo.head.target == new.id
