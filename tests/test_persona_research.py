"""Offline research pack contracts using synthetic provider responses."""

import csv
from datetime import date, timedelta
from decimal import Decimal
import json
from urllib.parse import urlsplit

import pytest
import yaml
from conftest import FakeModel, Transport

from sew import cli
from sew.persona import billing
from sew.persona import research as tool
from sew.persona.arms import evidence
from sew.persona.catalog import TASK_FAMILIES, load_persona
from sew.persona.policy import PersonaError
from sew.persona.recipe import load_recipe
from sew.persona.report import SCHEMA, select_recipe
from sew.persona.run import recipe_executors
from sew.providers import CredentialResolver, HttpResponse

DAY = date(2026, 12, 7)
PROFILE = "https://x.com/author_a"
LOW = "https://x.com/low_voice"
OWNER = "https://x.com/account_owner"
ALIAS = "https://x.com/withdrawn_alias"
COMMUNITY = "https://www.reddit.com/r/examplebuilders"
THREAD = f"{COMMUNITY}/comments/abc123"
DISCUSSIONS = "https://github.com/example-org/repo/discussions"
ORG_DISCUSSIONS = "https://github.com/orgs/example-org/discussions"
HASHTAG = "https://x.com/hashtag/exampletesting"
JOB = "https://boards.greenhouse.io/example-org/jobs/123"
CONTACT = "creator-contact@example.test"
EXA_KEY = "synthetic-exa-research-credential"
BRAVE_KEY = "synthetic-brave-research-credential"
RECIPE = {
    "recipe": "fixture-hybrid",
    "from_study": "fixture-study",
    "tasks": {
        "discovery": ["exa.people", "brave.search"],
        "metrics": ["firecrawl.structured", "exa.people"],
        "content": ["exa.people"],
        "communities": ["brave.search"],
        "org_signals": ["brave.search"],
    },
}


def _profiles():
    return [
        {
            "url": url,
            "summary": {
                "profiles": [
                    {
                        "name": name,
                        "followers": count,
                        "public_professional": True,
                        "as_of": str(DAY),
                        "contact": CONTACT,
                        "debug": EXA_KEY,
                    }
                ]
            },
        }
        for url, name, count in (
            (PROFILE, "Creator A", 35000),
            (LOW, "Ｃreator  Low", 7500),
            (OWNER, "Account Owner", 35000),
            (ALIAS, "Example Withdrawal", 35000),
            ("https://x.com/not_public", "Example Private Person", 35000),
        )
    ]


def _posts():
    return [
        {
            "source_url": f"{PROFILE}/status/{idx}",
            "author_handle": "author_a",
            "is_repost": repost,
            "is_quote": False,
            "published_on": day,
            "format": media,
            "theme": "release testing",
            "reactions": count,
            "comments": 2,
            "text": f"Raw post text, family details and {CONTACT}",
        }
        for idx, day, media, count, repost in (
            (1, "2026-10-01", "video", 3, False),
            (2, "2026-12-01", "text", 8, False),
            (3, "2026-12-06", "video", 30, False),
            (4, "2026-12-07", "image", 1000, True),
        )
    ]


class ResearchTransport(Transport):
    def request(self, method, url, *, headers, json_body, timeout_seconds):
        self.calls.append((method, url, dict(headers), json_body))
        parts = urlsplit(url)
        if parts.netloc == "api.exa.ai" and parts.path == "/search":
            assert headers["x-api-key"] == EXA_KEY
            query = json_body["contents"]["summary"]["query"]
            if query.startswith("Task: discovery."):
                profiles = _profiles()
                profiles[-1]["summary"]["profiles"][0]["public_professional"] = False
                results = profiles
            else:
                assert json_body["query"] == PROFILE
                results = [
                    {
                        "url": PROFILE,
                        "summary": {
                            "profiles": [{"followers": 35000}],
                            "posts": _posts(),
                        },
                    }
                ]
            return HttpResponse(
                200, {"results": results, "costDollars": {"total": 0.008}}
            )
        if parts.netloc == "api.search.brave.com":
            query = json_body["q"]
            if query.startswith("Find public professional creator"):
                pages = [(ALIAS, "A professional researcher with 35000 followers.")]
            elif query.startswith("Find relevant public professional communities"):
                pages = [
                    (
                        COMMUNITY,
                        f"Examplebuilders has 600 members. Release testing is a recurring conversation.\nHome address {CONTACT}\n{EXA_KEY}",
                    ),
                    (HASHTAG, "#exampletesting is a public professional hashtag."),
                    (f"{THREAD}/release_testing_discussion", "Examplebuilders discussion."),
                    (DISCUSSIONS, "Repo discussions."),
                    (f"{DISCUSSIONS}/42", "Example-org/repo discussion."),
                    (ORG_DISCUSSIONS, "Example-org organization discussions."),
                    (f"{ORG_DISCUSSIONS}/23", "Example-org organization discussion."),
                ]
            else:
                assert "example-org" in query
                pages = [
                    (JOB, "Open role: Testing Engineer. Testing is a recurring ask.")
                ]
            return HttpResponse(
                200,
                {
                    "grounding": {
                        "generic": [
                            {"url": page, "snippets": [text]} for page, text in pages
                        ]
                    }
                },
            )
        pytest.fail("unexpected call in offline research fixture")


