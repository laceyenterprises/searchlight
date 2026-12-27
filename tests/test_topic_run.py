"""Offline coverage of the frozen topic run and its request boundary."""

import json
from datetime import date
from pathlib import Path
from stat import S_IMODE

import pytest
import yaml
from conftest import KEYS, Transport, _profiles

from sew import cli
from sew.insight.grade import extract_cell
from sew.insight.publish import publish
from sew.insight.run import Ledger, cell_path, execute_cell, read_json, write_json
from sew.judge_transport import HarnessJudgeTransport, JudgeTransportError
from sew.providers import CredentialResolver, HttpResponse
from sew.topic.artifacts import sha256
from sew.topic.catalog import TopicError
from sew.topic.freeze import freeze_topic
from sew.topic.guards import OutboundGuard
from sew.topic.run import (
    GuardedTransport,
    execute_topic_run,
    plan_topic_run,
    release_topic_hold,
    topic_dry_run,
)

TERM = "restricted turnip"
CLEAN = {
    "objective": "Find the published garden hours.",
    "keyword_queries": ["published garden hours", "garden opening schedule"],
    "facets": ["When does the garden open?", "When does the garden close?"],
}
HIT = {**CLEAN, "objective": "Find the restricted turnip."}


@pytest.fixture
def topic_file(tmp_path):
    def make(**overrides):
        path = tmp_path / "example-topic.yaml"
        path.write_text(
            yaml.safe_dump(
                {
                    "topic": "example-topic",
                    "title": "Example garden",
                    "context": "Plan a visit.",
                    "arms": ["parallel.search"],
                    "max_usd": 1,
                    "never_send": [TERM],
                    "clusters": [
                        {
                            "id": "hours",
                            "label": "Hours",
                            "description": "Opening schedules.",
                            "questions": [
                                {"id": "hours-01", "text": "When does the garden open?"}
                            ],
                        },
                        {
                            "id": "access",
                            "label": "Access",
                            "description": "Entrances.",
                            "questions": [
                                {
                                    "id": "access-01",
                                    "text": "Which garden entrances are step-free?",
                                    "priority": "low",
                                }
                            ],
                        },
                    ],
                    **overrides,
                }
            )
        )
        return path, freeze_topic(path)

    return make


@pytest.fixture
def offline(tmp_path, insight_helpers):
    profile_dir = _profiles(tmp_path)
    state = tmp_path / "state"
    transport = Transport()

    class Writer(insight_helpers.model):
        def __init__(self):
            super().__init__([])
            self.replies = iter(())

        def __call__(self, payload):
            self.seen.append(payload)
            return next(self.replies)

    writer = Writer()

    def plan(path, **options):
        return plan_topic_run(
            path,
            **{
                "extractor_model": writer.model_id,
                "state_root": state,
                "profile_dir": profile_dir,
                **options,
            },
        )

    def execute(prepared, *replies):
        writer.replies = iter(replies)
        return execute_topic_run(
            prepared,
            writer=lambda: writer,
            transport=transport,
            resolver=CredentialResolver(environ=KEYS),
            sleep=lambda _: None,
            progress=None,
        )

    return plan, execute, writer, transport, state


def test_dry_run_cli_defaults_and_wire_coverage(
    topic_file, tmp_path, monkeypatch, capsys
):
    path, frozen = topic_file(arms=[], max_usd=10)
    state = tmp_path / "state"
    transport = Transport()
    monkeypatch.setattr(
        cli, "HarnessJudgeTransport", lambda **_: pytest.fail("model was built")
    )
    monkeypatch.setattr("sew.insight.run.UrllibTransport", lambda: transport)
    args = [
        "topic",
        "run",
        "--topic",
        str(path),
        "--extractor-model",
        "fake-1",
        "--state-root",
        str(state),
        "--max-model-calls",
        "7",
    ]
    assert cli.main([*args, "--dry-run"]) == 0
    view = json.loads(capsys.readouterr().out)
    assert set(view["arms"]) == {
        "exa.research",
        "parallel.research.pro",
        "tavily.research.mini",
        "firecrawl.search",
    }
    assert view["max_usd"] == 10 and view["max_model_calls"] == 7
    assert view["cells_planned"] == 8 and view["est_usd_total"] > 0
    assert view["set_digest"] == sha256(frozen.read_bytes())
    assert view["outbound_guard"]["never_send_terms"] == 1
    assert view["outbound_guard"]["static_check"] == "questions and context clean"
    assert view["outbound_guard"]["final_request_block_count"] == "checked at run time"
    assert len(view["outbound_guard"]["cached_cells"]) == 8
    assert view["outbound_guard"]["unchecked_cells"] == []
    assert view["execution"] == "No calls made. Nothing written."
    assert not state.exists() and not transport.calls
    monkeypatch.delenv(cli.LIVE_ENV, raising=False)
    assert cli.main(args) != 0
    assert cli.LIVE_ENV in capsys.readouterr().err
    assert not state.exists() and not transport.calls


def test_cluster_and_question_filters_intersect(topic_file, offline):
    path, _ = topic_file()
    plan, *_ = offline
    assert plan(path, clusters=["hours"])["questions"] == ["hours-01"]
    assert plan(path, questions=["access-01"])["questions"] == ["access-01"]
    selected = plan(
        path, clusters=["hours"], questions=["access-01", "hours-01", "hours-01"]
    )
    assert selected["questions"] == ["hours-01"]
    assert topic_dry_run(selected)["question_metadata"][0]["cluster"] == "hours"
    with pytest.raises(TopicError, match="no frozen questions match"):
        plan(path, clusters=["hours"], questions=["access-01"])


