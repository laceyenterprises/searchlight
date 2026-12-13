"""An oversized paid response keeps its full body; a legacy cut receipt is disclosed."""

import gzip
import json
from time import monotonic

import pytest
from conftest import KEYS
from sew.insight import answers, grade
from sew.insight.catalog import load_profiles
from sew.insight.receipts import (
    FULL_KEY,
    PENDING_KEY,
    ReceiptError,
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
