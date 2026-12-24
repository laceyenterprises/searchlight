"""In-process Local execution boundary for the desk's private runs."""

from __future__ import annotations

import json
import re
import time
from dataclasses import replace
from datetime import UTC, datetime
from threading import Lock
from uuid import uuid4

from ..cost_model import model_cost
from ..insight.capture import capture_page
from ..insight.catalog import load_shared, placeholders
from ..insight.cost import billing_request, price_usage, usage_evidence
from ..insight.native import _claude_messages_response
from ..insight.run import RequestBlocked, execute_cell
from ..topic.catalog import parse_topic
from ..topic.guards import OutboundGuard
from .budget import NO_BUDGET
from .credentials import RunKeys
from .drafts import require_acknowledgements
from .estimate import private_collection_upper, setup_range, steps
from .planner import plan
from .report_cost import (
    NATIVE_PROVIDERS,
    call_charge,
    collection_charge,
    harness_charge,
    model_charge,
)
from .request import RodError, finite_amount
from .retention import TOKEN_KINDS, Receipt
from .transport import (
    ProviderTransportUnavailable,
    RequestNotSent,
    UNBILLED_HTTP_STATUSES,
    RunTransport,
    TransportError,
    model_target,
    profile_targets,
)
from .zdr import find_rule


MAX_MODEL_OUTPUT_TOKENS = 65_536


class ModelCallFailed(TransportError):
    """An ordinary model failure that optional stages can skip."""


class ModelTemporarilyUnavailable(ModelCallFailed):
    def __init__(self):
        super().__init__("model_temporarily_unavailable")


class UnitAttachmentUnavailable(TransportError):
    """The host could not confirm the state of a previously submitted unit."""


PROVIDER_HOLD_REASONS = {
    "model_temporarily_unavailable",
    "collection_temporarily_unavailable",
    "model_reply_unusable",
    "provider_credential_unavailable",
    "provider_disabled",
}


def _transient_collection(outcome):
    error_class = outcome.get("error_class") or ""
    transient = {
        "timeout",
        "rate_limited",
        "transport_error",
        "pre_send_error",
        "poll_timeout",
    }
    if outcome.get("status") in transient or error_class in transient:
        return True
    return bool(
        re.fullmatch(
            r"(?:(?:poll|result)_)?http_(?:408|429|5[0-9]{2}|none)",
            error_class,
        )
    )


def collection_transient(cell):
    status = cell.get("status")
    if status == "ok" or (status == "partial" and cell.get("items")):
        return False
    return _transient_collection(cell) or any(
        _transient_collection(call)
        for round_ in cell.get("search_rounds", ())
        for call in round_
    )


