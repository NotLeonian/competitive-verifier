import math
import subprocess
import time
from abc import ABC, abstractmethod
from typing import Annotated, Literal, Protocol

from pydantic import AfterValidator, BaseModel, Field

import competitive_verifier
from competitive_verifier.exec import validate_time_limit

from .path import ForcePosixPath
from .problem import TestCaseProvider
from .result import VerificationResult
from .result_status import ResultStatus
from .shell import ShellCommand, ShellCommandLike


class VerificationTimeoutError(Exception):
    pass


# Deprecated typo alias kept for compatibility with previous releases.
VerifcationTimeoutError = VerificationTimeoutError

TimeLimit = Annotated[float, AfterValidator(validate_time_limit)]


def remaining_seconds(deadline: float) -> float | None:
    """Seconds left until ``deadline`` (a ``time.perf_counter()`` value).

    ``None`` if there is no deadline.
    """
    validate_time_limit(deadline)
    if deadline == math.inf:
        return None
    return max(0.0, deadline - time.perf_counter())


def _prepare_tempdir(tempdir: ForcePosixPath | None, *, deadline: float) -> None:
    if tempdir is None:
        return
    if remaining_seconds(deadline) == 0:
        raise VerificationTimeoutError
    try:
        tempdir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        if remaining_seconds(deadline) == 0:
            raise VerificationTimeoutError from e
        raise


def _exec_until(command: ShellCommandLike, *, deadline: float) -> bool:
    """Run the command and return whether it succeeded.

    Raises:
        VerificationTimeoutError: If the command doesn't finish by ``deadline``.
    """
    shell_command = ShellCommand.parse_command_like(command)
    try:
        result = shell_command.exec_command(text=True, deadline=deadline)
    except subprocess.TimeoutExpired as e:
        raise VerificationTimeoutError from e
    return result.returncode == 0


class VerificationParams(Protocol):
    default_tle: float | None
    default_mle: float | None


class BaseVerification(BaseModel, ABC):
    name: str | None = None

    @abstractmethod
    def run(
        self,
        params: VerificationParams | None = None,
        *,
        deadline: float = float("inf"),
    ) -> ResultStatus | VerificationResult: ...

    @abstractmethod
    def run_compile_command(
        self,
        params: VerificationParams | None = None,
        *,
        deadline: float = float("inf"),
    ) -> bool: ...

    @property
    def is_lightweight(self) -> bool:
        """The verification is lightweight."""
        return False

    @property
    def require_http_request(self) -> bool:
        """Whether this check may fetch test cases over HTTP."""
        return False

    def is_testdata_cached(self) -> bool:
        """Whether the test data is present locally (best effort).

        Must not download anything (see ``TestCaseProvider.is_testdata_cached``).
        """
        return True

    def sync_testdata(self) -> None:
        """Fetch the latest upstream test data identity so ``testdata_hash`` reflects it.

        No-op unless the test data can change upstream (see
        ``TestCaseProvider.sync_testdata``).
        """

    def testdata_hash(self) -> str | None:
        """Digest identifying the verification's expected test data.

        Must not download anything. ``None`` if the test data is never expected to
        change, or it isn't downloaded yet (see ``TestCaseProvider.testdata_hash``).
        """
        return None

    def cached_testdata_hash(self) -> str | None:
        """Digest safe to record for the cached cases, or ``None`` if unknown or stale."""
        return self.testdata_hash()


class ConstVerification(BaseVerification):
    type: Literal["const"] = "const"
    status: ResultStatus = Field(description="The pre-defined result.")
    """The pre-defined result.
    """

    @property
    def is_lightweight(self) -> bool:
        return True

    def run(
        self,
        params: VerificationParams | None = None,
        *,
        deadline: float = float("inf"),
    ) -> ResultStatus:
        return self.status

    def run_compile_command(
        self,
        params: VerificationParams | None = None,
        *,
        deadline: float = float("inf"),
    ) -> bool:
        return True


