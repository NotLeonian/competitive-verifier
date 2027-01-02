import math
import os
import pathlib
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Generator
from contextlib import ExitStack
from dataclasses import dataclass
from logging import getLogger
from typing import BinaryIO, TextIO

from competitive_verifier.exec import ProcessResult, decode_output, validate_time_limit
from competitive_verifier.log import GitHubMessageParams
from competitive_verifier.models import (
    JudgeStatus,
    ResultStatus,
    TestCaseProvider,
    TestcaseResult,
    VerificationResult,
    VerificationTimeoutError,
)

from . import gnu
from .format import Printer, green, red

if sys.platform == "linux":
    from . import _linux_run

if sys.platform == "win32":
    from ._windows_job import run as _run_fallback
else:
    from ._posix_run import run as _run_fallback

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


def _validate_limits(timeout: float | None, deadline: float) -> None:
    validate_time_limit(deadline)
    if timeout is not None:
        validate_time_limit(timeout)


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
    _validate_limits(timeout, deadline)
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
    return _run_fallback(
        command,
        env=env,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        timeout=timeout,
        deadline=deadline,
        cwd=cwd,
        begin=begin,
    )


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
    try:
        answer = decode_output(result.stdout, "utf-8") or ""
    except UnicodeDecodeError:
        # A late decoding error must not hide a known process failure.
        if result.returncode == 0:
            _check_deadline(deadline)
        raise
    return answer, result.returncode, result.elapsed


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
    _validate_limits(timeout, deadline)
    argv = shlex.split(command) if isinstance(command, str) else command

    if not argv:
        raise CaseExecutionError

    with gnu.GnuTimeWrapper(enabled=gnu_time, deadline=deadline) as gw:
        _check_deadline(deadline)
        if shutil.which(argv[0]) is None:
            _check_deadline(deadline)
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


def _open_test_input(path: pathlib.Path, deadline: float) -> BinaryIO:
    _check_deadline(deadline)
    try:
        return path.open("rb")
    except OSError:
        _check_deadline(deadline)
        raise


def _read_expected_output(path: pathlib.Path, deadline: float) -> str:
    if deadline == math.inf:
        return path.read_text()

    _check_deadline(deadline)
    chunks: list[str] = []
    try:
        with path.open() as stream:
            while chunk := stream.read(64 * 1024):
                _check_deadline(deadline)
                chunks.append(chunk)
    except (OSError, UnicodeDecodeError):
        _check_deadline(deadline)
        raise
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


def _compare_with_tolerance(
    actual: str, expected: str, *, error: float, deadline: float
) -> bool:
    try:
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


def compare_answer(
    actual: str, expected: str, *, error: float | None, deadline: float = math.inf
) -> bool:
    """Compare outputs, allowing a numeric tolerance when error is set."""
    _check_deadline(deadline)
    actual = actual.replace("\r\n", "\n")
    expected = expected.replace("\r\n", "\n")

    exact = actual == expected
    _check_deadline(deadline)
    if exact:
        return True
    if error is not None:
        matches = _compare_with_tolerance(
            actual, expected, error=error, deadline=deadline
        )
        _check_deadline(deadline)
        return matches

    # Strict comparison already established WA. Only the warning is optional.
    try:
        actual_words = actual.split()
        _check_deadline(deadline)
        expected_words = expected.split()
        pairs = _checked_pairs(actual_words, expected_words, deadline)
        same_words = all(x == y for x, y in pairs)
        _check_deadline(deadline)
    except (ValueError, VerificationTimeoutError):
        return False
    if same_words:
        logger.warning("This was AC if spaces and newlines were ignored.")
    return False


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
    with ExitStack() as cleanup:
        try:
            tempdir = cleanup.enter_context(tempfile.TemporaryDirectory())
            actual_output_path = pathlib.Path(tempdir) / "actual.out"
            _write_actual_output(actual_output_path, output, deadline)

            command = [
                *shlex.split(judge_command),
                str(input_path.resolve()),
                str(actual_output_path.resolve()),
                str(expected_output_path.resolve()) if expected_output_path else "",
            ]

            logger.debug("$ %s", command)
        except (OSError, ValueError):
            _check_deadline(deadline)
            raise

        # The runner classifies launch failures before logging and cleanup.
        _check_deadline(deadline)
        info = measure_command(command, deadline=deadline)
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
        with _open_test_input(test_input_path, args.deadline) as input_file:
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
    if gnu.time_command(deadline=args.deadline) is None:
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
    _validate_limits(args.tle, args.deadline)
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
