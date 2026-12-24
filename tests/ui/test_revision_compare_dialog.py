"""Real graph gestures and modeless comparison without a checkout."""

from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QApplication
from src.ui.main_window import MainWindow
from src.ui.widgets.diff_view_widget import DiffViewWidget
from src.ui.widgets.graph_panel import _row_sha
from src.utils.config import load_config


@pytest.mark.parametrize("metadata", [
    "Binary files a/file.bin and b/file.bin differ",
    "similarity index 100%\nrename from a.txt\nrename to b.txt",
    "old mode 100644\nnew mode 100755",
])
def test_revision_preview_preserves_metadata_without_a_hunk(qtbot, metadata):
    preview = DiffViewWidget()
    qtbot.addWidget(preview)
    preview.show_revision_patch(f"diff --git a/a b/b\n{metadata}\n")
    assert metadata in preview.toPlainText()


@pytest.fixture
def comparison(qtbot, committed_repo, tmp_path):
    repo = committed_repo.repo
    head = repo.head.peel()
    parent = head.parents[0]
    side = repo.TreeBuilder(parent.tree)
    side.insert("added.txt", repo.create_blob(b"new path\n"), 0o100644)
    other = repo.create_commit(
        "refs/heads/side", head.author, head.committer, "side", side.write(), [parent.id],
    )
    root = Path(committed_repo.path)
    (root / "hello.txt").write_bytes(b"staged")
    committed_repo.stage_file("hello.txt")
    (root / "hello.txt").write_bytes(b"working")
    window = MainWindow(config_path=tmp_path / "compare.json")
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    window.set_repository(committed_repo)
    return window, str(head.id), str(other)


def _action(graph, sha, name):
    menu = graph._build_node_menu(sha, "commit")
    return next(action for action in menu.actions() if action.text().startswith(name))


def test_compare_branches_filter_swap_and_close(qtbot, comparison, committed_repo, tmp_path):
    window, left, right = comparison
    graph = window._graph_table
    repo = committed_repo.repo
    previous = graph.selected_sha(), graph._scroll_offset
    tree = repo.index.write_tree()
    _action(graph, left, "Select for comparison").trigger()
    _action(graph, right, "Compare with selected").trigger()
    vm = window._comparison
    dialog = window._compare_dialog
    assert dialog.isVisible() and not dialog.isModal()
    qtbot.waitUntil(lambda: bool(vm.patch))
    assert (vm.left, vm.right) == (left, right)
    assert left in dialog._direction.toolTip() and right in dialog._direction.toolTip()
    assert dialog._proxy.rowCount() == 2
    assert not dialog._diff._toolbar.isVisible()
    assert dialog._diff.line_action_mode() is None
    dialog._filter.setText("m")  # M is the status of hello.txt, not part of either path.
    assert dialog._proxy.rowCount() == 0
    assert not dialog._diff.toPlainText()
    dialog._filter.setText("HELLO")
    qtbot.waitUntil(lambda: "-hello, world" in vm.patch)
    assert dialog._proxy.rowCount() == 1
    assert "hello, world" in dialog._diff.toPlainText()
    dialog._filter.setText("unknown")
    assert dialog._proxy.rowCount() == 0
    assert not dialog._diff.toPlainText()
    dialog._filter.setText("added")
    qtbot.waitUntil(lambda: "+new path" in vm.patch)
    dialog._swap.click()
    qtbot.waitUntil(lambda: "-new path" in vm.patch)
    assert (vm.left, vm.right) == (right, left)
    assert dialog._proxy.index(0, 0).data() == "D   added.txt"
    dialog.resize(950, 590)
    dialog.close()
    assert not vm.first_sha and not vm.files
    assert (graph.selected_sha(), graph._scroll_offset) == previous
    assert str(repo.head.target) == left and repo.head.shorthand == "main"
    assert repo.index.write_tree() == tree
    assert (Path(committed_repo.path) / "hello.txt").read_bytes() == b"working"
    assert not (Path(committed_repo.path) / "added.txt").exists()
    assert not window._main_vm.command_processor().can_undo
    window.close()
    assert load_config(tmp_path / "compare.json")["revision_compare_window_size"] == [950, 590]


