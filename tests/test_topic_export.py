"""Offline CLI tests for exporting and merging verified topic briefs."""

import json
import re
from stat import S_IMODE

import pytest
import yaml

from sew import cli
from sew.insight.run import write_json
from sew.topic.artifacts import sha256
from sew.topic.brief import LIMITS

BASE = "https://example.org/gardens"
RULE = "https://rules.example.gov/gardens"
EXTRA = "https://notes.example/gardens"
INDEX = "garden-research.md"
CLUSTER = "garden-research.notices.md"
UNGROUPED = "garden-research._ungrouped.md"
BEGIN = "<!-- sew:kb begin -->"
END = "<!-- sew:kb end -->"


def _run(state, day=8, *, visibility="public", refreshed=False):
    run_id = f"garden-research-202612{day:02}"
    path = state / "topic/runs" / run_id
    sources = {
        url: {
            "domain": url.split("/")[2],
            "capture_status": "captured",
            "capture_date": date,
            "tier": tier,
        }
        for url, date, tier in (
            (BASE, "2026-12-06", "other"),
            (RULE, "2026-12-07", "official"),
            (EXTRA, "2026-12-08", "preferred"),
        )
        if url != EXTRA or refreshed
    }
    answered = {
        "id": "notices-01",
        "question": "Which notices apply?",
        "cluster": "notices",
        "generated": False,
        "strength": "settled" if refreshed else "contested",
        "answer": [
            "Gardens file notices. [c:rule] [c:base]",
            "Use the posted schedule [c:rule].",
        ],
        "gaps": ["When does filing open?"],
        "for_an_expert": ["Which schedule applies here?"],
        "unanswered_reason": None,
        "attempts": [],
        "citations": {"base": [BASE], "rule": [RULE]},
        "sources": list(sources),
        "conflicts": [],
    }
    if refreshed:
        answered["citations"]["rule"].append(EXTRA)
        answered["answer"][1] = "Use the current schedule. [c:rule]"
    else:
        answered["conflicts"] = [
            {
                "a": "base",
                "b": "rule",
                "label": "conflict",
                "reason": "Different schedules.",
            }
        ]
    unanswered = {
        **answered,
        "id": "visitors-01",
        "question": "How do gardens count visitors?",
        "cluster": None,
        "strength": "unanswered",
        "unanswered_reason": "No verified claims about visitor counts.",
        "answer": [],
        "gaps": ["How do gardens count visitors?"],
        "for_an_expert": [],
        "citations": {},
        "sources": [],
        "conflicts": [],
    }
    brief = {
        "schema": "sew-topic-brief",
        "version": 1,
        "topic_id": "garden-research",
        "title": "Garden research",
        "run_id": run_id,
        "run_date": f"2026-12-{day:02}",
        "visibility": visibility,
        "extractor_model": "fixture-extractor",
        "judge_model": "fixture-judge",
        "arms_count": 2,
        "freshness_days": 180,
        "model_calls": 4,
        "limits": LIMITS,
        "questions": [answered, unanswered],
        "clusters": [{"id": "notices", "answer": [], "judgments": [], "reason": None}],
        "sources": sources,
    }
    write_json(path / "brief/brief.json", brief)
    write_json(path / "grading/completion.json", {"incomplete_questions": []})
    write_json(
        path / "grading/sources.json",
        {
            "sources": {
                url: {**source, "arms": ["fixture-arm"]}
                for url, source in sources.items()
            }
        },
    )
    return path


def _export(run, out, *flags):
    return cli.main(
        [
            "topic",
            "export",
            "--run",
            str(run),
            "--format",
            "kb",
            "--out",
            str(out),
            *flags,
        ]
    )


def _frontmatter(path):
    return yaml.safe_load(path.read_text().split("---", 2)[1])


def _snapshot(directory):
    return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in directory.iterdir()}


