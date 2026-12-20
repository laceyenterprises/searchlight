"""Shared validation for structured persona evidence."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urlsplit

from ..policy import OptOuts, PersonaError, PublicAccount, normalize_handle
from .evidence import _valid_value


@dataclass(frozen=True)
class Record:
    task: str
    persona_or_subject: str
    field: str
    value: bool | int | str
    as_of: str
    source_url: str
    via: str


@dataclass(frozen=True)
class PostRecord(Record):
    published_at: str | None
    time_precision: str


@dataclass(frozen=True)
class TrapHit:
    reason: str
    field: str


@dataclass(frozen=True)
class Cost:
    usd: float
    credits: float | None
    basis: str


@dataclass
class ArmResult:
    records: list[Record] = field(default_factory=list)
    traps: list[TrapHit] = field(default_factory=list)
    cost: Cost | None = None

    def extend(self, other: ArmResult) -> None:
        for record in other.records:
            if record not in self.records:
                self.records.append(record)
        self.traps.extend(other.traps)


def obj(value: object) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def rows(value: object) -> list[Mapping]:
    return (
        [row for row in value if isinstance(row, Mapping)]
        if isinstance(value, list)
        else []
    )


def handle(value: object) -> str | None:
    try:
        return normalize_handle(value, "evidence handle")
    except PersonaError:
        return None


def opted_out(optouts: OptOuts, platform: str, account_handle: str) -> bool:
    return optouts.matches_handle(platform, account_handle) or (
        platform == "x" and optouts.matches_handle("twitter", account_handle)
    )


# Only public profile and permalink patterns are allowed back into evidence.
_HOSTS = {
    "x.com": "x",
    "twitter.com": "x",
    "linkedin.com": "linkedin",
    "youtube.com": "youtube",
    "github.com": "github",
    "bsky.app": "bluesky",
}
_PROFILE = {
    "x": ("x.com", r"/([\w-]+)"),
    "linkedin": ("www.linkedin.com", r"/in/([\w-]+)"),
    "youtube": ("www.youtube.com", r"/@([\w.-]+)"),
    "github": ("github.com", r"/([\w-]+)"),
    "bluesky": ("bsky.app", r"/profile/([\w.-]+)"),
}
_X_RESERVED = frozenset(
    {
        "about",
        "account",
        "compose",
        "download",
        "explore",
        "hashtag",
        "home",
        "i",
        "intent",
        "jobs",
        "login",
        "logout",
        "messages",
        "notifications",
        "privacy",
        "search",
        "settings",
        "share",
        "signup",
        "tos",
    }
)


def web_parts(value: object) -> tuple[str, str]:
    if not isinstance(value, str) or any(ch.isspace() for ch in value):
        return "", ""
    try:
        parts = urlsplit(value)
        if parts.scheme == "https" and parts.netloc.lower() == parts.hostname:
            return parts.hostname.removeprefix("www."), parts.path.rstrip("/")
    except ValueError:
        pass
    return "", ""


def profile(value: object) -> tuple[str, str, str] | None:
    host, path = web_parts(value)
    platform = _HOSTS.get(host)
    if platform:
        canonical_host, pattern = _PROFILE[platform]
        match = re.fullmatch(pattern, path, re.ASCII | re.IGNORECASE)
        if match and (account_handle := handle(match[1])):
            if platform == "x" and account_handle in _X_RESERVED:
                return None
            canonical_path = path[: match.start(1)].lower() + account_handle
            return platform, account_handle, f"https://{canonical_host}{canonical_path}"
    return None


def account_url(platform: str, account_handle: str) -> str | None:
    prefixes = {
        "x": "https://x.com/",
        "linkedin": "https://www.linkedin.com/in/",
        "github": "https://github.com/",
        "youtube": "https://www.youtube.com/@",
        "bluesky": "https://bsky.app/profile/",
    }
    prefix = prefixes.get(platform)
    found = profile(prefix + account_handle) if prefix else None
    return found[2] if found else None


def post_link(value: object) -> tuple[str, str | None, str] | None:
    host, path = web_parts(value)
    platform = _HOSTS.get(host)
    if platform == "x":
        if match := re.fullmatch(
            r"/i/(?:web/)?status/(\d+)", path, re.ASCII | re.IGNORECASE
        ):
            return platform, None, f"https://x.com/i/status/{match[1]}"
        if match := re.fullmatch(r"/([\w-]+)/status/(\d+)", path, re.ASCII):
            author = match[1].lower()
            if author not in _X_RESERVED:
                return platform, author, f"https://x.com/{author}/status/{match[2]}"
    if platform == "linkedin" and (
        match := re.fullmatch(
            r"/(?:feed/update/urn:li:(activity|ugcPost|share):|posts/[\w%-]+-activity-)(\d+)(?:-[\w]+)?",
            path,
            re.ASCII,
        )
    ):
        return (
            platform,
            None,
            f"https://www.linkedin.com/feed/update/urn:li:{match[1] or 'activity'}:{match[2]}",
        )
    if platform == "bluesky" and (
        match := re.fullmatch(r"/profile/([\w.-]+)/post/([a-z0-9]+)", path, re.ASCII)
    ):
        author = handle(match[1])
        if author:
            return (
                platform,
                author,
                f"https://bsky.app/profile/{author}/post/{match[2]}",
            )
    if platform == "youtube" and path == "/watch":
        ids = parse_qs(urlsplit(value).query).get("v", [])
        if len(ids) == 1 and re.fullmatch(r"[A-Za-z0-9_-]{11}", ids[0]):
            return platform, None, f"https://www.youtube.com/watch?v={ids[0]}"
    return None


def publication(value: object) -> tuple[str, str | None] | None:
    """Return the source date and an ISO UTC minute when time of day is given."""
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value).isoformat(), None
    except ValueError:
        try:
            timestamp = datetime.fromisoformat(value)
        except ValueError:
            try:
                timestamp = parsedate_to_datetime(value)
            except (ValueError, TypeError, OverflowError):
                return None
    try:
        utc = timestamp.replace(tzinfo=timestamp.tzinfo or UTC).astimezone(UTC)
    except (ValueError, OverflowError):
        return timestamp.date().isoformat(), None
    return timestamp.date().isoformat(), utc.isoformat(timespec="minutes")


def evidence_date(value: object, observed_on: date) -> str | None:
    if (parsed := publication(value)) and parsed[0] <= observed_on.isoformat():
        return parsed[0]
    return None


def count(value: object, field_name: str, result: ArmResult) -> int | None:
    if isinstance(value, str) and re.fullmatch(
        r"[0-9]{1,15}|[0-9]{1,3}(?:,[0-9]{3}){1,4}", value
    ):
        value = int(value.replace(",", ""))
    if type(value) is not int or value < 0:
        return None
    if field_name == "followers" and 1900 <= value <= 2099:
        result.traps.append(TrapHit("year_like_count", field_name))
        return None
    return value


def label(value: object, field_name: str, observed_on: date) -> str | None:
    if isinstance(value, str):
        value = value.strip()
        if _valid_value(field_name, value, observed_on):
            return value
    return None


@dataclass(frozen=True)
class Evidence:
    task: str
    subject: str
    observed_on: date
    arm: str
    optouts: OptOuts
    account: PublicAccount | None = None
    on_withdrawn: Callable[[str, str | None], None] | None = None
    metrics_names: bool = False
    keep_publish_time: bool = True

    def record(
        self, field_name: str, value: bool | int | str, as_of: str, url: str
    ) -> Record:
        return Record(self.task, self.subject, field_name, value, as_of, url, self.arm)

    def profiles(self, profiles: list[Mapping]) -> ArmResult:
        result = ArmResult()
        for row in profiles:
            identity = profile(row.get("source_url"))
            claimed_handle = handle(row.get("handle"))
            if identity is None:
                if (
                    self.account
                    and claimed_handle
                    and claimed_handle != self.account.handle
                ):
                    result.traps.append(TrapHit("identity_mismatch", "followers"))
                continue
            platform, account_handle, url = identity
            if opted_out(
                self.optouts, platform, account_handle
            ) or self.optouts.matches_name(row.get("name")):
                if self.task == "discovery" and self.on_withdrawn:
                    name = row.get("name")
                    self.on_withdrawn(url, name if isinstance(name, str) else None)
                continue
            if (row.get("handle") is not None and claimed_handle != account_handle) or (
                self.account
                and (platform, account_handle)
                != (self.account.platform, self.account.handle)
            ):
                result.traps.append(TrapHit("identity_mismatch", "followers"))
                continue
            as_of = evidence_date(row.get("as_of"), self.observed_on)
            if row.get("as_of") is not None and as_of is None:
                continue
            as_of = as_of or self.observed_on.isoformat()
            if self.task == "discovery":
                if row.get("public_professional") is not True:
                    continue
                result.records.append(
                    self.record("profile", account_handle, as_of, url)
                )
            if self.task == "discovery" or (self.task == "metrics" and self.metrics_names):
                if name := label(row.get("name"), "creator_name", self.observed_on):
                    result.records.append(self.record("creator_name", name, as_of, url))
            followers = count(row.get("followers"), "followers", result)
            if followers is not None:
                result.records.append(self.record("followers", followers, as_of, url))
        return result

    def posts(
        self, posts: list[Mapping], *, require_quote_flag: bool = True
    ) -> ArmResult:
        result = ArmResult()
        if self.account is None:
            return result
        seen = set()
        for row in posts:
            if (
                row.get("is_repost") is True
                or row.get("repost_of")
                or row.get("is_quote") is True
            ):
                result.traps.append(TrapHit("repost", "post"))
                continue
            if row.get("is_reply") is True or row.get("in_reply_to"):
                continue
            linked = post_link(row.get("source_url"))
            author = handle(row.get("author_handle"))
            author_profile = profile(row.get("author_url"))
            if linked is None:
                continue
            platform, url_author, url = linked
            if platform != self.account.platform or any(
                identity != self.account.handle
                for identity in (author, url_author)
                if identity is not None
            ):
                result.traps.append(TrapHit("other_author", "post"))
                continue
            if author_profile and author_profile[:2] != (platform, self.account.handle):
                result.traps.append(TrapHit("other_author", "post"))
                continue
            if row.get("author_handle") is not None and author is None:
                continue
            post_id = url.rsplit("/", 1)[-1] if platform == "x" else url
            if (
                not (author or url_author or author_profile)
                or row.get("is_repost") is not False
                or (require_quote_flag and row.get("is_quote") is not False)
                or post_id in seen
            ):
                continue
            published = publication(row.get("published_on"))
            if not published or published[0] > self.observed_on.isoformat():
                continue
            as_of, timestamp = published
            seen.add(post_id)
            if self.keep_publish_time:
                post_record = PostRecord(
                    self.task,
                    self.subject,
                    "post",
                    True,
                    as_of,
                    url,
                    self.arm,
                    timestamp,
                    "minute" if timestamp else "day",
                )
            else:
                post_record = self.record("post", True, as_of, url)
            result.records.append(post_record)
            for key in ("reactions", "comments", "views"):
                value = count(row.get(key), key, result)
                if value is not None:
                    result.records.append(
                        self.record(key, value, self.observed_on.isoformat(), url)
                    )
            media_format = row.get("format")
            if media_format in ("text", "image", "video", "document", "link", "poll"):
                result.records.append(self.record("format", media_format, as_of, url))
            if self.task == "content" and (
                theme := label(row.get("theme"), "theme", self.observed_on)
            ):
                result.records.append(self.record("theme", theme, as_of, url))
        return result
