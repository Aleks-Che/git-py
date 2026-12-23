"""F11 patch review sessions use independent repositories and immutable, unabridged input."""
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest
import src.viewmodels.patch_viewmodel as module
from src.core.exceptions import GitError
from src.viewmodels.main_viewmodel import MainViewModel
from src.viewmodels.patch_viewmodel import PatchPreview, PatchViewModel


@pytest.fixture
def main(committed_repo, tmp_path):
    main = MainViewModel(config_path=tmp_path / "patches.json")
    main.set_repository(committed_repo)
    main.stop_worktree_refresh()
    return main


def _addition(data: bytes) -> bytes:
    lines = data.splitlines(keepends=True)
    return (
        b"diff --git a/new.txt b/new.txt\nnew file mode 100644\n"
        b"--- /dev/null\n+++ b/new.txt\n"
        + f"@@ -0,0 +1,{len(lines)} @@\n".encode()
        + b"".join(b"+" + line for line in lines)
    )


def test_staged_unstaged_and_revision_exports_keep_the_full_selection(main, committed_repo):
    vm = main.patches
    file = Path(committed_repo.path) / "hello.txt"
    file.write_bytes(b"index\n")
    repo = committed_repo.repo
    repo.index.add("hello.txt")
    repo.index.write()
    file.write_bytes(b"worktree\n")
    vm.open()
    assert vm.can_save and not vm.can_apply
    assert b"+index\n" in vm.preview.data and b"+worktree\n" not in vm.preview.data
    vm.open("unstaged")
    assert b"-index\n+worktree\n" in vm.preview.data
    vm.open("commit")
    current = vm.preview.data
    assert b"+hello, world" in current
    vm.open("compare", "HEAD~1", "HEAD")
    assert vm.preview.data == current
    vm.open("compare", "", str(repo.head.target))
    assert b"new file" in vm.preview.data and b"+hello, world" in vm.preview.data
    assert file.read_bytes() == b"worktree\n"


def test_clipped_export_preserves_long_lines_binary_bytes_and_destination_version(
    main, monkeypatch, tmp_path,
):
    vm = main.patches
    original = b"+\xff\r\n" + b"X" * 300_000 + b"\ntail\n"
    monkeypatch.setattr(module, "export_patch", lambda *_: original)
    vm.open("commit")
    preview = vm.preview
    assert preview.truncated and "tail" not in preview.text
    target = tmp_path / "файл.patch"
    target.write_bytes(b"previous")
    asked = []
    vm.replacement_requested.connect(lambda *args: asked.append(args))
    vm.save(str(target), preview)
    assert target.read_bytes() == b"previous"
    path, reviewed, version = asked.pop()
    assert reviewed is preview
    target.write_bytes(b"another program wrote this")
    vm.save(path, reviewed, version=version)
    assert "changed" in vm.error and target.read_bytes() == b"another program wrote this"
    vm.save(path, reviewed)
    vm.save(path, reviewed, version=asked.pop()[2])
    assert vm.message and target.read_bytes() == original
    vm.open("commit")
    destination = tmp_path / "stale.patch"
    vm.save(str(destination), preview)
    assert not destination.exists() and "preview changed" in vm.error.lower()


@pytest.mark.parametrize("target", ["index", "worktree"])
def test_apply_all_bytes_of_clipped_preview_to_one_target_and_undo(
    main, committed_repo, tmp_path, target,
):
    vm = main.patches
    destination = Path(committed_repo.path) / "new.txt"
    path = tmp_path / "добавить.patch"
    data = b"first\n" * 4_050 + "Привет\n".encode()
    path.write_bytes(_addition(data))
    vm.open("import", path=str(path), target=target)
    assert vm.can_apply and not vm.can_save, vm.error
    assert vm.preview.check.target == target and vm.preview.check.paths == ("new.txt",)
    assert vm.preview.truncated and "Привет" not in vm.preview.text
    assert not destination.exists()
    submitted = []
    vm.submitted.connect(lambda: submitted.append(True))
    vm.submit(vm.preview)
    assert submitted == [True], vm.error
    repo = committed_repo.repo
    repo.index.read()
    if target == "index":
        assert repo[repo.index["new.txt"].id].data == data and not destination.exists()
    else:
        assert destination.read_bytes() == data and "new.txt" not in repo.index
    main.undo()
    repo.index.read()
    assert "new.txt" not in repo.index and not destination.exists()


def test_failed_check_keeps_inspectable_preview_and_disables_apply(main, tmp_path):
    vm = main.patches
    errors = []
    vm.error_occurred.connect(errors.append)
    path = tmp_path / "bad.patch"
    path.write_bytes(_addition(b"bad\n").replace(b"new.txt", b"../escape"))
    vm.open("import", path=str(path))
    assert not vm.can_save and not vm.can_apply and vm.preview.check is None
    assert "../escape" in vm.preview.text and errors == [vm.error]
    assert not (tmp_path / "escape").exists()


def test_changed_file_or_target_during_confirmation_cannot_reach_the_command(
    main, tmp_path, monkeypatch,
):
    vm = main.patches
    apply = Mock(return_value=True)
    monkeypatch.setattr(main, "apply_patch", apply)
    path = tmp_path / "add.patch"
    path.write_bytes(_addition(b"addition\n"))
    vm.open("import", path=str(path))
    previous = vm.preview
    vm.open("import", path=str(path), target="index")
    assert vm.can_apply, vm.error
    vm.submit(previous)
    assert "changed" in vm.error and not apply.called
    path.write_bytes(_addition(b"changed\n"))
    vm.submit(vm.preview)
    assert "changed" in vm.error and not vm.can_apply and not apply.called
    vm.refresh()
    assert vm.can_apply, vm.error
    confirmed = vm.preview
    vm.submit(confirmed)
    vm.submit(confirmed)
    apply.assert_called_once_with(path.read_bytes(), confirmed.check)


