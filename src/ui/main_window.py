"""Window-wide navigation and persistence for independent repository pages."""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction, QCloseEvent
from PySide6.QtWidgets import (
    QApplication,
    QMainWindow,
    QMenuBar,
    QMessageBox,
    QSizePolicy,
    QStackedWidget,
    QStatusBar,
    QToolBar,
)

from src.core.exceptions import GitError
from src.core.remote.target import SshTarget
from src.ui.dialogs.open_or_clone_dialog import OpenOrCloneDialog
from src.ui.dialogs.open_remote_dialog import OpenRemoteDialog
from src.ui.icons import toolbar_icon
from src.ui.widgets.repo_bar_widget import RepoBarWidget, globe_icon
from src.ui.widgets.repository_page import RepositoryPageWidget
from src.ui.widgets.terminal_widget import TerminalWidget
from src.utils.config import (
    GRAPH_CONFIGS_KEY,
    load_config,
    load_ssh_graph_dividers,
    load_window_size,
    normalize_config,
    save_config,
    save_graph_column_widths,
)
from src.utils.theme import apply_theme, current_theme, theme_from_config, watch_theme
from src.viewmodels.main_viewmodel import MainViewModel
from src.viewmodels.repo_session import RepoSession, RepoSessionRegistry
from src.viewmodels.repo_tabs_viewmodel import RepoTab, RepoTabViewModel

if TYPE_CHECKING:
    from src.core.repository import RepositoryManager


