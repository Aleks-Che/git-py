"""Exercise review tools via the real main window, index, and pinned revisions."""
from pathlib import Path

import pytest
from PySide6.QtGui import QColor
from src.ui.main_window import MainWindow
from src.ui.widgets.diff_view_widget import DiffViewMode, DiffViewWidget
from src.ui.widgets.split_diff_widget import SplitDiffWidget
from src.utils.config import load_config, normalize_config
from src.viewmodels.graph_viewmodel import WIP_SHA


@pytest.fixture
def review(qtbot, tmp_path, committed_repo):
    window = MainWindow(tmp_path / "review.json")
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    window.set_repository(committed_repo)
    window._main_vm.stop_worktree_refresh()
    return window


def _snapshot(repo, files, parent=None):
    head = repo.head.peel()
    tree = repo.TreeBuilder()
    for path, data in files.items():
        tree.insert(path, repo.create_blob(data), 0o100644)
    parents = [parent] if parent else []
    return repo.create_commit(None, head.author, head.committer, "review", tree.write(), parents)


def _svg(colour: str) -> bytes:
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="90">'
        f'<rect width="100" height="90" fill="{colour}"/></svg>'
    ).encode()


def _index_data(repo):
    return repo[repo.index["hello.txt"].id].data.replace(b"\r\n", b"\n")


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("full", [False, True])
def test_real_line_actions_use_original_git_rows(qtbot, committed_repo, review, split, full):
    repo = committed_repo.repo
    worktree = Path(repo.workdir) / "hello.txt"
    worktree.write_bytes(b"hello, world\nfirst\nsecond\nlast\n")
    vm = review._main_vm
    vm.set_selected_commit(WIP_SHA)
    panel = vm.commit_panel_view_model()
    panel.refresh_status()
    view = review._diff_view
    view.set_split_enabled(split)
    if full:
        view.set_view_mode(DiffViewMode.FULL_DOCUMENT)

    def apply(staged):
        panel.select_file("hello.txt", staged=staged)
        qtbot.waitUntil(lambda: view.has_changes_only() and not view.is_loading())
        if full:
            assert view.has_full_document()
        editor = view.findChild(SplitDiffWidget).right if split else view._editor
        assert editor.isVisible()
        block = next(i for i, line in enumerate(editor._line_info) if line.text == "+second")
        editor.request_line_action(block)
        qtbot.waitUntil(lambda: not vm.is_busy())

    initial = _index_data(repo)
    apply(False)
    assert _index_data(repo) == initial + b"second\n"
    apply(True)
    assert _index_data(repo) == initial
    vm.undo()
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert _index_data(repo) == initial + b"second\n"
    assert worktree.read_bytes() == b"hello, world\nfirst\nsecond\nlast\n"
    panel.select_file(None)


def test_filtered_wip_blocks_line_file_and_group_mutations_only_while_active(
    qtbot, review, committed_repo,
):
    repo = committed_repo.repo
    path = Path(repo.workdir) / "hello.txt"
    path.write_bytes(b"hello, world\nstaged\n")
    committed_repo.stage_file(path.name)
    path.write_bytes(b"hello,   world\nstaged\nextra\n")
    vm = review._main_vm
    vm.set_selected_commit(WIP_SHA)
    panel = vm.commit_panel_view_model()
    panel.refresh_status()
    panel.select_file(path.name)
    view = review._diff_view
    qtbot.waitUntil(view.has_changes_only)
    line = next(line for line in view._editor._line_info if line.text == "+extra")
    before = repo.index.write_tree(), path.read_bytes()
    view.set_ignore_whitespace(True)
    ui = review._right_panel._commit_input
    buttons = (ui._stage_all_button, ui._unstage_all_button, ui._discard_all_button)
    assert all(not button.isEnabled() for button in buttons)
    for files in (ui._unstaged_list, ui._staged_list):
        assert not files._delegate.staging_enabled
        for selected in ([path.name], [path.name, "another"]):
            menu = files._build_context_menu(selected)
            actions = [item for item in menu.actions()
                       if item.text().startswith(("Stage", "Unstage", "Discard"))]
            assert len(actions) == 2 and not any(item.isEnabled() for item in actions)
    view.line_action_requested.emit(line)
    vm.stage_file(path.name)
    vm.unstage_file(path.name)
    vm.stage_all_unstaged()
    vm.unstage_all_staged()
    assert vm.prepare_discard([path.name]) is None
    assert not vm.command_processor().can_undo
    assert (repo.index.write_tree(), path.read_bytes()) == before
    view.set_ignore_whitespace(False)
    assert all(button.isEnabled() for button in buttons)
    view.set_ignore_whitespace(True)
    panel.select_file(None)
    assert not vm.diff_preferences.wip_filtered and all(b.isEnabled() for b in buttons)


