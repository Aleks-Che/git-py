"""R9. Measure the actual SSH read path up to delivery in Qt, without network or paint."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from statistics import median
from time import perf_counter

import pytest
from src.core.remote.target import SshTarget
from src.viewmodels import graph_viewmodel
from src.viewmodels.remote_repository_viewmodel import RemoteRepositoryViewModel
from src.viewmodels.repo_tabs_viewmodel import RepoTab

_COMMITS = 5000


def _make_history(root: Path) -> None:
    """Pack 50 short forks and merges in one import, outside the measured interval."""
    def git(*args: str, data: bytes | None = None) -> None:
        subprocess.run(
            ["git", "-c", "user.name=Tester", "-c", "user.email=test@example.org", *args],
            cwd=root, input=data, check=True, timeout=60,
            env=dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull),
        )

    stream = bytearray()
    for i in range(1, _COMMITS + 1):
        # 98 branches from 97, 99 continues on main, 100 merges 98 into 99.
        branch = "topic" if i % 100 == 98 else "main"
        subject = f"Change {i}"
        stream.extend((
            f"commit refs/heads/{branch}\nmark :{i}\n"
            f"committer Tester <test@example.org> {1700000000 + i} +0000\n"
            f"data {len(subject)}\n{subject}\n"
        ).encode())
        if branch == "topic":
            stream.extend(f"from :{i - 1}\n".encode())
        elif i % 100 == 0:
            stream.extend(f"merge :{i - 2}\n".encode())
        stream.extend(f"M 100644 inline version\ndata {len(str(i))}\n{i}\n\n".encode())
    stream.extend(b"reset refs/tags/v1.0\nfrom :4900\n\ndone\n")
    git("fast-import", "--quiet", data=bytes(stream))
    git("read-tree", "HEAD")
    git("remote", "add", "origin", "../origin.git")
    version = root / "version"
    version.write_bytes(b"draft")
    git("stash", "push", "-qm", "draft")
    version.write_bytes(b"staged")
    git("add", "version")
    version.write_bytes(b"unstaged")


def _read_screen(qtbot, tab, limit):
    vm = RemoteRepositoryViewModel({
        "graph_history_limit": limit, "remote_control_master": False,
    })
    ready, errors = [], []
    vm.error_occurred.connect(errors.append)
    # The selection signal follows application of both the graph and working tree.
    vm.selection_changed.connect(lambda: ready.append(perf_counter()))
    start = perf_counter()
    vm.activate(tab)
    qtbot.waitUntil(lambda: bool(ready or errors), timeout=60000)
    assert not errors, errors
    qtbot.waitUntil(lambda: not vm._history.has_workers)
    return vm, ready[0] - start


@pytest.mark.parametrize("limit", [graph_viewmodel.DEFAULT_GRAPH_HISTORY_LIMIT, _COMMITS])
def test_ssh_screen_batches_5000_commits(qtbot, tmp_git_repo, ssh_shell, monkeypatch, limit):
    """Run with pytest -s for medians. ssh_shell substitutes only the OpenSSH child."""
    _make_history(tmp_git_repo)
    tab = RepoTab(f"~/{tmp_git_repo.name}", SshTarget("example.invalid"))
    build = graph_viewmodel.build_graph
    layouts, totals, calls = [], [], []

    def timed_layout(*args, **kwargs):
        start = perf_counter()
        result = build(*args, **kwargs)
        layouts.append(perf_counter() - start)
        return result

    monkeypatch.setattr(graph_viewmodel, "build_graph", timed_layout)
    for _ in range(3):
        before = len(ssh_shell)
        vm, elapsed = _read_screen(qtbot, tab, limit)
        totals.append(elapsed)
        assert not vm.busy and vm.snapshot.total == _COMMITS
        assert vm.graph.truncated_count == _COMMITS - limit
        rows = vm.snapshot.rows
        commits = [row for row in rows if row["kind"] == "commit"]
        assert len(commits) == limit
        assert sum(len(row["parents"]) == 2 for row in commits) == limit // 100
        assert rows[0]["kind"] == "wip" and any(row["kind"] == "stash" for row in rows)
        assert set(vm.groups) == {"Staged", "Unstaged"}
        assert vm.snapshot.head == (commits[0]["sha"], "main")
        assert set(vm.branches.branch_tips()) == {"refs/heads/main", "refs/heads/topic"}
        assert [tag.name for tag in vm.branches.tags()] == ["v1.0"]
        assert [item.name for item in vm.branches.remotes()] == ["origin"]
        calls.append(len(ssh_shell) - before)
        assert 1 <= calls[-1] <= 3
        vm.deactivate()

    assert len(layouts) == len(totals)
    print(
        f"SSH via local sh, {limit}/{_COMMITS} commits, calls={calls}, "
        f"median to VM={median(totals) * 1000:.1f} ms, "
        f"median build_graph={median(layouts) * 1000:.1f} ms"
    )
    assert median(layouts) < 1.0
