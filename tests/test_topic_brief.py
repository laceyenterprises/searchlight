"""Offline tests for the brief checker, its evidence and its public interfaces."""

import copy
import json
import os
import re
from fcntl import LOCK_EX, flock
from html.parser import HTMLParser
from pathlib import Path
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
from sew.topic.brief import (
    PLAYBOOK_WRITE,
    PRACTICE_LIMITS,
    WRITE,
    brief_topic_run,
    strength,
)
from sew.topic.catalog import TopicError
from sew.topic.citations import (
    SUPPORT,
    CitationError,
    check_answer,
    repair_answer,
    split_cited_sentence,
)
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
    "body",
    [
        "Cal. Lab. Code § 2870 limits invention assignment",
        "Minnesota (Minn. Stat. § 181.78) has a similar statute",
        "The U.S. Copyright Act treats works made for hire differently",
        "Courts, e.g. in Delaware, apply it narrowly",
        "Under 17 U.S.C. Chapter 1, works made for hire qualify",
        "The A. Division handles these notices",
        "The ASS’N. Code governs membership",
        "The guide lists leaves, flowers, and so on, etc.",
        "The guide refers to fig. eight",
        "The filing window closes at 5 p.m. Eastern time",
        "The filing window opens at 8 a.m. Eastern time",
        "The filing window closes at 5 p.m. ET",
        "The filing window opens at 8 a.m. PT on Friday",
        "The call starts at 8 a.m. CT and ends at 9 a.m. MT",
        "The filing window closes at 5 p.m. AKDT",
        "The filing window closes at 5 p.m. HST",
        "The filing window closes at 5 P.M. Friday",
        "The filing window opens at 8 a.m. Monday",
        "The window closes at 5 p.m. Friday, November 5",
        "The window closes at 5 p.m. Friday, Nov. 5",
        "The office is open until 5 p.m. Monday through Friday",
        "The office is open until 5 p.m. Monday-Friday",
        "The office is open until 5 p.m. Monday – Friday",
        "The deadline is 5 p.m. Friday unless extended",
        "The deadline is 5 p.m. Friday except on holidays",
        "The deadline is 5 p.m. Friday, unless extended",
        "The office is open until 5 p.m. Monday through Friday, except on holidays",
        "The deadline is 5 p.m. Friday; late filings fail",
        "The filing window closes at 5 p.m. CET",
        "The filing window opens at 8 A.M. JST",
        "The filing window closes at 5 p.m. November 5",
        "The filing window closes at 5 p.m. Nov. 5",
        "The window closes at 5 p.m. ET, Nov. 5",
        "The window closes at 5 p.m. ET Nov. 5",
        "The window closes at 5 p.m. Eastern, Friday, Nov. 5",
        "The window closes at 5 p.m. Eastern Time, Nov. 5",
        "The window closes at 5 p.m. Eastern time Nov. 5",
        "The window closes at 5 p.m. Pacific Standard Time, Nov. 5",
        "The window closes at 5 p.m. Central Daylight Time, Friday, Nov. 5",
        "The window closes at 5 p.m. eastern time, Nov. 5",
        "The window closes at 5 p.m. eastern standard time, Nov. 5",
        "The window closes at 5 p.m. Pacific standard time, Nov. 5",
        "The window closes at 5 p.m. PACIFIC DAYLIGHT TIME Nov. 5",
        "The filing window opens at 8 a.m. May 5",
        "The guide refers to Fig. A",
        "The guide refers to Sect. IV",
        "The guide refers to fig. 8",
        "The guide refers to sect. § 8",
        "The guide refers to fig. (B)",
        "The guide lists est. , a label for estimates",
        "Works made for hire (under 17 U.S.C.) are excluded",
        "The employer (Acme Inc.) must provide notice",
        'The term "U.S." includes territories',
        "The examples [flowers, leaves, etc.] are illustrative",
        "These appeals (Nos. 1–3) use the same form",
        "The court cited Me. Rev. Stat. in its decision",
        "Cal. Lab. Code § 2870 et seq. limits assignment",
        "The index says ET SEQ. includes later sections",
        "The index says Et SeQ. includes later sections",
        "The court cited Id. in its decision",
        *[
            f"The decision cites {abbr}. in the index"
            for abbr in (
                "Bd Rel Emp Admin Ins Hosp Univ Sch Cnty Mun Indus Mfg Prods Servs "
                "Sys Tech Transp Comm Rep Sess Legis Subd Rptr Ed So Super Misc Haw"
            ).split()
        ],
    ],
)
def test_split_cited_sentence_accepts_abbreviations(body):
    item = f"{body} [c:1]."
    assert split_cited_sentence(item) == (body, ["1"], ".")
    assert repair_answer([item]) == ([item], [])


@pytest.mark.parametrize(
    "body",
    [
        "It applies. It also covers contractors",
        "Yes! It does",
        "See Cal. Lab. Code § 2870. Washington is similar",
        "Does it apply? it does",
        "適用する。契約者も対象です",
        "The rule took effect in January. 2026 filings must use the new form",
        "It applies to employees. (Contractors are excluded under a separate rule.)",
        "The rule took effect in January. § 2 sets the deadline",
        "The registry updated token rules. npm now requires granular scopes",
        "It applies. it also covers contractors",
        f"The rule is at {URL}. 2026 filings must use the new form",
        "The patch updates the code. Users must rebuild before running",
        "The setting lives in the app. Administrators can disable it",
        "The answer is no. Appeals take 30 days",
        "The rule applies to me. Other employees are exempt",
        "So did I. Other employees are exempt",
        "It was the Code. The rule changed",
        "The court said it applies (as written.) Exceptions are rare",
        "The court cited U.S.C... Exceptions are rare",
        "The rule applies. It has exceptions",
        "The entry is ID. It has exceptions",
        "The entry is id. It has exceptions",
        "The window closes at 5 p.m. Late filings are rejected",
        "The office opens at 8 a.m. Visitors must sign in",
        "The hearing ended at 5 p.m. Monday brought new filings",
        "The hearing ended at 5 p.m. Monday and Tuesday brought new filings",
        "The hearing ended at 5 p.m. Monday, the court reopened the case",
        "The hearing ended at 5 p.m. Monday, exceptions were rare",
        "The hearing ended at 5 p.m. Monday, November was busy",
        "The hearing ended at 5 p.m. November was the busiest month",
        "The window closed at 5 p.m. May the panel reconsider?",
        "The window closed at 5 p.m. ET, Nov. 5. Late filings were rejected",
        "The window closed at 5 p.m. Eastern Time, Nov. 5. Late filings were rejected",
        "The window closed at 5 p.m. Eastern Time. November 5 was the final day",
        "The window closed at 5 p.m. eastern time. November 5 was the final day",
        "The window closed at 5 p.m. central. November 5 was the final day",
    ],
)
def test_split_cited_sentence_rejects_multiple_sentences(body):
    with pytest.raises(
        CitationError, match="^supply one cited sentence per answer item$"
    ):
        split_cited_sentence(f"{body} [c:1].")


