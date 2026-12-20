from dataclasses import asdict, replace
from datetime import date
import json
from pathlib import Path

import pytest

from conftest import Transport
from sew.insight.run import Ledger
from sew.persona.arms.structured import (
    EXA_PEOPLE,
    FIRECRAWL_STRUCTURED,
    PARALLEL_TASK,
    AlexandriaTool,
    ArmCell,
    ArmError,
    StructuredArms,
)
from sew.persona.arms.records import Evidence, TrapHit
from sew.persona.catalog import JobBoard, TargetOrg
from sew.persona.policy import OptOuts, PublicAccount
from sew.providers import CredentialResolver, HttpResponse

OBSERVED = date(2026, 12, 6)
FIXTURE = Path(__file__).parent / "fixtures/persona/structured-responses.json"


class PersonaTransport(Transport):
    def __init__(self, platform="x"):
        super().__init__()
        self.fixtures = json.loads(FIXTURE.read_text())
        self.platform = platform

    def request(self, method, url, *, headers, json_body, timeout_seconds):
        self.calls.append((method, url, dict(headers), json_body))
        if url == "https://api.exa.ai/search":
            return HttpResponse(200, self.fixtures["exa"])
        if url == "https://api.firecrawl.dev/v2/scrape":
            payload = self.fixtures["firecrawl"][self.platform]
            if len(json_body["alexandria"]) == 1:
                payload["data"]["alexandria"] = payload["data"]["alexandria"][1:]
                payload["data"]["creditsCost"] = 13
            return HttpResponse(200, payload)
        self.calls.pop()
        if url.endswith("/result"):
            self.calls.append((method, url, dict(headers), json_body))
            return HttpResponse(200, self.fixtures["parallel"])
        return super().request(
            method,
            url,
            headers=headers,
            json_body=json_body,
            timeout_seconds=timeout_seconds,
        )


def _executor(tmp_path, transport, cap=1.0):
    tools = {}
    for platform, profile_kind in [("linkedin", "profile"), ("x", "user")]:
        tools[platform, "profiles"] = AlexandriaTool(
            f"synthetic-{platform}",
            profile_kind,
            "url" if platform == "linkedin" else "username",
            {"handle": "username", "followers": "followersCount"},
            6,
            rows_path="accounts",
        )
        tools[platform, "posts"] = AlexandriaTool(
            f"synthetic-{platform}",
            "posts",
            "url" if platform == "linkedin" else "username",
            {
                "source_url": "url",
                "author_handle": "author.username",
                "published_on": "createdAt",
                "is_repost": "retweeted",
                "is_quote": "quoted",
                "is_reply": "reply",
                "reactions": "likeCount",
                "comments": "replyCount",
            },
            15,
            rows_path="items",
            limit_option="limit",
        )
    return StructuredArms(
        transport=transport,
        resolver=CredentialResolver(
            environ={
                "SEW_MODE": "standalone",
                "SEW_EXA_API_KEY": "exa-fixture-key",
                "SEW_PARALLEL_WEB_API_KEY": "parallel-fixture-key",
                "SEW_FIRECRAWL_API_KEY": "firecrawl-fixture-key",
            }
        ),
        ledger=Ledger(tmp_path / "ledger.json", max_usd=cap, arm_caps={}),
        firecrawl_tools=tools,
        sleep=lambda _: None,
    )


