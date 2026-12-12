"""Offline checks for the frozen practice-research question set."""

import json
import re
import socket
from collections import Counter
from datetime import date

import pytest

from conftest import MODULE_ROOT
from sew.cli import main
from sew.insight.catalog import load_profiles, load_set
from sew.providers import PROVIDER_CREDENTIALS, CredentialResolver


SET_ID = "practice-research-2026-12"
FRESHNESS_BY_AREA = {"A": 365, "B": 730, "C": 730, "D": 365, "E": 365}

# Catches common two-part names, initials with a surname and honorifics.
NAME_SHAPE = re.compile(
    r"\b(?:[A-Z][a-z]+ |[A-Z]\. |(?:Dr|Mr|Ms|Mrs|Prof)\. )[A-Z][a-z]+\b"
)


def test_practice_set_question_fields():
    catalog = load_set(SET_ID)
    assert catalog.set_id == SET_ID
    for field in ("title", "purpose", "context_for_judges"):
        assert isinstance(catalog.raw[field], str) and catalog.raw[field].strip()
    frozen_on = catalog.raw["frozen_on"]
    assert date.fromisoformat(frozen_on).isoformat() == frozen_on
    assert [question["id"] for question in catalog.questions] == [
        f"Q{number:02d}" for number in range(1, 25)
    ]

    areas = Counter(question["area"] for question in catalog.questions)
    assert areas.keys() == FRESHNESS_BY_AREA.keys()
    assert all(4 <= count <= 6 for count in areas.values())
    for question in catalog.questions:
        text = question["text"]
        assert text.endswith("?") and text.count("?") == 1
        assert not NAME_SHAPE.search(text), question["id"]
        expected_days = (
            1460 if question["id"] == "Q04" else FRESHNESS_BY_AREA[question["area"]]
        )
        assert question["freshness_days"] == expected_days


@pytest.mark.parametrize("selection", [[], ["Q01"]], ids=["full", "smoke"])
def test_practice_set_dry_run(selection, tmp_path, capsys, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("dry run attempted networking or credential resolution")

    for key, ref in PROVIDER_CREDENTIALS.values():
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(ref, raising=False)
    monkeypatch.delenv("SEW_HARNESS_LIVE", raising=False)
    monkeypatch.setenv("SEW_ENV_FILE", str(tmp_path / "missing.env"))
    monkeypatch.setattr(socket.socket, "connect", unexpected)
    monkeypatch.setattr(socket, "getaddrinfo", unexpected)
    monkeypatch.setattr(CredentialResolver, "resolve", unexpected)

    command = [
        "insight",
        "run",
        "--set",
        SET_ID,
        "--state-root",
        str(tmp_path),
        "--dry-run",
    ]
    if selection:
        command += ["--questions", ",".join(selection)]
    assert main(command) == 0
    plan = json.loads(capsys.readouterr().out)
    questions = selection or [question["id"] for question in load_set(SET_ID).questions]
    arms = {arm for arm, profile in load_profiles().items() if profile.runnable}
    assert arms and plan["questions"] == questions
    assert plan["cells_planned"] == len(questions) * len(arms)
    assert {(cell["question_id"], cell["arm_id"]) for cell in plan["cells"]} == {
        (qid, arm) for qid in questions for arm in arms
    }
    assert not list(tmp_path.iterdir())


def test_practice_set_study_kit_links():
    kit = MODULE_ROOT / "docs" / "insight-bench" / "STUDY-KIT.md"
    targets = re.findall(r"\]\(([^)\s]+)\)", kit.read_text(encoding="utf-8"))
    assert f"../../catalogs/insight/{SET_ID}.json" in targets
    for target in targets:
        path = target.split("#", 1)[0]
        if path and "://" not in path:
            assert (kit.parent / path).is_file(), target
