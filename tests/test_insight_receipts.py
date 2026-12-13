"""An oversized paid response keeps its full body; a legacy cut receipt is disclosed."""

import gzip
import json
from pathlib import Path
from time import monotonic

import pytest
from conftest import KEYS, PAGES, FakeModel, Transport, _run
from sew.insight import answers, grade
from sew.insight import run as run_module
from sew.insight.catalog import load_profiles
from sew.insight.receipts import (
    FULL_KEY,
    PENDING_KEY,
    ReceiptError,
    is_stub,
    load_response,
    read_cell,
    save_cell,
    sidecar_path,
)
from sew.insight.run import RAW_CHARS, execute_cell, reprice, write_json
from sew.providers import CredentialResolver, HttpResponse

QUESTION = {"id": "Q1", "text": "How does the buffer work?"}
VALUES = {"QUERY": QUESTION["text"], "RESEARCH_BRIEF": "Explain the buffer."}
FINAL = (
    "The sensor reported eight readings [web:1].\n\nIt shuts down on error [31]. Done."
)
USAGE = {"cost": {"total_cost": 0.21, "currency": "USD"}}


def agent_response():
    """An agent-shaped body whose tool traces push the final message past RAW_CHARS."""
    trace = "x" * 200_000
    output = [
        {
            "type": "search_results",
            "queries": ["synthetic"],
            "results": [
                {
                    "id": 31,
                    "url": "https://example.org/lifecycle",
                    "snippet": "Lifecycle.",
                },
                {
                    "id": 1,
                    "url": "https://example.org/measurement",
                    "snippet": "Reading.",
                },
            ],
        },
        *({"type": "code_mode_call", "trace": f"{n}:{trace}"} for n in range(6)),
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "annotations": [], "text": FINAL}],
        },
    ]
    return {
        "object": "response",
        "status": "completed",
        "output": output,
        "usage": USAGE,
    }


def run_cell(body):
    profile = load_profiles(["perplexity.research"])["perplexity.research"]

    class Transport:
        def request(self, method, url, *, headers, json_body, timeout_seconds):
            return HttpResponse(200, body)

    return execute_cell(
        profile,
        QUESTION,
        values=VALUES,
        transport=Transport(),
        resolver=CredentialResolver(
            environ={**KEYS, "SEW_PERPLEXITY_API_KEY": "pplx-fixture-key"}
        ),
        sleep=lambda _: None,
        clock=monotonic,
    )


def stored(tmp_path, body):
    record = run_cell(body)
    path = tmp_path / "cells" / "Q1" / f"{record['arm_id']}.json"
    save_cell(path, record, write_json)
    return record, path


def test_oversized_response_is_stored_whole_and_renders_like_inline(tmp_path):
    body = agent_response()
    assert len(json.dumps(body)) > RAW_CHARS
    record, path = stored(tmp_path, body)
    assert record["http_receipt_version"] == "insight-http-v2"
    assert PENDING_KEY in record and PENDING_KEY not in json.loads(path.read_text())

    cell = json.loads(path.read_text())
    stub = cell["response"]
    assert set(stub) == {FULL_KEY, "sha256", "chars"} and path.stat().st_size < 5_000
    assert (
        stub[FULL_KEY]
        == sidecar_path(path).name
        == f"{record['arm_id']}.response.json.gz"
    )
    assert stub["chars"] == len(json.dumps(body, default=str))
    assert json.loads(gzip.decompress(sidecar_path(path).read_bytes())) == body

    loaded = read_cell(path)
    assert load_response(loaded) == body
    inline = {**cell, "response": body}
    from_sidecar, from_inline = answers.render(loaded), answers.render(inline)
    assert from_sidecar == from_inline
    assert from_sidecar.render["renderer"] == "perplexity-agent"
    assert FINAL.split("\n")[0].split(" [")[0] in from_sidecar.answer_text
    assert "truncated_receipt" not in from_sidecar.render
    # Usage came from the live body, so the receipt is priced even though it is a stub.
    assert (
        record["cost"]["usd"] == pytest.approx(0.21)
        and record["cost"]["basis"] == "measured"
    )


