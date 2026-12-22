"""Publication gates must reject damaged reports, without access to private evidence."""

from contextlib import ExitStack, contextmanager
import importlib.util
import json
from pathlib import Path
import shutil
from zipfile import ZipFile

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "check_reports", ROOT / "scripts/check_reports.py"
)
reports = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reports)
# Reports are discovered in date order; tests that need one kind name it.
WSB, GAP = "2026-09-29-web-search-bakeoff", "2026-10-03-search-gap-bench"


def test_published_reports_pass():
    assert reports.check() == []


@pytest.mark.parametrize(
    ("sample", "expected"),
    [
        ("op://example/key", True),
        ("/Users/example/work", True),
        ("/home/example/work", True),
        ("/private/example/work", True),
        ("/Volumes/example/work", True),
        (r"C:\Users\example\work", True),
        (r"K:\Users\example\work", True),
        pytest.param(
            "file://example.com/" + "x" * 16384 + "/Users/example/work",
            True,
            id="long-file-url",
        ),
        ("file:///home/example/work", True),
        ("file:///private/example/work", True),
        ("file:///Volumes/example/work", True),
        ("hQ_rOoT", True),
        pytest.param(
            "https://example.com/" + "x" * 16384 + "/agent-os",
            True,
            id="long-web-url",
        ),
        ("HTTP://EXAMPLE.COM/AGENT-OS/EXAMPLE", True),
        ("httpſ://example.com/agent-oſ", True),
        (
            "https://github.com/microsoft/agent-governance-toolkit/blob/main/"
            "agent-governance-python/agent-os/README.md",
            False,
        ),
        ("https://git.example.com/example-org/agent-os/blob/main/x.md", True),
        ("https://git.example.com/agent-os/x", True),
        ("https://api.github.com/repos/fixture-owner/agent-os/pulls/1", True),
        ("https://github.com/fixture-owner/hq/tree/main/agent-os/README.md", True),
        ("https://gitlab.com/group/sub/agent-os", True),
        pytest.param(
            "https://example.com/repo/" + "x" * 16384 + "/agent-os/x",
            True,
            id="long-nested-web-url",
        ),
        ("LRQ-example", True),
        ("lrq_example", True),
        ("lrq:example", True),
        pytest.param("run_id" + " " * 16384 + "=example", True, id="long-run-id"),
        ("run-id:example", True),
        ("suite-run-id:example", True),
        ("worker.internal", True),
        ("worker.altcompany.internal", True),
        ("wsb-example-20000101T0000Z", True),
        ("gap_example-20000101T000000Z", True),
        ("fİle:///Uſerſ/example/work", True),
        ("rUn_ıd=example", True),
        ("worker.ınternal", True),
        ("artifacts.company.internal", False),
        ("artifacts.example.internal", False),
        ("ARTIFACTS.EXAMPLE.İNTERNAL", False),
        ("x/Users/example/work", False),
        ("//Users/example/work", False),
        (":/Users/example/work", False),
        ("gaps otherwsb", False),
        ("otherwsb-example-20000101T0000Z", False),
        ("other_run_id=example hq_rooted", False),
        ("https://example.com/agent-oss", False),
        ('https://example.com/" /agent-os', False),
        ('file://example.com/" x/Users/example/work', False),
    ],
)
def test_fast_privacy_scan_agrees_with_full_regex(sample, expected):
    filler = "İ ß 😀 ordinary text " * 2048
    content = f"{filler}{sample} {filler}"
    assert any(
        reports._forbidden_match(content, match)
        for match in reports.FORBIDDEN.finditer(content)
    ) == expected
    assert reports.has_forbidden(content) == expected


@pytest.fixture(scope="session")
def publication(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("publication")
    shutil.copytree(ROOT / "reports", tmp_path / "reports")
    for name in ("gap", "production"):
        destination = tmp_path / "catalogs" / name
        destination.mkdir(parents=True)
        shutil.copy(ROOT / "catalogs" / name / "tasks.yaml", destination)
    # The only cross-report Markdown links target these documents/catalogs.
    for name in ("README.md", "WORKBENCH.md", "RUNBOOK-gap.md"):
        shutil.copy(ROOT / name, tmp_path)
    shutil.copytree(
        ROOT / "docs" / "persona-bench", tmp_path / "docs" / "persona-bench"
    )
    return tmp_path


@contextmanager
def publication_edits(publication, tmp_path):
    """Copy only the files a test edits, then restore the session template."""
    publication = publication.resolve()
    saved = set()
    with ExitStack() as cleanup:

        def edit(target):
            target = target.resolve()
            if target in saved:
                return target
            backup = tmp_path / target.relative_to(publication)
            if target.is_file():
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, backup)
                cleanup.callback(shutil.copy2, backup, target)
            elif target.exists():
                raise ValueError(f"copy individual files when editing {target.name}")
            else:

                def remove_added():
                    if target.is_dir():
                        shutil.rmtree(target)
                    else:
                        target.unlink(missing_ok=True)

                cleanup.callback(remove_added)
            saved.add(target)
            return target

        yield edit


