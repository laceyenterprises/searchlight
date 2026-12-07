"""PRB-10: the persona bench docs, removal policy, README section and site entries stay accurate and linked."""

import importlib.util
import json
import re
import shlex
from pathlib import Path

import pytest

from sew.cli import build_parser

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("build_site", ROOT / "scripts" / "build_site.py")
site = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(site)

PERSONA_DOCS = ("README.md", "STUDY-KIT.md", "REMOVAL.md")
DOCS = (
    "README.md",
    "reports/README.md",
    "docs/insight-bench/README.md",
    *(f"docs/persona-bench/{name}" for name in PERSONA_DOCS),
)
# Every README picture ships in four variants: phone dark, phone light, dark and light.
VARIANTS = (
    ("(max-width: 600px) and (prefers-color-scheme: dark)", "-tall-dark.svg"),
    ("(max-width: 600px)", "-tall-light.svg"),
    ("(prefers-color-scheme: dark)", "-dark.svg"),
)


def _text(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


def _github_anchors(markdown):
    """The heading anchors GitHub generates for a Markdown file, duplicates numbered."""
    seen, anchors = {}, set()
    in_code = False
    for line in markdown.splitlines():
        if line.startswith("```"):
            in_code = not in_code
            continue
        m = None if in_code else re.match(r"#{1,6}\s+(.*)", line)
        if not m:
            continue
        text = re.sub(r"[`*_]|\[([^\]]*)\]\([^)]*\)", lambda x: x.group(1) or "", m.group(1)).strip()
        base = re.sub(r"[^\w\- ]", "", text.lower()).replace(" ", "-")
        n = seen.get(base, 0)
        seen[base] = n + 1
        anchors.add(base if n == 0 else f"{base}-{n}")
    return anchors


def _links(markdown):
    body = re.sub(r"```.*?```", "", markdown, flags=re.S)
    links = re.findall(r"\]\(([^)\s]+)\)", body)
    links += re.findall(r'(?:src|srcset|href)="([^"]+)"', body)
    return links


@pytest.mark.parametrize("rel", DOCS)
def test_relative_links_and_anchors_resolve(rel):
    base = (ROOT / rel).parent
    for link in _links(_text(rel)):
        if re.match(r"[a-z]+:", link):
            assert link.startswith(("https://", "mailto:")), (rel, link)
            continue
        path, _, anchor = link.partition("#")
        target = (base / path).resolve() if path else ROOT / rel
        assert target.exists(), (rel, link)
        assert ROOT in target.parents or target == ROOT, (rel, link)
        if anchor and target.suffix == ".md":
            assert anchor in _github_anchors(target.read_text(encoding="utf-8")), (rel, link)


@pytest.mark.parametrize("rel", ["README.md", "docs/insight-bench/README.md", "docs/persona-bench/README.md"])
def test_readme_pictures_ship_light_dark_and_phone_variants(rel):
    art = site.readme_art()
    pictures = re.findall(r"<picture>(.*?)</picture>", _text(rel), re.S)
    assert pictures, rel
    for picture in pictures:
        img = re.search(r'<img src="(?:\.\./)*(?:docs/)?readme/([\w-]+)-light\.svg" alt="([^"]+)"', picture)
        assert img and len(img.group(2)) > 40, (rel, picture)
        stem = img.group(1)
        sources = re.findall(r'<source media="([^"]+)" srcset="(?:\.\./)*(?:docs/)?readme/([\w-]+\.svg)">', picture)
        assert sources == [(media, stem + suffix) for media, suffix in VARIANTS], (rel, stem)
        for name in [stem + "-light.svg", *(stem + suffix for _, suffix in VARIANTS)]:
            assert name in art and (ROOT / "docs/readme" / name).read_text(encoding="utf-8") == art[name], name


def test_readme_names_the_bench_the_tool_and_its_keys():
    readme = _text("README.md")
    measures = readme.split("## What Searchlight measures", 1)[1].split("\n## ", 1)[0]
    assert "Persona research bench (PRB, [docs](docs/persona-bench/README.md))" in measures
    assert "[Persona research](#persona-research)" in readme.split("\n## ", 1)[0]
    section = readme.split("\n## Persona research\n", 1)[1].split("\n## ", 1)[0]
    assert "diagram-persona-light.svg" in section
    for doc in PERSONA_DOCS:
        assert f"docs/persona-bench/{doc}" in section or doc == "README.md"
    quickstart = readme.split("\n## Quickstart\n", 1)[1].split("\n## ", 1)[0]
    assert "`SEW_OPENAI_API_KEY`" in quickstart
    # The insight bench no longer claims a curated study list that discovery replaced.
    assert "curated list" not in _text("docs/insight-bench/README.md")
    assert "curated list" not in "".join(_text(f"docs/persona-bench/{doc}") for doc in PERSONA_DOCS)


def _commands(markdown):
    """Every `sew persona ...` command in a document's shell blocks, continuations joined, comments dropped."""
    out = []
    for block in re.findall(r"```sh\n(.*?)```", markdown, re.S):
        for line in block.replace("\\\n", " ").splitlines():
            line = line.split(" #", 1)[0].strip()
            words = shlex.split(line.split(" > ", 1)[0].split(" && ", 1)[0])
            while words and "=" in words[0]:
                words.pop(0)
            if words[:2] == ["sew", "persona"]:
                out.append(words[1:])
    return out


@pytest.mark.parametrize("rel", ["README.md", *(f"docs/persona-bench/{name}" for name in PERSONA_DOCS)])
def test_documented_persona_commands_parse(rel, capsys):
    commands = _commands(_text(rel))
    if rel != "docs/persona-bench/REMOVAL.md":
        assert commands, rel
    parser = build_parser()
    for argv in commands:
        try:
            parser.parse_args(argv)
        except SystemExit:
            pytest.fail(f"{rel}: {' '.join(argv)} does not parse: {capsys.readouterr().err}")


def test_study_kit_shares_one_directory_ledger_and_cap():
    kit = _text("docs/persona-bench/STUDY-KIT.md")
    stages = {words[2] if words[1] == "truth" else words[1]: words for words in _commands(kit)}
    assert {"capture", "run", "grade", "report", "publish", "import", "set"} <= set(stages)
    for stage in ("capture", "run", "grade"):  # the three paid stages state the same approved cap
        assert stages[stage][stages[stage].index("--max-usd") + 1] == "150", stage
    for phrase in ("spend.sqlite3", "## 7. Resume from the same ledger", "--approved-plan", "pending grading"):
        assert phrase in kit, phrase


def test_removal_policy_gives_a_route_and_a_deadline():
    removal = _text("docs/persona-bench/REMOVAL.md")
    assert "https://github.com/laceyenterprises/searchlight/issues/new" in removal
    assert "Report a vulnerability" in removal  # the private route
    assert re.search(r"Within \d+ days", removal)
    for phrase in ("catalogs/persona/optout.txt", "--replace", "SEW_REPORT_PRIVATE_NAMES", "Git history"):
        assert phrase in removal, phrase


def test_persona_docs_use_only_synthetic_handles():
    """Examples come from the synthetic fixture set, never from a real creator."""
    text = "".join(_text(f"docs/persona-bench/{doc}") for doc in PERSONA_DOCS)
    text += _text("README.md").split("\n## Persona research\n", 1)[1].split("\n## ", 1)[0]
    handles = set(re.findall(r"(?<![\w/])@[A-Za-z][\w.-]*", text))
    assert handles <= {"@handle", "@example-voice"}, handles


def test_learn_page_explains_truth_tiers_consensus_and_the_recipe():
    files = site.build()
    learn, method = files["learn.html"], files["methodology.html"]
    for term in ("truth-tier", "leave-one-out-consensus", "recipe"):
        assert f'id="t-{term}"' in learn, term
        assert f'href="learn.html#t-{term}"' in method, term
    assert 'id="flow-persona"' in method


def _study(root, name, schema, dashboard=True):
    directory = root / "reports" / name
    directory.mkdir(parents=True)
    (directory / "summary.json").write_text(json.dumps({"schema": schema}), encoding="utf-8")
    if dashboard:
        (directory / "dashboard.html").write_text("<main></main>", encoding="utf-8")


def test_site_discovers_persona_studies_like_insight_studies(tmp_path):
    _study(tmp_path, "2026-12-01-example-insight", "sew-insight-summary")
    _study(tmp_path, "2026-12-06-example-persona", "sew-persona-summary")
    _study(tmp_path, "2026-12-07-example-persona-draft", "sew-persona-summary", dashboard=False)
    _study(tmp_path, "2026-12-08-example-report", "something-else")
    found = site.published_studies(tmp_path)
    assert [s["name"] for s in found] == ["2026-12-06-example-persona", "2026-12-01-example-insight"]
    assert [s["page"] for s in found] == [f"study-{s['name']}.html" for s in found]


def test_committed_site_and_readme_art_are_current():
    assert site.main(["--check"]) == 0
