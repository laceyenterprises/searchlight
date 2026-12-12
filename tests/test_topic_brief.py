"""Offline tests for the brief checker, its evidence and its public interfaces."""

import copy
import json
import os
import re
from fcntl import LOCK_EX, flock
from html.parser import HTMLParser
from stat import S_IMODE

import pytest

from sew import cli
from sew.catalog import module_root
from sew.insight.catalog import InsightError
from sew.insight.grade import assert_blind
from sew.insight.publish import publish
from sew.insight.report import validate
from sew.insight.run import read_json, write_json
from sew.topic import artifacts as topic_artifacts
from sew.topic.artifacts import sha256
from sew.topic.brief import WRITE, brief_topic_run, strength
from sew.topic.catalog import TopicError
from sew.topic.citations import SUPPORT, check_answer
from sew.topic.freeze import freeze_topic

URL = "https://regulator.example.gov/rule"
OTHER = "https://garden.example/rule"
VISITORS = "https://visitors.example/count"
CLAIM = "Some garden providers may file 12 notices."
NEGATIVE = "Garden providers must not share the notices."
VISITOR_CLAIM = "Garden providers count visitors at the gate."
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
        {
            "one": [{"text": CLAIM, "url": URL}],
            "two": [{"text": NEGATIVE, "url": OTHER}],
            "unverified": [],
        },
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
        ("See garden.example. [c:one]", "URL"),
        (f"See {OTHER}. [c:one]", "URL"),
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
        "one": [{"text": "Some gardens do not open daily (Exa.search).", "url": URL}],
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
            [text], claims, judge=judge, arms=["exa.search"]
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


@pytest.mark.parametrize(
    ("first", "second"),
    [("package.json", "tsconfig.json"), (URL, OTHER)],
)
def test_support_judge_can_distinguish_swapped_evidence_tokens(first, second):
    claims = {
        "one": [{"text": f"Scripts go in {first}.", "url": URL}],
        "two": [{"text": f"Options go in {second}.", "url": OTHER}],
    }

    def judge(payload):
        assert_blind(payload, ["exa.search"])
        assert all(token not in json.dumps(payload) for token in (first, second))
        scripts, options = payload["claims"]
        assert scripts == "Scripts go in ⟦1⟧."
        assert options == "Options go in ⟦2⟧."
        supported = payload["sentence"] == "Scripts go in ⟦1⟧ and options go in ⟦2⟧."
        return {
            "label": "supported" if supported else "contradicted",
            "reason": "Compare the terms with the cited claims.",
        }

    for left, right, expected in (
        (first, second, "supported"),
        (second, first, "contradicted"),
    ):
        judgments, reason = check_answer(
            [f"Scripts go in {left} and options go in {right}. [c:one][c:two]"],
            claims,
            judge=judge,
            arms=["exa.search"],
        )
        assert judgments[0]["label"] == expected
        assert (reason is None) == (expected == "supported")


@pytest.mark.parametrize(
    "link", ["regulator.example.gov", "https://regulator.example.gov/only/2026-12"]
)
def test_cited_source_attribution_is_checked_without_revealing_the_link(
    link, stub_models
):
    _, judge = stub_models()
    judgments, reason = check_answer(
        [f"According to {link}, some garden providers may file 12 notices. [c:one]"],
        {"one": [{"text": CLAIM, "url": "https://regulator.example.gov/only/2026-12"}]},
        judge=judge,
        arms=["exa.search"],
    )
    assert reason is None and judgments[0]["label"] == "supported"
    assert judge.seen[0]["claim_source_tokens"] == [["⟦1⟧"]]
    assert "According to ⟦1⟧," in judge.seen[0]["sentence"]
    assert link not in json.dumps(judge.seen[0])


