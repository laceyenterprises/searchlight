"""Decode the optional research schemas before rendering or classifying an answer."""

import json
from collections.abc import Mapping
from urllib.parse import urlsplit

VERSION = "structured-research-v1"
_FIELDS = {
    "exa": ("output", "structured", "statement", "evidence_url"),
    "parallel": ("output", "content", None, None),
    "tavily": (None, "content", "claim", "source_url"),
}


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _web_url(value):
    if not _text(value) or any(char.isspace() for char in value):
        return False
    try:
        url = urlsplit(value)
        return url.scheme in {"http", "https"} and bool(url.hostname)
    except ValueError:
        return False


def _decode(value, statement, source):
    if value is None:
        return None, "missing_structured_output"
    if isinstance(value, str):
        try:
            data = json.loads(value)
        except ValueError:
            reason = "invalid_json" if value.lstrip().startswith("{") else "text_output"
            return None, reason
    else:
        data = value
    if not isinstance(data, Mapping) or not isinstance(data.get("findings"), list):
        return None, "invalid_schema"
    findings = data["findings"]
    undisclosed = data.get("not_disclosed", [])
    if not isinstance(undisclosed, list) or not all(map(_text, undisclosed)):
        return None, "invalid_schema"
    if statement is None:
        valid = all(map(_text, findings))
    else:
        valid = all(
            isinstance(row, Mapping)
            and _text(row.get(statement))
            and (row.get(source) is None or _web_url(row[source]))
            for row in findings
        )
    if not valid:
        return None, "invalid_schema"
    if not findings and not undisclosed:
        return None, "empty_structured_output"
    if source is not None:
        findings = [
            {
                key: value
                for key, value in row.items()
                if key != source or value is not None
            }
            for row in findings
        ]
    return {"findings": findings, "not_disclosed": undisclosed}, None


def normalize(arm, body):
    """Return a renderer-ready envelope and the reason for any text fallback."""
    parent, member, statement, source = _FIELDS[arm]
    response = dict(body) if isinstance(body, Mapping) else {}
    value = response.get(parent) if parent else response
    envelope = dict(value) if isinstance(value, Mapping) else {}
    content = envelope.get(member)
    structured, reason = _decode(content, statement, source)
    if reason is None:
        envelope[member] = structured
    else:
        envelope.pop(member, None)
        prose = next(
            (
                text
                for text in (envelope.get("text"), envelope.get("answer"))
                if _text(text)
            ),
            None,
        )
        if prose is None:
            prose = next(
                (
                    text
                    for text in (content, value, body)
                    if _text(text) and not text.lstrip().startswith("{")
                ),
                "",
            )
        envelope["text" if arm == "exa" else member] = prose
    if parent:
        if arm == "parallel":
            envelope.setdefault("type", "json" if reason is None else "text")
        response[parent] = envelope
        return response, reason
    return envelope, reason
