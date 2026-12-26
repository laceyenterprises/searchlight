"""Offline checks for the shared writer inputs and pre-registered search rounds."""

import json
import socket
import threading
from datetime import date
from pathlib import Path

import pytest
import yaml
from conftest import KEYS, WRITTEN, Transport, _plan, _profiles, _run

from sew.insight.catalog import (
    InsightError,
    digest,
    load_shared,
    parse_profile,
    placeholders,
    request_body,
)
from sew.insight.publish import sanitize_cell
from sew.insight.queries import WriterReplyError, merge_rounds
from sew.insight.run import QueryModel, cell_path, read_json, run, write_queries
from sew.judge_transport import JudgeTransportError
from sew.providers import CredentialResolver, HttpResponse
from sew.worker_classes import WorkerClassStop

QUESTION = {"id": "Q1", "text": "How do background coding agents work?"}
FACETS = [
    *WRITTEN["facets"],
    "How do background agents retry jobs?",
    "How do background agents report job status?",
]
FANOUT = {"source": "facets", "merge": "round_robin", "max_queries": 4}
FOLLOWUP = {"max_queries": 2, "model": "{{EXTRACTOR_MODEL}}"}
ARM = "exa.search.variant"
MODEL = "claude-sonnet-5-5"


def _variant(tmp_path, **overrides):
    directory = tmp_path / "profiles"
    if not directory.exists():
        _profiles(tmp_path)
    profile = read_json(directory / "exa.search.json")
    profile.update(variant="variant", post_steps=[], **overrides)
    (directory / f"{ARM}.json").write_text(json.dumps(profile))
    return profile


def _cell(plan, arm=ARM, qid="Q1"):
    return read_json(cell_path(Path(plan["run_dir"]), qid, arm))


class Model:
    model_id = MODEL
    usage = {
        "input": 1000,
        "output": 80,
        "reasoning": 20,
        "cache_write": 0,
        "total_billable": 1100,
    }

    def __init__(self, *replies):
        self.replies = iter(replies)
        self.calls = []

    def __call__(self, payload):
        self.calls.append(payload)
        return next(self.replies)


class SearchTransport:
    def __init__(self, results, *, gate=None):
        self.calls = []
        self.results = results
        self.gate = gate

    def request(self, method, url, *, headers, json_body, timeout_seconds):
        query = json_body["query"]
        self.calls.append(query)
        if self.gate:
            self.gate.wait(timeout=2)
        return self.results[query]


def _results(*urls, cost=None):
    return HttpResponse(
        200,
        {
            "results": [
                {"url": url, "title": f"Title {url[-1]}", "text": f"Snippet {url[-1]}"}
                for url in urls
            ],
            **({"costDollars": {"total": cost}} if cost is not None else {}),
        },
    )


def test_writer_reports_approval_without_retry():
    calls = []

    def approval_required(payload):
        calls.append(payload)
        raise JudgeTransportError("approval_requested")

    with pytest.raises(WriterReplyError, match="approval_requested"):
        write_queries(approval_required, load_shared(), QUESTION)
    assert len(calls) == 1


def test_writer_accepts_exact_limits_and_records_version():
    reply = {
        **WRITTEN,
        "objective": "x" * 1000,
        "facets": FACETS,
        "keyword_queries": [
            "background agent setup",
            "background agents task isolation sandbox runtime",
        ],
    }
    model = Model(reply)
    assert write_queries(model, load_shared(), QUESTION) == {
        **reply,
        "writer_version": "writer-v3",
    }
    assert len(model.calls) == 1


