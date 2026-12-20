"""The allowlist at the persona artifact boundary, shared by run and import."""

import re
from dataclasses import asdict, is_dataclass
from html import unescape
from urllib.parse import unquote

from ..governed_credentials import PLACEHOLDER
from ..providers import CredentialUnavailable
from .arms.evidence import _CONTACT, _URL_IN_VALUE, _iso_date, _valid_value, opted_out
from .arms.records import post_link, profile, publication, web_parts
from .arms.search import FIELDS
from .arms.structured import _community_url, _job_url
from .policy import PersonaError, _identity_text


class StudyCredentials:
    def __init__(self, resolver, providers):
        self.credentials = {}
        for provider in sorted(providers):
            try:
                key, source = resolver.resolve(provider)
            except CredentialUnavailable:
                continue
            if key and key != PLACEHOLDER:
                self.credentials[provider] = key, source
        self.values = (PLACEHOLDER, *(key for key, _ in self.credentials.values()))

    def resolve(self, provider):
        if provider not in self.credentials:
            raise CredentialUnavailable("study credential unavailable")
        return self.credentials[provider]

    def contains_secret(self, value):
        if isinstance(value, dict):
            return any(
                self.contains_secret(item) for pair in value.items() for item in pair
            )
        if isinstance(value, (list, tuple)):
            return any(self.contains_secret(item) for item in value)
        if not isinstance(value, str):
            return False
        decoded = decoded_text(value)
        return any(key in value or key in decoded for key in self.values)


_EXTRA_FIELDS = {
    "discovery": {"profile"},
    "metrics": {"post", "reactions", "comments", "views", "format"},
    "content": {"post", "reactions", "comments", "views"},
    "communities": {"community", "members"},
    "org_signals": {
        "opening",
        "annual_pay_min_usd",
        "annual_pay_max_usd",
        "experience_years_min",
    },
}
_INT_FIELDS = {
    "members",
    "reactions",
    "comments",
    "views",
    "annual_pay_min_usd",
    "annual_pay_max_usd",
    "experience_years_min",
}
_FLAGS = {"post", "community", "opening"}
_FORMATS = {
    "text",
    "image",
    "video",
    "document",
    "link",
    "poll",
    "newsletter",
    "article",
}
_PERIODS = {
    "hour",
    "day",
    "week",
    "month",
    "year",
    "hourly",
    "daily",
    "weekly",
    "monthly",
    "yearly",
}
_PERSONAL = re.compile(
    r"(?:^|[\W_])(?:address|contact|private|personal|phone|email|family|children|"
    r"wedding|birthday|divorce|dating|spouse|street|married|residence|wife|husband|"
    r"girlfriend|boyfriend|daughter|son|home\s+(?:address|location|town))(?:$|[\W_])",
    re.I,
)
_PUBLIC_LABEL = re.compile(r"[\w][\w .,'’&()+#/-]*")


def decoded_text(text):
    for _ in range(3):
        decoded = unescape(unquote(text))
        if decoded == text:
            break
        text = decoded
    return text


def unsafe_text(text, credentials, optouts):
    if not isinstance(text, str):
        return True
    decoded = _identity_text(decoded_text(text))
    return bool(
        credentials.contains_secret(text)
        or _CONTACT.search(decoded)
        or _PERSONAL.search(decoded)
        or opted_out(decoded, optouts)
    )


def _community_labels(url):
    host, path = web_parts(url)
    parts = path.split("/")
    if host == "reddit.com":
        subreddit = parts[2]
        return {subreddit, subreddit.replace("_", " ")}, set()
    if host == "github.com":
        owner, repo = parts[1:3]
        if owner == "orgs":
            return {repo}, set()
        return {repo, f"{owner}/{repo}"}, set()
    if host == "x.com" and parts[1] == "hashtag":
        tag = parts[2]
        return {tag, tag.replace("_", " ")}, {f"#{tag}"}
    return set(), set()


