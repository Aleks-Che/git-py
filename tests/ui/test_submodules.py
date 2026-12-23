"""F13: read-only navigation, explicit confirmations and pinned submodule checkouts."""
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
import src.core.submodule_operations as operations
import src.viewmodels.submodule_viewmodel as module
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QLabel, QLineEdit, QPlainTextEdit, QWidget
from src.core.repository import RepositoryManager
from src.core.submodules import SubmoduleInfo
from src.ui.widgets.submodule_panel import ReviewSubmoduleDialog, SubmoduleDialog
from src.utils.theme import DARK_THEME, stylesheet_for_theme
from src.viewmodels.main_viewmodel import MainViewModel


@pytest.fixture
def main(qtbot, tmp_path, committed_repo):
    main = MainViewModel(config_path=tmp_path / "submodules.json")
    main.set_repository(committed_repo)
    main.stop_worktree_refresh()
    return main


@pytest.fixture
def items(tmp_path):
    url = "https://example.invalid/tools/parser.git"
    lib = SubmoduleInfo(
        path="deps/parser", name="parser", url=url, config_url=url, origin_url=url,
        head_sha="a" * 40, index_sha="b" * 40, child_sha="c" * 40,
        child_path=str(tmp_path / "parser"), nested=True,
    )
    other = replace(
        lib, path="vendor/Тема", child_path=str(tmp_path / "theme"), branch="topic/demo",
        head_sha="d" * 40, child_sha="d" * 40, dirty=True,
    )
    pending = replace(
        lib, path="module-new", child_path="", child_sha="", config_url="", origin_url="",
        url="../api.git", resolved_url="https://example.invalid/api.git", nested=False,
    )
    return lib, other, pending


@pytest.fixture
def dialog(qtbot, main, monkeypatch, items):
    vm = main.submodules
    monkeypatch.setattr(module, "_read", lambda *_: items)
    vm.open()
    dialog = SubmoduleDialog(vm)
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitExposed(dialog)
    return dialog


def _select(vm, item):
    vm.items = (item,)
    vm.select_submodule(0)


def test_preview_and_path_filter_do_not_leave_an_invisible_action_target(
    dialog, main, items, monkeypatch,
):
    panel = dialog.panel
    vm = main.submodules
    lib, theme, _ = items
    assert panel._tree.topLevelItemCount() == 3
    assert panel._head.text() == lib.head_sha and panel._index.text() == lib.index_sha
    assert panel._child.text() == lib.child_sha
    assert "Detached HEAD" in panel._summary.text() and "Staged gitlink" in panel._summary.text()
    assert "Contains submodules" in panel._summary.text()
    assert panel._update.isEnabled() and not panel._init.isEnabled()
    panel._filter.setText("ТЕМА")
    assert vm.selected is theme and panel._tree.topLevelItem(0).isHidden()
    assert "topic/demo" in panel._summary.text()
    assert not panel._update.isEnabled() and panel._update.toolTip()
    assert panel._open.isEnabled()
    update, open_item = Mock(), Mock()
    monkeypatch.setattr(vm, "update_submodule", update)
    monkeypatch.setattr(vm, "open_submodule", open_item)
    panel._filter.setText("absent")
    assert "No paths" in panel._empty.text()
    assert not any(b.isEnabled() for b in (panel._init, panel._update, panel._open, panel._compare))
    panel._open.click()
    panel._update.click()
    open_item.assert_not_called()
    update.assert_not_called()
    vm.open(lib.path)
    assert panel._filter.text() == "" and panel._path.text() == lib.path
    panel._tree.clearSelection()
    assert not panel._open.isEnabled() and not panel._update.isEnabled()
    assert panel._right.currentWidget() is panel._empty


def test_switch_tab_and_compare_actions_receive_only_the_selected_snapshot(
    dialog, main, items, monkeypatch, qtbot,
):
    panel = dialog.panel
    vm = main.submodules
    lib, theme, _ = items
    opened, compare = Mock(), Mock()
    monkeypatch.setattr(vm, "open_submodule", opened)
    monkeypatch.setattr(vm, "compare_submodule", compare)
    vm.set_open_paths([theme.child_path])
    panel._tree.setCurrentItem(panel._tree.topLevelItem(1))
    assert vm.selected is theme and panel._open.text() == "Switch to tab"
    qtbot.keyClick(panel._tree, Qt.Key.Key_Return)
    opened.assert_called_once_with(theme)
    panel._tree.setCurrentItem(panel._tree.topLevelItem(0))
    assert panel._open.text() == "Open in tab" and vm.selected is lib
    assert panel._pairs.count() == 3
    panel._pairs.setCurrentIndex(1)
    vm.state_changed.emit()
    assert panel._pairs.currentIndex() == 1
    panel._compare.click()
    compare.assert_called_once_with(lib, lib.index_sha, lib.child_sha)


