"""Admin-managed attestations for named host credentials."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime

from ..topic.guards import private_path
from .credentials import HOSTS
from .deployment import Attestation
from .request import RodError


class AttestationStore:
    """Store host-account statements; callers authorize the administering user."""

    def __init__(self, path):
        self._path = private_path(path)
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS host_attestations (
                provider TEXT NOT NULL, account TEXT NOT NULL, attested_by TEXT NOT NULL,
                attested_at TEXT NOT NULL, revoked INTEGER NOT NULL, note TEXT NOT NULL,
                PRIMARY KEY (provider, account))""")
            db.execute("""CREATE TABLE IF NOT EXISTS host_account_bindings (
                credential TEXT PRIMARY KEY, provider TEXT NOT NULL,
                account TEXT NOT NULL, key_digest TEXT NOT NULL)""")

    def _connect(self):
        return sqlite3.connect(self._path)

    def attest(self, provider, account, *, admin, note, binding=None):
        if provider not in HOSTS or any(
            not isinstance(value, str) or not value.strip()
            for value in (account, admin, note)
        ):
            raise RodError(
                "An attestation requires a provider, named host account, admin and note."
            )
        now = datetime.now(UTC).isoformat()
        with closing(self._connect()) as db, db:
            db.execute(
                """INSERT INTO host_attestations VALUES (?, ?, ?, ?, 0, ?)
                ON CONFLICT(provider, account) DO UPDATE SET attested_by=excluded.attested_by,
                attested_at=excluded.attested_at, revoked=0, note=excluded.note""",
                (provider, account, admin, now, note),
            )

            if binding is not None:
                credential, digest = binding
                db.execute(
                    """INSERT INTO host_account_bindings VALUES (?,?,?,?)
                    ON CONFLICT(credential) DO UPDATE SET provider=excluded.provider,
                    account=excluded.account,key_digest=excluded.key_digest""",
                    (credential, provider, account, digest),
                )

    def bindings(self):
        with closing(self._connect()) as db:
            return db.execute(
                "SELECT credential,account,key_digest FROM host_account_bindings"
            ).fetchall()

    def revoke(self, provider, account):
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE host_attestations SET revoked=1 WHERE provider=? AND account=?",
                (provider, account),
            )
            db.execute(
                "DELETE FROM host_account_bindings WHERE provider=? AND account=?",
                (provider, account),
            )

    def list(self):
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM host_attestations ORDER BY provider, account"
            )
            return tuple(
                Attestation(provider, account, admin, now, bool(revoked), note)
                for provider, account, admin, now, revoked, note in rows
            )
