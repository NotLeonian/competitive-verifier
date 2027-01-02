import logging
import os
import pathlib
import signal
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from itertools import chain, count
from typing import TYPE_CHECKING, Any, NamedTuple, cast

import pytest
from pytest_mock import MockerFixture, MockType

from competitive_verifier import oj
from competitive_verifier.exec import ProcessResult
from competitive_verifier.log import GitHubMessageParams
from competitive_verifier.models import (
    JudgeStatus,
    Problem,
    ResultStatus,
    VerificationTimeoutError,
)
from competitive_verifier.models import (
    TestCaseFile as SystemTestCaseFile,
)
from competitive_verifier.models import (
    TestCaseProvider as SystemTestCaseProvider,
)
from competitive_verifier.oj.oj_test import (
    CaseExecutionError,
    OjExecInfo,
    OjTestArguments,
    OjTestcaseResult,
    OjTestResult,
    compare_answer,
    gnu_time_message,
    measure_command,
    run_command,
    single_case,
    special_judge,
    summarize,
)
from competitive_verifier.oj.problem import (
    AOJProblem,
    LibraryCheckerProblem,
    YukicoderProblem,
)
from tests import LogComparer

if TYPE_CHECKING or sys.platform == "linux":
    from competitive_verifier.oj import _linux_run
if TYPE_CHECKING or sys.platform != "win32":
    from competitive_verifier.oj import _posix_run

OJ_TEST_MODULE = "competitive_verifier.oj.oj_test"


def make_result(
    name: str,
    status: JudgeStatus,
    elapsed: float = 1.25,
    memory: float | None = None,
    exitcode: int | None = 0,
) -> OjTestcaseResult:
    return OjTestcaseResult(
        name=name,
        elapsed=elapsed,
        exitcode=exitcode,
        memory=memory,
        status=status,
        input=pathlib.Path(),
        expected=pathlib.Path(),
        answer="",
    )


@pytest.fixture
def mock_measure(
    mocker: MockerFixture,
    request: pytest.FixtureRequest,
):
    assert isinstance(request.param, OjExecInfo)

    mocker.patch(
        "competitive_verifier.oj.oj_test.measure_command",
        return_value=request.param,
    )
    return request.param


@pytest.fixture
def mock_generate_test_cases(mocker: MockerFixture):
    mocker.patch.object(
        LibraryCheckerProblem,
        "generate_test_cases",
    )


@pytest.fixture
def mock_judge(
    mocker: MockerFixture,
    request: pytest.FixtureRequest,
) -> Problem:
    judge = getattr(request, "param", None)

    if judge is not None:
        assert isinstance(judge, bool)
        mocker.patch(
            "competitive_verifier.oj.oj_test.special_judge",
            return_value=judge,
        )
        mocker.patch.object(
            LibraryCheckerProblem,
            "checker",
            return_value=pathlib.Path("/anywhere/mockcheck"),
            new_callable=mocker.PropertyMock,
        )
        return LibraryCheckerProblem(problem_id="aplusb")
    return AOJProblem(problem_id="1")


class SingleCaseParams(NamedTuple):
    name: str
    inbytes: bytes
    mock_measure: OjExecInfo
    expected: OjTestcaseResult
    expected_log: list[LogComparer]
    outbytes: bytes
    error: float | None = None
    mle: float | None = None
    mock_judge: bool | None = None


