"""Select Agent OS worker classes without reading host registries or credentials files."""

from __future__ import annotations

import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import sleep

from .host import AgentOsHost, HostUnavailable, get_host
from .judge_transport import HarnessJudgeTransport, HarnessUsageLimit, JudgeTransportError


class WorkerClassHostFailure(HostUnavailable):
    """The SDK could not obtain valid worker-class data from the host."""


_SDK_SERVICE_UNAVAILABLE = "Worker class host service unavailable"
# The SDK exposes credential refusals as a type, but resolution refusals as
# these messages. Match only the known refusals and fail closed on other errors.
_SDK_RESOLUTION_REFUSALS = (
    "is unknown, disabled, or unavailable in the live registry",
    "has conflicting or incomplete runtime profile policy",
    "uses a harness this SDK cannot serve",
    "does not declare a supported OAuth broker route",
    "requires an API key or another forbidden fallback",
    "has no matching token account declaration",
    "does not allow the requested model",
)


def worker_class_sdk():
    host = get_host()
    sdk = host.plugin if isinstance(host, AgentOsHost) else host
    if any(
        not callable(getattr(sdk, name, None))
        for name in (
            "resolve_worker_class",
            "worker_class_capacity",
            "worker_class_auth",
            "worker_class_chain",
        )
    ):
        raise HostUnavailable("host too old for worker classes")
    return sdk


def _field(value, name, default=None):
    return (
        value.get(name, default)
        if isinstance(value, Mapping)
        else getattr(value, name, default)
    )


@dataclass(frozen=True)
class WorkerClassRole:
    candidates: tuple[str, ...]
    model: str | None
    model_change_reason: str | None = None
    transport_options: dict = field(default_factory=dict)
    required_harness: str | None = None


class WorkerClassStop(HostUnavailable):
    def __init__(self, role, reasons, reset_at):
        self.reset_at = reset_at
        details = ", ".join(f"{name}: {reason}" for name, reason in reasons.items())
        self.reason = f"No eligible worker class for the {role} role: {details}"
        reset = f" (earliest reset {reset_at})" if reset_at else " (reset unknown)"
        super().__init__(self.reason + reset)


def _earliest_reset(resets):
    dated = []
    for reset in filter(None, resets):
        try:
            instant = datetime.fromisoformat(str(reset))
            if instant.tzinfo is None:
                instant = instant.replace(tzinfo=UTC)
            dated.append((instant, str(reset)))
        except ValueError:
            continue
    return min(dated)[1] if dated else next(iter(filter(None, resets)), None)


