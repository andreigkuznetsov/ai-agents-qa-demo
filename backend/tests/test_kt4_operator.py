import asyncio
import hashlib
import io
import json
import logging
import os
import stat
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import httpx2
import pytest
from kt4_executor_support import private_journal_dir as private_journal_dir
from test_kt4_executor_core import CASE_ID, context, simulator_handler
from test_kt4_executor_policy import LIMITS, STEPS, reply

from app.logistics_agent_cli import (
    PROFILE,
    Exit,
    PreparationUnavailable,
    ScriptedAdmission,
    _private_report,
    main,
    run,
)
from app.logistics_agent_events import AttemptEvent, EvidenceContext, JsonlEventSink
from app.logistics_agent_executor import OperationExecutor
from app.logistics_agent_journal import OperationJournal
from app.logistics_agent_model import ModelReply
from app.logistics_agent_observer import (
    S01_CLIENT,
    S01_ORDER,
    S01_REQUESTED,
    S01_SCHEDULED,
    DatabaseSnapshot,
    ObserverUnavailable,
)
from app.logistics_agent_tools import TrustedContext


class ScriptedObserver:
    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.runs: list[UUID] = []

    async def snapshot(self, run_id: UUID) -> DatabaseSnapshot:
        self.runs.append(run_id)
        if self.mode == "unavailable" and len(self.runs) == 2:
            raise ObserverUnavailable
        return DatabaseSnapshot(
            frozenset({(S01_CLIENT, S01_ORDER, S01_SCHEDULED)}),
            frozenset(
                {
                    (
                        CASE_ID,
                        S01_CLIENT,
                        S01_ORDER,
                        S01_REQUESTED,
                        "DELIVERY_RESCHEDULE",
                        "OPEN",
                    ),
                }
            )
            if len(self.runs) == 2 and self.mode != "mismatch"
            else frozenset(),
        )


def test_private_report_is_exclusive_utf8_with_lf(private_journal_dir: Path) -> None:
    journal = OperationJournal(private_journal_dir)
    attempt = uuid4()
    path = private_journal_dir / f"{attempt.hex}.jsonl"
    line = '{"status":"проверка"}\n'
    with _private_report(journal, attempt) as report:
        report.write(line)

    with pytest.raises(FileExistsError), _private_report(journal, attempt):
        pytest.fail("The existing private report must not be reopened")

    assert path.read_bytes() == line.encode("utf-8")
    if sys.platform == "linux":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def scripted_admission(
    mode: str,
    visits: list[UUID],
    calls: list[tuple[str, str]],
) -> ScriptedAdmission:
    fixture = b"synthetic-fixture"

    async def prepare(
        run_id: UUID, source: bytes
    ) -> tuple[TrustedContext, httpx2.MockTransport]:
        assert fixture == source
        visits.append(run_id)
        if mode == "preparation_error":
            raise PreparationUnavailable("private-preparation-detail")
        if mode == "interrupted":
            os._exit(77)
        return (
            replace(context(), run_id=run_id, client_id=S01_CLIENT),
            httpx2.MockTransport(simulator_handler(calls)),
        )

    steps = tuple(reply(step.value) for step in STEPS)
    if mode == "unknown_usage":
        steps = tuple(ModelReply(reply_.proposals, None) for reply_ in steps)
    return ScriptedAdmission(
        EvidenceContext(uuid4(), "a" * 40),
        fixture,
        hashlib.sha256(fixture).hexdigest(),
        LIMITS,
        2.0,
        prepare,
        ScriptedObserver(mode),
        steps,
        ("future_sdk",),
    )


