"""Import native-harness observations through the run's evidence allowlist."""

from collections import defaultdict
from datetime import date
import json

from ..providers import CredentialResolver
from ..runner import atomic_write_json
from .arms.search import load_search_profiles
from .policy import PersonaError, identifier
from .run import (
    cell_path,
    credentials_for,
    read_json,
    run_lock,
    study_cells,
)
from .artifacts import project, unsafe_text
from .catalog import study_digest


def import_arm(study, directory, *, arm_name, records_path, resolver=None):
    arm = f"native.{identifier(arm_name, 'native arm name')}"
    manifest = read_json(directory / "manifest.json")
    if manifest.get("set_sha256") != study_digest(study):
        raise PersonaError("persona import requires the run's frozen study set")
    day = date.fromisoformat(manifest["observation_date"])
    credentials = credentials_for(
        resolver if resolver is not None else CredentialResolver(),
        load_search_profiles(),
    )
    if unsafe_text(arm, credentials, study.optouts):
        raise PersonaError("native arm name includes disallowed information")
    expected = {(cell.task, cell.subject): cell for cell in study_cells(study)}
    cells = defaultdict(list)
    try:
        with records_path.open(encoding="utf-8") as file:
            for line_number, line in enumerate(file, 1):
                try:
                    raw = json.loads(line)
                    if not isinstance(raw.get("via"), str) or not isinstance(
                        raw.get("source_url"), str
                    ):
                        raise ValueError
                    cell = expected[raw["task"], raw["persona_or_subject"]]
                    evidence = project(raw, cell, arm, day, credentials, study.optouts)
                except (ValueError, TypeError, KeyError, AttributeError):
                    raise PersonaError(
                        f"invalid persona import record at line {line_number}"
                    ) from None
                if evidence is not None:
                    evidence["source_arms"] = [arm]
                    if evidence not in cells[cell.id]:
                        cells[cell.id].append(evidence)
    except (OSError, UnicodeError):
        raise PersonaError("could not read persona import records") from None
    if not cells:
        raise PersonaError("persona import has no eligible records")
    with run_lock(directory):
        imports_path = directory / "imports.json"
        imports = read_json(imports_path) if imports_path.is_file() else {}
        imports[arm] = sorted(set(imports.get(arm, ())) | cells.keys())
        if credentials.contains_secret(imports):
            raise PersonaError("native arm index includes disallowed information")
        payloads = []
        for cell in expected.values():
            if cell.id not in cells:
                continue
            path = cell_path(directory, cell, arm)
            data = {
                "status": "ok",
                "arm": arm,
                "observation_date": day.isoformat(),
                "request": {"task": cell.task, "subject": cell.subject, "steps": []},
                "steps": [],
                "records": cells[cell.id],
                "traps": [],
                "cost": {"usd": None, "credits": None},
                "latency_ms": None,
            }
            if credentials.contains_secret(data):
                raise PersonaError(
                    "native arm evidence includes disallowed information"
                )
            if path.is_file() and read_json(path) != data:
                raise PersonaError(
                    "native arm already has different evidence for a cell"
                )
            payloads.append((path, data))
        for path, data in payloads:
            if not path.is_file():
                atomic_write_json(path, data)
        atomic_write_json(imports_path, imports)
    return {"arm": arm, "cells": len(cells), "records": sum(map(len, cells.values()))}
