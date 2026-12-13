"""Capture readable citation evidence through the shared guarded fetch worker."""

from __future__ import annotations

import json
import re
import time
from html import unescape
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlunsplit

from ..gap.calibrate import (
    SOURCE_CAPTURE_LIMIT,
    _capture_source,
    _decode_source_text,
    _source_bytes,
    _with_source_response,
)
from ..gap.source_text import looks_like_html, readable_text

MIN_PAGE_CHARS = 500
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


def _pdf_capture(data: bytes) -> dict:
    try:
        from pypdf import PdfReader

        reader = PdfReader(BytesIO(data))
        parts, left = [], SOURCE_CAPTURE_LIMIT
        for page in reader.pages:
            text = page.extract_text() or ""
            parts.append(text[:left])
            left -= len(parts[-1]) + 1
            if left <= 0:
                break
    except Exception:  # Missing extra, corrupt/encrypted PDF or failed text extraction.
        return capture_failed("pdf_unreadable")
    text = "\n".join(parts)
    if not text.strip():  # For example, an image-only scan.
        return capture_failed("pdf_unreadable")
    return classify_text(text)


def _read_page(response, final_url: str) -> dict:
    declared_pdf = response.headers.get_content_type() == "application/pdf"
    try:
        data = _source_bytes(response)
    except ValueError:
        if declared_pdf:
            return {**capture_failed("pdf_unreadable"), "resolved_url": final_url}
        raise
    if declared_pdf:
        return {**_pdf_capture(data), "resolved_url": final_url}
    text, declared = _decode_source_text(data, response.headers)
    if looks_like_html(text, declared):
        title = _TITLE.search(text)
        page = classify_text(
            readable_text(text, prefer_main=True),
            title=unescape(title[1]) if title else "",
        )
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


def capture_direct(url: str) -> dict:
    url = https_url(url)
    started = time.monotonic()
    for attempt in (1, 2):
        try:
            return _with_source_response(url, _read_page)
        except HTTPError as exc:
            if exc.code == 429 and attempt == 1:
                wait = _retry_after(exc)
                if time.monotonic() - started + wait <= RETRY_WAIT_BUDGET_SECONDS:
                    time.sleep(wait)
                    continue
            return {**capture_failed(f"http_{exc.code}"), "resolved_url": exc.geturl()}
    raise AssertionError("unreachable")


def capture_page(url: str) -> dict:
    return json.loads(_capture_source(url, insight=True))