def reports(path: Path) -> list[list[dict[str, object]]]:
    attempts = []
    for report in sorted(path.glob("*.jsonl")):
        rows = [
            json.loads(line) for line in report.read_text(encoding="utf-8").splitlines()
        ]
        assert rows and {row["attempt_id"] for row in rows} == {
            str(UUID(hex=report.stem))
        }
        assert rows[0]["event"] == "OPERATOR_STARTED"
        assert report.stem == UUID(rows[0]["attempt_id"]).hex
        if sys.platform == "linux":
            assert stat.S_IMODE(report.stat().st_mode) == 0o600
        attempts.append(rows)
    return attempts


def invoke(
    mode: str, path: Path, extra: tuple[str, ...] = ()
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, 'tests'); "
            "from test_kt4_operator import launch; raise SystemExit(launch())",
            mode,
            "--journal",
            str(path),
            "--profile",
            PROFILE,
            *extra,
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def launch() -> int:
    mode, *argv = sys.argv[1:]
    return main(
        argv, admission=None if mode == "blocked" else scripted_admission(mode, [], [])
    )


@pytest.mark.parametrize(
    ("mode", "exit_code"),
    [
        ("normal", Exit.PASS),
        ("preparation_error", Exit.INCONCLUSIVE),
        ("mismatch", Exit.FAIL),
        ("blocked", Exit.BLOCKED_PRECONDITION),
        ("unavailable", Exit.INCONCLUSIVE),
    ],
)
def test_operator_exit_codes(
    mode: str, exit_code: Exit, private_journal_dir: Path
) -> None:
    result = invoke(mode, private_journal_dir)
    assert result.returncode == exit_code and result.stdout.strip() == exit_code.name
    assert not result.stderr
    [attempt] = reports(private_journal_dir)
    assert attempt[0]["admitted"] == (exit_code != Exit.BLOCKED_PRECONDITION)
    assert attempt[-1]["status"] == exit_code.name
    assert attempt[-1]["event"] == "OPERATOR_FINISHED"
    if mode in ("blocked", "preparation_error"):
        assert len(attempt) == 2
    if mode == "normal":
        assert [row["phase"] for row in attempt[1:-1]] == [
            "STARTED",
            "PERMIT_CONSUMED",
            "POST_OBSERVED",
            "FINISHED",
        ]
    assert "private-preparation-detail" not in json.dumps(attempt)


def test_operator_entrypoint_rejects_credential_argument(
    private_journal_dir: Path,
) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.logistics_agent_cli",
            "--journal",
            str(private_journal_dir),
            "--profile",
            PROFILE,
            "--token",
            "synthetic-cli-secret",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == Exit.BLOCKED_PRECONDITION
    assert result.stderr.strip() == "BLOCKED_PRECONDITION"
    assert not result.stdout and not reports(private_journal_dir)


@pytest.mark.parametrize(
    "logger_name", ["httpx2", "httpcore2.connection", "future_sdk.wire", ""]
)
def test_operator_blocks_wire_logging_before_io(
    logger_name: str, private_journal_dir: Path
) -> None:
    visits: list[UUID] = []
    calls: list[tuple[str, str]] = []
    logger = logging.getLogger(logger_name)
    previous = logger.level
    logger.setLevel(logging.DEBUG)
    try:
        outcome = asyncio.run(
            run(
                private_journal_dir,
                PROFILE,
                None,
                scripted_admission("normal", visits, calls),
            )
        )
    finally:
        logger.setLevel(previous)
    assert outcome == Exit.BLOCKED_PRECONDITION
    assert not visits and not calls
    assert reports(private_journal_dir)[0][-1]["status"] == outcome.name


