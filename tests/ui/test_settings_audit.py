"""Settings audit regressions at the window and repository-switch boundaries."""

from unittest.mock import Mock

import pygit2
import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QKeySequence, QPalette
from PySide6.QtWidgets import QApplication, QColorDialog, QMessageBox
from src.ui.dialogs.interactive_rebase_dialog import InteractiveRebaseDialog
from src.ui.dialogs.settings_dialog import SettingsDialog
from src.ui.main_window import MainWindow
from src.utils.config import (
    load_config,
    load_graph_column_widths,
    save_config,
)
from src.utils.theme import DARK_THEME, LIGHT_THEME, apply_theme, current_theme, theme_from_config
from src.viewmodels.graph_viewmodel import WIP_SHA


@pytest.fixture
def window_factory(qtbot, monkeypatch):
    # Exercise real repository switching and signals; leave unrelated shell and
    # background history loading out of these layout persistence scenarios.
    monkeypatch.setattr("src.ui.widgets.terminal_widget.TerminalWidget.set_repo_path", Mock())
    monkeypatch.setattr("src.viewmodels.main_viewmodel.MainViewModel.load_repository_data", Mock())

    def make(config_path):
        window = MainWindow(config_path=config_path)
        qtbot.addWidget(window)
        window.show()
        qtbot.waitUntil(window.isVisible)
        # Process the constructor's deferred restore before any simulated input.
        QApplication.processEvents()
        return window

    return make


def test_graph_widths_follow_tabs_and_survive_restart(window_factory, tmp_path):
    paths = [(tmp_path / name).as_posix() for name in ("first", "second", "third")]
    for path in paths:
        pygit2.init_repository(path, initial_head="main")
    config_path = tmp_path / "config.json"
    save_config(config_path, {
        "recent_repos": paths,
        "active_repo": paths[0],
        "graph_configs": {
            paths[0]: [260, 140, 100], paths[1]: [320, 180, 100],
            paths[2]: [180, 320, 100],  # The old automatic widths.
        },
    })
    window = window_factory(config_path)
    graph = window._graph_table
    tabs = window.repo_tabs_view_model()
    assert graph.divider_positions() == [260, 400]
    graph.set_divider_positions([280, 440])
    tabs.set_active_tab(1)
    second = window._graph_table
    assert second is not graph and second.divider_positions() == [320, 500]
    second.set_divider_positions([340, 540])
    tabs.set_active_tab(2)
    assert window._graph_table.divider_positions() == [160, 248]
    tabs.set_active_tab(0)
    assert window._graph_table is graph and graph.divider_positions() == [280, 440]
    # An unrelated on-disk change must survive the layout save.
    latest = load_config(config_path)
    latest["author_name"] = "Changed while window was open"
    latest["splitter_sizes"]["future_panel"] = [100, 200]
    save_config(config_path, latest)
    assert window.close()
    saved = load_config(config_path)
    assert load_graph_column_widths(saved, paths[0]) == [280, 160, 100]
    assert load_graph_column_widths(saved, paths[1]) == [340, 200, 100]
    assert saved["author_name"] == "Changed while window was open"
    assert saved["splitter_sizes"]["future_panel"] == [100, 200]

    reopened = window_factory(config_path)
    assert reopened._graph_table.divider_positions() == [280, 440]
    reopened.repo_tabs_view_model().set_active_tab(1)
    assert reopened._graph_table.divider_positions() == [340, 540]
    reopened.close()


def test_failed_repository_switch_does_not_relabel_layout(window_factory, tmp_path):
    first = (tmp_path / "first").as_posix()
    missing = (tmp_path / "missing").as_posix()
    pygit2.init_repository(first, initial_head="main")
    config_path = tmp_path / "config.json"
    save_config(config_path, {
        "recent_repos": [first, missing], "active_repo": first,
        "graph_configs": {first: [260, 140, 100], missing: [320, 180, 100]},
    })
    window = window_factory(config_path)
    window._graph_table.set_divider_positions([280, 440])
    window.repo_tabs_view_model().set_active_tab(1)
    assert window._graph_table.divider_positions() == [280, 440]
    window.close()
    saved = load_config(config_path)
    assert load_graph_column_widths(saved, first) == [280, 160, 100]
    assert load_graph_column_widths(saved, missing) == [320, 180, 100]


