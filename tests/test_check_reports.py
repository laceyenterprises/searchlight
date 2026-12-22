"""Compare the literal prefilter with the report scanner's regex."""

import importlib.util
from contextlib import ExitStack
import re
from zipfile import ZipFile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "check_reports", ROOT / "scripts" / "check_reports.py"
)
checks = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checks)

POSIX_PATHS = tuple(
    "/".join(("", directory, "sample"))
    for directory in ("Users", "home", "private", "Volumes")
)
WINDOWS_PATH = "\\".join(("Q:", "Users", "sample"))
WEB_PATH = "/".join(("", "agent-os"))
WEB_URL = "https://{authority}"


def assert_same_verdict(content, label):
    # The regex applies its case-insensitive rules to the original characters.
    expected = any(
        checks._forbidden_match(content, match)
        for match in checks.FORBIDDEN.finditer(content)
    )
    assert checks.has_forbidden(content) == expected, label


def test_has_forbidden_matches_regex_on_shipped_fixtures():
    suffixes = checks.TEXT_SUFFIXES | {".jsonl", ".py", ".sse", ".txt"}
    for path in (ROOT / "tests" / "fixtures").rglob("*"):
        if path.suffix in suffixes and path.is_file():
            assert_same_verdict(path.read_text(encoding="utf-8"), path.name)

    for directory in (ROOT / "reports").iterdir():
        with ExitStack() as stack:
            report = checks.study_files(directory, stack) / "REPORT.md"
            if report.is_file():
                assert_same_verdict(report.read_text(encoding="utf-8"), directory.name)


@pytest.mark.parametrize("context", ["{} after", "before {} after", "before {}"])
@pytest.mark.parametrize(
    "literal",
    [
        "op://{reference}",
        *POSIX_PATHS,
        WINDOWS_PATH,
        *("file://" + path for path in POSIX_PATHS),
        "HQ_ROOT",
        WEB_URL + WEB_PATH,
        "http://{authority}/segment" + WEB_PATH + "/",
        "LRQ-example",
        "lrq_example",
        "LrQ:example",
        "run_id = value",
        "run-id: value",
        "suite-run-id = value",
        ".internal",
        "wsb-example-20261220T1234Z",
        "gap_example_20261220T123456Z",
    ],
)
def test_has_forbidden_matches_regex_at_each_position(literal, context):
    for spelling in (literal, literal.swapcase()):
        content = context.format(spelling)
        assert checks.FORBIDDEN.search(content)
        assert_same_verdict(content, content)


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("é 😀 \u0130 HQ_ROOT", True),
        ("éHQ_ROOT", False),
        ("F\u0131LE://" + POSIX_PATHS[0], True),
        (POSIX_PATHS[2].replace("i", "\u0130"), True),
        (POSIX_PATHS[0].replace("s", "\u017f"), True),
        (WINDOWS_PATH.replace("Q", "\u212a"), True),
        (f".\u0131nternal and {WEB_URL}", True),
        (WEB_URL + WEB_PATH.replace("s", "\u017f"), True),
        (WEB_URL, False),
        (WEB_PATH, False),
        (WEB_URL + "/unrelated" + " elsewhere " + WEB_PATH, False),
        (WEB_URL + WEB_PATH + "-suffix", False),
        (WEB_URL + "/one/two" + WEB_PATH, True),
        *((f"{placeholder}.internal", False) for placeholder in ("company", "example")),
        ("wordHQ_ROOT or HQ_ROOTed", False),
        ("wordHQ_ROOT then HQ_ROOT", True),
        (f"{WEB_URL} followed by {WEB_URL}{WEB_PATH}", True),
    ],
)
def test_has_forbidden_matches_regex_on_boundaries_and_case_folds(content, expected):
    assert bool(checks.FORBIDDEN.search(content)) is expected
    assert_same_verdict(content, content)


def test_public_url_exception_is_exact_and_other_matches_still_count():
    public = (
        "https://github.com/microsoft/agent-governance-toolkit/blob/main/"
        "agent-governance-python/agent-os/README.md"
    )
    assert not checks.has_forbidden(public + "#public-section")
    for blocked in (public + ".other", public + "/other", public + " HQ_ROOT"):
        assert checks.has_forbidden(blocked)
        assert_same_verdict(blocked, blocked)


@pytest.mark.parametrize("archived", [False, True])
def test_same_file_anchors(tmp_path, archived):
    directory = tmp_path / "reports" / "study"
    directory.mkdir(parents=True)
    text = "## Valid anchor\n[ok](#valid-anchor) [broken](#missing)\n"
    label = Path("reports/study/REPORT.md")
    if archived:
        with ZipFile(directory / "study.zip", "w") as archive:
            archive.writestr("REPORT.md", text)
        errors = checks.check_archives(tmp_path, directory, ("study",), (), ())
    else:
        path = tmp_path / label
        path.write_text(text)
        errors = checks.check_text([(path, label)], Path("reports"), ("study",), (), ())
    assert errors == [f"{label}: broken anchor #missing"]


def test_archives_reject_shadowed_members_and_corruption(tmp_path):
    directory = tmp_path / "reports" / "study"
    directory.mkdir(parents=True)
    with ZipFile(directory / "study.zip", "w") as archive:
        archive.writestr("report.md", "HQ_ROOT")
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr("report.md", "plain")
    with ZipFile(directory / "evidence-01.zip", "w") as archive:
        archive.writestr("report.md", "fixture private name")
    (directory / "evidence-02.zip").write_bytes(b"bad zip")
    errors = checks.check_archives(
        tmp_path, directory, ("study",), (), ("fixture private name",)
    )
    assert sum("duplicate archive member" in error for error in errors) == 2
    assert sum("internal identifier" in error for error in errors) == 2
    assert any(
        "evidence-02.zip: unreadable archive (BadZipFile)" in error for error in errors
    )


def test_prefilter_preserves_kelvin_sign_for_literal_k(monkeypatch):
    monkeypatch.setattr(checks, "FORBIDDEN", re.compile("key", re.I))
    monkeypatch.setattr(checks, "_FORBIDDEN_PREFIXES", ((b"key", 0),))
    assert_same_verdict("before Key after", "case insensitive k")