@pytest.mark.parametrize("ref", ["", "refs/heads/main"])
def test_ctrl_click_then_switch_repository(qtbot, comparison, ref):
    window, left, right = comparison
    graph = window._graph_table
    stale_action = _action(graph, right, "Select for comparison")
    if ref:
        window._left_panel.comparison_start_requested.emit(left, ref)
    else:
        _action(graph, left, "Select for comparison").trigger()
    row = next(i for i, data in enumerate(graph._rows) if _row_sha(data) == right)
    try:
        qtbot.mouseClick(
            graph, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier,
            QPoint(graph._dividers[1] + 15, int(graph._row_y(row) + 10)),
        )
    finally:
        # QTest.mouseClick leaves the modifier active for later offscreen clicks.
        qtbot.keyRelease(graph, Qt.Key.Key_Control)
    assert not QApplication.keyboardModifiers() & Qt.KeyboardModifier.ControlModifier
    assert window._comparison.right == right
    assert window._comparison.first_ref == ref
    previous, dialog = window._comparison, window._compare_dialog
    window.set_repository(None)
    stale_action.trigger()
    assert not dialog.isVisible() and previous.first_sha is None
    assert window._compare_dialog is None
    assert window._comparison.first_sha is None
    assert not window._comparison.files


def test_parent_and_range_actions(comparison, committed_repo, qtbot):
    window, head, other = comparison
    graph = window._graph_table
    _action(graph, head, "Compare with parent").trigger()
    vm = window._comparison
    assert vm.left == str(committed_repo.repo.head.peel().parent_ids[0])
    assert vm.right == head
    menu = graph._build_multi_select_menu([head, other])
    next(a for a in menu.actions() if a.text() == "Compare two commits").trigger()
    qtbot.waitUntil(lambda: bool(vm.patch))
    assert (vm.left, vm.right) == (other, head)
    assert len(vm.files) == 2


def test_only_compare_with_selected_inherits_a_pinned_ref(qtbot, comparison, committed_repo):
    window, head, other = comparison
    graph, vm = window._graph_table, window._comparison
    root = committed_repo.repo.head.peel().parents[0]
    committed_repo.repo.create_branch("same-sha", root)
    pin = window._left_panel.comparison_start_requested
    pin.emit(str(root.id), "refs/heads/same-sha")
    _action(graph, head, "Compare with selected").trigger()
    qtbot.waitUntil(lambda: bool(vm.patch))
    assert vm.first_ref == "refs/heads/same-sha" and vm.has_branches
    _action(graph, head, "Compare with parent").trigger()
    qtbot.waitUntil(lambda: bool(vm.patch))
    assert vm.left == str(root.id) and not vm.has_branches and not vm.first_ref
    assert not window._compare_dialog._refresh_branches.isVisible()

    pin.emit(other, "refs/heads/side")
    menu = graph._build_multi_select_menu([head, other])
    next(a for a in menu.actions() if a.text() == "Compare two commits").trigger()
    qtbot.waitUntil(lambda: bool(vm.patch))
    assert vm.left == other and not vm.has_branches and not vm.first_ref
    assert not window._compare_dialog._refresh_branches.isVisible()


def test_compare_with_second_parent_uses_its_exact_sha(comparison, committed_repo, qtbot):
    window, head, other = comparison
    repo = committed_repo.repo
    current = repo[head]
    merge = repo.create_commit(
        "refs/heads/merge-demo", current.author, current.committer, "example merge",
        current.tree_id, [current.id, repo[other].id],
    )
    window._main_vm.graph_view_model().refresh_graph()
    # Keep the owning Qt menu alive while triggering its nested action.
    menu = window._graph_table._build_node_menu(str(merge), "commit")
    action = next(a for a in menu.actions() if a.text() == "Compare with parent")
    parents = action.menu()
    assert len(parents.actions()) == 2
    parents.actions()[1].trigger()
    vm = window._comparison
    qtbot.waitUntil(lambda: bool(vm.patch))
    assert (vm.left, vm.right) == (other, str(merge))
    assert {file.status for file in vm.files} == {"M", "D"}
    assert str(repo.head.target) == head


