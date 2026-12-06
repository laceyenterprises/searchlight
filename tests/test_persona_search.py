"""Offline contracts for all seven search arms and five task families."""

from dataclasses import asdict
from datetime import date

import pytest
from conftest import FakeModel, Transport

from sew.insight import grade
from sew.persona.arms import evidence, search
from sew.persona.catalog import JobBoard, PersonaSpec, TargetOrg
from sew.persona.policy import Creator, OptOuts, PersonaError, PublicAccount
from sew.providers import CredentialResolver, HttpResponse

DAY = date(2026, 12, 6)
PERSONA = PersonaSpec(
    "example-persona",
    "Teaches applied agents",
    (),
    ("agent testing",),
    ("engineers",),
    ("x",),
    (),
)
CREATOR = Creator(
    "creator-a", "Creator A", True, (PublicAccount("x", "example-voice"),)
)
ORG = TargetOrg("org-a", "Example Lab", (JobBoard("greenhouse", "example-lab"),))
KEYS = {
    f"SEW_{vendor}_API_KEY": "fixture-key"
    for vendor in ("EXA", "FIRECRAWL", "PARALLEL_WEB", "BRAVE", "TAVILY", "PERPLEXITY")
}
RESOLVER = CredentialResolver(environ=KEYS)
CASES = [
    (
        "discovery",
        "example-persona",
        "handle",
        "example-voice",
        "https://x.example/example-voice",
        "Public professional handle: @example-voice.",
    ),
    (
        "metrics",
        "creator-a",
        "followers",
        12345,
        "https://x.example/example-voice",
        "@example-voice reports 12345 followers.",
    ),
    (
        "content",
        "creator-a",
        "format",
        "tutorial",
        "https://x.example/example-voice/status/1",
        "@example-voice posted an original tutorial.",
    ),
    (
        "communities",
        "example-persona",
        "community_size",
        600,
        "https://community.example/agent-testers",
        "The agent testers community has 600 members.",
    ),
    (
        "org_signals",
        "org-a",
        "role_title",
        "Agent tester",
        "https://jobs.example/example-lab/1",
        "Example Lab has an open listing for Agent tester.",
    ),
]
ARM_IDS = (
    "exa.search",
    "exa.research",
    "firecrawl.search",
    "parallel.search",
    "brave.search",
    "tavily.search",
    "perplexity.sonar",
)


class RecordedTransport(Transport):
    def __init__(self, responses):
        super().__init__()
        self.responses = iter(responses)

    def request(self, method, url, *, headers, json_body, timeout_seconds):
        self.calls.append((method, url, dict(headers), json_body))
        expected_url, body = next(self.responses)
        assert url.split("?", 1)[0] == expected_url
        return HttpResponse(200, body)


def recorded(arm, url, passage):
    result = {"url": url, "title": "Synthetic result"}
    forecast = "Open this result for the full page."
    if arm == "exa.search":
        return [
            (
                "https://api.exa.ai/search",
                {"results": [{**result, "highlights": [forecast]}]},
            ),
            ("https://api.exa.ai/contents", {"results": [{**result, "text": passage}]}),
        ]
    if arm == "exa.research":
        return [
            ("https://api.exa.ai/agent/runs", {"id": "run_1", "status": "queued"}),
            (
                "https://api.exa.ai/agent/runs/run_1",
                {
                    "status": "completed",
                    "output": {"text": passage, "grounding": [{"citations": [result]}]},
                },
            ),
            ("https://api.exa.ai/contents", {"results": [{**result, "text": passage}]}),
        ]
    if arm == "firecrawl.search":
        return [
            (
                "https://api.firecrawl.dev/v2/search",
                {
                    "success": True,
                    "data": {"web": [{**result, "markdown": passage}]},
                    "creditsUsed": 3,
                },
            )
        ]
    if arm == "parallel.search":
        return [
            (
                "https://api.parallel.ai/v1/search",
                {"results": [{**result, "excerpts": [forecast]}]},
            ),
            (
                "https://api.parallel.ai/v1/extract",
                {"results": [{**result, "full_content": passage}]},
            ),
        ]
    if arm == "brave.search":
        return [
            (
                "https://api.search.brave.com/res/v1/llm/context",
                {
                    "grounding": {"generic": [{**result, "snippets": [passage]}]},
                    "sources": {url: result},
                },
            )
        ]
    if arm == "tavily.search":
        return [
            (
                "https://api.tavily.com/search",
                {"results": [{**result, "content": forecast}], "usage": {"credits": 2}},
            ),
            (
                "https://api.tavily.com/extract",
                {
                    "results": [{**result, "raw_content": passage}],
                    "usage": {"credits": 2},
                },
            ),
        ]
    assert arm == "perplexity.sonar"
    return [
        (
            "https://api.perplexity.ai/v1/agent",
            {"id": "resp_1", "status": "in_progress"},
        ),
        (
            "https://api.perplexity.ai/v1/agent/resp_1",
            {
                "status": "completed",
                "output": [
                    {
                        "type": "search_results",
                        "results": [{**result, "snippet": passage}],
                    },
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": passage,
                                "annotations": [{"type": "url_citation", **result}],
                            }
                        ],
                    },
                ],
                "usage": {"cost": {"total_cost": 0.021}},
            },
        ),
    ]