def test_split_cited_sentence_rejects_dotted_month_after_lowercase_bare_zone():
    # A bare lowercase region is ambiguous, so it cannot qualify a dotted date.
    with pytest.raises(
        CitationError, match="^supply one cited sentence per answer item$"
    ):
        split_cited_sentence("The window closed at 5 p.m. central, Nov. 5 [c:1].")


@pytest.mark.parametrize("abbr", ("Id", "et seq", "Rptr"))
def test_abbreviation_can_end_a_cited_item(abbr):
    body = f"The court cited {abbr}."
    text = f"{body} [c:1]"
    assert repair_answer([text]) == ([text], [])
    assert split_cited_sentence(text) == (body, ["1"], "")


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
        "sha256:55e2f30e490f90cae1f71a7d89cea9635f7fa5c109ad986ff426e462662e3d24",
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
    if field == "answer":
        rejected, accepted = q["attempts"]
        assert rejected["judgments"] == []
        assert "URL" in rejected["reason"]
        assert writer.seen[1]["check_failure"] == rejected["reason"]
    else:
        (accepted,) = q["attempts"]
        assert accepted["repairs"] == [f"drop_{field}_item"]
        assert q[field] == []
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


@pytest.mark.parametrize("first_days", [365, None])
def test_brief_uses_shortest_defined_freshness(graded_run, stub_models, first_days):
    manifest_path = graded_run / "manifest.json"
    manifest = read_json(manifest_path)
    set_path = Path(manifest["set_path"])
    frozen = read_json(set_path)
    first, second = frozen["questions"]
    if first_days is None:
        first.pop("freshness_days")
    else:
        first["freshness_days"] = first_days
    second["freshness_days"] = 30
    write_json(set_path, frozen)
    manifest["set_digest"] = sha256(set_path.read_bytes())
    write_json(manifest_path, manifest)

    assert _brief(graded_run, *stub_models())["freshness_days"] == 30


def test_brief_uses_capture_freshness_when_publication_window_is_disabled(graded_run, stub_models):
    manifest_path = graded_run / 'manifest.json'
    manifest = read_json(manifest_path)
    set_path = Path(manifest['set_path'])
    frozen = read_json(set_path)
    for question in frozen['questions']:
        question['freshness_days'] = None
    write_json(set_path, frozen)
    manifest['set_digest'] = sha256(set_path.read_bytes())
    manifest['default_freshness_days'] = 365
    write_json(manifest_path, manifest)
    assert _brief(graded_run, *stub_models())['freshness_days'] == 365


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
    assert result["arms_count"] == 1
    assert result["freshness_days"] == 365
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


@pytest.mark.parametrize(
    ("item", "expected", "repair"),
    [
        (
            "Section 1 covers employees [c:1] and section 2 covers contractors [c:2].",
            [
                "Section 1 covers employees and section 2 covers contractors [c:1] [c:2]."
            ],
            "move_citation_markers",
        ),
        (
            "The rule applies to employees. It also covers contractors [c:1].",
            [
                "The rule applies to employees [c:1].",
                "It also covers contractors [c:1].",
            ],
            "split_answer_item",
        ),
        (
            "The rule applies to employees [c:1]. It also covers contractors [c:2].",
            [
                "The rule applies to employees [c:1].",
                "It also covers contractors [c:2].",
            ],
            "split_answer_item",
        ),
        (
            "The rule applies to employees under Sec. 1. It covers contractors. [c:2]",
            [
                "The rule applies to employees under Sec. 1 [c:2].",
                "It covers contractors. [c:2]",
            ],
            "split_answer_item",
        ),
        (
            "Employees [c:2] and contractors [c:1] are covered [c:2].",
            ["Employees and contractors are covered [c:2] [c:1]."],
            "move_citation_markers",
        ),
    ],
)
def test_citation_repairs_pass_checks(item, expected, repair, stub_models):
    answer, repairs = repair_answer([item])
    assert answer == expected
    assert repairs == [repair]
    _, judge = stub_models()
    claims = {
        key: [
            {
                "text": "Section 1 covers employees and section 2 covers contractors.",
                "url": URL,
            }
        ]
        for key in ("1", "2")
    }
    judgments, reason = check_answer(answer, claims, judge=judge, arms=[])
    assert reason is None
    assert len(judgments) == len(expected)


