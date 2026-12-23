"""Pinned revisions, lazy patch reads and cancellation across comparison sessions."""
from threading import Event

import pytest
from src.core.exceptions import GitError
from src.core.revision_diff import RevisionFile
from src.utils.image_preview import ImageDiff, ImageSide
from src.viewmodels import revision_compare_viewmodel as compare_module
from src.viewmodels.revision_compare_viewmodel import RevisionCompareViewModel

LEFT = "a" * 40
RIGHT = "b" * 40
OTHER = "c" * 40
RENAME = RevisionFile("R", "before", "after")
ADDED = RevisionFile("A", None, "new")


def _session(*, asynchronous=True):
    vm = RevisionCompareViewModel(async_enabled=asynchronous)
    vm.set_repository("repo")
    vm.select_first(LEFT)
    return vm


def test_full_document_is_lazy_cached_and_preserves_a_compact_patch_on_failure(qtbot, monkeypatch):
    vm = _session(asynchronous=False)
    calls = []

    def patch(*args, full_document=False):
        calls.append((args, full_document))
        if len(calls) == 2:
            raise GitError("preview limit")
        return "all lines" if full_document else "changed lines"

    monkeypatch.setattr(compare_module, "compare_revisions", lambda *_: [RENAME, ADDED])
    monkeypatch.setattr(compare_module, "revision_patch", patch)
    vm.compare_with(RIGHT)
    assert not vm.full_patch and len(calls) == 1
    vm.request_full_document()
    assert vm.error == "preview limit" and vm.patch == "changed lines" and not vm.patch_busy
    vm.request_full_document()
    vm.request_full_document()
    assert vm.full_patch == "all lines" and not vm.error
    assert calls == [(("repo", LEFT, RIGHT, RENAME), full) for full in (False, True, True)]
    vm.select_file(1)
    assert not vm.full_patch


@pytest.mark.parametrize("delay", ["image", "document"])
def test_late_image_or_full_document_never_replaces_next_selection(qtbot, monkeypatch, delay):
    entered, release = Event(), Event()
    picture = RevisionFile("R", "before.png", "after.png")
    vm = _session()

    def delayed():
        entered.set()
        assert release.wait(10)

    def image(*args):
        assert args == ("repo", LEFT, RIGHT, "before.png", "after.png")
        delayed()
        return ImageDiff(ImageSide("before.png", "A"), ImageSide("after.png", "B"))

    def patch(*args, full_document=False):
        if full_document:
            delayed()
            return "obsolete"
        return args[-1].new_path

    first = picture if delay == "image" else RENAME
    monkeypatch.setattr(compare_module, "compare_revisions", lambda *_: [first, ADDED])
    monkeypatch.setattr(compare_module, "load_revision_image_diff", image)
    monkeypatch.setattr(compare_module, "revision_patch", patch)
    try:
        vm.compare_with(RIGHT)
        if delay == "document":
            qtbot.waitUntil(lambda: vm.patch == "after")
            vm.request_full_document()
        qtbot.waitUntil(entered.is_set)
        vm.select_file(1)
        qtbot.waitUntil(lambda: vm.patch == "new")
    finally:
        release.set()
    qtbot.waitUntil(lambda: not vm._patch_loader._workers)
    assert vm.patch == "new" and not vm.full_patch and not vm.error
    assert vm.image_pair is None and vm.image_path is None


def test_real_commits_swap_and_equal_trees(qtbot, committed_repo):
    head, root = (commit.sha for commit in committed_repo.get_all_history())
    vm = RevisionCompareViewModel()
    vm.set_repository(committed_repo.path)
    vm.select_first(root)
    vm.compare_with(head)
    qtbot.waitUntil(lambda: not vm.files_busy and not vm.patch_busy)
    assert vm.selected_index == 0 and vm.files[0].new_path == "hello.txt"
    assert vm.patch.splitlines()[-2:] == ["-hello", "+hello, world"]
    vm.swap()
    qtbot.waitUntil(lambda: not vm.files_busy and not vm.patch_busy)
    assert (vm.left, vm.right, vm.first_sha) == (head, root, head)
    assert vm.patch.splitlines()[-2:] == ["-hello, world", "+hello"]
    vm.compare_with(head)
    qtbot.waitUntil(lambda: not vm.files_busy)
    assert not vm.error and not vm.files and not vm.patch and vm.selected_index == -1


def test_full_shas_and_lazy_patch_retry(qtbot, monkeypatch):
    vm = RevisionCompareViewModel(async_enabled=False)
    vm.set_repository("repo")
    errors = []
    vm.error_occurred.connect(errors.append)
    vm.select_first("HEAD")
    assert vm.first_sha is None and errors
    vm.select_first("A" * 64)
    vm.compare_with("deadbee")
    assert vm.left is None and vm.right is None
    reads = []

    def patch(root, left, right, file):
        reads.append((root, left, right, file))
        if len(reads) == 2:
            raise GitError("patch unavailable")
        return file.new_path

    monkeypatch.setattr(compare_module, "compare_revisions", lambda *_: [RENAME, ADDED])
    monkeypatch.setattr(compare_module, "revision_patch", patch)
    vm.compare_with("b" * 64)
    assert reads == [("repo", "a" * 64, "b" * 64, RENAME)]
    assert vm.patch == "after"
    vm.select_file(0)
    vm.select_file(-1)
    assert len(reads) == 1
    vm.select_file(1)
    assert vm.error == errors[-1] == "patch unavailable"
    assert not vm.patch and not vm.patch_busy and vm.selected_index == 1
    vm.select_file(1)
    assert vm.patch == "new" and not vm.error
    vm.set_repository("repo")
    assert vm.first_sha is vm.left is vm.right is None
    assert not vm.files and not vm.patch and vm.selected_index == -1


