"""Offline extraction, replay and evidence tests."""

from __future__ import annotations

import json
from pathlib import Path
from stat import S_IMODE

import pytest

from sew import cli
from sew.insight import grade as G
from sew.insight import run as R
from sew.insight.publish import publish, relink
from sew.insight.report import score, write_report
from sew.providers import UrllibTransport

SOURCE = "https://www.example.test/docs/?utm_source=fixture&rev=2#old"
QUESTION = "Which configuration stores the queue?"
ITEM = {
    "url": SOURCE,
    "title": "Queue guide",
    "published": "2026-01-03",
    "text": "The queue\n uses an append-only log.",
    "page_text": "The log retains entries.",
}


@pytest.mark.parametrize(
    "value",
    [
        1,
        "1",
        " 1 ",
        "[1]",
        "S1",
        "#1",
        "source 1",
        "http://example.test/docs?rev=2&utm_medium=mail#new",
        ["missing", 200, "S1"],
        [None, False, "http://example.test/docs?rev=2"],
    ],
)
def test_resolves_source_forms(value):
    claims = G.extract_cell(
        lambda _: {"claims": [{"text": "The queue uses a log.", "source": value}]},
        QUESTION,
        {"items": [ITEM]},
    )
    assert claims[0]["url"] == SOURCE


@pytest.mark.parametrize(
    "bad",
    [
        0,
        2,
        True,
        1.0,
        "S2",
        "S" + "9" * 5000,
        "https://example.test/docs?rev=3",
        {"n": 1},
        None,
    ],
)
def test_bad_source_is_local_to_claim(bad):
    def model(payload):
        assert "Retry:" not in payload["instructions"]
        return {
            "claims": [
                {"text": f"Claim {i}", "source": value}
                for i, value in enumerate([1, bad, "1"])
            ]
        }

    claims = G.extract_cell(model, QUESTION, {"items": [ITEM]})
    assert [claim["url"] for claim in claims] == [SOURCE, None, SOURCE]


def test_quotes_metadata_and_payload_order():
    second = {
        "url": "https://example.test/other",
        "title": "Other guide",
        "text": "Other evidence.",
    }
    quotes = [
        "THE QUEUE uses an append-only log.",
        "The log retains entries.",
        "Other evidence.",
        " ",
        "x" * 250,
    ]

    def model(payload):
        assert next(iter(payload)) == "sources"
        assert list(payload).index("sources") < list(payload).index("instructions")
        assert payload["sources"] == [
            {"n": 1, **ITEM},
            {"n": 2, "published": None, **second},
        ]
        assert payload["response_contract"]["claims"][0]["source"] == 1
        assert "JSON null" in payload["instructions"]
        return {
            "claims": [
                {"text": f"Claim {i}", "source": 1, "quote": quote}
                for i, quote in enumerate(quotes)
            ]
        }

    claims = G.extract_cell(model, QUESTION, {"items": [ITEM, second]})
    assert [claim["quote_found"] for claim in claims] == [
        True,
        True,
        False,
        False,
        False,
    ]
    assert [claim["quote"] for claim in claims] == [*quotes[:-1], quotes[-1][:200]]


def test_caps_and_implicit_sources():
    items = [{**ITEM, "url": f"https://example.test/{i}"} for i in range(10)]
    calls = []

    def model(payload):
        calls.append(payload)
        result = payload["sources"][0]["n"]
        return {
            "claims": [
                {"text": f"Result {result}, claim {i}", "source": 1} for i in range(100)
            ]
        }

    claims = G.extract_cell(
        model, QUESTION, {"items": items}, extract_mode="per-result"
    )
    assert len(calls) == len(items)
    assert all(len(p["sources"]) == 1 for p in calls)
    assert all("source" not in p["response_contract"]["claims"][0] for p in calls)
    assert all(
        f"at most {G.MAX_CLAIMS_PER_RESULT} claims" in p["instructions"] for p in calls
    )
    assert len(claims) == 60
    assert [claim["url"] for claim in claims[:10]] == [item["url"] for item in items]
    assert all(sum(c["url"] == item["url"] for c in claims) <= 8 for item in items)
    assert (
        len(
            G.extract_cell(
                model, QUESTION, {"items": items[:1]}, extract_mode="per-result"
            )
        )
        == 8
    )
    assert (
        len(G.extract_cell(model, QUESTION, {"items": items}, extract_mode="per-cell"))
        == G.MAX_CLAIMS
    )


