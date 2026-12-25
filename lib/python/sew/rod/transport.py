"""Apply retention policy to the requests built by Insight and Local models."""

from __future__ import annotations

import copy
import re
import time
from collections.abc import Mapping
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import uuid4

from ..cost_model import model_cost
from ..insight.cost import reported_usd, usage_evidence
from ..insight.run import RequestBlocked, is_pre_send_error
from ..topic.catalog import TopicError
from .report_cost import _disjoint, response_tokens
from ..providers import HttpResponse
from .budget import NO_BUDGET
from .credentials import HOSTS, auth_headers, direct_transport
from .options import provider_option
from .request import RodError, finite_amount
from .zdr import allowed_tools, find_rule, route_name

FIRECRAWL_SCRAPE = "https://api.firecrawl.dev/v2/scrape"
ATTESTATION = "The paying account must enable provider ZDR before this route can run."
UNBILLED_HTTP_STATUSES = {401, 403, 429}
BLOCKED_HEADERS = {
    "authorization",
    "x-api-key",
    "x-subscription-token",
    "x-goog-api-key",
}
MODEL_ENDPOINTS = {
    "openai": "https://api.openai.com/v1/chat/completions",
    "anthropic": "https://api.anthropic.com/v1/messages",
    "xai": "https://api.x.ai/v1/responses",
}


