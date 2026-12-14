"""Insight capture: https only, redirects and noscript, PDFs, rate limits and challenges."""

import gzip
from email.message import Message
from io import BytesIO
import sys
import types
from urllib.error import HTTPError

import pytest

from sew.gap import calibrate as gap
from sew.gap.source_text import readable_text
from sew.insight import capture

LONG = "<html><body><p>" + "A page about ring buffers. " * 40 + "</p></body></html>"


class _Page(BytesIO):
    def __init__(self, body=LONG, content_type="text/html; charset=utf-8"):
        super().__init__(body.encode() if isinstance(body, str) else body)
        self.headers = Message()
        if content_type is not None:
            self.headers["Content-Type"] = content_type

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _error(url, code, **headers):
    message = Message()
    for key, value in headers.items():
        message[key.replace("_", "-")] = value
    return HTTPError(url, code, "status", message, BytesIO())


@pytest.fixture
def transport(monkeypatch):
    """A fake opener behind the shared guarded fetch; records every request."""
    import sew.gap.calibrate as gap

    routes, opened, checked, sleeps = {}, [], [], []

    def target(parsed):
        checked.append(parsed.geturl())
        return object()

    def open_request(request, target, timeout):
        assert request.full_url.startswith("https://"), "plaintext request"
        opened.append(request.full_url)
        result = routes[request.full_url]
        if isinstance(result, list):
            result = result.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(gap, "_resolve_public_address", target)
    monkeypatch.setattr(gap, "_open_reachability_request", open_request)
    monkeypatch.setattr(capture.time, "sleep", sleeps.append)
    return routes, opened, checked, sleeps


@pytest.mark.parametrize(
    "cited,fetched",
    [
        ("http://factory.example.org/", "https://factory.example.org/"),
        ("http://factory.example.org:80/a/b?x=1#frag", "https://factory.example.org/a/b?x=1"),
        ("http://factory.example.org:8080/a", "https://factory.example.org:8080/a"),
        ("http://Factory.example.org", "https://factory.example.org"),
        ("https://factory.example.org/a", "https://factory.example.org/a"),
    ],
)
def test_http_citation_is_fetched_as_https_and_never_as_http(transport, cited, fetched):
    routes, opened, checked, _ = transport
    routes[fetched] = _Page()
    page = capture.capture_direct(cited)
    assert page["status"] == "captured"
    assert page["resolved_url"] == fetched
    assert opened == checked == [fetched]


def test_http_citation_follows_the_vendors_https_redirect_with_an_explicit_port(transport):
    routes, opened, checked, _ = transport
    start = "https://factory.example.org/"
    routes[start] = _error(start, 301, Location="https://factory.example.org:443/")
    routes["https://factory.example.org:443/"] = _Page()
    page = capture.capture_direct("http://factory.example.org/")
    assert page["status"] == "captured"
    assert page["resolved_url"] == "https://factory.example.org:443/"
    assert opened == checked == [start, "https://factory.example.org:443/"]


@pytest.mark.parametrize("location", ["ftp://factory.example.org/x", "https://user:pw@factory.example.org/x"])
def test_redirect_to_another_scheme_or_credentials_is_still_refused(transport, location):
    routes, opened, _, _ = transport
    start = "https://factory.example.org/"
    routes[start] = _error(start, 301, Location=location)
    with pytest.raises(ValueError, match="HTTPS"):
        capture.capture_direct("http://factory.example.org/")
    assert opened == [start]


def test_redirect_to_plain_http_is_upgraded_and_never_fetched_as_http(transport):
    # A trailing-slash redirect that names http:// while the https form answers 200.
    routes, opened, checked, _ = transport
    start = "https://factory.example.org/a/b"
    routes[start] = _error(start, 301, Location="http://factory.example.org/a/b/")
    routes["https://factory.example.org/a/b/"] = _Page()
    page = capture.capture_direct(start)
    assert page["status"] == "captured"
    assert page["resolved_url"] == "https://factory.example.org/a/b/"
    assert opened == checked == [start, "https://factory.example.org/a/b/"]


def test_plain_http_redirect_with_credentials_is_refused(transport):
    routes, opened, _, _ = transport
    start = "https://factory.example.org/"
    routes[start] = _error(start, 301, Location="http://user:pw@factory.example.org/x")
    with pytest.raises(ValueError, match="HTTPS"):
        capture.capture_direct(start)
    assert opened == [start]