@pytest.fixture
def edit_publication(publication, tmp_path):
    with publication_edits(publication, tmp_path) as edit:
        yield edit


def test_publication_edits_restore_modified_deleted_and_created_paths(tmp_path):
    publication = tmp_path / "publication"
    publication.mkdir()
    modified = publication / "modified"
    deleted = publication / "deleted"
    added = publication / "added"
    added_dir = publication / "added-dir"
    modified.write_text("original")
    deleted.write_text("restore me")
    with publication_edits(publication, tmp_path / "backup") as edit:
        edit(modified).write_text("first edit")
        edit(publication / ".." / "publication" / modified.name).write_text("second edit")
        edit(deleted).unlink()
        edit(added).touch()
        edit(added_dir).mkdir()
        (added_dir / "file").touch()
    assert modified.read_text() == "original"
    assert deleted.read_text() == "restore me"
    assert not added.exists() and not added_dir.exists()


def test_numeric_drift_rejected(publication, edit_publication):
    path = publication / 'reports' / GAP / 'REPORT.md'
    edit_publication(path).write_text(path.read_text().replace('94%', '99%'))
    assert any('differs from summary' in error for error in reports.check(publication))


def test_replication_numeric_drift_rejected(publication, edit_publication):
    name = '2026-10-06-search-gap-replication'
    path = publication / 'reports' / name / 'REPORT.md'
    text = path.read_text()
    assert '83%' in text
    edit_publication(path).write_text(text.replace('83%', '99%'))
    assert any(name + ': REPORT.md differs from summary' in error
               for error in reports.check(publication))


def test_render_check_rejects_line_ending_drift(publication, edit_publication):
    path = publication / 'reports' / GAP / 'REPORT.md'
    edit_publication(path).write_bytes(path.read_bytes().replace(b'\n', b'\r\n'))
    assert any('differs from summary' in error for error in reports.check(publication))


@pytest.mark.parametrize('identifier', [
    'op://' + 'vault/key', '/Users/' + 'someone/work', '/home/' + 'someone/work',
    '"/private/someone/work"', '`/Volumes/work`', r'C:\Users\someone\work',
    'https://github.com/example/' + 'agent-os/pull/1', 'LRQ-' + 'private-ticket',
    'run_id=' + 'private-run', 'worker.internal', 'wsb-full-20260929T0329Z',
    'file:///Users/someone/work', 'file:///home/someone/work',
    'file:///private/someone/work', 'file:///Volumes/work',
    'file://localhost/Users/someone/work', 'FILE:///users/someone/work',
])
def test_scrub_rejects_planted_identifiers(publication, edit_publication, identifier):
    path = publication / 'reports' / 'README.md'
    edit_publication(path).write_text(path.read_text() + '\n' + identifier)
    assert any('internal identifier' in error for error in reports.check(publication))


def test_broken_relative_link_rejected(publication, edit_publication):
    path = publication / 'reports' / 'README.md'
    edit_publication(path).write_text(path.read_text() + '\n[missing](missing.md)\n')
    assert any('broken link' in error for error in reports.check(publication))


def test_unresolved_report_template_is_checked_in_prose_only(tmp_path):
    directory = tmp_path / "reports"
    directory.mkdir()
    (directory / "claims.json").write_text(
        json.dumps({"quote": "f\"Case {case['id']}\""}), encoding="utf-8"
    )
    assert reports.check(tmp_path) == []

    (directory / "REPORT.md").write_text(
        "# Results\n\nCase {case['id']}\n", encoding="utf-8"
    )
    assert reports.check(tmp_path) == [
        "reports/REPORT.md: unresolved template expression"
    ]


