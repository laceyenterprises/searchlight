import json
import subprocess
from datetime import UTC, datetime
from textwrap import dedent
from unittest.mock import patch

import pytest

from conftest import KEYS, SET_ID, Transport, _profiles, _set
from sew import cli
from sew.insight import catalog
from sew.insight.catalog import InsightError, load_set, load_set_file
from sew.insight.run import plan_run, run
from sew.providers import CredentialResolver
from sew.topic.catalog import Question, Sources, TopicDefaults, TopicError, load_topic
from sew.topic.guards import OutboundGuard, private_path


def test_load_topic(tmp_path):
    path = tmp_path / "topic.yaml"
    path.write_text(
        dedent("""\
        topic: example-topic
        title: Example rules
        context: >
          Review when the invented rules take effect.
          Look for official dates.
        visibility: public
        jurisdiction: Example district
        defaults: {freshness_days: 180, questions_per_cluster: 0}
        sources:
          prefer: [regulator.example.gov]
          avoid: [rumors.example]
        never_send: [violet beacon]
        arms: [exa.search]
        max_usd: 10.25
        keywords: [effective dates]
        clusters:
          - id: dates
            label: Effective dates
            description: When the rules apply.
            terms: [notice period]
            questions:
              - When does the rule take effect?
              - text: Which dates depend on notification?
                priority: high
        questions:
          - text: Where are the rules published?
            priority: low
        """),
        encoding="utf-8",
    )
    topic = load_topic(path)
    assert (topic.topic, topic.title) == ("example-topic", "Example rules")
    assert (
        topic.context
        == "Review when the invented rules take effect. Look for official dates.\n"
    )
    assert (topic.visibility, topic.jurisdiction) == ("public", "Example district")
    assert topic.defaults == TopicDefaults(180, 0)
    assert topic.sources == Sources(("regulator.example.gov",), ("rumors.example",))
    assert topic.never_send == ("violet beacon",)
    assert (topic.arms, topic.max_usd, topic.keywords) == (
        ("exa.search",),
        10.25,
        ("effective dates",),
    )
    (cluster,) = topic.clusters
    assert (cluster.id, cluster.label, cluster.description, cluster.terms) == (
        "dates",
        "Effective dates",
        "When the rules apply.",
        ("notice period",),
    )
    assert cluster.questions == (
        Question("When does the rule take effect?", "normal"),
        Question("Which dates depend on notification?", "high"),
    )
    assert topic.questions == (Question("Where are the rules published?", "low"),)


def test_topic_defaults_to_private(tmp_path):
    path = tmp_path / "topic.yaml"
    path.write_text(
        "topic: example-topic\ntitle: Example\ncontext: Example context\n",
        encoding="utf-8",
    )
    topic = load_topic(path)
    assert topic.visibility == "private"
    assert topic.defaults == TopicDefaults(365, 3)
    assert topic.never_send == topic.clusters == topic.questions == ()


def test_validate_practice_fields_without_echoing_values(tmp_path, capsys):
    path = tmp_path / "topic.yaml"
    path.write_text(
        "topic: example-topic\ntitle: Fixture title\ncontext: Fixture context\n"
        "kind: invalid-kind-fixture\nsources:\n  provider_placeholder: []\n"
        "  research: https://invalid-fixture.example\n"
        "  practitioner: [https://invalid-fixture.example]\n"
        "  vendor: [7]\n  aggregator: wrong-type-fixture\n"
    )
    assert cli.main(["topic", "validate", "--topic", str(path)]) == 2
    stderr = capsys.readouterr().err
    for field in (
        "kind",
        "sources.research",
        "sources.practitioner[0]",
        "sources.vendor[0]",
        "sources.aggregator",
    ):
        assert f"{field}:" in stderr
    for value in (
        "invalid-kind-fixture",
        "invalid-fixture.example",
        "wrong-type-fixture",
        "Fixture context",
        "provider_placeholder",
    ):
        assert value not in stderr


