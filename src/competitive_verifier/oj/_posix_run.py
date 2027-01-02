"""Supervise a POSIX process group when child subreaping is unavailable."""

import math
import os
import selectors
import signal
import subprocess
import sys
import time
from contextlib import suppress
from typing import BinaryIO, TextIO

from competitive_verifier.exec import ProcessResult
from competitive_verifier.models import remaining_seconds

if sys.platform == "win32":
    raise ImportError("POSIX process groups are unavailable on Windows")


def _read_ready(selector: selectors.BaseSelector, timeout: float) -> bool:
    # Read at most one chunk per stream before checking the leader and deadline.
    ready = selector.select(timeout)
    for key, _ in ready:
        chunk = os.read(key.fd, 64 * 1024)
        if chunk:
            key.data.append(chunk)
        else:
            selector.unregister(key.fd)
    return bool(ready)


def _wait(
    proc: subprocess.Popen[bytes], selector: selectors.BaseSelector, end: float
) -> int | None:
    while True:
        status = proc.poll()
        if status is not None:
            return status
        remaining = remaining_seconds(end)
        if remaining == 0:
            return None
        if selector.get_map():
            # A descendant may hold a pipe open after the leader exits.
            _read_ready(selector, 0.1 if remaining is None else min(0.1, remaining))
        else:
            # Keep finite waits within the OS limit for millisecond timeouts.
            wait = None if remaining is None else min(remaining, (2**31 - 1) // 1000)
            try:
                return proc.wait(timeout=wait)
            except subprocess.TimeoutExpired:
                # Only a capped wait can expire before the deadline. A later
                # poll must not override a timeout covering the entire budget.
                if wait == remaining:
                    return None


def run(
    command: list[str] | str,
    *,
    env: dict[str, str] | None,
    stdin: BinaryIO | int | None,
    stdout: int | None,
    stderr: TextIO | int | None,
    timeout: float | None,
    deadline: float,
    cwd: str | None,
    begin: float,
) -> ProcessResult:
    output: list[bytes] = []
    errors: list[bytes] = []
    with (
        selectors.DefaultSelector() as selector,
        subprocess.Popen(
            command,
            shell=isinstance(command, str),
            env=env,
            cwd=cwd,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
        ) as proc,
    ):
        try:
            started = time.perf_counter()
            # Startup counts against the verification deadline. The command's
            # own timer starts only if there is still time to run it.
            limit = math.inf
            if started < deadline and timeout is not None:
                limit = started + timeout
            if proc.stdin is not None:
                proc.stdin.close()
            if proc.stdout is not None:
                selector.register(proc.stdout, selectors.EVENT_READ, output)
            if proc.stderr is not None:
                selector.register(proc.stderr, selectors.EVENT_READ, errors)
            end = min(deadline, limit)
            status = _wait(proc, selector, end) if started < end else None
            finished = time.perf_counter()
        finally:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)

        # The leader's output is now in the pipes. A detached descendant can
        # still hold a pipe open or keep writing, so don't wait for EOF.
        proc.wait()
        drain_end = time.perf_counter() + 0.05
        while selector.get_map() and time.perf_counter() < drain_end:
            if not _read_ready(selector, 0):
                break

    return ProcessResult(
        status,
        finished - begin,
        b"".join(output) if proc.stdout is not None else None,
        b"".join(errors) if proc.stderr is not None else None,
        deadline_expired=status is None and deadline < limit,
    )
