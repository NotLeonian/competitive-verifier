import json
import pathlib
import socket
import subprocess
import sys
from typing import BinaryIO


class SubreaperUnavailableError(RuntimeError):
    """The supervisor could not enable descendant tracking before launch."""


def run(
    command: list[str] | str,
    *,
    env: dict[str, str] | None,
    stdin: BinaryIO | int | None,
    timeout: float | None,
    cwd: str | None = None,
    capture_stdout: bool = True,
) -> tuple[str, int, float] | tuple[None, None, float]:
    supervisor = pathlib.Path(__file__).with_name("_linux_supervisor.py")
    control, child = socket.socketpair()
    with (
        control,
        child,
        subprocess.Popen(
            [sys.executable, "-I", "-S", str(supervisor), str(child.fileno())],
            cwd=cwd,
            stdin=stdin,
            stdout=subprocess.PIPE if capture_stdout else None,
            stderr=sys.stderr if capture_stdout else None,
            pass_fds=(child.fileno(),),
            start_new_session=True,
        ) as process,
    ):
        child.close()
        try:
            control.sendall(json.dumps([command, env, timeout]).encode("ascii") + b"\n")
            # The target inherits stdout. Only the supervisor holds the control
            # socket, so target output cannot be mistaken for an exit status.
            stdout, _ = process.communicate()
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
    returncode, elapsed = json.loads(status)
    if returncode is None:
        return None, None, elapsed
    # Match Popen's UTF-8 text mode, but discard partial output on timeout
    # before decoding: the last multibyte character might be incomplete.
    answer = (stdout or b"").decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    return answer, returncode, elapsed