def test_over_cap_refuses_before_calls_and_writes(topic_file, offline):
    path, _ = topic_file(max_usd=0.001)
    plan, execute, writer, transport, state = offline
    prepared = plan(path)
    assert not topic_dry_run(prepared)["fits_cap"]
    with pytest.raises(
        TopicError, match="Drop generated questions first, then low-priority"
    ):
        execute(prepared, CLEAN)
    assert not state.exists() and not writer.seen and not transport.calls


def test_interrupted_reservation_still_counts_against_cap(topic_file, offline):
    path, _ = topic_file()
    plan, execute, writer, transport, _ = offline
    prepared = plan(path, questions=["hours-01"], max_usd=0.005)
    ledger = Ledger(
        Path(prepared["run_dir"]) / "ledger.json",
        max_usd=prepared["max_usd"],
        arm_caps=prepared["arm_caps_usd"],
        persist_reservations=True,
    )
    assert ledger.reserve("parallel.search", 0.005)
    assert topic_dry_run(prepared)["held_usd"] == 0.005
    with pytest.raises(TopicError, match="held for interrupted requests"):
        execute(prepared)
    assert not writer.seen and not transport.calls


def test_confirmed_hold_can_be_released_without_paid_calls(topic_file, offline, monkeypatch, capsys):
    path, _ = topic_file()
    plan, execute, writer, transport, state = offline
    prepared = plan(path, questions=["hours-01"])
    execute(prepared, CLEAN)
    run_dir = Path(prepared["run_dir"])
    ledger = Ledger(run_dir / "ledger.json", max_usd=10, arm_caps={}, persist_reservations=True)
    assert ledger.reserve("parallel.search", 0.005)
    before = len(transport.calls), len(writer.seen)
    monkeypatch.setattr("sew.topic.run.plan_topic_run", plan)
    assert cli.main([
        "topic", "run", "--topic", str(path), "--run", prepared["run_id"],
        "--state-root", str(state), "--extractor-model", writer.model_id,
        "--release-confirmed-hold", "parallel.search=0.005",
    ]) == 0
    assert json.loads(capsys.readouterr().out)["held_usd"] == 0
    assert (len(transport.calls), len(writer.seen)) == before
    updated = read_json(run_dir / "ledger.json")
    assert updated["reserved"] == {} and updated["spent"] == ledger.spent


def test_hold_release_leaves_unlisted_legacy_stage_for_recovery(topic_file, offline, caplog):
    path, _ = topic_file()
    plan, execute, _, _, _ = offline
    prepared = plan(path, questions=["hours-01"])
    execute(prepared, CLEAN)
    run_dir = Path(prepared["run_dir"])
    ledger = Ledger(run_dir / "ledger.json", max_usd=10, arm_caps={}, persist_reservations=True)
    assert ledger.reserve("parallel.search", 0.005)
    stage = run_dir / "cells" / "hours-01" / "unlisted.arm.unreserved.cell.staged"
    stage.write_text("{}")

    result = release_topic_hold(prepared, "parallel.search=0.005")

    assert result["held_usd"] == 0
    assert stage.read_text() == "{}"
    assert "hours-01/unlisted.arm" in caplog.text


def test_empty_hold_release_refuses_before_run_execution(topic_file, offline, monkeypatch, capsys):
    path, _ = topic_file()
    plan, execute, writer, _, state = offline
    prepared = plan(path, questions=["hours-01"])
    execute(prepared, CLEAN)
    monkeypatch.setattr("sew.topic.run.plan_topic_run", plan)
    monkeypatch.setenv(cli.LIVE_ENV, "1")

    def fail(*args):
        pytest.fail("hold release reached topic run execution")

    monkeypatch.setattr(cli, "_execute_topic_plan", fail)
    assert cli.main([
        "topic", "run", "--topic", str(path), "--run", prepared["run_id"],
        "--state-root", str(state), "--extractor-model", writer.model_id,
        "--release-confirmed-hold", "",
    ]) == 2
    assert "--release-confirmed-hold requires ARM=USD" in capsys.readouterr().err


def test_hold_release_reports_a_missing_run_directory(topic_file, offline):
    path, _ = topic_file()
    plan, _, _, _, _ = offline
    prepared = plan(path, questions=["hours-01"])
    with pytest.raises(TopicError, match="releasing a hold requires an existing topic run"):
        release_topic_hold(prepared, "parallel.search=0.005")


def test_resume_skips_finished_cells_and_keeps_manifest(topic_file, offline):
    path, frozen = topic_file()
    plan, execute, writer, transport, _ = offline
    options = {
        "expect_topic_digest": sha256(path.read_bytes()),
        "expect_set_digest": sha256(frozen.read_bytes()),
    }
    first = plan(path, **options)
    initial = execute(first, CLEAN, CLEAN)
    assert initial["status_counts"] == {"ok": 2}
    assert len(transport.calls) == 4 and len(writer.seen) == 2
    resumed = execute(first)  # A previously planned run still rechecks completion.
    assert (
        not resumed["status_counts"]
        and resumed["spent_usd_total"] == initial["spent_usd_total"]
    )
    assert len(transport.calls) == 4 and len(writer.seen) == 2
    run_dir = Path(initial["run_dir"])
    assert run_dir.parent.parts[-2:] == ("topic", "runs")
    manifest = read_json(run_dir / "manifest.json")
    assert manifest["topic"] == {
        "id": "example-topic",
        "visibility": "private",
        "digest": options["expect_topic_digest"],
    }
    assert manifest["set_digest"] == options["expect_set_digest"]
    assert manifest["question_clusters"] == {"hours-01": "hours", "access-01": "access"}
    assert manifest["arms"] == ["parallel.search"]
    assert manifest["max_usd"] == 1 and manifest["extractor_model"] == "fake-1"
    with pytest.raises(TopicError, match="already spent exceeds"):
        execute(plan(path, max_usd=0))


