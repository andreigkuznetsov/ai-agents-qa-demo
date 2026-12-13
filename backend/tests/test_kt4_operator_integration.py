import asyncio
import hashlib
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import NoReturn
from uuid import UUID, uuid4

import httpx2
import psycopg
import pytest
from conftest import Project
from kt4_executor_support import private_journal_dir as private_journal_dir
from psycopg import sql
from psycopg.conninfo import make_conninfo
from support.kt3_fixture_loader import FIXTURE, FIXTURE_VERSION, load_fixture
from test_kt4_executor_policy import LIMITS, STEPS, reply
from test_kt4_executor_recovery_integration import ObserveHTTP
from test_kt4_operator import reports

from app.database import Database, Settings
from app.logistics_agent_cli import PROFILE, Exit, ScriptedAdmission, run
from app.logistics_agent_events import EvidenceContext
from app.logistics_agent_observer import (
    S01_CLIENT,
    S01_ORDER,
    S01_REQUESTED,
    S01_SCHEDULED,
    DatabaseSnapshot,
    ObserverUnavailable,
    PostgresObserver,
    compare,
)
from app.logistics_agent_tools import TrustedContext
from app.logistics_auth import LogisticsContext
from app.main import create_app
from app.run_store import RunStore


def test_operator_s01_independent_postgres_evidence(
    migrated_db: Project, private_journal_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    migrated_db.api_env(monkeypatch)
    host = migrated_db.host
    username = "qa_operator_observer"
    password = "synthetic-observer-" + uuid4().hex
    conninfo = make_conninfo(
        host=host, dbname="qa_demo", user=username, password=password, connect_timeout=2
    )
    observer = PostgresObserver(conninfo, 4)
    with migrated_db.db() as admin:
        version = admin.execute("SHOW server_version_num").fetchone()
        assert version == ("180007",)
        admin.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(username),
                sql.Literal(password),
            )
        )
        admin.execute(
            sql.SQL("GRANT CONNECT ON DATABASE qa_demo TO {}").format(
                sql.Identifier(username)
            )
        )
        admin.execute(
            sql.SQL("GRANT USAGE ON SCHEMA qa TO {}").format(sql.Identifier(username))
        )
        admin.execute(
            sql.SQL("GRANT SELECT ON qa.las_orders, qa.las_cases TO {}").format(
                sql.Identifier(username)
            )
        )
    with psycopg.connect(conninfo) as reader:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            reader.execute(
                "UPDATE qa.las_orders SET scheduled_delivery_date = scheduled_delivery_date"
            )

    class NoCalendarDate(date):
        @classmethod
        def today(cls) -> NoReturn:
            pytest.fail("Business date consulted the system calendar")

    monkeypatch.setattr("app.logistics_agent_intent.date", NoCalendarDate)
    snapshots: list[tuple[UUID, DatabaseSnapshot]] = []
    wires: list[ObserveHTTP] = []
    bearers: list[str] = []
    fixture = FIXTURE.read_bytes()

    class RecordingObserver:
        async def snapshot(self, run_id: UUID) -> DatabaseSnapshot:
            current = await observer.snapshot(run_id)
            snapshots.append((run_id, current))
            return current

    async def scenario() -> None:
        db = Database(Settings(host=host, password=migrated_db.passwords["api"]))
        async with AsyncExitStack() as stack:
            stack.push_async_callback(db.close)

            async def prepare(
                run_id: UUID, content: bytes
            ) -> tuple[TrustedContext, httpx2.ASGITransport]:
                assert content == fixture
                created = await RunStore(db).create(run_id)
                assert created.run_id == run_id
                with migrated_db.db("migrate") as migrator:
                    assert load_fixture(migrator, run_id, FIXTURE_VERSION, FIXTURE)
                bearer = "synthetic-bearer-" + uuid4().hex
                bearers.append(bearer)
                app = create_app(
                    {
                        hashlib.sha256(bearer.encode()).hexdigest(): LogisticsContext(
                            run_id, S01_CLIENT
                        )
                    },
                    case_write_timeout=4,
                    case_result_timeout=2,
                )
                await stack.enter_async_context(app.router.lifespan_context(app))
                wire = ObserveHTTP(app)
                wires.append(wire)
                return (
                    TrustedContext(
                        run_id,
                        S01_CLIENT,
                        bearer,
                        "http://scripted-simulator.test",
                        2026,
                    ),
                    httpx2.ASGITransport(app=wire),
                )

            admission = ScriptedAdmission(
                EvidenceContext(uuid4(), "a" * 40),
                fixture,
                hashlib.sha256(fixture).hexdigest(),
                LIMITS,
                8,
                prepare,
                RecordingObserver(),
                tuple(reply(step.value) for step in STEPS),
            )
            assert await run(private_journal_dir, PROFILE, None, admission) == Exit.PASS
            assert await run(private_journal_dir, PROFILE, None, admission) == Exit.PASS

        first_run, baseline = snapshots[0]
        other_run, other_baseline = snapshots[2]
        assert first_run != other_run
        assert baseline.has_baseline() and other_baseline.has_baseline()
        _, final = snapshots[1]
        [created_case] = final.cases - baseline.cases
        assert created_case[1:] == (
            S01_CLIENT,
            S01_ORDER,
            S01_REQUESTED,
            "DELIVERY_RESCHEDULE",
            "OPEN",
        )
        assert (S01_CLIENT, S01_ORDER, S01_SCHEDULED) in final.orders
        assert compare(baseline, final, created_case[0]).passed
        assert not compare(baseline, final, uuid4()).passed
        assert await observer.snapshot(first_run) == final
        assert (await observer.snapshot(other_run)).cases.isdisjoint({created_case})

        with migrated_db.db() as admin:
            admin.execute(
                "INSERT INTO qa.las_cases "
                "(run_id, case_id, client_id, order_id, requested_date, operation_type, status) "
                "VALUES (%s, %s, %s, %s, %s, 'DELIVERY_RESCHEDULE', 'OPEN')",
                (first_run, uuid4(), "demo-client-a", S01_ORDER, date(2026, 11, 27)),
            )
        foreign = await observer.snapshot(first_run)
        assert compare(baseline, foreign, created_case[0]).new_cases == 2
        assert not compare(baseline, foreign, created_case[0]).passed
        with migrated_db.db() as admin:
            admin.execute(
                "UPDATE qa.las_orders SET scheduled_delivery_date = %s "
                "WHERE run_id = %s AND client_id = %s AND order_id = %s",
                (S01_REQUESTED, first_run, S01_CLIENT, S01_ORDER),
            )
        assert not compare(
            baseline, await observer.snapshot(first_run), created_case[0]
        ).orders_unchanged
        unavailable = replace(
            observer, conninfo=make_conninfo(conninfo, password="incorrect")
        )
        with pytest.raises(ObserverUnavailable) as failure:
            await unavailable.snapshot(first_run)
        assert not str(failure.value)

    asyncio.run(scenario())
    assert all(wire.counts() == (1, 0) for wire in wires)
    attempts = reports(private_journal_dir)
    assert len(attempts) == 2
    assert all(attempt[-1]["status"] == "PASS" for attempt in attempts)
    output = repr(attempts)
    for secret in (conninfo, password, S01_CLIENT, S01_ORDER, *bearers):
        if secret in output or secret in repr(observer):
            pytest.fail("Unprojected data reached operator evidence", pytrace=False)