@pytest.mark.parametrize("discard", [False, True])
def test_save_failure_has_explicit_close_outcome(
    window_factory, tmp_path, monkeypatch, discard,
):
    config_path = tmp_path / "config.json"
    save_config(config_path, {"author_name": "Original"})
    window = window_factory(config_path)
    terminal_close = Mock(return_value=True)
    monkeypatch.setattr(window._terminal, "close", terminal_close)
    warning = Mock(return_value=(
        QMessageBox.StandardButton.Discard if discard else QMessageBox.StandardButton.Cancel
    ))
    with monkeypatch.context() as context:
        context.setattr("src.ui.main_window.save_config", Mock(side_effect=PermissionError("disk")))
        context.setattr(QMessageBox, "warning", warning)
        assert window.close() is discard
    assert warning.call_count == 1
    assert terminal_close.called is discard
    assert window.isVisible() is not discard
    assert load_config(config_path)["author_name"] == "Original"
    if not discard:
        # Retrying after the write error is resolved closes normally.
        assert window.close()
        assert terminal_close.called


def test_malformed_fields_do_not_break_window_or_settings(window_factory, qtbot, tmp_path):
    config_path = tmp_path / "config.json"
    save_config(config_path, {
        "author_name": 123, "author_email": [], "use_default_git_credentials": {},
        "ssh_private_key": 1, "ssh_public_key": {}, "hotkeys": {"undo": []},
        "diff_view_mode": [], "recent_repos": [123, None, "bad\0path"],
        "active_repo": [], "graph_configs": [], "auto_fetch_interval_ms": 2**40,
        "window_size": [2**40, 800], "ai": [],
    })
    window = window_factory(config_path)
    assert window.repo_tabs_view_model().save_to_state()["paths"] == []
    dialog = SettingsDialog(str(config_path), window)
    qtbot.addWidget(dialog)
    assert dialog._author_name_edit.text() == ""
    assert dialog._author_email_edit.text() == ""
    dialog._author_name_edit.setText("Fixed Name")
    dialog._on_accept()
    window.close()
    assert load_config(config_path)["author_name"] == "Fixed Name"


@pytest.fixture
def restore_interface(qapp):
    theme, palette, style = current_theme(), qapp.palette(), qapp.styleSheet()
    apply_theme(qapp, DARK_THEME)
    yield
    apply_theme(qapp, theme)
    qapp.setStyleSheet(style)
    qapp.setPalette(palette)


def test_entry_point_applies_preferences_before_window(
    qapp, tmp_path, monkeypatch, restore_interface,
):
    from src import main

    path = tmp_path / "config.json"
    save_config(path, {"theme": "light", "graph_font_size": 16})
    expected = theme_from_config(load_config(path))
    window = Mock()

    def create_window(config_path):
        assert path == config_path
        assert current_theme() == expected
        assert expected.bg in qapp.styleSheet()
        return window

    monkeypatch.setattr(main, "default_config_path", lambda: path)
    monkeypatch.setattr(main, "QApplication", lambda _: qapp)
    monkeypatch.setattr(main, "MainWindow", create_window)
    monkeypatch.setattr(qapp, "exec", lambda: 0)
    assert main.main() == 0
    window.show.assert_called_once_with()


