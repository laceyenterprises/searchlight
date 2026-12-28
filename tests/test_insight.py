"""INS insight bench: loader, ledger, resume, clustering, strict credit, blinding, scoring, report.

Offline: provider HTTP goes through a fixture transport on the adapters' own
``HttpTransport`` seam, models are stub callables, and pages come from a dict.
"""

from __future__ import annotations

import difflib
import json
import random
import re
from datetime import date
from pathlib import Path

import pytest

from conftest import MODULE_ROOT
from sew.cli import main
from sew.judge import BlindingError
from sew.providers import CredentialResolver, HttpResponse, make_provider
from sew.insight import grade as G
from sew.insight.catalog import (
    InsightError, apply_overlay, load_profiles, load_set, load_shared, parse_profile, placeholders,
    render, request_body,
)
from sew.insight.report import bootstrap_ci, holm, sign_test, write_report
from sew.insight.run import Ledger, execute_cell, read_json, run

from conftest import SET_ID, KEYS, PAGES, LONG, WRITTEN, _profiles, _set, Transport, _plan, _run, FakeModel


def _graded(tmp, seed=7):
    plan, _ = _run(tmp)
    seen: list[dict] = []
    summary = G.grade_run(Path(plan["run_dir"]), extractor=lambda: FakeModel(seen), judge=lambda: FakeModel(seen),
                          capture=PAGES.__getitem__, seed=seed, workers=2, set_root=tmp, progress=None)
    return Path(plan["run_dir"]), seen, summary


def _regrade(run_dir, tmp, seed=7):
    """Grade again after a cell changed, as the report asks when a valuation went stale."""
    seen: list[dict] = []
    return G.grade_run(run_dir, extractor=lambda: FakeModel(seen), judge=lambda: FakeModel(seen),
                       capture=PAGES.__getitem__, seed=seed, workers=2, set_root=tmp, progress=None)


# -- catalog and profiles --------------------------------------------------


def test_shipped_set_and_profiles_load():
    iset, shared = load_set("software-factories-2026-11"), load_shared()
    assert len(iset.questions) == 24 and iset.context
    profiles = load_profiles()
    runnable = {k for k, p in profiles.items() if p.runnable}
    assert {"exa.search", "exa.research", "parallel.search", "tavily.research", "brave.search",
            "brave.research", "firecrawl.search", "perplexity.research"} <= runnable
    assert profiles["claude-native.search"].runnable and profiles["codex-native.search"].runnable
    assert "exa.research.xhigh" not in profiles  # variants are opt-in
    assert set(load_profiles(["exa"])) == {"exa.research", "exa.search"}
    every = load_profiles(["exa", "parallel", "tavily", "brave", "firecrawl", "perplexity", "exa.research.xhigh",
                           "parallel.research.pro", "tavily.research.mini", "exa.search.std"])
    assert every["brave.research"].credential == "brave-answers"
    assert every["exa.search"].headers["Exa-Beta"].startswith("dynamic-highlights")
    assert every["exa.research"].poll["stop"][0] == "POST"
    for profile in every.values():
        for question in (iset.questions[0], iset.questions[-1]):
            values = placeholders(question, profile, shared, date(2026, 11, 11), writer=WRITTEN,
                                  extractor_model="m")
            request_body(profile, question, values)  # raises on any unresolved slot


def test_profile_validation_and_rendering(tmp_path):
    base = {"arm": "exa", "operation": "search", "endpoint": "POST https://api.exa.ai/search",
            "headers": {"x-api-key": "<EXA_API_KEY>"}, "params": {"query": "{{QUERY}}"},
            "est_cost_usd_per_question": 0.01}
    for bad in ({"params": {"query": "fixed"}}, {"kind": "list"}, {"arm": "Acme!"},
                {"est_cost_usd_per_question": -1}, {"async": {"poll_endpoint": "GET https://x/runs"}},
                {"post_steps": [{"op": "fetch", "endpoint": "POST https://x", "params": {}}]}):
        with pytest.raises(InsightError):
            parse_profile({**base, **bad}, "test")
    assert not parse_profile({**base, "endpoint": "claude -p"}, "t").runnable
    assert not parse_profile({**base, "headers": {"x-api-key": "<UNKNOWN_API_KEY>"}}, "t").runnable
    (tmp_path / "wrong.json").write_text(json.dumps(base))
    with pytest.raises(InsightError, match="file name"):
        load_profiles(directory=tmp_path)
    assert render({"q": ["{{QUERY}}", "{{KW...}}"], "kw": "{{KW}}", "s": "x {{QUERY}}"},
                  {"QUERY": "Q", "KW": ["a", "b"]}) == {"q": ["Q", "a", "b"], "kw": ["a", "b"], "s": "x Q"}
    assert apply_overlay({"messages": [{"content": "brief"}], "a": {"b": 1}},
                         {"messages[0].content_suffix": "Since X.", "a.c": {"d": 2}}) == {
        "messages": [{"content": "brief\n\nSince X."}], "a": {"b": 1, "c": {"d": 2}}}
    _set(tmp_path)
    exa = load_profiles(directory=_profiles(tmp_path / "p"))["exa.search"]
    shared = load_shared(tmp_path / "p" / "profiles")
    fresh = {"id": "Q", "text": "Q?", "freshness_days": 10}
    body = request_body(exa, fresh, placeholders(fresh, exa, shared, date(2026, 11, 11)))
    assert body == {"query": "Q?", "numResults": 10, "startPublishedDate": "2026-11-01T00:00:00.000Z"}


# -- run, spend caps, resume, credentials ----------------------------------


def test_run_records_cells_and_never_writes_a_key(tmp_path):
    transport = Transport()
    plan, summary = _run(tmp_path, transport=transport)
    run_dir = Path(plan["run_dir"])
    assert summary["status_counts"] == {"ok": 6}
    exa = read_json(run_dir / "cells" / "Q1" / "exa.search.json")
    assert exa["cost"]["usd"] == 0.015 and exa["cost"]["basis"] == "measured"
    assert [
        call["response"]["costDollars"]["total"] for call in exa["cost"]["usage"]
    ] == [0.012, 0.003]
    assert exa["request"]["body"] == {"query": "How do background coding agents work?", "numResults": 10}
    assert exa["request"]["headers"] == {"x-api-key": "<EXA_API_KEY>", "Exa-Beta": "dyn"}
    assert [i["url"] for i in exa["items"]] == ["https://a.example/1", "https://b.example/2"]
    page = PAGES["https://a.example/1"] + LONG
    assert exa["items"][0]["page_text"] == "\n".join(
        " ".join(line.split()) for line in page.splitlines() if line.strip()
    )
    assert "page_text" not in exa["items"][1]
    assert exa["notices"] == ["site: operator dropped"]
    sent = next(c for c in transport.calls if c[1] == "https://api.exa.ai/search")
    assert sent[2] == {"x-api-key": "sk-exa-SECRET", "Exa-Beta": "dyn"}
    assert read_json(run_dir / "cells" / "Q1" / "tavily.search.json")["cost"]["usd"] == pytest.approx(0.016)
    par = read_json(run_dir / "cells" / "Q2" / "parallel.research.json")
    assert par["status"] == "ok" and par["response"]["output"]["content"].startswith("Kiro")
    assert par["cost"]["basis"] == "estimate" and par["request"]["body"]["input"].startswith("Research question:")
    written = "".join(p.read_text() for p in run_dir.rglob("*.json"))
    assert all(secret not in written for secret in KEYS.values())
    assert "<redacted:credential>" in written
    assert read_json(run_dir / "manifest.json")["profiles"]["exa.search"]["unverified"] == [
        "contents.highlights.dynamic"]


def test_query_writer_runs_once_and_feeds_only_its_arms(tmp_path):
    rejected = _plan(tmp_path, arms=["parallel.search"])
    with pytest.raises(InsightError, match="query-writer"):
        run(rejected)
    assert not (Path(rejected["run_dir"]) / "manifest.json").exists()
    calls: list[dict] = []

    def writer():
        def model(payload):
            calls.append(payload)
            return WRITTEN
        return model

    plan, summary = _run(tmp_path, arms=["parallel.search"], writer=writer, extractor_model="m-1")
    assert summary["status_counts"] == {"ok": 2} and len(calls) == 2
    assert "How do background coding agents work?" in calls[0]["instructions"]
    run_dir = Path(plan["run_dir"])
    assert read_json(run_dir / "query-writer" / "Q1.json")["keyword_queries"] == WRITTEN["keyword_queries"]
    cell = read_json(run_dir / "cells" / "Q1" / "parallel.search.json")
    assert cell["request"]["body"] == {
        "objective": WRITTEN["objective"],
        "search_queries": WRITTEN["keyword_queries"],
        "client_model": "m-1",
    }
    assert cell["items"][0]["page_text"] == PAGES["https://b.example/2"].strip()
    _run(tmp_path, arms=["parallel.search"], writer=writer)  # resume: no rewrite
    assert len(calls) == 2


