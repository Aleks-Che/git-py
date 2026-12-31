"""R8. Offline SSH tabs remain identifiable during retries and tab changes."""

import pytest
from PySide6.QtWidgets import QMenu, QTabBar
from src.core.remote.target import SshTarget
from src.ui.widgets.repo_bar_widget import RepoBarWidget, globe_icon
from src.utils.theme import DARK_THEME, LIGHT_THEME, apply_theme, current_theme
from src.viewmodels.branch_panel_viewmodel import BranchPanelViewModel
from src.viewmodels.repo_tabs_viewmodel import RepoTabViewModel


@pytest.fixture
def ssh_bar(qtbot):
    vm = RepoTabViewModel()
    vm.add_remote_tab(SshTarget("build", from_config=True), "~/repo")
    vm.add_remote_tab(SshTarget("test"), "~/repo")
    bar = RepoBarWidget(vm)
    qtbot.addWidget(bar)
    bar.resize(980, 42)
    bar.show()
    qtbot.waitExposed(bar)
    return vm, bar


def _image(tabs, index=0):
    return tabs.tabIcon(index).pixmap(16, 16).toImage()


def _menu(bar, index=0):
    tabs = bar._tab_bar
    actions = bar._build_tab_context_menu_actions(index, tabs.tabData(index), tabs.count())
    return {action.text(): action for action in actions}


@pytest.mark.parametrize("layout", ["inline", "stacked"])
def test_offline_globe_and_reconnecting_spinner_in_both_themes(qtbot, qapp, ssh_bar, layout):
    vm, bar = ssh_bar
    remote, active = vm.entries
    tabs = bar._tab_bar
    bar.set_tab_layout(layout)
    previous, sheet, palette = current_theme(), qapp.styleSheet(), qapp.palette()
    try:
        for theme in (LIGHT_THEME, DARK_THEME):
            apply_theme(qapp, theme)
            label = tabs.tabButton(0, QTabBar.ButtonPosition.LeftSide)
            online = _image(tabs)
            before = label.grab().toImage()
            bar.set_session_offline(remote.key, True)
            offline = _image(tabs)
            assert offline.allGray() and not online.allGray()
            assert label.grab().toImage() != before
            assert _image(tabs, 1) == online
            assert "Offline" in tabs.accessibleTabName(0)
            assert "Right-click to reconnect" in tabs.tabToolTip(0)
            assert "Offline" not in tabs.tabToolTip(1)
            assert not bar._spin_timer.isActive()

            bar.set_session_busy(remote.key, True)
            frame = _image(tabs)
            assert frame not in (offline, online)
            assert "Reconnecting" in tabs.tabToolTip(0)
            qtbot.waitUntil(lambda initial=frame: _image(tabs) != initial)
            bar.set_session_busy(remote.key, False)
            assert _image(tabs) == offline
            assert not bar._spin_timer.isActive()
            bar.set_session_offline(remote.key, False)
            assert _image(tabs) == online and vm.active_tab is active
            assert tabs.tabToolTip(0) == "SSH config · build:~/repo"
            assert tabs.accessibleTabName(0) == remote.label
    finally:
        apply_theme(qapp, previous)
        qapp.setPalette(palette)
        qapp.setStyleSheet(sheet)


