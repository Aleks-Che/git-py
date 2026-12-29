"""Run explicitly with python -m pytest -q -s tools/profile_review.py, without other suites."""
import gc
import os
import subprocess
import sys
from contextlib import contextmanager
from statistics import median
from threading import get_ident
from time import perf_counter

import pygit2
import pytest
from PySide6.QtCore import QTimer
from src.core.graph_v2 import build_graph, graph_to_dicts
from src.core.models import BranchInfo, CommitInfo
from src.core.repository import RepositoryManager
from src.ui.widgets.graph_panel import GraphTableWidget
from src.viewmodels.main_viewmodel import MainViewModel
from src.viewmodels.session_refresh import SnapshotRequest
from tests.viewmodels.test_remote_performance import _make_history


@contextmanager
def _event_gaps(samples):
    """Longest wall time between GUI callbacks, including first and last intervals."""
    ticks = [perf_counter()]
    timer = QTimer()
    timer.setInterval(5)
    timer.timeout.connect(lambda: ticks.append(perf_counter()))
    timer.start()
    try:
        yield
    finally:
        timer.stop()
        ticks.append(perf_counter())
        samples.append(max(b - a for a, b in zip(ticks, ticks[1:], strict=False)) * 1000)


def _process_peak_mib() -> float:
    """Report the process high-water mark. Run each width in a fresh process."""
    if sys.platform == "win32":
        value = subprocess.check_output([
            "powershell.exe", "-NoProfile", "-Command",
            f"(Get-Process -Id {os.getpid()}).PeakWorkingSet64",
        ], timeout=15)
        return int(value) / 2**20
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (2**20 if sys.platform == "darwin" else 1024)


def oid(i):
    return f"{i:040x}"


@pytest.mark.parametrize("width", [1, 100])
def test_cells(width):
    # 5000 - width common ancestors and width siblings at the tip.
    base = 5000 - width
    commits = [
        CommitInfo(
            oid(i), oid(i)[-7:], "msg", "a", "a@example.org", i, "a", "a@example.org", i,
            [oid(min(i - 1, base))] if i > 1 else [],
        )
        for i in range(5000, 0, -1)
    ]
    branches = [
        BranchInfo("main" if not j else f"feature-{j}", is_head=j == 0, target_sha=oid(5000 - j))
        for j in range(width)
    ]
    times, conversions = [], []
    for iteration in range(3):
        gc.collect()
        start = perf_counter()
        graph = build_graph(commits, branches, head_commit_sha=oid(5000))
        mid = perf_counter()
        rows = graph_to_dicts(graph)
        end = perf_counter()
        times.append((mid - start) * 1000)
        conversions.append((end - mid) * 1000)
        assert len(rows) == 5000
        if iteration < 2:
            del graph, rows

    # Count identities after recording the peak. The temporary dictionary
    # itself can be large enough to distort a wide-graph measurement.
    process_peak = _process_peak_mib()
    total = sum(len(r["cells"]) for r in rows)
    empty = sum(c["t"] == 0 for r in rows for c in r["cells"])
    unique = {id(obj): obj for row in rows for obj in (row["cells"], *row["cells"])}
    size = sum(map(sys.getsizeof, unique.values()))
    assert median(times) < 1000
    print(
        f"{width=} {total=} {empty=} cells={size / 2**20:.2f} MiB "
        f"build_graph={median(times):.1f} ms graph_to_dicts={median(conversions):.1f} ms "
        f"process_peak={process_peak:.1f} MiB"
    )


@pytest.fixture
def local(tmp_path, monkeypatch, qapp):
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    root = tmp_path / "repo"
    repo = pygit2.init_repository(str(root), initial_head="main")
    repo.config["core.autocrlf"] = False
    repo.config["user.name"] = "Review"
    repo.config["user.email"] = "review@example.org"
    repo.free()

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(root), *args], stderr=subprocess.PIPE, timeout=30,
        ).strip()

    vm = MainViewModel(
        async_enabled=True, auto_fetch_enabled=False, config_path=tmp_path / "cfg.json",
    )
    try:
        yield root, git, vm
    finally:
        vm.stop_worktree_refresh()
        vm.close_repository()