def test_failed_resume_precondition_keeps_manifest(tmp_path):
    plan, _ = _run(tmp_path, arms=["exa.search"], question_ids=["Q1"])
    manifest_path = Path(plan["run_dir"]) / "manifest.json"
    original = manifest_path.read_bytes()
    rejected = _plan(
        tmp_path, arms=["parallel.search"], question_ids=["Q2"], max_usd=99
    )
    with pytest.raises(InsightError, match="query-writer"):
        run(rejected)
    assert manifest_path.read_bytes() == original


def test_resume_skips_complete_cells_and_retries_the_rest(tmp_path):
    plan, first = _run(tmp_path, transport=Transport(fail_query="changed"))
    assert first["status_counts"] == {"ok": 3, "rate_limited": 3}
    again = Transport()
    plan, second = _run(tmp_path, transport=again)
    assert second["status_counts"] == {"ok": 3}
    assert again.calls and not any("background coding" in json.dumps(c[3]) for c in again.calls if c[3])
    assert all(c["done"] for c in _plan(tmp_path)["cells"])
    profile = tmp_path / "profiles" / "exa.search.json"
    profile.write_text(profile.read_text().replace('"numResults": 10', '"numResults": 5'))
    with pytest.raises(InsightError, match="changed since run"):
        run(_plan(tmp_path), transport=Transport(), resolver=CredentialResolver(environ=KEYS), progress=None)


def test_spend_caps(tmp_path):
    ledger = Ledger(tmp_path / "ledger.json", max_usd=1.0, arm_caps={"a": 0.3})
    assert ledger.reserve("a", 0.2) and not ledger.reserve("a", 0.2)
    ledger.settle("a", 0.2, 0.25)
    assert not ledger.reserve("a", 0.1) and ledger.reserve("b", 0.7) and not ledger.reserve("b", 0.1)
    assert Ledger(tmp_path / "ledger.json", max_usd=1, arm_caps={}).spent == {"a": 0.25}
    with pytest.raises(InsightError, match="exceeds --max-usd"):
        _run(tmp_path, max_usd=0.05)
    # A measured overrun ($0.015 against a $0.01 estimate) stops the arm at its cap.
    plan, summary = _run(tmp_path, arms=["exa.search"], arm_max_usd=0.02)
    assert summary["status_counts"] == {"ok": 1, "skipped_cap": 1}
    assert summary["spent_usd"] == {"exa.search": 0.015}


def test_missing_credential_is_recorded_not_raised(tmp_path):
    plan = _plan(tmp_path, arms=["exa.search"])
    out = run(plan, transport=Transport(), resolver=CredentialResolver(environ={"SEW_ENV_FILE": "/nonexistent"}),
              progress=None)
    assert out["status_counts"] == {"unavailable": 2} and out["spent_usd_total"] == 0


def test_research_run_stopped_at_its_frozen_timeout_keeps_partial_output(tmp_path):
    profile = parse_profile({
        "arm": "exa", "operation": "research", "endpoint": "POST https://api.exa.ai/agent/runs",
        "headers": {"x-api-key": "<EXA_API_KEY>"}, "params": {"query": "{{RESEARCH_BRIEF}}"},
        "est_cost_usd_per_question": 0.5,
        "async": {"poll_endpoint": "GET https://api.exa.ai/agent/runs/{id}", "interval_s": 10, "timeout_s": 25,
                  "on_timeout": "POST https://api.exa.ai/agent/runs/{id}/stop (keeps results)"}}, "t")
    ticks = iter(range(0, 1000, 10))
    stopped: list[str] = []

    class Slow:
        def request(self, method, url, *, headers, json_body, timeout_seconds):
            if url.endswith("/stop"):
                stopped.append(url)
                return HttpResponse(200, {})
            if method == "POST":
                return HttpResponse(200, {"id": "run_9", "status": "running"})
            done = bool(stopped)
            return HttpResponse(200, {"id": "run_9", "status": "cancelled" if done else "running",
                                      "costDollars": {"total": 0.5},
                                      "output": {"text": "Partial: Kiro uses spec files."} if done else None})

    question = {"id": "Q", "text": "Q?"}
    values = placeholders(question, profile, load_shared(), date(2026, 11, 11))
    record = execute_cell(profile, question, values=values, transport=Slow(),
                          resolver=CredentialResolver(environ=KEYS), sleep=lambda s: None,
                          clock=lambda: next(ticks))
    assert stopped == ["https://api.exa.ai/agent/runs/run_9/stop"]
    assert record["status"] == "ok" and record["stopped_at_timeout"]
    assert record["response"]["output"]["text"].startswith("Partial") and record["cost"]["usd"] == 0.5


def test_exa_adapter_drops_deprecated_type_and_counts_notices():
    units = make_provider("exa")._cost_metadata(
        {"resolvedSearchType": "", "notices": ["n"], "warnings": ["a", "b"], "requestId": "r"})["provider_units"]
    assert units == {"notices_count": 1, "warnings_count": 2, "request_id": "r"}


