"""Research desk listener and deployment settings from the bench config."""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from ..host import HostServices, StandaloneHost, read_config, resolve_host
from .deployment import Deployment, load_deployment
from .request import RodError, finite_amount

ROLES = (
    "query_writer",
    "writer",
    "extraction",
    "verification",
    "brief",
    "judge",
    "agent",
)
_HEADER = re.compile(r"[A-Za-z0-9-]+\Z")


def _section(row, allowed, name):
    if not isinstance(row, dict) or row.keys() - set(allowed.split()):
        raise RodError(f"Invalid or unknown keys in {name}.")
    return row


def _origin(value):
    if not isinstance(value, str) or any(c.isspace() for c in value):
        return False
    try:
        parts = urlsplit(value)
        return (
            parts.scheme in {"http", "https"}
            and bool(parts.hostname)
            and parts.username is None
            and value == f"{parts.scheme}://{parts.netloc}"
            and (parts.port is None or parts.port > 0)
        )
    except ValueError:
        return False


@dataclass(frozen=True)
class DeskConfig:
    deployment: Deployment
    host: HostServices
    socket: Path | None
    port: int | None
    origins: tuple[str, ...]
    auth_mode: str
    unknown_identity: str
    identity_header: str
    secret_header: str
    secret: bytes = field(repr=False)
    worker_classes: dict
    budgets: dict


def _desk_section(env):
    return _section(
        read_config(env, strict=True).get("rod", {}),
        "profile listen allowed_origins auth kernel worker_classes budgets retention_modes byok_self_attestation",
        "rod",
    )


def _budget_defaults(section):
    budgets = _section(
        section.get("budgets", {}), "monthly_usd per_run_usd", "rod.budgets"
    )
    if not all(map(finite_amount, budgets.values())):
        raise RodError("Invalid rod budget cap.")
    return budgets


def _desk_host(profile, env):
    return StandaloneHost(env) if profile == "public" else resolve_host(env).host


def load_enrollment_config(env=None):
    env = os.environ if env is None else env
    section = _desk_section(env)
    profile = section.get("profile", "team")
    if profile not in ("team", "public"):
        raise RodError("Invalid rod profile.")
    return _desk_host(profile, env), _budget_defaults(section)


def load_config(env=None, *, profile=None):
    env = os.environ if env is None else env
    section = _desk_section(env)
    if profile is not None:
        section = {**section, "profile": profile}
    deployment = load_deployment(env, section=section)
    listen = _section(section.get("listen", {}), "socket loopback_port", "rod.listen")
    if len(listen) > 1:
        raise RodError("Configure just one desk listener.")
    socket, port = None, None
    if "socket" in listen:
        value = listen["socket"]
        if not isinstance(value, str) or not value or "\x00" in value:
            raise RodError("Invalid rod.listen.socket.")
        socket = Path(value).expanduser().absolute()
    else:
        port = listen.get("loopback_port", 8765)
        if type(port) is not int or not 0 <= port <= 65535:
            raise RodError("Invalid rod.listen.loopback_port.")
    auth = _section(
        section.get("auth", {}),
        "mode unknown_identity identity_header secret_header secret_env",
        "rod.auth",
    )
    mode = auth.get(
        "mode",
        "proxy-header+secret" if deployment.profile == "public" else "single-user",
    )
    if mode not in ("single-user", "proxy-header", "proxy-header+secret"):
        raise RodError("Invalid rod.auth.mode.")
    if deployment.profile == "public" and mode != "proxy-header+secret":
        raise RodError("The public profile requires proxy-header+secret.")
    if mode == "single-user" and socket is not None:
        raise RodError("Single-user authentication requires TCP loopback.")
    if mode == "proxy-header" and socket is None:
        raise RodError("Plain proxy-header requires a private Unix socket.")
    origins = section.get(
        "allowed_origins",
        [f"http://127.0.0.1:{port}"] if mode == "single-user" and port else [],
    )
    if not isinstance(origins, list) or not all(map(_origin, origins)):
        raise RodError("rod.allowed_origins must contain exact HTTP origins.")
    if mode != "single-user" and not origins:
        raise RodError("Proxy authentication requires rod.allowed_origins.")
    unknown = auth.get(
        "unknown_identity", "researcher" if deployment.profile == "public" else "refuse"
    )
    if unknown not in ("refuse", "researcher"):
        raise RodError("Invalid rod.auth.unknown_identity.")
    identity = auth.get("identity_header", "Tailscale-User-Login")
    secret_header = auth.get("secret_header", "X-Rod-Proxy-Secret")
    secret_env = auth.get("secret_env", "ROD_PROXY_SECRET")
    if (
        not all(
            isinstance(name, str) and _HEADER.fullmatch(name)
            for name in (identity, secret_header)
        )
        or identity.lower() == secret_header.lower()
        or not isinstance(secret_env, str)
        or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", secret_env)
    ):
        raise RodError("Invalid rod.auth header or environment variable name.")
    secret = b""
    if mode == "proxy-header+secret":
        try:
            secret = env.get(secret_env, "").encode("utf-8")
        except UnicodeError:
            pass
        if len(secret) < 32:
            raise RodError("Proxy secret must contain at least 32 UTF-8 bytes.")
    classes = _section(
        section.get("worker_classes", {}), " ".join(ROLES), "rod.worker_classes"
    )
    vendors = {setup.provider for setup in deployment.setups.values()}
    for entries in classes.values():
        if not isinstance(entries, list):
            raise RodError("Worker classes for each role must be a list.")
        for entry in entries:
            _section(entry, "class vendor", "rod.worker_classes entry")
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
    return DeskConfig(
        deployment,
        _desk_host(deployment.profile, env),
        socket,
        port,
        tuple(origins),
        mode,
        unknown,
        identity,
        secret_header,
        secret,
        classes,
        _budget_defaults(section),
    )
