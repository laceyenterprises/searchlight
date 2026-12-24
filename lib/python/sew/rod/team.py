"""Team mode: send the desk's model roles to the host kernel as work units.

Every model call the Local pipeline makes keeps its payload. In team mode the
call becomes one work unit on one worker class from `rod.worker_classes`.
HTTP collection arms stay on Local routes.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from ..cost_model import model_cost
from ..judge_transport import (
    DEFAULT_JUDGE_MAX_TOTAL_TOKENS,
    DEFAULT_JUDGE_TIMEOUT_SECONDS,
    JudgeTransportError,
)
from ..kernel import KernelError, PlannedUnit, run_units, unit_id
from ..kernel.contract import CONTRACT, decode_json, read_file, validate, write_bundle
from ..kernel.model import ROD_MAX_OUTPUT_TOKENS
from ..kernel.runner import code_ref
from ..live_harness import scrub_text
from .deployment import PoolRoute, pool_route
from .drafts import ExpansionFailure, ExpansionNotSent, ExpansionReply
from .report_cost import call_charge, harness_charge
from .request import finite_amount
from .runtime import ModelCallFailed, ModelTemporarilyUnavailable, collection_transient
from .transport import TransportError

APP = "searchlight"
CALLS = "calls.json"
REPLIES = "replies.json"
CELL = "collection.json"
CELL_REPLY = "collection-result.json"
# The `rod-` prefix makes the runner return a non-JSON reply as an empty value
# (sew.kernel.model), so the desk retries it as it does on Local.
STAGES = {
    "query_writer": "rod-query-writer",
    "writer": "rod-writer",
    "extraction": "rod-extract",
    "verification": "rod-verify",
    "brief": "rod-brief",
    "judge": "rod-judge",
}
# The unit runner checks the native-cell role against the profile's harness.
AUTH_MODES = {"claude-code": "broker", "codex": "broker", "grok": "account"}
_TRANSIENT = {"provider_unavailable", "deadline_exceeded"}
_OUTPUT_LIMIT = {"max_output_tokens_exhausted", "max_tokens_exhausted"}


class UnitRefused(TransportError):
    """The host refused a unit at submission, before any provider call."""

    def __init__(self, detail):
        super().__init__("unit_refused")
        self.detail = detail


class UnitOutputLimit(JudgeTransportError):
    def __init__(self):
        super().__init__("model_output_limit", retryable_reply=True)


def unit_tokens(usage):
    """Token counts by disjoint kind. Kinds a unit does not report are omitted."""
    if not usage:
        return {}
    reads = sum(row["tokens_cached"] for row in usage)
    writes = [row["tokens_cache_write"] for row in usage]
    tokens = {
        "input": sum(row["tokens_in"] for row in usage)
        - reads
        - sum(count or 0 for count in writes),
        "output": sum(row["tokens_out"] for row in usage),
        "cache_read": reads,
    }
    if any(count is not None for count in writes):
        tokens["cache_write"] = sum(count or 0 for count in writes)
    return tokens


def _metered(tokens):
    """Receipt token kinds for the run total."""
    counts = {key: tokens[key] for key in ("input", "output") if key in tokens}
    if "cache_read" in tokens:
        counts["cached_input"] = tokens["cache_read"]
    if "cache_write" in tokens:
        counts["cache_write"] = tokens["cache_write"]
    return counts


def list_price(result, prices, on_date=None):
    """The unit's list-price equivalent: the kernel's, else its committed usage."""
    cost = result.get("cost") or {}
    if finite_amount(cost.get("list_price_equivalent_usd")):
        return cost["list_price_equivalent_usd"]
    if result["status"] != "succeeded":
        return None
    amounts = []
    for row in result["usage"]:
        usage = {
            "input": row["tokens_in"] - row["tokens_cached"],
            "cached_input": row["tokens_cached"],
            "output": row["tokens_out"],
            "accounting_source": "measured",
        }
        if row["tokens_cache_write"] is not None:
            usage["cache_write"] = row["tokens_cache_write"]
        amounts.append(
            model_cost(row["model"], usage, prices, on_date=on_date)["amount_usd"]
        )
    return math.fsum(amounts) if all(map(finite_amount, amounts)) else None


def build_unit(route, stage, role, job, files, budget, ref):
    if ref is None:
        raise TransportError("kernel_unavailable")
    unit = {
        "contract": CONTRACT,
        "app": APP,
        "job": job,
        "role": role,
        "stage": stage,
        "worker_classes": [route.worker_class.name],
        "model": route.model,
        "allow_model_change": False,
        "model_change_reason": None,
        "code_ref": ref,
        "command": "insight-unit",
        "bundle": {
            "files": [
                {"path": name, "sha256": hashlib.sha256(data).hexdigest()}
                for name, data in files.items()
            ]
        },
        "budget": budget,
    }
    unit["unit_id"] = unit_id(unit)
    return unit


def submit_unit(root, unit, files, output, drive):
    """Submit or reattach to one unit and read its terminal output."""
    Path(root).mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root) as scratch:
        bundle, out = Path(scratch) / "bundle", Path(scratch) / "out"
        write_bundle(bundle, unit, files)
        admitted = []
        try:
            ((_, result),) = drive(
                PlannedUnit(unit, bundle, out),
                lambda item, state: admitted.append(state["status"]),
            )
        except KernelError as exc:
            if exc.code == "invalid_request" and not admitted:
                message = " ".join(scrub_text(str(exc)).split())[:300]
                raise UnitRefused(
                    f"The host refused the {unit['role']} unit for worker class "
                    f"{unit['worker_classes'][0]} and model {unit['model']}: {message}"
                ) from None
            raise TransportError("kernel_unavailable") from None
        try:
            validate("result", result)
            value = None
            if result["status"] == "succeeded":
                if output not in result["outputs"]:
                    raise ValueError("missing unit output")
                value = decode_json(read_file(out, output))
        except (OSError, ValueError):
            raise ModelCallFailed("model_call_failed") from None
    return unit, result, value


class TeamUnits:
    """Run one pipeline's model roles and agent cells as host work units."""

    def __init__(self, control, local, deployment):
        self.control = control
        self.local = local
        self.deployment = deployment
        self.root = control.run_dir / "units"
        self.job = f"rod:{control.id}"
        self._sent = Counter()
        self._ref = code_ref()
        self._previous_units = {call.get("unit") for call in local.receipt.calls}

    def route(self, role, *, judge="primary", vendor=None, pinned=None):
        # Read the admin default each time a unit is built.
        return pool_route(
            self.deployment,
            role,
            judge=judge,
            vendor=vendor,
            pinned=pinned,
            defaults=self.control.desk.model_defaults(),
        )

    def _job(self, stage, route, files):
        # A retry of the same call is a new unit. After a restart the same
        # sequence reattaches to the units the host already holds.
        digest = hashlib.sha256(b"".join(files.values())).hexdigest()
        key = (stage, route.worker_class.name, route.model, digest)
        self._sent[key] += 1
        return f"{self.job}:{self._sent[key]}"

    def _submit(
        self, route, stage, role, files, budget, output, upper, charge, *, native=False
    ):
        pending = self.control.record().get("accounting", {}).get("pending_units", {})
        while True:
            now = self.control.unit_clock()
            if self.control.deadline is not None:
                budget = {
                    **budget,
                    "deadline_seconds": min(
                        budget["deadline_seconds"],
                        math.ceil(self.control.deadline - now),
                    ),
                }
            job = self._job(stage, route, files)
            unit = build_unit(route, stage, role, job, files, budget, self._ref)
            uid = unit["unit_id"]

            def send():
                return submit_unit(
                    self.root,
                    unit,
                    files,
                    output,
                    lambda item, on_state: self.control.run_units(
                        APP,
                        [item],
                        stage=self.control.phase,
                        on_state=on_state,
                        reattach=uid in self._previous_units,
                    ),
                )

            if uid not in self._previous_units:
                return self._metered(
                    upper, charge, route, send, uid, pending.get(uid), native=native
                )

            got = send()
            _, result, value = got
            # A cached transient outage is not a fresh attempt. Native cells
            # can report an outage inside a successful outer unit result.
            if result["status"] == "failed" and result.get("reason") in _TRANSIENT:
                continue
            if stage == "native-cell" and isinstance(value, dict):
                if collection_transient(value["record"]):
                    continue
            return got

    def _record(self, unit, route, result):
        """Write the unit's Result.cost into the job's pool_cost once."""
        cost = list_price(result, self.deployment.prices, self._on_date())
        entry = {
            "unit": unit["unit_id"],
            "role": unit["role"] if unit["stage"] != "native-cell" else "agent",
            "worker_class": result.get("worker_class") or route.worker_class.name,
            "usd": cost,
            "tokens": unit_tokens(result["usage"]),
        }

        def apply(record):
            rows = [
                row
                for row in record.setdefault("pool_cost", [])
                if row["unit"] != entry["unit"]
            ]
            record["pool_cost"] = [*rows, entry]

        self.control._update(apply)
        return entry

    def model(self, role, payload, *, max_output_tokens, judge="primary", route=None):
        """Send one desk model call as a unit and return its JSON reply."""
        route = route or self.route(role, judge=judge)
        data = json.dumps(
            [{**payload, ROD_MAX_OUTPUT_TOKENS: max_output_tokens}],
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
        ).encode()
        estimate = {
            "input": len(json.dumps(payload, ensure_ascii=False).encode()) + 256,
            "output": max_output_tokens,
            "accounting_source": "estimate",
        }
        upper = model_cost(route.model, estimate, self.deployment.prices)["amount_usd"]
        deadline = max(DEFAULT_JUDGE_TIMEOUT_SECONDS, max_output_tokens / 20)
        budget = {
            "max_calls": 1,
            "max_tokens": max(
                DEFAULT_JUDGE_MAX_TOTAL_TOKENS, estimate["input"] + max_output_tokens
            ),
            "deadline_seconds": math.ceil(deadline + 30),
        }
        charge = call_charge(
            role, route.worker_class.vendor, model=route.model, model_call=True
        )
        stage = STAGES[role]
        for delay in (0, 0.5, 1):
            if delay:
                self.local._sleep(delay)
            _, result, replies = self._submit(
                route, stage, role, {CALLS: data}, budget, REPLIES, upper, charge
            )
            status, reason = result["status"], result.get("reason")
            if status == "succeeded":
                value = replies[0] if isinstance(replies, list) and replies else None
                if not isinstance(value, dict):
                    raise JudgeTransportError("response_not_json", retryable_reply=True)
                return value
            if status == "cancelled":
                self.control.check()
                raise ModelCallFailed("model_call_failed")
            if reason in _OUTPUT_LIMIT:
                raise UnitOutputLimit()
            if reason not in _TRANSIENT:
                raise ModelCallFailed("model_call_failed")
        raise ModelTemporarilyUnavailable()

    def _on_date(self):
        return self.local.plan.get("run_date") if self.local.plan else None

    def _metered(self, upper, charge, route, send, uid, reserved, *, native):
        """Reserve, meter and record one unit through the run's call budget."""

        def sent():
            try:
                return send()
            except UnitRefused as exc:
                return exc

        def meter(got):
            if isinstance(got, UnitRefused):
                # The host refused the unit before any provider call.
                return 0.0, {}, {**charge, "model_list_usd": 0.0}
            unit, result, value = got
            entry = charge.copy()
            if native and isinstance(value, dict):
                _, entry = harness_charge(
                    entry,
                    value["record"],
                    self.deployment.prices,
                    on_date=self._on_date(),
                )
                entry.pop("model_list_estimate_usd", None)
                entry.pop("model_price_note", None)
            recorded = self._record(unit, route, result)
            tokens, cost = recorded["tokens"], recorded["usd"]
            models = {row["model"] for row in result["usage"]}
            return (
                cost,
                _metered(tokens),
                {
                    **entry,
                    **({"model": models.pop()} if len(models) == 1 else {}),
                    "tokens": tokens,
                    "model_list_usd": cost,
                    "unit": unit["unit_id"],
                    "worker_class": recorded["worker_class"],
                },
            )

        got = self.local._perform(
            upper, sent, meter, model_call=True, charge=charge, unit=(uid, reserved)
        )
        if isinstance(got, UnitRefused):
            raise got
        return got

    def agent_cell(self, route, profile, question, values, upper, charge):
        """Run one native agent cell on the agent worker class of its vendor."""
        raw = dict(profile.raw)
        if route.model != profile.params.get("model"):
            # An admin default for the agent class replaces the profile's pin.
            raw["params"] = {**raw.get("params", {}), "model": route.model}
        inputs = {
            "profile": raw,
            "question": question,
            "values": values,
            "auth_mode": AUTH_MODES[profile.harness],
            "legacy_content": False,
        }
        # Unit identity must survive the store sorting the saved plan keys.
        data = json.dumps(
            inputs, ensure_ascii=False, allow_nan=False, sort_keys=True
        ).encode()
        budget = {
            "max_calls": 1,
            "max_tokens": 100_000_000,
            "deadline_seconds": math.ceil(profile.timeout_seconds + 30),
        }
        _, result, value = self._submit(
            route,
            "native-cell",
            profile.harness,
            {CELL: data},
            budget,
            CELL_REPLY,
            upper,
            charge,
            native=True,
        )
        if result["status"] == "succeeded" and isinstance(value, dict):
            return value["record"]
        if result["status"] == "cancelled":
            self.control.check()
        reason = result.get("reason")
        status = "transport_error" if reason in _TRANSIENT else "error"
        return {"status": status, "error_class": f"unit_{reason or 'failed'}"}


