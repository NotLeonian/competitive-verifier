import contextlib
import math
import os
import pathlib
import platform
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Generator
from dataclasses import dataclass
from logging import getLogger
from typing import BinaryIO, TextIO

from competitive_verifier.exec import ProcessResult, decode_output
from competitive_verifier.log import GitHubMessageParams
from competitive_verifier.models import (
    JudgeStatus,
    ResultStatus,
    TestCaseProvider,
    TestcaseResult,
    VerificationResult,
    VerificationTimeoutError,
    remaining_seconds,
)

from . import gnu
from .format import Printer, green, red

if sys.platform == "linux":
    from . import _linux_run

logger = getLogger(__name__)


class CaseExecutionError(Exception):
    pass


@dataclass
class OjExecInfo:
    answer: str | None
    """The standard output of the executed command"""
    elapsed: float
    """The elapsed time of the executed command in seconds"""
    memory: float | None
    """The maximum memory usage of the executed command in megabytes"""
    returncode: int | None
    """The returncode of the executed command"""


if sys.platform == "win32":
    from ._windows_job import popen as _popen_command
else:

    @contextlib.contextmanager
    def _popen_command(
        command: list[str] | str,
        *,
        env: dict[str, str] | None,
        cwd: str | None,
        stdin: BinaryIO | int | None,
        stdout: int | None,
        stderr: TextIO | int | None,
    ) -> Generator[subprocess.Popen[bytes], None, None]:
        with subprocess.Popen(
            command,
            shell=isinstance(command, str),
            env=env,
            cwd=cwd,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
        ) as proc:
            timeout_error = None
            try:
                yield proc
            except subprocess.TimeoutExpired as exc:
                timeout_error = exc
                raise
            finally:
                # The group can outlive its leader. Descendants that changed
                # sessions are outside the reach of this fallback.
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                if timeout_error is not None and (proc.stdout or proc.stderr):
                    # Reap the leader first so communicate's final wait cannot
                    # time out and lose buffered output. Detached children may
                    # still hold the pipes open, so bound the drain itself.
                    proc.wait()
                    try:
                        timeout_error.output, timeout_error.stderr = proc.communicate(
                            timeout=0.05
                        )
                    except subprocess.TimeoutExpired as partial:
                        if proc.stdout is not None:
                            timeout_error.output = partial.output or b""
                        if proc.stderr is not None:
                            timeout_error.stderr = partial.stderr or b""


def _start_command_timer(
    command: list[str] | str, *, timeout: float | None, deadline: float
) -> float:
    """Start the command's own time limit after process startup."""
    started = time.perf_counter()
    if started >= deadline:
        # Let the process manager terminate the child and collect any output.
        raise subprocess.TimeoutExpired(command, 0)
    return math.inf if timeout is None else started + timeout


