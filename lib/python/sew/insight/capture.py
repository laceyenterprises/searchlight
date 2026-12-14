"""Capture readable citation evidence through the shared guarded fetch worker."""

from __future__ import annotations

import json
import re
import time
from html import unescape
from html.parser import HTMLParser
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlunsplit

from ..gap.calibrate import (
    SOURCE_CAPTURE_LIMIT,
    SourceRedirect,
    SourceTooLarge,
    _capture_source,
    _decode_source_text,
    _source_bytes,
    _with_source_response,
)
from ..gap.source_text import looks_like_html, readable_text

MIN_PAGE_CHARS = 500
# PDF bytes are read under a larger limit than HTML: a normal paper is several
# megabytes. The extracted text stays capped at SOURCE_CAPTURE_LIMIT characters.
PDF_CAPTURE_LIMIT = 20_000_000
# A meta refresh is followed only when it fires within this many seconds.
META_REFRESH_MAX_SECONDS = 5
RETRY_AFTER_MAX_SECONDS = 8
RETRY_AFTER_DEFAULT_SECONDS = 4
# The capture subprocess is killed at 30 seconds. A rate-limited page is retried
# only when the wait still leaves room for a full second attempt.
RETRY_WAIT_BUDGET_SECONDS = 15
_BARE_LOGIN = re.compile(r"(?:log ?in|sign ?in)", re.I)
_TITLE = re.compile(r"<title\b[^>]*>(.*?)</title\s*>", re.I | re.S)
_GATES = {
    "block_page": re.compile(
        r"(?:access denied|request (?:blocked|rejected)|forbidden|attention required|"
        r"just a moment|verify (?:that )?you are human|enable javascript and cookies to continue)\b",
        re.I,
    ),
    "consent_page": re.compile(
        r"(?:before you continue(?: to [\w .-]+)?|cookie consent|consent required)\b",
        re.I,
    ),
    "login_page": re.compile(
        r"(?:(?:log ?in|sign ?in)(?: (?:to continue|to access\b.*|required))?|"
        r"authentication required)\b",
        re.I,
    ),
}


def is_grounding_redirect(url: str) -> bool:
    try:
        target = urlsplit(url)
        return (
            target.hostname == "vertexaisearch.cloud.google.com"
            and target.path.startswith("/grounding-api-redirect/")
        )
    except ValueError:
        return False


def capture_failed(reason: str) -> dict:
    return {"status": "capture_failed", "reason": reason, "text": None}


def page_capture_status(page: dict) -> str:
    status = page["status"]
    return f"{status}: {page['reason']}" if status == "capture_failed" else status


def classify_text(text: str, *, title: str = "") -> dict:
    # Inspect headings, since a page can discuss login or display a banner
    # without requiring one to access its main content.
    long_body = len(" ".join(text.split())) >= MIN_PAGE_CHARS
    headings = [line.strip().rstrip(" .!:") for line in text.strip().splitlines()[:2]]
    if long_body:
        headings = [line for line in headings if not _BARE_LOGIN.fullmatch(line)]
    headings.insert(0, title.strip().rstrip(" .!:"))
    for reason, pattern in _GATES.items():
        if any(pattern.fullmatch(heading) for heading in headings):
            return capture_failed(reason)
    if not long_body:
        return capture_failed("near_empty")
    return {"status": "captured", "text": text}


def pdf_reader_info() -> dict:
    """Name and version of the PDF reader; ImportError when the extra is absent."""
    import pypdf

    return {"name": "pypdf", "version": str(pypdf.__version__)}


