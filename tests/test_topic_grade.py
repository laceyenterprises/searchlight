"""Offline coverage of topic verification, source tiers and blind stance."""

import json
from datetime import date
from pathlib import Path
from stat import S_IMODE

import pytest
import yaml
from conftest import KEYS, Transport, _profiles

from sew import cli, judge_transport
from sew.catalog import module_root
from sew.insight import grade as ins
from sew.insight.run import read_json, write_json
from sew.judge_transport import HarnessJudgeTransport, JudgeTransportError
from sew.live_harness import ProcessOutcome
from sew.providers import CredentialResolver, HttpResponse
from sew.topic.artifacts import sha256
from sew.topic.brief import brief_topic_run
from sew.topic.catalog import TopicError
from sew.topic.freeze import freeze_topic
from sew.topic.grade import (
    CLASSIFY_CLAIMS,
    STANCE,
    _claim_kinds,
    _redact_stance_text,
    _source_location,
    _stance,
    grade_topic_run,
    incomplete_questions,
    resolve_topic_run,
    source_tier,
)
from sew.topic.refresh import plan_topic_refresh
from sew.topic.run import execute_topic_run, plan_topic_run

PREFERRED = "https://rules.example.gov/hours"
TERMS = "https://legal.acorn-garden.example/terms"
COURT = "https://court.example.gov/rule"
NEWS = "https://news.example/park"
UNSUPPORTED = "https://news.example/coverage"
EMPTY = "https://pages.example/empty"
FAILED = "https://pages.example/gone"
SEED = 4004
QUESTION = "When does Acorn Garden admit visitors?"
CLAIMS = {
    PREFERRED: "Garden admits visitors starting at 8 am.",
    TERMS: "Garden opens for visitors at 8 am.",
    COURT: "Garden opens for visitors at 9 am.",
    NEWS: "Garden visitors may borrow umbrellas.",
    UNSUPPORTED: "Garden visitors may borrow boats.",
    EMPTY: "Garden visitors get a map.",
    FAILED: "Garden visitors get a guide.",
}


@pytest.fixture
def topic_grade_case(tmp_path, insight_helpers, monkeypatch, request):
    monkeypatch.setattr(ins, "now", lambda: "2026-11-11T12:00:00Z")
    practice = getattr(request, "param", False)
    texts = dict(CLAIMS)
    question = QUESTION
    fields = {}
    sources = {"prefer": ["rules.example.gov"]}
    if practice:
        fields["kind"] = "practice"
        sources["practitioner"] = ["news.example"]
        question += " See source.example for the context."
        texts[NEWS] += (
            " TAVILY links to source.example and https://fixture.example/2026."
        )
    path = tmp_path / "example-topic.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "topic": "example-topic",
                "title": "Garden visit",
                "context": "Plan an outing.",
                "arms": ["exa.search", "tavily.search"],
                "sources": sources,
                "questions": [{"id": "hours", "text": question}],
                **fields,
            }
        )
    )
    frozen = freeze_topic(path)
    seen = []

    class Model(insight_helpers.model):
        stance_reply = None
        claim_reply = None

        def __call__(self, payload):
            kind = payload["instructions"]
            if kind == CLASSIFY_CLAIMS:
                self.seen.append(payload)
                if self.claim_reply is not None:
                    return self.claim_reply(payload)
                return {"kinds": dict.fromkeys(payload["clusters"], "measured")}
            if kind not in (STANCE, ins.EQUIVALENT):
                return super().__call__(payload)
            self.seen.append(payload)
            if kind == ins.EQUIVALENT:
                return {"same": {pair["p"]: 0 for pair in payload["pairs"]}}
            if callable(self.stance_reply):
                return self.stance_reply(payload)
            if self.stance_reply is not None:
                return self.stance_reply
            verdicts = {}
            for pair in payload["pairs"]:
                texts = pair["a"] + pair["b"]
                label = (
                    "unrelated"
                    if "umbrellas" in texts
                    else "conflict"
                    if "9 am" in texts
                    else "agree"
                )
                verdicts[pair["p"]] = {"label": label, "reason": "Fixture\nreason."}
            return {"stance": verdicts}

    class GardenTransport(Transport):
        def request(self, method, url, *, headers, json_body, timeout_seconds):
            self.calls.append((method, url))
            if url.endswith("/contents"):
                return HttpResponse(200, {"results": []})
            citations = (
                (PREFERRED, TERMS, COURT)
                if "exa" in url
                else (PREFERRED, NEWS, UNSUPPORTED, EMPTY, FAILED)
            )
            return HttpResponse(
                200,
                {
                    "results": [
                        {
                            "url": source,
                            "text": texts[source],
                            "content": texts[source],
                        }
                        for source in citations
                    ]
                },
            )

    model = Model(seen)
    transport = GardenTransport()
    root = tmp_path / "state"
    plan = plan_topic_run(
        path,
        extractor_model=model.model_id,
        state_root=root,
        profile_dir=_profiles(tmp_path),
        max_model_calls=25,
    )
    execute_topic_run(
        plan,
        transport=transport,
        resolver=CredentialResolver(environ=KEYS),
        sleep=lambda _: None,
        progress=None,
    )
    assert len(transport.calls) == 3

    def capture(url):
        if url == FAILED:
            raise OSError("fixture capture failed")
        text = {
            EMPTY: "",
            UNSUPPORTED: "A fixture that does not support this claim.",
        }.get(url, texts[url])
        return text + "\n" + "Synthetic background. " * 25 if text else text

    run_dir = Path(plan["run_dir"])

    def grade(*, stance_reply=None, claim_reply=None, path=run_dir, **options):
        model.stance_reply = stance_reply
        model.claim_reply = claim_reply
        return grade_topic_run(
            path,
            **{
                "extractor": lambda: model,
                "judge": lambda: model,
                "extractor_model": model.model_id,
                "state_root": root,
                "capture": capture,
                "seed": SEED,
                **options,
            },
        )

    return run_dir, root, frozen, seen, grade


