"""Agent OS governed provider credentials (KEY-21), disabled by default.

When enabled for a provider, Searchlight never reads that provider's key. The
configuration is a reference only: the name of an Agent OS credential, never a
value. A provider call then runs through ``host.credential(...)``: the Agent OS
broker launches the approved ``sew.credential_child`` with the key on a private
pipe FD, the child performs exactly one allowlisted HTTPS request and writes a
key-free response for this process to read.

The key therefore never enters the Searchlight worker process, its environment,
argv, logs, call records or results. The worker only builds the request with a
fixed placeholder in the provider's auth header; the child substitutes the key
for that single header and refuses any other destination.

Enable per provider (Agent OS mode only) with either:

* ``SEW_<PROVIDER>_CREDENTIAL_LEASE=<credential-name>`` in the environment, or
* ``credential_leases: {brave: {name: <credential-name>}}`` in ``sew.yaml``
  (optional ``purpose``, ``ttl_seconds``, ``delivery``, ``child_argv``).

Direct key readers are skipped while a lease is configured. Lease refusals
never fall back to direct readers.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

PLACEHOLDER = "agent-os-credential-lease-placeholder"
SOURCE = "agent-os-credential-lease"
CHILD_MODULE = "sew.credential_child"
IDENTIFIER = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
DEFAULT_TTL_SECONDS = 60
MAX_TTL_SECONDS = 300
LEASE_STARTUP_MARGIN_SECONDS = 10
MAX_RESPONSE_BYTES = 20 * 1024 * 1024


@dataclass(frozen=True)
class GovernedProvider:
    """Where a governed key may go: one origin, fixed paths, one header."""

    origin: str
    paths: frozenset[str]
    header: str
    prefix: str = ""


GOVERNED_PROVIDERS: Mapping[str, GovernedProvider] = {
    "brave": GovernedProvider(
        origin="https://api.search.brave.com",
        paths=frozenset({"/res/v1/web/search", "/res/v1/llm/context"}),
        header="X-Subscription-Token",
    ),
    "exa": GovernedProvider(
        "https://api.exa.ai", frozenset({"/search", "/contents"}), "x-api-key"
    ),
    "firecrawl": GovernedProvider(
        "https://api.firecrawl.dev",
        frozenset({"/v2/search"}),
        "Authorization",
        "Bearer ",
    ),
    "parallel": GovernedProvider(
        "https://api.parallel.ai", frozenset({"/v1/search", "/v1/extract"}), "x-api-key"
    ),
    "perplexity": GovernedProvider(
        "https://api.perplexity.ai",
        frozenset({"/search", "/v1/context"}),
        "Authorization",
        "Bearer ",
    ),
    "tavily": GovernedProvider(
        "https://api.tavily.com",
        frozenset({"/search", "/extract"}),
        "Authorization",
        "Bearer ",
    ),
}
ORIGIN_PROVIDERS = {
    provider.origin: provider_id for provider_id, provider in GOVERNED_PROVIDERS.items()
}
ENV_KEYS = {
    provider: f"SEW_{provider.upper()}_CREDENTIAL_LEASE"
    for provider in GOVERNED_PROVIDERS
}


class GovernedCredentialError(RuntimeError):
    """Value-free refusal for governed credential configuration or delivery."""


@dataclass(frozen=True)
class LeaseConfig:
    provider_id: str
    name: str
    purpose: str = "search"
    ttl_seconds: int = DEFAULT_TTL_SECONDS
    delivery: str = "fd"
    child_argv: tuple[str, ...] = ()

    def argv_prefix(self) -> list[str]:
        return list(self.child_argv) or [sys.executable, "-m", CHILD_MODULE]


def _yaml_entry(environ: Mapping[str, str], provider_id: str) -> Any:
    from .host import read_config

    leases = read_config(environ).get("credential_leases")
    if leases is None:
        return None
    if not isinstance(leases, Mapping):
        raise GovernedCredentialError("credential_leases must be a mapping")
    return leases.get(provider_id)


def lease_config(provider_id: str, environ: Mapping[str, str]) -> LeaseConfig | None:
    """Return the reference-only lease config, or None when disabled (default)."""
    if provider_id == "parallel-web":
        provider_id = "parallel"
    if provider_id not in GOVERNED_PROVIDERS:
        return None
    raw_env = environ.get(ENV_KEYS[provider_id])
    entry = _yaml_entry(environ, provider_id) if not raw_env else {"name": raw_env}
    if entry is None:
        from .host import read_config

        migrations = read_config(environ).get("credential_migrations", {})
        if migrations is None:
            migrations = {}
        if not isinstance(migrations, Mapping):
            raise GovernedCredentialError("invalid credential migration config")
        if provider_id in migrations:
            raise GovernedCredentialError(
                "migrated provider paused; direct reader forbidden"
            )
        return None
    if isinstance(entry, str):
        entry = {"name": entry}
    if not isinstance(entry, Mapping) or not set(entry) <= {
        "name",
        "purpose",
        "ttl_seconds",
        "delivery",
        "child_argv",
    }:
        raise GovernedCredentialError(f"invalid {provider_id} credential lease config")
    name, purpose = entry.get("name"), entry.get("purpose", "search")
    ttl = entry.get("ttl_seconds", DEFAULT_TTL_SECONDS)
    delivery = entry.get("delivery", "fd")
    child_argv = entry.get("child_argv", ())
    # A reference is a credential name. A raw key pasted here is refused and
    # never echoed: the message names only the setting.
    if (
        not isinstance(name, str)
        or not IDENTIFIER.fullmatch(name)
        or not isinstance(purpose, str)
        or not IDENTIFIER.fullmatch(purpose)
        or type(ttl) is not int
        or not 0 < ttl <= MAX_TTL_SECONDS
        or delivery != "fd"
        or not isinstance(child_argv, (list, tuple))
        or any(not isinstance(arg, str) or not arg for arg in child_argv)
    ):
        raise GovernedCredentialError(f"invalid {provider_id} credential lease config")
    return LeaseConfig(provider_id, name, purpose, ttl, delivery, tuple(child_argv))


def write_private_json(path: Path, document: Mapping[str, Any]) -> None:
    write_private_text(path, json.dumps(document))


def write_private_text(path: Path, encoded: str) -> None:
    """Write encoded content to a new private file without following symlinks."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(encoded)