@pytest.mark.parametrize(
    ("sentence", "error"),
    [
        ("Garden providers file 2026 notices. [c:one]", "number"),
        ("Garden providers file only notices. [c:one]", "modality"),
    ],
)
def test_source_link_text_cannot_supply_a_prose_number_or_modality(
    sentence, error, stub_models
):
    _, judge = stub_models()
    link = "https://regulator.example.gov/only/2026"
    judgments, reason = check_answer(
        [sentence],
        {"one": [{"text": f"Garden providers file notices at {link}.", "url": link}]},
        judge=judge,
        arms=["exa.search"],
    )
    assert error in reason
    assert judgments == judge.seen == []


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
        text: Which garden notices apply to tsconfig.json?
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
    write_json(gdir / "completion.json", {"incomplete_questions": []})
    return run_dir


def _brief(run, writer, judge, **options):
    return brief_topic_run(
        run,
        extractor=lambda: writer,
        judge=lambda: judge,
        **{"extractor_model": "fake-1", "judge_model": "fake-2", **options},
    )


def test_reference_brief_bytes(graded_run, stub_models):
    _brief(graded_run, *stub_models())
    outputs = ("brief.json", "BRIEF.md", "brief.html")
    assert [sha256((graded_run / "brief" / name).read_bytes()) for name in outputs] == [
        "sha256:1dd350825d851f7d879f58fc616564f75389ed650b5dd2ee5d944a9d6a4be51a",
        "sha256:1f6f41ef53a3f5696c43ece68cb116aaa309eb9514502c3c5a2dae11af2351fe",
        "sha256:d6acc562b2ea9dc99599aea5fed77cd50346774e3a310e93e447355e708b31b7",
    ]


def test_practice_brief_shows_verified_cluster_mix_in_every_format(
    graded_run, stub_models
):
    grading = graded_run / "grading"
    manifest_path = graded_run / "manifest.json"
    manifest = read_json(manifest_path)
    manifest["topic"]["kind"] = "practice"
    write_json(manifest_path, manifest)
    for qid, kinds in (
        ("garden-01", {IDS[0]: "measured", IDS[1]: "opinion"}),
        ("garden-02", {}),
    ):
        write_json(
            grading / "claim-kinds" / f"{qid}.json",
            {"question_id": qid, "kinds": kinds, "downgraded": []},
        )
    write_json(grading / "stance/garden-01.json", {"pairs": []})
    path = grading / "sources.json"
    inventory = read_json(path)
    sources = inventory["sources"]
    sources[URL]["tier"] = "aggregator"
    sources[OTHER]["tier"] = "vendor"
    sources[VISITORS] = {**sources[OTHER], "domain": "visitors.example"}
    write_json(path, inventory)

    path = grading / "extract/garden-01/exa.search.json"
    extracted = read_json(path)
    extracted["claims"] += [{"url": url, "text": CLAIM} for url in (OTHER, VISITORS)]
    write_json(path, extracted)
    write_json(
        grading / "verify/other.json",
        {"url": OTHER, "verdicts": {CLAIM: 1, NEGATIVE: 1}},
    )
    write_json(
        grading / "verify/visitors.json", {"url": VISITORS, "verdicts": {CLAIM: 1}}
    )
    path = grading / "clusters/garden-01.json"
    groupings = read_json(path)
    groupings["clusters"][0]["members"] += ["exa.search#4", "exa.search#5"]
    write_json(path, groupings)

    result = _brief(graded_run, *stub_models())
    assert result["version"] == 1
    assert read_json(graded_run / "brief/brief.json") == result
    first, second = result["questions"]
    assert first["strength"] == "vendor_only"
    assert first["evidence_mix"] == {
        "by_claim_kind": {"measured": 1, "opinion": 1},
        "by_tier": {"aggregator": 1, "vendor": 2},
    }
    assert second["strength"] == "unanswered"
    assert second["evidence_mix"] == {"by_claim_kind": {}, "by_tier": {}}
    for name in ("BRIEF.md", "brief.html"):
        text = (graded_run / "brief" / name).read_text()
        assert text.count("Evidence mix ·") == 2
        assert "Evidence mix · 1 measured, 1 opinion · 1 aggregator, 2 vendor" in text
        assert "Evidence mix · No verified clusters" in text
        assert "VENDOR ONLY" in text
        assert "<script" not in text


