"""Tests that running processes are stopped at the deadline, using real processes."""

import io
import pathlib
import select
import shlex
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from threading import Event
from typing import TYPE_CHECKING, Never

import pytest
from pytest_mock import MockerFixture, MockType

from competitive_verifier.exec import exec_command
from competitive_verifier.models import (
    CommandVerification,
    JudgeStatus,
    LocalProblemVerification,
    ResultStatus,
    ShellCommand,
    VerificationTimeoutError,
    remaining_seconds,
)
from competitive_verifier.models import (
    TestCaseProvider as SystemTestCaseProvider,
)
from competitive_verifier.oj.oj_test import (
    OjTestArguments,
    measure_command,
    run_process,
    single_case,
    special_judge,
)

if TYPE_CHECKING or sys.platform == "linux":
    from competitive_verifier.oj import _linux_run, _linux_supervisor
if TYPE_CHECKING or sys.platform == "win32":
    from competitive_verifier.oj import _windows_job

SLEEP = [sys.executable, "-c", "import time; time.sleep(30)"]
PASS = [sys.executable, "-c", "pass"]


@pytest.fixture(autouse=True)
def finish_early():
    start = time.perf_counter()
    yield
    assert time.perf_counter() - start < 15


@pytest.fixture
def case_file(tmp_path: pathlib.Path) -> pathlib.Path:
    path = tmp_path / "case"
    path.write_text("")
    return path


class Provider(SystemTestCaseProvider):
    def __init__(self, checker: pathlib.Path | None = None) -> None:
        self._checker = checker

    @property
    def checker(self) -> pathlib.Path | None:
        return self._checker

    def download_system_cases(self) -> Never:
        raise NotImplementedError

    def iter_system_cases(self) -> Never:
        raise NotImplementedError


def soon() -> float:
    return time.perf_counter() + 0.05


def test_remaining_seconds():
    assert remaining_seconds(float("inf")) is None
    assert remaining_seconds(float("-inf")) == 0
    assert remaining_seconds(time.perf_counter() - 1) == 0
    remaining = remaining_seconds(time.perf_counter() + 100)
    assert remaining is not None
    assert 90 < remaining <= 100


def test_exec_command_timeout():
    with pytest.raises(subprocess.TimeoutExpired):
        exec_command(SLEEP, timeout=0.05)


@pytest.mark.parametrize(
    ("timeout", "deadline"), [(float("nan"), float("inf")), (None, float("nan"))]
)
def test_nan_limits_rejected_before_launch(
    mocker: MockerFixture, timeout: float | None, deadline: float
):
    launch = mocker.patch("subprocess.Popen", side_effect=AssertionError)
    discover = mocker.patch("competitive_verifier.oj.gnu.time_command")
    with pytest.raises(ValueError, match="NaN"):
        exec_command(PASS, timeout=timeout, deadline=deadline)
    with pytest.raises(ValueError, match="NaN"):
        measure_command(PASS, timeout=timeout, deadline=deadline, gnu_time=True)
    discover.assert_not_called()
    launch.assert_not_called()


@pytest.mark.usefixtures("without_linux_supervisor")
def test_negative_infinite_timeout_precedes_finite_deadline():
    command = [sys.executable, "-c", "import time; time.sleep(0.5)"]
    with pytest.raises(subprocess.TimeoutExpired) as exc:
        exec_command(command, timeout=float("-inf"), deadline=time.perf_counter() + 5)
    assert exc.value.timeout == float("-inf")


def test_timed_command_inherits_output(capfd: pytest.CaptureFixture[str]):
    program = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(17)"
    command = [sys.executable, "-c", program]
    with pytest.raises(subprocess.CalledProcessError) as exc:
        exec_command(command, check=True, timeout=10)
    assert exc.value.returncode == 17
    assert exc.value.cmd == command
    out, err = capfd.readouterr()
    assert out.strip() == "out"
    assert err.strip() == "err"


