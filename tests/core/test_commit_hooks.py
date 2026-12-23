"""Exercise Git's own hook order, author handling and interruption boundaries."""
import os
import subprocess
from threading import Event, Thread

import pygit2
import pytest
from src.core.amend import preview_amend
from src.core.commit_execution import CommitExecutionError, execute_commit
from src.core.exceptions import GitError
from src.core.repository import RepositoryManager

AUTHOR = pygit2.Signature("Автор", "author@example.org", 1600000000, -210)
COMMITTER = pygit2.Signature("Maintainer", "maintainer@example.org", 1700000000, 330)
AUTHOR_LINE = "Автор <author@example.org> 1600000000 -0330"
COMMITTER_LINE = "Maintainer <maintainer@example.org> 1700000000 +0530"


@pytest.fixture
def checkout(request, monkeypatch):
    # Do not let a developer's hooks, signing settings or alternate index participate.
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS", "GIT_TEMPLATE_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    root = request.getfixturevalue(getattr(request, "param", "tmp_git_repo"))

    def git(*args, env=None):
        data = subprocess.check_output(
            ["git", "-C", str(root), *args], env={**os.environ, **(env or {})},
        )
        return data.decode("utf-8").rstrip("\n")

    git("config", "core.autocrlf", "false")
    git("config", "commit.gpgSign", "false")
    git("config", "user.name", "Local User")
    git("config", "user.email", "local@example.org")
    repo = RepositoryManager(str(root))
    try:
        yield repo, root, git
    finally:
        repo.close()


def _hook(root, name, script, *, directory=".git/hooks"):
    path = root / directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(("#!/bin/sh\nset -eu\n" + script + "\n").encode())
    path.chmod(0o755)
    return path


def _stage_partial(root, git):
    file = root / "partial file.txt"
    file.write_bytes(b"staged\n")
    git("add", "--", file.name)
    file.write_bytes(b"staged\nprivate edit\n")
    (root / "untracked").write_bytes(b"not for commit\n")
    return file


def _base(root, git):
    (root / "partial file.txt").write_bytes(b"base\n")
    (root / "other").write_bytes(b"unchanged\n")
    git("add", "--", "partial file.txt", "other")
    git("commit", "-qm", "base")
    (root / "other").write_bytes(b"unrelated edit\n")
    return git("rev-parse", "HEAD")


@pytest.mark.parametrize("checkout", ["tmp_git_repo", "repo256"], indirect=True)
def test_initial_commit_runs_real_hooks_and_uses_their_index_and_message(checkout):
    repo, root, git = checkout
    file = _stage_partial(root, git)
    _hook(root, "pre-commit", """
        echo pre >> .git/order
        echo checking-index
        test "$(git show ':partial file.txt')" = staged
        echo generated > generated
        git add -- generated
    """)
    _hook(root, "prepare-commit-msg", """
        echo "prepare:$2" >> .git/order
        printf '\\nPrepared by hook\\n' >> "$1"
    """)
    _hook(root, "commit-msg", """
        echo validate >> .git/order
        grep -q 'Prepared by hook' "$1"
        echo 'Reviewed: yes' >> "$1"
    """)
    _hook(root, "post-commit", """
        git rev-parse HEAD >> .git/order
        echo post-finished >&2
        exit 1
    """)
    message = "--no-verify & $HOME · Пример\n\n# keep this line"
    result = execute_commit(repo, message, author=AUTHOR, committer=COMMITTER)
    assert result.sha == git("rev-parse", "HEAD")
    assert result.previous_sha is None and result.ref == "refs/heads/main"
    assert result.index_changed and not result.cancelled and not result.timed_out
    assert "checking-index" in result.output and "post-finished" in result.output
    assert (root / ".git/order").read_text().splitlines() == [
        "pre", "prepare:message", "validate", result.sha,
    ]
    headers, body = git("cat-file", "commit", "HEAD").split("\n\n", 1)
    assert f"author {AUTHOR_LINE}" in headers.splitlines()
    assert f"committer {COMMITTER_LINE}" in headers.splitlines()
    assert body.startswith(message) and body.endswith("Prepared by hook\nReviewed: yes")
    assert git("show", "HEAD:generated") == "generated"
    assert git("show", f"HEAD:{file.name}") == git("show", f":{file.name}") == "staged"
    assert git("diff", "--cached", "--name-only") == ""
    assert file.read_bytes() == b"staged\nprivate edit\n"
    assert (root / "untracked").read_bytes() == b"not for commit\n"
    assert git("ls-files", "--", "untracked") == ""


