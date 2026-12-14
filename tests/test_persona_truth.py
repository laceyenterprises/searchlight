from __future__ import annotations

import hashlib
import io
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from decimal import Decimal
from http.client import BadStatusLine, IncompleteRead
from pathlib import Path
from urllib.error import HTTPError

import pytest
from conftest import Transport

from sew import cli
from sew.persona import capture, first_party, public_page
from sew.persona.catalog import JobBoard, load_study_set
from sew.persona.first_party import ReferenceClient, parse_job_board
from sew.persona.policy import PersonaError, PublicAccount
from sew.persona.spend import StudyLedger
from sew.persona.truth import FieldAnswer, consensus_truth, truth_by_tier
from sew.providers import CredentialResolver, HttpResponse

FIXTURES = Path(__file__).parent / "fixtures" / "persona"
DAY = date(2026, 12, 6)
ABOUT = "https://example-voice.example/about"
X_URL = "https://api.x.com/2/users/by/username/example_voice?user.fields=public_metrics"
X_ACCOUNT = PublicAccount("x", "example_voice")
BLUESKY_URL = "https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile?actor=example-voice.example"


class ReferenceTransport(Transport):
    def __init__(self, responses):
        super().__init__()
        self.responses = {url: iter(items) for url, items in responses.items()}

    def request(self, method, url, *, headers, json_body, timeout_seconds):
        self.calls.append((method, url, dict(headers), json_body))
        response = next(self.responses[url])
        if isinstance(response, Exception):
            raise response
        return response


def test_cli_capture_writes_separate_tiers_and_caches_page(tmp_path, monkeypatch):
    study = load_study_set(FIXTURES / "synthetic-study.yaml")
    profile = study.panel[0]
    panel = (
        replace(
            profile,
            accounts=(
                replace(profile.accounts[0], public_url=ABOUT),
                replace(profile.accounts[1], public_url=ABOUT),
                PublicAccount("github", "creator-a"),
                X_ACCOUNT,
                PublicAccount("newsletter", "example-voice", public_url=ABOUT),
            ),
        ),
    )
    board = replace(
        study.target_orgs[0], job_boards=(JobBoard("lever", "example-org"),)
    )
    study = replace(study, panel=panel, target_orgs=(board,))
    boards = json.loads((FIXTURES / "job-boards.json").read_text())
    data = {
        "https://www.googleapis.com/youtube/v3/channels?part=snippet%2Cstatistics&forHandle=%40example-voice": {
            "items": [
                {
                    "snippet": {"customUrl": "@example-voice"},
                    "statistics": {"subscriberCount": "12000"},
                }
            ]
        },
        BLUESKY_URL: {
            "handle": "example-voice.example",
            "followersCount": 42,
            "description": "sample-contact@example.test",
        },
        "https://api.github.com/users/creator-a": {
            "login": "CREATOR-A",
            "followers": 1234,
        },
        X_URL: {
            "data": {
                "username": "example_voice",
                "public_metrics": {"followers_count": 23100},
            }
        },
        "https://api.lever.co/v0/postings/example-org?mode=json": boards["lever"],
    }
    http = ReferenceTransport(
        {url: [HttpResponse(200, body)] * 2 for url, body in data.items()}
    )
    resolver = CredentialResolver(
        environ={
            "SEW_YOUTUBE_API_KEY": "fake-youtube-key",
            "SEW_GITHUB_API_KEY": "fake-github-key",
            "SEW_X_API_KEY": "fake-x-key",
            "SEW_MODE": "standalone",
        }
    )
    pages = []

    def read_page(url):
        pages.append(url)
        return public_page.PageSnapshot("a" * 64, 44, 43)

    run_capture = capture.capture_truth
    monkeypatch.setattr("sew.persona.catalog.load_set", lambda set_id: study)
    monkeypatch.setattr(capture, "_utc_day", DAY.isoformat)
    monkeypatch.setattr(
        capture,
        "capture_truth",
        lambda *a, **kw: run_capture(
            *a, **kw, transport=http, resolver=resolver, read_page=read_page
        ),
    )
    args = [
        "persona",
        "truth",
        "capture",
        "--set",
        study.set_id,
        "--run-dir",
        str(tmp_path),
        "--max-usd",
        "1",
        "--x-request-max-usd",
        "0.10",
    ]
    assert cli.main(args) == 0
    assert cli.main(args) == 0
    assert pages == [ABOUT]
    assert len(http.calls) == 10
    assert StudyLedger(tmp_path, max_usd=1).total() == Decimal("0.2")
    raw = (tmp_path / "truth.jsonl").read_text()
    rows = [json.loads(line) for line in raw.splitlines()]
    assert {row["as_of"] for row in rows} == {DAY.isoformat()}
    assert all(row["source_url"].startswith("https://") for row in rows)
    assert {
        (row["field"], row["tier"]): row["value"]
        for row in rows
        if isinstance(row["value"], int)
    } == {
        ("bluesky.followers", "first_party"): 42,
        ("bluesky.followers", "public_page"): 44,
        ("github.followers", "first_party"): 1234,
        ("newsletter.followers", "public_page"): 43,
        ("x.followers", "first_party"): 23100,
        ("youtube.followers", "first_party"): 12000,
        ("youtube.followers", "public_page"): 43,
    }
    assert (
        next(row for row in rows if row["field"] == "lever.jobs")["subject"]
        == "example-org"
    )
    assert all(
        row["content_sha256"] == "a" * 64
        for row in rows
        if row["tier"] == "public_page"
    )
    assert "withdrawn" not in raw
    for path in tmp_path.iterdir():
        data = path.read_bytes()
        for marker in (
            b"fake-youtube-key",
            b"fake-github-key",
            b"fake-x-key",
            b"sample-contact",
        ):
            assert marker not in data