class WorkerClassRouter:
    def __init__(
        self,
        roles,
        consumer,
        lock,
        metadata,
        persist,
        *,
        max_switches=0,
        auth_threshold=1,
        other_switches=lambda: 0,
        candidate_refusal=None,
    ):
        self.roles = roles
        self.consumer = consumer
        self.lock = lock
        self.metadata = metadata
        self.persist = persist
        self.max_switches = max_switches
        self.auth_threshold = auth_threshold
        self.other_switches = other_switches
        self.candidate_refusal = candidate_refusal
        self.sdk = worker_class_sdk()
        # Host discovery loads the optional SDK when it is available.
        self._sdk_host_unavailable = getattr(
            sys.modules.get("agent_os_app_sdk.host"), "HostUnavailable", HostUnavailable
        )
        self.bindings = {}
        self.refused = {role: {} for role in roles}
        self.terminal = {}
        self.auth_failures = dict.fromkeys(roles, 0)
        self.switches = 0

    def _sdk_call(self, operation, *args, refusal_name=None, **kwargs):
        if refusal_name is None and args and isinstance(args[0], str):
            refusal_name = args[0]
        for delay in (0, 0.1, 0.2):
            if delay:
                sleep(delay)
            try:
                return operation(*args, **kwargs)
            except (TimeoutError, ConnectionError):
                continue
            except self._sdk_host_unavailable as exc:
                if (
                    isinstance(exc, WorkerClassHostFailure)
                    or type(exc).__name__ == "WorkerClassUnavailable"
                    or getattr(exc, "worker_class", None)
                ):
                    raise
                message = str(exc)
                if refusal_name is not None:
                    prefix = f"Worker class {refusal_name!r} "
                    if (
                        message.startswith(prefix)
                        and message[len(prefix) :] in _SDK_RESOLUTION_REFUSALS
                    ):
                        raise HostUnavailable(
                            "worker class host request unavailable"
                        ) from None
                if not message.startswith(_SDK_SERVICE_UNAVAILABLE):
                    raise WorkerClassHostFailure(
                        "The worker class host returned an invalid route."
                        if message == "Invalid worker class route response"
                        else "The worker class host returned an invalid response."
                    ) from None
        raise WorkerClassHostFailure("The worker class host service is unavailable.")

    def _order(self, config):
        candidates = list(config.candidates)
        for name in config.candidates:
            try:
                candidates.extend(self._sdk_call(self.sdk.worker_class_chain, name))
            except WorkerClassHostFailure:
                raise
            except (LookupError, ValueError, HostUnavailable):
                # Keep unknown candidates in the list so selection records the refusal.
                pass
        return list(dict.fromkeys(candidates))

    def _capacity(self, candidates):
        if not candidates:
            return {}
        return self._sdk_call(
            self.sdk.worker_class_capacity, candidates, consumer=self.consumer
        )

    def _auth(self, name, model):
        return self._sdk_call(
            self.sdk.worker_class_auth, [name], refusal_name=name,
            consumer=self.consumer, model=model,
        )

    def _harness_refusal(self, role, harness):
        if harness not in HarnessJudgeTransport.SUPPORTED_HARNESSES:
            return "unsupported model-role harness"
        required = self.roles[role].required_harness
        if required and harness != required:
            return f"requires the {required} harness"
        if self.candidate_refusal is not None:
            return self.candidate_refusal(role, harness)
        return None

    def preview(self, role):
        """Resolve a planning identity without checking capacity or minting auth."""
        config = self.roles[role]
        reasons = {}
        for name in self._order(config):
            try:
                facts = self._sdk_call(
                    self.sdk.resolve_worker_class, name, model=config.model
                )
            except WorkerClassHostFailure:
                raise
            except HostUnavailable:
                reasons[name] = "host cannot serve this class or model"
                continue
            except (LookupError, ValueError):
                reasons[name] = "class or model unavailable"
                continue
            harness = _field(facts, "harness")
            refusal = self._harness_refusal(role, harness)
            model = (
                config.model or _field(facts, "default_model") or _field(facts, "model")
            )
            if refusal or not model:
                reasons[name] = refusal or "no default model, supply an explicit model pin"
                continue
            return {"worker_class": name, "harness": harness, "model": model}
        raise WorkerClassStop(role, reasons, None)

    def _select(self, role, previous, trigger):
        config = self.roles[role]
        candidates = self._order(config)
        old_class = previous.get("worker_class")
        if old_class in candidates:
            candidates.remove(old_class)
            candidates.insert(0, old_class)
        pin = previous.get("model") or config.model
        capacity = self._capacity(candidates)
        reasons = {}
        resets = []
        for name in candidates:
            info = capacity.get(name)
            state = _field(info, "state", "unknown")
            resets.append(_field(info, "next_reset_at") or _field(info, "reset_at"))
            if name in self.refused[role]:
                reason, reset = self.refused[role][name]
                reasons[name] = reason
                resets.append(reset)
                continue
            try:
                facts = self._sdk_call(self.sdk.resolve_worker_class, name)
            except WorkerClassHostFailure:
                raise
            except (LookupError, ValueError, HostUnavailable):
                reasons[name] = "class unavailable or unknown"
                continue
            if refusal := self._harness_refusal(role, _field(facts, "harness")):
                reasons[name] = refusal
                continue
            model = pin
            if pin:
                try:
                    self._sdk_call(self.sdk.resolve_worker_class, name, model=pin)
                except WorkerClassHostFailure:
                    raise
                except (LookupError, ValueError, HostUnavailable):
                    if (
                        not config.model_change_reason
                        or not old_class
                        or name == old_class
                    ):
                        reasons[name] = f"does not allow pinned model {pin}"
                        continue
                    model = None
            if state != "ready":
                reasons[name] = state
                continue
            if (
                old_class
                and old_class != name
                and self.switches + self.other_switches() >= self.max_switches
            ):
                reasons[name] = "account switch limit reached"
                continue
            try:
                receipt = self._auth(name, model)
            except WorkerClassHostFailure:
                raise
            except Exception as exc:
                if type(exc).__name__ != "WorkerClassUnavailable":
                    raise HostUnavailable(
                        f"Worker class auth failed for the {role} role ({name}): "
                        f"{type(exc).__name__}"
                    ) from exc
                detail = getattr(exc, "reasons", {})
                reasons[name] = detail.get(name, "credentials unavailable")
                resets.append(getattr(exc, "earliest_reset_at", None))
                continue
            binding = {
                key: receipt.get(key)
                for key in ("worker_class", "harness", "model", "provider")
            }
            if (
                binding["worker_class"] != name
                or binding["harness"] != _field(facts, "harness")
                or not binding["model"]
                or (model and binding["model"] != model)
            ):
                reasons[name] = "host did not confirm the requested class and model"
                continue
            self._record_selection(role, previous, binding, trigger, reasons)
            self.bindings[role] = binding
            self.auth_failures[role] = 0
            return binding
        self.metadata.setdefault("worker_class_refusals", {}).setdefault(
            role, {}
        ).update(reasons)
        self.persist()
        raise WorkerClassStop(role, reasons, _earliest_reset(resets))

    def _record_selection(self, role, previous, binding, trigger, reasons):
        history = self.metadata.setdefault("worker_class_roles", {})
        history[role] = {
            **binding,
            "initial_model": previous.get("initial_model", binding["model"]),
        }
        if reasons:
            self.metadata.setdefault("worker_class_refusals", {}).setdefault(
                role, {}
            ).update(reasons)
        old_class = previous.get("worker_class")
        if old_class and old_class != binding["worker_class"]:
            self.metadata.setdefault("worker_class_switches", []).append(
                {
                    "time": datetime.now(UTC).isoformat(),
                    "role": role,
                    "from": old_class,
                    "to": binding["worker_class"],
                    "trigger": trigger,
                    "model_before": previous["model"],
                    "model_after": binding["model"],
                    **(
                        {"model_change_reason": self.roles[role].model_change_reason}
                        if previous["model"] != binding["model"]
                        else {}
                    ),
                }
            )
            self.switches += 1
        self.persist()

    def bind(self, role):
        with self.lock:
            if role in self.terminal:
                raise self.terminal[role]
            if role not in self.bindings:
                previous = self.metadata.get("worker_class_roles", {}).get(role, {})
                if (
                    self.roles[role].model not in (None, previous.get("initial_model"))
                    and previous
                ):
                    raise HostUnavailable(
                        f"The {role} model pin differs from the saved worker-class run"
                    )
                try:
                    self._select(role, previous, "resume")
                except WorkerClassStop as exc:
                    self.terminal[role] = exc
                    raise
            return self.bindings[role]

    def _swap(self, role, binding, trigger, reset=None):
        self.refused[role][binding["worker_class"]] = (trigger, reset)
        previous = self.metadata["worker_class_roles"][role]
        try:
            return self._select(role, previous, trigger)
        except WorkerClassStop as exc:
            self.terminal[role] = exc
            raise

    def clear_auth_failures(self, role, binding):
        with self.lock:
            if self.bindings.get(role) is binding:
                self.auth_failures[role] = 0

    def call(self, role, dispatch):
        while True:
            binding = self.bind(role)
            name = binding["worker_class"]
            info = self._capacity([name]).get(name)
            state = _field(info, "state")
            with self.lock:
                if self.bind(role) is not binding:
                    continue
                if state in {"at_floor", "exhausted"}:
                    binding = self._swap(
                        role,
                        binding,
                        state,
                        _field(info, "next_reset_at") or _field(info, "reset_at"),
                    )
            try:
                reply = dispatch(binding)
            except JudgeTransportError as exc:
                if isinstance(exc, HarnessUsageLimit):
                    trigger, reset = "usage_limit", exc.reset_at
                elif str(exc).partition(":")[0] == "harness_auth_failed":
                    trigger, reset = "auth_failures", None
                else:
                    self.clear_auth_failures(role, binding)
                    raise
                with self.lock:
                    if self.bind(role) is not binding:
                        continue
                    if trigger == "auth_failures":
                        self.auth_failures[role] += 1
                        if self.auth_failures[role] < self.auth_threshold:
                            continue
                    self._swap(role, binding, trigger, reset)
            else:
                self.clear_auth_failures(role, binding)
                return reply

    def transport(self, role, binding, factory, *, stop_on_limit=False):
        def credentials():
            try:
                receipt = self._auth(binding["worker_class"], binding["model"])
            except WorkerClassHostFailure:
                raise
            except Exception as exc:
                if stop_on_limit and type(exc).__name__ == "WorkerClassUnavailable":
                    name = binding["worker_class"]
                    reasons = getattr(exc, "reasons", {})
                    raise WorkerClassStop(
                        role,
                        {name: reasons.get(name, "credentials unavailable")},
                        getattr(exc, "earliest_reset_at", None),
                    ) from None
                raise JudgeTransportError(
                    f"harness_auth_failed: worker class credential unavailable "
                    f"({type(exc).__name__})"
                ) from exc
            if any(
                receipt.get(key) != binding[key]
                for key in ("worker_class", "harness", "model")
            ):
                raise JudgeTransportError(
                    "harness_auth_failed: worker class identity changed"
                )
            provider = receipt.get("provider")
            with self.lock:
                if self.bindings.get(role) is binding:
                    saved = self.metadata["worker_class_roles"][role]
                    if provider != saved["provider"]:
                        history = self.metadata.setdefault("worker_class_provider_history", [])
                        history.append(
                            {
                                "time": datetime.now(UTC).isoformat(),
                                "role": role,
                                "worker_class": binding["worker_class"],
                                "from": saved["provider"],
                                "to": provider,
                            }
                        )
                        saved["provider"] = provider
                        self.persist()
            return receipt

        model = factory(
            harness_id=binding["harness"],
            model_id=binding["model"],
            harness_auth="broker",
            worker_class_auth=credentials,
            **self.roles[role].transport_options,
        )
        model.worker_class = binding["worker_class"]
        if stop_on_limit:
            model.worker_class_stop = lambda exc: WorkerClassStop(
                role, {binding["worker_class"]: "usage_limit"}, exc.reset_at
            )
        return model


def model_change_caveats(metadata):
    return [
        f"Method change for the {swap['role']} role from {swap['model_before']} "
        f"to {swap['model_after']}. Operator reason: {swap['model_change_reason']}"
        for swap in metadata.get("worker_class_switches", ())
        if swap.get("model_change_reason")
    ]
