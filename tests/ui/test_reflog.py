"""Reflog navigation, explicit recovery targets and a real local reset."""
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QApplication, QDialog
from src.core.reflog import ReflogEntry
from src.ui.dialogs.reflog_dialog import RecoverBranchDialog, ReflogDialog
from src.utils.theme import DARK_THEME, stylesheet_for_theme
from src.viewmodels.main_viewmodel import MainViewModel


class _Log(QObject):
    state_changed = Signal()

    def __init__(self):
        super().__init__()
        self.ref = "HEAD"
        self.refs = ("HEAD", "refs/heads/topic", "refs/remotes/origin/topic")
        self.busy = self.mutating = False
        self.has_more = True
        self.error = self.notice = self.message = self.recovery_disabled_reason = ""
        self.entries = (
            ReflogEntry(
                self.ref, 0, "a" * 40, "b" * 40, 0, 330,
                "Ada <ada@example.org>", "reset: moving to HEAD~1", True, True,
            ),
            ReflogEntry(
                self.ref, 1, "b" * 40, "c" * 40, 0, -240,
                "Jack <jack@example.org>", "commit: Fix path matching", True, True,
            ),
        )
        self.selected = self.entries[0]
        self.refresh = Mock()
        self.reveal_commit = Mock()
        self.recover_branch = Mock()
        self.load_more = Mock()

    def select_entry(self, index):
        self.selected = self.entries[index]
        self.state_changed.emit()

    def select_ref(self, ref):
        self.ref = ref
        self.entries = ()
        self.selected = None
        self.notice = "The local reflog is empty or expired."
        self.has_more = False
        self.state_changed.emit()


@pytest.fixture
def journal(qtbot):
    vm = _Log()
    dialog = ReflogDialog(vm)
    qtbot.addWidget(dialog)
    dialog.setStyleSheet(stylesheet_for_theme(DARK_THEME))
    dialog.show()
    qtbot.waitExposed(dialog)
    return dialog, dialog.panel, vm


def test_reset_defaults_to_before_and_shows_both_full_ids_and_recorded_time(journal):
    dialog, panel, vm = journal
    assert not dialog.isModal()
    assert panel._before.isChecked() and not panel._after.isChecked()
    assert vm.selected.old_sha in panel._before.text()
    assert vm.selected.sha in panel._after.text()
    assert panel._proxy.index(0, 0).data() == "@{0}"
    assert panel._proxy.index(0, 1).data() == "1970-01-01 05:30:00"
    assert panel._proxy.index(0, 2).data() == vm.selected.old_sha[:12]
    assert panel._proxy.index(0, 3).data() == vm.selected.sha[:12]
    assert "UTC+05:30" in panel._time.text()
    assert panel._actor.text() == vm.selected.actor
    assert panel._message.toPlainText() == vm.selected.message
    panel._show.click()
    vm.reveal_commit.assert_called_once_with(vm.selected, vm.selected.old_sha)
    panel._after.click()
    panel._show.click()
    vm.reveal_commit.assert_called_with(vm.selected, vm.selected.sha)
    panel._refresh.click()
    vm.refresh.assert_called_once_with()
    panel._close.click()
    assert not dialog.isVisible()