def test_incomplete_grading_blocks_brief_with_existing_evidence(
    graded_run, stub_models
):
    write_json(
        graded_run / "grading/completion.json",
        {"incomplete_questions": ["garden-01"]},
    )
    writer, judge = stub_models()
    with pytest.raises(TopicError, match=r"incomplete for garden-01"):
        _brief(graded_run, writer, judge)
    assert writer.seen == judge.seen == []
    assert not (graded_run / "brief/brief.json").exists()


def _add_visitor_evidence(
    run, *, cluster_id="garden-02-k1", verdict=1, status="captured"
):
    grading = run / "grading"
    write_json(
        grading / "extract/garden-02/exa.search.json",
        {
            "arm_id": "exa.search",
            "question_id": "garden-02",
            "claims": [{"url": VISITORS, "text": VISITOR_CLAIM}],
        },
    )
    write_json(
        grading / "verify/visitors.json",
        {"url": VISITORS, "verdicts": {VISITOR_CLAIM: verdict}},
    )
    write_json(
        grading / "clusters/garden-02.json",
        {"clusters": [{"id": cluster_id, "members": ["exa.search#1"]}]},
    )
    path = grading / "sources.json"
    sources = read_json(path)
    sources["sources"][VISITORS] = {
        **sources["sources"][OTHER],
        "domain": "",
        "capture_status": status,
    }
    write_json(path, sources)


@pytest.mark.parametrize("field", ["answer", "gaps", "for_an_expert"])
@pytest.mark.parametrize(
    ("verdict", "status"), [(1, "captured"), (0, "captured"), (None, "unavailable")]
)
def test_inventory_urls_without_question_evidence_cannot_reach_judge(
    graded_run, stub_models, field, verdict, status
):
    _add_visitor_evidence(graded_run, verdict=verdict, status=status)
    text = f"See {URL} for details."
    _replace_official_claim(graded_run, text)
    grounded_reply = {**REPLY, "answer": [f"{text} [c:{IDS[0]}]", ANSWER[1]]}
    reply = {
        **grounded_reply,
        field: (
            [f"See {VISITORS} for details. [c:{IDS[0]}]", ANSWER[1]]
            if field == "answer"
            else [f"Which notices appear at {VISITORS}?"]
        ),
    }
    writer, judge = stub_models(replies=[reply, grounded_reply])
    q = _brief(graded_run, writer, judge)["questions"][0]
    rejected, accepted = q["attempts"]
    assert rejected["judgments"] == []
    assert "URL" in rejected["reason"]
    assert writer.seen[1]["check_failure"] == rejected["reason"]
    assert accepted["reason"] is None and q["answer"] == grounded_reply["answer"]
    assert URL not in judge.seen[0]["sentence"]
    assert judge.seen[0]["sentence"] == judge.seen[0]["claims"][0]


def _replace_official_claim(graded_run, text):
    grading = graded_run / "grading"
    extract = grading / "extract/garden-01/exa.search.json"
    extracted = read_json(extract)
    extracted["claims"][0]["text"] = text
    write_json(extract, extracted)
    write_json(grading / "verify/official.json", {"url": URL, "verdicts": {text: 1}})


def test_verbatim_dotted_terms_in_verified_claim_and_question(graded_run, stub_models):
    text = "Garden providers use package.json on Node.js and file at regulator.example.gov."
    _replace_official_claim(graded_run, text)
    reply = {
        "answer": [f"{text} [c:{IDS[0]}]", ANSWER[1]],
        "gaps": ["Which notices are in package.json?"],
        "for_an_expert": [f"Does tsconfig.json need a link to {URL}?"],
    }
    writer, judge = stub_models(replies=[reply])
    q = _brief(graded_run, writer, judge)["questions"][0]
    assert len(writer.seen) == 1
    assert q["answer"] == reply["answer"]
    assert q["gaps"] == reply["gaps"]
    assert q["for_an_expert"] == reply["for_an_expert"]


