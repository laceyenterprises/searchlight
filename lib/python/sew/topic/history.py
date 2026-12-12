"""Read the local manifests and briefs used by refresh and diff."""

import json
from pathlib import Path

from ..catalog import module_root
from ..insight.report import validate
from ..insight.run import read_json
from .artifacts import sha256
from .catalog import TopicError


def read_manifest(run_dir):
    try:
        manifest = read_json(run_dir / "manifest.json")
        topic = manifest["topic"]
        if topic["visibility"] in {"public", "private"} and topic["id"]:
            return manifest
    except (OSError, TypeError, ValueError, KeyError):
        pass
    raise TopicError(
        f"expected a topic run manifest with public or private visibility at {run_dir}"
    )


def is_private(manifest):
    return "private" in (manifest["topic"]["visibility"], manifest.get("visibility"))


def read_previous_run(run_dir, manifest, *, missing_ok=False):
    previous = manifest["previous_run"]
    if Path(previous).name != previous or previous in {".", ".."}:
        raise TopicError("invalid previous_run in topic history")
    sibling = run_dir.parent / previous
    location = manifest.get("previous_run_dir")
    directory = Path(location) if location and not sibling.is_dir() else sibling
    if missing_ok and not (directory / "manifest.json").exists():
        return None
    earlier = read_manifest(directory)
    if (
        earlier["topic"]["id"] != manifest["topic"]["id"]
        or earlier["run_id"] != previous
    ):
        raise TopicError("previous_run points to a different topic run")
    return directory, earlier


def brief_path(run_dir, manifest):
    directory = manifest.get("brief_dir")
    return (Path(directory) if directory else run_dir / "brief") / "brief.json"


def load_brief(path):
    try:
        data = path.read_bytes()
        brief = json.loads(data)
    except (OSError, ValueError):
        raise TopicError(
            f"cannot read topic brief at {path}. Run sew topic brief"
        ) from None
    schema = read_json(module_root() / "config/topic/brief.schema.json")
    if validate(brief, schema):
        raise TopicError(f"invalid topic brief at {path}")
    ids = {q["id"] for q in brief["questions"]}
    if len(ids) != len(brief["questions"]) or any(
        not set(q["sources"]) <= brief["sources"].keys()
        or any(
            not {pair["a"], pair["b"]} <= q["citations"].keys()
            for pair in q["conflicts"]
        )
        for q in brief["questions"]
    ):
        raise TopicError(
            f"invalid question or evidence references in topic brief at {path}"
        )
    return brief, sha256(data)


def read_brief(path, manifest):
    brief, _ = load_brief(path)
    if any(
        brief[field] != expected
        for field, expected in (
            ("run_id", manifest["run_id"]),
            ("run_date", manifest["run_date"]),
            ("topic_id", manifest["topic"]["id"]),
        )
    ):
        raise TopicError(f"topic brief at {path} belongs to a different run")
    return brief