class LeaseUnavailable(OSError):
    """The governed delivery refused or failed; surfaces as a transport error."""


class LeaseNotSent(LeaseUnavailable):
    """The provider request was not sent."""


class LeaseRequestRefused(LeaseNotSent):
    """The local request or lease configuration must change before retrying."""


class Refused(Exception):
    """The request is outside the governed provider contract."""


def validate_request(document: Any, provider_id: str) -> dict[str, Any]:
    governed = GOVERNED_PROVIDERS.get(provider_id)
    if governed is None or not isinstance(document, dict):
        raise Refused("provider")
    if set(document) != {
        "provider",
        "method",
        "url",
        "headers",
        "json_body",
        "timeout_seconds",
    }:
        raise Refused("shape")
    if document["provider"] != provider_id or document["method"] != "POST":
        raise Refused("provider")
    if not isinstance(document["url"], str):
        raise Refused("destination")
    parts = urlsplit(document["url"])
    origin = f"{parts.scheme}://{parts.netloc}"
    if (
        origin != governed.origin
        or parts.path not in governed.paths
        or parts.username
        or parts.password
        or parts.fragment
    ):
        raise Refused("destination")
    headers = document["headers"]
    if not isinstance(headers, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) for k, v in headers.items()
    ):
        raise Refused("headers")
    carriers = [k for k, v in headers.items() if PLACEHOLDER in v]
    if (
        carriers != [governed.header]
        or headers[governed.header] != governed.prefix + PLACEHOLDER
        or sum(name.lower() == governed.header.lower() for name in headers) != 1
        or any(name.lower() == "host" or PLACEHOLDER in name for name in headers)
    ):
        raise Refused("headers")
    if (
        PLACEHOLDER in json.dumps(document["json_body"])
        or PLACEHOLDER in document["url"]
    ):
        raise Refused("placement")
    timeout = document["timeout_seconds"]
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not 0 < timeout <= 300
    ):
        raise Refused("timeout")
    return document


