"""Offline grading fixtures use synthetic public profiles and recorded responses."""

from dataclasses import asdict, replace
from datetime import date, timedelta
from decimal import Decimal
import errno
import json
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest
from conftest import FakeModel, Transport

from sew import cli
from sew.judge_transport import HarnessJudgeTransport, JudgeTransportError
from sew.persona import billing, grade
from sew.persona.catalog import load_study_set, study_digest
from sew.persona.first_party import parse_job_board
from sew.persona.policy import PersonaError
from sew.persona.run import cell_path, study_cells
from sew.persona.spend import StudyLedger
from sew.persona.truth import TruthValue
from sew.providers import CredentialResolver, HttpResponse
from sew.runner import atomic_write_json

DAY = date(2026, 12, 7)
MODEL = "gpt-4.1-mini-2025-04-14"
PROFILE_A = "https://www.youtube.com/@example-voice"
PROFILE_B = "https://bsky.app/profile/example-speaker.example"
PROFILE_C = "https://bsky.app/profile/example-builder.example"
COMMUNITY_A = "https://www.reddit.com/r/exampleteams"
COMMUNITY_B = "https://www.reddit.com/r/examplesensors"
JOB_A = "https://job-boards.greenhouse.io/example-org/jobs/42"
JOB_B = "https://job-boards.greenhouse.io/example-org/jobs/43"
JOB_C = "https://job-boards.greenhouse.io/example-org/jobs/44"


class PersonaModel(FakeModel):
    model_id = MODEL

    def ask(self, payload, meter):
        meter.reserve("fixture-model", "0.02")
        answer = self(payload)
        meter.record_charge(billing.Cost(0.01, None, "fixture"))
        return answer

    def __call__(self, payload):
        self.seen.append(payload)
        instructions = payload["instructions"].removeprefix(grade._SOURCE_RULE)
        if instructions == grade._DISCOVERY:
            return {
                "verified": "public profile" in payload["page"],
                "relevance": 3,
                "followers": 150000 if "150,000" in payload["page"] else 12500,
            }
        if instructions == grade._COMMUNITY:
            return {
                "exists": True,
                "members": 1200,
                "supported": [field != "price" for field, _ in payload["claims"]],
            }
        if instructions == grade._EXTRACT:
            assert len(payload["posts"]) == 1
            assert "example workshop" in payload["posts"][0]["text"]
            return {
                "theme": [payload["labels"]["theme"].index("instrumentation")],
                "format": [payload["labels"]["format"].index("video")],
            }
        if instructions == grade._CONTENT:
            return {
                field: len(set(left) & set(right))
                for field, (left, right) in payload["labels"].items()
            }
        raise AssertionError("unexpected grading model payload")


class BlueskyTransport(Transport):
    def request(self, method, url, *, headers, json_body, timeout_seconds):
        self.calls.append((method, url, headers, json_body))
        assert url == (
            "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed?"
            "actor=example-voice.example&filter=posts_no_replies&limit=30"
        )
        allowed = {
            "post": {
                "uri": "at://did:plc:example/app.bsky.feed.post/123",
                "author": {"handle": "example-voice.example"},
                "record": {
                    "text": "An example workshop on instrumentation with ChatGPT and EXA.SEARCH",
                    "createdAt": "2026-12-07T01:00:00Z",
                    "embed": {"$type": "app.bsky.embed.video"},
                },
            }
        }
        return HttpResponse(
            200,
            {"feed": [allowed, {**allowed, "reason": {"$type": "repost"}}, allowed]},
        )


@pytest.fixture
def study(monkeypatch):
    monkeypatch.setattr(grade, "today", lambda: DAY)
    monkeypatch.setattr(billing, "today", lambda: DAY)
    return load_study_set(
        Path(__file__).parent / "fixtures" / "persona" / "synthetic-study.yaml"
    )


def make_run(directory, study, arms, families, refs=(), *, max_usd="150"):
    directory.mkdir(exist_ok=True)
    cells = {cell.task: cell for cell in study_cells(study) if cell.task in families}
    atomic_write_json(
        directory / "manifest.json",
        {
            "set_sha256": study_digest(study),
            "observation_date": DAY.isoformat(),
            "max_usd": max_usd,
            "x_request_max_usd": "0",
            "arm_max_usd": "150",
            "extractor_model": MODEL,
            "run_id": "synthetic-run",
            "recipe": {"id": "synthetic-recipe"},
            "arms": arms,
            "cells": [
                {"task": cell.task, "subject": cell.subject} for cell in cells.values()
            ],
        },
    )
    if refs:
        (directory / "truth.jsonl").write_text(
            "".join(json.dumps(asdict(row)) + "\n" for row in refs)
        )
    return cells, StudyLedger(directory, max_usd=max_usd)


def make_cell(directory, cell, arm, claims, *, traps=()):
    records = [
        {
            "task": cell.task,
            "persona_or_subject": cell.subject,
            "field": field,
            "value": value,
            "as_of": rest[0] if rest else DAY.isoformat(),
            "source_url": url,
            "via": arm,
            "source_arms": rest[1] if len(rest) > 1 else [arm],
        }
        for field, value, url, *rest in claims
    ]
    atomic_write_json(
        cell_path(directory, cell, arm),
        {
            "status": "ok",
            "observation_date": DAY.isoformat(),
            "records": records,
            "traps": [{"reason": reason} for reason in traps],
            "cost": {"usd": 1},
        },
    )


def run_grade(directory, study, **kwargs):
    seen = []
    model = PersonaModel(seen)
    options = {
        "seed": 72,
        "max_usd": "150",
        "resolver": CredentialResolver(environ={}),
        "transport": Transport(),
        "read_page": lambda _: pytest.fail("unexpected page read"),
        "extractor": model,
        "judge": model,
    }
    return grade.grade_run(study, directory, **(options | kwargs)), seen


def scores(result, task, arm):
    return {
        name: score["value"]
        for name, score in result["scores"][task][arm]["scores"].items()
    }