def test_conflicting_gitlinks_and_unavailable_pair_do_not_hide_available_comparisons(
    dialog, main, items, monkeypatch,
):
    panel = dialog.panel
    vm = main.submodules
    item = replace(
        items[0], index_sha="", conflict=True, base_sha="1" * 64, ours_sha="2" * 64,
        theirs_sha="3" * 64, missing_shas=("3" * 64,),
    )
    _select(vm, item)
    assert panel._base.isVisible() and panel._base.text() == item.base_sha
    assert panel._ours.text() == item.ours_sha and panel._theirs.text() == item.theirs_sha
    assert "externally" in panel._notice.text()
    assert not panel._init.isEnabled() and not panel._update.isEnabled()
    assert vm.can_compare and panel._pairs.isEnabled()
    assert not panel._compare.isEnabled() and "missing" in panel._compare_note.text()
    panel._pairs.setCurrentIndex(1)
    assert panel._compare.isEnabled() and panel._compare_note.isHidden()
    compare = Mock()
    monkeypatch.setattr(vm, "compare_submodule", compare)
    panel._compare.click()
    compare.assert_called_once_with(item, item.base_sha, item.ours_sha)
    _select(vm, items[0])
    assert panel._base.isHidden() and panel._theirs.isHidden()


def test_masked_addresses_in_fields_tooltips_and_confirmation_details(
    dialog, main, items, qtbot,
):
    panel = dialog.panel
    item = replace(
        items[0],
        url="https://secret-name:secret-pass@example.invalid/lib?secret-token#secret-frag",
        config_url="ssh://secret-user@example.invalid/repo",
        origin_url="https://secret-other@origin.invalid/lib",
        resolved_url="https://secret-local@resolved.invalid/lib",
    )
    _select(main.submodules, item)
    assert panel._url.text() == "https://example.invalid/lib"
    assert panel._config_url.text() == "ssh://example.invalid/repo"
    assert panel._origin_url.text() == "https://origin.invalid/lib"
    assert panel._resolved.text() == "https://resolved.invalid/lib"
    assert "URL" in panel._notice.text() and not panel._update.isEnabled()
    for action in ("init", "update"):
        review = ReviewSubmoduleDialog(item, action)
        qtbot.addWidget(review)
        for surface in (review, dialog):
            strings = [w.toolTip() for w in surface.findChildren(QWidget)]
            strings += [w.text() for w in surface.findChildren(QLabel)]
            strings += [w.text() for w in surface.findChildren(QLineEdit)]
            strings += [w.toPlainText() for w in surface.findChildren(QPlainTextEdit)]
            assert "secret-" not in "\n".join(strings)
        assert "Undo" in review._warning.text() and review._cancel.isDefault()


@pytest.mark.parametrize("action", ["init", "update"])
def test_cancel_stale_refresh_and_explicit_consent_for_the_reviewed_item(
    action, dialog, main, items, monkeypatch,
):
    vm = main.submodules
    panel = dialog.panel
    item = items[2] if action == "init" else items[0]
    _select(vm, item)
    button = getattr(panel, "_" + action)
    submit = Mock()
    monkeypatch.setattr(vm, action + "_submodule", submit)

    def cancel(review):
        assert not review._confirm.isDefault()
        details = review._details.toPlainText()
        assert item.path in details
        if action == "init":
            assert item.resolved_url in details and "../api.git" in details
            assert "does not download" in review._description.text()
        else:
            assert item.display_config_url in details and item.index_sha in details
            assert "detached HEAD" in review._description.text()
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(ReviewSubmoduleDialog, "exec", cancel)
    button.click()
    submit.assert_not_called()

    def stale(_review):
        _select(vm, replace(item))
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(ReviewSubmoduleDialog, "exec", stale)
    button.click()
    submit.assert_not_called()
    monkeypatch.setattr(ReviewSubmoduleDialog, "exec", lambda *_: QDialog.DialogCode.Accepted)
    button.click()
    submit.assert_called_once_with(vm.selected)
    assert submit.call_args.args[0] is vm.selected