class LeasedTransport:
    """Runs placeholder-bearing requests through the Agent OS child launcher.

    Requests without the placeholder go to ``inner`` unchanged, so wrapping a
    provider whose lease is disabled preserves existing behavior. With no
    bound provider, the request origin selects the lease.
    """

    def __init__(
        self, inner: Any, provider_id: str | None, environ: Mapping[str, str]
    ) -> None:
        self.inner = inner
        self.provider_id = provider_id
        self.environ = environ

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Mapping[str, Any] | None,
        timeout_seconds: float,
    ):
        from .host import HostUnavailable

        if (
            PLACEHOLDER in url
            or (json_body is not None and PLACEHOLDER in json.dumps(json_body))
            or any(PLACEHOLDER in name for name in headers)
        ):
            raise LeaseRequestRefused("invalid credential placeholder placement")
        if not any(PLACEHOLDER in value for value in headers.values()):
            return self.inner.request(
                method,
                url,
                headers=headers,
                json_body=json_body,
                timeout_seconds=timeout_seconds,
            )
        provider_id = self.provider_id
        if provider_id is None:
            try:
                parts = urlsplit(url)
            except ValueError:
                raise LeaseRequestRefused("invalid credential lease destination") from None
            provider_id = ORIGIN_PROVIDERS.get(f"{parts.scheme}://{parts.netloc}")
            if provider_id is None:
                raise LeaseRequestRefused("invalid credential lease destination")
        try:
            config = lease_config(provider_id, self.environ)
        except GovernedCredentialError:
            raise LeaseRequestRefused("credential lease configuration unavailable") from None
        except HostUnavailable:
            raise LeaseNotSent("credential lease configuration unavailable") from None
        if config is None:
            raise LeaseRequestRefused("credential lease not configured")
        document = {
            "provider": config.provider_id,
            "method": method,
            "url": url,
            "headers": dict(headers),
            "json_body": json_body,
            "timeout_seconds": timeout_seconds,
        }
        try:
            validate_request(document, config.provider_id)
        except (Refused, ValueError):
            raise LeaseRequestRefused("request outside governed credential contract") from None
        return self._leased(config, document)

    def _leased(self, config: LeaseConfig, document: Mapping[str, Any]):
        from .host import get_host
        from .providers import HttpResponse

        scratch = None
        launch_started = False
        failure = None
        try:
            try:
                scratch = Path(tempfile.mkdtemp(prefix="sew-lease-"))
                os.chmod(scratch, 0o700)
                request_path = scratch / "request.json"
                response_path = scratch / "response.json"
                write_private_json(request_path, document)
                argv = config.argv_prefix() + [
                    "--provider",
                    config.provider_id,
                    "--request",
                    str(request_path),
                    "--response",
                    str(response_path),
                ]
                ttl_seconds = min(
                    MAX_TTL_SECONDS,
                    max(
                        config.ttl_seconds,
                        math.ceil(document["timeout_seconds"])
                        + LEASE_STARTUP_MARGIN_SECONDS,
                    ),
                )
                host = get_host(self.environ)
                with host.credential(
                    config.name,
                    kind="api-key",
                    purpose=config.purpose,
                    ttl_seconds=ttl_seconds,
                    delivery=config.delivery,
                ) as lease:
                    launch_started = True
                    lease.launch(argv)
            except Exception:
                # A launch or context-exit error cannot prove the child sent nothing.
                failure = LeaseUnavailable if launch_started else LeaseNotSent
            if failure is not None:
                raise failure("credential lease refused or unavailable")
            try:
                if response_path.stat().st_size > MAX_RESPONSE_BYTES:
                    raise ValueError
                reply = json.loads(response_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raise LeaseUnavailable(
                    "credential child produced no response"
                ) from None
        finally:
            if scratch is not None:
                shutil.rmtree(scratch, ignore_errors=True)
        error = reply.get("error") if isinstance(reply, Mapping) else "invalid"
        if error == "not_sent":
            raise LeaseNotSent("The credential child did not send the request.")
        if error == "timeout":
            raise TimeoutError("provider request timed out")
        if error is not None:
            raise LeaseUnavailable("credential child refused or failed")
        return HttpResponse(
            int(reply["status_code"]),
            reply.get("body"),
            dict(reply.get("headers") or {}),
        )
