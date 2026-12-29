"""Nested local and remote refs keep their identity throughout tree interactions."""
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt
from src.ui.widgets import reference_tree
from src.ui.widgets.branch_drag import LOCAL_BRANCH, REMOTE_BRANCH, read_branch_mime
from src.ui.widgets.left_panel import _ROLE_IS_GROUP, _ROLE_KIND, _ROLE_NAME, LeftPanel
from src.viewmodels.main_viewmodel import MainViewModel


@pytest.fixture
def branch_tree(qtbot, committed_repo):
    repo = committed_repo.repo
    head = repo.head.peel()
    repo.create_branch("team/ui/fix", head.parents[0])
    repo.create_branch("team/ui/tool", head)
    repo.create_branch("other/ui/fix", head)
    repo.create_branch("origin/ui/local", head)
    repo.references.create("refs/remotes/origin/ui/fix", head.id)

    vm = MainViewModel()
    panel = LeftPanel(vm.branch_panel_view_model(), vm)
    qtbot.addWidget(panel)
    panel.resize(420, 750)
    vm.set_repository(committed_repo)
    panel.show()
    return panel, vm


def _folder(parent, path):
    for part in path.split("/"):
        matches = [
            parent.child(i) for i in range(parent.childCount())
            if parent.child(i).text(0) == part
        ]
        assert len(matches) == 1, (path, part)
        parent = matches[0]
        assert parent.data(0, _ROLE_IS_GROUP) is True
        assert parent.data(0, _ROLE_KIND) is None
    return parent


def test_nested_branch_clicks_use_full_ref(qtbot, branch_tree, committed_repo, monkeypatch):
    panel, vm = branch_tree
    folder = _folder(panel._group_local, "team/ui")
    assert folder.parent().isExpanded() and folder.isExpanded()
    assert folder.childCount() == 2
    assert not panel._group_remote.isExpanded()
    leaf = panel._find_child(folder, LOCAL_BRANCH, "team/ui/fix")
    assert leaf is not None and leaf.parent() is folder
    checkout = Mock()
    monkeypatch.setattr(vm, "request_checkout_branch", checkout)

    point = panel.visualItemRect(leaf).center()
    assert panel.itemAt(point) is leaf
    qtbot.mouseClick(panel.viewport(), Qt.MouseButton.LeftButton, pos=point)
    assert vm.selected_commit_sha() == committed_repo.head_commit.parents[0]
    checkout.assert_not_called()
    panel.itemDoubleClicked.emit(leaf, 0)
    checkout.assert_called_once_with("team/ui/fix")


def test_refresh_keeps_expansion_by_scope_and_path_and_restores_selection(branch_tree):
    panel, vm = branch_tree
    local = panel._group_local
    remote = panel._group_remote
    panel.itemClicked.emit(_folder(local, "team/ui"), 0)
    assert not _folder(local, "team/ui").isExpanded()
    _folder(local, "origin/ui").setExpanded(False)
    remote.setExpanded(True)
    _folder(remote, "origin").setExpanded(True)
    _folder(remote, "origin/ui").setExpanded(True)
    panel.setCurrentItem(panel._find_child(local, LOCAL_BRANCH, "other/ui/fix"))

    vm.branch_panel_view_model().refresh()

    local = panel._group_local
    remote = panel._group_remote
    assert not _folder(local, "team/ui").isExpanded()
    assert _folder(local, "other/ui").isExpanded()
    assert not _folder(local, "origin/ui").isExpanded()
    assert remote.isExpanded() and _folder(remote, "origin/ui").isExpanded()
    assert panel.currentItem().data(0, _ROLE_NAME) == "other/ui/fix"
    assert panel.currentItem().isSelected()


def test_nested_drag_uses_full_names_and_rejects_folders(branch_tree):
    panel, _ = branch_tree
    folder = _folder(panel._group_local, "team/ui")
    local = panel._find_child(folder, LOCAL_BRANCH, "team/ui/fix")
    remote_folder = _folder(panel._group_remote, "origin/ui")
    remote = panel._find_child(remote_folder, REMOTE_BRANCH, "origin/ui/fix")
    for leaf, name, kind in (
        (local, "team/ui/fix", LOCAL_BRANCH),
        (remote, "origin/ui/fix", REMOTE_BRANCH),
    ):
        assert leaf.flags() & Qt.ItemFlag.ItemIsDragEnabled
        assert read_branch_mime(panel.mimeData([leaf])) == (name, kind)
        assert panel._on_drop(name, kind, folder) == []
    assert panel.mimeData([folder]) is None
    actions = panel._on_drop("origin/ui/fix", REMOTE_BRANCH, local)
    assert actions[0].text() == "Merge origin/ui/fix into team/ui/fix"


