"""Read-only comparison of arbitrary commit trees, including SHA-256."""
import subprocess
from pathlib import Path

import pygit2
import pytest
from src.core.exceptions import GitError
from src.core.revision_diff import (
    RevisionFile,
    RevisionPair,
    branch_tips,
    compare_revisions,
    compare_root,
    compare_series,
    merge_base,
    revision_patch,
)


def _commit(repo, files: dict[str, bytes], parent=None):
    tree = repo.TreeBuilder()
    for path, data in files.items():
        tree.insert(path, repo.create_blob(data), pygit2.GIT_FILEMODE_BLOB)
    sig = repo.head.peel().author
    parents = [parent or repo.head.target]
    return repo.create_commit(None, sig, sig, "version", tree.write(), parents)


def test_full_patch_loads_context_with_the_same_limit_and_pinned_ids(committed_repo):
    repo = committed_repo.repo
    before = b"start\n" + b"context\n" * 24 + b"before\n"
    left = str(_commit(repo, {"hello.txt": before}))
    right = str(_commit(repo, {"hello.txt": before.replace(b"before", b"after")}))
    change = RevisionFile("M", "hello.txt", "hello.txt")
    key = committed_repo.path, left, right, change
    repo.config["diff.context"] = 100
    small = revision_patch(*key)
    assert " start\n" not in small and "+after" in small
    full = revision_patch(*key, full_document=True)
    assert " start\n" in full and "-before\n+after" in full
    with pytest.raises(GitError, match="limit"):
        revision_patch(*key, full_document=True, max_bytes=len(small.encode()) + 8)