def test_catalog_drift_rejected(publication, edit_publication):
    path = publication / 'catalogs/gap/tasks.yaml'
    edit_publication(path).write_text(path.read_text() + '\n# catalog drift\n')
    assert any('catalog hash changed' in error for error in reports.check(publication))


def test_calibration_drift_rejected(publication, edit_publication):
    path = publication / 'reports' / GAP / 'calibration.json'
    data = json.loads(path.read_text())
    data['harnesses']['codex']['tasks'][0]['floor_passes'] = 1
    edit_publication(path).write_text(json.dumps(data))
    assert any('calibration does not match' in error for error in reports.check(publication))


@pytest.mark.parametrize('name', ['2026-10-03-search-gap-bench', '2026-10-06-search-gap-replication'])
@pytest.mark.parametrize('calibration', [
    {}, None, [], {'record_type': 'not-applicable'},
    {'harnesses': {}}, {'harnesses': None}, {'harnesses': []},
])
def test_gap_requires_calibration_independently_of_calibration_keys(publication, edit_publication, name, calibration):
    path = publication / 'reports' / name / 'calibration.json'
    edit_publication(path).write_text(json.dumps(calibration))
    assert reports.check(publication) == [f'{name}: calibration requires non-empty harness records']


@pytest.mark.parametrize('name', ['2026-10-03-search-gap-bench', '2026-10-06-search-gap-replication'])
@pytest.mark.parametrize('damage', ['missing-harness', 'empty-record', 'missing-tasks', 'empty-tasks', 'short-tasks'])
def test_gap_rejects_incomplete_calibration_records(publication, edit_publication, name, damage):
    path = publication / 'reports' / name / 'calibration.json'
    calibration = json.loads(path.read_text())
    harness = next(iter(calibration['harnesses']))
    if damage == 'missing-harness':
        del calibration['harnesses'][harness]
        expected = 'calibration harnesses do not match summary columns' if calibration['harnesses'] else \
            'calibration requires non-empty harness records'
    elif damage == 'empty-record':
        calibration['harnesses'][harness] = {}
        expected = 'calibration requires non-empty task records'
    else:
        record = calibration['harnesses'][harness]
        if damage == 'missing-tasks':
            del record['tasks']
        elif damage == 'empty-tasks':
            record['tasks'] = []
        else:
            record['tasks'].pop()
        expected = 'calibration task count does not match summary' if damage == 'short-tasks' else \
            'calibration requires non-empty task records'
    edit_publication(path).write_text(json.dumps(calibration))
    errors = reports.check(publication)
    assert len(errors) == 1 and errors[0].startswith(f'{name}: ') and expected in errors[0]


def _add_oss_harness(edit_publication, directory, *, summary_column=True):
    """A synthetic third calibrated harness on an OSS model, rendered as a publisher would."""
    calibration_path, summary_path = directory / 'calibration.json', directory / 'summary.json'
    calibration = json.loads(calibration_path.read_text())
    harness = json.loads(json.dumps(calibration['harnesses']['codex']))
    harness['model'] = 'litellm/glm-5.2'
    calibration['harnesses']['opencode'] = harness
    edit_publication(calibration_path).write_text(json.dumps(calibration))
    summary = json.loads(summary_path.read_text())
    if summary_column:
        table = next(b['table'] for b in summary['blocks'] if 'table' in b and b['table'][0][0] == 'Task')
        for row in table:
            row.append(row[-1] if row[0] != 'Task' else 'opencode')
    edit_publication(summary_path).write_text(json.dumps(summary))
    (edit_publication(directory / 'REPORT.md')).write_text(reports.render(summary))


def test_three_harness_calibration_with_an_oss_model_passes(publication, edit_publication):
    _add_oss_harness(edit_publication, publication / 'reports' / GAP)
    assert reports.check(publication) == []


def test_three_harness_calibration_checks_every_column(publication, edit_publication):
    directory = publication / 'reports' / GAP
    _add_oss_harness(edit_publication, directory)
    path = directory / 'calibration.json'
    data = json.loads(path.read_text())
    data['harnesses']['opencode']['tasks'][0]['ceiling_passes'] = 3
    edit_publication(path).write_text(json.dumps(data))
    errors = reports.check(publication)
    assert any('opencode/' in error and 'violates calibration thresholds' in error for error in errors)
    assert any('calibration does not match' in error for error in errors)


