"""Final SSH audit: visible controls, navigation, and exact file/commit targets."""
from __future__ import annotations

import threading

import pytest
from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtWidgets import QApplication, QInputDialog, QMenu
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport
from src.ui.main_window import MainWindow
from src.ui.widgets.file_list_model import FileChangeRole
from src.utils.config import load_config, load_ssh_graph_dividers, save_config


@pytest.fixture
def open_ssh(qtbot, tmp_path, monkeypatch):
    def open_window(root, *, limit=500, theme="light"):
        monkeypatch.setattr(
            "src.viewmodels.remote_repository_viewmodel.SshTransport",
            lambda *a, **k: LocalTransport(root),
        )
        config = tmp_path / "options.json"
        save_config(config, {
            "graph_history_limit": limit, "theme": theme, "auto_fetch_enabled": False,
            "author_name": "Reviewer", "author_email": "review@example.org",
        })
        window = MainWindow(config)
        qtbot.addWidget(window)
        window.show()
        qtbot.waitExposed(window)
        window.repo_tabs_view_model().add_remote_tab(SshTarget("example.invalid"), "~/repo")
        panel = window._remote_panel
        vm = window.main_view_model().remote

        def wait():
            qtbot.waitUntil(lambda: not vm.busy and not panel._search.busy, timeout=30000)
            assert not panel._notice.isVisible(), panel._notice.text()

        wait()
        assert vm.snapshot
        window.resize(880, 660)
        return window, vm, panel, wait

    return open_window


def test_search_entire_message_paging_author_and_reverse_navigation(
    qtbot, open_ssh, interactive_history,
):
    root, git = interactive_history
    git("commit", "--allow-empty", "-m", "<b>Subject</b>", "-m", "Only the body has Needle")
    window, vm, panel, wait = open_ssh(root, limit=2)
    search = panel._search_bar
    window._action_find_commits.trigger()
    qtbot.waitUntil(search.hasFocus)

    def enter(text):
        search.setText(text)
        qtbot.keyClick(search, Qt.Key.Key_Return)
        wait()

    enter("NEEDLE")
    assert vm.commit.sha == git("rev-parse", "HEAD")
    details = panel._details.toPlainText()
    assert "<b>Subject</b>" in details and "UTC" in details and "Parent:" in details
    assert "No file changes" in panel._files.topLevelItem(0).text(0)
    enter("test@EXAMPLE.com")
    assert panel._search.position == 1 and len(panel._search.matches) == 2
    qtbot.keyClick(search, Qt.Key.Key_Return)
    wait()
    assert vm.commit.sha == git("rev-parse", "HEAD~1")
    qtbot.keyClick(search, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    wait()
    assert vm.commit.sha == git("rev-parse", "HEAD")
    enter("initial")
    assert search._more.isVisible() and not panel._search.matches
    search._more.click()
    wait()
    assert search._more.isVisible() and not panel._search.matches
    search._more.click()
    wait()
    first = git("rev-parse", "HEAD~4")
    assert panel._graph.selected_shas() == [first] and vm.commit.sha == first
    assert search._counter.text() == "1 of 1" and not search._more.isVisible()
    enter(git("rev-parse", "HEAD~2")[:10])
    assert vm.commit.sha == git("rev-parse", "HEAD~2")
    qtbot.keyClick(search, Qt.Key.Key_Escape)
    assert not panel._search.matches and not search.text()


def test_superseded_search_does_not_change_selection_or_reopen_preview(
    qtbot, open_ssh, interactive_history, monkeypatch,
):
    from src.viewmodels import remote_search

    root, git = interactive_history
    _, vm, panel, wait = open_ssh(root)
    started, release = threading.Event(), threading.Event()
    real = remote_search._matches

    def slow(snapshot, text):
        if text == "initial":
            started.set()
            assert release.wait(25)
        return real(snapshot, text)

    monkeypatch.setattr(remote_search, "_matches", slow)
    try:
        panel._search.search("initial")
        qtbot.waitUntil(started.is_set)
        panel._search.search("modify two")
        wait()
        assert vm.commit.sha == git("rev-parse", "HEAD")
        vm.open_file("two")
        wait()
        assert vm.preview.path == "two"
    finally:
        release.set()
    qtbot.waitUntil(lambda: not panel._search._worker.has_workers)
    assert panel._search.matches == [git("rev-parse", "HEAD")]
    assert vm.preview.path == "two" and vm.commit.sha == git("rev-parse", "HEAD")


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_row_actions_are_scoped_and_colors_and_group_state_survive_refresh(
    qtbot, open_ssh, interactive_history, theme,
):
    root, git = interactive_history
    (root / "one").write_bytes(b"edited\n")
    (root / "extra").write_bytes(b"new\n")
    window, vm, panel, wait = open_ssh(root, theme=theme)
    assert window.width() == 880
    assert panel._search_bar.isVisible() and panel._stage_all.property("role") == "stage"
    assert panel._discard.property("role") == "discard"
    tree = panel._files
    refs = panel._refs
    assert not refs.topLevelItem(0).icon(0).isNull()
    refs.topLevelItem(0).setExpanded(False)
    group = tree.topLevelItem(0)
    assert not group.icon(0).isNull() and group.childCount() == 2

    def button_at(item):
        tree.scrollToItem(item)
        rect = tree.visualItemRect(item)
        return QPoint(rect.right() - 13, rect.center().y())

    def stage(item):
        pos = button_at(item)
        qtbot.mouseMove(tree.viewport(), pos=pos)
        qtbot.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=pos)
        wait()
        assert vm.preview is None

    tracked = next(group.child(i) for i in range(2)
                   if group.child(i).data(0, FileChangeRole).path == "one")
    pos = button_at(tracked)
    qtbot.mousePress(tree.viewport(), Qt.MouseButton.LeftButton, pos=pos)
    qtbot.mouseRelease(tree.viewport(), Qt.MouseButton.LeftButton, pos=pos - QPoint(50, 0))
    assert not vm.busy and not git("diff", "--cached", "--name-only")
    stage(tracked)
    assert git("diff", "--cached", "--name-only") == "one"
    assert not refs.topLevelItem(0).isExpanded()
    stage(tree.topLevelItem(1).child(0))
    assert not git("diff", "--cached", "--name-only")
    assert not refs.topLevelItem(0).isExpanded()
    assert (root / "extra").read_bytes() == b"new\n"