@pytest.mark.parametrize(
    ("edits", "violation"),
    [
        ({"objective": "x" * 1001}, "objective"),
        ({"objective": 10}, "objective"),
        ({"keyword_queries": "background agents setup"}, "keyword_queries"),
        ({"keyword_queries": ["background agents setup"]}, "at least 2 compliant"),
        (
            {"keyword_queries": ["background agents", WRITTEN["keyword_queries"][1]]},
            "has 2 words",
        ),
        (
            {
                "keyword_queries": [
                    "background agents monitoring failures status tools logs alerts dashboards",
                    "more concise query",
                ]
            },
            "has 9 words",
        ),
        ({"facets": ["one"]}, "at least 2 compliant"),
        ({"facets": ["x" * 201, FACETS[1]]}, 'facets phrase 1 of 2 ("' + "x" * 57),
        ({"facets": [None, FACETS[1]]}, 'facets phrase 1 of 2 ("None")'),
        ({"facets": [FACETS[0], FACETS[0].upper()]}, "duplicates an earlier phrase"),
        (
            {
                "facets": [
                    "site:example.test How are background agents isolated?",
                    FACETS[0],
                ]
            },
            "site:",
        ),
    ],
)
def test_writer_names_violations_on_single_retry(edits, violation):
    bad = {**WRITTEN, **edits}
    model = Model(bad, WRITTEN)
    assert write_queries(model, load_shared(), QUESTION)["facets"] == WRITTEN["facets"]
    assert len(model.calls) == 2
    assert "violations" in model.calls[1]["instructions"]
    assert violation in model.calls[1]["instructions"]
    twice_bad = Model(bad, bad)
    with pytest.raises(InsightError, match="query-writer reply unusable"):
        write_queries(twice_bad, load_shared(), QUESTION)
    assert len(twice_bad.calls) == 2


@pytest.mark.parametrize("recovers", [True, False])
def test_writer_corrects_typed_malformed_json(recovers):
    calls = []

    def model(payload):
        calls.append(payload["instructions"])
        if len(calls) == 2 and recovers:
            return WRITTEN
        raise JudgeTransportError("response_not_json", retryable_reply=True)

    if recovers:
        assert write_queries(model, load_shared(), QUESTION)["facets"] == WRITTEN["facets"]
    else:
        with pytest.raises(InsightError, match="reply must be one JSON object"):
            write_queries(model, load_shared(), QUESTION)
    assert len(calls) == 2
    assert calls[1] == calls[0] + "\n\nReturn one JSON object matching the response contract."


def test_writer_v1_cached_outputs_are_reused_after_live_prompt_update(tmp_path):
    directory = _profiles(tmp_path)
    config = directory / "_shared.json"
    live = config.read_bytes()
    shared = read_json(config)
    shared["query_writer"] = {"prompt": "Legacy writer. {{QUERY}}"}
    for slot in ("{{FACETS}}", "{{FACETS...}}"):
        del shared["placeholders"][slot]
    config.write_text(json.dumps(shared))
    legacy = {
        "objective": "Legacy objective",
        "keyword_queries": ["old", "too many words for the current writer spec"],
    }
    model = Model(legacy)
    plan, _ = _run(
        tmp_path,
        arms=["parallel.search"],
        question_ids=["Q1"],
        writer=lambda: model,
        extractor_model=MODEL,
    )
    run_dir = Path(plan["run_dir"])
    writer_file = run_dir / "query-writer" / "Q1.json"
    saved = writer_file.read_bytes()
    # Model older on-disk outputs that predate version tags.
    writer_file.write_text(
        json.dumps(
            {k: v for k, v in json.loads(saved).items() if k != "writer_version"}
        )
    )
    saved = writer_file.read_bytes()
    cell_path(run_dir, "Q1", "parallel.search").unlink()
    config.write_bytes(live)

    resumed, summary = _run(tmp_path, arms=["parallel.search"], question_ids=["Q1"])
    assert summary["status_counts"] == {"ok": 1}
    assert len(model.calls) == 1 and writer_file.read_bytes() == saved
    assert read_json(run_dir / "manifest.json")["shared_sha256"] == digest(shared)
    body = _cell(resumed, "parallel.search")["request"]["body"]
    assert (
        body["objective"] == legacy["objective"]
        and body["search_queries"] == legacy["keyword_queries"]
    )


REPLIES = json.loads(
    (Path(__file__).parent / "fixtures" / "writer_v3_replies.json").read_text()
)


