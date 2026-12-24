"""Offline topic history fixtures for the refresh and diff commands."""

import json
import os
import subprocess
from datetime import date
from fcntl import LOCK_EX, flock
from pathlib import Path
from stat import S_IMODE

import pytest
import yaml
from conftest import KEYS, Transport, _profiles

from sew import cli
from sew.insight.grade import _cluster_digest
from sew.insight.run import read_json, write_json
from sew.providers import CredentialResolver, HttpResponse
from sew.topic import run as topic_runner
from sew.topic.artifacts import sha256
from sew.topic.catalog import TopicError
from sew.topic.freeze import freeze_topic
from sew.topic.grade import incomplete_questions
from sew.topic.history import load_brief
from sew.topic.refresh import _missing_captures, plan_topic_refresh
from sew.topic.run import execute_topic_run, plan_topic_run

TODAY = date(2026, 12, 7)
OLD = "https://archive.example/hours"
RECENT = "https://regulator.example.gov/hours"
NEW = "https://bulletin.example/hours"
UNVERIFIED = "https://rumor.example/hours"


def _question(qid, urls=(), **overrides):
    return {
        "id": qid,
        "question": "When does the fixture garden open?",
        "cluster": None,
        "generated": False,
        "strength": "supported" if urls else "unanswered",
        "answer": [],
        "gaps": [],
        "for_an_expert": [],
        "unanswered_reason": None,
        "attempts": [],
        "citations": {},
        "sources": list(urls),
        "conflicts": [],
        **overrides,
    }


def _manifest(run_dir, run_date, questions, *, visibility="public", **overrides):
    manifest = {
        "topic": {"id": "example-topic", "visibility": visibility, "digest": ""},
        "run_id": run_dir.name,
        "run_date": run_date,
        "extractor_model": "fake-1",
        "max_usd": 1,
        "max_model_calls": 8,
        "arms": ["parallel.search"],
        "questions": questions,
        **overrides,
    }
    write_json(run_dir / "manifest.json", manifest)
    return manifest


def _brief(run_dir, manifest, questions, dates):
    document = {
        "schema": "sew-topic-brief",
        "version": 1,
        "topic_id": manifest["topic"]["id"],
        "title": "Fixture garden",
        "run_id": manifest["run_id"],
        "run_date": manifest["run_date"],
        "visibility": manifest["topic"]["visibility"],
        "extractor_model": "fake-1",
        "judge_model": "fake-2",
        "model_calls": 0,
        "limits": "Verified fixture sources.",
        "questions": questions,
        "clusters": [],
        "sources": {
            url: {
                "domain": url.split("/")[2],
                "capture_status": "captured",
                "capture_date": capture_date,
                "tier": "other",
            }
            for url, capture_date in dates.items()
        },
    }
    directory = Path(manifest.get("brief_dir", run_dir / "brief"))
    write_json(directory / "brief.json", document)
    return directory


@pytest.fixture
def history(tmp_path):
    document = {
        "topic": "example-topic",
        "title": "Fixture garden",
        "context": "Plan a fixture visit.",
        "arms": ["parallel.search"],
        "defaults": {"freshness_days": 30},
        "questions": [
            {"id": qid, "text": f"What are the garden hours for {qid}?"}
            for qid in ("stale", "fresh", "unanswered")
        ],
    }
    topic = tmp_path / "example-topic.yaml"
    topic.write_text(yaml.safe_dump(document))
    frozen = freeze_topic(topic)
    run = tmp_path / "state/topic/runs/example-topic-20261108"
    manifest = _manifest(
        run,
        "2026-11-08",
        ["stale", "fresh", "unanswered"],
        visibility="private",
        set_path=str(frozen),
        set_digest=sha256(frozen.read_bytes()),
    )
    manifest["topic"]["digest"] = sha256(topic.read_bytes())
    write_json(run / "manifest.json", manifest)
    _brief(
        run,
        manifest,
        [
            _question("stale", (OLD, RECENT)),
            _question("fresh", (RECENT,)),
            _question("unanswered"),
        ],
        {OLD: "2026-11-06", RECENT: "2026-11-07", UNVERIFIED: "2020-01-01"},
    )
    return topic, run, manifest


def test_refresh_uses_oldest_verified_capture(history):
    _, run, manifest = history
    plan = plan_topic_refresh(run, today=TODAY)
    assert plan["questions"] == ["stale"]
    assert plan["identity"]["set_digest"] == manifest["set_digest"]
    assert plan_topic_refresh(run, today=date(2026, 12, 6)) is None
    assert list(run.parent.iterdir()) == [run]