def test_graph_menu_creates_branch_at_clicked_row_without_reusing_other_selection(
    qtbot, open_ssh, interactive_history, monkeypatch,
):
    root, git = interactive_history
    _, vm, panel, wait = open_ssh(root)
    head = git("rev-parse", "HEAD")
    target = git("rev-parse", "HEAD~2")
    vm.graph.select_commit(head)
    wait()
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **kw: ("from-menu", True))
    graph = panel._graph
    y = graph._cfg.header_height + 5 * graph._cfg.row_height // 2

    def choose():
        menu = QApplication.activePopupWidget()
        assert isinstance(menu, QMenu)
        try:
            actions = {a.text(): a for a in menu.actions()}
            assert "Copy commit SHA" in actions and "Cherry-pick…" in actions
            rect = menu.actionGeometry(actions["Create branch here…"])
            qtbot.mouseClick(menu, Qt.MouseButton.LeftButton, pos=rect.center())
        finally:
            menu.close()

    QTimer.singleShot(30, panel, choose)
    graph._on_context_menu(QPoint(graph.width() - 40, y))
    wait()
    assert git("rev-parse", "refs/heads/from-menu") == target
    assert git("rev-parse", "HEAD") == head


    graph.grab()
    chip = graph._branch_chip_rects[(target, "from-menu")]
    pos = chip["rect"].center() - QPoint(graph._h_scrolls[0], 0)
    assert graph._branch_chip_at(pos.x(), pos.y()) is chip

    def choose_checkout():
        menu = QApplication.activePopupWidget()
        assert isinstance(menu, QMenu)
        try:
            actions = {a.text(): a for a in menu.actions()}
            assert "Copy branch name" in actions
            rect = menu.actionGeometry(actions["Check out branch"])
            qtbot.mouseClick(menu, Qt.MouseButton.LeftButton, pos=rect.center())
        finally:
            menu.close()

    QTimer.singleShot(30, panel, choose_checkout)
    graph._on_context_menu(pos)
    wait()
    assert git("branch", "--show-current") == "from-menu"
    assert git("rev-parse", "HEAD") == target


def test_restore_remote_columns_by_literal_tab_key_and_honor_split_diff(
    qtbot, tmp_path, interactive_history, monkeypatch,
):
    root, _ = interactive_history
    config = tmp_path / "layout.json"
    save_config(config, {"diff_split": True, "auto_fetch_enabled": False})
    requests = []

    def transport(target, path, **kwargs):
        requests.append(path)
        return LocalTransport(root)

    monkeypatch.setattr("src.viewmodels.remote_repository_viewmodel.SshTransport", transport)

    def launch():
        win = MainWindow(config)
        qtbot.addWidget(win)
        win.show()
        qtbot.waitExposed(win)
        return win

    def ready():
        qtbot.waitUntil(lambda: window.main_view_model().remote.snapshot is not None, timeout=30000)
        assert window._remote_panel._diff.split_enabled()
        return window._remote_panel._graph

    window = launch()
    tabs = window.repo_tabs_view_model()
    target = SshTarget("example.invalid")
    tabs.add_remote_tab(target, "~/Repo")
    ready().set_divider_positions([174, 344])
    tabs.add_remote_tab(target, "~/repo")
    ready().set_divider_positions([228, 400])
    first, second = tabs.entries
    assert window.close()
    saved = load_config(config)
    assert load_ssh_graph_dividers(saved, first.key) == [174, 344]
    assert load_ssh_graph_dividers(saved, second.key) == [228, 400]
    assert not saved.get("graph_configs")
    requests.clear()
    window = launch()
    assert ready().divider_positions() == [228, 400]
    assert requests == ["~/repo"]
    tabs = window.repo_tabs_view_model()
    tabs.set_active_tab(0)
    assert ready().divider_positions() == [174, 344]
    tabs.remove_tab(1)
    assert window.close()
    assert list(load_config(config)["ssh_graph_dividers"]) == [first.key]