def test_redirect_upgrade_keeps_the_hop_limit(transport):
    routes, opened, _, _ = transport
    hops = gap.MAX_SOURCE_REDIRECTS
    for n in range(hops + 2):
        url = f"https://factory.example.org/{n}"
        routes[url] = _error(url, 302, Location=f"http://factory.example.org/{n + 1}")
    with pytest.raises(ValueError, match="redirects"):
        capture.capture_direct("https://factory.example.org/0")
    assert len(opened) == hops + 1


NOSCRIPT_ARTICLE = (
    "<html><head><title>Ring buffers</title></head><body><div id=app></div>"
    "<noscript><article><h1>Ring buffers</h1><p>"
    + "A ring buffer reuses one fixed block of memory. " * 30
    + "</p></article></noscript></body></html>"
)


def test_article_only_inside_noscript_is_captured(transport):
    routes, _, _, _ = transport
    url = "https://spa.example.org/post"
    routes[url] = _Page(NOSCRIPT_ARTICLE)
    page = capture.capture_direct(url)
    assert page["status"] == "captured"
    assert "A ring buffer reuses one fixed block of memory." in page["text"]


def test_noscript_notice_does_not_change_a_page_that_already_captures():
    body = LONG.replace("<body>", "<body><noscript>Please enable JavaScript</noscript>")
    assert readable_text(body, prefer_main=True) == readable_text(LONG, prefer_main=True)
    page = capture._read_page(_Page(body), "https://example.org/")
    assert page["text"] == readable_text(LONG, prefer_main=True)
    assert "enable JavaScript" not in page["text"]


def test_noscript_notice_alone_stays_near_empty():
    html = "<html><body><noscript>Please enable JavaScript</noscript></body></html>"
    page = capture._read_page(_Page(html), "https://example.org/")
    assert (page["status"], page["reason"]) == ("capture_failed", "near_empty")


def test_readable_text_defaults_are_unchanged():
    html = "<body><p>Visible</p><noscript><p>Fallback</p></noscript></body>"
    assert readable_text(html) == "Visible"
    assert readable_text(html, include_noscript=True) == "Visible\nFallback"


def _stub(target, delay="0"):
    return (
        f'<html><head><meta http-equiv="Refresh" content="{delay};url={target}">'
        "<script>location.replace('/x')</script></head><body></body></html>"
    )


def test_meta_refresh_stub_is_followed_to_its_target(transport):
    routes, opened, checked, _ = transport
    start = "https://factory.example.org/old"
    routes[start] = _Page(_stub("/new/path/"))
    routes["https://factory.example.org/new/path/"] = _Page()
    page = capture.capture_direct(start)
    assert page["status"] == "captured"
    assert "A page about ring buffers." in page["text"]
    assert page["resolved_url"] == "https://factory.example.org/new/path/"
    assert opened == checked == [start, "https://factory.example.org/new/path/"]


def test_meta_refresh_uses_first_active_document_base(transport):
    routes, opened, checked, _ = transport
    start = "https://factory.example.org/legacy/start"
    target = "https://factory.example.org/docs/article.html"
    routes[start] = _Page(_stub("article.html").replace(
        "<head>", '<head><template><base href="/ignored/"></template>'
        '<base href="http://factory.example.org/docs/"><base href="/also-ignored/">',
    ))
    routes[target] = _Page()
    assert capture.capture_direct(start)["resolved_url"] == target
    assert opened == checked == [start, target]


def test_meta_refresh_to_http_is_upgraded(transport):
    routes, opened, _, _ = transport
    start = "https://factory.example.org/old"
    routes[start] = _Page(_stub("http://factory.example.org/new/"))
    routes["https://factory.example.org/new/"] = _Page()
    assert capture.capture_direct(start)["status"] == "captured"
    assert opened == [start, "https://factory.example.org/new/"]


@pytest.mark.parametrize(
    "content", ["5;url=/new", "5; URL='/new'", "0, /new", "1.5;url=/new"]
)
def test_meta_refresh_forms(content):
    html = f'<meta http-equiv="refresh" content="{content}">'
    assert capture.meta_refresh_target(html) == "/new"


@pytest.mark.parametrize("content", ["6;url=/new", "30;url=/new", "0", "0;url=", "soon"])
def test_meta_refresh_not_followed(content):
    assert capture.meta_refresh_target(f'<meta http-equiv="refresh" content="{content}">') is None


def test_slow_meta_refresh_is_not_followed(transport):
    routes, opened, _, _ = transport
    start = "https://factory.example.org/old"
    routes[start] = _Page(_stub("/new/", delay="30"))
    page = capture.capture_direct(start)
    assert (page["status"], page["reason"]) == ("capture_failed", "near_empty")
    assert opened == [start]


