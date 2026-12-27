"""Report grading runs entirely on synthetic receipts and fixture models."""

import hashlib
import json
from collections import Counter
from itertools import combinations

import pytest

from sew.cli import main
from sew.insight import grade, rubric, rubric_reports, rubric_stats
from sew.insight.answers import VERSION as RENDER_VERSION
from sew.insight.catalog import InsightError, load_set_file
from sew.insight.run import RUN_VERSION, read_json, write_json
from sew.judge_transport import (
    ClaudeUsageLimit,
    CodexProviderChanged,
    CodexUsageLimit,
    HarnessJudgeTransport,
    JudgeTransportError,
)
from sew.live_harness import ProcessOutcome

SEARCH = "parallel.search"
INDEX = "tavily.search"
NATIVE = "grok-native.research"
URL = "https://records.example/codex/study?utm_source=synthetic"
FINAL = "https://records.example/codex/study"
REDIRECT = "https://relay.example/redirect/token"
DEAD = "https://outbound.example/click/token"
OTHER = "https://notes.example/index"
FORBIDDEN = (
    SEARCH,
    INDEX,
    NATIVE,
    "Parallel Web Systems",
    "Tavily",
    "Grok",
    "claude-code",
    "relay.example",
    "outbound.example",
    "tool trace inside",
)


@pytest.fixture
def bench(tmp_path):
    run_dir = tmp_path / "bench"
    set_file = tmp_path / "sample.json"
    write_json(
        set_file,
        {
            "set_id": "sample",
            "context_for_judges": "Evaluate sample records, including Claude Code material.",
            "questions": [
                {"id": "Q1", "text": "How did Codex use parallel tasks in trial Q1?"},
                {"id": "Q2", "text": "What did trial Q2 measure?"},
            ],
        },
    )
    profiles = {
        SEARCH: {"profile": {"kind": "results"}},
        INDEX: {"profile": {"kind": "results"}},
        NATIVE: {"profile": {"kind": "answer"}},
    }
    write_json(
        run_dir / "manifest.json",
        {
            "version": RUN_VERSION,
            "profiles": profiles,
            "questions": ["Q1", "Q2"],
            "set_id": "sample",
            "set_sha256": load_set_file(set_file).sha256,
        },
    )
    gdir = run_dir / "grading"
    write_json(
        gdir / "grading.json",
        {
            "version": grade.GRADE_VERSION,
            "verify_version": grade.VERIFY_VERSION,
            "cluster_version": grade.CLUSTER_VERSION,
            "extraction_version": grade.EXTRACT_V2,
            "answer_render_version": RENDER_VERSION,
            "seed": 52,
        },
    )
    verify = {}
    for qid in ("Q1", "Q2"):
        facts = [
            f"Trial {qid} recorded field {i}." for i in range(42 if qid == "Q1" else 2)
        ]
        # The first two setups found all facts. The last one found one additional overlap.
        all_claims = []
        for arm, source, texts in (
            (SEARCH, URL, facts),
            (INDEX, OTHER, facts),
            (NATIVE, REDIRECT, facts[-1:]),
        ):
            cell = {
                "version": RUN_VERSION,
                "arm_id": arm,
                "question_id": qid,
                "status": "ok",
            }
            if arm == NATIVE:
                cell["response"] = (
                    "# Grok\n<tool_calls>tool trace inside</tool_calls>\n"
                    f"The **controlled baseline** used ten trials [1]({REDIRECT}). "
                    f"The schedule changed [2]({DEAD}). Codex ran parallel tasks."
                )
            else:
                cell["items"] = [
                    {
                        "url": source,
                        "title": f"{arm}/{qid}",
                        "text": f"{arm} own item",
                        "page_text": f"{arm} own passage",
                        "irrelevant": "tool trace inside",
                    }
                ]
            write_json(run_dir / "cells" / qid / f"{arm}.json", cell)
            claims = [{"text": text, "url": source} for text in texts]
            write_json(
                gdir / "extract" / qid / f"{arm}.json",
                {
                    "arm_id": arm,
                    "question_id": qid,
                    "claims": claims,
                    "cell_sha": grade._sha(cell),
                },
            )
            all_claims.extend(
                {**claim, "arm_id": arm, "id": f"{arm}#{i}", "question_id": qid}
                for i, claim in enumerate(claims, 1)
            )
            verify.setdefault(source, {}).update(dict.fromkeys(texts, 1))
        all_claims.sort(key=lambda claim: claim["arm_id"])
        clusters = [
            {
                "id": f"{qid}-k{i:02d}",
                "members": [c["id"] for c in all_claims if c["text"] == text],
            }
            for i, text in enumerate(facts)
        ]
        write_json(
            gdir / "clusters" / f"{qid}.json",
            {
                "version": grade.CLUSTER_VERSION,
                "digest": grade._cluster_digest(all_claims),
                "clusters": clusters,
            },
        )
        by_cluster = {c["id"]: t for c, t in zip(clusters, facts, strict=True)}
        write_json(
            gdir / "judge" / f"{qid}.json",
            {
                "digest": grade.judge_digest(by_cluster, load_set_file(set_file)),
                "values": {cid: {"score": 3} for cid in by_cluster},
            },
        )
    for url, final, text in (
        (
            URL,
            FINAL,
            "The controlled baseline used ten trials. Codex ran parallel tasks.",
        ),
        (
            REDIRECT,
            FINAL,
            "The controlled baseline used ten trials. Grok relayed the measurement.",
        ),
        (OTHER, OTHER, "A summary that does not contain the claimed measurement."),
    ):
        key = hashlib.sha256(url.encode()).hexdigest()[:20]
        write_json(
            gdir / "pages" / f"{key}.json",
            {
                "url": url,
                "resolved_url": final,
                "text": text,
                "status": "captured",
            },
        )
        if url in verify:
            write_json(
                gdir / "verify" / f"{key}.json",
                {"url": url, "version": grade.VERIFY_VERSION, "verdicts": verify[url]},
            )
    return run_dir, set_file


def _assert_blind(payload):
    encoded = json.dumps(payload).casefold()
    assert all(term.casefold() not in encoded for term in FORBIDDEN)


class Writer:
    harness_id = "claude-code"
    model_id = "fixture-writer"

    def __init__(self):
        self.calls = []

    def __call__(self, payload):
        self.calls.append(payload)
        assert set(payload) == {
            "instructions",
            "items",
            "question",
            "response_contract",
        }
        [item] = payload["items"]
        arm, qid = item["title"].split("/")
        assert qid in payload["question"] and arm in (SEARCH, INDEX)
        assert item == {
            "n": 1,
            "url": URL if arm == SEARCH else OTHER,
            "title": f"{arm}/{qid}",
            "published": None,
            "text": f"{arm} own item",
            "page_text": f"{arm} own passage",
        }
        claim = "The baseline used ten trials [1]. The report describes one measurement period."
        return {
            "brief": claim
            if arm == SEARCH
            else claim + " A lengthy explanatory passage." * 15
        }


class Judge:
    model_id = "fixture-judge"

    def __init__(self, harness_id, *, position_bias=False):
        self.harness_id = harness_id
        self.calls = []
        self.position_bias = position_bias
        self.stop_on_pair = None

    def __call__(self, payload):
        _assert_blind(payload)
        contract = payload["response_contract"]
        if "dimensions" in contract and self.stop_on_pair == sum(
            "dimensions" in p["response_contract"] for p in self.calls
        ):
            raise ClaudeUsageLimit("fixture reset")
        self.calls.append(payload)
        if "present" in contract:
            assert all("text" in source for source in payload["sources"])
            return {
                "present": {
                    label: int(i % 2 == 0)
                    for i, label in enumerate(contract["present"])
                }
            }
        if "supported" in contract:
            return {
                "supported": {
                    label: int("ten trials" in payload["page"])
                    for label in contract["supported"]
                }
            }
        if "claims" in contract:
            brief = payload["report"]["brief"]
            claim = (
                "The controlled baseline used ten trials [1]."
                if "controlled" in brief
                else "The baseline used ten trials [1]."
            )
            rows = [
                {
                    "text": "The baseline used ten trials.",
                    "quote": claim,
                    "sources": ["1"],
                }
            ]
            if "[2]" in brief:
                rows.append(
                    {
                        "text": "The schedule changed.",
                        "quote": "The schedule changed [2].",
                        "sources": [2],
                    }
                )
            return {"claims": rows}
        reports = payload["reports"]
        a, b = [
            "controlled baseline" in reports[label]["brief"] for label in ("A", "B")
        ]
        pref = "A" if self.position_bias or a > b else "B" if b > a else "tie"
        return {
            "dimensions": {
                d: {"preference": pref, "reason": "I compared the reports."}
                for d in rubric_stats.DIMENSIONS
            }
        }


@pytest.mark.parametrize(
    ("primary", "agreement"), [("claude-code", "codex"), ("codex", "claude-code")]
)
def test_dry_run_prints_schedule_without_calling_models_or_writing(
    bench, monkeypatch, capsys, primary, agreement
):
    run, set_file = bench
    monkeypatch.setenv("SEW_CODEX_BROKER_PROVIDER", "codex-corp")
    monkeypatch.setenv("SEW_CLAUDE_TOKEN_POOL", "ambient-pool")
    monkeypatch.setattr(
        "sew.broker_auth.auth_source",
        lambda *a, **kw: pytest.fail("unexpected auth resolution"),
    )
    monkeypatch.setattr(
        "sew.cli.HarnessJudgeTransport",
        lambda *a, **kw: pytest.fail("unexpected live model"),
    )
    code = main(
        [
            "insight",
            "rubric",
            "--run",
            str(run),
            "--set-file",
            str(set_file),
            "--questions",
            "Q2",
            "--judge-harness",
            primary,
            "--harness-auth",
            "account",
            "--dry-run",
        ]
    )
    assert code == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["models"]["primary"]["harness"] == primary
    assert plan["models"]["agreement"]["harness"] == agreement
    assert plan["counts"] == {
        "writer_calls": 2,
        "fact_check_calls": 6,
        "pairwise_judge_calls": 12,
        "claim_inventory_calls": 3,
        "page_verification_calls": None,
    }
    assert {tuple(pair["arms"]) for pair in plan["pairwise_jobs"]} == set(
        combinations(sorted([SEARCH, INDEX, NATIVE]), 2)
    )
    assert all(
        pair["orders"][0] == pair["orders"][1][::-1] for pair in plan["pairwise_jobs"]
    )
    assert not (run / "report-rubric").exists()


def test_rubric_resumes_with_unknown_codex_provider(bench, monkeypatch):
    run, set_file = bench
    monkeypatch.setattr("sew.broker_auth.auth_source", lambda requested: requested)
    writer, primary, agreement = Writer(), Judge("claude-code"), Judge("codex")
    agreement.harness_auth = "broker"
    options = dict(
        set_file=set_file,
        writer=writer,
        primary=primary,
        agreement=agreement,
        questions=["Q2"],
    )
    first = rubric.grade_reports(run, **options)
    agreement.codex_broker_provider = "codex"
    for model in (writer, primary, agreement):
        model.calls.clear()
    resumed = rubric.grade_reports(run, **options)
    assert resumed["plan_id"] == first["plan_id"]
    assert resumed["models"]["agreement"]["broker_provider"] == "codex"
    assert not any(model.calls for model in (writer, primary, agreement))
    agreement.codex_broker_provider = "codex-corp"
    with pytest.raises(InsightError, match="grading model/auth identity changed"):
        rubric.grade_reports(run, **options)