def test_capture_writes_other_observations_after_http_protocol_errors(
    tmp_path, monkeypatch
):
    study = load_study_set(FIXTURES / "synthetic-study.yaml")
    creator = study.panel[0]
    github_url = "https://api.github.com/users/creator-a"
    study = replace(
        study,
        target_orgs=(),
        panel=(
            replace(
                creator,
                accounts=(
                    X_ACCOUNT,
                    PublicAccount("github", "creator-a", public_url=ABOUT),
                    creator.accounts[1],
                ),
            ),
        ),
    )
    http = ReferenceTransport(
        {
            X_URL: [
                HttpResponse(
                    200,
                    {
                        "data": {
                            "username": "example_voice",
                            "public_metrics": {"followers_count": 23},
                        }
                    },
                )
            ],
            github_url: [IncompleteRead(b"partial"), BadStatusLine("invalid status")],
            BLUESKY_URL: [
                HttpResponse(
                    200, {"handle": "example-voice.example", "followersCount": 42}
                )
            ],
        }
    )
    monkeypatch.setattr(capture, "_utc_day", DAY.isoformat)
    result = capture.capture_truth(
        study,
        tmp_path,
        max_usd=1,
        x_request_max_usd="0.1",
        transport=http,
        resolver=CredentialResolver(
            environ={"SEW_GITHUB_API_KEY": "test-github", "SEW_X_API_KEY": "test-x"}
        ),
        read_page=lambda _: public_page.PageSnapshot("a" * 64, 12, None),
    )
    assert [call[1] for call in http.calls] == [
        X_URL,
        github_url,
        github_url,
        BLUESKY_URL,
    ]
    rows = [json.loads(line) for line in result.path.read_text().splitlines()]
    assert {(row["field"], row["tier"]) for row in rows} == {
        ("x.followers", "first_party"),
        ("bluesky.followers", "first_party"),
        ("github.followers", "public_page"),
    }
    assert StudyLedger(tmp_path, max_usd=1).total() == Decimal("0.1")


