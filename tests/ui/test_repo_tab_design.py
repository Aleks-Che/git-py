"""Inline branch labels and navigation when the repository bar is full."""
from __future__ import annotations

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QMenu, QTabBar
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport
from src.ui.main_window import MainWindow
from src.ui.widgets.repo_bar_widget import RepoBarWidget
from src.utils.config import save_config
from src.utils.theme import DARK_THEME, LIGHT_THEME, apply_theme, current_theme
from src.viewmodels.branch_panel_viewmodel import BranchPanelViewModel
from src.viewmodels.repo_tabs_viewmodel import RepoTabViewModel


def _label(tabs, index):
    return tabs.tabButton(index, QTabBar.ButtonPosition.LeftSide)


def test_branch_follows_local_checkout_and_independent_ssh_snapshot(
    qtbot, tmp_path, committed_repo, monkeypatch,
):
    monkeypatch.setattr(
        "src.viewmodels.remote_repository_viewmodel.SshTransport",
        lambda *args, **kwargs: LocalTransport(committed_repo.path),
    )
    config = tmp_path / "settings.json"
    save_config(config, {"auto_fetch_enabled": False, "worktree_refresh_interval_ms": 60000})
    window = MainWindow(config)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    window.set_repository(committed_repo)
    local = window.main_view_model()
    vm = window.repo_tabs_view_model()
    tabs = window._repo_bar._tab_bar
    assert _label(tabs, 0).branch == "main"
    committed_repo.repo.create_branch("feature/tabs", committed_repo.repo.head.peel())
    assert local.checkout_branch("feature/tabs")
    qtbot.waitUntil(lambda: _label(tabs, 0).branch == "feature/tabs")
    assert tabs.accessibleTabName(0).endswith(" · feature/tabs")
    vm.add_remote_tab(SshTarget("qa-01"), "/srv/billing")
    remote = window.main_view_model().remote
    vm.set_active_tab(0)
    qtbot.waitUntil(lambda: not remote.busy, timeout=15000)
    assert _label(tabs, 1).branch == "feature/tabs"
    assert "qa-01:/srv/billing · feature/tabs" in tabs.tabToolTip(1)
    assert local.checkout_branch("main")
    qtbot.waitUntil(lambda: _label(tabs, 0).branch == "main")
    tabs.moveTab(1, 0)
    assert [_label(tabs, i).branch for i in range(2)] == ["feature/tabs", "main"]
    assert tabs.currentIndex() == vm.active_index == 1
    vm.remove_tab(0)
    assert _label(tabs, 0).branch == "main"
    assert "feature/tabs" not in tabs.tabToolTip(0)
    window.close()


@pytest.mark.parametrize("theme", [LIGHT_THEME, DARK_THEME], ids=["light", "dark"])
def test_active_badge_follows_selection_without_moving_tab_edges(
    qtbot, tmp_path, committed_repo, qapp, theme,
):
    previous, sheet, palette = current_theme(), qapp.styleSheet(), qapp.palette()
    try:
        vm = RepoTabViewModel()
        vm.add_tab(str(tmp_path / "orchard"))
        vm.add_tab(str(tmp_path / "docs"))
        bar = RepoBarWidget(vm)
        qtbot.addWidget(bar)
        branches = BranchPanelViewModel(bar)
        branches.set_repository(committed_repo)
        bar.bind_branches(vm.entries[0], branches)
        bar.resize(930, 42)
        bar.show()
        qtbot.waitExposed(bar)
        apply_theme(qapp, theme)
        tabs = bar._tab_bar
        label = _label(tabs, 0)
        before = tabs.tabRect(0)
        badge = label.rect().center()
        badge.setX(label.width() - 3)
        assert label.grab().toImage().pixelColor(badge) != QColor(theme.bg_info)
        qtbot.mouseClick(tabs, Qt.MouseButton.LeftButton, pos=before.center())
        assert label.grab().toImage().pixelColor(badge) == QColor(theme.bg_info)
        assert tabs.tabRect(0) == before
        bar.set_session_busy(vm.active_tab.key, True)
        assert tabs.tabRect(0) == before
        assert "main · Working" in tabs.tabToolTip(0)
        assert 0 < bar._add_btn.x() - tabs.geometry().right() <= 8
        assert bar._more_btn.x() > bar._add_btn.geometry().right()
    finally:
        apply_theme(qapp, previous)
        qapp.setPalette(palette)
        qapp.setStyleSheet(sheet)