def test_small_response_stays_inline_and_a_rerun_drops_a_stale_sidecar(tmp_path):
    _, path = stored(tmp_path, agent_response())
    assert sidecar_path(path).is_file()
    small = run_cell({"output": [], "usage": USAGE})
    save_cell(path, small, write_json)
    assert not sidecar_path(path).exists()
    assert read_cell(path)["response"] == {"output": [], "usage": USAGE}


def test_sidecar_that_is_altered_or_missing_raises(tmp_path):
    _, path = stored(tmp_path, agent_response())
    cell = read_cell(path)
    original = sidecar_path(path).read_bytes()

    sidecar_path(path).write_bytes(gzip.compress(b'{"output": []}'))
    with pytest.raises(ReceiptError, match="sha256"):
        load_response(cell)
    with pytest.raises(ReceiptError, match="sha256"):
        answers.render(cell)

    sidecar_path(path).write_bytes(b"not gzip")
    with pytest.raises(ReceiptError, match="cannot be read"):
        load_response(cell)

    sidecar_path(path).unlink()
    with pytest.raises(ReceiptError, match="missing"):
        load_response(cell)
    with pytest.raises(ReceiptError, match="missing"):
        answers.render(cell)

    sidecar_path(path).write_bytes(original)
    assert load_response(cell)["usage"] == USAGE
    with pytest.raises(ReceiptError, match="location is unknown"):
        load_response(dict(cell))  # A copy that lost its path cannot guess one.
    assert load_response(dict(cell), path)["usage"] == USAGE


def test_legacy_truncated_stub_renders_unavailable_and_is_not_extracted():
    record = {
        "arm_id": "perplexity.research",
        "request": {"url": "https://api.perplexity.ai/v1/agent"},
        "response": {
            "_truncated": '{"output": [{"type": "code_mode_call", "trace": "x'
        },
    }
    assert load_response(record) == record["response"]  # Legacy stays legacy.
    rendered = answers.render(record)
    assert rendered.answer_text == "answer unavailable: receipt truncated"
    assert rendered.sources == [] and rendered.render["truncated_receipt"] is True
    assert "trace" not in rendered.answer_text

    class NoModel:
        def __call__(self, payload):
            pytest.fail("a lost answer must not be sent to the extractor")

    assert grade._has_answer_material(record)
    for version, mode in (
        (grade.EXTRACT_V1, "per-cell"),
        (grade.EXTRACT_V2, "per-cell"),
    ):
        assert (
            grade.extract_cell(
                NoModel(), "Q?", record, extraction_version=version, extract_mode=mode
            )
            == []
        )


def test_reprice_reads_usage_from_the_sidecar(tmp_path):
    profile = load_profiles(["perplexity.research"])["perplexity.research"]
    _, path = stored(tmp_path, agent_response())
    # An older cell shape carries no per-call usage, so repricing must read the response.
    cell = read_cell(path)
    cell["cost"] = {"usd": 0.01, "basis": "measured", "credits": None}
    cell.pop("request", None)
    write_json(path, dict(cell))
    write_json(
        tmp_path / "manifest.json",
        {"run_id": "synthetic", "profiles": {profile.arm_id: {"profile": profile.raw}}},
    )
    result = reprice(tmp_path)
    assert result["usd"] == pytest.approx(0.21)

    sidecar_path(path).write_bytes(gzip.compress(b'{"usage": {}}'))
    with pytest.raises(ReceiptError, match="sha256"):
        reprice(tmp_path)