def _dropped(field, index, text, reason):
    return {"field": field, "index": index, "text": text, "reason": reason}


def test_writer_v3_accepts_seven_word_phrases_and_keeps_four_facets():
    # Recorded replies: 7-word phrases, four keyword phrases and four facets.
    reply = REPLIES["seven_word_phrases_and_four_phrases"]
    model = Model(reply)
    out = write_queries(model, load_shared(), QUESTION)
    assert len(model.calls) == 1
    assert out["writer_version"] == "writer-v3"
    assert out["keyword_queries"] == reply["keyword_queries"][:3]
    assert out["facets"] == reply["facets"]
    assert out["dropped"] == [
        _dropped(
            "keyword_queries",
            3,
            reply["keyword_queries"][3],
            "is beyond the first 3 compliant phrases",
        )
    ]


def test_writer_v3_keeps_compliant_phrases_and_records_the_dropped_one():
    reply = REPLIES["nine_word_phrase_dropped"]
    # Three phrases comply and the fourth has nine words, so it is dropped.
    out = write_queries(Model(reply), load_shared(), QUESTION)
    assert out["keyword_queries"] == reply["keyword_queries"][:3]
    assert out["dropped"] == [
        _dropped(
            "keyword_queries",
            3,
            "LinkedIn organic reach post type analysis millions of posts",
            "has 9 words, accepted range 3–8 (target 3–6)",
        )
    ]
    # A non-compliant phrase ahead of compliant ones is skipped, never edited.
    early = {**reply, "keyword_queries": ["site:example.test one two three", *reply["keyword_queries"][:3]]}
    out = write_queries(Model(early), load_shared(), QUESTION)
    assert out["keyword_queries"] == reply["keyword_queries"][:3]
    assert out["dropped"] == [
        _dropped("keyword_queries", 0, "site:example.test one two three", "must omit site: operators")
    ]


def test_writer_v3_keeps_up_to_four_compliant_facets_when_two_remain():
    reply = {
        **WRITTEN,
        "facets": [
            "x" * 201,
            FACETS[0],
            FACETS[0].upper(),
            FACETS[1],
            FACETS[2],
            FACETS[3],
        ],
    }
    out = write_queries(Model(reply), load_shared(), QUESTION)
    assert out["facets"] == FACETS
    assert out["dropped"] == [
        _dropped("facets", 0, "x" * 201, "is over 200 characters"),
        _dropped("facets", 2, FACETS[0].upper(), "duplicates an earlier phrase"),
    ]


def test_writer_v3_without_two_compliant_phrases_fails_with_the_final_violation():
    reply = REPLIES["one_compliant_phrase"]
    model = Model(reply, reply)
    with pytest.raises(InsightError) as caught:
        write_queries(model, load_shared(), QUESTION)
    assert len(model.calls) == 2
    first = reply["keyword_queries"]
    assert 'keyword_queries phrase 2 of 3 ("' + first[1] in model.calls[1]["instructions"]
    assert "has 9 words, accepted range 3–8 (target 3–6)" in str(caught.value)
    assert "accepted range 3–8" in model.calls[1]["instructions"]  # The retry says it too.
    assert "expected 3–6" not in str(caught.value)
    assert "needs at least 2 compliant phrases but 1 of 3 complied" in str(caught.value)
    assert "[" not in str(caught.value).split("unusable for Q1:")[1]


def test_writer_v3_word_band_is_three_to_eight():
    eight = " ".join(["word"] * 8)
    keep = ["a b c", eight]
    out = write_queries(
        Model({**WRITTEN, "keyword_queries": [*keep, "a b", " ".join(["w"] * 9)]}),
        load_shared(),
        QUESTION,
    )
    assert out["keyword_queries"] == keep
    assert [d["reason"] for d in out["dropped"]] == [
        "has 2 words, accepted range 3–8 (target 3–6)",
        "has 9 words, accepted range 3–8 (target 3–6)",
    ]