def test_rubric_resumes_completed_calls_after_codex_provider_drift(bench, monkeypatch):
    run, set_file = bench
    monkeypatch.setattr("sew.broker_auth.auth_source", lambda requested: requested)

    class DriftingJudge(Judge):
        harness_auth = "broker"
        codex_broker_provider = "codex"
        drift = True
        attempts = 1
        usage = {"input": 8, "output": 3}

        def __call__(self, payload):
            if self.drift and self.calls:
                raise CodexProviderChanged()
            return super().__call__(payload)

    agreement = DriftingJudge("codex")
    options = dict(
        set_file=set_file,
        writer=Writer(),
        primary=Judge("claude-code"),
        agreement=agreement,
        questions=["Q2"],
    )
    with pytest.raises(
        InsightError,
        match="Rubric paused for the agreement role.*Repeat the same rubric command",
    ):
        rubric.grade_reports(run, **options)
    root = run / "report-rubric" / rubric.VERSION
    [plan] = root.glob("*/schedule.json")
    [completed] = agreement.calls
    meter = read_json(plan)["rubric_cost"]["by_role"]["agreement"]
    assert meter["calls"] == meter["usage_records"] == 1
    assert meter["tokens"]["input"] == 8
    agreement.drift = False
    result = rubric.grade_reports(run, **options)
    assert result["plan_id"] == plan.parent.name
    assert len(agreement.calls) > 1
    assert agreement.calls.count(completed) == 1


def test_report_metrics_blinding_strict_credit_and_human_calibration(bench, capsys):
    run, set_file = bench
    original = {p: p.read_bytes() for p in (run / "grading").rglob("*.json")}
    writer, primary, secondary = (
        Writer(),
        Judge("claude-code"),
        Judge("codex", position_bias=True),
    )
    options = dict(
        set_file=set_file, writer=writer, primary=primary, agreement=secondary
    )
    result = rubric.grade_reports(run, **options, calibration_export=4)
    out = run / "report-rubric" / rubric.VERSION / result["plan_id"]
    assert result["claim_inventory_repairs"] == {"inventories": 0, "max_turns": 0}
    assert "Claim inventory repair" not in (out / "REPORT.md").read_text()
    assert {p: p.read_bytes() for p in (run / "grading").rglob("*.json")} == original
    assert len(writer.calls) == 4
    assert result["models"]["writer"]["model"] == "fixture-writer"
    assert result["writer_prompt_sha256"] == rubric.WRITER_PROMPT_SHA256
    assert result["coverage_pool"]["Q1"] == {"qualified": 42, "dropped": 2, "kept": 40}
    first = read_json(out / "key-facts.json")["questions"]["Q1"]["facts"][0]
    assert first["cluster_id"] == "Q1-k41" and (out / first["snapshot"]).is_file()
    assert result["coverage"]["primary"][NATIVE]["mean"] == 0.5
    assert result["faithfulness"]["primary"][NATIVE]["mean"] == 0.5
    assert result["faithfulness"]["primary"][INDEX]["mean"] == 0
    assert result["faithfulness"]["primary"][SEARCH]["mean"] == 1
    assert result["faithfulness"]["primary"][NATIVE]["unavailable_cited_pages"] == 2
    assert result["binary_agreement"]["faithfulness"]["exact_agreement"] == 1
    assert result["binary_agreement"]["faithfulness"]["label_pairs"] == 6
    counts = read_json(out / "schedule.json")["counts"]
    assert counts["page_verification_calls"] == 12
    pair_payloads = [p for p in primary.calls if "dimensions" in p["response_contract"]]
    assert len(pair_payloads) == 12
    for p in pair_payloads:
        if "Q1" in p["question"]:
            assert p["question"] == "How did Codex use parallel tasks in trial Q1?"
            assert any(
                {"n": 1, "url": FINAL} in report["sources"]
                for report in p["reports"].values()
            )
        else:
            assert "codex" not in json.dumps(p).casefold()
        assert (
            p["context"] == "Evaluate sample records, including Claude Code material."
        )
        for report in p["reports"].values():
            if "controlled baseline" in report["brief"]:
                expected = (
                    "Codex ran parallel tasks"
                    if "Q1" in p["question"]
                    else "[harness] ran parallel tasks"
                )
                assert expected in report["brief"]
    cover_payloads = [p for p in primary.calls if "present" in p["response_contract"]]
    assert any(
        "Codex ran parallel tasks" in source["text"] and source["url"] == FINAL
        for p in cover_payloads
        for source in p["sources"]
    )
    assert all("utm_" not in json.dumps(p) for p in pair_payloads)
    for forward, reverse in zip(pair_payloads[::2], pair_payloads[1::2], strict=True):
        assert forward["reports"]["A"] == reverse["reports"]["B"]
        assert forward["reports"]["B"] == reverse["reports"]["A"]
    verdicts = read_json(out / "verdicts.json")
    by_arm = {
        row["arm"]: row["judges"]["primary"]["faithfulness"]
        for row in verdicts["reports"]
    }
    assert by_arm[NATIVE]["claims"][1]["supported"] is None
    assert by_arm[NATIVE]["claims"][1]["page_labels"] == {"2": None}
    assert by_arm[INDEX]["claims"][0]["supported"] is False
    assert all(
        set(p["judges"]["agreement"]["preference"].values()) == {"tie"}
        for p in verdicts["pairs"]
    )
    for d in rubric_stats.DIMENSIONS:
        all_pairs = result["pairwise"]["all"][d]
        assert all_pairs["agreement"]["label_pairs"] == 6
        assert all_pairs["agreement"]["exact_agreement"] == pytest.approx(1 / 3)
        assert all_pairs["judges"]["primary"]["setups"][NATIVE]["log_strength"] > 0
        assert all_pairs["judges"]["primary"]["setups"][NATIVE]["ci95"] is not None
        assert all_pairs["judges"]["agreement"]["setups"][NATIVE]["log_strength"] == 0
        matched = result["pairwise"]["length_matched"][d]
        assert matched["pairs"] == 2
        assert matched["judges"]["primary"]["setups"][INDEX]["log_strength"] is None

    cal = out / "calibration"
    exported, sheet, key = [
        read_json(cal / f"{name}.json") for name in ("pairs", "labels", "key")
    ]
    assert len(exported["pairs"]) == 4
    for pair in exported["pairs"]:
        _assert_blind(pair)
        assert set(pair["anchors"]) == set(rubric_stats.DIMENSIONS)
        pair_key = key["pairs"][pair["id"]]
        labels = sheet["labels"][pair["id"]]
        assert all(value is None for value in labels.values())
        prefs = verdicts["pairs"][pair_key["pair_index"]]["judges"]["primary"][
            "preference"
        ]
        labels.update(
            {
                d: {"A": "B", "B": "A", "tie": "tie"}[p] if pair_key["swapped"] else p
                for d, p in prefs.items()
            }
        )
    write_json(cal / "labels.json", sheet)
    assert (
        main(
            [
                "insight",
                "rubric",
                "--run",
                str(run),
                "--calibration-import",
                str(cal / "labels.json"),
            ]
        )
        == 0
    )
    calibrated = json.loads(capsys.readouterr().out)
    assert all(
        row["exact_agreement"] == 1
        for row in calibrated["human_agreement"]["judges"]["primary"].values()
    )
    assert "Human calibration" in (out / "REPORT.md").read_text()
    assert rubric.grade_reports(run, **options, calibration_export=4) == calibrated
    assert read_json(cal / "labels.json") == sheet
    calibration_bundle = {p: p.read_bytes() for p in cal.iterdir()}
    with pytest.raises(InsightError, match="would replace completed labels"):
        rubric.grade_reports(run, **options, calibration_export=3)
    assert calibration_bundle == {p: p.read_bytes() for p in cal.iterdir()}
    full_bundle = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}
    subset = rubric.grade_reports(run, **options, questions=["Q2"])
    assert subset["plan_id"] != result["plan_id"]
    assert (out.parent / subset["plan_id"] / "summary.json").is_file()
    assert full_bundle == {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}


def test_usage_stop_resumes_completed_orders_and_calls(bench, monkeypatch):
    run, set_file = bench
    monkeypatch.setattr("sew.broker_auth.auth_source", lambda requested: requested)
    writer, primary, secondary = Writer(), Judge("claude-code"), Judge("codex")
    primary.harness_auth = "broker"
    primary.claude_broker_provider = "fixture-quota-a"
    primary.stop_on_pair = 1
    options = dict(
        set_file=set_file,
        writer=writer,
        primary=primary,
        agreement=secondary,
        questions=["Q2"],
    )
    with pytest.raises(grade.GradeUsageLimit, match="fixture reset"):
        rubric.grade_reports(run, **options)
    out = run / "report-rubric" / rubric.VERSION
    [initial_plan] = out.glob("*/schedule.json")
    before = {
        role: Counter(rubric.sha(p) for p in model.calls)
        for role, model in zip(
            ("writer", "primary", "agreement"),
            (writer, primary, secondary),
            strict=True,
        )
    }
    assert (
        len(writer.calls) == 2
        and len([p for p in primary.calls if "dimensions" in p["response_contract"]])
        == 1
    )
    primary.stop_on_pair = None
    primary.claude_broker_provider = "fixture-quota-b"
    result = rubric.grade_reports(run, **options)
    assert result["plan_id"] == initial_plan.parent.name
    assert result["models"]["primary"]["broker_provider"] == "fixture-quota-b"
    assert {
        receipt["model"]["broker_provider"]
        for p in (out / "calls").glob("*.json")
        if (receipt := read_json(p))["role"] == "primary"
    } == {"fixture-quota-a", "fixture-quota-b"}
    models = {"writer": writer, "primary": primary, "agreement": secondary}
    for role, model in models.items():
        counts = Counter(rubric.sha(p) for p in model.calls)
        assert all(counts[digest] == count for digest, count in before[role].items())
    before_rerun = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}
    call_counts = [len(model.calls) for model in models.values()]
    rubric.grade_reports(run, **options)
    assert call_counts == [len(model.calls) for model in models.values()]
    assert {p: data for p, data in before_rerun.items() if p != initial_plan} == {
        p: p.read_bytes() for p in out.rglob("*") if p.is_file() and p != initial_plan
    }
    assert read_json(initial_plan)["skipped_model_roles"][-1]["roles"] == [
        "agreement",
        "judge",
        "writer",
    ]


class InventoryJudge(Judge):
    def __init__(self, replies):
        super().__init__("claude-code")
        self.replies = iter(replies)
        self.inventories = []

    def __call__(self, payload):
        default = super().__call__(payload)
        if "claims" not in payload["response_contract"]:
            return default
        self.inventories.append(payload)
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return default if reply is None else reply


