"""First-party reference requests and projections of public professional fields."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit

from ..governed_credentials import PLACEHOLDER
from ..providers import CredentialResolver, CredentialUnavailable, HttpTransport
from .catalog import JobBoard
from .policy import PublicAccount, normalize_handle, public_reference_url
from .spend import USD, StudyLedger

_BOARD_URLS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{}/jobs",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{}?includeCompensation=true",
    "lever": "https://api.lever.co/v0/postings/{}?mode=json",
}
_JOB_HOSTS = {
    "greenhouse": {
        "boards.greenhouse.io",
        "job-boards.greenhouse.io",
        "job-boards.eu.greenhouse.io",
    },
    "ashby": {"jobs.ashbyhq.com"},
    "lever": {"jobs.lever.co", "jobs.eu.lever.co"},
}
_JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_COUNT = re.compile(r"[0-9]{1,18}")
_RETRY_BACKOFF_SECONDS = 1
_MAX_RETRY_DELAY_SECONDS = 5


def _retry_delay(headers: Mapping[str, str]) -> float:
    value = next(
        (
            value.strip()
            for name, value in headers.items()
            if name.lower() == "retry-after"
        ),
        "",
    )
    if re.fullmatch(r"[0-9]+", value):
        delay = float(value)
    else:
        try:
            retry_at = parsedate_to_datetime(value)
        except (ValueError, OverflowError):
            return _RETRY_BACKOFF_SECONDS
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=UTC)
        delay = (retry_at - datetime.now(UTC)).total_seconds()
    return max(_RETRY_BACKOFF_SECONDS, delay)


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _count(value: object) -> int | None:
    if type(value) in (int, str) and _COUNT.fullmatch(str(value)):
        return int(value)
    return None


class ReferenceClient:
    def __init__(
        self,
        transport: HttpTransport,
        resolver: CredentialResolver,
        ledger: StudyLedger,
        *,
        x_request_max_usd: USD | None = None,
        request_allowed: Callable[[], bool] | None = None,
    ):
        self.transport = transport
        self.resolver = resolver
        self.ledger = ledger
        self.x_request_max_usd = x_request_max_usd
        self.request_allowed = request_allowed
        self.skipped_billable = 0

    def _get(
        self, url: str, *, headers: Mapping[str, str], billable: bool = False
    ) -> object:
        for attempt in range(2):
            if self.request_allowed is not None and not self.request_allowed():
                break
            if billable:
                if (
                    self.x_request_max_usd is None
                    or self.ledger.reserve("truth:x", self.x_request_max_usd) is None
                ):
                    self.skipped_billable += 1
                    return None
                # This API does not return a verified dollar charge. Leave the
                # attempt reserved even after success until billing reconciles.
            try:
                response = self.transport.request(
                    "GET",
                    url,
                    headers=headers,
                    json_body=None,
                    timeout_seconds=15,
                )
            except HTTPError as exc:
                status = exc.code
                response_headers = exc.headers if exc.headers is not None else {}
                exc.close()
            except (OSError, HTTPException):
                if billable and not attempt:
                    time.sleep(_RETRY_BACKOFF_SECONDS)
                continue
            except ValueError:
                return None
            else:
                status = response.status_code
                if status == 200:
                    return response.body
                response_headers = response.headers
            if attempt or (status != 429 and not 500 <= status < 600):
                break
            delay = _retry_delay(response_headers)
            if delay > _MAX_RETRY_DELAY_SECONDS:
                break
            time.sleep(delay)
        return None

    def _key(self, provider: str) -> str | None:
        try:
            key, _ = self.resolver.resolve(provider)
        except CredentialUnavailable:
            return None
        return key if key != PLACEHOLDER else None

    def job_board(self, board: JobBoard) -> tuple[str, list[dict]] | None:
        template = _BOARD_URLS.get(board.provider)
        if template is None:
            return None
        url = template.format(board.id)
        jobs = parse_job_board(board.provider, self._get(url, headers={}))
        return (url, jobs) if jobs is not None else None

    def followers(self, account: PublicAccount) -> tuple[str, int] | None:
        handle = normalize_handle(account.handle, "account handle")
        match account.platform:
            case "youtube":
                key = self._key("youtube")
                if not key:
                    return None
                channel_id = (
                    account.handle
                    if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", account.handle)
                    else None
                )
                lookup = (
                    {"id": channel_id} if channel_id else {"forHandle": f"@{handle}"}
                )
                query = urlencode({"part": "snippet,statistics", **lookup})
                url = f"https://www.googleapis.com/youtube/v3/channels?{query}"
                body = _object(self._get(url, headers={"X-Goog-Api-Key": key}))
                items = body.get("items")
                if not isinstance(items, list) or len(items) != 1:
                    return None
                row = _object(items[0])
                if channel_id:
                    if row.get("id") != channel_id:
                        return None
                elif not _matches(_object(row.get("snippet")).get("customUrl"), handle):
                    return None
                stats = _object(row.get("statistics"))
                count = (
                    None
                    if stats.get("hiddenSubscriberCount") is True
                    else stats.get("subscriberCount")
                )
            case "github":
                key = self._key("github")
                if not key or not re.fullmatch(r"[a-z0-9-]+", handle):
                    return None
                url = f"https://api.github.com/users/{handle}"
                row = _object(
                    self._get(url, headers={"Authorization": f"Bearer {key}"})
                )
                count = (
                    row.get("followers") if _matches(row.get("login"), handle) else None
                )
            case "bluesky":
                query = urlencode({"actor": handle})
                url = f"https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile?{query}"
                row = _object(self._get(url, headers={}))
                count = (
                    row.get("followersCount")
                    if _matches(row.get("handle"), handle)
                    else None
                )
            case "x":
                key = self._key("x")
                if not key or not re.fullmatch(r"[a-z0-9_]{1,15}", handle):
                    return None
                url = f"https://api.x.com/2/users/by/username/{handle}?user.fields=public_metrics"
                body = _object(
                    self._get(
                        url, headers={"Authorization": f"Bearer {key}"}, billable=True
                    )
                )
                row = _object(body.get("data"))
                count = (
                    _object(row.get("public_metrics")).get("followers_count")
                    if _matches(row.get("username"), handle)
                    else None
                )
            case _:
                return None
        number = _count(count)
        return (url, number) if number is not None else None

    def author_posts(self, account: PublicAccount, day) -> list[dict]:
        """Read a fixed sample of original posts from the exact public account."""
        if account.platform != "bluesky":
            return []
        handle = normalize_handle(account.handle, "account handle")
        query = urlencode({"actor": handle, "filter": "posts_no_replies", "limit": 30})
        url = f"https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed?{query}"
        feed = _object(self._get(url, headers={})).get("feed")
        posts = []
        seen = set()
        for entry in feed if isinstance(feed, list) else []:
            entry = _object(entry)
            post = _object(entry.get("post"))
            record = _object(post.get("record"))
            uri = post.get("uri")
            if (
                entry.get("reason")
                or record.get("reply")
                or not _matches(_object(post.get("author")).get("handle"), handle)
                or not isinstance(uri, str)
                or uri in seen
            ):
                continue
            embed = _object(record.get("embed")).get("$type")
            media = (
                {
                    None: "text",
                    "app.bsky.embed.images": "image",
                    "app.bsky.embed.video": "video",
                    "app.bsky.embed.external": "link",
                }.get(embed)
                if isinstance(embed, str) or embed is None
                else None
            )
            if media is None:
                continue
            try:
                timestamp = datetime.fromisoformat(record.get("createdAt"))
                if timestamp.tzinfo is None:
                    continue
                published = timestamp.astimezone(UTC).date()
            except (TypeError, ValueError, OverflowError):
                continue
            if published <= day and isinstance(record.get("text"), str):
                seen.add(uri)
                posts.append({"text": record["text"], "format": media})
        return posts


def _matches(value: object, handle: str) -> bool:
    return isinstance(value, str) and value.removeprefix("@").casefold() == handle


def _title(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    title = " ".join(value.split())
    if (
        not title
        or len(title) > 160
        or not title.isprintable()
        or re.search(r"@|mailto|https?[:/]|\b\d(?:[\d .()+-]*\d){6,}\b", title, re.I)
    ):
        return None
    return title


def _pay(component: dict, *, ashby: bool = False) -> dict | None:
    lo = _count(component.get("minValue" if ashby else "min"))
    hi = _count(component.get("maxValue" if ashby else "max"))
    currency = component.get("currencyCode" if ashby else "currency")
    interval = component.get("interval")
    interval = (
        interval.lower().removeprefix("per-") if isinstance(interval, str) else None
    )
    if (
        lo is None
        or hi is None
        or lo > hi
        or not isinstance(currency, str)
        or not re.fullmatch(r"[A-Z]{3}", currency)
        or interval
        not in {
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
    ):
        return None
    return {"min": lo, "max": hi, "currency": currency, "interval": interval}


def _pay_ranges(provider: str, row: dict) -> list[dict]:
    if provider == "lever":
        pay = _pay(_object(row.get("salaryRange")))
        return [pay] if pay else []
    if provider == "ashby":
        tiers = _object(row.get("compensation")).get("compensationTiers")
        ranges = []
        for tier in tiers if isinstance(tiers, list) else []:
            components = _object(tier).get("components")
            for component in components if isinstance(components, list) else []:
                item = _object(component)
                if item.get("compensationType") == "Salary" and (
                    pay := _pay(item, ashby=True)
                ):
                    ranges.append(pay)
        return ranges
    return []


def _experience_floor(row: dict) -> int | None:
    # Preserve only an explicit, unambiguous minimum. Job prose can mention
    # different experience requirements for different skills.
    description = row.get("descriptionPlain")
    if not isinstance(description, str):
        return None
    floors = re.findall(
        r"\b(?:at least\s+|minimum(?:\s+of)?\s+)(\d{1,2})\s+years?\b"
        r"|\b(\d{1,2})\s*\+\s*years?\b",
        description,
        re.IGNORECASE,
    )
    values = {int(first or second) for first, second in floors}
    return next(iter(values)) if len(values) == 1 else None


def parse_job_board(provider: str, body: object) -> list[dict] | None:
    """Project listed roles, preserving the distinction between empty and unavailable."""
    rows = body if provider == "lever" else _object(body).get("jobs")
    if provider not in _JOB_HOSTS or not isinstance(rows, list):
        return None
    jobs = []
    for raw in rows:
        if not isinstance(raw, dict):
            return None
        if provider == "ashby" and raw.get("isListed") is False:
            continue
        url = raw.get(
            {"greenhouse": "absolute_url", "ashby": "jobUrl", "lever": "hostedUrl"}[
                provider
            ]
        )
        if (
            not public_reference_url(url)
            or urlsplit(url).netloc.lower() not in _JOB_HOSTS[provider]
        ):
            url = None
        ident = raw.get("id")
        if provider == "ashby" and url and ident is None:
            ident = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
        if type(ident) not in (str, int) or not _JOB_ID.fullmatch(str(ident)):
            return None
        job = {"id": str(ident)}
        if title := _title(raw.get("text" if provider == "lever" else "title")):
            job["title"] = title
        if url:
            job["url"] = url
        if ranges := _pay_ranges(provider, raw):
            job["salary_ranges"] = ranges
        if (floor := _experience_floor(raw)) is not None:
            job["experience_years_min"] = floor
        jobs.append(job)
    return jobs
