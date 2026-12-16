"""Offline coverage for capture, clustering coverage and public scoring evidence."""

from datetime import date, timedelta
from email.message import Message
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from random import Random
import sys
from urllib.error import HTTPError

import pytest

from conftest import FakeModel, PAGES, _run
from sew import page_capture
from sew.cost_model import load_price_table, model_cost
from sew.gap import calibrate
from sew.insight import answers, capture, grade, report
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
    assert page["pdf_reader"] == capture.pdf_reader_info()


def test_pdf_capture_without_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, "pypdf", None)
    page = capture._read_page(
        Response(_pdf(), "application/pdf"), "https://fixture.example/trial.pdf"
    )
    assert capture.page_capture_status(page) == "capture_failed: pdf_reader_missing"
    assert page["text"] is None
    assert capture._pdf_capture(_pdf())["reason"] == "pdf_reader_missing"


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


@pytest.mark.parametrize("grounding", [False, True])
def test_fresh_page_is_clean_in_memory_and_on_disk(tmp_path, monkeypatch, grounding):
    source = "https://a.example/1"
    url = (
        "https://vertexaisearch.cloud.google.com/grounding-api-redirect/fixture"
        if grounding
        else source
    )
    text = PAGES[source] + " Synthetic a\ud83db."
    clean_key = "key\ufffd"
    page = {
        **capture.classify_text(text),
        "metadata": [{"key\ud800": "\udfff", clean_key: "existing"}],
    }
    in_memory = {}
    digest_page = grade._digest_page

    def observe(page):
        in_memory[page["url"]] = page
        return digest_page(page)

    def setup(run):
        path = run / "cells/Q1/exa.search.json"
        cell = read_json(path)
        cell["items"][0]["url"] = url
        write_json(path, cell)

    monkeypatch.setattr(grade, "_digest_page", observe)
    run, seen, _ = _grade(
        tmp_path,
        setup=setup,
        page_capture=lambda requested: page if requested == url else PAGES[requested],
    )
    name = f"{report._verify_key(url)}.json"
    saved = read_json(run / "grading/pages" / name)
    assert in_memory[url] == saved
    assert saved["text"] == text.replace("\ud83d", "\ufffd")
    assert saved["metadata"] == [{clean_key: "existing", f"{clean_key} (2)": "\ufffd"}]
    assert any(payload.get("page") == saved["text"] for payload in seen)
    path = run / "grading/verify" / name
    verdict = path.read_bytes()

    seen.clear()
    result = grade.grade_run(
        run,
        extractor=lambda: FakeModel(seen),
        judge=lambda: FakeModel(seen),
        capture=lambda requested: pytest.fail(f"Unexpected recapture of {requested}"),
        seed=7,
        workers=1,
        set_root=tmp_path,
        progress=None,
    )
    assert not result["errors"]
    assert not any(payload["instructions"] == grade.VERIFY for payload in seen)
    assert path.read_bytes() == verdict


