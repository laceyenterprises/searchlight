"""Offline tests for the brief checker, its evidence and its public interfaces."""

import copy
import json
import re
from html.parser import HTMLParser

import pytest

from sew import cli
from sew.catalog import module_root
from sew.insight.catalog import InsightError
from sew.insight.grade import assert_blind
from sew.insight.publish import publish
from sew.insight.report import validate
from sew.insight.run import read_json, write_json
from sew.topic.artifacts import sha256
from sew.topic.brief import WRITE, brief_topic_run, strength
from sew.topic.catalog import TopicError
from sew.topic.citations import SUPPORT, check_answer
from sew.topic.freeze import freeze_topic

URL = "https://regulator.example.gov/rule"
OTHER = "https://garden.example/rule"
CLAIM = "Some garden providers may file 12 notices."
NEGATIVE = "Garden providers must not share the notices."
IDS = ("garden-01-k1", "garden-01-k2")
ANSWER = [f"{CLAIM} [c:{IDS[0]}]", f"{NEGATIVE} [c:{IDS[1]}]"]
REPLY = {
    "answer": ANSWER,
    "gaps": ["When does filing open?"],
    "for_an_expert": ["Which notices describe our garden?"],
    "strength": "settled",  # Ignore even a well-formed unauthorized label.
}


@pytest.fixture
def stub_models(insight_helpers):
    def make(replies=(), judgments=()):
        written, judged = [], []

        class Model(insight_helpers.model):
            def __init__(self, seen, instruction, responses, fallback):
                super().__init__(seen)
                self.instruction = instruction
                self.responses = iter(responses)
                self.fallback = fallback

            def __call__(self, payload):
                assert payload["instructions"] == self.instruction
                self.seen.append(copy.deepcopy(payload))
                return next(self.responses, self.fallback)

        return (
            Model(written, WRITE, replies, REPLY),
            Model(
                judged,
                SUPPORT,
                judgments,
                {"label": "supported", "reason": "Verified fixture."},
            ),
        )

    return make


def _check(text, judge):
    return check_answer(
        [text],
        {"one": [{"text": CLAIM}], "two": [{"text": NEGATIVE}], "unverified": []},
        {URL: {}},
        judge=judge,
        arms=["exa.search"],
    )


@pytest.mark.parametrize(
    ("sentence", "error"),
    [
        (CLAIM, "citation marker"),
        (f"{CLAIM} [c:missing]", "without a verified claim"),
        (f"{CLAIM} [c:one][c:unverified]", "without a verified claim"),
        ("Some garden providers may file 2 notices. [c:one]", "number"),
        ("Some garden providers may file 12.5 notices. [c:one]", "number"),
        ("See https://unknown.example/rule. [c:one]", "URL"),
        ("See unknown.example/rule. [c:one]", "URL"),
        ("Some garden providers must file 12 notices. [c:one]", "modality"),
        ("All garden providers may file 12 notices. [c:one]", "modality"),
        ("Garden providers must share the notices. [c:two]", "polarity"),
        ("Some garden providers may not file 12 notices. [c:one]", "polarity"),
        ("Unverified statement. Verified statement. [c:one]", "one cited sentence"),
        ("Statement. [c:one] Other statement. [c:one]", "together at the end"),
    ],
)
def test_deterministic_rejections_precede_judging(sentence, error, stub_models):
    _, judge = stub_models()
    judgments, reason = _check(sentence, judge)
    assert error in reason
    assert judgments == judge.seen == []


def test_dropped_not_and_scope_are_judged_against_blind_claim_texts(stub_models):
    claims = {
        "one": [{"text": f"Some gardens do not open daily. See {URL} (Exa.search)."}],
    }
    _, judge = stub_models(
        judgments=[
            {"label": "contradicted", "reason": "Negation was dropped."},
            {"label": "overstated", "reason": "The claim applies to some gardens."},
        ]
    )
    for text, expected in [
        (f"Some gardens open daily according to {URL}. [c:one]", "contradicted"),
        ("Gardens do not open daily. [c:one]", "overstated"),
    ]:
        judgments, reason = check_answer(
            [text], claims, {URL: {}}, judge=judge, arms=["exa.search"]
        )
        assert judgments[0]["label"] == expected
        assert expected in reason
    for payload in judge.seen:
        assert_blind(payload, ["exa.search"])
        flat = json.dumps(payload).lower()
        assert all(
            leak not in flat
            for leak in ("exa", URL, "regulator.example.gov", "[c:one]")
        )


