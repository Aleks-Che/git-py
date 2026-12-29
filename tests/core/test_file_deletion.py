"""Delete File must never expand a group or clobber new files during rollback."""
import hashlib
import os
from contextlib import contextmanager
from pathlib import Path

import pytest
from src.core.exceptions import GitError
from src.core.file_deletion import delete_files, review_deletion


def test_delete_regular_files_preserves_index(committed_repo):
    root = Path(committed_repo.path)
    index = Path(committed_repo.repo.path) / "index"
    original = index.read_bytes()
    extra = root / "empty.exe"
    extra.write_bytes(b"")
    paths = ["hello.txt", "empty.exe", "hello.txt"]
    review = review_deletion(committed_repo, paths)
    delete_files(committed_repo, review)
    assert not (root / "hello.txt").exists()
    assert not extra.exists()
    assert index.read_bytes() == original
    assert not list(index.parent.glob("delete-*"))


def test_midway_failure_rolls_back(committed_repo, monkeypatch):
    root = Path(committed_repo.path)
    original = (root / "hello.txt").read_bytes()
    extra = root / "extra"
    extra.write_bytes(b"extra")
    review = review_deletion(committed_repo, ["hello.txt", "extra"])
    rename = Path.rename

    def fail(source, target):
        if source == extra:
            raise OSError("locked")
        return rename(source, target)

    monkeypatch.setattr(Path, "rename", fail)
    with pytest.raises(GitError, match="locked"):
        delete_files(committed_repo, review)
    assert (root / "hello.txt").read_bytes() == original
    assert extra.read_bytes() == b"extra"


@pytest.mark.parametrize("size", [8, 8 * 1024 * 1024])
def test_same_size_and_mtime_edit_blocks_group(committed_repo, size):
    root = Path(committed_repo.path)
    original = (root / "hello.txt").read_bytes()
    extra = root / "extra"
    extra.write_bytes(b"a" * size)
    old = extra.stat()
    review = review_deletion(committed_repo, ["hello.txt", "extra"])
    with extra.open("r+b") as stream:
        stream.seek(size // 2)
        stream.write(b"b")
    os.utime(extra, ns=(old.st_atime_ns, old.st_mtime_ns))
    assert extra.stat().st_mtime_ns == old.st_mtime_ns
    with pytest.raises(GitError, match="changed"):
        delete_files(committed_repo, review)
    assert (root / "hello.txt").read_bytes() == original
    with extra.open("rb") as stream:
        stream.seek(size // 2)
        assert stream.read(1) == b"b"


def test_large_file_review_streams_entire_contents(committed_repo, monkeypatch):
    file = Path(committed_repo.path) / "large"
    block = bytes(range(256)) * 4096
    expected = hashlib.sha256()
    with file.open("wb") as stream:
        for _ in range(8):
            stream.write(block)
            expected.update(block)
    fdopen = os.fdopen
    reads = []

    @contextmanager
    def bounded_reader(*args, **kwargs):
        with fdopen(*args, **kwargs) as stream:
            read = stream.read

            def bounded_read(size=-1):
                assert 0 < size <= len(block)
                data = read(size)
                reads.append(len(data))
                return data

            stream.read = bounded_read
            yield stream

    monkeypatch.setattr(os, "fdopen", bounded_reader)
    review = review_deletion(committed_repo, ["large"])
    assert review.files[0].digest == expected.digest()
    assert sum(reads) == file.stat().st_size


@pytest.mark.parametrize("change", ["replace", "edit"])
def test_verify_file_descriptor_and_path_during_read(committed_repo, monkeypatch, change):
    file = Path(committed_repo.path) / "hello.txt"
    other = file.with_name("other")
    other.write_bytes(file.read_bytes())
    original_open = os.open

    def open_then_change(path, flags):
        if change == "replace":
            # Simulate another path being opened without requiring a Windows
            # handle that allows replacement of a file while open.
            return original_open(other, flags)
        descriptor = original_open(path, flags)
        try:
            file.write_bytes(b"new")
            return descriptor
        except Exception:
            os.close(descriptor)
            raise

    monkeypatch.setattr(os, "open", open_then_change)
    with pytest.raises(GitError, match="changed"):
        review_deletion(committed_repo, ["hello.txt"])
    assert file.exists()


def test_rename_error_after_move_restores_actual_files(committed_repo, monkeypatch):
    root = Path(committed_repo.path)
    extra = root / "extra"
    extra.write_bytes(b"extra")
    original = (root / "hello.txt").read_bytes()
    review = review_deletion(committed_repo, ["hello.txt", "extra"])
    rename = Path.rename

    def fail(source, target):
        result = rename(source, target)
        if source == extra:
            raise OSError("failure after moving")
        return result

    monkeypatch.setattr(Path, "rename", fail)
    with pytest.raises(GitError, match="failure after moving"):
        delete_files(committed_repo, review)
    assert (root / "hello.txt").read_bytes() == original
    assert extra.read_bytes() == b"extra"
    assert not list(Path(committed_repo.repo.path).glob("delete-*"))


@pytest.mark.parametrize("replacement", ["directory", "link", "linked-parent"])
def test_replaced_path_keeps_entire_group(committed_repo, tmp_path, replacement, monkeypatch):
    root = Path(committed_repo.path)
    original = (root / "hello.txt").read_bytes()
    parent = root / "sub"
    parent.mkdir()
    file = parent / "extra"
    file.write_bytes(b"extra")
    review = review_deletion(committed_repo, ["hello.txt", "sub/extra"])
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "extra").write_bytes(b"unrelated")
    file.unlink()
    if replacement == "directory":
        file.mkdir()
        (file / "new.txt").write_bytes(b"precious")
    else:
        link = file
        if replacement == "linked-parent":
            parent.rmdir()
            link = parent
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(outside), str(link))
        else:
            link.symlink_to(outside / "extra" if link == file else outside)
    original_open = os.open

    def reject_unsafe_path(path, *args, **kwargs):
        assert path != file, "Do not open a substituted path for hashing"
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", reject_unsafe_path)
    try:
        with pytest.raises(GitError):
            delete_files(committed_repo, review)
        assert (root / "hello.txt").read_bytes() == original
        assert (outside / "extra").read_bytes() == b"unrelated"
        if replacement == "directory":
            assert (file / "new.txt").read_bytes() == b"precious"
        else:
            assert link.exists()
    finally:
        if replacement != "directory" and os.name == "nt":
            link.rmdir()