def test_brief_records_format_repairs(graded_run, stub_models):
    reply = {
        "answer": [f"{NEGATIVE} {ANSWER[1]}"],
        "gaps": "When does filing open?\nFiling is open",
        "for_an_expert": "Which notices describe our garden?",
    }
    writer, judge = stub_models(replies=[reply])
    q = _brief(graded_run, writer, judge)["questions"][0]
    assert q["answer"] == [
        f"{NEGATIVE[:-1]} [c:{IDS[1]}].",
        ANSWER[1],
    ]
    assert q["gaps"] == ["When does filing open?"]
    assert q["for_an_expert"] == ["Which notices describe our garden?"]
    (attempt,) = q["attempts"]
    assert attempt["reason"] is None
    assert attempt["repairs"] == [
        "split_answer_item",
        "normalize_gaps",
        "drop_gaps_item",
        "normalize_for_an_expert",
    ]


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("Some garden providers file 99 notices.", "number"),
        ("Some garden providers must file notices.", "modality"),
    ],
)
def test_repaired_answer_still_requires_supported_details(
    graded_run, stub_models, text, reason
):
    reply = {**REPLY, "answer": [f"{text} {ANSWER[0]}"]}
    writer, judge = stub_models(replies=[reply])
    q = _brief(graded_run, writer, judge, attempts=1)["questions"][0]
    assert reason in q["unanswered_reason"]
    assert q["attempts"][0]["repairs"] == ["split_answer_item"]
    assert not judge.seen


def test_split_over_six_joins_with_citations_in_order(graded_run, stub_models):
    item = f"{CLAIM[:-1]} [c:{IDS[0]}]!  {ANSWER[1]} [c:{IDS[0]}]"
    reply = {**REPLY, "answer": [item, *([ANSWER[0]] * 5)]}
    q = _brief(graded_run, *stub_models(replies=[reply]), attempts=1)["questions"][0]
    assert q["answer"] == [
        f"{CLAIM[:-1]};  {NEGATIVE[:-1]} [c:{IDS[0]}] [c:{IDS[1]}].",
        *([ANSWER[0]] * 5),
    ]
    assert q["attempts"][0]["repairs"] == ["join_answer_item"]
    assert q["unanswered_reason"] is None


def test_join_preserves_text_after_unspaced_cjk_punctuation():
    single = "另一句 [c:one]。"
    answer, repairs = repair_answer(["第一句。第二句 [c:one]。", *([single] * 5)])
    assert answer == ["第一句;第二句 [c:one]。", *([single] * 5)]
    assert repairs == ["join_answer_item"]


def test_repair_does_not_join_single_sentences_above_six_items():
    answer = ["One sentence [c:one]."] * 7
    assert repair_answer(answer) == (answer, [])


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("Some garden providers file 99 notices.", "Unsupported numbers: 99"),
        ("Some garden providers must file notices.", "Unsupported markers: must"),
    ],
)
def test_joined_item_still_requires_supported_details(stub_models, text, reason):
    valid = "Some garden providers may file 12 notices [c:one]."
    answer, repairs = repair_answer([f"{text} {valid}", *([valid] * 5)])
    assert repairs == ["join_answer_item"]
    _, judge = stub_models()
    judgments, error = _check(answer[0], judge)
    assert reason in error
    assert judgments == judge.seen == []


@pytest.mark.parametrize(
    ("text", "prefix", "detail"),
    [
        (
            "They must file only notices [c:one].",
            "a modality",
            "Unsupported markers: must, only",
        ),
        (
            "They file 98 or 99 notices [c:one].",
            "a number",
            "Unsupported numbers: 98, 99",
        ),
        (
            "The rule applies. It has exceptions [c:one].",
            "supply one",
            "Second sentence starts at 'It has exceptions'",
        ),
        (
            "The rule [c:two] applies [c:one].",
            "put citation",
            "Mid-sentence marker: [c:two]",
        ),
    ],
)
def test_check_failure_points_to_offending_text(stub_models, text, prefix, detail):
    _, judge = stub_models()
    _, reason = _check(text, judge)
    assert reason.startswith(f"Sentence 1: {prefix}")
    assert detail in reason
    assert f"Item: {text!r}" in reason


def test_final_attempt_drops_invalid_sentences_before_judging(graded_run, stub_models):
    bad = [
        "Synthetic rejected item without citations.",
        f"Some garden providers file 99 notices [c:{IDS[0]}].",
        f"A source is https://invalid.example/manual [c:{IDS[0]}].",
        "A cluster is missing [c:missing].",
    ]
    reply = {**REPLY, "answer": [bad[0], ANSWER[0], *bad[1:], ANSWER[1]]}
    writer, judge = stub_models(replies=[reply, reply])
    q = _brief(graded_run, writer, judge)["questions"][0]
    assert q["answer"] == ANSWER
    assert q["unanswered_reason"] is None
    assert q["attempts"][0]["judgments"] == []
    assert "Item: 'Synthetic rejected item" in writer.seen[1]["check_failure"]
    assert all(f"Item: {text!r}" in writer.seen[1]["check_failure"] for text in bad)
    attempt = q["attempts"][1]
    assert attempt["repairs"] == ["drop_answer_item"]
    assert [row["sentence"] for row in attempt["judgments"]] == [1, 2]
    assert attempt["dropped_items"] == [
        {
            "sentence": 1,
            "reason": "Sentence 1: end every sentence with a citation marker",
        },
        {
            "sentence": 3,
            "reason": "Sentence 3: a number is absent from the cited claims",
        },
        {
            "sentence": 4,
            "reason": "Sentence 4: a URL or dotted term is absent from the allowed evidence",
        },
        {
            "sentence": 5,
            "reason": "Sentence 5: a citation names a cluster without a verified claim",
        },
    ]
    assert [row["sentence"] for row in judge.seen] == [CLAIM, NEGATIVE] * 2
    for name in ("BRIEF.md", "brief.html"):
        rendered = (graded_run / "brief" / name).read_text()
        assert "4 sentences dropped by the checks" in rendered
        assert all(text not in rendered for text in bad)


def test_final_attempt_requires_two_remaining_sentences(graded_run, stub_models):
    reply = {**REPLY, "answer": [None, ANSWER[1], "Missing a citation."]}
    writer, judge = stub_models(replies=[reply])
    q = _brief(graded_run, writer, judge, attempts=1)["questions"][0]
    assert q["answer"] == []
    assert "write one nonempty line" in q["unanswered_reason"]
    assert "dropped_items" not in q["attempts"][0]
    assert not judge.seen


