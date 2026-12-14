"""Offline contracts for all seven search arms and five task families."""

import json
from dataclasses import asdict, replace
from datetime import date

import pytest
from conftest import FakeModel, Transport

from sew.insight import grade
from sew.persona.arms import evidence, search, sources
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
        if isinstance(body, Exception):
            raise body
        if isinstance(body, HttpResponse):
            return body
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
        if payload["instructions"].startswith(evidence.EXTRACT):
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


def _run(arm, task, model, responses, *, queries=None, optouts=OptOuts(), **kwargs):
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
        **kwargs,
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
    task = search.search_task(
        family, PERSONA, creator=CREATOR, org=ORG, freshness_days=30
    )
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
    request = calls[0][3]
    if arm == "parallel.search":
        assert (
            request["advanced_settings"]["source_policy"]["after_date"] == "2026-11-06"
        )
        assert calls[0][3]["client_model"] == model.model_id
        assert calls[0][3]["session_id"] == calls[1][3]["session_id"]
        assert calls[0][3]["search_queries"] == queries["keyword_queries"]
    if arm == "exa.search":
        assert request["startPublishedDate"] == "2026-11-06T00:00:00.000Z"
        assert calls[0][2]["Exa-Beta"] == "dynamic-highlights-2026-08-28"
    if arm == "exa.research":
        assert "Only use sources published on or after 2026-11-06." in request["query"]
    if arm == "brave.search":
        assert request["freshness"] == "2026-11-06to2026-12-06"
    if arm == "firecrawl.search":
        assert request["tbs"] == "cdr:1,cd_min:11/06/2026,cd_max:12/06/2026"
    if arm == "tavily.search":
        assert request["start_date"] == "2026-11-06"
    if arm == "perplexity.sonar":
        assert (
            request["tools"][0]["filters"]["search_after_date_filter"] == "11/06/2026"
        )
        assert calls[0][3]["effort"] == "high"
        assert "search_context_size" not in calls[0][3]
        assert result.cost["usd"] == pytest.approx(0.021)


def test_profiles_mark_unverified_fields_and_reuse_key_slots():
    profiles = search.load_search_profiles()
    # perplexity.sonar is retired from the persona bench (PRBFIX-02): load it by name.
    assert set(profiles) == set(ARM_IDS) - {"perplexity.sonar"}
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


def test_perplexity_citation_matches_canonical_snippet_url():
    arm = "perplexity.sonar"
    url = "https://x.example/example-voice"
    task = search.search_task("metrics", PERSONA, creator=CREATOR)
    model = Extractor([{"field": "followers", "value": 12345, "source": 1}])
    responses = recorded(arm, url, "@example-voice has 12345 followers.")
    annotations = responses[-1][1]["output"][1]["content"][0]["annotations"]
    annotations[0]["url"] = (
        "https://X.Example/example-voice?utm_source=perplexity#about"
    )
    result, _ = _run(arm, task, model, responses)
    assert [record.source_url for record in result.evidence.records] == [url]


def test_exa_fetch_deduplicates_citations_before_selecting_targets():
    arm = "exa.research"
    url = "https://x.example/example-voice"
    task = search.search_task("metrics", PERSONA, creator=CREATOR)
    model = Extractor([{"field": "followers", "value": 12345, "source": 1}])
    responses = recorded(arm, url, "@example-voice has 12345 followers.")
    citations = responses[1][1]["output"]["grounding"][0]["citations"]
    citations[:] = [
        {"url": "https://X.Example/example-voice#about"},
        {"url": f"{url}?utm_source=extra"},
        {"url": f"{url}?ref=extra"},
        {"url": "https://x.example/other"},
        {"url": "https://x.example/private?utm_source=fixture-key"},
    ]
    result, calls = _run(arm, task, model, responses)
    assert calls[-1][3]["urls"] == [url, "https://x.example/other"]
    assert [record.source_url for record in result.evidence.records] == [url]


def test_public_url_preserves_port_and_path_case():
    assert sources.public_url("HTTPS://X.Example:8443/Profile") == (
        "https://x.example:8443/Profile"
    )
    assert sources.public_url("https://[2001:DB8::1]:8443/Profile") == (
        "https://[2001:db8::1]:8443/Profile"
    )