@pytest.mark.parametrize("absolute", [True, False])
def test_configured_hooks_path_overrides_default_and_committer_defaults_to_author(
    checkout, absolute,
):
    repo, root, git = checkout
    parent = _base(root, git)
    _stage_partial(root, git)
    _hook(root, "pre-commit", "exit 12")
    directory = "project hooks/checks"
    _hook(root, "pre-commit", "echo custom-hook >&2", directory=directory)
    _hook(root, "commit-msg", 'echo final-subject > "$1"', directory=directory)
    git("config", "core.hooksPath", (root / directory).as_posix() if absolute else directory)
    result = execute_commit(repo, "reviewed", author=AUTHOR)
    assert "custom-hook" in result.output and not result.index_changed
    assert result.subject == git("log", "-1", "--format=%s") == "final-subject"
    headers = git("cat-file", "commit", result.sha).split("\n\n", 1)[0].splitlines()
    assert f"parent {parent}" in headers
    assert f"author {AUTHOR_LINE}" in headers and f"committer {AUTHOR_LINE}" in headers
    assert git("show", "HEAD:other") == "unchanged"
    assert (root / "other").read_bytes() == b"unrelated edit\n"


@pytest.mark.parametrize("hook", ["pre-commit", "prepare-commit-msg", "commit-msg"])
def test_hook_rejection_reports_both_streams_and_leaves_one_retry(checkout, hook):
    repo, root, git = checkout
    original = _base(root, git)
    file = _stage_partial(root, git)
    before = git("ls-files", "--stage", "-z")
    failing = _hook(root, hook, """
        echo checking-before-reject
        echo 'отказ проверки' >&2
        exit 17
    """)
    _hook(root, "post-commit", "echo post >> .git/posted")
    with pytest.raises(CommitExecutionError) as caught:
        execute_commit(repo, "retry this")
    failure = caught.value
    assert isinstance(failure, GitError)
    assert "checking-before-reject" in failure.output and "отказ проверки" in failure.output
    assert not failure.cancelled and not failure.timed_out and not failure.index_changed
    assert git("rev-parse", "HEAD") == original
    assert git("ls-files", "--stage", "-z") == before
    assert file.read_bytes() == b"staged\nprivate edit\n"
    assert not (root / ".git/posted").exists()
    failing.unlink()
    result = execute_commit(repo, "retry this")
    assert git("rev-parse", f"{result.sha}^") == original
    assert (root / ".git/posted").read_text().splitlines() == ["post"]


def test_unreadable_index_after_commit_is_a_warning_not_an_invitation_to_retry(
    checkout, monkeypatch,
):
    from src.core import commit_execution

    repo, root, git = checkout
    _stage_partial(root, git)
    original = commit_execution._index

    def read_index(storage):
        if (root / ".git/done").exists():
            raise GitError("index unavailable")
        return original(storage)

    monkeypatch.setattr(commit_execution, "_index", read_index)
    _hook(root, "post-commit", "echo saved > .git/done")
    result = execute_commit(repo, "once")
    assert result.sha == git("rev-parse", "HEAD")
    assert "already exists" in result.warning and "index" in result.warning


def test_veto_after_hook_replaces_a_staged_blob_reports_and_keeps_that_exact_blob(checkout):
    repo, root, git = checkout
    original = _base(root, git)
    file = _stage_partial(root, git)
    _hook(root, "pre-commit", """
        oid=$(echo formatted | git hash-object -w --stdin)
        git update-index --cacheinfo 100644 "$oid" 'partial file.txt'
        echo 'review formatter edits' >&2
        exit 1
    """)
    with pytest.raises(CommitExecutionError) as caught:
        execute_commit(repo, "format")
    assert caught.value.index_changed and "review formatter edits" in caught.value.output
    assert git("rev-parse", "HEAD") == original
    assert git("show", f":{file.name}") == "formatted"
    assert file.read_bytes() == b"staged\nprivate edit\n"