def test_calibrated_harness_without_a_summary_column_is_rejected(publication, edit_publication):
    _add_oss_harness(edit_publication, publication / 'reports' / GAP, summary_column=False)
    errors = reports.check(publication)
    assert errors == [f'{GAP}: calibration harnesses do not match summary columns']


def test_every_calibrated_report_is_checked(publication, edit_publication):
    for name in reports.REPORTS:
        path = publication / 'reports' / name / 'calibration.json'
        data = json.loads(path.read_text())
        if 'harnesses' not in data:
            continue
        data['harnesses'][next(iter(data['harnesses']))]['tasks'][0]['floor_passes'] += 1
        edit_publication(path).write_text(json.dumps(data))
        assert any(error.startswith(f'{name}: ') for error in reports.check(publication, reports=(name,)))


def test_reproduction_suite_covers_wsb_matrix():
    import yaml
    from sew.schema import load_suite_manifest

    directory = ROOT / 'reports' / WSB
    suite = load_suite_manifest(directory)
    catalog = yaml.safe_load((ROOT / 'catalogs/production/tasks.yaml').read_text())
    assert set(suite['tasks']) == {task['id'] for task in catalog['tasks']}
    assert len(suite['providers']) == 8
    assert suite['repetitions'] == 3


def test_head_to_head_sets_match_their_manifest():
    import hashlib
    code = ROOT / 'reports' / '2026-09-26-search-api-head-to-head' / 'code'
    lines = (code / 'sets' / 'SHA256SUMS').read_text().splitlines()
    listed = {}
    for line in lines:
        digest, path = line.split('  ', 1)
        listed[path] = digest
        assert hashlib.sha256((code / path).read_bytes()).hexdigest() == digest, path
    shipped = {f'sets/{p.name}' for p in (code / 'sets').glob('*.json')} | {'stage_c/sets/SV.json'}
    assert set(listed) == shipped


def test_head_to_head_monitors_record_rebuilds_from_published_raw(tmp_path):
    import subprocess
    import sys
    source = ROOT / 'reports' / '2026-09-26-search-api-head-to-head'
    copy = tmp_path / 'report'
    shutil.copytree(source, copy)
    subprocess.run([sys.executable, 'monitors_harvest.py', 'export'], cwd=copy / 'code', check=True,
                   capture_output=True)
    published = sorted((source / 'data/stage-b/runs/SM').glob('*.json'))
    assert {p.name for p in published} >= {'summary.json', 'runs_m01.json', 'runs_m05.json'}
    for path in published:
        assert (copy / 'data/stage-b/runs/SM' / path.name).read_bytes() == path.read_bytes(), path.name


def test_gap_reproduction_restricts_calibration_to_all_briefs():
    import re
    import yaml
    path = ROOT / 'reports' / GAP / 'reproduce.md'
    selected = re.findall(r'--task (gap-[\w-]+)', path.read_text())
    catalog = yaml.safe_load((ROOT / 'catalogs/gap/tasks.yaml').read_text())
    assert set(selected) == {task['id'] for task in catalog['tasks'] if task['id'].startswith('gap-brief-')}
    assert len(selected) == 10


@pytest.mark.parametrize('digest', [None, '13f44a72'])
def test_missing_or_abbreviated_historical_hash_rejected(publication, edit_publication, digest):
    path = publication / 'reports' / GAP / 'summary.json'
    data = json.loads(path.read_text())
    data['catalog']['historical']['battery'] = digest
    edit_publication(path).write_text(json.dumps(data))
    assert any('incomplete historical catalog hash' in error for error in reports.check(publication))


@pytest.mark.parametrize('name', ['example-private-operator', 'Synthetic Display Name', '@fixture.bsky.social'])
def test_private_name_check_from_private_environment(publication, edit_publication, monkeypatch, name):
    monkeypatch.setenv('SEW_REPORT_PRIVATE_NAMES', '\n unused-private-token \n' + name + '\n')
    path = publication / 'reports' / 'README.md'
    edit_publication(path).write_text(path.read_text() + '\n' + name.removeprefix('@').upper())
    errors = reports.check(publication)
    assert any('internal identifier' in error for error in errors)
    assert all(name.casefold() not in error.lower() for error in errors)


