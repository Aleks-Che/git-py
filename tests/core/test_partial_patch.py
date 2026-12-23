"""Exercise partial patches against real index and worktree contents."""
from dataclasses import replace
from pathlib import Path

import pygit2
import pytest
from src.core import partial_patch
from src.core.diff_parser import DiffLineType, parse_diff_lines
from src.core.exceptions import GitError
from src.core.partial_patch import apply_selection, read_selection_diff, undo_selection

_NAME = "sample [1].txt"


def _stage(manager, name, data):
    repo = manager.repo
    (Path(repo.workdir) / name).write_bytes(data)
    repo.index.add(name)
    repo.index.write()


def _tracked(manager, base, current, *, index=None):
    repo = manager.repo
    # A glob interpretation of [1] would address this neighbouring file.
    _stage(manager, "sample 1.txt", b"do not touch\n")
    _stage(manager, _NAME, base)
    sig = repo.head.peel().author
    repo.create_commit("HEAD", sig, sig, "base", repo.index.write_tree(), [repo.head.target])
    if index is not None:
        _stage(manager, _NAME, index)
    target = Path(repo.workdir) / _NAME
    target.write_bytes(current)
    return target


def _read(manager, staged=False, context=3):
    text, snapshot = read_selection_diff(manager.path, _NAME, staged, context)
    assert snapshot is not None, text
    return snapshot, [
        row for row in parse_diff_lines(text)
        if row.line_type in (DiffLineType.ADDITION, DiffLineType.DELETION)
    ]


def _index(manager, name=_NAME):
    repo = manager.repo
    return repo[repo.index[name].id].data


def test_multiple_hunks_use_index_not_head_and_keep_other_staging(committed_repo):
    mgr = committed_repo
    gap = b"middle\n" * 12
    staged = b"index\nkept\n" + gap + b"tail\n"
    working = b"working\nmore\n" + gap + b"changed\n"
    target = _tracked(mgr, b"head\nkept\n" + gap + b"tail\n", working, index=staged)
    snap, rows = _read(mgr)
    assert [r.text for r in rows] == ["-index", "-kept", "+working", "+more", "-tail", "+changed"]
    full, _ = _read(mgr, context=500)
    assert full.same_source(snap)
    assert full.patch_digest != snap.patch_digest
    _stage(mgr, "hello.txt", b"external staging\n")
    edit = apply_selection(mgr, snap, [rows[5], rows[2], rows[0], rows[4]], "stage")
    assert _index(mgr) == b"working\nkept\n" + gap + b"changed\n"
    assert target.read_bytes() == working
    assert _index(mgr, "hello.txt") == b"external staging\n"
    _stage(mgr, "hello.txt", b"later staging\n")
    undo_selection(mgr, edit)
    assert _index(mgr) == staged
    assert _index(mgr, "hello.txt") == b"later staging\n"


@pytest.mark.parametrize(("which", "expected"), [
    ((1, 4), b"old\nnew\nold\n"),
    ((4,), b"old\nold\nnew\nold\n"),
    ((1,), b"old\nold\n"),
])
def test_select_middle_of_three_identical_replacements(committed_repo, which, expected):
    mgr = committed_repo
    prefix = b"one\ntwo\nthree\n"
    _tracked(mgr, prefix + b"old\n" * 3, prefix + b"new\n" * 3)
    snap, rows = _read(mgr)
    assert rows[1].old_line_number == rows[4].new_line_number == 5
    apply_selection(mgr, snap, [rows[i] for i in which], "stage")
    assert _index(mgr) == prefix + expected


def test_extra_insertion_preceding_a_replacement_keeps_split_order(committed_repo):
    mgr = committed_repo
    _tracked(mgr, b"first-old\nsecond-old\n", b"inserted\nfirst-new\nsecond-new\n")
    snap, rows = _read(mgr)
    apply_selection(mgr, snap, [row for row in rows if "first" in row.text], "stage")
    assert _index(mgr) == b"first-new\nsecond-old\n"


def test_header_like_content_in_two_files_and_real_selection(committed_repo):
    mgr = committed_repo
    _tracked(mgr, b"-- old\nlast\n", b"++ new\nlast\n")
    snap, rows = _read(mgr)
    assert [r.text for r in rows] == ["--- old", "+++ new"]
    apply_selection(mgr, snap, rows, "stage")
    assert _index(mgr) == b"++ new\nlast\n"
    # Plain unified patches do not always have a diff --git separator.
    parsed = parse_diff_lines(
        "--- one\n+++ one\n@@ -1 +1 @@\n--- old\n+++ new\n"
        "--- two\n+++ two\n@@ -0,0 +1,2 @@\n+++ first\n+++ second\n"
    )
    assert [r.text for r in parsed if r.line_type == DiffLineType.HEADER] == [
        "--- one", "+++ one", "--- two", "+++ two",
    ]
    assert [r.line_number for r in parsed if r.line_type == DiffLineType.ADDITION] == [1, 1, 2]


@pytest.mark.parametrize(("old", "new"), [
    (b"", b"initial"),
    (b"old\n", b""),
    (b"no newline", b"no newline\n"),
    (b"old\r\nlast\r\n", b"new\r\nlast"),
    (b"a\nb\nc\nd\n", b"a\ninserted\nb\nd\nend"),
])
def test_zero_context_empty_and_eof(committed_repo, old, new):
    mgr = committed_repo
    _tracked(mgr, old, new)
    snap, rows = _read(mgr, context=0)
    apply_selection(mgr, snap, rows, "stage")
    assert _index(mgr) == new
    staged, staged_rows = _read(mgr, staged=True, context=0)
    apply_selection(mgr, staged, staged_rows, "unstage")
    assert _index(mgr) == old


