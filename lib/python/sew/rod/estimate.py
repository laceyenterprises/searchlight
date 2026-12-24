"""List-price estimates from shipped, data-free workload assumptions."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from math import comb

from ..cost_model import PriceTable, model_cost, vendor_call, vendor_call_cost
from ..insight.grade import MAX_CLAIMS
from ..insight.queries import GAP_CALL_ESTIMATE_USD
from .deployment import (
    Deployment,
    ModelRoute,
    Setup,
    judge_routes,
    pool_route,
    pooled,
    unit_agent,
)
from .overlay import TokenRange
from .request import Request, RodError

# Input/output tokens per call at the low and high ends. No cache discount.
QUERY_TOKENS = ((2_000, 500), (8_000, 1_500))
REPORT_TOKENS = ((12_000, 1_500), (64_000, 6_000))
GRADE_TOKENS = ((4_000, 1_000), (32_000, 4_000))
AGENT_TOKENS = ((48_000, 4_000), (256_000, 32_000))
ENDPOINT_TOKENS = ((24_000, 4_000), (192_000, 32_000))


@dataclass(frozen=True)
class Step:
    id: str
    count: int
    model: ModelRoute | None = None
    tokens: tuple[tuple[int, int], tuple[int, int]] = GRADE_TOKENS
    implementation: str | None = None
    call_limit: int | None = None

    def to_dict(self) -> dict:
        row = {"id": self.id, "count": self.count}
        if self.model is not None:
            row.update(model=self.model.model, provider=self.model.provider)
        if self.implementation is not None:
            row["implementation"] = self.implementation
        if self.call_limit is not None:
            row["call_limit"] = self.call_limit
        return row


# The worker-class role each model step runs under in team mode.
STEP_ROLES = {
    "query_writer": "query_writer",
    "report_writer": "writer",
    "extract": "extraction",
    "cluster": "verification",
    "page_verify": "verification",
    "agreement_conflict_source_grade": "verification",
    "brief": "brief",
    "citation_support": "verification",
    "rubric_primary": "judge",
    "rubric_agreement": "judge",
}


def steps(request: Request, deployment: Deployment, count: int) -> tuple[Step, ...]:
    priors = deployment.overlay.cost_priors
    team = pooled(deployment, request.retention, request.keys)

    def route(role, local):
        # Team mode plans with the worker class models; evaluate reports a
        # missing class, so the Local route only keeps the estimate defined.
        if not team:
            return local
        try:
            return pool_route(deployment, role).model_route
        except RodError:
            return local

    setups = [
        deployment.setups[key] for key in request.setups if key in deployment.setups
    ]
    search = [setup.profile for setup in setups if setup.route == "search_writer"]
    cells = count * len(setups)
    result = []
    if search:
        # Two attempts at the shared writer, two at each cell rewrite, and one gap check.
        calls = count * (
            2 + sum(2 * (not p.query_variant) + bool(p.followup) for p in search)
        )
        result.append(
            Step(
                "query_writer",
                calls,
                route("query_writer", deployment.query_writer),
                priors.get("query_writer", QUERY_TOKENS),
                "sew.insight.queries.write_queries",
            )
        )
    result.append(Step("collect", cells))
    if search:
        result.append(
            Step(
                "report_writer",
                count * len(search),
                route("writer", deployment.writer),
                priors.get("report_writer", REPORT_TOKENS),
                "sew.insight.rubric_reports.writer_payload",
                call_limit=2 * count * len(search),
            )
        )
    if request.diligence == "verified":
        verification = route("verification", deployment.writer)
        result.extend(
            (
                Step("extract", cells, route("extraction", deployment.writer)),
                Step("cluster", count, verification),
                Step(
                    "page_verify", 12 * cells, verification,
                    call_limit=6 * MAX_CLAIMS * cells,
                ),
                Step(
                    "agreement_conflict_source_grade",
                    count,
                    verification,
                    call_limit=2 * count,
                ),
            )
        )
    if request.diligence != "quick":
        result.append(
            Step(
                "brief",
                count,
                route("brief", deployment.writer),
                REPORT_TOKENS,
                call_limit=2 * count,
            )
        )
        result.append(
            Step(
                "citation_support",
                count,
                route("verification", deployment.query_writer),
                call_limit=12 * count,
            )
        )
    if request.publication_grade:
        for role, judge in zip(
            ("rubric_primary", "rubric_agreement"),
            judge_routes(deployment, request.retention, request.keys),
        ):
            result.append(
                Step(
                    role,
                    count * comb(len(setups), 2),
                    judge,
                    REPORT_TOKENS,
                    "report-quality-v1",
                    call_limit=count * (4 * comb(len(setups), 2) + 12 * len(setups)),
                )
            )
        if deployment.reference_tier is not None:
            result.append(
                Step(
                    "reference_tier_spot_check",
                    1,
                    deployment.reference_tier,
                    REPORT_TOKENS,
                )
            )
        result.append(Step("frozen_pin_manifest", 1))
        if request.retention == "standard":
            result.append(Step("evidence_pack", 1))
        result.append(Step("cost_receipt", 1))
    return tuple(step for step in result if step.count)


def model_range(
    model: str, tokens, table: PriceTable
) -> tuple[float | None, float | None]:
    def price(pair):
        usage = {
            "input": pair[0],
            "output": pair[1],
            "cache_write": 0,
            "accounting_source": "estimate",
        }
        return model_cost(model, usage, table)["amount_usd"]

    low, high = tokens
    return price(low), price(high)


def _fee(table, provider, tier, *, requests=1, extra=0):
    call = vendor_call(
        provider_id=provider,
        status="ok",
        ended_at=None,
        pricing_tier=tier,
        provider_units={"requests": requests, "additional_results": extra},
    )
    return vendor_call_cost(call, table)["amount_usd"]


def _collection_fee(
    setup: Setup, table: PriceTable
) -> tuple[float | None, float | None]:
    profile = setup.profile
    params = profile.params
    provider = profile.credential or setup.provider
    row = table.vendors.get(provider, {})
    low_calls = 1
    high_calls = max(profile.fanout, 1) * (2 if profile.followup else 1)
    profile_price = table.search_profiles.get(profile.arm_id, {})
    if profile_price.get("meter") == "unpriced":
        return None, None
    if profile_price.get("meter") == "credits":
        if row.get("meter") != "credits":
            return None, None
        credits = profile_price["credits_per_request"]
        return (
            credits * low_calls * row["usd_per_credit"],
            credits
            * high_calls
            * row.get("usd_per_credit_upper_bound", row["usd_per_credit"]),
        )
    if provider == "parallel-web":
        if profile.operation == "search":
            tier = f"search:{params.get('mode', 'advanced')}"
            extra = max(
                0,
                params.get("advanced_settings", {}).get("max_results", profile.top_k)
                - 10,
            )
            extracts = sum(
                step.get("top_k", profile.top_k)
                for step in profile.post_steps
                if step.get("op") == "fetch"
            )
            if any(step.get("op") != "fetch" for step in profile.post_steps):
                return None, None
            low = _fee(table, provider, tier)
            high = _fee(
                table, provider, tier, requests=high_calls, extra=extra * high_calls
            )
            extract = (
                _fee(table, provider, "extract:page", requests=extracts * high_calls)
                if extracts
                else 0
            )
            return (
                low,
                high + extract if high is not None and extract is not None else None,
            )
        if "processor" in params:
            fee = _fee(table, provider, f"task:{params['processor']}")
            return fee, fee
        if profile.endpoint.endswith("/responses"):
            return _fee(table, provider, "responses:low"), _fee(
                table, provider, "responses:high"
            )
        return None, None
    if provider == "exa" and not profile.post_steps:
        if profile.operation == "research":
            fee = _fee(table, provider, f"agent:{params.get('effort')}")
            return fee, fee
        tier = f"search:{params.get('type', 'auto')}"
        extra = max(0, params.get("numResults", profile.top_k) - 10)
        high = _fee(
            table, provider, tier, requests=high_calls, extra=extra * high_calls
        )
        if high is not None and params.get("contents", {}).get("text"):
            contents = _fee(
                table,
                provider,
                "contents:page",
                requests=params.get("numResults", profile.top_k) * high_calls,
            )
            high = high + contents if contents is not None else None
        return _fee(table, provider, tier, requests=low_calls), high
    if provider == "brave" and profile.operation == "search" and not profile.post_steps:
        return _fee(table, provider, "search:request"), _fee(
            table, provider, "search:request", requests=high_calls
        )
    if (
        provider == "perplexity"
        and profile.endpoint.endswith("/search")
        and not profile.post_steps
    ):
        tier = "search:fast" if params.get("search_mode") == "fast" else "search:web"
        return _fee(table, provider, tier), _fee(
            table, provider, tier, requests=high_calls
        )
    if (
        provider == "firecrawl"
        and row.get("meter") == "credits"
        and type(params.get("maxCredits")) is int
    ):
        limit = params["maxCredits"]
        return row["usd_per_credit"], limit * row.get(
            "usd_per_credit_upper_bound", row["usd_per_credit"]
        )
    return None, None


def setup_range(
    setup: Setup,
    table: PriceTable,
    priors: Mapping[str, TokenRange] | None = None,
    *,
    model: str | None = None,
) -> tuple[float | None, float | None]:
    profile = setup.profile
    model = model or profile.params.get("model")
    if setup.route == "agent" or setup.provider in {
        "anthropic",
        "openai",
        "xai",
        "gemini",
    }:
        defaults = AGENT_TOKENS if setup.route == "agent" else ENDPOINT_TOKENS
        tokens = (priors or {}).get(setup.route, defaults)
        low, high = model_range(model, tokens, table)
        if low is None or high is None:
            return None, None
        # Agent sessions use the vendor's search tools. Count estimated tool calls
        # independently of the input tokens consumed by retrieved pages.
        fees = {
            "anthropic": ("claude-code-native", "search:request"),
            "openai": ("openai", "web_search"),
            "xai": ("xai", "web_search"),
            "gemini": ("gemini", "google_search"),
        }
        if setup.provider not in fees:
            return None, None
        provider, tier = fees[setup.provider]
        tools = profile.params.get("tools", [])
        configured_limit = next(
            (
                tool["max_uses"]
                for tool in tools
                if tool.get("name") == "web_search" and "max_uses" in tool
            ),
            32,
        )
        fee_low = _fee(table, provider, tier)
        fee_high = _fee(
            table,
            provider,
            tier,
            requests=profile.params.get("max_tool_calls", configured_limit),
        )
        return (
            low + fee_low if fee_low is not None else None,
            max(high + fee_high, profile.est_cost_usd)
            if fee_high is not None
            else None,
        )
    return _collection_fee(setup, table)


def collection_range(setup, deployment, retention, keys):
    model = None
    if pooled(deployment, retention, keys) and unit_agent(setup):
        try:
            model = pool_route(
                deployment,
                "agent",
                vendor=setup.provider,
                pinned=setup.profile.params.get("model"),
            ).model
        except RodError:
            return None, None
    return setup_range(
        setup, deployment.prices, deployment.overlay.cost_priors, model=model
    )


def private_collection_upper(setup: Setup, table: PriceTable) -> float | None:
    profile = setup.profile
    if setup.provider == "firecrawl" and profile.operation == "search":
        rate = table.vendors.get("firecrawl", {}).get("usd_per_credit_upper_bound")
        if rate is None:
            return None
        results = profile.params.get("limit", profile.top_k)
        scrape = profile.params.get("scrapeOptions")
        pdf_pages = sum(
            parser.get("maxPages", 0)
            for parser in (scrape or {}).get("parsers", [])
            if isinstance(parser, dict) and parser.get("type") == "pdf"
        )
        credits = max(10, results) + results * (1 + pdf_pages)
        searches = max(profile.fanout, 1) + (profile.followup or {}).get(
            "max_queries", 0
        )
        return rate * credits * searches + (
            GAP_CALL_ESTIMATE_USD if profile.followup else 0
        )
    return setup_range(setup, table)[1]


def estimate(
    request: Request,
    deployment: Deployment,
    question_count: int,
    pipeline: tuple[Step, ...],
) -> dict:
    known_low, known_high, unpriced_setups, unpriced_steps = [], [], [], []
    for step in pipeline:
        if step.model is None:
            continue
        low, high = model_range(step.model.model, step.tokens, deployment.prices)
        if low is None or high is None:
            unpriced_steps.append(step.id)
        else:
            known_low.append(low * step.count)
            known_high.append(high * step.count)
    by_setup = {}
    long_context = False
    for key in request.setups:
        if key not in deployment.setups:
            continue
        setup = deployment.setups[key]
        low, high = collection_range(
            setup, deployment, request.retention, request.keys
        )
        if low is None or high is None:
            unpriced_setups.append(key)
            by_setup[key] = {"low_usd": None, "high_usd": None}
        else:
            known_low.append(low * question_count)
            known_high.append(high * question_count)
            by_setup[key] = {
                "low_usd": low * question_count,
                "high_usd": high * question_count,
            }
        if (
            setup.route == "search_writer"
            and unpriced_steps
            and any(s in unpriced_steps for s in ("query_writer", "report_writer"))
        ):
            if key not in unpriced_setups:
                unpriced_setups.append(key)
        model = setup.profile.params.get("model")
        long_context |= (
            setup.route == "agent"
            or "max_short_context_input_tokens"
            in deployment.prices.models.get(model, {})
        )
    complete = not (unpriced_setups or unpriced_steps)
    low, high = math.fsum(known_low), math.fsum(known_high)
    basis = "list price, conservative token and call estimates with profile cost floors for model-backed collection"
    if deployment.overlay.cost_priors:
        basis += " with configured measured token bounds where applicable"
    return {
        "basis": basis,
        "high_is_modeled_upper_bound": long_context,
        "low_usd": low if complete else None,
        "high_usd": high if complete else None,
        "known_low_usd": low if known_low else None,
        "known_high_usd": high if known_high else None,
        "collection_by_setup": by_setup,
        "unpriced_setups": unpriced_setups,
        "unpriced_steps": unpriced_steps,
    }
