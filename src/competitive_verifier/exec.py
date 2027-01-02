import math
import os
import subprocess
import sys
import time
from contextlib import nullcontext
from dataclasses import dataclass
from logging import getLogger
from typing import TYPE_CHECKING, Literal, Optional, overload

import competitive_verifier
from competitive_verifier import log

if TYPE_CHECKING:
    from _typeshed import StrOrBytesPath

    _StrOrListStr = str | list[str]


logger = getLogger(__name__)


def validate_time_limit(value: float) -> float:
    """Keep infinities meaningful while rejecting unordered time limits."""
    if math.isnan(value):
        raise ValueError("Time limit must not be NaN.")
    return value


@dataclass
class ProcessResult:
    """Output before decoding, including partial bytes when a limit expired."""

    returncode: int | None
    elapsed: float
    stdout: bytes | None = None
    stderr: bytes | None = None
    deadline_expired: bool = False


def decode_output(data: bytes | None, encoding: str) -> str | None:
    """Apply the universal newline conversion used by subprocess text mode."""
    if data is None:
        return None
    return data.decode(encoding).replace("\r\n", "\n").replace("\r", "\n")


@overload
def exec_command(
    command: "_StrOrListStr",
    *,
    text: Literal[False] = False,
    check: bool = False,
    capture_output: bool = False,
    env: dict[str, str] | None = None,
    cwd: Optional["StrOrBytesPath"] = None,
    group_log: bool = False,
    timeout: float | None = None,
    deadline: float = float("inf"),
) -> subprocess.CompletedProcess[bytes]: ...


@overload
def exec_command(
    command: "_StrOrListStr",
    *,
    text: Literal[True],
    check: bool = False,
    capture_output: bool = False,
    env: dict[str, str] | None = None,
    cwd: Optional["StrOrBytesPath"] = None,
    group_log: bool = False,
    timeout: float | None = None,
    deadline: float = float("inf"),
) -> subprocess.CompletedProcess[str]: ...


@overload
def exec_command(
    command: "_StrOrListStr",
    *,
    text: bool = False,
    check: bool = False,
    capture_output: bool = False,
    env: dict[str, str] | None = None,
    cwd: Optional["StrOrBytesPath"] = None,
    group_log: bool = False,
    timeout: float | None = None,
    deadline: float = float("inf"),
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]: ...


def exec_command(
    command: "_StrOrListStr",
    *,
    text: bool = False,
    check: bool = False,
    capture_output: bool = False,
    env: dict[str, str] | None = None,
    cwd: Optional["StrOrBytesPath"] = None,
    group_log: bool = False,
    timeout: float | None = None,
    deadline: float = float("inf"),
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    encoding = sys.stdout.encoding if text else None
    if env:
        env = os.environ | env

    if not group_log:
        logger.info("subprocess.run: %s", command)

    with log.group(f"subprocess.run: {command}") if group_log else nullcontext():
        if timeout is not None or deadline != math.inf:
            # Supervise the entire process tree, including owners of inherited pipes.
            remaining = max(0.0, deadline - time.perf_counter())
            process = competitive_verifier.oj.oj_test.run_process(
                command,
                env=env,
                stdin=None,
                stdout=subprocess.PIPE if capture_output else None,
                stderr=subprocess.PIPE if capture_output else None,
                timeout=timeout,
                deadline=deadline,
                cwd=os.fsdecode(cwd) if cwd is not None else None,
            )
            if process.returncode is None:
                raise subprocess.TimeoutExpired(
                    command,
                    remaining
                    if process.deadline_expired or timeout is None
                    else timeout,
                    output=process.stdout,
                    stderr=process.stderr,
                )
            result = (
                subprocess.CompletedProcess(
                    command,
                    process.returncode,
                    decode_output(process.stdout, encoding or "utf-8"),
                    decode_output(process.stderr, encoding or "utf-8"),
                )
                if text
                else subprocess.CompletedProcess(
                    command, process.returncode, process.stdout, process.stderr
                )
            )
            if check:
                result.check_returncode()
            return result
        return subprocess.run(
            command,
            shell=isinstance(command, str),
            text=text,
            check=check,
            env=env,
            cwd=cwd,
            capture_output=capture_output,
            encoding=encoding,
            timeout=timeout,
        )


@overload
def command_stdout(
    command: "_StrOrListStr",
    *,
    text: Literal[True] = True,
    check: bool = True,
    cwd: Optional["StrOrBytesPath"] = None,
) -> str: ...


@overload
def command_stdout(
    command: "_StrOrListStr",
    *,
    text: Literal[False],
    check: bool = True,
    cwd: Optional["StrOrBytesPath"] = None,
) -> bytes: ...


def command_stdout(
    command: "_StrOrListStr",
    *,
    text: bool = True,
    check: bool = True,
    cwd: Optional["StrOrBytesPath"] = None,
) -> str | bytes:
    return exec_command(
        command,
        text=text,
        cwd=cwd,
        check=check,
        capture_output=True,
    ).stdout