@pytest.mark.parametrize("label", ("overstated", "contradicted", "unsupported"))
def test_final_judge_refusal_never_drops_judged_sentences(
    graded_run, stub_models, label
):
    reply = {**REPLY, "answer": [*ANSWER, ANSWER[0]]}
    writer, judge = stub_models(
        replies=[reply], judgments=[{"label": label, "reason": "Fixture refusal."}]
    )
    q = _brief(graded_run, writer, judge, attempts=1)["questions"][0]
    assert q["answer"] == []
    assert q["unanswered_reason"] == f"Sentence 1: {label}. Fixture refusal."
    assert "dropped_items" not in q["attempts"][0]
    assert len(judge.seen) == 1


def test_final_judge_refusal_uses_pre_drop_indices(graded_run, stub_models):
    reply = {**REPLY, "answer": ["Missing a citation.", *ANSWER]}
    writer, judge = stub_models(
        replies=[reply], judgments=[{"label": "overstated", "reason": "Fixture refusal."}]
    )
    q = _brief(graded_run, writer, judge, attempts=1)["questions"][0]
    attempt = q["attempts"][0]
    assert q["answer"] == []
    assert attempt["dropped_items"][0]["sentence"] == 1
    assert attempt["judgments"][0]["sentence"] == 2
    assert q["unanswered_reason"] == "Sentence 2: overstated. Fixture refusal."
    sidecar = graded_run / "brief/rejected-replies.jsonl"
    entry = json.loads(sidecar.read_text())
    assert entry["reason"] == q["unanswered_reason"]
    assert entry["reply"] == reply


def test_cli_keeps_rejected_replies_unless_disabled(
    graded_run, stub_models, monkeypatch
):
    reply = {
        **REPLY,
        "answer": [CLAIM, ANSWER[1]],
        "ignored": "Synthetic diagnostic reply field",
    }
    monkeypatch.setenv("SEW_HARNESS_LIVE", "1")
    sidecar = graded_run / "brief/rejected-replies.jsonl"
    for flags in ([], ["--no-keep-rejected"]):
        writer, judge = stub_models(replies=[reply])
        monkeypatch.setattr(
            cli, "_topic_model_factories", lambda *_: (lambda: writer, lambda: judge)
        )
        assert cli.main(_brief_argv(graded_run, *flags)) == 0
        if flags:
            assert not sidecar.exists()
        else:
            assert [json.loads(line) for line in sidecar.read_text().splitlines()] == [
                {
                    "question_id": "garden-01",
                    "attempt": 1,
                    "reason": writer.seen[1]["check_failure"],
                    "repairs": [],
                    "reply": reply,
                }
            ]
            assert S_IMODE(sidecar.stat().st_mode) == 0o600
        for name in ("brief.json", "BRIEF.md", "brief.html"):
            rendered = sidecar.with_name(name).read_text()
            assert reply["ignored"] not in rendered and sidecar.name not in rendered


@pytest.mark.parametrize("failure", ["transport", "approval", "topic"])
def test_question_writer_retry_error_does_not_relog_prior_reply(
    graded_run, stub_models, failure
):
    from sew.judge_transport import JudgeTransportError

    reply = {**REPLY, "answer": [CLAIM, ANSWER[1]]}
    _, judge = stub_models()

    def writer(payload):
        if "previous_reply" not in payload:
            return reply
        assert payload["previous_reply"] == reply
        if failure == "topic":
            raise TopicError("fixture writer error")
        raise JudgeTransportError(
            "approval_requested" if failure == "approval" else "timed_out"
        )

    if failure == "topic":
        sidecar = graded_run / "brief/aborted-rejected-replies.jsonl"
        with pytest.raises(TopicError, match="fixture writer error"):
            _brief(graded_run, writer, judge)
    else:
        sidecar = graded_run / "brief/rejected-replies.jsonl"
        result = _brief(graded_run, writer, judge)
        assert len(result["questions"][0]["attempts"]) == 2
    entries = [json.loads(line) for line in sidecar.read_text().splitlines()]
    assert [(entry["attempt"], entry["reply"]) for entry in entries] == [(1, reply)]


def test_cli_attempts_carries_previous_reply(graded_run, stub_models, monkeypatch):
    first = {**REPLY, "answer": [CLAIM, ANSWER[1]]}
    second = {**REPLY, "answer": [ANSWER[0], NEGATIVE]}
    writer, judge = stub_models(replies=[first, second])
    monkeypatch.setenv("SEW_HARNESS_LIVE", "1")
    monkeypatch.setattr(
        cli, "_topic_model_factories", lambda *_: (lambda: writer, lambda: judge)
    )
    assert cli.main(_brief_argv(graded_run, "--attempts", "3")) == 0
    assert len(writer.seen) == 3
    for retry, previous in zip(writer.seen[1:], (first, second), strict=True):
        assert retry["previous_reply"] == previous
        assert "citation marker" in retry["check_failure"]
    assert (
        read_json(graded_run / "brief/brief.json")["questions"][0]["answer"] == ANSWER
    )


def test_cli_question_rerun_merges_and_rebuilds(graded_run, stub_models, monkeypatch):
    _add_visitor_evidence(graded_run)
    visitor_reply = {**REPLY, "answer": [f"{VISITOR_CLAIM} [c:garden-02-k1]"] * 2}
    original = _brief(graded_run, *stub_models(replies=[REPLY, visitor_reply]))
    directory = graded_run / "brief"
    before = (directory / "brief.json").read_bytes()
    changed = f"Some garden providers may file notices [c:{IDS[0]}]."
    writer, judge = stub_models(replies=[{**REPLY, "answer": [changed, ANSWER[1]]}])
    monkeypatch.setenv("SEW_HARNESS_LIVE", "1")
    monkeypatch.setattr(
        cli, "_topic_model_factories", lambda *_: (lambda: writer, lambda: judge)
    )
    assert cli.main(_brief_argv(graded_run, "--questions", "garden-01")) == 0
    assert [payload["question"] for payload in writer.seen] == [
        original["questions"][0]["question"]
    ]
    after = (directory / "brief.json").read_bytes()
    assert (
        before.split(b'\n      "id": "garden-02"', 1)[1].split(b"\n  ],", 1)[0]
        == (after.split(b'\n      "id": "garden-02"', 1)[1].split(b"\n  ],", 1)[0])
    )
    for name in ("BRIEF.md", "brief.html"):
        rendered = (directory / name).read_text()
        assert changed.split(" [c:")[0] in rendered and VISITOR_CLAIM in rendered
    merged = json.loads(after)
    calls = len(writer.seen) + len(judge.seen)
    assert merged["reruns"] == [
        {"questions": ["garden-01"], "model_calls": calls, "judge_model": "fake-2"}
    ]
    assert merged["model_calls"] == original["model_calls"] + calls