def test_table_keyboard_and_sha_column_click_pick_the_expected_target(journal, qtbot, monkeypatch):
    _, panel, vm = journal
    clipboard = Mock()
    monkeypatch.setattr(QApplication, "clipboard", lambda: clipboard)
    panel._table.setFocus()
    qtbot.keyClick(panel._table, Qt.Key.Key_Down)
    assert vm.selected is vm.entries[1]
    assert panel._after.isChecked()
    assert "1969-12-31 20:00:00  UTC-04:00" in panel._time.text()
    pos = panel._table.visualRect(panel._proxy.index(1, 2)).center()
    qtbot.mouseClick(panel._table.viewport(), Qt.MouseButton.LeftButton, pos=pos)
    assert panel._before.isChecked()
    try:
        qtbot.keyClick(panel._table, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    finally:
        qtbot.keyRelease(panel._table, Qt.Key.Key_Control)
    clipboard.setText.assert_called_once_with(vm.selected.old_sha)
    qtbot.keyClick(panel._table, Qt.Key.Key_Return)
    vm.reveal_commit.assert_called_once_with(vm.selected, vm.selected.old_sha)


@pytest.mark.parametrize("query", ["FIX PATH", "JaCk@", "ccccc"])
def test_filter_maps_visible_rows_back_to_the_loaded_page(journal, query):
    _, panel, vm = journal
    panel._filter.setText(query)
    assert panel._proxy.rowCount() == 1
    assert "1 / 2 loaded" in panel._count.text()
    assert vm.selected is vm.entries[1]
    assert panel._proxy.index(0, 0).data() == "@{1}"
    assert panel._message.toPlainText() == vm.selected.message
    panel._show.click()
    vm.reveal_commit.assert_called_once_with(vm.entries[1], vm.entries[1].sha)
    panel._filter.clear()
    assert panel._table.currentIndex().row() == 1


def test_no_filter_match_drops_hidden_targets_and_more_can_find_older_entries(journal):
    _, panel, vm = journal
    panel._filter.setText("checkout")
    assert panel._empty.isVisible() and "loaded" in panel._empty.text()
    assert not panel._show.isEnabled() and not panel._recover.isEnabled()
    assert not panel._copy.isEnabled()
    panel._show_commit()
    panel._recover_branch()
    vm.reveal_commit.assert_not_called()
    vm.recover_branch.assert_not_called()
    assert panel._more.isEnabled()
    panel._more.click()
    vm.load_more.assert_called_once_with()
    older = replace(vm.entries[-1], index=2, message="checkout: moving from main to topic")
    vm.entries += (older,)
    vm.has_more = False
    vm.state_changed.emit()
    assert vm.selected is older
    assert not panel._more.isEnabled()
    assert panel._proxy.rowCount() == 1 and panel._recover.isEnabled()


def test_paging_keeps_side_and_remote_ref_explains_local_only_empty_log(journal):
    _, panel, vm = journal
    panel._after.click()
    vm.entries += (replace(vm.entries[-1], index=2),)
    vm.state_changed.emit()
    assert panel._after.isChecked() and panel._proxy.rowCount() == 3
    panel._filter.setText("fix")
    panel._ref.setCurrentIndex(panel._ref.findData(vm.refs[-1]))
    assert vm.ref == "refs/remotes/origin/topic"
    assert "server" in panel._notice.text()
    assert panel._filter.text() == ""
    assert "expired" in panel._empty.text()
    assert not panel._recover.isEnabled() and not panel._show.isEnabled()
    assert panel._message.toPlainText() == ""


def test_missing_commit_allows_copy_only_and_absent_side_is_disabled(journal, monkeypatch):
    _, panel, vm = journal
    vm.selected = replace(vm.entries[0], old_available=False, sha="", available=False)
    vm.entries = (vm.selected,)
    vm.state_changed.emit()
    assert panel._before.isEnabled() and not panel._after.isEnabled()
    assert "unavailable" in panel._status.text().lower()
    assert not panel._show.isEnabled() and not panel._recover.isEnabled()
    clipboard = Mock()
    monkeypatch.setattr(QApplication, "clipboard", lambda: clipboard)
    panel._copy.click()
    clipboard.setText.assert_called_once_with(vm.selected.old_sha)
    panel._show_commit()
    panel._recover_branch()
    vm.reveal_commit.assert_not_called()
    vm.recover_branch.assert_not_called()


def test_activating_an_absent_sha_never_opens_the_other_side(journal):
    _, panel, vm = journal
    vm.selected = replace(vm.entries[1], index=0, old_sha="", old_available=False)
    vm.entries = (vm.selected,)
    vm.state_changed.emit()
    assert panel._after.isChecked() and not panel._before.isEnabled()
    panel._activate(panel._proxy.index(0, 2))
    vm.reveal_commit.assert_not_called()
    panel._activate(panel._proxy.index(0, 3))
    vm.reveal_commit.assert_called_once_with(vm.selected, vm.selected.sha)


def test_arrow_keys_switch_between_recorded_and_missing_commit(journal, qtbot):
    _, panel, vm = journal
    vm.selected = replace(vm.entries[0], old_available=False)
    vm.entries = (vm.selected,)
    vm.state_changed.emit()
    assert panel._before.isChecked() and not panel._recover.isEnabled()
    panel._before.setFocus()
    qtbot.keyClick(panel._before, Qt.Key.Key_Down)
    assert panel._after.isChecked() and panel._recover.isEnabled()


def test_disabled_recovery_keeps_read_only_browsing_and_error_visible(journal):
    _, panel, vm = journal
    vm.recovery_disabled_reason = "This is a bare repository."
    vm.state_changed.emit()
    assert panel._copy.isEnabled() and panel._show.isEnabled()
    assert not panel._recover.isEnabled()
    assert vm.recovery_disabled_reason == panel._status.text()
    panel._recover_branch()
    vm.recover_branch.assert_not_called()
    vm.error = "Reflog changed. Refresh the journal."
    vm.state_changed.emit()
    assert panel._status.text() == vm.error


def test_busy_blocks_actions_and_escape_during_recovery(journal, qtbot):
    dialog, panel, vm = journal
    vm.busy = vm.mutating = True
    vm.state_changed.emit()
    assert panel._progress.isVisible()
    for control in (panel._table, panel._ref, panel._more, panel._refresh, panel._show,
                    panel._before, panel._after, panel._copy, panel._recover, panel._close):
        assert not control.isEnabled()
    qtbot.keyClick(dialog, Qt.Key.Key_Escape)
    assert dialog.isVisible()
    vm.busy = vm.mutating = False
    vm.state_changed.emit()
    assert not panel._progress.isVisible()
    assert panel._recover.isEnabled()
    qtbot.keyClick(dialog, Qt.Key.Key_Escape)
    assert not dialog.isVisible()


def test_recovery_form_pins_side_and_requires_nonempty_name(journal, qtbot):
    dialog, _, vm = journal
    form = RecoverBranchDialog(vm.selected, True, dialog)
    qtbot.addWidget(form)
    form.show()
    qtbot.waitExposed(form)
    assert form._sha.isReadOnly() and form._sha.text() == vm.selected.old_sha
    assert "Before" in form._source.text() and "HEAD@{0}" in form._source.text()
    form._name.setText(" ")
    assert not form._confirm.isEnabled()
    form._name.setText("recover/check")
    form._confirm.click()
    assert form.result() == QDialog.DialogCode.Accepted


@pytest.mark.parametrize("event", ["cancel", "select", "filter", "replace", "side", "accept"])
def test_confirmed_branch_cannot_follow_a_stale_row_or_changed_side(journal, event, monkeypatch):
    _, panel, vm = journal
    target = vm.selected

    def confirm(form):
        assert form._sha.text() == target.old_sha
        form._name.setText("recovered/fix")
        if event == "cancel":
            return QDialog.DialogCode.Rejected
        if event == "select":
            vm.select_entry(1)
        elif event == "filter":
            panel._filter.setText("non-matching")
        elif event == "replace":
            vm.selected = replace(target)
            vm.entries = (vm.selected,)
            vm.state_changed.emit()
        elif event == "side":
            panel._after.click()
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(RecoverBranchDialog, "exec", confirm)
    panel._recover.click()
    if event == "accept":
        vm.recover_branch.assert_called_once_with(target, target.old_sha, "recovered/fix")
    else:
        vm.recover_branch.assert_not_called()


def test_dark_layout_handles_long_names_full_sha256_and_multiline_messages(journal):
    dialog, panel, vm = journal
    vm.selected = replace(
        vm.selected, actor="X" * 500, old_sha="d" * 64, sha="e" * 64,
        message="reset: <html>\n" + "длинное сообщение " * 200,
    )
    vm.entries = (vm.selected,)
    vm.state_changed.emit()
    assert panel._message.toPlainText() == vm.selected.message
    assert vm.selected.old_sha in panel._before.text()
    assert vm.selected.sha in panel._after.text()
    dialog.resize(780, 480)
    assert dialog.minimumSizeHint().width() < 780
    assert dialog.minimumSizeHint().height() < 480
    config = {}
    dialog.save_layout(config)
    assert config["reflog_window_size"] == [780, 480]
    assert config["splitter_sizes"]["reflog"] == panel._splitter.sizes()


def test_recover_before_external_reset_without_moving_head_index_or_worktree(
    qtbot, committed_repo, tmp_path, monkeypatch,
):
    repo = committed_repo.repo
    old = repo.head.peel()
    new = old.parents[0]
    repo.references["refs/heads/main"].set_target(new.id, "reset: moving to HEAD~1")
    path = Path(committed_repo.path) / "hello.txt"
    path.write_bytes(b"working changes\n")
    main = MainViewModel(async_enabled=False, config_path=tmp_path / "reflog.json")
    main.set_repository(committed_repo)
    main.stop_worktree_refresh()
    vm = main.reflog
    dialog = ReflogDialog(vm)
    qtbot.addWidget(dialog)
    dialog.finished.connect(vm.close)
    vm.open("refs/heads/main")
    dialog.show()
    qtbot.waitExposed(dialog)
    assert vm.selected and vm.selected.old_sha == str(old.id), vm.error
    assert dialog.panel._before.isChecked()
    index = Path(repo.path) / "index"
    before = index.read_bytes(), path.read_bytes()

    def confirm(form):
        assert form._sha.text() == str(old.id)
        form._name.setText("recover/before-reset")
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(RecoverBranchDialog, "exec", confirm)
    dialog.panel._recover.click()
    assert not vm.error
    assert repo.branches.local["recover/before-reset"].target == old.id
    assert vm.message and vm.message in dialog.panel._status.text()
    assert repo.head.target == new.id and repo.head.shorthand == "main"
    assert (index.read_bytes(), path.read_bytes()) == before
    main.undo()
    assert repo.branches.local.get("recover/before-reset") is None
    assert (index.read_bytes(), path.read_bytes()) == before
    dialog.close()
