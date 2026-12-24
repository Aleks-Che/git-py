"""Drain both Git pipes while reporting percentages on the caller's worker."""
from __future__ import annotations

import os
import re
import selectors
import subprocess
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic
from typing import BinaryIO

from src.core import commit_process

# Git emits one progress line per phase, usually separated by CR rather than LF.
# The server locale is forced to C. Never forward a free-form diagnostic to the UI.
_PERCENTAGE = re.compile(
    rb"(?:^|[\r\n])(?:remote:[ \t]*)?(?:[A-Za-z][A-Za-z -]{0,80}:)?[ \t]*([0-9]{1,3})%"
)
_LIMIT = 1024 * 1024


def _drain(stream: BinaryIO, stopped: Event, updates: deque[int] | None = None) -> bytes:
    """Keep the diagnostic tail bounded, even with a noisy upstream."""
    output = bytearray()
    pending = b""
    remaining = _LIMIT
    with commit_process._pipe(stream, selectors.EVENT_READ) as selector:
        while remaining:
            block = stream.read(min(32768, remaining))
            if block is None and selector is not None and not stopped.is_set():
                selector.select(0.025)
                continue
            if not block:
                break
            if stopped.is_set():
                remaining -= len(block)
            output.extend(block)
            del output[:-_LIMIT]
            if updates is not None:
                data = pending + block
                consumed = 0
                for match in _PERCENTAGE.finditer(data):
                    value = int(match[1])
                    if value < 100:
                        updates.append(value)
                    consumed = match.end()
                # A line or even a single percentage can straddle pipe reads.
                pending = data[max(consumed, len(data) - 128):]
    return bytes(output)


def stream_network(
    argv: list[str], env: dict[str, str], seconds: float, progress: Callable[[int], None] | None,
) -> tuple[bytes, bytes, int]:
    """Run one network operation in a private process group with a deadline."""
    deadline = monotonic() + seconds
    stopped = Event()
    updates: deque[int] = deque(maxlen=128)
    previous = None

    def report() -> None:
        nonlocal previous, progress
        for _ in range(len(updates)):
            value = updates.popleft()
            if progress is not None and value != previous:
                try:
                    progress(value)
                except Exception:
                    # An observer going away cannot turn an accepted push into a retry.
                    progress = None
                previous = value

    # Use the same Windows Job Object / POSIX session as cancellable commits.
    # Reap all descendants before joining readers, including a stalled helper.
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW | commit_process._CREATE_SUSPENDED
    with (
        ThreadPoolExecutor(max_workers=2, thread_name_prefix="git-network") as io,
        subprocess.Popen(
            argv, env=env, shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, bufsize=0, creationflags=flags,
            start_new_session=os.name != "nt",
        ) as process,
    ):
        try:
            with commit_process._process_tree(process):
                stdout = io.submit(_drain, process.stdout, stopped)
                stderr = io.submit(_drain, process.stderr, stopped, updates if progress else None)
                while commit_process._running(process):
                    report()
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    stopped.wait(min(0.025, remaining))
        finally:
            stopped.set()
        out, err = stdout.result(), stderr.result()
        report()
        if process.returncode == 0:
            updates.append(100)
            report()
        return out, err, process.returncode