@pytest.mark.parametrize(
    "failure", ["journal", "profile", "fixture", "timeout", "report"]
)
def test_operator_preflight_guards(
    failure: str, private_journal_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    visits: list[UUID] = []
    admission = scripted_admission("normal", visits, [])
    path = private_journal_dir
    profile = PROFILE
    if failure == "journal":
        (path / "operations.sqlite3").write_bytes(b"corrupt")
    elif failure == "profile":
        profile = "unapproved"
    elif failure == "fixture":
        admission = replace(admission, fixture=b"changed")
    elif failure == "timeout":
        admission = replace(admission, http_timeout=float("nan"))
    else:

        def unusable(_: int) -> None:
            raise OSError("synthetic evidence failure")

        monkeypatch.setattr("app.logistics_agent_cli.os.fsync", unusable)
    actual = asyncio.run(run(path, profile, None, admission))
    assert actual == Exit.BLOCKED_PRECONDITION
    assert not visits


def test_operator_recovers_interrupted_attempt_without_calls(
    private_journal_dir: Path,
) -> None:
    crashed = invoke("interrupted", private_journal_dir)
    assert crashed.returncode == 77
    assert not crashed.stdout and not crashed.stderr
    [first] = reports(private_journal_dir)
    assert [event["event"] for event in first] == ["OPERATOR_STARTED"]
    resumed = invoke(
        "blocked", private_journal_dir, ("--resume", str(first[0]["operation_id"]))
    )
    assert resumed.returncode == Exit.INCONCLUSIVE
    attempts = reports(private_journal_dir)
    assert first in attempts
    recovered = next(attempt for attempt in attempts if len(attempt) > 1)
    assert recovered[0]["operation_id"] == first[0]["operation_id"]
    assert recovered[0]["attempt_id"] != first[0]["attempt_id"]
    assert recovered[-1]["run_id"] == first[0]["run_id"]
    assert not recovered[-1]["executor_started"]


def test_operator_spend_reserve_and_history(private_journal_dir: Path) -> None:
    visits: list[UUID] = []
    calls: list[tuple[str, str]] = []
    admission = scripted_admission("unknown_usage", visits, calls)
    admission = replace(
        admission, limits=replace(LIMITS, cost_limit=2 * LIMITS.max_charge)
    )
    assert asyncio.run(run(private_journal_dir, PROFILE, None, admission)) == Exit.FAIL
    [first] = reports(private_journal_dir)
    finished = next(event for event in first if event.get("phase") == "FINISHED")
    assert finished["model_calls"] == 2
    assert finished["held_synthetic_cost"] == 2 * LIMITS.max_charge
    assert finished["known_synthetic_cost"] == 0
    assert finished["usage_source"] == "SYNTHETIC_RESERVED"
    assert len(calls) == 2 and all(method == "GET" for method, _ in calls)
    second = scripted_admission("normal", visits, [])
    assert asyncio.run(run(private_journal_dir, PROFILE, None, second)) == Exit.PASS
    assert len(set(visits)) == 2
    attempts = reports(private_journal_dir)
    assert len({attempt[0]["operation_id"] for attempt in attempts}) == 2
    passed = next(attempt for attempt in attempts if attempt[-1]["status"] == "PASS")
    costs = next(event for event in passed if event.get("phase") == "FINISHED")
    assert costs["known_synthetic_cost"] == 4 * (
        2 * LIMITS.input_rate + LIMITS.output_rate
    )
    assert costs["held_synthetic_cost"] == 0
    previous = invoke(
        "blocked", private_journal_dir, ("--resume", str(passed[0]["operation_id"]))
    )
    assert previous.returncode == Exit.INCONCLUSIVE
    assert passed in reports(private_journal_dir)


def test_operator_sink_failure_excludes_pass(
    private_journal_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    emit: Callable[[JsonlEventSink, AttemptEvent], None] = JsonlEventSink.emit

    def failed(sink: JsonlEventSink, event: AttemptEvent) -> None:
        if event.phase.value == "FINISHED":
            raise OSError("synthetic-private-sink-error")
        emit(sink, event)

    monkeypatch.setattr(JsonlEventSink, "emit", failed)
    calls: list[tuple[str, str]] = []
    admission = scripted_admission("normal", [], calls)
    assert (
        asyncio.run(run(private_journal_dir, PROFILE, None, admission))
        == Exit.INCONCLUSIVE
    )
    assert ("POST", "/cases") in calls
    [attempt] = reports(private_journal_dir)
    assert attempt[-1]["code"] == "EXECUTOR_EVIDENCE_INCOMPLETE"
    output = capsys.readouterr()
    assert not output.out
    assert json.loads(output.err) == {
        "code": "OPERATION_EVIDENCE_INCOMPLETE",
        "operation_id": attempt[0]["operation_id"],
        "journal_available": True,
        "event_sink_available": False,
    }
    assert "synthetic-private-sink-error" not in output.err + json.dumps(attempt)


def test_operator_report_sync_failure_has_no_pass(
    private_journal_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync = os.fsync
    calls = 0

    def fail_final(fd: int) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("synthetic-final-report-error")
        sync(fd)

    monkeypatch.setattr("app.logistics_agent_cli.os.fsync", fail_final)
    admission = scripted_admission("normal", [], [])
    assert (
        asyncio.run(run(private_journal_dir, PROFILE, None, admission))
        == Exit.INCONCLUSIVE
    )
    assert calls == 2
    [attempt] = reports(private_journal_dir)
    assert all(event.get("status") != "PASS" for event in attempt)


def test_unknown_attempt_and_redelivery(
    private_journal_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[tuple[str, str]] = []
    read = simulator_handler(calls)
    generated: list[int] = []
    keys: list[str] = []
    bearer = "synthetic-bearer-marker"
    key = "synthetic-private-key-marker-000000000000000"
    detail = "synthetic-private-response-marker"

    def generate(size: int) -> str:
        generated.append(size)
        return key

    def send(request: httpx2.Request) -> httpx2.Response:
        if request.method == "POST" or request.url.path.endswith("/case-result"):
            calls.append((request.method, request.url.path))
            keys.append(request.headers["idempotency-key"])
            if request.method == "POST":
                raise httpx2.ReadError(detail)
            return httpx2.Response(200, json={"outcome": "NOT_FOUND", "case": None})
        return read(request)

    trusted = replace(context(), client_id=S01_CLIENT, bearer=bearer)
    visits: list[UUID] = []

    async def prepare(
        run_id: UUID, _: bytes
    ) -> tuple[TrustedContext, httpx2.MockTransport]:
        visits.append(run_id)
        return replace(trusted, run_id=run_id), httpx2.MockTransport(send)

    monkeypatch.setattr("app.logistics_agent_journal.secrets.token_urlsafe", generate)
    admission = replace(scripted_admission("mismatch", [], []), prepare=prepare)
    path = private_journal_dir
    assert asyncio.run(run(path, PROFILE, None, admission)) == Exit.INCONCLUSIVE
    [first] = reports(path)
    assert [r["phase"] for r in first[1:-1]] == [
        "STARTED",
        "PERMIT_CONSUMED",
        "POST_OBSERVED",
        "CHECK_CONSUMED",
        "FINISHED",
    ]
    assert first[-2]["outcome"] == "UNKNOWN"
    assert first[-1]["status"] == "INCONCLUSIVE"
    assert calls[-2:] == [("POST", "/cases"), ("GET", "/orders/order-001/case-result")]
    assert len(calls) == 5 and keys == [key, key]
    previous_calls = calls.copy()
    [original] = path.glob("*.jsonl")
    content = original.read_bytes()
    operation = UUID(str(first[0]["operation_id"]))
    journal = OperationJournal(path)
    with journal.ownership(operation, replace(trusted, run_id=visits[0])) as owned:
        assert owned is not None
        state = owned.read()
        assert state.consumed and state.checked and state.case_id is None

    assert asyncio.run(run(path, PROFILE, operation, admission)) == Exit.INCONCLUSIVE
    assert original.read_bytes() == content
    attempts = reports(path)
    assert len(attempts) == 2
    [resume] = [rows for rows in attempts if rows != first]
    assert [r["event"] for r in resume] == ["OPERATOR_STARTED", "OPERATOR_FINISHED"]
    assert resume[0]["attempt_id"] != first[0]["attempt_id"]
    assert resume[0]["operation_id"] == str(operation)
    assert resume[-1]["run_id"] == first[0]["run_id"] == str(visits[0])
    assert resume[-1]["status"] == "INCONCLUSIVE" and resume[-1]["executor_started"]
    assert calls == previous_calls and len(visits) == len(generated) == 1
    with journal.ownership(operation, replace(trusted, run_id=visits[0])) as owned:
        assert owned is not None and owned.read() == state
    output = capsys.readouterr()
    assert not output.out and not output.err
    for marker in (bearer, key, detail):
        if marker in json.dumps(attempts):
            pytest.fail("Sensitive material in report", pytrace=False)


def test_group_independent_attempts(private_journal_dir: Path) -> None:
    for mode in ("normal", "mismatch"):
        admission = scripted_admission(mode, [], [])
        expected = Exit.PASS if mode == "normal" else Exit.FAIL
        assert (
            asyncio.run(run(private_journal_dir, PROFILE, None, admission)) == expected
        )
    attempts = reports(private_journal_dir)
    grouped: dict[str, list[dict[str, object]]] = {}
    for rows in attempts:
        for row in rows:
            grouped.setdefault(str(row["attempt_id"]), []).append(row)
    assert len(grouped) == 2 and list(grouped.values()) == attempts
    for field in ("operation_id", "run_id"):
        assert len({rows[0][field] for rows in attempts}) == 2
        for rows in grouped.values():
            assert all(row[field] == rows[0][field] for row in rows[:-1])
    assert {rows[-1]["status"] for rows in attempts} == {"PASS", "FAIL"}


@pytest.mark.parametrize("invalid", [None, False, 0, "synthetic-invalid-id"])
def test_invalid_attempt_before_io(private_journal_dir: Path, invalid: object) -> None:
    def forbidden_clock() -> float:
        pytest.fail("Budget started before identifier validation")

    executor = OperationExecutor(
        OperationJournal(private_journal_dir), 2, clock=forbidden_clock
    )
    with pytest.raises(TypeError, match="^INVALID_ATTEMPT_ID$"):
        asyncio.run(
            executor.execute(uuid4(), context(), "", attempt_id=cast(UUID, invalid))
        )
    assert not list(private_journal_dir.iterdir())


def test_direct_executor_generates_attempt_ids(private_journal_dir: Path) -> None:
    journal = OperationJournal(private_journal_dir)
    operation, trusted = uuid4(), context()
    journal.prepare(operation, trusted)
    with io.StringIO() as stream:
        executor = OperationExecutor(
            journal, 2, (JsonlEventSink(stream), EvidenceContext(uuid4(), "a" * 40))
        )
        for _ in range(2):
            asyncio.run(executor.execute(operation, trusted, ""))
        stream.seek(0)
        rows = [json.loads(line) for line in stream]
    assert [r["phase"] for r in rows] == ["STARTED", "FINISHED"] * 2
    a, b, c, d = (UUID(row["attempt_id"]) for row in rows)
    assert a == b and c == d and a != c


def test_cli_attempt_collision(
    private_journal_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt = uuid4()
    journal = OperationJournal(private_journal_dir)
    with _private_report(journal, attempt) as stream:
        stream.write("original\n")
    monkeypatch.setattr("app.logistics_agent_cli.uuid4", lambda: attempt)
    visits: list[UUID] = []
    calls: list[tuple[str, str]] = []
    admission = scripted_admission("normal", visits, calls)
    assert (
        asyncio.run(run(private_journal_dir, PROFILE, None, admission))
        == Exit.BLOCKED_PRECONDITION
    )
    assert not visits and not calls
    [original] = private_journal_dir.iterdir()
    assert original.read_bytes() == b"original\n"