@pytest.mark.parametrize("hook", ["pre-commit", "post-commit"])
def test_head_from_another_writer_is_never_claimed_as_our_commit(checkout, hook):
    repo, root, git = checkout
    parent = _base(root, git)
    _stage_partial(root, git)
    # A second writer can share the timestamp, address and parent. Its new tip
    # must not become an Undo target, even when Git ignores a post-hook's exit.
    _hook(root, hook, f"""
        echo staged-by-hook > generated
        git add generated
        export GIT_COMMITTER_NAME=External
        export GIT_COMMITTER_EMAIL=maintainer@example.org
        export GIT_COMMITTER_DATE='@1700000000 -0330'
        foreign=$(git commit-tree "$(git write-tree)" -p {parent} -m external)
        git update-ref HEAD "$foreign"
        echo moved-externally >&2
        exit 1
    """)
    with pytest.raises(CommitExecutionError) as caught:
        execute_commit(repo, "my change", committer=COMMITTER)
    assert "moved-externally" in caught.value.output and caught.value.index_changed
    assert git("log", "-1", "--format=%cn:%s") == "External:external"
    assert git("rev-parse", "HEAD^") == parent
    assert git("show", ":generated") == "staged-by-hook"


@pytest.mark.parametrize("cancelled", [True, False])
def test_cancel_before_start_and_foreign_index_lock_do_not_run_hooks(checkout, cancelled):
    repo, root, git = checkout
    original = _base(root, git)
    _stage_partial(root, git)
    before = git("ls-files", "--stage", "-z")
    _hook(root, "pre-commit", "echo ran > .git/unexpected")
    cancel = Event()
    lock = root / ".git/index.lock"
    if cancelled:
        cancel.set()
    else:
        lock.write_bytes(b"other writer")
    with pytest.raises(GitError) as caught:
        execute_commit(repo, "blocked", cancel=cancel)
    assert not (root / ".git/unexpected").exists()
    if cancelled:
        assert isinstance(caught.value, CommitExecutionError) and caught.value.cancelled
    else:
        assert lock.read_bytes() == b"other writer"
    assert git("rev-parse", "HEAD") == original
    assert git("ls-files", "--stage", "-z") == before


@pytest.mark.parametrize("checkout", ["tmp_git_repo", "repo256"], indirect=True)
def test_amend_preserves_original_author_parent_and_unstaged_bytes(checkout):
    repo, root, git = checkout
    parent = _base(root, git)
    git("commit", "--allow-empty", "-qm", "original", env={
        "GIT_AUTHOR_NAME": AUTHOR.name, "GIT_AUTHOR_EMAIL": AUTHOR.email,
        "GIT_AUTHOR_DATE": "@1600000000 -0330",
    })
    file = _stage_partial(root, git)
    preview = preview_amend(repo)
    _hook(root, "pre-commit", "echo amend-checked >&2")
    _hook(root, "commit-msg", 'printf "\\nAmended by hook\\n" >> "$1"')
    result = execute_commit(repo, "replacement", preview=preview, committer=COMMITTER)
    assert result.sha == git("rev-parse", "HEAD") != preview.sha
    assert git("show", "-s", "--format=%P", "HEAD") == parent
    headers, body = git("cat-file", "commit", "HEAD").split("\n\n", 1)
    assert f"author {AUTHOR_LINE}" in headers.splitlines()
    assert f"committer {COMMITTER_LINE}" in headers.splitlines()
    assert body.startswith("replacement") and body.endswith("Amended by hook")
    assert "amend-checked" in result.output and not result.index_changed
    assert git("show", f"HEAD:{file.name}") == "staged"
    assert file.read_bytes() == b"staged\nprivate edit\n"
    assert (root / "other").read_bytes() == b"unrelated edit\n"