@pytest.mark.parametrize(
    ("url", "question", "preferred", "tier"),
    [
        (
            "https://sub.rules.example.gov/rule",
            QUESTION,
            ["RULES.EXAMPLE.GOV."],
            "preferred",
        ),
        ("https://regulator.example.gov/rule", QUESTION, [], "official"),
        ("https://legislature.example.gov/bill", QUESTION, [], "official"),
        ("https://court.example.gov/opinion", QUESTION, [], "official"),
        ("https://legal.acorn-garden.example/privacy-policy", QUESTION, [], "official"),
        (TERMS, "What does acorn-garden.example require?", [], "official"),
        (TERMS, "Which hours are posted?", [], "other"),
        (TERMS, "What are the hours of acorn-garden.example.invalid?", [], "other"),
        ("https://acorn-garden.example/news", QUESTION, [], "other"),
        ("https://acorn-garden.example/news/terms-explained", QUESTION, [], "other"),
        ("https://acorn-garden.example/terms-and-conditions", QUESTION, [], "official"),
        ("https://acorn-garden.other.example/terms", QUESTION, [], "other"),
        ("https://example.gov.invalid/terms", QUESTION, ["example.gov"], "other"),
        ("https://news.example/?path=/terms", QUESTION, [], "other"),
        ("https://github.com/example/terms", "What does GitHub say?", [], "other"),
        (
            "https://example.gov.example/policy",
            "What does the policy say?",
            [],
            "other",
        ),
        ("https://agency.gov.uk/rule", QUESTION, [], "official"),
        ("https://www.gov.ie/rule", QUESTION, [], "official"),
        ("https://www.gov.pl/rule", QUESTION, [], "official"),
        ("https://agency.gov.it/rule", QUESTION, [], "official"),
        ("https://agency.gov.gr/rule", QUESTION, [], "official"),
        ("https://agency.gov.io/rule", QUESTION, [], "other"),
    ],
)
def test_source_tier(url, question, preferred, tier):
    assert source_tier(*_source_location(url), [question], preferred) == tier


@pytest.mark.parametrize(
    ("url", "preferred", "tiers", "expected"),
    [
        (PREFERRED, ["example.gov"], ("research",), "preferred"),
        (COURT, [], ("research", "practitioner"), "official"),
        (TERMS, [], ("research", "vendor"), "official"),
        (NEWS, [], ("research", "practitioner", "vendor"), "research"),
        (NEWS, [], ("practitioner", "vendor", "aggregator"), "practitioner"),
        (NEWS, [], ("vendor", "aggregator"), "vendor"),
        (NEWS, [], ("aggregator",), "aggregator"),
        (NEWS, [], (), "other"),
    ],
)
def test_practice_tier_precedence(url, preferred, tiers, expected):
    domain, path = _source_location(url)
    practice = dict.fromkeys(tiers, [domain.upper() + "."])
    assert source_tier(domain, path, [QUESTION], preferred, practice) == expected