@pytest.mark.parametrize(
    ("setup", "qid", "message"),
    [
        ("missing", "garden-01", "requires an existing brief.json"),
        ("different", "garden-01", "different run"),
        ("valid", "unknown", "unknown question IDs"),
    ],
)
def test_question_rerun_preflight(graded_run, stub_models, setup, qid, message):
    if setup != "missing":
        prior = _brief(graded_run, *stub_models())
        if setup == "different":
            prior["run_id"] = "different-run"
            write_json(graded_run / "brief/brief.json", prior)

    def unexpected_factory():
        pytest.fail("model initialized during rerun preflight")

    with pytest.raises(TopicError, match=message):
        brief_topic_run(
            graded_run,
            extractor=unexpected_factory,
            judge=unexpected_factory,
            extractor_model="fake-1",
            judge_model="fake-2",
            questions=[qid],
        )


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


def test_question_writer_reports_approval_without_retry(graded_run, stub_models):
    from sew.judge_transport import JudgeTransportError

    _, judge = stub_models(judgments=[])
    calls = []

    def writer(payload):
        calls.append(payload)
        raise JudgeTransportError("approval_requested")

    result = _brief(graded_run, writer, judge)
    question = result["questions"][0]
    assert question["unanswered_reason"] == "approval_requested"
    assert question["attempts"] == [{"judgments": [], "reason": "approval_requested"}]
    assert len(calls) == 1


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


VISITOR_ID = "garden-02-k1"


@pytest.fixture
def practice_run(graded_run):
    grading = graded_run / "grading"
    manifest = read_json(graded_run / "manifest.json")
    manifest["topic"]["kind"] = "practice"
    write_json(graded_run / "manifest.json", manifest)
    _replace_official_claim(graded_run, f"{CLAIM} (Exa.search)")
    _add_visitor_evidence(graded_run)
    path = grading / "sources.json"
    inventory = read_json(path)
    inventory["sources"][OTHER]["tier"] = "vendor"
    inventory["sources"][VISITORS].update(
        domain="visitors.example", tier="practitioner"
    )
    write_json(path, inventory)
    for qid, kinds in (
        ("garden-01", {IDS[0]: "recommendation", IDS[1]: "case"}),
        ("garden-02", {VISITOR_ID: "case"}),
    ):
        write_json(
            grading / "claim-kinds" / f"{qid}.json",
            {"question_id": qid, "kinds": kinds},
        )
    write_json(grading / "stance/garden-01.json", {"pairs": []})
    return graded_run


def _item(text, *keys, action="do"):
    return {
        "action": action,
        "text": f"{text} " + "".join(f"[c:{key}]" for key in keys),
        "cites": list(keys),
    }


FILE = _item("Consider filing 12 notices where applicable.", IDS[0])
SHARE = _item("Avoid sharing the notices.", IDS[1], action="avoid")
COUNT = _item("Count visitors at the gate.", VISITOR_ID)
FILE_AND_SHARE = _item(
    "Consider filing 12 notices where applicable and avoid sharing them.", *IDS
)
FILE_AND_COUNT = _item(
    "Count visitors at the gate and consider filing 12 notices where applicable.",
    IDS[0],
    VISITOR_ID,
)


@pytest.fixture
def playbook_models(monkeypatch):
    def make(proposals=(), retries=(), labels=()):
        writes, judges = [], []
        retry_items, labels = iter(retries), iter(labels)

        def writer(payload):
            writes.append(copy.deepcopy(payload))
            if payload["instructions"] == WRITE:
                if set(payload["claims"]) == {VISITOR_ID}:
                    return {
                        **REPLY,
                        "answer": [f"{VISITOR_CLAIM} [c:{VISITOR_ID}]"] * 2,
                    }
                return REPLY
            assert payload["instructions"] == PLAYBOOK_WRITE
            assert_blind(payload, ["exa.search"])
            assert "99 notices" not in json.dumps(payload["claims"])
            return {
                "items": [next(retry_items)]
                if "check_failure" in payload
                else list(proposals)
            }

        def judge(payload):
            judges.append(copy.deepcopy(payload))
            assert_blind(payload, ["exa.search"])
            if payload["instructions"] == SUPPORT:
                return {"label": "supported", "reason": "Verified fixture."}
            assert "sentence must be an imperative" in payload["instructions"]
            return {"label": next(labels, "supported"), "reason": "Fixture judgment."}

        monkeypatch.setenv(cli.LIVE_ENV, "1")
        monkeypatch.setattr(
            cli, "_topic_model_factories", lambda *_: (lambda: writer, lambda: judge)
        )
        return writer, judge, writes, judges

    return make


def _brief_argv(run, *options):
    return [
        "topic",
        "brief",
        "--run",
        str(run),
        "--extractor-model",
        "fake-1",
        "--judge-model",
        "fake-2",
        *options,
    ]


def test_style_answers_preserves_existing_output(
    graded_run, playbook_models, tmp_path, capsys
):
    playbook_models()
    default, explicit = tmp_path / "default", tmp_path / "explicit"
    assert cli.main(_brief_argv(graded_run, "--out", str(default))) == 0
    default_stdout = capsys.readouterr().out
    assert (
        cli.main(_brief_argv(graded_run, "--out", str(explicit), "--style", "answers"))
        == 0
    )
    assert capsys.readouterr().out == default_stdout
    assert {p.name: p.read_bytes() for p in default.iterdir()} == {
        p.name: p.read_bytes() for p in explicit.iterdir()
    }