def test_writer_v3_second_attempt_recovers_and_clean_replies_record_no_drops():
    out = write_queries(Model(REPLIES["one_compliant_phrase"], WRITTEN), load_shared(), QUESTION)
    assert out == {**WRITTEN, "writer_version": "writer-v3"}


@pytest.mark.parametrize("version", ["writer-v1", "writer-v2"])
def test_pinned_older_writers_keep_their_validators_and_saved_files(tmp_path, version):
    directory = _profiles(tmp_path)
    config = directory / "_shared.json"
    live = config.read_bytes()
    shared = read_json(config)
    shared["query_writer"] = {**shared["query_writer"], "version": version}
    if version == "writer-v1":
        shared["query_writer"].pop("version")
        for slot in ("{{FACETS}}", "{{FACETS...}}"):
            del shared["placeholders"][slot]
    config.write_text(json.dumps(shared))
    wide = {**WRITTEN, "keyword_queries": ["one two three four five six seven", "short query here"]}
    model = Model(wide) if version == "writer-v1" else Model(wide, WRITTEN)
    plan, _ = _run(
        tmp_path,
        arms=["parallel.search"],
        question_ids=["Q1"],
        writer=lambda: model,
        extractor_model=MODEL,
    )
    run_dir = Path(plan["run_dir"])
    writer_file = run_dir / "query-writer" / "Q1.json"
    saved = json.loads(writer_file.read_text())
    # writer-v2 still rejects the 7-word phrase, writer-v1 never validated it.
    assert len(model.calls) == (1 if version == "writer-v1" else 2)
    assert "dropped" not in saved
    assert saved.get("writer_version", "writer-v1") == version
    cell_path(run_dir, "Q1", "parallel.search").unlink()
    config.write_bytes(live)
    resumed, summary = _run(tmp_path, arms=["parallel.search"], question_ids=["Q1"])
    assert summary["status_counts"] == {"ok": 1}
    assert len(model.calls) == (1 if version == "writer-v1" else 2)
    assert json.loads(writer_file.read_text()) == saved
    assert read_json(run_dir / "manifest.json")["shared_sha256"] == digest(shared)


def test_writer_failure_cell_records_the_final_violation(tmp_path):
    bad = {**WRITTEN, "keyword_queries": ["only one phrase here"]}
    model = Model(bad, bad)
    plan, summary = _run(
        tmp_path,
        arms=["parallel.search"],
        question_ids=["Q1"],
        writer=lambda: model,
        extractor_model=MODEL,
    )
    cell = read_json(cell_path(Path(plan["run_dir"]), "Q1", "parallel.search"))
    assert cell["error_class"] == "writer_invalid" and cell["cost"]["usd"] == 0
    assert "needs at least 2 compliant phrases but 1 of 1 complied" in cell["error"]


def test_writer_run_saves_a_dropped_surrogate_and_continues(tmp_path):
    phrase = json.loads(r'"\ud800"')
    reply = {**WRITTEN, "keyword_queries": [*WRITTEN["keyword_queries"], phrase]}
    model = Model(reply, WRITTEN)
    plan, summary = _run(
        tmp_path,
        arms=["parallel.search"],
        question_ids=["Q1", "Q2"],
        writer=lambda: model,
        extractor_model=MODEL,
    )
    assert summary["status_counts"] == {"ok": 2}
    run_dir = Path(plan["run_dir"])
    saved = read_json(run_dir / "query-writer" / "Q1.json")
    assert saved["keyword_queries"] == WRITTEN["keyword_queries"]
    assert saved["dropped"] == [
        _dropped("keyword_queries", 2, r"\ud800", "must not contain Unicode surrogates")
    ]
    assert read_json(run_dir / "query-writer" / "Q2.json")["objective"] == WRITTEN["objective"]