def test_built_in_practice_tiers():
    defaults = read_json(module_root() / "config/topic/practice-tiers.json")
    assert (
        defaults["vendor"] == defaults["practitioner"] == defaults["aggregator"] == []
    )
    for domain in (
        "arxiv.org",
        "doi.org",
        "acm.org",
        "ieee.org",
        "ssrn.com",
        "nber.org",
        "school.edu",
    ):
        assert source_tier(f"papers.{domain}", "/", [], [], defaults) == "research"
        assert source_tier(f"papers.{domain}.example", "/", [], [], defaults) == "other"
        assert source_tier(f"papers.{domain}", "/", [], []) == "other"
    assert source_tier("fakearxiv.org", "/", [], [], defaults) == "other"
    assert source_tier("edu", "/", [], [], defaults) == "other"


def test_topic_grades_verified_stances_and_all_cited_sources(topic_grade_case):
    run_dir, _, _, seen, grade = topic_grade_case
    result = grade()
    gdir = run_dir / "grading"
    assert result["errors"] == []
    assert result["seed"] == read_json(gdir / "grading.json")["seed"] == SEED
    assert not (gdir / "judge").exists()
    assert not any(p["instructions"] == ins.VALUE for p in seen)

    stance = read_json(gdir / "stance/hours.json")
    assert stance["seed"] == SEED
    assert {p["label"] for p in stance["pairs"]} == {"agree", "conflict", "unrelated"}
    assert all(
        p["a"].startswith("hours-k")
        and p["b"].startswith("hours-k")
        and p["reason"] == "Fixture reason."
        for p in stance["pairs"]
    )
    (payload,) = [p for p in seen if p["instructions"] == STANCE]
    for p in payload["pairs"]:
        for field in ("a", "b"):
            assert p[field] in [CLAIMS[url] for url in (PREFERRED, TERMS, COURT, NEWS)]
    ins.assert_blind(payload, ["exa.search", "tavily.search"])

    sources = read_json(gdir / "sources.json")["sources"]
    assert set(sources) == set(CLAIMS)
    assert sources[PREFERRED] == {
        "domain": "rules.example.gov",
        "tier": "preferred",
        "arms": ["exa.search", "tavily.search"],
        "capture_status": "captured",
        "capture_date": "2026-11-11",
    }
    assert sources[TERMS]["tier"] == sources[COURT]["tier"] == "official"
    assert sources[NEWS]["tier"] == "other"
    assert sources[EMPTY]["capture_status"] == "capture_failed"
    assert sources[FAILED]["capture_status"] == "capture_failed"
    assert S_IMODE((gdir / "sources.json").stat().st_mode) == 0o600
    assert grade()["model_calls"] == 0
    assert read_json(gdir / "stance/hours.json") == stance


def test_topic_brief_consumes_the_grading_outputs(topic_grade_case, insight_helpers):
    run_dir, _, _, _, grade = topic_grade_case
    assert not grade(max_model_calls=50)["errors"]

    class Writer(insight_helpers.model):
        def __call__(self, payload):
            self.seen.append(payload)
            claims = {
                text: key for key, texts in payload["claims"].items() for text in texts
            }
            assert CLAIMS[UNSUPPORTED] not in claims
            return {
                "answer": [
                    f"{CLAIMS[url]} [c:{claims[CLAIMS[url]]}]"
                    for url in (PREFERRED, COURT)
                ],
                "gaps": [],
                "for_an_expert": [],
            }

    result = brief_topic_run(
        run_dir,
        extractor=lambda: Writer([]),
        judge=lambda: (
            lambda _: {"label": "supported", "reason": "Matches the cited claim."}
        ),
        extractor_model=Writer.model_id,
        judge_model="fake-2",
        max_model_calls=50,
    )
    (question,) = result["questions"]
    assert question["strength"] == "contested"
    assert set(question["sources"]) == {PREFERRED, TERMS, COURT, NEWS}
    assert len(question["answer"]) == 2


def test_reference_source_inventory_bytes(topic_grade_case):
    run_dir, _, _, _, grade = topic_grade_case
    assert not grade()["errors"]
    assert sha256((run_dir / "grading/sources.json").read_bytes()) == (
        "sha256:8a545ec817ad2e8abaf95ff2f17cfaa604f7b3767f138e714e19b2b72260e355"
    )
    assert not (run_dir / "grading/claim-kinds").exists()