def test_cli_dry_run_makes_no_calls(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("SEW_STATE_ROOT", str(tmp_path))
    assert main(["insight", "run", "--set", "software-factories-2026-11", "--arms", "exa,tavily.search",
                 "--questions", "Q01,Q24", "--dry-run"]) == 0
    view = json.loads(capsys.readouterr().out)
    assert view["cells_planned"] == 6 and view["fits_cap"] and not (tmp_path / "insight").exists()
    assert "contents.highlights.dynamic" in view["unverified_fields"]["exa.search"]
    monkeypatch.delenv("SEW_HARNESS_LIVE", raising=False)
    assert main(["insight", "run", "--set", "software-factories-2026-11", "--questions", "Q01"]) == 2


# -- grading: clustering, blinding, verification ---------------------------


def test_clustering_merges_duplicates_and_confirmed_pairs():
    claims = [{"id": "x#1", "text": "Stripe Minions merge 1300 PRs weekly."},
              {"id": "y#1", "text": "Stripe Minions merge 1300 PRs weekly"},
              {"id": "y#2", "text": "Stripe's Minions merge 1300 PRs each week, weekly"},
              {"id": "z#1", "text": "Goose is an open source agent."}]
    seen: list[dict] = []
    groups, checked = G.cluster_claims(FakeModel(seen), claims, rng=random.Random(1), arm_ids=["x.search"])
    assert groups == [["x#1", "y#1", "y#2"], ["z#1"]]
    assert checked == 1 and len(seen) == 1  # the exact duplicate needed no model call


def test_grade_inherits_explicit_run_model_call_budget(tmp_path):
    plan, _ = _run(tmp_path, max_model_calls=0)
    seen = []
    summary = G.grade_run(
        Path(plan["run_dir"]), extractor=lambda: FakeModel(seen), judge=lambda: FakeModel(seen),
        capture=PAGES.__getitem__, workers=1, set_root=tmp_path, progress=None,
    )
    assert summary["errors"]
    assert all("grading reached --max-model-calls (0)" in error for error in summary["errors"])
    assert not seen


def test_blinding_and_seeded_order(tmp_path):
    run_dir, seen, summary = _graded(tmp_path)
    assert summary["model_calls"] == len(seen)
    assert summary["errors"] == []
    extract = [p for p in seen if "sources" in p]
    assert any(p["vendor_notices"] == ["site: operator dropped"] for p in extract)
    assert not any("internal" in json.dumps(p) for p in extract)  # vendor warnings never reach the model
    judged = [p for p in seen if "sources" not in p]
    assert judged and all(not re.search(r"\b(exa|tavily|parallel)\b", json.dumps(p)) for p in judged)
    values = [p for p in seen if p["instructions"] == G.VALUE]
    assert values and all("http" not in json.dumps(p) for p in values)
    with pytest.raises(BlindingError):
        G.assert_blind({"findings": [{"text": "from exa.search"}]}, ["exa.search"])
    with pytest.raises(BlindingError):
        G.assert_blind({"arm": "x"}, [])
    assert G.redact_brands("Perplexity found it", ["perplexity"], keep="") == "[search vendor] found it"
    assert G.redact_brands("Perplexity found it", ["perplexity"], keep="about Perplexity") == "Perplexity found it"
    _, seen2, _ = _graded(tmp_path / "again")
    order = sorted([f["text"] for f in p["findings"]] for p in values)  # workers interleave questions
    assert order == sorted([f["text"] for f in p["findings"]] for p in seen2 if p["instructions"] == G.VALUE)


def test_regrade_is_resumable(tmp_path):
    run_dir, seen, _ = _graded(tmp_path)
    more: list[dict] = []
    G.grade_run(run_dir, extractor=lambda: FakeModel(more), judge=lambda: FakeModel(more),
                capture=PAGES.__getitem__, set_root=tmp_path, progress=None)
    assert more == []
    with pytest.raises(InsightError, match="seed"):
        G.grade_run(run_dir, extractor=lambda: FakeModel(more), judge=lambda: FakeModel(more), seed=8,
                    set_root=tmp_path, progress=None)


def test_excerpt_keeps_matching_paragraphs():
    page = "\n".join(["filler words here"] * 5000 + ["Minions merge 1300 PRs weekly"])
    cut = G.excerpt(page, ["Minions merge 1300 PRs"], limit=500)
    assert "1300" in cut and len(cut) <= 500


# -- scoring and report ----------------------------------------------------


def test_strict_credit_unique_and_report(tmp_path):
    run_dir, _, _ = _graded(tmp_path)
    paths = write_report(run_dir, set_root=tmp_path)
    assert Path(paths["summary"]).parent == run_dir / "report"
    summary = read_json(Path(paths["summary"]))
    m = {arm: {k: v["value"] for k, v in metrics.items()} for arm, metrics in summary["metrics"].items()}
    # Stripe (3) is shared by exa and tavily; Devin (2) is exa's alone; Tavily's Goose claim is
    # unsupported on its own page; Kiro (2) is the research arm's alone. Two questions.
    assert (m["exa.search"]["weighted"], m["exa.search"]["unique_insights"]) == (10, 2)
    assert (m["tavily.search"]["weighted"], m["tavily.search"]["unique_insights"]) == (6, 0)
    assert (m["parallel.research"]["weighted"], m["parallel.research"]["unique_insights"]) == (4, 2)
    assert m["tavily.search"]["unsupported_rate"] == 0.5 and m["exa.search"]["unsupported_rate"] == 0.0
    assert summary["metrics"]["tavily.search"]["unsupported_rate"]["n"] == 4
    assert summary["metrics"]["exa.search"]["weighted"]["n"] == 2
    lo, hi = summary["metrics"]["exa.search"]["weighted"]["ci95"]
    assert lo <= 10 <= hi
    assert summary["pool"]["weighted"] == 14 and m["exa.search"]["share_of_pool"] == pytest.approx(10 / 14, abs=1e-4)
    assert [g["arm"] for g in summary["greedy"]] == ["exa.search", "parallel.research", "tavily.search"]
    assert [g["added_weighted"] for g in summary["greedy"]] == [10, 4, 0]
    ov = summary["overlap"]
    assert ov["matrix"][ov["arms"].index("exa.search")][ov["arms"].index("tavily.search")] == 2
    q1 = summary["questions"][0]
    assert q1["winners"] == ["exa.search"] and q1["text"] == "How do background coding agents work?"
    stripe = next(c for c in q1["clusters"] if c["value"] == 3)
    assert stripe["credited"] == ["exa.search", "tavily.search"] and not stripe["unique"]
    goose = next(c for c in q1["clusters"] if c["found_by"] == ["tavily.search"])
    assert goose["credited"] == [] and goose["claims"][0]["verdict"] == "unsupported"
    assert m["exa.search"]["cost_per_unique_insight"] == pytest.approx(0.015)
    report = Path(paths["report"]).read_text()
    for heading in ("## Read this first", "## Arms", "## If you could only buy k", "## Overlap",
                    "## Unique insights", "## Per question", "## Is the lead real?", "## Profiles", "## Raw data"):
        assert heading in report
    assert "n = 2 questions" in report and "`contents.highlights.dynamic`" in report
    assert "[cell](../cells/Q1/exa.search.json)" in report
    history = read_json(Path(paths["history"]))
    assert list(history["runs"]) == [summary["run"]["run_id"]]


def test_statistics():
    assert sign_test(5, 0) == pytest.approx(0.0625) and sign_test(0, 0) == 1.0
    assert sign_test(3, 3) == 1.0
    assert holm([0.01, 0.04, 0.03]) == pytest.approx([0.03, 0.06, 0.06])
    lo, hi = bootstrap_ci([1, 2, 3, 0], seed=1)
    assert (lo, hi) == bootstrap_ci([1, 2, 3, 0], seed=1) and 0 <= lo <= 6 <= hi <= 12


def test_frozen_group_pairs_only_jointly_scored_questions(tmp_path):
    from sew.insight.report import render as render_report
    from sew.insight.run import write_json

    run_dir, _, _ = _graded(tmp_path)
    manifest_path = run_dir / "manifest.json"
    manifest = read_json(manifest_path)
    manifest["baseline"] = {"tavily.search": {"live_arm": "exa.search"}}
    write_json(manifest_path, manifest)
    cell_path = run_dir / "cells/Q2/tavily.search.json"
    write_json(cell_path, {**read_json(cell_path), "status": "empty"})
    _regrade(run_dir, tmp_path)
    bundle = write_report(run_dir, set_root=tmp_path)
    summary = read_json(Path(bundle["summary"]))
    (pair,) = summary["paired_tests"]
    assert (pair["leader"], pair["other"], pair["questions"]) == (
        "exa.search",
        "tavily.search",
        ["Q1"],
    )
    assert pair["coverage_excluded"] == {"exa.search": 0, "tavily.search": 1}
    assert "### Frozen 2026-11" in Path(bundle["report"]).read_text()
    summary.pop("method_versions")
    assert "### Frozen 2026-11" in render_report(summary)
    assert "### Frozen 2026-11" in render_report({**summary, "method_versions": None})


def test_entirely_uncited_arm_explains_zero_on_report_and_site(tmp_path, monkeypatch):
    from sew.insight.dashboard import render_dashboard
    from sew.insight.report import (
        NO_SOURCE_NOTE,
        arm_note,
        render as render_report,
        score,
    )
    run_dir, _, _ = _graded(tmp_path)
    for path in (run_dir / "grading" / "extract").glob("*/parallel.research.json"):
        doc = read_json(path)
        for claim in doc["claims"]:
            claim["url"] = None
        path.write_text(json.dumps(doc))
    summary = score(run_dir, set_root=tmp_path)
    arm = next(a for a in summary["arms"] if a["arm_id"] == "parallel.research")
    assert arm["counts"]["claims"] > 0
    assert arm["counts"]["uncited"] == arm["counts"]["claims"]
    assert summary["metrics"]["parallel.research"]["weighted"]["value"] == 0
    assert arm["note"] == NO_SOURCE_NOTE
    assert arm_note(arm) == NO_SOURCE_NOTE  # no duplication on repeated rendering
    assert arm_note({"counts": {"claims": 0, "uncited": 0}}) == ""
    assert arm_note({"counts": {"claims": 2, "uncited": 1}}) == ""
    assert arm_note({"counts": {"claims": 2, "uncited": 0, "unsupported": 2}}) == ""
    assert arm_note({**arm, "note": "Imported."}) == "Imported. " + NO_SOURCE_NOTE

    # Older summaries may have no note yet; renderers still derive it from counts.
    arm["note"] = None
    summary["corrections"] = ["2026-11-14: Explain the unchanged zero."]
    report = render_report(summary)
    assert NO_SOURCE_NOTE in next(
        line
        for line in report.splitlines()
        if line.startswith("| parallel.research |")
        or line.startswith("| parallel.research —")
    )
    assert "## Corrections\n\n- 2026-11-14:" in report
    dashboard = render_dashboard(summary)
    row = re.search(
        r'<li data-kind="research">.*?parallel\.research.*?</li>', dashboard, re.S
    ).group()
    assert NO_SOURCE_NOTE in row
    assert "<h2>Corrections</h2>" in dashboard
    assert 'class="corrections readfirst" aria-label="Corrections"' in dashboard
    assert (
        "esc(ARMS[x].note)" in dashboard
    )  # the interactive leaderboard also displays the note
    assert arm["note"] is None  # rendering does not mutate its input

    monkeypatch.syspath_prepend(str(MODULE_ROOT / "scripts"))
    from searchlight_site.pages import studies_page

    page = studies_page(
        [
            {
                "name": "2026-11-14-synthetic",
                "page": "study-synthetic.html",
                "summary": summary,
            }
        ]
    )
    row = next(
        r for r in page.split("</li>") if "parallel.research" in r and 'class="nm"' in r
    )
    assert NO_SOURCE_NOTE in row


def test_report_preserves_corrections_on_rescore(tmp_path):
    from sew.insight.publish import publish
    from sew.insight.report import score

    run_dir = _reported(tmp_path)
    summary_path = run_dir / "report" / "summary.json"
    summary = read_json(summary_path)
    corrections = [
        "2026-11-14: Explain the unchanged zero.",
        "2026-11-14 — Existing published notes also remain valid.",
    ]
    summary["corrections"] = corrections
    # Only editorial notes carry over; an obsolete metric must be recomputed.
    summary["metrics"]["exa.search"]["weighted"]["value"] = -999
    summary_path.write_text(json.dumps(summary))
    rescored = score(run_dir, set_root=tmp_path)
    assert rescored["corrections"] == corrections
    assert rescored["metrics"]["exa.search"]["weighted"]["value"] == 10
    write_report(run_dir, set_root=tmp_path)
    assert read_json(summary_path)["corrections"] == corrections
    assert corrections[0] in (run_dir / "report" / "REPORT.md").read_text()
    assert corrections[0] in (run_dir / "report" / "dashboard.html").read_text()
    first = {p.name: p.read_bytes() for p in (run_dir / "report").iterdir()}
    write_report(run_dir, set_root=tmp_path)
    assert {p.name: p.read_bytes() for p in (run_dir / "report").iterdir()} == first
    published = tmp_path / "reports" / "2026-11-14-corrected-insight"
    publish(run_dir, published, set_root=tmp_path)
    assert read_json(published / "summary.json")["corrections"] == corrections


@pytest.mark.parametrize("correction", ["", "Undated correction", "2026-11-14: "])
def test_report_rejects_invalid_corrections_without_overwriting(tmp_path, correction):
    from sew.insight.report import write_bundle

    run_dir = _reported(tmp_path)
    directory = run_dir / "report"
    summary = read_json(directory / "summary.json")
    summary["corrections"] = [correction]
    first = {p.name: p.read_bytes() for p in directory.iterdir()}
    with pytest.raises(InsightError, match="corrections"):
        write_bundle(directory, summary)
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == first


def test_a_failed_model_step_is_reported_and_retried_later(tmp_path):
    plan, _ = _run(tmp_path)
    broken = lambda: (lambda payload: {"nonsense": True})  # noqa: E731
    summary = G.grade_run(Path(plan["run_dir"]), extractor=broken, judge=broken, capture=PAGES.__getitem__,
                          seed=1, set_root=tmp_path, progress=None)
    assert len(summary["errors"]) == 6 and all(e.split(":")[0].count("/") == 1 for e in summary["errors"])
    assert not list((Path(plan["run_dir"]) / "grading" / "extract").glob("*/*.json"))


# -- imported arms ---------------------------------------------------------

CAVEAT = "freeform research brief mapped to questions afterwards; not posed each question verbatim"


def _claims_file(tmp, rows):
    path = tmp / "claims.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def _snapshot(run_dir):
    return {p.relative_to(run_dir): p.read_bytes() for p in (run_dir / "cells").rglob("*.json")}


@pytest.mark.parametrize("version", [None, "insight-run-v2", "insight-run-v3"])
def test_import_adds_an_arm_without_touching_other_cells(tmp_path, capsys, monkeypatch, version):
    import sew.insight.importer as importer

    monkeypatch.setattr(importer, "load_set", lambda set_id, root=None: load_set(set_id, tmp_path))
    plan, _ = _run(tmp_path)
    run_dir = Path(plan["run_dir"])
    manifest_path = run_dir / "manifest.json"
    manifest = read_json(manifest_path)
    if version is None:
        manifest.pop("version")
    else:
        manifest["version"] = version
    manifest_path.write_text(json.dumps(manifest))
    before = _snapshot(run_dir)
    claims = _claims_file(tmp_path, [
        {"qid": "Q1", "claim": "Kiro uses spec files.", "source_url": "https://d.example/4", "retrieved_via": "WebFetch"},
        {"qid": "Q1", "claim": "Devin runs in a sandbox VM.", "source_url": "https://b.example/2",
         "retrieved_via": "WebSearch"}])
    assert main(["insight", "import", "--run", run_dir.name, "--state-root", str(tmp_path / "state"),
                 "--arm", "claude-native.agent", "--claims", str(claims), "--label", "Claude Code native search",
                 "--note", CAVEAT]) == 0
    assert json.loads(capsys.readouterr().out)["questions"] == ["Q1"]
    entry = read_json(run_dir / "manifest.json")["profiles"]["claude-native.agent"]
    assert entry["imported"] and entry["label"] == "Claude Code native search" and entry["note"] == CAVEAT
    assert entry["cost_basis"] == "unknown" and len(entry["source_sha256"]) == 64
    cell = read_json(run_dir / "cells" / "Q1" / "claude-native.agent.json")
    assert cell["version"] == (version or "insight-run-v2")
    assert cell["status"] == "ok" and cell["response"].startswith("Kiro uses spec files.\nSource: https://d.example/4")
    assert not (run_dir / "cells" / "Q2" / "claude-native.agent.json").exists()
    after = _snapshot(run_dir)
    assert {k: v for k, v in after.items() if "claude-native" not in str(k)} == before


def test_import_refusals(tmp_path):
    from sew.insight.importer import import_arm

    plan, _ = _run(tmp_path)
    run_dir = Path(plan["run_dir"])
    ok = [{"qid": "Q1", "claim": "c", "source_url": "https://d.example/4"}]
    common = dict(claims_path=_claims_file(tmp_path, ok), label="x", set_root=tmp_path,
                  profile_dir=tmp_path / "profiles")
    for arm in ("exa.search", "parallel.search", "Bad Arm"):  # in the run, a profile file, malformed
        with pytest.raises(InsightError):
            import_arm(run_dir, arm_id=arm, **common)
    common["claims_path"] = _claims_file(tmp_path, ok + [{"qid": "Q9", "claim": "c", "source_url": "https://x.example"}])
    with pytest.raises(InsightError, match="not in set"):
        import_arm(run_dir, arm_id="claude-native.agent", **common)
    assert not list((run_dir / "cells").glob("*/claude-native.agent.json"))
    assert "claude-native.agent" not in read_json(run_dir / "manifest.json")["profiles"]


def test_imported_arm_is_regraded_and_marked_in_the_report(tmp_path):
    from sew.insight.importer import import_arm

    plan, _ = _run(tmp_path)
    run_dir = Path(plan["run_dir"])
    claims = _claims_file(tmp_path, [{"qid": "Q1", "claim": "Kiro uses spec files.", "source_url": "https://d.example/4"}])
    import_arm(run_dir, arm_id="claude-native.agent", claims_path=claims, label="Claude Code native search",
               note=CAVEAT, usd=1.2, set_root=tmp_path, profile_dir=tmp_path / "profiles")
    seen: list[dict] = []
    G.grade_run(run_dir, extractor=lambda: FakeModel(seen), judge=lambda: FakeModel(seen),
                capture=PAGES.__getitem__, seed=3, set_root=tmp_path, progress=None)
    assert any(p.get("answer") and "Kiro" in p["answer"] for p in seen)
    summary = read_json(Path(write_report(run_dir, set_root=tmp_path)["summary"]))
    arm = next(a for a in summary["arms"] if a["arm_id"] == "claude-native.agent")
    m = {k: v["value"] for k, v in summary["metrics"]["claude-native.agent"].items()}
    assert arm["imported"] and arm["note"] == CAVEAT and m["insights"] == 1 and m["unique_insights"] == 0
    assert m["cost_usd"] == 1.2 and m["latency_p50_ms"] is None
    assert summary["metrics"]["parallel.research"]["unique_insights"]["value"] == 1  # Q1's Kiro is now shared
    assert summary["imported"][0]["cost_basis"] == "reported"
    assert any(CAVEAT in c for c in summary["caveats"])
    report = (run_dir / "report" / "REPORT.md").read_text()
    assert "| claude-native.agent (imported) |" in report and f"Caveat: {CAVEAT}" in report
    dashboard = (run_dir / "report" / "dashboard.html").read_text()
    data = re.search(
        r'<script type="application/json" id="data">(.*?)</script>', dashboard, re.S
    )
    assert any(a.get("imported") is True for a in json.loads(data.group(1))["arms"])
    # Re-import with no Q1 claims replaces only this arm's cells.
    import_arm(run_dir, arm_id="claude-native.agent", label="again", set_root=tmp_path,
               profile_dir=tmp_path / "profiles",
               claims_path=_claims_file(tmp_path, [{"qid": "Q2", "claim": "c", "source_url": "https://d.example/4"}]))
    assert sorted(p.parent.name for p in (run_dir / "cells").glob("*/claude-native.agent.json")) == ["Q2"]


# -- result bundle, dashboard and publication ------------------------------


def _reported(tmp):
    run_dir, _, _ = _graded(tmp)
    write_report(run_dir, set_root=tmp)
    return run_dir


def _links(value):
    if isinstance(value, dict):
        for k, v in value.items():
            if k == "links":
                yield from (x for x in (v.values() if isinstance(v, dict) else v) if x)
            else:
                yield from _links(v)
    elif isinstance(value, list):
        for v in value:
            yield from _links(v)


def test_summary_matches_its_schema_and_every_link_resolves(tmp_path):
    from sew.insight.report import load_schema, validate

    run_dir = _reported(tmp_path)
    summary = read_json(run_dir / "report" / "summary.json")
    assert summary["schema_version"] == 3 and validate(summary, load_schema()) == []
    broken = json.loads(json.dumps(summary))
    del broken["run"]["seed"]
    broken["metrics"]["exa.search"]["weighted"]["n"] = "two"
    assert len(validate(broken, load_schema())) == 2
    links = list(_links(summary))
    assert len(links) > 50 and all((run_dir / "report" / link).resolve().is_file() for link in links)
    claim = summary["questions"][0]["clusters"][0]["claims"][0]
    assert set(claim["links"]) == {"cell", "extract", "verify", "page"} and claim["links"]["page"]


def test_report_bundle_is_stable(tmp_path):
    run_dir = _reported(tmp_path)
    first = {p.name: p.read_bytes() for p in (run_dir / "report").iterdir()}
    write_report(run_dir, set_root=tmp_path)
    assert {p.name: p.read_bytes() for p in (run_dir / "report").iterdir()} == first


def test_dashboard_is_self_contained(tmp_path):
    run_dir = _reported(tmp_path)
    html = (run_dir / "report" / "dashboard.html").read_text()
    data = re.search(r'<script type="application/json" id="data">(.*?)</script>', html, re.S)
    assert json.loads(data.group(1)) == read_json(run_dir / "report" / "summary.json")
    shell = html.replace(data.group(0), "")
    assert not re.search(r"https?://", shell)  # only data links, never fonts, scripts or trackers
    assert not re.search(r"<(link|img|iframe)\b|\bsrc=|@import|fetch\(|XMLHttpRequest", shell)
    for view in ("Leaderboard", "Unique", "Overlap", "Best combination", "Cost", "Questions", "Claims", "Files"):
        assert f'label:"{view}"' in shell
    assert re.search(r"prefers-color-scheme:\s*dark", shell) and 'role="tablist"' in shell and "aria-sort" in shell
    assert 'class="digest"' in shell and 'class="finish"' in shell  # the photo finish reads without JavaScript
    assert "<" not in data.group(1)  # JSON must escape < as \u003c to prevent script breakout.


def test_dashboard_data_edits_have_small_diffs(tmp_path, monkeypatch):
    from sew.insight.dashboard import render_dashboard

    summary = read_json(_reported(tmp_path) / "report" / "summary.json")
    claim = summary["questions"][0]["clusters"][0]["claims"][0]
    claim["text"] = (
        "A synthetic claim with </script>, café, \u2028, \u2029, \u0085 and a newline.\nStill one value."
    )
    before = render_dashboard(summary)
    data = re.search(
        r'<script type="application/json" id="data">(.*?)</script>', before, re.S
    )
    compact = json.dumps(
        summary, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    assert json.loads(data.group(1)) == json.loads(compact)
    assert "<" not in data.group(1)
    assert max(len(line.encode("utf-8")) for line in before.split("\n")) <= 16 * 1024

    claim["text"] = "A changed synthetic claim."
    after = render_dashboard(summary)
    changed = [
        line
        for line in difflib.unified_diff(before.split("\n"), after.split("\n"), n=0)
        if line.startswith(("-", "+")) and not line.startswith(("---", "+++"))
    ]
    assert 0 < len(changed) <= 5
    assert max(len(line.encode("utf-8")) for line in after.split("\n")) <= 16 * 1024

    monkeypatch.syspath_prepend(str(MODULE_ROOT / "scripts"))
    from searchlight_site.pages import study_page

    hosted = study_page(
        {
            "name": "synthetic",
            "page": "study-synthetic.html",
            "dashboard": before,
            "summary": summary,
        }
    )
    hosted_data = re.search(
        r'<script type="application/json" id="data">(.*?)</script>', hosted, re.S
    )
    assert hosted_data.group(1) == data.group(1)
    assert (
        before[
            before.index('<script type="application/json" id="data">') : before.rindex(
                "</body>"
            )
        ]
        in hosted
    )


def test_publish_bundle_is_sanitized_and_passes_the_report_checks(tmp_path):
    import importlib.util
    from sew.insight.publish import publish
    from sew.insight.queries import validate_writer_reply
    from sew.insight.run import write_json

    run_dir = _reported(tmp_path)
    rejected = "site:example.test /Users/researcher/private/synthetic.txt"
    writer = validate_writer_reply({
        **WRITTEN, "keyword_queries": [*WRITTEN["keyword_queries"], rejected],
    })
    writer_path = run_dir / "query-writer" / "Q1.json"
    write_json(writer_path, writer)
    root = tmp_path / "repo"
    (root / "reports" / "old").mkdir(parents=True)
    (root / "reports" / "old" / "REPORT.md").write_text("# Old\n")
    (root / "reports" / "README.md").write_text("# Reports\n\n- [Old](old/REPORT.md): a study.\n\nMore text.\n")
    to = root / "reports" / "2026-11-11-demo-insight"
    out = publish(run_dir, to, set_root=tmp_path)
    names = {p.relative_to(to).as_posix() for p in to.rglob("*") if p.is_file()}
    assert {"REPORT.md", "summary.json", "dashboard.html", "methodology.md", "reproduce.md",
            f"set/{SET_ID}.json", "profiles/_shared.json", "profiles/exa.search.json",
            "data/manifest.json", "data/ledger.json", "data/cells/Q1/exa.search.json"} <= names
    assert not any(n.startswith("data/grading/pages") for n in names) and out["files"] == len(names)
    text = "".join(p.read_text() for p in to.rglob("*") if p.is_file())
    public_writer = read_json(to / "data/query-writer/Q1.json")
    assert rejected in writer_path.read_text()
    assert rejected not in text
    assert public_writer["keyword_queries"] == writer["keyword_queries"]
    assert public_writer["dropped"] == [
        {"field": drop["field"], "index": drop["index"], "reason": drop["reason"]}
        for drop in writer["dropped"]
    ]
    assert "lorem ipsum dolor lorem" not in text and "page_text" not in text
    assert "See https://d.example/4" not in text  # the research arm's full answer body stays local
    assert all(secret not in text for secret in KEYS.values()) and "op://" not in text
    cell = read_json(to / "data/cells/Q1/exa.search.json")
    assert cell["response"]["local_only"]
    assert cell["items"] and all(
        "text" not in i and len(i["sha256"]) == 64 for i in cell["items"]
    )
    extract = read_json(to / "data/grading/extract/Q1/exa.search.json")
    assert extract["claims"][0]["source_index"] == 1
    assert extract["claims"][0]["verdict"] == "supported"
    assert extract["claims"][0]["capture_status"] == "captured"
    summary = read_json(to / "summary.json")
    from sew.insight.report import score

    replay = score(to / "data", set_root=tmp_path)
    assert replay["pool"] == summary["pool"]
    assert [q["pooled_headroom"] for q in replay["questions"]] == [
        q["pooled_headroom"] for q in summary["questions"]
    ]
    links = list(_links(summary))
    assert any(link.startswith("local-only:grading/pages/") for link in links)
    assert all((to / link).is_file() for link in links if not link.startswith("local-only:"))
    assert "(local only)" in (to / "REPORT.md").read_text()
    index = (root / "reports" / "README.md").read_text()
    assert index.count("(2026-11-11-demo-insight/REPORT.md)") == 1 and index.index("demo-insight") < index.index("More text")
    publish(run_dir, to, set_root=tmp_path)  # republish replaces the bundle, links once
    assert (root / "reports" / "README.md").read_text().count("demo-insight/REPORT.md") == 1
    spec = importlib.util.spec_from_file_location("check_reports", MODULE_ROOT / "scripts/check_reports.py")
    checks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checks)
    assert checks.check(root=root, reports=()) == []  # scrub, links and anchors, as CI runs them


def test_publish_index_line_keeps_the_glyph_convention(tmp_path):
    """In a repository with the README art, index lines start with a glyph; a published study's line does too."""
    from sew.insight.publish import publish

    run_dir = _reported(tmp_path)
    root = tmp_path / "repo"
    (root / "docs" / "readme").mkdir(parents=True)
    (root / "docs" / "readme" / "glyph-study-light.svg").write_text("<svg/>")
    (root / "reports" / "old").mkdir(parents=True)
    glyph = '<picture><img src="../docs/readme/glyph-report-light.svg" alt=""></picture> '
    (root / "reports" / "README.md").write_text(f"# Reports\n\n- {glyph}[Old](old/REPORT.md): a study.\n\nMore text.\n")
    publish(run_dir, root / "reports" / "2026-11-11-demo-insight", set_root=tmp_path)
    rows = (root / "reports" / "README.md").read_text().split("\n")
    line = next(r for r in rows if "demo-insight/REPORT.md" in r)
    assert rows.index(line) == 3 and line.startswith("- <picture>") and "glyph-study-dark.svg" in line


def test_publish_refusals(tmp_path):
    from sew.insight.publish import publish

    run_dir = _reported(tmp_path)
    with pytest.raises(InsightError, match="reports/<yyyy-mm-dd>-<slug>"):
        publish(run_dir, tmp_path / "out" / "demo", set_root=tmp_path)
    other = tmp_path / "reports" / "2026-11-11-taken"
    other.mkdir(parents=True)
    (other / "notes.md").write_text("someone else's study")
    with pytest.raises(InsightError, match="not an insight bundle"):
        publish(run_dir, other, set_root=tmp_path)


def test_sponsor_is_disclosed_and_cannot_tune_other_vendors(tmp_path):
    from sew.insight.catalog import check_sponsor

    _set(tmp_path)
    path = tmp_path / "catalogs" / "insight" / f"{SET_ID}.json"
    doc = json.loads(path.read_text())
    doc["sponsor"] = {"name": "Tavily", "products": ["tavily"], "disclosure": "Tavily paid for the API credits."}
    path.write_text(json.dumps(doc))
    run_dir = _reported(tmp_path)
    summary = read_json(run_dir / "report" / "summary.json")
    assert summary["set"]["sponsor"]["name"] == "Tavily"
    assert [a["arm_id"] for a in summary["arms"] if a["sponsor"]] == ["tavily.search"]
    assert "Sponsor disclosure" in (run_dir / "report" / "REPORT.md").read_text()
    iset = load_set(SET_ID, tmp_path)
    own = parse_profile({"arm": "tavily", "operation": "search", "requested_by": "Tavily",
                         "endpoint": "POST https://api.tavily.com/search", "headers": {"Authorization": "Bearer <TAVILY_API_KEY>"},
                         "params": {"query": "{{QUERY}}"}, "est_cost_usd_per_question": 0.01}, "t")
    check_sponsor(iset, {"tavily.search": own})
    rival = parse_profile({**own.raw, "arm": "exa", "headers": {"x-api-key": "<EXA_API_KEY>"}}, "t")
    with pytest.raises(InsightError, match="own products"):
        check_sponsor(iset, {"exa.search": rival})
    doc["sponsor"] = {"name": "Tavily"}
    path.write_text(json.dumps(doc))
    with pytest.raises(InsightError, match="disclosure"):
        load_set(SET_ID, tmp_path)


@pytest.mark.parametrize("failure", ["timeout", "server"])
def test_async_task_submission_is_not_retried_and_estimate_survives_resume(tmp_path, failure):
    class Ambiguous(Transport):
        def request(self, method, url, **kwargs):
            self.calls.append((method, url))
            if failure == "timeout":
                raise TimeoutError("response lost after task acceptance")
            return HttpResponse(503, {"error": "response lost"})

    transport = Ambiguous()
    plan, _ = _run(tmp_path, transport=transport, arms=["parallel.research"],
                   question_ids=["Q1"], max_usd=0.1, arm_max_usd=0.1)
    assert len(transport.calls) == 1
    run_dir = Path(plan["run_dir"])
    cell = read_json(run_dir / "cells/Q1/parallel.research.json")
    assert cell["status"] != "ok"
    assert cell["cost"]["usd"] == 0.1 and cell["cost"]["basis"] == "estimate"
    assert read_json(run_dir / "ledger.json")["spent"] == {"parallel.research": 0.1}
    _run(tmp_path, transport=transport, arms=["parallel.research"], question_ids=["Q1"],
         max_usd=0.1, arm_max_usd=0.1)
    assert len(transport.calls) == 1  # the cap prevents another ambiguous paid attempt


def test_reproduce_carries_recorded_broker_auth_and_models(tmp_path):
    from sew.insight.publish import _reproduce
    from sew.insight.report import score

    run_dir, _, _ = _graded(tmp_path)
    path = run_dir / "grading/grading.json"
    metadata = read_json(path)
    metadata["judge"].update(auth_source="broker", broker_provider="claude-code-corp")
    path.write_text(json.dumps(metadata))
    text = _reproduce(score(run_dir, set_root=tmp_path), read_json(run_dir / "manifest.json"))
    assert "--harness-auth broker --claude-broker-provider claude-code-corp" in text
    assert "--extractor-model" in text and "--judge-model fake-1" in text


@pytest.mark.parametrize("first", ["provider-a", "claude-code"])
def test_publish_labels_both_grading_accounts_by_identity_field(
    tmp_path,
    insight_token_pool,
    first,
):
    from sew.insight.publish import publish
    from sew.judge_transport import ClaudeUsageLimit

    insight_token_pool.providers = (first, "provider-b")
    plan, _ = _run(tmp_path)
    run_dir = Path(plan["run_dir"])
    called = []

    class PoolModel(FakeModel):
        harness_id = "claude-code"
        harness_auth = "broker"
        auth_source = "broker"
        claude_broker_provider = None
        broker_provider = None

        def __call__(self, payload):
            if payload["response_contract"] == {"ok": True}:
                return {"ok": True}
            self.broker_provider = self.claude_broker_provider
            if self.broker_provider == first and called:
                raise ClaudeUsageLimit("2099-01-01T01:00:00+00:00")
            return super().__call__(payload)

    G.grade_run(
        run_dir,
        extractor=lambda: PoolModel(called),
        judge=lambda: PoolModel(called),
        capture=PAGES.__getitem__,
        seed=7,
        workers=1,
        set_root=tmp_path,
        progress=None,
        claude_token_pool="pool-a",
    )
    to = tmp_path / "reports" / "2026-11-11-pool-study"
    publish(run_dir, to, set_root=tmp_path)
    method = read_json(to / "data/grading/grading.json")
    (entry,) = method["request_identity_history"]
    assert entry["requests"]["extractor"]["broker_provider"] == "account-1"
    assert method["requests"]["extractor"]["broker_provider"] == "account-2"
    assert set(method["grading_cost"]["claude_calls_by_provider"]) == {
        "account-1",
        "account-2",
    }
    assert method["requests"]["extractor"]["harness"] == "claude-code"
    summary = read_json(to / "summary.json")
    assert summary["run"]["judge"]["harness"] == "claude-code"
    assert summary["run"]["grading_accounts"] == {
        "used_pool": True,
        "account_count": 2,
        "switches": [{"time": entry["until"], "trigger": "usage_limit"}],
    }

    def check_identity_fields(doc):
        if isinstance(doc, list):
            for row in doc:
                check_identity_fields(row)
        elif isinstance(doc, dict):
            for field, value in doc.items():
                if (
                    field in ("broker_provider", "claude_broker_provider")
                    and value is not None
                ):
                    assert value in {"account-1", "account-2"}
                elif field == "claude_calls_by_provider":
                    assert set(value) <= {"account-1", "account-2"}
                elif field == "pool" and isinstance(value, str):
                    assert value == "POOL_ROLE"
                else:
                    check_identity_fields(value)

    for path in to.rglob("*.json"):
        check_identity_fields(read_json(path))
    for name in ("dashboard.html", "methodology.md", "reproduce.md"):
        text = (to / name).read_text()
        assert "provider-b" not in text
        if first != "claude-code":
            assert first not in text
    assert "--claude-token-pool POOL_ROLE" in (to / "reproduce.md").read_text()
    assert "`usage_limit`" in (to / "methodology.md").read_text()


def test_value_accepts_integer_string_scores_and_refuses_others():
    def judge(scores):
        return lambda payload: {"value": {f["k"]: {"score": scores, "reason": "r"} for f in payload["findings"]}}

    findings = {"c1": "Stripe merges 1,300 PRs a week.", "c2": "Agents are useful."}
    got = G.value_findings(judge(" 3"), findings, question="q", context="ctx", baseline=None,
                           rng=random.Random(1), arm_ids=["exa.search"])
    assert {v["score"] for v in got.values()} == {3}
    with pytest.raises(G.InsightError):
        G.value_findings(judge("high"), findings, question="q", context="ctx", baseline=None,
                         rng=random.Random(1), arm_ids=["exa.search"])


def test_claim_support_is_scoped_by_question(tmp_path):
    # Claim ids (<arm>#<n>) repeat across questions; support must not leak between them.
    for qid, url, verdict in (("Q01", "https://a.example/1", 1), ("Q02", "https://a.example/2", 0)):
        (tmp_path / "grading" / "extract" / qid).mkdir(parents=True)
        (tmp_path / "grading" / "extract" / qid / "exa.search.json").write_text(json.dumps(
            {"question_id": qid, "arm_id": "exa.search", "claims": [{"text": f"fact {qid}", "url": url}]}))
        (tmp_path / "grading" / "verify").mkdir(parents=True, exist_ok=True)
        (tmp_path / "grading" / "verify" / f"{qid}.json").write_text(json.dumps(
            {"url": url, "verdicts": {f"fact {qid}": verdict}}))
    claims = G.load_claims(tmp_path)
    assert claims["Q01"][0]["id"] == claims["Q02"][0]["id"] == "exa.search#1"
    assert G.supported_claims(tmp_path, claims) == {("Q01", "exa.search#1"): 1, ("Q02", "exa.search#1"): 0}


def test_answer_urls_are_read_from_decoded_text():
    md = "Minions merge 1,300 PRs a week [1].\n[1] https://stripe.dev/blog/minions\n[2] https://x.example/a."
    _, urls = G._answer_material({"response": {"content": md}})
    assert urls == ["https://stripe.dev/blog/minions", "https://x.example/a"]
    sse = "\n".join("data: " + json.dumps({"choices": [{"delta": {"content": part}}]})
                    for part in ("See https://brave.example/p", "\nand more.")) + "\ndata: [DONE]"
    body, urls = G._answer_material({"response": sse})
    assert urls == ["https://brave.example/p"] and body.startswith("See https://brave.example/p")


def test_arms_run_on_a_subset_are_scored_on_their_questions(tmp_path):
    run_dir, _, _ = _graded(tmp_path)
    (run_dir / "cells" / "Q2" / "parallel.research.json").unlink()  # as if it ran only on Q1
    summary = read_json(Path(write_report(run_dir, set_root=tmp_path)["summary"]))
    m = summary["metrics"]["parallel.research"]
    assert m["weighted"]["n"] == 1 and m["weighted_per_question"]["n"] == 1
    row = next(r for r in summary["arms"] if r["arm_id"] == "parallel.research")
    assert row["counts"]["questions_run"] == 1
    test = next(t for t in summary["paired_tests"] if t["other"] == "parallel.research")
    assert test["n_questions"] == 1
    assert any("ran on a subset" in c for c in summary["caveats"])
    assert not any("did not return ok" in c for c in summary["caveats"])


@pytest.mark.parametrize("chunks", [
    ['<usage>{"X-Request-Total-Cost": 1.25}</usage>'],
    ['<usage>{"X-Request-', 'Total-Cost": 1.', '25}</usage>'],
    ['<usage>{"X-Request-Total-Cost": 1.25'],
])
def test_streamed_usage_cost_is_measured(chunks):
    from sew.insight import run as R
    sse = "\n".join(
        "data: " + json.dumps({"choices": [{"delta": {"content": chunk}}]})
        for chunk in chunks
    ) + "\ndata: [DONE]"
    profile = load_profiles(["brave.research"])["brave.research"]
    cost = R._cost(profile, [sse], 1)
    assert cost["usd"] == 1.25 and cost["basis"] == "measured"
    assert cost["usage"][0]["response"]["usage"] == {"X-Request-Total-Cost": 1.25}


def test_report_notes_vendor_stops_and_run_method(tmp_path):
    from sew.insight.run import RUN_VERSION, write_json

    run_dir, _, _ = _graded(tmp_path)
    path = run_dir / "cells/Q1/parallel.research.json"
    cell = read_json(path)
    cell["vendor_stop"] = {"status": "completed", "reason": "iteration_limit_reached"}
    write_json(path, cell)
    write_report(run_dir, set_root=tmp_path)
    summary = read_json(run_dir / "report/summary.json")
    assert summary["run"]["run_versions"] == [RUN_VERSION]
    assert summary["cells_to_note"]["vendor_stops"] == ["Q1/parallel.research"]
    assert (
        "Vendor-reported stops: Q1/parallel.research"
        in (run_dir / "report/REPORT.md").read_text()
    )


def test_publish_rebuilds_the_site_in_the_same_checkout(tmp_path):
    from sew.insight.publish import rebuild_site

    assert rebuild_site(tmp_path).startswith("skipped")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "build_site.py").write_text(
        "from pathlib import Path\nPath(__file__).resolve().parents[1].joinpath('site').mkdir()\n")
    assert rebuild_site(tmp_path) == "rebuilt site/" and (tmp_path / "site").is_dir()
    (tmp_path / "scripts" / "build_site.py").write_text("raise SystemExit('broken')\n")
    with pytest.raises(InsightError, match="site build failed"):
        rebuild_site(tmp_path)