def unit_expansion(kernel, root, route, job, *, sleep=time.sleep):
    """An expansion adapter that runs the one capped call as a query_writer unit."""

    def call(expansion):
        data = json.dumps(
            [{**expansion.payload, ROD_MAX_OUTPUT_TOKENS: expansion.max_output_tokens}],
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
        budget = {
            "max_calls": 1,
            "max_tokens": DEFAULT_JUDGE_MAX_TOTAL_TOKENS,
            "deadline_seconds": math.ceil(DEFAULT_JUDGE_TIMEOUT_SECONDS + 30),
        }
        try:
            payload = {CALLS: data}
            unit = build_unit(
                route,
                STAGES["query_writer"],
                "query_writer",
                job,
                payload,
                budget,
                code_ref(),
            )
            _, result, replies = submit_unit(
                root,
                unit,
                payload,
                REPLIES,
                lambda item, on_state: list(
                    run_units(kernel, APP, [item], sleep=sleep, on_state=on_state)
                ),
            )
        except UnitRefused as exc:
            raise ExpansionNotSent(exc.detail) from None
        except TransportError as exc:
            raise ExpansionFailure(str(exc)) from None
        tokens = unit_tokens(result["usage"])
        usage = {key: tokens[key] for key in ("output",) if key in tokens}
        if tokens:
            usage["input"] = tokens["input"] + tokens.get("cache_write", 0)
            usage["cached_input"] = tokens["cache_read"]
            if "cache_write" in tokens:
                usage["cache_write"] = tokens["cache_write"]
        if result["status"] != "succeeded":
            raise ExpansionFailure(
                f"The expansion unit {result['status']} ({result.get('reason')})."
            )
        value = replies[0] if isinstance(replies, list) and replies else None
        if not isinstance(value, dict):
            return ExpansionReply(None, usage or None, "Unusable expansion reply.")
        return ExpansionReply(value, usage or None)

    return call


__all__ = [
    "PoolRoute",
    "TeamUnits",
    "UnitRefused",
    "list_price",
    "unit_expansion",
    "unit_tokens",
]