@pytest.fixture
def graded_run(tmp_path):
    topic = tmp_path / "example-topic.yaml"
    topic.write_text("""topic: example-topic
title: Garden notices
context: A synthetic garden fixture.
clusters:
  - id: garden
    label: Garden
    description: Garden notices
    questions:
      - id: garden-01
        text: Which garden notices apply?
        generated: true
      - id: garden-02
        text: How do gardens count visitors?
""")
    frozen = freeze_topic(topic)
    run_dir = tmp_path / "state" / "topic" / "runs" / "example-topic-20261207"
    write_json(
        run_dir / "manifest.json",
        {
            "topic": {"id": "example-topic", "visibility": "private"},
            "run_id": run_dir.name,
            "run_date": "2026-12-07",
            "set_path": str(frozen),
            "set_digest": sha256(frozen.read_bytes()),
            "extractor_model": "fake-1",
            "max_model_calls": 40,
            "profiles": {"exa.search": {}},
            "questions": ["garden-01", "garden-02"],
        },
    )
    gdir = run_dir / "grading"
    write_json(
        gdir / "extract/garden-01/exa.search.json",
        {
            "arm_id": "exa.search",
            "question_id": "garden-01",
            "claims": [
                {"url": URL, "text": CLAIM},
                {"url": OTHER, "text": NEGATIVE},
                {"url": URL, "text": "All gardens may file 99 notices."},
            ],
        },
    )
    write_json(
        gdir / "verify/official.json",
        {
            "url": URL,
            "verdicts": {CLAIM: 1, "All gardens may file 99 notices.": 0},
        },
    )
    write_json(gdir / "verify/other.json", {"url": OTHER, "verdicts": {NEGATIVE: 1}})
    write_json(
        gdir / "clusters/garden-01.json",
        {
            "clusters": [
                {"id": IDS[0], "members": ["exa.search#1", "exa.search#3"]},
                {"id": IDS[1], "members": ["exa.search#2"]},
            ]
        },
    )
    write_json(
        gdir / "sources.json",
        {
            "sources": {
                url: {
                    "domain": url.split("/")[2],
                    "capture_status": "captured",
                    "capture_date": "2026-12-07",
                    "tier": tier,
                    "arms": ["exa.search"],
                }
                for url, tier in [(URL, "official"), (OTHER, "other")]
            }
        },
    )
    write_json(
        gdir / "stance/garden-01.json",
        {
            "pairs": [
                {
                    "a": IDS[0],
                    "b": IDS[1],
                    "label": "conflict",
                    "reason": "Fixture conflict.",
                },
                {
                    "a": IDS[0],
                    "b": "unverified",
                    "label": "conflict",
                    "reason": "Ignore this.",
                },
            ]
        },
    )
    write_json(gdir / "stance/garden-02.json", {"pairs": []})
    return run_dir


def _brief(run, writer, judge, **options):
    return brief_topic_run(
        run,
        extractor=lambda: writer,
        judge=lambda: judge,
        **{"extractor_model": "fake-1", "judge_model": "fake-2", **options},
    )


def test_retry_uses_checker_reason_and_writes_validated_brief(
    graded_run, stub_models, tmp_path
):
    writer, judge = stub_models(replies=[{**REPLY, "answer": [CLAIM, ANSWER[1]]}])
    output = tmp_path / "custom-brief"
    result = _brief(graded_run, writer, judge, out=output)
    q, empty = result["questions"]
    assert q["strength"] == "contested"  # Overrides the model's label.
    assert len(q["conflicts"]) == 1
    assert q["answer"] == ANSWER
    assert q["generated"] is True
    assert "citation marker" in writer.seen[1]["check_failure"]
    assert writer.seen[0]["claims"] == {IDS[0]: [CLAIM], IDS[1]: [NEGATIVE]}
    assert q["attempts"][0]["reason"] == writer.seen[1]["check_failure"]
    assert q["attempts"][1]["judgments"] == [
        {"sentence": n, "label": "supported", "reason": "Verified fixture."}
        for n in (1, 2)
    ]
    assert empty["strength"] == "unanswered" and empty["attempts"] == []
    assert empty["unanswered_reason"] == "No verified claims."
    assert result["clusters"][0]["answer"] == ANSWER
    assert len(judge.seen) == 4  # Two answer and two summary judgments.
    assert (
        result["model_calls"]
        == read_json(graded_run / "model-calls.json")["calls"]
        == 6
    )

    persisted = read_json(output / "brief.json")
    assert persisted == result
    schema = read_json(module_root() / "config/topic/brief.schema.json")
    assert validate(persisted, schema) == []
    persisted["questions"][0]["strength"] = "model-guessed"
    assert validate(persisted, schema)
    markdown = (output / "BRIEF.md").read_text()
    assert URL in markdown and "## For an expert" in markdown
    assert "Fixture conflict." in markdown and result["limits"] in markdown
    _check_phone_layout((output / "brief.html").read_text())


def _check_phone_layout(html):
    class Layout(HTMLParser):
        cards = 0
        links = []
        anchors = set()
        viewport = False

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == "article":
                self.cards += 1
            if "id" in attrs:
                self.anchors.add(attrs["id"])
            if tag == "a" and attrs["href"].startswith("#"):
                self.links.append(attrs["href"][1:])
            if tag == "meta" and attrs.get("name") == "viewport":
                self.viewport = "width=device-width" in attrs["content"]

    layout = Layout()
    layout.feed(html)
    assert layout.viewport and layout.cards == 2
    assert layout.links and set(layout.links) <= layout.anchors
    assert "<h2>For an expert</h2>" in html
    assert "overflow-wrap: anywhere" in html
    for width in re.findall(r"(?:min-)?(?:width|inline-size)\s*:\s*(\d+)px", html):
        assert int(width) <= 360