def test_grade_does_not_inherit_automatic_query_model_budget(tmp_path):
    plan, _ = _run(tmp_path)
    run = Path(plan["run_dir"])
    path = run / "manifest.json"
    manifest = read_json(path)
    assert manifest["model_call_cap_explicit"] is False
    assert isinstance(manifest["max_model_calls"], int)
    seen = []
    result = G.grade_run(
        run,
        extractor=lambda: FakeModel(seen),
        judge=lambda: FakeModel(seen),
        capture=PAGES.__getitem__,
        workers=1,
        set_root=tmp_path,
        progress=None,
    )
    assert not result["errors"]
    assert len(seen) > manifest["max_model_calls"]


def test_report_counts_unavailable_and_refused_as_omitted_and_drops_stale_claims(
    tmp_path,
):
    from sew.insight.report import score
    from sew.insight.run import write_json

    run_dir, _, _ = _graded(tmp_path)
    manifest_path = run_dir / "manifest.json"
    manifest = read_json(manifest_path)
    manifest["baseline"] = {"tavily.search": {"live_arm": "exa.search"}}
    write_json(manifest_path, manifest)
    for qid, status in [("Q1", "unavailable"), ("Q2", "refused")]:
        path = run_dir / "cells" / qid / "tavily.search.json"
        write_json(path, {**read_json(path), "status": status})
    _regrade(run_dir, tmp_path)
    summary = score(run_dir, set_root=tmp_path)
    (pair,) = summary["paired_tests"]
    assert pair["p_sign"] == 1 and not pair["questions"]
    assert pair["omitted_questions"] == {
        "Q1": {"tavily.search": "unavailable"},
        "Q2": {"tavily.search": "refused"},
    }
    assert summary["metrics"]["tavily.search"]["weighted"]["value"] == 0
    assert (
        next(a for a in summary["arms"] if a["arm_id"] == "tavily.search")["counts"][
            "claims"
        ]
        == 0
    )


