"""Offline integrity gates for published reports; no private source checkout needed."""
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
import argparse
import hashlib
import json
import os
import re
import sys
from zipfile import BadZipFile, Path as ZipPath, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
INSIGHT_SCHEMA = 'sew-insight-summary'
PERSONA_SCHEMA = 'sew-persona-summary'
STUDY_KINDS = {INSIGHT_SCHEMA: 'insight', PERSONA_SCHEMA: 'persona'}


def study_files(directory, stack):
    archive = directory / 'study.zip'
    return ZipPath(stack.enter_context(ZipFile(archive))) if archive.is_file() else directory


def study_dashboard(directory, bundle, stack):
    dashboard = bundle / "dashboard.html"
    if not dashboard.is_file():
        for archive in sorted(directory.glob("evidence-*.zip")):
            candidate = ZipPath(stack.enter_context(ZipFile(archive))) / dashboard.name
            if candidate.is_file():
                return candidate
    return dashboard


def _schema(directory):
    """The summary schema a report directory declares.

    A summary that cannot be read is a transcription, so the gates below still check and report it."""
    try:
        with ExitStack() as stack:
            data = json.loads((study_files(directory, stack) / 'summary.json').read_text(encoding='utf-8'))
    except (OSError, ValueError, BadZipFile):
        return 'transcription'
    schema = data.get('schema') if isinstance(data, dict) else None
    return STUDY_KINDS.get(schema, 'transcription') if isinstance(schema, str) else 'transcription'


def _discover(root):
    base = Path(root) / "reports"
    groups = {}
    if base.is_dir():
        for directory in base.iterdir():
            if directory.is_dir() and not directory.name.startswith("."):
                groups.setdefault(_schema(directory), []).append(directory.name)
    return {kind: tuple(sorted(names)) for kind, names in groups.items()}


def discover(root=ROOT, kind="transcription"):
    """Every published report directory under reports/ of one kind, in date order (directory names start with it).

    Publishing a new report directory, or running `sew insight publish`, is all it takes for the gates and the
    site to pick it up: there is no list to edit."""
    return _discover(root).get(kind, ())


if __name__ != "__main__":
    REPORTS = discover()
# Private infrastructure and credentials are never valid report content.
# File URIs need an explicit branch: the path boundary below permits web URLs.
FORBIDDEN = re.compile(
    r"op://"
    r"|(?<![\w/:])(?:/Users/|/home/|/private/|/Volumes/|[A-Z]:\\Users\\)"
    r"|file://[^\s)\"]*/(?:Users|home|private|Volumes)/"
    r'|\bHQ_ROOT\b|(?P<web>https?://'
    r'[^/?#\s)"]+(?:/[^/?#\s)"]*)*?/agent-os(?=[/?#\s)"]|$))'
    r"|\b(?:LRQ[-_:]|lrq[-_:])\S+|\b(?:run_id|run-id|suite-run-id)\s*[:=]"
    # Placeholder hosts in quoted third-party docs (artifacts.company.internal) are not ours.
    r"|(?<!\bcompany)(?<!\bexample)\.internal\b"
    r"|\b(?:wsb|gap)[-_][\w-]*\d{8}T\d{4,6}Z\b",
    re.I,
)

# Exact public citations permitted by the report scanner.
_ALLOWED_PUBLIC_URLS = re.compile(
    r'https?://github\.com/microsoft/agent-governance-toolkit/blob/main/'
    r'agent-governance-python/agent-os/README\.md(?=[?#\s)"]|$)',
    re.I,
)


def _forbidden_match(content, match):
    return match.lastgroup != "web" or not _ALLOWED_PUBLIC_URLS.match(
        content, match.start()
    )


# Required literal at each branch's match start, with an offset for the drive letter.
# The web URL branch below uses its scheme as the start and /agent-os as a prefilter.
_FORBIDDEN_PREFIXES = (
    (b"op://", 0),
    (b"/users/", 0),
    (b"/home/", 0),
    (b"/private/", 0),
    (b"/volumes/", 0),
    (b":\\users\\", 1),
    (b"file://", 0),
    (b"hq_root", 0),
    (b"lrq", 0),
    (b"run_id", 0),
    (b"run-id", 0),
    (b"suite-run-id", 0),
    (b".internal", 0),
    (b"wsb", 0),
    (b"gap", 0),
)
_FORBIDDEN_PREFIXES_WITH_HTTP = (*_FORBIDDEN_PREFIXES, (b"http", 0))