class _MetaRefresh(HTMLParser):
    """The first ``<meta http-equiv="refresh">`` of a page; nothing is executed."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.content: str | None = None

    def handle_starttag(self, tag, attrs):
        if tag != "meta" or self.content is not None:
            return
        attrs = {key.lower(): value or "" for key, value in attrs}
        if attrs.get("http-equiv", "").strip().lower() == "refresh":
            self.content = attrs.get("content", "")

    handle_startendtag = handle_starttag


_REFRESH = re.compile(r"\s*(\d+)(?:\.\d*)?\s*[;,\s]\s*(?:url\s*=\s*)?(.*)", re.IGNORECASE | re.DOTALL)


def meta_refresh_target(markup: str) -> str | None:
    """URL of a meta refresh that fires within the allowed delay, else None."""
    parser = _MetaRefresh()
    parser.feed(markup)
    parser.close()
    match = _REFRESH.fullmatch(parser.content or "")
    if not match or int(match[1]) > META_REFRESH_MAX_SECONDS:
        return None
    return match[2].strip().strip("\"'").strip() or None


def _pdf_capture(data: bytes) -> dict:
    try:
        from pypdf import PdfReader
    except ImportError:  # The optional ``pdf`` extra is not installed.
        return capture_failed("pdf_reader_missing")
    try:
        reader = PdfReader(BytesIO(data))
        parts, left = [], SOURCE_CAPTURE_LIMIT
        for page in reader.pages:
            text = page.extract_text() or ""
            parts.append(text[:left])
            left -= len(parts[-1]) + 1
            if left <= 0:
                break
    except Exception:  # Corrupt or encrypted PDF, or failed text extraction.
        return capture_failed("pdf_unreadable")
    text = "\n".join(parts)
    if not text.strip():  # For example, an image-only scan.
        return capture_failed("pdf_unreadable")
    return classify_text(text)


def _read_page(response, final_url: str) -> dict:
    headers = response.headers
    declared_type = headers.get_content_type() if headers.get("Content-Type") else None
    declared_pdf = headers.get_content_type() == "application/pdf"
    # A body of unknown type may be a PDF, so it is read under the PDF limit;
    # anything that turns out not to be one still obeys the HTML limit.
    maybe_pdf = declared_pdf or declared_type in (None, "application/octet-stream")
    try:
        data = _source_bytes(
            response, limit=PDF_CAPTURE_LIMIT if maybe_pdf else SOURCE_CAPTURE_LIMIT
        )
        if (
            not declared_pdf
            and len(data) > SOURCE_CAPTURE_LIMIT
            and b"%PDF-" not in data[:1024]
        ):
            raise SourceTooLarge()
    except SourceTooLarge as exc:
        if declared_pdf or (maybe_pdf and b"%PDF-" in exc.head):
            return {**capture_failed("pdf_too_large"), "resolved_url": final_url}
        raise
    except ValueError:
        if declared_pdf:
            return {**capture_failed("pdf_unreadable"), "resolved_url": final_url}
        raise
    if declared_pdf:
        return {**_pdf_capture(data), "resolved_url": final_url}
    text, declared = _decode_source_text(data, response.headers)
    if looks_like_html(text, declared):
        title = _TITLE.search(text)
        title = unescape(title[1]) if title else ""
        page = classify_text(readable_text(text, prefer_main=True), title=title)
        if page.get("reason") == "near_empty":
            # A page rendered with JavaScript may keep its whole article in the
            # <noscript> fallback, which is what a reader without JavaScript sees.
            fallback = classify_text(
                readable_text(text, prefer_main=True, include_noscript=True),
                title=title,
            )
            if fallback["status"] == "captured":
                page = fallback
            elif target := meta_refresh_target(text):
                # A redirect stub; follow it as one more hop. No script runs.
                raise SourceRedirect(target)
    elif declared in (None, "application/octet-stream") and b"%PDF-" in data[:1024]:
        page = _pdf_capture(data)
    elif declared and not declared.startswith("text/"):
        page = capture_failed("unreadable_type")
    else:
        page = classify_text(text)
    return {**page, "resolved_url": final_url}


def https_url(url: str) -> str:
    """Upgrade a plain-http citation to the https URL of the same page.

    Some search vendors return ``http://`` for pages served over HTTPS. The
    capture never fetches plaintext, so the page is requested over https, with
    the same host, path and query, and with a port only when a non-default one
    was given. Anything else (credentials, no host, another scheme) is left for
    the shared fetch to refuse.
    """
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return url
    if parts.scheme != "http" or not parts.hostname or parts.username or parts.password:
        return url
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    netloc = host if port in (None, 80) else f"{host}:{port}"
    return urlunsplit(("https", netloc, parts.path, parts.query, ""))


def _retry_after(exc: HTTPError) -> int:
    value = (exc.headers.get("Retry-After") if exc.headers else None) or ""
    try:
        seconds = int(value.strip())
    except ValueError:
        return RETRY_AFTER_DEFAULT_SECONDS
    return min(max(seconds, 0), RETRY_AFTER_MAX_SECONDS)


_CHALLENGE_HEADERS = ("x-vercel-mitigated", "cf-mitigated")


def is_bot_challenge(exc: HTTPError) -> bool:
    """A challenge page that a host marks in a response header, whatever its status."""
    headers = exc.headers
    return bool(headers) and any(
        (headers.get(name) or "").strip().lower() == "challenge"
        for name in _CHALLENGE_HEADERS
    )


def capture_direct(url: str) -> dict:
    url = https_url(url)
    started = time.monotonic()
    for attempt in (1, 2):
        try:
            # Every redirect target, including a meta refresh, is upgraded to
            # https before the next hop: plaintext is never fetched.
            return _with_source_response(url, _read_page, rewrite_url=https_url)
        except HTTPError as exc:
            if is_bot_challenge(exc):
                # Retrying gets the same challenge, and it is not a rate limit.
                return {**capture_failed("bot_challenge"), "resolved_url": exc.geturl()}
            if exc.code == 429 and attempt == 1:
                wait = _retry_after(exc)
                if time.monotonic() - started + wait <= RETRY_WAIT_BUDGET_SECONDS:
                    time.sleep(wait)
                    continue
            return {**capture_failed(f"http_{exc.code}"), "resolved_url": exc.geturl()}
    raise AssertionError("unreachable")


def capture_page(url: str) -> dict:
    return json.loads(_capture_source(url, insight=True))