def test_timed_command_captures_both_streams():
    command = ShellCommand(
        command=[
            sys.executable,
            "-c",
            r"import os; os.write(1, b'out\r\n'); os.write(2, b'err\r')",
        ]
    )
    raw = command.exec_command(capture_output=True, timeout=10)
    assert (raw.stdout, raw.stderr) == (b"out\r\n", b"err\r")
    text = command.exec_command(capture_output=True, text=True, timeout=10)
    assert (text.stdout, text.stderr) == ("out\n", "err\n")


def test_timed_command_preserves_output_on_failure():
    program = r"import os, sys; os.write(1, b'\xff'); os.write(2, b'err'); sys.exit(17)"
    command = [sys.executable, "-c", program]
    with pytest.raises(subprocess.CalledProcessError) as exc:
        exec_command(command, check=True, capture_output=True, timeout=10)
    assert exc.value.returncode == 17
    assert (exc.value.output, exc.value.stderr) == (b"\xff", b"err")


def test_captured_timeout_preserves_partial_bytes():
    program = (
        r"import os, time; os.write(1, b'\xe3'); os.write(2, b'err'); time.sleep(30)"
    )
    command = ShellCommand(command=[sys.executable, "-c", program])
    with pytest.raises(subprocess.TimeoutExpired) as exc:
        command.exec_command(text=True, capture_output=True, timeout=1)
    assert exc.value.timeout == 1
    assert (exc.value.output, exc.value.stderr) == (b"\xe3", b"err")


@pytest.fixture
def without_linux_supervisor(mocker: MockerFixture):
    if sys.platform == "linux":
        mocker.patch.object(
            _linux_run,
            "run",
            side_effect=_linux_run.SubreaperUnavailableError("test fallback"),
        )


@pytest.fixture
def posix_fallback(without_linux_supervisor: None):
    if sys.platform == "win32":
        pytest.skip("requires POSIX process groups")


@pytest.fixture
def failing_command_with_descendant(without_linux_supervisor: None) -> list[str]:
    program = (
        "import os, subprocess, sys; "
        f"child = subprocess.Popen({SLEEP!r}, stdout=sys.stdout, stderr=sys.stderr); "
        "os.write(1, b'out'); os.write(2, b'err'); os._exit(17)"
    )
    return [sys.executable, "-c", program]


def test_leader_exit_with_descendant_holding_captured_pipes(
    failing_command_with_descendant: list[str],
):
    started = time.perf_counter()
    result = exec_command(
        failing_command_with_descendant, capture_output=True, timeout=5
    )
    assert time.perf_counter() - started < 3
    assert result.returncode == 17
    assert (result.stdout, result.stderr) == (b"out", b"err")


def test_descendant_holding_stdout_preserves_re(
    failing_command_with_descendant: list[str], case_file: pathlib.Path
):
    args = OjTestArguments(
        command=failing_command_with_descendant,
        problem=Provider(),
        tle=None,
        mle=None,
        error=None,
        deadline=time.perf_counter() + 5,
    )
    result = single_case("case", case_file, case_file, args=args)
    assert (result.status, result.exitcode, result.answer) == (
        JudgeStatus.RE,
        17,
        "out",
    )


@pytest.mark.usefixtures("without_linux_supervisor")
@pytest.mark.parametrize("capture_output", [False, True])
def test_command_with_large_finite_timeout(capture_output: bool):
    command = [sys.executable, "-c", "import os; os.write(1, b'out')"]
    result = exec_command(
        command,
        capture_output=capture_output,
        deadline=time.perf_counter() + 10_000_000,
    )
    assert result.returncode == 0
    assert result.stdout == (b"out" if capture_output else None)


@pytest.mark.usefixtures("posix_fallback")
def test_timeout_precedes_assembling_captured_output(mocker: MockerFixture):
    processes = mocker.spy(subprocess, "Popen")
    parent, child = socket.socketpair()

    def delay_cleanup(pid: int, sig: int) -> None:
        # Let the child exit normally after the timeout but before the runner
        # assembles the captured output.
        proc = processes.spy_return
        assert proc.pid == pid
        assert proc.poll() is None
        parent.sendall(b"x")
        assert proc.wait(timeout=5) == 0

    cleanup = mocker.patch("os.killpg", side_effect=delay_cleanup)
    program = (
        "import socket; print('out', flush=True); "
        "s = socket.socket(fileno=0); s.settimeout(5); s.recv(1)"
    )
    with parent, child:
        result = measure_command(
            [sys.executable, "-c", program], stdin=child.fileno(), timeout=0.05
        )
    cleanup.assert_called_once()
    assert (result.returncode, result.answer) == (None, None)