def test_topic_validate_reports_all_field_errors(tmp_path, capsys):
    path = tmp_path / "topic.yaml"
    path.write_text(
        dedent("""\
        topic: Example
        title: ""
        visibility: unknown
        jurisdiction: 7
        defaults: {freshness_days: true, questions_per_cluster: -1}
        sources: {prefer: ['https://regulator.example.gov/rule'], avoid: false}
        never_send: [violet beacon, false]
        never_send: [violet beacon, 5]
        arms: exa.search
        max_usd: .inf
        keywords: [null]
        clusters:
          - {id: "BAD-ID", label: "", terms: [false]}
        questions:
          - {text: "", priority: urgent}
        """),
        encoding="utf-8",
    )
    assert cli.main(["topic", "validate", "--topic", str(path)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    for problem in (
        "duplicate key",
        "topic: ",
        "title: ",
        "context: ",
        "visibility: ",
        "jurisdiction: ",
        "defaults.freshness_days: ",
        "defaults.questions_per_cluster: ",
        "sources.prefer[0]: ",
        "sources.avoid: ",
        "never_send[1]: ",
        "arms: ",
        "max_usd: ",
        "keywords[0]: ",
        "clusters[0].id: ",
        "clusters[0].label: ",
        "clusters[0].description: ",
        "clusters[0].terms[0]: ",
        "questions[0].text: ",
        "questions[0].priority: ",
    ):
        assert problem in captured.err
    assert "violet beacon" not in captured.err


@pytest.mark.parametrize(
    "text", ["never_send: [violet beacon\n", "never_send: \u0000violet beacon"]
)
def test_malformed_yaml_diagnostic_omits_topic_text(tmp_path, text):
    path = tmp_path / "topic.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(TopicError, match="invalid topic YAML") as failure:
        load_topic(path)
    assert "violet beacon" not in str(failure.value)


def test_topic_init_writes_valid_commented_file_once(tmp_path, capsys):
    path = tmp_path / "topic.yaml"
    init = ["topic", "init", "--topic", str(path)]
    assert cli.main(init) == 0
    template = path.read_text(encoding="utf-8")
    assert 'use "NO" for Norway and quote numeric terms or IDs' in template
    assert load_topic(path).visibility == "private"
    assert cli.main(["topic", "validate", "--topic", str(path)]) == 0
    assert cli.main(init) == 2
    assert "already exists" in capsys.readouterr().err
    assert path.read_text(encoding="utf-8") == template


@pytest.fixture
def insight_set(tmp_path, monkeypatch):
    _set(tmp_path)
    _profiles(tmp_path / "config" / "insight")
    monkeypatch.setattr(catalog, "module_root", lambda: tmp_path)
    return tmp_path / "catalogs" / "insight" / f"{SET_ID}.json"


@pytest.mark.parametrize("suffix", [".json", ".set.json"])
def test_load_set_file_and_plan_run(insight_set, tmp_path, suffix):
    external = tmp_path / f"{SET_ID}{suffix}"
    external.write_bytes(insight_set.read_bytes())
    assert load_set_file(external) == load_set(SET_ID)
    options = {"arms": ["exa.search"], "state_root": tmp_path / "state"}
    assert plan_run(external, **options) == plan_run(SET_ID, **options)


@pytest.mark.parametrize(
    ("update", "message"),
    [
        ({"set_id": "other"}, "set_id must equal the file name"),
        ({"context_for_judges": ""}, "context_for_judges is required"),
        ({"questions": []}, "questions must be a non-empty list"),
        (
            {"questions": [{"id": "x", "text": "A"}, {"id": "x", "text": "B"}]},
            "ids must be unique",
        ),
        ({"questions": [{"id": ".", "text": "A"}]}, "ids must be unique"),
        ({"questions": [{"id": "x", "text": ""}]}, "has no text"),
        (
            {"questions": [{"id": "x", "text": "A", "freshness_days": True}]},
            "positive integer",
        ),
        ({"sponsor": {"name": "Example"}}, "sponsor needs a name"),
        ({"baseline": "../outside.txt"}, "baseline must live under"),
    ],
)
def test_load_set_file_rejects_same_invalid_sets(
    insight_set, tmp_path, update, message
):
    invalid = json.dumps({**json.loads(insight_set.read_bytes()), **update})
    insight_set.write_text(invalid, encoding="utf-8")
    external = tmp_path / insight_set.name
    external.write_text(invalid, encoding="utf-8")
    with pytest.raises(InsightError, match=message) as catalog_error:
        load_set(SET_ID)
    with pytest.raises(InsightError, match=message) as file_error:
        load_set_file(external)
    if "baseline" in update:
        assert (
            str(catalog_error.value)
            == f"{insight_set}: baseline must live under the set file's directory"
        )
        assert (
            str(file_error.value)
            == f"{external}: baseline must live under the set file's directory"
        )
    else:
        assert str(catalog_error.value).replace(str(insight_set), str(external)) == str(
            file_error.value
        )


def test_run_accepts_set_path(insight_set, insight_helpers, tmp_path, monkeypatch):
    external = tmp_path / f"{SET_ID}.set.json"
    external.write_bytes(insight_set.read_bytes())
    monkeypatch.setenv("SEW_STATE_ROOT", str(tmp_path / "state"))
    transport = Transport()
    seen = []
    result = run(
        external,
        transport=transport,
        writer=lambda: insight_helpers.model(seen),
        resolver=CredentialResolver(environ=KEYS),
        sleep=lambda _: None,
        progress=None,
    )
    assert result["status_counts"] == {"ok": 6}
    assert transport.calls
    assert seen == []


@patch("sew.insight.run.datetime", wraps=datetime)
def test_insight_cli_dry_run_is_byte_identical(clock, insight_set, capsys, tmp_path):
    clock.now.return_value = datetime(2026, 12, 1, tzinfo=UTC)
    state = tmp_path / "state"
    assert (
        cli.main(
            [
                "insight",
                "run",
                "--set",
                SET_ID,
                "--arms",
                "exa.search",
                "--run",
                "regression",
                "--state-root",
                str(state),
                "--dry-run",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    # Pin the full dry-run output, including the frozen input hashes.
    expected = """\
{
  "arm_caps_usd": {
    "exa.search": 0.05
  },
  "assignments": {
    "exa.search": [
      "Q1",
      "Q2"
    ]
  },
  "cells": [
    {
      "arm_id": "exa.search",
      "done": false,
      "est_usd": 0.01,
      "question_id": "Q1"
    },
    {
      "arm_id": "exa.search",
      "done": false,
      "est_usd": 0.01,
      "question_id": "Q2"
    }
  ],
  "cells_done": 0,
  "cells_planned": 2,
  "est_usd_by_arm": {
    "exa.search": 0.02
  },
  "est_usd_total": 0.02,
  "fits_cap": true,
  "max_usd": 25.0,
  "not_runnable": {},
  "profile_sha256_by_arm": {
    "exa.search": "3cbf75493d0674530356e199ab5c08b1b97bc88e1cdef015e8da3a9e4ed24c1e"
  },
  "query_writer_questions": [],
  "questions": [
    "Q1",
    "Q2"
  ],
  "run_date": "2026-12-01",
  "run_dir": "/synthetic-state/insight/runs/regression",
  "run_id": "regression",
  "run_version": "insight-run-v6",
  "set_id": "demo-set",
  "set_sha256": "ed60fb4349210c225a4281c67edae537b2e95d620f9c9cfeddb1d642fa96f1f8",
  "shared_sha256": "fd9eb6fb8a6b02815d9832be26dc6216b358ef133f6c59fb2b01ffac6f36eb92",
  "unverified_fields": {
    "exa.search": [
      "contents.highlights.dynamic"
    ]
  },
  "writer_version": "writer-v2"
}
"""
    assert captured.out.replace(str(state), "/synthetic-state") == expected
    assert not captured.err
    assert not state.exists()


def test_private_path_refuses_git_tree_and_resolved_symlink(tmp_path, capsys):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    alias = tmp_path / "alias"
    alias.symlink_to(repo, target_is_directory=True)
    for path in (repo, repo / "state" / "future", alias / "brief.md"):
        with pytest.raises(TopicError) as failure:
            private_path(path)
        assert str(repo.resolve()) in str(failure.value)
    outside = tmp_path / "outside" / "brief.md"
    assert private_path(outside) == outside.resolve()

    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / ".git").write_text(
        "gitdir: ../repo/.git/worktrees/linked\n", encoding="utf-8"
    )
    with pytest.raises(TopicError) as failure:
        private_path(linked / "state")
    assert str(linked.resolve()) in str(failure.value)
    assert cli.main(["topic", "init", "--topic", str(repo / "topic.yaml")]) == 2
    assert str(repo.resolve()) in capsys.readouterr().err
    assert not (repo / "topic.yaml").exists()


def test_topic_validate_checks_path_for_private_topics(tmp_path, capsys):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    topic = tmp_path / "topic.yaml"
    content = "topic: example-topic\ntitle: Example\ncontext: Example context\n"
    topic.write_text(content, encoding="utf-8")
    validate = ["topic", "validate", "--topic", str(topic)]
    assert cli.main(validate) == 2
    captured = capsys.readouterr()
    assert "inside the git work tree" in captured.err
    assert not captured.out

    topic.write_text(content + "visibility: public\n", encoding="utf-8")
    assert cli.main(validate) == 0
    assert capsys.readouterr().out == "Topic file is valid\n"


@pytest.mark.parametrize(
    "body",
    [
        "Keep VIOLET BEACON out.",
        "Keep ｖｉｏｌｅｔ ｂｅａｃｏｎ out.",
        "https://regulator.example.gov/rule?q=%76iolet%20beacon",
        {"nested": [{"url": "https://regulator.example.gov/rule?q=Violet+Beacon"}]},
        {"nested": [{"violet beacon": "irrelevant"}]},
        rb'{"nested": [{"field": "\u0076iolet\u0020beacon"}]}',
        {"body": r'{"field": "\u0076iolet beacon", "field": "other"}'},
        "violet  beacon",
        "violet\nbeacon",
        "violet-beacon",
        "violet_beacon",
        "violet—beacon",
        "vio\u00adlet beacon",
        "vio\u200blet beacon",
        "prefix\u200bviolet beacon",
        "prefix\u200fviolet beacon",
        "prefix\u2060violet beacon",
        "prefix\u200bvio\u00adlet beacon",
        "violet beacon\u200bsuffix",
        bytearray(b"violet beacon"),
        memoryview(b"violet beacon"),
        {"violet beacon"},
        frozenset({"violet beacon"}),
    ],
)
def test_outbound_guard_reports_index_without_term(body, caplog):
    term = "violet beacon"
    guard = OutboundGuard(["another concept", term])
    assert guard.match(body) == 1
    with pytest.raises(TopicError, match="never_send term at index 1") as failure:
        guard.check(body)
    assert term not in str(failure.value)
    assert term not in caplog.text


def test_outbound_guard_uses_unicode_word_boundaries():
    guard = OutboundGuard(["violet beacon", "café", "strasse", "fin"])
    assert (
        guard.match("ultraviolet beacon, violet beacons, and violet%20beacon_2") is None
    )
    assert guard.match("[CAFE\u0301]") == 1
    assert guard.match("Straße") == 2
    assert guard.match("fin\u034ftext") is None
    assert guard.match(["Straße", "violet beacon"]) == 0
    assert OutboundGuard([]).match("violet beacon") is None


def test_outbound_guard_normalizes_terms_too():
    assert OutboundGuard(["vio\u200blet_beacon"]).match("violet beacon") == 0


def test_outbound_guard_refuses_uninspectable_bodies():
    guard = OutboundGuard(["violet beacon"])
    with pytest.raises(TopicError, match="cannot inspect request body type"):
        guard.check({"nested": [object()]})
    with pytest.raises(TopicError, match="nested too deeply"):
        guard.check("[" * 100_000 + "]" * 100_000)

    cyclic = []
    cyclic.append(cyclic)
    with pytest.raises(TopicError, match="nested too deeply"):
        guard.check(cyclic)


def test_reference_topic_rejects_practice_tier_lists(tmp_path):
    path = tmp_path / "not-practice.yaml"
    path.write_text(
        "topic: example\ntitle: Example\ncontext: Example\nsources:\n  vendor: [vendor.example]\n"
    )
    with pytest.raises(TopicError, match="sources.vendor: requires kind: practice"):
        load_topic(path)
