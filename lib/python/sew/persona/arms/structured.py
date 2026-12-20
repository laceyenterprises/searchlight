"""Offline-testable executors for the structured persona arms."""

from __future__ import annotations

import json
import logging
import math
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Protocol
from uuid import uuid4

from ...async_poll import is_valid_async_run_handle
from ...domain_surfaces import resolve_domain_surface
from ...insight.catalog import KEY_SLOTS, credit_reservation_rate
from ...insight.run import send_http_request
from ...meter_pricing import measured_spend
from ...providers import (
    CredentialResolver,
    ExaProvider,
    HttpResponse,
    HttpTransport,
    ProviderRequest,
)
from ..catalog import TASK_FAMILIES, TargetOrg
from ..policy import OptOuts, PersonaError, PublicAccount, normalize_handle
from .records import (
    ArmResult,
    Cost,
    Evidence,
    TrapHit,
    account_url,
    count,
    handle,
    label,
    obj,
    opted_out,
    post_link,
    profile,
    rows,
    web_parts,
)

EXA_PEOPLE = "exa.people"
FIRECRAWL_STRUCTURED = "firecrawl.structured"
PARALLEL_TASK = "parallel.task"
STRUCTURED_ARMS = frozenset({EXA_PEOPLE, FIRECRAWL_STRUCTURED, PARALLEL_TASK})

_LOGGER = logging.getLogger(__name__)
_EXA_MAX_USD = 0.027  # Auto, ten page summaries, with room for an extra content view.
_PARALLEL_USD = (
    0.025  # Core Task, fixed published tariff. Status and result GETs are free.
)
_FIRECRAWL_URL = "https://api.firecrawl.dev/v2/scrape"
_PARALLEL_URL = "https://api.parallel.ai/v1/tasks/runs"
# A POST rejected before processing can release its reservation when no receipt
# was reported. Timeouts and other ambiguous failures retain the estimate.
_REJECTED_POST = frozenset({400, 401, 403, 404, 405, 422, 429})
_PUBLIC_ONLY = "Use only public professional evidence. Omit unknown fields, contact information and personal details."
_PROFILE_FIELDS = {
    "source_url": "string",
    "handle": "string",
    "name": "string",  # Used transiently to apply name opt-outs.
    "followers": "integer",
    "as_of": "string",
    "public_professional": "boolean",
}
_POST_FIELDS = {
    "source_url": "string",
    "author_handle": "string",
    "author_url": "string",
    "published_on": "string",
    "is_repost": "boolean",
    "is_quote": "boolean",
    "is_reply": "boolean",
    "in_reply_to": "string",
    "reactions": "integer",
    "comments": "integer",
    "views": "integer",
    "format": "string",
}
METHOD_VERSION = 2
_PUBLISHED_ON = "Use an ISO 8601 date-time when the page shows one, otherwise a date."


class Ledger(Protocol):
    def reserve(self, arm: str, usd: float) -> bool: ...

    def settle(
        self, arm: str, reserved: float, usd: float, *, credits: float | None = None
    ) -> None: ...


# One Parallel task run may poll for this long before the arm gives up.
PARALLEL_POLL_SECONDS = 300


class ArmError(PersonaError):
    """A structured call or its declared configuration could not be used.

    ``stage`` and ``timeout_seconds`` are content-free detail for the saved step:
    where the call failed (``search``, ``post_step``, ``extract``, ``poll`` or
    ``timeout``) and, for a timeout, the limit that elapsed. An error raised
    before any request leaves ``stage`` unset. ``provider_response`` marks an
    HTTP error status.
    """

    def __init__(
        self, message, *, stage=None, timeout_seconds=None, provider_response=False
    ):
        super().__init__(message)
        self.persona_stage = stage
        self.timeout_seconds = timeout_seconds
        self.provider_response = provider_response