class ResearchModel(FakeModel):
    model_id = tool.DEFAULT_MODEL

    def ask(self, payload, meter):
        meter.reserve("model", "0.002")
        meter.record_charge(billing.Cost(Decimal("0.001"), None, "measured"))
        self.seen.append(payload)
        if payload["instructions"] == evidence.VERIFY:
            return {
                "supported": {str(claim["index"]): True for claim in payload["claims"]}
            }
        assert payload["instructions"] == evidence.EXTRACT
        data = {
            ALIAS: [("followers", 35000)],
            COMMUNITY: [
                ("community_name", "examplebuilders"),
                ("community_size", 600),
                ("conversation", "Release testing"),
                ("conversation", "Creator Low"),
                ("conversation", "Metrics Alias"),
            ],
            HASHTAG: [("hashtag", "#exampletesting")],
            f"{THREAD}/release_testing_discussion": [
                ("community_name", "examplebuilders"),
                ("hashtag", "#abc123"),
            ],
            DISCUSSIONS: [
                ("community_name", "repo"),
                ("hashtag", "#discussions"),
            ],
            f"{DISCUSSIONS}/42": [
                ("community_name", "example-org/repo"),
                ("hashtag", "#42"),
            ],
            ORG_DISCUSSIONS: [
                ("community_name", "example-org"),
                ("community_name", "orgs/example-org"),
            ],
            f"{ORG_DISCUSSIONS}/23": [("community_name", "example-org")],
            JOB: [("role_title", "Testing Engineer"), ("recurring_ask", "testing")],
        }
        return {
            "claims": [
                {"field": field, "value": value, "source": page["n"], "as_of": str(DAY)}
                for page in payload["sources"]
                for field, value in data[page["url"]]
            ]
        }


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    monkeypatch.setattr(tool, "today", lambda: DAY)
    monkeypatch.setattr(billing, "today", lambda: DAY)
    persona = tmp_path / "persona.yaml"
    persona.write_text("""\
id: fixture-persona
description: A builder who teaches reliable testing.
skills: [testing]
themes: [release testing]
audiences: [engineers]
platforms: [x]
exclusions: [reposts]
target_orgs: [example-org]
""")
    (tmp_path / "optout.txt").write_text("@account_owner\nname=Example Withdrawal\n")
    recipe = tmp_path / "recipe.yaml"
    recipe.write_text(yaml.safe_dump(RECIPE))
    return (
        persona,
        tmp_path / "pack",
        {
            "recipe_path": recipe,
            "max_usd": "0.15",
            "transport": ResearchTransport([]),
            "model": ResearchModel([]),
            "resolver": CredentialResolver(
                environ={
                    "SEW_EXA_API_KEY": EXA_KEY,
                    "SEW_BRAVE_API_KEY": BRAVE_KEY,
                }
            ),
        },
    )


def _rows(path):
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream))


def test_cli_init_writes_a_loadable_template_without_overwriting(tmp_path):
    persona = tmp_path / "persona.yaml"
    assert cli.main(["persona", "init", str(persona)]) == 0
    assert load_persona(persona).id == "developer-educator"
    persona.write_text("existing")
    assert cli.main(["persona", "init", str(persona)]) == 2
    assert persona.read_text() == "existing"