def test_revision_full_split_swap_and_layout_persistence(qtbot, review, committed_repo, tmp_path):
    repo = committed_repo.repo
    start = b"start\n" + 25 * b"context\n"
    a = _snapshot(repo, {"readme.txt": start + b"old title\n"})
    b = _snapshot(repo, {"readme.txt": start + b"new title\n"}, a)
    review._compare_commits(str(a), str(b))
    dialog = review._compare_dialog
    vm = review._comparison
    qtbot.waitUntil(lambda: bool(vm.patch))
    assert not vm.full_patch and " start" not in vm.patch
    view = dialog._diff
    view.set_split_enabled(True)
    assert review._diff_view.split_enabled()
    view.set_view_mode(DiffViewMode.FULL_DOCUMENT)
    qtbot.waitUntil(view.has_full_document)
    split = view.findChild(SplitDiffWidget)
    assert " start" in split.left.toPlainText()
    assert "new title" in split.right.toPlainText()
    dialog._swap.click()
    qtbot.waitUntil(lambda: "old title" in split.right.toPlainText() and view.has_full_document())
    view.set_ignore_whitespace(True)
    assert not review._main_vm.diff_preferences.wip_filtered
    dialog.close()
    assert not view.ignore_whitespace()
    review.close()
    config = load_config(tmp_path / "review.json")
    assert config["diff_split"] is True
    assert "ignore_whitespace" not in config


def test_two_images_switch_to_text_and_back_without_checkout(
    qtbot, review, committed_repo, tmp_path,
):
    repo = committed_repo.repo
    before = repo.head.target, repo.index.write_tree()
    a = _snapshot(repo, {"art.svg": _svg("red"), "note": b"before\n"})
    b = _snapshot(repo, {"art.svg": _svg("blue"), "note": b"after\n"}, a)
    c = _snapshot(repo, {"renamed.svg": _svg("blue"), "note": b"after\n"}, b)
    review._compare_commits(str(a), str(b))
    dialog = review._compare_dialog
    viewer = dialog._image_view
    qtbot.waitUntil(lambda: viewer.pair() is not None, timeout=10000)
    assert viewer.isVisible() and not dialog._diff.isVisible()
    assert viewer.pair().before.preview.image.pixelColor(5, 5) == QColor("red")
    assert viewer.pair().after.preview.image.pixelColor(5, 5) == QColor("blue")
    viewer.set_mode("swipe")
    assert review._image_view.mode() == "swipe"
    dialog._filter.setText("note")
    qtbot.waitUntil(lambda: "+after" in dialog._diff.toPlainText())
    assert viewer.pair() is None and not viewer.isVisible()
    dialog._filter.clear()
    review._compare_commits(str(b), str(c))
    qtbot.waitUntil(lambda: viewer.pair() is not None, timeout=10000)
    assert viewer.pair().before.path == "art.svg" and viewer.pair().after.path == "renamed.svg"
    dialog._swap.click()
    qtbot.waitUntil(lambda: viewer.pair() is not None, timeout=10000)
    assert viewer.pair().before.path == "renamed.svg" and viewer.pair().after.path == "art.svg"
    review._compare_root(str(a))
    qtbot.waitUntil(lambda: viewer.pair() is not None, timeout=10000)
    assert viewer.pair().before.path is None
    assert viewer.pair().after.preview.image.pixelColor(5, 5) == QColor("red")
    assert (repo.head.target, repo.index.write_tree()) == before and not repo.status()
    dialog.close()
    assert viewer.pair() is None
    review.close()
    assert load_config(tmp_path / "review.json")["image_diff_mode"] == "swipe"


def test_unknown_review_settings_use_safe_defaults():
    bad = normalize_config({"diff_split": "true", "image_diff_mode": "unknown"})
    assert bad["diff_split"] is False
    assert bad["image_diff_mode"] == "two_up"


@pytest.mark.parametrize("split", [False, True])
def test_large_patch_highlights_follow_the_viewport_and_release_old_cursors(qtbot, split):
    view = DiffViewWidget()
    qtbot.addWidget(view)
    view.set_split_enabled(split)
    view.resize(960, 450)
    view.show()
    qtbot.waitExposed(view)
    view.set_diff("@@ -0,0 +1,8000 @@\n" + "".join(f"+value {i}\n" for i in range(8000)))
    editor = view.findChild(SplitDiffWidget).right if split else view._editor
    scroll = editor.verticalScrollBar()
    for offset in (0, scroll.maximum() // 2, scroll.maximum(), 0):
        scroll.setValue(offset)
        highlights = editor.extraSelections()
        assert 0 < len(highlights) < 512
        blocks = {selection.cursor.blockNumber() for selection in highlights}
        assert editor.firstVisibleBlock().blockNumber() + 1 in blocks
        if split:
            assert view.findChild(SplitDiffWidget).left.verticalScrollBar().value() == offset
    view.clear()
    assert not editor.extraSelections()
