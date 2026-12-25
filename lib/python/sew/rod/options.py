"""The compatibility decision shared by planners and desk clients."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from math import ceil

from .budget import BudgetContext
from .credentials import HOSTS
from .deployment import (
    RETENTION_MODES,
    Deployment,
    ModelRoute,
    Setup,
    local_judges,
    pool_route,
    pooled,
    unit_agent,
)
from .estimate import (
    STEP_ROLES,
    collection_range,
    estimate,
    private_collection_upper,
    steps,
)
from .kits import DILIGENCE_LIMITS, ROUTES, Kit
from .request import Keys, Request, Retention, RodError, Sharing, finite_amount
from .zdr import allowed_tools, find_rule, route_name


@dataclass(frozen=True)
class ExpansionOptions:
    retention: Retention = "standard"
    keys: Keys = "host"
    zdr_self_attested: tuple[str, ...] = ()
    sharing: Sharing = "private"
    max_usd: float = 0.25


def _option(reason: str | None = None, **details) -> dict:
    return {"available": reason is None, "reason": reason or "Available.", **details}


def _sharing(retention: Retention, sharing: Sharing) -> dict:
    if retention != "standard" and sharing == "team":
        return _option("Only standard runs can be shared with the team.")
    return _option()


def _keys(deployment: Deployment, keys: Keys) -> dict:
    if keys == "host" and deployment.profile == "public":
        return _option("The public profile requires your own API keys.")
    return _option()


def provider_option(
    request, deployment, provider, route, execution, *, credential=None
) -> dict:
    key_mode = _keys(deployment, request.keys)
    if not key_mode["available"]:
        return key_mode
    if provider in deployment.disabled_providers:
        return _option("The provider is disabled for this deployment.")
    if request.retention != "standard" and execution in {"pool", "subscription"}:
        return _option(
            "This route stores content. No capture and ZDR require Local API-key access."
        )
    if request.retention != "zdr":
        return _option()
    rule = find_rule(deployment, provider, route)
    if rule is None or rule.basis == "unavailable":
        return _option("This provider route has no ZDR basis.")
    if rule.basis == "account_attested":
        if request.keys == "byok":
            if not deployment.byok_self_attestation:
                return _option("This deployment disables BYOK self-attestation.")
            if provider not in request.zdr_self_attested:
                return _option("Your key needs a ZDR self-attestation for this run.")
            label = "self-attested by the user"
            metadata = {}
        else:
            account = deployment.host_accounts.get(credential or provider)
            attestation = next(
                (
                    row
                    for row in deployment.attestations
                    if account
                    and row.account == account
                    and row.provider == provider
                    and not row.revoked
                ),
                None,
            )
            if attestation is None:
                return _option(
                    "The paying host account has no active admin ZDR attestation."
                )
            label = "admin-attested team account"
            metadata = {
                "attested_by": attestation.attested_by,
                "attested_at": attestation.attested_at,
            }
    else:
        label = {
            "default_endpoint": "default ZDR endpoint",
            "verified_header": "verified header",
            "per_request": "per-request control",
        }[rule.basis]
        metadata = {}
    return _option(
        zdr={
            "basis": rule.basis,
            "label": label,
            "controls": dict(rule.controls),
            "disabled_features": list(rule.disabled_features),
            **metadata,
        }
    )


def _model(request, deployment: Deployment, model: ModelRoute) -> dict:
    return provider_option(
        request, deployment, model.provider, model.route, model.execution
    )


def _role(request, deployment: Deployment, role: str, local: ModelRoute) -> dict:
    """Check the model one role uses: a team worker class, or the Local route."""
    if not pooled(deployment, request.retention, request.keys):
        return _model(request, deployment, local)
    try:
        route = pool_route(deployment, role)
    except RodError as exc:
        return _option(str(exc))
    return _model(request, deployment, route.model_route)


def _agent_route(deployment: Deployment) -> dict:
    if deployment.profile == "public":
        return _option("The agent route is disabled in the public profile.")
    return _option()


def _setup(request, deployment: Deployment, setup: Setup) -> dict:
    if not setup.profile.runnable:
        return _option("The underlying profile is not runnable in this deployment.")
    execution = setup.execution
    if setup.route == "agent":
        if request.keys == "byok":
            return _option("Subscription agent setups require host keys.")
        route = _agent_route(deployment)
        if not route["available"]:
            return route
        if deployment.team_mode or deployment.kernel != "local":
            if request.retention == "standard":
                if not unit_agent(setup) or not pooled(
                    deployment, request.retention, request.keys
                ):
                    return _option(
                        "This agent setup is not available as a team pool unit."
                    )
                try:
                    pool_route(
                        deployment,
                        "agent",
                        vendor=setup.provider,
                        pinned=setup.profile.params.get("model"),
                    )
                except RodError as exc:
                    return _option(str(exc))
            execution = "pool"
    provider = provider_option(
        request,
        deployment,
        setup.provider,
        setup.provider_route,
        execution,
        credential=setup.profile.credential,
    )
    if not provider["available"]:
        return provider
    tools = setup.profile.params.get("tools")
    zdr = provider.get("zdr")
    if (
        zdr
        and tools
        and not allowed_tools(
            zdr["controls"].get("tools", tools), zdr["disabled_features"]
        )
    ):
        return _option("ZDR policy disables all retrieval tools for this setup.")
    if request.retention != "standard" and not finite_amount(
        private_collection_upper(setup, deployment.prices)
    ):
        return _option("This setup has no collection cost bound for private runs.")
    controls = {setup.provider_route: provider["zdr"]} if "zdr" in provider else {}
    # Post-collection API calls also need a basis on the route they will use.
    if setup.provider == "parallel":
        for step in setup.profile.post_steps:
            _, _, endpoint = step["endpoint"].rpartition(" ")
            route = route_name(setup.provider, "extract", endpoint, step["params"])
            extract = provider_option(
                request,
                deployment,
                setup.provider,
                route,
                execution,
                credential=setup.profile.credential,
            )
            if not extract["available"]:
                return extract
            if "zdr" in extract:
                controls[route] = extract["zdr"]
    if setup.provider == "firecrawl" and setup.profile.params.get("scrapeOptions"):
        scrape = provider_option(
            request, deployment, setup.provider, "scrape", execution
        )
        if not scrape["available"]:
            return scrape
        if "zdr" in scrape:
            controls["scrape"] = scrape["zdr"]
    if setup.route == "search_writer":
        for role, model in (
            ("query_writer", deployment.query_writer),
            ("writer", deployment.writer),
        ):
            option = _role(request, deployment, role, model)
            if not option["available"]:
                vendor = (
                    "a team worker class"
                    if pooled(deployment, request.retention, request.keys)
                    else model.provider
                )
                return _option(f"Search writer requires {vendor}: {option['reason']}")
    return {**provider, "zdr_routes": controls} if controls else provider


def _budget(
    cap: float, estimated_high: float | None, context: BudgetContext | None
) -> dict:
    if not finite_amount(cap):
        return _option("The spend cap must be finite and non-negative.")
    if context is not None:
        if not finite_amount(context.per_run_usd) or not finite_amount(
            context.remaining_monthly_usd
        ):
            return _option("No valid user budget is available.")
        if cap > context.per_run_usd:
            return _option("The requested cap exceeds your per-run cap.")
        if cap > context.remaining_monthly_usd:
            return _option(
                "The requested cap exceeds your remaining monthly budget after open reservations."
            )
    if estimated_high is not None and estimated_high > cap:
        return _option("The estimated cost exceeds budget.max_usd.")
    return _option()


def _intake(fields: dict, kit: Kit) -> dict:
    if fields.keys() - kit.intake.keys():
        return _option("An intake field is not offered by the selected kit.")
    for key, spec in kit.intake.items():
        if key not in fields and not spec["required"]:
            continue
        value, label = fields.get(key), spec["label"]
        if spec["type"] == "date":
            try:
                if date.fromisoformat(value).isoformat() == value:
                    continue
            except (ValueError, TypeError):
                pass
            return _option(f"Enter a valid {label.lower()} (YYYY-MM-DD).")
        if not isinstance(value, str) or not value.strip():
            return _option(f"Enter a non-empty value for {label.lower()}.")
    return _option()


def _diligence(level: str, count: int) -> dict:
    minimum, maximum = DILIGENCE_LIMITS[level]
    if minimum <= count <= maximum:
        return _option()
    if minimum == maximum:
        return _option("Quick diligence requires exactly one setup.")
    return _option(
        f"{level.capitalize()} diligence requires {minimum}–{maximum} setups."
    )


def _publication(request: Request, deployment: Deployment) -> dict:
    if request.diligence != "verified" or len(request.setups) < 2:
        return _option(
            "Publication grade requires verified diligence and at least two setups."
        )
    if pooled(deployment, request.retention, request.keys):
        try:
            agreement = pool_route(deployment, "judge", judge="agreement")
            primary = pool_route(deployment, "judge")
        except RodError as exc:
            return _option(str(exc))
        judges = (primary.model_route, agreement.model_route)
    else:
        judges = local_judges(deployment)
    if len(judges) < 2:
        return _option(
            "Publication grade requires two judge models from different vendors."
        )
    for judge in judges:
        option = _model(request, deployment, judge)
        if not option["available"]:
            return _option(
                f"Publication grade requires {judge.provider}: {option['reason']}"
            )
    if request.retention != "standard":
        return _option(evidence_pack=False, grade_card="graded, not reproducible")
    return _option(evidence_pack=True)


def _result(options: dict, selected: list[dict]) -> dict:
    reasons = list(
        dict.fromkeys(
            option["reason"] for option in selected if not option["available"]
        )
    )
    return {**_option(reasons[0] if reasons else None), "reasons": reasons, **options}


def evaluate(
    request: Request | ExpansionOptions,
    deployment: Deployment,
    budget_context: BudgetContext | None = None,
    *,
    question_count: int | None = None,
    expansion_estimate: float | None = None,
) -> dict:
    """Return selected-request eligibility and every option, without calls or writes."""
    keys = {key: _keys(deployment, key) for key in ("host", "byok")}
    sharing = {key: _sharing(request.retention, key) for key in ("private", "team")}
    retention = {
        mode: _option("This retention mode is disabled for the deployment.")
        if mode not in deployment.retention_modes
        else _sharing(mode, request.sharing)
        for mode in RETENTION_MODES
    }
    defaults = {
        "keys": keys,
        "sharing": sharing,
        "retention": retention,
        "byok_self_attestation": deployment.byok_self_attestation,
        "kernel": deployment.kernel
        if pooled(deployment, request.retention, request.keys)
        else "local",
    }
    selected = [
        keys[request.keys],
        sharing[request.sharing],
        retention[request.retention],
    ]
    if isinstance(request, ExpansionOptions):
        if request.keys == "host" and request.zdr_self_attested:
            selected.append(
                _option("ZDR self-attestation applies only to your own keys.")
            )
        expansion = _role(request, deployment, "query_writer", deployment.expansion)
        budget = _budget(request.max_usd, expansion_estimate, budget_context)
        return _result(
            {**defaults, "expansion": expansion, "budget": budget},
            [*selected, expansion, budget],
        )

    count = question_count if question_count is not None else len(request.questions)
    intake = _option(
        None if count else "Provide a frozen topic draft or at least one question."
    )
    selected.append(intake)
    kit = deployment.kits.get(request.kit)
    kits = {
        key: _intake(request.kit_fields, spec) for key, spec in deployment.kits.items()
    }
    selected.append(
        kits.get(request.kit, _option("This kit is not offered by the deployment."))
    )
    setup_options = {
        key: _setup(request, deployment, setup)
        for key, setup in deployment.setups.items()
    }
    setups = {}
    for key, setup in deployment.setups.items():
        option = setup_options[key]
        if (
            option["available"]
            and kit is not None
            and kit.setups is not None
            and key not in kit.setups
        ):
            option = _option("This setup is not offered by the selected kit.")
        if option["available"] and setup.route not in request.routes:
            option = _option("Choose the setup's research route first.")
        setups[key] = {**option, "route": setup.route, "provider": setup.provider}
    selected.extend(
        setups.get(key, _option("A selected setup is not offered by the deployment."))
        for key in request.setups
    )
    routes = {}
    for route in ROUTES:
        options = [
            setup_options[key]
            for key, setup in deployment.setups.items()
            if setup.route == route
            and (kit is None or kit.setups is None or key in kit.setups)
        ]
        if route == "agent" and not (agent := _agent_route(deployment))["available"]:
            routes[route] = agent
        elif not options:
            routes[route] = _option(
                "No setups for this route are offered by the kit and deployment."
            )
        elif any(option["available"] for option in options):
            routes[route] = _option()
        else:
            reason = (
                options[0]["reason"]
                if len({opt["reason"] for opt in options}) == 1
                else "No setup on this route is compatible. See setup reasons."
            )
            routes[route] = _option(reason)
    selected.extend(routes[route] for route in request.routes)
    diligence = {
        level: _diligence(level, len(request.setups)) for level in DILIGENCE_LIMITS
    }
    selected.append(diligence[request.diligence])
    publication = _publication(request, deployment)
    if request.publication_grade:
        selected.append(publication)
    pipeline = steps(request, deployment, count)
    team = pooled(deployment, request.retention, request.keys)
    models = {
        step.id: (
            _role(request, deployment, STEP_ROLES[step.id], step.model)
            if team and step.id in STEP_ROLES and step.id != "rubric_agreement"
            else _model(request, deployment, step.model)
        )
        for step in pipeline
        if step.model is not None
    }
    selected.extend(
        _option(f"{role} requires a compatible model: {option['reason']}")
        for role, option in models.items()
        if not option["available"]
    )
    prices = estimate(request, deployment, count, pipeline) if count else None
    calls = sum(
        step.call_limit or step.count for step in pipeline if step.model is not None
    )
    calls += count * sum(
        deployment.setups[key].route == "agent"
        for key in request.setups
        if key in deployment.setups
    )
    call_cap = request.budget.max_model_calls
    estimated_high = prices["known_high_usd"] if prices else None
    budget = _budget(
        request.budget.max_usd,
        estimated_high,
        budget_context,
    )
    if budget["available"] and call_cap is not None and call_cap < calls:
        budget = _option(
            f"The plan requires budget.max_model_calls of at least {calls}."
        )
    if (
        budget["available"]
        and prices
        and request.budget.max_usd == 0
        and (prices["unpriced_setups"] or prices["unpriced_steps"])
    ):
        budget = _option("A zero budget.max_usd cannot cover unpriced work.")
    if budget["available"] and prices and request.retention != "standard":
        extra = 0.0
        for key in request.setups:
            if key not in setups or not setups[key]["available"]:
                continue
            upper = private_collection_upper(deployment.setups[key], deployment.prices)
            priced = prices["collection_by_setup"][key]["high_usd"] or 0
            extra = max(extra, upper - priced / count)
        probe_reservation = 0
        if request.retention == "zdr" and all(row["available"] for row in selected):
            from .transport import model_target, profile_targets, zdr_probe_reservation

            targets = [
                target
                for key in request.setups
                for target in profile_targets(deployment.setups[key])
            ]
            targets += [model_target(step.model) for step in pipeline if step.model]
            try:
                probe_reservation = zdr_probe_reservation(deployment, targets)
            except RodError as exc:
                budget = _option(str(exc))
        minimum = (estimated_high or 0) + extra + probe_reservation
        if budget["available"] and (extra or probe_reservation):
            if request.budget.max_usd < minimum:
                displayed_minimum = ceil(minimum * 10_000) / 10_000
                budget = _option(
                    f"The estimated cost with the collection reservation"
                    f"{' and ZDR probes' if probe_reservation else ''} requires "
                    f"budget.max_usd of at least ${displayed_minimum:.4f}."
                )
            budget["minimum_usd"] = minimum
    selected.append(budget)
    return _result(
        {
            **defaults,
            "input": intake,
            "kits": kits,
            "routes": routes,
            "setups": setups,
            "diligence": diligence,
            "publication_grade": publication,
            "models": models,
            "budget": budget,
            "estimate": prices,
            "planned_model_calls": calls,
        },
        selected,
    )


def kit_catalog(deployment: Deployment) -> dict:
    return {
        key: {
            **deepcopy(kit.document),
            "setups": sorted(
                kit.setups if kit.setups is not None else deployment.setups
            ),
            "fields": list(kit.intake),
            "recommendations": list(deployment.overlay.recommendations.get(key, ())),
        }
        for key, kit in deployment.kits.items()
    }


def catalog(deployment: Deployment) -> dict:
    """Describe the deployment inventory and per-cell collection prices offline."""
    setups = {}
    baseline = ExpansionOptions(
        keys="byok" if deployment.profile == "public" else "host"
    )
    for key, setup in deployment.setups.items():
        low, high = collection_range(
            setup, deployment, baseline.retention, baseline.keys
        )
        setups[key] = {
            **_setup(baseline, deployment, setup),
            "route": setup.route,
            "provider": setup.provider,
            "provider_route": setup.provider_route,
            "profile_digest": setup.profile.sha256,
            "collection_low_usd": low,
            "collection_high_usd": high,
            "priced": low is not None and high is not None,
        }
    return {
        "kits": kit_catalog(deployment),
        "routes": list(ROUTES),
        "setups": setups,
        "diligence": {
            key: {"min_setups": limits[0], "max_setups": limits[1]}
            for key, limits in DILIGENCE_LIMITS.items()
        },
        "retention": list(deployment.retention_modes),
        "keys": [
            key for key in ("host", "byok") if _keys(deployment, key)["available"]
        ],
        "byok_self_attestation": deployment.byok_self_attestation,
        "key_providers": sorted(HOSTS),
        "expansion": {
            "provider": deployment.expansion.provider,
            "model": deployment.expansion.model,
            "max_usd": ExpansionOptions().max_usd,
        },
    }