def test_reference_refuses_playbook_before_starting_models(
    graded_run, monkeypatch, capsys
):
    def fail(*_):
        pytest.fail("a reference run must not start models in playbook mode")

    monkeypatch.setenv(cli.LIVE_ENV, "1")
    monkeypatch.setattr(cli, "_topic_model_factories", fail)
    assert cli.main(_brief_argv(graded_run, "--style", "playbook")) == 2
    assert "--style playbook requires a kind: practice topic" in capsys.readouterr().err
    assert not (graded_run / "model-calls.json").exists()
    assert not (graded_run / "brief").exists()


def test_playbook_orders_cited_evidence_and_renders_outputs(
    practice_run, playbook_models, tmp_path
):
    baseline = tmp_path / "answers"
    playbook_models()
    assert cli.main(_brief_argv(practice_run, "--out", str(baseline))) == 0
    prior = read_json(practice_run / "model-calls.json")["calls"]
    _, _, writes, judges = playbook_models(
        proposals=[
            COUNT,
            SHARE,
            FILE,
            {**FILE_AND_SHARE, "strength": "thin"},
            FILE_AND_COUNT,
        ]
    )
    assert cli.main(_brief_argv(practice_run, "--style", "playbook")) == 0
    output = practice_run / "brief"
    assert {p.name for p in output.iterdir()} == {
        "brief.json",
        "BRIEF.md",
        "brief.html",
        "playbook.json",
        "PLAYBOOK.md",
        "playbook.html",
    }
    for path in baseline.iterdir():
        assert path.read_bytes() == (output / path.name).read_bytes()
    assert S_IMODE(output.stat().st_mode) == 0o700
    assert all(S_IMODE(path.stat().st_mode) == 0o600 for path in output.iterdir())
    assert read_json(output / "brief.json")["questions"][0]["strength"] == "supported"
    report = read_json(output / "playbook.json")
    schema = read_json(module_root() / "config/topic/playbook.schema.json")
    assert validate(report, schema) == []
    assert report["limits"] == PRACTICE_LIMITS
    assert report["run_id"] == practice_run.name
    assert (report["extractor_model"], report["judge_model"]) == ("fake-1", "fake-2")
    (cluster,) = report["clusters"]
    assert cluster["id"] == "garden" and cluster["dropped"] == []
    assert [item["text"] for item in cluster["items"]] == [
        item["text"] for item in (FILE_AND_COUNT, FILE_AND_SHARE, FILE, COUNT, SHARE)
    ]
    assert [item["strength"] for item in cluster["items"]] == [
        "settled",
        "supported",
        "supported",
        "thin",
        "vendor_only",
    ]
    oversized = {**report, "clusters": [{**cluster, "items": cluster["items"] * 2}]}
    assert validate(oversized, schema) == ["$.clusters[0].items: too many items"]
    assert cluster["items"][-1]["sources"] == [OTHER]
    assert cluster["items"][-1]["evidence_note"] == "1 case · 1 vendor domain"
    (proposal,) = (call for call in writes if call["instructions"] == PLAYBOOK_WRITE)
    assert set(proposal["claims"]) == {*IDS, VISITOR_ID}
    assert "Exa" not in json.dumps(proposal)
    assert set(proposal["allowed_links"]) == {URL, OTHER, VISITORS}
    assert len([call for call in judges if call["instructions"] != SUPPORT]) == 5
    assert report["model_calls"] == len(writes) + len(judges)
    assert (
        read_json(practice_run / "model-calls.json")["calls"]
        == prior + report["model_calls"]
    )
    markdown = (output / "PLAYBOOK.md").read_text()
    html = (output / "playbook.html").read_text()
    for text in (markdown, html):
        assert PRACTICE_LIMITS in text and "1 case · 1 vendor domain" in text
        assert text.index(
            "Vendor claims not confirmed by independent sources"
        ) < text.index("Avoid sharing the notices.")
        assert text.index("Avoid sharing the notices.") < text.index("Sources")
        assert all(text.count(url) == 1 for url in (URL, OTHER, VISITORS))
        assert "[c:" not in text
    assert '<meta name="viewport"' in html
    assert 'href="#source-' in html and 'id="source-' in html
    assert "<script" not in html and "overflow-wrap: anywhere" in html


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        (_item("File 99 notices.", IDS[0]), "a number is absent"),
        (_item("File notices.", "unverified"), "without a verified claim"),
        (_item("Use https://invented.example/steps.", IDS[0]), "URL"),
        (_item("File notices only when requested.", IDS[0]), "polarity"),
        (
            _item("Don't share the notices.", IDS[1], action="avoid"),
            "phrase avoid items",
        ),
        ({**SHARE, "action": "do"}, "label Avoid phrasing as avoid"),
        ({**FILE, "cites": [IDS[1]]}, "cites must match"),
    ],
)
def test_playbook_retries_deterministic_failures_without_judging(
    practice_run,
    playbook_models,
    bad,
    message,
):
    writer, judge, writes, judges = playbook_models(
        proposals=[bad, COUNT], retries=[bad]
    )
    _brief(practice_run, writer, judge, style="playbook")
    report = read_json(practice_run / "brief/playbook.json")
    (cluster,) = report["clusters"]
    assert [item["text"] for item in cluster["items"]] == [COUNT["text"]]
    (dropped,) = cluster["dropped"]
    assert dropped["item"] == dropped["retry"] == bad
    assert message in dropped["reason"] == dropped["initial_reason"]
    (retry,) = (call for call in writes if "check_failure" in call)
    assert (
        retry["previous_item"] == bad
        and retry["check_failure"] == dropped["initial_reason"]
    )
    assert [call["sentence"] for call in judges if call["instructions"] != SUPPORT] == [
        "Count visitors at the gate."
    ]


