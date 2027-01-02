import datetime as dt
import hashlib
import json
import pathlib
import time
from abc import ABC, abstractmethod
from collections.abc import Iterable
from functools import cached_property
from logging import getLogger
from typing import Literal

from competitive_verifier import git, log
from competitive_verifier.download import download_files as run_download
from competitive_verifier.exec import validate_time_limit
from competitive_verifier.models import (
    FileResult,
    NeedVerification,
    ResultStatus,
    Verification,
    VerificationFile,
    VerificationInput,
    VerificationResult,
    VerificationTimeoutError,
    VerifyCommandResult,
)
from competitive_verifier.models.verification import BaseProblemVerification
from competitive_verifier.resource import try_ulimit_stack
from competitive_verifier.verify.split_state import SplitState

logger = getLogger(__name__)


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).astimezone()


def _check_deadline(current_time: float, deadline: float) -> None:
    if current_time > deadline:
        raise VerificationTimeoutError


def content_hash(files: Iterable[pathlib.Path]) -> str | None:
    """Digest of the paths and contents of ``files``, independent of their order.

    ``None`` if any file can't be read.
    """
    digest = hashlib.sha256()
    for file in sorted(files):
        try:
            content = file.read_bytes()
        except OSError:
            return None
        # Length prefixes preserve field boundaries even when content contains NUL.
        for field in (file.as_posix().encode(), content):
            digest.update(len(field).to_bytes(8, "big"))
            digest.update(field)
    return digest.hexdigest()


ChangeDetection = Literal["timestamp", "hash"]