def test_subset_resume_keeps_whole_run_arm_caps(topic_file, offline):
    arms = ["exa.search", "tavily.search"]
    questions = [f"hours-{i:02d}" for i in range(1, 6)]
    path, _ = topic_file(
        arms=arms,
        clusters=[
            {
                "id": "hours",
                "label": "Hours",
                "description": "Opening schedules.",
                "questions": [
                    {"id": qid, "text": f"What are the opening hours on day {i}?"}
                    for i, qid in enumerate(questions, 1)
                ],
            }
        ],
    )
    plan, execute, _, transport, _ = offline
    fresh = plan(path)
    first = plan(path, questions=questions[:-1])
    remaining = plan(path, questions=questions[-1:])
    estimates = remaining["est_usd_by_arm"]
    expected_caps = {
        arm: round(max(2 * estimates[arm] * len(questions), 0.05), 4) for arm in arms
    }
    assert fresh["arm_caps_usd"] == expected_caps
    assert first["arm_caps_usd"] == {
        arm: round(max(2 * estimates[arm] * (len(questions) - 1), 0.05), 4)
        for arm in arms
    }
    initial = execute(first)
    assert initial["status_counts"] == {"ok": 8}
    run_dir = Path(first["run_dir"])
    spent = read_json(run_dir / "ledger.json")["spent"]
    assert all(
        spent[arm] + estimates[arm] > remaining["arm_caps_usd"][arm] for arm in arms
    )

    resume = {"run_id": first["run_id"]}
    assert plan(path, **resume)["arm_caps_usd"] == expected_caps
    selected = plan(path, questions=questions[-1:], **resume)
    assert selected["arm_caps_usd"] == expected_caps
    before = len(transport.calls)
    result = execute(selected)
    assert result["status_counts"] == {"ok": 2}
    assert result["spent_usd_total"] < selected["max_usd"]
    assert len(transport.calls) > before
    for arm in arms:
        assert read_json(cell_path(run_dir, questions[-1], arm))["status"] == "ok"
    before = len(transport.calls)
    third = plan(path, questions=questions[:1], **resume)
    assert third["arm_caps_usd"] == expected_caps
    execute(third)
    assert len(transport.calls) == before
    assert read_json(run_dir / "manifest.json")["questions"] == questions


def test_arm_cap_shortfall_refuses_before_any_calls(topic_file, offline):
    arm = "parallel.search"
    path, _ = topic_file(arms=["exa.search", arm])
    plan, execute, writer, transport, _ = offline
    first = plan(path, questions=["hours-01"])
    execute(first, CLEAN)
    run_dir = Path(first["run_dir"])
    ledger_path = run_dir / "ledger.json"
    ledger = read_json(ledger_path)
    ledger["spent"][arm] = 0.04995
    ledger["reserved"] = {arm: 0.00005}
    write_json(ledger_path, ledger, private=True)

    selected = plan(path, run_id=first["run_id"], questions=["access-01"])
    before = len(transport.calls), len(writer.seen)
    preview = topic_dry_run(selected)
    assert preview["fits_cap"] and not preview["fits_arm_caps"]
    estimate = selected["est_usd_by_arm"][arm]
    assert preview["arm_cap_shortfalls"] == [
        {
            "arm_id": arm,
            "cap_usd": 0.05,
            "spent_usd": 0.04995,
            "held_usd": 0.00005,
            "est_usd": estimate,
        }
    ]
    with pytest.raises(TopicError) as error:
        execute(selected)
    assert str(error.value) == (
        f"{arm}: estimated ${estimate:g} plus $0.04995 already spent "
        "plus $0.00005 held for interrupted requests exceeds arm cap $0.05\n"
        "Use --release-confirmed-hold for requests confirmed not to have incurred spend.\n"
        "Use --questions to narrow the pass."
    )
    assert (len(transport.calls), len(writer.seen)) == before
    assert all(
        not cell_path(run_dir, "access-01", candidate).exists()
        for candidate in selected["profiles"]
    )