@pytest.mark.parametrize(
    "arm,platform",
    [
        (EXA_PEOPLE, "x"),
        (FIRECRAWL_STRUCTURED, "x"),
        (FIRECRAWL_STRUCTURED, "linkedin"),
        (PARALLEL_TASK, "x"),
    ],
)
def test_structured_feeds_drop_reposts_other_authors_and_unproven_originals(
    tmp_path, arm, platform
):
    transport = PersonaTransport(platform)
    executor = _executor(tmp_path, transport)
    result = executor.execute(
        arm,
        ArmCell(
            "metrics",
            "creator-a",
            OBSERVED,
            account=PublicAccount(platform, "@Example_Voice"),
        ),
    )
    assert [
        (record.field, record.value)
        for record in result.records
        if record.field != "followers"
    ] == [
        ("post", True),
        ("reactions", 26),
        ("comments", 4),
    ]
    assert all(
        record.persona_or_subject == "creator-a" and record.via == arm
        for record in result.records
    )
    dates = {record.field: record.as_of for record in result.records}
    assert dates["post"] == "2026-12-03"
    assert dates["reactions"] == OBSERVED.isoformat()
    assert "contact@example.invalid" not in str(asdict(result))
    assert result.traps.count(TrapHit("repost", "post")) == 2
    assert TrapHit("other_author", "post") in result.traps
    assert {
        "task",
        "persona_or_subject",
        "field",
        "value",
        "as_of",
        "source_url",
        "via",
    } == set(asdict(result.records[0]))
    if arm == EXA_PEOPLE:
        body = transport.calls[0][3]
        assert body["category"] == "people"
        assert body["query"] == "https://x.com/example_voice"
        assert set(body["contents"]) == {"summary"}
        assert "Task: metrics." in body["contents"]["summary"]["query"]
        summary = body["contents"]["summary"]
        assert "ISO 8601 date-time" in summary["query"]
        published = summary["schema"]["properties"]["posts"]["items"]["properties"][
            "published_on"
        ]
        assert "ISO 8601 date-time" in published["description"]
    if arm == FIRECRAWL_STRUCTURED:
        _, url, headers, body = transport.calls[0]
        assert url.endswith("/v2/scrape") and "x-request-id" in headers
        target = (
            {"username": "example_voice"}
            if platform == "x"
            else {"url": "https://www.linkedin.com/in/example_voice"}
        )
        assert body == {
            "alexandria": [
                {
                    "provider": f"synthetic-{platform}",
                    "capability": "user" if platform == "x" else "profile",
                    "options": target,
                },
                {
                    "provider": f"synthetic-{platform}",
                    "capability": "posts",
                    "options": {**target, "limit": 50},
                },
            ]
        }
    if arm == PARALLEL_TASK:
        assert [call[0] for call in transport.calls] == ["POST", "GET", "GET"]
        schema = transport.calls[0][3]["task_spec"]["output_schema"]
        assert schema["type"] == "json"
        assert set(schema["json_schema"]["properties"]) == {"profiles", "posts"}
        assert (
            "is_reply"
            in schema["json_schema"]["properties"]["posts"]["items"]["properties"]
        )


@pytest.mark.parametrize("arm", [EXA_PEOPLE, FIRECRAWL_STRUCTURED, PARALLEL_TASK])
def test_follower_count_requires_matching_handle_and_rejects_years(tmp_path, arm):
    result = _executor(tmp_path, PersonaTransport()).execute(
        arm,
        ArmCell(
            "metrics",
            "creator-a",
            OBSERVED,
            account=PublicAccount("x", "example_voice"),
        ),
    )
    (follower,) = [record for record in result.records if record.field == "followers"]
    assert follower.value == 17340
    assert follower.source_url == "https://x.com/example_voice"
    assert TrapHit("identity_mismatch", "followers") in result.traps
    assert TrapHit("year_like_count", "followers") in result.traps