def test_capture_keeps_paid_observation_when_its_request_crosses_midnight(
    tmp_path, monkeypatch
):
    study = load_study_set(FIXTURES / "synthetic-study.yaml")
    creator = replace(
        study.panel[0], accounts=(X_ACCOUNT, PublicAccount("x", "another_creator"))
    )
    study = replace(study, target_orgs=(), panel=(creator,))
    day = DAY.isoformat()

    class MidnightTransport(ReferenceTransport):
        def request(self, *args, **kwargs):
            nonlocal day
            response = super().request(*args, **kwargs)
            day = "2026-12-07"
            return response

    http = MidnightTransport(
        {
            X_URL: [
                HttpResponse(
                    200,
                    {
                        "data": {
                            "username": "example_voice",
                            "public_metrics": {"followers_count": 23},
                        }
                    },
                )
            ],
        }
    )
    monkeypatch.setattr(capture, "_utc_day", lambda: day)
    result = capture.capture_truth(
        study,
        tmp_path,
        max_usd=1,
        x_request_max_usd="0.1",
        transport=http,
        resolver=CredentialResolver(environ={"SEW_X_API_KEY": "test-x"}),
        read_page=lambda _: None,
    )
    assert [call[1] for call in http.calls] == [X_URL]
    row = json.loads(result.path.read_text())
    assert (row["field"], row["as_of"], row["value"]) == (
        "x.followers",
        DAY.isoformat(),
        23,
    )
    assert StudyLedger(tmp_path, max_usd=1).total() == Decimal("0.1")


@pytest.mark.parametrize("bound", ["0", "abc", "0.0000000001"])
def test_invalid_x_bound_rejected_before_capture_side_effects(tmp_path, bound):
    study = load_study_set(FIXTURES / "synthetic-study.yaml")
    http = ReferenceTransport({})
    run_dir = tmp_path / "run"
    with pytest.raises(PersonaError, match="invalid USD amount|positive cost bound"):
        capture.capture_truth(
            study, run_dir, max_usd=1, x_request_max_usd=bound, transport=http
        )
    assert not run_dir.exists()
    assert not http.calls


@pytest.mark.parametrize(
    ("provider", "job_id", "title", "salary"),
    [
        ("greenhouse", "11223", "Instrumentation Engineer", None),
        (
            "ashby",
            "ashby-opening-a",
            "Synthetic Data Lead",
            {"min": 120000, "max": 140000, "currency": "USD", "interval": "year"},
        ),
        (
            "lever",
            "lever-opening-a",
            "Example Platform Developer",
            {"min": 110000, "max": 135000, "currency": "USD", "interval": "year"},
        ),
    ],
)
def test_job_board_parsers(provider, job_id, title, salary):
    fixture = json.loads((FIXTURES / "job-boards.json").read_text())
    jobs = parse_job_board(provider, fixture[provider])
    assert len(jobs) == 1
    assert jobs[0]["id"] == job_id
    assert jobs[0]["title"] == title
    assert jobs[0]["url"].endswith(job_id)
    assert jobs[0].get("salary_ranges") == ([salary] if salary else None)
    assert "sample-contact" not in json.dumps(jobs)
    assert parse_job_board(provider, {"error": "bad response"}) is None
    assert parse_job_board(provider, [] if provider == "lever" else {"jobs": []}) == []


def test_billable_reference_skipped_at_shared_cap(tmp_path):
    prior = StudyLedger(tmp_path, max_usd=150)
    attempt = prior.reserve("arm:example", 149)
    assert attempt is not None
    prior.settle(attempt, 149)
    http = ReferenceTransport({})
    ledger = StudyLedger(tmp_path, max_usd=150)
    resolver = CredentialResolver(environ={"SEW_X_API_KEY": "test-reference-key"})
    client = ReferenceClient(http, resolver, ledger, x_request_max_usd=2)
    assert client.followers(X_ACCOUNT) is None
    assert client.skipped_billable == 1
    assert not http.calls
    assert ledger.total() == 149
    with pytest.raises(PersonaError, match="existing study spend cap"):
        StudyLedger(tmp_path, max_usd=151)


