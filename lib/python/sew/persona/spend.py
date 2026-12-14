"""Shared, durable reservations for a persona study's paid stages."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .policy import PersonaError

USD = str | float | Decimal | int
_NANODOLLARS = 1_000_000_000


def _units(usd: USD) -> int:
    try:
        value = Decimal(str(usd))
        if value.is_finite() and 0 <= value <= 1_000_000_000:
            scaled = value * _NANODOLLARS
            if scaled == int(scaled):
                return int(scaled)
    except InvalidOperation:
        pass
    raise PersonaError("invalid USD amount (use up to nine decimal places)")


def _reservation_units(maximum_usd: USD) -> int:
    amount = _units(maximum_usd)
    if amount == 0:
        raise PersonaError("billable attempts require a positive cost bound")
    return amount


class StudyLedger:
    """One ledger per study directory, shared across dates, stages and processes.

    A reservation ID identifies one attempt. Failed or interrupted attempts keep
    their full reservation until an actual charge (including zero) is known.
    """

    def __init__(self, run_dir: Path, *, max_usd: USD):
        cap = _units(max_usd)
        run_dir.mkdir(parents=True, exist_ok=True)
        self.path = run_dir / "spend.sqlite3"
        with self._transaction() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS cap (id INTEGER PRIMARY KEY CHECK (id = 1), units INTEGER NOT NULL)"
            )
            db.execute("INSERT OR IGNORE INTO cap VALUES (1, ?)", (cap,))
            if db.execute("SELECT units FROM cap").fetchone()[0] != cap:
                raise PersonaError("--max-usd must match the existing study spend cap")
            db.execute("""CREATE TABLE IF NOT EXISTS attempts (
                id INTEGER PRIMARY KEY,
                operation TEXT NOT NULL,
                reserved_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                reserved_units INTEGER NOT NULL,
                charged_units INTEGER
            )""")
        self._cap = cap

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            db.execute("PRAGMA synchronous = FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _committed(db: sqlite3.Connection) -> int:
        return db.execute(
            "SELECT COALESCE(SUM(COALESCE(charged_units, reserved_units)), 0) FROM attempts"
        ).fetchone()[0]

    def total(self) -> Decimal:
        """Known charges plus outstanding reservations, in USD."""
        with self._transaction() as db:
            return Decimal(self._committed(db)) / _NANODOLLARS

    def reservation_total(self, attempts: Iterable[int]) -> Decimal:
        """Return the charges or outstanding bounds for a call's linked attempts."""
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            total = 0
            for attempt in attempts:
                row = db.execute(
                    "SELECT COALESCE(charged_units, reserved_units) FROM attempts WHERE id = ?",
                    (attempt,),
                ).fetchone()
                if row is None:
                    raise PersonaError("unknown study spend reservation")
                total += row[0]
        return Decimal(total) / _NANODOLLARS

    def bind(self, key: str, value: str) -> None:
        """Pin an immutable study input alongside the approved cap."""
        with self._transaction() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS identity (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            db.execute("INSERT OR IGNORE INTO identity VALUES (?, ?)", (key, value))
            if (
                db.execute(
                    "SELECT value FROM identity WHERE key = ?", (key,)
                ).fetchone()[0]
                != value
            ):
                raise PersonaError("study identity does not match the existing ledger")

    def reserve(
        self, operation: str, maximum_usd: USD, *, arm_max_usd: USD | None = None
    ) -> int | None:
        """Return the durable attempt ID, or None if the bound does not fit."""
        amount = _reservation_units(maximum_usd)
        with self._transaction() as db:
            if self._committed(db) + amount > self._cap:
                return None
            if db.execute(
                "SELECT 1 FROM attempts WHERE operation = ? AND charged_units > reserved_units LIMIT 1",
                (operation,),
            ).fetchone():
                return None
            if arm_max_usd is not None:
                arm_total = db.execute(
                    "SELECT COALESCE(SUM(COALESCE(charged_units, reserved_units)), 0) "
                    "FROM attempts WHERE operation = ?",
                    (operation,),
                ).fetchone()[0]
                if arm_total + amount > _units(arm_max_usd):
                    return None
            return db.execute(
                "INSERT INTO attempts (operation, reserved_units) VALUES (?, ?)",
                (operation, amount),
            ).lastrowid

    def settle(self, attempt: int, actual_usd: USD) -> None:
        amount = _units(actual_usd)
        with self._transaction() as db:
            row = db.execute(
                "SELECT reserved_units, charged_units FROM attempts WHERE id = ?",
                (attempt,),
            ).fetchone()
            if row is None:
                raise PersonaError("unknown study spend reservation")
            bound, charged = row
            if charged is not None and amount != charged:
                raise PersonaError("study spend reservation was already reconciled")
            db.execute(
                "UPDATE attempts SET charged_units = ? WHERE id = ?", (amount, attempt)
            )
        if amount > bound:
            raise PersonaError("reconciled charge exceeded its reservation")