def test_interface_settings_apply_to_open_window_and_survive_restart(
    window_factory, qtbot, tmp_path, monkeypatch, restore_interface,
):
    path = tmp_path / "config.json"
    repo = (tmp_path / "repo").as_posix()
    pygit2.init_repository(repo, initial_head="main")
    save_config(path, {
        "future": [1], "hotkeys": {"extra": "F8"}, "recent_repos": [repo], "active_repo": repo,
    })
    window = window_factory(path)
    main = window.main_view_model()
    rebase = InteractiveRebaseDialog(main.interactive_rebase, window._config, window)
    window.active_page._interactive_rebase_dialog = rebase
    old_icon = window._search_icon.icon().cacheKey()
    monkeypatch.setattr(QColorDialog, "getColor", lambda *_: QColor("#694FA0"))

    def edit():
        dialog = QApplication.activeModalWidget()
        try:
            assert isinstance(dialog, SettingsDialog)
            appearance = dialog._appearance
            dialog._tabs.setCurrentWidget(appearance)
            assert appearance._fields["repo_tab_layout"].currentData() == "inline"
            for key, value in (
                ("theme", "light"), ("graph_font_size", 15), ("diff_font_size", 14),
                ("repo_tab_layout", "stacked"),
                ("diff_split", True), ("image_diff_mode", "swipe"),
            ):
                field = appearance._fields[key]
                field.setCurrentIndex(field.findData(value))
            assert appearance._tab_label.stacked
            assert not window._repo_bar._tab_bar.stacked
            appearance._swatches[1].click()
            dialog._tabs.setCurrentWidget(dialog._shortcuts)
            for key, sequence in (
                ("find_commits", "Alt+F3"), ("fetch", "Alt+F6"),
                ("save_file", "Ctrl+Alt+S"), ("rebase_earlier", "Alt+F5"),
                ("commit", "Ctrl+Alt+Return"),
            ):
                dialog._shortcuts._editors[key].setKeySequence(QKeySequence(sequence))
            assert current_theme() == DARK_THEME
            assert not main.diff_preferences.split
            dialog._on_accept()
        finally:
            if dialog.isVisible():
                dialog.reject()

    QTimer.singleShot(0, edit)
    window._action_settings.trigger()
    assert window._search_icon.icon().cacheKey() != old_icon
    assert rebase._movements["rebase_earlier"][1].key() == QKeySequence("Alt+F5")

    def check(view):
        assert current_theme().name == "light"
        assert view._repo_bar._tab_bar.stacked
        assert current_theme().branch_colors[1] == "#694FA0"
        assert view._graph_table.font().pointSize() == 15
        assert view._diff_view._editor.font().pointSize() == 14
        assert view.main_view_model().diff_preferences.split
        assert view.main_view_model().diff_preferences.image_mode == "swipe"
        assert view._action_find_commits.shortcut() == QKeySequence("Alt+F3")
        assert "Alt+F6" in view._action_fetch.toolTip()
        assert view._diff_view._save_shortcut.key() == QKeySequence("Ctrl+Alt+S")
        for panel in (view._right_panel._commit_input, view._remote_panel):
            assert panel._commit_shortcut.key() == QKeySequence("Ctrl+Alt+Return")
            assert panel._commit_shortcut.context() == Qt.ShortcutContext.WidgetWithChildrenShortcut

    check(window)
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow)
    assert window._action_find_commits.isEnabled()
    with qtbot.waitSignal(window._action_find_commits.triggered, timeout=1000):
        qtbot.keyClick(window, Qt.Key.Key_F3, Qt.KeyboardModifier.AltModifier)
    assert window.close()
    assert load_config(path)["future"] == [1]
    assert load_config(path)["hotkeys"]["extra"] == "F8"
    apply_theme(QApplication.instance(), DARK_THEME)
    reopened = window_factory(path)
    check(reopened)
    assert reopened.close()


