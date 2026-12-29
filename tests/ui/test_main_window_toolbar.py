"""Tests for the Remote toolbar Push / Pull / Fetch buttons on :class:`MainWindow`.

Exercises the actions through the public :class:`MainViewModel` surface
(``fetch_changes`` / ``pull_changes`` / ``push_changes``) so the test
does not need to trigger the actual :class:`QAction` objects. The
actions' enabled state is what we are most interested in: it must
track the bound repository (no repo → disabled) and the busy state
(async op in flight → disabled).
"""
from __future__ import annotations

import time

import pygit2
import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent, QKeySequence
from PySide6.QtWidgets import QApplication, QMessageBox
from src import __version__
from src.core.repository import RepositoryManager
from src.ui.dialogs.command_palette_dialog import CommandPaletteDialog
from src.ui.dialogs.open_or_clone_dialog import OpenOrCloneDialog
from src.ui.main_window import MainWindow


def _ensure_app() -> None:
    QApplication.instance() or QApplication([])


def _sig() -> pygit2.Signature:
    return pygit2.Signature("tester", "t@example.com", int(time.time()), 0)


# ----- enabled / disabled -------------------------------------------------


def test_remote_actions_disabled_without_repo(qtbot) -> None:
    _ensure_app()
    window = MainWindow()
    qtbot.addWidget(window)
    window.show()
    assert not window._action_fetch.isEnabled()  # noqa: SLF001
    assert not window._action_pull.isEnabled()  # noqa: SLF001
    assert not window._action_push.isEnabled()  # noqa: SLF001
    assert not window._action_manage_remotes.isEnabled()  # noqa: SLF001


def test_remote_actions_enabled_after_open(qtbot, committed_repo: RepositoryManager) -> None:
    _ensure_app()
    window = MainWindow()
    qtbot.addWidget(window)
    window.show()
    window.set_repository(committed_repo)
    assert window._action_fetch.isEnabled()  # noqa: SLF001
    assert window._action_pull.isEnabled()  # noqa: SLF001
    assert window._action_push.isEnabled()  # noqa: SLF001
    assert window._action_manage_remotes.isEnabled()  # noqa: SLF001
    window.close()


def test_remote_actions_disabled_after_close(qtbot, committed_repo: RepositoryManager) -> None:
    _ensure_app()
    window = MainWindow()
    qtbot.addWidget(window)
    window.show()
    window.set_repository(committed_repo)
    assert window._action_fetch.isEnabled()  # noqa: SLF001
    window.set_repository(None)
    assert not window._action_fetch.isEnabled()  # noqa: SLF001
    assert not window._action_pull.isEnabled()  # noqa: SLF001
    assert not window._action_push.isEnabled()  # noqa: SLF001


