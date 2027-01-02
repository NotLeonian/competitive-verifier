"""Run one verification command as a Linux child subreaper."""

import ctypes
import json
import os
import selectors
import signal
import socket
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from types import FrameType

if sys.platform != "linux":
    raise ImportError("Child subreapers are only available on Linux")

_PR_SET_CHILD_SUBREAPER = 36
_PROC = Path("/proc")
_CHILDREN = _PROC / "thread-self/children"


def _become_subreaper() -> None:
    # Orphans are reparented to this process even if they changed sessions.
    prctl = ctypes.CDLL(None, use_errno=True).prctl
    prctl.argtypes = (ctypes.c_int, *(ctypes.c_ulong,) * 4)
    prctl.restype = ctypes.c_int
    if prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    # The PIDs we read from procfs must be in the namespace used by kill().
    # In an ancestor's procfs the first PID can even coincide by accident.
    pid = str(os.getpid())
    if (_PROC / "self").readlink() != Path(pid):
        raise OSError("procfs uses a different PID namespace")
    status = (_PROC / "self/status").read_bytes().splitlines()
    if not any(row.split() == [b"NSpid:", pid.encode()] for row in status):
        raise OSError("cannot confirm the PID namespace of procfs")
    # Check child enumeration before launching a command, including the stat
    # directory scan on kernels without /proc/thread-self/children.
    try:
        _CHILDREN.read_bytes()
    except (FileNotFoundError, PermissionError):
        (_PROC / pid / "stat").read_bytes()
        if not any(entry.name == pid for entry in _PROC.iterdir()):
            raise OSError("cannot enumerate process directories in procfs") from None


def _children() -> list[int]:
    try:
        return [int(pid) for pid in _CHILDREN.read_bytes().split()]
    except (FileNotFoundError, PermissionError):
        # Some kernels omit /proc/thread-self/children (CONFIG_PROC_CHILDREN).
        pass
    parent_pid = os.getpid()
    children: list[int] = []
    for entry in _PROC.iterdir():
        if entry.name.isdecimal():
            with suppress(FileNotFoundError, ProcessLookupError, PermissionError):
                # The command name in stat is parenthesized and may contain ')'.
                fields = (entry / "stat").read_bytes().rpartition(b")")[2].split()
                if int(fields[1]) == parent_pid:
                    children.append(int(entry.name))
    return children


def _reap_descendants() -> None:
    while True:
        try:
            ended, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if ended:
            continue
        children = _children()
        for pid in children:
            # Only this supervisor reaps its children, so these PIDs cannot be
            # reused between reading /proc and sending the signal.
            os.kill(pid, signal.SIGKILL)
        if children:
            os.waitpid(children[0], 0)
        # Killing a parent may have delivered another generation of orphans.


def _poll_leader(proc: subprocess.Popen[bytes]) -> int | None:
    # Also collect orphans that finish while the command is still running.
    while True:
        pid, status = os.waitpid(-1, os.WNOHANG)
        if pid == proc.pid:
            proc.returncode = os.waitstatus_to_exitcode(status)
            return proc.returncode
        if not pid:
            return None


def wait_for_exit(
    proc: subprocess.Popen[bytes],
    control: socket.socket,
    child_exit: socket.socket,
    deadline: float,
) -> int | None:
    with selectors.DefaultSelector() as selector:
        selector.register(control, selectors.EVENT_READ)
        selector.register(child_exit, selectors.EVENT_READ)
        while True:
            status = _poll_leader(proc)
            if status is not None:
                return status
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                # The leader may have exited between the poll and the clock check.
                return _poll_leader(proc)
            # epoll stores milliseconds in a signed int.
            remaining = min(remaining, (2**31 - 1) // 1000)
            # Even an empty poll can race with the leader's exit. Recheck it above.
            for key, _ in selector.select(remaining):
                if key.fileobj is control:
                    # The verifier closed the socket and no longer needs this run.
                    return None
                child_exit.recv(4096)


def _on_sigchld(_signal: int, _frame: FrameType | None) -> None:
    # Python writes to the wakeup fd before invoking this handler.
    pass


def command_time_limit(
    launched: float, timeout: float | None, deadline: float
) -> float:
    # Startup counts against the overall deadline. Only start the command's
    # timer if there is still time left, even for a negative timeout.
    if launched >= deadline or timeout is None:
        return float("inf")
    return launched + timeout


def _run(
    control: socket.socket,
    command: list[str] | str,
    env: dict[str, str] | None,
    timeout: float | None,
    deadline: float,
) -> tuple[int | None, float, bool]:
    rx, tx = socket.socketpair()
    with rx, tx:
        tx.setblocking(False)
        signal.signal(signal.SIGCHLD, _on_sigchld)
        signal.set_wakeup_fd(tx.fileno(), warn_on_full_buffer=False)
        try:
            started = time.perf_counter()
            if started >= deadline:
                return None, 0.0, True
            try:
                proc = subprocess.Popen(
                    command,
                    shell=isinstance(command, str),
                    env=env,
                    start_new_session=True,
                )
            except OSError:
                # Judge startup here, before sending the result to the verifier.
                failed = time.perf_counter()
                if failed < deadline:
                    raise
                return None, failed - started, True
            with proc:
                try:
                    launched = time.perf_counter()
                    limit = command_time_limit(launched, timeout, deadline)
                    end = min(deadline, limit)
                    # Preserve the command's inherited signal mask, but always
                    # receive SIGCHLD in the supervisor itself.
                    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGCHLD})
                    # If the command started with time left, a late first poll
                    # can still observe a completed command.
                    status = (
                        wait_for_exit(proc, control, rx, end)
                        if launched < end
                        else None
                    )
                    elapsed = time.perf_counter() - started
                finally:
                    proc.kill()
                    proc.wait()
                    _reap_descendants()
        finally:
            signal.set_wakeup_fd(-1)
    return status, elapsed, status is None and deadline < limit


def _main() -> None:
    with socket.socket(fileno=int(sys.argv[1])) as control:
        try:
            with control.makefile("rb") as reader:
                command, env, timeout, deadline = json.loads(reader.readline())
            try:
                _become_subreaper()
            except (AttributeError, OSError) as error:
                status = "UNAVAILABLE " + json.dumps(str(error)[:1024])
            else:
                status = json.dumps(_run(control, command, env, timeout, deadline))
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            number = None
            message = str(error)
            filename = None
            if isinstance(error, OSError):
                number = error.errno
                message = error.strerror or message
                if error.filename is not None:
                    filename = os.fsdecode(error.filename)[:1024]
            status = "ERROR " + json.dumps([number, message[:1024], filename])
        with suppress(BrokenPipeError, ConnectionResetError):
            control.sendall(status.encode("ascii") + b"\n")


if __name__ == "__main__":
    _main()
