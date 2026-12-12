"""Validate and apply a knowledge-base frontmatter and provenance schema."""

import json
from string import Formatter

from ..catalog import module_root
from ..insight.report import validate
from .artifacts import sha256
from .catalog import TopicError

_FIELDS = [
    "run_date",
    "topic_id",
    "cluster_id",
    "title",
    "freshness_days",
    "provenance_summary",
    "visibility",
]
_TEXT = {"type": "string", "pattern": r"\S"}
_SCHEMA = {
    "type": "object",
    "required": ["frontmatter"],
    "properties": {
        "frontmatter": {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "properties": {
                    "source": {"type": "string", "enum": _FIELDS},
                    "map": {
                        "type": "object",
                        "required": ["private", "public"],
                        "properties": {"private": _TEXT, "public": _TEXT},
                        "additionalProperties": False,
                    },
                    "value": {},
                },
                "additionalProperties": False,
            },
        },
        "provenance_template": _TEXT,
        "hand_added_marker": _TEXT,
        "tags": {"type": "array", "items": _TEXT},
    },
    "additionalProperties": False,
}
_DEFAULT_TEMPLATE = "[extracted — {domain}, {captured_on}]"


def _template_error(template):
    try:
        parts = list(Formatter().parse(template))
    except ValueError:
        return "invalid braces"
    fields = set()
    for _, field, spec, conversion in parts:
        if field is not None:
            if (
                field not in {"domain", "captured_on", "tier", "url"}
                or spec
                or conversion
            ):
                return "use only {domain}, {captured_on}, {tier} or {url} as plain placeholders"
            fields.add(field)
    if not {"domain", "captured_on"} <= fields or template.splitlines() != [template]:
        return "expected one line with {domain} and {captured_on}"
    return None


def load_kb_schema(path):
    path = path or module_root() / "config/topic/kb-schema.default.json"
    duplicates = []

    def pairs(entries):
        result = {}
        for key, value in entries:
            if key in result:
                duplicates.append(f"duplicate key {key!r}")
            result[key] = value
        return result

    try:
        data = path.expanduser().read_bytes()
        schema = json.loads(data, object_pairs_hook=pairs)
    except (OSError, ValueError) as exc:
        raise TopicError(f"cannot read KB export schema at {path}: {exc}") from None
    problems = duplicates + validate(schema, _SCHEMA)
    if isinstance(schema, dict):
        fields = schema.get("frontmatter")
        if isinstance(fields, dict):
            visibility = False
            for key, field in fields.items():
                where = f"frontmatter.{key}"
                if not key.strip() or key.splitlines() != [key]:
                    problems.append("frontmatter keys must be non-empty single lines")
                if not isinstance(field, dict):
                    continue
                if ("source" in field) == ("value" in field):
                    problems.append(f"{where} needs exactly one of source or value")
                if field.get("source") == "visibility":
                    visibility = True
                    if "map" not in field:
                        problems.append(f"{where} needs a visibility map")
                elif "map" in field:
                    problems.append(f"{where} can only map visibility")
            if not visibility:
                problems.append("frontmatter needs a mapped visibility field")
            if "tags" in schema and "tags" in fields:
                problems.append("declare tags only once")
        template = schema.get("provenance_template", _DEFAULT_TEMPLATE)
        if isinstance(template, str) and (error := _template_error(template)):
            problems.append(f"provenance_template: {error}")
        marker = schema.get("hand_added_marker", "hand-added")
        if isinstance(marker, str) and marker.splitlines() != [marker]:
            problems.append("hand_added_marker must be a single line")
    if problems:
        raise TopicError("invalid KB export schema\n- " + "\n- ".join(problems))
    schema.setdefault("provenance_template", _DEFAULT_TEMPLATE)
    schema.setdefault("hand_added_marker", "hand-added")
    return schema, sha256(data)


def frontmatter_fields(schema, values):
    fields = {}
    for key, spec in schema["frontmatter"].items():
        if "value" in spec:
            fields[key] = spec["value"]
        elif spec["source"] == "visibility":
            fields[key] = spec["map"][values["visibility"]]
        else:
            fields[key] = values[spec["source"]]
    if "tags" in schema:
        fields["tags"] = schema["tags"]
    return fields