def test_multi_question_summary_uses_each_questions_sources(graded_run, stub_models):
    _add_visitor_evidence(graded_run)
    visitor_answer = f"{VISITOR_CLAIM} [c:garden-02-k1]"
    writer, judge = stub_models(
        replies=[REPLY, {**REPLY, "answer": [visitor_answer, visitor_answer]}]
    )
    result = _brief(graded_run, writer, judge)
    assert result["clusters"][0]["answer"] == [ANSWER[0], visitor_answer, ANSWER[1]]
    markdown = (graded_run / "brief/BRIEF.md").read_text().split("## garden-01")[0]
    assert f"[{VISITORS}](<{VISITORS}>)" in markdown
    html = (graded_run / "brief/brief.html").read_text().split("</section>")[0]
    for question, paragraph in zip(
        ("garden-01", "garden-02", "garden-01"), html.split("<p>")[1:], strict=True
    ):
        assert f'href="#q-{question}-source-' in paragraph


def test_duplicate_cluster_ids_fail_before_model_calls(graded_run, stub_models):
    _add_visitor_evidence(graded_run, cluster_id=IDS[0])
    writer, judge = stub_models()
    with pytest.raises(TopicError, match="duplicate verified cluster ID"):
        _brief(graded_run, writer, judge)
    assert writer.seen == judge.seen == []


def test_missing_topic_visibility_fails_before_model_calls(graded_run, stub_models):
    path = graded_run / "manifest.json"
    manifest = read_json(path)
    del manifest["topic"]["visibility"]
    write_json(path, manifest)
    writer, judge = stub_models()
    with pytest.raises(TopicError, match="topic manifest requires public or private"):
        _brief(graded_run, writer, judge)
    assert writer.seen == judge.seen == []


@pytest.mark.parametrize("failed_name", ["brief.html", "brief.json"])
def test_staging_failure_preserves_the_existing_brief(
    graded_run, stub_models, monkeypatch, failed_name
):
    writer, judge = stub_models()
    _brief(graded_run, writer, judge)
    directory = graded_run / "brief"
    old_outputs = {path.name: path.read_bytes() for path in directory.iterdir()}
    write_artifact = topic_artifacts.write_artifact

    def fail_staging(path, content):
        if path.name == failed_name:
            raise TopicError("simulated staging failure")
        write_artifact(path, content)

    monkeypatch.setattr(topic_artifacts, "write_artifact", fail_staging)
    writer, judge = stub_models(replies=[{**REPLY, "gaps": ["A changed question?"]}])
    with pytest.raises(TopicError, match="simulated staging failure"):
        _brief(graded_run, writer, judge)
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == old_outputs


@pytest.mark.parametrize("in_run_root", [False, True])
def test_next_brief_removes_interrupted_staging(graded_run, stub_models, in_run_root):
    directory = graded_run if in_run_root else graded_run / "brief"
    orphan = directory / ".searchlight-brief-stage-fixture"
    orphan.mkdir(parents=True)
    (orphan / "BRIEF.md").write_text("interrupted")
    (orphan / ".write-fixture").write_text("partial")
    _brief(graded_run, *stub_models(), out=directory)
    assert not orphan.exists()
    assert (directory / "brief.json").is_file()