def test_fixture_pack_uses_recorded_arms_and_preserves_provenance(inputs):
    persona, pack, kwargs = inputs
    result = tool.research(persona, pack, **kwargs)
    assert set(file.name for file in pack.iterdir()) == {
        "README.md",
        "pack.html",
        "voices.csv",
        "metrics.csv",
        "spacing.csv",
        "content.md",
        "places.md",
        "signals.md",
        "recipe.yaml",
        "measurement.json",
    }
    voices = _rows(pack / "voices.csv")
    assert [(row["voice"], row["tier"], row["profile_url"]) for row in voices] == [
        ("Creator A", "10k_to_100k", PROFILE),
        ("voice-02", "below_10k", ""),
    ]
    metrics = {row["metric"]: row for row in _rows(pack / "metrics.csv")}
    assert set(metrics) == {
        "followers",
        "posts_per_week",
        "median_reactions",
        "median_comments",
        "engagement_rate",
    }
    assert metrics["posts_per_week"]["value"] == "0.5"
    assert metrics["followers"]["value"] == "35000"
    assert metrics["followers"]["source_urls"] == PROFILE
    assert all(
        row["as_of"] == str(DAY)
        and row["truth_tier"] == "unverified"
        and row["source_urls"]
        and row["source_arms"]
        for row in metrics.values()
    )
    assert "Above own median" in (pack / "content.md").read_text()
    assert "/status/3" in (pack / "content.md").read_text()
    assert "Theme · release testing" in (pack / "content.md").read_text()
    assert "Format · video" in (pack / "content.md").read_text()
    assert "600" in (pack / "places.md").read_text()
    assert "Release testing" in (pack / "places.md").read_text()
    assert HASHTAG in (pack / "places.md").read_text()
    assert "Testing Engineer" in (pack / "signals.md").read_text()
    assert "Recurring ask" in (pack / "signals.md").read_text()
    assert '<meta name="viewport"' in (pack / "pack.html").read_text()
    assert Decimal("0") < Decimal(result["committed_usd"]) <= Decimal("0.15")


def test_research_preserves_paid_work_across_utc_midnight(inputs, monkeypatch):
    persona, pack, kwargs = inputs
    transport, model = kwargs["transport"], kwargs["model"]
    request, ask = transport.request, model.ask
    next_day = DAY + timedelta(days=1)
    clock = DAY

    def cross_midnight(*args, **options):
        nonlocal clock
        response = request(*args, **options)
        clock = next_day
        return response

    def date_job_claims(payload, meter):
        result = ask(payload, meter)
        for claim in result.get("claims", ()):
            if claim["field"] in {"role_title", "followers"}:
                claim["as_of"] = str(clock)
        return result

    monkeypatch.setattr(tool, "today", lambda: clock)
    monkeypatch.setattr(billing, "today", lambda: clock)
    monkeypatch.setattr(transport, "request", cross_midnight)
    monkeypatch.setattr(model, "ask", date_job_claims)
    result = tool.research(persona, pack, **kwargs)

    readme = (pack / "README.md").read_text()
    assert f"Observed {DAY} to {next_day} UTC" in readme
    assert "Testing Engineer" in (pack / "signals.md").read_text()
    assert "Creator A" in (pack / "voices.csv").read_text()
    expected = sum(
        Decimal("0.008") if urlsplit(call[1]).netloc == "api.exa.ai" else Decimal("0.005")
        for call in transport.calls
    ) + Decimal("0.001") * len(model.seen)
    assert Decimal(result["committed_usd"]) == expected > 0
    assert f"${result['committed_usd']} committed" in readme


def test_guardrails_withhold_anonymous_and_opted_out_identities_and_unsafe_data(inputs):
    persona, pack, kwargs = inputs
    tool.research(persona, pack, **kwargs)
    forbidden = (
        "low_voice",
        "Creator Low",
        "account_owner",
        "Account Owner",
        "withdrawn_alias",
        "Example Withdrawal",
        "not_public",
        CONTACT,
        "Home address",
        "Raw post text",
        EXA_KEY,
        BRAVE_KEY,
        "/status/4",
    )
    for file in pack.iterdir():
        assert all(value not in file.read_text() for value in forbidden)
    requests = "\n".join(
        [json.dumps(call[3]) + call[1] for call in kwargs["transport"].calls]
        + [json.dumps(payload) for payload in kwargs["model"].seen]
    )
    assert all(
        value not in requests
        for value in (
            "account_owner",
            "Account Owner",
            "withdrawn_alias",
            CONTACT,
            "Home address",
            EXA_KEY,
            BRAVE_KEY,
            "Raw post text",
        )
    )


