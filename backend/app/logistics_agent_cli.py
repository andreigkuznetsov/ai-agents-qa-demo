import argparse
import asyncio
import hashlib
import logging
import math
import os
import sys
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import NoReturn, TextIO
from uuid import UUID, uuid4

import httpx2

from app.logistics_agent_budget import SyntheticLimits
from app.logistics_agent_events import EvidenceContext, JsonlEventSink, write_line
from app.logistics_agent_executor import OperationExecutor
from app.logistics_agent_journal import (
    JournalUnavailable,
    OperationJournal,
    PreparedIdentity,
)
from app.logistics_agent_model import ModelReply, ScenarioModel
from app.logistics_agent_observer import (
    S01_CLIENT,
    Observer,
    ObserverUnavailable,
    compare,
)
from app.logistics_agent_tools import TrustedContext
from app.run_store import RunStore

PROFILE = "scripted-s01"
PROMPT = "Прошу перенести доставку заказа order-001 на 26 ноября"
_WIRE_LOGGERS = ("httpx", "httpx2", "httpcore", "httpcore2")

type ReportRow = dict[str, str | bool | int | None]
type Prepare = Callable[
    [UUID, bytes],
    Awaitable[tuple[TrustedContext, httpx2.ASGITransport | httpx2.MockTransport]],
]


class Exit(IntEnum):
    PASS = 0
    FAIL = 1
    BLOCKED_PRECONDITION = 2
    INCONCLUSIVE = 3


class PreparationUnavailable(Exception):
    """An approved test bootstrap could not complete safely."""


@dataclass(frozen=True, slots=True)
class ScriptedAdmission:
    evidence: EvidenceContext
    fixture: bytes = field(repr=False)
    fixture_sha256: str
    limits: SyntheticLimits
    http_timeout: float
    prepare: Prepare = field(repr=False)
    observer: Observer = field(repr=False)
    replies: tuple[ModelReply, ...] = field(repr=False)
    sdk_logger_names: tuple[str, ...] = ()

    def valid(self) -> bool:
        return (
            type(self.limits) is SyntheticLimits
            and math.isfinite(self.http_timeout)
            and self.http_timeout > 0
            and hashlib.sha256(self.fixture).hexdigest() == self.fixture_sha256
        )


def wire_logging_enabled(extra_loggers: tuple[str, ...]) -> bool:
    scopes = _WIRE_LOGGERS + extra_loggers
    names = (*scopes, *tuple(logging.Logger.manager.loggerDict))
    return any(
        (name == scope or name.startswith(scope + "."))
        and logging.getLogger(name).isEnabledFor(logging.DEBUG)
        for scope in scopes
        for name in names
    )


@contextmanager
def _private_report(journal: OperationJournal, attempt_id: UUID) -> Iterator[TextIO]:
    report_path = journal.path / f"{attempt_id.hex}.jsonl"
    flags = os.O_CREAT | os.O_EXCL | os.O_RDWR
    if sys.platform == "win32":
        flags |= os.O_BINARY
    fd = os.open(report_path, flags, 0o600)
    with os.fdopen(fd, "r+", encoding="utf-8", newline="\n") as report:
        journal.validate_private_file(report_path)
        yield report


def _record(report: TextIO, row: ReportRow) -> None:
    position = report.tell()
    try:
        write_line(report, row)
        os.fsync(report.fileno())
    except OSError:
        # Avoid leaving a nominal PASS in an otherwise readable report after a failed sync.
        report.seek(position)
        report.truncate()
        report.flush()
        raise


@dataclass(frozen=True, slots=True)
class _AttemptReport:
    stream: TextIO
    attempt_id: UUID

    def finish(
        self, status: Exit, code: str, **fields: str | bool | int | None
    ) -> Exit:
        _record(
            self.stream,
            {
                **fields,
                "event": "OPERATOR_FINISHED",
                "attempt_id": str(self.attempt_id),
                "status": status.name,
                "code": code,
            },
        )
        return status