@pytest.mark.parametrize(
    "edits",
    [{"objective": "bad\ud800objective"}, {"facets": ["bad\udfff facet", FACETS[0]]}],
)
def test_writer_surrogate_correction_is_utf8_encodable(edits):
    model = Model({**WRITTEN, **edits}, WRITTEN)
    assert write_queries(model, load_shared(), QUESTION)["facets"] == WRITTEN["facets"]
    instructions = model.calls[1]["instructions"]
    assert b"must not contain Unicode surrogates" in instructions.encode("utf-8")
    if "facets" in edits:
        assert r"bad\udfff facet" in instructions


def test_writer_transport_diagnostic_stays_out_of_retries_and_published_cells(tmp_path):
    diagnostic = "Permission denied: /Users/researcher/.config/broker/credentials.json"
    calls = []

    def model(payload):
        calls.append(payload)
        raise ValueError(diagnostic)

    plan, _ = _run(
        tmp_path,
        arms=["parallel.search"],
        question_ids=["Q1"],
        writer=lambda: model,
        extractor_model=MODEL,
    )
    assert len(calls) == 2
    assert calls[0] == calls[1]
    cell = read_json(cell_path(Path(plan["run_dir"]), "Q1", "parallel.search"))
    assert cell["error_class"] == "writer_invalid"
    assert cell["error"].endswith("writer_transport_failed")
    assert "error" not in sanitize_cell({**cell, "error": diagnostic})


def test_writer_slots_render_in_any_request_value(tmp_path):
    raw = _variant(
        tmp_path,
        params={
            "vendor_fields": {"goal": "Goal: {{OBJECTIVE}}", "queries": "{{FACETS}}"},
            "spread": ["first", "{{FACETS...}}"],
        },
    )
    profile = parse_profile(raw, ARM)
    assert profile.needs_writer
    values = placeholders(
        QUESTION, profile, load_shared(), date(2026, 12, 12), writer=WRITTEN
    )
    assert request_body(profile, QUESTION, values) == {
        "vendor_fields": {
            "goal": f"Goal: {WRITTEN['objective']}",
            "queries": WRITTEN["facets"],
        },
        "spread": ["first", *WRITTEN["facets"]],
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {"fanout": FANOUT, "variant": None},
        {"fanout": {**FANOUT, "max_queries": 5}},
        {"fanout": {**FANOUT, "merge": "score"}},
        {"followup": {**FOLLOWUP, "max_queries": 3}},
        {"followup": FOLLOWUP, "default_arm": True},
        {"followup": FOLLOWUP, "kind": "answer"},
    ],
)
def test_query_extensions_require_bounded_search_variants(tmp_path, overrides):
    raw = _variant(tmp_path)
    with pytest.raises(InsightError):
        parse_profile({**raw, **overrides}, ARM)


def test_fanout_runs_concurrently_and_merges_in_planned_rank_order(tmp_path):
    _variant(tmp_path, fanout=FANOUT, pace_seconds=0.1)
    urls = {letter: f"https://example.test/{letter}" for letter in "abcdefghijkl"}
    transport = SearchTransport(
        {
            FACETS[0]: _results(urls["a"], urls["e"], urls["i"], cost=0.02),
            FACETS[1]: _results(
                urls["b"], "http://www.example.test/a/?utm_source=demo#top", urls["j"]
            ),
            FACETS[2]: _results(urls["c"], urls["f"], urls["e"], urls["k"]),
            FACETS[3]: _results(urls["d"], urls["g"], urls["h"], urls["l"]),
        },
        gate=threading.Barrier(4),
    )
    model = Model({**WRITTEN, "facets": FACETS})
    planned = _plan(tmp_path, arms=[ARM], question_ids=["Q1"], extractor_model=MODEL)
    # The barrier in the fake transport requires overlap even with pace enabled.
    delays = []
    summary = run(
        planned,
        writer=lambda: model,
        transport=transport,
        sleep=delays.append,
        resolver=CredentialResolver(environ=KEYS),
        progress=None,
    )
    cell = _cell(planned)
    assert summary["status_counts"] == {"ok": 1}
    assert sorted(transport.calls) == sorted(FACETS)
    assert delays == [0.1] * 4  # Three launch intervals and the inter-cell delay.
    assert len(model.calls) == 1
    assert [item["url"] for item in cell["items"]] == [
        urls[letter] for letter in "abcdefgijh"
    ]
    assert cell["duplicates_merged"] == 2
    assert cell["billed_calls"] == 4 and planned["est_usd_total"] == 0.04
    assert summary["spent_usd_total"] == 0.05
    calls = cell["search_rounds"][0]
    assert [call["query"] for call in calls] == FACETS
    assert [call["cost"]["usd"] for call in calls] == [0.02, 0.01, 0.01, 0.01]
    assert calls[0]["result_urls"] == [urls[letter] for letter in "aei"]
    assert sanitize_cell(cell)["response"]["local_only"] is True