@pytest.mark.parametrize("cache", ["metered", "receipt-only", "legacy"])
def test_legacy_unmetered_only_marks_reused_replies_without_receipts(bench, cache, monkeypatch):
    from sew.insight import rubric_units

    run, set_file = bench
    models = {
        "writer": Writer(),
        "primary": Judge("claude-code"),
        "agreement": Judge("codex"),
    }
    options = {"set_file": set_file, "questions": ["Q2"], **models}
    source = rubric.grade_reports(run, **options)
    output = run / "report-rubric" / rubric.VERSION
    source_path = output / source["plan_id"] / "schedule.json"
    old_schedule = read_json(source_path)
    call_paths = list((output / "calls").glob("*.json"))
    assert call_paths and all(read_json(path)["metered"] for path in call_paths)
    if cache != "metered":
        for path in call_paths:
            reply = read_json(path)
            del reply["metered"]
            write_json(path, reply)
    if cache == "legacy":
        del old_schedule["rubric_cost"], old_schedule["units"]
        write_json(source_path, old_schedule)
    # Unrelated unmetered replies in the shared directory cannot taint a plan.
    write_json(output / "calls" / "unrelated.json", {"reply": {}})
    calls = {role: len(model.calls) for role, model in models.items()}

    sibling_reads = []

    def count_reads(path):
        if path == source_path:
            sibling_reads.append(path)
        return read_json(path)

    monkeypatch.setattr(rubric_units, "read_json", count_reads)
    subset = rubric.grade_reports(run, arms=[NATIVE], **options)

    assert len(sibling_reads) == (0 if cache == "metered" else 1)
    assert subset["plan_id"] != source["plan_id"]
    subset_schedule = read_json(output / subset["plan_id"] / "schedule.json")
    assert subset_schedule["rubric_cost"]["legacy_unmetered"] is (cache == "legacy")
    assert subset_schedule["units"] == {}
    assert {role: len(model.calls) for role, model in models.items()} == calls


@pytest.fixture
def inventory_run(bench):
    run, set_file = bench

    def invoke(primary, *, agreement=None):
        return rubric.grade_reports(
            run,
            set_file=set_file,
            writer=Writer(),
            primary=primary,
            agreement=agreement or Judge("codex"),
            questions=["Q2"],
            arms=[NATIVE],
        )

    return run / "report-rubric" / rubric.VERSION, invoke


@pytest.mark.parametrize(
    ("quote", "reason"),
    [
        (
            "The controlled baseline used 10 trials [1].",
            "quote not found verbatim in the report",
        ),
        (
            "The controlled baseline used ten trials [1]&#46;",
            "quote not found verbatim in the report",
        ),
        (
            "The controlled baseline used ten trials",
            "quote lacks marker [1] for a cited source",
        ),
    ],
)
def test_claim_inventory_repairs_and_reuses_original_checkpoint(
    inventory_run, quote, reason
):
    root, invoke = inventory_run
    rejected = {
        "claims": [
            {"text": "The baseline used ten trials.", "quote": quote, "sources": [1]},
            {
                "text": f"{NATIVE} reported a schedule change.",
                "quote": "The schedule changed [2].",
                "sources": ["2"],
            },
            {
                "text": "The schedule changed.",
                "quote": "The schedule changed [2].",
                "sources": [],
            },
        ]
    }
    judge = InventoryJudge([rejected, rejected, None])
    result = invoke(judge)
    initial, retry, repair = judge.inventories
    assert retry == initial
    assert hashlib.sha256(json.dumps(initial).encode()).hexdigest() == (
        "35e5a0ceb9d4ce5b5767eba4e1b8eba672e8e948f121d20ab1c75826462c9b18"
    )
    assert repair == {
        **initial,
        "repair": {
            "claims": [
                {
                    "index": 0,
                    "text": "The baseline used ten trials.",
                    "quote": quote,
                    "sources": [1],
                    "reason": reason,
                },
                {
                    "index": 1,
                    "text": "[vendor 1] reported a schedule change.",
                    "quote": "The schedule changed [2].",
                    "sources": [2],
                },
                {
                    "index": 2,
                    "text": "The schedule changed.",
                    "quote": "The schedule changed [2].",
                    "sources": [],
                    "reason": "no citations",
                },
            ],
            "instructions": rubric.CLAIM_REPAIR_INSTRUCTION,
        },
    }
    assert all(
        "repair" not in payload
        for payload in judge.calls
        if "claims" not in payload["response_contract"]
    )
    pins = {"harness": judge.harness_id, "model": judge.model_id}
    identity = rubric.sha(
        [rubric.VERSION, "primary", pins, "claim_inventory", ("Q2", NATIVE), initial]
    )
    checkpoints = {
        path.stem: saved
        for path in (root / "calls").glob("*.json")
        if (saved := read_json(path))["stage"] == "claim_inventory"
    }
    assert set(checkpoints) == {
        "8b249c971de84ebbcc185ed85d43ece5b6452f3e267fca0112b6f87bcd3862d5"
    }
    saved = checkpoints[identity]
    assert saved["input_sha256"] == identity
    assert saved["repair_turns"] == 1
    assert len(rubric_reports.cited_claims(saved["reply"], initial["report"])) == 2
    out = root / result["plan_id"]
    [report] = read_json(out / "verdicts.json")["reports"]
    assert report["repair_turns"] == 1
    assert result["claim_inventory_repairs"] == {"inventories": 1, "max_turns": 1}
    method = (out / "REPORT.md").read_text()
    assert "Claim inventory repair was needed for 1 report." in method
    assert "The maximum number of repair turns was 1." in method
    result_with_two_repairs = {
        **result,
        "claim_inventory_repairs": {"inventories": 2, "max_turns": 3},
    }
    assert (
        "Claim inventory repair was needed for 2 reports. "
        "The maximum number of repair turns was 3."
    ) in rubric._render(result_with_two_repairs)

    resumed = InventoryJudge([])
    assert invoke(resumed) == result
    assert resumed.calls == []


def test_claim_inventory_redaction_preserves_unrelated_entities():
    blind = rubric_reports.Blinding({"parallel.search": {}}, (), {}).for_question(
        "", ""
    )
    assert (
        blind.text("Parallel Web found ten trials [1]&#46;", preserve_entities=True)
        == "[vendor 1] found ten trials [1]&#46;"
    )
    assert (
        blind.text("P&#97;rallel Web found ten trials [1]&#46;", preserve_entities=True)
        == "[vendor 1] found ten trials [1]."
    )


def test_claim_inventory_collects_failures_and_keeps_claim_indices():
    report = {"brief": "“It’s done”—confirmed [1].", "sources": [{"n": 1}, {"n": 2}]}
    valid = {"text": "It is done.", "quote": report["brief"], "sources": [1]}
    rows = [
        valid,
        {**valid, "quote": '"It\'s done"—confirmed [1].'},
        {**valid, "sources": [1, "2"]},
        {**valid, "sources": []},
        {**valid, "quote": " "},
    ]
    with pytest.raises(InsightError, match="^each cited claim needs") as failed:
        rubric_reports.cited_claims({"claims": rows}, report)
    assert [
        (claim["index"], claim.get("reason")) for claim in failed.value.inventory
    ] == [
        (0, None),
        (1, "quote not found verbatim in the report"),
        (2, "quote lacks marker [2] for a cited source"),
        (3, "no citations"),
        (4, "empty claim or quote"),
    ]


@pytest.mark.parametrize(
    "unusable",
    [
        {},
        {"claims": None},
        JudgeTransportError("response_not_json", retryable_reply=True),
        JudgeTransportError("timed_out"),
    ],
    ids=["missing-claims", "invalid-claims", "invalid-json", "timeout"],
)
def test_claim_inventory_retries_unusable_repair_reply(inventory_run, unusable):
    _, invoke = inventory_run
    rejected = {"claims": [{"text": "A claim.", "quote": "", "sources": [1]}]}
    judge = InventoryJudge([rejected, rejected, unusable, unusable, None])
    result = invoke(judge)
    initial, retry, *repairs = judge.inventories
    assert initial == retry
    assert len(repairs) == 3
    assert repairs[0] == repairs[1] == repairs[2]
    assert "repair" in repairs[0]
    assert result["claim_inventory_repairs"] == {"inventories": 1, "max_turns": 3}


def test_claim_inventory_counts_malformed_harness_replies(inventory_run):
    _, invoke = inventory_run
    rejected = {"claims": [{"text": "A claim.", "quote": "", "sources": [1]}]}
    fixture = InventoryJudge(
        [
            rejected,
            JudgeTransportError("response_not_json"),
            JudgeTransportError("response_not_json"),
            JudgeTransportError("response_not_object"),
            None,
        ]
    )

    class Transport(HarnessJudgeTransport):
        def _call_once(self, payload, **options):
            self.last_error = None
            self.usage = {"total_billable": 1}
            try:
                return fixture(payload)
            except JudgeTransportError as exc:
                self._fail(str(exc))

    result = invoke(
        Transport(
            "claude-code", fixture.model_id, contract="json", harness_auth="account"
        )
    )
    initial, retry, *repairs = fixture.inventories
    assert initial == retry
    assert len(repairs) == 3
    assert repairs[0] == repairs[1] == repairs[2]
    assert result["claim_inventory_repairs"] == {"inventories": 1, "max_turns": 3}


@pytest.mark.parametrize(
    ("reason", "failed_usage"),
    [
        ("timed_out", None),
        ("process_failed", {"input": 7, "output": 2}),
        ("response_not_json", {"input": 7, "output": 2}),
    ],
)
def test_claim_inventory_meters_transport_failure(inventory_run, reason, failed_usage):
    output, invoke = inventory_run
    fixture = InventoryJudge([None])

    class Transport(HarnessJudgeTransport):
        failed = False

        def _call_once(self, payload, **options):
            self._launched_attempts = 1
            self.last_error = None
            if "claims" in payload["response_contract"] and not self.failed:
                self.failed = True
                self.usage = failed_usage
                self._fail(reason)
            self.usage = {"input": 11, "output": 3}
            return fixture(payload)

    invoke(
        Transport(
            "claude-code", fixture.model_id, contract="json", harness_auth="account"
        )
    )
    [schedule] = output.glob("*/schedule.json")
    [inventory] = [
        unit
        for unit in read_json(schedule)["units"].values()
        if unit["stage"] == "claim_inventory"
    ]
    assert len(inventory["usage"]) + inventory["unmeasured_calls"] == 2
    assert inventory["unmeasured_calls"] == (1 if failed_usage is None else 0)
    assert [row["tokens_in"] for row in inventory["usage"]] == (
        [11] if failed_usage is None else [7, 11]
    )


@pytest.mark.parametrize(
    ("outcome", "error", "tokens", "unmeasured"),
    [
        pytest.param(
            ProcessOutcome(exit_code=-9, budget_killed=True),
            "budget_killed",
            [],
            1,
            id="budget-kill",
        ),
        pytest.param(
            ProcessOutcome(
                exit_code=0,
                events=[
                    {
                        "event": {
                            "type": "turn.completed",
                            "usage": {
                                "input_tokens": 7,
                                "output_tokens": 2,
                            },
                        }
                    }
                ],
            ),
            None,
            [(7, 2), (11, 3)],
            0,
            id="empty-codex-message",
        ),
        pytest.param(
            ProcessOutcome(exit_code=1, stderr_tail="usage_limit_reached"),
            "Codex usage limit reached",
            [],
            None,
            id="quota-refusal",
        ),
        pytest.param(
            ProcessOutcome(exit_code=1, stderr_tail="not logged in"),
            "sign-in failed",
            [],
            None,
            id="sign-in-refusal",
        ),
    ],
)
def test_inventory_meters_launched_codex_failures(
    inventory_run, monkeypatch, outcome, error, tokens, unmeasured
):
    output, invoke = inventory_run
    fixture = InventoryJudge([None])
    refused = False

    def spawn(_argv, *, prompt, **_options):
        nonlocal refused
        payload = json.loads(prompt.rsplit("\n", 1)[1])
        if "claims" in payload["response_contract"] and not refused:
            refused = True
            return outcome
        return ProcessOutcome(
            exit_code=0,
            events=[
                {
                    "event": {
                        "type": "turn.completed",
                        "usage": {
                            "input_tokens": 11,
                            "output_tokens": 3,
                        },
                    }
                },
                {
                    "event": {
                        "type": "item.completed",
                        "item": {
                            "type": "agent_message",
                            "text": json.dumps(fixture(payload)),
                        },
                    }
                },
            ],
        )

    monkeypatch.setattr("sew.judge_transport.spawn_and_capture", spawn)
    monkeypatch.setattr("sew.judge_transport.resolve_binary", lambda *_: "fixture")
    monkeypatch.setattr("sew.judge_transport.load_gate.wait", lambda: 0)
    primary = HarnessJudgeTransport(
        "codex", "gpt-5.4", contract="json", harness_auth="account", environment={}
    )
    agreement = Judge("claude-code")
    if error:
        with pytest.raises(InsightError, match=error):
            invoke(primary, agreement=agreement)
    else:
        invoke(primary, agreement=agreement)
    [path] = output.glob("*/schedule.json")
    receipts = [
        unit
        for unit in read_json(path)["units"].values()
        if unit["stage"] == "claim_inventory"
    ]
    assert refused
    if unmeasured is None:
        assert receipts == []
    else:
        [receipt] = receipts
        assert receipt["unmeasured_calls"] == unmeasured
        assert [
            (row["tokens_in"], row["tokens_out"]) for row in receipt["usage"]
        ] == tokens


