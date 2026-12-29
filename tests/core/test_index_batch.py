"""Batch staging must preserve every path and conflict outside the selection."""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest
from src.core import index_batch
from src.core.exceptions import GitError
from src.core.index_batch import change_index
from src.core.operations import commit_changes, unstage_changes
from src.core.repository import RepositoryManager


def _insert(root, records):
    subprocess.run(
        ["git", "-C", str(root), "update-index", "-z", "--index-info"],
        input=b"".join(records), check=True, capture_output=True,
    )


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
@pytest.mark.parametrize("stage", [True, False])
def test_selected_conflict_blocks_whole_batch_but_other_stages_survive(interactive_history, stage):
    root, git = interactive_history
    oid = git("rev-parse", "HEAD:one")
    _insert(root, [
        f"0 {'0' * len(oid)}\tone\0".encode(),
        *(f"100644 {oid} {n}\tone\0".encode() for n in (1, 2, 3)),
    ])
    before = git("ls-files", "-u", "--", "one")
    assert len(before.splitlines()) == 3
    (root / "two").write_bytes(b"selected\n")
    if not stage:
        git("add", "two")
    manager = RepositoryManager(str(root))
    try:
        index = root / ".git/index"
        original = index.read_bytes()
        with pytest.raises(GitError, match="conflict"):
            change_index(manager, ["two", "one"], stage=stage)
        assert index.read_bytes() == original
        change_index(manager, ["two"], stage=stage)
        assert git("ls-files", "-u", "--", "one") == before
        assert (git("show", ":two") == "selected") is stage
    finally:
        manager.close()


@pytest.mark.parametrize("stage", [True, False])
def test_racy_edit_survives_private_index_and_publication(interactive_history, stage):
    root, git = interactive_history
    git("config", "core.trustctime", "false")
    git("config", "core.checkStat", "minimal")
    path = root / "one"
    stamp = int(time.time()) - 30
    path.write_bytes(b"old index\n")
    os.utime(path, (stamp, stamp))
    git("add", "one")
    if not stage:
        (root / "two").write_bytes(b"staged two\n")
        git("add", "two")
    path.write_bytes(b"new local\n")
    os.utime(path, (stamp, stamp))
    index = root / ".git/index"
    os.utime(index, (stamp, stamp))
    assert git("--no-optional-locks", "diff", "--name-only", "--", "one") == "one"
    manager = RepositoryManager(str(root))
    try:
        if stage:
            change_index(manager, ["one"], stage=True)
            assert git("show", ":one") == "new local"
        else:
            unstage_changes(manager, "two")
            assert git("show", ":one") == "old index"
            assert git("--no-optional-locks", "diff", "--name-only", "--", "one") == "one"
    finally:
        manager.close()


@pytest.mark.parametrize("stage", [True, False])
def test_file_directory_overlap_is_not_a_recursive_selection(interactive_history, stage):
    root, git = interactive_history
    manager = RepositoryManager(str(root))
    try:
        (root / "one").unlink()
        (root / "one").mkdir()
        (root / "one/nested").write_bytes(b"child")
        (root / "two").write_bytes(b"new")
        if not stage:
            git("add", "-A", "--", "one", "two")
        index = root / ".git/index"
        original = index.read_bytes()
        with pytest.raises(GitError):
            change_index(manager, ["two", "one/nested" if stage else "one"], stage=stage)
        assert index.read_bytes() == original
        assert (root / "one/nested").read_bytes() == b"child"
        assert (root / "two").read_bytes() == b"new"
    finally:
        manager.close()


def test_directory_is_rejected_even_when_it_contains_a_git_repository(committed_repo):
    root = Path(committed_repo.path)
    nested = root / "nested"
    nested.mkdir()
    (nested / "child").write_bytes(b"do not stage")
    (root / "hello.txt").write_bytes(b"partial")
    index = Path(committed_repo.repo.path) / "index"
    original = index.read_bytes()
    for initialize in (False, True):
        if initialize:
            subprocess.run(["git", "init", "-q", str(nested)], check=True)
        with pytest.raises(GitError, match="directory"):
            change_index(committed_repo, ["hello.txt", "nested"], stage=True)
        assert index.read_bytes() == original


def test_mixed_selection_updates_tracked_ignored_but_never_adds_new_ignored(interactive_history):
    root, git = interactive_history
    cache = root / "nested/__pycache__"
    cache.mkdir(parents=True)
    tracked = "nested/__pycache__/old.pyc"
    hidden = "nested/__pycache__/new.pyc"
    (root / tracked).write_bytes(b"old")
    git("add", "-f", "--", tracked)
    (root / ".gitignore").write_bytes(b"nested/__pycache__/\n")
    (root / tracked).write_bytes(b"new")
    (root / hidden).write_bytes(b"do not stage")
    (root / "plain").write_bytes(b"public")
    manager = RepositoryManager(str(root))
    try:
        index = root / ".git/index"
        original = index.read_bytes()
        with pytest.raises(GitError):
            change_index(manager, [tracked, "plain", hidden], stage=True)
        assert index.read_bytes() == original
        change_index(manager, [tracked, "plain"], stage=True)
        assert git("show", ":" + tracked) == "new"
        assert git("show", ":plain") == "public"
        assert git("ls-files", "--", hidden) == ""
        assert (root / hidden).read_bytes() == b"do not stage"
    finally:
        manager.close()