def test_a_valuation_of_a_rejected_claim_is_void_until_the_value_step_reruns(tmp_path):
    from sew.insight.report import score
    from sew.insight.run import write_json

    run_dir, _, _ = _graded(tmp_path)

    def omitted(summary):
        return {
            arm: cell["omitted"]
            for question in summary["questions"]
            if question["id"] == "Q1"
            for arm, cell in question["cells"].items()
        }

    assert omitted(score(run_dir, set_root=tmp_path))["exa.search"] is None
    judge_before = read_json(run_dir / "grading/judge/Q1.json")
    assert judge_before["text_digests"]

    path = run_dir / "cells/Q1/tavily.search.json"
    write_json(path, {**read_json(path), "status": "empty"})  # Its extract is rejected.
    stale = score(run_dir, set_root=tmp_path)
    # The judge scored a claim that no longer counts, so its scores cannot be reused.
    assert omitted(stale)["exa.search"] == "grading_incomplete"
    assert next(q for q in stale["questions"] if q["id"] == "Q1")["clusters"] == []

    _regrade(run_dir, tmp_path)  # The value step recomputes from the surviving claims.
    judge_after = read_json(run_dir / "grading/judge/Q1.json")
    assert judge_after["digest"] != judge_before["digest"]
    assert omitted(score(run_dir, set_root=tmp_path))["exa.search"] is None


