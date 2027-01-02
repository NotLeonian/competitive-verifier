import os
import subprocess
import sys
from contextlib import nullcontext
from logging import getLogger
from typing import TYPE_CHECKING, Literal, Optional, overload

import competitive_verifier
from competitive_verifier import log

if TYPE_CHECKING:
    from _typeshed import StrOrBytesPath

    _StrOrListStr = str | list[str]


logger = getLogger(__name__)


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
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    encoding = sys.stdout.encoding if text else None
    if env:
        env = os.environ | env

    if not group_log:
        logger.info("subprocess.run: %s", command)

    with log.group(f"subprocess.run: {command}") if group_log else nullcontext():
        if timeout is not None and not capture_output:
            # A shell or compiler can leave its children running after a timeout.
            # Use the same process supervision as test cases, inheriting both streams.
            _, returncode = competitive_verifier.oj.oj_test.run_command(
                command,
                env=env,
                stdin=None,
                timeout=timeout,
                cwd=os.fsdecode(cwd) if cwd is not None else None,
                capture_stdout=False,
            )
            if returncode is None:
                raise subprocess.TimeoutExpired(command, timeout)
            if check and returncode:
                raise subprocess.CalledProcessError(returncode, command)
            return subprocess.CompletedProcess(command, returncode)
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