def test_retry_requires_fresh_reservation_and_unknown_charge_survives_restart(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(first_party.time, "sleep", lambda _: None)
    http = ReferenceTransport({X_URL: [HttpResponse(503, {})]})
    ledger = StudyLedger(tmp_path, max_usd=3)
    resolver = CredentialResolver(environ={"SEW_X_API_KEY": "test-reference-key"})
    client = ReferenceClient(http, resolver, ledger, x_request_max_usd=2)
    assert client.followers(X_ACCOUNT) is None
    assert len(http.calls) == 1
    assert client.skipped_billable == 1
    reopened = StudyLedger(tmp_path, max_usd=3)
    assert reopened.total() == 2
    assert reopened.reserve("grade:example", 2) is None
    reopened.settle(1, 1)
    assert reopened.reserve("grade:example", 2) is not None
    assert ledger.total() == 3


@pytest.mark.parametrize(
    ("retry_after", "expected_sleep"),
    [("2", [2]), ("0", [1]), ("30", []), ("Wed, 01 Jan 2098 00:00:00 GMT", [])],
)
def test_rate_limit_waits_before_reserving_retry(
    tmp_path, monkeypatch, retry_after, expected_sleep
):
    error = HTTPError(X_URL, 429, "rate limited", {"Retry-After": retry_after}, None)
    http = ReferenceTransport({X_URL: [error, HttpResponse(429, {})]})
    ledger = StudyLedger(tmp_path, max_usd=3)
    resolver = CredentialResolver(environ={"SEW_X_API_KEY": "test-reference-key"})
    delays = []

    def sleep(delay):
        assert len(http.calls) == 1
        assert ledger.total() == 1
        delays.append(delay)

    monkeypatch.setattr(first_party.time, "sleep", sleep)
    client = ReferenceClient(http, resolver, ledger, x_request_max_usd=1)
    assert client.followers(X_ACCOUNT) is None
    assert delays == expected_sleep
    assert len(http.calls) == ledger.total() == 1 + len(expected_sleep)


@pytest.mark.parametrize("error", [ConnectionResetError(), IncompleteRead(b"partial")])
def test_billable_transport_backoff_precedes_retry_reservation(
    tmp_path, monkeypatch, error
):
    http = ReferenceTransport({X_URL: [error, IncompleteRead(b"partial")]})
    ledger = StudyLedger(tmp_path, max_usd=3)
    resolver = CredentialResolver(environ={"SEW_X_API_KEY": "test-reference-key"})
    delays = []

    def sleep(delay):
        assert len(http.calls) == ledger.total() == 1
        delays.append(delay)

    monkeypatch.setattr(first_party.time, "sleep", sleep)
    client = ReferenceClient(http, resolver, ledger, x_request_max_usd=1)
    assert client.followers(X_ACCOUNT) is None
    assert delays == [1]
    assert len(http.calls) == ledger.total() == 2


def test_bluesky_author_feed_uses_utc_observation_date(tmp_path, monkeypatch):
    account = PublicAccount("bluesky", "example-voice.example")
    feed = [
        {"post": {
            "uri": f"at://example/{i}", "author": {"handle": account.handle},
            "record": {"text": label, "createdAt": timestamp},
        }}
        for i, (label, timestamp) in enumerate([
            ("late", "2026-12-06T22:00:00-05:00"),
            ("on day", "2026-12-07T01:00:00+05:00"),
            ("naive", "2026-12-06T12:00:00"),
        ])
    ]
    client = ReferenceClient(ReferenceTransport({}), CredentialResolver(environ={}), StudyLedger(tmp_path, max_usd=0))
    monkeypatch.setattr(client, "_get", lambda url, headers: {"feed": feed})
    assert client.author_posts(account, DAY) == [{"text": "on day", "format": "text"}]


def test_first_party_credential_and_x_cost_bound_are_required(tmp_path):
    ledger = StudyLedger(tmp_path, max_usd=3)
    http = ReferenceTransport({})
    no_keys = CredentialResolver(
        environ={"SEW_ENV_FILE": str(tmp_path / "missing.env")}
    )
    assert ReferenceClient(http, no_keys, ledger).followers(X_ACCOUNT) is None
    resolver = CredentialResolver(environ={"SEW_X_API_KEY": "test-reference-key"})
    assert ReferenceClient(http, resolver, ledger).followers(X_ACCOUNT) is None
    assert not http.calls
    assert ledger.total() == 0


def test_first_party_mismatched_identity_is_unavailable(tmp_path):
    ledger = StudyLedger(tmp_path, max_usd=0)
    http = ReferenceTransport(
        {
            "https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile?actor=creator-a.example": [
                HttpResponse(
                    200, {"handle": "name-alike.example", "followersCount": 17000}
                )
            ],
        }
    )
    client = ReferenceClient(http, CredentialResolver(environ={}), ledger)
    assert client.followers(PublicAccount("bluesky", "creator-a.example")) is None


def test_spend_reservations_serialize_across_ledger_instances(tmp_path):
    ledgers = [StudyLedger(tmp_path, max_usd=2) for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda ledger: ledger.reserve("grade:example", 2), ledgers)
        )
    assert results.count(None) == 1
    assert ledgers[0].total() == 2