def test_explicit_resume_across_utc_midnight(topic_file, offline, capsys, monkeypatch):
    path, _ = topic_file(arms=["parallel.search", "exa.search"])
    plan, execute, writer, transport, state = offline
    first = plan(
        path, today=date(2026, 12, 6), questions=["hours-01"],
        max_usd=0.25, max_model_calls=3,
    )
    initial = execute(first, CLEAN)
    next_day = date(2026, 12, 7)
    assert plan(path, today=next_day)["run_id"] != first["run_id"]
    resumed = plan(path, today=next_day, run_id=first["run_id"])
    assert resumed["today"] == first["today"]
    assert resumed["max_usd"] == 0.25 and resumed["max_model_calls"] == 3
    assert topic_dry_run(resumed)["cells_done"] == 2

    monkeypatch.setattr("sew.topic.run.plan_topic_run", plan)
    assert cli.main([
        "topic", "run", "--topic", str(path), "--run", first["run_id"],
        "--state-root", str(state), "--extractor-model", writer.model_id, "--dry-run",
    ]) == 0
    view = json.loads(capsys.readouterr().out)
    assert view["run_id"] == initial["run_id"]
    assert view["spent_usd"] == initial["spent_usd_total"]
    assert view["model_calls_used"] == 1

    previous_calls = list(transport.calls)
    assert execute(resumed, CLEAN)["model_calls_used"] == 2
    assert len(transport.calls) == len(previous_calls) + 4
    assert len(writer.seen) == 2
    assert initial["run_dir"] == resumed["run_dir"]
    narrower = plan(
        path, today=next_day, run_id=first["run_id"], questions=["access-01"],
        max_usd=0.5, max_model_calls=5,
    )
    assert execute(narrower)["status_counts"] == {}
    assert len(transport.calls) == len(previous_calls) + 4 and len(writer.seen) == 2
    manifest = read_json(Path(initial["run_dir"]) / "manifest.json")
    assert manifest["questions"] == ["access-01", "hours-01"]
    assert manifest["run_date"] == "2026-12-06"
    assert manifest["max_usd"] == 0.25 and manifest["max_model_calls"] == 3


@pytest.mark.parametrize("run_id", ["../other", "/tmp/other", ".", "", "missing"])
def test_explicit_resume_rejects_paths_and_unknown_runs(topic_file, offline, run_id):
    path, _ = topic_file()
    plan, _, _, _, state = offline
    with pytest.raises(TopicError, match="existing topic run"):
        plan(path, run_id=run_id)
    assert not state.exists()


def test_first_guard_hit_gets_one_clean_rewrite(topic_file, offline):
    path, _ = topic_file()
    plan, execute, writer, transport, _ = offline
    prepared = plan(path, questions=["hours-01"])
    result = execute(prepared, HIT, CLEAN)
    assert result["status_counts"] == {"ok": 1}
    assert len(writer.seen) == 2
    assert "Leave out" in writer.seen[1]["instructions"]
    assert TERM not in json.dumps(writer.seen)
    assert len(transport.calls) == 2
    assert transport.calls[0][3]["objective"] == CLEAN["objective"]
    assert TERM not in json.dumps(transport.calls)


def test_second_guard_hit_blocks_without_vendor_calls_or_spend(topic_file, offline):
    path, _ = topic_file()
    plan, execute, writer, transport, _ = offline
    prepared = plan(path, questions=["hours-01"])
    result = execute(prepared, HIT, HIT)
    assert (
        result["status_counts"] == {"blocked_term": 1}
        and result["spent_usd_total"] == 0
    )
    run_dir = Path(result["run_dir"])
    cell = read_json(cell_path(run_dir, "hours-01", "parallel.search"))
    assert cell["term_index"] == 0 and cell["cost"]["usd"] == 0
    assert not (run_dir / "ledger.json").exists()
    assert all(TERM not in artifact.read_text() for artifact in run_dir.rglob("*.json"))
    assert execute(prepared)["status_counts"] == {}
    assert len(writer.seen) == 2 and not transport.calls


def test_invalid_guard_rewrite_does_not_abort_other_cells(topic_file, offline):
    path, _ = topic_file()
    plan, execute, writer, transport, _ = offline
    prepared = plan(path)
    invalid = {**CLEAN, "facets": ["Only one facet"]}

    result = execute(prepared, HIT, invalid, invalid, CLEAN)
    assert result["status_counts"] == {"failed": 1, "ok": 1}
    assert "Correct these violations" in writer.seen[2]["instructions"]
    run_dir = Path(result["run_dir"])
    cell = read_json(cell_path(run_dir, "hours-01", "parallel.search"))
    assert cell["error_class"] == "writer_invalid" and cell["cost"]["usd"] == 0
    assert transport.calls
    assert execute(prepared)["status_counts"] == {}
    assert len(writer.seen) == 4


def test_writer_correction_and_failure_omit_blocked_phrase_text(topic_file, offline):
    path, _ = topic_file()
    plan, execute, writer, transport, _ = offline
    invalid = {**CLEAN, "keyword_queries": [TERM, CLEAN["keyword_queries"][0]]}
    result = execute(plan(path, questions=["hours-01"]), invalid, invalid)
    assert result["status_counts"] == {"failed": 1}
    assert len(writer.seen) == 2 and not transport.calls
    assert TERM not in json.dumps(writer.seen)
    assert "keyword_queries phrase 1 of 2" in writer.seen[1]["instructions"]
    run_dir = Path(result["run_dir"])
    cell = read_json(cell_path(run_dir, "hours-01", "parallel.search"))
    assert cell["error_class"] == "writer_invalid"
    assert "keyword_queries phrase 1 of 2" in cell["error"]
    assert all(TERM not in artifact.read_text() for artifact in run_dir.rglob("*.json"))