@pytest.mark.parametrize(
    ("reason", "failed_usage"),
    [("timed_out", None), ("process_failed", {"input": 7, "output": 2})],
)
def test_coverage_meters_internal_retry_separately(inventory_run, reason, failed_usage):
    output, invoke = inventory_run
    fixture = InventoryJudge([None])

    class Transport(HarnessJudgeTransport):
        coverage_attempts = 0

        def _call_once(self, payload, **options):
            self._launched_attempts = 1
            self.last_error = None
            if "present" in payload["response_contract"]:
                self.coverage_attempts += 1
                if self.coverage_attempts == 1:
                    self.usage = {"input": 5, "output": 1, "total_billable": 6}
                    self._fail("response_not_json")
                if self.coverage_attempts == 2:
                    assert "max_total_tokens" in options
                    self.usage = failed_usage
                    self._fail(reason)
            self.usage = {"input": 11, "output": 3}
            return fixture(payload)

    invoke(
        Transport(
            "claude-code", "claude-sonnet-5-5", contract="json", harness_auth="account"
        )
    )
    [schedule_path] = output.glob("*/schedule.json")
    schedule = read_json(schedule_path)
    [retried] = [
        unit
        for unit in schedule["units"].values()
        if unit["stage"] == "coverage" and unit["role"] == "judge"
    ]
    expected = [(5, 1)]
    if failed_usage is not None:
        expected.append((7, 2))
    expected.append((11, 3))
    assert [
        (row["tokens_in"], row["tokens_out"]) for row in retried["usage"]
    ] == expected
    assert retried["unmeasured_calls"] == (1 if failed_usage is None else 0)
    meter = schedule["rubric_cost"]["by_role"]["judge"]
    other_rows = [
        row
        for unit in schedule["units"].values()
        if unit is not retried and unit["role"] == "judge"
        for row in unit["usage"]
    ]
    assert meter["usage_records"] == len(other_rows) + len(expected)
    assert meter["calls"] == len(other_rows) + 3
    assert meter["unpriced_calls"] == retried["unmeasured_calls"]
    assert meter["known_usd"] > 0
    assert meter["tokens"] == {
        "input": sum(row["tokens_in"] for row in other_rows)
        + sum(tokens_in for tokens_in, _ in expected),
        "output": sum(row["tokens_out"] for row in other_rows)
        + sum(tokens_out for _, tokens_out in expected),
        "cached_input": 0,
        "reasoning": 0,
    }


def test_claim_inventory_repairs_after_missing_ordinary_claims(inventory_run):
    _, invoke = inventory_run
    rejected = {"claims": [{"text": "A claim.", "quote": "", "sources": [1]}]}
    judge = InventoryJudge([rejected, {}, None])
    assert invoke(judge)["claim_inventory_repairs"] == {
        "inventories": 1,
        "max_turns": 1,
    }
    assert (
        judge.inventories[-1]["repair"]["claims"][0]["reason"] == "empty claim or quote"
    )


def test_claim_inventory_exhausts_repairs_with_job_context(inventory_run):
    root, invoke = inventory_run
    replies = [
        {"claims": [{"text": f"Claim {i}.", "quote": "", "sources": [1]}]}
        for i in range(5)
    ]
    judge = InventoryJudge(replies)
    with pytest.raises(
        InsightError,
        match=rf"^model reply unusable: InsightError: each cited claim needs.*"
        rf"\(stage claim_inventory, question Q2, setup {NATIVE}\)$",
    ):
        invoke(judge)
    initial, retry, *repairs = judge.inventories
    assert initial == retry
    assert [payload["repair"]["claims"][0]["text"] for payload in repairs] == [
        "Claim 1.",
        "Claim 2.",
        "Claim 3.",
    ]
    assert all(
        read_json(path)["stage"] != "claim_inventory"
        for path in (root / "calls").glob("*.json")
    )


@pytest.mark.parametrize(
    ("refusal", "reason"),
    [
        (ClaudeUsageLimit, "Claude subscription limit reached"),
        (CodexUsageLimit, "Codex usage limit reached for the primary role"),
    ],
)
def test_claim_inventory_usage_limit_stops_during_repair(
    inventory_run, refusal, reason
):
    root, invoke = inventory_run
    rejected = {"claims": [{"text": "A claim.", "quote": "", "sources": [1]}]}
    judge = InventoryJudge([rejected, rejected, refusal("fixture reset")])
    with pytest.raises(grade.GradeUsageLimit) as stopped:
        invoke(judge)
    assert stopped.value.reset_at == "fixture reset"
    assert stopped.value.reason == reason
    assert len(judge.inventories) == 3 and "repair" in judge.inventories[-1]
    assert all(
        read_json(path)["stage"] != "claim_inventory"
        for path in (root / "calls").glob("*.json")
    )


def test_claim_inventory_auth_failure_stops_during_repair(inventory_run):
    _, invoke = inventory_run
    rejected = {"claims": [{"text": "A claim.", "quote": "", "sources": [1]}]}
    judge = InventoryJudge(
        [rejected, rejected, JudgeTransportError("subscription_login_required")]
    )
    with pytest.raises(InsightError, match="subscription_login_required"):
        invoke(judge)
    assert len(judge.inventories) == 3
    assert "repair" in judge.inventories[-1]


def test_report_rubric_resumes_main_checkpoint_tree(bench):
    run, set_file = bench
    writer, primary, agreement = Writer(), InventoryJudge([]), Judge("codex")
    calls = run / "report-rubric" / rubric.VERSION / "calls"
    # Checkpoint identities from grading the synthetic native report on main.
    for role, judge, coverage_id, verify_id in (
        (
            "primary",
            primary,
            "d9220687dbf4fdab55135306aeb6d50deb096c130f5f551d9ebbbc384095751b",
            "d168c093185b96a1deca9c90e1e5aeea68c0958bce45d967ec0bc64b5a8693ec",
        ),
        (
            "agreement",
            agreement,
            "584dd6be64c8a307b27dd11c2fa4b5a32faf46c429c3e77f07112fbbe978f391",
            "56d38de5d58f286ecbe1d306ca814d1f46cea4f675330d765ce075ce88a1527e",
        ),
    ):
        model = {"harness": judge.harness_id, "model": judge.model_id}
        for identity, stage, job, reply in (
            (
                coverage_id,
                "coverage",
                ["Q2", NATIVE, 0],
                {"present": {"fact_0": 1, "fact_1": 0}},
            ),
            (verify_id, "verify", ["Q2", REDIRECT], {"supported": {"c1": 1}}),
        ):
            write_json(
                calls / f"{identity}.json",
                {
                    "input_sha256": identity,
                    "stage": stage,
                    "job": job,
                    "role": role,
                    "model": model,
                    "reply": reply,
                },
            )
    identity = "8b249c971de84ebbcc185ed85d43ece5b6452f3e267fca0112b6f87bcd3862d5"
    write_json(
        calls / f"{identity}.json",
        {
            "input_sha256": identity,
            "stage": "claim_inventory",
            "job": ["Q2", NATIVE],
            "role": "primary",
            "model": {"harness": primary.harness_id, "model": primary.model_id},
            "repair_turns": 1,
            "reply": {
                "claims": [
                    {
                        "text": "The baseline used ten trials.",
                        "quote": "The controlled baseline used ten trials [1].",
                        "sources": ["1"],
                    },
                    {
                        "text": "The schedule changed.",
                        "quote": "The schedule changed [2].",
                        "sources": [2],
                    },
                ]
            },
        },
    )
    before = {path: path.read_bytes() for path in calls.glob("*.json")}
    result = rubric.grade_reports(
        run,
        set_file=set_file,
        writer=writer,
        primary=primary,
        agreement=agreement,
        questions=["Q2"],
        arms=[NATIVE],
    )
    assert writer.calls == primary.calls == agreement.calls == []
    assert {path: path.read_bytes() for path in calls.glob("*.json")} == before
    assert result["claim_inventory_repairs"] == {"inventories": 1, "max_turns": 1}


def test_claim_inventory_reads_a_checkpoint_from_before_repairs(tmp_path):
    report = {
        "brief": "The baseline used ten trials [1].",
        "sources": [{"n": 1, "url": None}],
    }
    pin = {"harness": "claude-code", "model": "fixture-judge"}
    job = ("Q2", "setup-a")
    identity = "4e73ef6b8fdbea49dfbc0669a0365adc78c70f15bfa66dc0482c23fe1010dba3"
    checkpoint = tmp_path / f"{identity}.json"
    write_json(
        checkpoint,
        {
            "role": "primary",
            "stage": "claim_inventory",
            "job": job,
            "model": pin,
            "input_sha256": identity,
            "reply": {
                "claims": [
                    {
                        "text": "The baseline used ten trials.",
                        "quote": report["brief"],
                        "sources": [1],
                    }
                ]
            },
        },
    )
    calls = rubric._Calls(tmp_path, {}, {}, {"primary": pin}, write_json, [], None)
    original = checkpoint.read_bytes()
    assert calls.claim_inventory(job, report, None) == (
        [{"text": "The baseline used ten trials.", "sources": [1]}],
        0,
    )
    assert checkpoint.read_bytes() == original


def test_coverage_retry_uses_the_same_payload_without_repair(tmp_path):
    payload = {"response_contract": {"present": {"fact_0": "<0 or 1>"}}}
    requests = []

    def judge(data):
        requests.append(data)
        return {} if len(requests) == 1 else {"present": {"fact_0": 1}}

    pin = {"harness": "claude-code", "model": "fixture-judge"}
    models = {"primary": pin}
    calls = rubric._Calls(
        tmp_path, {"primary": judge}, {"models": models}, models, write_json, [], None
    )
    check = grade._binary_map("present", ("fact_0",))
    assert calls.ask("primary", "coverage", ["Q2", "setup-a", 0], payload, check) == {
        "fact_0": 1
    }
    assert requests == [payload, payload]
    [checkpoint] = tmp_path.glob("*.json")
    assert "repair_turns" not in read_json(checkpoint)