@dataclass(frozen=True)
class ArmCell:
    task: str
    subject: str
    observed_on: date
    objective: str = ""
    account: PublicAccount | None = None
    organization: TargetOrg | None = None
    optouts: OptOuts = field(default_factory=OptOuts)
    on_withdrawn: Callable[[str, str | None], None] | None = None
    metrics_names: bool = False
    method_version: int = METHOD_VERSION


@dataclass(frozen=True)
class AlexandriaTool:
    """One approved Find Tools contract projected onto public persona fields.

    `fields` maps persona field names to dotted paths in a provider row. A blank
    `rows_path` means the tool payload itself contains the row or row array.
    Post tools must map `is_quote` and configure a provider row limit.
    Map `repost_of` alone only when the provider omits that marker on originals.
    `max_credits` bounds the selected inputs, including any per-record charges.
    """

    provider: str
    capability: str
    identity_option: str
    fields: Mapping[str, str]
    max_credits: int
    rows_path: str = ""
    limit_option: str | None = None
    limit: int = 50

    def call(self, platform: str, account_handle: str) -> dict:
        if (
            not self.provider
            or not self.capability
            or type(self.max_credits) is not int
            or self.max_credits <= 0
        ):
            raise ArmError(
                "Alexandria requires a catalogued tool with a positive credit bound"
            )
        if self.identity_option in {"url", "profile_url", "linkedin_url", "profileUrl"}:
            identity = account_url(platform, account_handle)
        elif self.identity_option in {
            "handle",
            "username",
            "screen_name",
            "screenName",
            "slug",
            "vanityName",
        }:
            identity = account_handle
        else:
            raise ArmError("unsupported Alexandria account option")
        options = {self.identity_option: identity}
        if self.limit_option is not None:
            if (
                self.limit_option not in {"limit", "count", "max_results", "maxResults"}
                or not 1 <= self.limit <= 50
            ):
                raise ArmError("unsupported Alexandria row limit")
            options[self.limit_option] = self.limit
        return {
            "provider": self.provider,
            "capability": self.capability,
            "options": options,
        }

    def project(self, payload: object, kind: str, platform: str) -> list[Mapping]:
        items = _at(payload, self.rows_path) if self.rows_path else payload
        if isinstance(items, Mapping):
            items = [items]
        allowed = (
            _PROFILE_FIELDS
            if kind == "profiles"
            else {**_POST_FIELDS, "repost_of": "string", "theme": "string"}
        )
        projected = []
        for item in rows(items):
            row = {
                key: _at(item, path)
                for key, path in self.fields.items()
                if key in allowed
            }
            if "repost_of" in row and "is_repost" not in row:
                row["is_repost"] = bool(row["repost_of"])
            if (
                kind == "profiles"
                and not row.get("source_url")
                and (account_handle := handle(row.get("handle")))
            ):
                row["source_url"] = account_url(platform, account_handle)
            projected.append(row)
        return projected


def _at(value: object, path: str) -> object:
    for part in path.split("."):
        value = obj(value).get(part)
    return value


def _schema(
    groups: Mapping[str, Mapping[str, str]], method_version: int = METHOD_VERSION
) -> dict:
    return {
        "type": "object",
        "properties": {
            name: {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        field: (
                            {"type": kind, "description": _PUBLISHED_ON}
                            if field == "published_on" and method_version >= 2
                            else {"type": kind}
                        )
                        for field, kind in fields.items()
                    },
                    "required": ["source_url"],
                    "additionalProperties": False,
                },
            }
            for name, fields in groups.items()
        },
        "required": list(groups),
        "additionalProperties": False,
    }


def _groups(task: str) -> dict[str, Mapping[str, str]]:
    if task == "discovery":
        return {"profiles": _PROFILE_FIELDS}
    if task == "metrics":
        return {"profiles": _PROFILE_FIELDS, "posts": _POST_FIELDS}
    if task == "content":
        return {"posts": {**_POST_FIELDS, "theme": "string"}}
    if task == "org_signals":
        return {
            "openings": {
                "source_url": "string",
                "annual_pay_min_usd": "integer",
                "annual_pay_max_usd": "integer",
                "experience_years_min": "integer",
                "recurring_ask": "string",
            }
        }
    if task == "communities":
        return {
            "communities": {
                "source_url": "string",
                "members": "integer",
                "conversation": "string",
                "hashtag": "string",
            }
        }
    raise ArmError("no structured schema for this persona task")