class LocalRun:
    """Memory-only access to existing collection and direct model calls.

    The desk passes this object to its pipeline. Plan, checkpoints and captured
    material live with the pipeline, which returns the owner-only report bundle.
    """

    kernel = "local"
    # Team mode sets this to run agent cells as host work units.
    units = None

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
        before_call=None,
        reserve=None,
        release=None,
        spent=0,
        model_calls=0,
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
        self._remaining = document["caps"]["max_usd"] - gated.spent - spent
        self._model_calls = document["caps"]["max_model_calls"] - model_calls
        self._before_call = before_call
        self._reserve = reserve
        self._release = release
        self._guard = OutboundGuard(parse_topic(document["topic_yaml"]).never_send)
        self._closed = False
        self._budget_lock = Lock()

    @property
    def receipt(self):
        return self._receipt

    def _check(self):
        if self._before_call is not None:
            self._before_call()
        if self._closed:
            raise TransportError("run_closed")
        if self._deadline is not None and time.monotonic() >= self._deadline:
            raise TransportError("deadline_exceeded")

    def _sleep(self, seconds):
        stop = time.monotonic() + seconds
        while (remaining := stop - time.monotonic()) > 0:
            self._check()
            time.sleep(min(remaining, 0.25))

    def _record_charge(self, cost, tokens, charge):
        """Persist a call under the budget lock, reconciling repeat polls."""
        if charge is not None and (cell_id := charge.get("collection_id")):
            charge["metered_usd"] = cost
            for index, previous in enumerate(self._receipt.calls):
                if previous.get("collection_id") != cell_id:
                    continue
                if finite_amount(previous["metered_usd"]):
                    return
                for kind in TOKEN_KINDS:
                    if kind in previous["tokens"]:
                        self._receipt.tokens[kind] -= previous["tokens"][kind]
                self._receipt.calls[index] = charge
                break
            else:
                self._receipt.calls.append(charge)
        elif charge is not None:
            self._receipt.calls.append(charge)
        self._receipt.meter(cost, tokens)
        self._save(self._receipt)

    def _perform(
        self,
        upper,
        send,
        meter,
        *,
        model_call=False,
        http_meter=None,
        charge=None,
        unit=None,
    ):
        spent, unknown = 0.0, False

        def finish(got, url, body):
            nonlocal spent, unknown
            cost, tokens, entry = http_meter(got, url, body)
            with self._budget_lock:
                self._receipt.meter(cost, tokens)
                # Each save rewrites every row; the run's call and budget caps
                # bound them. GET /v1/runs omits them (Desk.runs).
                self._receipt.calls.append(entry)
                if finite_amount(cost):
                    spent += cost
                else:
                    unknown = True
                self._save(self._receipt)
            return cost if finite_amount(cost) else "unknown"

        uid, reserved, key, spec = (
            unit if unit is not None else (None, None, None, None)
        )
        call_id = (uid or uuid4().hex) if http_meter is None else None
        with self._budget_lock:
            self._check()
            if reserved is None:
                if model_call and self._model_calls <= 0:
                    raise TransportError("run_model_call_limit")
                if not finite_amount(upper) or upper > self._remaining:
                    raise TransportError("run_budget_exhausted")
                if self._reserve is not None:
                    if uid is None:
                        self._reserve(upper, model_call)
                    else:
                        self._reserve(upper, model_call, unit=uid, key=key, spec=spec)
                self._remaining -= upper
                if model_call:
                    self._model_calls -= 1
            else:
                upper = reserved
            if call_id is not None:
                self._hooks.call_started(call_id)
        meter_token = (
            self._http.meter_http.set(finish) if http_meter is not None else None
        )
        cost, tokens = None, {}
        got = None
        interrupted = False
        try:
            got = send()
            if meter is not None:
                cost, tokens, charge = meter(got)
        except TransportError as exc:
            interrupted = uid is not None and (
                exc.reason == "run_interrupted"
                or isinstance(exc, UnitAttachmentUnavailable)
            )
            raise
        finally:
            if meter_token is not None:
                self._http.meter_http.reset(meter_token)
            if not interrupted:
                with self._budget_lock:
                    charged = cost if finite_amount(cost) else upper
                    if http_meter is not None:
                        charged = max(spent, upper) if unknown else spent
                    self._remaining += upper - charged
                    if uid is not None:
                        self._receipt.meter(cost, tokens)
                        if charge is not None:
                            self._receipt.calls.append(charge)
                        self._release(
                            upper,
                            charged,
                            unit=uid,
                            receipt=self._receipt,
                            cost=cost if finite_amount(cost) else "unknown",
                        )
                    elif call_id is not None:
                        try:
                            self._record_charge(cost, tokens, charge)
                        finally:
                            self._hooks.call_finished(
                                call_id, cost if finite_amount(cost) else "unknown"
                            )
                    if uid is None:
                        refund_call = model_call and isinstance(
                            got, (RequestNotSent, RequestBlocked)
                        )
                        self._model_calls += int(refund_call)
                        if self._release is not None:
                            self._release(upper, charged, refund_model=refund_call)
                    exceeded = self._remaining < 0
        if exceeded:
            raise TransportError("run_budget_exhausted")
        return got

    def collect(
        self,
        setup_id,
        question,
        *,
        writer=None,
        followup_model=None,
        avoid_domains=(),
        resume_async_handle=None,
        on_async_handle=None,
        collection_id=None,
    ):
        self._check()
        if setup_id not in self._receipt.setups:
            raise TransportError("unplanned_provider_route")
        setup = self._deployment.setups[setup_id]
        profile = setup.profile
        route = None
        if profile.harness and self.units is not None:
            route = self.units.route(
                "agent", vendor=setup.provider, pinned=profile.params.get("model")
            )
            _, upper = setup_range(
                setup,
                self._deployment.prices,
                self._deployment.overlay.cost_priors,
                model=route.model,
            )
        else:
            upper = private_collection_upper(setup, self._deployment.prices)
            if upper is None and self.plan["retention"] == "standard":
                _, upper = setup_range(
                    setup, self._deployment.prices, self._deployment.overlay.cost_priors
                )
        if (
            self.plan["retention"] == "zdr"
            and profile.poll
            and setup.provider == "openai"
        ):
            rule = find_rule(self._deployment, setup.provider, setup.provider_route)
            if "background" in rule.disabled_features:
                profile = replace(profile, poll=None)
        run_date = self.plan.get("run_date") or datetime.now(UTC).date()
        table = self._deployment.prices
        provider = {"codex": "openai", "claude-code": "anthropic"}.get(
            profile.harness, setup.provider
        )
        native = provider in NATIVE_PROVIDERS or bool(profile.harness)
        charge = call_charge(
            "agent" if setup.route == "agent" else "collection",
            provider,
            setup=setup_id,
            model=route.model if route else profile.params.get("model"),
            model_call=native,
            collection=True,
        )
        values = placeholders(
            question,
            profile,
            load_shared(),
            run_date,
            writer=writer,
            extractor_model=self._deployment.writer.model,
        )

        if route is not None:
            cell = self.units.agent_cell(
                route, profile, question, values, upper, charge
            )
            return self._finish_collection(cell)

        def save_handle(handle):
            on_async_handle(handle)
            charge["collection_id"] = collection_id

        def collect():
            return execute_cell(
                profile,
                question,
                values=values,
                transport=self._http,
                resolver=self._keys,
                price_table=self._deployment.prices,
                followup_model=followup_model,
                avoid_domains=avoid_domains,
                study_date=run_date,
                sleep=self._sleep,
                resume_async_handle=resume_async_handle,
                on_async_handle=(
                    save_handle
                    if on_async_handle is not None and resume_async_handle is None
                    else None
                ),
            )

        def settle(cell):
            metering = cell.get("cost", {})
            entry = charge.copy()
            if profile.harness:
                if isinstance(cell.get("model"), str) and (
                    cell["model"] in table.models or not entry.get("model")
                ):
                    entry["model"] = cell["model"]
                tokens, entry = harness_charge(entry, cell, table, on_date=run_date)
            else:
                tokens, entry = collection_charge(
                    entry, profile, metering.get("usage", []), table, on_date=run_date
                )
            if cell.get("error_class") == "pre_send_error" and not cell.get(
                "submission_accepted"
            ):
                for key in charge:
                    if key.endswith("_usd"):
                        entry[key] = 0.0
                return 0.0, tokens, entry
            accepted = (
                metering.get("basis") == "measured"
                if profile.poll and not profile.harness
                else cell.get("status") in {"ok", "partial", "empty", "refused"}
            )
            cost = (
                metering.get("usd")
                if accepted
                and metering.get("basis") != "estimate"
                and not cell.get("uncertain_submission")
                else None
            )
            return cost, tokens, entry

        def meter_http(response, url, body):
            if isinstance(response, RequestNotSent) or (
                response is not None and response.status_code in UNBILLED_HTTP_STATUSES
            ):
                entry = {
                    key: 0.0 if key.endswith("_usd") else value
                    for key, value in charge.items()
                }
                return 0.0, {}, entry
            if response is None or not 200 <= response.status_code < 300:
                return None, {}, charge.copy()
            body_received = response.body
            if provider == "anthropic" and isinstance(body_received, str):
                try:
                    body_received = _claude_messages_response(body_received)
                except (AttributeError, KeyError, TypeError, ValueError):
                    body_received = {}
            evidence = usage_evidence(body_received)
            request = billing_request(url, body or {})
            calls = [{"request": request, "response": evidence}]
            entry = charge.copy()
            if native:
                entry["model"] = request.get("model") or entry.get("model")
            tokens, entry = collection_charge(
                entry, profile, calls, table, on_date=run_date
            )
            priced = price_usage(profile, calls, 1, table)
            return (
                priced["usd"] if priced["basis"] == "measured" else None,
                tokens,
                entry,
            )

        if resume_async_handle is not None:
            # Polling the accepted task must not reserve or settle it again.
            charge["collection_id"] = collection_id
            cost, tokens = None, {}
            try:
                cell = collect()
                cost, tokens, charge = settle(cell)
            finally:
                with self._budget_lock:
                    if collection_id is None or not any(
                        row.get("collection_id") == collection_id
                        for row in self._receipt.calls
                    ):
                        # A crash before the original save leaves the ledger
                        # charging the reservation even if usage is recovered.
                        self._receipt.cost_unknown = True
                    self._record_charge(cost, tokens, charge)
        else:
            cell = self._perform(
                upper,
                collect,
                settle if profile.harness or profile.poll else None,
                model_call=bool(profile.harness),
                http_meter=None if profile.harness or profile.poll else meter_http,
                charge=charge,
            )
        return self._finish_collection(cell)

    def _finish_collection(self, cell):
        if self._http.failure:
            raise TransportError(self._http.failure)
        transient = collection_transient(cell)
        if transient and self.plan["retention"] == "standard":
            raise TransportError("collection_temporarily_unavailable")
        if transient:
            return {"status": "temporarily_unavailable"}
        return cell

    def model(self, target, payload, *, max_output_tokens, role="writer"):
        """Send one bounded Local model call, using the caller's existing payload."""
        if (
            type(max_output_tokens) is not int
            or not 1 <= max_output_tokens <= MAX_MODEL_OUTPUT_TOKENS
        ):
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

        # Keep the existing ceiling for small replies and allow time for long inventories.
        output_timeout = max(120, min(300, max_output_tokens / 20))

        def send():
            timeout = output_timeout
            if self._deadline is not None:
                timeout = min(timeout, self._deadline - time.monotonic())
            try:
                return self._http.request(
                    "POST",
                    endpoint.url,
                    headers={},
                    json_body=body,
                    timeout_seconds=max(0.01, timeout),
                )
            except RequestNotSent as exc:
                return exc
            except ProviderTransportUnavailable:
                return None
            except RequestBlocked as exc:
                return exc

        def settle(response, _url, _body):
            entry = call_charge(
                role, target.provider, model=target.model, model_call=True
            )
            if isinstance(response, RequestNotSent) or (
                response is not None and response.status_code in UNBILLED_HTTP_STATUSES
            ):
                return 0.0, {}, {**entry, "model_list_usd": 0.0, "billed_usd": 0.0}
            if response is None or response.status_code != 200:
                return None, {}, entry
            return model_charge(
                role,
                target,
                usage_evidence(response.body),
                self._deployment.prices,
                on_date=self.plan.get("run_date"),
            )

        for delay in (0, 0.5, 1):
            if delay:
                self._sleep(delay)
            response = self._perform(
                upper, send, None, model_call=True, http_meter=settle
            )
            if isinstance(response, RequestBlocked):
                raise TransportError("never_send_blocked") from None
            self._check()
            if response is None or isinstance(response, RequestNotSent):
                continue
            status = response.status_code
            if status == 200:
                return response.body
            if status in (408, 429) or 500 <= status < 600:
                continue
            if status in (401, 403):
                raise TransportError("model_call_failed")
            raise ModelCallFailed("model_call_failed")
        raise ModelTemporarilyUnavailable()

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