def test_credit_cost_by_arm_is_persisted_after_filtering(tmp_path):
    executor = _executor(tmp_path, PersonaTransport())
    cell = ArmCell(
        "metrics", "creator-a", OBSERVED, account=PublicAccount("x", "example_voice")
    )
    for arm in (EXA_PEOPLE, FIRECRAWL_STRUCTURED, PARALLEL_TASK):
        executor.execute(arm, cell)
    ledger_text = (tmp_path / "ledger.json").read_text()
    data = json.loads(ledger_text)
    assert data["credits"] == {
        EXA_PEOPLE: 2,
        FIRECRAWL_STRUCTURED: 18,
        PARALLEL_TASK: 3,
    }
    assert data["spent"] == pytest.approx(
        {EXA_PEOPLE: 0.014, FIRECRAWL_STRUCTURED: 0.09, PARALLEL_TASK: 0.025}
    )
    assert (
        "fixture-key" not in ledger_text
        and "contact@example.invalid" not in ledger_text
    )
    reopened = Ledger(tmp_path / "ledger.json", max_usd=1.0, arm_caps={})
    assert reopened.credits == data["credits"]


def test_budget_and_optout_refusals_do_not_call_transport(tmp_path):
    transport = PersonaTransport()
    executor = _executor(tmp_path, transport, cap=0.01)
    cell = ArmCell(
        "metrics", "creator-a", OBSERVED, account=PublicAccount("x", "example_voice")
    )
    opted_out = replace(
        cell, optouts=OptOuts(accounts=frozenset({("twitter", "example_voice")}))
    )
    assert not executor.execute(EXA_PEOPLE, opted_out).records
    with pytest.raises(ArmError, match="spend budget"):
        executor.execute(FIRECRAWL_STRUCTURED, cell)
    assert not transport.calls


@pytest.mark.parametrize(
    "arm,task,account",
    [
        (EXA_PEOPLE, "discovery", None),
        (PARALLEL_TASK, "discovery", None),
        (FIRECRAWL_STRUCTURED, "content", PublicAccount("x", "example_voice")),
    ],
)
def test_name_optout_skips_submission(tmp_path, arm, task, account):
    transport = PersonaTransport()
    executor = _executor(tmp_path, transport)
    cell = ArmCell(
        task,
        "EXAMPLE Voice",
        OBSERVED,
        account=account,
        optouts=OptOuts(names=frozenset({"example voice"})),
    )
    assert not executor.execute(arm, cell).records
    assert not transport.calls
    assert not executor.ledger.reserved
    assert not executor.ledger.path.exists()


def test_exa_checks_extracted_profile_against_result_url(tmp_path):
    transport = PersonaTransport()
    transport.fixtures["exa"]["results"] = [
        {
            "url": "https://www.linkedin.com/in/example-voice",
            "summary": {
                "profiles": [
                    {
                        "source_url": "https://www.linkedin.com/IN/Other-Account",
                        "followers": 8900,
                        "public_professional": True,
                    },
                    {
                        "source_url": "https://www.linkedin.com/IN/Example-Voice?trk=x",
                        "followers": 5200,
                        "public_professional": True,
                    },
                ]
            },
        }
    ]
    result = _executor(tmp_path, transport).execute(
        EXA_PEOPLE, ArmCell("discovery", "Example Voice", OBSERVED)
    )
    assert [(row.field, row.value) for row in result.records] == [
        ("profile", "example-voice"),
        ("followers", 5200),
    ]
    assert result.traps == [TrapHit("identity_mismatch", "followers")]


@pytest.mark.parametrize(
    "url,source,accepted,mismatch",
    [
        ("https://x.com/example_voice/status/101", "example_voice", True, False),
        ("https://x.com/example_voice/status/101", "another_voice", False, True),
        ("https://x.com/another_voice/status/101", "example_voice", False, True),
        ("https://x.com/i/status/101", "example_voice", False, False),
        ("https://x.com/i/status/101", "another_voice", False, True),
        ("https://x.com/another_voice/status/101", "another_voice", False, True),
        ("https://x.com/example_voice/status/101", None, False, False),
    ],
)
def test_exa_checks_feed_profile_against_permalink_author(
    tmp_path, url, source, accepted, mismatch
):
    transport = PersonaTransport()
    row = {"followers": 5200}
    if source is not None:
        row["source_url"] = f"https://x.com/{source}"
    transport.fixtures["exa"]["results"] = [
        {"url": url, "summary": {"profiles": [row]}}
    ]
    result = _executor(tmp_path, transport).execute(
        EXA_PEOPLE,
        ArmCell(
            "metrics",
            "Example Voice",
            OBSERVED,
            account=PublicAccount("x", "example_voice"),
        ),
    )
    expected = [("followers", 5200, "https://x.com/example_voice")] if accepted else []
    assert [
        (row.field, row.value, row.source_url) for row in result.records
    ] == expected
    assert result.traps == (
        [TrapHit("identity_mismatch", "followers")] if mismatch else []
    )


