from threading import Event

from PySide6.QtCore import QTimer
from src.core.blame import BlameResult
from src.core.exceptions import GitError
from src.core.file_history import FileHistoryPage, FileRevision, FileRevisionPreview
from src.viewmodels import file_history_viewmodel as history_module
from src.viewmodels.file_history_viewmodel import FileHistoryViewModel
from src.viewmodels.graph_viewmodel import GraphViewModel
from src.viewmodels.main_viewmodel import MainViewModel


def test_paging_blame_and_navigation(qtbot, committed_repo):
    vm = FileHistoryViewModel(config={"file_history_page_size": 1})
    errors = []
    vm.error_occurred.connect(errors.append)
    vm.open_file(committed_repo.path, "hello.txt")
    assert len(vm.revisions) == 1
    anchor = vm.anchor
    assert vm.preview.text.splitlines() == ["hello, world"]
    assert vm.blame is None
    vm.load_more()
    assert len(vm.revisions) == 2
    assert vm.anchor == anchor
    vm.select_revision(1)
    vm.set_blame_visible(True)
    assert vm.blame.lines == ("hello",)
    with qtbot.waitSignal(vm.commit_requested) as signal:
        vm.show_blame_commit(1)
    assert signal.args == [vm.revisions[1].sha]
    assert not errors


def test_error_retry_and_reset(qtbot, monkeypatch):
    def fail(*args, **kwargs):
        raise GitError("no git")
    monkeypatch.setattr(history_module, "read_file_history", fail)
    vm = FileHistoryViewModel()
    with qtbot.waitSignal(vm.error_occurred) as signal:
        vm.open_file("repo", "file")
    assert signal.args == ["no git"]
    assert vm.history_error == "no git" and not vm.history_busy
    monkeypatch.setattr(history_module, "read_file_history", lambda *a, **k: FileHistoryPage(
        "a" * 40, (), None,
    ))
    vm.retry()
    assert not vm.history_error
    vm.reset()
    assert vm.repo_path is None and not vm.revisions and vm.preview is None


def test_late_history_and_preview_do_not_replace_new_request(qtbot, monkeypatch):
    entered, release = Event(), Event()
    row = FileRevision("a" * 40, "old", "old", "A", "A", 1, "old")

    def read(repo, path, *args, **kwargs):
        if path == "old":
            entered.set()
            assert release.wait(5)
            return FileHistoryPage(row.sha, (row,), None)
        return FileHistoryPage("b" * 40, (), None)

    monkeypatch.setattr(history_module, "read_file_history", read)
    vm = FileHistoryViewModel(async_enabled=True)
    vm.open_file("repo1", "old")
    qtbot.waitUntil(entered.is_set)
    try:
        vm.open_file("repo2", "new")
        qtbot.waitUntil(lambda: not vm.history_busy)
    finally:
        release.set()
    qtbot.waitUntil(lambda: not vm._loaders["history"]._workers)
    assert vm.path == "new" and not vm.revisions and vm.anchor == "b" * 40

    entered.clear()
    release.clear()

    def preview(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return FileRevisionPreview("stale", "stale")

    monkeypatch.setattr(history_module, "read_file_revision", preview)
    vm.revisions = (row,)
    vm.select_revision(0)
    qtbot.waitUntil(entered.is_set)
    vm.reset()
    release.set()
    qtbot.waitUntil(lambda: not vm._loaders["preview"]._workers)
    assert vm.preview is None and not vm.preview_busy


def test_reveal_loads_old_commit_and_keeps_it_on_refresh(qtbot, tmp_git_repo, make_commit):
    root = make_commit("root", {"file": "root"})
    latest = root
    for i in range(12):
        latest = make_commit(f"commit {i}", {"file": str(i)}, [latest])
    from src.core.repository import RepositoryManager
    manager = RepositoryManager(str(tmp_git_repo))
    vm = GraphViewModel(manager, history_limit=2, async_enabled=True)
    rows = []
    vm.graph_updated.connect(lambda value: rows.append(value))
    with qtbot.waitSignal(vm.commit_revealed, timeout=10000) as signal:
        vm.reveal_commit(str(root))
    assert signal.args == [str(root)]
    assert vm.history_limit > 2
    assert str(root) in [r["sha"] for r in rows[-1]]
    vm.refresh_graph()
    assert str(root) in [r["sha"] for r in rows[-1]]


def test_main_vm_clears_history_on_repository_change(qtbot, committed_repo, tmp_path):
    vm = MainViewModel(config_path=tmp_path / "config.json")
    vm.set_repository(committed_repo)
    vm.request_file_history("hello.txt")
    sha = vm.file_history.revisions[-1].sha
    vm.reveal_file_history_commit(sha)
    assert vm.selected_commit_sha() == sha
    vm.set_repository(None)
    assert vm.file_history.repo_path is None and not vm.file_history.revisions


def test_reveal_respects_unsaved_editor_guard(qtbot, committed_repo, tmp_path, monkeypatch):
    vm = MainViewModel(config_path=tmp_path / "config.json")
    vm.set_repository(committed_repo)
    vm.request_file_history("hello.txt")
    selected = vm.selected_commit_sha()
    monkeypatch.setattr(vm.commit_panel_view_model().file_editor, "finish_editing", lambda: False)
    vm.file_history.show_selected_commit()
    assert vm.selected_commit_sha() == selected
    assert not vm.graph_view_model()._navigation_loading


def test_late_blame_is_discarded_and_ui_timer_remains_live(qtbot, monkeypatch, committed_repo):
    entered, release = Event(), Event()

    def read(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return BlameResult(("stale",), ())

    monkeypatch.setattr(history_module, "read_blame", read)
    vm = FileHistoryViewModel(async_enabled=True)
    vm.open_file(committed_repo.path, "hello.txt")
    qtbot.waitUntil(lambda: vm.preview is not None)
    vm.set_blame_visible(True)
    qtbot.waitUntil(entered.is_set)
    ticks = []
    timer = QTimer()
    timer.setInterval(5)
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start()
    try:
        qtbot.waitUntil(lambda: len(ticks) >= 3)
        vm.select_revision(1)
        # Leaving the repository invalidates both queued preview and blame.
        vm.reset()
    finally:
        timer.stop()
        release.set()
    qtbot.waitUntil(lambda: not any(loader._workers for loader in vm._loaders.values()))
    assert vm.blame is None and not vm.blame_busy


def test_late_graph_reveal_does_not_select_in_another_repository(
    qtbot, committed_repo, monkeypatch,
):
    entered, release = Event(), Event()
    original = GraphViewModel._compute_graph

    def compute(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(GraphViewModel, "_compute_graph", staticmethod(compute))
    vm = GraphViewModel(committed_repo, async_enabled=True)
    selected = []
    vm.commit_revealed.connect(selected.append)
    vm.reveal_commit(str(committed_repo.repo.head.target))
    qtbot.waitUntil(entered.is_set)
    vm.set_repository(None, refresh=False)
    release.set()
    qtbot.waitUntil(lambda: not vm._navigation_loader._workers)
    assert not selected and not vm._navigation_loading