def test_arms_sharing_a_failing_question_keep_the_writer_diagnostic(
    topic_file, offline, tmp_path
):
    # A second arm that uses the shared writer, copied from the first.
    folder = tmp_path / "profiles"
    doc = json.loads((folder / "parallel.search.json").read_text())
    (folder / "parallel.search.alt.json").write_text(json.dumps({**doc, "variant": "alt"}))
    path, _ = topic_file(arms=["parallel.search", "parallel.search.alt"])
    plan, execute, writer, transport, _ = offline
    invalid = {**CLEAN, "keyword_queries": [TERM, CLEAN["keyword_queries"][0]]}
    result = execute(plan(path, questions=["hours-01"]), invalid, invalid)
    assert result["status_counts"] == {"failed": 2}
    assert len(writer.seen) == 2 and not transport.calls
    run_dir = Path(result["run_dir"])
    errors = [
        read_json(cell_path(run_dir, "hours-01", arm))["error"]
        for arm in ("parallel.search", "parallel.search.alt")
    ]
    assert errors[0] == errors[1]
    assert "keyword_queries phrase 1 of 2" in errors[1]
    assert all(TERM not in artifact.read_text() for artifact in run_dir.rglob("*.json"))


def test_dropped_blocked_phrase_preserves_clean_writer_cache(topic_file, offline):
    path, _ = topic_file()
    plan, execute, writer, _, _ = offline
    prepared = plan(path, questions=["hours-01"])
    reply = {**CLEAN, "keyword_queries": [*CLEAN["keyword_queries"], TERM]}
    writer.usage = {"input": 10, "output": 4, "cached_input": 2}
    result = execute(prepared, reply)
    assert result["status_counts"] == {"ok": 1}
    run_dir = Path(result["run_dir"])
    cache = read_json(run_dir / "query-writer" / "hours-01.json")
    assert cache["keyword_queries"] == CLEAN["keyword_queries"]
    [usage] = cache["usage"]
    assert (usage["tokens_in"], usage["tokens_out"], usage["tokens_cached"]) == (
        12,
        4,
        2,
    )
    assert cache["dropped"][0]["index"] == 2
    assert cache["dropped"][0]["reason"]
    assert "text" not in cache["dropped"][0]
    cell_path(run_dir, "hours-01", "parallel.search").unlink()
    assert execute(prepared)["status_counts"] == {"ok": 1}
    assert len(writer.seen) == 1


def test_facet_only_guard_hit_keeps_baseline_inputs_across_resume(topic_file, offline):
    path, _ = topic_file()
    plan, execute, writer, _, _ = offline
    prepared = plan(path, questions=["hours-01"])
    result = execute(prepared, {**CLEAN, "facets": [TERM, CLEAN["facets"][1]]})
    assert result["status_counts"] == {"ok": 1}
    run_dir = Path(result["run_dir"])
    cached = (run_dir / "query-writer" / "hours-01.json").read_text()
    assert TERM not in cached and json.loads(cached)["facets_blocked_term_index"] == 0
    cell_path(run_dir, "hours-01", "parallel.search").unlink()
    assert execute(prepared)["status_counts"] == {"ok": 1}
    assert len(writer.seen) == 1


def test_keys_stay_off_disk_and_avoided_results_are_skipped(topic_file, offline):
    path, _ = topic_file(arms=["exa.search"], sources={"avoid": ["a.example"]})
    plan, execute, writer, transport, _ = offline
    result = execute(plan(path, questions=["hours-01"]))
    run_dir = Path(result["run_dir"])
    record = read_json(cell_path(run_dir, "hours-01", "exa.search"))
    assert [item["url"] for item in record["items"]] == ["https://b.example/2"]
    assert transport.calls[1][3]["urls"] == ["https://b.example/2"]
    assert transport.calls[0][2]["x-api-key"] == KEYS["SEW_EXA_API_KEY"]
    assert all(
        key not in artifact.read_text()
        for key in KEYS.values()
        for artifact in run_dir.rglob("*.json")
    )
    assert not writer.seen


def test_forbidden_vendor_result_url_cannot_reach_followup_request(topic_file, offline):
    path, _ = topic_file(never_send=["b.example"])
    plan, execute, _, transport, _ = offline
    result = execute(plan(path, questions=["hours-01"]), CLEAN)
    assert len(transport.calls) == 1
    record = read_json(
        cell_path(Path(result["run_dir"]), "hours-01", "parallel.search")
    )
    assert record["items"][0]["post_step"] == "fetch_failed_blocked_term"
    assert result["spent_usd_total"] > 0


def test_blocked_async_poll_preserves_vendor_handle(topic_file, offline):
    path, _ = topic_file(arms=["parallel.research"], never_send=["run_1"])
    plan, execute, _, transport, _ = offline
    prepared = plan(path, questions=["hours-01"])
    result = execute(prepared)
    assert len(transport.calls) == 1
    record = read_json(
        cell_path(Path(result["run_dir"]), "hours-01", "parallel.research")
    )
    assert record["status"] == "failed"
    assert record["async_run_handle"] == "run_1"
    assert record["error_class"] == "async_status_blocked_term"
    assert result["spent_usd_total"] > 0
    preview = topic_dry_run(plan(path, questions=["hours-01"]))
    assert preview["outbound_guard"]["cached_cells"][0]["async_followup_error"] == (
        "async_status_blocked_term"
    )
    assert execute(plan(path, questions=["hours-01"]))["status_counts"] == {}
    assert len(transport.calls) == 1


BIG_ANSWER = "Gardens open at nine. " + "padding " * 150_000


class OversizedAnswers(Transport):
    """The fixture vendors, except that the async research answer is over the cap."""

    def request(self, method, url, **kwargs):
        if url.endswith("/result"):
            self.calls.append((method, url, dict(kwargs["headers"]), None))
            return HttpResponse(200, {"output": {"content": BIG_ANSWER}})
        return super().request(method, url, **kwargs)