def _brief(cell: ArmCell) -> str:
    subject = cell.objective
    if cell.account:
        subject = (
            f"The exact account is {account_url(cell.account.platform, cell.account.handle)}. "
            + subject
        )
    if cell.organization:
        boards = ", ".join(
            f"{board.provider} / {board.id}" for board in cell.organization.job_boards
        )
        subject = f"Find matching openings at {cell.organization.name} on these job boards: {boards}. {subject}"
    elif not subject:
        subject = f"Subject: {cell.subject}."
    return (
        f"Task: {cell.task}. Observation date: {cell.observed_on.isoformat()}. {_PUBLIC_ONLY} "
        "Cite each profile, original post, community or open job at its own URL. "
        "Report the exact profile and author handles. For a feed, return up to 50 recent posts with their "
        "dates, public engagement counts and media format. Mark reposts, quotes and replies explicitly. "
        "Set is_repost and is_quote to false only when the post is neither a repost nor a quote. "
        + (
            f"For published_on, {_PUBLISHED_ON} "
            if cell.method_version >= 2 and cell.task in {"metrics", "content"}
            else ""
        )
        + subject
    )


def _job_url(value: object, organization: TargetOrg) -> str | None:
    host, path = web_parts(value)
    for board in organization.job_boards:
        slug = re.escape(board.id)
        if board.provider == "greenhouse" and host in {
            "job-boards.greenhouse.io",
            "boards.greenhouse.io",
        }:
            pattern = rf"/{slug}/jobs/[0-9]+"
        elif board.provider == "ashby" and host == "jobs.ashbyhq.com":
            pattern = rf"/{slug}/[0-9a-f-]{{36}}"
        elif board.provider == "lever" and host in {
            "jobs.lever.co",
            "jobs.eu.lever.co",
        }:
            pattern = rf"/{slug}/[0-9a-f-]{{36}}"
        else:
            continue
        if re.fullmatch(pattern, path, re.IGNORECASE):
            return f"https://{host}{path.lower()}"
    return None


def _cited(
    output: Mapping, group: str, canonical: Callable[[object], str | None]
) -> list[Mapping]:
    citations: dict[int, set[str]] = {}
    for basis in rows(output.get("basis")):
        match = re.fullmatch(
            rf"{group}\.([0-9]{{1,6}})(?:\.[\w-]+)*", str(basis.get("field"))
        )
        if match:
            urls = citations.setdefault(int(match[1]), set())
            urls.update(
                url
                for cite in rows(basis.get("citations"))
                if (url := canonical(cite.get("url")))
            )
    # Preserve original array indices even when a malformed row is dropped.
    items = obj(output.get("content")).get(group)
    return (
        [
            item
            for i, item in enumerate(items)
            if isinstance(item, Mapping)
            and canonical(item.get("source_url")) in citations.get(i, ())
        ]
        if isinstance(items, list)
        else []
    )


def _canonical_social(value: object) -> str | None:
    found = profile(value) or post_link(value)
    return found[2] if found else None


def _community_url(value: object) -> str | None:
    host, path = web_parts(value)
    if host == "reddit.com":
        match = re.fullmatch(
            r"(/r/[A-Za-z0-9_]+)(?:(/comments/[A-Za-z0-9]+)(?:/[A-Za-z0-9_%-]+)?)?",
            path,
        )
        if match:
            canonical = match[1] + (match[2] or "")
            return f"https://www.reddit.com{canonical.lower()}"
    if host in {"x.com", "twitter.com"} and re.fullmatch(
        r"/hashtag/\w+", path, re.ASCII
    ):
        return f"https://x.com{path.lower()}"
    if host == "github.com" and re.fullmatch(
        r"/[\w.-]+/[\w.-]+/discussions(?:/\d+)?", path, re.ASCII
    ):
        return f"https://github.com{path.lower()}"
    return None


