import json
import pathlib
import socket
import subprocess
import sys
import time
from typing import BinaryIO, TextIO

from competitive_verifier.exec import ProcessResult


class SubreaperUnavailableError(RuntimeError):
    """The supervisor could not enable descendant tracking before launch."""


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
) -> ProcessResult:
    supervisor = pathlib.Path(__file__).with_name("_linux_supervisor.py")
    control, child = socket.socketpair()
    with control, child:
        started = time.perf_counter()
        try:
            process = subprocess.Popen(
                [sys.executable, "-I", "-S", str(supervisor), str(child.fileno())],
                cwd=cwd,
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                pass_fds=(child.fileno(),),
                start_new_session=True,
            )
        except OSError:
            failed = time.perf_counter()
            if failed < deadline:
                raise
            return ProcessResult(None, failed - started, deadline_expired=True)
        with process:
            child.close()
            try:
                request = json.dumps([command, env, timeout, deadline])
                control.sendall(request.encode("ascii") + b"\n")
                # The target inherits stdout. Only the supervisor holds the control
                # socket, so target output cannot be mistaken for an exit status.
                output, errors = process.communicate()
                with control.makefile("rb") as report:
                    status = report.readline()
            finally:
                # On interruption, cancel the command before Popen waits for the
                # supervisor. It must stay alive to reap the detached descendants.
                control.close()

    if not status or process.returncode:
        raise RuntimeError(
            f"Linux supervisor exited without a result ({process.returncode})"
        )
    if status.startswith(b"UNAVAILABLE "):
        reason = json.loads(status.removeprefix(b"UNAVAILABLE "))
        raise SubreaperUnavailableError(reason)
    if status.startswith(b"ERROR "):
        errno, message, filename = json.loads(status.removeprefix(b"ERROR "))
        if errno is None:
            raise RuntimeError(message)
        raise OSError(errno, message, filename)
    returncode, elapsed, deadline_expired = json.loads(status)
    return ProcessResult(returncode, elapsed, output, errors, deadline_expired)
