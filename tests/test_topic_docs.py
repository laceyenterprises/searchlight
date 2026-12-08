"""TRP-07: the topic research docs, README entry and public example match the real `sew topic` CLI."""

import dataclasses
import json
import re
import shlex
import shutil
from pathlib import Path

import pytest

from sew import cli
from sew.topic.brief import LIMITS
from sew.topic.catalog import Cluster, Question, Sources, Topic, TopicDefaults, load_topic

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "topic" / "gpai-obligations.yaml"
DOC = "docs/topic-research/README.md"


def _text(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


def _readme_section():
    return _text("README.md").split("\n## Topic research\n", 1)[1].split("\n## ", 1)[0]


def _sources():
    """Each document that shows `sew topic` commands, with the text to scan."""
    return {DOC: _text(DOC), "README.md#topic-research": _readme_section()}


def _commands(markdown):
    """Every `sew topic ...` command in the shell blocks, continuations joined, comments and env prefixes dropped."""
    out = []
    for block in re.findall(r"```sh\n(.*?)```", markdown, re.S):
        for line in block.replace("\\\n", " ").splitlines():
            line = line.split(" #", 1)[0].split(" && ", 1)[-1].strip()
            words = shlex.split(line)
            while words and "=" in words[0]:
                words.pop(0)
            if words[:2] == ["sew", "topic"]:
                out.append(words[1:])
    return out


def _help(capsys, *argv):
    parser = cli.build_parser()
    with pytest.raises(SystemExit) as exit_info:
        parser.parse_args([*argv, "--help"])
    assert exit_info.value.code == 0
    return capsys.readouterr().out


def test_example_validates_with_the_cli(capsys):
    assert cli.main(["topic", "validate", "--topic", str(EXAMPLE)]) == 0
    assert capsys.readouterr().out.strip() == "Topic file is valid"


def test_example_is_the_public_spec_example():
    topic = load_topic(EXAMPLE)
    # Public, so it may live in the repository; a private topic here would be refused.
    assert topic.visibility == "public"
    assert topic.topic == "gpai-obligations-2026-12"
    assert topic.never_send == ()
    assert [c.id for c in topic.clusters] == ["duties", "dates"]
    assert topic.max_usd == 10
    defaults = json.loads(_text("config/topic/defaults.json"))["arms"]
    assert sorted(topic.arms) == sorted(defaults)
    # The docs show the example verbatim, minus its leading comments.
    body = EXAMPLE.read_text(encoding="utf-8").split("\ntopic: ", 1)[1]
    assert f"```yaml\ntopic: {body}```" in _text(DOC)


def test_example_freezes_and_dry_runs_without_calls(tmp_path, capsys):
    topic = tmp_path / EXAMPLE.name
    shutil.copy(EXAMPLE, topic)
    assert cli.main(["topic", "freeze", "--topic", str(topic)]) == 0
    capsys.readouterr()
    state = tmp_path / "state"
    argv = ["topic", "run", "--topic", str(topic), "--extractor-model", "MODEL_ID"]
    assert cli.main([*argv, "--state-root", str(state), "--dry-run"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["execution"] == "No calls made. Nothing written."
    assert plan["topic"]["visibility"] == "public"
    assert plan["max_usd"] == 10
    assert plan["fits_cap"] is True
    assert plan["outbound_guard"]["final_request_block_count"] == "checked at run time"
    assert sorted(plan["arms"]) == sorted(load_topic(EXAMPLE).arms)
    assert plan["run_id"].startswith("gpai-obligations-2026-12-")
    assert not state.exists()


@pytest.mark.parametrize("name", sorted(_sources()))
def test_documented_commands_parse_and_match_the_help(name, capsys):
    commands = _commands(_sources()[name])
    assert commands, name
    parser = cli.build_parser()
    for argv in commands:
        try:
            parser.parse_args(argv)
        except SystemExit:
            pytest.fail(f"{name}: sew {' '.join(argv)} does not parse: {capsys.readouterr().err}")
        # Every flag the docs use is one the subcommand's --help lists.
        options = set(re.findall(r"(?<![\w-])--[a-z][a-z-]*", _help(capsys, *argv[:2])))
        flags = {word.split("=", 1)[0] for word in argv[2:] if word.startswith("--")}
        assert flags <= options, (name, argv[1], flags - options)


def test_docs_cover_every_subcommand_in_the_help(capsys):
    usage = _help(capsys, "topic")
    subcommands = re.search(r"\{([a-z,]+)\}", usage).group(1).split(",")
    assert {"init", "validate", "expand", "freeze", "run", "grade", "brief", "refresh", "diff"} <= set(subcommands)
    doc = _text(DOC)
    for sub in subcommands:
        assert f"sew topic {sub} " in doc, sub
    # Each step's flags appear in the docs under the names the help gives them.
    for sub, flags in {
        "run": ("--dry-run", "--clusters", "--questions", "--max-usd", "--max-model-calls",
                "--expect-topic-digest", "--expect-set-digest", "--run"),
        "freeze": ("--reviewed",),
        "expand": ("--out",),
        "refresh": ("--all", "--dry-run"),
        "brief": ("--out",),
    }.items():
        options = _help(capsys, "topic", sub)
        for flag in flags:
            assert flag in options and f"`{flag}" in doc, (sub, flag)


def _documented_fields(doc):
    fields_section = doc.split("## The topic file\n", 1)[1].split("\n## ", 1)[0]
    return set(re.findall(r"^\| `([a-z_.\[\]]+)` \|", fields_section, re.M))


def test_docs_describe_every_topic_field():
    documented = _documented_fields(_text(DOC))
    fields = {f.name for f in dataclasses.fields(Topic)} - {"defaults", "sources"}
    fields |= {f"defaults.{f.name}" for f in dataclasses.fields(TopicDefaults)}
    fields |= {f"sources.{f.name}" for f in dataclasses.fields(Sources)}
    fields |= {f"clusters[].{f.name}" for f in dataclasses.fields(Cluster)}
    fields |= {f.name for f in dataclasses.fields(Question)} | {"text"}
    assert fields == documented


def test_strength_labels_match_the_brief_schema_and_its_order():
    def find(node):
        if isinstance(node, dict):
            if isinstance(node.get("strength"), dict) and "enum" in node["strength"]:
                return node["strength"]["enum"]
            node = list(node.values())
        for child in node if isinstance(node, list) else ():
            if (found := find(child)) is not None:
                return found
        return None

    labels = find(json.loads(_text("config/topic/brief.schema.json")))
    table = _text(DOC).split("## Strength labels", 1)[1].split("\n## ", 1)[0]
    rows = re.findall(r"^\| `([a-z]+)` \|", table, re.M)
    # The rules are checked in this order; the first match wins.
    assert rows == ["unanswered", "contested", "settled", "supported", "thin"]
    assert set(rows) == set(labels)


def test_docs_state_the_limits_and_private_guarantees():
    doc = _text(DOC)
    assert LIMITS in doc
    for phrase in ("Never published.", "Never inside a git work tree.", "never reaches a service",
                   "`blocked_term`", "sew insight publish", "$25", "model-calls.json"):
        assert phrase in doc, phrase
    section = _readme_section()
    assert "docs/topic-research/README.md" in section and "Not advice." in section


def _links(markdown):
    body = re.sub(r"```.*?```", "", markdown, flags=re.S)
    return re.findall(r"\]\(([^)\s]+)\)", body)


def _anchors(markdown):
    body = re.sub(r"```.*?```", "", markdown, flags=re.S)
    return {
        re.sub(r"[^\w\- ]", "", re.sub(r"[`*_]", "", heading).strip().lower()).replace(" ", "-")
        for heading in re.findall(r"^#{1,6}\s+(.*)$", body, re.M)
    }


@pytest.mark.parametrize("rel", [DOC, "README.md", "docs/insight-bench/README.md"])
def test_topic_links_resolve(rel):
    base = (ROOT / rel).parent
    for link in _links(_text(rel)):
        if re.match(r"[a-z]+:", link):
            continue
        path, _, anchor = link.partition("#")
        target = (base / path).resolve() if path else ROOT / rel
        assert target.exists(), (rel, link)
        if anchor and target.suffix == ".md":
            assert anchor in _anchors(target.read_text(encoding="utf-8")), (rel, link)


def test_insight_docs_gain_only_one_cross_link():
    assert _text("docs/insight-bench/README.md").count("topic-research/README.md") == 1
    assert "[Topic research](#topic-research)" in _text("README.md").split("\n## ", 1)[0]