class Extractor(FakeModel):
    def __init__(self, claims):
        super().__init__([])
        self.claims = claims
        self.payloads = []

    def __call__(self, payload):
        self.payloads.append(payload)
        if payload["instructions"] == evidence.EXTRACT:
            return {"claims": self.claims}
        assert payload["instructions"] == evidence.VERIFY
        verdict = super().__call__(
            {
                "instructions": grade.VERIFY,
                "page": payload["page"],
                "claims": [
                    {
                        "c": str(claim["index"]),
                        "text": f"{claim['value']} {claim['as_of'] or ''}",
                    }
                    for claim in payload["claims"]
                ],
            }
        )
        return {
            "supported": {
                index: bool(flag) for index, flag in verdict["supported"].items()
            }
        }


def _run(arm, task, model, responses, *, queries=None, optouts=OptOuts()):
    transport = RecordedTransport(responses)
    result = search.run_search_arm(
        search.load_search_profiles([arm])[arm],
        task,
        run_date=DAY,
        extractor_model=model.model_id,
        extractor=model,
        transport=transport,
        resolver=RESOLVER,
        written_queries=queries,
        optouts=optouts,
        sleep=lambda _: None,
    )
    assert len(transport.calls) == len(responses)
    return result, transport.calls


@pytest.mark.parametrize("arm", ARM_IDS)
@pytest.mark.parametrize(
    ("family", "subject", "field", "value", "url", "passage"), CASES
)
def test_search_arm_recorded_responses(
    arm, family, subject, field, value, url, passage
):
    task = search.search_task(family, PERSONA, creator=CREATOR, org=ORG)
    arm_profiles = search.load_search_profiles()
    writer_calls = []

    def writer(payload):
        writer_calls.append(payload)
        return {
            "objective": f"Find relevant professional sources. {task.query}",
            "keyword_queries": ["example source records", "example topic evidence"],
        }

    queries = search.write_search_queries(
        task, tuple(arm_profiles.values()), writer=writer
    )
    model = Extractor(
        [{"field": field, "value": value, "as_of": DAY.isoformat(), "source": 1}]
    )
    responses = recorded(arm, url, f"{passage} Observed {DAY.isoformat()}.")
    result, calls = _run(arm, task, model, responses, queries=queries)
    assert result.status == "ok"
    assert result.cost["usd"] > 0
    assert result.evidence.dropped == ()
    assert [asdict(record) for record in result.evidence.records] == [
        {
            "task": family,
            "persona_or_subject": subject,
            "field": field,
            "value": value,
            "as_of": DAY.isoformat(),
            "source_url": url,
            "via": arm,
        }
    ]
    assert len(writer_calls) == 1
    assert task.query in writer_calls[0]["instructions"]
    assert len(model.payloads) == 2
    if arm == "parallel.search":
        assert calls[0][3]["client_model"] == model.model_id
        assert calls[0][3]["session_id"] == calls[1][3]["session_id"]
        assert calls[0][3]["search_queries"] == queries["keyword_queries"]
    if arm == "exa.search":
        assert calls[0][2]["Exa-Beta"] == "dynamic-highlights-2026-08-28"
    if arm == "perplexity.sonar":
        assert calls[0][3]["effort"] == "high"
        assert "search_context_size" not in calls[0][3]
        assert result.cost["usd"] == pytest.approx(0.021)


def test_profiles_mark_unverified_fields_and_reuse_key_slots():
    profiles = search.load_search_profiles()
    assert set(profiles) == set(ARM_IDS)
    for arm, profile in profiles.items():
        assert profile.runnable and profile.unverified
        assert profile.raw["docs"]
        assert all(
            flag["unverified"] and flag["note"]
            for flag in profile.raw["unverified_fields"].values()
        )
        assert profile.credential == (
            "parallel-web" if arm.startswith("parallel.") else profile.arm
        )


