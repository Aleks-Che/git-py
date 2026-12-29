"""The Git strip stays centred while the search field wraps independently."""
from __future__ import annotations

from itertools import pairwise
from threading import Event

from PySide6.QtCore import QPoint, QRect, QSize, Qt
from PySide6.QtGui import QIcon, QKeySequence
from PySide6.QtWidgets import QApplication, QToolBar
from src.ui.main_window import MainWindow
from src.utils.theme import DARK_THEME, LIGHT_THEME, apply_theme, current_theme


def _ensure_app() -> None:
    QApplication.instance() or QApplication([])


def _make_window(qtbot) -> MainWindow:
    _ensure_app()
    win = MainWindow(config_path=None)
    qtbot.addWidget(win)
    return win


def _find_toolbar(window: MainWindow, object_name: str) -> QToolBar:
    for tb in window.findChildren(QToolBar):
        if tb.objectName() == object_name:
            return tb
    raise AssertionError(f"Toolbar {object_name!r} not found")


_ICON_ACTIONS = (
    ("_action_undo", "Undo"),
    ("_action_redo", "Redo"),
    ("_action_fetch", "Fetch"),
    ("_action_pull", "Pull"),
    ("_action_push", "Push"),
    ("_action_stash_push", "Stash Changes"),
    ("_action_stash_pop", "Stash Pop"),
)


def test_toolbar_actions_have_icons(qtbot) -> None:
    win = _make_window(qtbot)
    for attr, _text in _ICON_ACTIONS:
        action = getattr(win, attr)
        assert not action.icon().isNull(), attr
        assert not action.icon().pixmap(QSize(18, 18)).isNull(), attr


def test_tooltips_carry_text_and_shortcut(qtbot) -> None:
    win = _make_window(qtbot)
    for attr, text in _ICON_ACTIONS:
        action = getattr(win, attr)
        tip = action.toolTip()
        assert text in tip, attr
        assert "origin" not in tip, attr
        assert "&" not in tip, attr
        shortcut = action.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
        if shortcut:
            assert shortcut in tip, attr


def test_toolbars_put_short_titles_under_icons_and_reuse_menu_actions(qtbot) -> None:
    win = _make_window(qtbot)
    for object_name in ("edit-toolbar", "remote-toolbar", "stash-toolbar"):
        tb = _find_toolbar(win, object_name)
        assert tb.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonTextUnderIcon
    buttons = list(win._git_toolbar.buttons.values())
    assert [b.text() for b in buttons] == ["Undo", "Redo", "Fetch", "Pull", "Push", "Stash", "Pop"]
    for (attr, _), button in zip(_ICON_ACTIONS, buttons, strict=True):
        assert button.defaultAction() is getattr(win, attr)


def test_icon_has_distinct_disabled_pixmap(qtbot) -> None:
    win = _make_window(qtbot)
    icon = win._action_push.icon()  # noqa: SLF001
    normal = icon.pixmap(QSize(18, 18), QIcon.Mode.Normal).toImage()
    disabled = icon.pixmap(QSize(18, 18), QIcon.Mode.Disabled).toImage()
    assert normal != disabled


def _bounds(widget, win):
    return QRect(widget.mapTo(win, QPoint()), widget.size())


def test_search_bar_has_compact_fixed_width(qtbot) -> None:
    win = _make_window(qtbot)
    bar = win._search_bar  # noqa: SLF001
    # Fixed width: min == max, and small enough to never fill the row.
    assert bar.minimumWidth() == bar.maximumWidth()
    assert 0 < bar.maximumWidth() <= 400


def test_actions_stay_centred_when_search_wraps_and_window_expands(qtbot) -> None:
    win = _make_window(qtbot)
    win.show()
    qtbot.waitExposed(win)
    bar = win._search_bar
    bar.set_filters("Current branch")
    bar.show_position(1, 3, scanned=500, more=True, limit=500)
    for width, wrapped in ((1281, False), (960, False), (470, True), (400, True),
                           (960, False), (1320, False), (960, False)):
        win.resize(width, 630)
        qtbot.waitUntil(bar._more.isVisible)
        QApplication.processEvents()
        buttons = list(win._git_toolbar.buttons.values())
        assert all(b.isVisible() and b.text() for b in buttons)
        rects = [_bounds(b, win) for b in buttons]
        strip = rects[0].united(rects[-1])
        assert abs(strip.center().x() - win.rect().center().x()) <= 1
        assert all(r.left() >= 0 and r.right() < win.width() for r in rects)
        assert all(a.right() < b.left() for a, b in pairwise(rects))
        search = _bounds(bar, win)
        assert not strip.intersects(search)
        assert 0 < win.width() - search.right() <= 16
        assert (search.top() > strip.bottom()) == wrapped
        assert bar.isVisible() and bar._filters.isVisible()
        assert bar.width() > bar.textMargins().right() + 60