@pytest.mark.parametrize('value', [None, ''])
def test_private_names_are_optional(publication, edit_publication, monkeypatch, value):
    if value is None:
        monkeypatch.delenv('SEW_REPORT_PRIVATE_NAMES', raising=False)
    else:
        monkeypatch.setenv('SEW_REPORT_PRIVATE_NAMES', value)
    path = publication / 'reports' / 'README.md'
    edit_publication(path).write_text(path.read_text() + '\nexample-private-operator\n')
    assert reports.check(publication) == []


def test_private_name_matches_whole_tokens(publication, edit_publication, monkeypatch):
    monkeypatch.setenv('SEW_REPORT_PRIVATE_NAMES', 'example-private-operator')
    path = publication / 'reports' / 'README.md'
    edit_publication(path).write_text(path.read_text() + '\nexample-private-operator-extra\n')
    assert reports.check(publication) == []


@pytest.mark.parametrize(('content', 'name'), [
    ('Synthetic\nDisplay   Name', 'SYNTHETIC Display Name'),
    ('https://www.fixture.bsky.social/', '@Fixture.Bsky.Social'),
])
def test_private_name_normalizes_case_and_wrapped_text(content, name):
    assert reports.has_private_name(content, [name])


@pytest.mark.parametrize('damage', ['missing', 'render'])
def test_earlier_errors_do_not_skip_later_report(publication, edit_publication, damage):
    first = publication / 'reports' / reports.REPORTS[0] / 'REPORT.md'
    if damage == 'missing':
        edit_publication(first).unlink()
    else:
        edit_publication(first).write_text(first.read_text() + '\ndrift\n')
    second = publication / 'reports' / reports.REPORTS[1] / 'REPORT.md'
    edit_publication(second).write_text(second.read_text() + '\ndrift\n')
    errors = reports.check(publication)
    assert any(reports.REPORTS[0] in error for error in errors)
    assert any(reports.REPORTS[1] + ': REPORT.md differs' in error for error in errors)


def test_scrub_skips_binary_assets_and_finder_metadata(publication, edit_publication):
    for name in ('.DS_Store', 'figure.png'):
        (edit_publication(publication / 'reports' / name)).write_bytes(b'\xff\xfe\x00')
    assert reports.check(publication) == []


@pytest.mark.parametrize('filename', [
    'REPORT.md', 'summary.json', 'calibration.json', 'methodology.md', 'reproduce.md', 'extra.yaml',
])
def test_invalid_utf8_is_a_gate_error(publication, edit_publication, filename):
    path = publication / 'reports' / reports.REPORTS[0] / filename
    edit_publication(path).write_bytes(b'\xff\xfe\x00')
    assert any('UTF-8' in error for error in reports.check(publication))


@pytest.mark.parametrize('filename', ['summary.json', 'calibration.json'])
@pytest.mark.parametrize('report_index', [0, 1])
def test_invalid_json_is_a_gate_error_and_validation_continues(publication, edit_publication, filename, report_index):
    path = publication / 'reports' / reports.REPORTS[report_index] / filename
    edit_publication(path).write_text('{"private": "example-private-value",}')
    second = publication / 'reports' / reports.REPORTS[1 - report_index] / 'REPORT.md'
    edit_publication(second).write_text(second.read_text() + '\ndrift\n')
    scrub = edit_publication(publication / 'reports' / 'README.md')
    scrub.write_text(scrub.read_text() + '\nfile:///Users/someone/work\n')
    errors = reports.check(publication)
    assert any(reports.REPORTS[report_index] + ': invalid publication JSON (line 1, column ' in error for error in errors)
    assert any(reports.REPORTS[1 - report_index] + ': REPORT.md differs' in error for error in errors)
    assert any('reports/README.md: internal identifier' in error for error in errors)
    assert all('example-private-value' not in error for error in errors)


@pytest.mark.parametrize('url', [
    'https://api.github.com/users/example', 'https://example.org/home/',
    'https://example.org/Users/example', 'https://example.org/private/data',
    'https://example.org/Volumes/data',
])
def test_public_url_paths_are_allowed(publication, edit_publication, url):
    path = publication / 'reports' / 'README.md'
    edit_publication(path).write_text(path.read_text() + f'\n[source]({url})\n')
    assert reports.check(publication) == []