def test_published_cell_from_an_oversized_response_holds_no_sidecar_content(tmp_path):
    import test_insight as base
    from sew.insight.publish import publish

    run_dir = base._reported(tmp_path)
    marker = "SIDECAR-ONLY-CONTENT-7f3a"
    cell_file = run_dir / "cells" / "Q1" / "exa.search.json"
    cell = json.loads(cell_file.read_text())
    body = (
        {**cell["response"], "trace": marker * 100_000}
        if isinstance(cell["response"], dict)
        else None
    )
    assert body is not None
    text = json.dumps(body, default=str)
    sidecar = sidecar_path(cell_file)
    sidecar.write_bytes(gzip.compress(text.encode()))
    from sew.insight.receipts import stub_for

    write_json(cell_file, {**cell, "response": stub_for(sidecar.name, text)})

    to = tmp_path / "repo" / "reports" / "2026-11-11-demo-insight"
    (to.parent).mkdir(parents=True)
    publish(run_dir, to, set_root=tmp_path)
    published = [p for p in to.rglob("*") if p.is_file()]
    assert not [p for p in published if p.name.endswith(".gz") or "response" in p.name]
    assert marker not in "".join(p.read_text(errors="ignore") for p in published)
    out = json.loads((to / "data" / "cells" / "Q1" / "exa.search.json").read_text())
    assert out["response"] == {"local_only": True, "chars": len(text)}


def test_sidecar_is_scrubbed_of_the_credential(tmp_path):
    body = agent_response()
    body["output"][1]["trace"] = "echoed pplx-fixture-key " + body["output"][1]["trace"]
    _, path = stored(tmp_path, body)
    text = gzip.decompress(sidecar_path(path).read_bytes()).decode()
    assert "pplx-fixture-key" not in text and "<redacted:credential>" in text
    assert load_response(read_cell(path))["usage"] == USAGE


# -- review follow-ups: interrupted writes, reports, fan-out, legacy extracts, damage ---

ANSWER_TEXT = "Kiro uses spec files. See https://d.example/4"
BIG_ANSWER = ANSWER_TEXT + "\n\n" + "padding " * 150_000


class OversizedAnswers(Transport):
    """The fixture vendors, except that the async research answer is over the cap."""

    def request(self, method, url, **kwargs):
        if url.endswith("/result"):
            self.calls.append((method, url, dict(kwargs["headers"]), None))
            return HttpResponse(200, {"output": {"content": BIG_ANSWER}})
        return super().request(method, url, **kwargs)


def _graded_oversized(tmp_path):
    plan, _ = _run(tmp_path, transport=OversizedAnswers())
    run_dir = Path(plan["run_dir"])
    seen = []
    grade.grade_run(
        run_dir,
        extractor=lambda: FakeModel(seen),
        judge=lambda: FakeModel(seen),
        capture=PAGES.__getitem__,
        seed=7,
        workers=2,
        set_root=tmp_path,
        progress=None,
    )
    return run_dir


def test_resume_finalizes_a_sidecar_published_before_the_cell_was_committed(
    tmp_path, monkeypatch
):
    options = {"arms": ["parallel.research"], "question_ids": ["Q1"]}
    real = run_module.write_json

    def crash_on_the_cell(path, data, **kwargs):
        if (
            Path(path).name == "parallel.research.json"
            and Path(path).parent.name == "Q1"
        ):
            raise KeyboardInterrupt  # The process stops after the body reached disk.
        return real(path, data, **kwargs)

    monkeypatch.setattr(run_module, "write_json", crash_on_the_cell)
    with pytest.raises(KeyboardInterrupt):
        _run(tmp_path, transport=OversizedAnswers(), **options)
    monkeypatch.setattr(run_module, "write_json", real)

    transport = OversizedAnswers()
    plan, _ = _run(tmp_path, transport=transport, **options)
    assert not transport.calls  # The one paid attempt is never sent again.
    run_dir = Path(plan["run_dir"])
    path = run_dir / "cells" / "Q1" / "parallel.research.json"
    cell = read_cell(path)
    assert cell["status"] == "ok" and cell.get("error_class") is None
    assert sidecar_path(path).is_file()
    assert load_response(cell)["output"]["content"] == BIG_ANSWER
    assert "Kiro uses spec files." in answers.render(cell).answer_text
    assert "pending" not in json.loads((run_dir / "ledger.json").read_text())
    assert sorted(p.name for p in path.parent.iterdir()) == [
        path.name,
        sidecar_path(path).name,
    ]