class TransportError(RodError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(
            ATTESTATION if reason == "zdr_attestation_required" else reason
        )


class ProviderTransportUnavailable(OSError):
    """The outbound transport returned no HTTP response."""


class RequestNotSent(ConnectionRefusedError):
    """Connection setup failed before the provider could receive the request."""


class CallAdmissionRefused(TransportError):
    """Current deployment policy refused the call before provider dispatch."""


@dataclass(frozen=True)
class Target:
    provider: str
    route: str
    credential: str
    method: str
    url: str
    model: str | None = None
    scrape: bool = False
    handle: str | None = None

    def matches(self, method, url, body):
        actual = urlsplit(url)
        expected = urlsplit(self.url)
        if (
            method != self.method
            or actual.netloc != expected.netloc
            or actual.scheme != "https"
        ):
            return False
        if self.model is not None and (body or {}).get("model") != self.model:
            return False
        if (
            self.provider == "parallel"
            and self.route.startswith(("search", "extract"))
            and not self.handle
        ):
            if (
                route_name(self.provider, self.route.split(".")[0], url, body or {})
                != self.route
            ):
                return False
        if (
            self.provider == "firecrawl"
            and self.route == "search"
            and bool((body or {}).get("scrapeOptions")) != self.scrape
        ):
            return False
        if self.handle:
            pattern = re.escape(expected.path).replace(
                re.escape(self.handle), r"[\w-]{1,160}"
            )
            return re.fullmatch(pattern, actual.path, flags=re.ASCII) is not None
        return expected.path == actual.path and (not actual.query or method == "GET")


def profile_targets(setup):
    profile = setup.profile
    main = Target(
        setup.provider,
        setup.provider_route,
        profile.credential,
        profile.method,
        profile.endpoint,
        profile.params.get("model"),
        bool(profile.params.get("scrapeOptions")),
    )
    yield main
    if main.provider == "firecrawl" and main.scrape:
        yield Target(main.provider, "scrape", main.credential, "POST", FIRECRAWL_SCRAPE)
    for step in profile.post_steps:
        method, _, endpoint = step["endpoint"].rpartition(" ")
        operation = "extract" if main.provider == "parallel" else "scrape"
        route = route_name(main.provider, operation, endpoint, step["params"])
        yield Target(main.provider, route, main.credential, method or "POST", endpoint)
    if profile.poll:
        poll = profile.poll
        endpoints = [("GET", poll["status_url"])]
        if poll["result_url"]:
            endpoints.append(("GET", poll["result_url"]))
        if poll["stop"]:
            endpoints.append(poll["stop"])
        for method, endpoint in endpoints:
            yield Target(
                main.provider,
                main.route,
                main.credential,
                method,
                endpoint,
                handle="{" + poll["id_name"] + "}",
            )


def model_target(model):
    if model.execution != "api" or model.provider not in MODEL_ENDPOINTS:
        raise TransportError("local_api_route_required")
    return Target(
        model.provider,
        model.route,
        model.provider,
        "POST",
        MODEL_ENDPOINTS[model.provider],
        model.model,
    )


def _strip_firecrawl_media(body):
    for key in (
        "actions",
        "domainTools",
        "alexandria",
        "agentIndexOnly",
        "agentRequestId",
    ):
        body.pop(key, None)
    if "formats" in body:
        body["formats"] = [
            fmt
            for fmt in body["formats"]
            if (fmt.get("type") if isinstance(fmt, Mapping) else fmt)
            in {"markdown", "html", "rawHtml", "links", "summary", "json"}
        ] or ["markdown"]


def apply_controls(target, rule, body):
    if body is None:
        return None
    payload = copy.deepcopy(dict(body))
    for key in rule.disabled_features:
        payload.pop(key, None)
    payload.update(copy.deepcopy(rule.controls))
    if target.provider in {"openai", "xai"}:
        payload["store"] = False
    if rule.basis == "default_endpoint" and target.provider == "parallel":
        if urlsplit(target.url).hostname != "eu.parallel.ai" or (
            target.route,
            payload.get("mode"),
        ) not in {("search.eu.basic", "basic"), ("extract.eu.fast", "fast")}:
            raise TransportError("zdr_route_unavailable")
        payload.pop("advanced_settings", None)
    tools = payload.get("tools") or []
    if "tools" in payload:
        payload["tools"] = allowed_tools(tools, rule.disabled_features)
    if not payload.get("tools"):
        if body.get("tools") or tools:
            raise TransportError("zdr_route_unavailable")
        if "tools" in body or "tools" in payload:
            payload.pop("tool_choice", None)
    if target.provider == "firecrawl":
        _strip_firecrawl_media(payload)
        if target.route == "search":
            if "sources" in payload:
                payload["sources"] = [
                    source
                    for source in payload["sources"]
                    if source.get("type") in {"web", "news"}
                ] or [{"type": "web"}]
            if "scrapeOptions" in payload:
                if not target.scrape:
                    raise TransportError("unplanned_provider_route")
                # Search's end-to-end flag covers the embedded scrape as well.
                _strip_firecrawl_media(payload["scrapeOptions"])
    if (
        target.provider == "perplexity"
        and "model" in payload
        and payload["model"]
        not in {"sonar", "sonar-pro", "sonar-reasoning-pro", "sonar-deep-research"}
    ):
        raise TransportError("zdr_route_unavailable")
    return payload


def _failure(target, rule, response, *, probe=False):
    body = response.body
    ok = 200 <= response.status_code < 300
    if (
        target.provider == "firecrawl"
        and response.status_code == 403
        and rule.refusal
        and rule.refusal_source
    ):
        field, value = rule.refusal
        if isinstance(body, Mapping) and body.get(field) == value:
            return "zdr_attestation_required"
    if rule.basis == "verified_header" and ok:
        headers = {name.lower(): value for name, value in response.headers.items()}
        header = (
            rule.verification
            if rule.verification != "none"
            else "x-zero-data-retention"
        )
        if str(headers.get(header, "")).strip().lower() != "true":
            return "zdr_attestation_required"
    if probe and (
        not ok or not isinstance(body, Mapping) or body.get("success") is False
    ):
        return "zdr_preflight_unavailable"
    return None


def _probe_body(target):
    if target.provider == "firecrawl":
        if target.route == "scrape":
            return {"url": "https://example.com/", "formats": ["markdown"]}
        if target.route == "search":
            return {"query": "example.com", "limit": 1}
    if (
        target.provider == "xai"
        and target.url == MODEL_ENDPOINTS["xai"]
        and target.model
    ):
        return {"model": target.model, "input": "Reply OK.", "max_output_tokens": 64}
    raise TransportError("zdr_route_unavailable")


def _probe_price(target, body, table, response=None):
    if target.provider == "firecrawl":
        row = table.vendors.get("firecrawl", {})
        # Reserve a full ZDR search block, and prefer billed credits when present.
        credits = 10 if target.route == "search" else 1
        if response is None:
            rate = row.get("usd_per_credit_upper_bound", row.get("usd_per_credit"))
        else:
            rate = row.get("usd_per_credit")
            data = response.body if isinstance(response.body, Mapping) else {}
            credits = data.get("creditsUsed", credits)
        return rate * credits if finite_amount(rate) and finite_amount(
            credits
        ) else None, {}
    if response is None:
        counts = {"input": 256, "output": body["max_output_tokens"]}
    else:
        counts, _, complete = response_tokens("xai", usage_evidence(response.body))
        if not complete:
            return None, {}
    amount = model_cost(
        target.model, {**counts, "accounting_source": "estimate"}, table
    )["amount_usd"]
    # Price the inclusive output; record reasoning separately from it.
    return amount, _disjoint(counts)


PROBE_ATTEMPTS = 2


def _requires_probe(target, rule):
    return (
        not target.handle
        and rule is not None
        and rule.basis in {"per_request", "verified_header"}
    )


def zdr_probe_reservation(deployment, targets):
    probes = {}
    for target in targets:
        rule = find_rule(deployment, target.provider, target.route)
        if _requires_probe(target, rule):
            probes[target.credential, target.url, target.model] = target
    total = 0.0
    for target in probes.values():
        rule = find_rule(deployment, target.provider, target.route)
        body = apply_controls(target, rule, _probe_body(target))
        upper, _ = _probe_price(target, body, deployment.prices)
        if upper is None:
            raise RodError("A planned ZDR probe has no price for admission.")
        total += upper * PROBE_ATTEMPTS
    return total


class RunTransport:
    """Admit content only after every planned verification probe has passed."""

    def __init__(
        self,
        request,
        deployment,
        keys,
        targets,
        *,
        guard,
        cap,
        transport=None,
        hooks=NO_BUDGET,
        record_probe=None,
        deadline=None,
        before_send=None,
        current_deployment=None,
        admission_lock=None,
    ):
        if request.keys != keys.mode:
            raise TransportError("key_mode_mismatch")
        self._request = request
        self._deployment = deployment
        # Admin revocations and provider changes apply to the next ZDR send.
        self._current = current_deployment or (lambda: deployment)
        self._admission_lock = admission_lock
        self._keys = keys
        self._transport = transport or direct_transport()
        self._guard = guard
        self._hooks = hooks
        self._record_probe = record_probe
        self._cap = cap
        self._deadline = deadline
        self._before_send = before_send
        self.meter_http = ContextVar("meter_http", default=None)
        self._spent = 0.0
        self._probes = {}
        self._ready = False
        self._failed = None
        self._targets = tuple(dict.fromkeys(targets))
        self.bases = {}
        for target in self._targets:
            endpoint = urlsplit(target.url)
            if (
                endpoint.netloc not in HOSTS.get(target.provider, ())
                or endpoint.scheme != "https"
                or not target.credential
            ):
                raise TransportError("local_api_route_required")
            option = provider_option(
                request,
                deployment,
                target.provider,
                target.route,
                "api",
                credential=target.credential,
            )
            if not option["available"]:
                if target.provider in deployment.disabled_providers:
                    reason = (
                        "zdr_route_unavailable"
                        if request.retention == "zdr"
                        else "provider_disabled"
                    )
                    raise TransportError(reason)
                raise RodError(option["reason"])
            if request.retention == "zdr":
                rule = self._rule(target)
                if not self._host_key_attested(target, rule, deployment):
                    raise TransportError("zdr_attestation_required")
                if target.provider == "firecrawl" and (
                    endpoint.path,
                    target.route,
                    target.method,
                ) not in {
                    ("/v2/search", "search", "POST"),
                    ("/v2/scrape", "scrape", "POST"),
                }:
                    raise TransportError("zdr_route_unavailable")
                self.bases.setdefault(target.provider, {})[target.route] = option[
                    "zdr"
                ]["label"]
                if _requires_probe(target, rule):
                    self._probes[target.credential, target.url, target.model] = target

    def close(self):
        self._ready = False
        self._failed = self._failed or "run_closed"
        self._request = None
        self._guard = None

    @property
    def spent(self):
        return self._spent

    @property
    def failure(self):
        return self._failed

    def _rule(self, target):
        return find_rule(self._deployment, target.provider, target.route)

    def _host_key_attested(self, target, rule, deployment):
        """Whether this run's host key is the one bound to the account attestation."""
        if self._keys.mode != "host" or rule.basis != "account_attested":
            return True
        digest = deployment.host_account_keys.get(target.credential)
        if digest is None:
            return True
        key, _ = self._keys.resolve(target.credential)
        return sha256(key.encode()).hexdigest() == digest

    def _stop(self, reason, error=TransportError):
        self._failed = reason
        raise error(reason)

    def _send(
        self, target, method, url, headers, body, timeout, *, meter=None, rule=None
    ):
        key, _ = self._keys.resolve(target.credential)
        headers = {
            name: value
            for name, value in headers.items()
            if name.lower() not in BLOCKED_HEADERS
        }
        if self._keys.contains([url, headers, body]):
            self._stop("credential_in_content")
        supplied_headers = {name.lower() for name in headers}
        defaults = {
            name: value
            for name, value in auth_headers(target.provider, key).items()
            if name.lower() not in supplied_headers
        }
        response = None
        unsent = None
        call_id = uuid4().hex if meter is not None else None
        # Desk admin updates share this lock. A call admitted here may finish
        # under the old policy, but provider I/O must never hold the desk lock.
        lock = self._admission_lock if rule is not None else None
        with lock if lock is not None else nullcontext():
            if rule is not None:
                current = self._current()
                option = provider_option(
                    self._request,
                    current,
                    target.provider,
                    target.route,
                    "api",
                    credential=target.credential,
                )
                if not option["available"]:
                    self._stop("zdr_route_unavailable", CallAdmissionRefused)
                if not self._host_key_attested(target, rule, current):
                    self._stop("zdr_attestation_required", CallAdmissionRefused)
            if self._before_send is not None:
                self._before_send()
            if self._deadline is not None:
                remaining = self._deadline - time.monotonic()
                if remaining <= 0:
                    self._stop("deadline_exceeded")
                timeout = min(timeout, remaining)
            if call_id is not None:
                self._hooks.call_started(call_id)
        try:
            response = self._transport.request(
                method,
                url,
                headers={**headers, **defaults},
                json_body=body,
                timeout_seconds=timeout,
            )
        except Exception as exc:
            if is_pre_send_error(exc):
                unsent = RequestNotSent("provider_request_not_sent")
        finally:
            if call_id is not None:
                cost = "unknown"
                try:
                    cost = meter(unsent if unsent is not None else response, url, body)
                finally:
                    self._hooks.call_finished(call_id, cost)
        if unsent is not None:
            raise unsent from None
        if response is not None and self._keys.contains(
            [response.body, dict(response.headers)]
        ):
            self._stop("credential_in_response")
        return response

    def preflight(self):
        if self._failed:
            self._stop(self._failed)
        if self._ready:
            return
        # Resolve each credential before sending even a content-free probe.
        for target in self._targets:
            self._keys.resolve(target.credential)
        for target in sorted(
            self._probes.values(), key=lambda target: target.route != "scrape"
        ):
            self._probe(target)
        self._ready = True

    def _probe(self, target):
        rule = self._rule(target)
        body = apply_controls(target, rule, _probe_body(target))
        self._guard.check(body)
        upper, _ = _probe_price(target, body, self._deployment.prices)

        def meter(got, _url, _body):
            cost, billed, counts = None, None, {}
            if isinstance(got, RequestNotSent) or (
                got is not None and got.status_code in UNBILLED_HTTP_STATUSES
            ):
                cost = billed = 0.0
            elif got is not None and 200 <= got.status_code < 300:
                cost, counts = _probe_price(target, body, self._deployment.prices, got)
                billed = reported_usd(usage_evidence(got.body), target.provider)
            self._spent += upper if cost is None else cost
            if self._record_probe is not None:
                self._record_probe(
                    {
                        "provider": target.provider,
                        "route": target.route,
                        "usd": cost,
                        "billed_usd": billed,
                        "reserved_usd": upper,
                        "tokens": counts,
                    }
                )
            return "unknown" if cost is None else cost

        for _ in range(PROBE_ATTEMPTS):
            if upper is None or self._spent + upper > self._cap:
                self._stop("zdr_preflight_budget")
            try:
                got = self._send(
                    target,
                    target.method,
                    target.url,
                    {},
                    body,
                    15,
                    meter=meter,
                    rule=rule,
                )
            except RequestNotSent:
                got = None
            failure = (
                _failure(target, rule, got, probe=True)
                if got is not None
                else "zdr_preflight_unavailable"
            )
            if self._spent > self._cap:
                self._stop("zdr_preflight_budget")
            if failure is None:
                return
            if failure == "zdr_attestation_required":
                self._stop(failure)
        self._stop("zdr_preflight_unavailable")

    def request(self, method, url, *, headers, json_body, timeout_seconds):
        if self._failed or not self._ready:
            self._stop(self._failed or "zdr_preflight_required")
        target = next(
            (
                target
                for target in self._targets
                if target.matches(method, url, json_body)
            ),
            None,
        )
        if target is None:
            self._stop("unplanned_provider_route")
        rule = None
        if self._request.retention == "zdr":
            rule = self._rule(target)
            json_body = apply_controls(target, rule, json_body)
        try:
            self._guard.check([url, dict(headers), json_body])
        except TopicError:
            raise RequestBlocked("blocked_term") from None
        response = self._send(
            target,
            method,
            url,
            headers,
            json_body,
            timeout_seconds,
            meter=self.meter_http.get(),
            rule=rule,
        )
        if response is None:
            raise ProviderTransportUnavailable("provider_transport_unavailable")
        if rule is not None and (failure := _failure(target, rule, response)):
            self._stop(failure)
        if not 200 <= response.status_code < 300:
            return HttpResponse(response.status_code, None)
        return response