def test_double_failure_is_unanswered_with_judge_audit(graded_run, stub_models):
    writer, judge = stub_models(
        judgments=[
            {"label": "unsupported", "reason": "Missing evidence."},
            {"label": "overstated", "reason": "Scope grew."},
        ]
    )
    result = _brief(graded_run, writer, judge)
    q = result["questions"][0]
    assert q["strength"] == "unanswered" and q["answer"] == []
    assert q["unanswered_reason"] == "Sentence 1: overstated. Scope grew."
    assert (
        writer.seen[1]["check_failure"] == "Sentence 1: unsupported. Missing evidence."
    )
    assert [a["judgments"][0]["label"] for a in q["attempts"]] == [
        "unsupported",
        "overstated",
    ]
    assert result["clusters"][0]["answer"] == []
    assert (graded_run / "brief/brief.json").is_file()


def test_summary_failure_suppresses_summary_only(graded_run, stub_models):
    writer, judge = stub_models(
        judgments=[
            {"label": "supported", "reason": "Verified fixture."},
            {"label": "supported", "reason": "Verified fixture."},
            {"label": "contradicted", "reason": "Independent check failed."},
        ]
    )
    report = _brief(graded_run, writer, judge)
    assert report["questions"][0]["answer"] == ANSWER
    summary = report["clusters"][0]
    assert summary["answer"] == []
    assert summary["judgments"][0]["label"] == "contradicted"


@pytest.mark.parametrize(
    ("tiers", "conflict", "expected"),
    [
        ([], True, "unanswered"),
        (
            [("rules.example.gov", "official"), ("garden.example", "other")],
            True,
            "contested",
        ),
        (
            [("rules.example.gov", "official"), ("garden.example", "other")],
            False,
            "settled",
        ),
        ([("garden.example", "preferred")], False, "supported"),
        ([("garden.example", "other"), ("park.example", "other")], False, "supported"),
        ([("garden.example", "other")], False, "thin"),
        ([("garden.example", "other"), ("www.garden.example", "other")], False, "thin"),
    ],
)
def test_strength_order_and_independence(tiers, conflict, expected):
    assert strength([{"domain": d, "tier": t} for d, t in tiers], conflict) == expected


@pytest.mark.parametrize("top_level", [False, True])
def test_publish_refuses_private_before_replacing_existing_bundle(
    graded_run, tmp_path, top_level
):
    if top_level:
        manifest = read_json(graded_run / "manifest.json")
        manifest.pop("topic")
        manifest["visibility"] = "private"
        write_json(graded_run / "manifest.json", manifest)
    output = tmp_path / "reports" / "2026-12-07-example"
    summary = output / "summary.json"
    write_json(summary, {"schema": "sew-insight-summary"})
    with pytest.raises(InsightError, match="private topic runs cannot be published"):
        publish(graded_run, output)
    assert summary.is_file()


def test_private_out_guard_from_cli_and_through_symlinks(
    graded_run, stub_models, tmp_path, capsys
):
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    output = checkout / "brief"
    argv = [
        "topic",
        "brief",
        "--run",
        str(graded_run),
        "--extractor-model",
        "fake-1",
        "--judge-model",
        "fake-2",
    ]
    assert cli.main([*argv, "--out", str(output)]) == 2
    assert str(checkout) in capsys.readouterr().err
    assert not output.exists()
    output = tmp_path / "brief-output"
    output.mkdir()
    (output / "brief.json").symlink_to(checkout / "brief.json")
    writer, judge = stub_models()
    with pytest.raises(TopicError, match="inside the git work tree"):
        _brief(graded_run, writer, judge, out=output)
    assert not (checkout / "brief.json").exists()
    assert writer.seen == judge.seen == []


def test_distinct_models_and_live_gate(graded_run, stub_models, monkeypatch, capsys):
    writer, judge = stub_models()
    with pytest.raises(TopicError, match="distinct model ids"):
        _brief(graded_run, writer, judge, judge_model=" fake-1 ")
    assert writer.seen == judge.seen == []
    monkeypatch.delenv(cli.LIVE_ENV, raising=False)
    assert (
        cli.main(
            [
                "topic",
                "brief",
                "--run",
                str(graded_run),
                "--extractor-model",
                "fake-1",
                "--judge-model",
                "fake-2",
            ]
        )
        == 2
    )
    assert cli.LIVE_ENV in capsys.readouterr().err
    assert not (graded_run / "brief").exists()


def test_brief_model_limit_counts_prior_calls_and_writes_no_partial_brief(
    graded_run, stub_models
):
    write_json(graded_run / "model-calls.json", {"calls": 10})
    writer, judge = stub_models()
    with pytest.raises(TopicError, match=r"11 used, limit 11"):
        _brief(graded_run, writer, judge, max_model_calls=11)
    assert len(writer.seen) == 1 and judge.seen == []
    assert read_json(graded_run / "model-calls.json")["calls"] == 11
    assert not (graded_run / "brief").exists()