@pytest.mark.parametrize(
    "task,subject",
    [("discovery", "Example Voice"), ("communities", "Agent evaluation groups")],
)
def test_parallel_default_brief_includes_cell_subject(tmp_path, task, subject):
    transport = PersonaTransport()
    _executor(tmp_path, transport).execute(
        PARALLEL_TASK, ArmCell(task, subject, OBSERVED)
    )
    assert f"Subject: {subject}." in transport.calls[0][3]["input"]


@pytest.mark.parametrize("arm", [EXA_PEOPLE, PARALLEL_TASK])
@pytest.mark.parametrize("missing", [True, False], ids=["omitted", "null"])
def test_extracted_feed_requires_explicit_non_quote(tmp_path, arm, missing):
    transport = PersonaTransport()
    if arm == EXA_PEOPLE:
        item = transport.fixtures["exa"]["results"][1]
        summary = json.loads(item["summary"])
        item["summary"] = summary
        posts = summary["posts"]
    else:
        posts = transport.fixtures["parallel"]["output"]["content"]["posts"]
    original_url = posts[0]["source_url"]
    for row in posts:
        if row["source_url"].split("?", 1)[0] == original_url:
            if missing:
                del row["is_quote"]
            else:
                row["is_quote"] = None
    result = _executor(tmp_path, transport).execute(
        arm,
        ArmCell(
            "content",
            "Example Voice",
            OBSERVED,
            account=PublicAccount("x", "example_voice"),
        ),
    )
    assert not result.records
    assert result.traps.count(TrapHit("repost", "post")) == 2


@pytest.mark.parametrize(
    "arm,bound,charged",
    [(EXA_PEOPLE, 0.027, 0.04), (FIRECRAWL_STRUCTURED, 0.105, 0.15)],
)
def test_measured_overrun_is_flagged_and_persisted(
    tmp_path, caplog, arm, bound, charged
):
    transport = PersonaTransport()
    transport.fixtures["exa"]["costDollars"]["total"] = 0.04
    transport.fixtures["firecrawl"]["x"]["data"]["creditsCost"] = 30
    executor = _executor(tmp_path, transport, cap=bound)
    cell = ArmCell(
        "metrics", "creator-a", OBSERVED, account=PublicAccount("x", "example_voice")
    )
    result = executor.execute(arm, cell)
    assert result.cost.basis == "measured_overrun"
    assert result.cost.usd == pytest.approx(charged)
    assert f"{arm} provider charged" in caplog.text
    assert executor.ledger.reserved[arm] == 0
    reopened = Ledger(executor.ledger.path, max_usd=bound, arm_caps={})
    assert reopened.spent == pytest.approx({arm: charged})
    with pytest.raises(ArmError, match="spend budget"):
        executor.execute(arm, cell)
    assert len(transport.calls) == 1