def test_perplexity_repeated_passages_fit_the_page_budget():
    arm = "perplexity.sonar"
    url = "https://x.example/example-voice"
    snippet = "@example-voice has 12345 followers."
    task = search.search_task("metrics", PERSONA, creator=CREATOR)
    model = Extractor([{"field": "followers", "value": 12345, "source": 1}])
    responses = recorded(arm, url, snippet)
    output = responses[-1][1]["output"]
    output.append(
        {
            "type": "fetch_url_results",
            "results": [
                {"url": url, "snippet": snippet},
                {"url": url, "snippet": "More context." * search.insight.PAGE_CHARS},
                {"url": url, "snippet": "Beyond the page limit."},
            ],
        }
    )
    result, _ = _run(arm, task, model, responses)
    page = model.payloads[0]["sources"][0]["text"]
    assert len(page) == search.insight.PAGE_CHARS
    assert page.count(snippet) == 1
    assert page.startswith(f"{snippet}\n\nMore context.")
    assert model.payloads[1]["page"] == page
    assert [record.value for record in result.evidence.records] == [12345]


@pytest.mark.parametrize("reply", [None, {"claims": "invalid"}])
def test_invalid_extractor_reply_preserves_billed_cost_and_latency(reply):
    arm = "perplexity.sonar"
    task = search.search_task("discovery", PERSONA)
    responses = recorded(arm, "https://x.example/example-voice", "Public profile.")
    ticks = iter([10.0, 10.05, 10.125])

    def model(payload):
        assert payload["instructions"].startswith(evidence.EXTRACT)
        return reply

    model.model_id = "test-extractor"
    result, _ = _run(arm, task, model, responses, clock=lambda: next(ticks))
    assert (result.status, result.error) == ("failed", "extractor_invalid_claims")
    assert result.evidence == evidence.Evidence((), ())
    assert len(result.reply_shapes) == 2
    assert result.cost["basis"] == "measured"
    assert result.cost["usd"] == pytest.approx(0.021)
    assert result.latency_ms == 125.0


def test_exa_search_deduplicates_result_urls_and_matches_returned_variant():
    arm = "exa.search"
    url = "https://x.example/example-voice"
    task = search.search_task("metrics", PERSONA, creator=CREATOR)
    model = Extractor([{"field": "followers", "value": 12345, "source": 1}])
    responses = recorded(arm, url, "@example-voice has 12345 followers.")
    responses[0][1]["results"] = [
        {"url": f"{url}#about"},
        {"url": f"{url}?utm_source=extra"},
        {"url": "https://x.example/other"},
    ]
    responses[1][1]["results"][0]["url"] += "?utm_source=contents"
    result, calls = _run(arm, task, model, responses)
    assert calls[-1][3]["urls"] == [url, "https://x.example/other"]
    assert [record.source_url for record in result.evidence.records] == [url]


@pytest.mark.parametrize(
    ("response", "status", "error", "basis"),
    [
        (HttpResponse(429, {}), "rate_limited", "post_step_http_429", "measured"),
        (HttpResponse(503, {}), "failed", "post_step_http_503", "estimate"),
        (TimeoutError(), "timeout", "post_step_timeout", "estimate"),
    ],
)
def test_failed_exa_fetch_is_not_successful_evidence(response, status, error, basis):
    arm = "exa.research"
    task = search.search_task("metrics", PERSONA, creator=CREATOR)
    model = Extractor([])
    responses = recorded(arm, "https://x.example/example-voice", "12345 followers.")
    responses[1][1]["costDollars"] = {"total": 0.5}
    responses[-1] = ("https://api.exa.ai/contents", response)
    result, _ = _run(arm, task, model, responses)
    assert (result.status, result.error) == (status, error)
    assert result.cost["basis"] == basis
    assert result.cost["usd"] == pytest.approx(0.5 if basis == "measured" else 0.503)
    assert result.evidence == evidence.Evidence((), ())
    assert not model.payloads


