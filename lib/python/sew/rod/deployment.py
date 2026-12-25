"""Offline inputs to research desk compatibility and pricing."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Literal

from ..cost_model import PriceTable, load_price_table
from ..host import read_config
from ..insight.catalog import Profile, load_profiles
from .kits import Kit, load_kits
from .overlay import Overlay, load_overlay
from .request import Retention, RodError, Route
from .zdr import ZdrRule, load_registry, route_name

RETENTION_MODES = ("standard", "no_capture", "zdr")
# Roles in `rod.worker_classes`. `query_writer` also covers topic expansion.
ROLES = (
    "query_writer",
    "writer",
    "extraction",
    "verification",
    "brief",
    "judge",
    "agent",
)
# Native harnesses whose collection cells run as work units (PNB-08, ROD-09).
UNIT_HARNESSES = frozenset({"claude-code", "codex", "grok"})


@dataclass(frozen=True)
class ModelRoute:
    provider: str
    model: str
    route: str = "model"
    execution: Literal["api", "pool", "subscription"] = "api"


@dataclass(frozen=True)
class WorkerClass:
    name: str
    vendor: str


@dataclass(frozen=True)
class PoolRoute:
    """The single worker class and model one team-mode unit runs on."""

    role: str
    worker_class: WorkerClass
    model: str

    @property
    def model_route(self) -> ModelRoute:
        return ModelRoute(self.worker_class.vendor, self.model, execution="pool")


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
        "grok-native": "xai",
    }.get(provider, provider)
    route = (
        "agent"
        if profile.harness
        else "endpoint"
        if profile.kind == "answer"
        else "search_writer"
    )
    return Setup(
        profile,
        route,
        provider,
        route_name(provider, profile.operation, profile.endpoint, profile.params),
        "subscription" if profile.harness else "api",
    )


def _setups() -> dict[str, Setup]:
    return {
        key: _setup(profile)
        for key, profile in load_profiles(include_variants=True).items()
    }


@dataclass(frozen=True)
class Attestation:
    provider: str
    account: str
    attested_by: str = ""
    attested_at: str = ""
    revoked: bool = False
    note: str = ""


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
    worker_classes: Mapping[str, tuple[WorkerClass, ...]] = field(default_factory=dict)
    # Admin model defaults by role and worker class (ROD-05).
    model_defaults: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    zdr: Mapping[tuple[str, str | None], ZdrRule] = field(default_factory=load_registry)
    host_accounts: Mapping[str, str] = field(default_factory=dict)
    host_account_keys: Mapping[str, str] = field(default_factory=dict, repr=False)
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


def pooled(deployment: Deployment, retention: str, keys: str) -> bool:
    """Whether a run's model roles go to the host kernel as work units.

    No capture and ZDR stay on Local API routes, and BYOK keys never leave the
    desk process, so those runs use the setup and the Local model defaults.
    """
    return deployment.kernel != "local" and retention == "standard" and keys == "host"


def unit_agent(setup: Setup) -> bool:
    return setup.profile.harness in UNIT_HARNESSES and not setup.profile.query_variant


def worker_class(
    deployment: Deployment,
    role: str,
    *,
    vendor: str | None = None,
    other_than: str | None = None,
    exclude_class: str | None = None,
) -> WorkerClass | None:
    return next(
        (
            entry
            for entry in deployment.worker_classes.get(role, ())
            if (vendor is None or entry.vendor == vendor)
            and (other_than is None or entry.vendor != other_than)
            and entry.name != exclude_class
        ),
        None,
    )


def _class_default(deployment: Deployment, role: str, vendor: str) -> str | None:
    """The desk's built-in model for the role, else for the class's vendor."""
    own = {
        "query_writer": (deployment.query_writer, deployment.expansion),
        "judge": deployment.judges,
    }.get(role, (deployment.writer,))
    built_in = (
        *own,
        deployment.writer,
        deployment.query_writer,
        deployment.expansion,
        *deployment.judges,
    )
    return next((route.model for route in built_in if route.provider == vendor), None)


def pool_route(
    deployment: Deployment,
    role: str,
    *,
    judge: str = "primary",
    vendor: str | None = None,
    pinned: str | None = None,
    defaults: Mapping[str, Mapping[str, str]] | None = None,
) -> PoolRoute:
    """Choose one worker class for a unit and the model it carries.

    The primary judge uses the first `judge` entry and the agreement judge the
    first distinct class from another vendor. An agent unit uses the `agent` entry of its
    setup's vendor. Other roles use their first entry. The model is the admin
    default for that role and class, else the class default: the setup's pin
    for an agent, otherwise the desk's built-in model of that vendor.
    """
    if role == "judge" and judge == "agreement" and vendor is None:
        primary = worker_class(deployment, "judge")
        entry = primary and worker_class(
            deployment, "judge", other_than=primary.vendor, exclude_class=primary.name
        )
        if entry is None:
            raise RodError(
                "Publication grade in team mode needs judge worker classes from two vendors."
            )
    else:
        entry = worker_class(deployment, role, vendor=vendor)
        if entry is None:
            raise RodError(
                f"Team mode needs an agent worker class for {vendor}."
                if role == "agent"
                else f"Team mode needs a {role} worker class."
            )
    configured = (deployment.model_defaults if defaults is None else defaults).get(
        role, {}
    )
    model = (
        configured.get(entry.name)
        or pinned
        or (None if role == "agent" else _class_default(deployment, role, entry.vendor))
    )
    if not model:
        raise RodError(
            f"Set an admin model default for the {role} worker class {entry.name}."
        )
    return PoolRoute(role, entry, model)


def local_judges(deployment: Deployment) -> tuple[ModelRoute, ...]:
    if not deployment.judges:
        return ()
    first, *others = deployment.judges
    second = next((judge for judge in others if judge.provider != first.provider), None)
    return (first, second) if second is not None else (first,)


def judge_routes(deployment: Deployment, retention: str, keys: str):
    """The primary and agreement judge models a run would use."""
    if not pooled(deployment, retention, keys):
        return local_judges(deployment)
    routes = []
    for judge in ("primary", "agreement"):
        try:
            routes.append(pool_route(deployment, "judge", judge=judge).model_route)
        except RodError:
            break
    return tuple(routes)


def _worker_classes(config: dict, setups: Mapping[str, Setup]) -> dict:
    classes = config.get("worker_classes", {})
    if not isinstance(classes, dict) or classes.keys() - set(ROLES):
        raise RodError("Invalid or unknown keys in rod.worker_classes.")
    vendors = {setup.provider for setup in setups.values()}
    result = {}
    class_vendors: dict[str, str] = {}
    for role, entries in classes.items():
        if not isinstance(entries, list):
            raise RodError("Worker classes for each role must be a list.")
        for entry in entries:
            if not isinstance(entry, dict) or entry.keys() - {"class", "vendor"}:
                raise RodError("Invalid or unknown keys in rod.worker_classes entry.")
            name, vendor = entry.get("class"), entry.get("vendor")
            if (
                not isinstance(name, str)
                or not name.strip()
                or not isinstance(vendor, str)
                or vendor not in vendors
            ):
                raise RodError(
                    "Worker classes require a class and a canonical provider vendor."
                )
            if class_vendors.setdefault(name, vendor) != vendor:
                raise RodError(f"Worker class {name} has conflicting vendor assignments.")
        result[role] = tuple(
            WorkerClass(entry["class"], entry["vendor"]) for entry in entries
        )
    return result


def load_deployment(
    env: Mapping[str, str] | None = None, *, section: dict | None = None
) -> Deployment:
    env = os.environ if env is None else env
    config = read_config(env).get("rod", {}) if section is None else section
    if not isinstance(config, dict):
        raise RodError("rod configuration must be an object.")
    profile = config.get("profile", "team")
    kernel = config.get("kernel", "local")
    retention_modes = config.get("retention_modes", list(RETENTION_MODES))
    self_attestation = config.get("byok_self_attestation", True)
    if profile not in ("team", "public") or kernel not in ("local", "host", "command"):
        raise RodError("Invalid rod profile or kernel.")
    if profile == "public" and kernel != "local":
        raise RodError("The public profile requires the Local kernel.")
    if not isinstance(retention_modes, list) or not all(
        mode in RETENTION_MODES for mode in retention_modes
    ):
        raise RodError("Invalid rod.retention_modes.")
    if not isinstance(self_attestation, bool):
        raise RodError("rod.byok_self_attestation must be a boolean.")
    setups = _setups()
    deployment = Deployment(
        setups=setups,
        worker_classes=_worker_classes(config, setups),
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
