"""Private desk enrollment shared by the service and the operator CLI."""

import os
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from fcntl import LOCK_EX, flock

from ..insight.receipts import _write_atomic
from .request import RodError, decode_json, finite_amount

USER_ROLES = ("researcher", "viewer", "admin")
DEFAULT_BUDGETS = {"monthly_usd": 50, "per_run_usd": 5}


@dataclass(frozen=True)
class User:
    login: str
    role: str
    monthly_usd: float
    per_run_usd: float

    def __post_init__(self):
        if (
            not isinstance(self.login, str)
            or not 0 < len(self.login) <= 512
            or any(not char.isprintable() or char.isspace() for char in self.login)
        ):
            raise RodError("Provide a valid login.")
        if self.role not in USER_ROLES:
            raise RodError("Choose researcher, viewer or admin.")
        if not all(map(finite_amount, (self.monthly_usd, self.per_run_usd))):
            raise RodError("Budget caps must be finite and non-negative.")


def read_document(path):
    try:
        value = decode_json(path.read_bytes())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        raise RodError("Could not read desk settings.") from None
    if not isinstance(value, dict):
        raise RodError("Invalid desk settings.")
    return value


def write_document(path, value):
    from .jobs import encode

    _write_atomic(path, encode(value).encode(), private=True)


class Accounts:
    def __init__(self, root, defaults):
        self.path = root / "users.json"
        self.defaults = {**DEFAULT_BUDGETS, **defaults}

    def users(self):
        try:
            return {
                login: User(login, **record)
                for login, record in read_document(self.path).items()
            }
        except TypeError:
            raise RodError("Invalid desk users file.") from None

    def candidate(self, login):
        return User(login, "researcher", **self.defaults)

    @contextmanager
    def _edit(self):
        fd = os.open(
            self.path.with_suffix(".lock"),
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
        )
        try:
            flock(fd, LOCK_EX)
            users = self.users()
            original = users.copy()
            yield users
            if users != original:
                rows = {}
                for login, user in users.items():
                    row = asdict(user)
                    del row["login"]
                    rows[login] = row
                write_document(self.path, rows)
        finally:
            os.close(fd)

    def enroll(self, candidate):
        """Return the enrolled user and whether this call added it."""
        with self._edit() as users:
            added = candidate.login not in users
            return users.setdefault(candidate.login, candidate), added

    def add(self, login, role, caps, *, actor=None):
        user = User(login, role, **(self.defaults | caps))
        with self._edit() as users:
            self._require_admin(users, actor)
            if login in users:
                raise RodError("The login is already enrolled.")
            users[login] = user
        return user

    def update(self, login, changes, *, actor):
        with self._edit() as users:
            self._require_admin(users, actor)
            if login not in users:
                raise RodError("The login is not enrolled.")
            current = users[login]
            changes = asdict(current) | changes
            user = User(**changes)
            if (
                current.role == "admin"
                and user.role != "admin"
                and not any(
                    other.role == "admin"
                    for name, other in users.items()
                    if name != login
                )
            ):
                raise RodError("At least one admin must remain.")
            users[login] = user
        return user

    @staticmethod
    def _require_admin(users, actor):
        if actor is not None and (actor not in users or users[actor].role != "admin"):
            raise RodError("An enrolled admin is required.")