@pytest.mark.parametrize(
    ("response", "error", "stage", "has_client_limit"),
    [
        (HttpResponse(408, {}), "http_408", "search", False),
        (HttpResponse(504, {}), "http_504", "search", False),
        (TimeoutError(), "timeout", "timeout", True),
    ],
)
def test_initial_search_distinguishes_http_from_client_timeout(
    response, error, stage, has_client_limit
):
    arm = "exa.search"
    task = search.search_task("discovery", PERSONA)
    model = Extractor([])
    profile = search.load_search_profiles([arm])[arm]
    result, _ = _run(arm, task, model, [(profile.endpoint, response)])
    assert (result.status, result.error, result.stage) == ("timeout", error, stage)
    expected_limit = profile.timeout_seconds if has_client_limit else None
    assert result.timeout_seconds == expected_limit
    assert not model.payloads


@pytest.mark.parametrize("poll_error", ["poll_timeout", None])
def test_missing_poll_response_fails_arm_without_extraction(monkeypatch, poll_error):
    monkeypatch.setattr(
        search.insight, "_poll", lambda *args: (None, poll_error, False)
    )
    arm = "exa.research"
    task = search.search_task("metrics", PERSONA, creator=CREATOR)
    model = Extractor([])
    responses = recorded(arm, "https://x.example/example-voice", "12345 followers.")
    result, _ = _run(arm, task, model, responses[:1])
    assert result.status == "failed"
    assert result.error == (poll_error or "poll_response_missing")
    assert result.cost["usd"] > 0
    assert result.evidence == evidence.Evidence((), ())
    assert not model.payloads
    # A poll timeout reports the limit that elapsed; any other poll failure is a
    # poll-stage failure. Neither carries provider text.
    profile = search.load_search_profiles([arm])[arm]
    assert result.error_class == "ProviderError"
    if poll_error == "poll_timeout":
        assert (result.stage, result.timeout_seconds) == (
            "timeout",
            float(profile.timeout_seconds),
        )
    else:
        assert (result.stage, result.timeout_seconds) == ("poll", None)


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


@pytest.mark.parametrize(
    "source_name", ["Excluded Creator", "Excluded\u034f Creator", "Excluded\u200b Creator"]
)
def test_filters_contact_and_optout_entries_before_extraction(source_name):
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
        f"Public handle: @example-voice.\nEmail contact@contact.example\n{source_name} endorses this post.",
    )
    result, _ = _run(
        "firecrawl.search",
        task,
        model,
        responses,
        optouts=OptOuts(names=frozenset({"excluded creator"})),
    )
    forbidden = (
        "contact@contact.example",
        "endorses this post",
        source_name.casefold(),
        "excluded creator",
    )
    assert model.payloads
    assert model.payloads[0]["instructions"] == evidence.EXTRACT
    assert "Public handle: @example-voice." in model.payloads[0]["sources"][0]["text"]
    for payload in model.payloads:
        # Inspect JSON keys and values without escaping invisible Unicode.
        folded = json.dumps(payload, ensure_ascii=False).casefold()
        for term in forbidden:
            assert term not in folded
    assert [drop.reason for drop in result.evidence.dropped] == [
        "disallowed_value",
        "opted_out",
    ]
    assert result.evidence.records[0].source_url == "https://x.example/example-voice"


@pytest.mark.parametrize(
    ("wrapped_name", "name"),
    [
        ("Excluded Creator", "excluded creator"),
        ("Excluded\nCreator", "excluded creator"),
        ("Excluded\nCreator", "Ｅｘｃｌｕｄｅｄ\tCreator"),
        ("Excluded\nResearch\nCreator", "excluded research creator"),
    ],
)
def test_opted_out_name_is_removed_from_answer_and_both_model_passages(
    wrapped_name, name
):
    arm = "exa.research"
    url = "https://public.example/profile"
    public = "Public handle: @example-voice."
    passage = f"{public}\nEndorsed by {wrapped_name} on Tuesday."
    model = Extractor([{"field": "handle", "value": "example-voice", "source": 1}])
    result, _ = _run(
        arm,
        search.search_task("discovery", PERSONA),
        model,
        recorded(arm, url, passage),
        optouts=OptOuts(names=frozenset({name})),
    )
    assert [record.value for record in result.evidence.records] == ["example-voice"]
    extract, verify = model.payloads
    assert extract["answer"] == public
    assert extract["sources"][0]["text"] == public
    assert verify["page"] == public


def test_filtering_contact_line_cannot_reassemble_opted_out_name():
    optouts = OptOuts(names=frozenset({"excluded creator"}))
    text = "Public text\nExcluded\nContact email@public.example\nCreator"
    assert evidence._safe_text(text, optouts, "") == "Public text"