def test_picker_reveals_whole_tabs_and_keyboard_reaches_hidden_neighbours(qtbot, tmp_path):
    vm = RepoTabViewModel()
    for i in range(6):
        vm.add_tab(str(tmp_path / f"repository-{i}"))
    bar = RepoBarWidget(vm)
    qtbot.addWidget(bar)
    bar.resize(510, 42)
    bar.show()
    qtbot.waitExposed(bar)
    tabs = bar._tab_bar
    hidden = sum(not tabs.isTabVisible(i) for i in range(6))
    assert hidden > 0 and bar._more_btn.text() == f"+{hidden}"
    assert tabs.isTabVisible(5) and not tabs.isTabVisible(0)
    # Pressing the penultimate tab must not slide a different one under
    # the pointer while Qt is waiting to see if the user starts a drag.
    before = tabs.tabRect(4)
    assert before.isValid()
    qtbot.mouseClick(tabs, Qt.MouseButton.LeftButton, pos=before.center())
    assert vm.active_index == 4 and tabs.tabRect(4) == before
    qtbot.mouseClick(bar._more_btn, Qt.MouseButton.LeftButton)
    menu = bar.findChild(QMenu)
    assert len(menu.actions()) == 6 and menu.actions()[4].isChecked()
    menu.actions()[0].trigger()
    menu.close()
    assert vm.active_index == tabs.currentIndex() == 0
    for i in range(6):
        if i:
            qtbot.keyClick(tabs, Qt.Key.Key_Right)
        assert tabs.currentIndex() == vm.active_index == i
        qtbot.waitUntil(
            lambda n=i: tabs.isTabVisible(n) and tabs.rect().contains(tabs.tabRect(n))
        )
    bar.resize(1800, 42)
    qtbot.waitUntil(lambda: tabs.rect().contains(tabs.tabRect(5)))
    assert not bar._more_btn.text()
    assert all(tabs.isTabVisible(i) for i in range(6))


def test_overflow_preserves_dormant_ssh_selection_and_escapes_branch(qtbot, committed_repo):
    vm = RepoTabViewModel()
    for i in range(5):
        vm.add_remote_tab(SshTarget(f"host-{i}"), f"/srv/project-{i}")
    vm.set_active_tab(-1)
    selected = []
    vm.active_tab_changed.connect(selected.append)
    bar = RepoBarWidget(vm)
    qtbot.addWidget(bar)
    bar.resize(440, 42)
    bar.show()
    qtbot.waitExposed(bar)
    tabs = bar._tab_bar
    assert not selected and tabs.currentIndex() == -1
    assert not _label(tabs, 0).branch
    qtbot.keyClick(tabs, Qt.Key.Key_Left)
    assert selected == [4] and tabs.isTabVisible(4)
    branches = BranchPanelViewModel(bar)
    branches.set_repository(committed_repo)
    bar.bind_branches(vm.entries[4], branches)
    branches._current_branch_name = "feature/<img>&more/" + "a" * 60
    branches.references_changed.emit()
    assert "&lt;img&gt;&amp;more" in tabs.tabToolTip(4)
    assert "<img>" not in tabs.tabToolTip(4)
    assert tabs.tabRect(4).width() <= 320
    assert selected == [4]
    vm.remove_tab(4)
    vm.add_remote_tab(SshTarget("host-4"), "/srv/project-4", activate=False)
    assert not _label(tabs, 4).branch