def test_directory_substituted_at_rename_is_restored_intact(committed_repo, monkeypatch):
    root = Path(committed_repo.path)
    original = (root / "hello.txt").read_bytes()
    extra = root / "extra"
    extra.write_bytes(b"extra")
    review = review_deletion(committed_repo, ["hello.txt", "extra"])
    rename = Path.rename

    def substitute(source, target):
        if source == extra:
            source.unlink()
            source.mkdir()
            (source / "new.txt").write_bytes(b"precious")
        return rename(source, target)

    monkeypatch.setattr(Path, "rename", substitute)
    with pytest.raises(GitError):
        delete_files(committed_repo, review)
    assert (root / "hello.txt").read_bytes() == original
    assert (extra / "new.txt").read_bytes() == b"precious"
    assert not list(Path(committed_repo.repo.path).glob("delete-*"))


def test_changed_backup_stops_cleanup_and_preserves_edit(committed_repo, monkeypatch):
    root = Path(committed_repo.path)
    first = root / "hello.txt"
    extra = root / "extra"
    extra.write_bytes(b"extra")
    review = review_deletion(committed_repo, ["hello.txt", "extra"])
    rename = Path.rename
    moved = None

    def edit(source, target):
        nonlocal moved
        if source == first:
            moved = target
        if source == extra:
            moved.write_bytes(b"edited through open handle")
        return rename(source, target)

    monkeypatch.setattr(Path, "rename", edit)
    with pytest.raises(GitError, match="changed"):
        delete_files(committed_repo, review)
    assert first.read_bytes() == b"edited through open handle"
    assert extra.read_bytes() == b"extra"
    assert not list(Path(committed_repo.repo.path).glob("delete-*"))


def test_same_tick_edit_at_rename_is_restored(committed_repo, monkeypatch):
    root = Path(committed_repo.path)
    file = root / "hello.txt"
    file.write_bytes(b"before")
    review = review_deletion(committed_repo, ["hello.txt"])
    rename = Path.rename

    def edit(source, target):
        if source == file:
            old = source.stat()
            source.write_bytes(b"edited")
            os.utime(source, ns=(old.st_atime_ns, old.st_mtime_ns))
        return rename(source, target)

    monkeypatch.setattr(Path, "rename", edit)
    with pytest.raises(GitError, match="changed"):
        delete_files(committed_repo, review)
    assert file.read_bytes() == b"edited"
    assert not list(Path(committed_repo.repo.path).glob("delete-*"))


def test_rollback_does_not_overwrite_recreated_file(committed_repo, monkeypatch):
    root = Path(committed_repo.path)
    first = root / "hello.txt"
    original = first.read_bytes()
    extra = root / "extra"
    extra.write_bytes(b"extra")
    review = review_deletion(committed_repo, ["hello.txt", "extra"])
    rename = Path.rename

    def fail(source, target):
        if source == extra:
            first.write_bytes(b"new")
            raise OSError("locked")
        return rename(source, target)

    monkeypatch.setattr(Path, "rename", fail)
    with pytest.raises(GitError, match="Recover") as error:
        delete_files(committed_repo, review)
    assert first.read_bytes() == b"new"
    assert extra.read_bytes() == b"extra"
    [directory] = Path(committed_repo.repo.path).glob("delete-*")
    assert str(directory) in str(error.value)
    [backup] = directory.iterdir()
    assert backup.read_bytes() == original


@pytest.mark.parametrize("name", ["../other", ".git/index", ".", "", "hello.txt/"])
def test_invalid_delete_path(committed_repo, name):
    with pytest.raises(GitError):
        review_deletion(committed_repo, ["hello.txt", name])
    assert (Path(committed_repo.path) / "hello.txt").exists()
