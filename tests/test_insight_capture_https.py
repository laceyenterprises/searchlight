"""Plain-http citations are captured over https; rate limits get one retry."""

from email.message import Message
from io import BytesIO
from urllib.error import HTTPError

import pytest

from sew.insight import capture

LONG = "<html><body><p>" + "A page about ring buffers. " * 40 + "</p></body></html>"


class _Page(BytesIO):
    def __init__(self, body=LONG, content_type="text/html; charset=utf-8"):
        super().__init__(body.encode())
        self.headers = Message()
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

    def target(url):
        checked.append(url)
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

    monkeypatch.setattr(gap, "_safe_reachability_target", target)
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


def test_redirect_to_plain_http_is_still_refused(transport):
    routes, opened, _, _ = transport
    start = "https://factory.example.org/"
    routes[start] = _error(start, 301, Location="http://factory.example.org/x")
    with pytest.raises(ValueError, match="HTTPS"):
        capture.capture_direct("http://factory.example.org/")
    assert opened == [start]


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