class InputContainer(ABC):
    verifications: VerificationInput
    verification_time: dt.datetime
    prev_result: VerifyCommandResult | None
    change_detection: ChangeDetection
    split_state: SplitState | None
    download: bool
    default_tle: float | None
    default_mle: float | None

    def __init__(
        self,
        *,
        verifications: VerificationInput,
        verification_time: dt.datetime,
        prev_result: VerifyCommandResult | None,
        split_state: SplitState | None,
        download: bool = True,
        change_detection: ChangeDetection = "timestamp",
        default_tle: float | None = None,
        default_mle: float | None = None,
    ) -> None:
        self.verifications = verifications
        self.verification_time = verification_time
        self.prev_result = prev_result
        self.change_detection = change_detection
        self.split_state = split_state
        self.download = download
        self.default_tle = (
            validate_time_limit(default_tle) if default_tle is not None else None
        )
        self.default_mle = default_mle

    @abstractmethod
    def get_file_timestamp(self, path: pathlib.Path) -> dt.datetime: ...

    def file_content_hash(self, path: pathlib.Path) -> str | None:
        """Digest of the sources and verification settings for the file.

        ``None`` if any dependency is missing.
        """
        if path not in self.verifications.files:
            return None
        source_hash = content_hash(self.verifications.transitive_depends_on[path])
        if source_hash is None:
            return None
        cache_inputs = {
            "source_hash": source_hash,
            "verifications": [
                v.model_dump(mode="json")
                for v in self.verifications.files[path].verification_list
            ],
            "default_tle": self.default_tle,
            "default_mle": self.default_mle,
        }
        return hashlib.sha256(
            json.dumps(cache_inputs, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    def file_testdata_hash(
        self, path: pathlib.Path, *, cached: bool = False
    ) -> str | None:
        """Digest of the expected or cached test data of the file's verifications.

        Ignore checks without test data. Unknown identities retain their position
        without suppressing known hashes. ``None`` if all identities are unknown.
        """
        f = self.verifications.files.get(path)
        if f is None:
            return None
        hashes = [
            v.cached_testdata_hash() if cached else v.testdata_hash()
            for v in f.verification_list
            if isinstance(v, BaseProblemVerification)
        ]
        if all(value is None for value in hashes):
            return None
        return hashlib.sha256(
            json.dumps(hashes, separators=(",", ":")).encode()
        ).hexdigest()

    def file_need_verification(
        self,
        path: pathlib.Path,
        file_result: FileResult,
    ) -> bool:
        if not path.exists():
            return False
        try:
            testdata_hash = self.file_testdata_hash(path)
        except ValueError:
            # A malformed URL must fail verification even with a previous result.
            return True
        if self.change_detection == "timestamp":
            reason = file_result.get_verification_reason(
                base_time=min(self.verification_time, self.get_file_timestamp(path)),
                testdata_hash=testdata_hash,
            )
        elif self.change_detection == "hash":
            reason = file_result.get_verification_reason(
                content_hash=self.file_content_hash(path),
                testdata_hash=testdata_hash,
            )
        else:
            raise AssertionError(f"Unknown change_detection: {self.change_detection}")
        if (
            not reason
            and file_result.testdata_hash is not None
            and file_result.testdata_hash != self.file_testdata_hash(path, cached=True)
        ):
            reason = NeedVerification.TESTDATA_CHANGED
        if reason:
            logger.info("%s needs verification: %s", path, reason.value)
        else:
            logger.info("%s doesn't need verification: %s", path, reason.value)
        return bool(reason)

    @cached_property
    def verification_files(self) -> dict[pathlib.Path, VerificationFile]:
        """List of verification files."""
        return {
            p: f for p, f in self.verifications.files.items() if f.is_verification()
        }

    @cached_property
    def skippable_verification_files(self) -> dict[pathlib.Path, VerificationFile]:
        return {
            p: f
            for p, f in self.verification_files.items()
            if f.is_lightweight_verification()
        }

    @cached_property
    def _verification_candidates(self) -> dict[pathlib.Path, VerificationFile]:
        return {
            p: f
            for p, f in self.verification_files.items()
            if p not in self.skippable_verification_files
        }

    def _without_reusable_results(
        self, files: dict[pathlib.Path, VerificationFile]
    ) -> dict[pathlib.Path, VerificationFile]:
        if self.prev_result is None:
            return files

        previous = self.prev_result.files
        return {
            p: f
            for p, f in files.items()
            if p not in previous or self.file_need_verification(p, previous[p])
        }

    @cached_property
    def remaining_verification_files(self) -> dict[pathlib.Path, VerificationFile]:
        """Files that would need verification here without splitting the work."""
        return self._without_reusable_results(self._verification_candidates)

    @cached_property
    def _assigned_verification_files(self) -> dict[pathlib.Path, VerificationFile]:
        """Assign files before checking caches, which can differ between jobs."""
        if self.split_state is None or self.split_state.size <= 1:
            return self._verification_candidates

        # Keep requests to AOJ and yukicoder in one job to limit server load.
        head: list[tuple[pathlib.Path, VerificationFile]] = []
        remaining: list[tuple[pathlib.Path, VerificationFile]] = []
        for path, file in sorted(self._verification_candidates.items()):
            if self.download and file.is_http_request_verification():
                head.append((path, file))
            else:
                remaining.append((path, file))
        return dict(self.split_state.split(remaining, head=head))

    @cached_property
    def current_verification_files(self) -> dict[pathlib.Path, VerificationFile]:
        """Files assigned to this job that still need verification."""
        return self._without_reusable_results(self._assigned_verification_files)


class BaseVerifier(InputContainer):
    timeout: float
    split_state: SplitState | None

    _result: VerifyCommandResult | None

    def __init__(
        self,
        verifications: VerificationInput,
        *,
        timeout: float,
        default_tle: float | None,
        default_mle: float | None,
        prev_result: VerifyCommandResult | None,
        split_state: SplitState | None,
        download: bool = True,
        verification_time: dt.datetime | None = None,
        change_detection: ChangeDetection = "timestamp",
    ) -> None:
        super().__init__(
            verifications=verifications,
            verification_time=verification_time or _now(),
            prev_result=prev_result,
            split_state=split_state,
            download=download,
            change_detection=change_detection,
            default_tle=default_tle,
            default_mle=default_mle,
        )
        self._input = verifications
        self.timeout = validate_time_limit(timeout)
        self._result = None
        self._testdata_sync_errors: dict[pathlib.Path, Exception] = {}

    def file_need_verification(
        self, path: pathlib.Path, file_result: FileResult
    ) -> bool:
        if path in self._testdata_sync_errors:
            logger.info("%s needs verification: failed to sync test data", path)
            return True
        return super().file_need_verification(path, file_result)

    @property
    def is_first(self) -> bool:
        if not self.split_state:
            return True
        return self.split_state.index == 0

    def _verify_file(
        self,
        p: pathlib.Path,
        f: VerificationFile,
        *,
        deadline: float,
    ) -> FileResult:
        """Run the checks and record hashes only for inputs that stayed unchanged."""
        logger.debug("%r", f)
        file_hash = self.file_content_hash(p)
        testdata_hash = None
        try:
            _check_deadline(time.perf_counter(), deadline)
            self._prepare_testdata(p, f)
            testdata_hash = self.file_testdata_hash(p, cached=True)
        except VerificationTimeoutError:
            verifications = [
                self.create_command_result(ResultStatus.SKIPPED, time.perf_counter())
            ]
            logger.warning("Skip[Timeout]: %s", p)
        except BaseException:
            verifications = [
                self.create_command_result(ResultStatus.FAILURE, time.perf_counter())
            ]
            logger.exception(
                "Failed to download: %s",
                f.verification,
                extra={"github": log.GitHubMessageParams()},
            )
        else:
            verifications = self._enumerate_verifications(p, f, deadline=deadline)
            if testdata_hash != self.file_testdata_hash(p, cached=True):
                testdata_hash = None
                # Also force re-verification when the cases are now unavailable.
                file_hash = None

        if file_hash != self.file_content_hash(p):
            file_hash = None
        return FileResult(
            verifications=verifications,
            content_hash=file_hash,
            testdata_hash=testdata_hash,
        )

    def _enumerate_verifications(
        self,
        p: pathlib.Path,
        f: VerificationFile,
        *,
        deadline: float,
    ) -> list[VerificationResult]:
        verifications = list[VerificationResult]()
        for ve in f.verification_list:
            logger.debug("command=%r", ve)
            prev_time = time.perf_counter()
            try:
                _check_deadline(prev_time, deadline)

                rs, error_message = self.run_verification(ve, deadline=deadline)
                if error_message:
                    logger.error(
                        "%s: %s, verification=%s",
                        error_message,
                        p,
                        ve.model_dump_json(exclude_unset=True),
                        extra={"github": log.GitHubMessageParams(file=p)},
                    )
                verifications.append(
                    self.create_command_result(rs, prev_time, name=ve.name)
                )
            except VerificationTimeoutError:
                logger.warning("Skip[Timeout]: %s, %r", p, ve)
                verifications.append(
                    self.create_command_result(
                        ResultStatus.SKIPPED,
                        prev_time,
                        name=ve.name,
                    )
                )
            except BaseException:
                logger.exception(
                    "Failed to verify: %s, %r",
                    p,
                    ve,
                    extra={"github": log.GitHubMessageParams()},
                )
                verifications.append(
                    self.create_command_result(
                        ResultStatus.FAILURE,
                        prev_time,
                        name=ve.name,
                    )
                )
        return verifications

    def _prepare_testdata(self, path: pathlib.Path, file: VerificationFile) -> None:
        if error := self._testdata_sync_errors.get(path):
            raise error
        if self.download:
            run_download(file, check=True, group_log=False)
            return
        for verification in file.verification_list:
            if not verification.is_testdata_cached():
                raise RuntimeError(
                    f"The test data of {verification} is not downloaded."
                    " Run `competitive-verifier download`."
                )

    def verify(self) -> VerifyCommandResult:
        start_time = time.perf_counter()
        deadline = start_time + self.timeout

        if self.download:
            self.sync_testdata()

        with log.group("current_verification_files"):
            current_verification_files = self.current_verification_files
            logger.info(
                "current_verification_files: %s",
                " ".join(p.as_posix() for p in current_verification_files),
            )
        try_ulimit_stack()

        file_results: dict[pathlib.Path, FileResult] = (
            {
                k: v.model_copy(update={"newest": False})
                for k, v in self.verifications.filtered_files(self.prev_result.files)
                if k.exists()
            }
            if self.prev_result
            else {}
        )

        for p, f in current_verification_files.items():
            with log.group(f"Verify: {p.as_posix()}"):
                file_results[p] = self._verify_file(p, f, deadline=deadline)

        sippable_file_results = self.skippable_results()
        self._result = VerifyCommandResult(
            total_seconds=time.perf_counter() - start_time,
            files=file_results | sippable_file_results,
        )
        return self._result

    def run_verification(
        self,
        verification: Verification,
        *,
        deadline: float = float("inf"),
    ) -> tuple[ResultStatus | VerificationResult, str | None]:
        """Run verification.

        Returns:
            tuple[ResultStatus, Optional[str]]: (Result, error_message)
        """
        if not verification.run_compile_command(deadline=deadline):
            return ResultStatus.FAILURE, "Failed to compile"

        _check_deadline(time.perf_counter(), deadline)

        rs = verification.run(self, deadline=deadline)

        if rs.status != ResultStatus.SUCCESS:
            return rs, "Failed to test"
        return rs, None

    def sync_testdata(self) -> None:
        """Sync test data sources, deferring per-file failures to verification."""
        self._testdata_sync_errors.clear()
        for p, f in self._assigned_verification_files.items():
            self._sync_file_testdata(p, f)

    def _sync_file_testdata(self, path: pathlib.Path, file: VerificationFile) -> None:
        try:
            for verification in file.verification_list:
                verification.sync_testdata()
        except Exception as error:
            self._testdata_sync_errors[path] = error
            logger.exception(
                "Failed to sync test data: %s",
                path,
                extra={"github": log.GitHubMessageParams(file=path)},
            )

    def skippable_results(self) -> dict[pathlib.Path, FileResult]:
        """Run skippable verification."""
        results = dict[pathlib.Path, FileResult]()
        if self.is_first:
            for p, f in self.skippable_verification_files.items():
                logger.info("Start skippable: %s", p)
                file_hash = self.file_content_hash(p)
                testdata_hash = self.file_testdata_hash(p, cached=True)
                verifications = list[VerificationResult]()
                prev_time = time.perf_counter()

                for v in f.verification_list:
                    rs = self.run_verification(v)[0]
                    verifications.append(
                        self.create_command_result(rs, prev_time, name=v.name)
                    )
                if file_hash != self.file_content_hash(p):
                    file_hash = None
                if testdata_hash != self.file_testdata_hash(p, cached=True):
                    testdata_hash = None
                    file_hash = None
                results[p] = FileResult(
                    verifications=verifications,
                    content_hash=file_hash,
                    testdata_hash=testdata_hash,
                    newest=True,
                )
        return results

    def create_command_result(
        self,
        status_or_result: ResultStatus | VerificationResult,
        prev_time: float,
        *,
        name: str | None = None,
    ) -> VerificationResult:
        if isinstance(status_or_result, VerificationResult):
            return status_or_result

        elapsed = time.perf_counter() - prev_time
        return VerificationResult(
            verification_name=name,
            status=status_or_result,
            elapsed=elapsed,
            last_execution_time=self.verification_time,
        )


class Verifier(BaseVerifier):
    use_git_timestamp: bool

    def __init__(
        self,
        verifications: VerificationInput,
        *,
        timeout: float,
        default_tle: float | None,
        default_mle: float | None,
        prev_result: VerifyCommandResult | None,
        split_state: SplitState | None,
        download: bool = True,
        verification_time: dt.datetime | None = None,
        change_detection: ChangeDetection = "timestamp",
        use_git_timestamp: bool,
    ) -> None:
        super().__init__(
            verifications=verifications,
            verification_time=verification_time or _now(),
            prev_result=prev_result,
            split_state=split_state,
            change_detection=change_detection,
            download=download,
            timeout=timeout,
            default_tle=default_tle,
            default_mle=default_mle,
        )
        self.use_git_timestamp = use_git_timestamp

    def get_file_timestamp(self, path: pathlib.Path) -> dt.datetime:
        dependencies = self.verifications.transitive_depends_on[path]

        if self.use_git_timestamp:
            return git.get_commit_time(dependencies)

        timestamp = max(x.stat().st_mtime for x in dependencies)
        system_local_timezone = _now().tzinfo

        # microsecond=0 is required because it's erased in git commit
        return dt.datetime.fromtimestamp(timestamp, tz=system_local_timezone).replace(
            microsecond=0
        )
