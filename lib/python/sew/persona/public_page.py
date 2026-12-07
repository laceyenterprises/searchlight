"""Logged-out reference capture for curated creator pages."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from html.parser import HTMLParser
from urllib.error import HTTPError
from urllib.parse import urlsplit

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
        if exc.code not in (404, 410):
            return None
        robots = ""
    if not _robots_allows(robots, parts.path or "/"):
        return None
    try:
        return _read_page(url)
    except HTTPError as exc:
        exc.close()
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
    if not eligible_page(url):
        return None
    # A whole-worker deadline also bounds DNS and slow reads. Raw page content
    # stays in the worker and only the typed metrics and digest cross stdout.
    try:
        result = subprocess.run(
            [sys.executable, "-m", "sew.persona.public_page", *args],
            input=url.encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return json.loads(result.stdout)


def capture_page(url: str) -> PageSnapshot | None:
    output = _capture(url)
    return PageSnapshot(**output) if output else None


def capture_page_text(url: str) -> str | None:
    """Read a cited page for grading without retaining a copy on disk."""
    return _capture(url, "text")


if __name__ == "__main__":
    try:
        url = sys.stdin.read()
        if sys.argv[1:] == ["text"]:
            raw = _allowed_page(url)
            output = (
                readable_text(raw.decode("utf-8", errors="replace"))[:16000]
                if raw
                else None
            )
        else:
            snapshot = capture_page_direct(url)
            output = asdict(snapshot) if snapshot else None
    except (OSError, ValueError, RecursionError):
        output = None
    print(json.dumps(output))