def interrupt_receipt_stage(monkeypatch, *, legacy_files=None):
    """Stop at stage publication, optionally leaving the previous on-disk layout."""
    replace = Path.replace

    def interrupt(path, target):
        target = Path(target)
        if not target.name.endswith(".staged") or not path.is_dir():
            return replace(path, target)
        if legacy_files is None:
            replace(path, target)
        else:
            stem = target.name.removeprefix(".").removesuffix(".staged")
            replace(path / "body", target.with_name(f"{stem}.body.staged"))
            if legacy_files == 2:
                replace(path / "receipt", target.with_name(f"{stem}.cell.staged"))
        raise KeyboardInterrupt

    monkeypatch.setattr(Path, "replace", interrupt)


def test_resume_at_first_published_stage_keeps_the_successful_receipt(tmp_path, monkeypatch):
    options = {"arms": ["parallel.research"], "question_ids": ["Q1"]}
    with monkeypatch.context() as patch:
        interrupt_receipt_stage(patch)
        with pytest.raises(KeyboardInterrupt):
            _run(tmp_path, transport=OversizedAnswers(), **options)
    transport = OversizedAnswers()
    plan, result = _run(tmp_path, transport=transport, **options)
    cell = read_cell(Path(plan["run_dir"]) / "cells/Q1/parallel.research.json")
    assert not transport.calls
    assert cell["status"] == "ok" and cell.get("error_class") is None
    assert load_response(cell)["output"]["content"] == BIG_ANSWER
    assert "stopped" not in result


def test_resume_keeps_a_staged_body_whose_receipt_was_never_written(
    tmp_path, monkeypatch
):
    options = {"arms": ["parallel.research"], "question_ids": ["Q1"]}
    with monkeypatch.context() as patch:
        interrupt_receipt_stage(patch, legacy_files=1)
        with pytest.raises(KeyboardInterrupt):
            _run(tmp_path, transport=OversizedAnswers(), **options)

    transport = OversizedAnswers()
    plan, result = _run(tmp_path, transport=transport, **options)
    assert not transport.calls  # The one paid attempt is never sent again.
    run_dir = Path(plan["run_dir"])
    path = run_dir / "cells" / "Q1" / "parallel.research.json"
    cell = read_cell(path)
    assert cell["error_class"] == "recovered_staged_response"
    assert cell["error_class"] != "interrupted_submission"
    assert cell["uncertain_submission"] and cell["status"] == "error"
    assert load_response(cell)["output"]["content"] == BIG_ANSWER
    assert "pending" not in json.loads((run_dir / "ledger.json").read_text())
    assert result["stopped"]["reason"] == "unreconciled_submission"  # Spend is reported.
    assert sorted(p.name for p in path.parent.iterdir()) == [
        path.name,
        sidecar_path(path).name,
    ]


def test_a_stop_while_recovering_a_bare_body_is_itself_recoverable(
    tmp_path, monkeypatch
):
    options = {"arms": ["parallel.research"], "question_ids": ["Q1"]}
    with monkeypatch.context() as patch:
        interrupt_receipt_stage(patch, legacy_files=1)
        with pytest.raises(KeyboardInterrupt):
            _run(tmp_path, transport=OversizedAnswers(), **options)
    run_dir = next(tmp_path.rglob("ledger.json")).parent
    cell_file = run_dir / "cells" / "Q1" / "parallel.research.json"
    real_json = run_module.write_json

    def crash_on_the_cell(path, data, **kwargs):
        if Path(path) == cell_file:
            raise KeyboardInterrupt
        return real_json(path, data, **kwargs)

    monkeypatch.setattr(run_module, "write_json", crash_on_the_cell)
    with pytest.raises(KeyboardInterrupt):
        _run(tmp_path, transport=OversizedAnswers(), **options)
    monkeypatch.setattr(run_module, "write_json", real_json)

    transport = OversizedAnswers()
    _run(tmp_path, transport=transport, **options)
    assert not transport.calls
    cell = read_cell(cell_file)
    assert cell["error_class"] == "recovered_staged_response"
    assert load_response(cell)["output"]["content"] == BIG_ANSWER


