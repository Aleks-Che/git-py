"""Passive SSH tab metadata, live themes, close actions and clone progress."""

from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QTabBar
from src.core.remote.target import SshTarget
from src.ui.widgets.repo_bar_widget import RepoBarWidget, globe_icon
from src.utils.theme import DARK_THEME, LIGHT_THEME, apply_theme, current_theme
from src.viewmodels.repo_tabs_viewmodel import RepoTabViewModel


def _show_bar(qtbot, vm):
    bar = RepoBarWidget(vm)
    qtbot.addWidget(bar)
    bar.resize(740, 32)
    bar.show()
    return bar


def _image(icon: QIcon):
    assert not icon.isNull()
    return icon.pixmap(16, 16).toImage()


def test_ssh_tab_globe_label_and_metadata_follow_theme(qtbot, qapp, tmp_path):
    theme, palette, stylesheet = current_theme(), qapp.palette(), qapp.styleSheet()
    try:
        apply_theme(qapp, DARK_THEME)
        vm = RepoTabViewModel()
        vm.add_tab(str(tmp_path))
        bar = _show_bar(qtbot, vm)
        tabs = bar._tab_bar
        target = SshTarget(host="box.test", user="dev", identity_file="private/key")
        vm.add_remote_tab(target, "/srv/Проект с пробелами")
        assert tabs.currentIndex() == 1
        assert tabs.tabData(0) == tmp_path.resolve().as_posix()
        assert tabs.tabIcon(0).isNull()
        remote = tabs.tabData(1)
        assert remote == vm.active_tab
        assert remote.target.identity_file == ""
        assert tabs.tabText(1) == "dev@box.test:/srv/Проект с пробелами"
        assert tabs.tabToolTip(1) == f"SSH · {remote.label}"
        dark = _image(tabs.tabIcon(1))
        assert dark == _image(globe_icon())
        assert globe_icon().pixmap(40, 40).width() >= 40
        apply_theme(qapp, LIGHT_THEME)
        light = _image(tabs.tabIcon(1))
        assert light == _image(globe_icon())
        assert light != dark
        assert tabs.tabIcon(0).isNull()
        assert vm.active_tab == remote
    finally:
        apply_theme(qapp, theme)
        qapp.setPalette(palette)
        qapp.setStyleSheet(stylesheet)


def test_ssh_alias_with_long_path_keeps_full_safe_tooltip_and_close_button(qtbot):
    vm = RepoTabViewModel()
    path = "~/R&D/" + "folder/" * 30 + "<img src='x'>"
    vm.add_remote_tab(SshTarget(host="shared", from_config=True), path)
    bar = _show_bar(qtbot, vm)
    tabs = bar._tab_bar
    assert tabs.tabData(0).path == path
    assert tabs.tabText(0) == f"shared:{path}".replace("&", "&&")
    assert "SSH config" in tabs.tabToolTip(0)
    assert "&lt;img" in tabs.tabToolTip(0)
    assert "<img" not in tabs.tabToolTip(0)
    assert tabs.tabRect(0).width() <= 320
    assert tabs.tabRect(0).contains(
        tabs.tabButton(0, QTabBar.ButtonPosition.RightSide).geometry().center()
    )


def test_remote_context_excludes_local_paths_and_tracks_clicked_tab(qtbot, tmp_path):
    vm = RepoTabViewModel()
    vm.add_tab(str(tmp_path))
    vm.add_remote_tab(SshTarget(host="ssh"), "/srv/a")
    vm.add_tab(str(tmp_path / "other"))
    bar = _show_bar(qtbot, vm)
    tabs = bar._tab_bar
    actions = bar._build_tab_context_menu_actions(1, tabs.tabData(1), vm.count)
    assert [a.text() for a in actions] == [
        "Close repo tab", "Close other tabs", "Close tabs to the right",
    ]
    assert all(a.isEnabled() for a in actions)
    tabs.moveTab(1, 0)
    assert tabs.tabData(0) == vm.entries[0]
    actions[0].trigger()
    assert vm.count == tabs.count() == 2
    assert [tabs.tabData(i) for i in range(2)] == vm.tabs
    actions[1].trigger()  # The entry from this menu no longer exists.
    assert vm.count == 2


