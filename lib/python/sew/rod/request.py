"""Typed request input validated against the published JSON Schema."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from functools import cache
from importlib.resources import files
from pathlib import Path
from typing import Any, Literal

from jsonschema import Draft202012Validator

from ..schema import SchemaError

Route = Literal["endpoint", "search_writer", "agent"]
Diligence = Literal["quick", "cited", "verified"]
Retention = Literal["standard", "no_capture", "zdr"]
Keys = Literal["host", "byok"]
Sharing = Literal["private", "team"]


class RodError(SchemaError):
    """A research desk operation cannot proceed."""


@dataclass(frozen=True)
class Budget:
    max_usd: float
    max_model_calls: int | None = None
    deadline_minutes: float | None = None


@dataclass(frozen=True, repr=False)
class Request:
    kit: str
    routes: tuple[Route, ...]
    setups: tuple[str, ...]
    diligence: Diligence
    retention: Retention
    keys: Keys
    budget: Budget
    questions: tuple[str, ...] = ()
    topic_draft: str | None = None
    kit_fields: dict[str, Any] = field(default_factory=dict)
    publication_grade: bool = False
    sharing: Sharing = "private"
    never_send: tuple[str, ...] = ()
    zdr_self_attested: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        intake = {"kit_fields": self.kit_fields}
        if self.topic_draft is None:
            intake["questions"] = list(self.questions)
        else:
            intake["topic_draft"] = self.topic_draft
        return {
            "schema": "rod-request/v1",
            "kit": self.kit,
            "input": intake,
            "routes": list(self.routes),
            "setups": list(self.setups),
            "diligence": self.diligence,
            "publication_grade": self.publication_grade,
            "retention": self.retention,
            "keys": self.keys,
            **(
                {"zdr_self_attested": list(self.zdr_self_attested)}
                if self.keys == "byok"
                else {}
            ),
            "sharing": self.sharing,
            "never_send": list(self.never_send),
            "budget": {
                key: value
                for key, value in vars(self.budget).items()
                if value is not None
            },
        }


@cache
def request_validator(*, draft: bool = False) -> Draft202012Validator:
    schema = json.loads(
        files(__package__)
        .joinpath("rod-request-v1.schema.json")
        .read_text(encoding="utf-8")
    )
    if draft:
        for field in ("routes", "setups"):
            schema["properties"][field]["minItems"] = 0
        schema["$defs"]["questions"].update(minItems=0, items={"type": "string"})
    return Draft202012Validator(schema)


def _unique_object(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate field")
    return result


def _invalid_constant(_):
    raise ValueError("expected a JSON value")


def read_json(path: str | Path) -> Any:
    try:
        return decode_json(Path(path).read_bytes())
    except (OSError, ValueError, RecursionError):
        raise RodError("Cannot read a valid JSON document.") from None


def decode_json(data: bytes) -> Any:
    return json.loads(
        data.decode("utf-8"),
        object_pairs_hook=_unique_object,
        parse_constant=_invalid_constant,
    )


def finite_amount(value: object) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def validate_request(document: Any, *, draft: bool = False) -> Request:
    error = next(request_validator(draft=draft).iter_errors(document), None)
    if error is not None:
        # Schema paths are authored metadata. Instance paths can contain user keys.
        fields = list(error.absolute_schema_path)
        field_name = fields[1] if fields[:1] == ["properties"] else "request"
        raise RodError(f"Invalid {field_name} in rod-request/v1 ({error.validator}).")
    caps = document["budget"]
    for key in ("max_usd", "deadline_minutes"):
        if key in caps and not finite_amount(caps[key]):
            raise RodError(f"budget.{key} must be finite.")
    intake = document["input"]
    return Request(
        kit=document["kit"],
        routes=tuple(document["routes"]),
        setups=tuple(document["setups"]),
        diligence=document["diligence"],
        retention=document["retention"],
        keys=document["keys"],
        budget=Budget(**caps),
        questions=tuple(
            question for question in intake.get("questions", ()) if question.strip()
        ),
        topic_draft=intake.get("topic_draft"),
        kit_fields=dict(intake.get("kit_fields", {})),
        publication_grade=document.get("publication_grade", False),
        sharing=document.get("sharing", "private"),
        never_send=tuple(document.get("never_send", ())),
        zdr_self_attested=tuple(document.get("zdr_self_attested", ())),
    )


def load_request(path: str | Path) -> Request:
    return validate_request(read_json(path))