def test_a_staged_body_with_no_reservation_to_attach_to_is_reported(tmp_path):
    from sew.insight.receipts import finalize_staged

    path = tmp_path / "Q1" / "arm.json"
    path.parent.mkdir()
    (path.parent / "arm.rid.body.staged").write_bytes(gzip.compress(b"{}"))
    with pytest.raises(ReceiptError, match="has no receipt"):
        finalize_staged(path, "rid", write_json)
    assert (path.parent / "arm.rid.body.staged").is_file()


def test_report_and_publish_find_the_sidecar_of_a_graded_answer_cell(tmp_path):
    from sew.insight.publish import publish
    from sew.insight.report import write_report

    run_dir = _graded_oversized(tmp_path)
    cell_file = run_dir / "cells" / "Q1" / "parallel.research.json"
    assert is_stub(json.loads(cell_file.read_text())["response"])
    extract = json.loads(
        (run_dir / "grading" / "extract" / "Q1" / "parallel.research.json").read_text()
    )
    assert extract["claims"]  # The oversized answer cell was graded.

    write_report(run_dir, set_root=tmp_path)
    to = tmp_path / "repo" / "reports" / "2026-11-11-demo-insight"
    to.parent.mkdir(parents=True)
    publish(run_dir, to, set_root=tmp_path)
    assert (to / "summary.json").is_file()
    assert not [p for p in to.rglob("*") if p.name.endswith(".gz")]


class FacetTransport:
    def __init__(self, bodies):
        self.bodies, self.calls = bodies, []

    def request(self, method, url, *, headers, json_body, timeout_seconds):
        self.calls.append(json_body["query"])
        return HttpResponse(200, self.bodies[json_body["query"]])


@pytest.mark.parametrize("oversized", [0, 2])
def test_fanout_receipt_keeps_an_oversized_facet_whole(tmp_path, oversized):
    import test_insight_queries as q

    q._variant(tmp_path, fanout=q.FANOUT)
    pad = "padding " * 150_000
    bodies = {
        facet: {
            "results": [
                {"url": f"https://example.test/{n}", "title": "T", "text": "Snippet"}
            ],
            **({"debug": pad} if n == oversized else {}),
        }
        for n, facet in enumerate(q.FACETS)
    }
    model = q.Model({**q.WRITTEN, "facets": q.FACETS})
    plan = q._plan(tmp_path, arms=[q.ARM], question_ids=["Q1"], extractor_model=q.MODEL)
    summary = run_module.run(
        plan,
        writer=lambda: model,
        transport=FacetTransport(bodies),
        sleep=lambda _: None,
        resolver=CredentialResolver(environ=KEYS),
        progress=None,
    )
    assert summary["status_counts"] == {"ok": 1}
    path = Path(plan["run_dir"]) / "cells" / "Q1" / f"{q.ARM}.json"
    stub = json.loads(path.read_text())["response"]
    assert set(stub) == {FULL_KEY, "sha256", "chars"}
    rounds = load_response(read_cell(path))["rounds"]
    assert [len(r) for r in rounds] == [4]
    assert rounds[0][oversized]["debug"] == pad  # Whole, not a nested stub.
    assert all(FULL_KEY not in call for call in rounds[0])
    assert [sidecar.name for sidecar in path.parent.glob("*.gz")] == [
        sidecar_path(path).name
    ]


