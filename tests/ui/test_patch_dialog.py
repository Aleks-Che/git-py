"""Interaction tests for reviewing complete local patch files in the shared diff viewer."""
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest
import src.viewmodels.patch_viewmodel as module
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox
from src.core.patch_series import SeriesPlan
from src.ui.dialogs.patch_dialog import PatchDialog, ReviewPatchDialog
from src.viewmodels.main_viewmodel import MainViewModel
from src.viewmodels.patch_viewmodel import PatchPreview, PatchViewModel


@pytest.fixture
def main(qtbot, committed_repo, tmp_path):
    main = MainViewModel(config_path=tmp_path / "patch-ui.json")
    main.set_repository(committed_repo)
    main.stop_worktree_refresh()
    return main


@pytest.fixture
def dialog(qtbot, main):
    dialog = PatchDialog(main.patches)
    qtbot.addWidget(dialog)
    dialog.show()
    return dialog


@pytest.fixture
def local(tmp_path):
    patch = tmp_path / "changes.patch"
    patch.write_bytes(
        b"diff --git a/new.txt b/new.txt\nnew file mode 100644\n"
        b"--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1 @@\n+added\n",
    )
    return patch


def test_f02_root_compare_and_edit_invalidate_preview_until_refresh(
    dialog, main, committed_repo, qtbot,
):
    vm = main.patches
    end = str(committed_repo.repo.head.target)
    dialog.prepare_open("compare", "", end)
    assert dialog._source.currentData() == "compare"
    assert dialog._first.placeholderText() == "Empty tree"
    assert dialog._last.text() == end
    assert "new file" in dialog._diff.toPlainText()
    assert "hello.txt" in dialog._details.toPlainText()
    assert dialog._diff._toolbar.isHidden() and dialog._diff.line_action_mode() is None
    assert dialog._save.isEnabled() and dialog._apply.isHidden()
    dialog._first.setText("HEAD~1")
    assert not dialog._save.isEnabled() and vm.preview is None
    assert dialog._diff.toPlainText() == ""
    qtbot.keyClick(dialog._first, Qt.Key.Key_Return)
    assert dialog._save.isEnabled() and vm.first_sha == "HEAD~1"
    assert "-hello" in dialog._diff.toPlainText()
    dialog._last.clear()
    assert not dialog._refresh.isEnabled() and not dialog._save.isEnabled()
    dialog._source.setCurrentIndex(dialog._source.findData("series"))
    assert "included" in dialog._first_label.text() and "included" in dialog._last_label.text()
    assert "mbox" in dialog._source.currentText()
    assert dialog._save.isEnabled(), vm.error
    assert "Subject:" in dialog._diff.toPlainText()


def test_export_sidebar_summarises_visible_git_headers_and_keeps_rename_sides(
    dialog, main, monkeypatch,
):
    data = (
        b"diff --git a/path with spaces b/path with spaces\n"
        b'diff --git "a/\\320\\260.txt" "b/\\320\\260.txt"\n'
        b"diff --git a/old b/new\n"
        b"rename from old\nrename to new\n"
    )
    monkeypatch.setattr(module, "export_patch", lambda *_: data)
    dialog.prepare_open("unstaged")
    overview = dialog._details.toPlainText()
    assert "preview (3)" in overview
    assert overview.count("path with spaces") == 1
    assert "а.txt" in overview and "a/old b/new" in overview
    assert main.patches.preview.data == data


def test_save_preserves_reviewed_bytes_on_whitespace_filter_and_requires_overwrite_consent(
    dialog, main, tmp_path, monkeypatch,
):
    dialog.prepare_open("commit", "HEAD")
    dialog._diff.set_ignore_whitespace(True)
    assert "complete file" in dialog._status.text()
    destination = tmp_path / "файл.patch"
    destination.write_bytes(b"keep")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_kw: (str(destination), ""))
    monkeypatch.setattr(QMessageBox, "exec", lambda _box: QMessageBox.StandardButton.No)
    dialog._save.click()
    assert destination.read_bytes() == b"keep"
    monkeypatch.setattr(QMessageBox, "exec", lambda _box: QMessageBox.StandardButton.Yes)
    dialog._save.click()
    assert destination.read_bytes() == main.patches.preview.data
    assert "Saved" in dialog._status.text()
    dialog.resize(875, 510)
    config = {}
    dialog.save_layout(config)
    assert config["last_patch_directory"] == str(tmp_path)
    assert config["patch_window_size"] == [875, 510]
    assert config["splitter_sizes"]["patch"] == dialog._splitter.sizes()


