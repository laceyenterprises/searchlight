"""Replace managed Markdown and YAML regions while preserving manual text."""

import json
import re

import yaml

from .catalog import TopicError

_BODY = ("<!-- sew:kb begin -->", "<!-- sew:kb end -->")
_YAML = ("# sew:kb begin", "# sew:kb end")
_RECORD = "<!-- sew:kb export "
_FRONTMATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|$)", re.M | re.S)
QUESTION_MARKER = "<!-- sew:kb question -->"
_HEADING_OR_FENCE = re.compile(
    rf"^#{{1,2}} [^\r\n]+|^### [^\r\n]+(?=\r?\n{re.escape(QUESTION_MARKER)}\r?$)"
    r"|^ {0,3}(`{3,}|~{3,})([^\r\n]*)",
    re.M,
)
_LEGACY_QUESTION = re.compile(
    r"^### [^\r\n]+\r?\n\r?\n\*\*Strength\*\* [^\r\n]+"
    r"(?:(?!^#{1,3} ).)*?^\*\*Gaps\*\*\r?$"
    r"(?:(?!^#{1,3} ).)*?^\*\*For an expert\*\*\r?$",
    re.M | re.S,
)
_GENERATED_SECTIONS = {
    "## Questions",
    "## Clusters",
    "## Sources",
    "## Changed since the last export",
}


def _region(text, markers):
    begin, end = (re.escape(marker) for marker in markers)
    lines = list(re.finditer(rf"^(?:{begin}|{end})(?=\r?$)", text, re.M))
    if not lines:
        return None
    if len(lines) != 2 or tuple(line[0] for line in lines) != markers:
        raise TopicError("invalid KB export region markers")
    return lines[0].start(), lines[1].end()


def _export_record(region):
    line = region.splitlines()[1]
    if line.startswith(_RECORD) and line.endswith(" -->"):
        try:
            value = json.loads(line[len(_RECORD) : -4])
            if isinstance(value, dict):
                return value
        except ValueError:
            pass
    return {}


def _manual_sections(region, markers, *, legacy):
    headings, fence = [], None
    matches = list(_HEADING_OR_FENCE.finditer(region))
    if legacy:
        matches = sorted(
            [*matches, *_LEGACY_QUESTION.finditer(region)], key=lambda m: m.start()
        )
    for match in matches:
        marker = match[1] if match.re is _HEADING_OR_FENCE else None
        if marker:
            if fence is None:
                if marker[0] == "`" and "`" in match[2]:
                    continue
                fence = marker
            elif marker.startswith(fence) and not match[2].strip():
                fence = None
        elif fence is None:
            headings.append(match)
    kept = []
    for index, heading in enumerate(headings):
        if heading[0].rstrip() in _GENERATED_SECTIONS:
            continue
        if heading[0].startswith("## ") and any(
            marker in heading[0][3:].casefold() for marker in markers
        ):
            end = (
                headings[index + 1].start()
                if index + 1 < len(headings)
                else len(region)
            )
            kept.append(region[heading.start() : end])
    return "".join(kept)


def _frontmatter(page, fields):
    managed = f"{_YAML[0]}\n{yaml.safe_dump(fields, sort_keys=False, allow_unicode=True)}{_YAML[1]}"
    header = _FRONTMATTER.match(page)
    if header is None:
        return f"---\n{managed}\n---\n\n{page}"
    original = header[1]
    region = _region(original, _YAML)
    start, end = region or (0, 0)
    try:
        manual = yaml.safe_load(original[:start] + original[end:])
    except yaml.YAMLError:
        raise TopicError("invalid manual YAML frontmatter in KB page") from None
    if manual is not None and (
        not isinstance(manual, dict) or fields.keys() & manual.keys()
    ):
        raise TopicError(
            "manual KB frontmatter must be a mapping with distinct field names"
        )
    start += header.start(1)
    end += header.start(1)
    return page[:start] + managed + ("" if region else "\n") + page[end:]


def merge_page(old, body, closing, fields, record, changes):
    """Return a new page, or its original bytes as text for an unchanged export."""
    region = _region(old, _BODY) if old is not None else None
    previous = _export_record(old[slice(*region)]) if region else {}
    if previous.get("visibility") == "private" and record["visibility"] == "public":
        raise TopicError("cannot merge a private KB page into a public export")
    if previous == record:
        return old
    comment = json.dumps(record, sort_keys=True).replace("--", r"\u002d\u002d")
    changed = changes(previous) if old is not None else ""
    generated = (
        f"{_BODY[0]}\n{_RECORD}{comment} -->\n\n{body}{changed}{closing}\n\n{_BODY[1]}"
    )
    if region:
        start, end = region
        markers = {record["hand_added_marker"].casefold()}
        if (
            isinstance(previous.get("hand_added_marker"), str)
            and previous["hand_added_marker"]
        ):
            markers.add(previous["hand_added_marker"].casefold())
        manual = _manual_sections(
            old[start : end - len(_BODY[1])],
            markers,
            legacy=previous.get("exporter_version", 1) == 1,
        )
        page = old[:start] + generated + ("\n\n" + manual if manual else "") + old[end:]
    else:
        # Place the managed body before existing manual body text.
        start = header.end() if (header := _FRONTMATTER.match(old or "")) else 0
        before = (old or "")[:start]
        if before and not before.endswith("\n"):
            before += "\n"
        page = before + generated + "\n\n" + (old or "")[start:]
    return _frontmatter(page, fields)