def _poll_timeout():
    return ArmError(
        "Parallel task timed out",
        stage="timeout",
        timeout_seconds=PARALLEL_POLL_SECONDS,
    )


class StructuredArms:
    """Execute a cell with injected transport, credentials and spend accounting.

    The caller supplies the reviewed Alexandria contracts keyed by (platform,
    "profiles" or "posts"). The run layer owns approval and persistence of cells.
    """

    def __init__(
        self,
        *,
        transport: HttpTransport,
        resolver: CredentialResolver,
        ledger: Ledger,
        firecrawl_tools: Mapping[tuple[str, str], AlexandriaTool] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        request_allowed: Callable[[], None] | None = None,
    ) -> None:
        self.transport = transport
        self.resolver = resolver
        self.ledger = ledger
        self.firecrawl_tools = dict(firecrawl_tools or {})
        self.sleep, self.clock = sleep, clock
        self.request_allowed = request_allowed

    def execute(self, arm: str, cell: ArmCell) -> ArmResult:
        if arm not in STRUCTURED_ARMS or cell.task not in TASK_FAMILIES:
            raise ArmError("unknown structured persona arm or task")
        if cell.optouts.matches_name(cell.subject):
            return ArmResult()
        if cell.task in {"metrics", "content"}:
            if not cell.account:
                raise ArmError("a metrics or content cell requires a public account")
            platform = cell.account.platform.strip().lower()
            platform = "x" if platform == "twitter" else platform
            account_handle = normalize_handle(cell.account.handle, "cell account")
            if opted_out(cell.optouts, platform, account_handle):
                return ArmResult()
            if not account_url(platform, account_handle):
                raise ArmError("unsupported public account")
            cell = replace(
                cell,
                account=replace(cell.account, platform=platform, handle=account_handle),
            )
        evidence = Evidence(
            cell.task,
            cell.subject,
            cell.observed_on,
            arm,
            cell.optouts,
            cell.account,
            cell.on_withdrawn,
            metrics_names=cell.metrics_names,
            keep_publish_time=cell.method_version >= 2,
        )
        if arm == EXA_PEOPLE and cell.task in {"discovery", "metrics", "content"}:
            return self._exa(cell, evidence)
        if arm == FIRECRAWL_STRUCTURED and cell.task in {"metrics", "content"}:
            return self._firecrawl(cell, evidence)
        if arm == PARALLEL_TASK:
            return self._parallel(cell, evidence)
        raise ArmError("structured persona arm does not support this task")

    def _get(
        self,
        url: str,
        headers: Mapping,
        *,
        deadline: float,
    ) -> Mapping:
        for attempt in range(3):
            if self.request_allowed:
                self.request_allowed()
            remaining = deadline - self.clock()
            if remaining <= 0:
                raise _poll_timeout()
            request_limit = min(30, remaining)
            response, error = send_http_request(
                self.transport,
                "GET",
                url,
                headers,
                None,
                timeout=request_limit,
                sleep=self.sleep,
                retries=0,
            )
            if response is not None and not (
                response.status_code in {408, 429} or response.status_code >= 500
            ):
                break
            if attempt < 2:
                self.sleep(min(2**attempt, max(0, deadline - self.clock())))
        received_result = response is not None and 200 <= response.status_code < 300
        if not received_result and deadline - self.clock() <= 0:
            raise _poll_timeout()
        return self._response_body(
            response, error, stage="poll", request_limit=request_limit
        )

    @staticmethod
    def _response_body(
        response: HttpResponse | None,
        error: str | None,
        *,
        stage: str,
        request_limit: float,
    ) -> Mapping:
        if response is None:
            if error == "timeout":
                raise ArmError(
                    "structured provider timeout",
                    stage="timeout",
                    timeout_seconds=request_limit,
                )
            raise ArmError(f"structured provider {error}", stage=stage)
        if not 200 <= response.status_code < 300:
            raise ArmError(
                f"structured provider HTTP {response.status_code}",
                stage=stage,
                provider_response=True,
            )
        if not isinstance(response.body, Mapping):
            raise ArmError("structured provider returned invalid JSON", stage=stage)
        return response.body

    def _paid_request(
        self,
        arm: str,
        bound: float,
        url: str,
        headers: Mapping,
        body: Mapping,
        *,
        finish: Callable[[Mapping], Mapping] | None = None,
    ) -> tuple[Mapping, Cost]:
        firecrawl = body if arm == FIRECRAWL_STRUCTURED else None
        cost = Cost(bound, None, "estimate")
        if not self.ledger.reserve(arm, bound):
            raise ArmError("structured call exceeds the spend budget")
        request_limit = 30
        try:
            if self.request_allowed:
                try:
                    self.request_allowed()
                except Exception:
                    cost = Cost(0.0, None, "rejected")
                    raise
            response, error = send_http_request(
                self.transport,
                "POST",
                url,
                headers,
                body,
                timeout=request_limit,
                sleep=self.sleep,
                retries=0,
            )
            if response is not None:
                if response.status_code in _REJECTED_POST:
                    cost = Cost(0.0, None, "rejected")
                cost = self._cost(obj(response.body), cost, firecrawl=firecrawl)
            reply = self._response_body(
                response, error, stage="search", request_limit=request_limit
            )
            if finish is not None:
                reply = finish(reply)
                if cost.basis == "estimate":
                    cost = replace(cost, basis="tariff")
                cost = self._cost(reply, cost)
        finally:
            if cost.usd > bound + 1e-9:
                cost = replace(cost, basis="measured_overrun")
                _LOGGER.warning("%s provider charged above its reservation", arm)
            # Readers of the durable ledger can reconcile a pending estimate later.
            record_charge = getattr(self.ledger, "record_charge", None)
            if record_charge is not None:
                record_charge(cost)
            else:
                self.ledger.settle(arm, bound, cost.usd, credits=cost.credits)
        return reply, cost

    @staticmethod
    def _cost(
        body: Mapping, fallback: Cost, *, firecrawl: Mapping | None = None
    ) -> Cost:
        spend = measured_spend(
            [body], server="firecrawl" if firecrawl else None, arguments=firecrawl
        )
        # A response can supply both USD and credit units. Keep both when available.
        credits = obj(spend.get("provider_units")).get(
            "credits_used", obj(body.get("usage")).get("credits")
        )
        usd = obj(spend.get("provider_cost")).get("total")
        if (
            type(credits) not in (int, float)
            or not math.isfinite(credits)
            or credits < 0
        ):
            credits = fallback.credits
        if usd is None and firecrawl and credits is not None:
            usd = credits * credit_reservation_rate("firecrawl")
        if usd is None or not math.isfinite(usd):
            return replace(fallback, credits=credits)
        return Cost(usd, credits, "measured")

    @staticmethod
    def _without_secret(result: ArmResult, key: str) -> ArmResult:
        result.records[:] = [
            record
            for record in result.records
            if key not in record.source_url
            and (not isinstance(record.value, str) or key not in record.value)
        ]
        return result

    def _exa(self, cell: ArmCell, evidence: Evidence) -> ArmResult:
        adapter = ExaProvider()
        surface = resolve_domain_surface(
            "exa",
            "entity_resolution",
            adapter.capabilities,
            context={"exa_category": "people"},
        )
        if surface.generic_surface:
            raise ArmError("Exa people category is unavailable")
        groups = _groups(cell.task)
        schema = _schema(groups, cell.method_version)
        if "profiles" in groups:
            # The search result itself is the profile citation.
            schema["properties"]["profiles"]["items"]["required"] = []
        request = ProviderRequest(
            "search",
            "persona",
            query=(
                account_url(cell.account.platform, cell.account.handle)
                if cell.account
                else cell.objective or cell.subject
            ),
            options=surface.apply(
                {
                    "num_results": 10,
                    "contents": {
                        "summary": {
                            "query": _brief(cell)
                            + " Extract only fields supported by this result.",
                            "schema": schema,
                        }
                    },
                }
            ),
        )
        key, _ = self.resolver.resolve(KEY_SLOTS["EXA_API_KEY"])
        url, headers, body = adapter.build_http_request(
            request, key, endpoint=surface.endpoint
        )
        response, cost = self._paid_request(
            EXA_PEOPLE, _EXA_MAX_USD, url, headers, body
        )
        result = ArmResult(cost=cost)
        posts = []
        for item in rows(response.get("results")):
            summary = item.get("summary")
            if isinstance(summary, str):
                try:
                    summary = json.loads(summary)
                except (ValueError, RecursionError):
                    continue
            if "posts" in groups:
                posts.extend(rows(obj(summary).get("posts")))
            if "profiles" in groups:
                result_url = item.get("url")
                result_profile = profile(result_url)
                # Metrics may surface a post whose URL identifies its author.
                if result_profile is None and cell.task == "metrics":
                    linked = post_link(result_url)
                    if linked is not None:
                        platform, author, _ = linked
                        if author is not None:
                            result_profile = profile(account_url(platform, author))
                for row in rows(obj(summary).get("profiles")):
                    source_url = row.get("source_url")
                    source_profile = profile(source_url)
                    if result_profile is None:
                        # An authorless result cannot corroborate the metric,
                        # even when the extracted citation names the target.
                        if (
                            cell.account
                            and source_profile
                            and source_profile[:2]
                            != (
                                cell.account.platform,
                                cell.account.handle,
                            )
                        ):
                            result.traps.append(
                                TrapHit("identity_mismatch", "followers")
                            )
                        continue
                    if source_url is not None and source_profile != result_profile:
                        result.traps.append(TrapHit("identity_mismatch", "followers"))
                        continue
                    result.extend(
                        evidence.profiles(
                            [{**row, "source_url": source_url or result_url}]
                        )
                    )
        result.extend(evidence.posts(posts))
        return self._without_secret(result, key)

    def _firecrawl(self, cell: ArmCell, evidence: Evidence) -> ArmResult:
        assert cell.account is not None
        platform, account_handle = cell.account.platform, cell.account.handle
        if platform not in {"linkedin", "x"}:
            raise ArmError("Alexandria supports LinkedIn and X accounts")
        kinds = tuple(_groups(cell.task))
        tools = [self.firecrawl_tools.get((platform, kind)) for kind in kinds]
        if any(tool is None for tool in tools):
            raise ArmError("missing approved Alexandria profile or posts contract")
        post_tool = self.firecrawl_tools[platform, "posts"]
        if not post_tool.fields.get("is_quote"):
            raise ArmError("Alexandria posts contract must map is_quote")
        if not post_tool.limit_option or not post_tool.limit_option.strip():
            raise ArmError("Alexandria posts contract requires a row limit")
        selected = [
            (kind, tool, tool.call(platform, account_handle))
            for kind, tool in zip(kinds, tools)
            if tool is not None
        ]
        options = {"alexandria": [call for _, _, call in selected]}
        bound = (
            sum(tool.max_credits for _, tool, _ in selected) * credit_reservation_rate("firecrawl")
        )
        key, _ = self.resolver.resolve(KEY_SLOTS["FIRECRAWL_API_KEY"])
        response, cost = self._paid_request(
            FIRECRAWL_STRUCTURED,
            bound,
            _FIRECRAWL_URL,
            {"Authorization": f"Bearer {key}", "x-request-id": str(uuid4())},
            options,
        )
        replies = obj(response.get("data")).get("alexandria")
        if (
            response.get("success") is not True
            or not isinstance(replies, list)
            or len(replies) != len(selected)
        ):
            raise ArmError("invalid Alexandria results envelope", stage="extract")
        result = ArmResult(cost=cost)
        for (kind, tool, call), reply in zip(selected, replies):
            reply = obj(reply)
            if reply.get("error") or any(
                reply.get(key) != call[key] for key in ("provider", "capability")
            ):
                raise ArmError(
                    "Alexandria tool failed or returned an unexpected identity",
                    stage="extract",
                )
            candidates = tool.project(reply.get("data"), kind, platform)
            result.extend(
                evidence.profiles(candidates)
                if kind == "profiles"
                else evidence.posts(candidates, require_quote_flag=False)
            )
        return self._without_secret(result, key)

    def _parallel(self, cell: ArmCell, evidence: Evidence) -> ArmResult:
        if cell.task == "org_signals" and cell.organization is None:
            raise ArmError("an org signals cell requires a target organization")
        groups = _groups(cell.task)
        key, _ = self.resolver.resolve(KEY_SLOTS["PARALLEL_API_KEY"])
        headers = {"x-api-key": key}
        params = {
            "input": _brief(cell),
            "processor": "core",
            "task_spec": {
                "output_schema": {
                    "type": "json",
                    "json_schema": _schema(groups, cell.method_version),
                }
            },
        }
        reply, cost = self._paid_request(
            PARALLEL_TASK,
            _PARALLEL_USD,
            _PARALLEL_URL,
            headers,
            params,
            finish=lambda state: self._parallel_result(state, headers),
        )
        output = obj(reply.get("output"))
        if output.get("type") != "json" or not isinstance(
            output.get("content"), Mapping
        ):
            raise ArmError("Parallel task returned no structured output", stage="extract")
        result = ArmResult(cost=cost)
        if "profiles" in groups:
            result.extend(
                evidence.profiles(_cited(output, "profiles", _canonical_social))
            )
        if "posts" in groups:
            result.extend(evidence.posts(_cited(output, "posts", _canonical_social)))
        if cell.task == "org_signals":
            assert cell.organization is not None
            organization = cell.organization

            def opening_url(value: object) -> str | None:
                return _job_url(value, organization)

            result.extend(self._signals(evidence, output, "openings", opening_url))
        if cell.task == "communities":
            result.extend(
                self._signals(evidence, output, "communities", _community_url)
            )
        return self._without_secret(result, key)

    def _parallel_result(self, state: Mapping, headers: Mapping) -> Mapping:
        run_id = state.get("run_id")
        if not is_valid_async_run_handle(run_id):
            raise ArmError("invalid Parallel task run ID", stage="poll")
        url = f"{_PARALLEL_URL}/{run_id}"
        deadline = self.clock() + PARALLEL_POLL_SECONDS
        while state.get("status") in ("queued", "running", "cancelling"):
            remaining = deadline - self.clock()
            if remaining <= 0:
                raise _poll_timeout()
            self.sleep(min(5, remaining))
            state = self._get(url, headers, deadline=deadline)
        if state.get("status") != "completed":
            raise ArmError("Parallel task did not complete", stage="poll")
        return self._get(f"{url}/result", headers, deadline=deadline)

    def _signals(
        self,
        evidence: Evidence,
        output: Mapping,
        group: str,
        canonical: Callable[[object], str | None],
    ) -> ArmResult:
        result = ArmResult()
        for row in _cited(output, group, canonical):
            url = canonical(row.get("source_url"))
            assert url is not None
            as_of = evidence.observed_on.isoformat()
            result.records.append(
                evidence.record(
                    "opening" if group == "openings" else "community", True, as_of, url
                )
            )
            fields = _groups(evidence.task)[group]
            for name in sorted(fields.keys() - {"source_url"}):
                raw = row.get(name)
                value = (
                    label(raw, name, evidence.observed_on)
                    if fields[name] == "string"
                    else count(raw, name, result)
                )
                if value is not None:
                    result.records.append(evidence.record(name, value, as_of, url))
        return result