def test_community_links_use_the_community_identity(inputs):
    persona, pack, kwargs = inputs
    tool.research(persona, pack, **kwargs)
    places = (pack / "places.md").read_text()
    page = (pack / "pack.html").read_text()
    for name, url in (
        ("examplebuilders", THREAD),
        ("repo", DISCUSSIONS),
        ("example-org/repo", f"{DISCUSSIONS}/42"),
        ("example-org", ORG_DISCUSSIONS),
        ("example-org", f"{ORG_DISCUSSIONS}/23"),
    ):
        assert f"Community name · {name} · [Source]({url})" in places
        assert f'href="{url}"' in page
        assert f"Community name · {name}" in page
    assert "release_testing_discussion" not in places
    for value in ("#abc123", "#discussions", "#42"):
        assert value not in places and value not in page
    assert "Community name · orgs/example-org" not in places
    assert "Community name · orgs/example-org" not in page


def test_metrics_name_is_redacted_when_the_voice_is_demoted(inputs, monkeypatch):
    persona, pack, kwargs = inputs
    request = kwargs["transport"].request

    def demote(*args, **options):
        response = request(*args, **options)
        if args[1] == "https://api.exa.ai/search":
            query = options["json_body"]["contents"]["summary"]["query"]
            if query.startswith("Task: metrics."):
                response.body["results"][0]["summary"]["profiles"][0].update(
                    name="Ｍetrics  Alias", followers=7500
                )
        return response

    monkeypatch.setattr(kwargs["transport"], "request", demote)
    tool.research(persona, pack, **kwargs)
    assert _rows(pack / "voices.csv")[0]["voice"] == "voice-01"
    for file in pack.iterdir():
        assert "Metrics Alias" not in file.read_text()
        assert "Ｍetrics  Alias" not in file.read_text()


def test_malformed_structured_labels_do_not_fail_research_steps(inputs, monkeypatch):
    persona, pack, kwargs = inputs
    request = kwargs["transport"].request

    def malformed(*args, **options):
        response = request(*args, **options)
        if args[1] == "https://api.exa.ai/search":
            for result in response.body["results"]:
                summary = result["summary"]
                if summary.get("posts"):
                    themes = ("", "x" * 121, " release testing ")
                    for post, theme in zip(summary["posts"], themes):
                        post["theme"] = theme
                elif result["url"] == LOW:
                    summary["profiles"][0]["name"] = "x" * 121
                elif result["url"] == OWNER:
                    summary["profiles"][0]["name"] = "   "
        return response

    monkeypatch.setattr(kwargs["transport"], "request", malformed)
    tool.research(persona, pack, **kwargs)
    assert "Theme · release testing" in (pack / "content.md").read_text()
    assert _rows(pack / "voices.csv")[0]["voice"] == "Creator A"
    assert "failed" not in (pack / "README.md").read_text()


def test_own_profile_is_refused_as_an_input_and_baseline_is_not_a_research_flag(inputs):
    persona, pack, kwargs = inputs
    for addition in ("own_profile: '@account_owner'\n", "baseline: local.csv\n"):
        original = persona.read_text()
        persona.write_text(original + addition)
        with pytest.raises(PersonaError, match="unsupported fields"):
            tool.research(persona, pack, **kwargs)
        persona.write_text(original)
    persona.write_text(
        persona.read_text().replace("A builder", "A builder named @account_owner")
    )
    with pytest.raises(PersonaError, match="public research criteria"):
        tool.research(persona, pack, **kwargs)
    assert not kwargs["transport"].calls and not kwargs["model"].seen
    assert not pack.exists()


def test_failed_research_removes_only_directories_it_created(inputs, monkeypatch):
    persona, pack, kwargs = inputs
    existing = pack.parent / "existing"
    existing.mkdir()
    pack = existing / "new" / "nested" / pack.name

    def fail_validation(*args):
        assert pack.is_dir()
        raise PersonaError("fixture validation failed")

    monkeypatch.setattr(tool, "_validate_persona", fail_validation)
    with pytest.raises(PersonaError, match="fixture validation failed"):
        tool.research(persona, pack, **kwargs)

    assert existing.is_dir()
    assert not (existing / "new").exists()


def test_spend_cap_blocks_provider_and_model_before_attempt(inputs):
    persona, pack, kwargs = inputs
    result = tool.research(persona, pack, **{**kwargs, "max_usd": "0.004999999"})
    assert not kwargs["transport"].calls and not kwargs["model"].seen
    assert result["committed_usd"] == "0"
    assert "blocked" in (pack / "README.md").read_text()


