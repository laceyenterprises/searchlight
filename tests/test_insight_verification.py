"""Offline coverage for capture, clustering coverage and public scoring evidence."""

from datetime import date, timedelta
from email.message import Message
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from random import Random
import sys
from urllib.error import HTTPError

import pytest

from conftest import FakeModel, PAGES, _run
from sew.cost_model import load_price_table, model_cost
from sew.gap import calibrate
from sew.insight import capture, grade, report
from sew.insight.catalog import load_profiles
from sew.insight.publish import sanitize_cell
from sew.insight.run import items_from, read_json, write_json


class Response(BytesIO):
    def __init__(self, body, content_type):
        super().__init__(body)
        self.headers = Message()
        self.headers["Content-Type"] = content_type


def _pdf():
    """A minimal single-page PDF with enough extractable text for verification."""
    sentence = b"The trial recorded twelve completed jobs. "
    stream = b"BT /F1 12 Tf 20 770 Td (" + sentence * 15 + b") Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
    ]
    pdf = b"%PDF-1.4\n"
    offsets = []
    for n, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += b"%d 0 obj\n%s\nendobj\n" % (n, obj)
    xref = len(pdf)
    pdf += b"xref\n0 6\n0000000000 65535 f \n"
    pdf += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return pdf + b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref


@pytest.mark.parametrize(
    "content_type", ["application/pdf", "application/octet-stream"]
)
def test_pdf_capture_reads_text(content_type):
    pytest.importorskip("pypdf")
    page = capture._read_page(
        Response(_pdf(), content_type), "https://fixture.example/trial"
    )
    assert page["status"] == "captured"
    assert "The trial recorded twelve completed jobs." in page["text"]
    assert "%PDF-" not in page["text"]


def test_pdf_capture_without_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, "pypdf", None)
    page = capture._read_page(
        Response(_pdf(), "application/pdf"), "https://fixture.example/trial.pdf"
    )
    assert capture.page_capture_status(page) == "capture_failed: pdf_unreadable"
    assert page["text"] is None


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("<title>Access denied</title><main>{filler}</main>", "block_page"),
        ("<main><h1>Before you continue</h1>{filler}</main>", "consent_page"),
        ("<main><h1>Sign in to continue</h1>{filler}</main>", "login_page"),
        ("<header>{filler}</header><main>Loading…</main>", "near_empty"),
    ],
)
def test_blocked_and_thin_html(body, reason):
    html = "<html>" + body.format(filler="Synthetic background. " * 40) + "</html>"
    page = capture._read_page(
        Response(html.encode(), "text/html"), "https://fixture.example"
    )
    assert capture.page_capture_status(page) == f"capture_failed: {reason}"


def _grade(tmp_path, *, setup=None, page_capture=PAGES.__getitem__, model=FakeModel):
    plan, _ = _run(tmp_path)
    run = Path(plan["run_dir"])
    if setup:
        setup(run)
    seen = []
    result = grade.grade_run(
        run,
        extractor=lambda: model(seen),
        judge=lambda: model(seen),
        capture=page_capture,
        seed=7,
        workers=1,
        set_root=tmp_path,
        progress=None,
    )
    assert not result["errors"]
    return run, seen, result


def test_capture_failure_is_not_judged_and_rates_are_distinct(tmp_path):
    blocked_url = "https://a.example/1"
    blocked = "Access denied\n" + PAGES[blocked_url]
    run, seen, _ = _grade(
        tmp_path, page_capture={**PAGES, blocked_url: blocked}.__getitem__
    )
    assert not any(p.get("page") == blocked for p in seen)

    extract_path = run / "grading/extract/Q1/tavily.search.json"
    extract = read_json(extract_path)
    extract["claims"][0].update(url=None, quote="Synthetic quote", quote_found=True)
    write_json(extract_path, extract)
    summary = report.score(run, set_root=tmp_path)
    rates = summary["metrics"]["tavily.search"]
    assert (rates["uncited_rate"]["value"], rates["uncited_rate"]["n"]) == (0.25, 4)
    assert (rates["unsupported_rate"]["value"], rates["unsupported_rate"]["n"]) == (
        1,
        2,
    )
    assert (rates["unverifiable_rate"]["value"], rates["unverifiable_rate"]["n"]) == (
        0.3333,
        3,
    )
    claims = [
        claim
        for q in summary["questions"]
        for cl in q["clusters"]
        for claim in cl["claims"]
    ]
    failures = [c for c in claims if c["url"] == blocked_url]
    assert failures and {c["verdict"] for c in failures} == {"unverifiable"}
    assert {c["capture_status"] for c in failures} == {"capture_failed: block_page"}
    assert next(c for c in claims if c.get("quote"))["quote_found"] is True
    page = read_json(run / "grading/pages" / f"{report._verify_key(blocked_url)}.json")
    assert page["status"] == "capture_failed" and page["reason"] == "block_page"
    assert report.validate(summary, report.load_schema()) == []