@pytest.mark.parametrize("topic_grade_case", [True], indirect=True)
def test_practice_grading_batches_only_verified_claims_and_counts_once(
    topic_grade_case,
):
    run_dir, _, _, seen, grade = topic_grade_case
    result = grade()
    assert not result["errors"]
    (payload,) = [p for p in seen if p["instructions"] == CLASSIFY_CLAIMS]
    assert len(payload["clusters"]) == 4
    ins.assert_blind(payload, ["exa.search", "tavily.search"])
    flat = json.dumps(payload).lower()
    assert "umbrellas" in flat
    for leak in (
        "tavily",
        "source.example",
        "fixture.example",
        "https://",
        "hours-k",
        "boats",
        "a map",
        "a guide",
    ):
        assert leak not in flat
    record = read_json(run_dir / "grading/claim-kinds/hours.json")
    assert sorted(record["kinds"].values()) == ["measured"] * 3 + ["recommendation"]
    (downgraded,) = record["downgraded"]
    assert record["kinds"][downgraded] == "recommendation"
    assert (
        read_json(run_dir / "grading/sources.json")["sources"][NEWS]["tier"]
        == "practitioner"
    )
    assert result["model_calls"] == result["model_calls_used"] == len(seen)
    assert read_json(run_dir / "model-calls.json")["calls"] == len(seen)
    assert grade()["model_calls"] == 0


@pytest.mark.parametrize("topic_grade_case", [True], indirect=True)
def test_interrupted_claim_kind_judge_leaves_incomplete_and_respects_cap(
    topic_grade_case,
):
    run_dir, _, _, seen, grade = topic_grade_case

    def interrupt(_):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        grade(claim_reply=interrupt)
    used = read_json(run_dir / "model-calls.json")["calls"]
    assert seen[-1]["instructions"] == CLASSIFY_CLAIMS
    assert used == len(seen)
    assert incomplete_questions(run_dir, ["hours"]) == {"hours"}
    assert not (run_dir / "grading/claim-kinds/hours.json").exists()
    with pytest.raises(TopicError, match="reached --max-model-calls"):
        grade(max_model_calls=used)
    assert len(seen) == used
    assert incomplete_questions(run_dir, ["hours"]) == {"hours"}
    resumed = grade(max_model_calls=used + 1)
    assert resumed["model_calls"] == 1
    assert resumed["incomplete_questions"] == []
    assert (run_dir / "grading/claim-kinds/hours.json").is_file()


@pytest.mark.parametrize("topic_grade_case", [True], indirect=True)
def test_malformed_claim_kind_reply_marks_incomplete_without_retry(topic_grade_case):
    run_dir, _, _, seen, grade = topic_grade_case
    result = grade(claim_reply=lambda _: {"kinds": {"c1": "measured"}})
    assert [error.split(":")[0] for error in result["errors"]] == ["claim-kinds/hours"]
    assert sum(p["instructions"] == CLASSIFY_CLAIMS for p in seen) == 1
    assert incomplete_questions(run_dir, ["hours"]) == {"hours"}


def test_measured_guard_considers_all_verified_members_and_ignores_subject_markers(
    tmp_path,
):
    arms = ["exa.search"]
    redact = _redact_stance_text(arms, question="What did Exa measure?")
    clusters = {
        "observation": ["A longer description of the observed result.", "It rose 4%."],
        "advice": ["Exa says teams should publish often."],
        "case": ["A garden team used a weekly schedule."],
        "opinion": ["The schedule felt too demanding."],
    }

    def judge(payload):
        assert "[subject 1]" in payload["clusters"]["c2"][0]
        assert payload["clusters"]["c1"] == [clusters["observation"][0]]
        return {
            "kinds": {
                "c1": " Measured ",
                "c2": "measured",
                "c3": "CASE",
                "c4": "opinion",
            }
        }

    _claim_kinds(tmp_path, "schedule", clusters, redact, arms, judge, private=True)
    record = read_json(tmp_path / "claim-kinds/schedule.json")
    assert record["kinds"] == {
        "observation": "measured",
        "advice": "recommendation",
        "case": "case",
        "opinion": "opinion",
    }
    assert record["downgraded"] == ["advice"]


