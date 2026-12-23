"""A rare match beyond 5,000 commits must remain reachable without blocking Qt."""

import subprocess

from PySide6.QtCore import QTimer
from src.core.history_query import HistoryQuery
from src.core.repository import RepositoryManager
from src.viewmodels.graph_viewmodel import GraphViewModel


def test_search_large_history_then_reveal_root(qtbot, tmp_git_repo):
    # One packed import keeps this much cheaper than 5,001 worktree/index writes.
    commands = bytearray()
    for i in range(5001):
        commands.extend((
            "commit refs/heads/main\n"
            f"committer Alex <alex@example.com> {1710000000 + i} +0000\n"
            "data 4\ndocs\n"
        ).encode())
        if i == 0:
            commands.extend(b"M 100644 inline docs/guide.md\ndata 5\nGuide\n")
        commands.extend(f"M 100644 inline version\ndata {len(str(i))}\n{i}\n\n".encode())
    subprocess.run(
        ["git", "fast-import", "--quiet"], input=commands + b"done\n",
        cwd=tmp_git_repo, check=True, timeout=30,
    )
    manager = RepositoryManager(str(tmp_git_repo))
    root = manager.get_commit("HEAD~5000").sha
    graph = GraphViewModel(history_limit=500, async_enabled=True)
    graph.set_repository(manager)
    assert root not in graph._visible_shas
    query = HistoryQuery(author="Alex", path="docs", refs=("HEAD",), limit=5000)
    ticks = []
    timer = QTimer(graph)
    timer.timeout.connect(lambda: ticks.append(True))
    timer.start(10)
    with qtbot.waitSignal(graph.search_results_changed, timeout=15000) as empty:
        graph.search_commits(query)
    assert empty.args == [[]]
    assert ticks and graph.search_has_more and graph.search_scanned == 5000
    with qtbot.waitSignal(graph.search_results_changed, timeout=15000) as found:
        graph.load_more_search_results()
    assert found.args == [[root]]
    assert not graph.search_has_more and graph.search_scanned == 5001
    ticks.clear()
    with qtbot.waitSignal(graph.commit_revealed, timeout=20000) as revealed:
        graph.reveal_search_match(None, 1)
    timer.stop()
    assert ticks and revealed.args == [root]
    assert root in graph._visible_shas and graph.truncated_count == 0
