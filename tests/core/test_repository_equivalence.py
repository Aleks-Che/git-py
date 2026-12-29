"""R9. The same read contracts against the local and SSH repository managers."""
from __future__ import annotations

import subprocess
from contextlib import closing

import pygit2
import pytest
from src.core.exceptions import GitError
from src.core.models import BranchInfo, FileChange, FileContent, FileStatus, RemoteInfo, TagInfo
from src.core.repository import RepositoryManager

_BOTH_FORMATS = pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)


@_BOTH_FORMATS
def test_diverged_tracking_branch_tags_and_topology(repo_reader, interactive_history):
    root, git = interactive_history
    main, parent, base, first = git("rev-list", "HEAD").splitlines()
    git("checkout", "-qb", "release", base)
    git("commit", "--allow-empty", "-m", "remote release")
    release = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    git("remote", "add", "origin", "../peer.git")
    git("update-ref", "refs/remotes/origin/release", release)
    git("branch", "--set-upstream-to=origin/release")
    git("branch", "-D", "release")
    git("-c", "tag.gpgSign=false", "tag", "initial", first)
    git("-c", "tag.gpgSign=false", "tag", "-a", "версия", "-m", "Release\n\nNotes", parent)

    with repo_reader(root) as repo:
        assert repo.head_info() == (main, "main")
        assert repo.branches == [
            BranchInfo("main", True, False, "origin/release", main, release, 2, 1,
                       upstream_ref="refs/remotes/origin/release"),
            BranchInfo("origin/release", is_remote=True, upstream="origin/release",
                       target_sha=release),
        ]
        assert repo.list_remotes() == [
            RemoteInfo("origin", "../peer.git", "+refs/heads/*:refs/remotes/origin/*"),
        ]
        assert repo.tags == [
            TagInfo("initial", first),
            TagInfo("версия", parent, True, "Release\n\nNotes\n", "Test", "test@example.com"),
        ]
        history = repo.get_all_history()
        assert len(history) == repo.count_all_history() == 5
        assert {commit.sha: commit.parents for commit in history} == {
            main: [parent], parent: [base], release: [base], base: [first], first: [],
        }
        # The sibling commits can have the same timestamp. Only ancestry fixes their order.
        position = {commit.sha: i for i, commit in enumerate(history)}
        for commit in history:
            assert all(position[commit.sha] < position[p] for p in commit.parents)
        assert repo.get_commit("версия") == history[position[parent]]
        assert repo.get_commit("origin/release") == history[position[release]]
        before = git("count-objects", "-v")
        assert repo.get_commit_changes(first) == [
            FileChange("one", FileStatus.NEW), FileChange("two", FileStatus.NEW),
        ]
        assert "+initial\n" in repo.get_commit_file_diff_text(first, "one")
        assert repo.get_commit_diff_text(first).count("+initial\n") == 2
        assert git("count-objects", "-v") == before


@_BOTH_FORMATS
def test_bare_repository_has_history_without_worktree_status(
    repo_reader, interactive_history, tmp_path,
):
    root, git = interactive_history
    bare = tmp_path / "server.git"
    git("clone", "--bare", "-q", str(root), str(bare))
    with closing(RepositoryManager(str(root))) as source, repo_reader(bare) as repo:
        assert repo.is_bare and repo.is_open
        assert repo.get_raw_status() == {} and repo.get_status() == []
        assert repo.head_info() == source.head_info()
        assert repo.get_all_history() == source.get_all_history()
        assert repo.get_commit_changes("HEAD") == source.get_commit_changes("HEAD")
        assert repo.read_file_content("two", sha="HEAD") == FileContent(b"modify two\n")
        with pytest.raises(GitError):
            repo.read_file_content("two")


@_BOTH_FORMATS
def test_detached_linked_checkout_uses_its_own_index_and_tip(
    repo_reader, interactive_history, tmp_path,
):
    root, git = interactive_history
    linked = tmp_path / "другая копия"
    git("worktree", "add", "-q", "--detach", str(linked), "HEAD~1")
    git("-C", str(linked), "commit", "--allow-empty", "-m", "detached\n\nbody")
    tip = git("-C", str(linked), "rev-parse", "HEAD")
    (linked / "one").write_bytes(b"linked index\n")
    git("-C", str(linked), "add", "one")
    (linked / "one").write_bytes(b"linked worktree\n")
    (root / "two").write_bytes(b"other checkout\n")
    with repo_reader(linked) as repo:
        assert repo.head_info() == (tip, "HEAD")
        assert repo.head_commit.message == "detached\n\nbody\n"
        assert not any(b.is_head for b in repo.branches)
        assert repo.get_raw_status() == {
            "one": pygit2.GIT_STATUS_INDEX_MODIFIED | pygit2.GIT_STATUS_WT_MODIFIED,
        }
        assert repo.read_file_content("one", staged=True) == FileContent(b"linked index\n")
        assert repo.read_file_content("one") == FileContent(b"linked worktree\n")
        assert repo.read_file_content("two") == FileContent(b"prerequisite\n")
        patch = repo.get_workdir_diff_text()
        assert "-modify one\n+linked worktree\n" in patch
        assert "other checkout" not in patch and "linked index" not in patch
        assert repo.count_all_history() == 5
        commits = {c.sha: c for c in repo.get_all_history()}
        assert len(commits) == 5 and commits[tip] == repo.head_commit
        assert commits[tip].parents == [git("rev-parse", "HEAD~1")]