def test_fallback_runs_available_arm_without_firecrawl_key(inputs):
    persona, pack, kwargs = inputs
    tool.research(persona, pack, **kwargs)
    calls = kwargs["transport"].calls
    assert all("firecrawl" not in call[1] for call in calls)
    assert sum("Task: metrics." in str(call[3]) for call in calls) == 1
    assert [
        row["source_arms"]
        for row in _rows(pack / "metrics.csv")
        if row["metric"] == "posts_per_week"
    ] == ["exa.people"]
    assert "1 unavailable" in (pack / "README.md").read_text()


def test_newest_published_carried_hybrid_and_cyclic_refusal(
    inputs, tmp_path, monkeypatch
):
    persona, pack, kwargs = inputs
    executors = recipe_executors()
    original = load_recipe(kwargs.pop("recipe_path"), executors)
    day = str(DAY)
    summary = {
        "schema": SCHEMA,
        "observation_date": day,
        "study": "published-fixture",
        "tasks": {task: {"metric": "fixture", "arms": {}} for task in TASK_FAMILIES},
    }
    carried = select_recipe(summary, original, executors)
    monkeypatch.chdir(tmp_path)
    for name, schema in (
        (f"{day}-fixture-study", SCHEMA),
        ("2026-12-12-other-study", "sew-insight-summary"),
        ("2026-12-01-older-fixture", SCHEMA),
    ):
        report = tmp_path / "reports" / name
        report.mkdir(parents=True)
        (report / "summary.json").write_text(json.dumps({**summary, "schema": schema}))
        (report / "recipe.yaml").write_text(yaml.safe_dump(carried))
    summary_only = tmp_path / "reports" / "2026-12-15-summary-only"
    summary_only.mkdir()
    (summary_only / "summary.json").write_text(json.dumps(summary))
    current = tmp_path / "reports" / f"{day}-fixture-study" / "recipe.yaml"
    assert tool.newest_recipe() == current
    valid = current.read_text()
    for invalid, message in (
        ("recipe.default", "cyclic"),
        ("missing.arm", "unresolved"),
    ):
        bad_recipe = yaml.safe_load(valid)
        bad_recipe["tasks"]["discovery"][0] = invalid
        current.write_text(yaml.safe_dump(bad_recipe))
        with pytest.raises(PersonaError, match=message):
            tool.research(persona, pack, **kwargs)
        assert (
            not kwargs["transport"].calls
            and not kwargs["model"].seen
            and not pack.exists()
        )
    current.write_text(valid)
    tool.research(persona, pack, **kwargs)
    resolved = load_recipe(pack / "recipe.yaml", executors)
    assert resolved.tasks == original.tasks
    assert resolved.sources["metrics"]["exa.people"] == [original.identity()]


class RefreshTransport(Transport):
    def __init__(self, day, *, missing=False, content_fallback=False):
        super().__init__()
        self.day = day
        self.missing = missing
        self.content_fallback = content_fallback
        self.followers = 40000
        self.extra_posts = ()

    def request(self, method, url, *, headers, json_body, timeout_seconds):
        self.calls.append((method, url, dict(headers), json_body))
        if url == "https://api.exa.ai/search":
            query = json_body["contents"]["summary"]["query"]
            assert query.startswith(("Task: metrics.", "Task: content."))
            assert json_body["query"] == PROFILE
            results = []
            if not self.missing and not (
                self.content_fallback and query.startswith("Task: content.")
            ):
                posts = []
                for idx, (age, reactions) in enumerate(
                    ((35, 2), (14, 18), (8, 38), (2, 58), *self.extra_posts), 11
                ):
                    posts.append(
                        {
                            "source_url": f"{PROFILE}/status/{idx}",
                            "author_handle": "author_a",
                            "is_repost": False,
                            "is_quote": False,
                            "published_on": str(self.day - timedelta(days=age)),
                            "format": "video",
                            "theme": "release testing",
                            "reactions": reactions,
                            "comments": 2,
                        }
                    )
                results = [
                    {
                        "url": PROFILE,
                        "summary": {
                            "profiles": [{"followers": self.followers}],
                            "posts": posts,
                        },
                    }
                ]
            return HttpResponse(
                200, {"results": results, "costDollars": {"total": 0.008}}
            )
        if urlsplit(url).netloc == "api.search.brave.com":
            assert "Find themes, formats" in json_body["q"]
            if self.missing:
                return HttpResponse(200, {"grounding": {"generic": []}})
            assert self.content_fallback
            return HttpResponse(
                200,
                {
                    "grounding": {
                        "generic": [
                            {
                                "url": f"{PROFILE}/status/13",
                                "snippets": [
                                    "Original professional video about release testing."
                                ],
                            }
                        ]
                    }
                },
            )
        pytest.fail("unexpected call in offline remeasurement fixture")