def test_existing_gitlink_stages_one_entry_without_staging_nested_files(submodule_history):
    root, git, bare, initial, latest = submodule_history
    git("clone", "-q", str(bare), "deps/lib")
    (root / "deps/lib/lib.txt").write_bytes(b"private\n")
    manager = RepositoryManager(str(root))
    try:
        change_index(manager, ["deps/lib"], stage=True)
        assert git("ls-files", "--stage", "--", "deps/lib") == f"160000 {latest} 0\tdeps/lib"
        unstage_changes(manager, "deps/lib")
        assert git("ls-files", "--stage", "--", "deps/lib") == f"160000 {initial} 0\tdeps/lib"
        assert (root / "deps/lib/lib.txt").read_bytes() == b"private\n"
    finally:
        manager.close()


def test_large_index_scopes_small_reads_and_streams_long_selections(
    interactive_history, monkeypatch,
):
    root, git = interactive_history
    oid = git("rev-parse", "HEAD:one")
    unrelated = [f"outside/path-{i:05}" for i in range(5000)]
    selected = [f"entry-{i:04}-literal[1].txt" for i in range(600)]
    _insert(root, (f"100644 {oid}\t{path}\0".encode() for path in unrelated + selected))
    manager = RepositoryManager(str(root))
    run = index_batch.run_index_git
    listings = []
    resets = []

    def observe(storage, index, args, **kwargs):
        result = run(storage, index, args, **kwargs)
        if args[0] == "ls-files":
            listings.append(os.fstat(kwargs["output"].fileno()).st_size)
        if args[0] == "reset":
            resets.append(kwargs["data"])
        return result

    monkeypatch.setattr(index_batch, "run_index_git", observe)
    try:
        unstage_changes(manager, selected[0])
        assert len(listings) == 2 and max(listings) < 512
        assert git("--literal-pathspecs", "ls-files", "--", selected[0]) == ""
        change_index(manager, selected[1:], stage=False)
        assert len(listings) == 4 and min(listings[2:]) > 128 * 1024
        assert len(resets) == 2
        assert resets[1] == b"".join(os.fsencode(name) + b"\0" for name in selected[1:])
        assert git("ls-files").splitlines() == sorted(["one", "two", *unrelated])
    finally:
        manager.close()


@pytest.mark.parametrize("stage", [True, False])
def test_foreign_lock_or_replaced_index_survives(committed_repo, monkeypatch, stage):
    repo = committed_repo.repo
    index = Path(repo.path) / "index"
    lock = index.with_name("index.lock")
    path = Path(repo.workdir) / "hello.txt"
    path.write_bytes(b"private attempt")
    if not stage:
        committed_repo.stage_file(path.name)
    original = index.read_bytes()
    lock.write_bytes(b"other writer")
    with pytest.raises(GitError, match="locked"):
        change_index(committed_repo, [path.name], stage=stage)
    assert lock.read_bytes() == b"other writer" and index.read_bytes() == original
    lock.unlink()
    candidate = index.with_name("replacement")
    candidate.write_bytes(original)
    (path.parent / "other").write_bytes(b"external")
    index_batch.run_index_git(repo, candidate, ["add", "--", "other"])
    replaced = candidate.read_bytes()
    run = index_batch.run_index_git

    def replace_before_publication(storage, private_index, args, **kwargs):
        result = run(storage, private_index, args, **kwargs)
        if args[0] in ("add", "reset"):
            assert private_index != index and lock.exists()
            os.replace(candidate, index)
        return result

    monkeypatch.setattr(index_batch, "run_index_git", replace_before_publication)
    with pytest.raises(GitError, match="changed"):
        change_index(committed_repo, [path.name], stage=stage)
    assert index.read_bytes() == replaced
    assert not lock.exists() and not list(index.parent.glob("stage-*"))


@pytest.mark.parametrize("fixture", ["tmp_git_repo", "repo256"])
def test_unborn_batch_and_deleted_path_retains_unselected_index(request, fixture):
    root = request.getfixturevalue(fixture)
    manager = RepositoryManager(str(root))
    name = "nested/-выбор [1].txt"
    other = "nested/-выбор 1.txt"
    try:
        (root / "nested").mkdir()
        (root / name).write_bytes(b"chosen\n")
        (root / other).write_bytes(b"saved\n")
        change_index(manager, [name, other, name], stage=True)
        (root / other).write_bytes(b"later\n")
        unstage_changes(manager, name)
        assert manager.head_info() == (None, None)
        assert manager.read_file_content(other, staged=True).data == b"saved\n"
        assert (root / other).read_bytes() == b"later\n"
        index = Path(manager.storage.path) / "index"
        assert index_batch.run_index_git(manager.storage, index, ["ls-files", "-z"]) == (
            os.fsencode(other) + b"\0"
        )
        commit_changes(manager, "first", stage_all=False)
        (root / other).unlink()
        change_index(manager, [other], stage=True)
        assert not index_batch.run_index_git(manager.storage, index, ["ls-files", "-z"])
        unstage_changes(manager, other)
        assert manager.read_file_content(other, staged=True).data == b"saved\n"
        assert not (root / other).exists()
    finally:
        manager.close()
