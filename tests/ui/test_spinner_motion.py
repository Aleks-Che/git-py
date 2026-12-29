"""Rotation follows time, including missed repaints and the wrap to a new turn."""

from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon
from src.core.remote.target import SshTarget
from src.ui import icons
from src.ui.main_window import MainWindow
from src.ui.widgets.commit_panel import CommitPanel
from src.ui.widgets.repo_bar_widget import RepoBarWidget
from src.viewmodels.main_viewmodel import MainViewModel
from src.viewmodels.repo_tabs_viewmodel import RepoTabViewModel


def _image(icon):
    return icon.pixmap(16, 16, QIcon.Mode.Disabled).toImage()


def test_spinner_moves_in_small_steps_and_catches_up_after_a_missed_frame(monkeypatch):
    for now_ms, expected in [(0, 0), (16, -6), (64, -24), (944, -354), (960, 0), (976, -6)]:
        monkeypatch.setattr(icons, "monotonic_ns", lambda ms=now_ms: ms * 1_000_000)
        assert icons.spinner_angle() == expected


def test_busy_icons_share_the_clock_and_stop_when_idle(qtbot, tmp_path, monkeypatch):
    now_ms = 0
    monkeypatch.setattr(icons, "monotonic_ns", lambda: now_ms * 1_000_000)
    window = MainWindow(config_path=None)
    commit = CommitPanel(MainViewModel(config_path=None))
    vm = RepoTabViewModel()
    vm.add_tab(str(tmp_path))
    vm.add_remote_tab(SshTarget("build"), "/repo")
    bar = RepoBarWidget(vm)
    bar.resize(900, 42)
    for widget in (window, commit, bar):
        qtbot.addWidget(widget)
        widget.show()

    toolbar = window._git_toolbar
    tabs = bar._tab_bar
    toolbar.set_progress("fetch")
    commit._on_generation_busy(True)
    for tab in vm.entries:
        bar.set_session_busy(tab.key, True)
    bar.set_clone_busy(True)
    timers = (toolbar._spinner, commit._generation_timer, bar._spin_timer)
    initial = [_image(tabs.tabIcon(i)) for i in range(2)]

    for now_ms in (16, 80, 960):
        for timer in timers:
            assert timer.isActive() and timer.interval() == 16
            assert timer.timerType() == Qt.TimerType.PreciseTimer
            timer.timeout.emit()
        frame = _image(icons.spinner_icon(icons.spinner_angle()))
        assert _image(toolbar.buttons["fetch"].icon()) == frame
        assert _image(commit._generate_action.icon()) == frame
        assert _image(bar._add_btn.icon()) == frame
        assert _image(tabs.tabIcon(0)) == frame
        for i in range(2):
            assert (_image(tabs.tabIcon(i)) == initial[i]) == (now_ms == 960)

    toolbar.set_progress(None)
    commit._on_generation_busy(False)
    for tab in vm.entries:
        bar.set_session_busy(tab.key, False)
    bar.set_clone_busy(False)
    assert not any(timer.isActive() for timer in timers)