@pytest.mark.parametrize(
    "arm,responses,message,spent",
    [
        (EXA_PEOPLE, [TimeoutError()], "timeout", 0.027),
        (FIRECRAWL_STRUCTURED, [HttpResponse(400, {})], "HTTP 400", 0.0),
        (FIRECRAWL_STRUCTURED, [HttpResponse(503, {})], "HTTP 503", 0.075),
        (
            FIRECRAWL_STRUCTURED,
            [HttpResponse(503, {"data": {"creditsCost": 2}})],
            "HTTP 503",
            0.01,
        ),
        (
            FIRECRAWL_STRUCTURED,
            [HttpResponse(200, {"success": False})],
            "envelope",
            0.075,
        ),
        (
            PARALLEL_TASK,
            [HttpResponse(202, {"run_id": "run_1", "status": "running"})],
            "timed out",
            0.025,
        ),
        (
            PARALLEL_TASK,
            [HttpResponse(202, {"run_id": "run_1", "status": "failed"})],
            "did not complete",
            0.025,
        ),
        (
            PARALLEL_TASK,
            [
                HttpResponse(202, {"run_id": "run_1", "status": "completed"}),
                HttpResponse(404, {}),
            ],
            "HTTP 404",
            0.025,
        ),
    ],
)
def test_provider_failures_settle_reservation(
    tmp_path, monkeypatch, arm, responses, message, spent
):
    transport = PersonaTransport()
    pending = iter(responses)

    def request(*args, **kwargs):
        response = next(pending)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(transport, "request", request)
    executor = _executor(tmp_path, transport)
    now = 0

    def sleep(seconds):
        nonlocal now
        now += 60 * seconds

    executor.sleep = sleep
    executor.clock = lambda: now
    with pytest.raises(ArmError, match=message) as raised:
        executor.execute(
            arm,
            ArmCell(
                "content",
                "creator-a",
                OBSERVED,
                account=PublicAccount("x", "example_voice"),
            ),
        )
    if isinstance(responses[0], TimeoutError):
        assert raised.value.persona_stage == "timeout"
        assert raised.value.timeout_seconds == 30
    assert executor.ledger.reserved[arm] == 0
    reopened = Ledger(tmp_path / "ledger.json", max_usd=spent, arm_caps={})
    assert reopened.spent == pytest.approx({arm: spent})
    assert not reopened.reserve(arm, 0.001)


@pytest.mark.parametrize("expires", [False, True], ids=["recovers", "deadline"])
def test_parallel_get_retries_respect_deadline(tmp_path, monkeypatch, expires):
    transport = PersonaTransport()
    executor = _executor(tmp_path, transport)
    requests = []
    now = 0.0

    def sleep(seconds):
        nonlocal now
        now += seconds

    def request(method, url, *, headers, json_body, timeout_seconds):
        endpoint = url.rsplit("/", 1)[-1]
        requests.append((method, endpoint, timeout_seconds))
        if method == "POST":
            return HttpResponse(202, {"run_id": "run_1", "status": "running"})
        if len(requests) == 2:
            if expires:
                sleep(timeout_seconds)
            return HttpResponse(429, {})
        if endpoint == "run_1":
            return HttpResponse(200, {"status": "completed"})
        if len(requests) == 4:
            raise TimeoutError()
        return HttpResponse(200, {"output": {"type": "json", "content": {}}})

    monkeypatch.setattr(transport, "request", request)
    # In the deadline case the first status GET starts with one second left.
    executor.sleep = lambda seconds: sleep(299 if expires and seconds == 5 else seconds)
    executor.clock = lambda: now
    cell = ArmCell("discovery", "Example Voice", OBSERVED)
    if expires:
        with pytest.raises(ArmError, match="timed out") as raised:
            executor.execute(PARALLEL_TASK, cell)
        # The saved step names the stage and the limit that elapsed, nothing else.
        assert raised.value.persona_stage == "timeout"
        assert raised.value.timeout_seconds == 300
        assert requests == [("POST", "runs", 30), ("GET", "run_1", 1)]
    else:
        result = executor.execute(PARALLEL_TASK, cell)
        assert result.cost.basis == "tariff"
        assert [(method, endpoint) for method, endpoint, _ in requests] == [
            ("POST", "runs"),
            ("GET", "run_1"),
            ("GET", "run_1"),
            ("GET", "result"),
            ("GET", "result"),
        ]
    assert executor.ledger.reserved[PARALLEL_TASK] == 0
    assert json.loads(executor.ledger.path.read_text())["spent"] == pytest.approx(
        {PARALLEL_TASK: 0.025}
    )