@pytest.mark.parametrize("active", [False, True])
def test_template_refresh_is_inert(transport, active):
    routes, opened, _, _ = transport
    start, target = "https://example.org/start", "https://example.org/active"
    markup = (
        '<html><head><template><template></template>'
        '<meta http-equiv="refresh" content="0;url=/inert"></template>'
    )
    if active:
        markup += '<meta http-equiv="refresh" content="0;url=/active">'
        routes[target] = _Page()
    routes[start] = _Page(markup + "</head></html>")
    page = capture.capture_direct(start)
    if active:
        assert page["resolved_url"] == target
        assert page["status"] == "captured"
        assert opened == [start, target]
    else:
        assert page["reason"] == "near_empty"
        assert opened == [start]


def test_fractional_meta_refresh_respects_the_exact_delay_limit():
    assert capture.meta_refresh_target(_stub("/new", delay="5.0")) == "/new"
    assert capture.meta_refresh_target(_stub("/new", delay="5.5")) is None
    assert capture.meta_refresh_target(_stub("/new", delay="5.00000000000000001")) is None


@pytest.mark.parametrize("active", [False, True])
def test_self_closing_script_refresh_is_inert(transport, active):
    routes, opened, _, _ = transport
    start, target = "https://example.org/start", "https://example.org/active"
    markup = (
        '<html><head><script/>'
        '<meta http-equiv="refresh" content="0;url=/inert"></script>'
    )
    if active:
        markup += '<meta http-equiv="refresh" content="0;url=/active">'
        routes[target] = _Page()
    routes[start] = _Page(markup + "</head></html>")

    page = capture.capture_direct(start)
    assert opened == ([start, target] if active else [start])
    if active:
        assert page["resolved_url"] == target
    else:
        assert page["reason"] == "near_empty"


def test_meta_refresh_on_a_page_with_prose_is_not_followed(transport):
    routes, opened, _, _ = transport
    start = "https://factory.example.org/old"
    routes[start] = _Page(LONG.replace("<html>", _stub("/new/")[:6] + '<head><meta http-equiv="refresh" content="0;url=/new"></head>'))
    assert capture.capture_direct(start)["status"] == "captured"
    assert opened == [start]


def test_meta_refresh_loop_stops_at_the_hop_limit(transport):
    routes, opened, _, _ = transport
    url = "https://factory.example.org/loop"
    routes[url] = [_Page(_stub("/loop")) for _ in range(gap.MAX_SOURCE_REDIRECTS + 2)]
    with pytest.raises(ValueError, match="redirects"):
        capture.capture_direct(url)
    assert opened == [url] * (gap.MAX_SOURCE_REDIRECTS + 1)


def _fake_pypdf(monkeypatch, seen, text="Twelve jobs completed in the trial. " * 30):
    class Page:
        def extract_text(self):
            return text

    class Reader:
        def __init__(self, stream):
            seen.append(len(stream.getvalue()))
            self.pages = [Page()]

    monkeypatch.setitem(sys.modules, "pypdf", types.SimpleNamespace(PdfReader=Reader, __version__="0"))


@pytest.mark.parametrize("content_type", ["application/pdf", "application/octet-stream"])
def test_a_three_megabyte_pdf_is_read_and_parsed(monkeypatch, content_type):
    seen = []
    _fake_pypdf(monkeypatch, seen)
    body = b"%PDF-1.4\n" + b"0" * 3_000_000
    page = capture._read_page(_Page(body, content_type), "https://example.org/p.pdf")
    assert page["status"] == "captured" and "Twelve jobs" in page["text"]
    assert seen == [len(body)]


def test_pdf_text_stays_capped_at_the_character_limit(monkeypatch):
    _fake_pypdf(monkeypatch, [], text="x" * (gap.SOURCE_CAPTURE_LIMIT + 5000))
    page = capture._read_page(_Page(b"%PDF-1.4\n", "application/pdf"), "https://example.org/p.pdf")
    assert len(page["text"]) == gap.SOURCE_CAPTURE_LIMIT


@pytest.mark.parametrize("content_type", ["application/pdf", "application/octet-stream"])
def test_a_pdf_over_the_byte_limit_is_pdf_too_large(monkeypatch, content_type):
    seen = []
    _fake_pypdf(monkeypatch, seen)
    body = b"%PDF-1.4\n" + b"0" * capture.PDF_CAPTURE_LIMIT
    page = capture._read_page(_Page(body, content_type), "https://example.org/p.pdf")
    assert (page["status"], page["reason"]) == ("capture_failed", "pdf_too_large")
    assert seen == []