@pytest.mark.parametrize("change", ["swap", "pair", "close", "reopen"])
def test_late_files_cannot_replace_new_session(qtbot, monkeypatch, change):
    entered, release = Event(), Event()
    vm = _session()
    errors = []
    vm.error_occurred.connect(errors.append)

    def compare(root, left, right):
        if (left, right) == (LEFT, RIGHT):
            entered.set()
            assert release.wait(5)
            if change == "swap":
                raise GitError("stale comparison error")
            return [RENAME]
        return [ADDED]

    monkeypatch.setattr(compare_module, "compare_revisions", compare)
    monkeypatch.setattr(compare_module, "revision_patch", lambda *args: args[-1].new_path)
    try:
        vm.compare_with(RIGHT)
        qtbot.waitUntil(entered.is_set)
        assert vm.files_busy and not vm.files
        if change == "swap":
            vm.swap()
        elif change == "pair":
            vm.compare_with(OTHER)
        elif change == "close":
            vm.close()
        else:
            vm.set_repository("repo")
        qtbot.waitUntil(lambda: not vm.files_busy and not vm.patch_busy)
    finally:
        release.set()
    qtbot.waitUntil(lambda: not vm._files_loader._workers and not vm._patch_loader._workers)
    assert not vm.error and not errors
    if change in {"swap", "pair"}:
        assert vm.patch == "new" and vm.files == (ADDED,)
        expected = (RIGHT, LEFT) if change == "swap" else (LEFT, OTHER)
        assert (vm.left, vm.right) == expected
    else:
        assert vm.first_sha is vm.left is vm.right is None
        assert not vm.files and not vm.patch


@pytest.mark.parametrize("change", ["file", "pair", "close", "switch"])
def test_late_patch_cannot_replace_new_preview(qtbot, monkeypatch, change):
    entered, release = Event(), Event()
    vm = _session()

    def patch(root, left, right, file):
        if right == RIGHT and file == RENAME:
            entered.set()
            assert release.wait(5)
            return "stale"
        return file.new_path

    monkeypatch.setattr(compare_module, "compare_revisions", lambda *_: [RENAME, ADDED])
    monkeypatch.setattr(compare_module, "revision_patch", patch)
    try:
        vm.compare_with(RIGHT)
        qtbot.waitUntil(entered.is_set)
        assert vm.patch_busy and not vm.files_busy and not vm.patch
        if change == "file":
            vm.select_file(1)
        elif change == "pair":
            vm.compare_with(OTHER)
        elif change == "close":
            vm.close()
        else:
            vm.set_repository("another")
        qtbot.waitUntil(lambda: not vm.files_busy and not vm.patch_busy)
    finally:
        release.set()
    qtbot.waitUntil(lambda: not vm._patch_loader._workers)
    assert vm.patch == {"file": "new", "pair": "after"}.get(change, "")
    assert not vm.error


def test_failed_comparison_is_not_an_empty_diff(qtbot, monkeypatch):
    def fail(*args):
        raise GitError("cannot read trees")

    monkeypatch.setattr(compare_module, "compare_revisions", fail)
    vm = _session()
    with qtbot.waitSignal(vm.error_occurred) as error:
        vm.compare_with(RIGHT)
    assert error.args == [vm.error] == ["cannot read trees"]
    assert not vm.files_busy and not vm.patch_busy and not vm.files


def test_late_merge_base_cannot_overwrite_two_trees(qtbot, monkeypatch):
    entered, release = Event(), Event()
    vm = _session()

    def base(*args):
        entered.set()
        assert release.wait(5)
        return OTHER

    monkeypatch.setattr(compare_module, "merge_base", base)
    monkeypatch.setattr(compare_module, "compare_revisions", lambda *_: [ADDED])
    monkeypatch.setattr(compare_module, "revision_patch", lambda _, left, *_args: left)
    try:
        vm.compare_with(RIGHT, from_base=True)
        qtbot.waitUntil(entered.is_set)
        vm.set_mode("trees")
        qtbot.waitUntil(lambda: vm.patch == LEFT)
    finally:
        release.set()
    qtbot.waitUntil(lambda: not vm._files_loader._workers)
    assert vm.base == LEFT and vm.mode == "trees" and vm.patch == LEFT


def test_branch_advances_during_tree_read_and_is_only_refreshed_explicitly(
    qtbot, committed_repo, monkeypatch,
):
    repo = committed_repo.repo
    latest, initial = (c.sha for c in committed_repo.get_all_history())
    branch = repo.create_branch("topic", repo[initial])
    entered, release = Event(), Event()
    compare = compare_module.compare_revisions

    def slow_comparison(*args):
        entered.set()
        assert release.wait(5)
        return compare(*args)

    monkeypatch.setattr(compare_module, "compare_revisions", slow_comparison)
    vm = RevisionCompareViewModel()
    vm.set_repository(repo.workdir)
    vm.select_first(initial, "refs/heads/topic")
    try:
        vm.compare_with(latest, "refs/heads/main")
        qtbot.waitUntil(entered.is_set)
        branch.set_target(repo.head.target)
    finally:
        release.set()
    qtbot.waitUntil(lambda: bool(vm.branch_notice and vm.patch))
    assert vm.left == initial and "+hello, world" in vm.patch
    vm.check_branches(refresh=True)
    qtbot.waitUntil(lambda: vm.left == latest and not vm.files_busy)
    assert not vm.files and not vm.patch
    repo.branches.delete("topic")
    vm.check_branches(refresh=True)
    qtbot.waitUntil(lambda: "no longer exists" in vm.branch_notice)
    assert vm.left == latest and not vm.error