def test_a_valuation_saved_before_cluster_digests_is_checked_as_a_whole(tmp_path):
    from sew.insight.report import score
    from sew.insight.run import write_json

    run_dir, _, _ = _graded(tmp_path)
    judge = run_dir / "grading/judge/Q1.json"
    legacy = read_json(judge)
    legacy.pop("text_digests")
    write_json(judge, legacy)
    cells = lambda: next(  # noqa: E731
        q for q in score(run_dir, set_root=tmp_path)["questions"] if q["id"] == "Q1"
    )["cells"]
    assert cells()["exa.search"]["omitted"] is None
    write_json(judge, {**legacy, "digest": "0" * 16})
    assert cells()["exa.search"]["omitted"] == "grading_incomplete"


def test_resume_rejects_old_receipt_method_before_calls(tmp_path):
    from sew.insight.run import write_json

    plan, _ = _run(tmp_path, arms=["exa.search"], question_ids=["Q1"])
    path = Path(plan["run_dir"]) / "manifest.json"
    write_json(path, {**read_json(path), "version": "insight-run-v5"})
    transport = Transport()
    with pytest.raises(InsightError, match="method.*start a new run"):
        _run(tmp_path, arms=["exa.search"], question_ids=["Q2"], transport=transport)
    assert not transport.calls