def run_process(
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
    """Supervise the command until its own timeout or the verification deadline."""
    if time.perf_counter() >= deadline:
        return ProcessResult(None, 0.0, deadline_expired=True)
    if sys.platform == "linux":
        try:
            return _linux_run.run(
                command,
                env=env,
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                timeout=timeout,
                deadline=deadline,
                cwd=cwd,
            )
        except _linux_run.SubreaperUnavailableError as error:
            logger.warning(
                "Only the original process group can be cleaned up because Linux "
                "descendant tracking is unavailable: %s",
                error,
            )
    begin = time.perf_counter()
    if begin >= deadline:
        return ProcessResult(None, 0.0, deadline_expired=True)
    limit = math.inf
    leader_status = None
    try:
        with _popen_command(
            command,
            env=env,
            cwd=cwd,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
        ) as proc:
            limit = _start_command_timer(command, timeout=timeout, deadline=deadline)
            end = min(deadline, limit)
            # Inherited pipes can outlive the leader. Poll it regularly while
            # draining them and keep all waits within signed 32-bit milliseconds.
            max_wait = 0.1 if proc.stdout or proc.stderr else (2**31 - 1) // 1000
            while True:
                remaining = remaining_seconds(end)
                wait = max_wait if remaining is None else min(remaining, max_wait)
                try:
                    output, errors = proc.communicate(timeout=wait)
                    break
                except subprocess.TimeoutExpired:
                    leader_status = proc.poll()
                    if leader_status is not None or remaining_seconds(end) == 0:
                        # Let the context manager stop descendants and drain
                        # remaining output, preserving the status from before cleanup.
                        raise
            finished = time.perf_counter()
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


def _run_timed_command(
    command: list[str] | str,
    *,
    env: dict[str, str] | None,
    stdin: BinaryIO | int | None,
    timeout: float | None,
    deadline: float = math.inf,
    cwd: str | None = None,
    capture_stdout: bool = True,
) -> tuple[str, int, float] | tuple[None, None, float]:
    result = run_process(
        command,
        env=env,
        stdin=stdin,
        stdout=subprocess.PIPE if capture_stdout else None,
        stderr=sys.stderr if capture_stdout else None,
        timeout=timeout,
        deadline=deadline,
        cwd=cwd,
    )
    if result.deadline_expired:
        raise VerificationTimeoutError
    if result.returncode is None:
        # A partial UTF-8 character at the timeout must not cause a decoding error.
        return None, None, result.elapsed
    return (
        decode_output(result.stdout, "utf-8") or "",
        result.returncode,
        result.elapsed,
    )


def run_command(
    command: list[str] | str,
    *,
    env: dict[str, str] | None,
    stdin: BinaryIO | int | None,
    timeout: float | None,
    cwd: str | None = None,
    capture_stdout: bool = True,
) -> tuple[str, int] | tuple[None, None]:
    """Run `command` and return (stdout, returncode)."""
    return _run_timed_command(
        command,
        env=env,
        stdin=stdin,
        timeout=timeout,
        cwd=cwd,
        capture_stdout=capture_stdout,
    )[:2]


def measure_command(
    command: list[str] | str,
    *,
    env: dict[str, str] | None = None,
    stdin: BinaryIO | int | None = None,
    timeout: float | None = None,
    deadline: float = math.inf,
    gnu_time: bool = False,
) -> OjExecInfo:
    argv = shlex.split(command) if isinstance(command, str) else command

    if not argv:
        raise CaseExecutionError

    with gnu.GnuTimeWrapper(enabled=gnu_time) as gw:
        if shutil.which(argv[0]) is None:
            raise CaseExecutionError

        argv = gw.get_command(argv)
        if env is not None:
            env = os.environ | env

        try:
            answer, returncode, elapsed = _run_timed_command(
                argv,
                env=env,
                stdin=stdin,
                timeout=timeout,
                deadline=deadline,
            )
        except VerificationTimeoutError:
            raise
        except Exception as e:
            logger.exception(
                "'%s' is not executable.",
                argv,
                extra={"github": GitHubMessageParams()},
            )
            raise CaseExecutionError from e

        return OjExecInfo(
            answer=answer,
            elapsed=elapsed,
            memory=gw.get_memory(),
            returncode=returncode,
        )


@dataclass
class OjTestArguments:
    """Parameters for oj-test command.

    Port of onlinejudge_command.subcommand.test.add_subparser.
    """

    command: str | list[str]
    problem: TestCaseProvider
    tle: float | None
    mle: float | None
    error: float | None
    env: dict[str, str] | None = None
    deadline: float = float("inf")


@dataclass
class OjTestcaseResult:
    name: str
    """A name of the test case."""
    input: pathlib.Path
    """A input of the test case."""
    answer: str
    """A output of the test case."""
    expected: pathlib.Path
    """A expected output of the test case."""

    status: JudgeStatus
    elapsed: float
    exitcode: int | None

    memory: float | None = None

    def __post_init__(self):
        if not isinstance(self.exitcode, int):
            self.exitcode = None

    def __str__(self) -> str:
        p = [
            f"{self.name}: {green('AC')}"
            if self.status == JudgeStatus.AC
            else f"{self.name}: {red(self.status.name)}",
            f"time: {self.elapsed:f} sec",
            f"memory: {self.memory:f} MB" if self.memory is not None else None,
            f"return code: {self.exitcode}" if self.exitcode else None,
        ]

        return ", ".join(filter(None, p))

    def log(self):
        match self.status:
            case JudgeStatus.AC:
                pass
            case JudgeStatus.RE | JudgeStatus.TLE:
                self._log_input()
                self._log_expected()
            case _:
                self._log_input()
                self._log_answer()
                self._log_expected()
        logger.info(self)

    def _log_input(self) -> None:
        logger.info("%s:input: %s", self.name, Printer(self.input))

    def _log_expected(self) -> None:
        logger.info("%s:expected: %s", self.name, Printer(self.expected))

    def _log_answer(self) -> None:
        logger.info("%s:answer: %s", self.name, Printer(self.answer))


@dataclass
class OjTestResult:
    is_success: bool

    elapsed: float

    slowest: float
    """max time [seconds]
    """

    heaviest: float
    """max memory [MB]
    """

    testcases: list[OjTestcaseResult]


def _try_parse_float(value: str) -> float | None:
    try:
        return float(value)
    except ValueError:
        return None


def _equal_or_closed_float(actual: str, expected: str, *, error: float) -> bool:
    if actual == expected:
        return True

    x = _try_parse_float(actual)
    y = _try_parse_float(expected)

    return (
        x is not None
        and y is not None
        and math.isclose(x, y, rel_tol=error, abs_tol=error)
    )


def _check_deadline(deadline: float) -> None:
    if deadline != math.inf and time.perf_counter() >= deadline:
        raise VerificationTimeoutError


def _read_expected_output(path: pathlib.Path, deadline: float) -> str:
    if deadline == math.inf:
        return path.read_text()

    _check_deadline(deadline)
    chunks: list[str] = []
    with path.open() as stream:
        while chunk := stream.read(64 * 1024):
            _check_deadline(deadline)
            chunks.append(chunk)
    return "".join(chunks)


def _checked_pairs(
    actual: list[str], expected: list[str], deadline: float
) -> Generator[tuple[str, str], None, None]:
    pairs = zip(actual, expected, strict=True)
    if deadline == math.inf:
        yield from pairs
        return

    # Check both long lines and large numbers of short lines without timing each word.
    for index, pair in enumerate(pairs):
        if index % 1024 == 0:
            _check_deadline(deadline)
        yield pair


def compare_answer(
    actual: str, expected: str, *, error: float | None, deadline: float = math.inf
) -> bool:
    """Compare outputs, allowing a numeric tolerance when error is set."""
    _check_deadline(deadline)
    actual = actual.replace("\r\n", "\n")
    expected = expected.replace("\r\n", "\n")

    # match
    if actual == expected:
        return True

    try:
        if error is None:
            actual_words = actual.split()
            expected_words = expected.split()
            if all(
                x == y
                for x, y in _checked_pairs(actual_words, expected_words, deadline)
            ):
                logger.warning("This was AC if spaces and newlines were ignored.")
            return False

        actual_lines = actual.rstrip("\n").split("\n")
        expected_lines = expected.rstrip("\n").split("\n")

        for actual_line, expected_line in _checked_pairs(
            actual_lines, expected_lines, deadline
        ):
            actual_words = actual_line.split()
            expected_words = expected_line.split()

            for x, y in _checked_pairs(actual_words, expected_words, deadline):
                if not _equal_or_closed_float(x, y, error=error):
                    return False
    except ValueError:
        return False

    return True


def _write_actual_output(path: pathlib.Path, output: str, deadline: float) -> None:
    if deadline == math.inf:
        path.write_text(output)
        return

    _check_deadline(deadline)
    chunk_size = 64 * 1024
    with path.open("w") as stream:
        for start in range(0, len(output), chunk_size):
            _check_deadline(deadline)
            stream.write(output[start : start + chunk_size])
    _check_deadline(deadline)


def special_judge(
    judge_command: str,
    output: str,
    *,
    input_path: pathlib.Path,
    expected_output_path: pathlib.Path | None,
    deadline: float = float("inf"),
) -> bool:
    _check_deadline(deadline)
    try:
        with tempfile.TemporaryDirectory() as tempdir:
            actual_output_path = pathlib.Path(tempdir) / "actual.out"
            _write_actual_output(actual_output_path, output, deadline)

            command = [
                *shlex.split(judge_command),
                str(input_path.resolve()),
                str(actual_output_path.resolve()),
                str(expected_output_path.resolve()) if expected_output_path else "",
            ]

            logger.debug("$ %s", command)
            _check_deadline(deadline)
            info = measure_command(command, deadline=deadline)
    except (OSError, ValueError, CaseExecutionError):
        _check_deadline(deadline)
        raise
    logger.debug("judge's output: %s", Printer(info.answer or ""))
    return info.returncode == 0


def determine_status(
    *,
    exitcode: int | None,
    memory: float | None,
    mle: float | None,
    match_result: bool | None,
) -> JudgeStatus:
    if exitcode is None:
        return JudgeStatus.TLE
    if memory is not None and mle is not None and memory > mle:
        return JudgeStatus.MLE
    if exitcode != 0:
        return JudgeStatus.RE
    if match_result is not None and not match_result:
        return JudgeStatus.WA
    return JudgeStatus.AC


def single_case(
    test_name: str,
    test_input_path: pathlib.Path,
    test_output_path: pathlib.Path,
    *,
    args: OjTestArguments,
) -> OjTestcaseResult:
    try:
        logger.info("%s: start", test_name)

        # run the binary
        with test_input_path.open("rb") as input_file:
            info = measure_command(
                args.command,
                env=args.env,
                stdin=input_file,
                timeout=args.tle,
                deadline=args.deadline,
                gnu_time=True,
            )

        answer = info.answer or ""
        # A checker timeout must not mask a failure of the solution.
        status = determine_status(
            exitcode=info.returncode,
            memory=info.memory,
            mle=args.mle,
            match_result=None,
        )
        if status == JudgeStatus.AC:
            checker = args.problem.checker
            if checker:
                match_result = special_judge(
                    str(checker),
                    answer,
                    input_path=test_input_path,
                    expected_output_path=test_output_path,
                    deadline=args.deadline,
                )
            else:
                expected = _read_expected_output(test_output_path, args.deadline)
                match_result = compare_answer(
                    answer, expected, error=args.error, deadline=args.deadline
                )
                _check_deadline(args.deadline)
            if not match_result:
                status = JudgeStatus.WA

        result = OjTestcaseResult(
            name=test_name,
            input=test_input_path,
            expected=test_output_path,
            answer=answer,
            status=status,
            exitcode=info.returncode,
            elapsed=info.elapsed,
            memory=info.memory,
        )
    except CaseExecutionError:
        logger.exception(
            "Failed to run: %s",
            args,
            extra={"github": GitHubMessageParams()},
        )
        return OjTestcaseResult(
            name=test_name,
            input=test_input_path,
            expected=test_output_path,
            answer="",
            status=JudgeStatus.RE,
            exitcode=255,
            elapsed=0,
            memory=None,
        )
    else:
        result.log()
        return result


def gnu_time_message(args: OjTestArguments):
    """Check whether GNU time is available.

    Show messages if GNU time is not available.
    """
    if gnu.time_command() is None:
        if platform.system() == "Darwin":
            logger.info(
                "[HINT]: You can install GNU time with: $ brew install gnu-time",
                extra={"github": GitHubMessageParams()},
            )
        if args.mle is not None:
            logger.warning(
                "--mle is used but GNU time does not exist",
                extra={"github": GitHubMessageParams()},
            )


class _StatusCounter(Counter[JudgeStatus]):
    def __str__(self) -> str:
        return ", ".join(
            f"{cnt} {name}"
            for name, cnt in ((st.name, self.get(st)) for st in JudgeStatus)
            if cnt
        )


def summarize(history: list[OjTestcaseResult]):
    elapsed: float = 0.0
    slowest: float = -1.0
    slowest_name: str | None = None
    heaviest: float = -1.0
    heaviest_name: str | None = None
    counter = _StatusCounter()
    for result in history:
        counter[result.status] += 1
        elapsed += result.elapsed
        if slowest < result.elapsed:
            slowest = result.elapsed
            slowest_name = result.name
        if result.memory is not None and heaviest < result.memory:
            heaviest = result.memory
            heaviest_name = result.name

    # print the summary
    if slowest_name is not None:
        logger.info("slowest: %f sec  (for %s)", slowest, slowest_name)
    if heaviest_name is not None:
        logger.info("max memory: %f MB  (for %s)", heaviest, heaviest_name)

    length = len(history)
    is_success = counter[JudgeStatus.AC] == length
    if is_success:
        logger.info("%s %d cases", green("SUCCESS"), length)
    else:
        logger.info("%s %s / %d cases", red("FAILURE"), counter, length)

    # return the result
    return OjTestResult(
        is_success=is_success,
        slowest=slowest,
        elapsed=elapsed,
        heaviest=heaviest,
        testcases=history,
    )


def _run(args: OjTestArguments) -> OjTestResult:
    gnu_time_message(args)

    if args.error is not None and args.error > 1:
        logger.warning(
            "the tolerance is too large: relative = %s",
            args.error,
            extra={"github": GitHubMessageParams()},
        )

    tests = list(args.problem.iter_system_cases())

    # run tests
    history: list[OjTestcaseResult] = []
    try:
        for t in tests:
            _check_deadline(args.deadline)
            history.append(single_case(t.name, t.input_path, t.output_path, args=args))
    except VerificationTimeoutError:
        # A skipped verification would hide failures in the completed cases.
        if all(case.status == JudgeStatus.AC for case in history):
            raise
        logger.warning(
            "Verification deadline reached after %d of %d cases",
            len(history),
            len(tests),
        )

    return summarize(history)


def main(
    *,
    problem: TestCaseProvider,
    command: str | list[str],
    env: dict[str, str] | None,
    tle: float | None,
    mle: float | None,
    error: float | None,
    deadline: float = float("inf"),
) -> VerificationResult:
    args = OjTestArguments(
        command=command,
        problem=problem,
        env=env,
        tle=tle,
        mle=mle,
        error=error,
        deadline=deadline,
    )
    result = _run(args)
    return VerificationResult(
        status=ResultStatus.SUCCESS if result.is_success else ResultStatus.FAILURE,
        elapsed=result.elapsed,
        slowest=result.slowest,
        heaviest=result.heaviest,
        testcases=[
            TestcaseResult(
                name=case.name,
                elapsed=case.elapsed,
                memory=case.memory,
                status=case.status,
            )
            for case in result.testcases
        ],
    )
