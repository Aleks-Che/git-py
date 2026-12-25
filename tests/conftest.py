"""Shared pytest fixtures.

``tmp_git_repo`` mirrors the TEST_PLAN.md convention: every test that
needs a real repository gets a fresh, empty one built with
``pygit2.init_repository`` in pytest's ``tmp_path`` (auto-cleaned).

``committed_repo`` is a higher-level fixture: a repo with two commits
on ``main``, one with a tracked file (``hello.txt``). Most of the
``operations``/``repository`` tests use it instead of having to set up
their own commit each time.

``make_commit`` is a factory fixture for tests that need a specific
history shape (merge targets, conflict scenarios, ...).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from collections.abc import Callable
from contextlib import closing, contextmanager
from pathlib import Path

# PySide6 ≥ 6.7 no longer ships bundled fonts, so an offscreen run falls
# back to a wide built-in font and every pixel-exact assertion (chip
# hit-tests, label elision) breaks. Point Qt at the OS font directory
# *before* the first QApplication initialises the font database.
if os.name == "nt" and "QT_QPA_FONTDIR" not in os.environ:
    _win_fonts = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Fonts"
    if _win_fonts.is_dir():
        os.environ["QT_QPA_FONTDIR"] = str(_win_fonts)

import pygit2
import pytest
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.transport import LocalTransport
from src.core.repository import RepositoryManager


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--repo-backend", choices=("local", "remote", "both"), default="both",
        help="Run shared Git scenarios with RepositoryManager, LocalTransport, or both.",
    )


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """Keep backend-specific tests intact in either full regression run."""
    if "repo_backend" in metafunc.fixturenames:
        selected = metafunc.config.getoption("--repo-backend")
        backends = ("local", "remote") if selected == "both" else (selected,)
        metafunc.parametrize("repo_backend", backends)


@pytest.fixture
def repo_reader(repo_backend):
    """Open the selected backend after the test has prepared the repository on disk."""
    @contextmanager
    def open_reader(root):
        if repo_backend == "local":
            with closing(RepositoryManager(str(root))) as manager:
                yield manager
        else:
            with RemoteRepositoryManager(LocalTransport(root)) as remote:
                remote.open()
                yield remote

    return open_reader


@pytest.fixture
def ssh_shell(monkeypatch, tmp_path):
    """Intercept OpenSSH entirely, including the login-shell command parsing."""
    # Intercept both subprocess.run (reads) and streaming Popen (network).
    popen = subprocess.Popen
    shell = Path("/bin/sh")
    if os.name == "nt":
        git = Path(shutil.which("git")).resolve()
        shell = git.parents[1] / "bin" / "sh.exe"
        if not shell.is_file():
            pytest.skip("The Git for Windows POSIX shell is unavailable")
    calls = []

    def local(argv, *args, **kwargs):
        if argv[0] != "ssh":
            return popen(argv, *args, **kwargs)
        assert kwargs["shell"] is False
        assert argv[-2] == "example.invalid"
        calls.append(argv[-1])
        kwargs["cwd"] = tmp_path
        kwargs["env"].update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        if os.name == "nt":
            env = kwargs["env"]
            env["PATH"] = str(shell.parents[1] / "usr" / "bin") + os.pathsep + env["PATH"]
        return popen([str(shell), "-c", argv[-1]], *args, **kwargs)

    monkeypatch.setattr("src.core.remote.transport.subprocess.Popen", local)
    return calls


@pytest.fixture
def tmp_git_repo(tmp_path: Path) -> Path:
    """Create and return the path to a fresh, empty Git repository."""
    repo_path = tmp_path / "repo"
    repo = pygit2.init_repository(str(repo_path), initial_head="main")
    # Hermetic repos: a developer's global ``core.autocrlf=true`` makes
    # checkouts write CRLF into the worktree and breaks byte-exact
    # assertions against blob contents (test_r1_1_merge_mid_state).
    repo.config["core.autocrlf"] = False
    return repo_path


@pytest.fixture
def committed_repo(tmp_git_repo: Path) -> RepositoryManager:
    """A repo with two commits on ``main``; ``hello.txt`` is tracked."""
    manager = RepositoryManager(str(tmp_git_repo))
    sig = pygit2.Signature("tester", "tester@example.com", int(time.time()), 0)
    (tmp_git_repo / "hello.txt").write_text("hello\n")
    manager.repo.index.add("hello.txt")
    manager.repo.index.write()
    tree1 = manager.repo.index.write_tree()
    parents: list[pygit2.Oid] = []
    c1 = manager.repo.create_commit("refs/heads/main", sig, sig, "init: hello", tree1, parents)
    (tmp_git_repo / "hello.txt").write_text("hello, world\n")
    manager.repo.index.add("hello.txt")
    manager.repo.index.write()
    tree2 = manager.repo.index.write_tree()
    manager.repo.create_commit("refs/heads/main", sig, sig, "greet the world", tree2, [c1])
    return manager


@pytest.fixture
def ssh_diverged(tmp_git_repo):
    """Three local branches whose shared file conflicts in every direction."""
    root = tmp_git_repo

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(root), *args], check=True, capture_output=True,
        ).stdout.decode("utf-8").strip()

    git("config", "user.name", "SSH tester")
    git("config", "user.email", "test@example.org")
    git("config", "commit.gpgSign", "false")
    file = root / "story.txt"
    file.write_bytes(b"common\n")
    git("add", "story.txt")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    for branch in ("feature", "dev", "main"):
        git("checkout", "-qB", branch, base)
        file.write_bytes(f"{branch} side\n".encode())
        git("commit", "-qam", branch)
    return file, git


@pytest.fixture
def interactive_history(tmp_path, request):
    """Dropping the common prerequisite makes the two remaining picks conflict."""
    root = tmp_path / "linear history"

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(root), *args], check=True, stdout=subprocess.PIPE,
        ).stdout.decode("utf-8").strip()

    root.mkdir()
    git("init", "--object-format=" + getattr(request, "param", "sha1"), "-b", "main")
    for key, value in (("user.name", "Test"), ("user.email", "test@example.com"),
                       ("core.autocrlf", "false"), ("commit.gpgSign", "false")):
        git("config", key, value)
    for subject, names in (
        ("initial", ("one", "two")), ("prerequisite", ("one", "two")),
        ("modify one", ("one",)), ("modify two", ("two",)),
    ):
        for name in names:
            (root / name).write_bytes((subject + "\n").encode())
        git("add", "--", *names)
        git("commit", "-m", subject)
    return root, git


@pytest.fixture
def ssh_upstream(tmp_path, interactive_history):
    """A server checkout one commit behind its differently named bare upstream."""
    root, git = interactive_history
    bare = tmp_path / "origin server.git"
    git("clone", "--bare", "--no-local", "-q", str(root), str(bare))
    git("remote", "add", "origin", bare.as_posix())
    git("checkout", "-qb", "client", "main~1")
    git("config", "branch.client.remote", "origin")
    git("config", "branch.client.merge", "refs/heads/main")
    return root, git, bare


@pytest.fixture
def submodule_history(tmp_path, request):
    """Uninitialized gitlink pinned one commit behind the local bare remote."""
    root = tmp_path / "super project"
    source = tmp_path / "library"
    bare = tmp_path / "upstream library.git"
    algorithm = "--object-format=" + getattr(request, "param", "sha1")

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(root), *args], check=True, stdout=subprocess.PIPE,
        ).stdout.decode("utf-8").strip()

    root.mkdir()
    source.mkdir()
    for folder in (root, source):
        git("-C", str(folder), "init", "-q", algorithm, "-b", "main")
        for key, value in (("user.name", "Test"), ("user.email", "test@example.com"),
                           ("core.autocrlf", "false"), ("commit.gpgSign", "false")):
            git("-C", str(folder), "config", key, value)
    commits = []
    for text in ("one", "two"):
        (source / "lib.txt").write_bytes((text + "\n").encode())
        git("-C", str(source), "add", "lib.txt")
        git("-C", str(source), "commit", "-qm", text)
        commits.append(git("-C", str(source), "rev-parse", "HEAD"))
    git("clone", "--bare", "-q", str(source), str(bare))
    git("config", "-f", ".gitmodules", "submodule.deps/lib.path", "deps/lib")
    git("config", "-f", ".gitmodules", "submodule.deps/lib.url", bare.as_posix())
    git("add", ".gitmodules")
    git("update-index", "--add", "--cacheinfo", "160000", commits[0], "deps/lib")
    git("commit", "-qm", "Pin library")
    return root, git, bare, *commits


@pytest.fixture
def patch_mailbox(interactive_history, tmp_path):
    """Two independent mail commits that conflict on a different starting branch."""
    from src.core.patches import export_patch

    root, git = interactive_history
    repo = RepositoryManager(str(root))
    try:
        mailbox = tmp_path / "входящие письма.mbox"
        mailbox.write_bytes(export_patch(repo, "series", "HEAD~1", "HEAD"))
    finally:
        repo.close()
    git("checkout", "-q", "-b", "recipient", "HEAD~3")
    git("config", "user.name", "Recipient")
    git("config", "user.email", "recipient@example.org")
    return root, git, mailbox


@pytest.fixture
def linked_worktree(committed_repo, tmp_path):
    """A real linked checkout with a separate index on an agents-style branch."""
    branch = committed_repo.repo.create_branch(
        "agents-ide/run/test-worktree", committed_repo.repo.head.peel(),
    )
    path = tmp_path / "linked worktree"
    committed_repo.repo.add_worktree("linked", str(path), branch)
    manager = RepositoryManager(str(path))
    try:
        yield manager
    finally:
        manager.close()
        committed_repo.release_handles()


@pytest.fixture
def make_stale_index():
    """Reproduce the stale CRLF size / LF content reported in math-portal."""
    def make(manager, paths=("stale [1].txt", "stale [2].txt")):
        repo = manager.repo
        root = Path(repo.workdir)
        (root / ".gitattributes").write_bytes(b"stale* text eol=lf\n")
        repo.index.add(".gitattributes")
        for path in paths:
            (root / path).write_bytes(b"first\r\nsecond\r\n")
            # Keep the CRLF stat entry older than the index. Otherwise the
            # racily-clean safeguard can store size 0 and mask the stale size.
            stamp = int(time.time()) - 10
            os.utime(root / path, (stamp, stamp))
            repo.index.add(path)
        repo.index.write()
        signature = repo.head.peel().author
        repo.create_commit(
            "HEAD", signature, signature, "Files with normalized line endings",
            repo.index.write_tree(), [repo.head.target],
        )
        for path in paths:
            (root / path).write_bytes(b"first\nsecond\n")
        return list(paths)

    return make


@pytest.fixture
def packed_repo(committed_repo: RepositoryManager):
    """A packed repo for real Windows handle/rename regressions."""
    committed_repo.release_handles()
    subprocess.run(
        ["git", "-C", committed_repo.path, "repack", "-ad"],
        check=True, capture_output=True, timeout=15,
    )
    try:
        yield committed_repo
    finally:
        committed_repo.close()


@pytest.fixture
def make_commit(tmp_git_repo: Path) -> Callable[..., pygit2.Oid]:
    """Return a factory ``(message, files=None, parents=(), ref="refs/heads/main") -> Oid``.

    ``files`` is an optional ``{path: content}`` dict; when provided the
    contents are written to the worktree and staged before committing.
    ``parents`` is a list of parent OIDs (or commits); empty for a
    first commit. ``ref`` defaults to ``refs/heads/main``; pass something
    like ``refs/heads/feature`` to commit onto a different branch.
    """
    repo = pygit2.Repository(str(tmp_git_repo))
    sig = pygit2.Signature("tester", "tester@example.com", int(time.time()), 0)

    def _make(
        message: str,
        files: dict[str, str] | None = None,
        parents: list[pygit2.Oid] | None = None,
        ref: str = "refs/heads/main",
    ) -> pygit2.Oid:
        parents = parents if parents is not None else []
        parent_oids = [p if isinstance(p, pygit2.Oid) else pygit2.Oid(bytes(p)) for p in parents]
        if files:
            for path, content in files.items():
                full = tmp_git_repo / path
                full.parent.mkdir(parents=True, exist_ok=True)
                full.write_text(content)
                repo.index.add(path)
            repo.index.write()
            tree_oid = repo.index.write_tree()
        else:
            builder = repo.TreeBuilder()
            if parents:
                # Inherit the tree from the first parent so subsequent
                # commits without explicit files don't look "empty".
                parent_tree = repo[parents[0]].tree
                builder = repo.TreeBuilder(parent_tree)
            tree_oid = builder.write()
        return repo.create_commit(ref, sig, sig, message, tree_oid, parent_oids)

    return _make


@pytest.fixture
def repo256(tmp_path):
    subprocess.run(["git", "init", "--object-format=sha256", "-b", "main", str(tmp_path)],
                   check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "SHA test"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "test@example.org"],
                   check=True)
    return tmp_path