class CommandVerification(BaseVerification):
    type: Literal["command"] = "command"

    command: ShellCommandLike = Field(description="The shell command for verification.")
    """The shell command for verification.
    """
    compile: ShellCommandLike | None = Field(
        default=None,
        description="The shell command for compile.",
    )
    """The shell command for compile.
    """

    tempdir: ForcePosixPath | None = Field(
        default=None,
        description="The temporary directory for running verification.",
    )
    """The temporary directory for running verification.
    """

    def run(
        self,
        params: VerificationParams | None = None,
        *,
        deadline: float = float("inf"),
    ) -> ResultStatus:
        _prepare_tempdir(self.tempdir, deadline=deadline)
        if _exec_until(self.command, deadline=deadline):
            return ResultStatus.SUCCESS
        return ResultStatus.FAILURE

    def run_compile_command(
        self,
        params: VerificationParams | None = None,
        *,
        deadline: float = float("inf"),
    ) -> bool:
        if self.compile:
            _prepare_tempdir(self.tempdir, deadline=deadline)
            return _exec_until(self.compile, deadline=deadline)
        return True


class BaseProblemVerification(BaseVerification, ABC):
    command: ShellCommandLike = Field(description="The shell command for verification.")
    """The shell command for verification.
    """
    compile: ShellCommandLike | None = Field(
        default=None,
        description="The shell command for compile.",
    )
    """The shell command for compile.
    """

    error: float | None = Field(
        default=None,
        examples=[1e-9],
        description="The absolute or relative error to be considered as correct.",
    )
    """The absolute or relative error to be considered as correct.
    """
    tle: TimeLimit | None = Field(
        default=None,
        examples=[10],
        description="The TLE time in seconds.",
    )
    """The TLE time in seconds.
    """
    mle: float | None = Field(
        default=None,
        examples=[64],
        description="The MLE memory size in megabytes.",
    )
    """The MLE memory size in megabytes.
    """

    @abstractmethod
    def _problem(self) -> TestCaseProvider | None: ...

    @property
    def require_http_request(self) -> bool:
        try:
            problem = self._problem()
        except ValueError:
            # Let the assigned job report malformed URLs during preparation.
            return False
        return problem is not None and problem.require_http_request

    def is_testdata_cached(self) -> bool:
        problem = self._problem()
        return problem is None or problem.is_testdata_cached()

    def sync_testdata(self) -> None:
        problem = self._problem()
        if problem is not None:
            problem.sync_testdata()

    def testdata_hash(self) -> str | None:
        problem = self._problem()
        if problem is None:
            return None
        return problem.testdata_hash()

    def cached_testdata_hash(self) -> str | None:
        problem = self._problem()
        if problem is None:
            return None
        return problem.cached_testdata_hash()

    def run(
        self,
        params: VerificationParams | None = None,
        *,
        deadline: float = float("inf"),
    ) -> VerificationResult | ResultStatus:
        if not params:
            raise ValueError("ProblemVerification.run requires VerificationParams")

        problem = self._problem()
        if not problem:
            return ResultStatus.FAILURE

        c = ShellCommand.parse_command_like(self.command)
        result = competitive_verifier.oj.test(
            problem=problem,
            command=c.command,
            env=c.env,
            tle=self.tle or params.default_tle,
            error=self.error,
            mle=self.mle or params.default_mle,
            deadline=deadline,
        )
        result.verification_name = self.name
        return result

    def run_compile_command(
        self,
        params: VerificationParams | None = None,
        *,
        deadline: float = float("inf"),
    ) -> bool:
        if self.compile:
            return _exec_until(self.compile, deadline=deadline)
        return True


class ProblemVerification(BaseProblemVerification):
    type: Literal["problem"] = "problem"

    problem: str = Field(
        description="The URL of problem.",
    )
    """
    problem: URL of problem
    """

    def _problem(self) -> TestCaseProvider | None:
        return competitive_verifier.oj.problem_from_url(self.problem)


class LocalProblemVerification(BaseProblemVerification):
    type: Literal["local"] = "local"

    input: ForcePosixPath = Field(
        description="The file path of testcases.",
    )
    """
    input: file path of testcases
    """

    tempdir: ForcePosixPath | None = Field(
        default=None,
        description="The temporary directory for running verification.",
    )
    """The temporary directory for running verification.
    """

    def _problem(self) -> TestCaseProvider | None:
        return competitive_verifier.oj.LocalProblem(self.input)

    def run_compile_command(
        self,
        params: VerificationParams | None = None,
        *,
        deadline: float = float("inf"),
    ) -> bool:
        _prepare_tempdir(self.tempdir, deadline=deadline)
        return super().run_compile_command(params, deadline=deadline)


Verification = Annotated[
    ConstVerification
    | CommandVerification
    | ProblemVerification
    | LocalProblemVerification,
    Field(discriminator="type"),
]