@pytest.mark.parametrize("fail_both_arms", [False, True])
def test_extraction_failure_blocks_brief_and_selects_refresh(
    topic_grade_case, monkeypatch, tmp_path, fail_both_arms
):
    run_dir, _, _, seen, grade = topic_grade_case
    original = ins.extract_cell

    def extract(model, question, record, **options):
        if fail_both_arms or record["arm_id"] == "exa.search":
            raise ins.InsightError("fixture extraction failure")
        return original(model, question, record, **options)

    def no_model():
        pytest.fail("brief asked for a model despite incomplete grading")

    with monkeypatch.context() as patch:
        patch.setattr(ins, "extract_cell", extract)
        result = grade()
    assert len(result["errors"]) == (2 if fail_both_arms else 1)
    assert not any(
        payload["instructions"] in {ins.EQUIVALENT, ins.VERIFY} for payload in seen
    )
    assert not (run_dir / "grading/clusters/hours.json").exists()

    def assert_incomplete():
        with pytest.raises(TopicError, match="incomplete.*hours"):
            brief_topic_run(
                run_dir,
                extractor=no_model,
                judge=no_model,
                extractor_model="fake-1",
                judge_model="fake-2",
            )
        assert not (run_dir / "brief/brief.json").exists()
        plan = plan_topic_refresh(
            run_dir, today=date(2026, 11, 11), profile_dir=tmp_path / "profiles"
        )
        assert plan["questions"] == ["hours"]

    assert_incomplete()
    # Earlier grades have no completion record and can already be incomplete.
    (run_dir / "grading/completion.json").unlink()
    assert_incomplete()

    assert not grade(max_model_calls=50)["errors"]
    assert (run_dir / "grading/clusters/hours.json").is_file()
    assert plan_topic_refresh(run_dir, today=date(2026, 11, 11)) is None


def test_refresh_uses_verified_grading_before_a_brief_exists(
    topic_grade_case, tmp_path
):
    run_dir, _, _, _, grade = topic_grade_case
    assert not grade()["errors"]
    (run_dir / "brief").mkdir()
    (run_dir / "brief/brief.json").write_text("not JSON")
    path = run_dir / "grading/sources.json"
    inventory = read_json(path)
    inventory["sources"][UNSUPPORTED]["capture_date"] = "2020-01-01"
    write_json(path, inventory)
    assert plan_topic_refresh(run_dir, today=date(2027, 11, 11)) is None
    plan = plan_topic_refresh(
        run_dir, today=date(2027, 11, 12), profile_dir=tmp_path / "profiles"
    )
    assert plan["questions"] == ["hours"]


@pytest.mark.parametrize("damage", ["missing_cluster", "stale_cluster", "invalid_cell"])
def test_legacy_grading_detects_damaged_artifacts(topic_grade_case, damage):
    run_dir, _, _, _, grade = topic_grade_case
    assert not grade()["errors"]
    (run_dir / "grading/completion.json").unlink()
    assert incomplete_questions(run_dir, ["hours"]) == set()

    cluster = run_dir / "grading/clusters/hours.json"
    if damage == "missing_cluster":
        cluster.unlink()
    elif damage == "stale_cluster":
        write_json(cluster, {**read_json(cluster), "digest": "stale"})
    else:
        next((run_dir / "cells/hours").glob("*.json")).write_text("{")

    assert incomplete_questions(run_dir, ["hours"]) == {"hours"}
    assert plan_topic_refresh(run_dir, today=date(2026, 11, 11))["questions"] == [
        "hours"
    ]


@pytest.mark.parametrize("field", ["question_id", "arm_id"])
def test_legacy_grading_detects_mismatched_extract_ids_and_regrades(
    topic_grade_case, field
):
    run_dir, _, _, _, grade = topic_grade_case
    assert not grade()["errors"]
    (run_dir / "grading/completion.json").unlink()
    path = run_dir / "grading/extract/hours/exa.search.json"
    damaged_id = "other" if field == "question_id" else "tavily.search"
    write_json(path, {**read_json(path), field: damaged_id})

    assert incomplete_questions(run_dir, ["hours"]) == {"hours"}
    assert not grade(max_model_calls=50)["errors"]
    assert set(ins.load_claims(run_dir)) == {"hours"}
    assert read_json(path)["arm_id"] == "exa.search"
    assert (run_dir / "grading/clusters/hours.json").is_file()
    assert incomplete_questions(run_dir, ["hours"]) == set()


def test_stance_blinds_embedded_urls_and_vendor_names_and_caps_pairs(
    tmp_path, insight_helpers
):
    arms = ["exa.search", "tavily.search"]
    redact = _redact_stance_text(arms)
    claims = [
        {
            "id": f"q-k{i}",
            "text": redact(
                f"Garden visitor admission rule {i}. TAVILY Exa.SEARCH Grok "
                "https://source.example/check www.fixture.example."
            ),
        }
        for i in range(15)
    ]
    seen = []

    class Model(insight_helpers.model):
        def __call__(self, payload):
            self.seen.append(payload)
            return {
                "stance": {
                    p["p"]: {"label": "unrelated", "reason": "Fixture."}
                    for p in payload["pairs"]
                }
            }

    _stance(tmp_path, "q", claims, arms, SEED, Model(seen), private=True)
    (payload,) = seen
    ins.assert_blind(payload, arms)
    text = json.dumps(payload).lower()
    for leak in (
        "tavily",
        "exa",
        "grok",
        "https://",
        "source.example",
        "fixture.example",
        "q-k",
    ):
        assert leak not in text
    assert len(payload["pairs"]) == 40
    assert len(read_json(tmp_path / "stance/q.json")["pairs"]) == 40