def test_partial_fanout_does_not_replay_a_billed_post(tmp_path):
    _variant(tmp_path, fanout=FANOUT)
    first, second = WRITTEN["facets"]
    model = Model(WRITTEN)
    results = {
        first: _results("https://example.test/a"),
        second: HttpResponse(400, {}),
    }
    options = {"arms": [ARM], "question_ids": ["Q1"], "extractor_model": MODEL}
    plan, summary = _run(
        tmp_path, **options, writer=lambda: model, transport=SearchTransport(results)
    )
    assert summary["status_counts"] == {"partial": 1}
    assert _cell(plan)["items"][0]["url"] == "https://example.test/a"

    transport = SearchTransport({})
    _, summary = _run(tmp_path, **options, transport=transport)
    assert summary["status_counts"] == {}
    assert transport.calls == []
    assert _cell(plan)["status"] == "partial"
    assert len(model.calls) == 1


def test_duplicates_only_count_retained_urls():
    items = [{"url": f"https://example.test/{n}"} for n in range(11)]
    merged, duplicate_count = merge_rounds([[{"items": [*items, items[-1], items[0]]}]])
    assert merged == items[:10]
    assert duplicate_count == 1


def test_unbilled_fanout_failure_keeps_status_and_zero_spend(tmp_path):
    _variant(tmp_path, fanout=FANOUT, followup=FOLLOWUP)
    model = Model(WRITTEN)
    transport = SearchTransport(
        {facet: HttpResponse(400, {}) for facet in WRITTEN["facets"]}
    )
    plan, summary = _run(
        tmp_path,
        arms=[ARM],
        question_ids=["Q1"],
        extractor_model=MODEL,
        writer=lambda: model,
        transport=transport,
    )
    cell = _cell(plan)
    assert (cell["status"], cell["error_class"]) == ("failed", "http_400")
    assert cell["billed_calls"] == 0
    assert cell["gap_call"] is None
    assert cell["cost"] == {"usd": 0.0, "basis": "none", "credits": 0.0}
    assert summary["spent_usd_total"] == 0
    assert read_json(Path(plan["run_dir"]) / "ledger.json")["spent"][ARM] == 0


def test_unpriced_followup_uses_the_reserved_model_estimate(tmp_path):
    _variant(tmp_path, followup=FOLLOWUP)
    model = Model(WRITTEN, {"queries": []})
    model.usage = {}
    transport = SearchTransport({QUESTION["text"]: _results("https://example.test/a")})
    plan, summary = _run(
        tmp_path,
        arms=[ARM],
        question_ids=["Q1"],
        extractor_model=MODEL,
        writer=lambda: model,
        transport=transport,
    )
    assert plan["est_usd_total"] == pytest.approx(0.04)
    assert _cell(plan)["gap_call"]["cost"]["basis"] == "unknown"
    assert summary["spent_usd_total"] == pytest.approx(0.02)


def test_gap_pricing_caches_malformed_table(monkeypatch, tmp_path):
    loads = []

    def broken_table():
        loads.append(True)
        raise yaml.YAMLError("invalid table")

    monkeypatch.setattr("sew.insight.run.load_price_table", broken_table)
    model = QueryModel(tmp_path, lambda: Model({}, {}), MODEL, 2)
    for _ in range(2):
        reply, call = model.gap({})
        assert reply == {} and call["status"] == "ok"
        assert call["cost"] == {
            "usd": None, "basis": "unknown", "reason": "price_table_unavailable"
        }
    assert loads == [True]