@pytest.mark.parametrize("content_type", ["text/html", "text/plain"])
def test_html_and_text_keep_the_smaller_limit(content_type):
    body = b"a" * (gap.SOURCE_CAPTURE_LIMIT + 1)
    with pytest.raises(ValueError, match="capture limit"):
        capture._read_page(_Page(body, content_type), "https://example.org/")


def test_an_untyped_non_pdf_body_keeps_the_smaller_limit():
    body = b"a" * (gap.SOURCE_CAPTURE_LIMIT + 1)
    with pytest.raises(ValueError, match="capture limit"):
        capture._read_page(_Page(body, "application/octet-stream"), "https://example.org/")


@pytest.mark.parametrize("compresslevel", [None, 0, 6])
def test_untyped_html_with_a_pdf_marker_keeps_the_smaller_limit(compresslevel):
    body = b"<html><main>Documentation of the %PDF- header. "
    body += b"Readable text. " * 200_000 + b"</main></html>"
    if compresslevel is not None:
        body = gzip.compress(body, compresslevel=compresslevel)
    response = _Page(body, None)
    if compresslevel is not None:
        response.headers["Content-Encoding"] = "gzip"
    with pytest.raises(gap.SourceTooLarge):
        capture._read_page(response, "https://example.org/")
    assert response.tell() == min(len(body), gap.SOURCE_CAPTURE_LIMIT + 1)


@pytest.mark.parametrize("compressed", [False, True])
def test_untyped_non_pdf_never_reads_past_the_smaller_wire_limit(compressed):
    body = b"a" * (gap.SOURCE_CAPTURE_LIMIT + 1)
    if compressed:
        body = gzip.compress(body, compresslevel=0)
    response = _Page(body, "application/octet-stream")
    if compressed:
        response.headers["Content-Encoding"] = "gzip"
    with pytest.raises(gap.SourceTooLarge):
        capture._read_page(response, "https://example.org/")
    assert response.tell() == gap.SOURCE_CAPTURE_LIMIT + 1


@pytest.mark.parametrize("compresslevel", [0, 6])
@pytest.mark.parametrize("oversized", [False, True])
def test_untyped_gzip_pdf_uses_pdf_limits(monkeypatch, compresslevel, oversized):
    monkeypatch.setattr(capture, "SOURCE_CAPTURE_LIMIT", 2048)
    monkeypatch.setattr(capture, "PDF_CAPTURE_LIMIT", 4096)
    seen = []
    _fake_pypdf(monkeypatch, seen)
    body = b"%PDF-1.4\n".ljust(4097 if oversized else 3000, b"0")
    response = _Page(gzip.compress(body, compresslevel=compresslevel), "application/octet-stream")
    response.headers["Content-Encoding"] = "gzip"
    page = capture._read_page(response, "https://example.org/p.pdf")
    if oversized:
        assert page["reason"] == "pdf_too_large"
        assert seen == []
    else:
        assert page["status"] == "captured"
        assert seen == [len(body)]


def test_a_missing_pdf_reader_is_recorded_as_such(monkeypatch):
    monkeypatch.setitem(sys.modules, "pypdf", None)
    page = capture._read_page(_Page(b"%PDF-1.4\n", "application/pdf"), "https://example.org/p.pdf")
    assert page["reason"] == "pdf_reader_missing"
    with pytest.raises(ImportError):
        capture.pdf_reader_info()


@pytest.mark.parametrize(
    "code,header",
    [(429, "x-vercel-mitigated"), (403, "cf-mitigated"), (429, "CF-Mitigated"), (503, "x-vercel-mitigated")],
)
def test_a_marked_challenge_is_recorded_at_once_without_a_retry(transport, code, header):
    routes, opened, _, sleeps = transport
    url = "https://example.org/guarded"
    routes[url] = [_error(url, code, **{header.replace("-", "_"): "challenge"}), _Page()]
    page = capture.capture_direct(url)
    assert (page["status"], page["reason"]) == ("capture_failed", "bot_challenge")
    assert page["resolved_url"] == url
    assert opened == [url] and sleeps == []


