"""In-process Local execution boundary for the desk's private runs."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from threading import Lock
from uuid import uuid4

from ..cost_model import model_cost
from ..insight.capture import capture_page
from ..insight.catalog import load_shared, placeholders
from ..insight.cost import _native_tokens, usage_evidence
from ..insight.run import execute_cell
from ..topic.catalog import parse_topic
from ..topic.guards import OutboundGuard
from .budget import NO_BUDGET
from .credentials import RunKeys
from .drafts import require_acknowledgements
from .estimate import private_collection_upper, steps
from .planner import plan
from .request import RodError, finite_amount
from .retention import Receipt
from .transport import RunTransport, TransportError, model_target, profile_targets
from .zdr import find_rule


class LocalRun:
    """Memory-only access to existing collection and direct model calls.

    The desk passes this object to its pipeline. Plan, checkpoints and captured
    material live with the pipeline, which returns the owner-only report bundle.
    """

    kernel = "local"

    def __init__(
        self,
        document,
        deployment,
        keys,
        gated,
        receipt,
        save,
        hooks,
        *,
        fetch_page,
        deadline,
    ):
        self.plan = document
        self.checkpoints = {}
        self._deployment = deployment
        self._keys = keys
        self._http = gated
        self._receipt = receipt
        self._save = save
        self._hooks = hooks
        self._fetch_page = fetch_page
        self._deadline = deadline
        self._remaining = document["caps"]["max_usd"] - gated.spent
        self._model_calls = document["caps"]["max_model_calls"]
        self._guard = OutboundGuard(parse_topic(document["topic_yaml"]).never_send)
        self._closed = False
        self._budget_lock = Lock()

    def _check(self):
        if self._closed:
            raise TransportError("run_closed")
        if self._deadline is not None and time.monotonic() >= self._deadline:
            raise TransportError("deadline_exceeded")

    def _perform(self, upper, send, meter, *, model_call=False):
        with self._budget_lock:
            self._check()
            if model_call and self._model_calls <= 0:
                raise TransportError("run_model_call_limit")
            if not finite_amount(upper) or upper > self._remaining:
                raise TransportError("run_budget_exhausted")
            call_id = uuid4().hex
            self._hooks.call_started(call_id)
            self._remaining -= upper
            if model_call:
                self._model_calls -= 1
        cost, tokens = None, {}
        try:
            got = send()
            cost, tokens = meter(got)
        finally:
            with self._budget_lock:
                if finite_amount(cost):
                    self._remaining += upper - cost
                self._receipt.meter(cost, tokens)
                try:
                    self._save(self._receipt)
                finally:
                    self._hooks.call_finished(
                        call_id, cost if finite_amount(cost) else "unknown"
                    )
                exceeded = self._remaining < 0
        if exceeded:
            raise TransportError("run_budget_exhausted")
        return got

    def collect(self, setup_id, question, *, writer=None, followup_model=None):
        self._check()
        if setup_id not in self._receipt.setups:
            raise TransportError("unplanned_provider_route")
        setup = self._deployment.setups[setup_id]
        profile = setup.profile
        upper = private_collection_upper(setup, self._deployment.prices)
        if (
            self.plan["retention"] == "zdr"
            and profile.poll
            and setup.provider == "openai"
        ):
            rule = find_rule(self._deployment, setup.provider, setup.provider_route)
            if "background" in rule.disabled_features:
                profile = replace(profile, poll=None)
        run_date = datetime.now(UTC).date()
        values = placeholders(
            question,
            profile,
            load_shared(),
            run_date,
            writer=writer,
            extractor_model=self._deployment.writer.model,
        )

        def collect():
            return execute_cell(
                profile,
                question,
                values=values,
                transport=self._http,
                resolver=self._keys,
                price_table=self._deployment.prices,
                followup_model=followup_model,
                study_date=run_date,
            )

        def settle(cell):
            evidence = usage_evidence(cell.get("response"))
            tokens = {}
            if setup.provider in {"anthropic", "xai", "openai", "gemini"}:
                tokens, _, _ = _native_tokens(setup.provider, evidence)
            metering = cell.get("cost", {})
            accepted = cell.get("status") in {"ok", "partial", "empty", "refused"}
            cost = (
                metering.get("usd")
                if accepted
                and metering.get("basis") != "estimate"
                and not cell.get("uncertain_submission")
                else None
            )
            return cost, tokens

        cell = self._perform(upper, collect, settle)
        if cell.get("status") not in {"ok", "partial"}:
            raise TransportError("collection_failed")
        return cell

    def model(self, target, payload, *, max_output_tokens):
        """Send one bounded Local model call, using the caller's existing payload."""
        self._check()
        if type(max_output_tokens) is not int or not 1 <= max_output_tokens <= 65_536:
            raise TransportError("invalid_model_output_limit")
        endpoint = model_target(target)
        content = json.dumps(payload, ensure_ascii=False)
        max_input = len(content.encode("utf-8")) + 256
        estimate = {
            "input": max_input,
            "output": max_output_tokens,
            "accounting_source": "estimate",
        }
        upper = model_cost(target.model, estimate, self._deployment.prices)[
            "amount_usd"
        ]
        body = {"model": target.model}
        if target.provider == "xai":
            body.update(input=content, max_output_tokens=max_output_tokens)
        else:
            limit_field = (
                "max_tokens"
                if target.provider == "anthropic"
                else "max_completion_tokens"
            )
            body.update(
                {
                    "messages": [{"role": "user", "content": content}],
                    limit_field: max_output_tokens,
                }
            )

        def send():
            timeout = (
                min(120, self._deadline - time.monotonic()) if self._deadline else 120
            )
            return self._http.request(
                "POST",
                endpoint.url,
                headers={},
                json_body=body,
                timeout_seconds=max(0.01, timeout),
            )

        def settle(response):
            if response.status_code != 200:
                return None, {}
            evidence = usage_evidence(response.body)
            if target.provider == "openai" and isinstance(response.body, Mapping):
                usage = response.body.get("usage") or {}
                evidence["usage"] = {
                    "input_tokens": usage.get("prompt_tokens"),
                    "output_tokens": usage.get("completion_tokens"),
                    "input_tokens_details": usage.get("prompt_tokens_details"),
                }
            tokens, _, complete = _native_tokens(target.provider, evidence)
            cost = (
                model_cost(target.model, tokens, self._deployment.prices)["amount_usd"]
                if complete
                else None
            )
            return cost, tokens

        response = self._perform(upper, send, settle, model_call=True)
        if response.status_code != 200:
            raise TransportError("model_call_failed")
        return response.body

    def capture(self, url):
        self._check()

        def guard(value):
            self._guard.check(value)
            if self._keys.contains(value):
                raise TransportError("credential_in_content")

        guard(url)
        if self._fetch_page is None:
            page = capture_page(url, guard=guard, stop_at=self._deadline)
        else:
            page = self._fetch_page(url, guard=guard)
        if self._keys.contains(page):
            raise TransportError("credential_in_response")
        return page

    def close(self):
        self._closed = True
        self.plan = None
        self.checkpoints.clear()
        self._guard = None