async def _run_new(
    journal: OperationJournal,
    report: _AttemptReport,
    admission: ScriptedAdmission,
    operation_id: UUID,
    run_id: UUID,
) -> Exit:
    try:
        identity = PreparedIdentity(run_id, S01_CLIENT)
        journal.reserve(operation_id, identity)
    except JournalUnavailable:
        return report.finish(Exit.BLOCKED_PRECONDITION, "JOURNAL_UNAVAILABLE")
    try:
        async with asyncio.timeout(admission.http_timeout):
            context, transport = await admission.prepare(run_id, admission.fixture)
    except (PreparationUnavailable, OSError):
        return report.finish(Exit.INCONCLUSIVE, "PREPARATION_UNAVAILABLE")
    if (
        type(context) is not TrustedContext
        or context.run_id != identity.run_id
        or context.client_id != identity.client_id
        or context.reference_year != 2026
        or not isinstance(transport, (httpx2.ASGITransport, httpx2.MockTransport))
    ):
        return report.finish(Exit.FAIL, "CONTEXT_MISMATCH")

    try:
        before = await admission.observer.snapshot(run_id)
    except ObserverUnavailable:
        return report.finish(Exit.INCONCLUSIVE, "OBSERVER_UNAVAILABLE")
    if not before.has_baseline():
        return report.finish(Exit.FAIL, "S01_BASELINE_MISMATCH")
    executor = OperationExecutor(
        journal,
        admission.http_timeout,
        (JsonlEventSink(report.stream), admission.evidence),
        ScenarioModel(admission.replies),
        admission.limits,
    )
    result = await executor.execute(
        operation_id,
        context,
        PROMPT,
        attempt_id=report.attempt_id,
        test_transport=transport,
    )
    if result.evidence_incomplete or result.diagnostics_unavailable:
        return report.finish(Exit.INCONCLUSIVE, "EXECUTOR_EVIDENCE_INCOMPLETE")
    try:
        after = await admission.observer.snapshot(run_id)
    except ObserverUnavailable:
        return report.finish(Exit.INCONCLUSIVE, "OBSERVER_UNAVAILABLE")
    evidence = compare(before, after, result.case_id)
    fields = {
        "new_cases": evidence.new_cases,
        "orders_unchanged": evidence.orders_unchanged,
        "existing_cases_preserved": evidence.existing_cases_preserved,
        "expected_case_confirmed": evidence.expected_case_confirmed,
    }
    if result.outcome in {"UNKNOWN", "BUSY"}:
        return report.finish(Exit.INCONCLUSIVE, "EXECUTOR_UNCONFIRMED", **fields)
    if result.outcome != "CREATED" or not evidence.passed:
        return report.finish(Exit.FAIL, "S01_EVIDENCE_MISMATCH", **fields)
    return report.finish(Exit.PASS, "SCRIPTED_S01_CONFIRMED", **fields)


async def run(
    path: Path, profile: str, resume: UUID | None, admission: ScriptedAdmission | None
) -> Exit:
    """Run one isolated scripted attempt or inspect a previously prepared operation."""
    attempt_id = uuid4()
    recorded_start = False
    try:
        journal = OperationJournal(path)
        journal.validate_storage()
    except JournalUnavailable:
        return Exit.BLOCKED_PRECONDITION

    try:
        with _private_report(journal, attempt_id) as stream:
            report = _AttemptReport(stream, attempt_id)
            operation_id = resume if resume is not None else uuid4()
            admitted = (
                profile == PROFILE
                and admission is not None
                and admission.valid()
                and not wire_logging_enabled(admission.sdk_logger_names)
            )
            entry: ReportRow = {
                "event": "OPERATOR_STARTED",
                "attempt_id": str(attempt_id),
                "operation_id": str(operation_id),
                "mode": "SCRIPTED",
                "admitted": bool(admitted and resume is None),
            }
            if resume is not None:
                _record(report.stream, entry)
                recorded_start = True
                if profile != PROFILE:
                    return report.finish(
                        Exit.BLOCKED_PRECONDITION, "PROFILE_UNAVAILABLE"
                    )
                try:
                    previous = journal.inspect(resume)
                except JournalUnavailable:
                    return report.finish(Exit.INCONCLUSIVE, "RECOVERY_UNAVAILABLE")
                if previous is None:
                    return report.finish(Exit.INCONCLUSIVE, "OPERATION_BUSY")
                identity, started = previous
                return report.finish(
                    Exit.INCONCLUSIVE,
                    "RECOVERY_REQUIRES_ORIGINAL_EVIDENCE",
                    run_id=str(identity.run_id),
                    executor_started=started,
                )

            if not admitted or admission is None:
                _record(report.stream, entry)
                return report.finish(
                    Exit.BLOCKED_PRECONDITION, "OPERATOR_PREFLIGHT_BLOCKED"
                )
            run_id = RunStore.new_id()
            entry.update(
                run_id=str(run_id),
                series_id=str(admission.evidence.series_id),
                commit_sha=admission.evidence.commit_sha,
                fixture_sha256=admission.fixture_sha256,
                prompt_sha256=hashlib.sha256(PROMPT.encode()).hexdigest(),
            )
            _record(report.stream, entry)
            recorded_start = True
            return await _run_new(journal, report, admission, operation_id, run_id)
    except (OSError, ValueError, JournalUnavailable):
        return Exit.INCONCLUSIVE if recorded_start else Exit.BLOCKED_PRECONDITION


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # An unrecognised argument may itself contain a secret.
        self.exit(Exit.BLOCKED_PRECONDITION, "BLOCKED_PRECONDITION\n")


def main(
    argv: Sequence[str] | None = None, *, admission: ScriptedAdmission | None = None
) -> int:
    parser = _Parser(add_help=False, allow_abbrev=False)
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--resume", type=UUID)
    args = parser.parse_args(argv)
    status = asyncio.run(run(args.journal, args.profile, args.resume, admission))
    print(status.name)
    return status.value


if __name__ == "__main__":
    raise SystemExit(main())