def test_opted_out_creator_is_not_queried():
    with pytest.raises(PersonaError, match="eligible public creator"):
        search.search_task(
            "metrics",
            PERSONA,
            creator=CREATOR,
            optouts=OptOuts(handles=frozenset({"example-voice"})),
        )


@pytest.mark.parametrize("family", ["metrics", "content"])
def test_name_optout_rejects_prebuilt_creator_task(family):
    task = search.search_task(family, PERSONA, creator=CREATOR)
    model = Extractor([])
    with pytest.raises(PersonaError, match="opted-out"):
        _run(
            "brave.search",
            task,
            model,
            [],
            optouts=OptOuts(names=frozenset({"creator a"})),
        )


@pytest.mark.parametrize("family", ["discovery", "communities", "org_signals"])
def test_query_handle_optout_rejects_tasks_without_accounts(family):
    task = search.search_task(family, PERSONA, org=ORG)
    task = replace(task, query=f"{task.query} @example-voice.bsky.social")
    with pytest.raises(PersonaError, match="search task targets an opted-out creator"):
        _run(
            "brave.search",
            task,
            Extractor([]),
            [],
            optouts=OptOuts(accounts=frozenset({("bluesky", "example-voice")})),
        )


@pytest.mark.parametrize(
    "queries",
    [
        {"objective": "Find Excluded Creator", "keyword_queries": ["agent testers"]},
        {"objective": "Find agent testers", "keyword_queries": ["＠Ｅxample-Voice"]},
    ],
)
def test_parallel_rejects_optouts_in_written_queries(queries):
    with pytest.raises(
        PersonaError, match="written queries target an opted-out creator"
    ):
        _run(
            "parallel.search",
            search.search_task("discovery", PERSONA),
            Extractor([]),
            [],
            queries=queries,
            optouts=OptOuts(
                handles=frozenset({"example-voice"}),
                names=frozenset({"excluded creator"}),
            ),
        )


@pytest.mark.parametrize(
    ("platform", "domain"),
    [
        ("bluesky", "example-voice.bsky.social"),
        ("substack", "example-voice.substack.com"),
        ("medium", "example-voice.medium.com"),
        ("github", "example-voice.github.io"),
    ],
)
def test_bare_opted_out_domains_are_removed_from_sources_and_claims(platform, domain):
    url = "https://x.example/public-profile"
    model = Extractor(
        [
            {"field": "handle", "value": domain, "source": 1},
            {"field": "handle", "value": f"other-{domain}", "source": 1},
        ]
    )
    responses = recorded(
        "brave.search",
        url,
        f"See @{domain}.\nBare profile: {domain}\nOther profile: other-{domain}",
    )
    result, _ = _run(
        "brave.search",
        search.search_task("discovery", PERSONA),
        model,
        responses,
        optouts=OptOuts(accounts=frozenset({(platform, "example-voice")})),
    )
    assert model.payloads[0]["sources"][0]["text"] == f"Other profile: other-{domain}"
    assert result.evidence.dropped == (evidence.DroppedClaim(1, "opted_out"),)
    assert [record.value for record in result.evidence.records] == [f"other-{domain}"]


@pytest.mark.parametrize("prefix", ["", "@", "%40"])
def test_bracketed_url_decodes_opted_out_bluesky_handle(prefix):
    optouts = OptOuts(handles=frozenset({"example-voice"}))
    assert evidence.opted_out(
        f"[https://bsky.app/profile/{prefix}%65xample-voice.bsky.social]", optouts
    )


@pytest.mark.parametrize(
    ("platform", "url"),
    [
        ("substack", "https://example-voice.substack.com/p/post"),
        ("medium", "https://example-voice.medium.com/post"),
        ("github", "https://example-voice.github.io/post"),
        ("bluesky", "https://bsky.app/profile/example-voice.bsky.social"),
        ("bluesky", "https://bsky.app/profile/@%65xample-voice.bsky.social"),
    ],
)
def test_opted_out_url_is_neither_fetched_nor_sent_as_text(platform, url):
    arm = "exa.research"
    task = search.search_task("discovery", PERSONA)
    model = Extractor([])
    responses = recorded(arm, url, f"Public links: <{url}>\n[{url}]\nOther material.")
    result, _ = _run(
        arm,
        task,
        model,
        responses[:-1],
        optouts=OptOuts(accounts=frozenset({(platform, "example-voice")})),
    )
    assert result.status == "ok"
    assert (
        evidence.evidence_url(url, OptOuts(handles=frozenset({"example-voice"})), "")
        is None
    )
    assert model.payloads[0]["sources"] == []
    assert model.payloads[0]["answer"] == "Other material."