def test_unrelated_branch_tips_with_staged_and_unstaged_changes(committed_repo, monkeypatch):
    repo = committed_repo.repo
    root = Path(repo.workdir)
    a = _commit(repo, {"hello.txt": b"earlier\n"})
    left = str(_commit(repo, {"hello.txt": b"left\n", "gone": b"gone\n"}, a))
    right = str(_commit(repo, {"hello.txt": b"right\n", "new": b"new\n"}))
    repo.create_branch("topic", repo[pygit2.Oid(hex=left)])
    repo.create_branch("release", repo[pygit2.Oid(hex=right)])
    path = root / "hello.txt"
    path.write_bytes(b"staged")
    repo.index.add("hello.txt")
    repo.index.write()
    path.write_bytes(b"unstaged")
    (root / ".gitattributes").write_bytes(b"*.txt diff=unsafe\n")
    repo.config["diff.unsafe.textconv"] = "missing-test-textconv"
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", "missing-test-external-diff")
    monkeypatch.setenv("GIT_DIR", str(root / "bad"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(root / "bad-index"))
    index = Path(repo.path) / "index"
    before = repo.head.target, index.read_bytes(), path.read_bytes()
    changes = compare_revisions(str(root), left, right)
    assert changes == [
        RevisionFile("D", "gone", None), RevisionFile("M", "hello.txt", "hello.txt"),
        RevisionFile("A", None, "new"),
    ]
    assert "-gone" in revision_patch(str(root), left, right, changes[0])
    assert "+new" in revision_patch(str(root), left, right, changes[2])
    patch = revision_patch(str(root), left, right, changes[1])
    assert "-left" in patch and "+right" in patch
    assert "unstaged" not in patch and "staged" not in patch
    reverse = compare_revisions(str(root), right, left)
    assert reverse[0] == RevisionFile("A", None, "gone")
    assert reverse[2] == RevisionFile("D", "new", None)
    assert "-right" in revision_patch(str(root), right, left, reverse[1])
    assert compare_revisions(str(root), right, right) == []
    assert (repo.head.target, index.read_bytes(), path.read_bytes()) == before


def test_rename_literal_paths_binary_and_type_change(committed_repo):
    repo = committed_repo.repo
    root = Path(repo.workdir)
    old, new = "имя [1].txt", "-renamed [1].txt"
    left = str(_commit(repo, {
        old: b"move\n", "имя 1.txt": b"not selected\n", "asset": b"a\0",
        "line\nbreak": b"before\n", "mode": b"text\n",
    }))
    tree = repo.TreeBuilder()
    tree.insert(new, repo.create_blob(b"move\n"), pygit2.GIT_FILEMODE_BLOB)
    tree.insert("имя 1.txt", repo.create_blob(b"noise\n"), pygit2.GIT_FILEMODE_BLOB)
    tree.insert("asset", repo.create_blob(b"b\0"), pygit2.GIT_FILEMODE_BLOB)
    tree.insert("line\nbreak", repo.create_blob(b"after\n"), pygit2.GIT_FILEMODE_BLOB)
    tree.insert("mode", repo.create_blob(b"target"), pygit2.GIT_FILEMODE_LINK)
    sig = repo.head.peel().author
    right = str(repo.create_commit(None, sig, sig, "changes", tree.write(), [repo.head.target]))
    (root / "subdirectory").mkdir()
    cwd = str(root / "subdirectory")
    changes = compare_revisions(cwd, left, right)
    assert RevisionFile("R", old, new) in changes
    assert RevisionFile("T", "mode", "mode") in changes
    assert RevisionFile("M", "line\nbreak", "line\nbreak") in changes
    patches = {f.new_path: revision_patch(cwd, left, right, f) for f in changes}
    assert "rename from" in patches[new] and "rename to" in patches[new]
    assert "noise" not in patches[new]
    assert "Binary files" in patches["asset"]
    assert "+target" in patches["mode"] and "-text" in patches["mode"]
    assert "+after" in patches["line\nbreak"]


def test_rejects_non_commit_ids_invalid_files_and_oversized_patch(committed_repo):
    repo = committed_repo.repo
    root = repo.workdir
    left = str(repo.head.target)
    right = str(_commit(repo, {"hello.txt": b"x" * 10000}))
    invalid = ["HEAD", "--stat", left[:10], "f" * 40, str(repo.head.peel().tree.id)]
    for ref in invalid:
        with pytest.raises(GitError):
            compare_revisions(root, left, ref)
    change, = compare_revisions(root, left, right)
    with pytest.raises(GitError, match="limit"):
        revision_patch(root, left, right, change, max_bytes=128)
    patch = revision_patch(root, left, right, change)
    assert revision_patch(root, left, right, change, max_bytes=len(patch.encode())) == patch
    for path in ("../escape", "", "/", "no\0way", "missing"):
        with pytest.raises(GitError):
            revision_patch(root, left, right, RevisionFile("M", path, path))


def test_sha256_rejects_sha1_length_prefix_and_supports_root_commit(repo256):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo256), *args]).decode().strip()

    path = repo256 / "file"
    path.write_bytes(b"initial\n")
    git("add", "file")
    git("commit", "-m", "root")
    left = git("rev-parse", "HEAD")
    path.unlink()
    path.mkdir()
    (path / "child").write_bytes(b"new child\n")
    git("add", "-A")
    git("commit", "-m", "nested")
    right = git("rev-parse", "HEAD")
    root = str(repo256)
    assert len(left) == len(right) == 64
    with pytest.raises(GitError):
        compare_revisions(root, left[:40], right)
    deletion, addition = compare_revisions(root, left, right)
    assert deletion == RevisionFile("D", "file", None)
    assert addition == RevisionFile("A", None, "file/child")
    patch = revision_patch(root, left, right, deletion)
    assert "-initial" in patch and "new child" not in patch
    assert "+new child" in revision_patch(root, left, right, addition)
    root_file, = compare_root(root, left).files
    assert "+initial" in revision_patch(root, None, left, root_file)
    assert merge_base(root, left, right) == left
    assert compare_series(root, (right, left)).files == (addition,)
    touched = compare_series(root, (right, left), touched=True)
    assert [f.path for f in touched.files] == ["file", "file/child"]
    assert [item.file.status for item in touched.files[0].occurrences] == ["D", "A"]