class RefreshModel(ResearchModel):
    def ask(self, payload, meter):
        if payload["instructions"] == evidence.EXTRACT:
            meter.reserve("model", "0.002")
            meter.record_charge(billing.Cost(Decimal("0.001"), None, "measured"))
            self.seen.append(payload)
            return {
                "claims": [{"field": "theme", "value": "release testing", "source": 1}]
            }
        return super().ask(payload, meter)


@pytest.fixture
def refresh(inputs, monkeypatch):
    from sew.persona import remeasure as refresh_tool

    persona, pack, kwargs = inputs
    recipe_path = kwargs.pop("recipe_path")
    recipe = yaml.safe_load(recipe_path.read_text())
    recipe["tasks"]["content"].append("brave.search")
    recipe_path.write_text(yaml.safe_dump(recipe))
    tool.research(persona, pack, recipe_path=recipe_path, **kwargs)
    day = DAY + timedelta(days=90)
    for module in (tool, billing, refresh_tool):
        monkeypatch.setattr(module, "today", lambda: day)
    kwargs.pop("max_usd")
    kwargs["transport"] = RefreshTransport(day)
    kwargs["model"] = RefreshModel([])
    return pack, day, kwargs


def test_remeasurement_diffs_two_captures_through_cli(refresh, monkeypatch):
    from sew.persona import remeasure as refresh_tool

    pack, day, kwargs = refresh
    run = refresh_tool.remeasure

    def offline(*args, **options):
        return run(*args, **options, **kwargs)

    monkeypatch.setattr(refresh_tool, "remeasure", offline)
    assert cli.main(["persona", "remeasure", "--pack", str(pack)]) == 0
    output = pack / f"remeasure-{day}"
    rows = {row["metric"]: row for row in _rows(output / "changes.csv")}
    assert rows["followers"]["previous"] == "35000"
    assert rows["followers"]["current"] == "40000"
    assert float(rows["followers"]["change"]) == pytest.approx(100 / 7)
    assert Decimal(rows["posts_per_week"]["change"]) == Decimal("0.25")
    assert float(rows["engagement_rate"]["change"]) == pytest.approx(
        (40 / 40000 - 21 / 35000) * 100
    )
    assert all(
        row["current_as_of"] == str(day) and row["status"] == "compared"
        for row in rows.values()
    )
    assert "Theme · release testing" in (output / "content.md").read_text()
    assert "status/14" in (output / "content.md").read_text()
    assert len(kwargs["transport"].calls) == 2
    assert cli.main(["persona", "remeasure", "--pack", str(pack)]) == 2
    assert len(kwargs["transport"].calls) == 2


def test_remeasurement_baseline_is_read_only_after_provider_and_model_requests(
    refresh, monkeypatch
):
    from pathlib import Path

    from sew.persona.remeasure import remeasure

    pack, day, kwargs = refresh
    kwargs["transport"].content_fallback = True
    baseline = pack.parent / "private-local-baseline.csv"
    baseline.write_text(
        "followers,posts_per_week,engagement_rate\n12347,0.1234567,0.0001234567\n"
    )
    original = Path.open
    reads = []

    def timed_open(path, *args, **options):
        if path == baseline:
            reads.append((len(kwargs["transport"].calls), len(kwargs["model"].seen)))
        return original(path, *args, **options)

    monkeypatch.setattr(Path, "open", timed_open)
    remeasure(pack, baseline_path=baseline, **kwargs)
    requests = kwargs["transport"].calls
    payloads = kwargs["model"].seen
    assert len(requests) == 3 and payloads
    assert reads == [(len(requests), len(payloads))]
    for forbidden in (
        str(baseline),
        baseline.name,
        "12347",
        "0.1234567",
        "0.0001234567",
    ):
        assert forbidden not in json.dumps([requests, payloads])
    output = pack / f"remeasure-{day}"
    assert "Theme · release testing" in (output / "content.md").read_text()
    gaps = {
        (row["tier"], row["metric"]): row for row in _rows(output / "tier-gaps.csv")
    }
    assert gaps["10k_to_100k", "followers"]["tier_minus_baseline"] == "27653"
    assert gaps["10k_to_100k", "followers"]["sample_size"] == "1"
    assert gaps["100k_to_1m", "followers"]["tier_minus_baseline"] == ""