def test_missing_commit_and_dirty_or_ignored_checkout_show_safe_guidance(dialog, main, items):
    vm = main.submodules
    panel = dialog.panel
    lib = items[0]
    _select(vm, replace(lib, missing_shas=(lib.index_sha,), target_exists=False))
    assert "missing" in panel._notice.text().lower()
    assert not panel._compare.isEnabled() and panel._update.isEnabled()
    for flag in ("dirty", "ignored"):
        _select(vm, replace(lib, **{flag: True}))
        assert "Preserve" in panel._notice.text()
        assert not panel._update.isEnabled() and panel._open.isEnabled()
    _select(vm, replace(lib, issue="Cannot use <untrusted folder>"))
    assert panel._notice.textFormat() == Qt.TextFormat.PlainText
    assert "<untrusted folder>" in panel._notice.text() and not panel._update.isEnabled()


def test_inactive_busy_empty_and_persisted_layout(qtbot, main, monkeypatch):
    vm = main.submodules
    dialog = SubmoduleDialog(vm, {
        "submodule_window_size": [760, 470], "splitter_sizes": {"submodule": [350, 370]},
    })
    qtbot.addWidget(dialog)
    dialog.setStyleSheet(stylesheet_for_theme(DARK_THEME))
    dialog.show()
    assert not dialog.isVisible()
    monkeypatch.setattr(module, "_read", lambda *_: ())
    vm.open()
    dialog.show()
    qtbot.waitExposed(dialog)
    panel = dialog.panel
    assert panel._empty.isVisible() and "No direct" in panel._empty.text()
    assert panel._refresh.isEnabled() and not panel._open.isEnabled()
    vm.mutating = True
    vm.state_changed.emit()
    assert panel._progress.isVisible()
    assert not panel._refresh.isEnabled() and not panel._close.isEnabled()
    assert not dialog.close() and dialog.isVisible()
    vm.mutating = False
    vm.state_changed.emit()
    config = {}
    dialog.save_layout(config)
    assert config["submodule_window_size"] == [760, 470]
    assert config["splitter_sizes"]["submodule"] == panel._splitter.sizes()
    panel._close.click()
    assert not vm.active and not dialog.isVisible()


@pytest.mark.parametrize("submodule_history", ["sha1", "sha256"], indirect=True)
def test_live_init_registers_only_update_pins_index_and_comparison_opens_child(
    qtbot, submodule_history, tmp_path, monkeypatch,
):
    root, git, bare, first, second = submodule_history
    monkeypatch.setattr(operations, "_ALLOW_FILE_TRANSPORT", True)
    main = MainViewModel(config_path=tmp_path / "submodule-live.json")
    main.set_repository(RepositoryManager(str(root)))
    main.stop_worktree_refresh()
    vm = main.submodules
    vm.open("deps/lib")
    dialog = SubmoduleDialog(vm)
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitExposed(dialog)
    panel = dialog.panel
    child = root / "deps" / "lib"
    assert panel._init.isEnabled() and not panel._update.isEnabled(), vm.error
    assert panel._index.text() == first and not panel._child.text()
    monkeypatch.setattr(ReviewSubmoduleDialog, "exec", lambda *_: QDialog.DialogCode.Accepted)
    panel._init.click()
    assert git("config", "submodule.deps/lib.url") == bare.as_posix()
    assert not (child / "lib.txt").exists()
    assert panel._update.isEnabled() and not panel._init.isEnabled(), vm.error
    panel._update.click()
    assert panel._open.isEnabled() and not panel._update.isEnabled(), vm.error
    assert git("-C", "deps/lib", "rev-parse", "HEAD") == first
    # The checkout follows the child's EOL settings, including CRLF on Windows.
    assert vm.selected.detached and (child / "lib.txt").read_text(encoding="utf-8") == "one\n"
    with qtbot.waitSignal(vm.opened, timeout=1000) as opened:
        panel._open.click()
    assert Path(opened.args[0]) == child
    git("update-index", "--cacheinfo", "160000", second, "deps/lib")
    panel._refresh.click()
    assert panel._compare.isEnabled() and panel._update.isEnabled(), vm.error
    with qtbot.waitSignal(vm.compared, timeout=1000) as compared:
        panel._compare.click()
    assert Path(compared.args[0]) == child and compared.args[1:] == [first, second]
    (child / "lib.txt").write_bytes(b"keep this edit\n")
    panel._refresh.click()
    assert vm.selected.dirty and not panel._update.isEnabled()
    assert (child / "lib.txt").read_bytes() == b"keep this edit\n"
    assert not main.command_processor().can_undo
