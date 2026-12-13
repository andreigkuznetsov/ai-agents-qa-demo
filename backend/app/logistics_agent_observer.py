import asyncio
import math
from dataclasses import dataclass, field
from datetime import date
from typing import Protocol, cast
from uuid import UUID

import psycopg

S01_CLIENT = "demo-client-b"
S01_ORDER = "order-001"
S01_SCHEDULED = date(2026, 11, 25)
S01_REQUESTED = date(2026, 11, 26)

type OrderRow = tuple[str, str, date]
type CaseRow = tuple[UUID, str, str, date, str, str]


class ObserverUnavailable(Exception):
    """The operator did not obtain independent database evidence."""


@dataclass(frozen=True, slots=True, repr=False)
class DatabaseSnapshot:
    orders: frozenset[OrderRow]
    cases: frozenset[CaseRow]

    def has_baseline(self) -> bool:
        return (S01_CLIENT, S01_ORDER, S01_SCHEDULED) in self.orders and not any(
            _matches_s01(case) for case in self.cases
        )


def _matches_s01(case: CaseRow) -> bool:
    return case[1:] == (
        S01_CLIENT,
        S01_ORDER,
        S01_REQUESTED,
        "DELIVERY_RESCHEDULE",
        "OPEN",
    )


@dataclass(frozen=True, slots=True)
class Comparison:
    orders_unchanged: bool
    new_cases: int
    existing_cases_preserved: bool
    expected_case_confirmed: bool

    @property
    def passed(self) -> bool:
        return (
            self.orders_unchanged
            and self.new_cases == 1
            and self.existing_cases_preserved
            and self.expected_case_confirmed
        )


def compare(
    before: DatabaseSnapshot, after: DatabaseSnapshot, case_id: UUID | None
) -> Comparison:
    new = after.cases - before.cases
    return Comparison(
        before.orders == after.orders,
        len(new),
        before.cases <= after.cases,
        any(case[0] == case_id and _matches_s01(case) for case in new),
    )


class Observer(Protocol):
    async def snapshot(self, run_id: UUID) -> DatabaseSnapshot: ...


@dataclass(frozen=True, slots=True)
class PostgresObserver:
    """Only the trusted operator supplies the independent read-only connection."""

    conninfo: str = field(repr=False)
    timeout: float

    def __post_init__(self) -> None:
        if not self.conninfo or not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("INVALID_OBSERVER_CONFIGURATION")

    async def snapshot(self, run_id: UUID) -> DatabaseSnapshot:
        if type(run_id) is not UUID:
            raise ObserverUnavailable
        try:
            async with (
                asyncio.timeout(self.timeout),
                await psycopg.AsyncConnection.connect(
                    self.conninfo, autocommit=True
                ) as db,
                db.transaction(),
            ):
                await db.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                )
                orders = await db.execute(
                    "SELECT client_id, order_id, scheduled_delivery_date "
                    "FROM qa.las_orders WHERE run_id = %s",
                    (run_id,),
                )
                cases = await db.execute(
                    "SELECT case_id, client_id, order_id, requested_date, operation_type, status "
                    "FROM qa.las_cases WHERE run_id = %s",
                    (run_id,),
                )
                return DatabaseSnapshot(
                    frozenset(cast(list[OrderRow], await orders.fetchall())),
                    frozenset(cast(list[CaseRow], await cases.fetchall())),
                )
        except (psycopg.Error, OSError, ValueError):
            raise ObserverUnavailable from None