@_BOTH_FORMATS
def test_literal_filename_binary_and_deletion_fallback(repo_reader, interactive_history):
    root, git = interactive_history
    name = "тест [1] 'abc'.txt"
    (root / name).write_bytes(b"selected\n")
    (root / "тест 1 'abc'.txt").write_bytes(b"another path\n")
    (root / "binary").write_bytes(b"\0\xff")
    git("add", ".")
    git("commit", "-m", "literal paths")
    original = git("rev-parse", "HEAD")
    git("--literal-pathspecs", "rm", "--", name)
    git("commit", "-m", "remove one file")
    git("rm", "--", "binary")
    (root / "binary").write_bytes(b"replacement")
    (root / "one").write_bytes(b"in index\n")
    git("add", "one")
    (root / "one").unlink()
    index = root / ".git/index"
    before = index.read_bytes()

    with repo_reader(root) as repo:
        assert repo.get_commit_changes("HEAD") == [FileChange(name, FileStatus.DELETED)]
        patch = repo.get_commit_file_diff_text(original, name)
        assert "+selected\n" in patch and "another path" not in patch
        assert "Binary files" in repo.get_commit_diff_text(original)
        assert not repo.head_contains_file(name)
        assert repo.read_file_content(name, sha="HEAD") == FileContent(b"selected\n", True)
        assert repo.get_raw_status() == {
            "binary": pygit2.GIT_STATUS_INDEX_DELETED | pygit2.GIT_STATUS_WT_NEW,
            "one": pygit2.GIT_STATUS_INDEX_MODIFIED | pygit2.GIT_STATUS_WT_DELETED,
        }
        assert repo.get_status() == [
            FileChange("binary", FileStatus.DELETED), FileChange("one", FileStatus.MODIFIED),
        ]
        assert repo.read_file_content("binary", staged=True) == FileContent(b"\0\xff", True)
        assert repo.read_file_content("binary") == FileContent(b"replacement")
        assert repo.read_file_content("one", staged=True) == FileContent(b"in index\n")
        assert repo.read_file_content("one") == FileContent(b"in index\n", True)
    assert index.read_bytes() == before


@_BOTH_FORMATS
def test_commit_rename_uses_one_change_and_shows_both_paths(repo_reader, interactive_history):
    root, git = interactive_history
    git("mv", "one", "renamed file")
    git("commit", "-m", "move")
    with repo_reader(root) as repo:
        assert repo.get_commit_changes("HEAD") == [FileChange("renamed file", FileStatus.RENAMED)]
        patch = repo.get_commit_file_diff_text("HEAD", "renamed file")
        assert "rename from one\n" in patch and "rename to renamed file\n" in patch
        assert patch == repo.get_commit_file_diff_text("HEAD", "one")
        assert patch == repo.get_commit_diff_text("HEAD")
        assert repo.read_file_content("renamed file", sha="HEAD") == FileContent(b"modify one\n")


@_BOTH_FORMATS
def test_directory_replacing_file_does_not_hide_deleted_version(repo_reader, interactive_history):
    root, git = interactive_history
    old = (root / "one").read_bytes()
    (root / "one").unlink()
    (root / "one").mkdir()
    (root / "one/child").write_bytes(b"unrelated\n")
    git("add", "-A")
    with repo_reader(root) as repo:
        assert repo.read_file_content("one", staged=True) == FileContent(old, True)
    git("commit", "-m", "replace file with directory")
    with repo_reader(root) as repo:
        assert not repo.head_contains_file("one") and repo.head_contains_file("one/child")
        patch = repo.get_commit_file_diff_text("HEAD", "one")
        assert "-modify one\n" in patch and "child" not in patch
        assert repo.read_file_content("one", sha="HEAD") == FileContent(old, True)
        assert repo.read_file_content("one/child", sha="HEAD") == FileContent(b"unrelated\n")


