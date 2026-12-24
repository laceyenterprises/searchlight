"""Private SQLite job metadata and operation-scoped budget hooks."""

import hashlib
import json
import os
import sqlite3
import stat
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from decimal import Decimal
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path
from threading import RLock

from ..insight.receipts import _write_atomic
from ..topic.guards import private_path
from .budget import NO_BUDGET, BudgetContext
from .request import RodError, finite_amount
from .retention import MemoryArtifacts

TERMINAL = frozenset({"succeeded", "failed", "cancelled"})


_AUDIT_FIELDS = ("user", "action", "plan_digest", "cost_usd", "recorded_at", "target")
_AUDIT_SCHEMA = """CREATE TABLE IF NOT EXISTS audit (
    user TEXT NOT NULL, action TEXT NOT NULL, plan_digest TEXT,
    cost_usd REAL, recorded_at TEXT NOT NULL, target TEXT
)"""


def audit_insert(db, user, action, plan_digest=None, cost=None, target=None):
    db.execute(
        f"INSERT INTO audit ({','.join(_AUDIT_FIELDS)}) VALUES (?,?,?,?,?,?)",
        (user, action, plan_digest, cost, now(), target),
    )


@contextmanager
def cli_audit(root, action, target):
    """Audit an offline users-file change made inside this block.

    The CLI can run while the service holds the desk database. Taking its write
    lock before the change means a busy desk refuses the change rather than
    saving it without an audit row.
    """
    with closing(sqlite3.connect(root / "desk.sqlite3", isolation_level=None)) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
            db.execute(_AUDIT_SCHEMA)
        except sqlite3.Error:
            raise RodError(
                "The desk database is busy or unavailable. Nothing was changed."
            ) from None
        try:
            yield
        except BaseException:
            db.execute("ROLLBACK")
            raise
        try:
            audit_insert(db, "local-operator", action, target=target)
            db.execute("COMMIT")
        except sqlite3.Error:
            raise RodError(
                "The user change was saved, but its audit entry could not be written."
            ) from None


def now():
    return datetime.now(UTC).isoformat()


def encode(value):
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))


def owner_id(identity):
    return hashlib.sha256(identity.encode()).hexdigest()


class OperationHooks:
    def __init__(self, hooks):
        self._hooks = hooks
        self._answer = None
        self._settled = False

    def admit(self, amount):
        if self._answer is None:
            self._answer = self._hooks.admit(amount)
        return self._answer

    def call_started(self, call_id):
        self._hooks.call_started(call_id)

    def call_finished(self, call_id, cost):
        self._hooks.call_finished(call_id, cost)

    def settle(self):
        if not self._settled:
            charge = self._hooks.settle()
            self._settled = True
            return charge
        return None


def budget_month():
    return now()[:7]


class Reservation:
    """Each hook writes through the admitting job store's SQLite transaction."""

    def __init__(self, store, operation, owner, identifier, keys):
        self.store = store
        self.owner = owner
        self.keys = keys
        self.identity = (operation, identifier)

    def admit(self, amount):
        with self.store.transaction():
            db = self.store.db
            if db.execute(
                "SELECT 1 FROM budget_operations WHERE operation=? AND id=? AND owner=?",
                (*self.identity, self.owner),
            ).fetchone():
                return True
            per_run, remaining = self.store.budget_limits(self.owner)
            if not finite_amount(amount) or Decimal(str(amount)) > min(
                per_run, remaining
            ):
                return False
            db.execute(
                """INSERT INTO budget_operations(operation,id,owner,keys,cap,receipt)
                   VALUES (?,?,?,?,?,?)""",
                (
                    *self.identity,
                    self.owner,
                    self.keys,
                    str(amount),
                    encode(
                        {
                            "cost_usd": "0",
                            "in_flight": [],
                            "cost_unknown": False,
                        }
                    ),
                ),
            )
            return True

    @staticmethod
    def read_receipt(raw):
        try:
            data = json.loads(raw)
            cost = Decimal(data["cost_usd"])
            calls = data["in_flight"]
            unknown = data["cost_unknown"]
            if (
                not cost.is_finite()
                or cost < 0
                or not isinstance(calls, list)
                or any(not isinstance(call, str) for call in calls)
                or type(unknown) is not bool
            ):
                return None
            return cost, set(calls), unknown
        except (TypeError, ValueError, KeyError, ArithmeticError):
            return None

    def _open(self):
        return self.store.db.execute(
            """SELECT cap,receipt FROM budget_operations
               WHERE operation=? AND id=? AND owner=? AND settled_month IS NULL""",
            (*self.identity, self.owner),
        ).fetchone()

    def _record(self, cost, calls, unknown):
        self.store.db.execute(
            "UPDATE budget_operations SET receipt=? WHERE operation=? AND id=? AND owner=?",
            (
                encode(
                    {
                        "cost_usd": str(cost),
                        "in_flight": sorted(calls),
                        "cost_unknown": unknown,
                    }
                ),
                *self.identity,
                self.owner,
            ),
        )

    def call_started(self, call_id):
        with self.store.transaction():
            row = self._open()
            if row and (receipt := self.read_receipt(row[1])) is not None:
                cost, calls, unknown = receipt
                self._record(cost, calls | {call_id}, unknown)

    def call_finished(self, call_id, cost):
        with self.store.transaction():
            row = self._open()
            if row and (receipt := self.read_receipt(row[1])) is not None:
                recorded, calls, unknown = receipt
                if call_id in calls:
                    known = finite_amount(cost)
                    self._record(
                        recorded + Decimal(str(cost)) if known else recorded,
                        calls - {call_id},
                        unknown or not known,
                    )

    def interrupt(self, recoverable=()):
        row = self._open()
        if row and (receipt := self.read_receipt(row[1])) is not None:
            cost, calls, _ = receipt
            pending = calls.intersection(recoverable)
            if pending != calls:
                self._record(cost, pending, True)

    def settle(self):
        with self.store.transaction():
            row = self._open()
            if row is None:
                return None
            cap, raw = row
            receipt = self.read_receipt(raw)
            charge = (
                cap if receipt is None or receipt[1] or receipt[2] else str(receipt[0])
            )
            self.store.db.execute(
                """UPDATE budget_operations SET charged_usd=?, settled_month=?
                   WHERE operation=? AND id=? AND owner=?""",
                (charge, budget_month(), *self.identity, self.owner),
            )
            return float(charge)