def test_staging_reuses_a_run_lock_acquired_through_an_alias(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(run, target_is_directory=True)
    fd = os.open(alias, os.O_RDONLY | os.O_DIRECTORY)
    try:
        flock(fd, LOCK_EX)
        destination = run.resolve() / "brief.json"
        topic_artifacts.write_artifacts(
            [destination], [b"{}"], private=False, locked_run=alias
        )
    finally:
        os.close(fd)
    assert destination.read_bytes() == b"{}"


def test_bare_dotted_citation_terms_match_case_insensitively():
    from sew.topic.citations import _blind_evidence, _sentence, CitationError

    clusters = {
        "c1": [{"text": "Configure Node.js", "url": "https://docs.example/Guide"}]
    }
    body, claims, allowed = _sentence("Configure node.js [c:c1].", clusters)
    blind = _blind_evidence(body, claims, allowed, lambda text: text)
    assert blind["claims"] == [blind["sentence"]]
    with pytest.raises(CitationError, match="absent"):
        _sentence("See https://docs.example/guide [c:c1].", clusters)


def test_retry_uses_checker_reason_and_writes_validated_brief(
    graded_run, stub_models, tmp_path
):
    writer, judge = stub_models(replies=[{**REPLY, "answer": [CLAIM, ANSWER[1]]}])
    output = tmp_path / "custom-brief"
    previous_umask = os.umask(0o022)
    try:
        result = _brief(graded_run, writer, judge, out=output)
    finally:
        os.umask(previous_umask)
    assert S_IMODE(output.stat().st_mode) == 0o700
    q, empty = result["questions"]
    assert q["strength"] == "contested"  # Overrides the model's label.
    assert len(q["conflicts"]) == 1
    assert len(q["conflicts"][0]["claim_fingerprints"]) == 2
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
    assert read_json(graded_run / "manifest.json")["brief_dir"] == str(output.resolve())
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


@pytest.mark.parametrize(
    ("tiers", "kinds", "conflict", "expected"),
    [
        ("", "", True, "unanswered"),
        ("vendor aggregator", "measured", True, "contested"),
        ("practitioner research", "case", True, "contested"),
        (
            "vendor vendor vendor vendor vendor vendor vendor vendor vendor vendor",
            "measured case",
            False,
            "vendor_only",
        ),
        ("aggregator", "opinion", False, "vendor_only"),
        ("vendor aggregator", "case", False, "vendor_only"),
        ("research practitioner", "measured", False, "settled"),
        ("preferred official", "case", False, "settled"),
        ("practitioner practitioner", "case", False, "settled"),
        ("research practitioner", "recommendation opinion", False, "supported"),
        ("other practitioner", "measured", False, "supported"),
        ("other other", "opinion", False, "supported"),
        ("research vendor", "case", False, "supported"),
        ("official", "opinion", False, "supported"),
        ("preferred", "recommendation", False, "supported"),
        ("practitioner vendor aggregator", "case", False, "thin"),
        ("other vendor", "measured", False, "thin"),
    ],
)
def test_practice_strength_order(tiers, kinds, conflict, expected):
    sources = [
        {"domain": f"publisher{index}.example", "tier": tier}
        for index, tier in enumerate(tiers.split())
    ]
    assert strength(sources, conflict, claim_kinds=kinds.split()) == expected


def test_practice_strength_groups_publisher_subdomains():
    sources = [
        {"domain": host, "tier": "practitioner"}
        for host in ("reports.publisher.example", "engineering.publisher.example")
    ]
    assert strength(sources, False, claim_kinds=["measured"]) == "thin"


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


def test_symlinked_run_is_a_cli_error(graded_run, tmp_path, capsys):
    link = tmp_path / "linked-run"
    link.symlink_to(graded_run, target_is_directory=True)
    assert (
        cli.main(
            [
                "topic",
                "brief",
                "--run",
                str(link),
                "--extractor-model",
                "fake-1",
                "--judge-model",
                "fake-2",
            ]
        )
        == 2
    )
    assert "cannot read or write topic brief artifacts" in capsys.readouterr().err


def test_out_file_is_rejected_before_model_calls(graded_run, stub_models, tmp_path):
    output = tmp_path / "existing-file"
    output.write_text("keep this")
    writer, judge = stub_models()
    with pytest.raises(TopicError, match="brief output path must be a directory"):
        _brief(graded_run, writer, judge, out=output)
    assert writer.seen == judge.seen == []
    assert not (graded_run / "model-calls.json").exists()
    assert output.read_text() == "keep this"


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
