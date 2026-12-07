"""Identity filtering shared by panel loading and downstream discovery consumers."""

from __future__ import annotations

import logging
import re
import unicodedata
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
_NAME_HASH = re.compile(r"[#\ufe5f\uff03]")
# Treat blank Hangul fillers as space only when looking for comment boundaries.
_COMMENT_SPACING = str.maketrans({char: " " for char in "\u115f\u1160\u3164\uffa0"})
_LOGGER = logging.getLogger(__name__)
# Unicode 17.0.0 DerivedCoreProperties.txt, Default_Ignorable_Code_Point.
_DEFAULT_IGNORABLE = re.compile(
    "[\u00ad\u034f\u061c\u115f-\u1160\u17b4-\u17b5\u180b-\u180f"
    "\u200b-\u200f\u202a-\u202e\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff"
    "\uffa0\ufff0-\ufff8\U0001bca0-\U0001bca3\U0001d173-\U0001d17a"
    "\U000e0000-\U000e0fff]"
)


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


def _strip_identity_formatting(value: str) -> str:
    value = _DEFAULT_IGNORABLE.sub("", value)
    return "".join(char for char in value if unicodedata.category(char) != "Cf")


def _identity_text(value: str) -> str:
    return unicodedata.normalize("NFKC", _strip_identity_formatting(value))


def normalize_handle(value: object, where: str) -> str:
    if isinstance(value, str):
        cleaned = _strip_identity_formatting(value)
        normalized = unicodedata.normalize("NFKC", cleaned).strip()
        # Some valid handle characters expand to non-word characters in NFKC.
        if _HANDLE.fullmatch(normalized) or _HANDLE.fullmatch(cleaned.strip()):
            return normalized.removeprefix("@").casefold()
    raise PersonaError(f"{where} must be a handle, optionally starting with @")


def _name_key(value: object) -> str:
    if not isinstance(value, str):
        raise PersonaError("creator name must be text")
    return " ".join(_identity_text(value).casefold().split())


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
        account = (
            _normalize_platform(platform),
            normalize_handle(handle, "account handle"),
        )
        return self._matches_account(account)

    def _matches_account(self, account: tuple[str, str]) -> bool:
        _, handle = account
        return handle in self.handles or account in self.accounts

    def matches_name(self, name: object) -> bool:
        return isinstance(name, str) and _name_key(name) in self.names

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
                name = _name_key(creator.name)
                accounts = creator.handles
                if name in policy.names or any(map(policy._matches_account, accounts)):
                    aliases.update(accounts)
                else:
                    kept.append(creator)
            remaining = tuple(kept)
            if aliases == policy.accounts:
                return remaining, policy
            policy = OptOuts(policy.handles, frozenset(aliases), policy.names)


def load_optouts(path: Path) -> OptOuts:
    """Read handles, platform:handle, name:display name or name=exact name."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        raise PersonaError("cannot read optout.txt") from None
    handles = set()
    accounts = set()
    names = set()
    for number, line in enumerate(lines, 1):
        value = line.strip()
        exact_name = value.startswith("name=")
        if not exact_name and not value.startswith("name:"):
            value = value.partition("#")[0].strip()
        if not value:
            continue
        where = f"optout.txt line {number}"
        platform, separator, entry = value.partition("=" if exact_name else ":")
        if not separator:
            handles.add(normalize_handle(value, where))
        elif platform == "name":
            name = _name_key(entry)
            if not name:
                raise PersonaError(f"{where} requires a display name")
            names.add(name)
            if exact_name:
                continue
            # A literal hash can appear before the actual legacy comment.
            prefixes = set()
            for marker in _NAME_HASH.finditer(entry):
                prefix = entry[: marker.start()]
                boundary = _identity_text(prefix.translate(_COMMENT_SPACING))
                if boundary[-1:].isspace() and (key := _name_key(prefix)):
                    prefixes.add(key)
            if prefixes:
                names.update(prefixes)
                _LOGGER.warning(
                    "%s also matches legacy comment prefixes; use name= for an exact name",
                    where,
                )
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