def test_metrics_tolerances_coverage_staleness_and_traps(tmp_path, study):
    refs = [
        TruthValue(
            "creator-a", f"youtube.{field}", value, DAY.isoformat(), PROFILE_A, tier
        )
        for field, value, tier in [
            ("followers", 10000, "first_party"),
            ("followers", 11000, "public_page"),
            ("median_reactions", 100, "first_party"),
            ("median_comments", 20, "first_party"),
            ("posts_per_week", 4, "first_party"),
        ]
    ]
    cells, _ = make_run(tmp_path, study, ["exa.search"], {"metrics"}, refs)
    make_cell(
        tmp_path,
        cells["metrics"],
        "exa.search",
        [
            ("followers", 10200, PROFILE_A, "2026-12-04"),
            ("median_reactions", 110, PROFILE_A),
            ("median_comments", 23, PROFILE_A),
            ("posts_per_week", 3.5, PROFILE_A),
        ],
        traps=("repost", "identity_mismatch", "year_like_count"),
    )
    result, seen = run_grade(tmp_path, study)
    score = scores(result, "metrics", "exa.search")
    assert score["first_party_accuracy"] == 0.75
    assert score["public_page_accuracy"] == 0
    assert score["field_coverage"] == 0.4
    assert score["staleness_days"] == 0.75
    assert score["first_party_cost_per_correct_answer"] == pytest.approx(1 / 3)
    assert result["cells"][0]["traps"] == {
        "repost": 1,
        "identity_mismatch": 1,
        "year_like_count": 1,
    }
    assert not seen


def test_consensus_in_grading_excludes_recipe_and_every_contributing_arm(
    tmp_path, study
):
    arms = [
        "arm-a.search",
        "arm-b.search",
        "arm-c.search",
        "arm-d.search",
        "arm-e.search",
        "recipe.default",
    ]
    cells, _ = make_run(tmp_path, study, arms, {"metrics"})
    for arm, count in zip(arms, [12000, 12100, 12200, 12100, 12050, 12100]):
        claims = [("followers", count, PROFILE_A)]
        if arm in arms[:3]:
            claims.append(("posts_per_week", 4, PROFILE_A))
        if arm == "recipe.default":
            claims = [
                (
                    "followers",
                    count,
                    PROFILE_A,
                    DAY.isoformat(),
                    [arms[0], arms[1], arms[0]],
                ),
                ("posts_per_week", 4, PROFILE_A, DAY.isoformat(), [arms[1], arms[1]]),
            ]
        make_cell(tmp_path, cells["metrics"], arm, claims)
    result, _ = run_grade(tmp_path, study)
    for row in result["cells"]:
        arm = row["arm"]
        fields = {item["field"]: item for item in row["details"]["fields"]}
        followers = fields["youtube.followers"]["truth"]["consensus"]
        assert arm not in followers["source_arms"]
        if arm == "recipe.default":
            assert followers["source_arms"] == tuple(arms[2:5])
        if arm in (*arms[:3], "recipe.default"):
            assert not fields["youtube.posts_per_week"]["truth"]
            assert scores(result, "metrics", arm)["consensus_coverage"] == 0.1


def test_recipe_consensus_without_provenance_is_unavailable(tmp_path, study):
    arms = ["arm-a.search", "arm-b.search", "arm-c.search", "recipe.default"]
    cells, _ = make_run(tmp_path, study, arms, {"metrics"})
    for arm in arms:
        make_cell(
            tmp_path,
            cells["metrics"],
            arm,
            [
                (
                    "followers",
                    12000,
                    PROFILE_A,
                    DAY.isoformat(),
                    None if arm == "recipe.default" else [arm],
                )
            ],
        )
    result, _ = run_grade(tmp_path, study)
    assert scores(result, "metrics", "recipe.default")["consensus_coverage"] == 0


@pytest.mark.parametrize("null_records", [False, True])
def test_non_ok_nominations_preserve_status_and_do_not_affect_uniqueness(tmp_path, study, null_records):
    arms = ["exa.search", "brave.search"]
    cells, _ = make_run(tmp_path, study, arms, {"discovery"})
    cell = cells["discovery"]
    for arm in arms:
        make_cell(tmp_path, cell, arm, [("followers", 150000, PROFILE_A)])
    path = cell_path(tmp_path, cell, arms[1])
    artifact = json.loads(path.read_text())
    artifact["status"] = "blocked"
    if null_records:
        artifact["records"] = None
    atomic_write_json(path, artifact)

    result, _ = run_grade(tmp_path, study, read_page=lambda _: "public profile and 150,000 followers")
    assert scores(result, "discovery", arms[0])["unique_verified_voices"] == 1
    blocked = next(row for row in result["cells"] if row["arm"] == arms[1])
    assert blocked["reason"] == "run_cell_blocked"


def test_discovery_verified_unique_tiers_seed_and_blinding(tmp_path, study):
    arms = ["exa.search", "brave.search", "native.exampleengine", "recipe.default"]
    spec = replace(
        study.personas[0],
        description="AI educators use Exa and BRAVE SEARCH, plus native.exampleengine.",
    )
    study = replace(study, personas=(spec,))
    pages = {
        PROFILE_A: "public profile and 150,000 followers from EXA.AI",
        PROFILE_B: "public profile and 12,500 followers",
        PROFILE_C: "missing account exampleengine BRAVE.SEARCH",
    }
    results, payloads = [], []
    for suffix in ("one", "two"):
        directory = tmp_path / suffix
        cells, _ = make_run(directory, study, arms, {"discovery"})
        for arm, urls in zip(
            arms,
            [
                (PROFILE_A, PROFILE_B, PROFILE_C),
                (PROFILE_A,),
                (PROFILE_A,),
                (PROFILE_A, PROFILE_B),
            ],
        ):
            make_cell(
                directory,
                cells["discovery"],
                arm,
                [("followers", 999999, url) for url in urls],
            )
        result, seen = run_grade(directory, study, read_page=pages.__getitem__)
        results.append(result)
        payloads.append(seen)
        assert result["seed"] == 72
        score = scores(result, "discovery", "exa.search")
        assert score["profile_verification"] == 2 / 3
        assert score["unique_verified_voices"] == 1
        assert score["unique_relevant_voices"] == 1
        recipe = scores(result, "discovery", "recipe.default")
        assert "unique_verified_voices" not in recipe
        assert score["follower_tier_spread"] == 2
        assert score["followers_1m_plus"] == 0
        assert score["relevance"] == 3
        relevance = result["scores"]["discovery"]["exa.search"]["scores"]["relevance"]
        assert relevance["ci95"] == [3, 3]
        assert relevance["tied_with"] == [
            "brave.search",
            "native.exampleengine",
            "recipe.default",
        ]
        serialized = json.dumps(seen).casefold()
        assert seen and all(
            name not in serialized
            for name in (*arms, "exa.ai", "brave search", "exampleengine")
        )
        repeated, calls = run_grade(directory, study, seed=None)
        assert not calls
        assert repeated == result
        with pytest.raises(PersonaError, match="inputs changed"):
            run_grade(directory, study, seed=73)
    assert results[0] == results[1]
    assert payloads[0] == payloads[1]