def _legacy_truncated(path, run_dir):
    cell = json.loads(path.read_text())
    cell["response"] = {"_truncated": '{"output": [{"type": "code_mode_call"'}
    run_module.write_json(path, cell)
    key = path.parent.name, path.stem
    extract_file = run_dir / "grading" / "extract" / key[0] / f"{key[1]}.json"
    extract = json.loads(extract_file.read_text())
    extract["cell_sha"] = grade._sha(read_cell(path))
    run_module.write_json(extract_file, extract)


def test_extract_of_a_legacy_truncated_answer_loses_credit_but_items_keep_it(tmp_path):
    from sew.insight.report import write_report

    run_dir = _graded_oversized(tmp_path)
    answer = run_dir / "cells" / "Q1" / "parallel.research.json"
    search = run_dir / "cells" / "Q1" / "exa.search.json"

    def current():
        return {
            (p.parent.name, p.stem): read_cell(p)
            for p in sorted((run_dir / "cells").glob("*/*.json"))
        }

    before = {
        c["arm_id"] for c in grade.load_claims(run_dir, current_cells=current())["Q1"]
    }
    assert {"parallel.research", "exa.search"} <= before
    _legacy_truncated(answer, run_dir)
    _legacy_truncated(search, run_dir)  # Its items were the extraction input.
    for cells in (current(), None):  # Without current cells the files are read.
        arms = {
            c["arm_id"] for c in grade.load_claims(run_dir, current_cells=cells)["Q1"]
        }
        assert "parallel.research" not in arms and "exa.search" in arms
    extract = json.loads(
        (run_dir / "grading" / "extract" / "Q1" / "parallel.research.json").read_text()
    )
    assert not grade.extract_matches_cell(
        extract, current()[("Q1", "parallel.research")]
    )
    kept = json.loads(
        (run_dir / "grading" / "extract" / "Q1" / "exa.search.json").read_text()
    )
    assert grade.extract_matches_cell(kept, current()[("Q1", "exa.search")])
    write_report(run_dir, set_root=tmp_path)
    summary = json.loads((run_dir / "report" / "summary.json").read_text())
    cells = {q["id"]: q["cells"] for q in summary["questions"]}["Q1"]
    assert cells["parallel.research"]["omitted"] == "grading_incomplete"
    assert cells["exa.search"]["omitted"] is None


def _claim_arms(summary, qid="Q1"):
    return sorted(
        {
            claim["arm"]
            for question in summary["questions"]
            if question["id"] == qid
            for cluster in question["clusters"]
            for claim in cluster["claims"]
        }
    )


def test_replay_of_a_bundle_keeps_a_truncated_answers_extract_rejected(tmp_path):
    import shutil

    from sew.insight.publish import publish
    from sew.insight.report import score

    run_dir = _graded_oversized(tmp_path)
    answer = run_dir / "cells" / "Q1" / "parallel.research.json"
    _legacy_truncated(answer, run_dir)  # The search arm's result-item extract stays valid.
    to = tmp_path / "repo" / "reports" / "2026-11-11-demo-insight"
    to.parent.mkdir(parents=True)
    publish(run_dir, to, set_root=tmp_path)
    data = to / "data"
    summary = json.loads((to / "summary.json").read_text())
    assert "parallel.research" not in _claim_arms(summary)
    assert "exa.search" in _claim_arms(summary)

    extract = Path("grading") / "extract" / "Q1" / "parallel.research.json"
    assert not (data / extract).exists()  # A rejected extract is not shipped.
    assert (data / "grading" / "extract" / "Q1" / "exa.search.json").is_file()
    stub = json.loads((data / "cells" / "Q1" / "parallel.research.json").read_text())
    assert stub["response"]["truncated_receipt"] is True

    replay = score(data, set_root=tmp_path)
    assert _claim_arms(replay) == _claim_arms(summary)
    assert replay["pool"] == summary["pool"]

    # Even a copied extract cannot restore credit: the public cell says its receipt was cut.
    shutil.copy(run_dir / extract, data / extract)
    again = score(data, set_root=tmp_path)
    assert "parallel.research" not in _claim_arms(again)
    assert again["pool"] == summary["pool"]