def test_compact_search_reserves_query_space_with_wide_native_controls(qtbot):
    from src.ui.widgets.search_bar import SearchBar

    bar = SearchBar()
    qtbot.addWidget(bar)
    bar.setStyleSheet("QToolButton { padding: 2px 8px; }")
    bar.set_filters("Current branch")
    bar.show_position(1, 3, scanned=500, more=True, limit=500)
    bar.show()
    qtbot.waitExposed(bar)
    for width in (398, 266, 398):
        bar.setFixedWidth(width)
        QApplication.processEvents()
        assert bar.width() > bar.textMargins().right() + 60
        buttons = (bar._previous, bar._next, bar._more, bar._filters, bar._clear)
        assert all(b.isVisible() and b.width() >= b.fontMetrics().horizontalAdvance(b.text())
                   for b in buttons)
        assert bar._counter.x() >= width - bar.textMargins().right()
        assert all(a.geometry().right() < b.x() for a, b in pairwise(buttons))


def test_badges_follow_actual_upstream_and_publish_does_not_move_buttons(
    qtbot, qapp, committed_repo, tmp_path,
):
    repo = committed_repo.repo
    repo.remotes.create("mirror", str(tmp_path / "mirror"))
    repo.remotes.create("fork", str(tmp_path / "fork"))
    base = repo.head.peel()
    repo.create_commit("HEAD", base.author, base.author, "out", base.tree_id, [base.id])
    tip = base.id
    for i in range(2):
        tip = repo.create_commit(None, base.author, base.author, str(i), base.tree_id, [tip])
    repo.references.create("refs/remotes/mirror/topic", tip)
    win = _make_window(qtbot)
    win.resize(1290, 760)
    win.show()
    qtbot.waitExposed(win)
    win.set_repository(committed_repo)
    panel = win._git_toolbar
    branch = win.main_view_model().branch_panel_view_model()
    push = panel.buttons["push"]
    assert push.text() == "Publish…"
    assert all(b.isHidden() for b in panel._badges.values())
    qapp.processEvents()
    bounds = _bounds(push, win)
    repo.branches.local["main"].upstream = repo.branches.remote["mirror/topic"]
    branch.refresh()
    qapp.processEvents()
    assert push.text() == "Push"
    assert "mirror/topic" in push.toolTip()
    assert _bounds(push, win) == bounds
    old = current_theme()
    try:
        for theme in (LIGHT_THEME, DARK_THEME):
            apply_theme(qapp, theme)
            qapp.processEvents()
            assert _bounds(push, win).x() == bounds.x()
            for key, count in (("push", "1"), ("pull", "2")):
                badge = panel._badges[key]
                assert badge.isVisible() and badge.text() == count
                assert count in panel.buttons[key].toolTip()
                assert panel.buttons[key].rect().contains(badge.geometry())
    finally:
        apply_theme(qapp, old)
    repo.config["branch.main.pushRemote"] = "fork"
    branch.refresh()
    assert "fork/main" in push.toolTip()
    assert panel._badges["push"].isHidden() and panel._badges["pull"].isVisible()
    win.set_repository(None)
    assert not panel.isVisible() and win._git_toolbar is not panel
    assert all(b.isHidden() for b in win._git_toolbar._badges.values())
    win.close()


def test_large_counts_keep_exact_values_in_tooltips(qtbot):
    win = _make_window(qtbot)
    panel = win._git_toolbar
    panel.set_remote_state(False, 102, 99)
    assert panel._badges["pull"].text() == "99+"
    assert "102 incoming" in panel.buttons["pull"].toolTip()
    assert panel._badges["push"].text() == "99"
    assert "99 outgoing" in panel.buttons["push"].toolTip()
    panel.set_remote_state(False, 0, 0)
    assert all(b.isHidden() for b in panel._badges.values())


def test_fetch_progress_only_spins_on_active_button(qtbot, committed_repo, tmp_path, monkeypatch):
    from src.viewmodels.commands import FetchCommand

    committed_repo.repo.remotes.create("origin", str(tmp_path / "server"))
    win = _make_window(qtbot)
    win.show()
    qtbot.waitExposed(win)
    win.set_repository(committed_repo)
    panel = win._git_toolbar
    fetch = panel.buttons["fetch"]
    done = Event()
    monkeypatch.setattr(FetchCommand, "execute", lambda self: done.wait(5))
    try:
        qtbot.mouseClick(fetch, Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: panel._spinning is fetch)
        assert not any(b.isEnabled() for b in panel.buttons.values())
        assert win._search_bar.isEnabled()
        before = fetch.icon().cacheKey()
        qtbot.waitUntil(lambda: fetch.icon().cacheKey() != before)
    finally:
        done.set()
        qtbot.waitUntil(lambda: not win.main_view_model().is_busy(), timeout=10000)
    assert panel._spinning is None and not panel._spinner.isActive()
    assert fetch.isEnabled() and fetch.icon().cacheKey() == win._action_fetch.icon().cacheKey()
    win.close()