def test_insight_grade_still_calls_value(tmp_path, insight_helpers):
    plan, _ = insight_helpers.run(tmp_path, arms=["exa.search"])
    seen = []
    summary = ins.grade_run(
        Path(plan["run_dir"]),
        extractor=lambda: insight_helpers.model(seen),
        judge=lambda: insight_helpers.model(seen),
        capture=insight_helpers.pages.__getitem__,
        seed=SEED,
        workers=1,
        set_root=tmp_path,
        progress=None,
    )
    assert not summary["errors"]
    assert any(p["instructions"] == ins.VALUE for p in seen)
    assert read_json(Path(plan["run_dir"]) / "grading/judge/Q1.json")["values"]


def test_model_call_limit_counts_previous_calls_and_survives_resume(topic_grade_case):
    run_dir, _, _, seen, grade = topic_grade_case
    count_path = run_dir / "model-calls.json"
    write_json(count_path, {"calls": 24}, private=True)
    with pytest.raises(
        TopicError, match=r"reached --max-model-calls \(25 used, limit 25\)"
    ):
        grade()
    assert len(seen) == 1
    assert read_json(count_path)["calls"] == 25
    with pytest.raises(TopicError, match="reached --max-model-calls"):
        grade()
    assert len(seen) == 1
    assert not (run_dir / "grading/sources.json").exists()
    result = grade(max_model_calls=50)
    assert result["errors"] == []
    assert result["model_calls_used"] == len(seen) + 24


def test_rejected_regrade_preserves_completed_grade(topic_grade_case):
    run_dir, _, _, _, grade = topic_grade_case
    assert not grade()["errors"]
    with pytest.raises(ins.InsightError, match="run was graded with seed"):
        grade(seed=SEED + 1)
    assert read_json(run_dir / "grading/completion.json")["incomplete_questions"] == []
    assert plan_topic_refresh(run_dir, today=date(2026, 11, 11)) is None


def test_stance_retry_stops_at_the_same_model_call_limit(topic_grade_case):
    run_dir, _, _, seen, grade = topic_grade_case
    result = grade()
    stance_file = run_dir / "grading/stance/hours.json"
    stance_file.unlink()
    seen.clear()

    limit = result["model_calls_used"] + 1
    with pytest.raises(TopicError, match="reached --max-model-calls"):
        grade(stance_reply={}, max_model_calls=limit)
    assert len(seen) == 1
    assert seen[0]["instructions"] == STANCE
    assert not stance_file.exists()
    assert read_json(run_dir / "grading/completion.json")["incomplete_questions"] == [
        "hours"
    ]


def test_stance_retries_invalid_labels_and_keeps_inventory(topic_grade_case):
    run_dir, _, _, _, grade = topic_grade_case
    attempts = []

    def reply(payload):
        attempts.append(payload)
        label = "Conflict" if len(attempts) == 1 else "conflict"
        return {
            "stance": {
                p["p"]: {"label": label, "reason": "Fixture."} for p in payload["pairs"]
            }
        }

    result = grade(stance_reply=reply)
    assert not result["errors"] and len(attempts) == 2
    (run_dir / "grading/stance/hours.json").unlink()
    result = grade(stance_reply={"stance": {}}, max_model_calls=50)
    assert any(error.startswith("stance/hours:") for error in result["errors"])
    assert result["incomplete_questions"] == ["hours"]
    assert (run_dir / "grading/sources.json").is_file()


@pytest.mark.parametrize(
    ("reason", "retryable", "attempts"),
    [
        ("response_not_json", True, 2),
        ("timed_out", False, 2),
        ("process_failed", False, 2),
        ("response_not_object", False, 1),
    ],
)
def test_stance_transport_failure_marks_question_incomplete(
    topic_grade_case, reason, retryable, attempts
):
    run_dir, _, _, seen, grade = topic_grade_case
    baseline = grade()
    assert not baseline["errors"]
    (run_dir / "grading/stance/hours.json").unlink()
    seen.clear()

    def reply(_payload):
        raise JudgeTransportError(reason, retryable_reply=retryable)

    result = grade(stance_reply=reply, max_model_calls=50)
    assert [payload["instructions"] for payload in seen] == [STANCE] * attempts
    assert result["model_calls_used"] == baseline["model_calls_used"] + attempts
    assert result["incomplete_questions"] == ["hours"]
    assert any(err.startswith("stance/hours:") and reason in err for err in result["errors"])
    assert read_json(run_dir / "grading/completion.json")["incomplete_questions"] == ["hours"]


