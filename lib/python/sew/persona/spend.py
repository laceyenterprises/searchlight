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
            db.execute("""CREATE TABLE IF NOT EXISTS grading_dispatch (
                attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
                call_key TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('pending', 'dispatched', 'skipped'))
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS run_cell_attempts (
                attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
                cell_id TEXT NOT NULL
            )""")
            db.execute("""CREATE INDEX IF NOT EXISTS run_cell_attempts_cell
                ON run_cell_attempts (cell_id)""")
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

    @staticmethod
    def _run_balances(db, join, where, parameters=()):
        return {
            arm: (Decimal(spent) / _NANODOLLARS, Decimal(open_usd) / _NANODOLLARS)
            for arm, spent, open_usd in db.execute(
                "SELECT operation, SUM(COALESCE(charged_units, reserved_units)), "
                "SUM(CASE WHEN charged_units IS NULL THEN reserved_units ELSE 0 END) "
                f"FROM attempts {join} WHERE {where} GROUP BY operation",
                parameters,
            )
        }

    def run_cell_balance(self, arm: str, cell_id: str) -> tuple[Decimal, Decimal]:
        """Include all linked charges and reservations, even across a restart."""
        with closing(sqlite3.connect(self.path, timeout=30)) as db:
            balances = self._run_balances(
                db, "JOIN run_cell_attempts ON attempt_id = id",
                "operation = ? AND cell_id = ?", (arm, cell_id),
            )
        return balances.get(arm, (Decimal(0), Decimal(0)))

    @classmethod
    def run_balances(cls, path: Path) -> dict[str, tuple[Decimal, Decimal]]:
        """Read run spend by ledger operation without creating or changing the ledger."""
        with (
            closing(
                sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
            ) as db,
            db,
        ):
            db.execute("BEGIN")
            linked = db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'grading_dispatch'"
            ).fetchone()
            # Historical grading charges lack links and remain in their operation totals.
            where = (
                "NOT EXISTS (SELECT 1 FROM grading_dispatch WHERE attempt_id = id)"
                if linked
                else "1"
            )
            return cls._run_balances(db, "", where)

    def reservation_total(self, attempts: Iterable[int]) -> Decimal:
        """Return the charges or outstanding bounds for a call's linked attempts."""
        attempts = list(attempts)
        balances = self.reservation_balances(attempts)
        return sum((balances[attempt][0] for attempt in attempts), Decimal(0))

    def reservation_balances(self, attempts: Iterable[int]) -> dict[int, tuple[Decimal, bool]]:
        """Read linked costs and skipped dispatch flags in one SQLite snapshot."""
        ids = list(dict.fromkeys(attempts))
        if not ids:
            return {}
        balances = {}
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            db.execute("BEGIN")
            for start in range(0, len(ids), 500):
                batch = ids[start : start + 500]
                placeholders = ", ".join("?" for _ in batch)
                rows = db.execute(
                    "SELECT id, COALESCE(charged_units, reserved_units), state "
                    "FROM attempts LEFT JOIN grading_dispatch ON attempt_id = id "
                    f"WHERE id IN ({placeholders})",
                    batch,
                )
                balances.update(
                    (attempt, (Decimal(units) / _NANODOLLARS, state == "skipped"))
                    for attempt, units, state in rows
                )
        if len(balances) != len(ids):
            raise PersonaError("unknown study spend reservation")
        return balances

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
        self,
        operation: str,
        maximum_usd: USD,
        *,
        arm_max_usd: USD | None = None,
        grading_call: str | None = None,
        run_cell: str | None = None,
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
            attempt = db.execute(
                "INSERT INTO attempts (operation, reserved_units) VALUES (?, ?)",
                (operation, amount),
            ).lastrowid
            if grading_call is not None:
                db.execute(
                    "INSERT INTO grading_dispatch VALUES (?, ?, 'pending')",
                    (attempt, grading_call),
                )
            if run_cell is not None:
                db.execute("INSERT INTO run_cell_attempts VALUES (?, ?)", (attempt, run_cell))
            return attempt

    def begin_grading_dispatch(self, attempt: int) -> None:
        with self._transaction() as db:
            cursor = db.execute(
                "UPDATE grading_dispatch SET state = 'dispatched' "
                "WHERE attempt_id = ? AND state = 'pending'",
                (attempt,),
            )
            if cursor.rowcount != 1:
                raise PersonaError("grading reservation is no longer pending")

    def skip_grading_dispatch(self, attempt: int | None = None) -> None:
        """Release a known unused reservation, or recover pending rows under the run lock."""
        with self._transaction() as db:
            if attempt is None:
                where, parameters = "state = 'pending'", ()
            else:
                where, parameters = "attempt_id = ?", (attempt,)
            db.execute(
                "UPDATE attempts SET charged_units = 0 WHERE charged_units IS NULL "
                f"AND id IN (SELECT attempt_id FROM grading_dispatch WHERE {where})",
                parameters,
            )
            db.execute(
                f"UPDATE grading_dispatch SET state = 'skipped' WHERE {where}", parameters
            )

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
