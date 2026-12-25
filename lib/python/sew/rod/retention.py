"""Receipt-only persistence and owner-scoped, process-local artifacts."""

from __future__ import annotations

import copy
import json
import sqlite3
import time
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from threading import RLock, Timer
from uuid import uuid4

from ..insight.receipts import _write_atomic
from ..topic.guards import private_path
from .request import finite_amount

TOKEN_KINDS = ("input", "output", "reasoning", "cached_input", "cache_write")


class MemoryArtifacts:
    """Store drafts, plans, confirm tokens and reports by authenticated owner."""

    def __init__(self, *, clock=time.monotonic):
        self._clock = clock
        self._lock = RLock()
        self._entries = {}
        self._timer = None

    def put(self, owner, artifact_id, value, *, ttl=3600):
        with self._lock:
            self._entries[artifact_id] = (
                owner,
                self._clock() + ttl,
                copy.deepcopy(value),
            )
            if self._timer is None:
                self._schedule(ttl)

    def get(self, owner, artifact_id):
        return self.get_with_ttl(owner, artifact_id)[0]

    def get_with_ttl(self, owner, artifact_id):
        with self._lock:
            entry = self._entries.get(artifact_id)
            if entry is not None and entry[0] == owner:
                remaining = entry[1] - self._clock()
                if remaining > 0:
                    return copy.deepcopy(entry[2]), remaining
            return None, None

    def discard(self, owner, artifact_id):
        with self._lock:
            entry = self._entries.get(artifact_id)
            if entry is not None and entry[0] == owner:
                self._entries.pop(artifact_id)

    def _schedule(self, delay):
        self._timer = Timer(delay, self._expire)
        self._timer.daemon = True
        self._timer.start()

    def _expire(self):
        with self._lock:
            now = self._clock()
            self._entries = {
                key: entry for key, entry in self._entries.items() if entry[1] > now
            }
            self._timer = None
            if self._entries:
                self._schedule(min(entry[1] for entry in self._entries.values()) - now)

    def close(self):
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._entries.clear()


def _now():
    return datetime.now(UTC).isoformat()


@dataclass(repr=False)
class Receipt:
    """Built from validated setup ids, numeric metering and fixed status values."""

    setups: tuple[str, ...]
    run_id: str = field(default_factory=lambda: uuid4().hex, init=False)
    started_at: str = field(default_factory=_now, init=False)
    finished_at: str | None = field(default=None, init=False)
    status: str = field(default="running", init=False)
    reason: str | None = field(default=None, init=False)
    tokens: dict = field(default_factory=dict, init=False)
    zdr_basis: dict = field(default_factory=dict, init=False)
    collection_fees: list = field(default_factory=list, init=False)
    calls: list = field(default_factory=list, init=False)
    cost_usd: float = field(default=0.0, init=False)
    cost_unknown: bool = field(default=False, init=False)

    def meter(self, cost, tokens):
        if finite_amount(cost):
            self.cost_usd += cost
        else:
            self.cost_unknown = True
        for kind in TOKEN_KINDS:
            count = tokens.get(kind)
            if type(count) is int and count >= 0:
                self.tokens[kind] = self.tokens.get(kind, 0) + count

    def finish(self, reason=None):
        self.reason = reason
        self.status = "failed" if reason else "succeeded"
        self.finished_at = _now()


class PrivateRunStore:
    """Persist only receipt fields. Initialize once per desk process."""

    def __init__(self, root, *, clock=time.monotonic):
        self._root = private_path(root)
        self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._db = self._root / "private-runs.sqlite3"
        self.artifacts = MemoryArtifacts(clock=clock)
        self._lock = RLock()
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS receipts (run_id TEXT PRIMARY KEY, status TEXT NOT NULL, receipt TEXT NOT NULL)"
            )
            db.execute(
                """UPDATE receipts SET status='failed', receipt=json_set(receipt,
                           '$.reason', 'not_resumable', '$.status', 'failed', '$.finished_at', ?) WHERE status='running'""",
                (_now(),),
            )
        # SQLite remains authoritative if a single mirror cannot be repaired.
        with closing(self._connect()) as db:
            for run_id, receipt in db.execute("SELECT run_id, receipt FROM receipts"):
                try:
                    path = self._root / "runs" / run_id / "receipt.json"
                    try:
                        if path.read_bytes() == receipt.encode("utf-8"):
                            continue
                    except FileNotFoundError:
                        pass
                    self._mirror(run_id, receipt)
                except OSError:
                    continue

    def _connect(self):
        return sqlite3.connect(self._db)

    def _mirror(self, run_id, text):
        runs = self._root / "runs"
        runs.mkdir(mode=0o700, exist_ok=True)
        run_dir = runs / run_id
        run_dir.mkdir(mode=0o700, exist_ok=True)
        _write_atomic(run_dir / "receipt.json", text.encode("utf-8"), private=True)

    def save(self, receipt: Receipt):
        text = json.dumps(asdict(receipt), allow_nan=False, sort_keys=True)
        with self._lock:
            with closing(self._connect()) as db, db:
                db.execute(
                    """INSERT INTO receipts VALUES (?, ?, ?)
                              ON CONFLICT(run_id) DO UPDATE SET status=excluded.status, receipt=excluded.receipt""",
                    (receipt.run_id, receipt.status, text),
                )
            self._mirror(receipt.run_id, text)

    def close(self):
        self.artifacts.close()
