"""Commit search inspects bounded, stable DAG pages without rewriting history."""
import subprocess
from datetime import date, timedelta

import pytest
from src.core.exceptions import GitError
from src.core.history_query import HistoryQuery, search_history
from src.utils.config import normalize_config


def test_filters_combine_author_date_ref_and_literal_path(tmp_git_repo, make_commit):
    root = make_commit("First", {"docs/set [1]/Ж.txt": "first"})
    main = make_commit("second", {"docs/set 1/Ж.txt": "unrelated"}, [root])
    branch = "refs/heads/users/alex@example.org]}"
    side = make_commit("second", {"docs/set [1]/Ж.txt": "side"}, [root], branch)
    today = date.today()
    query = HistoryQuery(
        text="SECOND", author="TESTER@EXAMPLE", since=today, until=today,
        path="docs/set [1]/", refs=(branch,),
    )
    assert HistoryQuery.from_dict(query.to_dict()) == query
    result = search_history(str(tmp_git_repo / "docs"), query)
    assert result.matches == (str(side),)
    assert result.scanned == 2 and result.next_cursor is None
    for fields, expected in (
        ({"path": "docs/set [1]/Ж.txt"}, {str(root), str(side)}),
        ({"path": "docs/set [1]"}, {str(root), str(side)}),
        ({"refs": ("main",)}, {str(root), str(main)}),
        ({"refs": ("HEAD", branch)}, {str(root), str(main), str(side)}),
        ({"since": today + timedelta(days=1)}, set()),
        ({"until": today - timedelta(days=1)}, set()),
        ({"author": "other"}, set()),
        ({"text": "first", "author": "tester"}, {str(root)}),
        ({"text": str(side)[:10]}, {str(side)}),
    ):
        page = search_history(str(tmp_git_repo), HistoryQuery(**fields))
        assert set(page.matches) == expected


def test_empty_page_still_continues_from_original_tip(tmp_git_repo, make_commit):
    root = make_commit("needle", {"tracked": "text"})
    middle = make_commit("middle", {"other": "one"}, [root])
    head = make_commit("latest", {"other": "two"}, [middle])
    query = HistoryQuery(path="tracked", limit=1)
    first = search_history(str(tmp_git_repo), query)
    assert first.matches == () and first.scanned == 1 and first.next_cursor
    make_commit("needle", {"tracked": "different"}, [head])
    second = search_history(str(tmp_git_repo), query, first.next_cursor)
    assert second.matches == () and second.scanned == 2 and second.next_cursor
    final = search_history(str(tmp_git_repo), query, second.next_cursor)
    assert final.matches == (str(root),) and final.scanned == 3 and not final.next_cursor
    with pytest.raises(GitError):
        search_history(str(tmp_git_repo), HistoryQuery(text="new"), first.next_cursor)


def test_empty_repository_and_missing_ref(tmp_git_repo):
    page = search_history(str(tmp_git_repo), HistoryQuery(text="a"))
    assert not page.matches and not page.next_cursor and not page.scanned
    with pytest.raises(GitError):
        search_history(str(tmp_git_repo), HistoryQuery(refs=("refs/heads/missing",)))


def test_short_name_cannot_silently_prefer_tag_over_branch(committed_repo):
    head, root = (commit.sha for commit in committed_repo.get_all_history())
    committed_repo.repo.references.create("refs/tags/main", root)
    with pytest.raises(GitError, match="ambiguous"):
        search_history(committed_repo.path, HistoryQuery(refs=("main",)))
    query = HistoryQuery(refs=("refs/heads/main",))
    assert search_history(committed_repo.path, query).matches == (head, root)
    query = HistoryQuery(refs=("refs/tags/main",))
    assert search_history(committed_repo.path, query).matches == (root,)


def test_sha256_tag_rename_and_deletion(repo256):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo256), *args]).decode().strip()

    path = repo256 / "old file.txt"
    path.write_text("unchanged", encoding="utf-8")
    git("add", "old file.txt")
    git("commit", "-m", "root")
    root = git("rev-parse", "HEAD")
    git("mv", "old file.txt", "renamed.txt")
    git("commit", "-m", "rename")
    rename = git("rev-parse", "HEAD")
    git("tag", "-a", "marker", "-m", "after rename")
    git("rm", "renamed.txt")
    git("commit", "-m", "delete")
    deleted = git("rev-parse", "HEAD")
    assert len(root) == 64
    query = HistoryQuery(path="renamed.txt", refs=("refs/tags/marker",))
    assert search_history(str(repo256), query).matches == (rename,)
    old = HistoryQuery(path="old file.txt")
    assert search_history(str(repo256), old).matches == (rename, root)
    new = HistoryQuery(path="renamed.txt")
    assert search_history(str(repo256), new).matches == (deleted, rename)
    assert git("rev-parse", "HEAD") == deleted and not git("status", "--porcelain")


@pytest.mark.parametrize("fields", [
    {"since": date(2025, 1, 1), "until": date(2024, 1, 1)},
    {"path": "../outside"}, {"path": "/absolute"}, {"path": r"C:\absolute"},
    {"refs": ("--all",)}, {"refs": ("HEAD~1",)}, {"limit": 0}, {"limit": True},
])
def test_bad_filters_fail_before_reading(fields):
    with pytest.raises(GitError):
        HistoryQuery(**fields)


def test_bad_presets_do_not_discard_valid_ones():
    query = HistoryQuery(text="name", author="me", since=date(2025, 1, 1), limit=7)
    config = normalize_config({"history_search_presets": {
        "invalid date": {"since": "bad"}, "bad path": {"path": ".."},
        "invalid refs": {"refs": [None]}, "bad": [], "valid": query.to_dict(),
    }})
    assert config["history_search_presets"] == {"valid": query.to_dict()}