def test_damaged_deflate_block_is_a_receipt_error_not_a_crash(tmp_path):
    import zlib

    _, path = stored(tmp_path, agent_response())
    cell = read_cell(path)
    damaged = bytearray(sidecar_path(path).read_bytes())
    damaged[10] = 0x07  # A valid gzip header, then a block type that does not exist.
    with pytest.raises(zlib.error):
        gzip.decompress(bytes(damaged))
    sidecar_path(path).write_bytes(bytes(damaged))
    with pytest.raises(ReceiptError, match="cannot be read"):
        load_response(cell)


def test_legacy_report_and_replay_exclude_truncated_answers_and_stale_valuation(tmp_path):
    from sew.insight.publish import publish
    from sew.insight.report import score

    run_dir = _graded_oversized(tmp_path)
    manifest_path = run_dir / "manifest.json"
    manifest = run_module.read_json(manifest_path)
    write_json(manifest_path, {**manifest, "version": run_module.LEGACY_RUN_VERSION})
    grading = run_dir / "grading"
    claims = grade.load_claims(run_dir)["Q1"]
    search = next(c for c in claims if c["arm_id"] == "exa.search" and c.get("url"))
    answer = next(c for c in claims if c["arm_id"] == "parallel.research" and c.get("url"))
    write_json(grading / "clusters/Q1.json", {
        "clusters": [{"id": "old", "members": [search["id"], answer["id"]]}],
    })
    write_json(grading / "judge/Q1.json", {
        "values": {"old": {"score": 3, "reason": "Based on the lost answer"}},
    })
    before = score(run_dir, set_root=tmp_path)
    assert before["questions"][0]["clusters"][0]["value"] == 3
    for arm in ("parallel.research", "exa.search"):
        _legacy_truncated(run_dir / "cells/Q1" / f"{arm}.json", run_dir)
    to = tmp_path / "repo/reports/2026-11-11-demo-insight"
    publish(run_dir, to, set_root=tmp_path)
    data = to / "data"
    published = run_module.read_json(to / "summary.json")
    replay = score(data, set_root=tmp_path)
    assert replay["pool"] == published["pool"]
    assert replay["pool"]["weighted"] == before["pool"]["weighted"] - 3
    assert replay["questions"][0]["clusters"] == []
    assert replay["metrics"]["exa.search"]["weighted"]["n"] == 1
    assert not (data / "grading/extract/Q1/parallel.research.json").exists()
    assert (data / "grading/extract/Q1/exa.search.json").is_file()
    assert grade.load_claims(data)["Q1"]
    assert "data/grading/extract/Q1/parallel.research.json" not in json.dumps(published)
    cell = read_cell(data / "cells/Q1/parallel.research.json")
    assert cell["response"].get("truncated_receipt") is True
    assert not grade.extract_matches_cell({}, cell)


def test_report_versions_incomplete_grading_for_a_non_audited_run(tmp_path):
    from sew.insight.report import REPORT_VERSION, score

    run_dir = _graded_oversized(tmp_path)
    manifest_path = run_dir / "manifest.json"
    manifest = run_module.read_json(manifest_path)
    write_json(manifest_path, {**manifest, "topic": {"id": "example"}})
    method_path = run_dir / "grading/grading.json"
    method = run_module.read_json(method_path)
    write_json(method_path, {**method, "incomplete_questions": ["Q1"]})
    summary = score(run_dir, set_root=tmp_path)
    assert summary["method_versions"]["report"] == REPORT_VERSION
    assert summary["metrics"]["exa.search"]["weighted"]["n"] == 1
    assert any("Excluded from scoring because grading is incomplete: Q1" in c
               for c in summary["caveats"])
