import ctypes
import math
import subprocess
import sys
import time
from collections.abc import Generator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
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


def _resume_primary_thread(pid: int, *, deadline: float, handles: ExitStack) -> None:
    # Popen closes the primary thread handle. The suspended process has not run
    # any code yet, so its only thread is the one CreateProcess started.
    snapshot = handles.enter_context(
        _handle(_kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0))
    )
    entry = _ThreadEntry32()
    entry.size = ctypes.sizeof(entry)
    more = _kernel32.Thread32First(snapshot, ctypes.byref(entry))
    while more:
        if entry.owner_process_id == pid:
            thread = handles.enter_context(
                _handle(
                    _kernel32.OpenThread(THREAD_SUSPEND_RESUME, False, entry.thread_id)
                )
            )
            # Finding the primary thread can use up the remaining budget.
            if time.perf_counter() >= deadline:
                return
            if _kernel32.ResumeThread(thread) == wintypes.DWORD(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            return
        entry.size = ctypes.sizeof(entry)
        more = _kernel32.Thread32Next(snapshot, ctypes.byref(entry))
    error = ctypes.get_last_error()
    if error != ERROR_NO_MORE_FILES:
        raise ctypes.WinError(error)
    raise ProcessLookupError(f"No primary thread for suspended process {pid}")


def _start_process(
    command: list[str] | str,
    *,
    cleanup: ExitStack,
    handles: ExitStack,
    env: dict[str, str] | None,
    cwd: str | None,
    stdin: BinaryIO | int | None,
    stdout: int | None,
    stderr: TextIO | int | None,
    deadline: float,
) -> tuple[subprocess.Popen[bytes], Future[bytes] | None, Future[bytes] | None]:
    """Start a command in its own Job Object and register its cleanup."""
    job = cleanup.enter_context(_handle(_kernel32.CreateJobObjectW(None, None)))
    proc = cleanup.enter_context(
        subprocess.Popen(
            command,
            shell=isinstance(command, str),
            env=env,
            cwd=cwd,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            creationflags=CREATE_SUSPENDED,
        )
    )
    # Stop all pipe owners, then join the readers before Popen closes the pipes.
    readers = cleanup.enter_context(ThreadPoolExecutor(max_workers=2))
    assigned = False

    def terminate() -> None:
        if not assigned:
            proc.kill()
        elif not _kernel32.TerminateJobObject(job, 1):
            error = ctypes.WinError(ctypes.get_last_error())
            proc.kill()
            raise error

    cleanup.callback(terminate)
    handle = handles.enter_context(
        _handle(
            _kernel32.OpenProcess(
                PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, proc.pid
            )
        )
    )
    if not _kernel32.AssignProcessToJobObject(job, handle):
        raise ctypes.WinError(ctypes.get_last_error())
    assigned = True
    if proc.stdin is not None:
        proc.stdin.close()
    output = readers.submit(proc.stdout.read) if proc.stdout is not None else None
    errors = readers.submit(proc.stderr.read) if proc.stderr is not None else None
    # On expiry, leave the child suspended until job cleanup.
    if time.perf_counter() < deadline:
        _resume_primary_thread(proc.pid, deadline=deadline, handles=handles)
    return proc, output, errors


def _wait(proc: subprocess.Popen[bytes], end: float) -> int | None:
    # Only the leader's wait decides the verdict. A descendant may still hold
    # a pipe open when the leader has already exited.
    while True:
        remaining = remaining_seconds(end)
        wait = None if remaining is None else min(remaining, (2**31 - 1) // 1000)
        timeout = wait
        if wait:
            # Popen.wait truncates to milliseconds. Avoid losing a millisecond
            # when converting the rounded value (e.g. 1001 ms) back to seconds.
            timeout = math.nextafter(math.ceil(wait * 1000) / 1000, math.inf)
        try:
            return proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            # Retry only when the OS limit shortened the wait.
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
    with ExitStack() as cleanup:
        with ExitStack() as handles:
            try:
                proc, output, errors = _start_process(
                    command,
                    cleanup=cleanup,
                    handles=handles,
                    env=env,
                    cwd=cwd,
                    stdin=stdin,
                    stdout=stdout,
                    stderr=stderr,
                    deadline=deadline,
                )
            except OSError:
                # Classify the failure before closing handles or stopping the job.
                failed = time.perf_counter()
                if failed < deadline:
                    raise
                return ProcessResult(None, failed - begin, deadline_expired=True)
            started = time.perf_counter()
        # Start the command timer only if startup left time to run it.
        limit = math.inf
        if started < deadline and timeout is not None:
            limit = started + timeout
        end = min(deadline, limit)
        status = _wait(proc, end) if started < end else None
        finished = time.perf_counter()
    return ProcessResult(
        status,
        finished - begin,
        output.result() if output is not None else None,
        errors.result() if errors is not None else None,
        deadline_expired=status is None and deadline < limit,
    )