def test_subdomain_creator_with_stated_count_can_earn_credit():
    creator = Creator(
        "creator-a", "Creator A", True, (PublicAccount("substack", "example-voice"),)
    )
    task = search.search_task("metrics", PERSONA, creator=creator)
    url = "https://example-voice.substack.com/p/weekly-notes"
    model = Extractor([{"field": "followers", "value": 2000, "source": 1}])
    responses = recorded("brave.search", url, "This newsletter has 2000 followers.")
    result, _ = _run("brave.search", task, model, responses)
    assert [record.value for record in result.evidence.records] == [2000]


@pytest.mark.parametrize(
    ("platform", "handle", "mention", "matches"),
    [
        ("bluesky", "example-voice", "@example-voice.bsky.social", True),
        ("bluesky", "example-voice.bsky.social", "@example-voice.bsky.social", True),
        ("bluesky", "example-voice", "@example-voice.bsky.social.example", False),
        ("bluesky", "example-voice", "@other-example-voice.bsky.social", False),
        ("bluesky", "voice.example", "@voice.example.bsky.social", False),
        ("x", "example-voice", "@example-voice.bsky.social", False),
    ],
)
def test_secondary_source_requires_exact_account_mention(
    platform, handle, mention, matches
):
    creator = replace(CREATOR, accounts=(PublicAccount(platform, handle),))
    task = search.search_task("metrics", PERSONA, creator=creator)
    model = Extractor([{"field": "followers", "value": 12345, "source": 1}])
    responses = recorded(
        "brave.search",
        "https://public.example/creator-metrics",
        f"{mention} has 12345 followers.",
    )
    result, _ = _run("brave.search", task, model, responses)
    if matches:
        assert [record.value for record in result.evidence.records] == [12345]
        assert not result.evidence.dropped
    else:
        assert not result.evidence.records
        assert result.evidence.dropped == (evidence.DroppedClaim(1, "identity_mismatch"),)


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


@pytest.mark.parametrize(
    ("url", "matches"),
    [
        ("https://example.com/2026/post", True),
        ("https://EXAMPLE.com/2026/post", True),
        ("https://www.example.com/2026/post", True),
        ("https://blog.example.com/2026/post", True),
        ("https://www.blog.example.com/post", True),
        ("https://notexample.com/2026/post", False),
        ("https://example.com.evil.test/post", False),
        ("https://com/post", False),
        ("https://other.test/post", False),
    ],
)
def test_bluesky_domain_handle_matches_its_own_domain_only(url, matches):
    creator = replace(CREATOR, accounts=(PublicAccount("bluesky", "example.com"),))
    task = search.search_task("content", PERSONA, creator=creator)
    page = sources.Page(url, "An original tutorial post.")
    assert evidence._matches_account(page, task.accounts) is matches


@pytest.mark.parametrize(
    ("url", "matches"),
    [
        ("https://www.example.com/2026/post", True),
        ("https://sub.www.example.com/2026/post", True),
        ("https://example.com/2026/post", False),
        ("https://blog.example.com/2026/post", False),
    ],
)
def test_www_bluesky_handle_matches_its_exact_host_and_subdomains(url, matches):
    page = sources.Page(url, "An original tutorial post.")
    assert evidence._matches_account(page, (("bluesky", "www.example.com"),)) is matches


def test_domain_handle_rule_is_limited_to_dotted_bluesky_handles():
    page = sources.Page("https://example.com/post", "Nothing relevant.")
    assert not evidence._matches_account(page, (("x", "example.com"),))
    page = sources.Page("https://example/post", "Nothing relevant.")
    assert not evidence._matches_account(page, (("bluesky", "example"),))
    page = sources.Page("https://other.test/post", "Hello @example.org here.")
    assert evidence._matches_account(page, (("bluesky", "example.org"),))