def test_clean_page_verify_digest_matches_previous_serialization(tmp_path):
    url = "https://a.example/1"
    text = PAGES[url] + " Café 😃."
    run, _, _ = _grade(tmp_path, page_capture={**PAGES, url: text}.__getitem__)
    name = f"{report._verify_key(url)}.json"
    page = read_json(run / "grading/pages" / name)
    record = read_json(run / "grading/verify" / name)
    assert page["text"] == text
    del page["attempts"]
    serialized = json.dumps(
        ["insight-verify-v4", sorted(record["verdicts"]), page],
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    assert record["digest"] == sha256(serialized.encode("utf-8")).hexdigest()[:16]


def test_sha_preserves_clean_hashes_and_replaces_surrogates():
    clean = {"text": ["café 😃", "a\ufffdb"], "key\ufffd": "\ufffd"}
    serialized = json.dumps(clean, sort_keys=True, ensure_ascii=False, default=str)
    assert grade._sha(clean) == sha256(serialized.encode("utf-8")).hexdigest()[:16]
    assert grade._sha(
        {"text": ["café 😃", "a\ud83db"], "key\ud800": "\udfff"}
    ) == grade._sha(clean)


def test_sha_matches_saved_json_after_surrogate_key_collisions(tmp_path):
    page = {"value\ud800": "a", "value\uff01": "b", "value\ufffd": "c"}
    path = tmp_path / "page.json"
    write_json(path, page)
    saved = read_json(path)
    assert saved == {"value\uff01": "b", "value\ufffd": "c", "value\ufffd (2)": "a"}
    assert grade._sha(page) == grade._sha(saved)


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


def test_number_anchors_add_low_overlap_single_digit_matches_only():
    texts = [
        "Photoforge issues an encrypted admission code for temporary visitors.",
        "External reviewers enter by presenting a one-use Photoforge credential.",
        "Maximum workers available 7",
        "The concurrency ceiling equals 7",
        "Completely unrelated evidence",
    ]
    pairs = grade.candidate_pairs([{"text": text} for text in texts])
    # A single shared word no longer anchors a pair; a rare number still does.
    assert {(i, j) for i, j, score in pairs if score < grade.PAIR_FLOOR} == {(2, 3)}
    assert (0, 1) not in {(i, j) for i, j, _ in pairs}


def test_excerpt_from_one_long_line_keeps_relevant_text():
    text = "Synthetic background. " * 80 + "Twelve jobs passed the trial. "
    excerpt = grade.excerpt(text, ["Twelve jobs passed."], limit=600)
    assert "Twelve jobs passed" in excerpt and len(excerpt) <= 600


def test_clustering_finishes_more_than_400_pairs_and_resumes_within_bound(monkeypatch):
    claims = [
        {"id": str(i), "text": f"Retry cap backoff profile setting variant {i}."}
        for i in range(34)
    ]
    # Every pair is a candidate: 34 * 33 / 2.
    monkeypatch.setattr(
        grade,
        "candidate_pairs",
        lambda items: [
            (i, j, 1.0) for i in range(len(items)) for j in range(i + 1, len(items))
        ],
    )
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
    summary = report.score(run, set_root=tmp_path)
    meta_path = run / "grading/grading.json"
    meta = read_json(meta_path)
    write_json(
        meta_path,
        {
            **meta,
            "extraction_version": "extract-v1",
            "extract_mode": "per-cell",
            "answer_render_version": "render-v1",
        },
    )
    legacy = report.score(run, set_root=tmp_path)
    assert legacy["run"]["comparable_key"] != summary["run"]["comparable_key"]
    assert summary["method_versions"] == {
        "extraction": "extract-v2",
        "render": answers.VERSION,
        "verify": grade.VERIFY_VERSION,
        "report": report.REPORT_VERSION,
    }
    arm = next(row for row in summary["arms"] if row["arm_id"] == "parallel.research")
    assert arm["counts"]["uncitable_cells"] == 1
    assert "answer carried no citations" in arm["note"]
    rendered = report.render(summary)
    assert f"extraction `extract-v2`, render `{answers.VERSION}`" in rendered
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
            if self.retry and "sources" in payload:
                self.seen.append(payload)
                self.retry = False
                return {}
            return super().__call__(payload)

    run, seen, _ = _grade(tmp_path, model=MeteredModel)
    summary = report.score(run, set_root=tmp_path)
    metered = summary["spend"]["grading"]
    extractor_calls = sum("sources" in payload for payload in seen)
    extract = metered["by_role"]["extractor"]
    assert extract["calls"] == extractor_calls == 11
    assert extract["tokens"] == {
        "input": 1540,
        "cached_input": 660,
        "output": 220,
        "reasoning": 110,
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


@pytest.mark.parametrize("content_type", ["text/html", "text/plain"])
def test_pdf_marker_in_readable_article(content_type):
    prose = "The %PDF- marker identifies a PDF file. " * 25
    body = (
        f"<html><title>File formats</title><main>{prose}</main></html>"
        if content_type == "text/html"
        else prose
    )
    page = capture._read_page(
        Response(body.encode(), content_type), "https://fixture.example"
    )
    assert page["status"] == "captured"
    assert "%PDF-" in page["text"]


def test_bare_login_navigation_vs_gate():
    body = "Sign in\n" + "Public release notes. " * 30
    assert capture.classify_text(body, title="Release notes")["status"] == "captured"
    assert capture.classify_text(body, title="Sign in")["reason"] == "login_page"
    assert capture.classify_text("Sign in\nPassword")["reason"] == "login_page"


def test_common_number_does_not_anchor_low_overlap_pairs():
    texts = [
        "golf checks maritime ports 2026",
        "alpha forms winter aurora 2026",
        "bravo prices copper futures 2026",
        "charlie grows coastal orchids 2026",
        "delta surveys coral reefs 2026",
        "echo validates parser tables 2026",
        "foxtrot divides rural estates 2026",
    ]
    assert grade.candidate_pairs([{"text": text} for text in texts]) == []


def test_meter_prices_harness_cache_writes_without_double_counting():
    from types import SimpleNamespace

    from sew.live_harness import _claude_usage_row

    usage = _claude_usage_row(
        {
            "input_tokens": 10,
            "output_tokens": 5,
            "output_tokens_details": {"thinking_tokens": 2},
            "cache_read_input_tokens": 20,
            "cache_creation_input_tokens": 100,
            "cache_creation": {
                "ephemeral_5m_input_tokens": 70,
                "ephemeral_1h_input_tokens": 30,
            },
        }
    )
    model = SimpleNamespace(model_id="claude-sonnet-5-5", usage=usage)
    meter = grade._grade_meter({})["by_role"]["judge"]
    grade._meter_call(meter, model, load_price_table())
    assert meter["unpriced_calls"] == 0
    assert meter["tokens"]["input"] == 110
    assert meter["known_usd"] == pytest.approx(
        (10 * 2 + 70 * 2.5 + 30 * 4 + 20 * 0.1 + 5 * 10) / 1_000_000
    )


def test_cached_grounding_redirect_does_not_warn_on_late_resume(tmp_path, monkeypatch):
    redirect = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/cached"
    source = "https://a.example/1"

    def setup(run):
        path = run / "cells/Q1/exa.search.json"
        cell = read_json(path)
        cell["items"][0]["url"] = redirect
        cell["date"] = "2026-11-20T00:00:00Z"
        write_json(path, cell)

    monkeypatch.setattr(grade, "now", lambda: "2026-11-20T00:00:00Z")
    run, _, first = _grade(
        tmp_path,
        setup=setup,
        page_capture={**PAGES, redirect: PAGES[source]}.__getitem__,
    )
    assert first["warnings"] == []

    def unexpected_capture(url):
        pytest.fail(f"Cached URL was fetched again: {url}")

    monkeypatch.setattr(grade, "now", lambda: "2026-11-29T00:00:00Z")
    resumed = grade.grade_run(
        run,
        extractor=lambda: FakeModel([]),
        judge=lambda: FakeModel([]),
        capture=unexpected_capture,
        set_root=tmp_path,
        workers=1,
        progress=None,
    )
    assert resumed["warnings"] == []
    assert read_json(run / "grading/grading.json")["capture_warnings"] == []


def test_failed_cluster_leaves_checkpoint_without_value_work(tmp_path):
    from sew.insight.catalog import InsightError

    class ClusterFails(FakeModel):
        def __call__(self, payload):
            if payload["instructions"] == grade.EQUIVALENT:
                raise InsightError("Fixture equivalence judge failed")
            return super().__call__(payload)

    plan, _ = _run(tmp_path)
    run = Path(plan["run_dir"])
    result = grade.grade_run(
        run,
        extractor=lambda: FakeModel([]),
        judge=lambda: ClusterFails([]),
        capture=PAGES.__getitem__,
        set_root=tmp_path,
        workers=1,
        progress=None,
        before_model_call=lambda: None,
    )
    assert result["errors"]
    assert read_json(run / "grading/clusters/Q1.json")["truncated"]
    assert not (run / "grading/judge/Q1.json").exists()


def test_source_index_uses_extract_render(tmp_path):
    run, _, _ = _grade(tmp_path)
    extract_path = run / "grading/extract/Q1/parallel.research.json"
    extract = read_json(extract_path)
    claim = extract["claims"][0]
    claim.pop("source_index", None)
    assert claim["url"]
    extract["render"] = {"sources": [{"url": claim["url"], "n": 17}]}
    write_json(extract_path, extract)
    question = report.score(run, set_root=tmp_path)["questions"][0]
    indices = [
        c["source_index"]
        for cluster in question["clusters"]
        for c in cluster["claims"]
        if c["arm"] == "parallel.research"
    ]
    assert indices == [17]


def test_arm_note_preserves_both_distinct_citation_outcomes():
    arm = {"counts": {"cells_ok": 2, "uncitable_cells": 1, "claims": 2, "uncited": 2}}
    assert (
        report.arm_note(arm)
        == f"1 answer carried no citations. {report.NO_SOURCE_NOTE}"
    )


def test_sanitize_cell_accepts_null_fields_and_clipped_item_without_url():
    cell = {
        "items": [
            {"text": None, "chars_delivered": None},
            {"text": "part", "chars_delivered": 9},
        ]
    }
    profile = load_profiles(["exa.search"])["exa.search"]
    missing, clipped = sanitize_cell(cell, profile)["items"]
    assert missing["chars_kept"] == missing["chars_delivered"] == 0
    assert clipped["clip"] and clipped["sha256"] is None


@pytest.mark.parametrize("reason", ["fetch_failed", "http_429", "http_503", "http_404"])
def test_capture_retries_only_transient_failures_across_passes(tmp_path, reason, monkeypatch):
    monkeypatch.setattr(page_capture, "sleep", lambda seconds: None)
    url = "https://a.example/1"

    def initial_capture(target):
        return capture.capture_failed(reason) if target == url else PAGES[target]

    run, _, _ = _grade(tmp_path, page_capture=initial_capture)
    seen = []

    def capture_again(target):
        seen.append(target)
        return PAGES[target]

    result = grade.grade_run(
        run,
        extractor=lambda: FakeModel([]),
        judge=lambda: FakeModel([]),
        capture=capture_again,
        set_root=tmp_path,
        progress=None,
    )
    assert not result["errors"]
    assert seen == ([] if reason == "http_404" else [url])
    page = read_json(run / "grading/pages" / f"{report._verify_key(url)}.json")
    assert page["status"] == ("capture_failed" if reason == "http_404" else "captured")


@pytest.mark.parametrize("status", ["captured", "empty"])
def test_unversioned_capture_is_refetched(tmp_path, status):
    url = "https://a.example/1"
    path = Path("grading/pages") / f"{report._verify_key(url)}.json"

    run, _, _ = _grade(tmp_path)
    write_json(run / path, {"url": url, "status": status, "text": None})
    seen = []

    def capture_again(target):
        seen.append(target)
        return PAGES[target]

    result = grade.grade_run(
        run,
        extractor=lambda: FakeModel([]),
        judge=lambda: FakeModel([]),
        capture=capture_again,
        set_root=tmp_path,
        progress=None,
    )
    assert not result["errors"]
    assert seen == [url]
    assert read_json(run / path)["text"] == PAGES[url]
    assert read_json(run / path)["version"] == grade.VERIFY_VERSION


def test_interrupted_grading_pass_keeps_total_unknown_on_resume(tmp_path):
    def setup(run):
        nonlocal path
        path = run / "grading/grading.json"

    class MeterCheckingModel(FakeModel):
        def __call__(self, payload):
            assert read_json(path)["grading_cost"]["in_progress"] is True
            return super().__call__(payload)

    path = None
    run, seen, _ = _grade(tmp_path, setup=setup, model=MeterCheckingModel)
    assert seen
    meta = read_json(path)
    assert "in_progress" not in meta["grading_cost"]
    meta["grading_cost"]["in_progress"] = True
    # Simulate the meter persisted before a crash, before unpriced calls were counted.
    for role in meta["grading_cost"]["by_role"].values():
        role["unpriced_calls"] = 0
    write_json(path, meta)
    assert report.score(run, set_root=tmp_path)["spend"]["grading"]["total_usd"] is None
    result = grade.grade_run(
        run,
        extractor=lambda: MeterCheckingModel([]),
        judge=lambda: MeterCheckingModel([]),
        capture=PAGES.__getitem__,
        set_root=tmp_path,
        progress=None,
    )
    assert result["model_calls"] == 0
    meter = report.score(run, set_root=tmp_path)["spend"]["grading"]
    assert not meter.get("in_progress") and meter["interrupted"]
    assert meter["total_usd"] is None


def test_failed_reclustering_cannot_value_or_report_an_obsolete_cluster(tmp_path):
    fail = False

    class FailingModel(FakeModel):
        def __call__(self, payload):
            if fail and payload["instructions"] == grade.EQUIVALENT:
                raise grade.JudgeTransportError("timed_out")
            return super().__call__(payload)

    run, _, _ = _grade(tmp_path, model=FailingModel)
    path = run / "grading/clusters/Q1.json"
    write_json(path, {**read_json(path), "version": "previous-cluster-method"})
    fail = True
    seen = []
    result = grade.grade_run(
        run,
        extractor=lambda: FailingModel(seen),
        judge=lambda: FailingModel(seen),
        capture=PAGES.__getitem__,
        set_root=tmp_path,
        progress=None,
    )
    assert result["errors"] == ["Q1: model reply unusable: timed_out"]
    # The stale checkpoint is replaced by a fresh one that records unfinished work.
    assert read_json(path)["version"] == grade.CLUSTER_VERSION
    assert read_json(path)["truncated"]
    assert not (run / "grading/judge/Q1.json").exists()
    assert not any(payload["instructions"] == grade.VALUE for payload in seen)
    assert report.score(run, set_root=tmp_path)["questions"][0]["clusters"] == []


def test_clustering_requeues_a_pair_whose_representative_was_absorbed(monkeypatch):
    monkeypatch.setattr(grade, "BATCH", 2)
    monkeypatch.setattr(
        grade, "candidate_pairs", lambda _: [(0, 1, 1), (1, 2, 1), (0, 2, 1)]
    )
    called, progress = [], []

    def judge(payload):
        called.extend(payload["pairs"])
        return {"same": dict.fromkeys((p["p"] for p in payload["pairs"]), 1)}

    claims = [{"id": str(i), "text": f"The fixture processed {i}."} for i in range(3)]
    groups, judged = grade.cluster_claims(
        judge, claims, rng=Random(1), arm_ids=[], record_progress=progress.append
    )
    # Claim 1 stops representing its cluster once claim 0 absorbs it, so the (1, 2)
    # candidate is re-queued; its new representative pair is already judged.
    assert groups == [["0", "1", "2"]]
    assert judged == len(called) == 3
    final = progress[-1]
    assert final["requeued"] == 1 and final["pairs_scanned"] == 3 and not final["truncated"]
    assert final["cluster_sizes"] == {"largest": [3], "singletons": 0, "clusters": 1}
    checkpoint = {
        **final,
        "clusters": [
            {"members": group, "representative": rep}
            for group, rep in zip(final["groups"], final["representatives"])
        ],
    }
    called.clear()
    assert grade.cluster_claims(
        judge, claims, rng=Random(1), arm_ids=[], checkpoint=checkpoint
    ) == (groups, 3)
    assert not called


def test_bounded_grading_resumes_from_persisted_scanned_pairs(tmp_path, monkeypatch):
    recluster = False
    batches = []

    class ClusterModel(FakeModel):
        def __call__(self, payload):
            if not recluster or payload["instructions"] != grade.EQUIVALENT:
                return super().__call__(payload)
            pairs = payload["pairs"]
            batches.append(pairs)
            return {
                "same": dict.fromkeys(
                    (pair["p"] for pair in pairs), int(len(batches) == 1)
                )
            }

    run, _, _ = _grade(tmp_path, model=ClusterModel)
    path = run / "grading/clusters/Q1.json"
    path.unlink()
    recluster = True
    monkeypatch.setattr(grade, "BATCH", 2)
    monkeypatch.setattr(grade, "ROUND_BATCHES", 1)
    monkeypatch.setattr(
        grade,
        "candidate_pairs",
        lambda _: [
            (0, 1, 1),
            (1, 2, 1),
            (0, 2, 1),
            (0, 3, 1),
            (2, 3, 1),
        ],
    )
    options = {
        "extractor": lambda: ClusterModel([]),
        "judge": lambda: ClusterModel([]),
        "capture": PAGES.__getitem__,
        "set_root": tmp_path,
        "progress": None,
        "workers": 3,
    }
    partial = grade.grade_run(run, max_model_calls=2, **options)
    assert partial["errors"] == ["Q1: grading reached --max-model-calls (2)"]
    checkpoint = read_json(path)
    assert checkpoint["truncated"]
    # Round one merged (0, 1) and re-queued (1, 2); round two judged it against
    # the representatives 0 and 2; round three needed a third call, which the limit
    # refused, so its two candidates remain unscanned for resume.
    assert (checkpoint["pairs_scanned"], checkpoint["pairs_judged"]) == (3, 3)
    assert checkpoint["requeued"] == 1 and checkpoint["requeue"] == []
    assert len(checkpoint["verdicts"]) == 3
    assert all("representative" in cl for cl in checkpoint["clusters"])

    resumed = grade.grade_run(run, **options)
    assert not resumed["errors"]
    assert [len(batch) for batch in batches] == [2, 1, 2]
    # The resumed batch pairs the representative of {0, 1} with 3, and 2 with 3.
    assert [(p["a"], p["b"]) for p in batches[-1]] == [
        (batches[0][0]["a"], batches[-1][0]["b"]),
        (batches[0][1]["b"], batches[-1][0]["b"]),
    ]
    final = read_json(path)
    assert not final["truncated"]
    assert (final["pairs_scanned"], final["pairs_judged"]) == (5, 5)


def test_cluster_checkpoint_is_saved_every_round_without_a_call_limit(
    tmp_path, monkeypatch
):
    fail = False
    batches = []

    class ClusterModel(FakeModel):
        def __call__(self, payload):
            if not fail or payload["instructions"] != grade.EQUIVALENT:
                return super().__call__(payload)
            if len(batches) == 2:
                raise grade.InsightError("fixture stop")
            batches.append(payload["pairs"])
            return {"same": dict.fromkeys((p["p"] for p in payload["pairs"]), 0)}

    run, _, _ = _grade(tmp_path, model=ClusterModel)
    path = run / "grading/clusters/Q1.json"
    path.unlink()
    fail = True
    monkeypatch.setattr(grade, "BATCH", 2)
    monkeypatch.setattr(grade, "ROUND_BATCHES", 1)
    monkeypatch.setattr(
        grade,
        "candidate_pairs",
        lambda _: [(0, 1, 1), (1, 2, 1), (0, 2, 1), (0, 3, 1), (2, 3, 1)],
    )
    lines = []
    options = {
        "extractor": lambda: ClusterModel([]),
        "judge": lambda: ClusterModel([]),
        "capture": PAGES.__getitem__,
        "set_root": tmp_path,
        "workers": 1,
    }
    partial = grade.grade_run(run, progress=lines.append, **options)
    assert partial["errors"] == ["Q1: fixture stop"]
    checkpoint = read_json(path)
    assert checkpoint["truncated"] and checkpoint["version"] == grade.CLUSTER_VERSION
    # Four pairs were judged; the failed round leaves the fifth unscanned.
    assert (checkpoint["pairs_scanned"], checkpoint["pairs_judged"]) == (4, 4)
    assert checkpoint["requeue"] == []
    scale = [line for line in lines if line.startswith("cluster Q1:")]
    assert len(scale) == 1 and "5 candidate pairs, unfiltered batch count before re-queuing is 3" in scale[0]
    fail = False
    batches.clear()
    resumed = grade.grade_run(run, progress=None, **options)
    assert not resumed["errors"] and not read_json(path)["truncated"]



def test_resume_assigns_all_cluster_workers_to_the_only_unfinished_question(tmp_path, monkeypatch):
    run, _, _ = _grade(tmp_path)
    clusters = run / "grading" / "clusters"
    assert (clusters / "Q2.json").is_file()
    (clusters / "Q1.json").unlink()
    original = grade.cluster_claims
    assigned = []

    def observe(*args, workers, **kwargs):
        assigned.append(workers)
        return original(*args, workers=workers, **kwargs)

    monkeypatch.setattr(grade, "cluster_claims", observe)
    result = grade.grade_run(
        run, extractor=lambda: FakeModel([]), judge=lambda: FakeModel([]),
        capture=PAGES.__getitem__, set_root=tmp_path, progress=None, workers=4,
    )
    assert not result["errors"]
    assert assigned == [4]


def test_a_v2_verify_record_is_not_reused_under_v4(tmp_path):
    url = "https://a.example/1"
    run, _, _ = _grade(tmp_path)
    path = run / "grading/verify" / f"{report._verify_key(url)}.json"
    record = read_json(path)
    assert record["version"] == grade.VERIFY_VERSION == "insight-verify-v4"
    page = read_json(run / "grading/pages" / f"{report._verify_key(url)}.json")
    texts = sorted(record["verdicts"])
    # The record exactly as v2 wrote it: same page, same claims, old digest and pin.
    stale = {
        **record,
        "digest": grade._sha([texts, page]),
        "version": "insight-verify-v2",
        "verdicts": {text: 0 for text in texts},
    }
    write_json(path, stale)

    seen = []
    result = grade.grade_run(
        run,
        extractor=lambda: FakeModel(seen),
        judge=lambda: FakeModel(seen),
        capture=PAGES.__getitem__,
        seed=7,
        workers=1,
        set_root=tmp_path,
        progress=None,
    )
    assert not result["errors"]
    fresh = read_json(path)
    assert fresh["version"] == grade.VERIFY_VERSION
    assert fresh["verdicts"] != stale["verdicts"]

    # A v4 record whose digest matches is still reused.
    write_json(path, {**fresh, "verdicts": {text: 0 for text in texts}})
    grade.grade_run(
        run,
        extractor=lambda: FakeModel(seen),
        judge=lambda: FakeModel(seen),
        capture=PAGES.__getitem__,
        seed=7,
        workers=1,
        set_root=tmp_path,
        progress=None,
    )
    assert set(read_json(path)["verdicts"].values()) == {0}


def test_a_v3_page_capture_is_captured_again_under_v4(tmp_path):
    url = "https://a.example/1"
    run, _, _ = _grade(tmp_path)
    path = run / "grading/pages" / f"{report._verify_key(url)}.json"
    stale = {**read_json(path), "version": "insight-verify-v3", "text": "stale v3 capture"}
    write_json(path, stale)
    calls = []

    def capture_page(page_url):
        calls.append(page_url)
        return PAGES[page_url]

    grade.grade_run(
        run,
        extractor=lambda: FakeModel([]),
        judge=lambda: FakeModel([]),
        capture=capture_page,
        seed=7,
        workers=1,
        set_root=tmp_path,
        progress=None,
    )
    assert url in calls
    fresh = read_json(path)
    assert fresh["version"] == grade.VERIFY_VERSION == "insight-verify-v4"
    assert fresh["text"] != "stale v3 capture"


@pytest.mark.parametrize(
    "version, reason, refetch",
    [
        ("insight-verify-v3", None, True),
        (grade.VERIFY_VERSION, "http_429", True),
        (grade.VERIFY_VERSION, "http_404", False),
        (grade.VERIFY_VERSION, None, False),
    ],
)
def test_regrade_reuses_only_current_nonretryable_captures(tmp_path, version, reason, refetch):
    run, _, _ = _grade(tmp_path)
    url = "https://a.example/1"
    path = Path("pages") / f"{report._verify_key(url)}.json"
    previous = {
        **read_json(run / "grading" / path),
        "version": version,
        "capture_date": "2026-01-01",
        "resolved_url": "https://other.example/final",
        "text": "Text of previous capture. " * 30,
    }
    if reason is not None:
        previous.update(capture.capture_failed(reason))
    write_json(run / "grading" / path, previous)
    seen = []

    def capture_again(target):
        seen.append(target)
        return PAGES[target]

    result = grade.regrade_run(
        run,
        extraction_version=grade.EXTRACT_V2,
        extractor=lambda: FakeModel([]),
        judge=lambda: FakeModel([]),
        capture=capture_again,
        workers=1,
        set_root=tmp_path,
        progress=None,
    )
    assert not result["errors"]
    assert read_json(run / "grading" / path) == previous
    page = read_json(run / f"grading-{grade.EXTRACT_V2}" / path)
    assert seen == ([url] if refetch else [])
    if refetch:
        assert page["version"] == grade.VERIFY_VERSION
        assert page["text"] == PAGES[url]
    else:
        assert page == previous


def test_grading_refuses_to_start_without_the_pdf_reader(tmp_path, monkeypatch):
    plan, _ = _run(tmp_path)
    run = Path(plan["run_dir"])
    monkeypatch.setitem(sys.modules, "pypdf", None)
    monkeypatch.setattr(grade, "pdf_reader_info", capture.pdf_reader_info)  # The real check.
    for action, options in ((grade.grade_run, {}), (grade.regrade_run, {"extraction_version": "extract-v2"})):
        with pytest.raises(grade.InsightError, match=r"'pdf' extra.*searchlight\[pdf\]"):
            action(
                run,
                extractor=lambda: FakeModel([]),
                judge=lambda: FakeModel([]),
                capture=lambda url: pytest.fail("captured without a PDF reader"),
                set_root=tmp_path,
                progress=None,
                **options,
            )
    assert not (run / "grading").exists()


def test_grading_records_the_pdf_reader(tmp_path, monkeypatch):
    monkeypatch.setattr(grade, "pdf_reader_info", lambda: {"name": "pypdf", "version": "9.9.9"})
    run, _, _ = _grade(tmp_path)
    meta = read_json(run / "grading/grading.json")
    assert meta["pdf_reader"] == {"name": "pypdf", "version": "9.9.9"}


@pytest.mark.parametrize("previous_version", [None, "4.0.0", "5.0.0"])
def test_regrade_checks_cached_pdf_reader(tmp_path, monkeypatch, previous_version):
    run, _, _ = _grade(tmp_path)
    url = "https://a.example/1"
    path = Path("pages") / f"{report._verify_key(url)}.json"
    previous = read_json(run / "grading" / path)
    current_reader = {"name": "pypdf", "version": "5.0.0"}
    monkeypatch.setattr(grade, "pdf_reader_info", lambda: current_reader)
    if previous_version is None:
        previous.pop("pdf_reader")
    else:
        previous["pdf_reader"] = {"name": "pypdf", "version": previous_version}
    write_json(run / "grading" / path, previous)
    seen = []

    def capture_again(target):
        seen.append(target)
        return {**capture.classify_text(PAGES[target]), "pdf_reader": current_reader}

    result = grade.regrade_run(
        run,
        extraction_version=grade.EXTRACT_V2,
        extractor=lambda: FakeModel([]),
        judge=lambda: FakeModel([]),
        capture=capture_again,
        workers=1,
        set_root=tmp_path,
        progress=None,
    )
    assert not result["errors"]
    assert seen == ([] if previous_version == "5.0.0" else [url])
    assert read_json(run / f"grading-{grade.EXTRACT_V2}" / path)["pdf_reader"] == current_reader
    assert read_json(run / "grading" / path) == previous


def test_report_rejects_mixed_verification_versions(tmp_path):
    run, _, _ = _grade(tmp_path)
    gdir = run / "grading"
    path = gdir / "verify" / f"{report._verify_key('https://a.example/1')}.json"
    record = read_json(path)
    write_json(path, {**record, "version": "insight-verify-v3"})
    assert {read_json(p)["version"] for p in (gdir / "verify").glob("*.json")} == {
        "insight-verify-v3",
        "insight-verify-v4",
    }
    with pytest.raises(grade.InsightError, match="finish grading or regrade"):
        report.score(run, set_root=tmp_path)


@pytest.mark.parametrize("legacy_version", ["insight-verify-v3", grade.VERIFY_VERSION])
def test_verification_upgrade_archives_evidence_before_a_failed_refetch(tmp_path, legacy_version):
    run, _, _ = _grade(tmp_path)
    url = "https://a.example/1"
    name = f"{report._verify_key(url)}.json"
    tree = run / "grading"
    page_path, verdict_path = tree / "pages" / name, tree / "verify" / name
    page = read_json(page_path)
    del page["pdf_reader"]
    page["version"] = legacy_version
    record = read_json(verdict_path)
    record["version"] = legacy_version
    write_json(page_path, page)
    write_json(verdict_path, record)
    history = tree / "verification-history"

    def expired(target):
        assert target == url
        assert [read_json(p) for p in (history / "pages" / name[:-5]).glob("*.json")] == [page]
        assert [read_json(p) for p in (history / "verify" / name[:-5]).glob("*.json")] == [record]
        return capture.capture_failed("http_404")

    result = grade.grade_run(
        run, extractor=lambda: FakeModel([]), judge=lambda: FakeModel([]),
        capture=expired, set_root=tmp_path, progress=None,
    )
    assert not result["errors"]
    assert read_json(page_path)["reason"] == "http_404"
    assert set(read_json(verdict_path)["verdicts"].values()) == {None}


def test_publish_redacts_signed_redirect_and_preserves_previous_bundle(tmp_path, monkeypatch):
    from sew.insight import publish

    url = "https://a.example/1"
    signed = "https://publisher.example/article?signature=synthetic-bearer#fragment"
    opened = []

    def open_source(target, **kwargs):
        opened.append(target)
        if target == url:
            headers = Message()
            headers["Location"] = signed.replace("https:", "http:")
            raise HTTPError(target, 302, "Found", headers, BytesIO())
        assert target == signed.split("#")[0]
        return Response(PAGES[url].encode(), "text/plain")

    monkeypatch.setattr(calibrate, "_open_source", open_source)
    run, _, _ = _grade(
        tmp_path, page_capture=lambda target: capture.capture_direct(target) if target == url else PAGES[target],
    )
    assert opened == [url, signed.split("#")[0]]
    tree = run / "grading" / "verify"
    active = tree / f"{report._verify_key(url)}.json"
    record = read_json(active)
    assert record["resolved_url"] == signed.split("#")[0]
    obsolete = tree / "obsolete.json"
    write_json(obsolete, {**record, "url": "https://old.example/unused", "version": "insight-verify-v3"})

    to = tmp_path / "reports" / "2026-11-11-demo-insight"
    publish.publish(run, to, set_root=tmp_path)
    assert not (to / "data/grading/verify" / obsolete.name).exists()
    assert read_json(to / "data/grading/verify" / active.name)["resolved_url"] == "https://publisher.example/article"
    assert read_json(active) == record
    bundle = {path.relative_to(to): path.read_bytes() for path in to.rglob("*") if path.is_file()}
    assert all(b"synthetic-bearer" not in content for content in bundle.values())

    write_json(active, {**record, "version": "insight-verify-v3"})
    with pytest.raises(grade.InsightError, match="finish grading or regrade"):
        publish.publish(run, to, set_root=tmp_path)
    assert {path.relative_to(to): path.read_bytes() for path in to.rglob("*") if path.is_file()} == bundle

    write_json(active, record)
    def fail_site(_repo):
        raise grade.InsightError("site build failed")

    monkeypatch.setattr(publish, "rebuild_site", fail_site)
    with pytest.raises(grade.InsightError, match="site build failed"):
        publish.publish(run, to, set_root=tmp_path)
    assert {path.relative_to(to): path.read_bytes() for path in to.rglob("*") if path.is_file()} == bundle


def test_verification_keeps_verdicts_when_the_active_text_set_shrinks(tmp_path):
    run, _, _ = _grade(tmp_path)
    url = "https://a.example/1"
    key = report._verify_key(url)
    path = run / "grading" / "verify" / f"{key}.json"
    record = read_json(path)
    page = read_json(run / "grading" / "pages" / f"{key}.json")
    record["verdicts"]["An earlier claim for this same page."] = 1
    record["digest"] = grade._sha([grade.VERIFY_VERSION, sorted(record["verdicts"]), grade._digest_page(page)])
    write_json(path, record)

    seen = []
    result = grade.grade_run(
        run, extractor=lambda: FakeModel(seen), judge=lambda: FakeModel(seen),
        capture=PAGES.__getitem__,
        set_root=tmp_path, progress=None,
    )
    assert not result["errors"]
    assert read_json(path) == record
    assert not seen
