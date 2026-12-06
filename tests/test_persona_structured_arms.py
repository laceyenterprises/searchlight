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
from sew.persona.arms.records import TrapHit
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
        assert set(body["contents"]) == {"summary"}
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
                    "source_url": valid + "?ref=contact@example.invalid",
                    "experience_years_min": 3,
                },
                {"source_url": wrong, "experience_years_min": 1},
                {"source_url": valid.replace("1234", "1235")},
            ]
        },
        "basis": [
            {"field": "openings.1", "citations": [{"url": valid}]},
            {"field": "openings.2", "citations": [{"url": wrong}]},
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
