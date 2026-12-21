"""Bind one broker account at a time and record changes before using it."""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime

from .. import host
from ..harnesses import claude_code, codex
from ..host import HostUnavailable, PoolUnavailable
from ..judge_transport import ClaudeUsageLimit, CodexUsageLimit, JudgeTransportError
from .catalog import InsightError
from .run import now

DEFAULT_MAX_ACCOUNT_SWITCHES = 2
AUTH_FAILURE = "harness_auth_failed"
IDENTITY_CHANGED = "grading model/auth identity changed; regrade in a new tree"
SUBSCRIPTION_LIMIT = "Claude subscription limit reached"
REASONS = {
    "usage_limit": "The bound account reached its subscription limit.",
    "auth_failures": "The bound account reached the consecutive authentication failure threshold.",
    "resume": "The pool assigned a different account on resume.",
    "operator": "The operator requested a different broker provider on resume.",
    "pool_exhausted": "pool exhausted: switch limit reached",
}


class GradeUsageLimit(InsightError):
    def __init__(
        self,
        reset_at: str | None,
        *,
        during_preflight: bool = False,
        reason: str = SUBSCRIPTION_LIMIT,
        recovery: str | None = None,
    ) -> None:
        self.reset_at = reset_at
        self.during_preflight = during_preflight
        self.reason = reason
        reset = f" (resets {reset_at})" if reset_at else ""
        self.stop_message = f"{reason}{reset}."
        if recovery is None:
            if during_preflight:
                recovery = (
                    "Run the same command after the limit resets."
                    if reset_at or reason == SUBSCRIPTION_LIMIT
                    else "Run the same command once an account is available."
                )
            else:
                recovery = "Run the same command to resume the grade."
        super().__init__(f"{self.stop_message} {recovery}")

    @classmethod
    def from_refusal(cls, exc, role, *, during_preflight=False):
        options = (
            {"reason": f"Codex usage limit reached for the {role} role"}
            if isinstance(exc, CodexUsageLimit)
            else {}
        )
        return cls(exc.reset_at, during_preflight=during_preflight, **options)


def auth_failure(exc: BaseException) -> bool:
    cause = exc if isinstance(exc, JudgeTransportError) else exc.__cause__
    return (
        isinstance(cause, JudgeTransportError)
        and str(cause).partition(":")[0] == AUTH_FAILURE
    )


def consumer_tag(command, run_id, tree):
    value = f"sew-{command}:{run_id}/{tree}"
    if re.fullmatch(r"[A-Za-z0-9._:/-]{1,128}", value):
        return value
    safe = re.sub(r"[^A-Za-z0-9._:/-]", "-", value)
    return f"{safe[:79]}-{hashlib.sha256(value.encode()).hexdigest()[:16]}-{safe[-31:]}"


def claude_broker(identity):
    return (
        identity["harness"] == claude_code.SPEC.id
        and identity.get("auth_source") == "broker"
    )


def adopt_legacy_codex_providers(previous, requests):
    """Fill unknown Codex broker providers for identity comparisons on resume."""
    if previous is None:
        return None
    adopted = dict(previous)
    for role, identity in requests.items():
        old = previous.get(role)
        if (
            identity["harness"] == codex.SPEC.id
            and identity.get("auth_source") == "broker"
            and identity.get("broker_provider") is not None
            and isinstance(old, dict)
            and old.get("broker_provider") is None
            and {**old, "broker_provider": identity["broker_provider"]} == identity
        ):
            adopted[role] = identity
    return adopted


def check_requests(
    previous, requests, allow_provider_change, *, allow_codex_provider_change=False
):
    if previous is None or previous == requests:
        return
    if allow_provider_change and previous.keys() == requests.keys():
        for role, identity in requests.items():
            old = previous[role]
            if identity == old:
                continue
            if (
                isinstance(old, dict)
                and (
                    (claude_broker(identity) and old.get("broker_provider"))
                    or (
                        allow_codex_provider_change
                        and identity["harness"] == codex.SPEC.id
                        and identity.get("auth_source") == "broker"
                    )
                )
                and {
                    **old,
                    "broker_provider": identity["broker_provider"],
                }
                == identity
            ):
                continue
            break
        else:
            return
    raise InsightError(IDENTITY_CHANGED)