@pytest.mark.parametrize(
    ("remaining", "last_limit", "reported_limit"),
    [(70, 7, 300), (120, 30, 30)],
)
def test_parallel_final_get_distinguishes_poll_deadline_from_request_timeout(
    tmp_path, monkeypatch, remaining, last_limit, reported_limit
):
    transport = PersonaTransport()
    executor = _executor(tmp_path, transport)
    now = 300 - remaining
    limits = []

    def sleep(seconds):
        nonlocal now
        now += seconds

    def request(*args, timeout_seconds, **kwargs):
        limits.append(timeout_seconds)
        sleep(timeout_seconds)
        raise TimeoutError()

    monkeypatch.setattr(transport, "request", request)
    executor.sleep = sleep
    executor.clock = lambda: now
    with pytest.raises(ArmError) as raised:
        executor._get("https://api.parallel.ai/v1/tasks/runs/run_1", {}, deadline=300)
    assert limits == [30, 30, last_limit]
    assert raised.value.persona_stage == "timeout"
    assert raised.value.timeout_seconds == reported_limit


def test_alexandria_without_receipt_uses_estimate(tmp_path):
    transport = PersonaTransport()
    del transport.fixtures["firecrawl"]["x"]["data"]["creditsCost"]
    executor = _executor(tmp_path, transport)
    result = executor.execute(
        FIRECRAWL_STRUCTURED,
        ArmCell(
            "metrics",
            "creator-a",
            OBSERVED,
            account=PublicAccount("x", "example_voice"),
        ),
    )
    assert result.records
    assert result.cost.basis == "estimate"
    assert result.cost.credits is None
    assert executor.ledger.reserved[FIRECRAWL_STRUCTURED] == 0
    assert json.loads(executor.ledger.path.read_text())["spent"] == pytest.approx(
        {FIRECRAWL_STRUCTURED: 0.105}
    )


@pytest.mark.parametrize(
    "override,message",
    [
        ({"fields": {"source_url": "url"}}, "must map is_quote"),
        ({"limit_option": None}, "requires a row limit"),
        ({"limit_option": ""}, "requires a row limit"),
        ({"limit_option": "  "}, "requires a row limit"),
    ],
)
def test_alexandria_validates_post_contract_before_submission(
    tmp_path, override, message
):
    transport = PersonaTransport()
    executor = _executor(tmp_path, transport)
    tool = executor.firecrawl_tools["x", "posts"]
    executor.firecrawl_tools["x", "posts"] = replace(tool, **override)
    with pytest.raises(ArmError, match=message):
        executor.execute(
            FIRECRAWL_STRUCTURED,
            ArmCell(
                "content",
                "creator-a",
                OBSERVED,
                account=PublicAccount("x", "example_voice"),
            ),
        )
    assert not transport.calls
    assert not executor.ledger.reserved


def test_x_authorless_post_requires_author_and_preserves_engagement(tmp_path):
    transport = PersonaTransport()
    posts = transport.fixtures["firecrawl"]["x"]["data"]["alexandria"][1]["data"][
        "items"
    ]
    post = posts[0]
    posts[:] = [
        {**post, "url": "https://twitter.com/i/status/101", "likeCount": 2000},
        {**post, "url": "https://x.com/example_voice/status/101"},
        {**post, "url": "https://x.com/i/status/102", "reply": True},
        {**post, "url": "https://x.com/i/status/103", "author": {}},
    ]
    result = _executor(tmp_path, transport).execute(
        FIRECRAWL_STRUCTURED,
        ArmCell(
            "content",
            "creator-a",
            OBSERVED,
            account=PublicAccount("x", "example_voice"),
        ),
    )
    assert [(record.field, record.value) for record in result.records] == [
        ("post", True),
        ("reactions", 2000),
        ("comments", 4),
    ]
    assert {record.source_url for record in result.records} == {
        "https://x.com/i/status/101"
    }
    assert not result.traps