@pytest.mark.parametrize("block", ["editor", "busy", "conflict", "closed"])
def test_apply_blocked_when_main_state_changes(main, monkeypatch, block):
    vm = main.patches
    preview = PatchPreview("import", b"raw", "text", False, "local", check=Mock())
    monkeypatch.setattr(module, "_read", lambda *_: preview)
    apply = Mock()
    monkeypatch.setattr(main, "apply_patch", apply)
    vm.open("import", path=preview.path)
    assert vm.can_apply
    if block == "editor":
        main.commit_panel_view_model().file_editor.active = True
    elif block == "busy":
        monkeypatch.setattr(main, "is_busy", lambda: True)
    elif block == "conflict":
        monkeypatch.setattr(main, "conflict_state", lambda: {"operation": "merge"})
    else:
        vm.close()
    assert not vm.can_apply
    vm.submit(preview)
    apply.assert_not_called()


def test_series_export_includes_both_ends_and_import_submits_the_exact_mailbox(
    main, tmp_path, monkeypatch,
):
    vm = main.patches
    vm.open("series", "HEAD~1", "HEAD")
    assert vm.can_save, vm.error
    path = tmp_path / "mail.mbox"
    vm.save(str(path), vm.preview)
    data = path.read_bytes()
    assert b"init: hello" in data and b"greet the world" in data
    vm.open("am", path=str(path))
    assert vm.can_apply and not vm.can_save, vm.error
    plan = vm.preview.check
    assert plan.branch == "main" and plan.subjects == ("init: hello", "greet the world")
    assert plan.notice and plan.paths == ("hello.txt",)
    start = Mock(side_effect=(False, True))
    monkeypatch.setattr(main, "start_patch_series", start)
    vm.submit(vm.preview)
    assert not vm.busy and vm.error
    vm.submit(vm.preview)
    start.assert_called_with(data, plan)
    assert vm.busy and start.call_count == 2


@pytest.mark.parametrize("action", ["new", "close", "switch"])
def test_late_read_is_ignored_when_the_session_changes(qtbot, main, action, monkeypatch):
    vm = PatchViewModel(main)
    started, release = threading.Event(), threading.Event()

    def delayed(root, source, *_):
        if source == "staged":
            started.set()
            assert release.wait(5)
            raise GitError("stale worker error")
        return PatchPreview(source, b"current", "current", False)

    monkeypatch.setattr(module, "_read", delayed)
    vm.open()
    try:
        qtbot.waitUntil(started.is_set)
        assert vm.loading and not vm.can_save
        if action == "new":
            vm.open("commit")
            qtbot.waitUntil(lambda: vm.can_save)
        elif action == "close":
            vm.close()
        else:
            main.set_repository(None)
    finally:
        release.set()
        qtbot.waitUntil(lambda: not vm._loader._workers)
    assert not vm.error and not vm.busy
    if action == "new":
        assert vm.preview.source == "commit"
    else:
        assert vm.preview is None


def test_saving_disallows_parallel_save_and_new_preview(qtbot, main, monkeypatch, tmp_path):
    vm = PatchViewModel(main)
    started, release = threading.Event(), threading.Event()
    real = module.save_patch_file

    def delayed(repo, *args, **kwargs):
        assert repo is not main.repository_manager()
        started.set()
        assert release.wait(5)
        real(repo, *args, **kwargs)

    monkeypatch.setattr(module, "save_patch_file", delayed)
    vm.open("commit")
    qtbot.waitUntil(lambda: vm.can_save)
    preview = vm.preview
    target = tmp_path / "first.patch"
    other = tmp_path / "second.patch"
    vm.save(str(target), preview)
    try:
        qtbot.waitUntil(started.is_set)
        assert vm.saving and not vm.can_save
        vm.save(str(other), preview)
        vm.open("staged")
        assert vm.preview is preview
    finally:
        release.set()
        qtbot.waitUntil(lambda: not vm._writer._workers and not vm._loader._workers)
    assert target.read_bytes() == preview.data
    assert not other.exists() and not vm.saving


def test_stale_file_verification_never_starts_command_in_another_tab(
    qtbot, main, tmp_path, monkeypatch,
):
    vm = PatchViewModel(main)
    started, release = threading.Event(), threading.Event()
    path = tmp_path / "add.patch"
    path.write_bytes(_addition(b"checked\n"))

    def delayed(_preview):
        started.set()
        assert release.wait(5)

    apply = Mock(return_value=True)
    monkeypatch.setattr(main, "apply_patch", apply)
    monkeypatch.setattr(module, "_verify", delayed)
    vm.open("import", path=str(path))
    qtbot.waitUntil(lambda: vm.can_apply)
    vm.submit(vm.preview)
    try:
        qtbot.waitUntil(started.is_set)
        assert vm.verifying and not vm.can_apply
        main.set_repository(None)
    finally:
        release.set()
        qtbot.waitUntil(lambda: not vm._loader._workers)
    assert not vm.active and vm.preview is None and not vm.busy
    apply.assert_not_called()
