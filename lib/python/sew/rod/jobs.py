"""Private SQLite job metadata and operation-scoped budget hooks."""

import hashlib
import json
import os
import sqlite3
import stat
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path
from threading import RLock

from ..insight.receipts import _write_atomic
from ..topic.guards import private_path
from .budget import NO_BUDGET
from .request import RodError
from .retention import MemoryArtifacts

TERMINAL = frozenset({"succeeded", "failed", "cancelled"})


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
            self._hooks.settle()
            self._settled = True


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
                    CREATE TABLE IF NOT EXISTS topics (
                        id TEXT PRIMARY KEY, owner TEXT NOT NULL,
                        record TEXT NOT NULL, draft TEXT
                    );
                """)
        except Exception:
            if hasattr(self, "db"):
                self.db.close()
            os.close(self._lock_fd)
            raise

    def budget_hooks(self, operation, owner, operation_id):
        """Build the budget implementation bound to a single admission."""
        return NO_BUDGET

    def budget_context(self, owner):
        return None

    def hooks(self, operation, owner, operation_id):
        return OperationHooks(self.budget_hooks(operation, owner, operation_id))

    @contextmanager
    def transaction(self):
        with self.lock, self.db:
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

    def visible_jobs(self, owner):
        with self.lock:
            rows = self.db.execute(
                """
                SELECT record FROM jobs
                WHERE owner = ? OR (
                    json_extract(record, '$.retention') = 'standard'
                    AND json_extract(record, '$.sharing') = 'team'
                )
                ORDER BY rowid DESC
                """,
                (owner,),
            ).fetchall()
        return [json.loads(record) for (record,) in rows]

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
