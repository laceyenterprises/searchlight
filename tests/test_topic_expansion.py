import hashlib
import json
from copy import deepcopy
from datetime import date
from textwrap import dedent

import pytest
import yaml

from sew import cli
from sew.insight.catalog import digest, load_set_file
from sew.topic.catalog import TopicError, load_topic
from sew.topic.expansion import expand_topic
from sew.topic.freeze import freeze_topic, load_frozen_topic


@pytest.fixture
def topic_file(tmp_path):
    path = tmp_path / "topic.yaml"
    path.write_text(
        dedent("""\
        topic: example-topic
        title: Example permit rules
        context: Review the invented permit rule.
        jurisdiction: Example District
        defaults: {freshness_days: 45, questions_per_cluster: 3}
        never_send: [violet beacon]
        keywords: [Notice Period, renewal, permit appeals]
        clusters:
          - id: dates
            label: Filing dates
            description: Application deadlines
            terms: [notice period]
            questions:
              - text: What permits require yearly renewal in Example District?
                priority: high
        questions:
          - text: Where can I find permit forms in Example District?
            priority: low
        """),
        encoding="utf-8",
    )
    return path


GROUP = {
    "assignments": [
        {"id": "dates", "terms": ["renewal"]},
        {
            "id": "appeals",
            "label": "Appeals",
            "description": "Appeal procedures",
            "terms": ["permit appeals"],
        },
    ]
}
DATES = {
    "questions": [
        "How long must applicants wait to receive permits in Example District?"
    ]
}
APPEALS = {"questions": ["Who hears permit appeals in Example District?"]}


@pytest.fixture
def recorded(insight_helpers):
    class TopicFakeModel(insight_helpers.model):
        def __init__(self, seen, replies):
            super().__init__(seen)
            self.replies = iter(replies)

        def __call__(self, payload):
            assert payload["instructions"].startswith(("GROUP ", "EXPAND "))
            self.seen.append(payload)
            return next(self.replies)

    def make_model(*replies):
        seen = []
        return TopicFakeModel(seen, replies), seen

    return make_model


@pytest.mark.parametrize("kind", ["reference", "practice"])
def test_expansion_preserves_practice_settings_without_changing_reference_shape(
    topic_file, recorded, kind
):
    if kind == "practice":
        topic_file.write_text(
            topic_file.read_text()
            + "kind: practice\nsources:\n  vendor: [tools.example]\n"
        )
    model, _ = recorded(GROUP, DATES, APPEALS)
    reviewed = expand_topic(topic_file, model=model, model_id="fake-1")
    document = yaml.safe_load(reviewed.read_bytes())
    if kind == "practice":
        assert document["kind"] == "practice"
        assert document["sources"]["vendor"] == ["tools.example"]
    else:
        assert "kind" not in document
        assert document["sources"] == {"prefer": [], "avoid": []}
    freeze_topic(topic_file, reviewed=reviewed)
    assert load_frozen_topic(topic_file)[0].kind == kind