def test_stance_keeps_question_subjects_distinct():
    redact = _redact_stance_text(
        ["codex-native.search"],
        question="How long do OpenAI and Anthropic retain API data?",
    )
    assert redact("OpenAI retains data for 30 days") != redact(
        "Anthropic retains data for 30 days"
    )
    assert redact("OPENAI retains data for 30 days") == redact(
        "OpenAI retains data for 30 days"
    )
    assert "OpenAI" not in redact("OpenAI retains data for 30 days")


def test_grading_refuses_a_run_outside_state_root(topic_grade_case, tmp_path):
    _, _, _, seen, grade = topic_grade_case
    with pytest.raises(
        TopicError, match="under the configured state root.*--state-root"
    ):
        grade(state_root=tmp_path / "other-state")
    assert seen == []


def test_grading_accepts_a_symlinked_state_root(topic_grade_case, tmp_path):
    run_dir, root, _, _, grade = topic_grade_case
    alias = tmp_path / "state-alias"
    alias.symlink_to(root, target_is_directory=True)
    result = grade(state_root=alias, path=alias / run_dir.relative_to(root))
    assert result["errors"] == []
    assert (run_dir / "grading/sources.json").is_file()


def test_grading_keeps_inventory_after_a_clustering_error(
    topic_grade_case, monkeypatch
):
    run_dir, _, _, seen, grade = topic_grade_case

    def fail(*args, **kwargs):
        raise ins.InsightError("fixture cluster failure")

    monkeypatch.setattr(ins, "cluster_claims", fail)
    result = grade()
    assert result["errors"] == ["hours: fixture cluster failure"]
    assert result["incomplete_questions"] == ["hours"]
    assert (run_dir / "grading/sources.json").is_file()
    assert not (run_dir / "grading/clusters/hours.json").exists()
    assert all(payload["instructions"] != STANCE for payload in seen)


def test_changed_frozen_set_is_refused_before_grading(topic_grade_case):
    _, _, frozen, seen, grade = topic_grade_case
    frozen.write_bytes(frozen.read_bytes() + b"\n")
    with pytest.raises(TopicError, match="frozen set digest changed"):
        grade()
    assert seen == []


def test_private_grading_refuses_a_run_inside_git(topic_grade_case):
    run_dir, _, _, seen, grade = topic_grade_case
    (run_dir.parent / ".git").mkdir()
    with pytest.raises(
        TopicError, match="private topic path is inside the git work tree"
    ):
        grade()
    assert seen == []
    assert not (run_dir / "grading").exists()


def test_cli_resolves_a_topic_run_and_requires_live_gate(
    topic_grade_case, monkeypatch, capsys
):
    run_dir, root, _, seen, _ = topic_grade_case
    assert resolve_topic_run(run_dir.name, root) == run_dir
    monkeypatch.delenv(cli.LIVE_ENV, raising=False)
    assert (
        cli.main(
            [
                "topic",
                "grade",
                "--run",
                run_dir.name,
                "--state-root",
                str(root),
                "--extractor-model",
                "fake-1",
                "--judge-model",
                "fake-2",
            ]
        )
        == 2
    )
    assert cli.LIVE_ENV in capsys.readouterr().err
    assert seen == []


@pytest.mark.parametrize("command", ["grade", "brief"])
def test_topic_binds_worker_to_saved_extractor_model(
    topic_grade_case, class_host, monkeypatch, command
):
    from sew.topic import brief as topic_brief, grade as topic_grade

    run_dir, root, _, _, _ = topic_grade_case
    pinned = read_json(run_dir / "manifest.json")["extractor_model"]
    resolve = class_host.resolve_worker_class
    model_requests = []

    def resolve_class(name, *, model=None):
        model_requests.append(model)
        return {**resolve(name, model=model), "default_model": "different-default"}

    def check_model(path, **options):
        assert path == run_dir
        assert options["extractor_model"] == options["extractor"]().model_id == pinned
        return {"errors": [], "questions": []}

    class_host.models["class-a"] = pinned
    monkeypatch.setattr(class_host, "resolve_worker_class", resolve_class)
    monkeypatch.setattr(topic_grade, "grade_topic_run", check_model)
    monkeypatch.setattr(topic_brief, "brief_topic_run", check_model)
    monkeypatch.setenv(cli.LIVE_ENV, "1")
    assert (
        cli.main(
            [
                "topic",
                command,
                "--run",
                run_dir.name,
                "--state-root",
                str(root),
                "--extractor-worker-class",
                "class-a",
                "--judge-model",
                "fake-2",
            ]
        )
        == 0
    )
    assert model_requests == [None, pinned]