def test_communities_grade_only_own_citation_and_size(tmp_path, study):
    arms = ["exa.search", "parallel.task", "recipe.default"]
    cells, _ = make_run(tmp_path, study, arms, {"communities"})
    make_cell(
        tmp_path,
        cells["communities"],
        arms[0],
        [
            ("community_name", "exampleteams", COMMUNITY_A),
            ("community_size", 1320, COMMUNITY_A),
            ("price", 42, COMMUNITY_A),
            ("members", 1400, COMMUNITY_B),
        ],
    )
    make_cell(tmp_path, cells["communities"], arms[1], [("members", 1200, COMMUNITY_A)])
    make_cell(tmp_path, cells["communities"], arms[2], [("members", 1400, COMMUNITY_B)])
    pages = {
        COMMUNITY_A: "exampleteams is free and has 1,200 members",
        COMMUNITY_B: "examplesensors has 1,200 members",
    }
    result, seen = run_grade(tmp_path, study, read_page=pages.__getitem__)
    score = scores(result, "communities", arms[0])
    assert score["claim_verification"] == 0.5
    assert score["size_accuracy"] == 0.5
    assert score["unique_verified_communities"] == 1
    assert "unique_verified_communities" not in scores(result, "communities", arms[2])
    assert all(payload["page"] == pages[payload["citation"]] for payload in seen)


def test_content_uses_independent_reference_extractor_and_blind_judge(tmp_path, study):
    arms = ["exa.search", "parallel.task"]
    cells, _ = make_run(tmp_path, study, arms, {"content"})
    for arm, media in zip(arms, ["video", "image"]):
        make_cell(
            tmp_path,
            cells["content"],
            arm,
            [("theme", "instrumentation", PROFILE_A), ("format", media, PROFILE_A)],
        )
    transport = BlueskyTransport()
    result, seen = run_grade(tmp_path, study, transport=transport)
    assert len(transport.calls) == 1
    assert [item["instructions"] for item in seen].count(
        (grade._SOURCE_RULE + grade._EXTRACT)
    ) == 1
    extraction = next(
        item for item in seen if item["instructions"].endswith(grade._EXTRACT)
    )
    assert "ChatGPT" in extraction["posts"][0]["text"]
    assert "exa.search" not in extraction["posts"][0]["text"].casefold()
    assert all(
        "posts" not in item
        for item in seen
        if item["instructions"] == grade._SOURCE_RULE + grade._CONTENT
    )
    assert scores(result, "content", arms[0])["label_agreement"] == 1
    assert scores(result, "content", arms[1])["label_agreement"] == 0.5
    assert scores(result, "content", arms[0])[
        "cost_per_correct_answer"
    ] == pytest.approx(1.015 / 2)


def test_failed_reference_extraction_is_shared_within_pass(tmp_path, study):
    class InvalidExtractor(PersonaModel):
        def __call__(self, payload):
            self.seen.append(payload)
            return {"theme": "invalid"}

    arms = ["exa.search", "parallel.task"]
    cells, ledger = make_run(tmp_path, study, arms, {"content"})
    for arm in arms:
        make_cell(tmp_path, cells["content"], arm, [("format", "video", PROFILE_A)])
    extractor = InvalidExtractor([])
    result, judges = run_grade(
        tmp_path, study, transport=BlueskyTransport(), extractor=extractor
    )
    assert len(extractor.seen) == 1
    assert not judges
    assert ledger.total() == Decimal("0.01")
    for row in result["cells"]:
        assert row["status"] == "ungraded"
        assert row["reason"] == "grading_evidence_or_model_unavailable"
        assert row["grading_cost_usd"] == pytest.approx(0.005)


def test_approval_stop_is_preserved_when_another_arm_needs_a_retry(tmp_path, study):
    arms = ["exa.search", "parallel.task"]
    cells, _ = make_run(tmp_path, study, arms, {"discovery"})
    for arm in arms:
        make_cell(tmp_path, cells["discovery"], arm, [("followers", 1, PROFILE_A)])
    attempts = []

    def transport(payload, *, before_dispatch):
        before_dispatch()
        attempts.append(payload)
        if len(attempts) == 1:
            raise JudgeTransportError("approval_requested")
        if len(attempts) == 2:
            raise JudgeTransportError("process_failed")
        return {"verified": True, "relevance": 3, "followers": 1}

    result, _ = run_grade(
        tmp_path,
        study,
        judge_harness="codex",
        judge_model="fixture-model",
        harness_transport=lambda *_: transport,
        read_page=lambda _: "public profile",
    )

    assert len(attempts) == 3
    assert sorted(row["status"] for row in result["cells"]) == ["graded", "ungraded"]
    [ungraded] = [row for row in result["cells"] if row["status"] == "ungraded"]
    assert ungraded["reason"] == "approval_requested"


@pytest.mark.parametrize("legacy_null", [False, True])
def test_unavailable_profile_recovers_on_same_day_resume(tmp_path, study, legacy_null):
    arm = "exa.search"
    cells, _ = make_run(tmp_path, study, [arm], {"discovery"})
    cell = cells["discovery"]
    make_cell(tmp_path, cell, arm, [("followers", 15000, PROFILE_A)])
    result, seen = run_grade(tmp_path, study, read_page=lambda _: None)
    assert result["cells"][0]["reason"] == "cited_profiles_unavailable"
    assert not seen
    cache = tmp_path / "grading" / "calls"
    assert not list(cache.glob("*.json"))
    if legacy_null:
        key = grade.digest([arm, "discovery", [cell.id, PROFILE_A]])
        atomic_write_json(cache / f"{key}.json", {"usd": 0.0, "answer": None})
    resumed, seen = run_grade(tmp_path, study, read_page=lambda _: "public profile")
    assert len(seen) == 1
    assert resumed["cells"][0]["status"] == "graded"


def test_missing_reference_feed_recovers_on_same_day_resume(tmp_path, study):
    class UnavailableFeed(BlueskyTransport):
        def request(self, method, url, *, headers, json_body, timeout_seconds):
            return HttpResponse(503, {}, {"Retry-After": "60"})

    arm = "exa.search"
    cells, _ = make_run(tmp_path, study, [arm], {"content"})
    make_cell(tmp_path, cells["content"], arm, [("format", "video", PROFILE_A)])
    result, seen = run_grade(tmp_path, study, transport=UnavailableFeed())
    assert result["cells"][0]["reason"] == "independent_reference_posts_unavailable"
    assert not seen
    resumed, seen = run_grade(tmp_path, study, transport=BlueskyTransport())
    assert len(seen) == 2
    assert resumed["cells"][0]["status"] == "graded"