def test_claim_from_the_subjects_own_domain_is_kept():
    creator = replace(CREATOR, accounts=(PublicAccount("bluesky", "example.com"),))
    task = search.search_task("content", PERSONA, creator=creator)
    model = Extractor([{"field": "format", "value": "tutorial", "source": 1}])
    responses = recorded(
        "brave.search", "https://example.com/2026/post", "An original tutorial."
    )
    result, _ = _run("brave.search", task, model, responses)
    assert [record.value for record in result.evidence.records] == ["tutorial"]
    assert not result.evidence.dropped


class FlakyExtractor(Extractor):
    """Replies to the first extraction calls with `bad`, then behaves as Extractor."""

    def __init__(self, claims, bad):
        super().__init__(claims)
        self.bad = list(bad)

    def __call__(self, payload):
        if payload["instructions"].startswith(evidence.EXTRACT) and self.bad:
            self.payloads.append(payload)
            return self.bad.pop(0)
        return super().__call__(payload)


def test_invalid_extractor_reply_is_retried_once_without_new_searches():
    task = search.search_task("metrics", PERSONA, creator=CREATOR)
    url = "https://x.example/example-voice"
    model = FlakyExtractor(
        [{"field": "followers", "value": 12345, "source": 1}],
        [{"note": "no claims here", "items": []}],
    )
    # `_run` asserts that every recorded search response, and no other, is used.
    responses = recorded("brave.search", url, "@example-voice reports 12345 followers.")
    result, calls = _run("brave.search", task, model, responses)
    extractions = [
        p for p in model.payloads if p["instructions"].startswith(evidence.EXTRACT)
    ]
    assert len(extractions) == 2
    assert len(calls) == len(responses)
    assert extractions[0]["instructions"] == evidence.EXTRACT
    retry_note = extractions[1]["instructions"].removeprefix(evidence.EXTRACT)
    assert "response contract" in retry_note and retry_note.count("\n") == 0
    assert {k: v for k, v in extractions[1].items() if k != "instructions"} == {
        k: v for k, v in extractions[0].items() if k != "instructions"
    }
    assert (result.status, result.error) == ("ok", None)
    assert [record.value for record in result.evidence.records] == [12345]
    assert result.reply_shapes == ({"type": "object", "keys": ["note", "items"]},)


@pytest.mark.parametrize(
    ("bad", "shapes"),
    [
        (
            [{"results": [{"secret": "reply content"}]}, "reply content"],
            [{"type": "object", "keys": ["results"]}, {"type": "string"}],
        ),
        (
            [["reply content"], {"claims": "reply content", **{f"k{i}": 0 for i in range(12)}}],
            [
                {"type": "array"},
                {"type": "object", "keys": ["claims", *(f"k{i}" for i in range(9))]},
            ],
        ),
    ],
)
def test_two_invalid_extractor_replies_fail_with_shapes_and_no_content(bad, shapes):
    task = search.search_task("metrics", PERSONA, creator=CREATOR)
    model = FlakyExtractor([], bad)
    responses = recorded(
        "brave.search", "https://x.example/example-voice", "@example-voice has 5 followers."
    )
    result, _ = _run("brave.search", task, model, responses)
    assert (result.status, result.error) == ("failed", "extractor_invalid_claims")
    assert len(model.payloads) == 2
    assert list(result.reply_shapes) == shapes
    assert "reply content" not in json.dumps(result.reply_shapes)


def test_extractor_reply_shapes_redact_unsafe_keys():
    task = search.search_task("metrics", PERSONA, creator=CREATOR)
    unsafe_keys = [
        "contact@example.test",
        "415-555-0123",
        "Excluded Creator",
        "invalid\x00key",
        "fixture-key",
        "x" * 64 + " contact@example.test",
    ]
    model = FlakyExtractor([], [{"items": [], **dict.fromkeys(unsafe_keys)}])
    responses = recorded(
        "brave.search", "https://x.example/example-voice", "@example-voice has 5 followers."
    )
    result, _ = _run(
        "brave.search",
        task,
        model,
        responses,
        optouts=OptOuts(names=frozenset({"excluded creator"})),
    )
    assert result.status == "ok"
    assert result.reply_shapes == (
        {"type": "object", "keys": ["items", *(["<redacted>"] * len(unsafe_keys))]},
    )