def test_lexical_anchors_add_low_overlap_and_single_digit_matches():
    texts = [
        "Photoforge issues an encrypted admission code for temporary visitors.",
        "External reviewers enter by presenting a one-use Photoforge credential.",
        "Maximum workers available 7",
        "The concurrency ceiling equals 7",
        "Completely unrelated evidence",
    ]
    pairs = grade.candidate_pairs([{"text": text} for text in texts])
    assert {(i, j) for i, j, score in pairs if score < grade.PAIR_JACCARD} == {
        (0, 1),
        (2, 3),
    }


def test_excerpt_from_one_long_line_keeps_relevant_text():
    text = "Synthetic background. " * 80 + "Twelve jobs passed the trial. "
    excerpt = grade.excerpt(text, ["Twelve jobs passed."], limit=600)
    assert "Twelve jobs passed" in excerpt and len(excerpt) <= 600


def test_clustering_finishes_more_than_400_pairs_and_resumes_within_bound():
    claims = [
        {"id": str(i), "text": f"Retry cap backoff profile setting variant {i}."}
        for i in range(34)
    ]
    progress, calls = [], []

    def model(payload):
        if len(calls) >= 8:
            raise RuntimeError("fixture call limit")
        pairs = payload["pairs"]
        calls.append(len(pairs))
        return {"same": dict.fromkeys((p["p"] for p in pairs), 0)}

    options = {"arm_ids": [], "record_progress": progress.append}
    with pytest.raises(RuntimeError, match="call limit"):
        grade.cluster_claims(model, claims, rng=Random(42), **options)
    stats = progress[-1]
    assert stats["pairs_considered"] == 561
    assert stats["pairs_judged"] == 400 and stats["truncated"]
    checkpoint = {**stats, "clusters": [{"members": g} for g in stats["groups"]]}
    calls.clear()
    groups, checked = grade.cluster_claims(
        model,
        claims,
        rng=Random(42),
        checkpoint=checkpoint,
        **options,
    )
    assert calls == [50, 50, 50, 11]
    assert checked == 561 and len(groups) == 34 and not progress[-1]["truncated"]


def test_uncitable_note_versions_and_pooled_headroom(tmp_path):
    run, _, _ = _grade(tmp_path)
    before = report.score(run, set_root=tmp_path)
    q = before["questions"][0]
    assert q["pooled_headroom"] == {
        "union_insights": 3,
        "share_by_arm": {
            "exa.search": 0.6667,
            "tavily.search": 0.3333,
            "parallel.research": 0.3333,
        },
    }
    extract_path = run / "grading/extract/Q1/parallel.research.json"
    extract = read_json(extract_path)
    write_json(extract_path, {**extract, "render": {"uncitable": True}, "claims": []})
    meta_path = run / "grading/grading.json"
    meta = read_json(meta_path)
    write_json(
        meta_path,
        {
            **meta,
            "extraction_version": "extract-v2",
            "answer_render_version": "render-v2",
        },
    )
    summary = report.score(run, set_root=tmp_path)
    assert before["run"]["comparable_key"] != summary["run"]["comparable_key"]
    assert summary["method_versions"] == {
        "extraction": "extract-v2",
        "render": "render-v2",
        "verify": grade.VERIFY_VERSION,
        "report": report.REPORT_VERSION,
    }
    arm = next(row for row in summary["arms"] if row["arm_id"] == "parallel.research")
    assert arm["counts"]["uncitable_cells"] == 1
    assert "answer carried no citations" in arm["note"]
    rendered = report.render(summary)
    assert "extraction `extract-v2`, render `render-v2`" in rendered
    assert "| Pooled insights | Share by arm |" in rendered
    assert "| Uncited | Unsupported | Unverifiable | Uncitable cells |" in rendered


