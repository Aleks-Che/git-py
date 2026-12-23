"""Commit subprocess tests use short-lived local scripts and private temporary files."""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from textwrap import dedent
from time import monotonic, sleep

import pytest
from src.core import commit_process
from src.core.commit_process import ProcessResult, run_commit_process
from src.core.exceptions import GitError


def _run(
    cwd: Path, script: str, *args: str, message: bytes = b"", timeout: float = 6,
    cancel: threading.Event | None = None,
) -> ProcessResult:
    program = cwd / "script with spaces.py"
    program.write_text(dedent(script), encoding="utf-8")
    return run_commit_process(
        [sys.executable, "-I", str(program), *args], cwd=str(cwd),
        env={**os.environ, "GITPY_TEST": "requested"}, message=message,
        cancel=cancel or threading.Event(), timeout=timeout,
    )


def test_raw_stdin_env_argument_boundaries_and_combined_error(tmp_path):
    cwd = tmp_path / "Проект с пробелами"
    cwd.mkdir()
    message = "Первый заголовок\n\n' $() & | \x00\r\n".encode()
    arg = 'literal "quoted" & echo shell > should-not-exist'
    result = _run(cwd, """
        import os, sys
        from pathlib import Path
        assert os.environ["GITPY_TEST"] == "requested"
        assert len(sys.argv) == 2
        Path("received").write_bytes(sys.stdin.buffer.read())
        sys.stdout.buffer.write(sys.argv[1].encode())
        sys.stdout.buffer.flush()
        sys.stderr.buffer.write(" отказ".encode() + b"\\xff")
        raise SystemExit(7)
    """, arg, message=message)
    assert result == ProcessResult(7, arg + " отказ\ufffd")
    assert (cwd / "received").read_bytes() == message
    assert not (cwd / "should-not-exist").exists()


def test_large_simultaneous_input_and_output_are_bounded(tmp_path):
    message = b"git commit text\n" * 150_000
    result = _run(tmp_path, """
        import sys
        sys.stderr.buffer.write(b"starting hook\\n" + b"X" * 4_000_000)
        sys.stderr.buffer.flush()
        data = sys.stdin.buffer.read()
        sys.stdout.buffer.write(f"message length {len(data)}".encode())
    """, message=message)
    assert result.returncode == 0
    assert not result.cancelled and not result.timed_out
    assert result.output.startswith("starting hook\n")
    assert "truncated" in result.output
    assert result.output.endswith(f"message length {len(message)}")
    assert len(result.output) <= 64 * 1024


def test_rejection_while_writer_is_blocked_preserves_git_error(tmp_path):
    result = _run(tmp_path, """
        import sys
        sys.stderr.write("pre-commit rejected")
        raise SystemExit(1)
    """, message=b"X" * 4_000_000)
    assert result == ProcessResult(1, "pre-commit rejected")


def test_git_itself_accepts_the_unmodified_message(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    result = run_commit_process(
        ["git", "hash-object", "--stdin"], cwd=str(tmp_path), env=env,
        message=b"test\n", cancel=threading.Event(), timeout=6,
    )
    assert result.returncode == 0
    assert result.output.strip() == "9daeafb9864cf43055ae93beb0afd6c7d144bfa4"


@pytest.mark.parametrize(("cancelled", "timeout"), [(True, 5), (False, 0)])
def test_preempted_call_does_not_start_any_script(tmp_path, cancelled, timeout):
    cancel = threading.Event()
    if cancelled:
        cancel.set()
    result = _run(tmp_path, "open('started', 'w').close()", cancel=cancel, timeout=timeout)
    assert result.cancelled == cancelled and result.timed_out != cancelled
    assert result.returncode != 0
    assert not (tmp_path / "started").exists()


def test_start_errors_are_domain_errors(tmp_path):
    with pytest.raises(GitError, match="Git"):
        run_commit_process(
            [str(tmp_path / "not-installed.exe")], cwd=str(tmp_path), env=os.environ.copy(),
            message=b"", cancel=threading.Event(), timeout=2,
        )


@pytest.mark.skipif(os.name != "nt", reason="Windows console and Job Objects")
def test_windows_no_console_and_refuse_to_run_an_uncontained_process(tmp_path, monkeypatch):
    result = _run(tmp_path, """
        import ctypes
        assert not ctypes.windll.kernel32.GetConsoleWindow()
    """)
    assert result.returncode == 0, result.output
    monkeypatch.setattr(commit_process, "_assign", lambda *_: False)
    with pytest.raises(GitError):
        _run(tmp_path, "open('escaped', 'w').close()")
    assert not (tmp_path / "escaped").exists()


@pytest.mark.parametrize("stop", ["cancel", "timeout", "normal"])
def test_stopping_command_reaps_the_tree_even_when_git_exits_first(tmp_path, stop):
    """A hook grandchild holds both pipes, including after its own parent exits."""
    (tmp_path / "grandchild.py").write_text(dedent("""
        import time
        from pathlib import Path
        print("hook is running", flush=True)
        with Path("ticks").open("wb", buffering=0) as ticks:
            for _ in range(500):
                ticks.write(b".")
                time.sleep(0.02)
    """), encoding="utf-8")
    (tmp_path / "hook.py").write_text(dedent("""
        import subprocess, sys
        subprocess.Popen([sys.executable, "-I", "grandchild.py"],
                         stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    """), encoding="utf-8")

    cancel = threading.Event()
    ticks = tmp_path / "ticks"

    def cancel_after_start():
        while not cancel.wait(0.01):
            if ticks.exists() and ticks.stat().st_size:
                cancel.set()

    trigger = threading.Thread(target=cancel_after_start) if stop == "cancel" else None
    if trigger:
        trigger.start()
    start = monotonic()
    try:
        result = _run(tmp_path, """
            import subprocess, sys, time
            from pathlib import Path
            subprocess.run([sys.executable, "-I", "hook.py"], check=True,
                           stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            for _ in range(500):
                if sys.argv[1] == "normal" and Path("ticks").exists():
                    time.sleep(0.1)
                    break
                time.sleep(0.02)
        """, stop, message=b"X" * 4_000_000, timeout=1.5 if stop == "timeout" else 6,
            cancel=cancel)
    finally:
        cancel.set()
        if trigger:
            trigger.join(timeout=1)
    assert monotonic() - start < 5
    assert result.timed_out == (stop == "timeout")
    assert result.cancelled == (stop == "cancel")
    assert (result.returncode == 0) == (stop == "normal")
    assert "hook is running" in result.output
    count = ticks.stat().st_size
    sleep(0.15)
    assert count > 0 and ticks.stat().st_size == count
    assert not any(t.name.startswith("commit-io") for t in threading.enumerate())