@pytest.mark.usefixtures("posix_fallback")
def test_incremental_capture_of_both_pipes():
    program = (
        "import sys, time\n"
        "for _ in range(8):\n"
        "    sys.stdout.buffer.write(b'a' * 131072)\n"
        "    sys.stderr.buffer.write(b'b' * 131072)\n"
        "time.sleep(0.25)\n"
        "sys.stdout.buffer.write(b'out')\n"
        "sys.stderr.buffer.write(b'err')\n"
    )
    result = exec_command(
        [sys.executable, "-c", program], capture_output=True, timeout=5
    )
    assert result.stdout == b"a" * 1048576 + b"out"
    assert result.stderr == b"b" * 1048576 + b"err"


@pytest.mark.usefixtures("posix_fallback")
def test_completed_process_keeps_exit_code_after_late_poll(mocker: MockerFixture):
    deadline = time.perf_counter() + 5
    clock = mocker.patch("competitive_verifier.oj._posix_run.time")
    clock.perf_counter.return_value = deadline - 5

    wait = subprocess.Popen[bytes].wait

    def late_poll(proc: subprocess.Popen[bytes], timeout: float | None = None) -> int:
        status = wait(proc, timeout=timeout)
        # The caller can resume after the deadline even when the child exited in time.
        clock.perf_counter.return_value = deadline + 1
        return status

    mocker.patch.object(subprocess.Popen, "wait", late_poll)
    result = exec_command(
        [sys.executable, "-c", "raise SystemExit(17)"], deadline=deadline
    )
    assert result.returncode == 17


@pytest.mark.usefixtures("posix_fallback")
def test_posix_exit_between_poll_and_deadline_check(mocker: MockerFixture):
    proc = mocker.Mock(stdin=None, stdout=None, stderr=None)
    mocker.patch("subprocess.Popen").return_value.__enter__.return_value = proc
    mocker.patch("os.killpg")
    # The child exits after the first poll, before the verifier checks the clock.
    proc.poll.side_effect = [None, 17]
    mocker.patch("competitive_verifier.oj._posix_run.remaining_seconds", return_value=0)
    assert exec_command(PASS, timeout=5).returncode == 17


@pytest.mark.usefixtures("posix_fallback")
@pytest.mark.parametrize("capped", [False, True], ids=["full", "capped"])
def test_exit_after_posix_wait_timeout(mocker: MockerFixture, capped: bool):
    proc = mocker.Mock(stdin=None, stdout=None, stderr=None)
    mocker.patch("subprocess.Popen").return_value.__enter__.return_value = proc
    mocker.patch("os.killpg")
    # The leader exits between wait() timing out and the next poll().
    wait = (2**31 - 1) // 1000 if capped else 5
    proc.poll.side_effect = [None, 17]
    proc.wait.side_effect = [subprocess.TimeoutExpired(PASS, wait), 17]

    if capped:
        assert exec_command(PASS, timeout=wait + 5).returncode == 17
    else:
        with pytest.raises(subprocess.TimeoutExpired):
            exec_command(PASS, timeout=wait)


@pytest.fixture
def windows_process(mocker: MockerFixture) -> tuple[MockType, MockType]:
    if sys.platform != "win32":
        pytest.skip("requires the Windows runner")
    kernel = mocker.patch.object(_windows_job, "_kernel32")
    proc = mocker.patch("subprocess.Popen").return_value.__enter__.return_value
    # Match the owner PID in the zero-initialized thread entry.
    proc.pid = 0
    kernel.Thread32First.return_value = True
    kernel.Thread32Next.return_value = False
    proc.stdin = proc.stdout = proc.stderr = None
    return proc, kernel


