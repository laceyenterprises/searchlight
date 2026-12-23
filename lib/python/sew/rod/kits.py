"""Load and validate the shipped research desk kits against the setup catalog."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import cache
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING

import yaml
from jsonschema import Draft202012Validator

from ..catalog import module_root
from .request import RodError

if TYPE_CHECKING:
    from .deployment import Setup

KIT_DIR = Path("catalogs/rod/kits")
ROUTES = ("endpoint", "search_writer", "agent")
DILIGENCE_LIMITS = {"quick": (1, 1), "cited": (1, 2), "verified": (2, 4)}


@dataclass(frozen=True)
class Kit:
    setups: frozenset[str] | None = None
    document: dict = field(default_factory=dict)

    @property
    def intake(self) -> dict:
        return self.document.get("intake", {})

    @property
    def sources(self) -> dict:
        return self.document.get("sources", {})

    @property
    def report_template(self) -> dict:
        return self.document.get("report_template", {})


@cache
def kit_validator() -> Draft202012Validator:
    schema = json.loads(
        files(__package__)
        .joinpath("rod-kit-v1.schema.json")
        .read_text(encoding="utf-8")
    )
    return Draft202012Validator(schema)


def validate_kit(document: object, kit_id: str, setups: Mapping[str, Setup]) -> Kit:
    error = next(kit_validator().iter_errors(document), None)
    if error is not None:
        raise RodError(f"Invalid kit {kit_id} ({error.validator}).")
    if document["id"] != kit_id:
        raise RodError(f"Kit {kit_id} must match its file name.")
    sources = document["sources"]
    if set(sources["prefer"]) & set(sources["avoid"]):
        raise RodError(f"Kit {kit_id} cannot prefer and avoid the same domain.")
    offered = set()
    for route, row in document["routes"].items():
        for key in row["setups"]:
            setup = setups.get(key)
            if setup is None or setup.route != route:
                raise RodError(
                    f"Kit {kit_id} offers {key} on the wrong or unknown route."
                )
            offered.add(key)
        for source in row["data_sources"].values():
            key = source["profile"]
            if (
                key not in row["setups"]
                or setups[key].profile.sha256 != source["sha256"]
            ):
                raise RodError(
                    f"Kit {kit_id} has a missing or mismatched profile pin for {key}."
                )
    for level, (minimum, maximum) in DILIGENCE_LIMITS.items():
        defaults = document["defaults"][level]
        if not minimum <= len(defaults) <= maximum or any(
            key not in offered or not setups[key].profile.runnable for key in defaults
        ):
            raise RodError(f"Kit {kit_id} has invalid {level} defaults.")
    required = {key for key, spec in document["intake"].items() if spec["required"]}
    if set(document["report_template"]["required_fields"]) - required:
        raise RodError(f"Kit {kit_id} report fields must be required at intake.")
    return Kit(frozenset(offered), document)


def load_kits(
    setups: Mapping[str, Setup], directory: Path | None = None
) -> dict[str, Kit]:
    folder = directory if directory is not None else module_root() / KIT_DIR
    kits = {}
    for path in sorted(folder.glob("*.yaml")):
        try:
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, yaml.YAMLError):
            raise RodError(f"Cannot read kit {path.stem}.") from None
        kits[path.stem] = validate_kit(document, path.stem, setups)
    if not kits:
        raise RodError("No research desk kits are installed.")
    return kits