test_single_case_params: list[SingleCaseParams] = [
    SingleCaseParams(
        name="default",
        inbytes=b"abc\n",
        outbytes=b"ABC\n",
        mock_measure=OjExecInfo(
            answer="ABC\n", elapsed=1.25, memory=None, returncode=0
        ),
        expected=make_result(
            name="default",
            status=JudgeStatus.AC,
        ),
        expected_log=[
            LogComparer("default: start"),
            LogComparer("default: \x1b[32mAC\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="Nones",
        inbytes=b"",
        outbytes=b"",
        mock_measure=OjExecInfo(answer=None, elapsed=1.25, memory=None, returncode=0),
        expected=make_result(
            name="Nones",
            status=JudgeStatus.AC,
        ),
        expected_log=[
            LogComparer("Nones: start"),
            LogComparer("Nones: \x1b[32mAC\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="memory",
        inbytes=b"",
        outbytes=b"19\n20\n",
        mock_measure=OjExecInfo(
            answer="19\n20\n", elapsed=1.25, memory=10.7, returncode=0
        ),
        expected=make_result(
            name="memory",
            memory=10.7,
            status=JudgeStatus.AC,
        ),
        expected_log=[
            LogComparer("memory: start"),
            LogComparer(
                "memory: \x1b[32mAC\x1b[39m, time: 1.250000 sec, memory: 10.700000 MB"
            ),
        ],
    ),
    SingleCaseParams(
        name="spaces",
        inbytes=b"foo \t bar\nbaz\t \r\nhoge\r\nfuga\n",
        outbytes=b"1\n",
        mock_measure=OjExecInfo(answer="2\n", elapsed=1.25, memory=None, returncode=0),
        expected=make_result(
            name="spaces",
            status=JudgeStatus.WA,
        ),
        expected_log=[
            LogComparer("spaces: start"),
            LogComparer(
                "spaces:input: "
                "\x1b[1mfoo\x1b[0m\x1b[2m_\\t_\x1b[0m\x1b[1mbar\x1b[0m\x1b[2m\\n"
                "\x1b[0m\x1b[1mbaz\x1b[0m\x1b[2m\\t_\x1b[0m\x1b[2m(trailing whitespace)\x1b[0m\x1b[2m\\n"
                "\x1b[0m\x1b[1mhoge\x1b[0m\x1b[2m\\n\x1b[0m\x1b[1mfuga\x1b[0m\x1b[2m\\n\x1b[0m",
            ),
            LogComparer("spaces:answer: \x1b[1m2\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer("spaces:expected: \x1b[1m1\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer("spaces: \x1b[31mWA\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="empty-lines",
        inbytes=b"\n\n\n\n",
        outbytes=b"1\n",
        mock_measure=OjExecInfo(answer="2\n", elapsed=1.25, memory=None, returncode=0),
        expected=make_result(
            name="empty-lines",
            status=JudgeStatus.WA,
        ),
        expected_log=[
            LogComparer("empty-lines: start"),
            LogComparer("empty-lines:input: \x1b[2m\\n\\n\\n\\n\x1b[0m"),
            LogComparer("empty-lines:answer: \x1b[1m2\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer("empty-lines:expected: \x1b[1m1\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer("empty-lines: \x1b[31mWA\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="judge-AC",
        inbytes=b"abc\n",
        outbytes=b"ABC\n",
        mock_judge=True,
        mock_measure=OjExecInfo(
            answer="ABC\n", elapsed=1.25, memory=None, returncode=0
        ),
        expected=make_result(
            name="judge-AC",
            status=JudgeStatus.AC,
        ),
        expected_log=[
            LogComparer("judge-AC: start"),
            LogComparer("judge-AC: \x1b[32mAC\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="judge-WA",
        inbytes=b"abc\n",
        outbytes=b"ABC\n",
        mock_judge=False,
        mock_measure=OjExecInfo(
            answer="ABC\n", elapsed=1.25, memory=None, returncode=0
        ),
        expected=make_result(
            name="judge-WA",
            status=JudgeStatus.WA,
        ),
        expected_log=[
            LogComparer("judge-WA: start"),
            LogComparer("judge-WA:input: \x1b[1mabc\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer("judge-WA:answer: \x1b[1mABC\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer("judge-WA:expected: \x1b[1mABC\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer("judge-WA: \x1b[31mWA\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="judge-WA-no-expected-out",
        inbytes=b"abc\n",
        outbytes=b"",
        mock_judge=False,
        mock_measure=OjExecInfo(
            answer="ABC\n", elapsed=1.25, memory=None, returncode=0
        ),
        expected=make_result(
            name="judge-WA-no-expected-out",
            status=JudgeStatus.WA,
        ),
        expected_log=[
            LogComparer("judge-WA-no-expected-out: start"),
            LogComparer(
                "judge-WA-no-expected-out:input: \x1b[1mabc\x1b[0m\x1b[2m\\n\x1b[0m"
            ),
            LogComparer(
                "judge-WA-no-expected-out:answer: \x1b[1mABC\x1b[0m\x1b[2m\\n\x1b[0m"
            ),
            LogComparer("judge-WA-no-expected-out:expected: \x1b[2m(empty)\x1b[0m"),
            LogComparer(
                "judge-WA-no-expected-out: \x1b[31mWA\x1b[39m, time: 1.250000 sec"
            ),
        ],
    ),
    SingleCaseParams(
        name="check_output-WA",
        inbytes=b"abc\n",
        outbytes=b"ABC",
        mock_measure=OjExecInfo(
            answer="ABC\n", elapsed=1.25, memory=None, returncode=0
        ),
        expected=make_result(
            name="check_output-WA",
            status=JudgeStatus.WA,
        ),
        expected_log=[
            LogComparer("check_output-WA: start"),
            LogComparer(
                "This was AC if spaces and newlines were ignored.",
                level=logging.WARNING,
            ),
            LogComparer(
                "check_output-WA:input: \x1b[1mabc\x1b[0m\x1b[2m\\n\x1b[0m",
            ),
            LogComparer("check_output-WA:answer: \x1b[1mABC\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer(
                "check_output-WA:expected: \x1b[1mABC\x1b[0m\x1b[2m(no trailing newline)\x1b[0m",
            ),
            LogComparer("check_output-WA: \x1b[31mWA\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="check_output-AC",
        inbytes=b"abc\n",
        outbytes=b"ABC\n",
        mock_measure=OjExecInfo(
            answer="ABC\n", elapsed=1.25, memory=None, returncode=0
        ),
        expected=make_result(
            name="check_output-AC",
            status=JudgeStatus.AC,
        ),
        expected_log=[
            LogComparer("check_output-AC: start"),
            LogComparer("check_output-AC: \x1b[32mAC\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="error-AC-equals",
        inbytes=b"Pi\n",
        outbytes=b"3.14159265358\n",
        error=1e-11,
        mock_measure=OjExecInfo(
            answer="3.14159265358\n", elapsed=1.25, memory=None, returncode=0
        ),
        expected=make_result(
            name="error-AC-equals",
            status=JudgeStatus.AC,
        ),
        expected_log=[
            LogComparer("error-AC-equals: start"),
            LogComparer("error-AC-equals: \x1b[32mAC\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="error-AC-long",
        inbytes=b"Pi\n",
        outbytes=b"3.141592653589793238462643383279502884197169399375105820974944592307816406286\n",
        error=1e-11,
        mock_measure=OjExecInfo(
            answer="3.14159265358\n", elapsed=1.25, memory=None, returncode=0
        ),
        expected=make_result(
            name="error-AC-long",
            status=JudgeStatus.AC,
        ),
        expected_log=[
            LogComparer("error-AC-long: start"),
            LogComparer("error-AC-long: \x1b[32mAC\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="error-AC-short",
        inbytes=b"Pi\n",
        outbytes=b"3.1415926536\n",
        error=1e-11,
        mock_measure=OjExecInfo(
            answer="3.14159265358\n", elapsed=1.25, memory=None, returncode=0
        ),
        expected=make_result(
            name="error-AC-short",
            status=JudgeStatus.AC,
        ),
        expected_log=[
            LogComparer("error-AC-short: start"),
            LogComparer("error-AC-short: \x1b[32mAC\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="error-small-AC-abs",
        inbytes=b"Planck mass\n",
        outbytes=b"0.0000000217640\n",
        error=1e-12,
        mock_measure=OjExecInfo(
            answer="0.0000000217647\n", elapsed=1.25, memory=None, returncode=0
        ),
        expected=make_result(
            name="error-small-AC-abs",
            status=JudgeStatus.AC,
        ),
        expected_log=[
            LogComparer("error-small-AC-abs: start"),
            LogComparer("error-small-AC-abs: \x1b[32mAC\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="error-small-AC-abs-short",
        inbytes=b"Planck mass\n",
        outbytes=b"0.000000021764\n",
        error=1e-12,
        mock_measure=OjExecInfo(
            answer="0.0000000217647\n", elapsed=1.25, memory=None, returncode=0
        ),
        expected=make_result(
            name="error-small-AC-abs-short",
            status=JudgeStatus.AC,
        ),
        expected_log=[
            LogComparer("error-small-AC-abs-short: start"),
            LogComparer(
                "error-small-AC-abs-short: \x1b[32mAC\x1b[39m, time: 1.250000 sec"
            ),
        ],
    ),
    SingleCaseParams(
        name="error-small-WA-abs",
        inbytes=b"Planck mass\n",
        outbytes=b"0.0000000217640\n",
        error=1e-13,
        mock_measure=OjExecInfo(
            answer="0.0000000217647\n", elapsed=1.25, memory=None, returncode=0
        ),
        expected=make_result(
            name="error-small-WA-abs",
            status=JudgeStatus.WA,
        ),
        expected_log=[
            LogComparer("error-small-WA-abs: start"),
            LogComparer(
                "error-small-WA-abs:input: "
                "\x1b[1mPlanck\x1b[0m\x1b[2m_\x1b[0m\x1b[1mmass\x1b[0m\x1b[2m\\n\x1b[0m",
            ),
            LogComparer(
                "error-small-WA-abs:answer: \x1b[1m0.0000000217647\x1b[0m\x1b[2m\\n\x1b[0m",
            ),
            LogComparer(
                "error-small-WA-abs:expected: \x1b[1m0.0000000217640\x1b[0m\x1b[2m\\n\x1b[0m",
            ),
            LogComparer("error-small-WA-abs: \x1b[31mWA\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="error-large-AC-rel",
        inbytes=b"Planck temp\n",
        outbytes=b"141678400000000000000000000000000\n",
        error=1e-12,
        mock_measure=OjExecInfo(
            answer="141678400000000000000000000000000\n",
            elapsed=1.25,
            memory=None,
            returncode=0,
        ),
        expected=make_result(
            name="error-large-AC-rel",
            status=JudgeStatus.AC,
        ),
        expected_log=[
            LogComparer("error-large-AC-rel: start"),
            LogComparer("error-large-AC-rel: \x1b[32mAC\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="error-large-AC-rel-diff",
        inbytes=b"Planck temp\n",
        outbytes=b"141678400000000000000000000000000\n",
        error=1e-12,
        mock_measure=OjExecInfo(
            answer="141678400000021987654321987654321\n",
            elapsed=1.25,
            memory=None,
            returncode=0,
        ),
        expected=make_result(
            name="error-large-AC-rel-diff",
            status=JudgeStatus.AC,
        ),
        expected_log=[
            LogComparer("error-large-AC-rel-diff: start"),
            LogComparer(
                "error-large-AC-rel-diff: \x1b[32mAC\x1b[39m, time: 1.250000 sec"
            ),
        ],
    ),
    SingleCaseParams(
        name="error-large-WA-rel",
        inbytes=b"Planck temp\n",
        outbytes=b"141678400000000000000000000000000\n",
        error=1e-13,
        mock_measure=OjExecInfo(
            answer="141678400000021987654321987654321\n",
            elapsed=1.25,
            memory=None,
            returncode=0,
        ),
        expected=make_result(
            name="error-large-WA-rel",
            status=JudgeStatus.WA,
        ),
        expected_log=[
            LogComparer("error-large-WA-rel: start"),
            LogComparer(
                "error-large-WA-rel:input: "
                "\x1b[1mPlanck\x1b[0m\x1b[2m_\x1b[0m\x1b[1mtemp\x1b[0m\x1b[2m\\n\x1b[0m",
            ),
            LogComparer(
                "error-large-WA-rel:answer: \x1b[1m141678400000021987654321987654321\x1b[0m\x1b[2m\\n\x1b[0m",
            ),
            LogComparer(
                "error-large-WA-rel:expected: \x1b[1m141678400000000000000000000000000\x1b[0m\x1b[2m\\n\x1b[0m",
            ),
            LogComparer("error-large-WA-rel: \x1b[31mWA\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="lines-same",
        inbytes=b"abc\n",
        outbytes=b"ABC\nDEF\nGH\n",
        mock_measure=OjExecInfo(
            answer="ABC\nDEF\nGH\n", elapsed=1.25, memory=None, returncode=0
        ),
        expected=make_result(
            name="lines-same",
            status=JudgeStatus.AC,
        ),
        expected_log=[
            LogComparer("lines-same: start"),
            LogComparer("lines-same: \x1b[32mAC\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="lines-crlf",
        inbytes=b"abc\n",
        outbytes=b"ABC\nDEF\nGH\n",
        mock_measure=OjExecInfo(
            answer="ABC\r\nDEF\r\nGH\r\n", elapsed=1.25, memory=None, returncode=0
        ),
        expected=make_result(
            name="lines-crlf",
            status=JudgeStatus.AC,
        ),
        expected_log=[
            LogComparer("lines-crlf: start"),
            LogComparer("lines-crlf: \x1b[32mAC\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="lines-diff",
        inbytes=b"abc\n",
        outbytes=b"ABC\nDEF\nGH\n",
        mock_measure=OjExecInfo(
            answer="ABC\nDDF\nGH\n", elapsed=1.25, memory=None, returncode=0
        ),
        expected=make_result(
            name="lines-diff",
            status=JudgeStatus.WA,
        ),
        expected_log=[
            LogComparer("lines-diff: start"),
            LogComparer("lines-diff:input: \x1b[1mabc\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer(
                "lines-diff:answer: "
                "\x1b[1mABC\x1b[0m\x1b[2m\\n\x1b[0m\x1b[1mDDF\x1b[0m\x1b[2m\\n\x1b[0m\x1b[1mGH\x1b[0m\x1b[2m\\n\x1b[0m",
            ),
            LogComparer(
                "lines-diff:expected: "
                "\x1b[1mABC\x1b[0m\x1b[2m\\n\x1b[0m\x1b[1mDEF\x1b[0m\x1b[2m\\n\x1b[0m\x1b[1mGH\x1b[0m\x1b[2m\\n\x1b[0m",
            ),
            LogComparer("lines-diff: \x1b[31mWA\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="lines-error-diff-len",
        inbytes=b"abc\n",
        outbytes=b"ABC\nDEF\n3.14159265358979\n",
        error=1e-5,
        mock_measure=OjExecInfo(
            answer="ABC\nDEF\n3.14159265\n", elapsed=1.25, memory=None, returncode=0
        ),
        expected=make_result(
            name="lines-error-diff-len",
            status=JudgeStatus.AC,
        ),
        expected_log=[
            LogComparer("lines-error-diff-len: start"),
            LogComparer("lines-error-diff-len: \x1b[32mAC\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="lines-error-grid",
        inbytes=b"abc\n",
        outbytes=b"ABC CD\nDEF 3.141592653589\n3.14159265358979\n",
        error=1e-5,
        mock_measure=OjExecInfo(
            answer="ABC CD\nDEF 3.14159265\n3.14159265\n",
            elapsed=1.25,
            memory=None,
            returncode=0,
        ),
        expected=make_result(
            name="lines-error-grid",
            status=JudgeStatus.AC,
        ),
        expected_log=[
            LogComparer("lines-error-grid: start"),
            LogComparer("lines-error-grid: \x1b[32mAC\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="lines-grid-diff",
        inbytes=b"abc\n",
        outbytes=b"ABC CD\nDEF 3.141592653589\n3.14159265358979\n",
        error=1e-5,
        mock_measure=OjExecInfo(
            answer="ABC CD\nDEF 3.14159265 3.14\n3.14159265\n",
            elapsed=1.25,
            memory=None,
            returncode=0,
        ),
        expected=make_result(
            name="lines-grid-diff",
            status=JudgeStatus.WA,
        ),
        expected_log=[
            LogComparer("lines-grid-diff: start"),
            LogComparer("lines-grid-diff:input: \x1b[1mabc\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer(
                "lines-grid-diff:answer: "
                "\x1b[1mABC\x1b[0m\x1b[2m_\x1b[0m\x1b[1mCD\x1b[0m\x1b[2m\\n"
                "\x1b[0m\x1b[1mDEF\x1b[0m\x1b[2m_\x1b[0m\x1b[1m3.14159265\x1b[0m\x1b[2m_\x1b[0m\x1b[1m3.14\x1b[0m\x1b[2m\\n"
                "\x1b[0m\x1b[1m3.14159265\x1b[0m\x1b[2m\\n\x1b[0m",
            ),
            LogComparer(
                "lines-grid-diff:expected: "
                "\x1b[1mABC\x1b[0m\x1b[2m_\x1b[0m\x1b[1mCD\x1b[0m\x1b[2m\\n"
                "\x1b[0m\x1b[1mDEF\x1b[0m\x1b[2m_\x1b[0m\x1b[1m3.141592653589\x1b[0m\x1b[2m\\n"
                "\x1b[0m\x1b[1m3.14159265358979\x1b[0m\x1b[2m\\n\x1b[0m",
            ),
            LogComparer("lines-grid-diff: \x1b[31mWA\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="lines-grid-diff-lines",
        inbytes=b"abc\n",
        outbytes=b"ABC CD\nDEF 3.141592653589\n3.14159265358979\n",
        error=1e-5,
        mock_measure=OjExecInfo(
            answer="ABC CD\nDEF 3.14159265 3.14\n3.14159265\nno\n",
            elapsed=1.25,
            memory=None,
            returncode=0,
        ),
        expected=make_result(
            name="lines-grid-diff-lines",
            status=JudgeStatus.WA,
        ),
        expected_log=[
            LogComparer("lines-grid-diff-lines: start"),
            LogComparer(
                "lines-grid-diff-lines:input: \x1b[1mabc\x1b[0m\x1b[2m\\n\x1b[0m"
            ),
            LogComparer(
                "lines-grid-diff-lines:answer: "
                "\x1b[1mABC\x1b[0m\x1b[2m_\x1b[0m\x1b[1mCD\x1b[0m\x1b[2m\\n"
                "\x1b[0m\x1b[1mDEF\x1b[0m\x1b[2m_\x1b[0m\x1b[1m3.14159265\x1b[0m\x1b[2m_\x1b[0m\x1b[1m3.14\x1b[0m\x1b[2m\\n"
                "\x1b[0m\x1b[1m3.14159265\x1b[0m\x1b[2m\\n\x1b[0m\x1b[1mno\x1b[0m\x1b[2m\\n\x1b[0m",
            ),
            LogComparer(
                "lines-grid-diff-lines:expected: "
                "\x1b[1mABC\x1b[0m\x1b[2m_\x1b[0m\x1b[1mCD\x1b[0m\x1b[2m\\n"
                "\x1b[0m\x1b[1mDEF\x1b[0m\x1b[2m_\x1b[0m\x1b[1m3.141592653589\x1b[0m\x1b[2m\\n"
                "\x1b[0m\x1b[1m3.14159265358979\x1b[0m\x1b[2m\\n\x1b[0m",
            ),
            LogComparer(
                "lines-grid-diff-lines: \x1b[31mWA\x1b[39m, time: 1.250000 sec"
            ),
        ],
    ),
    SingleCaseParams(
        name="error-str-same",
        inbytes=b"abc\n",
        outbytes=b"ABC\n",
        error=1e-3,
        mock_measure=OjExecInfo(
            answer="ABC\n", elapsed=1.25, memory=None, returncode=0
        ),
        expected=make_result(
            name="error-str-same",
            status=JudgeStatus.AC,
        ),
        expected_log=[
            LogComparer("error-str-same: start"),
            LogComparer("error-str-same: \x1b[32mAC\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="error-str-WA",
        inbytes=b"abc\n",
        outbytes=b"DEF\n",
        error=1e-3,
        mock_measure=OjExecInfo(
            answer="ABC\n", elapsed=1.25, memory=None, returncode=0
        ),
        expected=make_result(
            name="error-str-WA",
            status=JudgeStatus.WA,
        ),
        expected_log=[
            LogComparer("error-str-WA: start"),
            LogComparer("error-str-WA:input: \x1b[1mabc\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer("error-str-WA:answer: \x1b[1mABC\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer("error-str-WA:expected: \x1b[1mDEF\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer("error-str-WA: \x1b[31mWA\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="TLE",
        inbytes=b"abc\n",
        outbytes=b"ABC\n",
        mock_measure=OjExecInfo(
            answer="ABC\n", elapsed=1.25, memory=None, returncode=None
        ),
        expected=make_result(
            name="TLE",
            exitcode=None,
            status=JudgeStatus.TLE,
        ),
        expected_log=[
            LogComparer("TLE: start"),
            LogComparer("TLE:input: \x1b[1mabc\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer("TLE:expected: \x1b[1mABC\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer("TLE: \x1b[31mTLE\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="RE",
        inbytes=b"abc\n",
        outbytes=b"ABC\n",
        mock_measure=OjExecInfo(
            answer="ABC\n", elapsed=1.25, memory=None, returncode=1
        ),
        expected=make_result(
            name="RE",
            exitcode=1,
            status=JudgeStatus.RE,
        ),
        expected_log=[
            LogComparer("RE: start"),
            LogComparer("RE:input: \x1b[1mabc\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer("RE:expected: \x1b[1mABC\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer("RE: \x1b[31mRE\x1b[39m, time: 1.250000 sec, return code: 1"),
        ],
    ),
    SingleCaseParams(
        name="MLE-NotMeasure",
        inbytes=b"abc\n",
        outbytes=b"ABC\n",
        mle=128,
        mock_measure=OjExecInfo(
            answer="ABC\n", elapsed=1.25, memory=None, returncode=0
        ),
        expected=make_result(
            name="MLE-NotMeasure",
            status=JudgeStatus.AC,
        ),
        expected_log=[
            LogComparer("MLE-NotMeasure: start"),
            LogComparer("MLE-NotMeasure: \x1b[32mAC\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="MLE-Safe",
        inbytes=b"abc\n",
        outbytes=b"ABC\n",
        mle=128,
        mock_measure=OjExecInfo(answer="ABC\n", elapsed=1.25, memory=128, returncode=0),
        expected=make_result(
            name="MLE-Safe",
            memory=128,
            status=JudgeStatus.AC,
        ),
        expected_log=[
            LogComparer("MLE-Safe: start"),
            LogComparer(
                "MLE-Safe: \x1b[32mAC\x1b[39m, time: 1.250000 sec, memory: 128.000000 MB"
            ),
        ],
    ),
    SingleCaseParams(
        name="MLE",
        inbytes=b"abc\n",
        outbytes=b"ABC\n",
        mle=128,
        mock_measure=OjExecInfo(
            answer="ABC\n", elapsed=1.25, memory=128.1, returncode=1
        ),
        expected=make_result(
            name="MLE",
            exitcode=1,
            memory=128.1,
            status=JudgeStatus.MLE,
        ),
        expected_log=[
            LogComparer("MLE: start"),
            LogComparer("MLE:input: \x1b[1mabc\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer("MLE:answer: \x1b[1mABC\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer("MLE:expected: \x1b[1mABC\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer(
                "MLE: \x1b[31mMLE\x1b[39m,"
                " time: 1.250000 sec, memory: 128.100000 MB, return code: 1"
            ),
        ],
    ),
    SingleCaseParams(
        name="long-lines",
        inbytes=b"abc\n",
        outbytes=b"ABC\n",
        mock_measure=OjExecInfo(
            answer="""ea226088-3cc7-4d33-985c-00004dfcdccb
6f791930-4b08-4618-a110-32be65332f08
87f28765-03bb-4aa3-ad2c-5e781aa60ca0
2c006877-aeae-4b24-88f1-29351ac40ad7
73380cec-9775-4b5d-9f86-b0bba61f2608
""",
            elapsed=1.25,
            memory=None,
            returncode=0,
        ),
        expected=make_result(
            name="long-lines",
            status=JudgeStatus.WA,
        ),
        expected_log=[
            LogComparer("long-lines: start"),
            LogComparer("long-lines:input: \x1b[1mabc\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer(
                "long-lines:answer: "
                "\x1b[1mea226088-3cc7-4d33-9\x1b[0m\x1b[2m... (145 chars) "
                "...\x1b[0m\x1b[1md-9f86-b0bba61f2608\x1b[0m\x1b[2m\\n\x1b[0m",
            ),
            LogComparer("long-lines:expected: \x1b[1mABC\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer("long-lines: \x1b[31mWA\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="long-text",
        inbytes=b"abc\r\n",
        outbytes=b"ABC\n",
        mock_measure=OjExecInfo(
            answer="ea226088-3cc7-4d33-985c-00004dfcdccb6f791930-4b08-4618-a110-32be65332f08"
            "87f28765-03bb-4aa3-ad2c-5e781aa60ca09b063b0f-7b48-4a1d-a49f-4e8524ace9174"
            "2e6d61b-9656-4cb6-be7a-1a5d80224390961bed54-a32d-47c7-bb82-ae4591ed8ccd\r\n",
            elapsed=1.25,
            memory=None,
            returncode=0,
        ),
        expected=make_result(
            name="long-text",
            status=JudgeStatus.WA,
        ),
        expected_log=[
            LogComparer("long-text: start"),
            LogComparer(
                "long-text:input: \x1b[1mabc\x1b[0m\x1b[2m\\n\x1b[0m",
            ),
            LogComparer(
                "long-text:answer: "
                "\x1b[1mea226088-3cc7-4d33-9\x1b[0m\x1b[2m... (178 chars) ...\x1b[0m"
                "\x1b[1m-bb82-ae4591ed8ccd\x1b[0m\x1b[2m\\r\\n\x1b[0m",
            ),
            LogComparer("long-text:expected: \x1b[1mABC\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer("long-text: \x1b[31mWA\x1b[39m, time: 1.250000 sec"),
        ],
    ),
    SingleCaseParams(
        name="long-lines-break",
        inbytes=b"abc\n",
        outbytes=b"ABC\n",
        mock_measure=OjExecInfo(
            answer="""ea226088-3cc7-4d33-\n985c-00004dfcdccb
6f791930-4b08-4618-a110-32be65332f08
87f28765-03bb-4aa3-ad2c-5e781aa60ca0
2c006877-aeae-4b24-88f1-29351ac40ad7
73380cec-9775-4b5d\n-9f86-b0bba61f2608
""",
            elapsed=1.25,
            memory=None,
            returncode=0,
        ),
        expected=make_result(
            name="long-lines-break",
            status=JudgeStatus.WA,
        ),
        expected_log=[
            LogComparer("long-lines-break: start"),
            LogComparer("long-lines-break:input: \x1b[1mabc\x1b[0m\x1b[2m\\n\x1b[0m"),
            LogComparer(
                "long-lines-break:answer: "
                "\x1b[1mea226088-3cc7-4d33-\x1b[0m\x1b[2m\\n\x1b[0m\x1b[2m... (147 chars) "
                "...\x1b[0m\x1b[2m\\n\x1b[0m\x1b[1m-9f86-b0bba61f2608\x1b[0m\x1b[2m\\n\x1b[0m",
            ),
            LogComparer(
                "long-lines-break:expected: \x1b[1mABC\x1b[0m\x1b[2m\\n\x1b[0m"
            ),
            LogComparer("long-lines-break: \x1b[31mWA\x1b[39m, time: 1.250000 sec"),
        ],
    ),
]


@pytest.mark.usefixtures("mock_generate_test_cases")
@pytest.mark.parametrize(
    SingleCaseParams._fields,
    test_single_case_params,
    ids=[f"{i}:{t.name}" for i, t in enumerate(test_single_case_params)],
    indirect=["mock_measure", "mock_judge"],
)
def test_single_case(
    name: str,
    inbytes: bytes,
    outbytes: bytes,
    error: float | None,
    mle: float | None,
    expected: OjTestcaseResult,
    expected_log: list[LogComparer],
    caplog: pytest.LogCaptureFixture,
    mock_judge: Problem,
    mock_measure: OjExecInfo,
    testtemp: pathlib.Path,
):
    caplog.set_level(logging.NOTSET)
    input_path = testtemp / "infile"
    input_path.write_bytes(inbytes)

    output_path = testtemp / "outfile"
    output_path.write_bytes(outbytes)

    result = single_case(
        name,
        test_input_path=input_path,
        test_output_path=output_path,
        args=OjTestArguments(
            command="ls ~",
            problem=mock_judge,
            error=error,
            mle=mle,
            tle=None,
        ),
    )

    expected.answer = mock_measure.answer or ""
    expected.input = input_path
    expected.expected = output_path
    assert result == expected
    assert caplog.records == expected_log


@pytest.mark.parametrize("checker", [None, pathlib.Path("checker")])
@pytest.mark.parametrize(
    ("returncode", "memory", "expected"),
    [
        (1, 128, JudgeStatus.RE),
        (0, 129, JudgeStatus.MLE),
        (1, 129, JudgeStatus.MLE),
    ],
)
def test_single_case_skips_judging_failed_solution(
    mocker: MockerFixture,
    tmp_path: pathlib.Path,
    checker: pathlib.Path | None,
    returncode: int,
    memory: float,
    expected: JudgeStatus,
):
    case = tmp_path / "case"
    case.touch()
    problem = mocker.Mock(spec=SystemTestCaseProvider, checker=checker)
    mocker.patch(
        f"{OJ_TEST_MODULE}.measure_command",
        return_value=OjExecInfo(
            answer="", elapsed=1, memory=memory, returncode=returncode
        ),
    )
    judge = mocker.patch(f"{OJ_TEST_MODULE}.special_judge")
    compare = mocker.patch(f"{OJ_TEST_MODULE}.compare_answer")

    result = single_case(
        "case",
        case,
        case,
        args=OjTestArguments(
            command="solution", problem=problem, error=None, mle=128, tle=None
        ),
    )

    assert result.status == expected
    judge.assert_not_called()
    compare.assert_not_called()


@pytest.mark.parametrize("actual", ["1", "1 "])
def test_deadline_during_strict_comparison(mocker: MockerFixture, actual: str):
    clock = mocker.patch(f"{OJ_TEST_MODULE}.time")
    clock.perf_counter.side_effect = [0.0, 1.0]
    diagnostic = mocker.patch(f"{OJ_TEST_MODULE}._checked_pairs")
    with pytest.raises(VerificationTimeoutError):
        compare_answer(actual, "1", error=None, deadline=1.0)
    diagnostic.assert_not_called()


@pytest.mark.parametrize("interrupted", [True, False])
def test_strict_wa_survives_deadline_during_whitespace_check(
    mocker: MockerFixture,
    tmp_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
    interrupted: bool,
):
    case = tmp_path / "case"
    case.write_text("1")
    clock = mocker.patch(f"{OJ_TEST_MODULE}.time")
    clock.perf_counter.return_value = 0.0
    mocker.patch(
        f"{OJ_TEST_MODULE}.measure_command", return_value=OjExecInfo("1 ", 0.0, None, 0)
    )

    def pairs(*args: object) -> list[tuple[str, str]]:
        clock.perf_counter.return_value = 1.0
        if interrupted:
            raise VerificationTimeoutError
        return [("1", "1")]

    diagnostic = mocker.patch(f"{OJ_TEST_MODULE}._checked_pairs", side_effect=pairs)
    args = OjTestArguments(
        command="solution",
        problem=MockCasesProblem([]),
        error=None,
        mle=None,
        tle=None,
        deadline=1.0,
    )
    assert single_case("case", case, case, args=args).status == JudgeStatus.WA
    diagnostic.assert_called_once()
    assert "spaces and newlines" not in caplog.text


@pytest.mark.parametrize(
    ("count", "matches"),
    [
        pytest.param(10_000, True, id="during-comparison"),
        pytest.param(1, True, id="before-ac"),
        pytest.param(1, False, id="before-wa"),
    ],
)
def test_last_case_deadline_during_numeric_comparison(
    mocker: MockerFixture, tmp_path: pathlib.Path, count: int, matches: bool
):
    mocker.patch(f"{OJ_TEST_MODULE}.gnu_time_message")
    case = tmp_path / "case"
    case.write_text("1 " * count)
    problem = MockCasesProblem([SystemTestCaseFile("last", case, case)])
    clock = mocker.patch(f"{OJ_TEST_MODULE}.time")
    clock.perf_counter.return_value = 0.0
    mocker.patch(
        f"{OJ_TEST_MODULE}.measure_command",
        return_value=OjExecInfo("1.0 " * count, 0.0, None, 0),
    )

    def compare(actual: str, expected: str, *, error: float) -> bool:
        clock.perf_counter.return_value = 2.0
        return matches

    comparisons = mocker.patch(
        f"{OJ_TEST_MODULE}._equal_or_closed_float", side_effect=compare
    )
    with pytest.raises(VerificationTimeoutError):
        oj.test(
            problem=problem,
            command="solution",
            env=None,
            tle=None,
            mle=None,
            error=1e-6,
            deadline=1.0,
        )
    assert comparisons.called
    if count > 1:
        assert comparisons.call_count < count


def test_deadline_while_reading_expected_output(
    mocker: MockerFixture, tmp_path: pathlib.Path
):
    case = tmp_path / "case"
    case.touch()
    clock = mocker.patch(f"{OJ_TEST_MODULE}.time")
    clock.perf_counter.return_value = 0.0
    mocker.patch(
        f"{OJ_TEST_MODULE}.measure_command", return_value=OjExecInfo("", 0.0, None, 0)
    )

    def read(size: int) -> str:
        assert clock.perf_counter.return_value < 1.0
        clock.perf_counter.return_value = 2.0
        return "x" * size

    output = mocker.MagicMock(spec=pathlib.Path)
    stream = output.open.return_value.__enter__.return_value
    stream.read.side_effect = read
    compare = mocker.patch(f"{OJ_TEST_MODULE}.compare_answer")
    args = OjTestArguments(
        command="solution",
        problem=MockCasesProblem([]),
        error=None,
        mle=None,
        tle=None,
        deadline=1.0,
    )
    with pytest.raises(VerificationTimeoutError):
        single_case("last", case, output, args=args)
    stream.read.assert_called_once()
    compare.assert_not_called()


@pytest.mark.parametrize("operation", ["open-input", "open-output", "read", "decode"])
@pytest.mark.parametrize("expired", [False, True], ids=["in-time", "expired"])
def test_case_file_failure(
    mocker: MockerFixture, tmp_path: pathlib.Path, operation: str, expired: bool
):
    case = tmp_path / "case"
    case.touch()
    clock = mocker.patch(f"{OJ_TEST_MODULE}.time")
    clock.perf_counter.return_value = 0.0
    mocker.patch(f"{OJ_TEST_MODULE}.gnu_time_message")
    mocker.patch(
        f"{OJ_TEST_MODULE}.measure_command", return_value=OjExecInfo("x", 0.0, None, 0)
    )
    error = (
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        if operation == "decode"
        else OSError()
    )

    def fail(*args: object) -> None:
        if expired:
            clock.perf_counter.return_value = 1.0
        raise error

    failing_path = mocker.MagicMock(spec=pathlib.Path)
    if operation in ("open-input", "open-output"):
        failing_path.open.side_effect = fail
    else:
        failing_path.open.return_value.__enter__.return_value.read.side_effect = fail
    input_path, output_path = (
        (failing_path, case) if operation == "open-input" else (case, failing_path)
    )
    cases = [SystemTestCaseFile("last", input_path, output_path)]

    def run():
        return oj.test(
            problem=MockCasesProblem(cases),
            command="solution",
            env=None,
            tle=None,
            mle=None,
            error=None,
            deadline=1.0,
        )

    with pytest.raises(VerificationTimeoutError if expired else type(error)) as exc:
        run()
    if not expired:
        assert exc.value is error
    else:
        clock.perf_counter.return_value = 0.0
        cases.insert(0, SystemTestCaseFile("first", case, case))
        result = run()
        assert result.status == ResultStatus.FAILURE
        assert result.testcases is not None
        assert [(case.name, case.status) for case in result.testcases] == [
            ("first", JudgeStatus.WA)
        ]


def test_single_case_error(
    mocker: MockerFixture,
    mock_judge: Problem,
    caplog: pytest.LogCaptureFixture,
    testtemp: pathlib.Path,
    subtests: pytest.Subtests,
):
    caplog.set_level(logging.NOTSET)
    input_path = testtemp / "infile"
    input_path.write_bytes(b"ABC")

    output_path = testtemp / "outfile"
    output_path.write_bytes(b"abc")

    expected = OjTestcaseResult(
        name="error",
        input=input_path,
        answer="",
        expected=output_path,
        status=JudgeStatus.RE,
        elapsed=0,
        exitcode=255,
    )

    mocker.patch("competitive_verifier.oj.gnu.time_command", return_value="time")
    for cmd in ["", ":no_exists:"]:
        with subtests.test(msg=cmd or "<empty>"):
            caplog.clear()
            assert (
                single_case(
                    "error",
                    test_input_path=input_path,
                    test_output_path=output_path,
                    args=OjTestArguments(
                        command=cmd,
                        problem=mock_judge,
                        error=None,
                        mle=None,
                        tle=None,
                    ),
                )
                == expected
            )
            assert caplog.records == [
                LogComparer("error: start"),
                LogComparer(
                    "Failed to run: OjTestArguments(command='" + cmd + "', "
                    "problem=AOJProblem.from_url('http://judge.u-aizu.ac.jp/onlinejudge/description.jsp?id=1'), "
                    "tle=None, mle=None, error=None, env=None, deadline=inf)",
                    level=logging.ERROR,
                    github=GitHubMessageParams(),
                ),
            ]
        with subtests.test(msg="Exception"):
            caplog.clear()
            mocker.patch(f"{OJ_TEST_MODULE}._run_timed_command", side_effect=Exception)
            assert (
                single_case(
                    "error",
                    test_input_path=input_path,
                    test_output_path=output_path,
                    args=OjTestArguments(
                        command="git",
                        problem=mock_judge,
                        error=None,
                        mle=None,
                        tle=None,
                    ),
                )
                == expected
            )
            assert caplog.records[0] == LogComparer("error: start")
            assert caplog.records[2] == LogComparer(
                "Failed to run: OjTestArguments(command='git', "
                "problem=AOJProblem.from_url('http://judge.u-aizu.ac.jp/onlinejudge/description.jsp?id=1'), "
                "tle=None, mle=None, error=None, env=None, deadline=inf)",
                level=logging.ERROR,
                github=GitHubMessageParams(),
            )

            assert caplog.records[1].msg.endswith("is not executable.")


class GnuTimeMessageParam(NamedTuple):
    has_gnu_time: bool
    system: str
    mle: float | None
    expected: list[LogComparer]


test_gnu_time_message_params: list[GnuTimeMessageParam] = [
    GnuTimeMessageParam(True, "Darwin", 5.5, []),
    GnuTimeMessageParam(True, "Darwin", None, []),
    GnuTimeMessageParam(True, "Windows", 2, []),
    GnuTimeMessageParam(True, "Windows", None, []),
    GnuTimeMessageParam(
        False,
        "Darwin",
        5.5,
        [
            LogComparer(
                "[HINT]: You can install GNU time with: $ brew install gnu-time",
                logging.INFO,
                github=GitHubMessageParams(),
            ),
            LogComparer(
                "--mle is used but GNU time does not exist",
                logging.WARNING,
                github=GitHubMessageParams(),
            ),
        ],
    ),
    GnuTimeMessageParam(
        False,
        "Darwin",
        None,
        [
            LogComparer(
                "[HINT]: You can install GNU time with: $ brew install gnu-time",
                logging.INFO,
                github=GitHubMessageParams(),
            ),
        ],
    ),
    GnuTimeMessageParam(
        False,
        "Windows",
        2,
        [
            LogComparer(
                "--mle is used but GNU time does not exist",
                logging.WARNING,
                github=GitHubMessageParams(),
            ),
        ],
    ),
    GnuTimeMessageParam(
        False,
        "Windows",
        None,
        [],
    ),
]


@pytest.mark.parametrize(GnuTimeMessageParam._fields, test_gnu_time_message_params)
def test_gnu_time_message(
    has_gnu_time: bool,
    system: str,
    mle: float | None,
    expected: list[LogComparer],
    mock_judge: Problem,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(0)
    mocker.patch(
        "competitive_verifier.oj.gnu.time_command",
        return_value="time" if has_gnu_time else None,
    )
    mocker.patch("platform.system", return_value=system)

    gnu_time_message(
        OjTestArguments("dummy", problem=mock_judge, tle=None, mle=mle, error=None)
    )
    assert caplog.records == expected


def test_timeout(
    mocker: MockerFixture,
    mock_judge: Problem,
    mock_perf_counter: MockType,
):
    mocker.patch(f"{OJ_TEST_MODULE}.gnu_time_message")
    single_case_mock = mocker.patch(
        "competitive_verifier.oj.oj_test.single_case",
        return_value=make_result(
            name="default",
            elapsed=1.25,
            memory=None,
            status=JudgeStatus.AC,
        ),
    )
    mocker.patch.object(
        mock_judge,
        "iter_system_cases",
        return_value=[
            SystemTestCaseFile(
                name=str(i),
                input_path=pathlib.Path(str(i)),
                output_path=pathlib.Path(str(i)),
            )
            for i in range(100)
        ],
    )

    with pytest.raises(VerificationTimeoutError):
        oj.test(
            problem=mock_judge,
            command="dummy",
            env=None,
            tle=None,
            mle=None,
            error=None,
            deadline=2.99,
        )

    assert single_case_mock.call_count == 3


class TestMeasureCommand:
    @pytest.fixture
    def mock_run(self, mocker: MockerFixture):
        def which(cmd: str) -> str | None:
            return cmd if cmd == "dummy_command" else None

        mocker.patch("shutil.which", side_effect=which)
        return mocker.patch(
            f"{OJ_TEST_MODULE}._run_timed_command", return_value=("", 0, 1.0)
        )

    @pytest.fixture(
        params=[
            OjExecInfo(answer="ABC\n", elapsed=1.0, memory=None, returncode=0),
            OjExecInfo(answer="ABC\n", elapsed=1.0, memory=None, returncode=1),
            OjExecInfo(answer=None, elapsed=1.0, memory=None, returncode=None),
        ],
        ids=["success", "error", "timeout"],
    )
    def expected(
        self, request: pytest.FixtureRequest, mock_run: MockType
    ) -> OjExecInfo:
        result = request.param
        assert isinstance(result, OjExecInfo)
        mock_run.return_value = (result.answer, result.returncode, result.elapsed)
        return result

    @pytest.mark.parametrize("gnu_time", [False, True], ids=["disabled", "unavailable"])
    def test_result_without_gnu_time(
        self,
        mocker: MockerFixture,
        mock_run: MockType,
        expected: OjExecInfo,
        gnu_time: bool,
    ):
        time_command = mocker.patch(
            "competitive_verifier.oj.gnu.time_command", return_value=None
        )
        assert measure_command("dummy_command", gnu_time=gnu_time) == expected
        assert mock_run.call_args.args == (["dummy_command"],)
        assert time_command.called == gnu_time

    @pytest.mark.skipif(
        sys.platform == "win32", reason="GNU time is disabled on Windows"
    )
    def test_result_with_gnu_time(
        self,
        mocker: MockerFixture,
        mock_run: MockType,
        expected: OjExecInfo,
        testtemp: pathlib.Path,
    ):
        mocker.patch(
            "competitive_verifier.oj.gnu.time_command", return_value="dummy_time"
        )
        mocker.patch(
            "competitive_verifier.oj.gnu._GnuTimeRunnerImpl.get_memory",
            return_value=22.5,
        )
        assert measure_command("dummy_command", gnu_time=True) == replace(
            expected, memory=22.5
        )
        assert mock_run.call_args.args == (
            [
                "dummy_time",
                "-f",
                "%M",
                "-o",
                str(testtemp / "1" / "gnu_time_report.txt"),
                "--",
                "dummy_command",
            ],
        )

    def test_command_io_and_returncode(self, tmp_path: pathlib.Path):
        input_path = tmp_path / "input.txt"
        input_path.write_bytes(b"hello\n")
        program = (
            "import os, sys\n"
            "line = os.environ['CV_TEST_PREFIX'] + sys.stdin.readline().strip()\n"
            "sys.stdout.buffer.write((line + '\\r\\nsecond\\rthird\\n').encode('utf-8'))\n"
            "sys.exit(17)"
        )
        with input_path.open("rb") as stdin:
            measured = measure_command(
                [sys.executable, "-c", program],
                stdin=stdin,
                env={"CV_TEST_PREFIX": "input: "},
                timeout=10,
            )
        assert (measured.answer, measured.returncode) == (
            "input: hello\nsecond\nthird\n",
            17,
        )

    @pytest.mark.parametrize(
        ("returncode", "deadline", "error"),
        [
            pytest.param(0, 1.0, VerificationTimeoutError, id="expired"),
            pytest.param(0, 2.0, CaseExecutionError, id="in-time"),
            pytest.param(17, 1.0, CaseExecutionError, id="failed-process"),
        ],
    )
    def test_invalid_utf8_at_deadline(
        self,
        mocker: MockerFixture,
        returncode: int,
        deadline: float,
        error: type[Exception],
    ):
        clock = mocker.patch(f"{OJ_TEST_MODULE}.time")
        clock.perf_counter.return_value = 0.0
        mocker.patch(
            f"{OJ_TEST_MODULE}.run_process",
            return_value=ProcessResult(returncode, 0.1, stdout=b"\xff"),
        )

        def decode(data: bytes, encoding: str) -> str:
            clock.perf_counter.return_value = 1.0
            return data.decode(encoding)

        decoder = mocker.patch(f"{OJ_TEST_MODULE}.decode_output", side_effect=decode)
        with pytest.raises(error):
            measure_command([sys.executable], deadline=deadline)
        decoder.assert_called_once_with(b"\xff", "utf-8")

    @pytest.mark.skipif(os.name != "posix", reason="requires POSIX signal exit codes")
    def test_signal_returncode(self):
        program = "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"
        measured = measure_command([sys.executable, "-c", program], timeout=10)
        assert (measured.answer, measured.returncode) == ("", -signal.SIGTERM)

    def test_posix_output_after_delayed_cleanup(self, mocker: MockerFixture):
        if sys.platform == "win32":
            pytest.skip("requires POSIX pipes")

        def wait_for_exit(proc: subprocess.Popen[bytes]) -> subprocess.Popen[bytes]:
            proc.wait(timeout=5)
            return proc

        # Both pipes still contain the entire output when cleanup starts.
        mocker.patch.object(subprocess.Popen, "__enter__", wait_for_exit)
        clock = mocker.patch.object(_posix_run, "time")
        clock.perf_counter.side_effect = count(step=0.1)
        program = "import os; os.write(1, b'out'); os.write(2, b'err')"
        result = _posix_run.run(
            [sys.executable, "-c", program],
            env=None,
            stdin=None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=None,
            deadline=float("inf"),
            cwd=None,
            begin=0,
        )
        assert (result.returncode, result.stdout, result.stderr) == (0, b"out", b"err")

    def test_failed_exec(self, tmp_path: pathlib.Path):
        with pytest.raises(FileNotFoundError):
            run_command([str(tmp_path / "missing")], env=None, stdin=None, timeout=10)

    @pytest.mark.parametrize(
        ("deadline", "error"),
        [
            pytest.param(0, VerificationTimeoutError, id="before-lookup"),
            pytest.param(1, VerificationTimeoutError, id="during-lookup"),
            pytest.param(2, CaseExecutionError, id="missing-in-time"),
        ],
    )
    def test_failed_executable_lookup(
        self, mocker: MockerFixture, deadline: float, error: type[Exception]
    ):
        clock = mocker.patch(f"{OJ_TEST_MODULE}.time")
        clock.perf_counter.return_value = 0

        def missing(command: str) -> None:
            clock.perf_counter.return_value = 1

        lookup = mocker.patch("shutil.which", side_effect=missing)
        with pytest.raises(error):
            measure_command("missing", deadline=deadline)
        assert lookup.called == (deadline > 0)

    def test_linux_fallback_only_before_launch(
        self,
        tmp_path: pathlib.Path,
        mocker: MockerFixture,
        caplog: pytest.LogCaptureFixture,
    ):
        if sys.platform != "linux":
            pytest.skip("requires the Linux supervisor")
        unavailable = _linux_run.SubreaperUnavailableError(
            "subreaper is unavailable for this test"
        )
        supervise = mocker.patch.object(_linux_run, "run", side_effect=unavailable)
        launches = tmp_path / "launches"
        program = (
            "import os, sys\n"
            "with open(sys.argv[1], 'a') as log: log.write('ran\\n')\n"
            "print(os.getsid(0) == os.getpid())"
        )
        command = [sys.executable, "-c", program, str(launches)]
        assert run_command(command, env=None, stdin=None, timeout=10) == ("True\n", 0)
        assert any(
            record.levelno == logging.WARNING
            and str(unavailable) in record.getMessage()
            for record in caplog.records
        )

        supervise.side_effect = RuntimeError("lost supervisor result")
        with pytest.raises(RuntimeError, match="lost supervisor result"):
            run_command(command, env=None, stdin=None, timeout=10)
        assert launches.read_text(encoding="ascii").splitlines() == ["ran"]

    @pytest.mark.skipif(sys.platform != "linux", reason="requires the Linux supervisor")
    def test_timeout_discards_incomplete_utf8(self, tmp_path: pathlib.Path):
        started = tmp_path / "started"
        program = (
            "import os, pathlib, sys, time\n"
            "os.write(1, b'\\xe3')\n"
            "pathlib.Path(sys.argv[1]).touch()\n"
            "time.sleep(30)"
        )
        assert run_command(
            [sys.executable, "-c", program, str(started)],
            env=None,
            stdin=None,
            timeout=1,
        ) == (None, None)
        assert started.exists()

    @pytest.mark.parametrize(
        "new_session",
        [
            False,
            pytest.param(
                True,
                marks=pytest.mark.skipif(
                    sys.platform != "linux", reason="requires Linux descendant tracking"
                ),
            ),
        ],
        ids=["same-session", "new-session"],
    )
    @pytest.mark.parametrize(
        ("wait_for_child", "gnu_time", "inherit_stdout"),
        [
            pytest.param(True, True, True, id="timeout-without-gnu-time"),
            pytest.param(False, False, False, id="normal-exit-with-gnu-time-disabled"),
            pytest.param(
                False,
                False,
                True,
                id="normal-exit-with-stdout-open",
                marks=pytest.mark.skipif(
                    sys.platform != "linux", reason="requires Linux descendant tracking"
                ),
            ),
        ],
    )
    def test_terminates_descendants(
        self,
        wait_for_child: bool,
        gnu_time: bool,
        new_session: bool,
        inherit_stdout: bool,
        mocker: MockerFixture,
    ):
        mocker.patch("competitive_verifier.oj.gnu.time_command", return_value=None)
        descendant = (
            "import socket, sys\n"
            "with socket.create_connection(('127.0.0.1', int(sys.argv[1]))) as peer:\n"
            "    peer.recv(1)\n"
            "    print('ready', file=sys.stderr, flush=True)\n"
            "    peer.recv(1)\n"
        )
        # In the normal-exit cases, stderr signals readiness independently of
        # whether the background process keeps the measured stdout pipe open.
        foreground = (
            "import subprocess, sys\n"
            "command = [sys.executable, '-c', sys.argv[1], sys.argv[2]]\n"
            f"new_session = {new_session!r}\n"
            f"stdout = None if {inherit_stdout!r} else subprocess.DEVNULL\n"
            + (
                "subprocess.run(command, start_new_session=new_session, check=True)"
                if wait_for_child
                else "p = subprocess.Popen(command, start_new_session=new_session, stdout=stdout, stderr=subprocess.PIPE)\n"
                "print(p.stderr.readline().decode().strip())"
            )
        )

        with (
            socket.create_server(("127.0.0.1", 0)) as server,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            server.settimeout(10)
            port = str(server.getsockname()[1])
            result = pool.submit(
                measure_command,
                [sys.executable, "-c", foreground, descendant, port],
                timeout=3 if wait_for_child else 10,
                gnu_time=gnu_time,
            )
            peer, _ = server.accept()
            with peer:
                peer.sendall(b"!")
                measured = result.result(timeout=10)
                assert (measured.answer, measured.returncode) == (
                    (None, None) if wait_for_child else ("ready\n", 0)
                )
                # A surviving descendant would keep waiting on this connection.
                peer.settimeout(2)
                with suppress(ConnectionResetError):
                    assert peer.recv(1) == b""

    @pytest.mark.skipif(
        sys.platform != "linux", reason="requires Linux descendant tracking"
    )
    def test_parallel_commands_clean_up_independently(self):
        waiting = (
            "import socket, sys\n"
            "with socket.create_connection(('127.0.0.1', int(sys.argv[1]))) as peer:\n"
            "    print(peer.recv(1).decode())\n"
        )
        with (
            socket.create_server(("127.0.0.1", 0)) as server,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            server.settimeout(10)
            port = str(server.getsockname()[1])
            first = pool.submit(
                measure_command, [sys.executable, "-c", waiting, port], timeout=10
            )
            peer, _ = server.accept()
            with peer:
                second = measure_command([sys.executable, "-c", "pass"], timeout=5)
                assert second.returncode == 0
                peer.sendall(b"!")
                measured = first.result(timeout=10)
                assert (measured.answer, measured.returncode) == ("!\n", 0)

    @pytest.mark.parametrize(
        ("cmd", "expected"),
        [
            ("dummy_command -- -a", ["dummy_command", "--", "-a"]),
            (["dummy_command", "--", "-a"], ["dummy_command", "--", "-a"]),
        ],
    )
    def test_command(
        self,
        cmd: str | list[str],
        expected: list[str],
        mock_run: MockType,
    ):
        measure_command(cmd, gnu_time=False)
        assert mock_run.call_args.args == (expected,)

    @pytest.mark.parametrize(
        ("env", "expected_env"),
        [
            (
                None,
                None,
            ),
            (
                {},
                {"FOO": "1", "BAR": "2"},
            ),
            (
                {"BAZ": "3"},
                {"FOO": "1", "BAR": "2", "BAZ": "3"},
            ),
            (
                {"BAZ": "3", "BAR": "4"},
                {"FOO": "1", "BAR": "4", "BAZ": "3"},
            ),
        ],
    )
    def test_env(
        self,
        env: dict[str, str] | None,
        expected_env: dict[str, str],
        mocker: MockerFixture,
        mock_run: MockType,
    ):
        mocker.patch.dict(os.environ, {"FOO": "1", "BAR": "2"}, clear=True)
        measure_command("dummy_command -- a", env=env, gnu_time=False)

        mock_run.assert_called_once()
        assert mock_run.call_args.kwargs["env"] == expected_env


test_oj_test_params: dict[str, tuple[dict[str, Any], OjTestArguments]] = {
    "default": (
        {
            "problem": LibraryCheckerProblem(problem_id="example"),
            "command": "ls .",
            "tle": 2,
            "error": None,
            "mle": 128,
            "env": None,
        },
        OjTestArguments(
            command="ls .",
            tle=2,
            mle=128,
            error=None,
            problem=LibraryCheckerProblem(problem_id="example"),
        ),
    ),
    "with_env": (
        {
            "problem": YukicoderProblem(problem_no=10),
            "command": ["ls", "."],
            "tle": 30,
            "error": None,
            "mle": 256,
            "env": {"TOKEN": "Dummy"},
        },
        OjTestArguments(
            command=["ls", "."],
            tle=30,
            mle=256,
            error=None,
            problem=YukicoderProblem(problem_no=10),
            env={"TOKEN": "Dummy"},
        ),
    ),
}


@pytest.mark.parametrize(
    ("args", "expected"),
    test_oj_test_params.values(),
    ids=test_oj_test_params.keys(),
)
def test_oj_test(
    mocker: MockerFixture,
    args: dict[str, Any],
    expected: OjTestArguments,
):
    mocker.patch(
        "competitive_verifier.oj.problem.LibraryCheckerProblem.checker_exe_name",
        "mockcheck",
    )
    run = mocker.patch("competitive_verifier.oj.oj_test._run")

    oj.test(**args)

    run.assert_called_once_with(expected)


class MockCasesProblem(SystemTestCaseProvider):
    cases: list[SystemTestCaseFile]

    def __init__(self, cases: list[SystemTestCaseFile]) -> None:
        self.cases = cases

    def download_system_cases(self) -> Any:
        raise NotImplementedError

    def iter_system_cases(self) -> list[SystemTestCaseFile]:
        return self.cases


@pytest.mark.usefixtures("mock_perf_counter")
@pytest.mark.parametrize("first_status", list(JudgeStatus))
@pytest.mark.parametrize("during_case", [False, True], ids=["between", "during"])
def test_timeout_after_completed_cases(
    mocker: MockerFixture, first_status: JudgeStatus, during_case: bool
):
    mocker.patch(f"{OJ_TEST_MODULE}.gnu_time_message")
    cases = [
        SystemTestCaseFile(name, pathlib.Path(), pathlib.Path())
        for name in ("first", "second", "third")
    ]
    run_case = mocker.patch(
        f"{OJ_TEST_MODULE}.single_case",
        side_effect=[
            make_result("first", first_status),
            make_result("second", JudgeStatus.AC),
            VerificationTimeoutError,
        ],
    )

    def run():
        return oj.test(
            problem=MockCasesProblem(cases),
            command="dummy",
            env=None,
            tle=None,
            mle=None,
            error=None,
            deadline=3.5 if during_case else 1.5,
        )

    if first_status == JudgeStatus.AC:
        with pytest.raises(VerificationTimeoutError):
            run()
    else:
        result = run()
        assert result.status == ResultStatus.FAILURE
        assert result.testcases is not None
        assert [(case.name, case.status) for case in result.testcases] == [
            ("first", first_status),
            ("second", JudgeStatus.AC),
        ]
    assert run_case.call_count == (3 if during_case else 2)


def test_oj_test_run(mocker: MockerFixture, subtests: pytest.Subtests):
    case_count = 0

    def infinite_case(*args: Any, **kwargs: Any):
        nonlocal case_count
        while True:
            case_count += 1
            return make_result(name=f"case{case_count}", status=JudgeStatus.AC)

    mocker.patch(
        "competitive_verifier.oj.oj_test.single_case",
        side_effect=infinite_case,
    )
    mock_summarize = mocker.patch("competitive_verifier.oj.oj_test.summarize")

    with subtests.test(msg="empty"):
        oj.test(
            problem=MockCasesProblem([]),
            command="dummy",
            env=None,
            tle=None,
            mle=None,
            error=None,
        )
        mock_summarize.assert_called_once_with([])

    with subtests.test(msg="three"):
        mock_summarize.reset_mock()
        oj.test(
            problem=MockCasesProblem(
                [
                    SystemTestCaseFile(
                        name=f"c{i}",
                        input_path=pathlib.Path(),
                        output_path=pathlib.Path(),
                    )
                    for i in range(3)
                ]
            ),
            command="dummy",
            env=None,
            tle=None,
            mle=None,
            error=None,
        )
        mock_summarize.assert_called_once_with(
            [
                make_result(name="case1", status=JudgeStatus.AC),
                make_result(name="case2", status=JudgeStatus.AC),
                make_result(name="case3", status=JudgeStatus.AC),
            ]
        )


def test_compare_answer_too_large_error(
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
):
    mocker.patch("competitive_verifier.oj.oj_test.summarize")

    oj.test(
        problem=MockCasesProblem([]),
        command="dummy",
        env=None,
        tle=None,
        mle=None,
        error=0.9999,
    )
    assert not caplog.records

    oj.test(
        problem=MockCasesProblem([]),
        command="dummy",
        env=None,
        tle=None,
        mle=None,
        error=1.0001,
    )

    assert caplog.records == [
        LogComparer(
            "the tolerance is too large: relative = 1.0001",
            logging.WARNING,
            github=GitHubMessageParams(),
        ),
    ]


EXPECTED_CASES = cast("list[OjTestcaseResult]", ...)
test_summarize_params = [
    pytest.param(
        [],
        OjTestResult(
            is_success=True,
            elapsed=0,
            slowest=-1.0,
            heaviest=-1.0,
            testcases=EXPECTED_CASES,
        ),
        [
            LogComparer("\x1b[32mSUCCESS\x1b[39m 0 cases"),
        ],
        id="empty",
    ),
    pytest.param(
        [
            make_result(
                f"case{i}",
                status=JudgeStatus.AC,
                elapsed=i * 0.5,
                memory=i * 1.5,
            )
            for i in [9, 6, 5, 8, 1, 2, 3, 4, 7, 0]
        ],
        OjTestResult(
            is_success=True,
            elapsed=45 / 2,
            slowest=9 / 2,
            heaviest=9 * 1.5,
            testcases=EXPECTED_CASES,
        ),
        [
            LogComparer("slowest: 4.500000 sec  (for case9)"),
            LogComparer("max memory: 13.500000 MB  (for case9)"),
            LogComparer("\x1b[32mSUCCESS\x1b[39m 10 cases"),
        ],
        id="shuffle",
    ),
    pytest.param(
        [
            make_result(
                f"case{i}",
                status=JudgeStatus.AC,
                elapsed=i * 0.5,
            )
            for i in [9, 6, 5, 8, 1, 2, 3, 4, 7, 0]
        ],
        OjTestResult(
            is_success=True,
            elapsed=45 / 2,
            slowest=9 / 2,
            heaviest=-1.0,
            testcases=EXPECTED_CASES,
        ),
        [
            LogComparer("slowest: 4.500000 sec  (for case9)"),
            LogComparer("\x1b[32mSUCCESS\x1b[39m 10 cases"),
        ],
        id="no_memory",
    ),
    pytest.param(
        [
            make_result(
                f"case{i}",
                status=st,
                elapsed=i * 0.5,
                memory=i * 1.5,
            )
            for i, st in enumerate(
                chain(
                    *(
                        [st] * cnt
                        for st, cnt in zip(
                            list(JudgeStatus), range(1, 10000), strict=False
                        )
                    )
                )
            )
        ],
        OjTestResult(
            is_success=False,
            elapsed=(3 * len(JudgeStatus) - 1) * (3 * len(JudgeStatus)) / 2 / 2,
            slowest=(3 * len(JudgeStatus) - 1) / 2,
            heaviest=(3 * len(JudgeStatus) - 1) * 1.5,
            testcases=EXPECTED_CASES,
        ),
        [
            LogComparer("slowest: 7.000000 sec  (for case14)"),
            LogComparer("max memory: 21.000000 MB  (for case14)"),
            LogComparer(
                "\x1b[31mFAILURE\x1b[39m 1 AC, 2 WA, 3 RE, 4 TLE, 5 MLE / 15 cases",
            ),
        ],
        id="statuses",
    ),
]


@pytest.mark.parametrize(("history", "expected", "expected_log"), test_summarize_params)
def test_summarize(
    history: list[OjTestcaseResult],
    expected: OjTestResult,
    expected_log: list[tuple[str, int, str]],
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(0)
    expected.testcases = history
    assert summarize(history) == expected
    assert caplog.records == expected_log


test_special_judge_params = [
    (
        None,
        None,
        False,
        [
            LogComparer(
                "judge's output: \x1b[2m(empty)\x1b[0m",
                10,
            )
        ],
    ),
    (
        "a b c",
        1,
        False,
        [
            LogComparer(
                "judge's output: "
                "\x1b[1ma\x1b[0m\x1b[2m_\x1b[0m\x1b[1mb\x1b[0m\x1b[2m_\x1b[0m\x1b[1mc\x1b[0m"
                "\x1b[2m(no trailing newline)\x1b[0m",
                10,
            )
        ],
    ),
    (
        "ABC\n",
        0,
        True,
        [
            LogComparer(
                "judge's output: \x1b[1mABC\x1b[0m\x1b[2m\\n\x1b[0m",
                10,
            )
        ],
    ),
]


@pytest.mark.parametrize(
    ("answer", "returncode", "expected", "expected_log"),
    test_special_judge_params,
)
def test_special_judge(
    answer: str | None,
    returncode: int | None,
    expected: bool,
    expected_log: list[LogComparer],
    mocker: MockerFixture,
    testtemp: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(0)
    mock_measure = mocker.patch(
        "competitive_verifier.oj.oj_test.measure_command",
        return_value=OjExecInfo(
            answer=answer, elapsed=0, memory=None, returncode=returncode
        ),
    )
    assert (
        special_judge(
            "/special/check",
            "a b c\n",
            input_path=testtemp / "input",
            expected_output_path=testtemp / "expected",
        )
        == expected
    )

    check_cmd = [
        "/special/check",
        str(testtemp / "input"),
        str(testtemp / "1/actual.out"),
        str(testtemp / "expected"),
    ]
    mock_measure.assert_called_once_with(check_cmd, deadline=float("inf"))
    assert caplog.records[0] == LogComparer(
        f"$ {check_cmd!s}",
        10,
    )
    assert caplog.records[1:] == expected_log


def test_special_judge_skips_setup_after_deadline(
    mocker: MockerFixture, tmp_path: pathlib.Path
):
    tempdir = mocker.patch("tempfile.TemporaryDirectory", side_effect=OSError)
    with pytest.raises(VerificationTimeoutError):
        special_judge(
            "checker", "", input_path=tmp_path, expected_output_path=None, deadline=0
        )
    tempdir.assert_not_called()


@pytest.mark.parametrize(
    ("size", "write_error"), [(1, False), (1024 * 1024, False), (1024 * 1024, True)]
)
def test_special_judge_deadline_while_writing_output(
    mocker: MockerFixture, tmp_path: pathlib.Path, size: int, write_error: bool
):
    clock = mocker.patch(f"{OJ_TEST_MODULE}.time")
    clock.perf_counter.return_value = 0.0
    output = "x" * size

    def write(chunk: str) -> int:
        clock.perf_counter.return_value = 1.0
        if write_error:
            raise OSError("write failed")
        return len(chunk)

    open_file = mocker.patch.object(pathlib.Path, "open")
    stream = open_file.return_value.__enter__.return_value
    stream.write.side_effect = write
    measure = mocker.patch(f"{OJ_TEST_MODULE}.measure_command")
    with pytest.raises(VerificationTimeoutError):
        special_judge(
            "checker",
            output,
            input_path=tmp_path,
            expected_output_path=None,
            deadline=1,
        )
    stream.write.assert_called_once()
    if size > 1:
        assert 0 < len(stream.write.call_args.args[0]) < size
    measure.assert_not_called()


@pytest.mark.parametrize("error", [CaseExecutionError, VerificationTimeoutError])
def test_special_judge_preserves_checker_launch_error(
    mocker: MockerFixture, tmp_path: pathlib.Path, error: type[Exception]
):
    clock = mocker.patch(f"{OJ_TEST_MODULE}.time")
    clock.perf_counter.return_value = 0.0

    def fail(*args: object, **kwargs: object) -> None:
        # Logging the already classified error can consume the remaining budget.
        clock.perf_counter.return_value = 1.0
        raise error

    mocker.patch(f"{OJ_TEST_MODULE}.measure_command", side_effect=fail)
    with pytest.raises(error):
        special_judge(
            "checker", "", input_path=tmp_path, expected_output_path=None, deadline=1
        )