def test_default_pages_and_per_sentence_provenance(tmp_path, monkeypatch):
    monkeypatch.delenv("SEW_HARNESS_LIVE", raising=False)
    state, out = tmp_path / "state", tmp_path / "out"
    run = _run(state)
    assert _export(run.name, out, "--state-root", str(state)) == 0
    assert sorted(p.name for p in out.iterdir()) == sorted([INDEX, CLUSTER, UNGROUPED])
    assert _frontmatter(out / INDEX) == {
        "title": "Garden research",
        "topic_id": "garden-research",
        "cluster_id": None,
        "last_updated": "2026-12-08",
        "provenance": "2 verified sources across 2 domains",
        "stale_after": "180d",
        "visibility": "public",
        "tags": ["research"],
    }
    assert _frontmatter(out / CLUSTER)["cluster_id"] == "notices"
    index = (out / INDEX).read_text()
    for value in (
        run.name,
        "2026-12-08",
        "contested 1, unanswered 1",
        "2 arms",
        "fixture-extractor",
        "fixture-judge",
        "Every sentence cites a claim verified on its page.",
        LIMITS,
        f"[notices]({CLUSTER})",
        f"[Ungrouped]({UNGROUPED})",
    ):
        assert value in index
    cluster = (out / CLUSTER).read_text()
    lines = cluster.splitlines()
    assert (
        "Gardens file notices. [extracted — example.org, 2026-12-06] [extracted — rules.example.gov, 2026-12-07]"
        in lines
    )
    assert (
        "Use the posted schedule. [extracted — rules.example.gov, 2026-12-07]" in lines
    )
    for value in (
        "### Which notices apply?",
        "**Strength** contested",
        "**Gaps**",
        "When does filing open?",
        "**For an expert**",
        "**Conflicts**",
        "Different schedules.",
        "| example.org | other | 2026-12-06 |",
        "| rules.example.gov | official | 2026-12-07 |",
        BASE,
        RULE,
    ):
        assert value in cluster
    assert "[c:" not in cluster
    assert "No verified claims about visitor counts." in (out / UNGROUPED).read_text()
    record = json.loads(re.search(r"<!-- sew:kb export (.+) -->", cluster)[1])
    assert record["run_id"] == run.name
    assert record["brief_digest"] == sha256((run / "brief/brief.json").read_bytes())
    assert record["schema_digest"].startswith("sha256:")
    assert record["exporter_version"] == 2


def test_custom_schema_and_adopt_existing_page(tmp_path):
    run = _run(tmp_path)
    out, schema = tmp_path / "out", tmp_path / "layout.json"
    out.mkdir()
    (out / CLUSTER).write_bytes(
        b"---\r\neditor_note: local\r\n---\r\n\r\n## Notes\r\nKeep this.\r\n"
    )
    write_json(
        schema,
        {
            "frontmatter": {
                "link_title": {"source": "title"},
                "date": {"source": "run_date"},
                "window": {"source": "freshness_days"},
                "access": {
                    "source": "visibility",
                    "map": {"public": "full", "private": "restricted"},
                },
                "category": {"value": {"kind": "brief", "verified": True}},
            },
            "provenance_template": "[{tier} on {domain} at {captured_on}]",
            "hand_added_marker": "editor note",
            "tags": ["gardening", "reference"],
        },
    )
    assert _export(run, out, "--schema", str(schema), "--merge") == 0
    assert _frontmatter(out / CLUSTER) == {
        "link_title": "Garden research — notices",
        "date": "2026-12-08",
        "window": "180d",
        "access": "full",
        "category": {"kind": "brief", "verified": True},
        "tags": ["gardening", "reference"],
        "editor_note": "local",
    }
    data = (out / CLUSTER).read_bytes()
    assert b"[official on rules.example.gov at 2026-12-07]" in data
    assert b"editor_note: local\r\n" in data and data.endswith(
        b"## Notes\r\nKeep this.\r\n"
    )
    assert b"Previous run is unavailable." in data


def test_deterministic_and_repeat_merge_leaves_bytes_and_mtime(tmp_path):
    run = _run(tmp_path)
    first, second = tmp_path / "first", tmp_path / "second"
    assert _export(run, first) == _export(run, second) == 0
    assert {k: v[0] for k, v in _snapshot(first).items()} == {
        k: v[0] for k, v in _snapshot(second).items()
    }
    before = _snapshot(first)
    assert _export(run, first, "--merge") == 0
    assert _snapshot(first) == before


def test_older_brief_with_no_arm_count_or_freshness(tmp_path):
    run, out = _run(tmp_path), tmp_path / "out"
    path = run / "brief/brief.json"
    brief = json.loads(path.read_bytes())
    del brief["arms_count"], brief["freshness_days"]
    write_json(path, brief)
    assert _export(run, out) == 0
    assert "1 arm recorded in the source inventory" in (out / INDEX).read_text()
    assert _frontmatter(out / INDEX)["stale_after"] is None