def test_malformed_record_only_invalidates_its_arm_cell(tmp_path, study):
    arms = ["exa.search", "parallel.task"]
    cells, _ = make_run(tmp_path, study, arms, {"discovery"})
    cell = cells["discovery"]
    make_cell(
        tmp_path,
        cell,
        arms[0],
        [("followers", 15000, PROFILE_A), ("followers", "invalid", PROFILE_B)],
    )
    make_cell(tmp_path, cell, arms[1], [("followers", 15000, PROFILE_A)])
    result, seen = run_grade(tmp_path, study, read_page=lambda _: "public profile")
    invalid, valid = result["cells"]
    assert invalid["status"] == "ungraded"
    assert invalid["reason"] == "run_cell_invalid"
    assert invalid["run_cost_usd"] == 1
    assert valid["status"] == "graded"
    assert valid["scores"]["unique_verified_voices"] == [1, 1]
    assert len(seen) == 1


@pytest.mark.parametrize("provider", ["greenhouse", "ashby"])
def test_org_signals_recall_precision_and_floors(tmp_path, study, provider):
    job_a, job_b, job_c = JOB_A, JOB_B, JOB_C
    if provider == "ashby":
        job_a, job_b, job_c = (
            f"https://jobs.ashbyhq.com/example-org/12345678-abcd-1234-abcd-{ident:012d}"
            for ident in (42, 43, 44)
        )
    jobs = [
        {
            "id": "42",
            "url": job_a,
            "title": "Director of Teaching",
            "experience_years_min": 3,
            "salary_ranges": [
                {"min": 110000, "max": 140000, "interval": "year", "currency": "USD"}
            ],
        },
        {"id": "43", "url": job_b, "title": "Teaching Specialist"},
    ]
    refs = [
        TruthValue(
            "example-org",
            f"{provider}.jobs",
            jobs,
            DAY.isoformat(),
            job_a,
            "first_party",
        )
    ]
    (cell_map, _) = make_run(tmp_path, study, ["exa.search"], {"org_signals"}, refs)
    make_cell(
        tmp_path,
        cell_map["org_signals"],
        "exa.search",
        [
            ("role_title", "teaching", job_a),
            ("annual_pay_min_usd", 110000, job_a),
            ("experience_years_min", 4, job_a),
            ("opening", True, job_c),
        ],
    )
    result, seen = run_grade(tmp_path, study)
    score = scores(result, "org_signals", "exa.search")
    assert score["recall"] == score["precision"] == 0.5
    assert score["pay_floor_accuracy"] == 1
    assert score["experience_floor_accuracy"] == 0
    assert not seen
    assert parse_job_board(
        "lever",
        [{"id": "42", "descriptionPlain": "Requires at least 3 years of teaching."}],
    ) == [{"id": "42", "experience_years_min": 3}]


@pytest.mark.parametrize("task", ["discovery", "content"])
def test_shared_cap_refuses_two_dollar_model_before_transport(
    tmp_path, study, monkeypatch, task
):
    refs = [
        TruthValue(
            "creator-a",
            "youtube.posts",
            [{"text": "Example lab", "format": "text"}],
            DAY.isoformat(),
            PROFILE_A,
            "public_page",
        ),
    ]
    cells, ledger = make_run(tmp_path, study, ["exa.search"], {task}, refs)
    reservation = ledger.reserve("reference-capture", 149)
    ledger.settle(reservation, 149)
    claim = (
        ("followers", 15000, PROFILE_A)
        if task == "discovery"
        else ("format", "text", PROFILE_A)
    )
    make_cell(tmp_path, cells[task], "exa.search", [claim])
    monkeypatch.setattr(billing, "MODEL_RATES", {MODEL: (Decimal(0), Decimal(1))})
    monkeypatch.setattr(billing, "MODEL_OUTPUT", 2)
    transport = Transport()
    real_model = {"judge": None} if task == "discovery" else {"extractor": None}
    result, _ = run_grade(
        tmp_path,
        study,
        resolver=CredentialResolver(
            environ={"SEW_OPENAI_API_KEY": "fixture-model-token"}
        ),
        transport=transport,
        read_page=lambda _: "public profile data",
        **real_model,
    )
    row = result["cells"][0]
    assert row["status"] == "ungraded"
    assert "balance" in row["reason"]
    assert not transport.calls
    assert ledger.total() == 149


def test_grading_rejects_incomplete_run_after_its_observation_day(
    tmp_path, study, monkeypatch
):
    make_run(tmp_path, study, ["exa.search"], {"metrics"})
    monkeypatch.setattr(grade, "today", lambda: date(2026, 12, 8))
    with pytest.raises(PersonaError, match="incomplete persona run"):
        run_grade(tmp_path, study)
    assert not (tmp_path / "grading").exists()


def test_cli_grade_parses_arguments_and_refuses_unapproved_live_invocation(
    monkeypatch, capsys
):
    monkeypatch.delenv(cli.LIVE_ENV, raising=False)
    argv = [
        "persona",
        "grade",
        "--set",
        "example",
        "--run-dir",
        "out",
        "--max-usd",
        "150",
        "--seed",
        "9",
    ]
    assert cli.build_parser().parse_args(argv).seed == 9
    assert cli.main(argv) == 2
    assert "can make paid calls" in capsys.readouterr().err


class HarnessStub:
    """A subscription harness transport: payload in, one JSON object out."""

    def __init__(self, seen, *, fail=False):
        self.model, self.seen, self.fail = PersonaModel(seen), seen, fail

    def __call__(self, payload, *, before_dispatch):
        before_dispatch()
        if self.fail:
            raise ValueError("response_not_json: private vendor text")
        return self.model(payload)


def harness_run(directory, study, *, fail=False, **kwargs):
    """Grade with both roles on a stub harness and no OpenAI credential."""
    seen, made = [], []

    def factory(harness, model):
        made.append((harness, model))
        return HarnessStub(seen, fail=fail)

    options = {
        "judge_harness": "claude-code",
        "judge_model": "judge-fixture-1",
        "extractor_harness": "codex",
        "extractor_model": "extract-fixture-2",
        "harness_transport": factory,
        "extractor": None,
        "judge": None,
        "transport": BlueskyTransport(),
        "read_page": lambda _: "public profile 150,000 followers",
    }
    result, _ = run_grade(directory, study, **(options | kwargs))
    return result, seen, made