def test_series_add_delete_is_absent_in_net_but_present_in_touched_paths(committed_repo):
    repo = committed_repo.repo
    root = repo.workdir
    commit = repo.head.peel()
    initial = commit.tree["hello.txt"].data
    added = _commit(repo, {"hello.txt": initial, "debug.txt": b"trace\n"})
    removed = _commit(repo, {"hello.txt": initial}, added)
    selection = str(removed), str(added)
    result = compare_series(root, selection)
    assert result.base == str(commit.id) and not result.files
    touched, = compare_series(root, selection, touched=True).files
    assert touched.path == "debug.txt"
    deleted, created = touched.occurrences
    assert (deleted.commit, created.commit) == selection
    assert "-trace" in revision_patch(root, *deleted.parents, deleted.commit, deleted.file)
    assert "+trace" in revision_patch(root, *created.parents, created.commit, created.file)
    for invalid in ((str(removed), str(commit.id)), selection[::-1]):
        with pytest.raises(GitError, match="continuous"):
            compare_series(root, invalid)
        assert compare_series(root, invalid, touched=True).files
    with pytest.raises(GitError, match="root commit"):
        compare_root(root, str(removed))


def test_merge_bases_non_linearity_and_pinned_refs(committed_repo):
    repo = committed_repo.repo
    root = repo.workdir
    head = repo.head.peel()
    left = _commit(repo, {"left": b"left"})
    right = _commit(repo, {"right": b"right"})
    branch = repo.create_branch("topic/test", repo[right])
    unrelated = repo.create_commit(None, head.author, head.author, "other", head.tree_id, [])
    assert merge_base(root, str(left), str(right)) == str(head.id)
    with pytest.raises(GitError, match="No common ancestor"):
        merge_base(root, str(left), str(unrelated))
    with pytest.raises(GitError, match="continuous"):
        compare_series(root, (str(left), str(right)))

    def merge(first, second):
        return str(repo.create_commit(
            None, head.author, head.author, "merge", head.tree_id, [first, second],
        ))

    a = merge(left, right)
    b = merge(right, left)
    with pytest.raises(GitError, match="Multiple merge bases"):
        merge_base(root, a, b)
    assert compare_series(root, (a, str(right))).base == str(head.id)
    merged = compare_series(root, (a,), touched=True)
    assert {f.path for f in merged.files} == {"left", "hello.txt"}
    assert merged.files[0].occurrences[0].parents == (str(left), str(right))
    original = RevisionPair(str(head.id), str(right), "refs/heads/main", "refs/heads/topic/test")
    assert branch_tips(root, original) == original
    branch.set_target(left)
    assert branch_tips(root, original).right == str(left)
    assert original.right == str(right)


def test_series_batches_retain_empty_commits_and_both_rename_paths(committed_repo):
    repo = committed_repo.repo
    head = repo.head.peel()
    renamed = "folder name [1].txt"
    moved = _commit(repo, {renamed: head.tree["hello.txt"].data})
    chain = [moved]
    for i in range(129):
        chain.append(repo.create_commit(
            None, head.author, head.author, str(i), repo[moved].tree_id, [chain[-1]],
        ))
    selection = tuple(str(commit) for commit in reversed(chain))
    result = compare_series(repo.workdir, selection)
    rename = RevisionFile("R", "hello.txt", renamed)
    assert result.files == (rename,)
    rows = compare_series(repo.workdir, selection, touched=True).files
    assert {row.path for row in rows} == {"hello.txt", renamed}
    for row in rows:
        edit, = row.occurrences
        assert edit.commit == str(moved) and edit.file == rename
    with pytest.raises(GitError, match="continuous"):
        compare_series(repo.workdir, selection[:128] + selection[129:])