def test_answer_uses_one_call_even_in_per_result_mode():
    seen = []

    def model(payload):
        seen.append(payload)
        return {
            "claims": [
                {"text": f"Claim {i}", "source": "[1]", "quote": "A claim"}
                for i in range(80)
            ]
        }

    claims = G.extract_cell(
        model,
        QUESTION,
        {"kind": "answer", "response": f"A claim. {SOURCE}"},
        extract_mode="per-result",
    )
    assert len(seen) == 1 and len(claims) == 60
    assert all(claim["url"] == SOURCE and not claim["quote_found"] for claim in claims)


def test_retry_is_bounded_and_keeps_better_reply():
    replies = iter(
        [
            {
                "claims": [
                    {"text": "First", "source": 1},
                    {"text": "B", "source": None},
                    {"text": "C", "source": "bad"},
                ]
            },
            {"claims": [{"text": "New claim", "source": "bad"}]},
        ]
    )
    seen = []

    def model(payload):
        seen.append(payload)
        return next(replies)

    claims = G.extract_cell(model, QUESTION, {"items": [ITEM]})
    assert [claim["text"] for claim in claims] == ["First", "B", "C"]
    assert len(seen) == 2
    assert "bare JSON integers" in seen[1]["instructions"]


def test_raw_replies_include_corrective_attempt_and_stay_local(
    tmp_path, insight_helpers, monkeypatch
):
    plan, _ = insight_helpers.run(tmp_path)
    run_dir = Path(plan["run_dir"])

    def extractor(payload):
        retried = "Retry:" in payload["instructions"]
        return {
            "trace": "synthetic raw-only marker",
            "claims": [
                {
                    "text": "The queue uses a log.",
                    "source": "[1]" if retried else "wrong",
                }
            ],
        }

    result = G.grade_run(
        run_dir,
        extractor=lambda: extractor,
        judge=lambda: insight_helpers.model([]),
        extract_mode="per-cell",
        capture=insight_helpers.pages.__getitem__,
        set_root=tmp_path,
        progress=None,
    )
    assert result["errors"] == []
    tree = run_dir / "grading" / "extract" / "Q1"
    raw = tree / G.RAW_REPLIES / "exa.search.json"
    attempts = R.read_json(raw)["attempts"]
    assert [attempt["reply"]["claims"][0]["source"] for attempt in attempts] == [
        "wrong",
        "[1]",
    ]
    assert R.read_json(tree / "exa.search.json")["claims"][0]["url"]
    assert S_IMODE(raw.stat().st_mode) == 0o600

    first_batch = R.read_json(raw)
    cell = run_dir / "cells" / "Q1" / "exa.search.json"
    R.write_json(cell, {**R.read_json(cell), "fixture_revision": 2})
    result = G.grade_run(
        run_dir,
        extractor=lambda: extractor,
        judge=lambda: insight_helpers.model([]),
        capture=insight_helpers.pages.__getitem__,
        set_root=tmp_path,
        progress=None,
    )
    assert result["errors"] == []
    latest_batch = R.read_json(raw)
    assert latest_batch["cell_sha"] != first_batch["cell_sha"]
    assert latest_batch["cell_sha"] == R.read_json(tree / "exa.search.json")["cell_sha"]
    assert latest_batch["attempts"] == attempts

    from sew.insight import publish as publisher

    monkeypatch.setattr(publisher, "rebuild_site", lambda _: "skipped in fixture")
    bundle = tmp_path / "reports" / "2026-01-03-fixture"
    publish(run_dir, bundle, set_root=tmp_path)
    target = str(raw.relative_to(run_dir))
    assert relink(f"../{target}") == f"local-only:{target}"
    assert (bundle / "data/grading/extract/Q1/exa.search.json").is_file()
    assert not list(bundle.rglob(G.RAW_REPLIES))
    assert not any(
        "synthetic raw-only marker" in p.read_text() for p in bundle.rglob("*.json")
    )


def _snapshot(tree):
    return {p.relative_to(tree): p.read_bytes() for p in tree.rglob("*") if p.is_file()}