def _run_topic(prepared, writer, transport):
    return execute_topic_run(
        prepared,
        writer=lambda: writer,
        transport=transport,
        resolver=CredentialResolver(environ=KEYS),
        sleep=lambda _: None,
        progress=None,
    )


def _stop_a_staged_topic_cell(topic_file, offline, monkeypatch, *, after):
    """Stop an oversized topic cell after its first (body) or second (receipt) stage."""
    from sew.insight import receipts

    path, _ = topic_file(arms=["parallel.research"])
    plan, _, writer, _, _ = offline
    prepared = plan(path, questions=["hours-01"])
    real, writes = receipts._write_atomic, []

    def stop(file, data, **kwargs):
        real(file, data, **kwargs)
        writes.append(Path(file).name)
        if len(writes) == after:
            raise KeyboardInterrupt

    monkeypatch.setattr(receipts, "_write_atomic", stop)
    with pytest.raises(KeyboardInterrupt):
        _run_topic(prepared, writer, OversizedAnswers())
    monkeypatch.setattr(receipts, "_write_atomic", real)
    return plan, path, writer, prepared


@pytest.mark.parametrize("after", [1, 2])
def test_topic_resume_recovers_a_staged_oversized_answer(
    topic_file, offline, monkeypatch, after
):
    from sew.insight.receipts import load_response, read_cell, sidecar_path

    plan, path, writer, prepared = _stop_a_staged_topic_cell(
        topic_file, offline, monkeypatch, after=after
    )
    run_dir = Path(prepared["run_dir"])
    assert Ledger(
        run_dir / "ledger.json", max_usd=1, arm_caps={}, persist_reservations=True
    ).reserved  # The interrupted request is still held.

    transport = OversizedAnswers()
    result = _run_topic(plan(path, questions=["hours-01"]), writer, transport)
    assert not transport.calls  # The paid answer is never bought a second time.
    cell_file = cell_path(run_dir, "hours-01", "parallel.research")
    cell = read_cell(cell_file)
    assert load_response(cell)["output"]["content"] == BIG_ANSWER
    assert sidecar_path(cell_file).is_file()
    assert (cell["status"], cell.get("error_class")) == (
        ("ok", None) if after == 2 else ("error", "recovered_staged_response")
    )
    ledger = read_json(run_dir / "ledger.json")
    assert not ledger["reserved"] and ledger["spent"]["parallel.research"] > 0
    assert result["held_usd"] == 0
    assert sorted(p.name for p in cell_file.parent.iterdir()) == [
        cell_file.name,
        sidecar_path(cell_file).name,
    ]


def test_topic_recovery_runs_before_a_held_estimate_can_block_the_cap(
    topic_file, offline, monkeypatch
):
    plan, path, writer, prepared = _stop_a_staged_topic_cell(
        topic_file, offline, monkeypatch, after=2
    )
    held = sum(
        Ledger(
            Path(prepared["run_dir"]) / "ledger.json",
            max_usd=1,
            arm_caps={},
            persist_reservations=True,
        ).reserved.values()
    )
    tight = plan(path, questions=["hours-01"], max_usd=held + 0.001)
    transport = OversizedAnswers()
    _run_topic(tight, writer, transport)  # Held plus a new estimate would not fit.
    assert not transport.calls


def test_blocked_async_stop_preserves_vendor_handle(topic_file, offline):
    path, _ = topic_file(arms=["parallel.research"])
    plan, _, _, transport, _ = offline
    prepared = plan(path, questions=["hours-01"])
    profile = prepared["profiles"]["parallel.research"]
    profile.poll["stop"] = ("POST", profile.poll["status_url"] + "/stop")
    time_at_call = iter((0, profile.timeout_seconds, profile.timeout_seconds))
    record = execute_cell(
        profile,
        prepared["set"].question("hours-01"),
        values={"RESEARCH_BRIEF": "Find published opening hours."},
        transport=GuardedTransport(transport, OutboundGuard(["run_1"])),
        resolver=CredentialResolver(environ=KEYS),
        clock=lambda: next(time_at_call),
        sleep=lambda _: None,
    )
    assert len(transport.calls) == 1
    assert record["error_class"] == "async_stop_blocked_term"
    assert record["async_run_handle"] == "run_1"
    assert not record["stopped_at_timeout"] and record["cost"]["usd"] > 0


def test_blocked_async_result_uses_submission_handle(topic_file, offline, monkeypatch):
    path, _ = topic_file(arms=["parallel.research"], never_send=["result"])
    plan, execute, _, transport, _ = offline
    request = transport.request

    def request_without_status_handle(method, url, **kwargs):
        response = request(method, url, **kwargs)
        if method == "GET" and "/tasks/runs/" in url:
            return HttpResponse(200, {"status": "completed"})
        return response

    monkeypatch.setattr(transport, "request", request_without_status_handle)
    result = execute(plan(path, questions=["hours-01"]))
    record = read_json(
        cell_path(Path(result["run_dir"]), "hours-01", "parallel.research")
    )
    assert [call[0] for call in transport.calls] == ["POST", "GET"]
    assert record["error_class"] == "async_result_blocked_term"
    assert record["async_run_handle"] == "run_1"


def test_avoided_answer_citations_are_unavailable_to_extractor(insight_helpers):
    seen = []
    model = insight_helpers.model(seen)
    claims = extract_cell(
        model,
        "What does the garden publish?",
        {
            "response": "Garden maps. https://sub.avoid.example/map and https://keep.example/map",
            "avoid_domains": ["avoid.example"],
        },
    )
    assert claims[0]["url"] == "https://keep.example/map"
    assert [source["url"] for source in seen[0]["sources"]] == [
        "https://keep.example/map"
    ]
    assert "https://sub.avoid.example/map" in seen[0]["answer"]