@pytest.mark.parametrize('harness,col', [('claude-code', 2), ('codex', 3)])
@pytest.mark.parametrize('floor,ceiling,admitted', [(2, 5, True), (0, 2, True), (0, 5, False)])
def test_consistently_transcribed_invalid_admission_rejected(publication, edit_publication, harness, col, floor, ceiling, admitted):
    directory = publication / 'reports' / GAP
    path = directory / 'calibration.json'
    calibration = json.loads(path.read_text())
    record = calibration['harnesses'][harness]['tasks'][0]
    record.update(floor_passes=floor, ceiling_passes=ceiling, admitted=admitted)
    edit_publication(path).write_text(json.dumps(calibration))
    path = directory / 'summary.json'
    summary = json.loads(path.read_text())
    table = next(b['table'] for b in summary['blocks'] if 'table' in b and b['table'][0][0] == 'Task')
    table[2][col] = f'Floor: {floor}, Ceiling: {ceiling} — ' + ('admitted' if admitted else 'rejected')
    edit_publication(path).write_text(json.dumps(summary))
    (edit_publication(directory / 'REPORT.md')).write_text(reports.render(summary))
    errors = reports.check(publication)
    assert any('admission violates calibration thresholds' in error for error in errors)
    assert not any('differs from summary' in error or 'calibration does not match' in error for error in errors)


def test_calibration_catalog_identity_must_match_battery(publication, edit_publication):
    path = publication / 'reports' / GAP / 'calibration.json'
    calibration = json.loads(path.read_text())
    calibration['catalog_sha256'] = '0' * 64
    edit_publication(path).write_text(json.dumps(calibration))
    assert any('calibration catalog hash differs' in error for error in reports.check(publication))


@pytest.mark.parametrize('text', [
    'https://jacar.es/en/agent-os-the-concept-shaping-the-new-stack',
    'internal domains such as artifacts.company.internal and packages.example.internal',
])
def test_quoted_third_party_text_is_not_an_internal_identifier(publication, edit_publication, text):
    path = publication / 'reports' / 'README.md'
    edit_publication(path).write_text(path.read_text() + '\n' + text + '\n')
    assert not any('internal identifier' in error for error in reports.check(publication))


def test_reports_and_studies_are_discovered_by_their_summary_schema(publication, edit_publication):
    assert reports.discover(publication) == reports.REPORTS and GAP in reports.REPORTS and WSB in reports.REPORTS
    assert reports.discover(publication, 'insight') == (
        '2026-11-11-software-factory-insight-bakeoff',
        '2026-12-14-practitioner-evidence-insight-bakeoff',
        '2026-12-14-software-factory-insight-replication',
    )
    new = publication / 'reports' / '2026-12-01-new-gap-run'
    shutil.copytree(publication / 'reports' / GAP, edit_publication(new))
    assert '2026-12-01-new-gap-run' in reports.discover(publication)
    assert reports.check(publication) == []
    # A new report is checked like every other: damage it and the gate names it.
    (edit_publication(new / 'REPORT.md')).write_text((new / 'REPORT.md').read_text() + '\ndrift\n')
    assert any(e.startswith('2026-12-01-new-gap-run: REPORT.md differs') for e in reports.check(publication))


def test_study_dashboards_must_match_their_summary(publication, edit_publication):
    study = publication / 'reports' / '2026-11-11-software-factory-insight-bakeoff'
    page = study / 'dashboard.html'
    edit_publication(page).write_text(page.read_text().replace('The takeaway', 'A takeaway', 1))
    assert any('dashboard.html differs' in e for e in reports.check(publication))
    (edit_publication(study / 'REPORT.md')).unlink()
    assert any(e.endswith('missing REPORT.md') and 'insight' in e for e in reports.check(publication))


def test_archived_study_evidence_is_checked(tmp_path):
    study = tmp_path / 'reports' / 'example-study'
    study.mkdir(parents=True)
    with ZipFile(study / 'study.zip', 'w') as bundle:
        bundle.writestr('summary.json', json.dumps({'schema': reports.INSIGHT_SCHEMA}))
        bundle.writestr(
            'REPORT.md',
            '[Evidence](data/missing.json)\n[Available](data/citation.json)',
        )
    with ZipFile(study / 'evidence-01.zip', 'w') as bundle:
        bundle.writestr('data/citation.json', json.dumps({'source': 'op://example'}))
    errors = reports.check(tmp_path)
    assert 'reports/example-study/REPORT.md: broken link data/missing.json' in errors
    assert (
        'reports/example-study/REPORT.md: broken link data/citation.json' not in errors
    )
    assert 'reports/example-study/data/citation.json: internal identifier' in errors