def test_remote_actions_disabled_while_busy(
    qtbot, committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    window = MainWindow()
    qtbot.addWidget(window)
    window.show()
    window.set_repository(committed_repo)
    # Simulate an in-flight async op.
    window._main_vm._is_busy = True  # noqa: SLF001
    window._update_repo_actions()  # noqa: SLF001
    assert not window._action_fetch.isEnabled()  # noqa: SLF001
    assert not window._action_pull.isEnabled()  # noqa: SLF001
    assert not window._action_push.isEnabled()  # noqa: SLF001


def test_remote_actions_reenabled_after_busy_clears(
    qtbot, committed_repo: RepositoryManager,
) -> None:
    _ensure_app()
    window = MainWindow()
    qtbot.addWidget(window)
    window.show()
    window.set_repository(committed_repo)
    window._main_vm._is_busy = True  # noqa: SLF001
    window._update_repo_actions()  # noqa: SLF001
    assert not window._action_fetch.isEnabled()  # noqa: SLF001
    window._main_vm._is_busy = False  # noqa: SLF001
    window._update_repo_actions()  # noqa: SLF001
    assert window._action_fetch.isEnabled()  # noqa: SLF001


# ----- toolbar wiring -----------------------------------------------------


def test_remote_toolbar_attached(qtbot) -> None:
    _ensure_app()
    window = MainWindow()
    qtbot.addWidget(window)
    assert hasattr(window, "_remote_toolbar")  # noqa: SLF001
    toolbar = window._remote_toolbar  # noqa: SLF001
    # The toolbar has the three remote actions.
    actions = [a.text() for a in toolbar.actions()]
    assert any("Fetch" in t for t in actions)
    assert any("Pull" in t for t in actions)
    assert any("Push" in t for t in actions)


# ----- menu / command palette wiring --------------------------------------


def test_menu_keeps_unique_commands_and_palette_keeps_all(qtbot, committed_repo, monkeypatch):
    window = MainWindow()
    qtbot.addWidget(window)
    window.show()
    window.set_repository(committed_repo)
    page = window.active_page
    # PySide ties the lifetime of menu() wrappers to the corresponding actions.
    headings = window.menuBar().actions()
    menus = {
        entry.text().replace("&", ""): entry.menu()
        for entry in headings if entry.isVisible()
    }
    assert list(menus) == ["File", "Repository", "View", "Help"]
    actions = [a for menu in menus.values() for a in menu.actions() if not a.isSeparator()]
    assert len(actions) == len(set(actions))
    assert [a.text().replace("&", "") for a in menus["File"].actions() if not a.isSeparator()] == [
        "Add Repository…", "Init New Repository…", "Settings…", "Exit",
    ]
    assert [a for a in menus["Repository"].actions() if not a.isSeparator()] == [
        page._action_compare_branches, page._action_amend, page._action_interactive_rebase,
        page._action_bisect, page._action_export_patch, page._action_apply_patch,
        page._action_apply_series, page._action_manage_remotes,
    ]
    elsewhere = {
        page._action_open, page._action_open_remote, page._action_clone, page._action_close,
        page._action_worktrees, page._action_submodules, page._action_reflog,
        page._action_find_commits, page._action_filter_history,
        *(button.defaultAction() for button in page._git_toolbar.buttons.values()),
    }
    assert elsewhere.isdisjoint(actions)
    assert "Open local" in window._repo_bar._add_btn.toolTip()
    palette = []

    def inspect_palette(dialog):
        palette.extend(action for action, _, _ in dialog._actions)
        return 0

    monkeypatch.setattr(CommandPaletteDialog, "exec", inspect_palette)
    page._action_palette.trigger()
    assert elsewhere.issubset(palette)
    assert page._action_view_bottom_panel in menus["View"].actions()
    assert page._action_view_bottom_panel in palette
    assert page._action_view_log in menus["View"].actions() and page._action_view_log in palette
    assert len(palette) == len(set(palette))


def test_bottom_panel_restores_log_height_and_terminal_draft(qtbot, qapp):
    window = MainWindow()
    qtbot.addWidget(window)
    window.resize(1150, 780)
    window.show()
    qtbot.waitExposed(window)
    page = window.active_page
    window._terminal.set_draft("git status")
    page._bottom_tabs.setCurrentWidget(page._log_widget)
    qapp.processEvents()  # Let the initial window and tab layouts settle before resizing.
    splitter = page._main_splitter
    splitter.setSizes([splitter.height() - 150, 150])
    top, bottom = splitter.sizes()
    toggle = page._action_view_bottom_panel
    assert toggle.isChecked() and bottom > 0
    toggle.trigger()
    qtbot.waitUntil(lambda: splitter.sizes()[0] > top)
    assert page._bottom_tabs.isHidden() and splitter.sizes()[1] == 0
    assert page._action_view_terminal.isChecked() and page._action_view_history.isChecked()
    page._main_vm.log_message.emit("logged while hidden")
    toggle.trigger()
    qtbot.waitUntil(lambda: splitter.sizes()[1] > 0)
    assert page._log_widget.isVisible()
    assert abs(splitter.sizes()[1] - bottom) <= 1
    assert "logged while hidden" in page._log_widget.toPlainText()
    assert window._terminal.draft() == "git status"

    splitter.moveSplitter(splitter.height(), 1)
    assert splitter.sizes()[1] == 0 and not toggle.isChecked()
    assert page._show_bottom_button.isVisible()
    qtbot.mouseClick(page._show_bottom_button, Qt.MouseButton.LeftButton)
    assert splitter.sizes()[1] > 0 and page._log_widget.isVisible()


def test_log_and_panel_buttons_keep_individual_tab_choices(qtbot):
    window = MainWindow()
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    page = window.active_page
    tabs = page._bottom_tabs
    tabs.setCurrentWidget(page._log_widget)
    page._action_view_log.trigger()
    assert not tabs.isTabVisible(tabs.indexOf(page._log_widget))
    assert not page._log_widget.isVisible() and tabs.isVisible()
    assert page._action_view_terminal.isChecked() and page._action_view_history.isChecked()

    for button in (page._hide_bottom_button, page._show_bottom_button):
        qtbot.waitUntil(button.isVisible)
        assert button.toolTip() and not button.icon().isNull()
        point = button.mapTo(window, button.rect().center())
        assert window.childAt(point) is button
        qtbot.mouseClick(window.windowHandle(), Qt.MouseButton.LeftButton, pos=point)
        assert button.isVisible() is False
        assert not page._action_view_log.isChecked()
    assert tabs.isVisible() and not tabs.isTabVisible(tabs.indexOf(page._log_widget))

    page._action_view_terminal.trigger()
    page._action_view_history.trigger()
    assert not tabs.isVisible() and not page._action_view_bottom_panel.isChecked()
    page._action_view_log.trigger()
    assert page._log_widget.isVisible() and page._action_view_bottom_panel.isChecked()
    assert not page._action_view_terminal.isChecked() and not page._action_view_history.isChecked()


def test_add_repo_menu_and_plus_use_same_chooser(qtbot, monkeypatch):
    window = MainWindow()
    qtbot.addWidget(window)
    window.show()
    calls = []
    monkeypatch.setattr(OpenOrCloneDialog, "choice", lambda dialog: calls.append(dialog.parent()))
    headings = window.menuBar().actions()
    action = headings[0].menu().actions()[0]
    assert action is window._action_add_repo
    assert not action.icon().isNull()
    action.trigger()
    window._repo_bar._add_btn.click()
    assert calls == [window, window]
    assert window.repo_tabs_view_model().count == 0


def test_about_links_to_github_owner_and_repository(qtbot, monkeypatch):
    window = MainWindow()
    qtbot.addWidget(window)
    messages = []
    monkeypatch.setattr(QMessageBox, "about", lambda parent, title, text: messages.append(text))
    headings = window.menuBar().actions()
    help_menu = next(a.menu() for a in headings if a.text() == "&Help")
    help_menu.actions()[0].trigger()
    (text,) = messages
    assert f"git-py {__version__}" in text
    assert "gitkraken" not in text.lower()
    assert '<a href="https://github.com/Aleks-Che">Aleks-Che</a>' in text
    assert 'href="https://github.com/Aleks-Che/git-py"' in text


@pytest.mark.parametrize(
    "binding", [None, "", Qt.Key.Key_Exit, "Ctrl+Q"],
    ids=["native", "unbound", "exit-key", "shortcut"],
)
def test_native_quit_still_closes_window_without_a_second_exit_label(qtbot, monkeypatch, binding):
    from src.ui.widgets import repository_page

    quit_key = QKeySequence(QKeySequence.StandardKey.Quit if binding is None else binding)
    if binding is not None:
        # Exercise platforms without a Quit binding as well as dedicated Exit
        # keys and regular shortcuts. All other shortcuts keep their Qt values.
        class PlatformSequence(QKeySequence):
            def __init__(self, value):
                super().__init__(quit_key if value == QKeySequence.StandardKey.Quit else value)

        monkeypatch.setattr(repository_page, "QKeySequence", PlatformSequence)

    window = MainWindow()
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow)
    headings = window.menuBar().actions()
    exit_action = headings[0].menu().actions()[-1]
    assert exit_action.text().replace("&", "") == "Exit"
    dedicated = quit_key == QKeySequence(Qt.Key.Key_Exit)
    assert exit_action.shortcut() == (QKeySequence() if dedicated else quit_key)
    if quit_key.isEmpty():
        # Offscreen Qt on Linux can provide no native shortcut at all.
        exit_action.trigger()
    else:
        key = quit_key[0]
        event = QKeyEvent(QEvent.Type.KeyPress, key.key(), key.keyboardModifiers())
        QApplication.sendEvent(window, event)
    assert not window.isVisible()


def test_clone_action_is_wired(qtbot) -> None:
    """Clone remains available through the command palette."""
    _ensure_app()
    window = MainWindow()
    qtbot.addWidget(window)
    # Replace ``_open_clone_dialog`` with a sentinel to verify it's called.
    calls: list[bool] = []
    window.active_page._open_clone_dialog = lambda: calls.append(True)
    window._action_clone.trigger()  # noqa: SLF001
    assert calls


def test_init_action_is_wired(qtbot) -> None:
    """The ``File > Init New Repository…`` action triggers the init dialog."""
    _ensure_app()
    window = MainWindow()
    qtbot.addWidget(window)
    calls: list[bool] = []
    window.active_page._open_init_dialog = lambda: calls.append(True)
    window._action_init.trigger()  # noqa: SLF001
    assert calls


def test_manage_remotes_action_is_wired(qtbot, committed_repo: RepositoryManager) -> None:
    _ensure_app()
    window = MainWindow()
    qtbot.addWidget(window)
    window.show()
    window.set_repository(committed_repo)
    calls: list[bool] = []
    window.active_page._open_remote_manage_dialog = lambda: calls.append(True)
    window._action_manage_remotes.trigger()  # noqa: SLF001
    assert calls