def test_remeasurement_writes_growth_with_spacing_and_omits_small_panel_rho(refresh):
    from sew.persona.remeasure import remeasure

    pack, day, kwargs = refresh
    kwargs["transport"].extra_posts = ((90, 2), (29, 8), (21, 10))
    remeasure(pack, **kwargs)
    output = pack / f"remeasure-{day}"
    (growth,) = _rows(output / "growth.csv")
    assert growth["days_between_observations"] == "90"
    assert float(growth["growth_per_30d"]) == pytest.approx(1 / 21)
    assert growth["sample_covers_interval"] == "unmeasured"
    assert float(growth["posts_per_week"]) == 1
    assert float(growth["gap_cv"]) > 0
    changes = {row["metric"]: row for row in _rows(output / "changes.csv")}
    assert changes["gap_cv"]["current"] == growth["gap_cv"]
    assert changes["gap_cv"]["status"] == "no_previous"
    assert "Spearman ρ" not in (output / "growth.md").read_text()


def test_remeasurement_baseline_posts_stay_in_local_outputs(refresh, monkeypatch):
    from pathlib import Path

    from sew.persona import remeasure as refresh_tool

    pack, day, kwargs = refresh
    baseline = pack.parent / "own-analytics.csv"
    baseline.write_text(
        "published,impressions,reactions,comments\n"
        + "\n".join(
            f"{day - timedelta(days=age)}T09:00:00+02:00,{987654321 * i},{i},0"
            for i, age in enumerate((45, 40, 35, 30, 25, 1), 1)
        )
        + "\n"
    )
    original = Path.open
    reads = []

    def timed_open(path, *args, **options):
        if path == baseline:
            reads.append((len(kwargs["transport"].calls), len(kwargs["model"].seen)))
        return original(path, *args, **options)

    run = refresh_tool.remeasure

    def offline(*args, **options):
        return run(*args, **options, **kwargs)

    monkeypatch.setattr(Path, "open", timed_open)
    monkeypatch.setattr(refresh_tool, "remeasure", offline)
    assert (
        cli.main(
            [
                "persona",
                "remeasure",
                "--pack",
                str(pack),
                "--baseline-posts",
                str(baseline),
            ]
        )
        == 0
    )
    requests = kwargs["transport"].calls
    payloads = kwargs["model"].seen
    assert requests and reads == [(len(requests), len(payloads))]
    output = pack / f"remeasure-{day}"
    rows = {row["bucket"]: row for row in _rows(output / "own-spacing.csv")}
    assert rows["4–7 days"]["posts"] == "4"
    assert float(rows["4–7 days"]["median_relative_impressions"]) == pytest.approx(
        7 / 6
    )
    assert "Relative impressions" in (output / "own-spacing.md").read_text()
    shareable = [
        *pack.glob("*.*"),
        *(path for path in output.iterdir() if not path.name.startswith("own-spacing")),
    ]
    outside_local = json.dumps(
        [requests, payloads, *(path.read_text() for path in shareable)]
    )
    for private in (
        str(baseline),
        baseline.name,
        "987654321",
        "relative_impressions",
        "T09:00:00+02:00",
    ):
        assert private not in outside_local


def test_remeasurement_withholds_voice_without_current_count(refresh):
    from sew.persona.remeasure import remeasure

    pack, day, kwargs = refresh
    # Legacy packs recorded their spend cap in the guide.
    (pack / "measurement.json").unlink()
    kwargs["transport"].missing = True
    result = remeasure(pack, **kwargs)
    assert result["observed"] == 0
    output = pack / f"remeasure-{day}"
    assert [
        (row["voice_id"], row["metrics_status"], row["content_status"])
        for row in _rows(output / "voices.csv")
    ] == [
        ("voice-01", "withheld", "withheld"),
        ("voice-02", "anonymous", "anonymous"),
    ]
    assert _rows(output / "changes.csv") == []
    assert len(kwargs["transport"].calls) == 1
    assert "1 withheld" in (output / "README.md").read_text()


@pytest.mark.parametrize("data", [b"followers\n12.5\n", b"followers\n\xff\n"])
def test_remeasurement_keeps_results_when_baseline_is_malformed(refresh, data):
    from sew.persona.remeasure import remeasure

    pack, day, kwargs = refresh
    output = pack / f"remeasure-{day}"
    output.mkdir()  # Placeholder from an interrupted older refresh.
    baseline = pack.parent / "bad-baseline.csv"
    with pytest.raises(PersonaError, match="baseline CSV must be a readable file"):
        remeasure(pack, baseline_path=baseline, **kwargs)
    assert kwargs["transport"].calls == []
    baseline.write_bytes(data)
    with pytest.raises(PersonaError, match="Refresh saved to"):
        remeasure(pack, baseline_path=baseline, **kwargs)
    assert (output / "metrics.csv").is_file()
    assert f"Refreshed on {day} UTC" in (output / "README.md").read_text()
    assert not (output / "tier-gaps.csv").exists()