def test_merge_replaces_managed_text_preserves_manual_and_reports_diff(tmp_path):
    before, after = _run(tmp_path), _run(tmp_path, 15, refreshed=True)
    out = tmp_path / "out"
    assert _export(before, out) == 0
    page = out / CLUSTER
    hand_added = (
        "## Notes (hand-added)\n\n### Detail\nKeep this section.\n\n"
        "```markdown\n## Example heading\n```\nKeep this as well.\n"
    )
    old = (
        page.read_text()
        .replace(BEGIN, f"Before region.\n\n{BEGIN}")
        .replace(END, f"{hand_added}\n{END}\n\nOutside the generated text.")
        .replace("# sew:kb end\n", "# sew:kb end\nlocal_key: 'keep'\n")
    )
    page.write_text(old.replace("Use the posted schedule.", "Old generated text."))

    assert _export(after, out, "--merge") == 0
    merged = page.read_text()
    assert "Before region.\n\n" + BEGIN in merged
    assert hand_added in merged.split(END)[1] and merged.count(hand_added) == 1
    assert "Outside the generated text." in merged
    assert "local_key: 'keep'" in merged
    assert "Old generated text." not in merged
    assert "Use the current schedule." in merged
    assert _frontmatter(page)["last_updated"] == "2026-12-15"
    assert "## Changed since the last export" in merged
    assert (
        f"strength contested → settled · new sources {EXTRA} · lost sources none · answer changed"
        in merged
    )
    assert "## Sources" in merged.split("## Changed since the last export")[1]
    snapshot = _snapshot(out)
    assert _export(after, out, "--merge") == 0
    assert _snapshot(out) == snapshot


@pytest.mark.parametrize("legacy", [False, True])
def test_merge_keeps_notes_between_generated_questions(tmp_path, legacy):
    before, after = _run(tmp_path), _run(tmp_path, 15, refreshed=True)
    out = tmp_path / "out"
    schema = tmp_path / "schema.json"
    write_json(
        schema,
        {
            "frontmatter": {
                "visibility": {
                    "source": "visibility",
                    "map": {"public": "public", "private": "private"},
                }
            },
            "hand_added_marker": "source",
        },
    )
    for run in (before, after):
        brief = run / "brief/brief.json"
        doc = json.loads(brief.read_bytes())
        doc["questions"][0]["answer"][0] = "~~~ Gardens file notices. [c:rule]"
        doc["questions"][1]["cluster"] = "notices"
        doc["questions"][1]["unanswered_reason"] = "~~~ No verified counts."
        write_json(brief, doc)
    assert _export(before, out, "--schema", str(schema)) == 0
    page = out / CLUSTER
    old = page.read_text()
    assert r"\~~~ Gardens file notices." in old
    assert r"\~~~ No verified counts." in old
    if legacy:
        old = old.replace('"exporter_version": 2', '"exporter_version": 1')
        old = old.replace("<!-- sew:kb question -->\n", "")
    notes = "## Source notes\n\n### Local detail\n\n**Strength** quoted from an old export.\nKeep this."
    page.write_text(old.replace("### How do gardens", f"{notes}\n\n### How do gardens"))

    assert _export(after, out, "--schema", str(schema), "--merge") == 0
    generated, manual = page.read_text().split(END)
    assert manual.strip() == notes
    assert "### How do gardens count visitors?" in generated
    assert "## Sources" in generated


@pytest.mark.parametrize("linked", [False, True])
def test_invalid_run_directory_reports_actionable_error(tmp_path, capsys, linked):
    run = tmp_path / "missing"
    if linked:
        run.symlink_to(_run(tmp_path), target_is_directory=True)
    out = tmp_path / "out"
    assert _export(run, out) == 2
    message = (
        "refuses a symbolic link as the run directory"
        if linked
        else "Run sew topic brief"
    )
    assert message in capsys.readouterr().err
    assert not out.exists()


def test_merge_keeps_manual_heading_after_inline_backticks(tmp_path):
    before, after = _run(tmp_path), _run(tmp_path, 15, refreshed=True)
    out = tmp_path / "out"
    schema = tmp_path / "schema.json"
    write_json(
        schema,
        {
            "frontmatter": {
                "visibility": {
                    "source": "visibility",
                    "map": {"public": "public", "private": "private"},
                }
            },
            "hand_added_marker": "#",
        },
    )
    assert _export(before, out, "--schema", str(schema)) == 0
    page = out / CLUSTER
    page.write_text(
        page.read_text().replace(
            "## Sources", "```inline code```\n\n## Notes #\nKeep this.\n\n## Sources"
        )
    )

    assert _export(after, out, "--schema", str(schema), "--merge") == 0
    _, manual = page.read_text().split(END)
    assert manual.strip() == "## Notes #\nKeep this."