def prepare_state_root(root):
    root = Path(root).expanduser()
    private_path(root)
    error = "The desk state requires a desk-owned directory with mode 0700."
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if info.st_uid != os.geteuid():
                raise RodError(error)
            if stat.S_IMODE(info.st_mode) != 0o700:
                os.fchmod(fd, 0o700)
        finally:
            os.close(fd)
    except OSError:
        raise RodError(error) from None
    return private_path(root)


class JobStore:
    def __init__(self, root):
        self.root = prepare_state_root(root)
        self._lock_fd = os.open(
            self.root / "desk.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        try:
            flock(self._lock_fd, LOCK_EX | LOCK_NB)
        except OSError:
            os.close(self._lock_fd)
            raise RodError("The research desk state is already open.") from None
        self.lock = RLock()
        self.artifacts = MemoryArtifacts()
        self.accounts = None
        try:
            self.db = sqlite3.connect(
                self.root / "desk.sqlite3", check_same_thread=False
            )
            with self.db:
                self.db.executescript("""
                    CREATE TABLE IF NOT EXISTS jobs (
                        id TEXT PRIMARY KEY, owner TEXT NOT NULL,
                        record TEXT NOT NULL, plan TEXT
                    );
                    CREATE INDEX IF NOT EXISTS jobs_by_owner ON jobs(owner);
                    CREATE INDEX IF NOT EXISTS jobs_team_shared
                        ON jobs(json_extract(record, '$.sharing'))
                        WHERE json_extract(record, '$.retention') = 'standard'
                        AND json_extract(record, '$.sharing') = 'team';
                    CREATE TABLE IF NOT EXISTS topics (
                        id TEXT PRIMARY KEY, owner TEXT NOT NULL,
                        record TEXT NOT NULL, draft TEXT
                    );
                    CREATE TABLE IF NOT EXISTS budget_operations (
                        operation TEXT NOT NULL, id TEXT NOT NULL, owner TEXT NOT NULL,
                        keys TEXT NOT NULL, cap TEXT NOT NULL, receipt TEXT,
                        settled_month TEXT, charged_usd TEXT,
                        PRIMARY KEY (operation, id)
                    );
                    CREATE INDEX IF NOT EXISTS budget_by_owner_month
                        ON budget_operations(owner, settled_month);
                """)
                self.db.execute(_AUDIT_SCHEMA)
        except Exception:
            if hasattr(self, "db"):
                self.db.close()
            os.close(self._lock_fd)
            raise

    def budget_hooks(self, operation, owner, operation_id, keys="host"):
        """Build the budget implementation bound to a single admission."""
        reservation = Reservation(self, operation, owner, operation_id, keys)
        if self.accounts is None:
            # Single-user mode admits nothing, but a reservation opened before a
            # switch from proxy mode must still meter and settle.
            with self.lock:
                if reservation._open() is None:
                    return NO_BUDGET
        return reservation

    def _user(self, owner):
        if self.accounts is not None:
            return next(
                (
                    user
                    for user in self.accounts.users().values()
                    if owner_id(user.login) == owner
                ),
                None,
            )
        return None

    def budget_totals(self, owner):
        with self.lock:
            amounts = self.db.execute(
                """SELECT keys,cap,charged_usd FROM budget_operations
                   WHERE owner=? AND (settled_month IS NULL OR settled_month=?)""",
                (owner, budget_month()),
            ).fetchall()
        spent = {"host": Decimal(0), "byok": Decimal(0)}
        reserved = Decimal(0)
        for keys, cap, charged in amounts:
            if charged is None:
                reserved += Decimal(cap)
            else:
                spent[keys] += Decimal(charged)
        return spent, reserved

    def budget_limits(self, owner, *, user=None):
        user = user or self._user(owner)
        if user is None or user.role == "viewer":
            return Decimal(0), Decimal(0)
        spent, reserved = self.budget_totals(owner)
        return (
            Decimal(str(user.per_run_usd)),
            max(
                Decimal(0),
                Decimal(str(user.monthly_usd)) - sum(spent.values()) - reserved,
            ),
        )

    def budget_context(self, owner, *, user=None):
        if self.accounts is not None:
            limit, remaining = self.budget_limits(owner, user=user)
            return BudgetContext(float(limit), float(remaining))
        return None

    def hooks(self, operation, owner, operation_id, keys="host"):
        return OperationHooks(self.budget_hooks(operation, owner, operation_id, keys))

    def interrupt_calls(self, recoverable=None):
        rows = self.db.execute(
            "SELECT operation,id,owner,keys FROM budget_operations WHERE settled_month IS NULL"
        ).fetchall()
        for operation, identifier, owner, keys in rows:
            pending = (
                (recoverable or {}).get(identifier, ()) if operation == "run" else ()
            )
            Reservation(self, operation, owner, identifier, keys).interrupt(pending)

    def audit(self, owner, action, plan_digest=None, cost=None, target=None):
        try:
            user = self._user(owner)
        except RodError:
            user = None
        actor = (
            user.login if user else ("single-user" if self.accounts is None else owner)
        )
        audit_insert(self.db, actor, action, plan_digest, cost, target)

    def audit_entries(self):
        with self.lock:
            rows = self.db.execute(
                f"SELECT {','.join(_AUDIT_FIELDS)} FROM audit ORDER BY rowid DESC LIMIT 50"
            ).fetchall()
        return [dict(zip(_AUDIT_FIELDS, row)) for row in rows]

    @contextmanager
    def transaction(self):
        with self.lock:
            if self.db.in_transaction:
                yield
            else:
                with self.db:
                    self.db.execute("BEGIN IMMEDIATE")
                    yield

    def rows(self, table, identifier=None):
        if table == "jobs":
            query = "SELECT id, owner, record, plan FROM jobs"
        else:
            query = "SELECT id, owner, record, draft FROM topics"
        with self.lock:
            rows = self.db.execute(
                query if identifier is None else query + " WHERE id=?",
                () if identifier is None else (identifier,),
            ).fetchall()
        return [
            (key, owner, json.loads(record), json.loads(content) if content else None)
            for key, owner, record, content in rows
        ]

    def visible_jobs(self, owner, *, limit, before):
        # Fetch up to one extra row from each visibility class. Reading the
        # bounded candidates separately lets each query use its own index.
        with self.lock:
            owned = (
                self.db.execute(
                    """SELECT rowid, record FROM jobs
                   WHERE owner = ? AND rowid < ? ORDER BY rowid DESC LIMIT ?""",
                    (owner, before, limit + 1),
                ).fetchall()
                if owner is not None
                else []
            )
            shared = self.db.execute(
                """SELECT rowid, record FROM jobs INDEXED BY jobs_team_shared
                   WHERE rowid < ?
                   AND json_extract(record, '$.retention') = 'standard'
                   AND json_extract(record, '$.sharing') = 'team'
                   AND owner IS NOT ?
                   ORDER BY rowid DESC LIMIT ?""",
                (before, owner, limit + 1),
            ).fetchall()
        rows = sorted(owned + shared, reverse=True)
        cursor = rows[limit - 1][0] if len(rows) > limit else None
        return [json.loads(record) for _, record in rows[:limit]], cursor

    def put_job(self, owner, record, plan):
        self.db.execute(
            "INSERT INTO jobs VALUES (?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET record=excluded.record, plan=excluded.plan",
            (
                record["id"],
                owner,
                encode(record),
                encode(plan) if plan is not None else None,
            ),
        )

    def put_topic(self, owner, record, draft=None):
        self.db.execute(
            "INSERT INTO topics VALUES (?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET record=excluded.record, draft=excluded.draft",
            (
                record["id"],
                owner,
                encode(record),
                encode(draft) if draft is not None else None,
            ),
        )

    def run_dir(self, run_id):
        return self.root / "runs" / run_id

    def save_receipt(self, run_id, receipt):
        path = self.run_dir(run_id) / "receipt.json"
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write_atomic(path, encode(receipt).encode(), private=True)

    def receipt(self, receipt):
        return asdict(receipt)

    def close(self):
        self.artifacts.close()
        self.db.close()
        os.close(self._lock_fd)