def has_forbidden(content):
    """Apply FORBIDDEN at every possible match start."""
    # Preserve the non-ASCII re.I equivalents used in the literal prefixes.
    if content.isascii():
        prefix_text = content
    else:
        prefix_text = (
            content.replace("\u0130", "i").replace("\u0131", "i").replace("\u017f", "s").replace("\u212a", "k")
        )
    # ASCII replacement uses one byte per character, preserving match offsets.
    folded = prefix_text.encode("ascii", errors="replace").lower()
    prefixes = (
        _FORBIDDEN_PREFIXES_WITH_HTTP if b"/agent-os" in folded else _FORBIDDEN_PREFIXES
    )
    for prefix, offset in prefixes:
        position = folded.find(prefix, offset)
        while position != -1:
            # Match against the original text so boundaries, lookbehinds and
            # arbitrarily long URL paths see their full context.
            match = FORBIDDEN.match(content, position - offset)
            if match and _forbidden_match(content, match):
                return True
            position = folded.find(prefix, position + 1)
    return False


# Scan publication text only; images and Finder metadata are not UTF-8 text.
TEXT_SUFFIXES = frozenset({'.md', '.json', '.yaml', '.yml'})
# Unevaluated report-source expressions must never reach published prose.
UNRESOLVED_TEMPLATE = re.compile(r'\{\s*\w+\s*\[[^{}]+\]\s*\}')
HTML_NON_PROSE = re.compile(r'<(script|style)\b[^>]*>.*?</\1\s*>', re.I | re.S)


def has_private_name(content, private_names):
    folded = content.casefold()
    for name in private_names:
        literal = name.casefold().removeprefix('@').split()
        if not literal:
            continue
        escaped = r"\s+".join(map(re.escape, literal))
        if len(literal) == 1 and "." in literal[0]:
            pattern = rf"(?<![\w-])(?<![\w-]\.)(?:www\.)?{escaped}(?![\w-]|\.\w)"
        else:
            pattern = rf"(?<![\w-]){escaped}(?![\w-])"
        if re.search(pattern, folded):
            return True
    return False


def render(summary):
    """Preserve recorded display precision, table order and narrative caveats."""
    pieces = []
    for block in summary['blocks']:
        if 'markdown' in block:
            pieces.append(block['markdown'])
        else:
            pieces.append('\n'.join('| ' + ' | '.join(row) + ' |' for row in block['table']))
    return '\n'.join(pieces).strip() + '\n\n' + (
        'Read the [summary data](summary.json), [calibration record](calibration.json), '
        '[methodology](methodology.md) and [reproduction steps](reproduce.md).\n'
    )


def check_calibration(name, data, calibration):
    """A calibrated GAP report's admission table, one column per calibrated harness."""
    errors = []
    if (not isinstance(calibration, dict)
            or not isinstance(calibration.get('harnesses'), dict)
            or not calibration['harnesses']):
        return [f'{name}: calibration requires non-empty harness records']
    if any(key not in calibration for key in ('catalog_sha256', 'floor_max_passes', 'ceiling_min_passes')):
        return [f'{name}: calibration metadata is incomplete']
    if calibration['catalog_sha256'] != data['catalog']['historical']['battery']:
        errors.append(f'{name}: calibration catalog hash differs from historical battery')
    table = next(b['table'] for b in data['blocks'] if 'table' in b and b['table'][0][0] == 'Task')
    if table[0][2:] != list(calibration['harnesses']):
        return errors + [f'{name}: calibration harnesses do not match summary columns']
    for col, (harness, record_set) in enumerate(calibration['harnesses'].items(), start=2):
        tasks = record_set.get('tasks') if isinstance(record_set, dict) else None
        if not isinstance(tasks, list) or not tasks:
            errors.append(f'{name}: {harness}: calibration requires non-empty task records')
            continue
        if len(tasks) != len(table[2:]):
            errors.append(f'{name}: {harness}: calibration task count does not match summary')
            continue
        for record, row in zip(tasks, table[2:], strict=True):
            admitted = (
                record['floor_passes'] <= calibration['floor_max_passes']
                and record['ceiling_passes'] >= calibration['ceiling_min_passes']
            )
            if record['admitted'] is not admitted:
                errors.append(f'{name}: {harness}/{record["task"]}: admission violates calibration thresholds')
            expected = f"Floor: {record['floor_passes']}, Ceiling: {record['ceiling_passes']} — " + ('admitted' if record['admitted'] else 'rejected')
            if row[col] != expected or row[0] != record['task'] or row[1] != record['family']:
                errors.append(f'{name}: calibration does not match summary')
    return errors