def test_run_grade_and_report_reject_receipt_from_old_method(tmp_path):
    from sew.insight.report import score
    from sew.insight.run import write_json

    run_dir, _, _ = _graded(tmp_path)
    path = run_dir / "cells/Q1/exa.search.json"
    write_json(path, {**read_json(path), "version": "insight-run-v5"})
    transport = Transport()
    with pytest.raises(InsightError, match="receipt method"):
        _run(tmp_path, arms=["exa.search"], transport=transport)
    assert not transport.calls
    with pytest.raises(InsightError, match="receipt method"):
        G.grade_run(
            run_dir,
            extractor=lambda: pytest.fail("created a model"),
            judge=lambda: pytest.fail("created a model"),
            set_root=tmp_path,
        )
    with pytest.raises(InsightError, match="receipt method"):
        score(run_dir, set_root=tmp_path)


def test_grading_preserves_reported_model_identity_alongside_requested_pin(tmp_path):
    class ReportedModel(FakeModel):
        model_id = "fixture-requested-id"
        reported_models = ("fixture-serving-id",)

    plan, _ = _run(tmp_path)
    run_dir = Path(plan["run_dir"])
    G.grade_run(
        run_dir,
        extractor=lambda: ReportedModel([]),
        judge=lambda: ReportedModel([]),
        capture=PAGES.__getitem__,
        seed=20261212,
        set_root=tmp_path,
        progress=None,
    )
    method = read_json(run_dir / "grading/grading.json")
    assert method["requests"]["extractor"]["model"] == "fixture-requested-id"
    assert method["extractor"]["reported_models"] == ["fixture-serving-id"]
    assert method["judge"]["reported_models"] == ["fixture-serving-id"]


