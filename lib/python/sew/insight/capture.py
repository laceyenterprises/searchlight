"""Capture readable citation evidence through the shared guarded fetch worker."""

from __future__ import annotations

import json
import re
import sys
import time
import zlib
from decimal import Decimal
from html import unescape
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit, urlunsplit

from .. import page_capture
from ..gap.calibrate import (
    SOURCE_CAPTURE_LIMIT,
    SourceRedirect,
    SourceTooLarge,
    _decode_content,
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
# The fetch deadline is 30 seconds from the moment the capture child is ready. A
# rate-limited page is retried only when the wait still leaves room for a full
# second attempt.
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
    """The first active ``<meta http-equiv="refresh">`` of a page."""

    CDATA_CONTENT_ELEMENTS = (
        *HTMLParser.CDATA_CONTENT_ELEMENTS,
        "iframe",
        "textarea",
        "title",
        "xmp",
        "noembed",
        "noframes",
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.content: str | None = None
        self.base_href: str | None = None
        self.template_depth = 0

    def handle_starttag(self, tag, attrs):
        # HTML ignores the self-closing slash on raw-text elements.
        # HTMLParser only enters CDATA mode automatically for ordinary start tags.
        if tag in self.CDATA_CONTENT_ELEMENTS:
            self.set_cdata_mode(tag)
        if tag == "template":
            self.template_depth += 1
        if self.template_depth or tag not in ("base", "meta"):
            return
        attrs = {key.lower(): value or "" for key, value in attrs}
        if tag == "base" and self.base_href is None and "href" in attrs:
            self.base_href = attrs["href"].strip()
        if (tag == "meta" and self.content is None
                and attrs.get("http-equiv", "").strip().lower() == "refresh"):
            self.content = attrs.get("content", "")

    handle_startendtag = handle_starttag

    def handle_endtag(self, tag):
        if tag == "template" and self.template_depth:
            self.template_depth -= 1


_REFRESH = re.compile(r"\s*(\d+(?:\.\d*)?)\s*[;,\s]\s*(?:url\s*=\s*)?(.*)", re.IGNORECASE | re.DOTALL)


def meta_refresh_target(markup: str, response_url: str = "") -> str | None:
    """URL of a meta refresh that fires within the allowed delay, else None."""
    parser = _MetaRefresh()
    parser.feed(markup)
    parser.close()
    match = _REFRESH.fullmatch(parser.content or "")
    if not match or Decimal(match[1]) > META_REFRESH_MAX_SECONDS:
        return None
    target = match[2].strip().strip("\"'").strip()
    if not target:
        return None
    try:
        base = urljoin(response_url, parser.base_href or "")
    except ValueError:
        base = response_url
    return urljoin(base, target)


def _pdf_capture(data: bytes) -> dict:
    try:
        from pypdf import PdfReader
        reader_info = pdf_reader_info()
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
        return {**capture_failed("pdf_unreadable"), "pdf_reader": reader_info}
    text = "\n".join(parts)
    if not text.strip():  # For example, an image-only scan.
        return {**capture_failed("pdf_unreadable"), "pdf_reader": reader_info}
    return {**classify_text(text), "pdf_reader": reader_info}


_PDF_HEADER_BYTES = 1024
_COMPRESSED_PREFIX_WINDOWS = {"gzip": (31,), "x-gzip": (31,), "deflate": (15, -15)}


def _sniff_untyped(head: bytes, headers) -> str | None:
    text, _ = _decode_source_text(head, headers)
    if looks_like_html(text.lstrip("\ufeff")):
        return "text/html"
    if b"%PDF-" in head:
        return "application/pdf"
    return None


def _read_untyped_body(response) -> tuple[bytes, str | None]:
    """Use the larger wire and decoded limits only after sniffing a PDF."""
    encoding = (response.headers.get("Content-Encoding") or "").strip().lower()
    windows = _COMPRESSED_PREFIX_WINDOWS.get(encoding)
    if windows:
        # Compressed framing may use more wire bytes than the decoded prefix.
        data = response.read(SOURCE_CAPTURE_LIMIT + 1)
        head = b""
        for window in windows:
            try:
                head = zlib.decompressobj(window).decompress(data, _PDF_HEADER_BYTES)
                break
            except zlib.error:
                continue
    else:
        data = response.read(_PDF_HEADER_BYTES)
        head = data

    media_type = _sniff_untyped(head, response.headers)
    limit = (
        PDF_CAPTURE_LIMIT if media_type == "application/pdf" else SOURCE_CAPTURE_LIMIT
    )
    if len(data) <= limit:
        data += response.read(limit + 1 - len(data))
    if len(data) > limit:
        raise SourceTooLarge(head=head)
    return _decode_content(data, encoding, limit=limit), media_type


def _read_page(response, final_url: str) -> dict:
    headers = response.headers
    if is_bot_challenge(headers):
        return {**capture_failed("bot_challenge"), "resolved_url": final_url}
    declared_type = headers.get_content_type() if headers.get("Content-Type") else None
    declared_pdf = declared_type == "application/pdf"
    untyped = declared_type in (None, "application/octet-stream")
    try:
        if untyped:
            data, sniffed = _read_untyped_body(response)
            media_type = sniffed or declared_type
        else:
            data = _source_bytes(
                response, limit=PDF_CAPTURE_LIMIT if declared_pdf else SOURCE_CAPTURE_LIMIT
            )
            media_type = declared_type
    except SourceTooLarge as exc:
        if declared_pdf or (
            untyped and _sniff_untyped(exc.head, headers) == "application/pdf"
        ):
            return {**capture_failed("pdf_too_large"), "resolved_url": final_url}
        raise
    except ValueError:
        if declared_pdf:
            return {**capture_failed("pdf_unreadable"), "resolved_url": final_url}
        raise
    if media_type == "application/pdf":
        return {**_pdf_capture(data), "resolved_url": final_url}
    text, _ = _decode_source_text(data, headers)
    if looks_like_html(text, media_type):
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
            elif target := meta_refresh_target(text, final_url):
                # A redirect stub; follow it as one more hop. No script runs.
                raise SourceRedirect(target)
    elif media_type and not media_type.startswith("text/"):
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
    if parts.scheme != "http" or not parts.hostname or "@" in parts.netloc:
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


def is_bot_challenge(headers) -> bool:
    """A challenge page that a host marks in a response header, whatever its status."""
    return bool(headers) and any(
        (headers.get(name) or "").strip().lower() == "challenge"
        for name in _CHALLENGE_HEADERS
    )


def capture_direct(url: str, *, guard=None) -> dict:
    def rewrite(target):
        target = https_url(target)
        if guard is not None:
            guard(target)
        return target

    url = rewrite(url)
    started = time.monotonic()
    for attempt in (1, 2):
        try:
            # Every redirect target, including a meta refresh, is upgraded to
            # https before the next hop: plaintext is never fetched.
            return _with_source_response(
                url, _read_page, rewrite_url=rewrite, stop_redirect=is_bot_challenge
            )
        except HTTPError as exc:
            if is_bot_challenge(exc.headers):
                # Retrying gets the same challenge, and it is not a rate limit.
                return {**capture_failed("bot_challenge"), "resolved_url": exc.geturl()}
            if exc.code == 429 and attempt == 1:
                wait = _retry_after(exc)
                if time.monotonic() - started + wait <= RETRY_WAIT_BUDGET_SECONDS:
                    time.sleep(wait)
                    continue
            return {**capture_failed(f"http_{exc.code}"), "resolved_url": exc.geturl()}
    raise AssertionError("unreachable")


def _child_command(*, guarded=False) -> list[str]:
    command = [
        sys.executable,
        "-c",
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from sew.insight.capture import child_main; child_main(guarded=len(sys.argv) > 2)",
        str(Path(__file__).resolve().parents[2]),
    ]
    if guarded:
        command.append("guarded")
    return command


def child_main(*, guarded=False) -> None:
    """Run in the capture child. An expected network failure is a typed result."""
    page_capture.serve(capture_direct, capture_failed, guarded=guarded)


def capture_page(
    url: str,
    *,
    startup_seconds: float = page_capture.STARTUP_SECONDS,
    fetch_seconds: float = page_capture.FETCH_SECONDS,
    guard=None,
    stop_at: float | None = None,
) -> dict:
    """One capture attempt in a child process. It records a failure and never raises one."""
    if guard is None and stop_at is None:
        result = page_capture.run_child(
            _child_command(),
            url,
            startup_seconds=startup_seconds,
            fetch_seconds=fetch_seconds,
        )
    else:

        def attempt():
            return page_capture.run_child(
                _child_command(guarded=guard is not None),
                url,
                startup_seconds=startup_seconds,
                fetch_seconds=fetch_seconds,
                guard=guard,
            )

        page_budget = startup_seconds + fetch_seconds
        result, _, _ = page_capture.with_retries(
            attempt,
            lambda child: child.reason,
            delays=(),
            budget=page_budget,
            stop_at=stop_at if stop_at is not None else time.monotonic() + page_budget,
        )
    if result.payload is None:
        return {**capture_failed(result.reason), **result.failure()}
    try:
        page = json.loads(result.payload)
        if not isinstance(page, dict):
            raise ValueError("capture result is not an object")
    except ValueError:
        return {**capture_failed("capture_worker_failed"), "error": "InvalidOutput"}
    return page


def failed_reason(page: dict) -> str | None:
    return page.get("reason") if page.get("status") == "capture_failed" else None


def capture_with_retries(
    capture, url: str, *, keep_going=None, delays=page_capture.RETRY_DELAYS
) -> dict:
    """``capture(url)`` as a page, retried on a transient failure.

    Records ``attempts`` and the reason of each failed attempt. A capture that
    raises (a custom callable; ``capture_page`` does not) is a
    ``capture_worker_failed`` attempt that names the exception class.
    """

    def attempt() -> dict:
        try:
            result = capture(url)
            return classify_text(result) if isinstance(result, str) else dict(result)
        except Exception as exc:  # An unreadable page is evidence of a capture failure.
            return {**capture_failed("capture_worker_failed"), "error": type(exc).__name__}

    page, attempts, reasons = page_capture.with_retries(
        attempt, failed_reason, keep_going=keep_going, delays=delays
    )
    if "attempts" in page:  # A record reused from an earlier tree keeps its own history.
        return page
    return {**page, "attempts": attempts, **({"attempt_reasons": reasons} if reasons else {})}