def test_private_export_tightens_existing_directory_on_write_and_noop(tmp_path):
    tmp_path = tmp_path.resolve()
    run, out = _run(tmp_path, visibility="private"), tmp_path / "out"
    out.mkdir()
    out.chmod(0o755)
    assert _export(run, out) == 0
    assert S_IMODE(out.stat().st_mode) == 0o700

    snapshot = _snapshot(out)
    out.chmod(0o755)
    assert _export(run, out, "--merge") == 0
    assert S_IMODE(out.stat().st_mode) == 0o700
    assert _snapshot(out) == snapshot


def test_unavailable_prior_run_is_explained(tmp_path):
    before, after = _run(tmp_path), _run(tmp_path, 15, refreshed=True)
    out = tmp_path / "out"
    assert _export(before, out) == 0
    (before / "brief/brief.json").unlink()
    assert _export(after, out, "--merge") == 0
    assert "Previous run is unavailable." in (out / CLUSTER).read_text()


def test_private_destination_work_tree_permissions_and_symlinks(tmp_path, capsys):
    tmp_path = tmp_path.resolve()
    run = _run(tmp_path, visibility="private")
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    assert _export(run, checkout / "kb") == 2
    assert "inside the git work tree" in capsys.readouterr().err
    assert not (checkout / "kb").exists()
    out = tmp_path / "private-kb"
    schema = tmp_path / "schema.json"
    write_json(
        schema,
        {
            "frontmatter": {
                "access": {
                    "source": "visibility",
                    "map": {"private": "restricted", "public": "full"},
                },
            }
        },
    )
    assert _export(run, out, "--schema", str(schema)) == 0
    assert S_IMODE(out.stat().st_mode) == 0o700
    assert all(S_IMODE(path.stat().st_mode) == 0o600 for path in out.iterdir())
    assert _frontmatter(out / CLUSTER)["access"] == "restricted"

    alias = tmp_path / "alias"
    alias.symlink_to(out, target_is_directory=True)
    assert _export(run, alias / "nested", "--merge") == 2
    assert "symbolic link" in capsys.readouterr().err
    target = tmp_path / "unrelated.md"
    target.write_text("Unrelated contents.")
    (out / CLUSTER).unlink()
    (out / CLUSTER).symlink_to(target)
    assert _export(run, out, "--merge") == 2
    assert "must be a regular file" in capsys.readouterr().err
    assert target.read_text() == "Unrelated contents."


def test_invalid_schema_reports_all_problems(tmp_path, capsys):
    run = _run(tmp_path)
    schema = tmp_path / "invalid.json"
    write_json(
        schema,
        {
            "frontmatter": {
                "visibility": {"source": "visibility", "map": {"public": False}},
                "wrong": {"source": "run_id"},
                "literal": {"source": "title", "value": "duplicate"},
            },
            "hand_added_marker": "",
            "provenance_template": "[{bad}]",
            "tags": ["research", 42],
            "extra": True,
        },
    )
    out = tmp_path / "out"
    assert _export(run, out, "--schema", str(schema)) == 2
    err = capsys.readouterr().err
    for problem in (
        "missing private",
        "map.public",
        "frontmatter.wrong.source",
        "exactly one of source or value",
        "hand_added_marker",
        "provenance_template",
        "tags[1]",
        "unexpected extra",
    ):
        assert problem in err
    assert not out.exists()


@pytest.mark.parametrize(
    "failure",
    [
        "missing brief",
        "invalid brief",
        "unknown question field",
        "unresolved citation",
        "multiple sentences",
        "incomplete grade",
    ],
)
def test_refuses_unverified_inputs(tmp_path, capsys, failure):
    run, out = _run(tmp_path), tmp_path / "out"
    brief = run / "brief/brief.json"
    if failure == "missing brief":
        brief.unlink()
        message = "cannot read topic brief"
    elif failure == "invalid brief":
        write_json(brief, {})
        message = "invalid topic brief"
    elif failure == "unknown question field":
        doc = json.loads(brief.read_bytes())
        doc["questions"][0]["review_hint"] = "Check the date."
        write_json(brief, doc)
        message = "invalid topic brief"
    elif failure in {"unresolved citation", "multiple sentences"}:
        doc = json.loads(brief.read_bytes())
        sentence, message = (
            ("Gardens file notices. [c:unknown]", "unresolved citations")
            if failure == "unresolved citation"
            else ("Gardens open. Gardens file notices. [c:base]", "one cited sentence")
        )
        doc["questions"][0]["answer"][0] = sentence
        write_json(brief, doc)
    else:
        write_json(
            run / "grading/completion.json", {"incomplete_questions": ["notices-01"]}
        )
        message = "topic grading is incomplete for notices-01"
    assert _export(run, out) == 2
    assert message in capsys.readouterr().err
    assert not out.exists()