def record_switch(meta, previous, requests, trigger, pool, consumer, *, decision=None):
    stamp = now()
    meta.setdefault("request_identity_history", []).append(
        {
            "requests": previous,
            "replaced_by": requests,
            "until": stamp,
            "recorded_at": stamp,
            "reason": REASONS[trigger],
            "operator_decision": decision,
            "trigger": trigger,
            "pool": pool,
            "consumer": consumer,
        }
    )
    if requests is not None:
        meta["requests"] = requests


def _reset_time(value):
    # The transport can also report a display-only reset without a date.
    if value:
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is not None:
                return parsed
        except ValueError:
            pass
    return None


class AccountRouter:
    def __init__(
        self, pool, consumer, max_switches, auth_threshold, lock, meta, persist
    ):
        self.pool = pool
        self.consumer = consumer
        self.max_switches = max_switches
        self.auth_threshold = auth_threshold
        self.lock = lock
        self.meta = meta
        self.persist = persist
        self.provider = None
        self.generation = 0
        self.other_switches = lambda: 0
        self.refused = {}
        self.auth_failures = 0
        self.terminal = None

    def _select(self, requests, role=None, *, trigger=None):
        identity = (
            requests[role]
            if role
            else next(
                request for request in requests.values() if claude_broker(request)
            )
        )
        instant = datetime.now(UTC)
        excluded = [
            provider
            for provider, reset in self.refused.items()
            if provider == self.provider
            or (expiry := _reset_time(reset)) is None
            or expiry > instant
        ]
        model = identity["model"]
        try:
            receipt = host.get_host().harness_auth(
                "claude-code",
                model=None if model == "harness default" else model,
                pool=self.pool,
                exclude_providers=excluded,
                consumer=self.consumer,
            )
        except PoolUnavailable as exc:
            reason = "No eligible account in the Claude token pool"
            if trigger == "auth_failures":
                reason += " after repeated authentication failures"
            raise GradeUsageLimit(
                exc.earliest_reset_at,
                during_preflight=self.provider is None,
                reason=reason,
            ) from None
        provider = receipt.get("provider")
        if (
            not isinstance(provider, str)
            or not provider.strip()
            or provider in excluded
        ):
            raise HostUnavailable(
                "token pool did not return an eligible broker provider"
            )
        return provider, {
            role: {**request, "broker_provider": provider}
            if claude_broker(request)
            else request
            for role, request in requests.items()
        }

    def bind(self, requests, previous, *, roles=None):
        with self.lock:
            requests = {
                role: {**identity, "pool": self.pool}
                if claude_broker(identity)
                else identity
                for role, identity in requests.items()
            }
            if not any(claude_broker(identity) for identity in requests.values()):
                raise InsightError(
                    "--claude-token-pool requires broker auth and a claude-code harness"
                )
            comparable = adopt_legacy_codex_providers(previous, requests)
            check_requests(comparable, requests, True)
            active = [
                role
                for role, identity in requests.items()
                if claude_broker(identity) and (roles is None or role in roles)
            ]
            if not active:
                for role, request in requests.items():
                    if request.get("pool"):
                        request["broker_provider"] = (
                            (previous or {}).get(role) or {}
                        ).get("broker_provider")
                self.meta["requests"] = requests
                return requests
            provider, requests = self._select(requests, active[0])
            if (
                comparable is not None
                and comparable != requests
                and any(
                    identity.get("pool") and identity.get("broker_provider")
                    for identity in comparable.values()
                    if isinstance(identity, dict)
                )
            ):
                self._check_switch_limit(previous)
                self._switch(previous, requests, "resume")
            self.provider = provider
            self.meta["requests"] = requests
            return requests

    def _check_switch_limit(self, previous, *, trigger=None):
        if self.generation + self.other_switches() < self.max_switches:
            return
        record_switch(
            self.meta, previous, None, "pool_exhausted", self.pool, self.consumer
        )
        self.persist()
        instant = datetime.now(UTC)
        times = [
            (expiry, reset)
            for reset in self.refused.values()
            if (expiry := _reset_time(reset)) is not None and expiry > instant
        ]
        reset = (
            min(times)[1]
            if times
            else next(
                (
                    reset
                    for reset in self.refused.values()
                    if reset and _reset_time(reset) is None
                ),
                None,
            )
        )
        reason = "Account switch limit reached"
        if trigger == "auth_failures":
            reason += " after repeated authentication failures"
        raise GradeUsageLimit(reset, reason=reason)

    def _switch(self, previous, requests, trigger):
        original = self.meta.copy()
        history = self.meta.get("request_identity_history")
        record_switch(self.meta, previous, requests, trigger, self.pool, self.consumer)
        try:
            self.persist()
        except BaseException:
            if history is not None:
                history.pop()
            self.meta.clear()
            self.meta.update(original)
            raise
        self.generation += 1

    def clear_auth_failures(self, generation):
        with self.lock:
            if generation == self.generation:
                self.auth_failures = 0

    def call(self, role, dispatch):
        while True:
            with self.lock:
                if self.terminal is not None:
                    if isinstance(self.terminal, GradeUsageLimit):
                        raise GradeUsageLimit(
                            self.terminal.reset_at, reason=self.terminal.reason
                        )
                    if isinstance(self.terminal, OSError):
                        raise OSError(str(self.terminal))
                    raise HostUnavailable(str(self.terminal))
                provider, generation = self.provider, self.generation
            try:
                reply = dispatch(provider, generation)
            except JudgeTransportError as exc:
                if isinstance(exc, ClaudeUsageLimit):
                    trigger, reset = "usage_limit", exc.reset_at
                elif auth_failure(exc):
                    trigger, reset = "auth_failures", None
                else:
                    self.clear_auth_failures(generation)
                    raise
                with self.lock:
                    if self.terminal is not None or generation != self.generation:
                        continue
                    if trigger == "auth_failures":
                        self.auth_failures += 1
                        if self.auth_failures < self.auth_threshold:
                            continue
                    self.refused[provider] = reset
                    try:
                        previous = self.meta["requests"]
                        self._check_switch_limit(previous, trigger=trigger)
                        provider, requests = self._select(previous, role, trigger=trigger)
                        self._switch(previous, requests, trigger)
                        self.provider = provider
                        self.auth_failures = 0
                    except (GradeUsageLimit, HostUnavailable, OSError) as stop:
                        self.terminal = stop
                        raise
            else:
                self.clear_auth_failures(generation)
                return reply