def test_half_of_a_replacement_at_eof_keeps_both_lines_separate(committed_repo):
    mgr = committed_repo
    _tracked(mgr, b"first\r\nold", b"first\r\nnew")
    snap, rows = _read(mgr)
    apply_selection(mgr, snap, [rows[-1]], "stage")
    assert _index(mgr) == b"first\r\nold\r\nnew"


@pytest.mark.parametrize("autocrlf", [True, False])
@pytest.mark.parametrize("legacy", [True, False])
def test_crlf_normalization_and_byte_exact_discard(committed_repo, autocrlf, legacy, monkeypatch):
    mgr = committed_repo
    if legacy:
        monkeypatch.setattr(pygit2.Repository, "load_filter_list", None, raising=False)
    mgr.repo.config["core.autocrlf"] = autocrlf
    base = b"fixed\r\nold\r\noriginal"
    working = b"fixed\r\nnew\r\nchanged"
    target = _tracked(mgr, base, working)
    snap, rows = _read(mgr)
    pair = [r for r in rows if r.line_number == 2]
    edit = apply_selection(mgr, snap, pair, "discard", max_backup_bytes=len(working))
    assert target.read_bytes() == b"fixed\r\nold\r\nchanged"
    undo_selection(mgr, edit)
    assert target.read_bytes() == working
    apply_selection(mgr, snap, pair, "stage")
    expected = b"fixed\r\nnew\r\noriginal"
    assert _index(mgr) == (expected.replace(b"\r\n", b"\n") if autocrlf else expected)


@pytest.mark.parametrize("change", ["index", "disk", "ref", "text", "coords", "direction"])
def test_stale_source_or_forged_row_refused(committed_repo, change):
    mgr = committed_repo
    target = _tracked(mgr, b"old", b"new")
    snap, rows = _read(mgr)
    if change == "index":
        _stage(mgr, _NAME, b"external")
        target.write_bytes(b"new")
    elif change == "disk":
        target.write_bytes(b"new\n")
    elif change == "ref":
        branch = mgr.repo.create_branch("alt", mgr.repo.head.peel())
        mgr.repo.set_head(branch.name)
    elif change == "text":
        snap = replace(snap, patch_digest=b"x")
    elif change == "coords":
        rows[1] = rows[1]._replace(old_line_number=123)
    before = _index(mgr), target.read_bytes()
    with pytest.raises(GitError):
        apply_selection(mgr, snap, rows, "unstage" if change == "direction" else "stage")
    assert (_index(mgr), target.read_bytes()) == before


@pytest.mark.parametrize("failure", ["lock", "write", "race"])
def test_failure_never_publishes_part_of_the_index(committed_repo, monkeypatch, failure):
    mgr = committed_repo
    target = _tracked(mgr, b"a\nb\nc\n", b"1\n2\n3\n")
    snap, rows = _read(mgr)
    index = Path(mgr.repo.path) / "index"
    lock = index.with_name("index.lock")
    original = index.read_bytes()
    if failure == "lock":
        lock.write_bytes(b"another writer")
    elif failure == "write":
        def fail(*args):
            raise PermissionError("locked")

        monkeypatch.setattr(partial_patch.os, "replace", fail)
    else:
        run = partial_patch._git

        def race(*args, **kwargs):
            target.write_bytes(b"external")
            return run(*args, **kwargs)

        monkeypatch.setattr(partial_patch, "_git", race)
    with pytest.raises(GitError):
        apply_selection(mgr, snap, rows, "stage")
    assert index.read_bytes() == original
    assert lock.read_bytes() == b"another writer" if failure == "lock" else not lock.exists()
    assert target.read_bytes() == (b"external" if failure == "race" else b"1\n2\n3\n")


def test_unsupported_changes_are_viewable_only(committed_repo):
    mgr = committed_repo
    target = Path(mgr.path) / _NAME
    target.write_bytes(b"untracked\n")
    text, snapshot = read_selection_diff(mgr.path, _NAME, False)
    assert "+untracked" in text and snapshot is None
    _tracked(mgr, b"base", b"binary\0data")
    text, snapshot = read_selection_diff(mgr.path, _NAME, False)
    assert "Binary" in text and snapshot is None


def test_staged_text_with_binary_worktree_never_reads_all_disk_bytes(committed_repo, monkeypatch):
    mgr = committed_repo
    target = _tracked(mgr, b"old", b"\0" * 100_000, index=b"changed")
    read_bytes = Path.read_bytes

    def bounded(path):
        assert path != target
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", bounded)
    text, snapshot = read_selection_diff(mgr.path, _NAME, True)
    assert "+changed" in text and snapshot is None


def test_cache_refresh_failure_after_publication_still_allows_undo(committed_repo, monkeypatch):
    mgr = committed_repo
    _tracked(mgr, b"old", b"new")
    snap, rows = _read(mgr)
    publish = partial_patch.os.replace

    def fail_read(*args, **kwargs):
        raise pygit2.GitError("refresh failed")

    def publish_then_fail(src, dst):
        publish(src, dst)
        monkeypatch.setattr(pygit2.Index, "read", fail_read)

    monkeypatch.setattr(partial_patch.os, "replace", publish_then_fail)
    edit = apply_selection(mgr, snap, rows, "stage")
    monkeypatch.undo()
    mgr.repo.index.read(force=True)
    assert _index(mgr) == b"new"
    undo_selection(mgr, edit)
    assert _index(mgr) == b"old"


def test_linked_worktree_has_its_own_index(linked_worktree):
    _tracked(linked_worktree, b"old", b"new")
    snap, rows = _read(linked_worktree)
    apply_selection(linked_worktree, snap, rows, "stage")
    assert _index(linked_worktree) == b"new"