def test_private_run_refuses_repo_state_root_and_publish(topic_file, offline, tmp_path):
    path, _ = topic_file()
    plan, execute, writer, transport, _ = offline
    git_tree = tmp_path / "repo"
    git_tree.mkdir()
    (git_tree / ".git").mkdir()
    with pytest.raises(TopicError, match="inside the git work tree"):
        plan(path, state_root=git_tree / "state")
    assert not (git_tree / "state").exists() and not writer.seen and not transport.calls
    prepared = plan(path, questions=["hours-01"])
    run_dir = Path(prepared["run_dir"])
    run_dir.mkdir(parents=True)
    run_dir.chmod(0o755)  # A pre-existing private run directory is tightened too.
    result = execute(prepared, CLEAN)
    assert S_IMODE(run_dir.stat().st_mode) == 0o700
    assert S_IMODE((run_dir / "ledger.json").stat().st_mode) == 0o600
    assert all(S_IMODE(file.stat().st_mode) == 0o600 for file in run_dir.rglob("*.json"))
    out = git_tree / "reports/2026-12-07-example"
    with pytest.raises(ValueError, match="private topic runs cannot be published"):
        publish(Path(result["run_dir"]), out)
    assert not out.exists()


@pytest.mark.parametrize("field", ["topic", "set"])
def test_approved_digests_refuse_changed_bytes_before_calls(topic_file, offline, field):
    path, frozen = topic_file()
    plan, execute, writer, transport, state = offline
    options = {
        "expect_topic_digest": sha256(path.read_bytes()),
        "expect_set_digest": sha256(frozen.read_bytes()),
    }
    changed = path if field == "topic" else frozen
    changed.write_bytes(changed.read_bytes() + b"\n")
    with pytest.raises(TopicError, match=f"{field} digest differs from approved bytes"):
        execute(plan(path, **options), CLEAN)
    assert not state.exists() and not writer.seen and not transport.calls


def test_approved_topic_must_declare_arms(topic_file, offline):
    path, _ = topic_file(arms=[])
    plan, _, writer, transport, _ = offline
    with pytest.raises(TopicError, match="requires arms"):
        plan(path, expect_topic_digest=sha256(path.read_bytes()))
    assert not writer.seen and not transport.calls


def test_dry_run_reports_cached_hits_and_the_cells_covered(topic_file, offline):
    path, _ = topic_file()
    plan, _, writer, transport, _ = offline
    prepared = plan(path)
    write_json(Path(prepared["run_dir"]) / "query-writer/hours-01.json", HIT)
    report = topic_dry_run(prepared)["outbound_guard"]
    assert report["cached_block_count"] == 1
    assert report["cached_cells"] == [
        {"cell": "hours-01/parallel.search", "blocked": True}
    ]
    assert report["unchecked_cells"] == ["access-01/parallel.search"]
    assert not writer.seen and not transport.calls


def test_dry_run_checks_static_rendered_url(topic_file, offline):
    path, _ = topic_file(arms=["exa.search"], never_send=["api.exa.ai"])
    plan, _, writer, transport, state = offline
    prepared = plan(path, questions=["hours-01"])
    report = topic_dry_run(prepared)["outbound_guard"]
    assert report["cached_cells"] == [{"cell": "hours-01/exa.search", "blocked": True}]
    assert report["unchecked_cells"] == []
    assert not writer.seen and not transport.calls and not state.exists()


def test_model_bound_counts_rewrite_attempt_across_resume(topic_file, offline):
    path, _ = topic_file()
    plan, execute, writer, transport, _ = offline
    prepared = plan(path, questions=["hours-01"], max_model_calls=1)
    for replies in [(HIT,), ()]:
        with pytest.raises(TopicError, match="reached --max-model-calls"):
            execute(prepared, *replies)
    assert len(writer.seen) == 1 and not transport.calls
    assert topic_dry_run(prepared)["model_calls_used"] == 1


@pytest.mark.parametrize("limit", [1, 2])
def test_search_followup_uses_the_topic_model_allowance(
    topic_file, offline, tmp_path, limit
):
    plan, execute, writer, _, _ = offline
    arm = "parallel.search.loop"
    directory = tmp_path / "profiles"
    profile = read_json(directory / "parallel.search.json")
    profile.update(
        variant="loop", followup={"max_queries": 2, "model": "{{EXTRACTOR_MODEL}}"}
    )
    (directory / f"{arm}.json").write_text(json.dumps(profile))
    path, _ = topic_file(arms=[arm])
    prepared = plan(path, questions=["hours-01"], max_model_calls=limit)
    summary = execute(prepared, CLEAN, {"queries": []})
    cell = read_json(cell_path(Path(prepared["run_dir"]), "hours-01", arm))
    assert summary["model_calls_used"] == len(writer.seen) == limit
    assert cell["gap_call"]["status"] == ("ok" if limit == 2 else "skipped_model_cap")
    assert cell["billed_calls"] == 1 and cell["post_step_calls"] == 1