class MainWindow(QMainWindow):
    """Own shared controls. A page and its VM stay together until their tab closes."""

    MIN_RIGHT_WIDTH = RepositoryPageWidget.MIN_RIGHT_WIDTH

    def __init__(self, config_path: Path | str | None = None) -> None:
        super().__init__()
        self.setWindowTitle("git-py")
        self._local_icon = self.windowIcon()
        self._closed = False
        self._config_path = Path(config_path) if config_path is not None else None
        self._config = load_config(self._config_path) if self._config_path else normalize_config({})
        if self._config_path is None:
            self._config["theme"] = current_theme().name
        theme = theme_from_config(self._config) if self._config_path else current_theme()
        apply_theme(QApplication.instance(), theme)
        self._apply_screen_aware_geometry(1280, 800)
        self._graph_layout_updates: dict[str, object] = {}
        self._saved_layouts: dict[str, object] = {}
        self._sessions = RepoSessionRegistry(self, config_path=self._config_path)
        self._pages: dict[RepoSession, RepositoryPageWidget] = {}
        self._opening: tuple[RepositoryManager, bool] | None = None
        self._terminal = TerminalWidget(theme, self)
        self._terminal.setMaximumHeight(180)
        self._shell_active = False
        self._terminal.shell_active_changed.connect(self._set_shell_active)

        # The menu and page stacks move together. Each action and shortcut
        # stays connected to the same VM even if a background task finishes.
        self._menus = QStackedWidget(self)
        self._menus.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMenuWidget(self._menus)
        self._build_repo_bar()
        self._workspace = QStackedWidget(self)
        self.setCentralWidget(self._workspace)
        self._current = self._new_page("")
        self._current.activate()
        watch_theme(self._update_window_title)
        app = QApplication.instance()
        app.applicationStateChanged.connect(self._on_app_state_changed)
        app.screenAdded.connect(self._on_screen_changed)
        app.screenRemoved.connect(self._on_screen_changed)
        QTimer.singleShot(0, self, self._restore_state)

    @property
    def active_page(self) -> RepositoryPageWidget:
        return self._current

    def __getattr__(self, name: str):
        """Keep existing window-level panel accessors scoped to the visible page."""
        page = self.__dict__.get("_current")
        if page is not None and name.startswith("_") and not name.startswith("__"):
            return getattr(page, name)
        raise AttributeError(name)

    def menuBar(self) -> QMenuBar:  # noqa: N802
        return self.active_page.menu

    def statusBar(self) -> QStatusBar:  # noqa: N802
        return self.active_page.statusBar()

    def main_view_model(self) -> MainViewModel:
        return self.active_page.session.vm

    def graph_view_model(self) -> object:
        return self.main_view_model().graph_view_model()

    def repo_tabs_view_model(self) -> RepoTabViewModel:
        return self._repo_tabs_vm

    def _new_page(self, key: str) -> RepositoryPageWidget:
        session = self._sessions.get_or_create(key)
        page = RepositoryPageWidget(self, session)
        self._pages[session] = page
        self._menus.addWidget(page.menu)
        self._workspace.addWidget(page)
        session.busy_changed.connect(self._session_busy)
        vm = session.vm
        vm.remote.apply_remote_settings(self._config)
        vm.remote.connection_changed.connect(self._connection_changed)
        vm.remote_cloned.connect(self._remote_cloned)
        vm.local_cloned.connect(self._open_local_result)
        vm.open_worktree_requested.connect(self._open_local_result)
        vm.worktrees.set_terminal_active(self._shell_active)
        self._sync_paths(vm, self._repo_tabs_vm.tabs)
        if key:
            page.restore_layout()
        return page

    @staticmethod
    def _sync_paths(vm: MainViewModel, paths: list[str]) -> None:
        vm.worktrees.set_open_paths(paths)
        vm.submodules.set_open_paths(paths)
        vm.commit_panel_view_model().set_open_tabs(paths)

    def _tabs_changed(self, paths: list[str]) -> None:
        for session in self._sessions.sessions:
            self._sync_paths(session.vm, paths)

    def _set_shell_active(self, active: bool) -> None:
        self._shell_active = active
        for session in self._sessions.sessions:
            session.vm.worktrees.set_terminal_active(active)

    def _session_busy(self, busy: bool) -> None:
        session = self.sender()
        if session.closed or self._closed:
            return
        if session.key:
            self._repo_bar.set_session_busy(session.key, busy)
        else:
            self._repo_bar.set_clone_busy(busy)
            if not busy and session is not self.active_page.session:
                QTimer.singleShot(0, self, self._retire_empty_page)

    def _retire_empty_page(self) -> None:
        empty = self._sessions.get("")
        if empty and empty is not self.active_page.session and empty.can_close:
            self._retire(empty)

    def _connection_changed(self) -> None:
        remote = self.sender()
        if self._closed or not remote.tab:
            return
        self._repo_bar.set_session_offline(remote.tab.key, remote.offline)
        if remote is self.main_view_model().remote:
            self._update_window_title()

    def _update_window_title(self) -> None:
        if self._closed:
            return
        tab = self.active_page.tab
        if tab and tab.target:
            offline = self.main_view_model().remote.offline
            self.setWindowIcon(globe_icon(offline=offline))
            self.setWindowTitle(f"{tab.label} — git-py" + (" · Offline" if offline else ""))
        else:
            self.setWindowIcon(self._local_icon)
            self.setWindowTitle("git-py")

    def _open_local_result(self, path: str) -> None:
        self._repo_tabs_vm.add_tab(path, activate=self.sender() is self.main_view_model())

    def _remote_cloned(self, target: SshTarget, path: str) -> None:
        self._repo_tabs_vm.add_remote_tab(
            target, path, activate=self.sender() is self.main_view_model(),
        )

    def set_repository(self, manager: RepositoryManager | None) -> None:
        """Open an already validated repository synchronously or close the current tab."""
        if manager is None:
            self._current._close_current_tab()
            return
        self._open(manager, deferred=False)

    def _open_repository_async(self, manager: RepositoryManager) -> None:
        self._open(manager, deferred=True)

    def _open(self, manager: RepositoryManager, *, deferred: bool) -> None:
        if not manager.path:
            return
        # add_tab selects an existing page for the same path. A new tab can
        # reuse the caller's manager without reopening the repository on disk.
        self._opening = (manager, deferred)
        try:
            self._repo_tabs_vm.add_tab(manager.path)
        finally:
            self._opening = None

    def _build_repo_bar(self) -> None:
        """Build the repository tab bar between menu and remote toolbar."""
        self._repo_tabs_vm = RepoTabViewModel(self)
        self._repo_bar = RepoBarWidget(self._repo_tabs_vm, self)
        self._repo_bar.set_tab_layout(self._config["repo_tab_layout"])
        toolbar = QToolBar("Repositories", self)
        toolbar.setObjectName("repo-tab-toolbar")
        toolbar.setMovable(False)
        toolbar.layout().setContentsMargins(0, 0, 0, 0)
        toolbar.addWidget(self._repo_bar)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, toolbar)

        self._action_add_repo = QAction("&Add Repository…", self)
        self._action_add_repo.triggered.connect(self._on_add_repository)
        self._repo_bar.add_requested.connect(self._action_add_repo.trigger)
        self._refresh_add_repo_icon()
        watch_theme(self._refresh_add_repo_icon)
        self._repo_bar.show_folder_requested.connect(self._show_folder)
        self._repo_bar.copy_path_requested.connect(self._copy_path)
        self._repo_bar.reconnect_requested.connect(self._reconnect)
        self._repo_tabs_vm.active_tab_changed.connect(self._on_tab_changed)
        self._repo_tabs_vm.tabs_changed.connect(self._tabs_changed)
        self._repo_tabs_vm.entries_changed.connect(self._entries_changed)
        self._repo_tabs_vm.set_close_guard(self._can_close_tab)

    def _reconnect(self, key: str) -> None:
        """A context action may target a dormant tab. Leave the current page alone."""
        tabs = self._repo_tabs_vm
        if self._closed or tabs.locked:
            return
        tab = next((entry for entry in tabs.entries if entry.key == key and entry.target), None)
        if tab is None:
            return
        session = self._sessions.get(key)
        if session is None:
            page = self._new_page(key)
            self._repo_bar.bind_branches(tab, page.session.vm.remote.branches)
            page.bind(tab, None, deferred=True)
        elif not session.busy:
            session.vm.remote.refresh()

    def _copy_path(self, path: str) -> None:
        self.active_page._on_copy_repo_path(path)

    def _show_folder(self, path: str) -> None:
        self.active_page._on_show_repo_folder(path)

    def _refresh_add_repo_icon(self) -> None:
        self._action_add_repo.setIcon(toolbar_icon("plus", color=current_theme().link))

    def _on_add_repository(self) -> None:
        """Show the same repository chooser from File and the tab strip."""
        dialog = OpenOrCloneDialog(self)
        choice = dialog.choice()
        dialog.deleteLater()
        if choice == "open":
            self.active_page._open_repository_dialog()
        elif choice == "clone":
            self.active_page._open_clone_dialog()
        elif choice == "remote":
            self._open_remote_dialog()

    def _open_remote_dialog(self) -> None:
        dialog = OpenRemoteDialog(self)
        dialog.remote_open_requested.connect(self._repo_tabs_vm.add_remote_tab)
        dialog.exec()
        dialog.deleteLater()

    def _on_tab_changed(self, index: int) -> None:
        """Only the first activation opens a manager or contacts an SSH server."""
        tab = self._repo_tabs_vm.active_tab
        if self._closed or (self.active_page.tab == tab and not self.active_page.session.closed):
            return
        key = tab.key if tab else ""
        session = self._sessions.get(key)
        manager, deferred = None, True
        if session is None and tab and not tab.target:
            if self._opening:
                manager, deferred = self._opening
            else:
                try:
                    manager = RepoSession.open_local(tab.path)
                except GitError as exc:
                    self._failed_open(str(exc))
                    return
        if session is None:
            empty = self._sessions.get("")
            if empty and not empty.busy and key:
                session = self._sessions.rekey("", key)
                page = self._pages[session]
            else:
                page = self._new_page(key)
        else:
            page = self._pages[session]

        if self.active_page is not page and not self.active_page.session.closed:
            self._remember_layouts(self.active_page)
            self.active_page.deactivate()
        self._current = page
        self._menus.setCurrentWidget(page.menu)
        self._workspace.setCurrentWidget(page)
        if tab and page.tab is None:
            vm = page.session.vm
            branches = vm.remote.branches if tab.target else vm.branch_panel_view_model()
            self._repo_bar.bind_branches(tab, branches)
            page.bind(tab, manager, deferred=deferred)
        page.activate()
        self._update_window_title()
        self._retire_empty_page()

    def _failed_open(self, message: str) -> None:
        previous = self.active_page.tab
        tabs = self._repo_tabs_vm
        # Keep the existing selection, layout and manager on a missing checkout.
        if previous in tabs.entries:
            tabs.set_active_tab(tabs.entries.index(previous))
        else:
            tabs.set_active_tab(-1)
        self.active_page._on_error(message)

    def _can_close_tab(self, tab: RepoTab) -> bool:
        session = self._sessions.get(tab.key)
        if not session:
            return True
        editor = session.vm.commit_panel_view_model().file_editor
        if editor.dirty and session is not self.active_page.session:
            self._repo_tabs_vm.set_active_tab(self._repo_tabs_vm.entries.index(tab))
        if not editor.finish_editing():
            return False
        if not session.can_close:
            self.active_page._status.showMessage(
                f"Wait for the operation in {tab.label} before closing this tab.", 5000,
            )
            return False
        return True

    def _entries_changed(self, before: tuple[RepoTab, ...], after: tuple[RepoTab, ...]) -> None:
        retained = {tab.key for tab in after}
        for tab in before:
            if tab.key not in retained:
                session = self._sessions.get(tab.key)
                if session:
                    self._retire(session)

    def _remember_layouts(self, page: RepositoryPageWidget) -> None:
        if page is not self.active_page or page._remote_tab_active():
            return
        if page.tab or not self._saved_layouts:
            page.save_layout(self._saved_layouts)
        page.save_dialog_layouts(self._saved_layouts)
        self._merge_layouts(self._config)

    def _merge_layouts(self, config: dict) -> None:
        for key, value in self._saved_layouts.items():
            if key == "splitter_sizes":
                config.setdefault(key, {}).update(value)
            else:
                config[key] = value

    def _retire(self, session: RepoSession) -> None:
        page = self._pages.pop(session)
        self._remember_layouts(page)
        if page is self.active_page:
            self._terminal.setParent(self)
            self._terminal.hide()
            self._terminal.set_repo_path(None)
        page.retire()
        self._menus.removeWidget(page.menu)
        self._workspace.removeWidget(page)
        session.drained.connect(page.menu.deleteLater)
        session.drained.connect(page.deleteLater)
        self._sessions.close(session.key)

    def _apply_remote_settings(self, settings: dict) -> None:
        self._config.update(settings)
        for session in self._sessions.sessions:
            session.vm.remote.apply_remote_settings(settings)

    def _apply_interface_settings(self, interface: dict) -> None:
        if "repo_tab_layout" in interface:
            self._repo_bar.set_tab_layout(interface["repo_tab_layout"])
        # A settings change made while viewing SSH supersedes the last local
        # diff preferences, but keeps the local splitters and dialog sizes.
        for key in self._saved_layouts.keys() & interface.keys():
            self._saved_layouts[key] = interface[key]
        for page in self._pages.values():
            page._apply_interface_settings(interface)

    # ----- state persistence (Stage 9) ---------------------------------

    # Minimum on-screen footprint: keep the window usable even on tiny
    # displays / very large persisted sizes. 400x300 is wide enough to
    # show the toolbar + a sliver of every column in the main view.
    _MIN_WIDTH = 400
    _MIN_HEIGHT = 300

    def _apply_screen_aware_geometry(self, width: int, height: int) -> None:
        """Resize to ``(width, height)`` clamped to the current screen and centered.

        Used both for the default size from :meth:`__init__` and the
        persisted size restored by :meth:`_restore_state`. Without this
        clamp a window restored from a previous monitor at e.g.
        2400x1500 spills off a 1366x768 laptop display and the user
        cannot reach the title bar to drag it back.

        ``availableGeometry()`` (not ``screenGeometry()``) is used so
        the window does not overlap the OS taskbar / dock / menu bar.
        ``QApplication.screenAt`` picks the monitor the window is
        currently on (top-left corner); ``primaryScreen`` is the
        fallback before the window has been positioned.
        """
        screen = QApplication.screenAt(self.pos()) or QApplication.primaryScreen()
        if screen is None:
            # Headless / no display at all — apply the requested size
            # verbatim. Centering is meaningless without a screen.
            self.resize(width, height)
            return
        avail = screen.availableGeometry()
        # Reserve a small margin so the title bar and resize grips
        # stay inside the screen bounds.
        margin = 32
        max_w = max(self._MIN_WIDTH, avail.width() - margin * 2)
        max_h = max(self._MIN_HEIGHT, avail.height() - margin * 2)
        clamped_w = max(self._MIN_WIDTH, min(width, max_w))
        clamped_h = max(self._MIN_HEIGHT, min(height, max_h))
        x = avail.x() + (avail.width() - clamped_w) // 2
        y = avail.y() + (avail.height() - clamped_h) // 2
        self.setGeometry(int(x), int(y), int(clamped_w), int(clamped_h))

    def _on_screen_changed(self, _screen: object) -> None:
        """Re-clamp and re-center when the available screens change.

        Connected to :attr:`QApplication.screenAdded` and
        :attr:`QApplication.screenRemoved` in :meth:`__init__`. Fires
        when the OS reports a screen topology change — laptop docked /
        undocked, external display connected or disconnected,
        resolution switched. The slot is called with the new / removed
        ``QScreen`` but ignores the argument; only the geometry
        matters. Skips the call when the window has not been
        positioned yet (``windowHandle() is None`` before ``show``).
        """
        self._apply_screen_aware_geometry(self.width(), self.height())

    def _restore_state(self) -> None:
        if self._closed or self._config_path is None:
            return
        self._apply_screen_aware_geometry(*load_window_size(self._config))
        self._current.restore_layout()
        if not self._repo_tabs_vm.count:
            self._repo_tabs_vm.load_from_config(self._config)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        if self._closed:
            super().closeEvent(event)
            return
        for tab in self._repo_tabs_vm.entries:
            if not self._can_close_tab(tab):
                event.ignore()
                return
        if any(not session.can_close for session in self._sessions.sessions):
            event.ignore()
            return
        if self._config_path is not None:
            config = load_config(self._config_path)
            config["window_size"] = [self.width(), self.height()]
            self._remember_layouts(self._current)
            self._merge_layouts(config)
            self._repo_tabs_vm.save_to_config(config)
            for page in self._pages.values():
                page._remember_graph_layout()
            # Retain dormant tabs without connecting. Forget locations closed by the user.
            ssh_layouts = {}
            for tab in self._repo_tabs_vm.entries:
                if tab.target:
                    positions = (load_ssh_graph_dividers(self._graph_layout_updates, tab.key)
                                 or load_ssh_graph_dividers(config, tab.key))
                    if positions:
                        ssh_layouts[tab.key] = positions
            if ssh_layouts:
                config["ssh_graph_dividers"] = ssh_layouts
            else:
                config.pop("ssh_graph_dividers", None)
            for path, widths in self._graph_layout_updates.get(GRAPH_CONFIGS_KEY, {}).items():
                save_graph_column_widths(config, path, widths)
            try:
                save_config(self._config_path, config)
            except OSError as exc:
                choice = QMessageBox.warning(
                    self, "Settings",
                    f"Could not save settings: {exc}\n\n"
                    "Discard these layout changes and close? "
                    "Cancel keeps the window open so you can retry.",
                    QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel,
                )
                if choice != QMessageBox.StandardButton.Discard:
                    event.ignore()
                    return
        self._closed = True
        for page in self._pages.values():
            page.retire()
        self._sessions.close_all()
        self._terminal.close()
        super().closeEvent(event)

    def _on_app_state_changed(self, state: Qt.ApplicationState) -> None:
        if state == Qt.ApplicationState.ApplicationActive and not self._closed:
            self.main_view_model().refresh_state()


__all__ = ["MainWindow"]