def test_root_and_series_including_root(qtbot, comparison, committed_repo):
    window, head, _ = comparison
    root = str(committed_repo.repo.head.peel().parents[0].id)
    graph = window._graph_table
    _action(graph, root, "Compare with empty tree").trigger()
    vm, dialog = window._comparison, window._compare_dialog
    qtbot.waitUntil(lambda: "+hello" in vm.patch)
    assert vm.mode == "root" and vm.left is None and vm.right == root
    assert "Empty tree" in dialog._direction.text()
    assert not dialog._swap.isVisible() and not dialog._mode.isEnabled()
    menu = graph._build_multi_select_menu([head, root])
    next(a for a in menu.actions() if a.text() == "Compare series result").trigger()
    qtbot.waitUntil(lambda: "+hello, world" in vm.patch)
    assert vm.mode == "summary" and vm.base is None
    assert dialog._mode.isEnabled()
    dialog._mode.setCurrentIndex(dialog._mode.findData("touched"))
    qtbot.waitUntil(lambda: "-hello" in vm.patch)
    assert vm.mode == "touched" and dialog._occurrences.count() == 2
    assert dialog._occurrences.isVisible()
    assert dialog._proxy.index(0, 0).data() == "2×   hello.txt"
    dialog._occurrences.setCurrentIndex(1)
    qtbot.waitUntil(lambda: "+hello" in vm.patch and "world" not in vm.patch)
    assert root in dialog._occurrences.toolTip()
    assert not dialog._diff._toolbar.isVisible()


def test_series_error_can_switch_to_individual_paths(qtbot, comparison):
    window, head, other = comparison
    menu = window._graph_table._build_multi_select_menu([head, other])
    next(a for a in menu.actions() if a.text() == "Compare series result").trigger()
    vm, dialog = window._comparison, window._compare_dialog
    qtbot.waitUntil(lambda: "continuous" in vm.error)
    assert not vm.files and not dialog._diff.toPlainText()
    assert vm.error in dialog._status.text()
    dialog._mode.setCurrentIndex(dialog._mode.findData("touched"))
    qtbot.waitUntil(lambda: bool(vm.patch))
    assert len(vm.files) == 2
    assert not vm.error
    assert {row.path for row in vm.files} == {"hello.txt", "added.txt"}


def test_tree_and_base_modes_with_branch_movement(qtbot, comparison, committed_repo):
    window, head, side = comparison
    repo = committed_repo.repo
    root = str(repo.head.peel().parents[0].id)
    window._compare_commits(head, side, "refs/heads/main", "refs/heads/side")
    vm, dialog = window._comparison, window._compare_dialog
    qtbot.waitUntil(lambda: bool(vm.patch))
    assert len(vm.files) == 2 and dialog._refresh_branches.isVisible()
    assert "main" in dialog._details.text() and "side" in dialog._details.text()
    dialog._mode.setCurrentIndex(dialog._mode.findData("base"))
    qtbot.waitUntil(lambda: bool(vm.patch))
    assert vm.mode == "base" and vm.base == root and len(vm.files) == 1
    assert root in dialog._direction.toolTip()
    assert "+new path" in vm.patch
    dialog._swap.click()
    qtbot.waitUntil(lambda: "+hello, world" in vm.patch)
    assert vm.first_ref == "refs/heads/side" and vm.right == head
    repo.lookup_reference("refs/heads/side").set_target(repo.head.target)
    window._main_vm.branch_panel_view_model().refresh()
    qtbot.waitUntil(lambda: bool(vm.branch_notice))
    assert vm.left == side and vm.base == root
    assert "+hello, world" in vm.patch and vm.branch_notice in dialog._details.text()
    dialog._refresh_branches.click()
    qtbot.waitUntil(lambda: vm.left == head and not vm.files_busy)
    assert vm.base == head and not vm.files and not vm.branch_notice
    assert not vm.patch and not dialog._diff.toPlainText()