def test_playbook_judges_retry_and_reports_touching_conflicts(
    practice_run, playbook_models
):
    conflict = {
        "a": IDS[0],
        "b": IDS[1],
        "label": "conflict",
        "reason": "Procedures differ.",
    }
    write_json(practice_run / "grading/stance/garden-01.json", {"pairs": [conflict]})
    writer, judge, writes, judges = playbook_models(
        proposals=[FILE, SHARE, FILE],
        retries=[COUNT, COUNT],
        labels=["unsupported", "overstated", "contradicted", "supported", "supported"],
    )
    _brief(practice_run, writer, judge, style="playbook")
    output = practice_run / "brief"
    report = read_json(output / "playbook.json")
    (cluster,) = report["clusters"]
    assert [item["strength"] for item in cluster["items"]] == ["thin", "contested"]
    assert cluster["items"][0]["conflicts"] == []
    assert cluster["items"][1]["conflicts"] == [conflict]
    assert cluster["items"][1]["sources"] == [URL]
    (dropped,) = cluster["dropped"]
    assert (
        "unsupported" in dropped["initial_reason"] and "overstated" in dropped["reason"]
    )
    assert len([call for call in writes if "check_failure" in call]) == 2
    assert report["model_calls"] == len(writes) + len(judges)
    for name in ("PLAYBOOK.md", "playbook.html"):
        assert "Verified conflict" in (output / name).read_text()


def test_playbook_limit_stops_before_retry_judge_and_preserves_outputs(
    practice_run,
    playbook_models,
    capsys,
):
    playbook_models()
    assert cli.main(_brief_argv(practice_run)) == 0
    output = practice_run / "brief"
    previous = {p.name: p.read_bytes() for p in output.iterdir()}
    write_json(practice_run / "model-calls.json", {"calls": 10})
    _, _, writes, judges = playbook_models(
        proposals=[FILE], retries=[COUNT], labels=["unsupported"]
    )
    assert (
        cli.main(
            _brief_argv(practice_run, "--style", "playbook", "--max-model-calls", "22")
        )
        == 2
    )
    assert "22 used, limit 22" in capsys.readouterr().err
    assert writes[-1]["previous_item"] == FILE
    assert len([call for call in judges if call["instructions"] != SUPPORT]) == 1
    assert (
        read_json(practice_run / "model-calls.json")["calls"]
        == 10 + len(writes) + len(judges)
        == 22
    )
    assert {p.name: p.read_bytes() for p in output.iterdir()} == previous


@pytest.mark.parametrize("location", ["git", "file-symlink", "directory-symlink"])
def test_private_playbook_refuses_unsafe_outputs_before_calls(
    practice_run,
    playbook_models,
    tmp_path,
    capsys,
    location,
):
    _, _, writes, judges = playbook_models()
    output = tmp_path / "output"
    if location == "git":
        (tmp_path / "checkout/.git").mkdir(parents=True)
        output = tmp_path / "checkout/playbook"
        message = "inside the git work tree"
    elif location == "file-symlink":
        output.mkdir()
        (output / "playbook.json").symlink_to(tmp_path / "external.json")
        message = "must be a regular file"
    else:
        directory = tmp_path / "real-output"
        directory.mkdir()
        output.symlink_to(directory, target_is_directory=True)
        message = "outside symbolic links"
    assert (
        cli.main(_brief_argv(practice_run, "--style", "playbook", "--out", str(output)))
        == 2
    )
    assert message in capsys.readouterr().err
    assert writes == judges == []
    assert not (output / "BRIEF.md").exists()


@pytest.mark.parametrize("failure", ["transport", "oversized"])
def test_playbook_retries_a_failed_cluster_proposal(
    practice_run, playbook_models, failure
):
    from sew.judge_transport import JudgeTransportError

    writer, judge, _, _ = playbook_models()
    proposals = []

    def propose(payload):
        if payload["instructions"] != PLAYBOOK_WRITE:
            return writer(payload)
        proposals.append(payload)
        if "check_failure" in payload:
            assert "previous_item" not in payload
            return {"items": [COUNT]}
        if failure == "transport":
            raise JudgeTransportError("timed_out")
        return {"items": [COUNT] * 9}

    _brief(practice_run, propose, judge, style="playbook")
    (cluster,) = read_json(practice_run / "brief/playbook.json")["clusters"]
    assert len(proposals) == 2
    assert not cluster["dropped"]
    assert [item["text"] for item in cluster["items"]] == [COUNT["text"]]


@pytest.mark.parametrize(
    "measured_tier,expected", [("vendor", "supported"), ("research", "settled")]
)
def test_measurement_must_have_strong_cluster_sources(measured_tier, expected):
    from sew.topic.brief import _question_brief

    sources, clusters, kinds = {}, {}, {}
    for number, tier in enumerate(("practitioner", "practitioner", measured_tier)):
        domain = f"source{number}.example"
        url = f"https://{domain}/article"
        sources[url] = {"domain": domain, "tier": tier}
        key = f"garden-k{number}"
        clusters[key] = [{"url": url, "text": f"Fixture claim {number}."}]
        kinds[key] = "measured" if number == 2 else "opinion"
    result = _question_brief(
        {
            "id": "garden",
            "text": "How many notices?",
            "cluster": None,
            "generated": False,
        },
        clusters,
        [],
        sources,
        writer=lambda _: REPLY,
        checker=lambda *_, **__: ([], None),
        kinds=kinds,
    )
    assert result["strength"] == expected


def test_brief_boot_relaunch_respects_the_persisted_cap(graded_run, stub_models, monkeypatch):
    from sew import judge_transport
    from sew.judge_transport import HarnessJudgeTransport
    from sew.live_harness import ProcessOutcome

    _, judge = stub_models()
    writer = HarnessJudgeTransport("claude-code", contract="json", harness_auth="account")
    launches = []

    def spawn(*args, **kwargs):
        launches.append(args)
        return ProcessOutcome(boot_timed_out=True, exit_code=-9)

    monkeypatch.setattr(judge_transport, "spawn_and_capture", spawn)
    with pytest.raises(TopicError, match=r"1 used, limit 1"):
        _brief(graded_run, writer, judge, max_model_calls=1)
    assert len(launches) == 1
    assert read_json(graded_run / "model-calls.json")["calls"] == 1