@pytest.mark.parametrize("limit", [500, 5000])
def test_post_fetch(local, limit, qtbot, monkeypatch):
    root, git, vm = local
    _make_history(root)
    git("clone", "--bare", "--no-local", ".", "../origin.git")
    git("remote", "set-url", "origin", (root.parent / "origin.git").as_posix())
    manager = RepositoryManager(str(root))
    vm.set_repository(manager, refresh=False)
    vm.stop_worktree_refresh()
    graph = vm.graph_view_model()
    graph.history_limit = limit
    gui = get_ident()
    reads, deliveries, updates, widths = [], [], [], []
    read_snapshot = SnapshotRequest.read

    def timed_snapshot(request):
        assert get_ident() != gui
        start = perf_counter()
        snapshot = read_snapshot(request)
        end = perf_counter()
        reads.append((id(snapshot.rows), end, (end - start) * 1000))
        return snapshot

    class TimedGraph(GraphTableWidget):
        width_ms = 0.0

        def _on_graph_updated(self, rows):
            if not rows:  # Repository closure is outside the measurement.
                return super()._on_graph_updated(rows)
            start = perf_counter()
            assert get_ident() == gui
            # Includes the queued Qt delivery and the earlier ViewModel slots.
            row_id, ready, _ = reads[-1]
            assert id(rows) == row_id
            deliveries.append((start - ready) * 1000)
            self.width_ms = 0.0
            super()._on_graph_updated(rows)
            updates.append((perf_counter() - start) * 1000)
            widths.append(self.width_ms)

        def _measure_columns(self):
            start = perf_counter()
            result = super()._measure_columns()
            self.width_ms += (perf_counter() - start) * 1000
            return result

    monkeypatch.setattr(SnapshotRequest, "read", timed_snapshot)
    widget = TimedGraph(graph)
    qtbot.addWidget(widget)
    errors = []
    vm.error_occurred.connect(errors.append)
    status_reads, refreshes, starts, finished, gaps = [], [], [], [], []
    get_status = RepositoryManager.get_raw_status
    refresh = vm._refresh_all_views

    def counted(mgr):
        status_reads.append(get_ident())
        return get_status(mgr)

    def timed():
        assert get_ident() == gui
        start = perf_counter()
        starts.append(start)
        refresh()
        refreshes.append((perf_counter() - start) * 1000)

    def wait():
        qtbot.waitUntil(lambda: not vm.session_workers_running(), timeout=30000)
        assert not errors

    monkeypatch.setattr(RepositoryManager, "get_raw_status", counted)
    monkeypatch.setattr(vm, "_refresh_all_views", timed)
    vm.load_repository_data()
    wait()
    assert len(status_reads) == len(reads) == len(deliveries) == len(updates) == len(widths) == 1
    assert gui not in status_reads
    print(
        f"{limit=} open_reads={len(status_reads)} open_gui_reads={status_reads.count(gui)} "
        f"snapshot={reads[0][2]:.2f} ms delivery_to_widget={deliveries[0]:.2f} ms "
        f"widget={updates[0]:.2f} ms columns={widths[0]:.2f} ms"
    )
    status_reads.clear()

    def on_applied():
        if starts and len(finished) < len(starts):
            finished.append((perf_counter() - starts[-1]) * 1000)

    vm.busy_changed.connect(lambda busy: None if busy else on_applied())
    totals = []
    for _ in range(3):
        start = perf_counter()
        with _event_gaps(gaps):
            vm.fetch_changes("origin")
            wait()
        totals.append((perf_counter() - start) * 1000)
    assert len(refreshes) == len(finished) == len(status_reads) == 3
    assert len(reads) == len(deliveries) == len(updates) == len(widths) == 4
    assert gui not in status_reads
    print(
        f"3 Fetch, {limit=} reads={len(status_reads)} gui_reads={status_reads.count(gui)} "
        f"dispatch={median(refreshes):.1f} ms refresh={median(finished):.1f} ms "
        f"total={median(totals):.1f} ms max_event_gap={median(gaps):.1f} ms "
        f"snapshot={median(t[2] for t in reads[1:]):.2f} ms "
        f"delivery_to_widget={median(deliveries[1:]):.2f} ms "
        f"widget={median(updates[1:]):.2f} ms columns={median(widths[1:]):.2f} ms"
    )