@pytest.mark.usefixtures("agent_os_host")
def test_topic_grade_resumes_with_legacy_broker_default(topic_grade_case, monkeypatch):
    run_dir, _, _, seen, grade = topic_grade_case
    monkeypatch.delenv("SEW_CLAUDE_BROKER_PROVIDER", raising=False)
    grade()
    judge = HarnessJudgeTransport(
        "claude-code", model_id="fixture-judge", contract="json", harness_auth="broker"
    )
    method_path = run_dir / "grading/grading.json"
    method = read_json(method_path)
    method["requests"]["judge"] = {
        "harness": "claude-code",
        "model": "fixture-judge",
        "kind": "HarnessJudgeTransport",
        "auth_source": "broker",
        "broker_provider": None,
    }
    write_json(method_path, method)
    seen.clear()
    assert grade(judge=lambda: judge)["incomplete_questions"] == []
    assert read_json(method_path)["requests"] == method["requests"]
    assert seen == []


@pytest.mark.parametrize("topic_grade_case", [True], indirect=True)
def test_practice_grading_uses_the_tiers_frozen_at_run_time(
    topic_grade_case, monkeypatch
):
    run_dir, _, _, _, grade = topic_grade_case
    tiers = read_json(run_dir / "manifest.json")["practice_tiers"]
    assert "arxiv.org" in tiers["research"]
    assert "news.example" in tiers["practitioner"]

    def changed_defaults(_):
        pytest.fail("a saved run must use its tier snapshot")

    monkeypatch.setattr("sew.topic.grade._practice_tiers", changed_defaults)
    assert not grade()["errors"]


def test_claim_kind_batches_bound_the_judge_input(tmp_path):
    clusters = {f"cluster-{i}": ["A descriptive sentence. " * 500] for i in range(20)}
    calls = []

    def judge(payload):
        calls.append(payload["clusters"])
        return {"kinds": dict.fromkeys(payload["clusters"], "opinion")}

    _claim_kinds(tmp_path, "schedule", clusters, str, [], judge, private=False)
    assert [len(call) for call in calls] == [16, 4]
    assert all(
        len(texts) == 1 and len(texts[0]) == 1_200
        for call in calls
        for texts in call.values()
    )
    assert read_json(tmp_path / "claim-kinds/schedule.json")["kinds"] == dict.fromkeys(
        clusters, "opinion"
    )



def test_stance_boot_relaunch_is_refused_at_the_persisted_cap(topic_grade_case, monkeypatch):
    run_dir, _, _, _, grade = topic_grade_case
    baseline = grade()
    (run_dir / "grading/stance/hours.json").unlink()
    cap = baseline["model_calls_used"] + 1
    launches = []

    def spawn(*args, **kwargs):
        launches.append(args)
        return ProcessOutcome(boot_timed_out=True, exit_code=-9)

    monkeypatch.setattr(judge_transport, "spawn_and_capture", spawn)
    judge = HarnessJudgeTransport(
        "claude-code", contract="json", harness_auth="account", retry_non_json=False,
    )
    method_path = run_dir / "grading/grading.json"
    method = read_json(method_path)
    method["requests"]["judge"] = ins._request_identity(judge)
    write_json(method_path, method)
    with pytest.raises(TopicError, match=rf"{cap} used, limit {cap}"):
        grade(judge=lambda: judge, max_model_calls=cap)
    assert not (run_dir / "grading/stance/hours.json").exists()
    assert len(launches) == 1
    assert read_json(run_dir / "model-calls.json")["calls"] == cap


def test_topic_grade_pauses_on_a_pinned_codex_provider_refusal(
    topic_grade_case, agent_os_host, monkeypatch
):
    import time

    from sew import broker_auth
    from sew.judge_transport import CodexProviderChanged, HarnessJudgeTransport

    def refuse(*args, **kwargs):
        raise broker_auth.CodexProviderNotConfirmed("fixture refused the provider pin")

    monkeypatch.setattr(broker_auth, "codex_home_auth", refuse)

    class Transport(HarnessJudgeTransport):
        def __call__(self, payload, **kwargs):
            self._codex_broker_auth(None, None, time.monotonic() + 5)

    _, _, _, _, grade = topic_grade_case
    with pytest.raises(CodexProviderChanged, match="Restore the bound provider"):
        grade(
            extractor=lambda: Transport(
                "codex",
                "fixture-model",
                harness_auth="broker",
                codex_broker_provider="codex",
            )
        )