def account_summary(meta):
    history = meta.get("request_identity_history", [])
    requests = meta.get("requests", {})
    uses_pool = any(identity.get("pool") for identity in requests.values()) or any(
        entry.get("pool") for entry in history
    )
    if not (uses_pool or history):
        return None
    accounts = {
        provider
        for identities in (
            requests,
            *(entry.get("requests") or {} for entry in history),
            *(entry.get("replaced_by") or {} for entry in history),
        )
        for identity in (identities.values() if isinstance(identities, dict) else ())
        if isinstance(identity, dict) and (provider := identity.get("broker_provider"))
    }
    accounts.update(
        replaced
        for entry in history
        if isinstance(replaced := entry.get("replaced_by"), str)
    )
    accounts.update(meta.get("grading_cost", {}).get("claude_calls_by_provider", {}))
    return {
        "used_pool": uses_pool,
        "account_count": len(accounts),
        "switches": [
            {
                "time": entry.get("until") or entry.get("recorded_at"),
                "trigger": entry.get("trigger", "legacy"),
            }
            for entry in history
        ],
    }


def account_method_lines(summary):
    if not summary:
        return []
    pool = (
        "used a token pool" if summary["used_pool"] else "used explicit broker accounts"
    )
    return [
        f"- Grading {pool} and bound {summary['account_count']} distinct accounts.",
        *(
            f"- {entry['time'] or 'Time unrecorded'} (`{entry['trigger']}`)."
            for entry in summary["switches"]
        ),
    ]
