"""Bounded, cancellable execution of one Git commit and its hooks."""

from __future__ import annotations

import errno
import os
import selectors
import signal
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from math import isfinite
from threading import Event, Lock
from time import monotonic, sleep
from typing import BinaryIO

from src.core.exceptions import GitError

_POLL = 0.025
_BLOCK = 32 * 1024
_CUT = b"\n... [commit output truncated] ...\n"


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    output: str
    cancelled: bool = False
    timed_out: bool = False


class CommitOutput:
    """Keep the start and end within 64 KiB, draining even a very noisy hook."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._start = bytearray()
        self._end = bytearray()
        self._truncated = False

    def append(self, chunk: bytes) -> None:
        with self._lock:
            space = _BLOCK - len(self._start)
            self._start.extend(chunk[:space])
            self._end.extend(chunk[space:])
            if len(self._end) > _BLOCK:
                self._truncated = True
                del self._end[:-_BLOCK]

    def text(self) -> str:
        with self._lock:
            if self._truncated:
                data = self._start + _CUT + self._end[len(_CUT):]
            else:
                data = self._start + self._end
        return data.decode("utf-8", "replace")


if os.name == "nt":
    import ctypes
    from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR, LPVOID

    _CREATE_SUSPENDED = 0x00000004
    _SNAP_THREADS = 0x00000004
    _THREAD_SUSPEND_RESUME = 0x0002
    _THREAD_QUERY_LIMITED_INFORMATION = 0x0800
    _INVALID_HANDLE = HANDLE(-1).value
    _KERNEL = ctypes.WinDLL("kernel32", use_last_error=True)

    class _ThreadEntry(ctypes.Structure):
        _fields_ = [
            ("size", DWORD), ("usage", DWORD), ("tid", DWORD), ("pid", DWORD),
            ("base_priority", DWORD), ("delta_priority", DWORD), ("flags", DWORD),
        ]

    class _JobAccounting(ctypes.Structure):
        _fields_ = [
            ("times", ctypes.c_int64 * 4), ("faults", DWORD), ("total", DWORD),
            ("active", DWORD), ("terminated", DWORD),
        ]

    def _api(name, result, *args):
        func = getattr(_KERNEL, name)
        func.argtypes = args
        func.restype = result
        return func

    _create_job = _api("CreateJobObjectW", HANDLE, LPVOID, LPCWSTR)
    _assign = _api("AssignProcessToJobObject", BOOL, HANDLE, HANDLE)
    _terminate = _api("TerminateJobObject", BOOL, HANDLE, DWORD)
    _query = _api("QueryInformationJobObject", BOOL, HANDLE, DWORD, LPVOID, DWORD, LPVOID)
    _snapshot = _api("CreateToolhelp32Snapshot", HANDLE, DWORD, DWORD)
    _first = _api("Thread32First", BOOL, HANDLE, ctypes.POINTER(_ThreadEntry))
    _next = _api("Thread32Next", BOOL, HANDLE, ctypes.POINTER(_ThreadEntry))
    _open_thread = _api("OpenThread", HANDLE, DWORD, BOOL, DWORD)
    _owner = _api("GetProcessIdOfThread", DWORD, HANDLE)
    _resume = _api("ResumeThread", DWORD, HANDLE)
    _close = _api("CloseHandle", BOOL, HANDLE)

    def _resume_child(pid: int) -> None:
        # Popen closes the primary thread handle. A suspended process has
        # just that thread and cannot yet have spawned any hook children.
        snapshot = _snapshot(_SNAP_THREADS, 0)
        if snapshot == _INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            entry = _ThreadEntry()
            entry.size = ctypes.sizeof(entry)
            valid = _first(snapshot, ctypes.byref(entry))
            while valid and entry.pid != pid:
                entry.size = ctypes.sizeof(entry)
                valid = _next(snapshot, ctypes.byref(entry))
            if not valid:
                raise ctypes.WinError(ctypes.get_last_error())
            rights = _THREAD_SUSPEND_RESUME | _THREAD_QUERY_LIMITED_INFORMATION
            thread = _open_thread(rights, False, entry.tid)
            if not thread:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                # Another program may have stopped Git and recycled its thread ID.
                if _owner(thread) != pid:
                    raise GitError("Git exited before its process group was ready.")
                if _resume(thread) == DWORD(-1).value:
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                _close(thread)
        finally:
            _close(snapshot)

    def _stop_job(job: int) -> None:
        if not _terminate(job, 1):
            raise ctypes.WinError(ctypes.get_last_error())
        # Wait for descendants that redirected their output elsewhere too.
        info = _JobAccounting()
        deadline = monotonic() + 5
        while True:
            if not _query(job, 1, ctypes.byref(info), ctypes.sizeof(info), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if not info.active:
                return
            if monotonic() >= deadline:
                raise GitError("Git hook processes did not stop in time. Check repository status.")
            sleep(0.01)

    @contextmanager
    def _windows_tree(process: subprocess.Popen):
        job = _create_job(None, None)
        try:
            if not job or not _assign(job, int(process._handle)):
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                _resume_child(process.pid)
                yield
            finally:
                _stop_job(job)
        finally:
            if job:
                _close(job)
            if process.poll() is None:
                # This also releases a suspended child if job setup failed.
                process.kill()
            process.wait()


@contextmanager
def _process_tree(process: subprocess.Popen):
    if os.name == "nt":
        with _windows_tree(process):
            yield
    else:
        try:
            yield
        finally:
            # A hook may have exited but left a child holding our pipes open.
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def _running(process: subprocess.Popen) -> bool:
    if hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
        # Keep the process-group leader unreaped until killpg. Its PID cannot
        # be reused by an unrelated group in between the two system calls.
        result = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        return result is None or result.si_pid == 0
    return process.poll() is None


@contextmanager
def _pipe(stream: BinaryIO, event: int):
    """A POSIX hook can start a separate session that retains a pipe descriptor.

    Never block a worker forever on a descriptor outside the process group.
    Windows anonymous pipes can be blocking because the job prevents breakaway.
    """
    with stream:
        if os.name == "nt":
            yield None
            return
        os.set_blocking(stream.fileno(), False)
        with selectors.DefaultSelector() as selector:
            selector.register(stream, event)
            yield selector


def _write_message(stream: BinaryIO, message: bytes, stopped: Event) -> None:
    with _pipe(stream, selectors.EVENT_WRITE) as selector:
        data = memoryview(message)
        while data and not stopped.is_set():
            try:
                written = stream.write(data[:_BLOCK])
            except OSError as exc:
                # A rejecting hook can close stdin without consuming the message.
                if (isinstance(exc, BrokenPipeError)
                        or (os.name == "nt" and exc.errno == errno.EINVAL)):
                    return
                raise
            if written is None and selector is not None:
                selector.select(_POLL)
                continue
            if not written:
                raise GitError("Could not write the commit message to Git.")
            data = data[written:]


def _read_report(stream: BinaryIO, stopped: Event, report: CommitOutput) -> str:
    with _pipe(stream, selectors.EVENT_READ) as selector:
        # Drain buffered data after the process exits, but an escaped writer
        # cannot keep the report open indefinitely by flooding a POSIX pipe.
        drain_limit = 1024 * 1024
        while drain_limit > 0:
            chunk = stream.read(_BLOCK)
            if chunk is None and selector is not None and not stopped.is_set():
                selector.select(_POLL)
                continue
            if not chunk:
                break
            report.append(chunk)
            if stopped.is_set():
                drain_limit -= len(chunk)
    return report.text()


def run_commit_process(
    args: list[str], *, cwd: str, env: dict[str, str], message: bytes,
    cancel: Event, timeout: float, output: CommitOutput | None = None,
) -> ProcessResult:
    """Run Git synchronously on the caller's worker, without a shell or console."""
    deadline = monotonic() + timeout
    if cancel.is_set():
        return ProcessResult(-1, "", cancelled=True)
    if not isfinite(timeout):
        raise GitError("A finite Git commit timeout is required.")
    if timeout <= 0:
        return ProcessResult(-1, "", timed_out=True)
    if not args:
        raise GitError("Missing Git executable.")
    flags = subprocess.CREATE_NO_WINDOW | _CREATE_SUSPENDED if os.name == "nt" else 0
    cancelled = timed_out = False
    stopped = Event()
    try:
        with (
            ThreadPoolExecutor(max_workers=2, thread_name_prefix="commit-io") as io,
            subprocess.Popen(
                args, cwd=cwd, env=env, shell=False, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, bufsize=0, creationflags=flags,
                start_new_session=os.name != "nt",
            ) as process,
        ):
            # Always stop the tree *before* joining blocked pipe readers/writers.
            try:
                with _process_tree(process):
                    report = io.submit(
                        _read_report, process.stdout, stopped, output or CommitOutput(),
                    )
                    writer = io.submit(_write_message, process.stdin, message, stopped)
                    while _running(process):
                        if cancel.is_set():
                            cancelled = True
                            break
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            timed_out = True
                            break
                        cancel.wait(min(_POLL, remaining))
            finally:
                stopped.set()
            writer.result()
            return ProcessResult(process.returncode, report.result(), cancelled, timed_out)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        raise GitError(f"Unable to run Git commit: {exc}") from exc