def test_failed_settings_write_and_cancel_preserve_live_theme(
    window_factory, tmp_path, monkeypatch, restore_interface,
):
    path = tmp_path / "config.json"
    save_config(path, {"theme": "light"})
    window = window_factory(path)
    dialog = SettingsDialog(str(path), window)
    dialog.settings_saved.connect(window._apply_interface_settings)
    field = dialog._appearance._fields["theme"]
    field.setCurrentIndex(field.findData("dark"))
    layout = dialog._appearance._fields["repo_tab_layout"]
    layout.setCurrentIndex(layout.findData("stacked"))
    dialog._shortcuts._editors["undo"].setKeySequence(QKeySequence("Alt+F8"))
    warning = Mock()
    monkeypatch.setattr(QMessageBox, "warning", warning)
    monkeypatch.setattr("src.ui.dialogs.settings_dialog.save_config", Mock(side_effect=OSError()))
    dialog._on_accept()
    warning.assert_called_once()
    dialog.reject()
    assert current_theme().name == "light"
    assert not window._repo_bar._tab_bar.stacked
    assert window._action_undo.shortcut() == QKeySequence("Ctrl+Z")
    assert window.close()
    assert load_config(path)["theme"] == "light"


@pytest.mark.parametrize("first,second", [(DARK_THEME, LIGHT_THEME), (LIGHT_THEME, DARK_THEME)],
                         ids=["dark-start", "light-start"])
def test_window_palette_matches_painted_graph_and_wip_rows_on_start_and_toggle(
    qapp, qtbot, window_factory, committed_repo, tmp_path, restore_interface, first, second,
):
    # Direct window construction can start with native Qt colours and a
    # remembered theme, before anyone has actually installed the style.
    apply_theme(qapp, first)
    qapp.setStyleSheet("")
    native = qapp.palette()
    native.setColor(QPalette.ColorRole.Window, QColor(second.bg))
    qapp.setPalette(native)
    path = tmp_path / "theme.json"
    save_config(path, {"theme": first.name})
    window = window_factory(path)
    work = tmp_path / "repo" / "hello.txt"
    work.write_bytes(b"staged\n")
    committed_repo.stage_file(work.name)
    work.write_bytes(b"also unstaged\n")
    window.set_repository(committed_repo)
    vm = window.main_view_model()
    vm.stop_worktree_refresh()
    vm.set_selected_commit(WIP_SHA)
    cp = window._right_panel._commit_input
    qtbot.waitUntil(lambda: cp.isVisible() and cp._staged_list.count() == 1)
    cp._summary.setText("Check theme colours")

    def pixel(widget, x, y):
        image = widget.grab().toImage()
        scale = image.devicePixelRatio()
        return image.pixelColor(round(x * scale), round(y * scale))

    def check(theme):
        qapp.processEvents()
        assert qapp.palette().color(QPalette.ColorRole.Window) == QColor(theme.bg)
        assert qapp.styleSheet()
        graph = window._graph_table
        x = graph.width() - 45
        assert pixel(graph, x, 4) == QColor(theme.graph_header)
        assert pixel(graph, x, graph._body_bottom - 5) == QColor(theme.bg)
        assert pixel(graph, 4, graph.height() - 8) == QColor(theme.bg_panel)
        for view in (cp._staged_list, cp._unstaged_list):
            assert view.count() == 1
            row = view.visualRect(view.model().index(0, 0))
            assert pixel(view.viewport(), row.center().x(), row.center().y()) == QColor(theme.bg)
        for button in (cp._stage_all_button, cp._unstage_all_button):
            assert button.isEnabled()
            assert button.palette().buttonText().color() == QColor(theme.link)
        assert cp._commit_button.isEnabled()
        commit = cp._commit_button
        assert pixel(commit, 5, commit.height() // 2) == QColor(theme.commit_bg)
        assert cp._discard_action.isEnabled()
        icon = cp._discard_action.icon().pixmap(14, 14).toImage()
        assert icon.pixelColor(icon.width() // 2, 2) == QColor(theme.discard.text)

    check(first)
    for theme in (second, first):
        dialog = SettingsDialog(str(path), window)
        dialog.settings_saved.connect(window._apply_interface_settings)
        field = dialog._appearance._fields["theme"]
        field.setCurrentIndex(field.findData(theme.name))
        dialog._on_accept()
        check(theme)
    window.close()
