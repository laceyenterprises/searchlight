"""Offline inputs to research desk compatibility and pricing."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Literal
from urllib.parse import urlsplit

from ..cost_model import PriceTable, load_price_table
from ..host import read_config
from ..insight.catalog import Profile, load_profiles
from .kits import Kit, load_kits
from .overlay import Overlay, load_overlay
from .request import Retention, RodError, Route

RETENTION_MODES = ("standard", "no_capture", "zdr")


@dataclass(frozen=True)
class ModelRoute:
    provider: str
    model: str
    route: str = "model"
    execution: Literal["api", "pool", "subscription"] = "api"


@dataclass(frozen=True)
class Setup:
    profile: Profile
    route: Route
    provider: str
    provider_route: str
    execution: Literal["api", "pool", "subscription"]


def _setup(profile: Profile) -> Setup:
    provider = profile.credential or profile.arm
    provider = {
        "parallel-web": "parallel",
        "brave-answers": "brave",
        "gemini-platform": "gemini",
    }.get(provider, provider)
    route = (
        "agent"
        if profile.harness
        else "endpoint"
        if profile.kind == "answer"
        else "search_writer"
    )
    provider_route = profile.operation
    if provider == "parallel" and profile.operation in {"search", "extract"}:
        region = (
            ".eu" if urlsplit(profile.endpoint).hostname == "api.eu.parallel.ai" else ""
        )
        provider_route += f"{region}.{profile.params.get('mode', 'advanced')}"
    return Setup(
        profile,
        route,
        provider,
        provider_route,
        "subscription" if profile.harness else "api",
    )


def _setups() -> dict[str, Setup]:
    return {
        key: _setup(profile)
        for key, profile in load_profiles(include_variants=True).items()
    }


@dataclass(frozen=True)
class ZdrRule:
    basis: Literal[
        "per_request",
        "default_endpoint",
        "verified_header",
        "account_attested",
        "unavailable",
    ]
    controls: Mapping[str, object] = field(default_factory=dict)
    disabled_features: tuple[str, ...] = ()


@dataclass(frozen=True)
class Attestation:
    provider: str
    account: str
    attested_by: str = ""
    attested_at: str = ""
    revoked: bool = False


@dataclass(frozen=True)
class Deployment:
    setups: Mapping[str, Setup] = field(default_factory=_setups)
    kits: Mapping[str, Kit] = field(default_factory=dict)
    prices: PriceTable = field(default_factory=load_price_table)
    profile: Literal["team", "public"] = "team"
    team_mode: bool = False
    kernel: Literal["local", "host", "command"] = "local"
    retention_modes: tuple[Retention, ...] = RETENTION_MODES
    byok_self_attestation: bool = True
    disabled_providers: frozenset[str] = frozenset()
    pool_agents: frozenset[str] = frozenset()
    zdr: Mapping[tuple[str, str | None], ZdrRule] = field(default_factory=dict)
    host_accounts: Mapping[str, str] = field(default_factory=dict)
    attestations: tuple[Attestation, ...] = ()
    writer: ModelRoute = ModelRoute("anthropic", "claude-sonnet-5-5")
    query_writer: ModelRoute = ModelRoute("openai", "gpt-6-sol")
    expansion: ModelRoute = ModelRoute("openai", "gpt-6-sol")
    judges: tuple[ModelRoute, ...] = (
        ModelRoute("anthropic", "claude-opus-5-5"),
        ModelRoute("openai", "gpt-6.2-sol"),
    )
    reference_tier: ModelRoute | None = None
    overlay: Overlay = field(default_factory=Overlay, repr=False)

    def __post_init__(self) -> None:
        if not self.kits:
            object.__setattr__(self, "kits", load_kits(self.setups))


def load_deployment(env: Mapping[str, str] | None = None) -> Deployment:
    env = os.environ if env is None else env
    config = read_config(env).get("rod", {})
    if not isinstance(config, dict):
        raise RodError("rod configuration must be an object.")
    profile = config.get("profile", "team")
    kernel = config.get("kernel", "local")
    retention_modes = config.get("retention_modes", list(RETENTION_MODES))
    self_attestation = config.get("byok_self_attestation", True)
    if profile not in ("team", "public") or kernel not in ("local", "host", "command"):
        raise RodError("Invalid rod profile or kernel.")
    if not isinstance(retention_modes, list) or not all(
        mode in RETENTION_MODES for mode in retention_modes
    ):
        raise RodError("Invalid rod.retention_modes.")
    if not isinstance(self_attestation, bool):
        raise RodError("rod.byok_self_attestation must be a boolean.")
    deployment = Deployment(
        profile=profile,
        team_mode=profile == "team"
        and (env.get("SEW_MODE") == "agent-os" or kernel != "local"),
        kernel=kernel,
        retention_modes=tuple(retention_modes),
        byok_self_attestation=self_attestation,
    )
    if overlay_path := env.get("SEW_ROD_OVERLAY"):
        deployment = replace(
            deployment, overlay=load_overlay(overlay_path, deployment.kits)
        )
    return deployment