@pytest.mark.parametrize("stage", ["AssignProcessToJobObject", "ResumeThread"])
@pytest.mark.parametrize("expired", [False, True], ids=["in-time", "expired"])
def test_windows_launch_failure_before_slow_cleanup(
    mocker: MockerFixture,
    windows_process: tuple[MockType, MockType],
    stage: str,
    expired: bool,
):
    proc, kernel = windows_process
    deadline = time.perf_counter() + 5
    clock = mocker.patch.object(_windows_job, "time")
    clock.perf_counter.return_value = deadline - 1
    failure = PermissionError("launch failed")

    def fail(*args: object) -> Never:
        if expired:
            clock.perf_counter.return_value = deadline
        raise failure

    def slow_cleanup(*args: object) -> bool:
        clock.perf_counter.return_value = deadline + 1
        return True

    getattr(kernel, stage).side_effect = fail
    cleanup = (
        proc.kill if stage == "AssignProcessToJobObject" else kernel.TerminateJobObject
    )
    cleanup.side_effect = slow_cleanup
    with pytest.raises(
        subprocess.TimeoutExpired if expired else PermissionError
    ) as exc:
        exec_command(PASS, deadline=deadline)
    if not expired:
        assert exc.value is failure
    cleanup.assert_called_once()
    proc.wait.assert_not_called()


@pytest.mark.parametrize("stage", ["AssignProcessToJobObject", "OpenThread"])
def test_windows_deadline_before_resume(
    mocker: MockerFixture, windows_process: tuple[MockType, MockType], stage: str
):
    proc, kernel = windows_process
    deadline = time.perf_counter() + 5
    clock = mocker.patch.object(_windows_job, "time")
    clock.perf_counter.return_value = deadline - 1

    def expire(*args: object) -> int:
        clock.perf_counter.return_value = deadline
        return 1

    getattr(kernel, stage).side_effect = expire
    with pytest.raises(subprocess.TimeoutExpired):
        exec_command(PASS, deadline=deadline)
    assert kernel.OpenThread.called == (stage == "OpenThread")
    kernel.ResumeThread.assert_not_called()
    kernel.TerminateJobObject.assert_called_once()
    proc.wait.assert_not_called()


@pytest.mark.parametrize(("remaining", "milliseconds"), [(0.0001, 1), (1.0005, 1001)])
def test_windows_fractional_wait(
    mocker: MockerFixture,
    windows_process: tuple[MockType, MockType],
    remaining: float,
    milliseconds: int,
):
    proc, kernel = windows_process
    mocker.patch.object(_windows_job, "remaining_seconds", return_value=remaining)
    proc.wait.return_value = 17
    result = exec_command(PASS, timeout=5)
    kernel.ResumeThread.assert_called_once()
    # Popen.wait truncates to a whole number of milliseconds on Windows.
    assert int(proc.wait.call_args.kwargs["timeout"] * 1000) == milliseconds
    assert result.returncode == 17


@pytest.mark.parametrize("capped", [False, True], ids=["full", "capped"])
@pytest.mark.parametrize("capture", [False, True])
def test_exit_after_windows_wait_timeout(
    windows_process: tuple[MockType, MockType], capped: bool, capture: bool
):
    proc, _ = windows_process
    if capture:
        proc.stdout = io.BytesIO(b"out")
    remaining = 10_000_000.0 if capped else 5.0
    proc.wait.side_effect = [subprocess.TimeoutExpired(PASS, remaining), 17]
    proc.poll.return_value = 17
    result = run_process(
        PASS,
        env=None,
        stdin=None,
        stdout=subprocess.PIPE if capture else None,
        stderr=None,
        timeout=None,
        deadline=time.perf_counter() + remaining,
        cwd=None,
    )
    assert result.returncode == (17 if capped else None)
    assert result.deadline_expired == (not capped)
    assert result.stdout == (b"out" if capture else None)


