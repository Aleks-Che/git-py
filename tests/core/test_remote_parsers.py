"""Transport-free fixtures for Git's NUL-delimited formats."""
from __future__ import annotations

import pygit2
import pytest
from src.core.exceptions import GitError
from src.core.models import BranchInfo, CommitInfo, RemoteInfo, StashInfo, TagInfo
from src.core.remote import parsers

_A, _B, _C = "a" * 40, "b" * 40, "c" * 40


def _row(*values: str) -> bytes:
    return ("\0".join(values) + "\0").encode()


def _ref(*values: str) -> bytes:
    return _row(*values) + b"\n"


@pytest.mark.parametrize("size", [40, 64])
def test_log_preserves_full_message_author_and_merge_parents(size):
    a, b, c = ("a" * size, "b" * size, "c" * size)
    message = "Первый заголовок\n\nПривет\r\n\t\x01☃\n"
    first = _row(a, a[:8], message, "Ёж", "a@a", "123", "Кот", "c@c", "456", f"{b} {c}")
    second = _row(b, b[:7], "", "A", "B", "0", "D", "E", "0", "")
    assert parsers.parse_log(first + second) == [
        CommitInfo(a, a[:8], message, "Ёж", "a@a", 123, "Кот", "c@c", 456, [b, c]),
        CommitInfo(b, b[:7], "", "A", "B", 0, "D", "E", 0),
    ]
    assert parsers.parse_log(b"") == []


def test_stash_reflog_subject_is_distinct_from_its_commit_message():
    row = _row(_A, _A[:7], "WIP\n", "А", "a@b", "1", "C", "c@d", "2",
               f"{_B} {_C}", "On main: работа")
    stashes, commits = parsers.parse_stashes(row)
    assert stashes == [StashInfo(0, "On main: работа", _A, _B, 1)]
    assert commits[0].message == "WIP\n" and commits[0].parents == [_B, _C]


def test_branches_with_upstream_and_deleted_remote():
    ref = "refs/remotes/team/release"
    data = (
        _ref("refs/heads/ветка", _A, "*", ref, "[ahead 4, behind 12]")
        + _ref("refs/heads/old", _C, " ", "refs/remotes/team/old", "[gone]")
        + _ref("refs/heads/shared", _B, " ", ref, "")
        + _ref(ref, _B, " ", "", "")
    )
    assert parsers.parse_branches(data) == [
        BranchInfo("ветка", True, False, "team/release", _A, _B, 4, 12, upstream_ref=ref),
        BranchInfo("old", upstream="team/old", target_sha=_C, upstream_ref="refs/remotes/team/old"),
        BranchInfo("shared", False, False, "team/release", _B, _B, 0, 0, upstream_ref=ref),
        BranchInfo("team/release", is_remote=True, upstream="team/release", target_sha=_B),
    ]


def test_tag_message_can_start_and_end_with_line_breaks():
    message = "\nРелиз\n\nВторая строка\n"
    tags = parsers.parse_tags(
        _ref("refs/tags/light", _A, "", "commit", "", "", "", "")
        + _ref("refs/tags/версия", _B, _C, "tag", "commit", message, "Автор", "<a@b>")
    )
    assert tags == [
        TagInfo("light", _A), TagInfo("версия", _C, True, message, "Автор", "a@b"),
    ]


def test_remotes_keep_all_specs_and_strip_http_secrets():
    data = _row(
        "remote.team.srv.url\nhttps://user:secret@forge.invalid/р?key=secret#secret",
        "remote.team.srv.fetch\n+refs/heads/*:refs/remotes/team.srv/*",
        "remote.team.srv.fetch\n+refs/tags/*:refs/tags/*",
        "remote.team.srv.push\nrefs/heads/one:refs/heads/two",
        "remote.other.url\ngit@forge.invalid:team/proj",
    )
    assert parsers.parse_remotes(data) == [
        RemoteInfo("other", "git@forge.invalid:team/proj"),
        RemoteInfo("team.srv", "https://forge.invalid/р",
                   "+refs/heads/*:refs/remotes/team.srv/*\n+refs/tags/*:refs/tags/*",
                   "refs/heads/one:refs/heads/two"),
    ]
    for url in ("ssh://a:secret@host/proj", "user:secret@host:path", "a?secret@host/path"):
        assert "secret" not in repr(parsers.parse_remotes(_row("remote.x.url\n" + url)))


@pytest.mark.parametrize("detached", [True, False])
def test_v2_status_preserves_index_worktree_and_filenames(detached):
    data = _row(
        "# branch.oid " + _A, "# branch.head " + ("(detached)" if detached else "main"),
        "# branch.upstream team/main", "# branch.ab +12 -3", "# optional.header anything",
        f"1 MM N... 100644 100644 100644 {_A} {_B}  spaced \nfile.txt",
        f"1 D. N... 100644 000000 000000 {_A} {_B} replaced", "? replaced",
        f"2 R. N... 100644 100644 100644 {_A} {_B} R100 новая папка/новый", "old",
        f"u UU N... 100644 100644 100644 100644 {_A} {_B} {_C} конфликт",
        "! ignored", "? 中文.bin",
    )
    status = parsers.parse_status(data)
    assert (status.head, status.branch) == (_A, "HEAD" if detached else "main")
    assert (status.upstream, status.ahead, status.behind) == ("team/main", 12, 3)
    assert status.raw == {
        " spaced \nfile.txt": pygit2.GIT_STATUS_INDEX_MODIFIED | pygit2.GIT_STATUS_WT_MODIFIED,
        "replaced": pygit2.GIT_STATUS_INDEX_DELETED | pygit2.GIT_STATUS_WT_NEW,
        "новая папка/новый": pygit2.GIT_STATUS_INDEX_RENAMED,
        "конфликт": pygit2.GIT_STATUS_CONFLICTED, "ignored": pygit2.GIT_STATUS_IGNORED,
        "中文.bin": pygit2.GIT_STATUS_WT_NEW,
    }
    assert all(type(value) is int for value in status.raw.values())


def test_status_empty_repo_and_undeclared_filenames():
    header = _row("# branch.oid (initial)", "# branch.head main")
    status = parsers.parse_status(header + b"? \xff\0")
    assert status.head is None and status.branch == "main" and status.upstream is None
    assert list(status.raw)[0].encode("utf-8", "surrogateescape") == b"\xff"


@pytest.mark.parametrize(("parser", "data"), [
    (parsers.parse_branches, _ref("refs/heads/main", _A, "*", "refs/heads/upstream")),
    (parsers.parse_tags, _ref("refs/tags/v1", _A, "", "tag", "commit", "", "", "")),
    (parsers.parse_log, _row(_A, _A[:7], "", "", "", "x", "", "", "0", "")),
    (parsers.parse_log, _row("a", "a", "", "", "", "0", "", "", "0", "")),
    (parsers.parse_log, b"secret"),
    (parsers.parse_stashes, b"secret\0"),
    (parsers.parse_remotes, b"remote.team.url\nsecret"),
    (parsers.parse_status, _row("# branch.oid " + _A, "# branch.head main", "1 MM")),
    (parsers.parse_status, _row("# branch.oid " + _A, "# branch.head main", "bad")),
    (parsers.parse_status, b""),
])
def test_truncated_or_malformed_output_never_exposes_untrusted_data(parser, data):
    with pytest.raises(GitError) as failure:
        parser(data)
    assert "secret" not in str(failure.value)
