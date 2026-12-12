import asyncio
import hashlib
import json
import logging
import os
import stat
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4

import httpx2
import pytest
from kt4_executor_support import private_journal_dir as private_journal_dir
from test_kt4_executor_core import CASE_ID, context, simulator_handler
from test_kt4_executor_policy import LIMITS, STEPS, reply

from app.logistics_agent_cli import (
    PROFILE,
    Exit,
    ScriptedAdmission,
    _private_report,
    main,
    run,
)
from app.logistics_agent_events import AttemptEvent, EvidenceContext, JsonlEventSink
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
    return [
        [json.loads(line) for line in report.read_text(encoding="utf-8").splitlines()]
        for report in sorted(path.glob("*.jsonl"))
    ]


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
    assert "synthetic-private-sink-error" not in capsys.readouterr().err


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