def check_insight(root, name):
    """An insight study: its REPORT.md and dashboard.html must be the renderings of its summary.json."""
    if str(ROOT / 'lib' / 'python') not in sys.path:
        sys.path.insert(0, str(ROOT / 'lib' / 'python'))
    from sew.insight.dashboard import render_dashboard
    from sew.insight.report import render as render_insight

    directory = Path(root) / 'reports' / name
    try:
        with ExitStack() as stack:
            bundle = study_files(directory, stack)
            dashboard_path = study_dashboard(directory, bundle, stack)
            return _check_insight_renderings(name, bundle, dashboard_path, render_insight, render_dashboard)
    except (OSError, BadZipFile) as exc:
        return [f'{name}: unreadable publication data ({type(exc).__name__})']


def _check_insight_renderings(name, bundle, dashboard_path, render_insight, render_dashboard):
    required = (
        bundle / "REPORT.md",
        bundle / "summary.json",
        dashboard_path,
        bundle / "methodology.md",
        bundle / "reproduce.md",
    )
    errors = [f'{name}: missing {path.name}' for path in required if not path.is_file()]
    if errors:
        return errors
    try:
        summary = json.loads((bundle / 'summary.json').read_text(encoding='utf-8'))
        report = (bundle / 'REPORT.md').read_bytes().decode('utf-8')
        dashboard = dashboard_path.read_bytes().decode('utf-8')
    except (UnicodeDecodeError, ValueError) as exc:
        return [f'{name}: unreadable publication data ({type(exc).__name__})']
    if report != render_insight(summary):
        errors.append(f'{name}: REPORT.md differs from summary.json rendering')
    if dashboard != render_dashboard(summary):
        errors.append(f'{name}: dashboard.html differs from summary.json rendering; run sew insight publish again')
    return errors


def check_persona(root, name):
    """Check the complete persona bundle against its public summary."""
    if str(ROOT / 'lib' / 'python') not in sys.path:
        sys.path.insert(0, str(ROOT / 'lib' / 'python'))
    from sew.persona.policy import PersonaError
    from sew.persona.recipe import load_recipe
    from sew.persona.report import bundle_files, validate_summary

    directory = Path(root) / 'reports' / name
    try:
        summary = json.loads((directory / 'summary.json').read_text(encoding='utf-8'))
        executors = validate_summary(summary)
        if summary['study'] != name:
            return [f'{name}: summary study does not match its directory']
        expected = bundle_files(summary)
        errors = []
        for file, contents in expected.items():
            path = directory / file
            if not path.is_file():
                errors.append(f'{name}: missing {file}')
            elif path.read_bytes() != contents.encode('utf-8'):
                errors.append(f'{name}: {file} differs from summary.json rendering')
        if not errors:
            load_recipe(directory / 'recipe.yaml', executors)
        return errors
    except (OSError, ValueError, KeyError, TypeError, PersonaError):
        return [f'{name}: invalid persona publication data']


def check(root=ROOT, reports=None, studies=None):
    root = Path(root)
    published = _discover(root)
    return _check(
        root,
        published.get("transcription", ()) if reports is None else reports,
        published.get("insight", ()) if studies is None else studies,
        published.get("persona", ()),
    )


def _check(root, reports, studies, persona):
    errors = []
    for name in studies:
        errors.extend(check_insight(root, name))
    for name in persona:
        errors.extend(check_persona(root, name))
    # Optional private input, supplied outside Git; never print its values.
    private_names = frozenset(
        name.strip()
        for name in os.environ.get('SEW_REPORT_PRIVATE_NAMES', '').splitlines()
        if name.strip()
    )
    for name in reports:
        directory = root / 'reports' / name
        missing = []
        for filename in ('REPORT.md', 'summary.json', 'calibration.json', 'methodology.md', 'reproduce.md'):
            if not (directory / filename).is_file():
                missing.append(f'{name}: missing {filename}')
        errors.extend(missing)
        if missing:
            continue
        try:
            data = json.loads((directory / 'summary.json').read_text(encoding='utf-8'))
            report = (directory / 'REPORT.md').read_bytes().decode('utf-8')
            calibration = json.loads((directory / 'calibration.json').read_text(encoding='utf-8'))
        except UnicodeDecodeError as exc:
            errors.append(f'{name}: publication data is not UTF-8 ({exc.reason})')
            continue
        except json.JSONDecodeError as exc:
            errors.append(f'{name}: invalid publication JSON (line {exc.lineno}, column {exc.colno})')
            continue
        if report != render(data):
            errors.append(f'{name}: REPORT.md differs from summary.json transcription')
        catalog = data['catalog']
        actual = hashlib.sha256((root / catalog['path']).read_bytes()).hexdigest()
        if actual != catalog['shipped']:
            errors.append(f'{name}: shipped catalog hash changed; update reproduction metadata')
        for digest in catalog['historical'].values():
            if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
                errors.append(f'{name}: incomplete historical catalog hash')
        if data['bench'] == 'GAP':
            errors.extend(check_calibration(name, data, calibration))

    base = root / 'reports'
    publications = ((path, path.relative_to(root)) for path in base.rglob('*'))
    errors.extend(
        check_text(
            publications, base.relative_to(root), studies, persona, private_names
        )
    )
    if base.is_dir():
        for directory in sorted(path for path in base.iterdir() if path.is_dir()):
            errors.extend(check_archives(root, directory, studies, persona, private_names))
    return errors