def test_two_arms_use_the_same_facets_in_their_own_request_fields(tmp_path):
    _variant(tmp_path, fanout=FANOUT)
    parallel_arm = "parallel.search.split"
    directory = tmp_path / "profiles"
    parallel = read_json(directory / "parallel.search.json")
    parallel.update(variant="split", fanout=FANOUT, post_steps=[])
    (directory / f"{parallel_arm}.json").write_text(json.dumps(parallel))
    transport = Transport()
    model = Model({**WRITTEN, "facets": FACETS})
    plan, summary = _run(
        tmp_path,
        arms=[ARM, parallel_arm],
        question_ids=["Q1"],
        extractor_model=MODEL,
        writer=lambda: model,
        transport=transport,
    )
    assert summary["status_counts"] == {"ok": 2} and len(model.calls) == 1
    first, second = [
        _cell(plan, arm)["search_rounds"][0] for arm in (ARM, parallel_arm)
    ]
    assert [call["request"]["body"]["query"] for call in first] == FACETS
    assert [call["request"]["body"]["search_queries"] for call in second] == [
        [facet] for facet in FACETS
    ]


@pytest.mark.parametrize(
    ("generated", "max_model_calls", "sent", "status", "calls"),
    [
        (
            ["new angle one", "new angle two", "new angle three"],
            2,
            ["new angle one", "new angle two"],
            "ok",
            2,
        ),
        ([], 2, [], "ok", 2),
        (["new angle one"], 1, [], "skipped_model_cap", 1),
    ],
)
def test_followup_is_bounded_and_appends_novel_results(
    tmp_path, generated, max_model_calls, sent, status, calls
):
    _variant(tmp_path, followup=FOLLOWUP)
    first, second, new, other, last = [
        f"https://example.test/{letter}" for letter in "abcde"
    ]
    model = Model(WRITTEN, {"queries": generated})
    transport = SearchTransport(
        {
            QUESTION["text"]: _results(first, second, cost=0.02),
            "new angle one": _results(first + "#heading", new, last, cost=0.03),
            "new angle two": _results(other, cost=0.04),
        }
    )
    plan, summary = _run(
        tmp_path,
        arms=[ARM],
        question_ids=["Q1"],
        extractor_model=MODEL,
        max_model_calls=max_model_calls,
        writer=lambda: model,
        transport=transport,
    )
    cell = _cell(plan)
    assert summary["model_calls_used"] == len(model.calls) == calls
    assert transport.calls[0] == QUESTION["text"] and sorted(
        transport.calls[1:]
    ) == sorted(sent)
    assert cell["gap_call"]["status"] == status and cell["gap_call"]["queries"] == sent
    assert cell["gap_call"]["model_calls"] == calls - 1
    assert cell["billed_calls"] == 1 + len(sent)
    assert [item["url"] for item in cell["items"]] == [
        first,
        second,
        *([other, new, last] if sent else []),
    ]
    assert cell["duplicates_merged"] == int(bool(sent))
    if calls == 2:
        assert cell["gap_call"]["cost"]["usd"] == pytest.approx(0.003)
        assert model.calls[-1]["facets"] == WRITTEN["facets"]
        assert model.calls[-1]["question"] == QUESTION["text"]
        assert model.calls[-1]["results"][0] == {
            "title": "Title a",
            "snippet": "Snippet a",
        }
    assert cell["cost"]["usd"] == pytest.approx(
        0.02 + (0.07 if sent else 0) + (0.003 if calls == 2 else 0)
    )

    resumed, summary = _run(
        tmp_path, arms=[ARM], question_ids=["Q1"], transport=Transport()
    )
    assert resumed["max_model_calls"] == max_model_calls
    assert summary["status_counts"] == {} and summary["model_calls_used"] == calls


