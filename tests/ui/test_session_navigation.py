"""Background navigation, draft isolation and layout persistence across repository pages."""
from __future__ import annotations

from pathlib import Path
from threading import Event

import pygit2
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication
from src.core import submodule_operations
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport
from src.core.repository import RepositoryManager
from src.ui.main_window import MainWindow
from src.ui.widgets.diff_view_widget import DiffViewMode
from src.utils.config import SPLITTER_KEY_HORIZONTAL, load_config, save_config
from src.viewmodels import submodule_viewmodel, worktree_viewmodel
from src.viewmodels.graph_viewmodel import WIP_SHA


def _show(qtbot, tmp_path, manager):
    config = tmp_path / "navigation.json"
    save_config(config, {"auto_fetch_enabled": False, "worktree_refresh_interval_ms": 60000})
    window = MainWindow(config)
    window.resize(1200, 750)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    window.set_repository(manager)
    qtbot.waitUntil(lambda: not window.main_view_model().is_busy())
    return window


def _add_second_page(qtbot, window, path):
    tabs = window.repo_tabs_view_model()
    assert tabs.add_tab(str(path)) == 1
    qtbot.waitUntil(lambda: not window.main_view_model().is_busy(), timeout=15000)
    second = window.active_page
    tabs.set_active_tab(0)
    return second


def _switch_during_read(qtbot, window, monkeypatch, module, name, request):
    """Keep the original Git read, but deliver its result only after switching tabs."""
    read = getattr(module, name)
    started, release = Event(), Event()

    def delayed(*args):
        started.set()
        assert release.wait(15), "Timed out waiting for the UI to switch tabs"
        return read(*args)

    monkeypatch.setattr(module, name, delayed)
    try:
        request()
        qtbot.waitUntil(started.is_set)
        window.repo_tabs_view_model().set_active_tab(1)
    finally:
        release.set()


def test_late_worktree_open_keeps_active_tab_and_its_terminal_draft(
    qtbot, tmp_path, committed_repo, linked_worktree, monkeypatch,
):
    (Path(linked_worktree.path) / "hello.txt").write_bytes(b"linked edit\n")
    window = _show(qtbot, tmp_path, committed_repo)
    tabs = window.repo_tabs_view_model()
    first = window.main_view_model()
    node = first.graph_view_model().other_worktrees()[0]
    other_path = tmp_path / "other"
    pygit2.init_repository(str(other_path), initial_head="main")
    second = _add_second_page(qtbot, window, other_path)
    terminal = window._terminal
    terminal._input.setText("echo prepared-for-main")
    _switch_during_read(
        qtbot, window, monkeypatch, worktree_viewmodel, "validate_worktree",
        lambda: first.open_worktree(node.node_id),
    )
    assert not terminal.draft()
    terminal._input.setText("echo prepared-for-other")
    qtbot.waitUntil(lambda: tabs.count == 3, timeout=15000)
    assert Path(tabs.entries[2].path) == Path(linked_worktree.path)
    assert window.active_page is second and tabs.active_index == 1
    assert Path(terminal._repo_path) == other_path
    assert terminal.draft() == "echo prepared-for-other"
    tabs.set_active_tab(0)
    assert terminal.draft() == "echo prepared-for-main"
    assert Path(terminal._repo_path) == Path(committed_repo.path)
    tabs.set_active_tab(1)
    assert terminal.draft() == "echo prepared-for-other"


def test_closing_ssh_page_persists_last_local_layout(
    qtbot, tmp_path, committed_repo, monkeypatch,
):
    window = _show(qtbot, tmp_path, committed_repo)
    window.main_view_model().set_selected_commit(WIP_SHA)
    qtbot.waitUntil(window._right_panel.isVisible)
    window._diff_view.set_view_mode(DiffViewMode.FULL_DOCUMENT)
    window._top_splitter.setSizes([280, 550, 340])
    window._on_top_splitter_moved(280, 1)
    expected_sizes = window._top_splitter.sizes()
    assert expected_sizes[2] > 200
    monkeypatch.setattr(
        "src.viewmodels.remote_repository_viewmodel.SshTransport",
        lambda *args, **kwargs: LocalTransport(Path(committed_repo.path)),
    )
    window.repo_tabs_view_model().add_remote_tab(SshTarget("example.invalid"), "~/repository")
    remote = window.main_view_model().remote
    qtbot.waitUntil(lambda: not remote.busy, timeout=15000)
    assert remote.snapshot and window._remote_panel.isVisible()

    def update_preferences():
        dialog = QApplication.activeModalWidget()
        try:
            fields = dialog._appearance._fields
            assert fields["diff_view_mode"].currentData() == "full_document"
            fields["diff_split"].setCurrentIndex(fields["diff_split"].findData(True))
            dialog._on_accept()
        finally:
            if dialog.isVisible():
                dialog.reject()

    QTimer.singleShot(0, update_preferences)
    window._action_settings.trigger()
    assert window.close()
    saved = load_config(tmp_path / "navigation.json")
    assert saved["splitter_sizes"][SPLITTER_KEY_HORIZONTAL] == expected_sizes
    assert saved["diff_view_mode"] == "full_document"
    assert saved["diff_split"] is True


def test_late_gitlink_comparison_waits_for_its_page_without_stealing_focus(
    qtbot, tmp_path, submodule_history, committed_repo, monkeypatch,
):
    root, git, _, left, right = submodule_history
    monkeypatch.setattr(submodule_operations, "_ALLOW_FILE_TRANSPORT", True)
    git("-c", "protocol.file.allow=always", "submodule", "update", "--init", "--", "deps/lib")
    window = _show(qtbot, tmp_path, RepositoryManager(str(root)))
    first = window.active_page
    second = _add_second_page(qtbot, window, committed_repo.path)
    modules = first.session.vm.submodules
    qtbot.waitUntil(lambda: not modules.busy)
    _switch_during_read(
        qtbot, window, monkeypatch, submodule_viewmodel, "_read",
        lambda: modules.compare_gitlink("deps/lib", left, right),
    )
    qtbot.waitUntil(lambda: not modules.busy, timeout=30000)
    assert window.active_page is second and not first.isVisible()
    dialog = first._submodule_compare_dialog
    assert dialog is None or (not dialog.isVisible() and QApplication.activeWindow() is not dialog)
    window.repo_tabs_view_model().set_active_tab(0)
    comparison = first._submodule_comparison
    qtbot.waitUntil(lambda: "+two" in comparison.patch and not comparison.patch_busy, timeout=15000)
    assert first._submodule_compare_dialog.isVisible()
    assert (comparison.left, comparison.right) == (left, right)
    first._submodule_compare_dialog.close()


def test_ctrl_f_follows_active_page(qtbot, tmp_path, committed_repo, linked_worktree):
    window = _show(qtbot, tmp_path, committed_repo)
    first = window.active_page
    second = _add_second_page(qtbot, window, linked_worktree.path)
    window.activateWindow()
    for index, page in ((0, first), (1, second), (0, first)):
        window.repo_tabs_view_model().set_active_tab(index)
        command = window._terminal._input
        command.setFocus()
        qtbot.waitUntil(command.hasFocus)
        qtbot.keyClick(command, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
        qtbot.waitUntil(page._search_bar.hasFocus)
