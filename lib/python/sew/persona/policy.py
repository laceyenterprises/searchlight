"""Identity filtering shared by panel loading and downstream discovery consumers."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from ..schema import SchemaError

FOLLOWER_FLOOR = 10_000
ACTIVE_DAYS = 90

_IDENTIFIER = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_HANDLE = re.compile(r"@?[\w-][\w.-]{0,127}")
_PUBLIC_HOST = re.compile(r"(?:[a-zA-Z0-9-]+\.)+[a-zA-Z]{2,63}")
_PUBLIC_PATH = re.compile(r"(?:/@?[a-zA-Z0-9_~.-]*)*")


class PersonaError(SchemaError):
    """A persona spec, study set or policy file cannot be used as supplied."""


def public_reference_url(value: object) -> bool:
    """Allow simple HTTPS references without URL parameters or contact addresses."""
    if (
        not isinstance(value, str)
        or len(value) > 2048
        or not value.startswith("https://")
    ):
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return bool(
        value == parts.geturl()
        and _PUBLIC_HOST.fullmatch(parts.netloc)
        and _PUBLIC_PATH.fullmatch(parts.path)
        and not parts.query
        and not parts.fragment
        and not {".", ".."}.intersection(parts.path.split("/"))
    )


def identifier(value: object, where: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise PersonaError(f"{where} must be a short lowercase identifier")
    return value


def _normalize_platform(value: object) -> str:
    if isinstance(value, str):
        value = value.strip().casefold()
    return identifier(value, "account platform")


def normalize_handle(value: object, where: str) -> str:
    if not isinstance(value, str) or not _HANDLE.fullmatch(value.strip()):
        raise PersonaError(f"{where} must be a handle, optionally starting with @")
    return value.strip().removeprefix("@").casefold()


def _name_key(value: str) -> str:
    return " ".join(value.casefold().split())


@dataclass(frozen=True)
class PublicAccount:
    platform: str
    handle: str
    followers: int | None = None
    last_public_post: date | None = None
    public_url: str | None = None


@dataclass(frozen=True)
class Creator:
    id: str
    name: str
    public_professional: bool
    accounts: tuple[PublicAccount, ...]

    @property
    def meets_follower_floor(self) -> bool:
        return any(
            account.followers is not None and account.followers >= FOLLOWER_FLOOR
            for account in self.accounts
        )

    @property
    def handles(self) -> frozenset[tuple[str, str]]:
        return frozenset(
            (
                _normalize_platform(account.platform),
                normalize_handle(account.handle, "account handle"),
            )
            for account in self.accounts
        )


@dataclass(frozen=True)
class OptOuts:
    handles: frozenset[str] = frozenset()
    accounts: frozenset[tuple[str, str]] = frozenset()
    names: frozenset[str] = frozenset()

    def matches_handle(self, platform: str, handle: str) -> bool:
        platform = _normalize_platform(platform)
        key = normalize_handle(handle, "account handle")
        return key in self.handles or (platform, key) in self.accounts

    def exclude(
        self, creators: Iterable[Creator]
    ) -> tuple[tuple[Creator, ...], OptOuts]:
        """Drop opted-out identities and carry known account aliases to later stages.

        Resolve shared handles across the whole batch before returning any rows.
        An explicit name entry can suppress a display name when handles are unknown.
        """
        remaining = tuple(creators)
        policy = self
        while True:
            kept = []
            aliases = set(policy.accounts)
            for creator in remaining:
                if _name_key(creator.name) in policy.names or any(
                    policy.matches_handle(platform, handle)
                    for platform, handle in creator.handles
                ):
                    aliases.update(creator.handles)
                else:
                    kept.append(creator)
            remaining = tuple(kept)
            if aliases == policy.accounts:
                return remaining, policy
            policy = OptOuts(policy.handles, frozenset(aliases), policy.names)


def load_optouts(path: Path) -> OptOuts:
    """Read one handle, platform:handle or name:display name per line."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        raise PersonaError("cannot read optout.txt") from None
    handles = set()
    accounts = set()
    names = set()
    for number, line in enumerate(lines, 1):
        value = line.partition("#")[0].strip()
        if not value:
            continue
        where = f"optout.txt line {number}"
        platform, separator, entry = value.partition(":")
        if not separator:
            handles.add(normalize_handle(value, where))
        elif platform == "name":
            if not entry.strip():
                raise PersonaError(f"{where} requires a display name")
            names.add(_name_key(entry))
        else:
            accounts.add((identifier(platform, where), normalize_handle(entry, where)))
    return OptOuts(frozenset(handles), frozenset(accounts), frozenset(names))


def public_discovery_rows(
    creators: Iterable[Creator], optouts: OptOuts
) -> list[dict[str, object]]:
    """Project curated discovery identities to publication-safe name and count rows.

    Supply the full batch before rendering any format so opt-outs can resolve aliases
    across records. Input order determines pseudonyms, after opt-outs are removed.
    """
    visible, _ = optouts.exclude(creators)
    rows = []
    anonymous = 0
    for creator in visible:
        if not creator.public_professional:
            continue
        followers = max(
            (
                account.followers
                for account in creator.accounts
                if account.followers is not None
            ),
            default=None,
        )
        if creator.meets_follower_floor:
            rows.append({"voice": creator.name, "followers": followers})
        else:
            anonymous += 1
            rows.append({"voice": f"voice-{anonymous:02d}", "followers": followers})
    return rows