@pytest.mark.parametrize("during_gap", [False, True])
def test_worker_class_limit_pauses_and_resumes_without_replaying_billed_searches(
    tmp_path, during_gap
):
    _variant(tmp_path, followup=FOLLOWUP)
    reset = "2099-01-01T01:00:00+00:00"
    calls = []

    class LimitedWriter:
        def __call__(self, payload):
            calls.append(payload)
            if not during_gap or "results" in payload:
                raise WorkerClassStop("extractor", {"fixture": "usage_limit"}, reset)
            return WRITTEN

    results = {
        QUESTION["text"]: _results("https://example.test/a", cost=0.02),
        "What changed recently?": _results("https://example.test/b", cost=0.03),
    }
    transport = SearchTransport(results)
    options = {"arms": [ARM], "extractor_model": MODEL}
    plan, summary = _run(tmp_path, writer=LimitedWriter, transport=transport, **options)
    assert summary["stopped"]["reason"] == "worker_class_stopped"
    assert summary["stopped"]["question_id"] == "Q1"
    assert summary["stopped"]["reset_at"] == reset
    assert not cell_path(Path(plan["run_dir"]), "Q2", ARM).exists()
    if during_gap:
        first = _cell(plan)
        assert first["status"] == "partial"
        assert first["gap_call"]["status"] == "worker_class_stopped"
        assert first["cost"]["usd"] >= 0.02
        assert transport.calls == [QUESTION["text"]]
        model = Model({"queries": []})
    else:
        assert not cell_path(Path(plan["run_dir"]), "Q1", ARM).exists()
        assert not transport.calls
        model = Model(WRITTEN, WRITTEN, {"queries": []}, {"queries": []})

    _, resumed = _run(tmp_path, writer=lambda: model, transport=transport, **options)
    assert "stopped" not in resumed
    assert transport.calls == [QUESTION["text"], "What changed recently?"]
    assert _cell(plan, qid="Q2")["status"] == "ok"
    if during_gap:
        assert _cell(plan) == first


@pytest.mark.parametrize("accepted", [False, True])
def test_variant_only_keeps_hold_if_a_search_could_have_been_billed(tmp_path, monkeypatch, accepted):
    from sew.insight import run as runner

    _variant(tmp_path, fanout=FANOUT)
    results = dict.fromkeys(WRITTEN["facets"], socket.gaierror("fixture failed before send"))
    if accepted:
        results[WRITTEN["facets"][0]] = _results("https://example.test/a")

    class Search(SearchTransport):
        def request(self, *args, **kwargs):
            reply = super().request(*args, **kwargs)
            if isinstance(reply, Exception):
                raise reply
            return reply

    retrieve = runner.retrieve_rounds

    def fail_after_searches(*args, **kwargs):
        retrieve(*args, **kwargs)
        raise RuntimeError("fixture failure before saving the cell")

    monkeypatch.setattr(runner, "retrieve_rounds", fail_after_searches)
    plan, result = _run(
        tmp_path, arms=[ARM], question_ids=["Q1"], extractor_model=MODEL,
        writer=lambda: Model(WRITTEN), transport=Search(results, gate=threading.Barrier(len(results))),
    )
    cell = _cell(plan)
    assert cell["error_class"] == "runner_exception:RuntimeError"
    assert bool(cell.get("uncertain_submission")) is accepted
    assert result["spent_usd_total"] == pytest.approx(plan["est_usd_total"] if accepted else 0)


def test_split_arm_caps_count_searches_and_a_single_tavily_extract(tmp_path):
    from sew.insight.run import plan_run

    plan = plan_run(
        "software-factories-2026-11", arms=["tavily.search.split", "brave.search.split"],
        question_ids=["Q01"], state_root=tmp_path, arm_cap_multiplier=1.3,
    )
    expected = {"tavily.search.split": 0.064, "brave.search.split": 0.015}
    assert plan["est_usd_by_arm"] == expected
    assert plan["arm_caps_usd"] == pytest.approx({arm: 1.3 * usd for arm, usd in expected.items()})