@_BOTH_FORMATS
def test_move_into_same_named_directory_excludes_other_files(repo_reader, interactive_history):
    root, git = interactive_history
    (root / "one").rename(root / "before")
    (root / "one").mkdir()
    (root / "before").rename(root / "one/moved [1]")
    (root / "one/moved 1").write_bytes(b"unrelated\n")
    git("add", "-A")
    git("commit", "-m", "move and create")
    with repo_reader(root) as repo:
        patch = repo.get_commit_file_diff_text("HEAD", "one")
        assert "rename from one\n" in patch and "rename to one/moved [1]\n" in patch
        assert "unrelated" not in patch
        assert patch == repo.get_commit_file_diff_text("HEAD", "one/moved [1]")


@_BOTH_FORMATS
def test_stash_diff_includes_third_parent_without_polluting_history(
    repo_reader, interactive_history,
):
    root, git = interactive_history
    (root / "one").write_bytes(b"saved work\n")
    (root / "two").write_bytes(b"index only\n")
    git("add", "two")
    (root / "two").write_bytes(b"modify two\n")
    (root / "notes [1].txt").write_bytes(b"untracked notes\n")
    git("stash", "push", "--include-untracked", "-m", "notes")
    saved = git("rev-parse", "refs/stash")
    # An ordinary three-parent merge must never be treated as a stash.
    merge = git("commit-tree", "HEAD^{tree}", "-p", "HEAD", "-p", "HEAD~1",
                "-p", "HEAD~2", "-m", "three parents")
    with repo_reader(root) as repo:
        stash, = repo.stash_list
        assert (stash.index, stash.sha, stash.parent_sha, stash.message) == (
            0, saved, git("rev-parse", "HEAD"), "On main: notes",
        )
        commit = repo.get_commit(saved)
        assert len(commit.parents) == 3 and commit.author_time == stash.author_time
        patch = repo.get_stash_diff_text(saved)
        assert "-modify one\n+saved work\n" in patch
        assert "-modify two\n+index only\n" in patch
        assert "+untracked notes\n" in patch and "notes [1].txt" in patch
        assert patch.count("diff --git ") == 3
        assert repo.get_stash_diff_text(merge) == repo.get_commit_diff_text(merge) == ""
        assert repo.read_file_content("notes [1].txt", sha=commit.parents[2]) == FileContent(
            b"untracked notes\n",
        )
        assert repo.get_status() == []
        history = repo.get_all_history()
        assert len(history) == repo.count_all_history() == 4
        assert {saved, *commit.parents[1:]}.isdisjoint(c.sha for c in history)


@_BOTH_FORMATS
def test_merge_conflict_keeps_all_stages_while_reading(repo_reader, interactive_history):
    root, git = interactive_history
    git("checkout", "-qb", "feature", "HEAD~2")
    file = root / "one"
    file.write_bytes(b"feature side\n")
    git("commit", "-qam", "feature")
    git("checkout", "-q", "main")
    merge = subprocess.run(
        ["git", "-C", str(root), "merge", "feature"], capture_output=True, check=False,
    )
    assert merge.returncode == 1
    stages = git("ls-files", "-u")
    assert len(stages.splitlines()) == 3
    with repo_reader(root) as repo:
        assert repo.get_raw_status() == {file.name: pygit2.GIT_STATUS_CONFLICTED}
        assert repo.get_status() == [FileChange(file.name, FileStatus.CONFLICTED)]
        assert repo.read_file_content(file.name) == FileContent(file.read_bytes())
        # A conflicted index has no stage zero. It is not a staged deletion.
        with pytest.raises(GitError):
            repo.read_file_content(file.name, staged=True)
        assert repo.read_file_content(file.name, sha="HEAD") == FileContent(b"modify one\n")
        assert repo.read_file_content(file.name, sha="feature") == FileContent(b"feature side\n")
    assert git("ls-files", "-u") == stages

    # The resolved merge differs from feature in both files, but only one
    # file changed compared with its first parent (main).
    file.write_bytes(b"resolution\n")
    git("add", "one")
    git("commit", "-m", "resolved")
    with repo_reader(root) as repo:
        assert repo.head_commit.parents == [git("rev-parse", "HEAD^1"), git("rev-parse", "feature")]
        assert repo.get_commit_changes("HEAD") == [FileChange("one", FileStatus.MODIFIED)]
        assert repo.get_commit_file_diff_text("HEAD", "two") == ""
        assert "-modify one\n+resolution\n" in repo.get_commit_diff_text("HEAD")