def test_rubric_switches_pool_provider_and_keeps_completed_calls(
    bench, insight_token_pool
):
    run, set_file = bench
    seen = []

    class PoolJudge(Judge):
        harness_auth = "broker"
        claude_broker_provider = None

        def __call__(self, payload):
            if "dimensions" in payload["response_contract"]:
                seen.append((self.claude_broker_provider, rubric.sha(payload)))
                if self.claude_broker_provider == "provider-a" and len(seen) == 2:
                    raise ClaudeUsageLimit("2099-01-01T01:00:00+00:00")
            return super().__call__(payload)

    options = dict(
        set_file=set_file,
        writer=Writer(),
        primary=PoolJudge("claude-code"),
        agreement=Judge("codex"),
        questions=["Q2"],
        claude_token_pool="pool-a",
    )
    result = rubric.grade_reports(run, **options)
    assert seen[1][1] == seen[2][1]
    assert all(provider == "provider-b" for provider, _ in seen[2:])
    root = run / "report-rubric" / rubric.VERSION
    method = read_json(root / result["plan_id"] / "schedule.json")
    (entry,) = method["request_identity_history"]
    assert entry["trigger"] == "usage_limit"
    assert entry["consumer"] == f"sew-rubric:{run.name}/{result['plan_id']}"
    assert result["grading_accounts"]["account_count"] == 2
    assert {
        receipt["model"]["broker_provider"]
        for path in (root / "calls").glob("*.json")
        if (receipt := read_json(path))["role"] == "primary"
    } == {"provider-a", "provider-b"}

    count = len(seen)
    insight_token_pool.providers = ("provider-b",)
    assert rubric.grade_reports(run, **options) == result
    assert len(seen) == count


def test_redirect_does_not_hide_other_urls_on_the_same_host(bench):
    run, _ = bench
    blind = rubric_reports.Blinding({}, [], rubric_reports.Pages(run / "grading"))
    neutral = "https://relay.example/independent-study"
    blind.register([REDIRECT, DEAD, neutral])
    view = blind.for_question("What did the Codex study measure?", "")
    assert view.url(REDIRECT) == FINAL
    assert view.url(neutral) == neutral
    assert view.text(f"Related evidence: {neutral}.") == f"Related evidence: {neutral}."
    assert view.url(DEAD) is None


def test_bradley_terry_nonconvergence_is_an_insight_error():
    with pytest.raises(InsightError, match="Bradley–Terry fit did not converge"):
        rubric_stats._fit((("left", "right", 100_000, 60_000),))


@pytest.mark.parametrize("pooled_fails", [False, True])
def test_bradley_terry_retains_evidence_when_a_fit_fails(monkeypatch, pooled_fails):
    games = (("left", "right", 1, 1.0),)
    resampled_games = (("left", "right", 2, 2.0),)
    real_fit = rubric_stats._fit

    def fit(pairs):
        if pairs == (games if pooled_fails else resampled_games):
            return real_fit((("left", "right", 100_000, 60_000),))
        return real_fit(pairs)

    monkeypatch.setattr(rubric_stats, "_fit", fit)
    monkeypatch.setattr(
        rubric_stats,
        "question_resamples",
        lambda questions, seed: [questions, [questions[0], questions[0]]],
    )
    result = rubric_stats.strengths(
        ["Q1", "Q2"],
        [
            {
                "question": "Q1",
                "arms": ["left", "right"],
                "judges": {"primary": {"preference": {"synthesis": "A"}}},
            }
        ],
        ["left", "right"],
        "primary",
        "synthesis",
        7,
    )
    assert result["components"] == [["left", "right"]]
    assert result["fit_failed"] is pooled_fails
    assert result["failed_bootstrap_replicates"] == (0 if pooled_fails else 1)
    setup = result["setups"]["left"]
    assert setup["pairs"] == 1
    assert setup["bootstrap_replicates"] == (0 if pooled_fails else 1)
    assert (setup["log_strength"] is None) is pooled_fails
    assert (setup["ci95"] is None) is pooled_fails


@pytest.mark.parametrize(
    "entry",
    [
        "1. [Other notes]({url})",
        "- Trial record: {url}",
        "- **Trial record:** {url}",
        "- __Trial record:__ {url}",
        "- U.S. FDA: {url}",
        "- __U.S. FDA:__ {url}",
        "- _U.S. FDA:_ {url}",
        "- __U.S.__: {url}",
        "- Records from the U.S. FDA: {url}",
        "U.S. FDA: {url}",
        "U.S. Census Bureau: {url}",
        "U.S. Food and Drug Administration: {url}",
        "**U.S. Food and Drug Administration:** {url}",
        "U.S.-based trial registry: {url}",
        "__U.S.__: {url}",
        "**U.S. Census Bureau**: {url}",
        "_U.S. FDA:_ {url}",
        "1. [Other notes]({url}): summary",
        "- {url}: summary",
        "1. [Other notes]({url}) — summary",
        "1. [Other notes]({url}).",
        "Source: {url}",
        "[1]: {url} (updated version).",
    ],
)
def test_normalization_strips_trailing_references_but_keeps_analysis(bench, entry):
    run, _ = bench
    appendix = "https://records.example/appendix"
    blind = rubric_reports.Blinding({}, [], rubric_reports.Pages(run / "grading"))
    blind.register([OTHER, appendix])
    view = blind.for_question("What did the records show?", "")
    report, urls = rubric_reports.normalize(
        "The first trial ran in [2024].\n\n"
        f"## Sources\n- [Trial record]({OTHER})\n\n"
        f"The timing was independently verified at {OTHER}. The records agree.\n\n"
        f"## Sources\n{entry.format(url=appendix)}",
        [OTHER, appendix],
        view,
    )
    assert report["brief"] == (
        "The first trial ran in [2024].\n"
        "Sources\nTrial record [1]\n\n"
        "The timing was independently verified at [1]. The records agree."
    )
    assert rubric_reports.length(report) == 18
    assert urls == [OTHER]
    assert report["sources"] == [{"n": 1, "url": OTHER}]
    with pytest.raises(InsightError, match="verbatim passage"):
        rubric_reports.cited_claims(
            {
                "claims": [
                    {
                        "text": "The first trial ran in 2024.",
                        "quote": "The first trial ran in [2024].",
                        "sources": ["2024"],
                    }
                ]
            },
            report,
        )


@pytest.mark.parametrize(
    ("line", "normalized"),
    [
        (
            "The trials disagreed. See the original record: {url}",
            "The trials disagreed. See the original record: [1]",
        ),
        (
            "The trial ran in the U.S. See the original record: {url}",
            "The trial ran in the U.S. See the original record: [1]",
        ),
        (
            "U.S. regulators approved the drug: {url}",
            "U.S. regulators approved the drug: [1]",
        ),
        ("U.S. sales doubled: {url}", "U.S. sales doubled: [1]"),
        ("Regulators approved the drug: {url}", "Regulators approved the drug: [1]"),
        (
            "[Trial record]({url}): The enrollment criteria changed mid-trial.",
            "Trial record [1]: The enrollment criteria changed mid-trial.",
        ),
    ],
)
def test_normalization_keeps_trailing_source_analysis(bench, line, normalized):
    run, _ = bench
    blind = rubric_reports.Blinding({}, [], rubric_reports.Pages(run / "grading"))
    blind.register([OTHER])
    report, urls = rubric_reports.normalize(
        f"## Sources\n{line.format(url=OTHER)}",
        [OTHER],
        blind.for_question("What did the records show?", ""),
    )
    assert report["brief"] == f"Sources\n{normalized}"
    assert urls == [OTHER]


@pytest.mark.parametrize(
    "bad_sheet",
    ["{", "[]", '{"labels": null}', '{"labels": {"pair": []}}'],
)
def test_calibration_export_preserves_bundle_with_malformed_labels(tmp_path, bad_sheet):
    args = (tmp_path, write_json, "plan", "result", [], 1, 0, False)
    rubric._export_calibration(*args)
    cal = tmp_path / "calibration"
    (cal / "labels.json").write_text(bad_sheet, encoding="utf-8")
    bundle = {p: p.read_bytes() for p in cal.iterdir()}

    with pytest.raises(InsightError, match=r"calibration labels in .*labels\.json"):
        rubric._export_calibration(*args)

    assert {p: p.read_bytes() for p in cal.iterdir()} == bundle


@pytest.mark.parametrize("n,opponents", [(9, 3), (10, 3), (9, 6), (10, 6), (4, 6)])
def test_balanced_schedule(n, opponents):
    arms = [f"s{i}" for i in range(n)]
    pairings = rubric_stats.schedule(arms, opponents, 7)
    degree = Counter(arm for pair in pairings for arm in pair)
    target = min(n - 1, opponents)
    assert set(degree) == set(arms)
    assert sorted(degree.values()) == ([target - 1] if n * target % 2 else []) + [
        target
    ] * (n - (n * target % 2))
    assert pairings == rubric_stats.schedule(arms[::-1], opponents, 7)
    assert len(pairings) == len(set(pairings))


def test_worker_class_rubric_resumes_without_binding_cached_roles(bench, class_host):
    from sew.worker_classes import WorkerClassRole

    run, set_file = bench
    class_host.harnesses["class-b"] = "claude-code"
    writer = Writer()
    calls = []
    paused = True

    def worker_transport(*, harness_id, model_id, **options):
        if model_id == "judge-model":
            return writer

        class ClassJudge(Judge):
            def __call__(self, payload):
                calls.append(self.worker_class)
                if self.worker_class == "class-a":
                    raise ClaudeUsageLimit()
                if paused:
                    raise ClaudeUsageLimit()
                return super().__call__(payload)

        return ClassJudge(harness_id)

    options = dict(
        set_file=set_file,
        agreement=Judge("codex"),
        questions=["Q2"],
        worker_classes={
            "writer": WorkerClassRole(("class-c",), None),
            "judge": WorkerClassRole(("class-a", "class-b"), "shared"),
        },
        worker_transport=worker_transport,
    )
    with pytest.raises(grade.GradeUsageLimit, match="judge role"):
        rubric.grade_reports(run, **options)
    assert len(writer.calls) == 2
    assert calls == ["class-a", "class-b"]
    paused = False
    class_host.unavailable.add("class-c")
    class_host.auth.clear()
    result = rubric.grade_reports(run, **options)
    assert len(writer.calls) == 2
    assert set(class_host.auth) == {"class-b"}
    schedule = read_json(
        run / "report-rubric" / rubric.VERSION / result["plan_id"] / "schedule.json"
    )
    assert schedule["skipped_model_roles"][-1]["roles"] == ["writer"]
    (swap,) = schedule["worker_class_switches"]
    assert (swap["role"], swap["from"], swap["to"]) == ("judge", "class-a", "class-b")


@pytest.mark.parametrize(
    "candidates, legacy_peer, refusal",
    [
        (("class-b",), True, "same model family"),
        (("class-a", "class-b"), True, "same model family"),
        (("class-a", "class-b"), False, "requires the saved claude-code judge family"),
    ],
)
def test_worker_class_rubric_refuses_ineligible_family_before_auth(
    bench, class_host, candidates, legacy_peer, refusal
):
    from sew.worker_classes import WorkerClassRole

    run, set_file = bench
    calls = []

    class LimitedJudge(Judge):
        def __call__(self, payload):
            calls.append(self.worker_class)
            raise ClaudeUsageLimit(reset)

    reset = "2099-01-01T01:00:00+00:00"
    classes = {"judge": WorkerClassRole(candidates, "shared")}
    if not legacy_peer:
        classes["agreement"] = WorkerClassRole(("class-c",), None)
    with pytest.raises(grade.GradeUsageLimit, match=f"class-b: {refusal}") as stop:
        rubric.grade_reports(
            run,
            set_file=set_file,
            writer=Writer(),
            agreement=Judge("codex") if legacy_peer else None,
            questions=["Q2"],
            worker_classes=classes,
            worker_transport=lambda *, harness_id, **kwargs: LimitedJudge(harness_id),
        )
    assert stop.value.reset_at == reset
    assert class_host.auth == calls == (["class-a"] if "class-a" in candidates else [])