def project(raw, cell, arm, day, credentials, optouts, *, metrics_names=False):
    record = asdict(raw) if is_dataclass(raw) else raw
    if (
        not isinstance(record, dict)
        or not {
            "task",
            "persona_or_subject",
            "field",
            "value",
            "as_of",
            "source_url",
        }
        <= record.keys()
    ):
        raise PersonaError("invalid persona evidence record")
    task, subject = cell.task, cell.subject
    if record["task"] != task or record["persona_or_subject"] != subject:
        raise PersonaError("persona evidence does not match its cell")
    field, value, as_of = (record[k] for k in ("field", "value", "as_of"))
    fields = set(FIELDS[task].split()) | _EXTRA_FIELDS[task]
    if task == "metrics" and metrics_names:
        fields.add("creator_name")
    if not isinstance(field, str) or field not in fields:
        return None
    if field in _INT_FIELDS:
        valid = type(value) is int and 0 <= value <= 10**18
    elif field in _FLAGS:
        valid = value is True
    else:
        valid = _valid_value(field, value, day)
    if not valid or (as_of is not None and not _iso_date(as_of, day)):
        raise PersonaError("invalid persona evidence value or date")
    raw_url = record["source_url"]
    if unsafe_text(raw_url, credentials, optouts):
        return None
    account, post = profile(raw_url), post_link(raw_url)
    if task == "org_signals":
        url = _job_url(raw_url, cell.org)
    elif task == "communities":
        url = _community_url(raw_url)
    elif task == "discovery":
        url = account[2] if account else None
    else:
        url = post[2] if post else account[2] if account else None
        accounts = cell.accounts
        if account and account[:2] not in accounts:
            return None
        if post:
            platform, author, _ = post
            if author is None:
                if not any(p == platform for p, _ in accounts):
                    return None
            elif (platform, author) not in accounts:
                return None
    if url is None or unsafe_text(url, credentials, optouts):
        return None
    if field == "followers" and 1900 <= value <= 2099:
        return None
    if field in {"creator_name", "conversation"}:
        if (
            unsafe_text(value, credentials, optouts)
            or not _PUBLIC_LABEL.fullmatch(value)
            or _URL_IN_VALUE.search(value)
        ):
            return None
    elif isinstance(value, str):
        if unsafe_text(value, credentials, optouts):
            return None
        community_names, hashtags = (
            _community_labels(url) if task == "communities" else (set(), set())
        )
        allowed = {
            "profile": {account[1]} if account else set(),
            "handle": {account[1], "@" + account[1]} if account else set(),
            "platform": {account[0]} if account else set(),
            "last_public_post": {value},  # already validated as an ISO date
            "format": _FORMATS,
            "pay_period": _PERIODS,
            "pay_currency": {"USD", "EUR", "GBP", "CAD", "AUD", "JPY", "CHF", "NZD"},
            "theme": cell.persona_values("themes"),
            "recurring_ask": cell.persona_values("skills"),
            "role_title": {
                value
                for skill in cell.persona_values("skills")
                if _PUBLIC_LABEL.fullmatch(value)
                and re.search(rf"(?<!\w){re.escape(skill)}(?!\w)", value, re.I)
            },
            "community_name": community_names,
            "hashtag": hashtags,
        }
        if value.casefold() not in {item.casefold() for item in allowed.get(field, ())}:
            return None
    projected = {
        "task": task,
        "persona_or_subject": subject,
        "field": field,
        "value": value,
        "as_of": as_of,
        "source_url": url,
        "via": arm,
    }
    if field == "post" and record.get("time_precision") is not None:
        timestamp, precision = record.get("published_at"), record["time_precision"]
        parsed = publication(timestamp)
        if not (
            (precision == "day" and timestamp is None)
            or (
                precision == "minute"
                and parsed
                and parsed[1] == timestamp
                and not unsafe_text(timestamp, credentials, optouts)
            )
        ):
            raise PersonaError("invalid persona post timestamp")
        projected.update(published_at=timestamp, time_precision=precision)
    return projected
