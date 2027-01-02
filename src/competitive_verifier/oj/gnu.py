import contextlib
import math
import os
import pathlib
import re
import subprocess
import tempfile
from dataclasses import dataclass
from logging import getLogger
from typing import Protocol

from competitive_verifier.exec import exec_command
from competitive_verifier.models import VerificationTimeoutError, remaining_seconds

logger = getLogger(__name__)


class GnuTimeRunner(Protocol):
    @property
    def gnu_time(self) -> str | None: ...

    def get_command(self, command: list[str]) -> list[str]: ...
    def get_memory(self) -> float | None:
        """Return the amount of memory used, in megabytes, if possible."""
        ...

    def clean(self) -> None: ...


class _GnuTimeRunnerDummy:
    @property
    def gnu_time(self) -> None:
        return None

    def get_command(self, command: list[str]) -> list[str]:
        return command

    def get_memory(self) -> float | None:
        pass

    def clean(self) -> None:
        pass


@dataclass
class _GnuTimeRunnerImpl:
    gnu_time: str
    tmpdir: tempfile.TemporaryDirectory[str]
    outfile: pathlib.Path

    def get_command(self, command: list[str]) -> list[str]:
        return [self.gnu_time, "-f", "%M", "-o", str(self.outfile), "--", *command]

    def get_memory(self) -> float | None:
        if self.outfile.exists() and (
            report := self.outfile.read_text("utf-8").strip()
        ):
            logger.debug("GNU time says: %s", report)
            tail = report.splitlines()[-1]
            if tail.isdigit():
                return int(tail) / 1000
        return None

    def clean(self) -> None:
        self.tmpdir.cleanup()


class GnuTimeWrapper(contextlib.AbstractContextManager["GnuTimeRunner"]):
    _gnu_time: str | None
    _runner: GnuTimeRunner

    def __init__(self, *, enabled: bool = True, deadline: float = math.inf) -> None:
        super().__init__()
        self._deadline = deadline
        self._gnu_time = time_command(deadline=deadline) if enabled else None
        self._runner = _GnuTimeRunnerDummy()

    def __enter__(self):
        if self._gnu_time:
            if remaining_seconds(self._deadline) == 0:
                raise VerificationTimeoutError
            try:
                tmpdir = tempfile.TemporaryDirectory()
            except OSError as exc:
                if remaining_seconds(self._deadline) == 0:
                    raise VerificationTimeoutError from exc
                raise
            self._runner = _GnuTimeRunnerImpl(
                gnu_time=self._gnu_time,
                tmpdir=tmpdir,
                outfile=pathlib.Path(tmpdir.name) / "gnu_time_report.txt",
            )
        return self._runner

    def __exit__(self, *excinfo: object):
        self._runner.clean()


class _TimeCommand:
    """Cache completed discovery across verifications with different deadlines."""

    _resolved = False
    _command: str | None = None

    def __call__(self, *, deadline: float = math.inf) -> str | None:
        if os.name == "nt":
            return None
        if not self._resolved:
            cmds = ["time", "gtime"]
            if os.name == "posix":
                cmds += ["/bin/time", "/usr/bin/time"]
            self._command = _find_gnu_time(cmds, deadline=deadline)
            self._resolved = True
        return self._command

    def cache_clear(self) -> None:
        self._resolved = False


time_command = _TimeCommand()


def _find_gnu_time(gnu_time_candidate: list[str], *, deadline: float) -> str | None:
    for gnu_time in gnu_time_candidate:
        found = check_gnu_time(gnu_time, deadline=deadline)
        if remaining_seconds(deadline) == 0:
            raise VerificationTimeoutError
        if found:
            return gnu_time
    return None


def check_gnu_time(gnu_time: str, *, deadline: float = math.inf) -> bool:
    if remaining_seconds(deadline) == 0:
        raise VerificationTimeoutError
    try:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td) / "out"
            ret = exec_command(
                [
                    gnu_time,
                    "-f",
                    "%M KB",
                    "-o",
                    str(tmp),
                    "--",
                    "echo",
                    "check_gnu_time",
                ],
                capture_output=True,
                check=True,
                deadline=deadline,
            )
            if (
                ret.returncode == 0
                and ret.stdout.rstrip() == b"check_gnu_time"
                and re.match(r"^\d+ KB$", tmp.read_text("utf-8").strip())
            ):
                return True
    except subprocess.TimeoutExpired as exc:
        raise VerificationTimeoutError from exc
    except (NameError, AttributeError, VerificationTimeoutError):
        raise
    except Exception:
        logger.debug("Failed to check gnu_time: %s", gnu_time, exc_info=True)
    return False