@dataclass(frozen=True)
class ArchiveMember:
    archive: ZipFile
    info: ZipInfo
    suffix: str

    def is_file(self):
        return True

    def read_text(self, *, encoding):
        return self.archive.read(self.info).decode(encoding)


def check_archives(root, directory, studies, persona, private_names):
    errors = []
    label_dir = directory.relative_to(root)
    members, publications = {}, []
    with ExitStack() as stack:
        for archive in (directory / 'study.zip', *sorted(directory.glob('evidence-*.zip'))):
            if not archive.is_file():
                continue
            try:
                bundle = stack.enter_context(ZipFile(archive))
            except (OSError, BadZipFile) as exc:
                errors.append(f'{archive.relative_to(root)}: unreadable archive ({type(exc).__name__})')
                continue
            for member in bundle.infolist():
                if member.is_dir():
                    continue
                label = label_dir / member.filename
                if label in members:
                    errors.append(f'{archive.relative_to(root)}: duplicate archive member {label}')
                path = ArchiveMember(bundle, member, label.suffix)
                members.setdefault(label, path)
                publications.append((path, label))
        errors.extend(check_text(publications, Path('reports'), studies, persona, private_names, members))
    return errors


def check_text(publications, base, studies, persona, private_names, members=None):
    errors = []
    for path, label in publications:
        suffix = path.suffix.lower()
        study_html = suffix == ".html" and any(
            (parent.name in persona or parent.name in studies) and parent.parent == base
            for parent in label.parents
        )
        if (suffix not in TEXT_SUFFIXES and not study_html) or not path.is_file():
            continue
        try:
            content = path.read_text(encoding='utf-8')
        except UnicodeDecodeError:
            errors.append(f'{label}: publication text is not UTF-8')
            continue
        except (OSError, BadZipFile) as exc:
            errors.append(f'{label}: unreadable publication text ({type(exc).__name__})')
            continue
        if has_forbidden(content) or (
            private_names and has_private_name(content, private_names)
        ):
            errors.append(f'{label}: internal identifier')
        if suffix in {".md", ".html"}:
            prose = HTML_NON_PROSE.sub("", content) if study_html else content
            if UNRESOLVED_TEMPLATE.search(prose):
                errors.append(f"{label}: unresolved template expression")
        if path.suffix == '.md':
            for target in re.findall(r'\[[^\]]*\]\(([^)]+)\)', content):
                if target.startswith(('https://', 'http://')):
                    continue
                file, _, fragment = target.partition('#')
                if members is None:
                    dest = path.parent / file if file else path
                else:
                    dest = members.get(label.parent / file) if file else path
                if dest is None or not dest.is_file():
                    errors.append(f'{label}: broken link {target}')
                elif fragment:
                    try:
                        target_content = (
                            content if not file else dest.read_text(encoding="utf-8")
                        )
                    except UnicodeDecodeError:
                        errors.append(f"{label}: link target is not UTF-8: {target}")
                        continue
                    except (OSError, BadZipFile) as exc:
                        errors.append(f"{label}: unreadable link target {target} ({type(exc).__name__})")
                        continue
                    headings = re.findall(r'^#+ (.+)$', target_content, re.M)
                    anchors = [
                        re.sub(r'[^\w -]', '', h.lower()).replace(' ', '-')
                        for h in headings
                    ]
                    if fragment not in anchors:
                        errors.append(f'{label}: broken anchor {target}')
    return errors


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write",
        action="store_true",
        help="render REPORT.md from reviewed summary.json",
    )
    args = parser.parse_args()
    published = _discover(ROOT)
    reports = published.get("transcription", ())
    studies = published.get("insight", ())
    persona = published.get("persona", ())
    if args.write:
        for name in reports:
            directory = ROOT / "reports" / name
            summary = json.loads(
                (directory / "summary.json").read_text(encoding="utf-8")
            )
            (directory / "REPORT.md").write_bytes(render(summary).encode("utf-8"))
    failures = _check(ROOT, reports, studies, persona)
    if failures:
        raise SystemExit("\n".join(failures))
    print(
        f"Reports passed ({len(reports)} reports, {len(studies) + len(persona)} studies): scrub, summary "
        "rendering, dashboards, calibration, catalog hashes and links"
    )