def run_private(
    request,
    deployment,
    *,
    owner,
    store,
    pipeline,
    byok=None,
    resolver=None,
    transport=None,
    fetch_page=None,
    get_draft=None,
    hooks=NO_BUDGET,
    budget_context=None,
    acknowledged_no_retention=False,
    acknowledged_non_reproducible=False,
):
    """Run an admitted private pipeline without using a filesystem work bundle."""
    if request.retention not in {"no_capture", "zdr"}:
        raise RodError("The private runner requires no capture or ZDR.")
    require_acknowledgements(
        request.retention,
        acknowledged_no_retention=acknowledged_no_retention,
        acknowledged_non_reproducible=acknowledged_non_reproducible,
    )
    keys = RunKeys(request.keys, byok, resolver=resolver)
    with keys.scope(private=True):
        return _run_private(
            request,
            deployment,
            keys,
            owner,
            store,
            pipeline,
            transport,
            fetch_page,
            get_draft,
            hooks,
            budget_context,
        )


def _run_private(
    request,
    deployment,
    keys,
    owner,
    store,
    pipeline,
    transport,
    fetch_page,
    get_draft,
    hooks,
    budget_context,
):
    receipt = Receipt(tuple(request.setups))
    if keys.contains(list(receipt.setups)):
        raise RodError("An API key appears in the request.")
    guarded = None
    local = None
    reason = "not_resumable"
    admitted = False

    def save_probe(fee):
        receipt.collection_fees.append(fee)
        receipt.meter(fee["usd"], fee["tokens"])
        store.save(receipt)

    try:
        if keys.contains(request.to_dict()):
            raise TransportError("credential_in_content")
        document = plan(request, deployment, budget_context, get_draft=get_draft)
        targets = [
            target
            for setup in request.setups
            for target in profile_targets(deployment.setups[setup])
        ]
        targets += [
            model_target(step.model)
            for step in steps(
                request, deployment, len(document["frozen_set"]["questions"])
            )
            if step.model
        ]
        minutes = document["caps"]["deadline_minutes"]
        deadline = time.monotonic() + minutes * 60 if minutes else None
        guarded = RunTransport(
            request,
            deployment,
            keys,
            targets,
            guard=OutboundGuard(parse_topic(document["topic_yaml"]).never_send),
            cap=request.budget.max_usd,
            transport=transport,
            hooks=hooks,
            record_probe=save_probe,
            deadline=deadline,
        )
        if not hooks.admit(request.budget.max_usd):
            raise TransportError("budget_refused")
        admitted = True
        receipt.zdr_basis.update(guarded.bases)
        store.save(receipt)
        guarded.preflight()
        local = LocalRun(
            document,
            deployment,
            keys,
            guarded,
            receipt,
            store.save,
            hooks,
            fetch_page=fetch_page,
            deadline=deadline,
        )
        report = pipeline(local)
        if guarded.failure:
            raise TransportError(guarded.failure)
        if keys.contains(report):
            raise TransportError("credential_in_response")
        store.artifacts.put(owner, receipt.run_id, report)
        reason = None
    except TransportError as exc:
        reason = exc.reason if exc.reason in _PUBLIC_REASONS else "run_failed"
    except RodError:
        reason = "run_failed"
        if not admitted:
            raise
    except Exception:
        reason = "run_failed"
    finally:
        if local is not None:
            local.close()
        if guarded is not None:
            guarded.close()
        receipt.finish(reason)
        if admitted:
            try:
                store.save(receipt)
            finally:
                hooks.settle()
    return receipt


_PUBLIC_REASONS = {
    "budget_refused",
    "collection_failed",
    "credential_in_content",
    "credential_in_response",
    "deadline_exceeded",
    "local_api_route_required",
    "model_call_failed",
    "run_budget_exhausted",
    "run_model_call_limit",
    "unplanned_provider_route",
    "zdr_attestation_required",
    "zdr_preflight_budget",
    "zdr_preflight_unavailable",
    "zdr_route_unavailable",
}