@pytest.mark.parametrize("ending", ["a religious sect", "a fig", "5 PM EST"])
def test_ambiguous_abbreviation_can_end_a_sentence(ending):
    with pytest.raises(CitationError, match="one cited sentence"):
        split_cited_sentence(
            f"The record ends with {ending}. Members were exempt [c:one]."
        )


def test_repair_splits_after_unspaced_citation_and_joins_only_overflow():
    first = "The rule covers employees. [c:one]"
    second = "It also covers contractors [c:two]."
    assert repair_answer([first + second])[0] == [first, second]
    answer, repairs = repair_answer([" ".join([first, second, *([second] * 5)])])
    assert answer[:5] == [first, *([second] * 4)]
    assert (
        answer[5] == "It also covers contractors; It also covers contractors [c:two]."
    )
    assert repairs == ["join_answer_item", "split_answer_item"]


def test_brief_strips_advisory_edge_newlines(graded_run, stub_models):
    reply = {
        **REPLY,
        "gaps": ["When does filing open?\n", "When\ndoes filing open?"],
        "for_an_expert": ["\nWhich notices apply?\n"],
    }
    q = _brief(graded_run, *stub_models(replies=[reply]))["questions"][0]
    assert q["gaps"] == ["When does filing open?"]
    assert q["for_an_expert"] == ["Which notices apply?"]


@pytest.mark.parametrize("attempts", [True, 2.5])
def test_brief_rejects_noninteger_attempts_before_preflight(
    tmp_path, stub_models, attempts
):
    with pytest.raises(TopicError, match="--attempts"):
        _brief(tmp_path / "missing", *stub_models(), attempts=attempts)


def test_brief_displays_short_refusal_without_recovery():
    from sew.topic.brief import _question_brief

    bad = f"Some garden providers file 99 notices [c:{IDS[0]}]."
    next_bad = "Uncited statement."
    prompted = []

    def writer(payload):
        prompted.append(payload)
        return {**REPLY, "answer": [bad + " " + next_bad, ANSWER[1]]}

    result = _question_brief(
        {"id": "q", "text": "What applies?", "cluster": None, "generated": False},
        {
            IDS[0]: [{"text": CLAIM, "url": URL}],
            IDS[1]: [{"text": NEGATIVE, "url": URL}],
        },
        [],
        {URL: {"domain": "example.gov", "tier": "official", "capture_status": "ok"}},
        writer=writer,
        checker=lambda answer, claims, **options: check_answer(
            answer,
            claims,
            judge=lambda _: pytest.fail("invalid answer reached judge"),
            arms=[],
            **options,
        ),
    )
    assert (
        result["unanswered_reason"]
        == "Sentence 1: a number is absent from the cited claims"
    )
    assert prompted[1]["previous_reply"]["answer"] == [bad, next_bad, ANSWER[1]]
    assert "Sentence 2: end every sentence" in prompted[1]["check_failure"]


def test_brief_keeps_rejected_replies_when_model_budget_aborts(graded_run, stub_models):
    replay = {**REPLY, "answer": ["Uncited.", ANSWER[1]]}
    with pytest.raises(TopicError, match="--max-model-calls"):
        _brief(graded_run, *stub_models(replies=[replay]), max_model_calls=1)
    sidecar = graded_run / "brief" / "aborted-rejected-replies.jsonl"
    assert json.loads(sidecar.read_text())["reply"] == replay
    assert not (sidecar.parent / "brief.json").exists()


@pytest.mark.parametrize("stopped", [False, True])
def test_brief_keeps_rejected_replies_when_worker_class_aborts(graded_run, stub_models, stopped):
    from sew.worker_classes import WorkerClassHostFailure, WorkerClassStop

    failure = (
        WorkerClassStop("extractor", {"fixture": "usage limit"}, None)
        if stopped
        else WorkerClassHostFailure("fixture host unavailable")
    )
    replay = {**REPLY, "answer": ["Uncited.", ANSWER[1]]}

    def replies():
        yield replay
        raise failure

    with pytest.raises(type(failure)) as raised:
        _brief(graded_run, *stub_models(replies=replies()))
    assert raised.value is failure
    sidecar = graded_run / "brief" / "aborted-rejected-replies.jsonl"
    assert json.loads(sidecar.read_text())["reply"] == replay
    assert not (sidecar.parent / "brief.json").exists()


@pytest.mark.parametrize("rejected", [False, True])
def test_brief_keeps_prior_rejected_replies_when_rerun_aborts(graded_run, stub_models, rejected):
    replay = {**REPLY, "answer": ["Uncited.", ANSWER[1]]}
    _brief(graded_run, *stub_models(replies=[replay]))
    brief = graded_run / "brief" / "brief.json"
    sidecar = brief.with_name("rejected-replies.jsonl")
    prior_brief, prior_replies = brief.read_bytes(), sidecar.read_bytes()

    new_reply = {**REPLY, "answer": ["Another uncited answer.", ANSWER[1]]}
    used = read_json(graded_run / "model-calls.json")["calls"]
    with pytest.raises(TopicError, match="--max-model-calls"):
        _brief(
            graded_run,
            *stub_models(replies=[new_reply] if rejected else []),
            questions=["garden-01"],
            max_model_calls=used + int(rejected),
        )

    assert brief.read_bytes() == prior_brief
    assert sidecar.read_bytes() == prior_replies
    aborted = brief.with_name("aborted-rejected-replies.jsonl")
    if rejected:
        assert json.loads(aborted.read_text())["reply"] == new_reply
        _brief(graded_run, *stub_models())
    assert not aborted.exists()