def test_report_adjusts_unrounded_sign_probabilities(tmp_path, monkeypatch):
    from sew.insight import report

    run_dir, _, _ = _graded(tmp_path)
    # Six positive non-ties give p = 0.03125. Exercise correction across both
    # report pairs without making the grading fixture need six full questions.
    monkeypatch.setattr(report, "sign_test", lambda *_: 0.03125)
    summary = report.score(run_dir, set_root=tmp_path)
    assert len(summary["paired_tests"]) == 2
    assert all(row["p_holm"] == 0.0625 for row in summary["paired_tests"])


@pytest.mark.parametrize("version", ["insight-run-v2", "insight-run-v4"])
def test_report_excludes_incomplete_grading_questions_and_discloses_marginal_spend(tmp_path, version):
    from sew.insight.report import score
    from sew.insight.run import write_json

    run_dir, _, _ = _graded(tmp_path)
    manifest = run_dir / "manifest.json"
    write_json(manifest, {**read_json(manifest), "version": version})
    method = run_dir / "grading" / "grading.json"
    write_json(method, {**read_json(method), "incomplete_questions": ["Q1"]})
    cell = run_dir / "cells" / "Q2" / "tavily.search.json"
    receipt = read_json(cell)
    write_json(cell, {**receipt, "cost": {**receipt["cost"], "marginal_usd": 0}})
    summary = score(run_dir, set_root=tmp_path)
    assert summary["metrics"]["tavily.search"]["weighted"]["n"] == 1
    assert any("grading is incomplete: Q1" in text for text in summary["caveats"])
    assert any("Ledger spend uses marginal charges" in text for text in summary["caveats"])


def test_cluster_valuation_context_digest_is_checked_after_supported_texts_disappear():
    from types import SimpleNamespace
    from sew.insight.grade import _sha, judge_digest, judged_text_digests, stale_valuation

    original = SimpleNamespace(context="Original scope", baseline={"method": "first"})
    texts = {"kept": "Supported text", "lost": "Earlier text"}
    judge = {
        "digest": judge_digest(texts, original),
        "text_digests": judged_text_digests(texts),
        "context_digest": _sha([original.context, original.baseline]),
    }
    surviving = {"kept": texts["kept"]}
    assert not stale_valuation(judge, surviving, original)
    assert stale_valuation(judge, surviving, SimpleNamespace(context="New scope", baseline=original.baseline))
    assert stale_valuation(judge, surviving, SimpleNamespace(context=original.context, baseline={}))


@pytest.mark.parametrize("stop", ["invalid", "limit", "host-failure", "unmeasured"])
def test_query_writer_preserves_invalid_attempt_usage_on_resume(tmp_path, stop):
    from sew.worker_classes import WorkerClassHostFailure

    class Writer:
        usage = {"input": 10, "output": 2}

        def __init__(self, reply):
            self.reply = reply
            self.called = False

        def __call__(self, payload):
            if self.called and stop in {"host-failure", "unmeasured"}:
                self.usage = None if stop == "unmeasured" else {"input": 20, "output": 4}
                raise WorkerClassHostFailure("fixture host failed")
            self.called = True
            return self.reply

    options = {
        "arms": ["parallel.search"],
        "question_ids": ["Q1"],
        "extractor_model": "m-1",
    }
    if stop == "limit":
        plan = _plan(tmp_path, max_model_calls=1, **options)
        with pytest.raises(InsightError, match="query writer reached --max-model-calls"):
            _run(tmp_path, writer=lambda: Writer({}), max_model_calls=1, **options)
    elif stop == "invalid":
        plan, failed = _run(tmp_path, writer=lambda: Writer({}), max_model_calls=3, **options)
        assert failed["status_counts"] == {"failed": 1}
    else:
        plan = _plan(tmp_path, max_model_calls=3, **options)
        with pytest.raises(WorkerClassHostFailure, match="fixture host failed"):
            _run(tmp_path, writer=lambda: Writer({}), max_model_calls=3, **options)
    _, resumed = _run(
        tmp_path,
        writer=lambda: Writer(WRITTEN),
        completed_statuses=frozenset({"ok", "empty", "refused"}),
        max_model_calls=3,
        **options,
    )
    assert resumed["status_counts"] == {"ok": 1}
    directory = Path(plan["run_dir"]) / "query-writer"
    usage = read_json(directory / "Q1.json")["usage"]
    expected = {
        "limit": [10, 10],
        "invalid": [10, 10, 10],
        "host-failure": [10, 20, 10],
        "unmeasured": [10, None, 10],
    }
    assert [call["tokens_in"] if call is not None else None for call in usage] == expected[stop]
    assert not (directory / "Q1.failed-usage.json").exists()


@pytest.mark.parametrize("stopped", [False, True])
def test_query_writer_resume_skips_unlaunched_credential_failure(tmp_path, stopped):
    from sew.judge_transport import HarnessJudgeTransport
    from sew.worker_classes import WorkerClassHostFailure, WorkerClassStop

    def auth():
        if stopped:
            raise WorkerClassStop("extractor", {"fixture": "usage limit"}, None)
        raise WorkerClassHostFailure("fixture credential unavailable")

    transport = HarnessJudgeTransport(
        "claude-code", model_id="m-1", worker_class_auth=auth, environment={}
    )
    options = {
        "arms": ["parallel.search"],
        "question_ids": ["Q1"],
        "extractor_model": "m-1",
        "max_model_calls": 3,
    }
    plan = _plan(tmp_path, **options)
    if stopped:
        _, result = _run(tmp_path, writer=lambda: transport, **options)
        assert result["stopped"]["reason"] == "worker_class_stopped"
    else:
        with pytest.raises(WorkerClassHostFailure, match="fixture credential unavailable"):
            _run(tmp_path, writer=lambda: transport, **options)
    directory = Path(plan["run_dir"]) / "query-writer"
    assert transport.launched_attempts == 0
    assert not (directory / "Q1.failed-usage.json").exists()

    def writer(payload):
        return WRITTEN

    writer.usage = {"input": 10, "output": 2}
    _, resumed = _run(tmp_path, writer=lambda: writer, **options)
    assert resumed["status_counts"] == {"ok": 1}
    assert [row["tokens_in"] for row in read_json(directory / "Q1.json")["usage"]] == [10]
