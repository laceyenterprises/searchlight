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
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from ..cost_model import model_cost
from ..insight.catalog import parse_profile, render, request_body
from ..judge_transport import (
    DEFAULT_JUDGE_MAX_TOTAL_TOKENS,
    DEFAULT_JUDGE_TIMEOUT_SECONDS,
    JudgeTransportError,
)
from ..kernel import KernelError, PlannedUnit, run_units, unit_id
from ..kernel.contract import (
    CONTRACT,
    TERMINAL,
    decode_json,
    read_file,
    validate,
    write_bundle,
)
from ..kernel.model import ROD_MAX_OUTPUT_TOKENS
from ..kernel.runner import code_ref
from ..kernel.submission import UnitSubmissionRejected
from ..live_harness import scrub_text
from ..topic.catalog import TopicError
from .deployment import PoolRoute, pool_route, unit_agent
from .drafts import ExpansionFailure, ExpansionNotSent, ExpansionReply
from .estimate import setup_range
from .report_cost import call_charge, harness_charge, unit_receipt_tokens
from .request import RodError, finite_amount
from .runtime import (
    ModelCallFailed,
    ModelTemporarilyUnavailable,
    UnitAttachmentUnavailable,
    collection_transient,
)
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


class AgreementJudgeUnavailable(TransportError):
    """Fresh agreement needs a different judge vendor that can serve the call."""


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


def list_price(result, prices, on_date=None, *, single_model_call=False):
    """The unit's list-price equivalent: the kernel's, else its committed usage."""
    cost = result.get("cost") or {}
    if finite_amount(cost.get("list_price_equivalent_usd")):
        return cost["list_price_equivalent_usd"]
    if result["status"] != "succeeded":
        reason = result.get("reason")
        capped = reason == "max_output_tokens_exhausted" and result["usage"]
        committed = (
            single_model_call
            and reason == "deadline_exceeded"
            and len(result["usage"]) == 1
        )
        if not (capped or committed):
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


@contextmanager
def _unit_scratch(root):
    failure = None
    try:
        with TemporaryDirectory(dir=root) as scratch:
            try:
                yield scratch
            except TransportError as exc:
                # Preserve the unit outcome if removing scratch also fails.
                failure = exc
    except OSError:
        if failure is None:
            raise
    if failure is not None:
        raise failure