@pytest.fixture
def rubric_unit_models():
    writer, primary, agreement = Writer(), Judge("claude-code"), Judge("codex")
    writer.model_id = "claude-sonnet-5-5"
    return {"writer": writer, "judge": primary, "agreement": agreement}


@pytest.fixture
def rubric_unit_options(monkeypatch, rubric_unit_models):
    from functools import partial

    from sew.insight import rubric_units
    from sew.kernel import run_units
    from sew.worker_classes import WorkerClassRole

    monkeypatch.setattr(
        rubric_units, "run_units", partial(run_units, poll_seconds=0.01)
    )
    models = rubric_unit_models
    classes = {
        role: WorkerClassRole((f"fixture-{role}",), model.model_id)
        for role, model in models.items()
    }
    return classes, {role: model.harness_id for role, model in models.items()}


@pytest.mark.parametrize("starts_in_pool", [True, False])
def test_rubric_refuses_token_pool_kernel_switch_before_changes(
    bench, insight_token_pool, rubric_unit_models, rubric_unit_options, starts_in_pool
):
    from sew.insight.rubric_units import RubricKernel
    from sew.kernel import LocalKernel
    from sew.kernel.runner import Reply

    run, set_file = bench
    classes, harnesses = rubric_unit_options
    primary = rubric_unit_models["judge"]
    primary.harness_auth = "broker"
    options = {"set_file": set_file, "questions": ["Q2"], "arms": [NATIVE]}
    local = {
        "writer": rubric_unit_models["writer"],
        "primary": primary,
        "agreement": rubric_unit_models["agreement"],
        "claude_token_pool": "pool-a",
    }

    def model_factory(unit, _cancelled):
        return lambda payload, *_: Reply(
            rubric_unit_models[unit["role"]](payload), 10, 4
        )

    with LocalKernel(
        model_factory=model_factory,
        worker_models={
            config.candidates[0]: {config.model} for config in classes.values()
        },
    ) as kernel:
        remote = {
            "worker_classes": classes,
            "rubric_kernel": RubricKernel(kernel, harnesses, 60),
        }
        first, second = (local, remote) if starts_in_pool else (remote, local)
        rubric.grade_reports(run, **options, **first)
        output = run / "report-rubric" / rubric.VERSION
        [schedule] = output.glob("*/schedule.json")
        paths = [schedule, *(output / "calls").glob("*.json")]
        saved = {path: path.read_bytes() for path in paths}
        pool_lookups = len(insight_token_pool.requests)
        calls = {role: len(model.calls) for role, model in rubric_unit_models.items()}

        with pytest.raises(InsightError, match="Use a separate run directory"):
            rubric.grade_reports(run, **options, **second)

        assert {path: path.read_bytes() for path in paths} == saved
        assert sorted(output.glob("*/schedule.json")) == [schedule]
        assert len(insight_token_pool.requests) == pool_lookups
        assert {
            role: len(model.calls) for role, model in rubric_unit_models.items()
        } == calls


def test_command_rubric_matches_local_and_records_usage(
    bench,
    tmp_path,
    monkeypatch,
    capsys,
    rubric_unit_models,
    rubric_unit_options,
):
    from shlex import join
    from shutil import copytree

    from sew import cli
    from sew.kernel import LocalKernel
    from sew.kernel.runner import Reply
    from test_work_unit import command_fixture

    run, set_file = bench
    other_run = tmp_path / "command-run"
    copytree(run, other_run)
    models = rubric_unit_models
    class_roles, harnesses = rubric_unit_options
    for model in models.values():
        model.usage = {"input": 8, "cached_input": 2, "cache_write": 0, "output": 3}
    # Give both paths the same fixture transport identity for byte comparison.
    monkeypatch.setattr(
        grade,
        "_request_identity",
        lambda model, **_: {**grade._describe(model), "kind": "HarnessJudgeTransport"},
    )
    local = rubric.grade_reports(
        run,
        writer=models["writer"],
        primary=models["judge"],
        agreement=models["agreement"],
        set_file=set_file,
        calibration_export=3,
    )
    local_counts = {role: len(model.calls) for role, model in models.items()}
    for model in models.values():
        model.calls.clear()

    class FixtureKernel(LocalKernel):
        metadata = {"name": "Fixture", "version": "1"}

        def collect(self, app, unit_id, out_dir):
            return {
                **super().collect(app, unit_id, out_dir),
                "cost": {
                    "billing_basis": ["local"],
                    "list_price_equivalent_usd": 0.25,
                    "amortized_subscription_usd": None,
                },
            }

    def model_factory(unit, _cancelled):
        model = models[unit["role"]]
        assert unit["model"] == model.model_id
        assert unit["rubric_harness"] == harnesses[unit["role"]]
        return lambda payload, *_: Reply(model(payload), 10, 3, 2, 0, "local")

    monkeypatch.setenv(cli.LIVE_ENV, "1")
    monkeypatch.setattr(
        cli,
        "_insight_grading_auth",
        lambda *_a, **_kw: pytest.fail("unexpected startup auth"),
    )
    with (
        FixtureKernel(
            model_factory=model_factory,
            max_inflight=2,
            worker_models={
                config.candidates[0]: {config.model} for config in class_roles.values()
            },
        ) as kernel,
        command_fixture(tmp_path, kernel) as (prefix, requests),
    ):
        args = [
            "insight",
            "rubric",
            "--run",
            str(other_run),
            "--set-file",
            str(set_file),
            "--calibration-export",
            "3",
            "--kernel",
            "command",
            "--kernel-command",
            join(prefix),
        ]
        for role, config in class_roles.items():
            args.extend(
                [
                    f"--{role}-model",
                    config.model,
                    f"--{role}-worker-class",
                    config.candidates[0],
                ]
            )
        assert main(args) == 0
        submitted = [request["unit"] for op, request in requests if op == "submit"]
        assert {unit["stage"] for unit in submitted} == {
            "rubric-write",
            "rubric-coverage",
            "rubric-claim_inventory",
            "rubric-verify",
            "rubric-pairwise",
        }
        assert all(
            unit["budget"]["max_calls"] >= 6
            for unit in submitted
            if unit["stage"] == "rubric-claim_inventory"
        )
        assert len(submitted) < sum(local_counts.values())
        assert {
            role: len(model.calls) for role, model in models.items()
        } == local_counts
        requests.clear()
        assert main(args) == 0
        assert not requests
    capsys.readouterr()

    def files(root):
        return {
            file.relative_to(root): file.read_bytes()
            for file in (root / "report-rubric").rglob("*")
            if file.is_file() and file.name != "schedule.json"
        }

    assert files(other_run) == files(run)
    scope = f"report-rubric/{rubric.VERSION}/{local['plan_id']}/schedule.json"
    local_schedule, remote_schedule = [
        read_json(root / scope) for root in (run, other_run)
    ]
    for role, count in local_counts.items():
        for schedule in (local_schedule, remote_schedule):
            meter = schedule["rubric_cost"]["by_role"][role]
            assert meter["calls"] == meter["usage_records"] == count
            assert meter["tokens"] == {
                "input": 8 * count,
                "cached_input": 2 * count,
                "output": 3 * count,
                "reasoning": 0,
            }
            assert meter["unpriced_calls"] == (0 if role == "writer" else count)
            assert (meter["known_usd"] > 0) == (role == "writer")
    for unit in remote_schedule["units"].values():
        if unit["role"] == "writer":
            assert set(unit["writer_jobs"]) == {
                row["call_digest"] for row in unit["usage"]
            }
    assert remote_schedule["rubric_cost"] == local_schedule["rubric_cost"]
    assert set(remote_schedule["units"]) == {unit["unit_id"] for unit in submitted}
    assert all(
        receipt["cost"]["list_price_equivalent_usd"] == 0.25
        for receipt in remote_schedule["units"].values()
    )
    assert sum(len(unit["usage"]) for unit in remote_schedule["units"].values()) == sum(
        local_counts.values()
    )
    [skipped] = remote_schedule.pop("skipped_model_roles")
    assert skipped["roles"] == ["agreement", "judge", "writer"]
    assert remote_schedule.pop("local_models") == {}
    for key in ("rubric_cost", "units"):
        del local_schedule[key], remote_schedule[key]
    assert remote_schedule == local_schedule