def test_unsupported_answer_cannot_borrow_a_passage_from_another_url():
    arm = "exa.research"
    url = "https://x.example/example-voice"
    task = search.search_task("metrics", PERSONA, creator=CREATOR)
    model = Extractor([{"field": "followers", "value": 12345, "source": 1}])
    responses = recorded(arm, url, "@example-voice has 12345 followers.")
    responses[-1][1]["results"][0]["url"] = "https://x.example/name-alike"
    result, _ = _run(arm, task, model, responses)
    assert not result.evidence.records
    assert result.evidence.dropped == (
        evidence.DroppedClaim(1, "source_text_unavailable"),
    )
    assert len(model.payloads) == 1


def test_perplexity_url_annotation_without_passage_does_not_earn_credit():
    arm = "perplexity.sonar"
    task = search.search_task("metrics", PERSONA, creator=CREATOR)
    model = Extractor([{"field": "followers", "value": 12345, "source": 1}])
    responses = recorded(arm, "https://x.example/example-voice", "12345 followers.")
    del responses[-1][1]["output"][0]["results"][0]["snippet"]
    result, _ = _run(arm, task, model, responses)
    assert not result.evidence.records
    assert result.evidence.dropped == (
        evidence.DroppedClaim(1, "source_text_unavailable"),
    )


def test_unsupported_claims_use_only_the_selected_source():
    task = search.search_task("metrics", PERSONA, creator=CREATOR)
    model = Extractor(
        [
            {"field": "followers", "value": 45678, "source": 1},
            {"field": "followers", "value": 45678, "source": 2},
            {"field": "followers", "value": 2026, "source": 1},
            {"field": "followers", "value": 12345, "source": 3},
            {"field": "followers", "value": 12345, "source": 1, "as_of": "2026-12-05"},
            {"field": "followers", "value": 12345, "source": 1},
        ]
    )
    responses = recorded(
        "brave.search",
        "https://x.example/example-voice",
        "@example-voice has 12345 followers.",
    )
    responses[0][1]["grounding"]["generic"].append(
        {
            "url": "https://x.example/name-alike",
            "snippets": ["@name-alike has 45678 followers."],
        }
    )
    result, _ = _run("brave.search", task, model, responses)
    assert [record.value for record in result.evidence.records] == [12345]
    assert [drop.reason for drop in result.evidence.dropped] == [
        "source_does_not_support_claim",
        "identity_mismatch",
        "year_like_count",
        "missing_source",
        "source_does_not_support_claim",
    ]
    assert "45678" not in model.payloads[1]["page"]


def test_filters_contact_and_optout_entries_before_extraction():
    task = search.search_task("discovery", PERSONA)
    model = Extractor(
        [
            {"field": "creator_name", "value": "contact@contact.example", "source": 1},
            {"field": "creator_name", "value": "Excluded Creator", "source": 1},
            {"field": "handle", "value": "example-voice", "source": 1},
        ]
    )
    responses = recorded(
        "firecrawl.search",
        "https://x.example/example-voice?utm_source=example",
        "Public handle: @example-voice.\nEmail contact@contact.example\nExcluded Creator endorses this post.",
    )
    result, _ = _run(
        "firecrawl.search",
        task,
        model,
        responses,
        optouts=OptOuts(names=frozenset({"excluded creator"})),
    )
    assert "contact@contact.example" not in repr(model.payloads)
    assert "Excluded Creator" not in repr(model.payloads)
    assert [drop.reason for drop in result.evidence.dropped] == [
        "disallowed_value",
        "opted_out",
    ]
    assert result.evidence.records[0].source_url == "https://x.example/example-voice"


def test_opted_out_creator_is_not_queried():
    with pytest.raises(PersonaError, match="eligible public creator"):
        search.search_task(
            "metrics",
            PERSONA,
            creator=CREATOR,
            optouts=OptOuts(handles=frozenset({"example-voice"})),
        )


def test_firecrawl_description_alone_is_not_page_evidence():
    model = Extractor([])
    responses = [
        (
            "https://api.firecrawl.dev/v2/search",
            {
                "data": {
                    "web": [
                        {
                            "url": "https://x.example/example-voice",
                            "description": "12345 followers",
                        }
                    ]
                }
            },
        )
    ]
    result, _ = _run(
        "firecrawl.search", search.search_task("discovery", PERSONA), model, responses
    )
    assert not model.payloads
    assert not result.evidence.records