def submit_unit(root, unit, files, output, drive, *, attachment_unavailable=None):
    """Submit or reattach to one unit and read its terminal output."""
    Path(root).mkdir(mode=0o700, parents=True, exist_ok=True)
    with _unit_scratch(root) as scratch:
        bundle, out = Path(scratch) / "bundle", Path(scratch) / "out"

        def prepare_bundle(_):
            if not bundle.exists():
                write_bundle(bundle, unit, files)

        try:
            ((_, result),) = drive(PlannedUnit(unit, bundle, out), prepare_bundle)
        except UnitSubmissionRejected as exc:
            message = " ".join(scrub_text(str(exc)).split())[:300]
            raise UnitRefused(
                f"The host refused the {unit['role']} unit for worker class "
                f"{unit['worker_classes'][0]} and model {unit['model']}: {message}"
            ) from None
        except KernelError:
            raise TransportError("kernel_unavailable") from None
        try:
            validate("result", result)
            value = None
            if result["status"] == "succeeded":
                if output not in result["outputs"]:
                    raise ValueError("missing unit output")
                value = decode_json(read_file(out, output))
        except FileNotFoundError:
            raise ModelCallFailed("model_call_failed") from None
        except OSError as exc:
            if attachment_unavailable is not None:
                raise attachment_unavailable() from exc
            raise ModelCallFailed("model_call_failed") from None
        except ValueError:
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
        self._previous_vendors = {
            call["unit"]: call.get("provider")
            for call in local.receipt.calls
            if "unit" in call
        }
        self._vendors = {
            worker.name: worker.vendor
            for workers in deployment.worker_classes.values()
            for worker in workers
        }

    def judge_assignment(self, pins):
        assignment = self.control.record().get("judge_vendors")
        if assignment is None:
            # The frozen plan records the original vendor for each role, even
            # for runs admitted before vendor assignments were saved.
            assignment = {role: pin.provider for role, pin in pins.items()}
            self.control._update(lambda record: record.update(judge_vendors=assignment))
        return assignment

    def previous_judge_pins(self):
        """Find route-keyed checkpoints written before task-keyed replay."""
        specs = self.control.record().get("accounting", {}).get("unit_specs", {})
        # The old specification saved its class name but not the vendor.
        vendors = {setup.provider for setup in self.deployment.setups.values()}
        return sorted(
            {
                (vendor, spec["model"], spec["worker_classes"][0])
                for spec in specs.values()
                if spec["stage"] == STAGES["judge"] and "judge_vendor" not in spec
                for vendor in vendors
            }
        )

    def route(self, role, *, judge="primary", vendor=None, pinned=None):
        # Read current provider availability and model defaults for fresh units.
        deployment = self.control.desk.deployment
        agreement = role == "judge" and judge == "agreement"
        try:
            route = pool_route(
                deployment,
                role,
                judge=judge,
                vendor=vendor,
                pinned=pinned,
            )
        except RodError:
            if agreement:
                raise AgreementJudgeUnavailable("kernel_unavailable") from None
            raise TransportError("kernel_unavailable") from None
        if route.worker_class.vendor in deployment.disabled_providers:
            if agreement:
                raise AgreementJudgeUnavailable("provider_disabled")
            raise TransportError("provider_disabled")
        return route

    def _submit(
        self,
        prepare,
        stage,
        role,
        files,
        budget,
        output,
        *,
        native_charge=None,
        native_files=None,
    ):
        accounting = self.control.record().get("accounting", {})
        pending = accounting.get("pending_units", {})
        specs = accounting.get("unit_specs", {})
        digest = hashlib.sha256(b"".join(files.values())).hexdigest()

        def call_digest(checkpoint):
            logical_call = json.dumps([checkpoint, stage, role, digest])
            return hashlib.sha256(logical_call.encode()).hexdigest()

        identity = call_digest(self.control.checkpoint)
        aliases = {
            call_digest(key): vendor
            for key, vendor in self.control.previous_checkpoints.items()
        }
        while True:
            now = self.control.unit_clock()
            self._sent[identity] += 1
            attempt = self._sent[identity]
            key = f"{identity}:{attempt}"
            unit = specs.get(key)
            legacy_vendor = None
            if unit is None:
                for alias, vendor in aliases.items():
                    old_key = f"{alias}:{attempt}"
                    if old_key in specs:
                        key, unit, legacy_vendor = old_key, specs[old_key], vendor
                        break
            if unit is None:
                route, upper = prepare()
                vendor = route.worker_class.vendor
                original_files = native_files(route.model) if native_files else files
                limits = budget.copy()
                if self.control.deadline is not None:
                    limits["deadline_seconds"] = min(
                        limits["deadline_seconds"],
                        math.ceil(self.control.deadline - now),
                    )
                unit = build_unit(
                    route,
                    stage,
                    role,
                    f"{self.job}:{key}",
                    original_files,
                    limits,
                    self._ref,
                )
            else:
                unit = unit.copy()
                saved_vendor = unit.pop("vendor", None)
                vendor = unit.pop("judge_vendor", None) or saved_vendor or legacy_vendor
                if vendor is None:
                    vendor = self._previous_vendors.get(unit["unit_id"])
                if vendor is None and native_charge is not None:
                    vendor = native_charge["provider"]
                if vendor is None and role != "judge":
                    vendor = self._vendors.get(unit["worker_classes"][0])
                original_files = (
                    native_files(unit["model"], check=False) if native_files else files
                )
                upper = pending.get(unit["unit_id"])
                if upper is None and unit["unit_id"] not in self._previous_vendors:
                    _, upper = prepare()
            uid = unit["unit_id"]
            recorded = uid in self._previous_vendors
            reattach = recorded or uid in pending

            def attachment_unavailable():
                return UnitAttachmentUnavailable(
                    "collection_temporarily_unavailable"
                    if native_files
                    else "model_temporarily_unavailable"
                )

            def send():
                collected = False

                def drive(item, prepare_bundle):
                    nonlocal collected

                    def prepare_submit(item):
                        if uid in pending:
                            if vendor is None:
                                raise attachment_unavailable()
                            if (
                                vendor
                                in self.control.desk.deployment.disabled_providers
                            ):
                                raise UnitAttachmentUnavailable("provider_disabled")
                            if native_files:
                                native_files(unit["model"])
                        prepare_bundle(item)

                    results = self.control.run_units(
                        APP,
                        [item],
                        stage=self.control.phase,
                        reattach=reattach,
                        allow_submit=not recorded,
                        before_submit=prepare_submit,
                    )
                    collected = True
                    return results

                try:
                    return submit_unit(
                        self.root,
                        unit,
                        original_files,
                        output,
                        drive,
                        attachment_unavailable=attachment_unavailable,
                    )
                except OSError as exc:
                    if reattach or collected:
                        raise attachment_unavailable() from exc
                    raise

            if not recorded:
                charge = native_charge or call_charge(role, vendor, model_call=True)
                got = self._metered(
                    upper,
                    {**charge, "model": unit["model"]},
                    send,
                    uid,
                    pending.get(uid),
                    key,
                    {**unit, ("judge_vendor" if role == "judge" else "vendor"): vendor},
                    native=native_files is not None,
                )
            else:
                got = send()
            self.control.unit_clock()
            if not recorded:
                return (*got, vendor)

            _, result, value = got
            # A cached transient outage is not a fresh attempt. Native cells
            # can report an outage inside a successful outer unit result.
            if result["status"] == "failed" and result.get("reason") in _TRANSIENT:
                continue
            if stage == "native-cell" and isinstance(value, dict):
                if collection_transient(value["record"]):
                    continue
            return (*got, vendor)

    def _record(self, unit, result, cost, *, usage_unknown=False, native_tokens=None):
        """Write the unit's Result.cost into the job's pool_cost once."""
        tokens = {} if usage_unknown else unit_tokens(result["usage"])
        if not usage_unknown and native_tokens is not None:
            # Kernel output includes reasoning for native harnesses. Its usage
            # still supplies the combined count used for list pricing above.
            if "output" in native_tokens and "reasoning" in native_tokens:
                tokens.update(
                    output=native_tokens["output"], reasoning=native_tokens["reasoning"]
                )
        entry = {
            "unit": unit["unit_id"],
            "role": unit["role"] if unit["stage"] != "native-cell" else "agent",
            "worker_class": result.get("worker_class") or unit["worker_classes"][0],
            "usd": cost,
            "tokens": tokens,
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

    def model(
        self,
        role,
        payload,
        *,
        max_output_tokens,
        judge="primary",
        vendor=None,
        on_reply=None,
    ):
        """Send one desk model call as a unit and return its JSON reply."""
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
        deadline = max(DEFAULT_JUDGE_TIMEOUT_SECONDS, max_output_tokens / 20)
        budget = {
            "max_calls": 1,
            "max_tokens": max(
                DEFAULT_JUDGE_MAX_TOTAL_TOKENS, estimate["input"] + max_output_tokens
            ),
            "deadline_seconds": math.ceil(deadline + 30),
        }

        def prepare():
            selected = self.route(role, judge=judge, vendor=vendor)
            upper = model_cost(selected.model, estimate, self.deployment.prices)[
                "amount_usd"
            ]
            return selected, upper

        for delay in (0, 0.5, 1):
            if delay:
                self.local._sleep(delay)
            unit, result, replies, vendor = self._submit(
                prepare, STAGES[role], role, {CALLS: data}, budget, REPLIES
            )
            status, reason = result["status"], result.get("reason")
            if status == "succeeded":
                value = replies[0] if isinstance(replies, list) and replies else None
                if not isinstance(value, dict):
                    raise JudgeTransportError("response_not_json", retryable_reply=True)
                if on_reply is not None:
                    models = {row["model"] for row in result["usage"]}
                    on_reply(
                        vendor, models.pop() if len(models) == 1 else unit["model"]
                    )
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

    def _metered(self, upper, charge, send, uid, reserved, key, spec, *, native):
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
            usage_unknown = False
            if native and isinstance(value, dict):
                usage, entry = harness_charge(
                    entry,
                    value["record"],
                    self.deployment.prices,
                    on_date=self._on_date(),
                )
                entry.pop("model_list_estimate_usd", None)
                entry.pop("model_price_note", None)
                usage_unknown = value.get("attempted") is not False and (
                    any(
                        type(usage.get(key)) is not int or usage[key] < 0
                        for key in ("input", "output")
                    )
                    or (
                        value["record"].get("status") not in {"ok", "partial"}
                        and not any(usage.values())
                    )
                )
            model_usd = cost = (
                None
                if usage_unknown
                else list_price(
                    result,
                    self.deployment.prices,
                    self._on_date(),
                    single_model_call=not native and unit["budget"]["max_calls"] == 1,
                )
            )
            fee = entry.get("collection_list_usd")
            if finite_amount(cost) and finite_amount(fee):
                host_price = (result.get("cost") or {}).get("list_price_equivalent_usd")
                if finite_amount(host_price):
                    # The host amount is the total for the unit.
                    model_usd = max(0.0, cost - fee)
                else:
                    cost = math.fsum((cost, fee))
            recorded = self._record(
                unit,
                result,
                cost,
                usage_unknown=usage_unknown,
                native_tokens=entry.get("tokens"),
            )
            tokens = recorded["tokens"]
            models = {row["model"] for row in result["usage"]}
            return (
                cost,
                unit_receipt_tokens(tokens),
                {
                    **entry,
                    **({"model": models.pop()} if len(models) == 1 else {}),
                    "tokens": tokens,
                    "model_list_usd": model_usd,
                    "unit": unit["unit_id"],
                    "worker_class": recorded["worker_class"],
                },
            )

        got = self.local._perform(
            upper,
            sent,
            meter,
            model_call=True,
            charge=charge,
            unit=(uid, reserved, key, spec),
        )
        if isinstance(got, UnitRefused):
            raise got
        return got

    def agent_cell(self, setup, question, values, charge, guard):
        """Run one native agent cell on the agent worker class of its vendor."""
        profile = setup.profile

        def bundle(model, *, check=True):
            raw = dict(profile.raw)
            if model != profile.params.get("model"):
                raw["params"] = {**raw.get("params", {}), "model": model}
            inputs = {
                "profile": raw,
                "question": question,
                "values": values,
                "auth_mode": AUTH_MODES[profile.harness],
                "legacy_content": False,
            }
            if check:
                try:
                    guard.check(inputs)
                    rendered = parse_profile(raw, CELL)
                    guard.check(request_body(rendered, question, values))
                    guard.check(render(rendered.headers, values))
                except TopicError:
                    raise TransportError("never_send_blocked") from None
            data = json.dumps(
                inputs, ensure_ascii=False, allow_nan=False, sort_keys=True
            ).encode()
            return {CELL: data}

        def prepare():
            if not unit_agent(setup):
                raise TransportError("kernel_unavailable")
            route = self.route(
                "agent", vendor=setup.provider, pinned=profile.params.get("model")
            )
            _, upper = setup_range(
                setup,
                self.deployment.prices,
                self.deployment.overlay.cost_priors,
                model=route.model,
            )
            return route, upper

        budget = {
            "max_calls": 1,
            "max_tokens": 100_000_000,
            "deadline_seconds": math.ceil(profile.timeout_seconds + 30),
        }
        _, result, value, _ = self._submit(
            prepare,
            "native-cell",
            profile.harness,
            bundle(profile.params.get("model"), check=False),
            budget,
            CELL_REPLY,
            native_charge=charge,
            native_files=bundle,
        )
        if result["status"] == "succeeded" and isinstance(value, dict):
            return value["record"]
        if result["status"] == "cancelled":
            self.control.check()
        reason = result.get("reason")
        status = "transport_error" if reason in _TRANSIENT else "error"
        return {"status": status, "error_class": f"unit_{reason or 'failed'}"}


def unit_expansion(kernel, root, route, job, *, stopping, track_unit):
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
        cutoff = time.monotonic() + budget["deadline_seconds"]

        def clock():
            now = time.monotonic()
            if stopping.is_set():
                raise TransportError("run_interrupted")
            if now >= cutoff:
                raise TransportError("deadline_exceeded")
            return now

        def pause(seconds):
            stopping.wait(min(seconds, max(0, cutoff - clock())))

        unit = None
        try:
            clock()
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
            track_unit(unit["unit_id"])
            _, result, replies = submit_unit(
                root,
                unit,
                payload,
                REPLIES,
                lambda item, prepare_bundle: list(
                    run_units(
                        kernel,
                        APP,
                        [item],
                        clock=clock,
                        sleep=pause,
                        before_submit=prepare_bundle,
                    )
                ),
            )
        except UnitRefused as exc:
            track_unit(None)
            raise ExpansionNotSent(exc.detail) from None
        except TransportError as exc:
            if unit is None:
                raise ExpansionNotSent(str(exc)) from None
            if exc.reason in {"deadline_exceeded", "run_interrupted"}:
                try:
                    cancelled = kernel.cancel(APP, unit["unit_id"])
                except KernelError as cancel_error:
                    if cancel_error.code == "unknown_unit":
                        track_unit(None)
                        raise ExpansionNotSent(str(exc)) from None
                else:
                    if cancelled["status"] in TERMINAL:
                        track_unit(None)
            raise ExpansionFailure(str(exc)) from None
        track_unit(None)
        usage = unit_receipt_tokens(unit_tokens(result["usage"]))
        try:
            clock()
        except TransportError as exc:
            return ExpansionReply(None, usage or None, exc.reason)
        if result["status"] != "succeeded":
            return ExpansionReply(
                None,
                usage or None,
                f"The expansion unit {result['status']} ({result.get('reason')}).",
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
