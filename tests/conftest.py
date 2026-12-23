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
import subprocess
import time
from collections.abc import Callable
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
from src.core.repository import RepositoryManager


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
