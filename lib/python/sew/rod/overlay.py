"""Load operator recommendations and measured workload bounds at startup."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ..topic.artifacts import sha256
from ..topic.catalog import TopicError
from ..topic.guards import private_path
from .kits import Kit
from .request import RodError, decode_json

TokenRange = tuple[tuple[int, int], tuple[int, int]]


@dataclass(frozen=True, repr=False)
class Overlay:
    digest: str | None = None
    recommendations: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    cost_priors: Mapping[str, TokenRange] = field(default_factory=dict)


def _read_private(path: str) -> bytes:
    try:
        resolved = private_path(path)
        # Also refuse a symlink in a checkout whose target is outside it.
        lexical = Path(os.path.abspath(Path(path).expanduser()))
        for parent in lexical.parents:
            private_path(parent)
    except TopicError:
        raise RodError(
            "The research desk overlay must be outside git checkouts."
        ) from None
    try:
        if resolved.is_file():
            return resolved.read_bytes()
    except OSError:
        pass
    raise RodError("Cannot read the private research desk overlay.")


def _object(document: object, allowed: set[str]) -> dict:
    if not isinstance(document, dict) or document.keys() - allowed:
        raise RodError("Invalid private research desk overlay structure.")
    return document


def _range(document: object) -> TokenRange:
    bounds = _object(document, {"low", "high"})
    low, high = bounds.get("low"), bounds.get("high")
    if (
        not all(isinstance(pair, list) and len(pair) == 2 for pair in (low, high))
        or not all(
            type(value) is int and 0 <= value <= 2**31 - 1 for value in low + high
        )
        or sum(low) == 0
        or any(a > b for a, b in zip(low, high))
    ):
        raise RodError("Invalid private overlay token bounds.")
    return tuple(low), tuple(high)


def load_overlay(path: str, kits: Mapping[str, Kit]) -> Overlay:
    data = _read_private(path)
    try:
        document = decode_json(data)
    except (ValueError, RecursionError):
        raise RodError("Cannot read valid private overlay JSON.") from None
    document = _object(document, {"schema", "recommendations", "cost_priors"})
    if document.get("schema") != "rod-overlay/v1":
        raise RodError("The private overlay must use rod-overlay/v1.")
    recommendations = {}
    for kit, ranked in _object(document.get("recommendations", {}), set(kits)).items():
        offered = kits[kit].setups or frozenset()
        if (
            not isinstance(ranked, list)
            or any(not isinstance(key, str) or key not in offered for key in ranked)
            or len(ranked) != len(set(ranked))
        ):
            raise RodError(
                "Private overlay recommendations must rank distinct offered setups."
            )
        recommendations[kit] = tuple(ranked)
    priors = {}
    for route, row in _object(
        document.get("cost_priors", {}), {"endpoint", "agent", "search_writer"}
    ).items():
        if route == "search_writer":
            for step, bounds in _object(row, {"query_writer", "report_writer"}).items():
                priors[step] = _range(bounds)
        else:
            priors[route] = _range(row)
    return Overlay(sha256(data), recommendations, priors)