def test_refresh_selects_questions_with_missing_captures_even_with_cached_brief(history):
    _, run, _ = history
    write_json(
        run / "grading/sources.json",
        {"sources": {}, "questions_with_missing_captures": ["fresh", "unanswered"]},
    )
    plan = plan_topic_refresh(run, today=date(2026, 12, 6))
    assert plan["questions"] == ["fresh", "unanswered"]


@pytest.mark.parametrize("value", ["fresh", {"fresh": True}, ["fresh", 1], 1, None])
def test_refresh_ignores_malformed_missing_capture_ids(history, value):
    _, run, _ = history
    write_json(run / "grading/sources.json", {"questions_with_missing_captures": value})
    assert _missing_captures(run) == ()
    assert plan_topic_refresh(run, today=date(2026, 12, 6)) is None


def test_refresh_selects_only_incompletely_graded_question_with_cached_brief(history, caplog):
    _, run, _ = history
    write_json(run / "grading/completion.json", {"incomplete_questions": ["fresh"]})
    plan = plan_topic_refresh(run, today=date(2026, 12, 6))
    assert plan["questions"] == ["fresh"]
    assert f"Refresh selected fresh from {run.name}" in caplog.text
    assert "Rerun sew topic grade" in caplog.text


@pytest.mark.parametrize("record", ["{", '{"incomplete_questions": [1]}'])
def test_refresh_recovers_from_damaged_ancestor_completion(history, record):
    _, run, manifest = history
    plan = plan_topic_refresh(run, today=TODAY)
    refreshed = Path(plan["run_dir"])
    refreshed_manifest = {
        **manifest,
        "run_id": plan["run_id"],
        "run_date": TODAY.isoformat(),
        "previous_run": manifest["run_id"],
        "questions": ["stale"],
    }
    write_json(refreshed / "manifest.json", refreshed_manifest)
    _brief(
        refreshed,
        refreshed_manifest,
        [_question("stale", (NEW,))],
        {NEW: TODAY.isoformat()},
    )
    completion = run / "grading/completion.json"
    completion.parent.mkdir()
    completion.write_text(record)

    with pytest.raises(TopicError, match="invalid topic grading completion record"):
        incomplete_questions(run, manifest["questions"])
    assert plan_topic_refresh(refreshed, today=TODAY)["questions"] == [
        "fresh",
        "unanswered",
    ]


def test_refresh_refuses_to_read_grading_while_run_is_locked(history):
    _, run, manifest = history
    fd = os.open(run, os.O_RDONLY | os.O_DIRECTORY)
    try:
        flock(fd, LOCK_EX)
        write_json(
            run / "grading/completion.json",
            {"incomplete_questions": manifest["questions"]},
        )
        with pytest.raises(TopicError, match=f"{run.name} is in use"):
            plan_topic_refresh(run, today=TODAY)
        assert plan_topic_refresh(run, all_questions=True, today=TODAY)
    finally:
        os.close(fd)


def test_refresh_live_gate_refuses_before_any_writes(history, monkeypatch, capsys):
    _, run, _ = history
    monkeypatch.delenv(cli.LIVE_ENV, raising=False)
    assert cli.main(["topic", "refresh", "--run", str(run), "--all"]) == 2
    assert cli.LIVE_ENV in capsys.readouterr().err
    assert list(run.parent.iterdir()) == [run]


