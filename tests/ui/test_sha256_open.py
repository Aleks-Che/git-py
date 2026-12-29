import os
import subprocess
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFileDialog
from src.ui.main_window import MainWindow
from src.utils.config import save_config


def test_open_sha256_from_keyboard(qtbot, tmp_path, monkeypatch):
    # An existing checkout can be exercised read-only with the same assertions.
    external = os.environ.get("GIT_PY_SHA256_TEST_REPO")
    path = Path(external) if external else tmp_path / "sha256"
    if not external:
        subprocess.run(["git", "init", "--object-format=sha256", "-b", "main", str(path)],
                       check=True)
        (path / "README.md").write_bytes(b"fixture\n")
        subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(path), "-c", "user.name=Tester",
                        "-c", "user.email=test@example.org", "commit", "-m", "root"], check=True)
    head = subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"]).decode().strip()
    assert len(head) == 64
    git_dir = subprocess.check_output(["git", "-C", str(path), "rev-parse", "--absolute-git-dir"])
    index = Path(os.fsdecode(git_dir).strip()) / "index"
    original_index = index.read_bytes()
    config = tmp_path / "window.json"
    save_config(config, {"auto_fetch_enabled": False, "worktree_refresh_interval_ms": 60000})
    window = MainWindow(config_path=config)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow)
    vm = window.main_view_model()
    errors = []
    vm.error_occurred.connect(errors.append)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: str(path))
    qtbot.keyClick(window, Qt.Key.Key_O, Qt.KeyboardModifier.ControlModifier)
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=15000)
    assert not errors
    assert vm.repository_manager().head_commit.sha == head
    assert any(row["sha"] == head for row in window._graph_table._rows)
    assert head in {b.target_sha for b in vm.branch_panel_view_model().local_branches()}
    with qtbot.waitSignal(vm.commit_detail_ready, timeout=10000) as detail:
        vm.select_commit(head)
    assert detail.args[1].sha == head
    assert not errors
    qtbot.waitUntil(lambda: not vm._active_workers, timeout=10000)
    window.close()
    assert index.read_bytes() == original_index