def test_grading_meter_counts_retry_and_caches_cost_on_resume(tmp_path):
    class MeteredModel(FakeModel):
        model_id = "claude-sonnet-5-5"
        usage = {
            "input": 140,
            "cached_input": 60,
            "output": 20,
            "reasoning": 10,
            "cache_write": 0,
        }

        def __init__(self, seen):
            super().__init__(seen)
            self.retry = True

        def __call__(self, payload):
            if self.retry and payload["instructions"] == grade.EXTRACT:
                self.seen.append(payload)
                self.retry = False
                return {}
            return super().__call__(payload)

    run, seen, _ = _grade(tmp_path, model=MeteredModel)
    summary = report.score(run, set_root=tmp_path)
    metered = summary["spend"]["grading"]
    extractor_calls = sum(p["instructions"] == grade.EXTRACT for p in seen)
    extract = metered["by_role"]["extractor"]
    assert extract["calls"] == extractor_calls == 7
    assert extract["tokens"] == {
        "input": 980,
        "cached_input": 420,
        "output": 140,
        "reasoning": 70,
    }
    assert extract["pricing"][0]["basis"] == "inferred"
    per_call = model_cost(
        MeteredModel.model_id,
        {
            **MeteredModel.usage,
            "output": 30,
            "accounting_source": "measured",
        },
        load_price_table(),
    )["amount_usd"]
    assert metered["total_usd"] == pytest.approx(len(seen) * per_call)
    assert "Vendor ledger $" in report.render(summary)
    assert "Grading $" in report.render(summary)
    again = grade.grade_run(
        run,
        extractor=lambda: MeteredModel(seen),
        judge=lambda: MeteredModel(seen),
        capture=PAGES.__getitem__,
        set_root=tmp_path,
        progress=None,
    )
    assert again["model_calls"] == 0
    assert report.score(run, set_root=tmp_path)["spend"]["grading"] == metered


def test_item_hash_uses_full_delivery_when_recoverable():
    profile = load_profiles(["exa.search"])["exa.search"]
    text = "Synthetic text. " * 600
    raw = {"results": [{"url": "https://fixture.example", "text": text}]}
    items = items_from(profile, raw)
    assert len(items[0]["text"]) < len(text)
    cell = {"items": items, "response": raw}
    (item,) = sanitize_cell(cell, profile)["items"]
    assert item["sha256"] == sha256(text.encode()).hexdigest()
    assert item["sha256_kept"] == sha256(items[0]["text"].encode()).hexdigest()
    assert item["chars_delivered"] == len(text) and item["chars_kept"] == len(
        items[0]["text"]
    )
    assert item["clip"] and "text" not in item and "page_text" not in item
    (old_item,) = sanitize_cell(
        {**cell, "response": {"_truncated": "partial"}}, profile
    )["items"]
    assert old_item["sha256"] is None and old_item["sha256_kept"] == item["sha256_kept"]


def test_grounding_redirect_is_captured_early_and_warns_after_seven_days(
    tmp_path, monkeypatch
):
    redirect = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/fixture"
    final_url = "https://publisher.example/article"
    source = "https://a.example/1"
    fetched = []

    def setup(run):
        path = run / "cells/Q1/exa.search.json"
        cell = read_json(path)
        cell["items"][0]["url"] = redirect
        cell["date"] = (date(2026, 11, 20) - timedelta(days=8)).isoformat()
        write_json(path, cell)
        manifest_path = run / "manifest.json"
        manifest = read_json(manifest_path)
        manifest["profiles"]["gemini-grounding.research"] = {
            "sha256": "0" * 64,
            "profile": {"arm": "gemini-grounding", "kind": "answer"},
        }
        write_json(manifest_path, manifest)

    def open_source(url, **_):
        fetched.append(url)
        if url == redirect:
            raise HTTPError(url, 302, "Found", {"Location": final_url}, None)
        assert url == final_url
        return Response(PAGES[source].encode(), "text/plain")

    class Model(FakeModel):
        def __call__(self, payload):
            if payload["instructions"] == grade.EQUIVALENT:
                assert fetched == [redirect, final_url]
            return super().__call__(payload)

    monkeypatch.setattr(grade, "now", lambda: "2026-11-20T00:00:00Z")
    monkeypatch.setattr(calibrate, "_open_source", open_source)
    run, _, result = _grade(
        tmp_path,
        setup=setup,
        model=Model,
        page_capture=lambda url: (
            capture.capture_direct(url) if url == redirect else PAGES[url]
        ),
    )
    assert (
        len(result["warnings"]) == 1 and "more than seven days" in result["warnings"][0]
    )
    verification = read_json(
        run / "grading/verify" / f"{report._verify_key(redirect)}.json"
    )
    assert verification["resolved_url"] == final_url and list(
        verification["verdicts"].values()
    ) == [1]
    summary = report.score(run, set_root=tmp_path)
    assert report.GOOGLE_COVERAGE in summary["caveats"]
    assert result["warnings"][0] in summary["caveats"]
    assert not capture.is_grounding_redirect(
        "https://vertexaisearch.cloud.google.com.fixture.example/grounding-api-redirect/fixture"
    )
