import os
import pathlib
import sys
import time
from contextlib import nullcontext
from subprocess import CompletedProcess
from unittest import mock

import pytest
from pytest_mock import MockerFixture

from competitive_verifier.models import VerificationTimeoutError
from competitive_verifier.oj import gnu, oj_test


@pytest.fixture(autouse=True)
def reset_time_command_cache():
    gnu.time_command.cache_clear()
    yield
    gnu.time_command.cache_clear()


@pytest.mark.skipif(os.name != "posix", reason="GNU time is only probed on POSIX")
@pytest.mark.parametrize("initial_probe", [True, False], ids=["message", "measure"])
def test_discovery_timeout_can_be_retried(
    initial_probe: bool,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
):
    candidate = tmp_path / "time"
    candidate.write_text("#!/bin/sh\nsleep 2\n")
    candidate.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    start = time.perf_counter()
    deadline = start + 0.25
    if initial_probe:
        args = oj_test.OjTestArguments(
            "solution", mocker.Mock(), None, None, None, deadline=deadline
        )
        with pytest.raises(VerificationTimeoutError):
            oj_test.gnu_time_message(args)
    else:
        with pytest.raises(VerificationTimeoutError):
            oj_test.measure_command(
                [sys.executable, "-c", "pass"], gnu_time=True, deadline=deadline
            )
    assert time.perf_counter() - start < 1.5

    candidate.write_text('#!/bin/sh\necho "10 KB" > "$4"\necho check_gnu_time\n')
    assert gnu.time_command() == "time"


@pytest.mark.skipif(os.name != "posix", reason="GNU time is only probed on POSIX")
@pytest.mark.parametrize("timed", [False, True])
def test_check_gnu_time_ignores_stdout_encoding(tmp_path: pathlib.Path, timed: bool):
    candidate = tmp_path / "time"
    candidate.write_text('#!/bin/sh\necho "10 KB" > "$4"\necho check_gnu_time\n')
    candidate.chmod(0o755)
    deadline = time.perf_counter() + 10 if timed else float("inf")
    with mock.patch.object(sys, "stdout", encoding="utf-16"):
        assert gnu.check_gnu_time(str(candidate), deadline=deadline)


def test_find_gnu_time_candidate(mocker: MockerFixture):
    find_gnu_time = mocker.patch.object(gnu, "_find_gnu_time", return_value=None)
    with mock.patch("os.name", "posix"):
        gnu.time_command()

    find_gnu_time.assert_called_once_with(
        ["time", "gtime", "/bin/time", "/usr/bin/time"], deadline=float("inf")
    )


def test_find_gnu_time_candidate_windows(mocker: MockerFixture):
    find_gnu_time = mocker.patch.object(gnu, "_find_gnu_time", return_value=None)
    with mock.patch("os.name", "nt"):
        gnu.time_command()

    find_gnu_time.assert_not_called()


@pytest.mark.parametrize(
    ("os_name", "expected"),
    [("nt", None), ("posix", "/bin/time")],
)
def test_find_gnu_time(os_name: str, expected: str, mocker: MockerFixture):
    def check(gnu_time: str, *, deadline: float) -> bool:
        return gnu_time == "/bin/time"

    mocker.patch.object(gnu, "check_gnu_time", side_effect=check)
    with mock.patch("os.name", os_name):
        assert gnu.time_command() == expected


test_check_gnu_time_params = [
    (
        CompletedProcess[bytes](
            "dummy",
            returncode=0,
            stdout=b"check_gnu_time\n",
        ),
        "1024 KB\n\n",
        True,
    ),
    (
        CompletedProcess[bytes](
            "dummy",
            returncode=0,
            stdout=b"error",
        ),
        "1024 KB\n",
        False,
    ),
    (
        CompletedProcess[bytes](
            "dummy",
            returncode=1,
            stdout=b"check_gnu_time",
        ),
        "1024 KB\n\n",
        False,
    ),
    (
        CompletedProcess[bytes](
            "dummy",
            returncode=0,
            stdout=b"check_gnu_time",
        ),
        "invalid",
        False,
    ),
    (
        FileNotFoundError,
        "invalid",
        False,
    ),
]


@pytest.mark.parametrize(
    ("command_result", "outdata", "expected"),
    test_check_gnu_time_params,
)
def test_check_gnu_time(
    command_result: CompletedProcess[bytes] | type[Exception],
    outdata: str,
    expected: bool,
    testtemp: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
    mocker: MockerFixture,
):
    caplog.set_level(0)
    mocker.patch("tempfile.TemporaryDirectory", return_value=nullcontext(testtemp))

    if isinstance(command_result, type):
        mocker.patch("subprocess.run", side_effect=command_result)
    else:
        mocker.patch("subprocess.run", return_value=command_result)
    (testtemp / "out").write_text(outdata)
    assert gnu.check_gnu_time("dummy_time") == expected


@pytest.mark.parametrize("error", [NameError, AttributeError])
def test_check_gnu_time_error(error: type[Exception], mocker: MockerFixture):
    with mock.patch("os.name", "posix"):
        mocker.patch("tempfile.TemporaryDirectory", side_effect=error())
        with pytest.raises(error):
            gnu.time_command()


def test_gnu_wrapper_not_found(mocker: MockerFixture):
    mocker.patch.object(gnu, "time_command", return_value=None)
    with gnu.GnuTimeWrapper(enabled=True) as gw:
        cmd = gw.get_command(["foo", "bar"])
        assert cmd == ["foo", "bar"]
        assert gw.get_memory() is None


def test_gnu_wrapper(testtemp: pathlib.Path, mocker: MockerFixture):
    mocker.patch.object(gnu, "time_command", return_value="dummy_time")
    with gnu.GnuTimeWrapper(enabled=True) as gw:
        cmd = gw.get_command(["foo", "bar"])
        assert cmd == [
            "dummy_time",
            "-f",
            "%M",
            "-o",
            str(testtemp / "1" / "gnu_time_report.txt"),
            "--",
            "foo",
            "bar",
        ]
        outpath = cmd[4]
        assert gw.get_memory() is None
        pathlib.Path(outpath).write_text("2048")
        assert gw.get_memory() == 2.048
        pathlib.Path(outpath).write_text("Other output\n123456\n\n")
        assert gw.get_memory() == 123.456
        pathlib.Path(outpath).write_text("abc")
        assert gw.get_memory() is None

    with gnu.GnuTimeWrapper(enabled=False) as gw:
        cmd = gw.get_command(["foo", "bar"])
        assert cmd == ["foo", "bar"]
        assert gw.get_memory() is None
