"""Both decoded sides belong to one selection and stale pairs cannot replace it."""
from __future__ import annotations

import threading
from pathlib import Path

import pytest
from PySide6.QtGui import QColor
from src.core.exceptions import GitError
from src.core.image_diff import ImageBytes, ImagePair
from src.utils.image_preview import ImageDiff, ImageSide, decode_image
from src.viewmodels import main_viewmodel
from src.viewmodels.image_diff_viewmodel import decode_image_diff, load_revision_image_diff
from src.viewmodels.main_viewmodel import MainViewModel


def _svg(color="blue", width=40, height=20):
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}">'
        f'<rect width="10" height="10" fill="{color}"/></svg>'
    ).encode()


def test_alpha_different_sizes_and_per_side_decode_errors(qapp):
    good = ImageBytes("new.svg", "After", _svg())
    small = ImageBytes("old.svg", "Before", _svg("red", 20, 10))
    both = decode_image_diff(ImagePair(small, good))
    assert both.before.preview.image.width() == 20
    assert both.after.preview.image.width() == 40
    assert both.before.preview.image.pixelColor(0, 0) == QColor("red")
    assert both.after.preview.image.pixelColor(30, 0).alpha() == 0
    corrupt = ImageBytes("bad.png", "Before", b"not an image")
    pair = decode_image_diff(ImagePair(corrupt, good))
    assert "Cannot display" in pair.before.error and not pair.before.preview
    assert pair.after.preview.byte_size == len(good.data)
    missing = decode_image_diff(ImagePair(ImageBytes(None, "Before"), small))
    assert missing.before.path is None and not missing.before.error
    assert missing.after.preview


def test_big_images_fail_before_decode_without_discarding_the_other_version(qapp, monkeypatch):
    from src.utils import image_preview

    monkeypatch.setattr(image_preview, "MAX_IMAGE_PIXELS", 500)
    pair = decode_image_diff(ImagePair(
        ImageBytes("a.svg", "Before", _svg(width=10, height=10)),
        ImageBytes("a.svg", "After", _svg(width=40, height=40)),
    ))
    assert pair.before.preview and "decode limit" in pair.after.error
    monkeypatch.setattr(image_preview, "MAX_IMAGE_BYTES", 16)
    with pytest.raises(GitError, match="input limit"):
        decode_image(_svg())


def test_revision_image_pair_reports_missing_file_separately(qapp, committed_repo):
    repo = committed_repo.repo
    file = Path(repo.workdir) / "icon.svg"
    file.write_bytes(_svg())
    repo.index.add(file.name)
    repo.index.write()
    head = repo.head.peel()
    sha = str(repo.create_commit(
        "HEAD", head.author, head.author, "image", repo.index.write_tree(), [head.id],
    ))
    pair = load_revision_image_diff(
        committed_repo.path, str(head.id), sha, "missing.svg", "icon.svg",
    )
    assert pair.before.error and not pair.before.preview
    assert pair.after.preview.image.pixelColor(0, 0) == QColor("blue")


@pytest.mark.parametrize("asynchronous", [False, True])
def test_wip_selection_uses_pair_signal_and_can_return_to_single_preview(
    qtbot, committed_repo, asynchronous,
):
    vm = MainViewModel(async_enabled=asynchronous)
    vm.set_repository(committed_repo)
    file = Path(committed_repo.path) / "image.svg"
    file.write_bytes(_svg("red"))
    committed_repo.repo.index.add(file.name)
    committed_repo.repo.index.write()
    file.write_bytes(_svg("blue"))
    vm.set_image_diff_enabled(True)
    singles = []
    vm.file_image_ready.connect(lambda *args: singles.append(args))
    with qtbot.waitSignal(vm.image_diff_ready, timeout=5000) as signal:
        vm.commit_panel_view_model().select_file(file.name)
    path, pair, error = signal.args
    assert path == file.name and not error and not singles
    assert pair.before.preview.image.pixelColor(0, 0) == QColor("red")
    assert pair.after.preview.image.pixelColor(0, 0) == QColor("blue")
    vm.set_image_diff_enabled(False)
    with qtbot.waitSignal(vm.file_image_ready, timeout=5000):
        vm.request_file_image(file.name)
    assert len(singles) == 1
    qtbot.waitUntil(lambda: not vm._active_workers and not vm._image_diff_loader._workers)
    vm.close_repository()


@pytest.mark.parametrize("change", ["new-side", "cancel", "repository", "text", "new-commit"])
def test_late_pair_is_ignored_when_context_changes(qtbot, committed_repo, monkeypatch, change):
    vm = MainViewModel(async_enabled=True)
    vm.set_repository(committed_repo)
    vm.set_image_diff_enabled(True)
    active, results, errors = [], [], []
    vm.image_diff_ready.connect(lambda *args: results.append(args))
    vm.error_occurred.connect(errors.append)
    vm.activity_changed.connect(active.append)
    started, release = threading.Event(), threading.Event()
    gui_thread = threading.get_ident()

    def load(_root, path, *, staged, **kwargs):
        assert threading.get_ident() != gui_thread
        if staged:
            started.set()
            assert release.wait(5)
            if change == "repository":
                raise GitError("late failure")
        version = "stale" if staged else "new"
        return ImageDiff(ImageSide(path, version), ImageSide(path, version))

    monkeypatch.setattr(main_viewmodel, "load_file_image_diff", load)
    try:
        vm.request_file_image("icon.png", staged=True)
        qtbot.waitUntil(started.is_set)
        if change == "new-side":
            vm.request_file_image("icon.png")
            qtbot.waitUntil(lambda: bool(results))
        elif change == "cancel":
            vm.cancel_file_image()
        elif change == "repository":
            vm.close_repository()
        elif change == "text":
            vm.commit_panel_view_model().select_file(None)
        else:
            vm.set_selected_commit(committed_repo.head_info()[0])
    finally:
        release.set()
        qtbot.waitUntil(lambda: not vm._image_diff_loader._workers, timeout=5000)
    assert not errors
    assert active == [True, False]
    if change == "new-side":
        assert len(results) == 1 and results[0][1].before.version == "new"
    else:
        assert not results