def test_windows_leader_exits_before_readers_finish(
    mocker: MockerFixture, windows_process: tuple[MockType, MockType]
):
    proc, kernel = windows_process
    terminated = Event()

    def read_output() -> bytes:
        # A descendant holds the pipe until the job is terminated.
        assert terminated.wait(5)
        return b"out"

    def stop_job(job: int, code: int) -> bool:
        terminated.set()
        return True

    kernel.TerminateJobObject.side_effect = stop_job
    proc.stdout = mocker.Mock()
    proc.stdout.read.side_effect = read_output
    proc.stderr = io.BytesIO(b"err")
    proc.wait.return_value = 17
    result = exec_command(PASS, capture_output=True, deadline=time.perf_counter() + 5)
    assert (result.returncode, result.stdout, result.stderr) == (17, b"out", b"err")


@pytest.mark.parametrize(
    ("timeout", "deadline_expired"),
    [(0.0, False), (-1.0, False), (float("-inf"), False), (float("-inf"), True)],
)
def test_windows_nonpositive_timeout_after_startup(
    mocker: MockerFixture,
    windows_process: tuple[MockType, MockType],
    timeout: float,
    deadline_expired: bool,
):
    proc, _ = windows_process
    # The child already exited by the time the verifier resumed.
    proc.wait.return_value = 0
    proc.stdout = io.BytesIO(b"done")
    deadline = time.perf_counter() + 5
    clock = mocker.patch.object(_windows_job, "time")
    clock.perf_counter.return_value = deadline if deadline_expired else deadline - 1
    result = run_process(
        PASS,
        env=None,
        stdin=None,
        stdout=subprocess.PIPE,
        stderr=None,
        timeout=timeout,
        deadline=deadline,
        cwd=None,
    )
    assert result.returncode is None
    assert result.deadline_expired == deadline_expired
    assert result.stdout == b"done"
    proc.wait.assert_not_called()


def test_linux_supervisor_deadline_expires_during_target_startup():
    if sys.platform != "linux":
        pytest.skip("requires the Linux supervisor")
    timeout = float("-inf")
    assert _linux_supervisor.command_time_limit(0.0, timeout, deadline=1.0) == timeout
    assert _linux_supervisor.command_time_limit(1.0, timeout, deadline=1.0) > 1.0


@pytest.mark.parametrize(
    ("before_poll", "statuses"),
    [
        pytest.param(0.0, [17], id="on-time"),
        pytest.param(2.0, [17], id="late"),
        pytest.param(0.0, [None, 17], id="exit-before-deadline-check"),
    ],
)
def test_linux_supervisor_keeps_observed_exit_code(
    mocker: MockerFixture, before_poll: float, statuses: list[int | None]
):
    if sys.platform != "linux":
        pytest.skip("requires the Linux supervisor")
    clock = mocker.patch.object(_linux_supervisor, "time")
    # The supervisor can be descheduled before or after its first poll.
    clock.perf_counter.return_value = before_poll
    results = iter(statuses)

    def poll_leader(proc: subprocess.Popen[bytes]) -> int | None:
        clock.perf_counter.return_value = 2.0
        return next(results)

    mocker.patch.object(_linux_supervisor, "_poll_leader", poll_leader)
    control, child_exit = socket.socketpair()
    with control, child_exit:
        status = _linux_supervisor.wait_for_exit(
            mocker.Mock(), control, child_exit, deadline=1.0
        )
    assert status == 17


def test_linux_supervisor_polls_again_after_empty_select(mocker: MockerFixture):
    if sys.platform != "linux":
        pytest.skip("requires the Linux supervisor")
    clock = mocker.patch.object(_linux_supervisor, "time")
    clock.perf_counter.return_value = 0.0
    mocker.patch.object(_linux_supervisor, "_poll_leader", side_effect=[None, 17])

    def empty_select(timeout: float) -> list[Never]:
        clock.perf_counter.return_value = 1.0
        return []

    mocker.patch("selectors.DefaultSelector.select", side_effect=empty_select)
    control, child_exit = socket.socketpair()
    with control, child_exit:
        status = _linux_supervisor.wait_for_exit(
            mocker.Mock(), control, child_exit, deadline=1.0
        )
    assert status == 17


