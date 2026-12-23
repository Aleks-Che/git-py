"""Commit search crosses the graph page and respects newer navigation."""
from threading import Event

import pytest
from PySide6.QtCore import QDate, Qt, QTimer
from src.core.exceptions import GitError
from src.core.history_query import HistoryQuery
from src.ui.main_window import MainWindow
from src.utils.config import load_config, save_config
from src.viewmodels.graph_viewmodel import GraphViewModel


@pytest.fixture
def search_window(qtbot, tmp_path, committed_repo):
    def wait_for_details(window):
        # Selection also requests commit details. Let their queued signals drain
        # before pytest-qt deletes the parent window and its MainViewModel.
        qtbot.waitUntil(lambda: not window.main_view_model()._active_workers, timeout=10000)

    config = tmp_path / "window.json"
    save_config(config, {"graph_history_limit": 1})
    window = MainWindow(config_path=config)
    qtbot.addWidget(window, before_close_func=wait_for_details)
    window.show()
    qtbot.wait(10)
    window.set_repository(committed_repo)
    window.main_view_model().stop_worktree_refresh()
    return window


def test_search_loads_hidden_result_and_cycles(qtbot, search_window, committed_repo):
    window = search_window
    main = window.main_view_model()
    graph = main.graph_view_model()
    bar = window._search_bar
    head, root = (c.sha for c in committed_repo.get_all_history())
    assert root not in [row["sha"] for row in window._graph_table._rows]
    with qtbot.waitSignal(graph.commit_revealed, timeout=10000):
        bar.setText("INIT: hello")
    assert root in [row["sha"] for row in window._graph_table._rows]
    assert main.selected_commit_sha() == window._graph_table.selected_sha() == root
    assert bar._counter.text() == "1 of 1"
    assert not main.is_busy()
    with qtbot.waitSignal(graph.commit_revealed):
        bar.setText("TESTER@EXAMPLE")
        qtbot.keyClick(bar, Qt.Key.Key_Return)
    assert main.selected_commit_sha() == head
    assert bar._counter.text() == "1 of 2"
    qtbot.keyClick(bar, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    assert main.selected_commit_sha() == root
    assert bar._counter.text() == "2 of 2"
    qtbot.mouseClick(bar._next, Qt.MouseButton.LeftButton)
    assert main.selected_commit_sha() == head
    with qtbot.waitSignal(graph.search_results_changed):
        bar.setText("missing phrase")
    assert bar._counter.text() == "No matches" and bar._next.isHidden()
    assert main.selected_commit_sha() == head
    qtbot.keyClick(bar, Qt.Key.Key_Escape)
    assert not bar.text() and not bar._counter.text()


@pytest.mark.parametrize("navigate", ["type", "select", "switch"])
def test_search_discards_late_read_and_keeps_qt_live(
    qtbot, search_window, committed_repo, monkeypatch, navigate,
):
    window = search_window
    main = window.main_view_model()
    graph = main.graph_view_model()
    bar = window._search_bar
    head, root = (c.sha for c in committed_repo.get_all_history())
    entered, release = Event(), Event()
    original = GraphViewModel._find_commits

    def find(manager, query, cursor):
        if query.text == "init: hello":
            assert manager is not committed_repo
            entered.set()
            assert release.wait(5)
        return original(manager, query, cursor)

    monkeypatch.setattr(GraphViewModel, "_find_commits", staticmethod(find))
    selected = []
    graph.commit_revealed.connect(selected.append)
    try:
        bar.setText("init: hello")
        qtbot.keyClick(bar, Qt.Key.Key_Return)
        qtbot.waitUntil(entered.is_set)
        ticks = []
        QTimer.singleShot(10, lambda: ticks.append(True))
        qtbot.waitUntil(lambda: bool(ticks))
        assert bar._counter.text() == "Searching…"
        if navigate == "type":
            bar.setText(head[:10])
            with qtbot.waitSignal(graph.commit_revealed):
                qtbot.keyClick(bar, Qt.Key.Key_Return)
        elif navigate == "select":
            main.set_selected_commit(head)
        else:
            window.set_repository(None)
            assert not bar.text()
    finally:
        release.set()
    qtbot.waitUntil(lambda: not graph._search_loader._workers)
    assert selected == ([head] if navigate == "type" else [])
    assert main.selected_commit_sha() == (None if navigate == "switch" else head)
    assert not window._search_active


@pytest.mark.parametrize("navigate", ["type", "select", "switch"])
def test_search_discards_late_graph_reveal(
    qtbot, search_window, committed_repo, monkeypatch, navigate,
):
    window = search_window
    main = window.main_view_model()
    graph = main.graph_view_model()
    head, root = (c.sha for c in committed_repo.get_all_history())
    entered, release = Event(), Event()
    original = GraphViewModel._compute_graph

    def compute(*args, **kwargs):
        if kwargs.get("navigation_tip") == root:
            entered.set()
            assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(GraphViewModel, "_compute_graph", staticmethod(compute))
    selected = []
    graph.commit_revealed.connect(selected.append)
    try:
        window._search_bar.setText("init: hello")
        qtbot.keyClick(window._search_bar, Qt.Key.Key_Return)
        qtbot.waitUntil(entered.is_set)
        assert main.is_busy()
        if navigate == "type":
            window._search_bar.setText("new query")
        elif navigate == "select":
            main.set_selected_commit(head)
        else:
            window.set_repository(None)
        assert not main.is_busy()
    finally:
        release.set()
    qtbot.waitUntil(lambda: not graph._navigation_loader._workers)
    assert not selected and graph.history_limit == 1
    assert root not in [row["sha"] for row in window._graph_table._rows]


def test_search_respects_editor_and_reports_read_errors(qtbot, search_window, monkeypatch):
    window = search_window
    main = window.main_view_model()
    graph = main.graph_view_model()
    bar = window._search_bar
    editor = main.commit_panel_view_model().file_editor
    with monkeypatch.context() as patch:
        patch.setattr(editor, "finish_editing", lambda: False)
        with qtbot.waitSignal(graph.search_results_changed):
            bar.setText("init: hello")
        assert not main.selected_commit_sha() and not main.is_busy()
        assert bar._counter.text() == "1 found"

    def fail(*args):
        raise GitError("History unavailable")

    monkeypatch.setattr(GraphViewModel, "_find_commits", staticmethod(fail))
    with qtbot.waitSignal(main.error_occurred) as error:
        bar.setText("greet")
    assert error.args == ["History unavailable"]
    assert bar._counter.text() == "Search failed"
    assert bar._next.isHidden() and not main.selected_commit_sha()


def test_filters_continue_after_empty_page_and_preserve_parents(
    qtbot, search_window, committed_repo,
):
    window = search_window
    main = window.main_view_model()
    graph = main.graph_view_model()
    bar = window._search_bar
    head, root = (c.sha for c in committed_repo.get_all_history())
    qtbot.mouseClick(bar._filters, Qt.MouseButton.LeftButton)
    dialog = window._search_filters
    assert dialog._ref.findText("refs/heads/main") >= 0
    dialog._ref.setCurrentIndex(1)
    dialog._path.setText("hello.txt")
    dialog._author.setText("tester@example.com")
    dialog._text.setText("init: hello")
    dialog._limit.setValue(1)
    assert dialog._buttons.button(dialog._buttons.StandardButton.Ok).isDefault()
    assert not dialog._buttons.button(dialog._buttons.StandardButton.Reset).isDefault()
    with qtbot.waitSignal(graph.search_results_changed):
        qtbot.keyClick(dialog._text, Qt.Key.Key_Return)
    assert graph.search_has_more and graph.search_scanned == 1
    assert not main.selected_commit_sha() and bar._more.isVisible()
    assert bar._counter.text() == "0 in 1"
    with qtbot.waitSignal(graph.commit_revealed):
        qtbot.mouseClick(bar._more, Qt.MouseButton.LeftButton)
    assert main.selected_commit_sha() == root
    assert graph.search_scanned == 2 and not graph.search_has_more
    assert bar._counter.text() == "1 of 1" and bar._more.isHidden()
    rows = {row["sha"]: row for row in window._graph_table._rows}
    assert rows[head]["commit"]["parents"] == [root]
    with qtbot.waitSignal(graph.commit_revealed):
        bar.clear()
    assert main.selected_commit_sha() == head
    assert not bar.text() and bar._clear.isVisible()
    assert graph.search_query.refs == ("HEAD",)
    qtbot.mouseClick(bar._clear, Qt.MouseButton.LeftButton)
    assert not graph.search_query.has_filters and not graph.search_has_more
    assert not bar._counter.text() and bar._more.isHidden()


def test_older_match_keeps_nonmatching_parent_in_graph(qtbot, search_window, make_commit):
    window = search_window
    main = window.main_view_model()
    graph = main.graph_view_model()
    manager = main.repository_manager()
    parent, root = (c.sha for c in manager.get_all_history())
    head = make_commit("init: latest", parents=[manager.repo.head.target])
    graph.refresh_graph()
    with qtbot.waitSignal(graph.commit_revealed):
        window._search_bar.setText("init:")
    assert main.selected_commit_sha() == str(head)
    with qtbot.waitSignal(graph.commit_revealed):
        qtbot.keyClick(window._search_bar, Qt.Key.Key_Return)
    assert main.selected_commit_sha() == root
    rows = {row["sha"]: row for row in window._graph_table._rows}
    assert rows[str(head)]["commit"]["parents"] == [parent]
    assert rows[parent]["commit"]["parents"] == [root]
    assert graph.search_position(root) == (2, 2)


def test_filter_preset_save_restore_delete_and_date_validation(qtbot, search_window):
    window = search_window
    graph = window.main_view_model().graph_view_model()
    window._show_search_filters()
    dialog = window._search_filters
    dialog._author.setText("tester")
    dialog._ref.setCurrentText("refs/heads/main")
    dialog._since_on.setChecked(True)
    dialog._until_on.setChecked(True)
    dialog._since.setDate(QDate.currentDate().addDays(1))
    dialog.accept()
    assert dialog.isVisible() and "date" in dialog._feedback.text()
    dialog._since.setDate(QDate.currentDate().addDays(-2))
    dialog._limit.setValue(45)
    dialog._preset.setEditText("My changes")
    qtbot.mouseClick(dialog._save, Qt.MouseButton.LeftButton)
    data = load_config(window._config_path)["history_search_presets"]["My changes"]
    assert data["author"] == "tester" and data["refs"] == ["refs/heads/main"]
    assert data["limit"] == 45
    dialog.reject()
    window._show_search_filters()
    dialog = window._search_filters
    dialog._preset.setCurrentIndex(0)
    dialog._preset.activated.emit(0)
    assert dialog._author.text() == "tester" and dialog._limit.value() == 45
    assert dialog._since.date() == QDate.currentDate().addDays(-2)
    assert dialog._until.isEnabled()
    qtbot.mouseClick(dialog._delete, Qt.MouseButton.LeftButton)
    assert load_config(window._config_path)["history_search_presets"] == {}
    with qtbot.waitSignal(graph.commit_revealed):
        dialog.accept()
    assert graph.search_position(None) == (0, 2)
    assert window._search_bar._counter.text() == "1 of 2"


def test_continuation_does_not_replace_a_new_query(qtbot, search_window, monkeypatch):
    window = search_window
    graph = window.main_view_model().graph_view_model()
    bar = window._search_bar
    entered, release = Event(), Event()
    original = GraphViewModel._find_commits

    def find(manager, query, cursor):
        if cursor:
            entered.set()
            assert release.wait(5)
        return original(manager, query, cursor)

    monkeypatch.setattr(GraphViewModel, "_find_commits", staticmethod(find))
    with qtbot.waitSignal(graph.search_results_changed):
        graph.search_commits(HistoryQuery(text="init", limit=1))
    try:
        graph.load_more_search_results()
        qtbot.waitUntil(entered.is_set)
        with qtbot.waitSignal(graph.commit_revealed):
            bar.setText("world")
            qtbot.keyClick(bar, Qt.Key.Key_Return)
    finally:
        release.set()
    qtbot.waitUntil(lambda: not graph._search_loader._workers)
    assert graph.search_query.text == "world"
    assert graph.search_position(window.main_view_model().selected_commit_sha()) == (1, 1)
    assert graph.search_scanned == 1 and graph.search_has_more