def test_message_only_amend_of_detached_merge_runs_post_rewrite(checkout):
    repo, root, git = checkout
    left = _base(root, git)
    tree = git("rev-parse", "HEAD^{tree}")
    right = git("commit-tree", tree, "-m", "side")
    merge = git("commit-tree", tree, "-p", left, "-p", right, "-m", "merged")
    git("checkout", "-q", "--detach", merge)
    preview = preview_amend(repo)
    assert preview.branch is None and not preview.staged_paths
    _hook(root, "post-rewrite", 'test "$1" = amend\ncat > .git/rewrite')
    result = execute_commit(repo, "updated merge message", preview=preview, committer=COMMITTER)
    assert result.previous_sha == merge and result.ref == "HEAD"
    assert result.sha == git("rev-parse", "HEAD") != merge
    assert git("show", "-s", "--format=%P", result.sha) == f"{left} {right}"
    assert git("rev-parse", "main") == left
    assert git("rev-parse", "HEAD^{tree}") == tree
    assert (root / ".git/rewrite").read_text().split() == [merge, result.sha]
    assert (root / "other").read_bytes() == b"unrelated edit\n"


@pytest.mark.parametrize("change", ["index", "branch", "head", "published"])
def test_stale_amend_is_stopped_before_any_hook_runs(checkout, change):
    repo, root, git = checkout
    _base(root, git)
    file = _stage_partial(root, git)
    preview = preview_amend(repo)
    if change == "index":
        file.write_bytes(b"different staged bytes\n")
        git("add", "--", file.name)
    elif change == "branch":
        git("checkout", "-qb", "same-tip")
    elif change == "head":
        git("commit", "-qm", "external")
    else:
        git("update-ref", "refs/remotes/origin/release", "HEAD")
    _hook(root, "pre-commit", "echo ran > .git/unexpected")
    before = git("rev-parse", "HEAD"), git("ls-files", "--stage", "-z"), file.read_bytes()
    with pytest.raises(GitError):
        execute_commit(repo, "stale", preview=preview)
    assert not (root / ".git/unexpected").exists()
    assert before == (git("rev-parse", "HEAD"), git("ls-files", "--stage", "-z"), file.read_bytes())


@pytest.mark.parametrize("hook", ["pre-commit", "post-commit"])
@pytest.mark.parametrize("interrupt", ["cancel", "timeout"])
def test_interruption_reports_whether_head_already_moved(checkout, hook, interrupt):
    repo, root, git = checkout
    original = _base(root, git)
    file = _stage_partial(root, git)
    before_commit = hook == "pre-commit"
    edit = "echo hook > generated\ngit add generated\n" if before_commit else ""
    script = _hook(root, hook, edit + """
        echo hook-running >&2
        echo ready > .git/hook-started
        sleep 10
    """)
    started = root / ".git/hook-started"
    cancel, done = Event(), Event()

    def cancel_after_start():
        while not done.wait(0.01):
            if started.is_file():
                cancel.set()
                return

    waiter = Thread(target=cancel_after_start) if interrupt == "cancel" else None
    if waiter:
        waiter.start()
    try:
        if before_commit:
            with pytest.raises(CommitExecutionError) as caught:
                execute_commit(repo, "once", cancel=cancel, timeout=6 if waiter else 2)
            outcome = caught.value
        else:
            outcome = execute_commit(repo, "once", cancel=cancel, timeout=6 if waiter else 2)
    finally:
        done.set()
        if waiter:
            waiter.join()
    assert started.is_file() and "hook-running" in outcome.output
    assert outcome.cancelled == (interrupt == "cancel")
    assert outcome.timed_out == (interrupt == "timeout")
    assert file.read_bytes() == b"staged\nprivate edit\n"
    assert (root / "other").read_bytes() == b"unrelated edit\n"
    script.unlink()
    if before_commit:
        assert git("rev-parse", "HEAD") == original and outcome.index_changed
        assert git("show", ":generated") == "hook"
        assert git("show", f":{file.name}") == "staged"
        execute_commit(repo, "once")
    else:
        assert outcome.sha == git("rev-parse", "HEAD") and outcome.warning
        assert not outcome.index_changed
        with pytest.raises(GitError):
            execute_commit(repo, "once")
        assert git("rev-parse", "HEAD") == outcome.sha
    assert git("rev-parse", "HEAD^") == original
    assert git("rev-list", "--count", "HEAD") == "2"