def test_discovery_skips_x_routes():
    evidence = Evidence("discovery", "Example Voice", OBSERVED, EXA_PEOPLE, OptOuts())
    result = evidence.profiles(
        [
            {"source_url": f"https://x.com/{path}", "public_professional": True}
            for path in ("home", "search", "Explore", "i", "example_voice")
        ]
    )
    assert [record.value for record in result.records] == ["example_voice"]


def test_parallel_rejects_catalog_task_without_schema(tmp_path, monkeypatch):
    monkeypatch.setattr("sew.persona.arms.structured.TASK_FAMILIES", ("future_task",))
    transport = PersonaTransport()
    with pytest.raises(ArmError, match="no structured schema"):
        _executor(tmp_path, transport).execute(
            PARALLEL_TASK, ArmCell("future_task", "example", OBSERVED)
        )
    assert not transport.calls


def test_parallel_preserves_community_member_count(tmp_path):
    transport = PersonaTransport()
    url = "https://www.reddit.com/r/example"
    transport.fixtures["parallel"]["output"] = {
        "type": "json",
        "content": {"communities": [{"source_url": url, "members": "2,050"}]},
        "basis": [{"field": "communities.0", "citations": [{"url": url}]}],
    }
    result = _executor(tmp_path, transport).execute(
        PARALLEL_TASK, ArmCell("communities", "example", OBSERVED)
    )
    assert [(record.field, record.value) for record in result.records] == [
        ("community", True),
        ("members", 2050),
    ]
    assert not result.traps


def test_parallel_task_checks_job_board_and_row_citation(tmp_path):
    transport = PersonaTransport()
    valid = "https://boards.greenhouse.io/example-org/jobs/1234"
    wrong = "https://boards.greenhouse.io/example-other/jobs/4321"
    transport.fixtures["parallel"]["output"] = {
        "type": "json",
        "content": {
            "openings": [
                None,
                {
                    "source_url": valid.replace("example-org/jobs", "EXAMPLE-ORG/JOBS")
                    + "?ref=contact@example.invalid",
                    "experience_years_min": 3,
                },
                {"source_url": wrong, "experience_years_min": 1},
                {"source_url": valid.replace("1234", "1235")},
            ]
        },
        "basis": [
            {"field": "openings.1.source_url", "citations": [{"url": valid}]},
            {"field": "openings.2", "citations": [{"url": wrong}]},
            {
                "field": "openings",
                "citations": [{"url": valid.replace("1234", "1235")}],
            },
        ],
    }
    org = TargetOrg(
        "example-org", "Example Org", (JobBoard("greenhouse", "example-org"),)
    )
    result = _executor(tmp_path, transport).execute(
        PARALLEL_TASK, ArmCell("org_signals", org.id, OBSERVED, organization=org)
    )
    assert [
        (record.field, record.value, record.source_url) for record in result.records
    ] == [
        ("opening", True, valid),
        ("experience_years_min", 3, valid),
    ]


def test_parallel_keeps_a_successful_final_result_that_finishes_after_deadline(tmp_path, monkeypatch):
    transport = PersonaTransport()
    executor = _executor(tmp_path, transport)
    now = 299
    limits = []
    reply = {"output": {"type": "json", "content": {}}}

    def request(*args, timeout_seconds, **kwargs):
        nonlocal now
        limits.append(timeout_seconds)
        now = 301
        return HttpResponse(200, reply)

    monkeypatch.setattr(transport, "request", request)
    executor.clock = lambda: now
    assert executor._get("https://api.parallel.ai/v1/tasks/runs/run_1/result", {}, deadline=300) == reply
    assert limits == [1]