def test_expand_cli_contract_and_audit(topic_file, recorded, monkeypatch):
    model, seen = recorded({"assignments": []}, GROUP, DATES, APPEALS)

    def stub(**kwargs):
        assert kwargs == {
            "harness_id": "claude-code",
            "model_id": "fake-1",
            "contract": "json",
        }
        return model

    monkeypatch.setattr(cli, "HarnessJudgeTransport", stub)
    assert (
        cli.main(
            [
                "topic",
                "expand",
                "--topic",
                str(topic_file),
                "--extractor-model",
                "fake-1",
            ]
        )
        == 0
    )
    assert seen[0] == seen[1]
    group, dates, appeals = seen[1:]
    assert group["instructions"].startswith("GROUP ")
    assert group["loose_keywords"] == ["renewal", "permit appeals"]
    assert group["response_contract"]["assignments"][0]["id"] == "<cluster id>"
    assert dates["instructions"].startswith("EXPAND ")
    assert dates["response_contract"] == {"questions": ["<question text>"]}
    assert dates["jurisdiction"] == "Example District"
    assert dates["questions_per_cluster"] == 3
    assert dates["cluster"]["terms"] == ["notice period", "renewal"]
    assert dates["existing_questions"] == [
        "Where can I find permit forms in Example District?",
        "What permits require yearly renewal in Example District?",
    ]
    assert appeals["existing_questions"] == [
        *dates["existing_questions"],
        *DATES["questions"],
    ]
    audit = json.loads(topic_file.with_suffix(".expansion.json").read_bytes())
    assert (
        audit["topic_digest"]
        == "sha256:" + hashlib.sha256(topic_file.read_bytes()).hexdigest()
    )
    assert audit["steps"][0]["attempts"][0] == {
        "raw_output": {"assignments": []},
        "error": "assign each loose keyword verbatim and exactly once",
    }
    for step, payload, reply in zip(
        audit["steps"], seen[1:], (GROUP, DATES, APPEALS), strict=True
    ):
        assert step["prompt"] == payload
        assert step["model"] == "fake-1"
        assert step["temperature"] == payload["temperature"] == 0
        assert step["input_digest"] == "sha256:" + digest(payload)
        assert step["attempts"][-1]["raw_output"] == reply
    dates_cluster, appeals_cluster = load_topic(
        topic_file.with_suffix(".expanded.yaml")
    ).clusters
    assert dates_cluster.label == "Filing dates"
    assert appeals_cluster.description == "Appeal procedures"
    assert [q.generated for q in dates_cluster.questions] == [False, True]


def test_zero_questions_per_cluster_only_groups(topic_file, recorded):
    topic_file.write_text(
        topic_file.read_text().replace(
            "questions_per_cluster: 3", "questions_per_cluster: 0"
        )
    )
    model, seen = recorded(GROUP)
    expanded = load_topic(
        expand_topic(topic_file, model=model, model_id=model.model_id)
    )
    assert len(seen) == 1
    assert [c.id for c in expanded.clusters] == ["dates", "appeals"]
    assert len(expanded.clusters[0].questions) == 1
    assert expanded.clusters[0].questions[0].generated is False
    assert expanded.clusters[1].questions == ()


def test_duplicate_drops_include_matches_and_threshold(tmp_path, recorded):
    path = tmp_path / "permits.yaml"
    path.write_text(
        dedent("""\
        topic: example-topic
        title: Example rules
        context: Review the invented rules.
        questions:
          - Which permits require renewal online?
          - Which permits require renewal?
        clusters:
          - {id: dates, label: Dates, description: Timing rules}
          - {id: appeals, label: Appeals, description: Appeal rules}
        """)
    )
    boundary = "Which permits require annual renewal filings?"
    generated = "Who publishes quarterly procedures?"
    later = "Who publishes quarterly procedures online?"
    exact = "WHICH  permits require renewal?"
    model, _ = recorded(
        {"questions": [boundary, exact, generated]}, {"questions": [later]}
    )
    expanded = load_topic(expand_topic(path, model=model, model_id=model.model_id))
    assert [q.text for c in expanded.clusters for q in c.questions] == [generated]
    audit = json.loads(path.with_suffix(".expansion.json").read_bytes())
    assert audit["drops"] == [
        {
            "cluster": "dates",
            "text": boundary,
            "reason": "near_duplicate",
            "matched_question": "Which permits require renewal?",
            "jaccard": 0.6,
        },
        {
            "cluster": "dates",
            "text": exact,
            "reason": "exact_duplicate",
            "matched_question": "Which permits require renewal?",
            "jaccard": 1.0,
        },
        {
            "cluster": "appeals",
            "text": later,
            "reason": "near_duplicate",
            "matched_question": generated,
            "jaccard": 0.75,
        },
    ]