def harness_study(tmp_path, study, arms=("exa.search", "exa.people")):
    cells, ledger = make_run(tmp_path, study, list(arms), {"discovery", "content"})
    for arm in arms:
        make_cell(tmp_path, cells["discovery"], arm, [("followers", 1, PROFILE_A)])
        make_cell(tmp_path, cells["content"], arm, [("format", "video", PROFILE_A)])
    return ledger


def test_harness_grading_needs_no_openai_credential_and_reserves_nothing(
    tmp_path, study
):
    ledger = harness_study(tmp_path, study)
    result, seen, made = harness_run(tmp_path, study)
    # run_grade's resolver has no environment: no OpenAI credential exists.
    assert made == [("claude-code", "judge-fixture-1"), ("codex", "extract-fixture-2")]
    assert {row["status"] for row in result["cells"]} == {"graded"}
    assert ledger.total() == Decimal(0)
    assert all(row["grading_cost_usd"] == 0 for row in result["cells"])
    record = result["grading"]
    assert record["basis"] == "subscription"
    assert record["roles"]["judge"] == {
        "harness": "claude-code",
        "model": "judge-fixture-1",
        "calls": 4,
        "attempts": 4,
        "usd": 0.0,
    }
    assert record["roles"]["extractor"] == {
        "harness": "codex",
        "model": "extract-fixture-2",
        "calls": 1,
        "attempts": 1,
        "usd": 0.0,
    }
    assert len(seen) == 5


def test_inputs_pin_harness_and_model_and_resume_refuses_another_judge(
    tmp_path, study
):
    harness_study(tmp_path, study)
    result, seen, _ = harness_run(tmp_path, study)
    pin = json.loads((tmp_path / "grading" / "inputs.json").read_text())
    assert pin["judge"] == {"harness": "claude-code", "model": "judge-fixture-1"}
    assert pin["grading_extractor"] == {"harness": "codex", "model": "extract-fixture-2"}
    # The run's own extractor stays recorded beside the grading extractor.
    assert pin["extractor"] == MODEL
    assert result["judge"] == pin["judge"]
    repeated, again, _ = harness_run(tmp_path, study, seed=None)
    assert not again and repeated == result
    for change in (
        {"judge_model": "judge-fixture-9"},
        {"judge_harness": "codex"},
        {"extractor_model": "extract-fixture-9"},
        {"extractor_harness": "claude-code"},
    ):
        with pytest.raises(PersonaError, match="inputs changed"):
            harness_run(tmp_path, study, seed=None, **change)
    api = PersonaModel([])
    with pytest.raises(PersonaError, match="inputs changed"):
        run_grade(tmp_path, study, seed=None, extractor=api, judge=api)


def test_harness_judge_payload_is_blind_and_framed(tmp_path, study):
    harness_study(tmp_path, study)
    # Evidence that names a vendor or an arm reaches the judge redacted.
    page = "public profile 150,000 followers found by Exa, Brave, Claude and exa.search"
    _, seen, _ = harness_run(tmp_path, study, read_page=lambda _: page)
    assert any("[redacted]" in json.dumps(payload) for payload in seen)
    for payload in seen:
        assert payload["framing"] == billing.MODEL_FRAMING
    text = json.dumps(seen).casefold()
    for name in (
        "exa.search",
        "exa.people",
        "exa",
        "brave",
        "parallel",
        "openai",
        "anthropic",
        "claude",
        "codex",
    ):
        assert not re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", text)


def test_harness_roles_are_independent(tmp_path, study):
    harness_study(tmp_path, study)
    api = PersonaModel([])
    result, seen, made = harness_run(
        tmp_path, study, extractor_harness=None, extractor_model=None, extractor=api
    )
    assert made == [("claude-code", "judge-fixture-1")]
    assert result["grading"]["basis"] == "mixed"
    assert result["grading"]["roles"]["extractor"] == {
        "model": MODEL,
        "calls": 1,
        "attempts": 1,
        "usd": 0.01,
    }
    assert "grading_extractor" not in json.loads(
        (tmp_path / "grading" / "inputs.json").read_text()
    )


def test_harness_role_needs_a_model_and_a_transport(tmp_path, study):
    harness_study(tmp_path, study)
    with pytest.raises(PersonaError, match="judge harness needs a pinned model"):
        harness_run(tmp_path, study, judge_model=None)
    with pytest.raises(PersonaError, match="extractor harness needs a pinned model"):
        harness_run(tmp_path, study, extractor_model="bad model!")
    with pytest.raises(PersonaError, match="needs a harness transport"):
        harness_run(tmp_path, study, harness_transport=None)
    with pytest.raises(PersonaError, match="needs an extractor harness"):
        run_grade(tmp_path, study, extractor_model="extract-fixture-2")


def test_invalid_harness_reply_fails_the_call_like_a_bad_api_reply(tmp_path, study):
    harness_study(tmp_path, study)
    result, seen, _ = harness_run(tmp_path, study, fail=True)
    assert not seen
    assert {row["status"] for row in result["cells"]} == {"ungraded"}
    assert {row["reason"] for row in result["cells"]} == {
        "grading_evidence_or_model_unavailable"
    }
    assert "private vendor text" not in json.dumps(result)
    roles = result["grading"]["roles"]
    assert roles["judge"]["attempts"] == 2 and roles["judge"]["calls"] == 0
    assert roles["extractor"]["attempts"] == 1 and roles["extractor"]["calls"] == 0

    resumed, _, _ = harness_run(tmp_path, study)
    roles = resumed["grading"]["roles"]
    assert roles["judge"]["attempts"] == 6 and roles["judge"]["calls"] == 4
    assert roles["extractor"]["attempts"] == 2 and roles["extractor"]["calls"] == 1
    repeated, seen, _ = harness_run(tmp_path, study, seed=None)
    assert not seen
    assert repeated == resumed