def test_query_writer_counts_malformed_harness_responses(
    topic_file, offline, monkeypatch
):
    path, _ = topic_file()
    plan, _, _, transport, _ = offline
    prepared = plan(path, questions=["hours-01"], max_model_calls=1)
    harness = HarnessJudgeTransport(
        model_id="fake-1", contract="json", retry_non_json=False
    )
    attempts = []

    def malformed(payload, **_):
        attempts.append(payload)
        harness.last_error = "response_not_json"
        harness.usage = {"total_billable": 1}
        raise JudgeTransportError("synthetic malformed reply")

    monkeypatch.setattr(harness, "_call_once", malformed)
    with pytest.raises(TopicError, match="reached --max-model-calls"):
        execute_topic_run(prepared, writer=lambda: harness, transport=transport)
    assert len(attempts) == 1 and not transport.calls


@pytest.mark.parametrize("legacy_stage", [False, True])
def test_filtered_resume_settles_a_published_cell_after_interrupted_recovery(
    topic_file, offline, monkeypatch, legacy_stage
):
    plan, path, writer, prepared = _stop_a_staged_topic_cell(
        topic_file, offline, monkeypatch, after=2
    )
    run_dir = Path(prepared["run_dir"])
    receipt = cell_path(run_dir, "hours-01", "parallel.research")
    if legacy_stage:
        ledger_path = run_dir / "ledger.json"
        data = read_json(ledger_path)
        reservation_id = data.pop("pending")["reservation_id"]
        write_json(ledger_path, data)
        for stage in receipt.parent.glob(f"*.{reservation_id}.*.staged"):
            stage.rename(stage.with_name(stage.name.replace(reservation_id, "unreserved")))
    real_settle = Ledger.settle

    def stop(*args, **kwargs):
        assert receipt.is_file()
        raise KeyboardInterrupt

    monkeypatch.setattr(Ledger, "settle", stop)
    transport = OversizedAnswers()
    with pytest.raises(KeyboardInterrupt):
        _run_topic(plan(path, questions=["access-01"]), writer, transport)
    assert not transport.calls
    amount = read_json(receipt)["cost"]["usd"]
    monkeypatch.setattr(Ledger, "settle", real_settle)
    _run_topic(plan(path, questions=["access-01"]), writer, transport)
    ledger = read_json(run_dir / "ledger.json")
    assert ledger["reserved"] == {}
    assert ledger["spent"]["parallel.research"] == pytest.approx(
        amount + read_json(cell_path(run_dir, "access-01", "parallel.research"))["cost"]["usd"]
    )
    assert "pending" not in ledger


def test_query_writer_boot_relaunch_respects_the_persisted_cap(topic_file, offline, monkeypatch):
    from sew import judge_transport
    from sew.live_harness import ProcessOutcome

    path, _ = topic_file()
    plan, _, _, transport, _ = offline
    prepared = plan(path, questions=["hours-01"], max_model_calls=1)
    model = HarnessJudgeTransport("claude-code", contract="json", harness_auth="account")
    launches = []

    def spawn(*args, **kwargs):
        launches.append(args)
        return ProcessOutcome(boot_timed_out=True, exit_code=-9)

    monkeypatch.setattr(judge_transport, "spawn_and_capture", spawn)
    with pytest.raises(TopicError, match="max-model-calls"):
        execute_topic_run(prepared, writer=lambda: model, transport=transport)
    assert len(launches) == 1
    assert read_json(Path(prepared["run_dir"]) / "model-calls.json")["calls"] == 1


@pytest.mark.parametrize("stop", ["invalid", "limit", "worker-stop", "host-failure"])
def test_topic_query_writer_preserves_invalid_attempt_usage_on_resume(
    topic_file, offline, monkeypatch, stop
):
    from sew.worker_classes import WorkerClassHostFailure, WorkerClassStop

    path, _ = topic_file()
    plan, execute, writer, _, _ = offline
    writer.usage = {"input": 10, "output": 2}
    prepared = plan(path, questions=["hours-01"], max_model_calls=1 if stop == "limit" else 3)
    run_dir = Path(prepared["run_dir"])
    if stop == "limit":
        with pytest.raises(TopicError, match="query writer reached --max-model-calls"):
            execute(prepared, {})
    elif stop == "invalid":
        failed = execute(prepared, {}, {})
        assert failed["status_counts"] == {"failed": 1}
        # Retry the failed cell explicitly. An ordinary resume keeps it.
        cell_path(run_dir, "hours-01", "parallel.search").unlink()
    else:
        failure = (
            WorkerClassStop("extractor", {"fixture": "exhausted"}, None)
            if stop == "worker-stop"
            else WorkerClassHostFailure("fixture host failed")
        )
        original = type(writer).__call__

        def interrupt_on_retry(self, payload):
            if self.seen:
                self.usage = {"input": 20, "output": 4}
                raise failure
            return original(self, payload)

        with monkeypatch.context() as patch:
            patch.setattr(type(writer), "__call__", interrupt_on_retry)
            with pytest.raises(type(failure)):
                execute(prepared, {})
        writer.usage = {"input": 10, "output": 2}
    resumed = execute(
        plan(path, questions=["hours-01"], run_id=prepared["run_id"], max_model_calls=3),
        CLEAN,
    )
    assert resumed["status_counts"] == {"ok": 1}
    directory = run_dir / "query-writer"
    usage = read_json(directory / "hours-01.json")["usage"]
    expected = [10, 10] if stop == "limit" else [10, 10 if stop == "invalid" else 20, 10]
    assert [call["tokens_in"] for call in usage] == expected
    assert not (directory / "hours-01.failed-usage.json").exists()
