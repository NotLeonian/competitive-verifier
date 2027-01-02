import ctypes
import math
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from ctypes import wintypes
from typing import BinaryIO, TextIO

from competitive_verifier.exec import ProcessResult
from competitive_verifier.models import remaining_seconds

if sys.platform != "win32":
    raise ImportError("Windows Job Objects are only available on Windows")

CREATE_SUSPENDED = 0x00000004
TH32CS_SNAPTHREAD = 0x00000004
THREAD_SUSPEND_RESUME = 0x0002
PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
ERROR_NO_MORE_FILES = 18


class _ThreadEntry32(ctypes.Structure):
    _fields_ = (
        ("size", wintypes.DWORD),
        ("usage", wintypes.DWORD),
        ("thread_id", wintypes.DWORD),
        ("owner_process_id", wintypes.DWORD),
        ("base_priority", wintypes.LONG),
        ("delta_priority", wintypes.LONG),
        ("flags", wintypes.DWORD),
    )
    size: int
    thread_id: int
    owner_process_id: int


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
_kernel32.CloseHandle.restype = wintypes.BOOL
_kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
_kernel32.CreateJobObjectW.restype = wintypes.HANDLE
_kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
_kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
_kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
_kernel32.TerminateJobObject.restype = wintypes.BOOL
_kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
_kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
_kernel32.Thread32First.argtypes = (wintypes.HANDLE, ctypes.POINTER(_ThreadEntry32))
_kernel32.Thread32First.restype = wintypes.BOOL
_kernel32.Thread32Next.argtypes = _kernel32.Thread32First.argtypes
_kernel32.Thread32Next.restype = wintypes.BOOL
_kernel32.OpenThread.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_kernel32.OpenThread.restype = wintypes.HANDLE
_kernel32.ResumeThread.argtypes = (wintypes.HANDLE,)
_kernel32.ResumeThread.restype = wintypes.DWORD


@contextmanager
def _handle(handle: int | None) -> Generator[int, None, None]:
    if not handle or handle == INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield handle
    finally:
        if not _kernel32.CloseHandle(handle):
            raise ctypes.WinError(ctypes.get_last_error())


def _resume_primary_thread(pid: int) -> None:
    # Popen closes the primary thread handle. The suspended process has not run
    # any code yet, so its only thread is the one CreateProcess started.
    with _handle(_kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)) as snapshot:
        entry = _ThreadEntry32()
        entry.size = ctypes.sizeof(entry)
        more = _kernel32.Thread32First(snapshot, ctypes.byref(entry))
        while more:
            if entry.owner_process_id == pid:
                with _handle(
                    _kernel32.OpenThread(THREAD_SUSPEND_RESUME, False, entry.thread_id)
                ) as thread:
                    if _kernel32.ResumeThread(thread) == wintypes.DWORD(-1).value:
                        raise ctypes.WinError(ctypes.get_last_error())
                return
            entry.size = ctypes.sizeof(entry)
            more = _kernel32.Thread32Next(snapshot, ctypes.byref(entry))
        error = ctypes.get_last_error()
        if error != ERROR_NO_MORE_FILES:
            raise ctypes.WinError(error)
        raise ProcessLookupError(f"No primary thread for suspended process {pid}")


@contextmanager
def popen(
    command: list[str] | str,
    *,
    env: dict[str, str] | None,
    cwd: str | None,
    stdin: BinaryIO | int | None,
    stdout: int | None,
    stderr: TextIO | int | None,
) -> Generator[subprocess.Popen[bytes], None, None]:
    """Start a command in its own Job Object and terminate the job on exit."""
    with (
        _handle(_kernel32.CreateJobObjectW(None, None)) as job,
        subprocess.Popen(
            command,
            shell=isinstance(command, str),
            env=env,
            cwd=cwd,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            creationflags=CREATE_SUSPENDED,
        ) as proc,
    ):
        assigned = False
        timeout_error = None
        try:
            with _handle(
                _kernel32.OpenProcess(
                    PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, proc.pid
                )
            ) as handle:
                if not _kernel32.AssignProcessToJobObject(job, handle):
                    raise ctypes.WinError(ctypes.get_last_error())
                assigned = True
            _resume_primary_thread(proc.pid)
            yield proc
        except subprocess.TimeoutExpired as exc:
            timeout_error = exc
            raise
        finally:
            if not assigned:
                proc.kill()
            elif not _kernel32.TerminateJobObject(job, 1):
                error = ctypes.WinError(ctypes.get_last_error())
                proc.kill()
                raise error
            elif timeout_error is not None:
                # Windows collects partial output from reader threads. Stop every
                # owner of the pipes before waiting for those threads to finish.
                timeout_error.output, timeout_error.stderr = proc.communicate()


def _check_startup_budget(
    command: list[str] | str, *, started: float, end: float
) -> None:
    # communicate(timeout=0) can succeed if the child already exited.
    if started >= end:
        raise subprocess.TimeoutExpired(command, 0)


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
    limit = math.inf
    leader_status = None
    started = None
    try:
        with popen(
            command,
            env=env,
            cwd=cwd,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
        ) as proc:
            started = time.perf_counter()
            # Start the command timer only if startup left time to run it.
            if started < deadline and timeout is not None:
                limit = started + timeout
            end = min(deadline, limit)
            _check_startup_budget(command, started=started, end=end)
            # On Windows communicate reuses its reader threads between waits.
            # Poll the leader even when a descendant keeps the pipes open.
            max_wait = 0.1 if proc.stdout or proc.stderr else (2**31 - 1) // 1000
            while True:
                remaining = remaining_seconds(end)
                wait = max_wait if remaining is None else min(remaining, max_wait)
                try:
                    output, errors = proc.communicate(timeout=wait)
                    break
                except subprocess.TimeoutExpired:
                    # With no pipes left to drain, a full wait already confirmed
                    # the process timed out. Polling again could see a late exit.
                    if wait == remaining and all(
                        pipe is None or pipe.closed
                        for pipe in (proc.stdout, proc.stderr)
                    ):
                        raise
                    leader_status = proc.poll()
                    if leader_status is not None or remaining_seconds(end) == 0:
                        # Let the context manager stop descendants and drain
                        # remaining output, preserving the status from before cleanup.
                        raise
            finished = time.perf_counter()
    except OSError:
        failed = time.perf_counter()
        if started is not None or failed < deadline:
            raise
        return ProcessResult(None, failed - begin, deadline_expired=True)
    except subprocess.TimeoutExpired as error:
        return ProcessResult(
            leader_status,
            time.perf_counter() - begin,
            error.output,
            error.stderr,
            deadline_expired=leader_status is None and deadline < limit,
        )
    # A timed wait may observe a completed process on a late poll.
    return ProcessResult(proc.returncode, finished - begin, output, errors)