def test_ids_and_audit_are_stable_on_repeat(topic_file, recorded):
    out = topic_file.parent / "review.yaml"
    runs = []
    for _ in range(2):
        model, _ = recorded(GROUP, DATES, APPEALS)
        assert (
            expand_topic(topic_file, model=model, model_id=model.model_id, out=out)
            == out.resolve()
        )
        runs.append(
            (out.read_bytes(), topic_file.with_suffix(".expansion.json").read_bytes())
        )
    assert runs[0] == runs[1]
    assert [
        q.id for c in load_topic(out).clusters for q in c.questions if q.generated
    ] == ["dates-01", "appeals-01"]


def test_freeze_uses_reviewed_questions_and_loads_in_ins(topic_file, recorded):
    model, _ = recorded(GROUP, DATES, APPEALS)
    review_path = expand_topic(topic_file, model=model, model_id=model.model_id)
    review = yaml.safe_load(review_path.read_bytes())
    edited = "What is the appeal deadline in Example District?"
    review["clusters"][1]["questions"][0].update(text=edited, priority="high")
    review_path.write_text(yaml.safe_dump(review))
    assert cli.main(["topic", "freeze", "--topic", str(topic_file)]) == 0
    frozen = load_set_file(topic_file.with_suffix(".set.json"))
    assert frozen.raw["frozen_on"] == date.today().isoformat()
    assert frozen.raw["topic_id"] == "example-topic"
    assert (
        frozen.raw["topic_digest"]
        == "sha256:" + hashlib.sha256(topic_file.read_bytes()).hexdigest()
    )
    assert frozen.raw["expansion_digest"] == review["expansion_digest"]
    assert frozen.question("appeals-01") == {
        "id": "appeals-01",
        "text": edited,
        "cluster": "appeals",
        "generated": True,
        "priority": "high",
        "freshness_days": 45,
    }
    assert [
        (q["cluster"], q["generated"], q["priority"]) for q in frozen.questions
    ] == [
        (None, False, "low"),
        ("dates", False, "high"),
        ("dates", True, "normal"),
        ("appeals", True, "high"),
    ]


def test_freeze_custom_review_and_refuse_stale_expansion(topic_file, recorded):
    model, _ = recorded(GROUP, DATES, APPEALS)
    review = expand_topic(
        topic_file,
        model=model,
        model_id=model.model_id,
        out=topic_file.parent / "review.yaml",
    )
    missing = topic_file.with_suffix(".expanded.yaml")
    with pytest.raises(TopicError, match="reviewed expansion file is missing") as exc:
        freeze_topic(topic_file)
    assert str(missing) in str(exc.value)
    assert "--reviewed" in str(exc.value)
    assert not topic_file.with_suffix(".set.json").exists()
    assert (
        cli.main(
            ["topic", "freeze", "--topic", str(topic_file), "--reviewed", str(review)]
        )
        == 0
    )
    topic_file.write_text(topic_file.read_text() + "\n# edited source\n")
    with pytest.raises(TopicError, match="topic_digest in the expansion audit differs"):
        freeze_topic(topic_file, reviewed=review)


def test_freeze_and_load_topic_with_non_slug_filename(topic_file):
    path = topic_file.rename(topic_file.with_name("My.Topic Draft.yaml"))
    destination = freeze_topic(path)
    _, frozen = load_frozen_topic(path)
    assert destination.name == "My.Topic Draft.set.json"
    assert frozen.set_id == path.stem


@pytest.mark.parametrize("edited_bytes", [b"\n# an edit\n", b"\ninvalid: [\n"])
def test_preflight_refuses_unfrozen_or_edited_topic(topic_file, edited_bytes):
    with pytest.raises(TopicError, match="unfrozen"):
        load_frozen_topic(topic_file)
    freeze_topic(topic_file)
    topic, frozen = load_frozen_topic(topic_file)
    assert topic.topic == frozen.raw["topic_id"]
    assert frozen.raw["expansion_digest"] is None
    topic_file.write_bytes(topic_file.read_bytes() + edited_bytes)
    with pytest.raises(
        TopicError,
        match=r"topic_digest in the frozen set differs .*sha256:[0-9a-f]{64}",
    ):
        load_frozen_topic(topic_file)