def test_folder_names_do_not_activate_lazy_catalogs(branch_tree, committed_repo, monkeypatch):
    panel, vm = branch_tree
    worktrees, submodules = Mock(), Mock()
    monkeypatch.setattr(vm.worktrees, "set_expanded", worktrees)
    monkeypatch.setattr(vm.submodules, "set_expanded", submodules)
    repo = committed_repo.repo
    repo.create_branch("Worktrees/Submodules/topic", repo.head.peel())
    vm.branch_panel_view_model().refresh()

    for path in ("Worktrees/Submodules", "Worktrees"):
        folder = _folder(panel._group_local, path)
        folder.setExpanded(False)
        folder.setExpanded(True)
    worktrees.assert_not_called()
    submodules.assert_not_called()
    assert not panel._group_worktrees.isExpanded()
    assert not panel._group_submodules.isExpanded()


def test_flat_view_preserves_folder_state_and_selection_across_refresh(
    branch_tree, committed_repo,
):
    panel, vm = branch_tree
    _folder(panel._group_local, "other/ui").setExpanded(False)
    panel._group_remote.setExpanded(True)
    _folder(panel._group_remote, "origin").setExpanded(True)
    _folder(panel._group_remote, "origin/ui").setExpanded(True)
    panel.setCurrentItem(panel._find_child(panel._group_local, LOCAL_BRANCH, "team/ui/fix"))

    def check_flat():
        local = panel._group_local
        rows = [local.child(i) for i in range(local.childCount())]
        assert all(row.data(0, _ROLE_KIND) == LOCAL_BRANCH for row in rows)
        assert sorted(row.data(0, _ROLE_NAME) for row in rows) == sorted(
            committed_repo.repo.branches.local
        )
        assert panel.currentItem().text(0) == "team/ui/fix"
        assert panel.currentItem().isSelected()
        remote = panel._group_remote
        assert remote.isExpanded()
        folder = _folder(remote, "origin/ui")
        assert folder.isExpanded()
        assert folder.child(0).data(0, _ROLE_NAME) == "origin/ui/fix"

    panel.set_branch_view_mode("flat")
    check_flat()
    repo = committed_repo.repo
    repo.create_branch("team/ui/extra", repo.head.peel())
    vm.branch_panel_view_model().refresh()
    check_flat()

    panel.set_branch_view_mode("folders")
    assert not _folder(panel._group_local, "other/ui").isExpanded()
    folder = _folder(panel._group_local, "team/ui")
    assert folder.isExpanded() and folder.childCount() == 3
    assert panel.currentItem().parent() is folder
    assert panel.currentItem().data(0, _ROLE_NAME) == "team/ui/fix"
    assert panel.currentItem().isSelected()
    assert _folder(panel._group_remote, "origin/ui").isExpanded()


def test_flat_drag_distinguishes_branches_with_same_basename(branch_tree, monkeypatch):
    panel, vm = branch_tree
    panel.set_branch_view_mode("flat")
    source = panel._find_child(panel._group_local, LOCAL_BRANCH, "team/ui/fix")
    target = panel._find_child(panel._group_local, LOCAL_BRANCH, "other/ui/fix")
    assert source.flags() & Qt.ItemFlag.ItemIsDragEnabled
    payload = read_branch_mime(panel.mimeData([source]))
    assert payload == ("team/ui/fix", LOCAL_BRANCH)
    merge = Mock()
    monkeypatch.setattr(vm, "merge_branch", merge)
    actions = panel._on_drop(*payload, target)
    actions[0].trigger()
    merge.assert_called_once_with("team/ui/fix", target="other/ui/fix", no_ff=True)


def test_flat_rows_paint_full_names_on_one_level(branch_tree, monkeypatch):
    panel, _ = branch_tree
    labels = {}
    draw = reference_tree._label

    def capture(painter, rect, text, color):
        labels[text] = rect.left()
        return draw(painter, rect, text, color)

    monkeypatch.setattr(reference_tree, "_label", capture)
    panel.set_branch_view_mode("flat")
    panel.viewport().grab()
    assert labels["team/ui/fix"] == labels["other/ui/fix"] == labels["main"]
    labels.clear()
    panel.set_branch_view_mode("folders")
    panel.viewport().grab()
    assert "team/ui/fix" not in labels
    assert labels["fix"] > labels["main"]