def test_paid_invalid_json_persists_before_a_successful_resume(tmp_path, study):
    arm = "exa.search"
    cells, _ = make_run(tmp_path, study, [arm], {"discovery"})
    make_cell(tmp_path, cells["discovery"], arm, [("followers", 1, PROFILE_A)])
    resolver = CredentialResolver(environ={"SEW_OPENAI_API_KEY": "fixture-model-key"})

    class ModelTransport:
        def request(self, method, url, *, headers, json_body, timeout_seconds):
            path, = (tmp_path / "grading" / "calls").glob("*.json")
            saved = json.loads(path.read_text())
            assert saved["role"] == "judge" and saved["attempts"] == 1
            assert saved["usd"] > 0 and "answer" not in saved
            return HttpResponse(200, {
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                "choices": [{"message": {"content": "invalid JSON"}}],
            })

    result, _ = run_grade(
        tmp_path, study, judge=None, resolver=resolver, transport=ModelTransport(),
        read_page=lambda _: "public profile",
    )
    role = result["grading"]["roles"]["judge"]
    assert role["attempts"] == 1 and role["calls"] == 0 and role["usd"] > 0
    resumed, seen = run_grade(tmp_path, study, read_page=lambda _: "public profile")
    role = resumed["grading"]["roles"]["judge"]
    assert len(seen) == 1 and role["attempts"] == 2 and role["calls"] == 1
    assert role["usd"] > 0.01


@pytest.mark.parametrize("write_failure", ["before_dispatch", "after_dispatch", "utc_rollover"])
def test_paid_grading_reconciles_attempt_write_failure(
    tmp_path, study, monkeypatch, write_failure
):
    arm, cap = "exa.search", "0.006"
    cells, ledger = make_run(tmp_path, study, [arm], {"discovery"}, max_usd=cap)
    make_cell(tmp_path, cells["discovery"], arm, [("followers", 1, PROFILE_A)])
    reservations = []
    dispatched = []

    class ModelTransport:
        def request(self, *_args, **_kwargs):
            dispatched.append(True)
            return HttpResponse(
                200,
                {
                    "usage": {"prompt_tokens": 10, "completion_tokens": 10},
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "verified": True,
                                        "relevance": 3,
                                        "followers": 1,
                                    }
                                )
                            }
                        }
                    ],
                },
            )

    def fail_attempt_write(path, record):
        if write_failure == "utc_rollover" and reservations:
            return atomic_write_json(path, record)
        if path.parent.name == "calls" and (
            ("answer" in record) == (write_failure == "after_dispatch")
        ):
            if dispatched:
                assert ledger.total() == Decimal("0.00002")
            else:
                assert Decimal(cap) / 2 < ledger.total() <= Decimal(cap)
            reservations.extend(record["reservation_ids"])
            if write_failure == "utc_rollover":
                atomic_write_json(path, record)
                patch.setattr(billing, "today", lambda: DAY + timedelta(days=1))
                return
            raise OSError("fixture attempt write failure")
        atomic_write_json(path, record)

    options = {
        "max_usd": cap,
        "judge": None,
        "resolver": CredentialResolver(
            environ={"SEW_OPENAI_API_KEY": "fixture-model-key"}
        ),
        "transport": ModelTransport(),
        "read_page": lambda _: "public profile",
    }
    with monkeypatch.context() as patch:
        patch.setattr(grade, "atomic_write_json", fail_attempt_write)
        first, _ = run_grade(tmp_path, study, **options)
    assert first["cells"][0]["status"] == "ungraded"
    if write_failure == "utc_rollover":
        assert first["cells"][0]["reason"] == "observation_day_ended"
        assert first["grading"]["roles"]["judge"]["attempts"] == 0
    previous = Decimal("0.00002") if write_failure == "after_dispatch" else Decimal(0)
    assert len(dispatched) == int(bool(previous))
    assert ledger.reservation_total(reservations) == ledger.total() == previous

    result, _ = run_grade(tmp_path, study, **options)
    charge = previous + Decimal("0.00002")
    assert len(dispatched) == int(bool(previous)) + 1
    assert result["cells"][0]["status"] == "graded"
    assert result["grading"]["roles"]["judge"]["attempts"] == len(dispatched)
    assert result["grading"]["roles"]["judge"]["usd"] == pytest.approx(float(charge))
    assert Decimal(result["study_committed_usd"]) == ledger.total() == charge

    reads = []
    reservation_balances = StudyLedger.reservation_balances

    def read_balances(self, attempts):
        reads.append(set(attempts))
        return reservation_balances(self, attempts)

    monkeypatch.setattr(StudyLedger, "reservation_balances", read_balances)
    cached, _ = run_grade(tmp_path, study, **options)
    assert cached == result
    assert len(reads) == 1


def test_pending_grading_reservation_is_recovered_without_releasing_dispatched_budget(
    tmp_path,
):
    ledger = StudyLedger(tmp_path, max_usd=2)
    pending = ledger.reserve("exa.search", 1, grading_call="before-call-file")
    dispatched = ledger.reserve("exa.search", 1, grading_call="before-http")
    ledger.begin_grading_dispatch(dispatched)

    resumed = StudyLedger(tmp_path, max_usd=2)
    resumed.skip_grading_dispatch()
    assert resumed.reservation_balances([pending, dispatched]) == {
        pending: (Decimal(0), True),
        dispatched: (Decimal(1), False),
    }
    assert resumed.total() == Decimal(1)


def test_harness_auth_is_pinned_before_cached_grading_answers_can_be_reused(
    tmp_path, study
):
    harness_study(tmp_path, study)
    seen = []
    auth = "account"

    def factory(*_):
        transport = HarnessStub(seen)
        transport.harness_auth = auth
        return transport

    first, _, _ = harness_run(tmp_path, study, harness_transport=factory)
    calls = len(seen)
    inputs_path = tmp_path / "grading" / "inputs.json"
    inputs = grade.read_json(inputs_path)
    assert inputs.pop("grading_auth") == {"harness_auth": "account"}
    atomic_write_json(inputs_path, inputs)
    compatible, _, _ = harness_run(tmp_path, study, harness_transport=factory)
    assert compatible == first and len(seen) == calls

    auth = "broker"
    with pytest.raises(PersonaError, match="grading inputs changed"):
        harness_run(tmp_path, study, harness_transport=factory)
    assert len(seen) == calls
    assert grade.read_json(inputs_path)["grading_auth"] == {"harness_auth": "account"}


def test_harness_grading_keeps_the_frozen_set_refusal(tmp_path, study):
    harness_study(tmp_path, study)
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    atomic_write_json(tmp_path / "manifest.json", {**manifest, "set_sha256": "0" * 64})
    with pytest.raises(PersonaError, match="frozen study set"):
        harness_run(tmp_path, study)