def test_offline_status_survives_drag_relayout_theme_change_and_branch_refresh(qapp, ssh_bar):
    vm, bar = ssh_bar
    remote, active = vm.entries
    tabs = bar._tab_bar
    bar.set_session_offline(remote.key, True)
    tabs.moveTab(0, 1)
    bar.set_tab_layout("stacked")
    branches = BranchPanelViewModel(bar)
    branches._current_branch_name = "feature/<img>&more"
    bar.bind_branches(remote, branches)
    assert tabs.currentIndex() == 0 and vm.active_tab is active
    label = tabs.tabButton(1, QTabBar.ButtonPosition.LeftSide)
    assert label.offline and label.stacked
    assert "feature/&lt;img&gt;&amp;more · Offline" in tabs.tabToolTip(1)
    previous, sheet, palette = current_theme(), qapp.styleSheet(), qapp.palette()
    try:
        before = _image(tabs, 1)
        apply_theme(qapp, DARK_THEME if previous.name == "light" else LIGHT_THEME)
        assert _image(tabs, 1) == globe_icon(offline=True).pixmap(16, 16).toImage()
        assert _image(tabs, 1) != before and not _image(tabs).allGray()
    finally:
        apply_theme(qapp, previous)
        qapp.setPalette(palette)
        qapp.setStyleSheet(sheet)
    bar.resize(340, bar.height())
    assert tabs.isTabVisible(0) and not tabs.isTabVisible(1)
    bar._more_btn.click()
    menu = bar.findChild(QMenu)
    assert len(menu.actions()) == 1
    assert menu.actions()[0].text().endswith("&&more · Offline")
    menu.actions()[0].trigger()
    menu.close()
    assert vm.active_tab is remote and tabs.isTabVisible(1)


@pytest.mark.parametrize("block", ["busy", "clone", "locked"])
def test_reconnect_rechecks_session_after_menu_opens(ssh_bar, block):
    vm, bar = ssh_bar
    remote, active = vm.entries
    attempts = []
    bar.reconnect_requested.connect(attempts.append)
    stale = _menu(bar)["Reconnect"]
    assert stale.isEnabled()
    if block == "busy":
        bar.set_session_busy(remote.key, True)
    elif block == "clone":
        bar.set_clone_busy(True, remote.key)
    else:
        vm.set_locked(True)
    assert not _menu(bar)["Reconnect"].isEnabled()
    stale.trigger()
    assert attempts == []
    vm.set_locked(False)
    bar.set_clone_busy(False)
    bar.set_session_busy(remote.key, False)
    _menu(bar)["Reconnect"].trigger()
    assert attempts == [remote.key] and vm.active_tab is active


def test_reconnect_and_copy_target_clicked_ssh_tab_until_it_closes(ssh_bar, tmp_path):
    vm, bar = ssh_bar
    vm.add_remote_tab(SshTarget("::1", "dev", 2222, "private/key"), "~/R&D/данные")
    remote = vm.active_tab
    vm.add_tab(str(tmp_path))
    local = vm.active_tab
    bar.set_session_offline(local.key, True)
    assert not bar.session_offline(local.key)
    bar.set_session_offline(remote.key, True)
    attempts, copied = [], []
    bar.reconnect_requested.connect(attempts.append)
    bar.copy_path_requested.connect(copied.append)
    actions = _menu(bar, 2)
    bar._tab_bar.moveTab(2, 0)
    actions["Copy SSH path"].trigger()
    actions["Reconnect"].trigger()
    assert copied == ["dev@[::1]:2222:~/R&D/данные"]
    assert attempts == [remote.key] and vm.active_tab is local
    vm.remove_tab(0)
    assert not bar.session_offline(remote.key)
    bar.set_session_offline(remote.key, True)  # Delayed failure from the closed page.
    vm.add_remote_tab(remote.target, remote.path)
    assert not bar.session_offline(remote.key)
    assert vm.active_tab.key == remote.key and vm.active_tab is not remote
    actions["Reconnect"].trigger()
    actions["Copy SSH path"].trigger()
    assert attempts == [remote.key] and len(copied) == 1


def test_dormant_ssh_tab_stays_unselected_when_requesting_reconnect(ssh_bar):
    vm, bar = ssh_bar
    vm.set_active_tab(-1)
    attempts = []
    bar.reconnect_requested.connect(attempts.append)
    _menu(bar)["Reconnect"].trigger()
    assert attempts == [vm.entries[0].key]
    assert vm.active_index == bar._tab_bar.currentIndex() == -1