@pytest.mark.usefixtures("posix_fallback")
def test_captured_timeout_after_both_pipes_close():
    program = (
        "import os, time; os.write(1, b'out'); os.write(2, b'err'); "
        "os.close(1); os.close(2); time.sleep(30)"
    )
    with pytest.raises(subprocess.TimeoutExpired) as exc:
        exec_command([sys.executable, "-c", program], capture_output=True, timeout=1)
    assert (exc.value.output, exc.value.stderr) == (b"out", b"err")


def test_command_verification():
    verification = CommandVerification(command=SLEEP, compile=SLEEP)
    with pytest.raises(VerificationTimeoutError):
        verification.run_compile_command(deadline=soon())
    with pytest.raises(VerificationTimeoutError):
        verification.run(deadline=soon())


def test_command_verification_in_time():
    verification = CommandVerification(command=PASS, compile=PASS)
    deadline = time.perf_counter() + 20
    assert verification.run_compile_command(deadline=deadline)
    assert verification.run(deadline=deadline) == ResultStatus.SUCCESS


@pytest.mark.parametrize("capture_output", [False, True])
def test_deadline_stops_shell_child(tmp_path: pathlib.Path, capture_output: bool):
    (tmp_path / "child.py").write_text(
        "import os, socket\n"
        "with socket.create_connection(('127.0.0.1', int(os.environ['PORT']))) as peer:\n"
        "    peer.recv(1)\n"
    )
    with (
        socket.create_server(("127.0.0.1", 0)) as server,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        server.settimeout(5)
        command = ShellCommand(
            command=f'"{sys.executable}" child.py && echo done',
            cwd=tmp_path,
            env={"PORT": str(server.getsockname()[1])},
        )
        result = (
            pool.submit(command.exec_command, capture_output=True, timeout=2)
            if capture_output
            else pool.submit(
                CommandVerification(command=command).run,
                deadline=time.perf_counter() + 2,
            )
        )
        peer, _ = server.accept()
        with peer:
            error = (
                subprocess.TimeoutExpired
                if capture_output
                else VerificationTimeoutError
            )
            with pytest.raises(error):
                result.result(timeout=5)
            # A surviving child would still be waiting for input.
            peer.settimeout(2)
            with suppress(ConnectionResetError):
                assert peer.recv(1) == b""


@pytest.mark.allow_mkdir
def test_problem_verification_compile(tmp_path: pathlib.Path):
    verification = LocalProblemVerification(
        command=PASS, compile=SLEEP, input=tmp_path, tempdir=tmp_path / "tmp"
    )
    with pytest.raises(VerificationTimeoutError):
        verification.run_compile_command(deadline=soon())


@pytest.mark.parametrize("tle", [None, 25])
def test_single_case_deadline(tle: float | None, case_file: pathlib.Path):
    args = OjTestArguments(
        command=SLEEP,
        problem=Provider(),
        tle=tle,
        mle=None,
        error=None,
        deadline=soon(),
    )
    with pytest.raises(VerificationTimeoutError):
        single_case("case", case_file, case_file, args=args)


@pytest.fixture
def slow_startup(mocker: MockerFixture):
    def delayed_enter(proc: subprocess.Popen[bytes]) -> subprocess.Popen[bytes]:
        # Delay the supervisor request on Linux and the wait on other platforms.
        time.sleep(0.2)
        return proc

    mocker.patch("competitive_verifier.oj.gnu.time_command", return_value=None)
    mocker.patch.object(subprocess.Popen, "__enter__", delayed_enter)


@pytest.mark.usefixtures("slow_startup")
def test_deadline_becomes_earlier_than_tle_during_startup(case_file: pathlib.Path):
    args = OjTestArguments(
        command=SLEEP,
        problem=Provider(),
        tle=0.3,
        mle=None,
        error=None,
        deadline=time.perf_counter() + 0.4,
    )
    with pytest.raises(VerificationTimeoutError):
        single_case("case", case_file, case_file, args=args)


@pytest.mark.usefixtures("slow_startup")
def test_deadline_expires_during_startup(case_file: pathlib.Path):
    verification = CommandVerification(command=PASS, compile=PASS)
    with pytest.raises(VerificationTimeoutError):
        verification.run_compile_command(deadline=soon())
    with pytest.raises(VerificationTimeoutError):
        verification.run(deadline=soon())
    with pytest.raises(VerificationTimeoutError):
        special_judge(
            shlex.join(PASS),
            "",
            input_path=case_file,
            expected_output_path=case_file,
            deadline=soon(),
        )


@pytest.mark.parametrize("expired", [False, True], ids=["in-time", "expired"])
def test_failed_process_startup(
    mocker: MockerFixture, case_file: pathlib.Path, expired: bool
):
    deadline = time.perf_counter() + 5
    clock = mocker.patch("time.perf_counter", return_value=deadline - 1)
    mocker.patch("competitive_verifier.oj.gnu.time_command", return_value=None)

    def fail_launch(*args: object, **kwargs: object) -> Never:
        if expired:
            clock.return_value = deadline
        raise PermissionError

    launch = mocker.patch("subprocess.Popen", side_effect=fail_launch)
    args = OjTestArguments(
        command=PASS,
        problem=Provider(),
        tle=None,
        mle=None,
        error=None,
        deadline=deadline,
    )
    if expired:
        with pytest.raises(VerificationTimeoutError):
            single_case("case", case_file, case_file, args=args)
    else:
        result = single_case("case", case_file, case_file, args=args)
        assert result.status == JudgeStatus.RE

    clock.return_value = deadline - 1
    verification = CommandVerification(command=PASS, compile=PASS)
    with pytest.raises(VerificationTimeoutError if expired else PermissionError):
        verification.run_compile_command(deadline=deadline)
    assert launch.call_count == 2


@pytest.mark.usefixtures("posix_fallback")
def test_captured_output_when_startup_exhausts_deadline(mocker: MockerFixture):
    deadline = time.perf_counter() + 5
    clock = mocker.patch("competitive_verifier.oj._posix_run.time")
    clock.perf_counter.return_value = deadline - 5

    def delayed_enter(proc: subprocess.Popen[bytes]) -> subprocess.Popen[bytes]:
        # The child writes stderr last, so both streams have data by this point.
        assert proc.stderr is not None
        assert select.select([proc.stderr], [], [], 5)[0]
        clock.perf_counter.return_value = deadline
        return proc

    mocker.patch.object(subprocess.Popen, "__enter__", delayed_enter)
    program = (
        r"import os, time; os.write(1, b'\xff'); os.write(2, b'err'); time.sleep(30)"
    )
    with pytest.raises(subprocess.TimeoutExpired) as exc:
        exec_command(
            [sys.executable, "-c", program], capture_output=True, deadline=deadline
        )
    assert (exc.value.output, exc.value.stderr) == (b"\xff", b"err")


def test_single_case_tle_before_deadline(
    mocker: MockerFixture, case_file: pathlib.Path
):
    judge = mocker.patch("competitive_verifier.oj.oj_test.special_judge")
    args = OjTestArguments(
        command=SLEEP,
        problem=Provider(pathlib.Path("checker")),
        tle=0.05,
        mle=None,
        error=None,
        deadline=time.perf_counter() + 25,
    )
    result = single_case("case", case_file, case_file, args=args)
    assert result.status == JudgeStatus.TLE
    judge.assert_not_called()


def test_checker_deadline(case_file: pathlib.Path):
    # `special_judge` splits the checker with `shlex.split`.
    checker = shlex.join(SLEEP)

    with pytest.raises(VerificationTimeoutError):
        special_judge(
            checker,
            "",
            input_path=case_file,
            expected_output_path=case_file,
            deadline=soon(),
        )


def test_single_case_passes_deadline_to_checker(
    mocker: MockerFixture, case_file: pathlib.Path
):
    judge = mocker.patch(
        "competitive_verifier.oj.oj_test.special_judge", return_value=True
    )
    deadline = time.perf_counter() + 20
    args = OjTestArguments(
        command=PASS,
        problem=Provider(pathlib.Path("checker")),
        tle=None,
        mle=None,
        error=None,
        deadline=deadline,
    )
    result = single_case("case", case_file, case_file, args=args)
    assert result.status == JudgeStatus.AC
    assert judge.call_args.kwargs["deadline"] == deadline