def test_challenge_stops_an_insight_redirect_but_gap_still_follows(transport):
    routes, opened, _, sleeps = transport
    start, target = "https://example.org/start", "https://example.org/target"
    routes[start] = _error(start, 302, Location="/target", cf_mitigated="challenge")
    routes[target] = _Page()
    assert capture.capture_direct(start) == {
        **capture.capture_failed("bot_challenge"),
        "resolved_url": start,
    }
    assert opened == [start] and sleeps == []

    routes[start] = _error(start, 302, Location="/target", cf_mitigated="challenge")
    opened.clear()
    assert "ring buffers" in gap._capture_source_direct(start)
    assert opened == [start, target]


def test_a_plain_429_then_200_still_captures(transport):
    routes, opened, _, sleeps = transport
    url = "https://example.org/limited"
    routes[url] = [_error(url, 429, x_vercel_mitigated="deny"), _Page()]
    assert capture.capture_direct(url)["status"] == "captured"
    assert opened == [url, url] and sleeps == [4]


@pytest.mark.parametrize("header", ["x-vercel-mitigated", "cf-mitigated"])
def test_a_successful_challenge_is_classified_without_reading_the_body(transport, header):
    routes, opened, _, sleeps = transport
    url = "https://example.org/guarded"
    response = routes[url] = _Page()
    response.headers[header] = "Challenge"
    page = capture.capture_direct(url)
    assert page == {**capture.capture_failed("bot_challenge"), "resolved_url": url}
    assert response.tell() == 0
    assert opened == [url] and sleeps == []


def test_https_failure_is_recorded_as_before(transport):
    routes, _, _, _ = transport
    url = "https://factory.example.org/gone"
    routes[url] = _error(url, 404)
    page = capture.capture_direct("http://factory.example.org/gone")
    assert (page["status"], page["reason"]) == ("capture_failed", "http_404")
    assert page["resolved_url"] == url


def test_credentials_are_not_rewritten_and_stay_refused(transport):
    with pytest.raises(ValueError, match="HTTPS"):
        capture.capture_direct("http://user:pw@factory.example.org/")


@pytest.mark.parametrize(
    "headers,waited",
    [({"Retry-After": "2"}, 2), ({"Retry-After": "600"}, 8), ({}, 4), ({"Retry-After": "soon"}, 4)],
)
def test_rate_limit_waits_then_retries_once(transport, headers, waited):
    routes, opened, _, sleeps = transport
    url = "https://example.org/limited"
    routes[url] = [_error(url, 429, **headers), _Page()]
    page = capture.capture_direct(url)
    assert page["status"] == "captured"
    assert opened == [url, url]
    assert sleeps == [waited]


def test_a_second_rate_limit_is_recorded_as_http_429(transport):
    routes, opened, _, sleeps = transport
    url = "https://example.org/limited"
    routes[url] = [_error(url, 429, Retry_After="1"), _error(url, 429, Retry_After="1")]
    page = capture.capture_direct(url)
    assert (page["status"], page["reason"]) == ("capture_failed", "http_429")
    assert page["resolved_url"] == url
    assert opened == [url, url] and sleeps == [1]


def test_rate_limit_wait_stays_inside_the_capture_deadline(transport, monkeypatch):
    routes, opened, _, sleeps = transport
    clock = iter([100.0, 100.0 + capture.RETRY_WAIT_BUDGET_SECONDS])
    monkeypatch.setattr(capture.time, "monotonic", lambda: next(clock))
    url = "https://example.org/limited"
    routes[url] = [_error(url, 429, Retry_After="8"), _Page()]
    page = capture.capture_direct(url)
    assert page["reason"] == "http_429"
    assert opened == [url] and sleeps == []


def test_other_statuses_are_not_retried(transport):
    routes, opened, _, sleeps = transport
    url = "https://example.org/broken"
    routes[url] = [_error(url, 503), _Page()]
    assert capture.capture_direct(url)["reason"] == "http_503"
    assert opened == [url] and sleeps == []


def test_gap_capture_still_refuses_plain_http_and_never_retries(transport):
    from sew.gap.calibrate import _capture_source_direct

    routes, opened, _, sleeps = transport
    with pytest.raises(ValueError, match="HTTPS URL without credentials"):
        _capture_source_direct("http://factory.example.org/")
    url = "https://example.org/limited"
    routes[url] = [_error(url, 429, Retry_After="1"), _Page()]
    with pytest.raises(HTTPError):
        _capture_source_direct(url)
    assert opened == [url] and sleeps == []


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("userinfo", ["@", ":@"])
def test_capture_refuses_even_empty_userinfo(transport, scheme, userinfo):
    url = f"{scheme}://{userinfo}factory.example.org/"
    assert capture.https_url(url) == url
    with pytest.raises(ValueError, match="without credentials"):
        capture.capture_direct(url)
    assert not transport[1]