def test_without_harness_flags_pins_and_ledger_are_unchanged(tmp_path, study):
    ledger = harness_study(tmp_path, study)
    result, seen = run_grade(
        tmp_path,
        study,
        transport=BlueskyTransport(),
        read_page=lambda _: "public profile 150,000 followers",
    )
    pin = json.loads((tmp_path / "grading" / "inputs.json").read_text())
    assert set(pin) == {"version", "seed", "extractor", "judge", "truth_sha256"}
    assert pin["extractor"] == pin["judge"] == MODEL
    assert ledger.total() > 0
    assert result["grading"]["basis"] == "api"
    assert result["grading"]["roles"]["judge"] == {
        "model": MODEL,
        "calls": 4,
        "attempts": 4,
        "usd": pytest.approx(0.04),
    }
    # A pinned API model that differs from the run's is still refused.
    other = PersonaModel([])
    other.model_id = "another-model"
    with pytest.raises(PersonaError, match="must match the pinned model IDs"):
        run_grade(tmp_path, study, seed=None, judge=other)


def _cli_grade(monkeypatch, tmp_path, study, *flags):
    from sew.persona import catalog, grade as grade_module

    seen = {}
    monkeypatch.setenv(cli.LIVE_ENV, "1")
    monkeypatch.setattr(catalog, "load_set", lambda _set_id: study)
    monkeypatch.setattr(
        grade_module,
        "grade_run",
        lambda *_a, **kwargs: seen.update(kwargs) or {"cells": []},
    )
    code = cli.main(
        ["persona", "grade", "--set", "synthetic-study", "--run-dir", str(tmp_path)]
        + ["--max-usd", "150", *flags]
    )
    return code, seen


def test_cli_without_harness_flags_keeps_the_api_path(monkeypatch, tmp_path, study):
    code, seen = _cli_grade(monkeypatch, tmp_path, study, "--seed", "72")
    assert code == 0
    assert seen["judge_harness"] is None and seen["extractor_harness"] is None
    assert seen["harness_transport"] is None
    assert seen["judge_model"] is None and seen["extractor_model"] is None


def test_cli_harness_flags_build_json_contract_transports(
    monkeypatch, tmp_path, study
):
    built = []

    class Transport:
        def __init__(self, **kwargs):
            built.append(kwargs)

    monkeypatch.setattr(cli, "HarnessJudgeTransport", Transport)
    monkeypatch.setattr(cli.broker_auth, "auth_source", lambda selected: selected)
    code, seen = _cli_grade(
        monkeypatch,
        tmp_path,
        study,
        "--judge-harness", "claude-code",
        "--judge-model", "judge-fixture-1",
        "--extractor-harness", "codex",
        "--extractor-model", "extract-fixture-2",
        "--harness-auth", "broker",
        "--claude-broker-provider", "claude-code-corp",
        "--judge-timeout-seconds", "45",
    )
    assert code == 0
    assert seen["judge_harness"] == "claude-code"
    assert seen["extractor_harness"] == "codex"
    seen["harness_transport"]("codex", "extract-fixture-2")
    assert built == [
        {
            "harness_id": "codex",
            "model_id": "extract-fixture-2",
            "contract": "json",
            "harness_auth": "broker",
            "claude_broker_provider": None,
            "timeout_seconds": 45.0,
            "retry_non_json": False,
            "subscription_only": True,
        }
    ]
    seen["harness_transport"]("claude-code", "judge-fixture-1")
    assert built[1]["claude_broker_provider"] == "claude-code-corp"


@pytest.mark.parametrize("value", ["nan", "inf", "0", "-1"])
def test_cli_refuses_an_invalid_grading_timeout(monkeypatch, tmp_path, study, capsys, value):
    code, seen = _cli_grade(
        monkeypatch, tmp_path, study, "--judge-harness", "claude-code",
        "--judge-model", "judge-fixture-1", "--judge-timeout-seconds", value,
    )
    assert code == 2 and not seen
    assert "finite and strictly positive" in capsys.readouterr().err


@pytest.mark.parametrize("auth", ["account", "broker", "api-login"])
def test_subscription_transport_uses_only_subscription_credentials(monkeypatch, tmp_path, auth):
    from sew import judge_transport
    from sew.live_harness import BIN_ENV

    child = tmp_path / "claude-fixture"
    child.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "assert all(key not in os.environ for key in ('ANTHROPIC_API_KEY', "
        "'OPENAI_API_KEY', 'ANTHROPIC_BASE_URL', 'OPENAI_BASE_URL'))\n"
        "assert sys.argv[sys.argv.index('--setting-sources') + 1] == ''\n"
        f"mode = {auth!r}\n"
        "assert os.environ.get('ANTHROPIC_AUTH_TOKEN') == "
        "('fixture-broker-token' if mode == 'broker' else None)\n"
        "if 'auth' in sys.argv:\n"
        "    assert mode != 'broker'\n"
        "    print(json.dumps(dict(loggedIn=True, apiProvider='firstParty', "
        "authMethod='apiKey' if mode == 'api-login' else 'claude.ai', "
        "subscriptionType='max')))\n"
        "else:\n"
        "    assert mode != 'api-login'\n"
        "    prompt = sys.stdin.read()\n"
        "    assert 'output requirements in instructions if response_contract is absent' in prompt\n"
        "    assert json.loads(prompt.split('\\n', 1)[1])['instructions'] == 'Return an empty object.'\n"
        "    print(json.dumps(dict(type='result', subtype='success', result='{}')))\n",
        encoding="utf-8",
    )
    child.chmod(0o700)
    monkeypatch.setenv(BIN_ENV["claude-code"], str(child))
    for key in (
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "OPENAI_BASE_URL",
    ):
        monkeypatch.setenv(key, "inherited-fixture")
    selected = "broker" if auth == "broker" else "account"
    monkeypatch.setattr(judge_transport.broker_auth, "auth_source", lambda _: selected)
    monkeypatch.setattr(
        judge_transport.broker_auth,
        "claude_code_env",
        lambda *_a, **_kw: {"ANTHROPIC_AUTH_TOKEN": "fixture-broker-token"},
    )
    transport = HarnessJudgeTransport(
        "claude-code",
        "judge-fixture-1",
        contract="json",
        retry_non_json=False,
        harness_auth=selected,
        claude_broker_provider="fixture-provider" if auth == "broker" else None,
        subscription_only=True,
    )
    if auth == "api-login":
        with pytest.raises(JudgeTransportError, match="subscription_login_required"):
            transport({})
    else:
        assert transport({"instructions": "Return an empty object."}) == {}


