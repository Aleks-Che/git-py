"""Temporary graph and tree actions must not outlive their menus."""
from types import SimpleNamespace

from PySide6.QtCore import QEvent, QPoint, QTimer
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMenu
from shiboken6 import isValid
from src.core.models import BranchInfo
from src.ui.main_window import MainWindow


def test_repeated_context_menus_release_actions_and_preserve_shared_ones(qapp, qtbot, monkeypatch):
    window = MainWindow()
    qtbot.addWidget(window)
    graph, tree = window._graph_table, window._left_panel
    shared = QAction("Shared", tree)
    permanent = QMenu(window)
    permanent.addAction(shared)
    repo = SimpleNamespace(branches=[BranchInfo("main"), BranchInfo("topic")])
    monkeypatch.setattr(tree, "_main_vm", SimpleNamespace(repository_manager=lambda: repo))
    monkeypatch.setattr(tree, "itemAt", lambda pos: tree.topLevelItem(0))
    monkeypatch.setattr(tree, "_context_menu_actions", lambda item: [
        shared, tree._merge_into_submenu("main"), *tree._drop_actions("main", "topic"),
    ])
    monkeypatch.setattr(graph, "_hit_test_commit", lambda x, y: "abc")

    def close_menu():
        for menu in window.findChildren(QMenu):
            if menu.isVisible():
                menu.close()

    chip = {"display": "main", "full_name": "main", "is_remote": False}
    for _ in range(3):
        graph._selected_shas = []
        QTimer.singleShot(0, close_menu)
        graph._on_context_menu(QPoint())
        graph._selected_shas = ["abc", "def"]
        QTimer.singleShot(0, close_menu)
        graph._on_context_menu(QPoint())
        QTimer.singleShot(0, close_menu)
        graph._show_branch_context_menu(chip, QPoint())
        QTimer.singleShot(0, close_menu)
        tree._on_context_menu(QPoint())
        qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert isValid(shared) and permanent.actions() == [shared]
        assert tree.findChildren(QAction) == [shared]
        assert not graph.findChildren(QAction)
        assert not tree.findChildren(QMenu) and not graph.findChildren(QMenu)