def test_kernel_rubric_dry_run_validates_flags_without_host_lookup(
    bench, monkeypatch, capsys, rubric_unit_options
):
    run, set_file = bench
    classes, _ = rubric_unit_options
    monkeypatch.setattr(
        "sew.cli._single_worker_transport",
        lambda *_a, **_kw: pytest.fail("unexpected host preview"),
    )
    args = [
        "insight", "rubric", "--run", str(run), "--set-file", str(set_file), "--dry-run"
    ]
    worker_args = [
        arg
        for role, config in classes.items()
        for arg in (f"--{role}-worker-class", config.candidates[0])
    ]
    assert main([*args, "--kernel", "host"]) == 2
    assert "worker-class lists for all three roles" in capsys.readouterr().err
    host = [*args, "--kernel", "host", *worker_args]
    assert main([*host, "--harness-auth", "account"]) == 2
    assert "uses worker-class lists for model access" in capsys.readouterr().err
    assert main(host) == 0
    host_models = json.loads(capsys.readouterr().out)["models"]
    assert (
        main(
            [*args, "--kernel", "command", "--kernel-command", "fixture", *worker_args]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["models"] == host_models
    assert {role: options["model"] for role, options in host_models.items()} == {
        "writer": rubric.DEFAULT_WRITER_MODEL,
        "primary": rubric.DEFAULT_MODELS["claude-code"],
        "agreement": rubric.DEFAULT_MODELS["codex"],
    }


@pytest.fixture
def host_rubric_args(bench, monkeypatch):
    from sew.cli import LIVE_ENV

    run, set_file = bench
    monkeypatch.setenv(LIVE_ENV, "1")
    return [
        "insight",
        "rubric",
        "--run",
        str(run),
        "--set-file",
        str(set_file),
        "--kernel",
        "host",
        "--writer-worker-class",
        "class-a",
        "--judge-worker-class",
        "class-a",
        "--agreement-worker-class",
        "class-b",
    ]


@pytest.mark.parametrize("model_flags", [[], ["--writer-model", "fixture-override"]])
def test_host_rubric_previews_and_pins_role_models(
    host_rubric_args, class_host, monkeypatch, model_flags
):
    expected = {
        "writer": model_flags[-1] if model_flags else rubric.DEFAULT_WRITER_MODEL,
        "judge": rubric.DEFAULT_MODELS["claude-code"],
        "agreement": rubric.DEFAULT_MODELS["codex"],
    }
    resolutions = []

    def resolve(name, *, model=None):
        resolutions.append((name, model))
        return {"harness": class_host.harnesses[name], "default_model": None}

    planned = {}

    def grade_reports(run_dir, **options):
        planned.update(options)
        return {}

    monkeypatch.setattr(class_host, "resolve_worker_class", resolve)
    monkeypatch.setattr("sew.kernel.HostKernel", object)
    monkeypatch.setattr(rubric, "grade_reports", grade_reports)
    assert main([*host_rubric_args, *model_flags]) == 0
    assert resolutions == [
        ("class-a", expected["writer"]),
        ("class-a", expected["judge"]),
        ("class-b", expected["agreement"]),
    ]
    assert {
        role: config.model for role, config in planned["worker_classes"].items()
    } == expected
    assert not class_host.capacity
    assert not class_host.auth


def test_host_rubric_reports_sdk_service_failure(host_rubric_args, class_host, monkeypatch, capsys):
    import sys
    from types import ModuleType

    sdk_host = ModuleType("agent_os_app_sdk.host")
    sdk_host.HostUnavailable = type("HostUnavailable", (RuntimeError,), {})
    monkeypatch.setitem(sys.modules, sdk_host.__name__, sdk_host)

    def unavailable(*_, **__):
        raise sdk_host.HostUnavailable("Worker class host service unavailable")

    monkeypatch.setattr(class_host, "resolve_worker_class", unavailable)
    assert main(host_rubric_args) == 2
    assert capsys.readouterr().err == "sew: error: The worker class host service is unavailable.\n"
    assert not class_host.capacity and not class_host.auth


@pytest.mark.parametrize(
    ("sdk_error", "message"),
    [
        (
            "Worker class host service unavailable",
            "The worker class host service is unavailable.",
        ),
        (
            "Invalid worker class host response",
            "The worker class host returned an invalid response.",
        ),
        ("worker class endpoint returned a malformed document",
         "The worker class host returned an invalid response."),
    ],
)
@pytest.mark.parametrize("phase", ["chain", "initial", "pinned_fallback"])
def test_worker_class_bind_propagates_sdk_host_failure(
    class_host, monkeypatch, phase, sdk_error, message
):
    import sys
    from threading import Lock
    from types import ModuleType

    from sew.worker_classes import (
        WorkerClassHostFailure,
        WorkerClassRole,
        WorkerClassRouter,
    )

    sdk_host = ModuleType("agent_os_app_sdk.host")
    sdk_host.HostUnavailable = type("HostUnavailable", (RuntimeError,), {})
    monkeypatch.setitem(sys.modules, sdk_host.__name__, sdk_host)
    resolve = class_host.resolve_worker_class
    metadata = {}
    if phase == "pinned_fallback":
        class_host.states["class-a"] = "exhausted"
        metadata["worker_class_roles"] = {
            "judge": {
                "worker_class": "class-a",
                "model": "shared",
                "initial_model": "shared",
            }
        }

    def resolve_with_failure(name, *, model=None):
        if (phase == "initial" and name == "class-a" and model is None) or (
            phase == "pinned_fallback" and name == "class-b" and model == "shared"
        ):
            raise sdk_host.HostUnavailable(sdk_error)
        return resolve(name, model=model)

    def chain_with_failure(name):
        raise sdk_host.HostUnavailable(sdk_error)

    monkeypatch.setattr(class_host, "resolve_worker_class", resolve_with_failure)
    if phase == "chain":
        monkeypatch.setattr(class_host, "worker_class_chain", chain_with_failure)
    router = WorkerClassRouter(
        {"judge": WorkerClassRole(("class-a", "class-b"), "shared", "operator reason")},
        "fixture",
        Lock(),
        metadata,
        lambda: pytest.fail("Host failure must not persist a selection or refusal"),
        max_switches=1,
    )

    with pytest.raises(WorkerClassHostFailure) as failure:
        router.bind("judge")
    assert str(failure.value) == message
    assert not class_host.auth


def test_worker_class_dispatch_preserves_binding_on_sdk_host_failure(
    class_host, monkeypatch
):
    from threading import RLock
    from types import SimpleNamespace

    from sew.worker_classes import (
        WorkerClassHostFailure,
        WorkerClassRole,
        WorkerClassRouter,
    )

    metadata = {}
    router = WorkerClassRouter(
        {"judge": WorkerClassRole(("class-a", "class-b"), "shared", "operator reason")},
        "fixture",
        RLock(),
        metadata,
        lambda: None,
        max_switches=1,
    )
    binding = router.bind("judge")
    failure = WorkerClassHostFailure("The worker class host service is unavailable.")

    def unavailable(*args, **kwargs):
        raise failure

    monkeypatch.setattr(class_host, "worker_class_auth", unavailable)

    def dispatch(current):
        transport = router.transport("judge", current, SimpleNamespace)
        return transport.worker_class_auth()

    with pytest.raises(WorkerClassHostFailure) as caught:
        router.call("judge", dispatch)
    assert caught.value is failure
    assert router.bind("judge") is binding
    assert router.auth_failures["judge"] == 0
    assert not router.refused["judge"]
    assert not metadata.get("worker_class_switches")


def test_host_rubric_reports_all_refusals_when_sdk_cannot_resolve_fallback(
    host_rubric_args, class_host, monkeypatch, capsys
):
    import sys
    from types import ModuleType

    from sew import cli
    from sew.worker_classes import WorkerClassStop

    sdk_host = ModuleType("agent_os_app_sdk.host")
    sdk_host.HostUnavailable = type("HostUnavailable", (RuntimeError,), {})
    monkeypatch.setitem(sys.modules, sdk_host.__name__, sdk_host)
    class_host.chains["class-a"] = ("class-b", "class-c")
    resolve = class_host.resolve_worker_class

    def resolve_with_unsupported_fallback(name, *, model=None):
        if name == "class-c":
            raise sdk_host.HostUnavailable("Worker class 'class-c' uses a harness this SDK cannot serve")
        return resolve(name, model=model)

    monkeypatch.setattr(
        class_host, "resolve_worker_class", resolve_with_unsupported_fallback
    )
    monkeypatch.setattr(
        "sew.kernel.HostKernel", lambda: pytest.fail("unexpected kernel initialization")
    )
    args = cli.build_parser().parse_args(host_rubric_args)
    args.worker_classes = cli._worker_class_options(args)
    with pytest.raises(WorkerClassStop) as stop:
        args.func(args)
    expected = (
        "No eligible worker class for the writer role: "
        "class-a: class or model unavailable, class-b: class or model unavailable, "
        "class-c: host cannot serve this class or model"
    )
    assert stop.value.reason == expected
    assert main(host_rubric_args) == 2
    assert capsys.readouterr().err == f"sew: error: {expected} (reset unknown)\n"
    assert not class_host.capacity
    assert not class_host.auth


def test_inventory_repair_resumes_inside_one_unit(bench, rubric_unit_options):
    from sew.insight.rubric_units import RubricKernel
    from sew.kernel import LocalKernel
    from sew.kernel.runner import Reply, RunnerStop

    run, set_file = bench
    classes, harnesses = rubric_unit_options
    malformed = {"claims": [{"text": "Wrong quote.", "quote": "", "sources": [1]}]}
    primary = InventoryJudge([malformed] * 3 + [None])
    judges = {"judge": primary, "agreement": Judge("codex")}
    inventory_calls = []
    interrupted = False

    def model_factory(unit, _cancelled):
        def call(payload, *_):
            nonlocal interrupted
            if unit["stage"] == "rubric-claim_inventory":
                inventory_calls.append((unit["unit_id"], payload))
                if len(inventory_calls) == 1:
                    return Reply(
                        None, 10, 4, billing_basis="local", error="response_not_json"
                    )
                if "repair" in payload and not interrupted:
                    interrupted = True
                    raise RunnerStop("failed", "provider_unavailable")
            return Reply(judges[unit["role"]](payload), 10, 4, billing_basis="local")

        return call

    with LocalKernel(
        model_factory=model_factory,
        worker_models={
            config.candidates[0]: {config.model} for config in classes.values()
        },
    ) as kernel:
        options = dict(
            set_file=set_file,
            questions=["Q2"],
            arms=[NATIVE],
            worker_classes=classes,
            rubric_kernel=RubricKernel(kernel, harnesses, 60),
        )
        with pytest.raises(InsightError, match="provider_unavailable"):
            rubric.grade_reports(run, **options)
        [schedule_path] = (run / "report-rubric").glob("*/*/schedule.json")
        uid = inventory_calls[0][0]
        stopped = read_json(schedule_path)["units"][uid]
        assert stopped["attempt"] == 1 and len(stopped["usage"]) == 2
        result = rubric.grade_reports(run, **options)

    assert result["claim_inventory_repairs"] == {"inventories": 1, "max_turns": 3}
    assert [key for key, _ in inventory_calls] == [uid] * 6
    assert inventory_calls[0][1] == inventory_calls[1][1]
    assert inventory_calls[2][1] == inventory_calls[3][1]
    assert all("repair" in payload for _, payload in inventory_calls[2:])
    completed = read_json(schedule_path)["units"][uid]
    assert completed["attempt"] == 2 and completed["status"] == "succeeded"
    assert completed["usage"][:2] == stopped["usage"]
    assert len(completed["usage"]) == 5


def test_resume_collects_replacement_before_retrying_old_bundle(
    bench, tmp_path, monkeypatch, rubric_unit_options
):
    from shutil import copytree
    from uuid import UUID

    from sew.insight.rubric_units import INPUT, OUTPUT, RubricKernel, _encoded
    from sew.kernel import LocalKernel, unit_id
    from sew.kernel.runner import Reply, RunnerStop

    run, set_file = bench
    monkeypatch.setattr("sew.insight.rubric_units.uuid4", lambda: UUID(int=1))
    monkeypatch.setattr("sew.insight.rubric_units.code_ref", lambda: "1" * 40)
    monkeypatch.setattr("sew.kernel.local.code_ref", lambda: "1" * 40)
    monkeypatch.setattr("sew.kernel.runner.code_ref", lambda: "1" * 40)
    classes, harnesses = rubric_unit_options
    judges = {"judge": Judge("claude-code"), "agreement": Judge("codex")}
    inventory_calls = []
    old_id = replacement_id = None
    corrupt_output = True

    class FixtureKernel(LocalKernel):
        def collect(self, app, uid, out_dir):
            result = super().collect(app, uid, out_dir)
            if uid == replacement_id and corrupt_output:
                (out_dir / OUTPUT).write_bytes(b"{")
            return result

    def model_factory(unit, _cancelled):
        def call(payload, *_):
            if unit["stage"] == "rubric-claim_inventory":
                inventory_calls.append(unit["unit_id"])
                if old_id is None:
                    if len(inventory_calls) == 1:
                        return Reply({"bad": True}, 10, 4, billing_basis="local")
                    raise RunnerStop("failed", "provider_unavailable")
            return Reply(judges[unit["role"]](payload), 10, 4, billing_basis="local")

        return call

    with FixtureKernel(
        model_factory=model_factory,
        worker_models={
            config.candidates[0]: {config.model} for config in classes.values()
        },
    ) as kernel:
        options = dict(
            set_file=set_file,
            questions=["Q2"],
            arms=[NATIVE],
            worker_classes=classes,
        )

        def resume(timeout):
            return rubric.grade_reports(
                run, **options, rubric_kernel=RubricKernel(kernel, harnesses, timeout)
            )

        with pytest.raises(InsightError, match="provider_unavailable"):
            resume(60)
        old_id = inventory_calls[0]
        [old_bundle] = (run / ".rubric-units").glob(f"*/{old_id}/bundle")
        [schedule_path] = (run / "report-rubric").glob("*/*/schedule.json")
        stopped = read_json(schedule_path)["units"][old_id]
        assert len(stopped["usage"]) == 1
        old_copy = tmp_path / "old-bundle"
        copytree(old_bundle, old_copy)

        # Force the abandoned unit to sort before its replacement.
        unit = read_json(old_bundle / "unit.json")
        inputs = read_json(old_bundle / "files" / INPUT)
        for timeout in range(120, 1120):
            content = _encoded({**inputs, "call_timeout": timeout})
            unit["bundle"]["files"][0]["sha256"] = hashlib.sha256(content).hexdigest()
            replacement_id = unit_id(unit)
            if old_id < replacement_id:
                break
        assert old_id < replacement_id
        with pytest.raises(InsightError, match="Rubric unit reply file is unreadable"):
            resume(timeout)
        assert not old_bundle.exists()
        assert kernel.observe("searchlight", replacement_id)["status"] == "succeeded"
        replacement = read_json(schedule_path)["units"][replacement_id]
        assert len(replacement["usage"]) == 1
        assert len(replacement["unusable_calls"]) == 1

        # Simulate a run created before superseded bundles were removed.
        copytree(old_copy, old_bundle)
        corrupt_output = False
        resume(timeout)

    assert inventory_calls[:3] == [old_id, old_id, replacement_id]
    assert len(inventory_calls) == 4
    assert inventory_calls[-1] not in {old_id, replacement_id}
    assert not old_bundle.exists()
    receipts = read_json(schedule_path)["units"]
    assert receipts[old_id] == stopped
    assert receipts[replacement_id] == replacement


@pytest.mark.parametrize('has_receipt', [False, True])
def test_rubric_resume_reaps_unsubmitted_bundle_without_receipt(tmp_path, monkeypatch, has_receipt):
    from types import SimpleNamespace

    from sew.insight.rubric_units import INPUT, RubricUnits
    from sew.kernel import KernelError

    def unknown(*args):
        raise KernelError('unknown_unit', 'Fixture unit was never registered')

    units = RubricUnits.__new__(RubricUnits)
    units.root = tmp_path
    units.meter = SimpleNamespace(units={'old-id': {}} if has_receipt else {})
    units.kernel = SimpleNamespace(observe=unknown)
    bundle = tmp_path / 'old-id' / 'bundle'
    write_json(bundle / 'unit.json', {'unit_id': 'old-id'})
    write_json(bundle / 'files' / INPUT, {'tasks': [{'key': 'key'}]})
    monkeypatch.setattr(units, '_plan', lambda *args: iter(()))
    assert not list(units._plans({'key': SimpleNamespace(role='judge', stage='verify')}))
    assert bundle.exists() is has_receipt


@pytest.fixture
def rubric_deadline_stage(tmp_path, monkeypatch):
    from functools import partial

    from sew.insight import rubric_units
    from sew.kernel import LocalKernel, run_units
    from sew.kernel.runner import Reply
    from sew.worker_classes import WorkerClassRole

    monkeypatch.setattr(
        rubric_units, "run_units", partial(run_units, poll_seconds=0.01)
    )
    submissions = []
    role = WorkerClassRole(("fixture-judge",), "synthetic-model")

    class FixtureKernel(LocalKernel):
        metadata = {"name": "Fixture", "version": "1"}

        def submit(self, unit, bundle_dir, retry_after_attempt=None):
            submissions.append(unit)
            assert (
                unit["budget"]["deadline_seconds"] <= rubric_units.MAX_DEADLINE_SECONDS
            )
            return super().submit(unit, bundle_dir, retry_after_attempt)

    def model_factory(_unit, _cancelled):
        def reply(payload, *_):
            [label] = payload["response_contract"]["present"]
            return Reply({"present": {label: 1}}, 2, 1, billing_basis="local")

        return reply

    with FixtureKernel(
        model_factory=model_factory, worker_models={role.candidates[0]: {role.model}}
    ) as kernel:

        def stage(timeout, count, name="split", stage_name="coverage"):
            config = rubric_units.RubricKernel(kernel, {"judge": "fixture"}, timeout)
            run = tmp_path / name
            checkpoint = run / "checkpoint"
            checkpoint.mkdir(parents=True)
            pins = {"primary": {"harness": "fixture"}}
            schedule = {"plan_id": "plan", "models": pins}
            units = rubric_units.RubricUnits(
                config,
                {"primary": role},
                run,
                checkpoint,
                schedule,
                pins,
                write_json,
                [],
                rubric_units.RubricMeter(schedule, {}, lambda: None),
            )
            tasks = [
                rubric.RubricTask(
                    "primary",
                    stage_name,
                    (index,),
                    {"response_contract": {"present": [f"fact-{index}"]}},
                )
                for index in range(count)
            ]
            return units, tasks

        yield stage, kernel, submissions


def test_rubric_deadline_split_preserves_results_and_reuses_completed_chunk(
    rubric_deadline_stage, monkeypatch
):
    from sew.insight import rubric_units
    from sew.kernel import run_units

    stage, kernel, submissions = rubric_deadline_stage
    units, tasks = stage(400, 8)
    pending = {task.key(units.pins[task.role]): task for task in tasks}
    plans = list(units._plans(pending.copy()))
    ids = [item.unit["unit_id"] for item, _ in plans]
    assert [len(chunk) for _, chunk in plans] == [3, 3, 2]
    assert [item.unit["budget"]["deadline_seconds"] for item, _ in plans] == [
        3600,
        3600,
        2400,
    ]
    replanned = list(units._plans(pending.copy()))
    assert [item.unit["unit_id"] for item, _ in replanned] == ids

    # Finish a chunk in the kernel before any rubric reply checkpoint is published.
    [(_, result)] = run_units(
        kernel, "searchlight", [replanned[0][0]], poll_seconds=0.01
    )
    assert result["status"] == "succeeded"
    merged = list(units.batch(tasks))
    assert [unit["unit_id"] for unit in submissions] == ids

    monkeypatch.setattr(rubric_units, "BATCH_SIZE", len(tasks))
    monkeypatch.setattr(rubric_units, "MAX_DEADLINE_SECONDS", 10_000)
    reference, reference_tasks = stage(400, len(tasks), name="single")
    assert merged == list(reference.batch(reference_tasks))
    assert merged == [{f"fact-{index}": 1} for index in range(len(tasks))]
    assert len(submissions) == 4


@pytest.mark.parametrize("count, sizes", [(3, [3]), (4, [3, 1])])
def test_rubric_deadline_boundary(rubric_deadline_stage, count, sizes):
    stage, _, submissions = rubric_deadline_stage
    units, tasks = stage(400, count)
    assert len(list(units.batch(tasks))) == count
    assert [unit["budget"]["max_calls"] // 3 for unit in submissions] == sizes
    assert submissions[0]["budget"]["deadline_seconds"] == 3600


def test_rubric_deadline_preserves_existing_unit_identity(rubric_deadline_stage):
    from sew.insight.rubric_units import INPUT
    from sew.kernel import unit_id

    stage, _, _ = rubric_deadline_stage
    units, tasks = stage(300, 4)
    pending = {task.key(units.pins[task.role]): task for task in tasks}
    [(item, _)] = units._plans(pending.copy())
    legacy_inputs = {
        "call_timeout": 300,
        "harness": "fixture",
        "arm_ids": [],
        "tasks": [
            {"key": key, "payload": task.payload} for key, task in pending.items()
        ],
        "repair_rules": {},
        "generation": 0,
    }
    content = json.dumps(legacy_inputs, separators=(",", ":")).encode()
    assert (item.bundle_dir / "files" / INPUT).read_bytes() == content
    assert item.unit["unit_id"] == unit_id(
        {
            "allow_model_change": False,
            "bundle": {
                "files": [
                    {"path": INPUT, "sha256": hashlib.sha256(content).hexdigest()}
                ]
            },
            "code_ref": units.ref,
            "command": "insight-unit",
            "job": units.job,
            "model": "synthetic-model",
            "model_change_reason": None,
            "role": "judge",
            "stage": "rubric-coverage",
        }
    )


def test_rubric_deadline_refuses_impossible_task_before_submission(
    rubric_deadline_stage,
):
    from sew.insight.rubric_units import RubricDeadlineError

    stage, _, submissions = rubric_deadline_stage
    with pytest.raises(
        RubricDeadlineError,
        match=r"601 seconds with 6 calls per task exceeds the 3600-second",
    ):
        units, tasks = stage(601, 4)
        list(units.batch(tasks))
    assert submissions == []


@pytest.mark.parametrize("timeout, sizes", [(300, [2, 1]), (600, [1, 1, 1])])
def test_rubric_deadline_chunks_claim_inventory(rubric_deadline_stage, timeout, sizes):
    stage, _, _ = rubric_deadline_stage
    units, tasks = stage(timeout, 3, stage_name="claim_inventory")
    pending = {task.key(units.pins[task.role]): task for task in tasks}
    plans = list(units._plans(pending))
    assert [len(chunk) for _, chunk in plans] == sizes
    assert [item.unit["budget"]["max_calls"] for item, _ in plans] == [
        6 * size for size in sizes
    ]
    assert plans[0][0].unit["budget"]["deadline_seconds"] == 3600


def test_rubric_deadline_replans_failed_oversized_bundle(
    rubric_deadline_stage, monkeypatch
):
    from sew.insight import rubric_units
    from sew.kernel import run_units

    stage, kernel, _ = rubric_deadline_stage
    units, tasks = stage(400, 4)
    pending = {task.key(units.pins[task.role]): task for task in tasks}

    def fail_model(*_):
        raise RuntimeError("fixture failure")

    with monkeypatch.context() as old:
        old.setattr(rubric_units, "MAX_DEADLINE_SECONDS", 4800)
        [(oversized, _)] = units._plans(pending.copy())
        old.setattr(kernel, "_model_factory", fail_model)
        [(_, result)] = run_units(kernel, "searchlight", [oversized], poll_seconds=0.01)
    assert result["status"] == "failed"
    plans = list(units._plans(pending.copy()))
    assert not oversized.bundle_dir.parent.exists()
    assert units.meter.units[oversized.unit["unit_id"]]["status"] == "failed"
    assert [len(chunk) for _, chunk in plans] == [3, 1]
    assert [key for _, chunk in plans for key in chunk] == list(pending)
    assert all(item.unit["budget"]["deadline_seconds"] <= 3600 for item, _ in plans)


def test_rubric_deadline_refuses_cap_below_budget_floor(
    rubric_deadline_stage, monkeypatch
):
    from sew.insight import rubric_units

    stage, _, _ = rubric_deadline_stage
    units, tasks = stage(100, 1)
    monkeypatch.setattr(rubric_units, "MAX_DEADLINE_SECONDS", 1799)
    with pytest.raises(rubric_units.RubricDeadlineError, match="single coverage task"):
        list(units.batch(tasks))


@pytest.mark.parametrize(
    "operation",
    [
        "worker_class_chain",
        "resolve_worker_class",
        "worker_class_capacity",
        "worker_class_auth",
    ],
)
def test_worker_class_retries_transient_sdk_failure(class_host, monkeypatch, operation):
    import sys
    from threading import RLock
    from types import SimpleNamespace

    from sew.worker_classes import WorkerClassRole, WorkerClassRouter

    class SDKUnavailable(RuntimeError):
        pass

    monkeypatch.setitem(
        sys.modules,
        "agent_os_app_sdk.host",
        SimpleNamespace(HostUnavailable=SDKUnavailable),
    )
    delays = []
    monkeypatch.setattr("sew.worker_classes.sleep", delays.append)
    original = getattr(class_host, operation)

    def temporarily_unavailable(*args, **kwargs):
        if len(delays) < 2:
            raise SDKUnavailable("Worker class host service unavailable (restarting)")
        return original(*args, **kwargs)

    monkeypatch.setattr(class_host, operation, temporarily_unavailable)
    router = WorkerClassRouter(
        {"judge": WorkerClassRole(("class-a",), "shared")},
        "fixture",
        RLock(),
        {},
        lambda: None,
    )
    assert router.bind("judge")["worker_class"] == "class-a"
    assert delays == [0.1, 0.2]