def test_refresh_all_cli_uses_refrozen_set(history, capsys):
    topic, run, manifest = history
    document = yaml.safe_load(topic.read_text())
    document["questions"] = document["questions"][1:] + [
        {"id": "new", "text": "Which fixture garden days have tours?"}
    ]
    topic.write_text(yaml.safe_dump(document))
    frozen = freeze_topic(topic)
    # --all also works before the old run has been graded or briefed.
    (run / "brief/brief.json").unlink()
    assert cli.main(["topic", "refresh", "--run", str(run), "--all", "--dry-run"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["questions"] == ["fresh", "unanswered", "new"]
    assert plan["run_id_provisional"] is True
    assert plan["set_digest"] == sha256(frozen.read_bytes()) != manifest["set_digest"]
    assert plan["previous_run"] == manifest["run_id"]
    assert list(run.parent.iterdir()) == [run]


def test_refresh_live_cli_passes_writer_options(history, monkeypatch, capsys):
    _, run, _ = history
    transport_options = {}

    def writer_transport(**options):
        transport_options.update(options)

    def execute(plan, *, writer):
        writer()
        return {"questions": plan["questions"]}

    monkeypatch.setenv(cli.LIVE_ENV, "1")
    monkeypatch.setattr(cli, "HarnessJudgeTransport", writer_transport)
    monkeypatch.setattr(topic_runner, "execute_topic_run", execute)
    args = [
        "topic",
        "refresh",
        "--run",
        str(run),
        "--all",
        "--extractor-harness",
        "codex",
        "--harness-auth",
        "account",
    ]
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["questions"] == [
        "stale",
        "fresh",
        "unanswered",
    ]
    assert transport_options["model_id"] == "fake-1"
    assert transport_options["harness_id"] == "codex"
    assert transport_options["harness_auth"] == "account"
    assert transport_options["claude_broker_provider"] is None


@pytest.mark.parametrize("keep_local_brief", [False, True])
def test_refresh_recovers_lineage_after_shared_brief_is_replaced(
    history, tmp_path, keep_local_brief
):
    _, run, manifest = history
    output = tmp_path / "shared"
    original = run / "brief/brief.json"
    brief = read_json(original)
    manifest["brief_dir"] = str(output)
    write_json(run / "manifest.json", manifest)
    write_json(output / "brief.json", brief)
    if not keep_local_brief:
        original.unlink()
        grading = run / "grading"
        claim = "The garden opens at noon."
        write_json(grading / "sources.json", {"sources": brief["sources"]})
        write_json(
            grading / "extract/fresh/parallel.search.json",
            {
                "arm_id": "parallel.search",
                "question_id": "fresh",
                "claims": [{"url": RECENT, "text": claim}],
            },
        )
        write_json(
            grading / "verify/regulator.json", {"url": RECENT, "verdicts": {claim: 1}}
        )
        write_json(
            grading / "clusters/fresh.json",
            {
                "digest": _cluster_digest([{"id": "parallel.search#1", "text": claim}]),
                "clusters": [{"id": "fresh-k1", "members": ["parallel.search#1"]}],
            },
        )
        for qid in ("fresh", "unanswered"):
            write_json(grading / "stance" / f"{qid}.json", {"pairs": []})

    plan = plan_topic_refresh(run, today=TODAY)
    assert plan["questions"] == ["stale"]
    refreshed = Path(plan["run_dir"])
    refreshed_manifest = {
        **manifest,
        "run_id": plan["run_id"],
        "run_date": TODAY.isoformat(),
        "previous_run": manifest["run_id"],
        "questions": plan["questions"],
    }
    write_json(refreshed / "manifest.json", refreshed_manifest)
    _brief(
        refreshed,
        refreshed_manifest,
        [_question("stale", (NEW,))],
        {NEW: TODAY.isoformat()},
    )

    assert plan_topic_refresh(refreshed, today=date(2026, 12, 8))["questions"] == [
        "fresh"
    ]


def test_private_refresh_executes_only_stale_cells(history, tmp_path, insight_helpers):
    topic, run, manifest = history
    profiles = _profiles(tmp_path)
    plan = plan_topic_refresh(run, today=TODAY, profile_dir=profiles)
    assert plan["run_id"] != manifest["run_id"]

    class Writer(insight_helpers.model):
        def __call__(self, payload):
            self.seen.append(payload)
            return {
                "objective": "Find fixture garden hours.",
                "keyword_queries": [
                    "published garden hours",
                    "garden opening schedule",
                ],
                "facets": ["When does the garden open?", "When does the garden close?"],
            }

    class GardenTransport(Transport):
        def request(self, method, url, *, headers, json_body, timeout_seconds):
            self.calls.append((method, url, headers, json_body))
            return HttpResponse(
                200, {"results": [{"url": RECENT, "excerpts": ["Opens at noon."]}]}
            )

    writer, transport = Writer([]), GardenTransport()
    result = execute_topic_run(
        plan,
        writer=lambda: writer,
        transport=transport,
        resolver=CredentialResolver(environ=KEYS),
        progress=None,
    )
    new_run = Path(result["run_dir"])
    new_manifest = read_json(new_run / "manifest.json")
    assert new_run.parent == run.parent
    assert new_manifest["topic"]["visibility"] == "private"
    assert new_manifest["previous_run"] == manifest["run_id"]
    assert new_manifest["set_digest"] == manifest["set_digest"]
    assert new_manifest["questions"] == ["stale"] and len(writer.seen) == 1
    assert result["status_counts"] == {"ok": 1} and transport.calls
    assert S_IMODE(new_run.stat().st_mode) == 0o700
    resumed = plan_topic_run(
        topic,
        run_id=new_run.name,
        extractor_model="fake-1",
        state_root=plan["state_root"],
        profile_dir=profiles,
    )
    assert resumed["questions"] == ["stale"]
    _brief(
        new_run, new_manifest, [_question("stale", (NEW,))], {NEW: TODAY.isoformat()}
    )
    assert plan_topic_refresh(new_run, today=date(2026, 12, 8))["questions"] == [
        "fresh"
    ]
    topic.write_text(topic.read_text() + "\nvisibility: public\n")
    freeze_topic(topic)
    with pytest.raises(TopicError, match="requires a private topic"):
        plan_topic_refresh(new_run, all_questions=True)


def test_diff_reports_each_change_and_skipped_questions(tmp_path, capsys):
    old, new, output = (tmp_path / folder for folder in ("old", "new", "custom"))
    pm = _manifest(old, "2026-11-06", ["hours", "access", "tours"])
    nm = _manifest(new, "2026-12-07", ["hours", "access"], brief_dir=str(output))
    prior, current = (
        _question(
            "hours",
            (left, RECENT),
            strength=label,
            answer=[f"The garden opens at {hour}. [c:{pair[0]}]"],
            citations={pair[0]: [left], pair[1]: [RECENT]},
            conflicts=[
                {"a": pair[0], "b": pair[1], "label": "conflict", "reason": reason}
            ],
        )
        for left, label, hour, pair, reason in (
            (OLD, "thin", "noon", ("hours-k1", "hours-k2"), "The schedules differ."),
            (
                NEW,
                "contested",
                "dusk",
                ("hours-k1", "hours-k2"),
                "The revised schedules differ.",
            ),
        )
    )
    fingerprints = [sha256(b"east gate"), sha256(b"west gate")]
    access = [
        _question(
            "access",
            (RECENT,),
            answer=[f"The gate is open. [c:{a}]"],
            citations={a: [RECENT], b: [RECENT]},
            conflicts=[
                {
                    "a": a,
                    "b": b,
                    "label": "conflict",
                    "reason": reason,
                    "claim_fingerprints": fingerprints,
                }
            ],
        )
        for a, b, reason in (
            ("access-k1", "access-k2", "The entrance schedules differ."),
            ("access-k3", "access-k4", "Different entrance schedules."),
        )
    ]
    _brief(
        old,
        pm,
        [prior, access[0], _question("tours")],
        {OLD: "2026-11-06", RECENT: "2026-11-06"},
    )
    _brief(new, nm, [current, access[1]], {NEW: "2026-12-07", RECENT: "2026-12-07"})
    stored = output / "brief.json"
    broken = read_json(stored)
    broken["questions"][1]["conflicts"][0]["claim_fingerprints"] = fingerprints[:1]
    invalid = tmp_path / "malformed-brief.json"
    write_json(invalid, broken)
    with pytest.raises(TopicError, match="invalid topic brief"):
        load_brief(invalid)

    assert cli.main(["topic", "diff", "--run", str(new), "--run", str(old)]) == 0
    assert str(output / "diff.json") in capsys.readouterr().out
    diff = read_json(output / "diff.json")
    assert (diff["older_run"], diff["newer_run"]) == ("old", "new")
    gate, hours, tours = diff["questions"]
    assert hours["strength"] == {"before": "thin", "after": "contested"}
    assert hours["new_sources"] == [NEW] and hours["lost_sources"] == [OLD]
    assert hours["new_conflicts"][0]["reason"] == "The revised schedules differ."
    assert hours["resolved_conflicts"][0]["reason"] == "The schedules differ."
    assert hours["answer_changed"] is True
    assert gate["answer_changed"] is False
    assert gate["new_conflicts"] == gate["resolved_conflicts"] == []
    assert tours["answer_changed"] is None
    md = (output / "DIFF.md").read_text()
    assert all(
        text in md
        for text in (
            "thin → contested",
            "New source",
            "Lost source",
            "New conflict",
            "Resolved conflict",
            "Answer changed",
            "Answer unchanged",
        )
    )
    assert not (old / "brief/diff.json").exists()


def test_same_day_diff_uses_lineage_when_timestamps_tie(tmp_path):
    older, middle, newer = (tmp_path / name for name in ("older", "middle", "newer"))
    run_date = TODAY.isoformat()
    timestamp = f"{run_date}T12:00:00Z"
    old_manifest = _manifest(older, run_date, [], created_at=timestamp, previous_run="removed")
    _manifest(middle, run_date, [], previous_run=older.name)
    new_manifest = _manifest(
        newer, run_date, [], created_at=timestamp, previous_run=middle.name
    )
    old_output = _brief(older, old_manifest, [], {})
    new_output = _brief(newer, new_manifest, [], {})

    assert cli.main(["topic", "diff", "--run", str(newer), "--run", str(older)]) == 0
    diff = read_json(new_output / "diff.json")
    assert (diff["older_run"], diff["newer_run"]) == (older.name, newer.name)
    assert not (old_output / "diff.json").exists()


def test_same_day_diff_refuses_ambiguous_order(tmp_path, capsys):
    first, second = (tmp_path / name for name in ("first", "second"))
    outputs = [
        _brief(run, _manifest(run, TODAY.isoformat(), []), [], {})
        for run in (first, second)
    ]

    assert cli.main(["topic", "diff", "--run", str(first), "--run", str(second)]) == 2
    assert "cannot order same-day topic runs" in capsys.readouterr().err
    assert all(not (output / "diff.json").exists() for output in outputs)


@pytest.mark.parametrize("in_git", [True, False])
def test_private_diff_refuses_output_beside_public_brief(tmp_path, capsys, in_git):
    older, newer = tmp_path / "private", tmp_path / "public"
    if in_git:
        newer.mkdir()
        subprocess.run(["git", "init", "-q", str(newer)], check=True)
    old_dir = _brief(
        older, _manifest(older, "2026-11-06", [], visibility="private"), [], {}
    )
    new_dir = _brief(newer, _manifest(newer, "2026-12-07", []), [], {})
    before = {path.name: path.read_bytes() for path in new_dir.iterdir()}
    assert cli.main(["topic", "diff", "--run", str(older), "--run", str(newer)]) == 2
    reason = "inside the git work tree" if in_git else "beside a public run's brief"
    assert reason in capsys.readouterr().err
    assert {path.name: path.read_bytes() for path in new_dir.iterdir()} == before
    assert sorted(path.name for path in old_dir.iterdir()) == ["brief.json"]


def test_private_diff_checks_resolved_destinations_before_writing(tmp_path, capsys):
    older, newer, repo = (tmp_path / folder for folder in ("public", "private", "repo"))
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    public_brief = (
        _brief(older, _manifest(older, "2026-11-06", []), [], {}) / "brief.json"
    )
    out = _brief(
        newer, _manifest(newer, "2026-12-07", [], visibility="private"), [], {}
    )
    link = out / "diff.json"
    link.symlink_to(repo / "secret-diff.json")
    args = ["topic", "diff", "--run", str(older), "--run", str(newer)]
    assert cli.main(args) == 2
    assert "inside the git work tree" in capsys.readouterr().err
    assert not (repo / "secret-diff.json").exists() and not (out / "DIFF.md").exists()
    link.unlink()
    public_data = public_brief.read_bytes()
    colocated = public_brief.rename(out / "public-brief.json")
    public_brief.symlink_to(colocated)
    assert cli.main(args) == 2
    assert "beside a public run's brief" in capsys.readouterr().err
    assert not link.exists() and not (out / "DIFF.md").exists()
    public_brief.unlink()
    public_brief.write_bytes(public_data)
    colocated.unlink()
    assert cli.main(args) == 0
    assert read_json(out / "diff.json")["visibility"] == "private"
    assert S_IMODE((out / "DIFF.md").stat().st_mode) == 0o600


def test_refresh_replaces_overlay_provenance_when_topic_changes(history):
    topic, run, manifest = history
    manifest['overlay_digest'] = 'sha256:' + 'a' * 64
    write_json(run / 'manifest.json', manifest)
    topic.write_text(topic.read_text().replace('Plan a fixture visit.', 'Plan a second visit.'))
    freeze_topic(topic)
    plan = plan_topic_refresh(run, today=TODAY, all_questions=True)
    assert 'overlay_digest' not in plan['identity']
    new_digest = 'sha256:' + 'b' * 64
    plan = plan_topic_refresh(run, today=TODAY, all_questions=True, overlay_digest=new_digest)
    assert plan['identity']['overlay_digest'] == new_digest