def _answer(arm, value, source_arms=None):
    return FieldAnswer("creator-a", "bluesky.followers", value, arm, source_arms)


def test_consensus_leaves_out_scored_arm_and_deduplicates_underlying_sources():
    scored = _answer("arm-a", 700, ("source-a",))
    votes = [
        scored,
        _answer("alias-a", 120, ("source-a",)),
        _answer("arm-b", 97),
        _answer("arm-c", 100),
        _answer("arm-d", 103),
        _answer("arm-e", 700),
    ]
    assert consensus_truth(scored, votes[:-2], as_of=DAY) is None
    truth = consensus_truth(scored, votes, as_of=DAY)
    assert truth.value == 100
    assert truth.tier == "consensus"
    assert truth.source_arms == ("arm-b", "arm-c", "arm-d")
    assert truth_by_tier(scored, [], votes, as_of=DAY) == {"consensus": [truth]}


def test_recipe_provenance_tracks_fallback_and_derived_values_cast_no_votes():
    primary = _answer("arm-a", 100)
    fallback = _answer("arm-b", 100)
    recipe = FieldAnswer.recipe(
        primary.subject, primary.field, 100, [primary, fallback, fallback]
    )
    assert recipe.source_arms == ("arm-a", "arm-b")
    candidates = [
        primary,
        fallback,
        recipe,
        _answer("arm-c", 100),
        _answer("arm-d", 101),
    ]
    assert consensus_truth(recipe, candidates, as_of=DAY) is None
    assert (
        consensus_truth(
            primary,
            [primary, recipe, _answer("arm-c", 100), _answer("arm-d", 101)],
            as_of=DAY,
        )
        is None
    )
    candidates.append(_answer("arm-e", 102))
    surviving = consensus_truth(recipe, candidates, as_of=DAY)
    assert surviving.value == 101
    assert surviving.source_arms == ("arm-c", "arm-d", "arm-e")
    unknown = replace(recipe, source_arms=None)
    assert consensus_truth(unknown, candidates, as_of=DAY) is None


def test_disagreement_or_duplicate_voters_leave_field_coverage_only():
    answer = _answer("arm-a", 100)
    votes = [_answer("arm-b", 90), _answer("arm-c", 100), _answer("arm-d", 120)]
    assert truth_by_tier(answer, [], votes, as_of=DAY) == {}
    aliases = [
        _answer("arm-b", 100),
        _answer("alias-b", 100, ("arm-b",)),
        _answer("arm-c", 100),
    ]
    assert consensus_truth(answer, aliases, as_of=DAY) is None
    conflicting = [*aliases, _answer("arm-d", 100), _answer("arm-b", 101)]
    assert consensus_truth(answer, conflicting, as_of=DAY) is None