@pytest.mark.parametrize(
    ("scenario", "reason"),
    [
        ("eagain", None),
        ("model_eagain", None),
        ("timeout", None),
        ("account_rollover", "observation_day_ended"),
        ("broker_rollover", "observation_day_ended"),
        ("exhausted", "subscription_login_check_transient_failure"),
        ("logged_out", "subscription_login_required"),
    ],
)
def test_cli_subscription_dispatch_after_auth(
    monkeypatch, tmp_path, study, agent_os_host, scenario, reason
):
    from sew import judge_transport
    from sew.live_harness import BIN_ENV
    from sew.persona import catalog

    arm = "exa.search"
    cells, ledger = make_run(tmp_path, study, [arm], {"discovery"})
    make_cell(tmp_path, cells["discovery"], arm, [("followers", 1, PROFILE_A)])
    dispatched = tmp_path / "model-dispatched"
    child = tmp_path / "claude-fixture"
    child.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        "if 'auth' in sys.argv:\n"
        f"    print(json.dumps(dict(loggedIn={scenario != 'logged_out'!r}, "
        "authMethod='claude.ai', apiProvider='firstParty', subscriptionType='max')))\n"
        f"    sys.exit({int(scenario == 'logged_out')})\n"
        f"Path({str(dispatched)!r}).touch()\n"
        "assert 'output requirements in instructions' in sys.stdin.read()\n"
        "answer = dict(verified=True, relevance=3, followers=1)\n"
        "print(json.dumps(dict(type='result', subtype='success', result=json.dumps(answer))))\n",
        encoding="utf-8",
    )
    child.chmod(0o700)
    day = DAY
    elapsed = 0.0
    auth_calls = []
    broker_calls = []
    run = subprocess.run
    popen = subprocess.Popen
    model_launches = []

    def launch(argv, **kwargs):
        if argv[0] == str(child) and "auth" not in argv:
            model_launches.append(argv)
            if scenario == "model_eagain" and len(model_launches) == 1:
                raise BlockingIOError(errno.EAGAIN, "fixture model launch failure")
        return popen(argv, **kwargs)

    def auth_run(argv, **kwargs):
        nonlocal day, elapsed
        if argv[0] != str(child) or "auth" not in argv:
            return run(argv, **kwargs)
        auth_calls.append(kwargs["timeout"])
        if scenario == "exhausted":
            elapsed += kwargs["timeout"]
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if len(auth_calls) == 1:
            if scenario == "eagain":
                raise BlockingIOError(errno.EAGAIN, "fixture launch failure")
            if scenario == "timeout":
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        result = run(argv, **kwargs)
        if scenario == "account_rollover":
            day += timedelta(days=1)
        return result

    def broker_env(*_args, provider, **_kwargs):
        nonlocal day
        broker_calls.append(provider)
        if scenario != "broker_rollover":
            pytest.fail("explicit account auth tried the unavailable default broker")
        day += timedelta(days=1)
        return {"ANTHROPIC_AUTH_TOKEN": "fixture-broker-token"}

    monkeypatch.setenv(cli.LIVE_ENV, "1")
    monkeypatch.setenv(BIN_ENV["claude-code"], str(child))
    monkeypatch.setattr(catalog, "load_set", lambda _: study)
    original_grade = grade.grade_run
    monkeypatch.setattr(
        grade,
        "grade_run",
        lambda *a, **kw: original_grade(*a, **kw, read_page=lambda _: "public profile"),
    )
    monkeypatch.setattr(billing, "today", lambda: day)
    monkeypatch.setattr(subprocess, "run", auth_run)
    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(judge_transport.broker_auth, "claude_code_env", broker_env)
    if scenario == "exhausted":
        monkeypatch.setattr(
            judge_transport, "time", SimpleNamespace(monotonic=lambda: elapsed)
        )
    flags = ["--harness-auth", "account"]
    if scenario == "broker_rollover":
        flags = ["--harness-auth", "broker", "--claude-broker-provider", "claude-code"]
    assert (
        cli.main(
            [
                "persona",
                "grade",
                "--set",
                "synthetic-study",
                "--run-dir",
                str(tmp_path),
                "--max-usd",
                "150",
                "--judge-harness",
                "claude-code",
                "--judge-model",
                "judge-fixture-1",
                "--judge-timeout-seconds",
                "0.08" if scenario == "exhausted" else "30",
                *flags,
            ]
        )
        == 0
    )
    result = grade.read_json(tmp_path / "grading" / "grading.json")
    assert result["cells"][0].get("reason") == reason
    assert dispatched.exists() == (reason is None)
    assert result["grading"]["roles"]["judge"]["attempts"] == int(reason is None)
    assert result["grading"]["harness_auth"] == flags[1]
    if scenario == "model_eagain":
        assert len(model_launches) == 2
    if scenario == "broker_rollover":
        assert not auth_calls and broker_calls == ["claude-code"]
        assert result["grading"]["claude_broker_provider"] == "claude-code"
    else:
        assert not broker_calls
        expected_probes = 2 if scenario in {"eagain", "timeout", "exhausted"} else 1
        assert len(auth_calls) == expected_probes
    assert ledger.total() == 0


def test_cli_refuses_harness_options_without_a_harness_role(
    monkeypatch, tmp_path, study, capsys
):
    for flags in (
        ("--harness-auth", "account"),
        ("--claude-broker-provider", "claude-code"),
        ("--extractor-model", "extract-fixture-2"),
    ):
        code, seen = _cli_grade(monkeypatch, tmp_path, study, *flags)
        assert code == 2 and not seen
        assert "need --extractor-harness or --judge-harness" in capsys.readouterr().err


def test_sweep_retains_first_pass_partial_grade_if_retry_crosses_midnight(tmp_path, study, monkeypatch):
    cells, _ = make_run(tmp_path, study, ["exa.search"], {"discovery"})
    make_cell(tmp_path, cells["discovery"], "exa.search", [
        ("followers", 12500, PROFILE_A), ("followers", 12500, PROFILE_B),
    ])
    today = DAY
    reads = []

    def read_page(_read, url, *, keep_going, delays=None):
        nonlocal today
        reads.append(url)
        if url == PROFILE_A:
            return "public profile and 12,500 followers"
        if delays == ():
            today = DAY + timedelta(days=1)
            return grade.PageFailure("observation_day_ended")
        return grade.PageFailure("connection_failed")

    monkeypatch.setattr(grade, "today", lambda: today)
    monkeypatch.setattr(grade, "read_with_retries", read_page)
    result, _ = run_grade(tmp_path, study)
    [row] = result["cells"]
    assert row["status"] == "partial"
    assert row["scores"]["profile_verification"] == [1, 1]
    assert reads[-1] == PROFILE_B
    assert sorted(reads[:-1]) == sorted([PROFILE_A, PROFILE_B])
