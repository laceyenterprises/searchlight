"""Provider policy and route resolution shared by discovery and execution."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from ..catalog import module_root

BASES = {
    "per_request",
    "default_endpoint",
    "verified_header",
    "account_attested",
    "unavailable",
}


@dataclass(frozen=True)
class ZdrRule:
    basis: str
    controls: Mapping[str, object] = field(default_factory=dict)
    disabled_features: tuple[str, ...] = ()
    verification: str = "none"
    source: str = ""
    as_of: str = ""
    refusal: tuple[str, str] | None = None
    refusal_source: str | None = None


def load_registry(path: Path | None = None) -> dict[tuple[str, str | None], ZdrRule]:
    path = path or module_root() / "config" / "rod" / "zdr.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    if document["version"] != 1:
        raise ValueError("Unsupported ZDR registry version.")
    registry = {}
    for provider, parent in document["providers"].items():
        common = {key: value for key, value in parent.items() if key != "routes"}
        for route, override in [(None, {}), *parent.get("routes", {}).items()]:
            row = {**common, **override}
            if row["basis"] not in BASES or urlsplit(row["source"]).scheme != "https":
                raise ValueError("Invalid ZDR registry row.")
            if "refusal" in row:
                refusal = row["refusal"]
                if urlsplit(refusal["source"]).scheme != "https":
                    raise ValueError("A ZDR refusal requires a provider source.")
                row.update(
                    refusal=(refusal["field"], refusal["value"]),
                    refusal_source=refusal["source"],
                )
            row["disabled_features"] = tuple(row["disabled_features"])
            registry[provider, route] = ZdrRule(**row)
    return registry


def route_name(provider: str, operation: str, endpoint: str, params: Mapping) -> str:
    target = urlsplit(endpoint)
    if provider == "parallel" and operation in {"search", "extract"}:
        suffix = ".eu" if target.hostname == "eu.parallel.ai" else ""
        mode = params.get("mode", "advanced")
        return f"{operation}{suffix}.{mode}"
    if provider == "perplexity" and target.path == "/v1/agent":
        return "agent"
    return operation


def find_rule(deployment, provider: str, route: str) -> ZdrRule | None:
    return deployment.zdr.get((provider, route), deployment.zdr.get((provider, None)))


def allowed_tools(tools, disabled_features):
    blocked = tuple(disabled_features)
    if "tools" in blocked:
        return []
    return [
        tool
        for tool in tools
        if not str(tool.get("type") or tool.get("name") or "").startswith(blocked)
    ]