def test_drag_and_close_ssh_tab_keeps_selection_in_sync(qtbot, tmp_path):
    vm = RepoTabViewModel()
    vm.add_tab(str(tmp_path))
    vm.add_remote_tab(SshTarget(host="build"), "~/repo")
    vm.add_remote_tab(SshTarget(host="staging"), "~/repo")
    first, build, staging = vm.entries
    bar = _show_bar(qtbot, vm)
    tabs = bar._tab_bar
    tabs.moveTab(2, 0)
    assert vm.active_tab == staging
    assert vm.active_index == tabs.currentIndex() == 0
    assert [tabs.tabData(i) for i in range(3)] == [staging, first.path, build]
    qtbot.mouseClick(tabs, Qt.MouseButton.LeftButton, pos=tabs.tabRect(2).center())
    assert vm.active_tab == build
    assert vm.active_path is None
    qtbot.mouseClick(tabs.tabButton(0, QTabBar.ButtonPosition.RightSide), Qt.MouseButton.LeftButton)
    assert vm.active_tab == build
    assert vm.active_index == tabs.currentIndex() == 1
    vm.remove_tab(1)
    assert vm.active_path == first.path


def test_clone_spinner_follows_source_and_falls_back_to_plus(qtbot, tmp_path):
    vm = RepoTabViewModel()
    vm.add_tab(str(tmp_path))
    vm.add_remote_tab(SshTarget(host="dev"), "/repo")
    bar = _show_bar(qtbot, vm)
    tabs = bar._tab_bar
    source = vm.active_tab.key
    globe = _image(tabs.tabIcon(1))
    bar.set_clone_busy(True, source)
    first_frame = _image(tabs.tabIcon(1))
    assert first_frame != globe
    qtbot.waitUntil(lambda: _image(tabs.tabIcon(1)) != first_frame)
    tabs.setCurrentIndex(0)
    tabs.moveTab(1, 0)
    assert vm.active_path == tmp_path.resolve().as_posix()
    assert _image(tabs.tabIcon(0)) != globe
    assert tabs.tabIcon(1).isNull()
    bar.set_clone_busy(False, source)
    assert _image(tabs.tabIcon(0)) == globe
    bar.set_clone_busy(True, vm.active_tab.key)
    assert not tabs.tabIcon(1).isNull()
    vm.remove_tab(1)
    assert not bar._add_btn.icon().isNull()
    assert _image(tabs.tabIcon(0)) == globe
    bar.set_clone_busy(False)
    assert bar._add_btn.icon().isNull()
    assert bar._add_btn.text() == "+"
    vm.clear()
    bar.set_clone_busy(True)
    assert not bar._add_btn.icon().isNull()
    bar.set_clone_busy(False)
    assert not bar._spin_timer.isActive()


def test_locked_tabs_resist_late_selection_drag_and_close_actions(qtbot, tmp_path):
    vm = RepoTabViewModel()
    vm.add_tab(str(tmp_path))
    vm.add_remote_tab(SshTarget(host="dev"), "/repo")
    local, remote = vm.entries
    bar = _show_bar(qtbot, vm)
    tabs = bar._tab_bar
    actions = bar._build_tab_context_menu_actions(1, remote, 2)
    vm.set_locked(True)
    bar.setDisabled(True)
    actions[0].trigger()
    tabs.setCurrentIndex(0)
    tabs.moveTab(1, 0)
    assert tabs.currentIndex() == vm.active_index == 1
    assert tabs.tabData(0) == local.path
    assert tabs.tabData(1) == remote
    assert vm.entries == (local, remote)
    bar.setEnabled(True)
    vm.set_locked(False)
    tabs.moveTab(1, 0)
    assert tabs.tabData(0) == vm.entries[0] == remote
    assert tabs.currentIndex() == vm.active_index == 0