@pytest.mark.parametrize(
    "field", ["context", "question", "reviewed context", "reviewed question"]
)
def test_freeze_never_send_refusal_hides_term(topic_file, recorded, field, capsys):
    if field.startswith("reviewed "):
        model, _ = recorded(GROUP, DATES, APPEALS)
        path = expand_topic(topic_file, model=model, model_id=model.model_id)
    else:
        path = topic_file
    document = yaml.safe_load(path.read_bytes())
    blocked = "ＶＩＯＬＥＴ beacon"
    if field.endswith("context"):
        document["context"] = blocked
    else:
        document["questions"] = [f"What is {blocked}?"]
    path.write_text(yaml.safe_dump(document))
    assert cli.main(["topic", "freeze", "--topic", str(topic_file)]) == 2
    error = capsys.readouterr().err
    assert "never_send term at index 0" in error
    assert "violet beacon" not in error and blocked not in error
    assert not topic_file.with_suffix(".set.json").exists()


@pytest.mark.parametrize(
    "field",
    [
        ("title",),
        ("context",),
        ("jurisdiction",),
        ("keywords", 0),
        ("clusters", 0, "label"),
        ("clusters", 0, "description"),
        ("clusters", 0, "terms", 0),
        ("clusters", 0, "questions", 0, "text"),
        ("questions", 0, "text"),
    ],
)
def test_expand_never_send_refuses_source_before_model_or_audit(
    topic_file, recorded, monkeypatch, capsys, field
):
    document = yaml.safe_load(topic_file.read_bytes())
    value = document
    for key in field[:-1]:
        value = value[key]
    blocked = "ＶＩＯＬＥＴ beacon"
    value[field[-1]] = f"What is {blocked}?"
    topic_file.write_text(yaml.safe_dump(document))
    model, seen = recorded()
    monkeypatch.setattr(cli, "HarnessJudgeTransport", lambda **kwargs: model)

    assert (
        cli.main(
            [
                "topic",
                "expand",
                "--topic",
                str(topic_file),
                "--extractor-model",
                "fake-1",
            ]
        )
        == 2
    )
    error = capsys.readouterr().err
    assert "never_send term at index 0" in error
    assert "violet beacon" not in error and blocked not in error
    assert seen == []
    assert not topic_file.with_suffix(".expansion.json").exists()
    assert not topic_file.with_suffix(".expanded.yaml").exists()


def test_expand_never_send_retries_without_recording_or_forwarding_replies(
    topic_file, recorded
):
    blocked = "ＶＩＯＬＥＴ beacon"
    group_reply = deepcopy(GROUP)
    group_reply["assignments"][1]["description"] = blocked
    proposal_reply = {"questions": [f"What is {blocked} in Example District?"]}
    model, seen = recorded(group_reply, GROUP, proposal_reply, DATES, APPEALS)

    review = expand_topic(topic_file, model=model, model_id=model.model_id)

    assert len(seen) == 5
    assert seen[0] == seen[1]
    assert seen[2] == seen[3]
    assert blocked not in json.dumps(seen, ensure_ascii=False)
    audit = json.loads(topic_file.with_suffix(".expansion.json").read_bytes())
    for step in audit["steps"][:2]:
        assert step["attempts"][0] == {
            "error": "request blocked by never_send term at index 0"
        }
    assert blocked not in json.dumps(audit, ensure_ascii=False)
    # The review retains the source policy, but not the blocked extractor content.
    assert blocked not in review.read_text()


def test_private_review_path_refused_before_model_call(topic_file, recorded):
    worktree = topic_file.parent / "repo"
    (worktree / ".git").mkdir(parents=True)
    model, seen = recorded()
    with pytest.raises(
        TopicError, match="private topic path is inside the git work tree"
    ):
        expand_topic(
            topic_file,
            model=model,
            model_id=model.model_id,
            out=worktree / "review.yaml",
        )
    assert seen == []
    assert not topic_file.with_suffix(".expansion.json").exists()