@pytest.mark.parametrize("values", [(97, 97, 100, 103), (97, 100, 103, 103)])
def test_consensus_refuses_tied_boundary_provenance(values):
    votes = [_answer(f"arm-{index}", value) for index, value in enumerate(values)]
    assert consensus_truth(_answer("scored", 100), votes, as_of=DAY) is None


@pytest.mark.parametrize(
    ("path", "pattern"),
    [("/about", "/about*"), ("/about", "*"), ("/about.html", "*.html")],
)
def test_robots_refusal_never_reads_creator_page(monkeypatch, path, pattern):
    calls = []

    def request(url):
        calls.append(url)
        return f"User-agent: *\nDisallow: {pattern}\nAllow: /public/\n".encode()

    monkeypatch.setattr(public_page, "_read_page", request)
    assert (
        public_page.capture_page_direct(f"https://example-voice.example{path}") is None
    )
    assert calls == ["https://example-voice.example/robots.txt"]


@pytest.mark.parametrize(
    "host",
    ["linkedin.com", "www.LinkedIn.com", "uk.linkedin.com", "lnkd.in", "linkedin.cn"],
)
def test_linkedin_is_excluded_before_robots_lookup(host, monkeypatch):
    def unexpected(*args):
        pytest.fail("LinkedIn request was attempted")

    monkeypatch.setattr(public_page, "_read_page", unexpected)
    monkeypatch.setattr(public_page.page_capture, "run_child", unexpected)
    url = f"https://{host}/in/creator-a"
    assert public_page.capture_page(url) is None
    assert public_page.capture_page_direct(url) is None


def test_logged_out_page_returns_hash_and_allowlisted_metrics(monkeypatch):
    raw = b'<meta name="subscriber_count" content="12,345"><p>sample-contact@example.test</p>'
    calls = []

    def read(url):
        calls.append(url)
        if url.endswith("/robots.txt"):
            return b"User-agent: *\nDisallow: /\nUser-agent: SearchlightReference\nAllow: /about$\n"
        return raw

    monkeypatch.setattr(public_page, "_read_page", read)
    assert public_page.capture_page_direct(ABOUT) == public_page.PageSnapshot(
        hashlib.sha256(raw).hexdigest(), None, 12345
    )
    assert calls == ["https://example-voice.example/robots.txt", ABOUT]


def test_newsletter_about_page_uses_exact_visible_label(monkeypatch):
    raw = b"<main><strong>14,321</strong> subscribers</main><aside>Over 20K followers</aside>"
    monkeypatch.setattr(
        public_page,
        "_read_page",
        lambda url: b"" if url.endswith("/robots.txt") else raw,
    )
    assert public_page.capture_page_direct(ABOUT) == public_page.PageSnapshot(
        hashlib.sha256(raw).hexdigest(), None, 14321
    )


def test_robots_redirect_is_refused_without_fetching_target(monkeypatch):
    calls = []

    def redirect(url):
        calls.append(url)
        raise HTTPError(
            url,
            302,
            "redirect",
            {"Location": "https://www.linkedin.com/robots.txt"},
            io.BytesIO(),
        )

    monkeypatch.setattr(public_page, "_read_page", redirect)
    assert public_page.capture_page_direct(ABOUT) is None
    assert calls == ["https://example-voice.example/robots.txt"]


@pytest.mark.parametrize("status", [302, 404])
def test_direct_target_http_error_is_unavailable(monkeypatch, status):
    body = io.BytesIO()

    def read(url):
        if url.endswith("/robots.txt"):
            return b""
        raise HTTPError(url, status, "", {}, body)

    monkeypatch.setattr(public_page, "_read_page", read)
    assert public_page.capture_page_direct(ABOUT) is None
    assert body.closed
