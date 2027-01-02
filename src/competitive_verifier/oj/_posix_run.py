"""Supervise a POSIX process group when child subreaping is unavailable."""

import math
import os
import selectors
import signal
import subprocess
import sys
import time
from array import array
from contextlib import ExitStack, suppress
from typing import IO, BinaryIO, TextIO

from competitive_verifier.exec import ProcessResult
from competitive_verifier.models import remaining_seconds

if sys.platform != "win32":
    import fcntl
    import termios
else:
    raise ImportError("POSIX process groups are unavailable on Windows")


def _read_ready(selector: selectors.BaseSelector, timeout: float) -> None:
    # Read at most one chunk per stream before checking the leader and deadline.
    for key, _ in selector.select(timeout):
        chunk = os.read(key.fd, 64 * 1024)
        if chunk:
            key.data.append(chunk)
        else:
            selector.unregister(key.fd)


def _drain_pipe(pipe: IO[bytes] | None, chunks: list[bytes]) -> None:
    if pipe is None:
        return
    # A detached descendant may keep writing. Read exactly the bytes already
    # buffered at cleanup, even if the verifier is descheduled during the read.
    pending = array("i", [0])
    fcntl.ioctl(pipe, termios.FIONREAD, pending)
    if pending[0]:
        chunks.append(pipe.read(pending[0]))


def _wait(
    proc: subprocess.Popen[bytes], selector: selectors.BaseSelector, end: float
) -> int | None:
    while True:
        status = proc.poll()
        if status is not None:
            return status
        remaining = remaining_seconds(end)
        if remaining == 0:
            # The leader may have exited between the poll and the clock check.
            return proc.poll()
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
    with selectors.DefaultSelector() as selector, ExitStack() as stack:
        try:
            proc = stack.enter_context(
                subprocess.Popen(
                    command,
                    shell=isinstance(command, str),
                    env=env,
                    cwd=cwd,
                    stdin=stdin,
                    stdout=stdout,
                    stderr=stderr,
                    start_new_session=True,
                )
            )
        except OSError:
            failed = time.perf_counter()
            if failed < deadline:
                raise
            return ProcessResult(None, failed - begin, deadline_expired=True)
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

        proc.wait()
        _drain_pipe(proc.stdout, output)
        _drain_pipe(proc.stderr, errors)

    return ProcessResult(
        status,
        finished - begin,
        b"".join(output) if proc.stdout is not None else None,
        b"".join(errors) if proc.stderr is not None else None,
        deadline_expired=status is None and deadline < limit,
    )