def test_import_check_destination_and_confirm_only_the_current_preview(
    dialog, main, local, monkeypatch,
):
    apply = Mock(return_value=True)
    monkeypatch.setattr(main, "apply_patch", apply)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(local), ""))
    dialog.prepare_open("import")
    assert dialog._mode.currentIndex() == 1 and not dialog._apply.isEnabled()
    dialog._browse.click()
    assert dialog._path.text() == str(local)
    assert dialog._apply.isEnabled() and dialog._save.isHidden()
    assert "new.txt" in dialog._details.toPlainText()
    assert main.patches.preview.check.target == "worktree"
    dialog._target.setCurrentIndex(dialog._target.findData("index"))
    check = main.patches.preview.check
    assert check.target == "index"
    assert "on disk stay" in dialog._hint.text()

    def cancel(review):
        assert "Index" in review._destination.text()
        assert "new.txt" in review._details.toPlainText()
        assert "index" in review._confirm.text()
        assert not review._confirm.isDefault()
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(ReviewPatchDialog, "exec", cancel)
    dialog._apply.click()
    apply.assert_not_called()
    assert dialog.isVisible()
    monkeypatch.setattr(ReviewPatchDialog, "exec", lambda _: QDialog.DialogCode.Accepted)
    dialog._apply.click()
    apply.assert_called_once_with(local.read_bytes(), check)
    assert not dialog.isVisible() and main.patches.preview is None


def test_target_change_in_nested_confirmation_cannot_apply_previous_file(
    dialog, main, local, monkeypatch,
):
    apply = Mock(return_value=True)
    monkeypatch.setattr(main, "apply_patch", apply)
    main.patches.open("import", path=str(local))

    def stale(_dialog):
        dialog._target.setCurrentIndex(dialog._target.findData("index"))
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(ReviewPatchDialog, "exec", stale)
    dialog._apply.click()
    apply.assert_not_called()
    assert "preview changed" in dialog._status.text().lower()
    dialog._path.setText(str(local) + ".missing")
    assert not dialog._apply.isEnabled() and dialog._details.isHidden()
    dialog._refresh.click()
    assert main.patches.error and not dialog._apply.isEnabled()


def test_invalid_input_is_read_only_and_preserved_between_mail_and_plain_patch_checks(
    dialog, local, main,
):
    dialog.prepare_open("am")
    dialog._path.setText(str(local))
    dialog._refresh.click()
    assert main.patches.error and "new.txt" in dialog._diff.toPlainText()
    assert dialog._details.isHidden()
    assert dialog._target.isHidden() and not dialog._apply.isEnabled()
    dialog._mode.setCurrentIndex(1)
    assert dialog._path.text() == str(local)
    assert dialog._apply.isEnabled() and not main.patches.error


def test_series_review_shows_target_conflict_warning_and_full_file_scope(
    dialog, main, local, monkeypatch,
):
    plan = SeriesPlan(
        "feature/transfer", "a" * 40, ("First commit", "Last commit"), ("новый.txt",),
        "Patch 2 does not apply cleanly.",
    )
    preview = PatchPreview("am", local.read_bytes(), "abbreviated", True, str(local), plan)
    monkeypatch.setattr(module, "_read", lambda *_: preview)
    start = Mock(return_value=True)
    monkeypatch.setattr(main, "start_patch_series", start)
    main.patches.open("am", path=str(local))
    assert dialog._mode.currentIndex() == 2 and dialog._target.isHidden()
    assert dialog._apply.isEnabled() and "Partial preview" in dialog._status.text()
    assert dialog._notice.text() == plan.notice
    assert "Last commit" in dialog._details.toPlainText()
    assert "новый.txt" in dialog._details.toPlainText()

    def review(review):
        assert plan.original_sha in review._destination.text()
        assert plan.branch in review._destination.text()
        assert "authors" in review._impact.text()
        assert "Conflicts" in review._impact.text() and plan.notice in review._impact.text()
        assert not review._warning.isHidden()
        assert review._confirm.text() == "Import series"
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(ReviewPatchDialog, "exec", review)
    dialog._apply.click()
    start.assert_called_once_with(local.read_bytes(), plan)
    assert not dialog.isVisible()


@pytest.mark.parametrize("switch", [True, False])
def test_busy_save_ignores_close_but_allows_repository_switch(
    main, qtbot, monkeypatch, tmp_path, switch,
):
    vm = PatchViewModel(main)
    dialog = PatchDialog(vm, {"patch_window_size": [760, 470]})
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.prepare_open("commit")
    qtbot.waitUntil(lambda: vm.can_save)
    assert dialog.minimumSizeHint().width() <= 760
    started, release = threading.Event(), threading.Event()

    def delayed(*_):
        started.set()
        assert release.wait(5)

    monkeypatch.setattr(module, "_write", delayed)
    vm.save(str(Path(tmp_path) / "copy.patch"), vm.preview)
    try:
        qtbot.waitUntil(started.is_set)
        assert dialog._progress.isVisible()
        assert not dialog._close.isEnabled() and not dialog._save.isEnabled()
        assert not dialog.prepare_open("import")
        dialog.reject()
        assert dialog.isVisible() and vm.source == "commit"
        if switch:
            main.set_repository(None)
            dialog.close()
            assert not dialog.isVisible() and vm.saving
    finally:
        release.set()
        qtbot.waitUntil(lambda: not vm._writer._workers and not vm._loader._workers)
    assert not vm.saving and dialog._close.isEnabled() and not dialog._progress.isVisible()
    dialog._close.click()
    assert not dialog.isVisible() and vm.preview is None