def test_cli_regrade_uses_stored_cells_without_vendor_transport(
    tmp_path, insight_helpers, monkeypatch, capsys
):
    plan, _ = insight_helpers.run(tmp_path)
    run_dir = Path(plan["run_dir"])
    seen = []
    newly_cited = "https://c.example/3"
    model = lambda: insight_helpers.model(seen)  # noqa: E731

    def legacy_extractor(payload):
        reply = model()(payload)
        claim = next(
            (
                claim
                for claim, source in zip(reply["claims"], payload["sources"])
                if source["url"] == newly_cited
            ),
            None,
        )
        if claim is not None:
            claim["source"] = str(claim["source"])
        return reply

    G.grade_run(
        run_dir,
        extractor=lambda: legacy_extractor,
        judge=model,
        extraction_version=G.EXTRACT_V1,
        capture=insight_helpers.pages.__getitem__,
        set_root=tmp_path,
        seed=5,
        progress=None,
    )
    old = run_dir / "grading"
    old_meta = R.read_json(old / "grading.json")
    assert old_meta.pop("extraction_version") == G.EXTRACT_V1
    assert old_meta.pop("extract_mode") == "per-cell"
    R.write_json(old / "grading.json", old_meta)  # simulate a legacy tree
    snapshot = _snapshot(run_dir)
    seen.clear()
    captured = []

    def forbidden(*args, **kwargs):
        pytest.fail("regrade invoked retrieval or vendor transport")

    def capture(url):
        captured.append(url)
        return insight_helpers.pages[url]

    monkeypatch.setattr(R, "run", forbidden)
    monkeypatch.setattr(R, "execute_cell", forbidden)
    monkeypatch.setattr(R, "send_http_request", forbidden)
    monkeypatch.setattr(UrllibTransport, "request", forbidden)
    monkeypatch.setattr(G, "_default_capture", capture)
    monkeypatch.setattr(cli, "HarnessJudgeTransport", lambda **_: model())
    monkeypatch.setattr(G, "load_set", lambda name, root: R.load_set(name, tmp_path))
    monkeypatch.setenv(cli.LIVE_ENV, "1")
    regrade = [
        "insight",
        "regrade",
        "--run",
        str(run_dir),
        "--extraction",
        G.EXTRACT_V2,
        "--max-model-calls",
        "100",
        "--harness-auth",
        "account",
    ]
    assert cli.main(regrade) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["errors"] == [] and summary["seed"] == 5
    assert summary["model_calls"] == len(seen)
    name = summary["grading"]
    assert name == "grading-extract-v2"
    tree = run_dir / name
    assert {
        k: R.read_json(tree / "grading.json")[k]
        for k in ("extraction_version", "extract_mode")
    } == {"extraction_version": G.EXTRACT_V2, "extract_mode": "per-result"}
    assert all(
        list((tree / stage).rglob("*.json"))
        for stage in ("extract", "clusters", "pages", "verify", "judge")
    )
    assert captured == [newly_cited]
    assert all(
        (run_dir / path).read_bytes() == contents for path, contents in snapshot.items()
    )
    assert _snapshot(old) == {
        Path(*path.parts[1:]): data
        for path, data in snapshot.items()
        if path.parts[0] == "grading"
    }

    assert (
        cli.main(["insight", "report", "--run", str(run_dir), "--grading", name]) == 0
    )
    report_dir = run_dir / f"report-{name}"
    report = R.read_json(report_dir / "summary.json")
    assert report["run"]["links"]["grading"] == f"../{name}/grading.json"
    assert (
        report["run"]["comparable_key"]
        != score(run_dir, set_root=tmp_path)["run"]["comparable_key"]
    )
    assert cli.main(regrade) == 2
    assert "already exists" in capsys.readouterr().err

    limited_regrade = regrade + ["--out", "limited", "--extract-mode", "per-cell"]
    assert cli.main(limited_regrade + ["--max-model-calls", "1"]) == 1
    limited = json.loads(capsys.readouterr().out)
    assert limited["model_calls"] == 1
    assert any("--max-model-calls" in error for error in limited["errors"])
    partial = run_dir / "limited"
    completed = {p: p.read_bytes() for p in (partial / "extract").glob("*/*.json")}
    assert completed
    assert cli.main(limited_regrade + ["--resume"]) == 0
    assert json.loads(capsys.readouterr().out)["errors"] == []
    assert all(p.read_bytes() == contents for p, contents in completed.items())
    with pytest.raises(G.InsightError, match="version or mode"):
        G.grade_run(
            run_dir,
            extractor=forbidden,
            judge=forbidden,
            extraction_version=G.EXTRACT_V2,
            set_root=tmp_path,
            progress=None,
        )
    with pytest.raises(G.InsightError, match="version or mode"):
        G.grade_run(
            run_dir,
            extractor=forbidden,
            judge=forbidden,
            grading=name,
            extract_mode="per-cell",
            set_root=tmp_path,
            progress=None,
        )
    assert (old / "grading.json").read_bytes() == snapshot[Path("grading/grading.json")]