def test_unstage_all(local, qtbot, monkeypatch):
    root, git, vm = local
    paths = [f"file-{i}.txt" for i in range(100)]
    for name in paths:
        (root / name).write_bytes(b"a")
    git("add", "-A")
    git("commit", "-qm", "base")
    for name in paths:
        (root / name).write_bytes(b"b")
    git("add", "-A")
    manager = RepositoryManager(str(root))
    vm.set_repository(manager, refresh=False)
    vm.stop_worktree_refresh()
    vm.load_repository_data()
    qtbot.waitUntil(lambda: not vm.session_workers_running(), timeout=10000)
    assert len(vm.commit_panel_view_model().staged_files()) == len(paths)
    original = subprocess.Popen
    run = subprocess.run
    resets, processes = [], []
    timings = []
    gui = get_ident()

    def timed_run(args, *rest, **kwargs):
        start = perf_counter()
        result = run(args, *rest, **kwargs)
        elapsed = (perf_counter() - start) * 1000
        if os.path.basename(str(args[0])).lower() in ("git", "git.exe"):
            cmd = next((arg for arg in args if arg in {"ls-files", "reset", "status", "diff"}),
                       "other")
            timings[-1].append((cmd, elapsed))
        return result

    def counted(args, *rest, **kwargs):
        if os.path.basename(str(args[0])).lower() in ("git", "git.exe"):
            processes.append(get_ident())
            if "reset" in args:
                resets.append(get_ident())
        return original(args, *rest, **kwargs)

    durations, controls, gaps, publication, totals = [], [], [], [], []
    panel = vm.commit_panel_view_model()
    process_counts = []

    def published():
        if not panel.staged_files():
            publication.append((perf_counter() - start) * 1000)

    panel.file_changes_changed.connect(published)
    for _ in range(3):
        with monkeypatch.context() as context:
            before = len(processes)
            timings.append([])
            context.setattr(subprocess, "Popen", counted)
            context.setattr(subprocess, "run", timed_run)
            start = perf_counter()
            with _event_gaps(gaps):
                vm.unstage_all_staged()
                durations.append((perf_counter() - start) * 1000)
                qtbot.waitUntil(lambda: not vm.session_workers_running(), timeout=10000)
            totals.append((perf_counter() - start) * 1000)
        process_counts.append(len(processes) - before)
        assert not git("diff", "--cached", "--name-only")
        git("add", "-A")
        start = perf_counter()
        git("--literal-pathspecs", "reset", "HEAD", "--", *paths)
        controls.append((perf_counter() - start) * 1000)
        assert not git("diff", "--cached", "--name-only")
        git("add", "-A")
        manager.repo.index.read(force=True)
        vm.load_repository_data()
        qtbot.waitUntil(lambda: not vm.session_workers_running(), timeout=10000)
    assert len(resets) == len(publication) == 3 and gui not in processes
    assert [len(row) for row in timings] == process_counts
    for i, calls in enumerate(timings, 1):
        # Repeated ls-files invocations check the index before and after reset.
        print(f"Unstage All #{i}: " + " ".join(f"{cmd}={ms:.2f} ms" for cmd, ms in calls))
    print(
        f"3 Unstage All, resets={len(resets)} git_calls={process_counts} "
        f"gui_calls={processes.count(gui)} dispatch={median(durations):.1f} ms "
        f"panel={median(publication):.1f} ms total={median(totals):.1f} ms "
        f"max_event_gap={median(gaps):.1f} ms "
        f"git_sum={median(sum(ms for _, ms in row) for row in timings):.1f} ms "
        f"single_cli_no_ui={median(controls):.1f} ms"
    )
