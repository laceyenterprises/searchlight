"""Logged-out reference capture for curated creator pages."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, time, timedelta
from html.parser import HTMLParser
from urllib.error import HTTPError
from urllib.parse import urlsplit

from .. import page_capture
from ..gap.calibrate import _open_source, _source_bytes
from ..gap.source_text import readable_text
from .policy import public_reference_url

_AGENT = "SearchlightReference"
_LINKEDIN = ("linkedin.com", "linkedin.cn", "lnkd.in")
_FOLLOWERS = re.compile(r"[0-9]{1,16}|[0-9]{1,3}(?:,[0-9]{3}){1,5}")
_EXACT_LABEL = re.compile(r"([0-9][0-9,]*) (followers|subscribers)", re.IGNORECASE)


def eligible_page(url: str) -> bool:
    if not public_reference_url(url):
        return False
    host = urlsplit(url).netloc.lower()
    return not any(
        host == domain or host.endswith(f".{domain}") for domain in _LINKEDIN
    )


@dataclass(frozen=True)
class PageSnapshot:
    content_sha256: str
    followers: int | None
    subscribers: int | None


@dataclass(frozen=True)
class PageFailure:
    """A page read that failed for a typed reason, as opposed to one with nothing to read.

    ``None`` stays what it was: the page is not eligible, robots.txt or the
    site refuses it, or it is gone. A failure names the cause, and a transient
    one can be tried again.
    """

    reason: str
    error: str | None = None
    detail: str | None = None
    attempts: int = 1
    attempt_reasons: tuple[str, ...] = ()

    @property
    def transient(self) -> bool:
        return page_capture.is_transient(self.reason)

    def record(self) -> dict:
        out = {"reason": self.reason, "attempts": self.attempts}
        out.update({k: v for k in ("error", "detail") if (v := getattr(self, k))})
        if self.attempt_reasons:
            out["attempt_reasons"] = list(self.attempt_reasons)
        return out


def _robots_allows(text: str, path: str) -> bool:
    # Merge matching user-agent groups and use the most specific matching rule.
    sections: dict[str, list[tuple[str, str]]] = {}
    agents: list[str] = []
    saw_rule = False
    for line in text.lstrip("\ufeff").splitlines():
        name, _, value = line.partition("#")[0].partition(":")
        name, value = name.strip().lower(), value.strip()
        if name == "user-agent" and value:
            if saw_rule:
                agents = []
                saw_rule = False
            agents.append(value.lower())
            sections.setdefault(value.lower(), [])
        elif name in {"allow", "disallow"} and agents:
            saw_rule = True
            if value.startswith(("/", "*")):
                for agent in agents:
                    sections[agent].append((name, value))

    matches = []
    for name, pattern in sections.get(_AGENT.lower(), sections.get("*", [])):
        # Our input paths carry only unreserved ASCII and '/'. Decode the same
        # unreserved characters in robots rules, preserving encoded separators.
        pattern = re.sub(
            r"%([0-9a-fA-F]{2})",
            lambda m: (
                chr(int(m[1], 16))
                if re.fullmatch(r"[A-Za-z0-9._~-]", chr(int(m[1], 16)))
                else m[0].upper()
            ),
            pattern,
        )
        rule = ".*".join(map(re.escape, pattern.removesuffix("$").split("*")))
        if pattern.endswith("$"):
            rule += r"\Z"
        if re.match(rule, path):
            matches.append((len(pattern.encode()), name == "allow"))
    return max(matches, default=(0, True))[1]


class _Metrics(HTMLParser):
    def __init__(self):
        super().__init__()
        self.values: dict[str, set[int]] = {"followers": set(), "subscribers": set()}
        self._ld: list[str] | None = None

    def _add(self, field: str, value: object) -> None:
        if type(value) in (int, str) and _FOLLOWERS.fullmatch(str(value)):
            self.values[field].add(int(str(value).replace(",", "")))

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta":
            field = {
                "followers": "followers",
                "follower_count": "followers",
                "subscribers": "subscribers",
                "subscriber_count": "subscribers",
            }.get(attrs.get("name") or attrs.get("property"))
            if field:
                self._add(field, attrs.get("content"))
        if tag == "script" and attrs.get("type") == "application/ld+json":
            self._ld = []

    def handle_data(self, data):
        if self._ld is not None:
            self._ld.append(data)

    def handle_endtag(self, tag):
        if tag != "script" or self._ld is None:
            return
        raw, self._ld = self._ld, None
        try:
            data = json.loads("".join(raw))
        except (ValueError, RecursionError):
            return
        if not isinstance(data, dict) or data.get("@type") != "ProfilePage":
            return
        entity = data.get("mainEntity")
        if not isinstance(entity, dict):
            return
        stats = entity.get("interactionStatistic")
        for stat in stats if isinstance(stats, list) else [stats]:
            if not isinstance(stat, dict):
                continue
            action = stat.get("interactionType")
            if isinstance(action, dict):
                action = action.get("@type")
            if action in ("FollowAction", "https://schema.org/FollowAction"):
                self._add("followers", stat.get("userInteractionCount"))
            if action in ("SubscribeAction", "https://schema.org/SubscribeAction"):
                self._add("subscribers", stat.get("userInteractionCount"))

    def metric(self, field: str) -> int | None:
        values = self.values[field]
        return next(iter(values)) if len(values) == 1 else None

    def read(self, html: str) -> None:
        self.feed(html)
        self.close()
        for line in readable_text(html).splitlines():
            if match := _EXACT_LABEL.fullmatch(line):
                self._add(match[2].lower(), match[1])


def _read_page(url: str) -> bytes:
    with _open_source(url, user_agent=_AGENT) as response:
        return _source_bytes(response)


def _allowed_page(url: str) -> bytes | None:
    if not eligible_page(url):
        return None
    parts = urlsplit(url)
    try:
        robots = _read_page(f"https://{parts.netloc}/robots.txt").decode("utf-8")
    except HTTPError as exc:
        exc.close()
        if reason := page_capture.http_failure_reason(exc.code):
            raise page_capture.CaptureFailure(reason) from None
        if exc.code not in (404, 410):
            return None
        robots = ""
    if not _robots_allows(robots, parts.path or "/"):
        return None
    try:
        return _read_page(url)
    except HTTPError as exc:
        exc.close()
        if reason := page_capture.http_failure_reason(exc.code):
            raise page_capture.CaptureFailure(reason) from None
        return None


def capture_page_direct(url: str) -> PageSnapshot | None:
    """Run in the bounded capture worker. Redirects are refused for both reads."""
    raw = _allowed_page(url)
    if raw is None:
        return None
    metrics = _Metrics()
    metrics.read(raw.decode("utf-8", errors="replace"))
    return PageSnapshot(
        hashlib.sha256(raw).hexdigest(),
        metrics.metric("followers"),
        metrics.metric("subscribers"),
    )


def _capture(url: str, *args: str):
    """One read in a bounded child process: the result, ``None``, or a ``PageFailure``."""
    if not eligible_page(url):
        return None
    # A whole-worker deadline also bounds DNS and slow reads. Raw page content
    # stays in the worker and only the typed metrics and digest cross stdout.
    result = page_capture.run_child(
        [sys.executable, "-m", "sew.persona.public_page", *args], url
    )
    if result.payload is None:
        return PageFailure(result.reason, result.error, result.detail)
    try:
        output = json.loads(result.payload)
    except ValueError:
        return PageFailure("capture_worker_failed", "InvalidOutput")
    if isinstance(output, dict) and "failure" in output:
        return PageFailure(str(output["failure"]))
    return output


def capture_page(url: str) -> PageSnapshot | PageFailure | None:
    output = _capture(url)
    if isinstance(output, PageFailure):
        return output
    return PageSnapshot(**output) if output else None


def capture_page_text(url: str) -> str | PageFailure | None:
    """Read a cited page for grading without retaining a copy on disk."""
    return _capture(url, "text")


def read_with_retries(
    read: Callable[[str], object],
    url: str,
    *,
    keep_going: Callable[[], bool] | None = None,
    delays: tuple[float, ...] = page_capture.RETRY_DELAYS,
):
    """``read(url)``, tried again while it fails transiently and ``keep_going`` holds.

    Pass the observation-day check as ``keep_going``: a read bound to a day is
    never retried once the day has ended. A failure comes back with its attempts.
    """

    def reason(result) -> str | None:
        return result.reason if isinstance(result, PageFailure) else None

    stop_at = float("inf")
    if keep_going is not None:
        if not keep_going():
            return PageFailure("observation_day_ended", attempts=0)
        now = datetime.now(UTC)
        midnight = datetime.combine(now.date() + timedelta(days=1), time(), UTC)
        stop_at = page_capture.monotonic() + (midnight - now).total_seconds()
    result, attempts, reasons = page_capture.with_retries(
        lambda: read(url), reason, keep_going=keep_going, delays=delays, stop_at=stop_at
    )
    if keep_going is not None and not keep_going() and not isinstance(result, PageFailure):
        result = PageFailure("observation_day_ended")
    if isinstance(result, PageFailure):
        result = replace(result, attempts=attempts, attempt_reasons=tuple(reasons))
    return result


def _main() -> None:
    mode = "text" if sys.argv[1:] == ["text"] else "snapshot"

    def work(url: str):
        try:
            if mode == "text":
                raw = _allowed_page(url)
                return (
                    readable_text(raw.decode("utf-8", errors="replace"))[:16000]
                    if raw
                    else None
                )
            snapshot = capture_page_direct(url)
            return asdict(snapshot) if snapshot else None
        except RecursionError:  # A page too deeply nested to read has nothing to read.
            return None

    page_capture.serve(work, lambda reason: {"failure": reason})


if __name__ == "__main__":
    _main()