def test_remeasurement_reports_committed_spend_when_write_fails(refresh, monkeypatch):
    from sew.persona import remeasure as remeasurement

    def fail(*args):
        raise OSError("fixture disk error")

    pack, day, kwargs = refresh
    monkeypatch.setattr(remeasurement, "_write_diff", fail)
    with pytest.raises(PersonaError, match=r"remeasurement \(\$0\.[0-9]+ committed\)"):
        remeasurement.remeasure(pack, **kwargs)
    assert kwargs["transport"].calls
    assert not (pack / f"remeasure-{day}").exists()


def test_research_reports_committed_spend_when_pack_write_fails(inputs, monkeypatch):
    from sew.persona import pack as pack_module

    def fail(*args):
        raise OSError("fixture disk error")

    persona, output, kwargs = inputs
    monkeypatch.setattr(pack_module, "write_pack", fail)
    with pytest.raises(PersonaError, match=r"research pack \(\$0\.[0-9]+ committed\)"):
        tool.research(persona, output, **kwargs)
    assert kwargs["transport"].calls and not output.exists()


@pytest.mark.parametrize("opted_out", [False, True])
def test_remeasurement_withholds_accounts_that_no_longer_qualify(refresh, opted_out):
    from sew.persona.remeasure import remeasure

    pack, day, kwargs = refresh
    kwargs["transport"].followers = 9000
    if opted_out:
        (pack / "optout.txt").write_text("name=Creator A\n")
    remeasure(pack, **kwargs)
    output = pack / f"remeasure-{day}"
    assert len(kwargs["transport"].calls) == (0 if opted_out else 1)
    assert all(PROFILE not in path.read_text() for path in output.iterdir())
    statuses = {
        row["voice_id"]: row["metrics_status"] for row in _rows(output / "voices.csv")
    }
    assert statuses.get("voice-01") == (None if opted_out else "withheld")
    assert not _rows(output / "changes.csv")


def test_remeasurement_unescapes_voice_names_for_optouts(refresh):
    from sew.persona.remeasure import remeasure

    pack, _, kwargs = refresh
    voices = pack / "voices.csv"
    voices.write_text(voices.read_text().replace("Creator A", "'+Creator A"))
    (pack / "optout.txt").write_text("name=+Creator A\n")
    remeasure(pack, **kwargs)
    assert kwargs["transport"].calls == []


def test_comparisons_use_only_budget_left_after_primary_cells(monkeypatch):
    from types import SimpleNamespace

    from sew.persona.run import Cell, step_result

    plan = tool._Execution(None, {}, {}, "fixture", DAY)
    recipe = SimpleNamespace(
        tasks={
            "metrics": ("exa.people", "firecrawl.structured"),
            "content": ("exa.people",),
        }
    )
    credentials = SimpleNamespace(credentials={"exa", "firecrawl"})
    runner = tool._Research(
        plan, recipe, None, Decimal("0.03"), credentials, None, None, None
    )
    calls = []

    def execute(plan, cell, step, meter, *args, **kwargs):
        calls.append((cell.subject, cell.task, step))
        if len(calls) > 3:
            raise billing.CallBlocked("fixture exhausted the cap")
        return step_result("ok", [{"field": "followers"}], [])

    monkeypatch.setattr(tool, "_task_request", lambda *_: {})
    monkeypatch.setattr(tool, "_execute_step", execute)
    monkeypatch.setattr("sew.persona.run.project", lambda row, *a, **kw: row)
    assert runner.cell(Cell("metrics", "a", ()))
    assert runner.cell(Cell("content", "a", ()))
    assert runner.cell(Cell("metrics", "b", ()))
    runner.complete_comparisons([])
    assert calls == [
        ("a", "metrics", "exa.people"),
        ("a", "content", "exa.people"),
        ("b", "metrics", "exa.people"),
        ("a", "metrics", "firecrawl.structured"),
        ("b", "metrics", "firecrawl.structured"),
    ]
    assert [row["status"] for row in runner.outcomes["metrics"]] == ["ok", "ok"]
    assert [row["status"] for row in runner.comparison_outcomes] == [
        "blocked",
        "blocked",
    ]