def test_private_regrade_preserves_mode_and_publish_refusal(tmp_path, insight_helpers):
    plan, _ = insight_helpers.run(tmp_path)
    run_dir = Path(plan["run_dir"]).resolve()
    manifest_path = run_dir / "manifest.json"
    R.write_json(
        manifest_path,
        {**R.read_json(manifest_path), "visibility": "private"},
        private=True,
    )
    state_link = tmp_path / "linked-state"
    state_link.symlink_to(run_dir.parent, target_is_directory=True)
    run_dir = state_link / run_dir.name
    tree = run_dir / "grading-extract-v2"
    model = lambda: insight_helpers.model([])  # noqa: E731
    summary = G.regrade_run(
        run_dir,
        extraction_version=G.EXTRACT_V2,
        extractor=model,
        judge=model,
        capture=insight_helpers.pages.__getitem__,
        set_root=tmp_path,
        progress=None,
    )
    assert not summary["errors"]
    assert S_IMODE(tree.stat().st_mode) == 0o700
    assert all(S_IMODE(p.stat().st_mode) == 0o600 for p in tree.rglob("*.json"))
    report = write_report(run_dir, set_root=tmp_path, grading=tree.name)
    assert "history" not in report
    assert all(
        S_IMODE(Path(report[key]).stat().st_mode) == 0o600
        for key in ("summary", "report", "dashboard")
    )
    with pytest.raises(G.InsightError, match="private"):
        publish(run_dir, tmp_path / "reports" / "2026-01-03-fixture")


def test_extraction_uses_first_reply_after_corrective_transport_failure():
    from sew.judge_transport import JudgeTransportError

    replies = iter([{"claims": [{"text": "The queue uses a log.", "source": 99}]}])

    def extractor(_):
        reply = next(replies, None)
        if reply is None:
            raise JudgeTransportError("timed_out")
        return reply

    assert G.extract_cell(
        extractor, QUESTION, {"items": [ITEM]}, extract_mode="per-cell"
    ) == [
        {
            "text": "The queue uses a log.",
            "url": None,
            "quote": "",
            "quote_found": False,
        },
    ]


def test_grade_refuses_busy_grading_tree(tmp_path, insight_helpers):
    import os
    from fcntl import LOCK_EX, flock

    plan, _ = insight_helpers.run(tmp_path)
    run = Path(plan["run_dir"])
    tree = run / "grading"
    tree.mkdir()
    fd = os.open(tree, os.O_RDONLY)
    try:
        flock(fd, LOCK_EX)
        with pytest.raises(G.InsightError, match="grading tree 'grading' is in use"):
            G.grade_run(
                run, extractor=None, judge=None, set_root=tmp_path, progress=None
            )
    finally:
        os.close(fd)


def test_history_identifies_the_tree_that_supplied_the_entry(tmp_path, insight_helpers):
    plan, _ = insight_helpers.run(tmp_path)
    run = Path(plan["run_dir"])
    models = dict(
        extractor=lambda: insight_helpers.model([]),
        judge=lambda: insight_helpers.model([]),
    )
    for tree in ("grading", "grading-alternate"):
        G.grade_run(
            run,
            grading=tree,
            set_root=tmp_path,
            progress=None,
            capture=insight_helpers.pages.__getitem__,
            seed=7,
            **models,
        )
        result = write_report(run, grading=tree, set_root=tmp_path)
        (entry,) = R.read_json(Path(result["history"]))["runs"].values()
        assert entry["grading"] == tree
