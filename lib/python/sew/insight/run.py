"""Execute an insight run: every selected question on every arm, under a spend ledger.

A cell is one question on one arm. It sends the profile's exact body (polling
async research runs to completion, stopping one at its frozen timeout, and
running fetch post-steps), records the request, the raw response, cost and
latency, and writes one file. A rerun skips cells already ``ok`` or
deterministically ``failed``. Credentials come only from ``CredentialResolver``;
a resolved key fills the profile's header slot and is scrubbed from every file.

The shared query-writer stores one set of inputs per question before any arm
runs. Opt-in search variants can fan out over its facets or plan a second round.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sys
import threading
import time
import urllib.error
from collections import Counter, deque
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from fcntl import LOCK_EX, LOCK_NB, flock
from functools import cached_property, partial
from http.client import IncompleteRead
from pathlib import Path
from statistics import median
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import unquote_plus, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from yaml import YAMLError

from .. import broker_auth
from ..async_poll import is_valid_async_run_handle
from ..backoff import (
    HTTP_RETRY_BASE_SECONDS,
    HTTP_RETRY_MAX_SECONDS,
    POLL_RETRY_CODES,
    RETRY_CODES,
    bounded_exponential_delay,
)
from ..bakeoff_report import _priceable_usage
from ..catalog import module_root
from ..cost_model import PriceTable, PriceTableError, load_price_table, model_cost, pricing_date
from ..governed_credentials import LeaseNotSent, LeaseRequestRefused, LeasedTransport
from ..harnesses import grok as grok_harness
from ..harnesses.claude_code import SPEC as CLAUDE_CODE_SPEC
from ..harnesses.codex import SPEC as CODEX_SPEC
from ..providers import (
    CredentialResolver,
    CredentialUnavailable,
    HttpResponse,
    HttpTransport,
    UrllibTransport,
    classify_http_status,
    http_error_body,
    is_connection_setup_error,
    is_timeout_error,
    make_provider,
)
from ..state import default_state_root
from ..worker_classes import WorkerClassStop
from .catalog import (
    DEFAULT_BENCH,
    VENDOR_TERMS_STATUS,
    _KEY_SLOT,
    _STOPWORDS,
    InsightError,
    InsightSet,
    Profile,
    Shared,
)
from .catalog import (
    check_sponsor,
    digest,
    load_profiles,
    load_set,
    load_set_file,
    load_shared,
    parse_profile,
    parse_shared,
    placeholders,
    render,
    request_body,
    slots,
)
from .queries import (
    FACET_WRITERS,
    GAP_CALL_ESTIMATE_USD,
    WRITER_VERSION,
    WRITER_VERSIONS,
    GapModel,
    Model as Model,
    WriterReplyError,
    retrieve_rounds,
    variant_estimate,
    write_queries as write_queries,
)
from .cost import (
    COUNTED_QUERIES,
    FREE_ALLOWANCE,
    billing_request,
    number,
    price_usage,
    usage_evidence,
)

from .receipts import (
    PENDING_KEY,
    UNRESERVED,
    discard_staged,
    finalize_staged,
    load_response,
    read_cell,
    save_cell,
    sidecar_name,
    stub_for,
)
from .http_receipts import (
    VERSION as HTTP_RECEIPT_VERSION,
    collect_warnings,
    field as _field,
    run_status as _run_status,
    vendor_stop as _vendor_stop,
)

LEGACY_RUN_VERSION = "insight-run-v2"
RUN_VERSION = "insight-run-v6"
NOVEMBER_REPORT = Path("reports/2026-11-11-software-factory-insight-bakeoff/data")
ITEM_CHARS = DEFAULT_BENCH["item_chars"]
PAGE_CHARS = DEFAULT_BENCH["page_chars"]
RAW_CHARS = 1_000_000
COMPLETE = frozenset({"ok", "failed", "empty", "refused"})
DEFAULT_LOCK_WAIT_SECONDS = 1800
_SURROGATES = re.compile(r"[\ud800-\udfff]")


class RequestBlocked(Exception):
    """A transport policy refused to send a request."""


def now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _sanitize_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Preserve each value when a cleaned key collides with another key."""
    cleaned = [(key, _SURROGATES.sub("\ufffd", key), value) for key, value in pairs]
    reserved = {replacement for _, replacement, _ in cleaned}
    result = {key: value for key, replacement, value in cleaned if key == replacement}
    next_suffix: dict[str, int] = {}

    for key, replacement, value in cleaned:
        if key == replacement:
            continue
        if replacement not in result:
            result[replacement] = value
            continue

        suffix = next_suffix.get(replacement, 2)
        candidate = f"{replacement} ({suffix})"
        while candidate in reserved:
            suffix += 1
            candidate = f"{replacement} ({suffix})"
        reserved.add(candidate)
        next_suffix[replacement] = suffix + 1
        result[candidate] = value

    return result


def json_text(data: Any, *, indent: int | None = None) -> str:
    """Serialize sorted JSON that can be encoded as UTF-8 without losing keys."""
    text = json.dumps(
        data, indent=indent, sort_keys=True, ensure_ascii=False, default=str
    )
    if not _SURROGATES.search(text):
        return text
    cleaned = json.loads(text, object_pairs_hook=_sanitize_json_keys)
    text = json.dumps(cleaned, indent=indent, sort_keys=True, ensure_ascii=False)
    return _SURROGATES.sub("\ufffd", text)


def write_json(
    path: Path, data: Any, *, private: bool = False, durable: bool = False
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{uuid4().hex}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600 if private else 0o666)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json_text(data, indent=1))
            if durable:
                stream.flush()
                os.fsync(stream.fileno())
        tmp.replace(path)
        if durable:
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        tmp.unlink(missing_ok=True)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def failed_writer_usage_rows(receipt):
    """Read both legacy flat receipts and unit-attributed failure receipts."""
    if not isinstance(receipt, dict):
        return receipt
    if not receipt:
        return []
    return [
        *receipt["usage"],
        *(row for unit in receipt["units"] for row in unit["usage"]),
    ]


def runs_root(state_root: Path | None = None) -> Path:
    return (state_root or default_state_root()) / "insight" / "runs"


def default_run_id(set_id: str, today: date) -> str:
    return f"{set_id}-{today:%Y%m%d}"


def resolve_run(
    run: str, state_root: Path | None = None, *, allow_initializing: bool = False
) -> Path:
    direct = Path(run)
    if (direct / "manifest.json").is_file():
        return direct
    named = runs_root(state_root) / run
    if (named / "manifest.json").is_file():
        return named
    if allow_initializing:
        candidates = (
            (named, direct) if run == direct.name and run != ".." else (direct, named)
        )
        for path in candidates:
            if path.is_dir():
                return path
    raise InsightError(f"no insight run {run!r} (looked for {named}/manifest.json)")


def cell_path(run_dir: Path, qid: str, arm_id: str) -> Path:
    return run_dir / "cells" / qid / f"{arm_id}.json"


def read_cells(run_dir: Path, manifest: Mapping[str, Any]):
    """Read cell receipts and refuse mixed method versions in a new run."""
    for path in sorted((run_dir / "cells").glob("*/*.json")):
        record = read_cell(path)
        if (
            manifest.get("version") == RUN_VERSION
            and record.get("version") != RUN_VERSION
        ):
            raise InsightError(
                f"receipt method differs for {path.parent.name}/{path.stem}; "
                "use the receipts from this run"
            )
        yield path, record


class ModelCallLimit(RuntimeError):
    """The run has used its model-call allowance."""


class QueryModel:
    """Share and persist one model-call allowance for writing and gap checks."""

    def __init__(self, run_dir, writer, model_id, limit, *, private=False):
        self.path = run_dir / "model-calls.json"
        saved = read_json(self.path) if self.path.is_file() else {}
        self.calls = saved.get("calls", 0)
        self.unit_calls = saved.get("collection_units", {})
        self.active_writer = saved.get("active_collection_writer")
        self.claude_calls_by_provider = Counter(
            saved.get("claude_calls_by_provider", {})
        )
        self.writer, self.model_id, self.limit, self.private = (
            writer,
            model_id,
            limit,
            private,
        )
        self.model = None
        self.lock = threading.Lock()

    def _save(self, calls):
        counters = {"calls": calls}
        if self.claude_calls_by_provider:
            counters["claude_calls_by_provider"] = dict(self.claude_calls_by_provider)
        if self.unit_calls:
            counters["collection_units"] = self.unit_calls
        if self.active_writer is not None:
            counters["active_collection_writer"] = self.active_writer
        write_json(self.path, counters, private=self.private, durable=True)

    def set_active_writer(self, active):
        if self.active_writer != active:
            self.active_writer = active
            self._save(self.calls)

    def record_unit_calls(self, uid, result):
        previous = self.unit_calls.get(uid, {"completed": 0, "unconfirmed": []})
        completed = max(previous["completed"], len(result["usage"]))
        unconfirmed = previous["unconfirmed"]
        if (
            result["status"] in {"failed", "cancelled"}
            and result.get("reason") != "max_calls_exhausted"
            and completed < 2
            and result["attempt"] not in unconfirmed
        ):
            # A terminal attempt may have billed one call without a reply.
            unconfirmed = [*unconfirmed, result["attempt"]]
        delta = (
            completed
            - previous["completed"]
            + len(unconfirmed)
            - len(previous["unconfirmed"])
        )
        if delta:
            self.unit_calls[uid] = {"completed": completed, "unconfirmed": unconfirmed}
            self._save(self.calls + delta)
            self.calls += delta

    def _count_call(self):
        if self.calls >= self.limit:
            raise ModelCallLimit
        self._save(self.calls + 1)
        self.calls += 1

    def _call(self, payload, *, record_attempt=None):
        from ..judge_transport import HarnessJudgeTransport

        if self.calls >= self.limit:
            raise ModelCallLimit
        if self.writer is None:
            raise InsightError("a query model is required")
        if self.model is None:
            self.model = self.writer()
        self._count_call()
        try:
            if isinstance(self.model, HarnessJudgeTransport):
                return self.model(
                    payload,
                    before_retry=self._count_call,
                    record_attempt=record_attempt,
                )
            return self.model(payload)
        finally:
            if calls := getattr(self.model, "claude_calls_by_provider", None):
                self.claude_calls_by_provider.update(calls)
                self._save(self.calls)

    def __call__(self, payload):
        with self.lock:
            return self._call(payload)

    def planner(self, calls):
        """Return a query writer that collects usage for its saved query receipt."""
        from ..judge_transport import HarnessJudgeTransport
        from .cost import harness_usage_call

        def record(launched):
            served = getattr(self.model, "reported_models", ())
            model = served[0] if len(served) == 1 else self.model_id
            if launched:
                calls.append(
                    harness_usage_call(getattr(self.model, "usage", None) or {}, model)
                )
                calls.extend([None] * (launched - 1))

        def write(payload):
            with self.lock:
                before, measured = self.calls, len(calls)
                try:
                    return self._call(payload, record_attempt=record)
                finally:
                    if self.calls > before:
                        if isinstance(self.model, HarnessJudgeTransport):
                            unmeasured = self.model.launched_attempts - (len(calls) - measured)
                            calls.extend([None] * unmeasured)
                        else:
                            record(1)

        return write

    @cached_property
    def price_table(self):
        try:
            return load_price_table()
        except (OSError, UnicodeError, PriceTableError, YAMLError):
            return None

    def gap(self, payload):
        with self.lock:
            call = {"model": self.model_id, "model_calls": 0}
            before = self.calls
            try:
                reply = self._call(payload)
                call["status"] = "ok"
            except ModelCallLimit:
                return None, {**call, "status": "skipped_model_cap"}
            except WorkerClassStop as exc:
                reply = None
                call.update(status="worker_class_stopped", reset_at=exc.reset_at)
            except Exception as exc:
                # A failed gap check still leaves round-one evidence.
                reply = None
                call.update(status="model_error", error_class=type(exc).__name__)
            call["model_calls"] = self.calls - before
            if call["model_calls"]:
                usage = getattr(self.model, "usage", None)
                call["usage"] = usage
                if getattr(self.model, "auth_source", None) in {"account", "broker"}:
                    call["cost"] = {"usd": 0.0, "basis": "subscription"}
                    return reply, call
                try:
                    priced_usage, reason = _priceable_usage(usage or {})
                    call["cost"] = {"usd": None, "basis": "unknown", "reason": reason}
                    if priced_usage is not None and self.price_table is None:
                        call["cost"]["reason"] = "price_table_unavailable"
                    elif priced_usage is not None:
                        price = model_cost(
                            self.model_id, priced_usage, self.price_table
                        )
                        call["cost"] = {
                            "usd": price["amount_usd"],
                            "basis": price["basis"],
                            "reason": price["reason"],
                        }
                except Exception:  # Pricing must preserve already-paid search evidence.
                    call["cost"] = {
                        "usd": None,
                        "basis": "unknown",
                        "reason": "pricing_error",
                    }
            return reply, call


def _interrupted_subscription(record: Mapping[str, Any]) -> bool:
    return (
        record.get("error_class")
        in {"interrupted_submission", "interrupted_before_submission"}
        and _field(record, "cost.basis") == "subscription"
        and _field(record, "cost.usd") == 0
    )


def count_archived_cells(run_dir: Path) -> int:
    return sum(1 for _ in (run_dir / "cell-history").glob("*/*/*.json"))


def _completed(path: Path, statuses: frozenset[str]) -> bool:
    record = read_json(path) if path.is_file() else {}
    if _interrupted_subscription(record):
        return False
    rounds = record.get("search_rounds") or []
    # A variant resume would replay the entire round, including paid POSTs.
    if any(
        call.get("billed_calls") and _field(call, "request.method") == "POST"
        for round_ in rounds
        for call in round_
    ):
        return True
    if rounds and record.get("status") == "ok" and "ok" in statuses:
        # Older variant cells used the first successful facet's status.
        return all(call["status"] == "ok" for call in rounds[0])
    return (
        record.get("status") in statuses
        or bool(record.get("uncertain_submission"))
        or bool(record.get("submission_accepted"))
        or (
            _field(record, "request.method") == "POST"
            and record.get("error_class")
            in {
                "poll_timeout",
                "timeout",
                "transport_error",
                "http_408",
                "http_504",
            }
        )
    )


# --------------------------------------------------------------------------
# Spend ledger
# --------------------------------------------------------------------------


class Ledger:
    """Hard caps: a cell runs only if its estimate fits under both the arm and run cap.

    Spend persists in the run directory, so caps hold across resumes. A cell's
    estimate is reserved before the call and replaced by its recorded cost after.
    """

    def __init__(
        self,
        path: Path,
        *,
        max_usd: float,
        arm_caps: Mapping[str, float],
        persist_reservations: bool = False,
        private: bool = False,
    ) -> None:
        self.path, self.max_usd, self.arm_caps = path, float(max_usd), dict(arm_caps)
        self.persist_reservations = persist_reservations
        self.private = private
        self._lock = threading.Lock()
        data = read_json(path) if path.is_file() else {}
        self.spent: dict[str, float] = {
            k: float(v) for k, v in data.get("spent", {}).items()
        }
        self.credits: dict[str, float] = {
            k: float(v) for k, v in data.get("credits", {}).items()
        }
        self.reserved: dict[str, float] = (
            {k: float(v) for k, v in data.get("reserved", {}).items()}
            if persist_reservations
            else {}
        )
        self.pending = data.get("pending")
        self.unreconciled = data.get("unreconciled")
        self.reconciled = data.get("reconciled", {})

    def _save(self) -> None:
        data = {"spent": self.spent, "max_usd": self.max_usd, "arm_caps": self.arm_caps}
        if self.credits:
            data["credits"] = self.credits
        if self.persist_reservations:
            data["reserved"] = {
                arm: usd for arm, usd in self.reserved.items() if usd > 1e-9
            }
        if self.pending is not None:
            data["pending"] = self.pending
        if self.unreconciled is not None:
            data["unreconciled"] = self.unreconciled
        if self.reconciled:
            data["reconciled"] = self.reconciled
        write_json(
            self.path, data, private=self.private, durable=self.persist_reservations
        )

    def total(self) -> float:
        return sum(self.spent.values()) + sum(self.reserved.values())

    def reserve(
        self, arm: str, usd: float, *, cell: Mapping[str, Any] | None = None
    ) -> bool:
        with self._lock:
            arm_total = self.spent.get(arm, 0.0) + self.reserved.get(arm, 0.0) + usd
            if (
                self.pending is not None
                or self.unreconciled is not None
                or self.total() + usd > self.max_usd + 1e-9
            ):
                return False
            if arm_total > self.arm_caps.get(arm, self.max_usd) + 1e-9:
                return False
            self.reserved[arm] = self.reserved.get(arm, 0.0) + usd
            self.pending = cell
            if self.persist_reservations:
                self._save()
            return True

    def release_confirmed_hold(self, arm: str, usd: float) -> None:
        with self._lock:
            held = self.reserved.get(arm, 0.0)
            if not 0 < usd <= held + 1e-9 or not held:
                raise InsightError(
                    f"release amount must be positive and at most ${held:g} held for {arm}"
                )
            self.reserved[arm] = max(0.0, held - usd)
            self._save()

    def settle(
        self,
        arm: str,
        reserved: float,
        usd: float,
        *,
        credits: float | None = None,
        reservation_id: str | None = None,
        subscription: bool = False,
        unreconciled: Mapping[str, Any] | None = None,
    ) -> None:
        with self._lock:
            if self.pending is not None:
                if self.pending["reservation_id"] != reservation_id:
                    raise InsightError("settlement does not match the pending cell")
                self.pending = None
            self.reserved[arm] = max(0.0, self.reserved.get(arm, 0.0) - reserved)
            if not subscription:
                self.spent[arm] = self.spent.get(arm, 0.0) + usd
            if credits is not None:
                self.credits[arm] = self.credits.get(arm, 0.0) + credits
            self.unreconciled = unreconciled
            self._save()

    def reconcile(self, cell: str, actual_usd: float) -> dict[str, Any]:
        held = self.unreconciled
        if held is None or cell != f"{held['question_id']}/{held['arm_id']}":
            raise InsightError(
                "cell does not match the ledger's unreconciled submission"
            )
        if number(actual_usd) is None:
            raise InsightError("actual spend must be a finite non-negative number")
        arm = held["arm_id"]
        self.spent[arm] += actual_usd - held["estimated_usd"]
        receipt = {**held, "actual_usd": actual_usd, "reconciled_at": now()}
        self.reconciled[cell] = receipt
        self.unreconciled = None
        self._save()
        return receipt

    def overshoot(
        self, arm: str, usd: float, cell_cap: float | None
    ) -> dict[str, float]:
        deltas = {
            "run": sum(self.spent.values()) + usd - self.max_usd,
            "arm": self.spent.get(arm, 0.0)
            + usd
            - self.arm_caps.get(arm, self.max_usd),
        }
        if cell_cap is not None:
            deltas["cell"] = usd - cell_cap
        return {
            scope: round(delta, 9) for scope, delta in deltas.items() if delta > 1e-9
        }


# --------------------------------------------------------------------------
# One cell
# --------------------------------------------------------------------------


def _query_string(body: Mapping[str, Any]) -> str:
    flat = {k: (str(v).lower() if isinstance(v, bool) else v) for k, v in body.items()}
    return urlencode(flat, doseq=True)


def request_target(method, url, body):
    if method == "GET" and body:
        return f"{url}{'&' if '?' in url else '?'}{_query_string(body)}", None
    return url, body


def is_pre_send_error(exc):
    return isinstance(exc, LeaseNotSent) or is_connection_setup_error(exc)


def send_http_request(
    transport: HttpTransport,
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: Mapping[str, Any] | None,
    *,
    timeout: float,
    sleep: Callable[[float], None],
    retries: int = 3,
    on_retry: Callable[[int, str], None] | None = None,
    retry_post_429: bool = False,
    retry_pre_send: bool = False,
    retry_get_failures: bool = True,
    on_submission: Callable[[bool], None] | None = None,
    on_response: Callable[[Any], None] | None = None,
) -> tuple[HttpResponse | None, str | None]:
    """Back off on transient GET failures and, when enabled, rejected POSTs."""
    url, body = request_target(method, url, body)
    retryable_codes = (
        RETRY_CODES
        if method == "GET" and retry_get_failures
        else {429}
        if method == "POST" and retry_post_429
        else ()
    )
    response, error = None, None
    for attempt in range(retries + 1):
        try:
            if on_submission is not None:
                on_submission(True)
            response, error = (
                transport.request(
                    method,
                    url,
                    headers=headers,
                    json_body=body,
                    timeout_seconds=timeout,
                ),
                None,
            )
        except urllib.error.HTTPError as exc:
            response, error = HttpResponse(exc.code, http_error_body(exc)), None
        except RequestBlocked:
            if on_submission is not None:
                on_submission(False)
            return None, "blocked_term"
        except (OSError, IncompleteRead) as exc:
            response = None
            if is_pre_send_error(exc):
                error = "pre_send_error"
                if on_submission is not None:
                    on_submission(False)
                if isinstance(exc, LeaseRequestRefused):
                    return None, error
            else:
                error = "timeout" if is_timeout_error(exc) else "transport_error"
        if response is not None:
            if on_response is not None:
                on_response(response.body)
            if (
                on_submission is not None
                and 300 <= response.status_code < 500
                and response.status_code != 408
            ):
                on_submission(False)
        if response is not None and response.status_code not in retryable_codes:
            return response, None
        if response is None and (method != "GET" or not retry_get_failures) and not (
            retry_pre_send and error == "pre_send_error"
        ):
            return None, error
        if attempt < retries:
            if on_retry is not None:
                reason = (
                    f"http_{response.status_code}"
                    if response is not None
                    else error or "transport_error"
                )
                on_retry(attempt + 2, reason)
            sleep(
                bounded_exponential_delay(
                    attempt,
                    base_seconds=HTTP_RETRY_BASE_SECONDS,
                    max_seconds=HTTP_RETRY_MAX_SECONDS,
                )
            )
    return response, error


# Persona search still uses the original transport helper name.
_send = send_http_request


def _ambiguous_http(response: HttpResponse | None, error: str | None) -> bool:
    return error in {"timeout", "transport_error"} or (
        response is not None
        and (response.status_code == 408 or response.status_code >= 500)
    )


_ASYNC_GUARD_ERRORS = frozenset(
    {
        "async_status_blocked_term",
        "async_stop_blocked_term",
        "async_result_blocked_term",
    }
)


def _run_handle(poll, body):
    names = dict.fromkeys([poll["id_name"], "id", "run_id", "request_id"])
    return next(
        (
            value
            for prefix in ("", "run.")
            for name in names
            if (value := _field(body, prefix + name))
        ),
        None,
    )


_PARTIAL_STATES = frozenset({"partial", "incomplete", "stopped", "budget_exhausted"})


def _poll(
    profile,
    first,
    transport,
    headers,
    deadline,
    sleep,
    clock,
    *,
    observe=None,
    on_response=None,
    trace=None,
):
    """Poll an accepted run. Returns (final response, error class, stopped at timeout)."""
    poll = profile.poll
    state = _run_status(first.body)
    handle = _run_handle(poll, first.body)
    response = first
    done = set(poll["done"]) | _PARTIAL_STATES

    def send(stage, method, template, timeout):
        got, error = send_http_request(
            transport,
            method,
            template.replace("{" + poll["id_name"] + "}", str(handle)),
            headers,
            None if method == "GET" else {},
            timeout=timeout,
            sleep=sleep,
            retries=0 if stage == "stop" else 3,
            on_retry=partial(trace, stage) if trace is not None else None,
            on_response=on_response,
        )
        if got is not None and got.status_code < 300 and observe is not None:
            observe(got.body, include_usage=stage != "stop")
        return got, error

    if state not in done:
        if state in poll["failed"]:
            return response, f"run_{state}", False
        if not is_valid_async_run_handle(handle):
            return first, "async_run_handle_missing", False
        poll_attempt = 0
        while state not in done:
            if clock() >= deadline:
                if not poll.get("stop"):
                    return response, "poll_timeout", False
                # The frozen budget is spent: stop the run and keep what it gathered.
                method, stop_url = poll["stop"]
                _, stop_error = send("stop", method, stop_url, 60.0)
                if stop_error == "blocked_term":
                    return response, "async_stop_blocked_term", False
                got, error = send("poll", "GET", poll["status_url"], 60.0)
                if error == "blocked_term":
                    return response, "async_status_blocked_term", False
                if got is not None and got.status_code < 300:
                    response = got
                    if _run_status(got.body) in done | set(poll["failed"]):
                        return response, None, True
                return response, "poll_timeout", False
            sleep(poll["interval_seconds"])
            poll_attempt += 1
            got, error = send("poll", "GET", poll["status_url"], 60.0)
            if error == "blocked_term":
                return response, "async_status_blocked_term", False
            if got is None or got.status_code >= 300:
                if got is not None and got.status_code not in POLL_RETRY_CODES:
                    return got, f"poll_http_{got.status_code}", False
                if trace is not None:
                    reason = (
                        f"http_{got.status_code}" if got is not None
                        else error or "transport_error"
                    )
                    trace("poll_status", poll_attempt, reason)
                continue
            response = got
            state = _run_status(got.body)
            if state in poll["failed"] and state not in done:
                return response, f"run_{state}", False
    if poll.get("result_url"):
        if not is_valid_async_run_handle(handle):
            if _run_status(first.body) in done:
                return first, None, False
            return response, "async_run_handle_missing", False
        got, error = send("result", "GET", poll["result_url"], 120.0)
        if error == "blocked_term":
            return got or first, "async_result_blocked_term", False
        if got is None or got.status_code >= 300:
            return (
                got or first,
                error or f"result_http_{getattr(got, 'status_code', 'none')}",
                False,
            )
        return got, None, False
    return response, None, False


def _walk_items(body: Any) -> list[Mapping[str, Any]]:
    """Fallback for response shapes no adapter knows: any object with a web URL."""
    found: list[Mapping[str, Any]] = []
    stack = deque([body])
    while stack:
        node = stack.popleft()
        if isinstance(node, Mapping):
            if str(node.get("url") or "").startswith("http"):
                found.append(node)
                continue
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return found


_TEXT_KEYS = (
    "snippet",
    "text",
    "content",
    "markdown",
    "full_content",
    "raw_content",
    "snippets",
    "excerpts",
    "description",
)
# A fetched page: the body before any excerpt view an adapter put in `snippet`.
_PAGE_KEYS = ("full_content", "raw_content", "markdown", "text", "content", *_TEXT_KEYS)
_EXCERPT_KEYS = ("highlights", "description", "summary", "excerpts", "chunks")
_MARKDOWN_LINK = re.compile(r"!?\[([^\[\]\n]*)\]\((?:\\.|[^()\\\n]|\([^()\n]*\))*\)")
_REFERENCE_LINK = re.compile(r"!?\[([^\[\]\n]*)\]\[([^\[\]\n]*)\]")
_REFERENCE_DEF = re.compile(
    r"""^\s*\[([^\[\]^][^\[\]]*)\]:\s+(?:<[^<>\s]+>|(?:https?://|mailto:|/|\.{1,2}/|#)\S*)"""
    r"""(?:\s+(?:"[^"]*"|'[^']*'|\([^)]*\)))?\s*$"""
)
_CODE_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_TABLE_SEPARATOR = re.compile(r"^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$")
_NAVIGATION = re.compile(
    r"(?:skip to (?:main )?(?:content|navigation|footer)|skip navigation|"
    r"(?:open |close )?menu|sign in|log in|sign up|search|home|back to top|"
    r"privacy policy|terms (?:of use|of service)|cookie (?:settings|policy|preferences)|"
    r"all rights reserved)[.!]?",
    re.I,
)
_WORD = re.compile(r"[^\W_]+(?:[.+-][^\W_]+)*")


def _normalized(
    profile: Profile, body: Any, *, legacy: bool = False
) -> list[Mapping[str, Any]]:
    """Response records through the vendor adapter's own parser, else a generic walk."""
    adapter = make_provider(
        "brave" if profile.credential == "brave-answers" else profile.credential
    )
    if not legacy and profile.credential == "brave" and isinstance(body, Mapping):
        if grounding := _walk_items(body.get("grounding")):
            return [adapter._normalize_item(item) for item in grounding]
    raw = [adapter._normalize_item(i) for i in adapter._extract_items(body)]
    if not any(str(i.get("url") or "").startswith("http") for i in raw):
        if not legacy and isinstance(body, Mapping):
            body = {
                k: v for k, v in body.items() if k not in ("errors", "failed_results")
            }
        raw += [adapter._normalize_item(i) for i in _walk_items(body)]
    return raw


def _text(item: Mapping[str, Any], keys: tuple[str, ...] = _TEXT_KEYS) -> str:
    for key in keys:
        value = item.get(key)
        if isinstance(value, list):
            value = "\n\n".join(str(v) for v in value if v)
        if value:
            return str(value)
    return ""


def _legacy_items(profile: Profile, body: Any, limit: int) -> list[dict[str, Any]]:
    items: dict[str, dict[str, Any]] = {}
    for item in _normalized(profile, body, legacy=True):
        url = str(item.get("url") or item.get("link") or "")
        if not url.startswith("http"):
            continue
        text = _text(item)
        if url in items:  # a multi-query or multi-section response repeats URLs
            if len(text) > items[url]["chars_delivered"]:
                items[url].update(text=text[:limit], chars_delivered=len(text))
            continue
        items[url] = {
            "url": url,
            "title": str(item.get("title") or "")[:300],
            "published": item.get("published_at") or item.get("publishedDate"),
            "text": text[:limit],
            "chars_delivered": len(text),
        }
    return list(items.values())[: profile.top_k]


def _url_key(url: str) -> str | None:
    """Compare canonical URLs while preserving the first vendor URL for attribution and fetch."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not host:
        return None
    host = host.removeprefix("www.")
    authority = f"[{host}]" if ":" in host else host
    if port is not None and (parts.scheme, port) not in (("http", 80), ("https", 443)):
        authority += f":{port}"
    query = []
    for param in parts.query.split("&"):
        name = unquote_plus(param.partition("=")[0]).lower()
        if param and name != "gclid" and not name.startswith("utm_"):
            query.append(param)
    return urlunsplit(("https", authority, parts.path.rstrip("/"), "&".join(query), ""))


def _iso_date(*values: Any) -> str | None:
    for value in values:
        if not isinstance(value, str):
            continue
        value = value.strip()
        try:
            return datetime.fromisoformat(value).date().isoformat()
        except ValueError:
            try:
                return parsedate_to_datetime(value).date().isoformat()
            except (TypeError, ValueError, OverflowError):
                continue
    return None


def _brave_dates(profile: Profile, body: Any) -> dict[str, str]:
    if profile.credential != "brave" or not isinstance(body, Mapping):
        return {}
    sources = body.get("sources")
    if isinstance(sources, Mapping):
        sources = (
            {**source, "url": url}
            for url, source in sources.items()
            if isinstance(source, Mapping)
        )
    elif not isinstance(sources, list):
        return {}
    dates = {}
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        age = source.get("age")
        candidates = age[1:2] + age[3:4] if isinstance(age, list) else [age]
        key = _url_key(str(source.get("url") or ""))
        if key and (published := _iso_date(*candidates, source.get("page_age"))):
            dates.setdefault(key, published)
    return dates


def _published(profile: Profile, item: Mapping[str, Any]) -> str | None:
    if profile.credential == "firecrawl":
        metadata = item.get("metadata")
        metadata = metadata if isinstance(metadata, Mapping) else {}
        # The adapter can use modifiedTime as a fallback. Keep publication metadata here.
        return _iso_date(
            item.get("publishedDate"),
            *(
                metadata.get(key)
                for key in (
                    "publishedTime",
                    "article:published_time",
                    "datePublished",
                    "published_time",
                    "published",
                    "citation_online_date",
                    "track-metadata-page_first_published",
                    "uploadDate",
                )
            ),
        )
    return _iso_date(
        item.get("publishedDate"), item.get("published_at"), item.get("page_age")
    )


def _markdown_blocks(text: str) -> Iterable[tuple[str, bool]]:
    """Keep fenced code and tables together when ranking passages."""
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        start = i
        line = lines[i]
        i += 1
        if fence := _CODE_FENCE.match(line):
            marker = fence[1]
            for end in range(i, len(lines)):
                closing = _CODE_FENCE.match(lines[end])
                if closing and closing[1].startswith(marker) and not closing[2].strip():
                    i = end + 1
                    yield "\n".join(lines[start:i]), True
                    break
            else:
                yield line, False
        elif (
            "|" in line
            and i < len(lines)
            and "|" in lines[i]
            and _TABLE_SEPARATOR.fullmatch(lines[i])
        ):
            separator = lines[i].strip().strip("|")
            columns = separator.count("|") + 1
            i += 1
            while i < len(lines):
                row = lines[i].strip()
                if (
                    "|" not in row
                    or (
                        not row.startswith("|")
                        and row.rstrip("|").count("|") + 1 != columns
                    )
                    or _link_menu(row)
                ):
                    break
                i += 1
            yield "\n".join(lines[start:i]), True
        else:
            yield line, False


def _link_menu(line: str) -> bool:
    anchors = _MARKDOWN_LINK.findall(line)
    return (
        len(anchors) > 1
        and not _MARKDOWN_LINK.sub("", line).strip(" \t|*#-")
        and all(len(anchor.split()) <= 3 for anchor in anchors)
    )


def _passages(text: str) -> Iterable[tuple[str, bool]]:
    """Strip link syntax and repeated page chrome before scoring or cutting."""
    blocks = list(_markdown_blocks(text))
    references = {
        m[1].casefold()
        for line, literal in blocks
        if not literal and (m := _REFERENCE_DEF.match(line))
    }
    for line, literal in blocks:
        if literal:
            yield line, True
            continue
        if _REFERENCE_DEF.match(line):
            continue
        if _link_menu(line):
            continue  # compact link menus and footer rows
        # Repeated passes also unwrap linked images.
        while True:
            plain = _MARKDOWN_LINK.sub(r"\1", line)
            if line == plain:
                break
            line = plain
        line = _REFERENCE_LINK.sub(
            lambda m: m[1] if (m[2] or m[1]).casefold() in references else m[0], line
        )
        line = " ".join(line.split())
        label = line.strip("#*_- |")
        if label and not _NAVIGATION.fullmatch(label):
            yield line, False


def _text_parts(
    item: Mapping[str, Any],
    fields: tuple[str, ...],
    *,
    page: bool = False,
    snippet_is_excerpt: bool = True,
):
    """Select text and flag vendor excerpts so they keep priority when clipped."""
    excerpts = [text for key in _EXCERPT_KEYS if (text := _text(item, (key,)))]
    if fields:
        chosen = [
            (text, key in _EXCERPT_KEYS)
            for key in dict.fromkeys((*fields, *_EXCERPT_KEYS))
            if (text := _text(item, (key,)))
        ]
        if chosen:
            return chosen
    text = _text(item, _PAGE_KEYS if page else _TEXT_KEYS)
    if page or not text:
        return [(excerpt, True) for excerpt in excerpts if excerpt != text] + [
            (text, text in excerpts)
        ]
    snippet = snippet_is_excerpt and text == _text(item, ("snippet", "snippets"))
    full_page = text == _text(item, ("full_content", "raw_content", "markdown"))
    return [(text, text in excerpts or (snippet and not full_page))]


def _terms(text: str) -> set[str]:
    return {
        word
        for word in _WORD.findall(text.casefold())
        if len(word) > 1 and word not in _STOPWORDS
    }


def _clip(
    parts: list[tuple[str, bool]], terms: set[str], limit: int
) -> tuple[str, str]:
    paragraphs: dict[tuple[str, int | None], bool] = {}
    for text, excerpt in parts:
        for passage, literal in _passages(text):
            key = (passage, len(paragraphs) if literal else None)
            paragraphs[key] = paragraphs.get(key, False) or excerpt
    full = "\n".join(passage for passage, _ in paragraphs)
    if len(full) <= limit:
        return full, "none"
    ordered = sorted(
        paragraphs,
        key=lambda p: (
            not paragraphs[p],
            0 if paragraphs[p] else -len(_terms(p[0]) & terms),
        ),
    )
    kept = []
    left = limit
    for paragraph, _ in ordered:
        kept.append(paragraph[:left].rstrip())
        left -= len(kept[-1]) + 1  # separator for the next passage
        if left <= 0:
            break
    text = "\n".join(kept)
    return text, "head" if full.startswith(text) else "relevance"


def items_from(
    profile: Profile,
    body: Any,
    *,
    query: str = "",
    limit: int = DEFAULT_BENCH["item_chars"],
    legacy: bool = False,
    metrics: dict[str, Any] | None = None,
    exclude_domains: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """Merge canonical duplicates before cutting or taking the first results in vendor order."""
    if legacy:
        return _legacy_items(profile, body, limit)
    dates = _brave_dates(profile, body)
    items: dict[str, dict[str, Any]] = {}
    passages: dict[str, list[tuple[str, bool]]] = {}
    duplicates = 0
    excluded_keys: set[str] = set()
    for item in _normalized(profile, body):
        url = str(item.get("url") or item.get("link") or "")
        key = _url_key(url)
        if not key:
            continue
        if exclude_domains and _skip(url, exclude_domains):
            excluded_keys.add(key)
            continue
        title = str(item.get("title") or "")[:300]
        published = dates.get(key) or _published(profile, item)
        if key in items:
            duplicates += 1
            items[key]["title"] = items[key]["title"] or title
            items[key]["published"] = items[key]["published"] or published
        else:
            items[key] = {"url": url, "title": title, "published": published}
            passages[key] = []
        passages[key].extend(
            _text_parts(
                item,
                profile.text_fields,
                # Perplexity Search returns page text in the snippet field.
                snippet_is_excerpt=profile.credential != "perplexity",
            )
        )
    if metrics is not None:
        metrics["duplicates_merged"] = duplicates
        if exclude_domains:
            metrics["results_excluded_by_domain"] = len(excluded_keys)

    terms = _terms(query)
    results = []
    top_k = min(profile.keep_unique or profile.top_k, profile.top_k)
    for key, result in items.items():
        # The extractor already reads text. Reserve space for its publication-date line.
        date_line = (
            f"Published: {result['published']}\n\n" if result["published"] else ""
        )
        if len(date_line) >= limit:
            date_line = ""
        text, clip = _clip(passages[key], terms, limit - len(date_line))
        if profile.keep_unique and not text:
            continue
        if text:
            text = date_line + text
        result.update(
            text=text,
            chars_delivered=sum(len(part) for part, _ in passages[key]),
            chars_kept=len(text),
            clip=clip,
        )
        results.append(result)
        if len(results) == top_k:
            break
    return results


def _skip(url: str, domains: Iterable[str]) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in domains)


def _cost(
    profile: Profile,
    bodies: list[Any],
    billed_calls: int,
    *,
    table: PriceTable | None = None,
) -> dict[str, Any]:
    # Keep the shared helper for callers that supply raw bodies.
    request = billing_request(profile.endpoint, profile.params)
    calls = [{"request": request, "response": usage_evidence(body)} for body in bodies]
    return price_usage(profile, calls, billed_calls, table or load_price_table())


def reprice(run_dir: Path, *, table: PriceTable | None = None) -> dict[str, Any]:
    """Return a read-only price comparison using the run's own profile snapshot."""
    table = table or load_price_table()
    manifest = read_json(run_dir / "manifest.json")
    profiles = {
        arm: parse_profile(entry["profile"], arm)
        for arm, entry in manifest["profiles"].items()
        if not entry.get("imported") and entry.get("profile")
    }
    cells = [read_cell(path) for path in sorted((run_dir / "cells").glob("*/*.json"))]
    paid_credits: dict[str, list[float]] = {}
    for cell in cells:
        cost = cell["cost"]
        units = number(cost.get("credits"))
        if units and cost.get("basis") == "measured" and cell["status"] == "ok":
            paid_credits.setdefault(cell["arm_id"], []).append(units)

    results, totals = [], {}
    for cell in cells:
        arm = cell["arm_id"]
        old = cell["cost"]
        profile = profiles.get(arm)
        cost = dict(old)
        basis = old.get("basis")
        gemini = profile is not None and profile.arm == "gemini"
        legacy_gemini = gemini and basis == "computed_list"
        if profile and (
            basis in {"measured", "estimate", FREE_ALLOWANCE, COUNTED_QUERIES}
            or legacy_gemini
        ):
            on_date = pricing_date(
                cell.get("date"), cell.get("started_at"), manifest.get("run_date")
            )
            run_date = manifest.get("run_date") or cell.get("date")
            if gemini and run_date:
                on_date = date.fromisoformat(run_date)
            request = cell.get("request") or {}
            saved_body = request.get("body")
            request_url = request.get("url") or profile.endpoint
            usage = old.get("usage")
            if isinstance(usage, list) and (usage or basis != "estimate"):
                calls = usage
                if gemini and len(calls) == 1:
                    receipt = dict(calls[0]["request"])
                    evidence = dict(calls[0]["response"])
                    if isinstance(saved_body, Mapping) and "url_context_enabled" not in receipt:
                        saved_request = billing_request(request_url, saved_body)
                        if "url_context_enabled" in saved_request:
                            receipt["url_context_enabled"] = saved_request["url_context_enabled"]
                    if old["billed_calls"] == 1 and "interaction_tools" not in evidence:
                        saved_evidence = usage_evidence(load_response(cell))
                        if "interaction_tools" in saved_evidence:
                            evidence["interaction_tools"] = saved_evidence["interaction_tools"]
                    calls = [{**calls[0], "request": receipt, "response": evidence}]
                cost = price_usage(
                    profile,
                    calls,
                    old["billed_calls"],
                    table,
                    on_date=on_date,
                )
            else:
                has_saved_body = isinstance(saved_body, Mapping)
                params = saved_body if has_saved_body else profile.params
                request_receipt = billing_request(request_url, params)
                if not has_saved_body:
                    request_receipt.pop("url_context_enabled", None)
                response = usage_evidence(load_response(cell))
                call = {
                    "request": request_receipt,
                    "response": response,
                }
                # Legacy cells retained only the main response. Their measured
                # totals can include receipts from fetches that were discarded.
                old_credits = number(old.get("credits"))
                rate = profile.credit_price(table)
                if rate and old_credits is not None and old.get("basis") == "measured":
                    if (
                        profile.arm == "firecrawl"
                        and profile.operation == "research"
                        and cell["status"] == "ok"
                    ):
                        response.setdefault("status", "completed")
                    if profile.credential == "tavily":
                        response["usage"] = {"credits": old_credits}
                    else:
                        response["creditsUsed"] = old_credits
                has_missing_fetch = bool(
                    profile.post_steps
                    and cell["status"] == "ok"
                    and any(item.get("post_step") for item in cell.get("items", []))
                )
                if (
                    not legacy_gemini
                    or response.get("usage")
                    or response.get("usageMetadata")
                ):
                    cost = price_usage(
                        profile,
                        [call],
                        1 + int(has_missing_fetch and not rate),
                        table,
                        on_date=on_date,
                    )
                if cost["basis"] == "estimate":
                    if old.get("basis") == "measured":
                        cost = {**old, **rate}
                    elif old.get("basis") == "estimate":
                        cost = dict(old)
            if cost["basis"] == FREE_ALLOWANCE and paid_credits.get(arm):
                units = median(paid_credits[arm])
                cost.update(
                    usd=units * cost["credit_usd"],
                    list_credits=units,
                    list_price_source="median paid credits for this arm in the run",
                )
        bucket = totals.setdefault(arm, {"stored_usd": 0.0, "usd": 0.0})
        for key, row in (("stored_usd", old), ("usd", cost)):
            bucket[key] += row.get("usd") or 0.0
        results.append(
            {
                "arm_id": arm,
                "question_id": cell["question_id"],
                "stored_usd": old.get("usd"),
                "cost": {k: v for k, v in cost.items() if k != "usage"},
            }
        )
    return {
        "run_id": manifest["run_id"],
        "by_arm": totals,
        "cells": results,
        "stored_usd": sum(row["stored_usd"] for row in totals.values()),
        "usd": sum(row["usd"] for row in totals.values()),
    }


def _fetch_errors(body: Any, op: str) -> dict[str, Any]:
    if not isinstance(body, Mapping):
        return {}
    errors = {}
    for field in ("errors", "failed_results"):
        entries = body.get(field)
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, Mapping) and (
                    key := _url_key(str(entry.get("url") or ""))
                ):
                    errors[key] = dict(entry)
    results = body.get("results")
    if op == "perplexity_context" and isinstance(results, list):
        for entry in results:
            if isinstance(entry, Mapping) and (
                key := _url_key(str(entry.get("url") or ""))
            ):
                status = entry.get("status")
                if isinstance(status, Mapping) and status.get("type") not in (
                    None,
                    "ok",
                ):
                    errors[key] = dict(status)
    return errors


def _post_steps(
    profile,
    items,
    values,
    transport,
    headers,
    sleep,
    cost_calls,
    on_response,
    trace,
    *,
    query="",
    limit,
    legacy=False,
) -> tuple[int, bool]:
    """Fetch the top results' pages: one batch call for {{TOP_K_URLS}}, else one per {{URL}}."""
    calls = 0
    terms = _terms(query)
    for step in profile.post_steps:
        method, _, url = step["endpoint"].strip().rpartition(" ")
        targets = [
            i
            for i in items[: int(step.get("top_k") or 3)]
            if not _skip(i["url"], step.get("skip_domains") or ())
        ]
        batched = "{{TOP_K_URLS}}" in json.dumps(step["params"])
        for batch in [targets] if batched else [[t] for t in targets]:
            if not batch:
                continue
            body = render(
                step["params"],
                {
                    **values,
                    "TOP_K_URLS": [t["url"] for t in batch],
                    "URL": batch[0]["url"],
                },
            )
            got, error = send_http_request(
                transport,
                method or "POST",
                url,
                headers,
                body,
                timeout=120.0,
                sleep=sleep,
                on_retry=partial(trace, "post_step"),
                retry_post_429=True,
                on_response=on_response,
                retries=3,
                retry_pre_send=True,
                retry_get_failures=False,
            )
            ambiguous = _ambiguous_http(got, error)
            if ambiguous or (got is not None and got.status_code < 300):
                calls += 1
            if got is None or got.status_code >= 300:
                for t in batch:
                    t["post_step"] = (
                        f"fetch_failed_{getattr(got, 'status_code', error)}"
                    )
                if ambiguous:
                    return calls, True
                continue
            cost_calls.append(
                {
                    "request": billing_request(url, body),
                    "response": usage_evidence(got.body),
                }
            )
            fetched = _normalized(profile, got.body, legacy=legacy)
            url_key = (lambda u: u.rstrip("/")) if legacy else _url_key
            pages = {url_key(str(p.get("url") or "")): p for p in fetched}
            errors = {} if legacy else _fetch_errors(got.body, step.get("op", ""))
            for t in batch:
                key = url_key(t["url"])
                if key in errors:
                    t["post_step"] = "fetch_failed"
                    t.setdefault("fetch_errors", []).append(errors[key])
                    continue
                page = pages.get(key)
                if page is None and len(batch) == 1:
                    # A single-page response may omit a URL. Never attach a different named page.
                    page = fetched[0] if legacy and fetched else pages.get(None)
                if legacy:
                    text = _text(page or {}, _PAGE_KEYS)
                    if text:
                        t["page_text"], t["page_chars_delivered"] = (
                            text[:limit],
                            len(text),
                        )
                    t["post_step"] = "fetched" if text else "fetch_empty"
                    continue
                parts = _text_parts(page or {}, (), page=True)
                body_text = parts[-1:]
                text, clip = _clip(body_text, terms, limit)
                if len(parts) > 1 and (not text or clip != "none"):
                    text, clip = _clip(parts, terms, limit)
                    body_text = parts
                t["post_step"] = "fetched" if text else "fetch_empty"
                if text:
                    t.update(
                        page_text=text,
                        page_chars_delivered=sum(len(part) for part, _ in body_text),
                        page_chars_kept=len(text),
                        page_clip=clip,
                    )
    return calls, False


_REFUSAL = re.compile(
    r"^(?:(?:i['’]m sorry|sorry)[,.]?\s*(?:but\s+)?)?"
    r"(?:(?:i|we) (?:can(?:not|['’]t)|(?:am|are) unable to)|i['’]m unable to) "
    r"(?![^\r\n]*(?:\b(?:but|however)\b[\s,]+|;\s*)\w)"
    r"(?:answer|provide|comply|help|assist|complete|fulfill|fulfil|search|access|respond)\b",
    re.I,
)
_ANSWER_TAG = re.compile(r"<answer>(.*?)</answer>", re.S)
_ANSWER_TRACE = re.compile(
    r"<(queries|analyzing|thinking|progress|usage|blindspots)>.*?</\1>", re.S
)
_ANSWER_STREAM_START = re.compile(
    r"\A\ufeff?(?:(?:[ \t]*|(?::|event:|id:|retry:)[^\r\n]*)\r?\n)*data:"
)
_ANSWER_FIELDS = (
    "answer",
    "output_text",
    "text",
    "content",
    "output",
    "outputs",
    "data",
    "choices",
    "candidates",
    "parts",
    "message",
    "result",
    "response",
    "findings",
    "report",
    "structured",
)
_STRUCTURED_ANSWER_FIELDS = frozenset(
    {"answer", "content", "data", "findings", "structured"}
)
_ANSWER_METADATA = frozenset({"annotations", "status", "status_code", "type"})


def _answer_status(body: Any) -> str:
    """Identify an absent answer or an explicit refusal in JSON or an answer stream."""
    if isinstance(body, str) and _ANSWER_STREAM_START.match(body):
        chunks = []
        for line in body.removeprefix("\ufeff").splitlines():
            if not line.startswith("data:"):
                continue
            try:
                chunk = json.loads(line[5:])
            except ValueError:
                continue
            if isinstance(chunk, Mapping):
                chunks.extend(_answer_text(chunk, stream=True))
        body = "".join(chunks)
    texts = list(_answer_text(body))
    if not texts:
        return "empty"
    return "refused" if all(_is_refusal(text) for text in texts) else "ok"


def _is_refusal(text: str) -> bool:
    text = text.strip()
    if text.startswith("Published: "):
        _, _, text = text.partition("\n\n")
    if len(text) > 200:
        return False
    return "\n" not in text and bool(_REFUSAL.match(text))


def _answer_text(
    node: Any, *, stream: bool = False, structured: bool = False
) -> Iterable[str]:
    if isinstance(node, str):
        if stream:
            if node:
                yield node
            return
        if match := _ANSWER_TAG.search(node):
            node = match[1]
        node = _ANSWER_TRACE.sub("", node).strip()
        if node.startswith(("{", "[")):
            try:
                decoded = json.loads(node)
            except ValueError:
                pass
            else:
                yield from _answer_text(decoded, structured=structured)
                return
        if node:
            yield node
    elif structured and type(node) in (float, int):
        yield str(node)
    elif isinstance(node, list):
        for value in node:
            yield from _answer_text(value, stream=stream, structured=structured)
    elif isinstance(node, Mapping):
        if node.get("thought") is True or node.get("type") in (
            "image",
            "reasoning",
            "search_results",
            "fetch_url_results",
        ):
            return
        if node.get("refusal"):
            yield "I cannot answer."
        keys = (*_ANSWER_FIELDS, "delta") if stream else _ANSWER_FIELDS
        # Structured answers can have vendor-generated field names inside the content.
        if structured and not any(key in node for key in (*keys, "refusal")):
            keys = tuple(key for key in node if key not in _ANSWER_METADATA)
        for key in keys:
            yield from _answer_text(
                node.get(key),
                stream=stream,
                structured=structured or key in _STRUCTURED_ANSWER_FIELDS,
            )
        # Gemini Interactions also exposes tool calls and results in steps.
        steps = node.get("steps")
        if node.get("outputs") is None and isinstance(steps, list):
            for step in steps:
                if isinstance(step, Mapping) and step.get("type") == "model_output":
                    yield from _answer_text(step, stream=stream)


def _headers(templates: Profile | Mapping[str, Any], secret: str) -> dict[str, str]:
    raw = templates.headers if isinstance(templates, Profile) else templates
    raw = raw or {"Authorization": "Bearer <KEY>"}
    return {k: _KEY_SLOT.sub(lambda _: secret, str(v)) for k, v in raw.items()}


def _exchange_receipt(exchange: Mapping[str, Any]) -> dict[str, Any]:
    receipt: dict[str, Any] = {}
    for key in ("paidCalls", "creditsUsed"):
        if (value := number(exchange.get(key))) is not None:
            receipt[key] = value
    if isinstance(enabled := exchange.get("enabled"), bool):
        receipt["enabled"] = enabled
    if isinstance(terms := exchange.get("onTermsRequired"), str) and 0 < len(terms) <= 64:
        receipt["onTermsRequired"] = terms
    if isinstance(action := exchange.get("requiresAction"), Mapping) and isinstance(
        action_type := action.get("type"), str
    ):
        receipt["requiresAction"] = {"type": action_type}
    if isinstance(skipped := exchange.get("skippedProviders"), list):
        providers = []
        for entry in skipped:
            if not isinstance(entry, Mapping) or not isinstance(
                provider := entry.get("provider"), str
            ):
                continue
            provider_receipt = {"provider": provider}
            if isinstance(reason := entry.get("reason"), str):
                provider_receipt["reason"] = reason
            providers.append(provider_receipt)
        receipt["skippedProviders"] = providers
    return receipt


def execute_cell(
    profile: Profile,
    question: Mapping[str, Any],
    *,
    values: Mapping[str, Any],
    transport: HttpTransport,
    resolver: CredentialResolver,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    avoid_domains: tuple[str, ...] | None = None,
    followup_model: GapModel | None = None,
    bench: Mapping[str, int] = DEFAULT_BENCH,
    legacy_content: bool = False,
    price_table: PriceTable | None = None,
    study_date: date | None = None,
    on_submission: Callable[[bool], None] | None = None,
    on_async_handle: Callable[[str], None] | None = None,
    resume_async_handle: str | None = None,
    harness_auth: str | None = None,
    claude_broker_provider: str | None = None,
    unit_budget: tuple[int, float] | None = None,
    cancelled: threading.Event | None = None,
) -> dict[str, Any]:
    auth_mode = _native_auth(profile, harness_auth)
    auth = "subscription" if auth_mode != "api-key" else "api-key"
    if profile.terms_pending:
        return {
            "version": LEGACY_RUN_VERSION if legacy_content else RUN_VERSION,
            "arm_id": profile.arm_id,
            "question_id": question["id"],
            "auth": auth,
            "status": VENDOR_TERMS_STATUS,
            "detail": profile.not_runnable,
            "cost": {"usd": 0.0, "basis": "none", "credits": 0.0},
        }
    if profile.credential == "gemini-platform":
        from .native import resolve_gemini_project

        try:
            profile = resolve_gemini_project(profile)
        except InsightError as exc:
            return {
                "version": LEGACY_RUN_VERSION if legacy_content else RUN_VERSION,
                "arm_id": profile.arm_id,
                "question_id": question["id"],
                "status": "unavailable",
                "error_class": "gemini_project_unavailable",
                "detail": str(exc),
                "cost": {"usd": 0.0, "basis": "none", "credits": 0.0},
            }
    if profile.query_variant:
        return _execute_query_variant(
            profile,
            question,
            values,
            transport,
            resolver,
            sleep,
            clock,
            avoid_domains,
            followup_model,
            bench,
            legacy_content,
            price_table or load_price_table(),
            on_submission,
            study_date,
        )
    body = request_body(profile, question, values)
    header_templates = render(profile.headers, values)
    if unresolved := slots(header_templates):
        raise InsightError(
            f"{profile.arm_id}: unresolved header placeholder(s) {sorted(unresolved)}"
        )
    table = price_table or load_price_table()
    credit_price = profile.credit_price(table)
    record: dict[str, Any] = {
        "version": LEGACY_RUN_VERSION if legacy_content else RUN_VERSION,
        "arm_id": profile.arm_id,
        "question_id": question["id"],
        "profile_sha256": profile.sha256,
        "auth": auth,
        "date": datetime.now(UTC).date().isoformat(),
        "started_at": now(),
        "request": {
            "method": profile.method,
            "url": profile.endpoint,
            "headers": header_templates,
            "body": body,
        },
        "cost": {"usd": 0.0, "basis": "none", "credits": 0.0, **credit_price},
    }
    if profile.kind == "results" and not legacy_content:
        record.update(duplicates_merged=0, dated_item_share=0.0)
    secret = None
    if auth_mode == "api-key" and unit_budget is None:
        if profile.credential is None:
            return {
                **record,
                "status": "unavailable",
                "error_class": "subscription_required",
            }
        try:
            secret, _ = resolver.resolve(profile.credential)
        except CredentialUnavailable as exc:
            return {
                **record,
                "status": "unavailable",
                "error_class": "missing_credential",
                "detail": str(exc)[:200],
            }
    if on_submission is not None and (
        profile.harness or profile.max_resumes is not None
    ):
        # Native helpers manage their own multi-step submissions. An interrupt
        # can leave work in flight.
        on_submission(True)
    if profile.harness:
        from .native import harness_cell

        if auth_mode != "api-key":
            record["cost"] = {"usd": 0.0, "basis": "subscription", "credits": 0.0}
        return harness_cell(
            profile,
            record,
            secret=secret,
            clock=clock,
            auth_mode=auth_mode,
            claude_broker_provider=claude_broker_provider,
            **(
                {"unit_budget": unit_budget, "cancelled": cancelled}
                if unit_budget is not None
                else {}
            ),
        )
    headers = _headers(header_templates, secret)
    if profile.max_resumes is not None:
        from .native import anthropic_cell

        return anthropic_cell(
            profile,
            record,
            transport=transport,
            headers=headers,
            secret=secret,
            sleep=sleep,
            clock=clock,
        )
    native_http = profile.arm in ("openai-responses", "xai-grok", "gemini")
    profile_exclusions = tuple(profile.raw.get("source_exclude_domains", ()))
    excluded_domains = list(
        dict.fromkeys([*(avoid_domains or ()), *profile_exclusions])
    )
    if excluded_domains:
        record.update(avoid_domains=excluded_domains, kind=profile.kind)
    retries, warnings = [], []
    receipt, vendor_stop = {}, None
    on_response = partial(collect_warnings, warnings=warnings)

    def trace(stage, attempt, reason):
        retries.append({"request": stage, "attempt": attempt, "reason": reason})

    def observe(payload, *, include_usage=True):
        nonlocal vendor_stop
        if include_usage:
            evidence = usage_evidence(payload)
            if "run" in evidence:
                evidence["run"] = {**receipt.get("run", {}), **evidence["run"]}
            receipt.update(evidence)
        stop = _vendor_stop(profile, payload, body)
        if stop is not None:
            vendor_stop = {**(vendor_stop or {}), **stop}

    t0 = clock()
    if resume_async_handle is not None:
        if not profile.poll or not is_valid_async_run_handle(resume_async_handle):
            raise ValueError("Invalid saved provider run handle")
        response, error = (
            HttpResponse(200, {profile.poll["id_name"]: resume_async_handle}),
            None,
        )
    else:
        response, error = send_http_request(
            transport,
            profile.method,
            profile.endpoint,
            headers,
            body,
            timeout=180.0 if profile.poll else profile.timeout_seconds,
            sleep=sleep,
            on_retry=partial(trace, "submit"),
            retry_post_429=not profile.poll and not body.get("stream"),
            retries=0 if profile.method == "GET" else 3,
            on_submission=on_submission,
            on_response=on_response,
        )
    status = (
        classify_http_status(response.status_code) if response is not None else error
    )
    handle = None
    if status == "ok" and profile.poll:
        handle = _run_handle(profile.poll, response.body)
        if (
            on_async_handle is not None
            and is_valid_async_run_handle(handle)
            and secret not in handle
        ):
            on_async_handle(handle)
    if response is not None:
        observe(response.body)
    uncertain_submission = _ambiguous_http(response, error)
    accepted, stopped = status == "ok" or uncertain_submission, False
    if status == "ok" and profile.poll:
        response, error, stopped = _poll(
            profile,
            response,
            transport,
            headers,
            t0 + profile.timeout_seconds,
            sleep,
            clock,
            observe=observe,
            on_response=on_response,
            trace=trace,
        )
        record["submission_accepted"] = True
        if error in _ASYNC_GUARD_ERRORS:
            record["async_run_handle"] = handle
        elif is_valid_async_run_handle(handle):
            record["async_run_handle"] = handle
        status = "timeout" if error == "poll_timeout" else ("failed" if error else "ok")
        uncertain_submission = bool(
            error and error not in {f"run_{state}" for state in profile.poll["failed"]}
        )
    final = response.body if response is not None else None
    result_body = final
    if (
        profile.arm == "firecrawl"
        and profile.operation == "search"
        and isinstance(final, Mapping)
    ):
        record["additional_results_scored"] = False
        search_facts = {}
        if isinstance(lane := final.get("lane"), str):
            search_facts["lane"] = lane
        if (
            isinstance(data := final.get("data"), Mapping)
            and "additionalResults" in data
        ):
            # The Firecrawl parser treats every list in data as a result channel.
            result_body = {
                **final,
                "data": {
                    key: value
                    for key, value in data.items()
                    if key != "additionalResults"
                },
            }
            if isinstance(additional := data["additionalResults"], list):
                search_facts["additional_results"] = len(additional)
                search_facts["additional_results_by_type"] = dict(
                    Counter(
                        item["type"]
                        for item in additional
                        if isinstance(item, Mapping)
                        and isinstance(item.get("type"), str)
                    )
                )
        if search_facts:
            record["firecrawl_search"] = search_facts
    cost_calls, billed, items = (
        [{"request": billing_request(profile.endpoint, body), "response": receipt}],
        1,
        [],
    )
    if status == "ok" and profile.kind == "results":
        query = f"{question.get('text', '')}\n{values.get('OBJECTIVE') or ''}"
        items = items_from(
            profile,
            result_body,
            query=query,
            limit=bench["item_chars"],
            legacy=legacy_content,
            metrics=record,
            exclude_domains=profile_exclusions,
        )
        if avoid_domains:
            items = [item for item in items if not _skip(item["url"], avoid_domains)]
        post_calls, uncertain_submission = _post_steps(
            profile,
            items,
            values,
            transport,
            headers,
            sleep,
            cost_calls,
            on_response,
            trace,
            query=query,
            limit=bench["page_chars"],
            legacy=legacy_content,
        )
        billed += post_calls
        if not legacy_content:
            record["dated_item_share"] = (
                sum(bool(i["published"]) for i in items) / len(items) if items else 0.0
            )
            if not any(i.get("text") or i.get("page_text") for i in items):
                status = "refused" if _answer_status(final) == "refused" else "empty"
                error = status
    elif not legacy_content:
        answer = final
        if profile.raw.get("structured_answer") and (
            final is not None or status == "ok"
        ):
            from .answers import render as render_answer

            rendered = render_answer(
                {**record, "response": final}, structured_answer=True
            )
            record["structured_output"] = rendered.render["structured_output"]
            answer = rendered.answer_text
        if status == "ok":
            status = _answer_status(answer)
            if status != "ok":
                error = status
    notices = final.get("notices") if isinstance(final, Mapping) else None
    raw = json.dumps(final, default=str)
    redact_before_truncation = (
        avoid_domains is not None or profile_exclusions or native_http
    )
    redaction = json.dumps(secret)[1:-1] if redact_before_truncation else secret
    if redact_before_truncation and redaction:
        # Scrub before truncating a response and embedding it as a JSON string.
        raw = raw.replace(redaction, "<redacted:credential>")
    # An oversized body is kept whole: the cell holds a stub, the sidecar the text.
    body = raw.replace(redaction, "<redacted:credential>") if redaction else raw
    record.update(
        status=status,
        error_class=None
        if status == "ok"
        else (error or f"http_{response.status_code}"),
        http_status=response.status_code if response is not None else None,
        latency_ms=round((clock() - t0) * 1000.0, 1),
        ended_at=now(),
        items=items,
        notices=notices or None,
        stopped_at_timeout=stopped,
        response=final
        if len(body) <= RAW_CHARS
        else stub_for(sidecar_name(profile.arm_id), body),
        retries=retries,
        warnings=warnings,
        http_receipt_version=HTTP_RECEIPT_VERSION,
    )
    if vendor_stop is not None:
        record["vendor_stop"] = vendor_stop
    if (
        profile.arm == "firecrawl"
        and profile.operation == "research"
        and isinstance(final, Mapping)
        and isinstance(exchange := final.get("exchange"), Mapping)
    ):
        record["exchange"] = _exchange_receipt(exchange)
    if uncertain_submission:
        record["uncertain_submission"] = True
    if accepted:
        run_date = str(values.get("RUN_DATE", record["date"]))
        if study_date is not None:
            run_date = study_date.isoformat()
        record["cost"] = price_usage(
            profile,
            cost_calls,
            billed,
            table,
            on_date=(
                date.fromisoformat(run_date)
                if profile.arm == "gemini"
                else pricing_date(record["date"])
            ),
        )
        if native_http and not uncertain_submission:
            from .native import http_metadata

            record.update(http_metadata(profile, final, run_date, record["cost"], table))
    text = json.dumps(record, default=str)
    if redaction and redaction in text:
        record = json.loads(text.replace(redaction, "<redacted:credential>"))
    if len(body) > RAW_CHARS:
        # The cell stays small; the writer puts this body, uncut, in the sidecar.
        record[PENDING_KEY] = body
    return record


def _execute_query_variant(
    profile,
    question,
    values,
    transport,
    resolver,
    sleep,
    clock,
    avoid_domains,
    followup_model,
    bench,
    legacy_content,
    table,
    on_submission,
    study_date,
):
    single = replace(
        profile, fanout=0, followup=None, post_steps=(),
        est_cost_usd=profile.est_cost_usd - profile.est_post_steps_usd,
        est_post_steps_usd=0.0,
    )
    started_at, t0 = now(), clock()
    submission_lock = threading.Lock()
    possible_submissions = set()

    def search(inputs):
        submission = object()

        def track_submission(value):
            if on_submission is None:
                return
            with submission_lock:
                had_submission = bool(possible_submissions)
                if value:
                    possible_submissions.add(submission)
                else:
                    possible_submissions.discard(submission)
                has_submission = bool(possible_submissions)
                if has_submission != had_submission:
                    on_submission(has_submission)

        return execute_cell(
            single,
            question,
            values=inputs,
            transport=transport,
            resolver=resolver,
            sleep=sleep,
            clock=clock,
            avoid_domains=avoid_domains,
            bench=bench,
            legacy_content=legacy_content,
            price_table=table,
            study_date=study_date,
            on_submission=track_submission,
        )

    record = retrieve_rounds(profile, question, values, search, followup_model, sleep)
    costs = [
        call["cost"]
        for round_ in record["search_rounds"]
        for call in round_
        if call["billed_calls"]
    ]
    usd = sum(cost["usd"] for cost in costs)
    credits = sum(cost.get("credits", 0.0) for cost in costs)
    basis = (
        "estimate" if any(cost["basis"] == "estimate" for cost in costs) else "measured"
    )
    post_calls = 0
    warnings, retries = (
        record.setdefault("warnings", []),
        record.setdefault("retries", []),
    )

    def trace(stage, attempt, reason):
        retries.append({"request": stage, "attempt": attempt, "reason": reason})

    try:
        secret, _ = resolver.resolve(profile.credential)
    except CredentialUnavailable:
        secret = ""
    if (
        profile.post_steps
        and record["items"]
        and secret
        and not record.get("uncertain_submission")
    ):
        calls = []
        post_calls, uncertain_submission = _post_steps(
            profile,
            record["items"],
            values,
            transport,
            _headers(
                render(profile.headers, values) or {"Authorization": "Bearer <KEY>"},
                secret,
            ),
            sleep,
            calls,
            partial(collect_warnings, warnings=warnings),
            trace,
            query=f"{question['text']}\n{values.get('OBJECTIVE') or ''}",
            limit=bench["page_chars"],
            legacy=legacy_content,
        )
        if uncertain_submission:
            record["uncertain_submission"] = True
        if post_calls:
            # Search estimates already budget for one set of post-steps. Add
            # known fetch charges and keep that floor when any fetch is unpriced.
            cost = price_usage(
                replace(profile, est_cost_usd=profile.est_post_steps_usd), calls, post_calls, table
            )
            usd += cost["usd"]
            credits += cost["credits"]
            if cost["basis"] == "estimate":
                basis, usd = "estimate", max(usd, profile.est_cost_usd)
    gap_call = record["gap_call"] or {}
    gap_cost = gap_call.get("cost")
    if gap_call.get("model_calls"):
        gap_usd = (gap_call.get("cost") or {}).get("usd")
        usd += GAP_CALL_ESTIMATE_USD if gap_usd is None else gap_usd
        if (gap_cost or {}).get("basis") != "subscription":
            basis = "estimate"  # Model list rates or a flat estimate.
    record.update(
        auth="api-key",
        started_at=started_at,
        ended_at=now(),
        latency_ms=round((clock() - t0) * 1000.0, 1),
        billed_calls=len(costs),
        post_step_calls=post_calls,
        cost={
            "usd": usd,
            "basis": basis if costs or post_calls or gap_cost else "none",
            "credits": credits,
            **profile.credit_price(table),
        },
    )
    redaction = json.dumps(secret)[1:-1]
    if redaction:
        record = json.loads(
            json.dumps(record, default=str).replace(redaction, "<redacted:credential>")
        )
    # The facets arrive whole, so the cap applies to the aggregate, as for any cell.
    body = json.dumps(record["response"], default=str)
    if len(body) > RAW_CHARS:
        record["response"] = stub_for(sidecar_name(profile.arm_id), body)
        record[PENDING_KEY] = body
    return record


# --------------------------------------------------------------------------
# A run
# --------------------------------------------------------------------------


def _native_auth(profile: Profile, requested: str | None) -> str:
    if profile.harness == grok_harness.SPEC.id and requested != "api-key":
        return "account"
    return (requested or "api-key") if profile.harness else "api-key"


def _resume_shared(shared: Shared, manifest: Mapping[str, Any]) -> Shared:
    """Allow an older writer snapshot when only the live writer was upgraded."""
    saved = manifest.get("shared")
    if shared.writer_version != WRITER_VERSION or not isinstance(saved, dict):
        return shared
    if digest(saved) != manifest.get("shared_sha256") or saved == shared.raw:
        return shared
    pinned = parse_shared(saved, "run manifest")

    def without_writer(doc):
        rest = {key: value for key, value in doc.items() if key != "query_writer"}
        rest["placeholders"] = {
            key: value
            for key, value in rest.get("placeholders", {}).items()
            if key not in {"{{FACETS}}", "{{FACETS...}}"}
        }
        return rest

    if pinned.writer_version in WRITER_VERSIONS[:-1] and without_writer(
        saved
    ) == without_writer(shared.raw):
        return pinned
    return shared


def _november_baseline(directory, iset, profiles, qids):
    """Join published November search assignments to the selected live search arms."""
    archive = module_root() / NOVEMBER_REPORT
    if not (archive / "manifest.json").is_file():
        raise InsightError(
            "the November baseline requires the published November report"
        )
    source = read_json(archive / "manifest.json")
    shared = load_shared(directory)
    if source["set_sha256"] != iset.sha256 or source["shared_sha256"] != shared.sha256:
        raise InsightError(
            "the November baseline requires the published November set and shared profile"
        )
    # The base arm is the comparison when selected. A lone named variant can
    # also be paired with its published control.
    counterparts = {}
    for arm_id, profile in sorted(
        profiles.items(), key=lambda item: bool(item[1].variant)
    ):
        base = profile.raw.get("variant_of", arm_id)
        if profile.kind == "results" and base in source["profiles"]:
            counterparts.setdefault(base, arm_id)
    if not counterparts:
        raise InsightError("select at least one search arm from the November study")
    frozen = load_profiles(list(counterparts), directory=directory)
    run_date = date.fromisoformat(source["run_date"])
    arms, values, entries = {}, {}, {}
    for arm_id, profile in frozen.items():
        if profile.sha256 != source["profiles"][arm_id]["sha256"]:
            raise InsightError(
                f"baseline profile {arm_id} differs from the published November profile"
            )
        alias = f"{arm_id}.nov26"
        if alias in profiles:
            raise InsightError(f"live profile conflicts with baseline arm {alias}")
        arms[alias] = replace(profile, arm_id=alias)
        assigned = []
        for qid in qids:
            archived_cell = cell_path(archive, qid, arm_id)
            if not archived_cell.is_file():
                continue
            assigned.append(qid)
            writer_file = archive / "query-writer" / f"{qid}.json"
            writer = read_json(writer_file) if profile.needs_writer else None
            question = iset.question(qid)
            inputs = placeholders(
                question,
                profile,
                shared,
                run_date,
                writer=writer,
                extractor_model=source["extractor_model"],
            )
            if digest(request_body(profile, question, inputs)) != digest(
                read_json(archived_cell)["request"]["body"]
            ):
                raise InsightError(
                    f"baseline request {arm_id}/{qid} differs from the published request"
                )
            values[alias, qid] = inputs
        entries[alias] = {
            "live_arm": counterparts[arm_id],
            "questions": assigned,
            "inputs_sha256_by_question": {
                qid: digest(values[alias, qid]) for qid in assigned
            },
        }
    return arms, values, entries, run_date


def _manifest(
    run_dir,
    iset: InsightSet,
    shared: Shared,
    profiles,
    qids,
    run_date,
    extractor_model,
    not_run,
):
    path = run_dir / "manifest.json"
    if path.is_file():
        manifest = read_json(path)
        expected = LEGACY_RUN_VERSION if shared.legacy_content else RUN_VERSION
        if manifest.get("version", LEGACY_RUN_VERSION) != expected and not manifest.get(
            "topic"
        ):
            raise InsightError(
                "run method changed; start a new run to submit more cells"
            )
        if manifest["set_sha256"] != iset.sha256:
            raise InsightError(
                f"set {iset.set_id} changed since run {run_dir.name} began"
            )
        if manifest["shared_sha256"] != shared.sha256:
            raise InsightError(
                f"_shared.json changed since run {run_dir.name} began; start a new run"
            )
        if extractor_model and manifest.get("extractor_model") not in (
            None,
            extractor_model,
        ):
            raise InsightError(
                f"run {run_dir.name} pinned extractor {manifest['extractor_model']}"
            )
        hashes = {arm_id: p.sha256 for arm_id, p in profiles.items()}
        hashes.update(
            (arm_id, entry["sha256"])
            for arm_id, entry in not_run.items()
            if arm_id in manifest["profiles"]
        )
        for arm_id, sha256 in hashes.items():
            frozen = manifest["profiles"].get(arm_id)
            # A profile first recorded as gated can join only a new run.
            changed = (
                frozen["sha256"] != sha256
                if frozen
                else arm_id in manifest.get("not_run", {})
            )
            if changed:
                raise InsightError(
                    f"profile {arm_id} changed since run {run_dir.name} began; "
                    "start a new run"
                )
    else:
        manifest = {
            "version": LEGACY_RUN_VERSION if shared.legacy_content else RUN_VERSION,
            "run_id": run_dir.name,
            "set_id": iset.set_id,
            "set_sha256": iset.sha256,
            "shared_sha256": shared.sha256,
            "shared": shared.raw,
            "run_date": run_date.isoformat(),
            "created_at": now(),
            "writer_version": shared.writer_version,
            "questions": [],
            "profiles": {},
            "bench": dict(shared.bench),
        }
    manifest["extractor_model"] = manifest.get("extractor_model") or extractor_model
    manifest["questions"] = sorted(set(manifest["questions"]) | set(qids))
    for arm_id, profile in profiles.items():
        manifest["profiles"].setdefault(
            arm_id,
            {
                "sha256": profile.sha256,
                "profile": profile.raw,
                "unverified": profile.unverified,
            },
        )
    if not_run:
        manifest.setdefault("not_run", {}).update(not_run)
    if any(
        p.harness
        or p.max_resumes is not None
        or p.arm in ("gemini", "openai-responses", "xai-grok")
        for p in profiles.values()
    ):
        manifest.setdefault("bench", {}).setdefault(
            "native_method",
            "insight-native-v2"
            if manifest.get("version") in ("insight-run-v4", RUN_VERSION)
            else "insight-native-v1",
        )
    return manifest


def _check_other_run_holds(run_dir: Path, set_id: str) -> None:
    for path in sorted(run_dir.parent.glob("*/ledger.json")):
        other = path.parent
        if other.resolve() == run_dir.resolve():
            continue
        ledger = read_json(path)
        if ledger.get("pending") is None and ledger.get("unreconciled") is None:
            continue
        try:
            manifest = read_json(other / "manifest.json")
        except FileNotFoundError:
            raise InsightError(
                f"run {other.name} has a submission hold but no manifest.json"
            ) from None
        if manifest.get("set_id") == set_id and not manifest.get("topic"):
            raise InsightError(
                f"run {other.name} has a pending or unreconciled submission for {set_id}; "
                f"recover it with --run {other.name} before running {run_dir.name}"
            )


def plan_run(
    set_id: str | Path | InsightSet,
    *,
    arms: list[str] | None = None,
    question_ids: list[str] | None = None,
    max_usd: float | None = None,
    arm_max_usd: float | None = None,
    arm_cap_multiplier: float | None = None,
    max_model_calls: int | None = None,
    run_id: str | None = None,
    state_root: Path | None = None,
    today: date | None = None,
    extractor_model: str | None = None,
    set_root: Path | None = None,
    profile_dir: Path | None = None,
    baseline_profile_dir: Path | None = None,
    harness_auth: str | None = None,
    run_root: Path | None = None,
    completed_statuses: frozenset[str] = COMPLETE,
) -> dict[str, Any]:
    """Plan a catalog ID or explicit Path, without any calls or writes."""
    if isinstance(set_id, InsightSet):
        iset = set_id
    else:
        iset = (
            load_set_file(set_id)
            if isinstance(set_id, Path)
            else load_set(set_id, set_root)
        )
    set_id = iset.set_id
    shared = load_shared(profile_dir)
    every = load_profiles(arms, directory=profile_dir, include_pending=True)
    profiles = {k: p for k, p in every.items() if p.runnable}
    check_sponsor(iset, profiles)
    qids = list(dict.fromkeys(question_ids or [q["id"] for q in iset.questions]))
    for qid in qids:
        iset.question(qid)
    today_override = today
    today = today or datetime.now(UTC).date()
    run_id = run_id or default_run_id(set_id, today)
    run_dir = (run_root or runs_root(state_root)) / run_id
    _check_other_run_holds(run_dir, set_id)
    manifest_path = run_dir / "manifest.json"
    saved = read_json(manifest_path) if manifest_path.is_file() else {}
    ledger_path = run_dir / "ledger.json"
    reconciled = (
        read_json(ledger_path).get("reconciled", {}) if ledger_path.is_file() else {}
    )
    budget = saved.get("budget", {})
    max_usd = budget.get("max_usd", 25.0) if max_usd is None else max_usd
    if arm_max_usd is None and arm_cap_multiplier is None:
        arm_max_usd = budget.get("arm_max_usd")
        arm_cap_multiplier = budget.get("arm_cap_multiplier")
    if number(max_usd) is None or (
        arm_max_usd is not None and number(arm_max_usd) is None
    ):
        raise InsightError("spend caps must be finite non-negative numbers")
    if arm_cap_multiplier is not None and (
        arm_max_usd is not None
        or not math.isfinite(arm_cap_multiplier)
        or arm_cap_multiplier < 1
    ):
        raise InsightError(
            "--arm-cap-multiplier must be finite and at least 1, and excludes --arm-max-usd"
        )
    baseline_values, baseline_entries, baseline_date = {}, {}, None
    if baseline_profile_dir is not None:
        if saved and not saved.get("baseline"):
            raise InsightError("add the November baseline when creating a new run")
        frozen, baseline_values, baseline_entries, baseline_date = _november_baseline(
            baseline_profile_dir,
            iset,
            profiles,
            qids,
        )
        profiles.update(frozen)
    elif saved.get("baseline"):
        raise InsightError(
            "resuming a November comparison requires --baseline-profile-dir"
        )
    shared = _resume_shared(shared, saved)
    extractor_model = extractor_model or saved.get("extractor_model")
    cells = []
    auth_modes = {
        arm: _native_auth(profile, harness_auth) for arm, profile in profiles.items()
    }
    cell_estimates = {
        arm: variant_estimate(profile) if auth_modes[arm] == "api-key" else 0.0
        for arm, profile in profiles.items()
    }
    for arm, estimate in cell_estimates.items():
        if auth_modes[arm] == "api-key" and (number(estimate) is None or estimate <= 0):
            raise InsightError(
                f"{arm}: paid retrieval requires a finite positive estimate"
            )
    for arm_id, profile in profiles.items():
        for qid in qids:
            if arm_id in baseline_entries and (arm_id, qid) not in baseline_values:
                continue
            path = cell_path(run_dir, qid, arm_id)
            done = "unit_id" in reconciled.get(f"{qid}/{arm_id}", {}) or _completed(
                path, completed_statuses
            )
            cell = {
                "question_id": qid,
                "arm_id": arm_id,
                "done": done,
                "est_usd": 0.0 if done else cell_estimates[arm_id],
            }
            if profile.max_usd_per_question is not None:
                cell["max_usd"] = profile.max_usd_per_question
            cells.append(cell)
    est = {
        a: round(sum(c["est_usd"] for c in cells if c["arm_id"] == a), 4)
        for a in profiles
    }
    assignments = {
        arm: [cell["question_id"] for cell in cells if cell["arm_id"] == arm]
        for arm in profiles
    }
    assignments.update({arm: qids for arm, p in every.items() if p.terms_pending})
    previous = saved.get("assignments", {})
    if saved.get("topic"):
        # Topic runs assign every saved question to every pinned arm.
        previous = dict.fromkeys(saved["arms"], tuple(saved["questions"]))
    assigned = {
        arm: len(set(questions) | set(previous.get(arm, ())))
        for arm, questions in assignments.items()
    }
    caps = {
        a: float(arm_max_usd)
        if arm_max_usd is not None
        else round(max(2 * cell_estimates[a] * assigned[a], 0.05), 4)
        for a in profiles
    }
    if arm_cap_multiplier is not None:
        caps = {
            a: arm_cap_multiplier * cell_estimates[a] * assigned[a] for a in profiles
        }
    writer_questions = {
        c["question_id"]
        for c in cells
        if not c["done"]
        and c["arm_id"] not in baseline_entries
        and profiles[c["arm_id"]].needs_writer
    }
    followup_cells = [
        c for c in cells if not c["done"] and profiles[c["arm_id"]].followup
    ]
    if max_model_calls is None:
        # Budget for both writer attempts and one gap check per opted-in cell.
        all_qids = set(qids) | set(saved.get("questions", []))
        followup_arms = {a for a, p in profiles.items() if p.followup}
        followup_arms.update(
            a
            for a, p in saved.get("profiles", {}).items()
            if p.get("profile", {}).get("followup")
        )
        max_model_calls = (
            saved.get("max_model_calls")
            if saved.get("model_call_cap_explicit")
            else ((2 + len(followup_arms)) * len(all_qids))
        )
        explicit = bool(saved.get("model_call_cap_explicit"))
    else:
        explicit = True
    if type(max_model_calls) is not int or max_model_calls < 0:
        raise InsightError("max_model_calls must be a non-negative integer")
    return {
        "run_id": run_id,
        "run_dir": str(run_dir),
        "set_id": set_id,
        "set": iset,
        "shared": shared,
        "profiles": profiles,
        "auth_modes": auth_modes,
        "baseline": baseline_entries,
        "baseline_values": baseline_values,
        "baseline_date": baseline_date,
        "questions": qids,
        "assignments": assignments,
        "cells": cells,
        "today": today,
        "today_override": today_override,
        "run_date": date.fromisoformat(saved["run_date"]) if saved else today,
        "extractor_model": extractor_model,
        "completed_statuses": completed_statuses,
        "est_usd_by_arm": est,
        "est_usd_total": round(sum(est.values()), 4),
        "max_usd": float(max_usd),
        "budget": {
            "max_usd": float(max_usd),
            "arm_max_usd": arm_max_usd,
            "arm_cap_multiplier": arm_cap_multiplier,
        },
        "arm_caps_usd": caps,
        "max_model_calls": max_model_calls,
        "model_call_cap_explicit": explicit,
        "not_runnable": {k: p.not_runnable for k, p in every.items() if not p.runnable},
        "not_run": {
            k: {
                "status": VENDOR_TERMS_STATUS,
                "reason": p.not_runnable,
                "sha256": p.sha256,
                "terms_gate": p.raw["terms_gate"],
            }
            for k, p in every.items()
            if p.terms_pending
        },
        "unverified_fields": {
            k: p.unverified for k, p in profiles.items() if p.unverified
        },
        "query_writer_questions": [
            q
            for q in qids
            if q in writer_questions
            and not (run_dir / "query-writer" / f"{q}.json").is_file()
        ],
        "followup_cells": len(followup_cells),
    }


def dry_run_view(plan: Mapping[str, Any]) -> dict[str, Any]:
    keys = (
        "run_id",
        "run_dir",
        "set_id",
        "questions",
        "assignments",
        "est_usd_by_arm",
        "est_usd_total",
        "max_usd",
        "arm_caps_usd",
        "not_runnable",
        "unverified_fields",
        "query_writer_questions",
    )
    if plan["followup_cells"]:
        keys += ("followup_cells",)
    if (
        plan["followup_cells"]
        or plan["query_writer_questions"]
        or plan["model_call_cap_explicit"]
    ):
        keys += ("max_model_calls",)
    todo = [c for c in plan["cells"] if not c["done"]]
    baseline = plan.get("baseline", {})
    run_date = plan["run_date"]
    return {
        **{k: plan[k] for k in keys},
        "set_sha256": plan["set"].sha256,
        "shared_sha256": plan["shared"].sha256,
        "profile_sha256_by_arm": {
            arm: profile.sha256 for arm, profile in plan["profiles"].items()
        },
        "run_version": LEGACY_RUN_VERSION
        if plan["shared"].legacy_content
        else RUN_VERSION,
        "writer_version": plan["shared"].writer_version,
        "run_date": run_date.isoformat(),
        **(
            {
                "execution_blocked": f"November comparison calls are limited to {run_date} UTC"
            }
            if baseline and todo and plan["today"] != run_date
            else {}
        ),
        **(
            {
                "groups": {
                    label: {
                        arm: usd
                        for arm, usd in plan["est_usd_by_arm"].items()
                        if (arm in baseline) == frozen
                    }
                    for label, frozen in (("live", False), ("frozen 2026-11", True))
                }
            }
            if baseline
            else {}
        ),
        **({"not_run": plan["not_run"]} if plan.get("not_run") else {}),
        "fits_cap": plan["est_usd_total"] <= plan["max_usd"],
        "cells_planned": len(todo),
        "cells_done": len(plan["cells"]) - len(todo),
        "cells": todo,
    }


def run(
    plan: Mapping[str, Any] | Path,
    *,
    lock_wait_seconds: float = DEFAULT_LOCK_WAIT_SECONDS,
    **options: Any,
) -> dict[str, Any]:
    """Execute a prepared plan or plan and execute a set path with defaults."""
    if options.get("prepare_cell") is not None:
        if isinstance(plan, Path):
            plan = plan_run(plan)
        return _execute_plan(plan, **options)  # Topic already owns the run lock.
    if isinstance(plan, Path):
        iset = load_set_file(plan)
        run_id = default_run_id(iset.set_id, datetime.now(UTC).date())
        root = runs_root()
        with run_locks(root / run_id, iset.set_id, wait_seconds=lock_wait_seconds):
            return _execute_plan(
                plan_run(iset, run_id=run_id, run_root=root), **options
            )
    with run_locks(
        Path(plan["run_dir"]), plan["set_id"], wait_seconds=lock_wait_seconds
    ):
        _check_other_run_holds(Path(plan["run_dir"]), plan["set_id"])
        return _execute_plan(plan, **options)


def _execute_plan(
    plan: Mapping[str, Any],
    *,
    writer: Callable[[], Model] | None = None,
    transport: HttpTransport | None = None,
    resolver: CredentialResolver | None = None,
    wrap_transport: Callable[[HttpTransport], HttpTransport] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    progress: Callable[[str], None] | None = print,
    manifest_fields: Mapping[str, Any] | None = None,
    prepare_cell: Callable[
        [Profile, Mapping[str, Any]], tuple[Mapping[str, Any], int | None]
    ]
    | None = None,
    avoid_domains: tuple[str, ...] | None = None,
    private: bool = False,
    followup_model: GapModel | None = None,
    claude_broker_provider: str | None = None,
    collection_kernel=None,
) -> dict[str, Any]:
    """Execute with the caller holding the run and set locks."""
    if collection_kernel is None and any(
        not cell["done"]
        and plan["profiles"][cell["arm_id"]].harness == CLAUDE_CODE_SPEC.id
        and plan["auth_modes"][cell["arm_id"]] == "broker"
        for cell in plan["cells"]
    ):
        claude_broker_provider = broker_auth.require_claude_provider(
            claude_broker_provider
        )
    resolver = resolver or CredentialResolver()
    transport = LeasedTransport(
        transport or UrllibTransport(),
        None,
        getattr(resolver, "_host_environ", os.environ),
    )
    if wrap_transport is not None:
        transport = wrap_transport(transport)
    return _run_plan(
        plan,
        writer,
        transport,
        resolver,
        sleep,
        progress,
        manifest_fields,
        prepare_cell,
        avoid_domains,
        private,
        followup_model,
        claude_broker_provider,
        collection_kernel,
    )


@contextmanager
def run_locks(run_dir: Path, set_id: str | None, *, wait_seconds: float):
    if not math.isfinite(wait_seconds) or wait_seconds < 0:
        raise InsightError("--lock-wait-seconds must be finite and non-negative")
    run_dir = run_dir.resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + wait_seconds
    with _run_lock(run_dir, deadline=deadline):
        if set_id is None:
            # Grading waits for its own collector and has a separate tree lock.
            if not (run_dir / "manifest.json").is_file():
                raise InsightError(f"no insight run {run_dir.name!r} (missing manifest.json)")
            yield deadline
            return
        set_lock = run_dir.parent / ".locks" / digest(set_id)
        set_lock.mkdir(parents=True, exist_ok=True)
        with _run_lock(set_lock, label=f"set {set_id}", deadline=deadline):
            yield deadline


def _wait_for_lock(fd: int, label: str, busy_message: str, deadline: float) -> None:
    announced = False
    while True:
        try:
            flock(fd, LOCK_EX | LOCK_NB)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise InsightError(busy_message) from None
            if not announced:
                print(f"Waiting for {label} lock", file=sys.stderr, flush=True)
                announced = True
            time.sleep(min(0.1, remaining))


@contextmanager
def _run_lock(run_dir: Path, *, label: str | None = None, deadline: float = 0):
    fd = os.open(run_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        label = label or f"run {run_dir.name}"
        _wait_for_lock(
            fd, f"insight {label}", f"insight {label} is already active", deadline
        )
        yield
    finally:
        os.close(fd)


def reconcile_submission(run_dir: Path, cell: str, actual_usd: float) -> dict[str, Any]:
    """Record verified spend for an ambiguous cell without submitting it again."""
    with _run_lock(run_dir):
        manifest = read_json(run_dir / "manifest.json")
        if manifest.get("topic"):
            raise InsightError("topic runs use their own hold release command")
        path = run_dir / "ledger.json"
        if not path.is_file():
            raise InsightError("the run has no spend ledger")
        data = read_json(path)
        ledger = Ledger(
            path,
            max_usd=data["max_usd"],
            arm_caps=data["arm_caps"],
            persist_reservations=True,
            private=manifest.get("visibility") == "private",
        )
        return ledger.reconcile(cell, actual_usd)


def recover_topic_cells(plan, *, private: bool = False) -> list[str]:
    """Finish paid topic responses and settle their holds before the cap check."""
    run_dir = Path(plan["run_dir"])
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.is_file():
        return []
    version = read_json(manifest_path).get("version", LEGACY_RUN_VERSION)
    save_json = partial(write_json, private=private, durable=True)
    ledger = Ledger(
        run_dir / "ledger.json",
        max_usd=plan["max_usd"],
        arm_caps=plan["arm_caps_usd"],
        persist_reservations=True,
        private=private,
    )
    recovered = []

    def finish_pending():
        pending = ledger.pending
        arm_id, qid = pending["arm_id"], pending["question_id"]
        path = cell_path(run_dir, qid, arm_id)
        reservation_id = pending["reservation_id"]
        stage_id = pending.get("stage_id", reservation_id)
        record = read_json(path) if path.is_file() else {}
        if record.get("reservation_id") == reservation_id:
            discard_staged(path, stage_id)
        else:
            def publish(file, cell):
                save_json(file, {**cell, "reservation_id": reservation_id})

            record = finalize_staged(
                path, stage_id, publish,
                fallback={
                    **{key: value for key, value in pending.items() if key != "stage_id"},
                    "attempted": True,
                },
                private=private,
            )
        if record is None:
            # Preserve the topic's existing hold policy for requests with no saved reply.
            ledger.pending = None
            ledger._save()
            return
        cost = record["cost"]
        ledger.settle(
            arm_id, pending["cost"]["usd"], float(cost["usd"]),
            credits=cost.get("credits") if "credit_usd" in cost else None,
            reservation_id=reservation_id,
        )
        recovered.append(f"{qid}/{arm_id}")

    if ledger.pending is not None:
        finish_pending()
    # Old topic runs kept only an aggregate hold. Journal each legacy staged receipt
    # before publishing it so interrupted recovery is itself replayable.
    cells_dir = run_dir / "cells"
    suffixes = (f".{UNRESERVED}.cell.staged", f".{UNRESERVED}.body.staged")
    legacy = {
        (path.parent.name, path.name.removesuffix(suffix))
        for suffix in suffixes
        for path in cells_dir.glob(f"*/*{suffix}")
    }
    for qid, arm_id in sorted(legacy):
        profile = plan["profiles"].get(arm_id)
        if profile is None:
            logging.getLogger(__name__).warning(
                "Leaving staged topic response for %s/%s untouched because the arm is absent from the plan",
                qid, arm_id,
            )
            continue
        plan["set"].question(qid)
        ledger.pending = {
            "version": version,
            "arm_id": arm_id,
            "question_id": qid,
            "profile_sha256": profile.sha256,
            "reservation_id": uuid4().hex,
            "stage_id": UNRESERVED,
            "auth": "api-key",
            "auth_source": "api-key",
            "attempted": True,
            "cost": {"usd": variant_estimate(profile), "basis": "estimate"},
        }
        ledger._save()
        finish_pending()
    return recovered


def _run_plan(
    plan,
    writer,
    transport: HttpTransport,
    resolver: CredentialResolver,
    sleep,
    progress,
    manifest_fields,
    prepare_cell,
    avoid_domains,
    private,
    followup_model,
    claude_broker_provider,
    collection_kernel,
):
    save_json = partial(write_json, private=private, durable=True)
    run_dir = Path(plan["run_dir"])
    profiles: Mapping[str, Profile] = plan["profiles"]
    iset, shared = plan["set"], plan["shared"]
    manifest_path = run_dir / "manifest.json"
    model = None
    ledger = Ledger(
        run_dir / "ledger.json",
        max_usd=plan["max_usd"],
        arm_caps=plan["arm_caps_usd"],
        persist_reservations=True,
        private=private,
    )
    counts: dict[str, int] = {}
    units = None
    if collection_kernel is not None:
        from .collection_units import CollectionUnits, native_unit

        for cell in plan["cells"]:
            arm_id = cell["arm_id"]
            if not cell["done"] and native_unit(
                profiles[arm_id], plan["auth_modes"][arm_id]
            ):
                collection_kernel.require_class(profiles[arm_id].harness)
        if plan["query_writer_questions"]:
            collection_kernel.require_class("extractor")
        units = CollectionUnits(collection_kernel, run_dir, progress)

    def summary(stop=None):
        claude_calls = Counter(
            model.claude_calls_by_provider if model is not None else {}
        )
        exchange_by_arm: dict[str, dict[str, Any]] = {}
        firecrawl_search_by_arm: dict[str, dict[str, Any]] = {}
        for path in sorted((run_dir / "cells").glob("*/*.json")):
            cell = read_json(path)
            if prepare_cell is None and (
                provider := cell.get("claude_broker_provider")
            ):
                claude_calls[provider] += 1
            replies = (
                [call for round_ in rounds for call in round_]
                if (rounds := cell.get("search_rounds"))
                else [cell]
            )
            if facts := [
                reply["firecrawl_search"]
                for reply in replies
                if "firecrawl_search" in reply
            ]:
                totals = firecrawl_search_by_arm.setdefault(
                    cell["arm_id"],
                    {
                        "cells_with_additional_results": 0,
                        "additional_results": 0,
                        "cells_by_lane": Counter(),
                    },
                )
                extra_count = sum(reply.get("additional_results", 0) for reply in facts)
                totals["cells_with_additional_results"] += int(extra_count > 0)
                totals["additional_results"] += extra_count
                totals["cells_by_lane"].update(
                    sorted({reply["lane"] for reply in facts if "lane" in reply})
                )
            if not isinstance(exchange := cell.get("exchange"), Mapping):
                continue
            totals = exchange_by_arm.setdefault(
                cell["arm_id"],
                {
                    "paid_calls": 0,
                    "provider_credits": None,
                    "skipped_providers": Counter(),
                },
            )
            totals["paid_calls"] += number(exchange.get("paidCalls")) or 0
            if (credits := number(exchange.get("creditsUsed"))) is not None:
                totals["provider_credits"] = (totals["provider_credits"] or 0) + credits
                booked = number(_field(cell, "cost.credits"))
                if booked is not None and credits > booked:
                    logging.getLogger(__name__).warning(
                        "%s %s reports %g provider credits, above the %g credits booked",
                        cell["arm_id"], cell["question_id"], credits, booked,
                    )
            if isinstance(skipped_providers := exchange.get("skippedProviders"), list):
                totals["skipped_providers"].update(
                    skipped["provider"]
                    for skipped in skipped_providers
                    if isinstance(skipped, Mapping)
                    and isinstance(skipped.get("provider"), str)
                )
        stopped = ledger.unreconciled or stop
        return {
            "run_id": manifest["run_id"],
            "run_dir": str(run_dir),
            "status_counts": counts,
            "claude_calls_by_provider": dict(claude_calls),
            **(
                {"firecrawl_exchange_by_arm": exchange_by_arm}
                if exchange_by_arm
                else {}
            ),
            **(
                {"firecrawl_search_by_arm": firecrawl_search_by_arm}
                if firecrawl_search_by_arm
                else {}
            ),
            "archived_interrupted_cells": count_archived_cells(run_dir),
            **({"model_calls_used": model.calls} if model is not None else {}),
            "spent_usd": {k: round(v, 4) for k, v in ledger.spent.items()},
            "spent_usd_total": round(sum(ledger.spent.values()), 4),
            **({"not_run": manifest["not_run"]} if manifest.get("not_run") else {}),
            **({"stopped": stopped} if stopped else {}),
        }

    def marginal(cost):
        if prepare_cell is None:
            return float(cost.get("marginal_usd", cost["usd"]))
        return float(cost["usd"])

    def settle(record, estimate):
        cost = record["cost"]
        subscription = record.get("auth") == "subscription"
        usd = marginal(cost)
        held = None
        if (
            prepare_cell is None
            and not subscription
            and record.get("uncertain_submission")
        ):
            held = {
                "reason": "unreconciled_submission",
                "question_id": record["question_id"],
                "arm_id": record["arm_id"],
                "estimated_usd": usd,
            }
        ledger.settle(
            record["arm_id"],
            estimate,
            usd,
            credits=cost.get("credits") if "credit_usd" in cost else None,
            reservation_id=record.get("reservation_id"),
            subscription=subscription,
            unreconciled=held,
        )

    pending_unit = None
    if ledger.pending is not None:
        pending = ledger.pending
        path = cell_path(run_dir, pending["question_id"], pending["arm_id"])
        record = read_json(path) if path.is_file() else {}
        estimate = pending["cost"]["usd"]
        if record.get("reservation_id") == pending["reservation_id"]:
            discard_staged(path, pending["reservation_id"])
        elif (
            staged := finalize_staged(
                path,
                pending["reservation_id"],
                save_json,
                fallback=pending,  # A body that lost its receipt is attached to this.
                private=private,
            )
        ) is not None:
            record = staged  # The answer reached disk; finish it, never replace it.
        elif "unit_id" in pending:
            if units is None:
                raise InsightError(
                    "Resume the reserved cell with its collection kernel"
                )
            if not any(
                cell["question_id"] == pending["question_id"]
                and cell["arm_id"] == pending["arm_id"]
                for cell in plan["cells"]
            ):
                raise InsightError("The run selection must include the reserved cell")
            pending_unit = pending
        else:
            record = {
                **pending,
                "status": "error",
                "error_class": "interrupted_submission",
                "uncertain_submission": True,
            }
            if record.pop("submitted", None) is False:
                record.pop("uncertain_submission")
                record["error_class"] = "interrupted_before_submission"
                if record.get("auth") != "subscription":
                    record["cost"] = {**pending["cost"], "usd": 0.0, "basis": "none"}
            save_cell(path, record, save_json, private=private)
        if pending_unit is None:
            settle(record, estimate)

    if ledger.unreconciled:
        manifest = read_json(manifest_path)
        if prepare_cell is None:
            model = QueryModel(
                run_dir,
                writer,
                manifest.get("extractor_model"),
                plan["max_model_calls"],
            )
        return summary()
    if plan["query_writer_questions"] and writer is None and units is None:
        raise InsightError(
            "these profiles need the shared query-writer; pin --extractor-model"
        )
    if prepare_cell is not None and any(p.harness for p in profiles.values()):
        raise InsightError(
            "native CLI arms require the insight bench's per-question runner"
        )
    if plan.get("followup_cells") and followup_model is None and writer is None:
        raise InsightError(
            "followup requires the shared query model; pin --extractor-model"
        )
    if plan["est_usd_total"] > plan["max_usd"]:
        # Refuse rather than let whichever arms start first spend the budget:
        # a partial run would hand later arms fewer questions.
        raise InsightError(
            f"estimated ${plan['est_usd_total']:.2f} exceeds --max-usd "
            f"{plan['max_usd']:.2f}; raise the cap or narrow --arms/--questions"
        )
    baseline = plan.get("baseline", {})
    if baseline and prepare_cell is not None:
        raise InsightError(
            "the November baseline requires the insight bench's per-question runner"
        )
    if (
        any(p.query_variant for p in profiles.values())
        and shared.writer_version not in FACET_WRITERS
    ):
        raise InsightError("query variants require a run with writer-v2 or later")
    manifest = _manifest(
        run_dir,
        iset,
        shared,
        profiles,
        plan["questions"],
        plan["today"],
        plan["extractor_model"],
        plan.get("not_run", {}),
    )
    if manifest.get("version") == RUN_VERSION and prepare_cell is None:
        manifest["budget"] = plan["budget"]
        assignments = manifest.setdefault("assignments", {})
        for arm_id, question_ids in plan["assignments"].items():
            assignments[arm_id] = sorted(
                set(assignments.get(arm_id, ())) | set(question_ids)
            )
    auth_modes = plan["auth_modes"]
    for arm_id, profile in profiles.items():
        if not profile.harness:
            continue
        entry = manifest["profiles"][arm_id]
        mode = auth_modes[arm_id]
        if (
            "harness_auth" in entry
            or manifest.get("version") not in ("insight-run-v4", RUN_VERSION)
        ) and entry.get("harness_auth", "api-key") != mode:
            raise InsightError(f"harness auth for {arm_id} changed; start a new run")
        entry["harness_auth"] = mode
    if baseline:
        pinned = manifest.setdefault("baseline", {})
        for arm_id, entry in baseline.items():
            previous = pinned.get(arm_id, entry)
            existing = previous["inputs_sha256_by_question"]
            requested = entry["inputs_sha256_by_question"]
            if previous["live_arm"] != entry["live_arm"] or any(
                existing[qid] != requested[qid]
                for qid in existing.keys() & requested.keys()
            ):
                raise InsightError(
                    f"baseline inputs or counterpart for {arm_id} changed; start a new run"
                )
            # Keep the union of assignments when adding questions on resume.
            assignments = sorted(set(entry["questions"]) | set(previous["questions"]))
            pinned[arm_id] = {
                "live_arm": entry["live_arm"],
                "questions": assignments,
                "inputs_sha256_by_question": {**existing, **requested},
            }
    if prepare_cell is None or plan["query_writer_questions"]:
        manifest.update(
            max_model_calls=plan["max_model_calls"],
            model_call_cap_explicit=plan["model_call_cap_explicit"],
        )
        model = QueryModel(
            run_dir,
            writer,
            manifest["extractor_model"],
            plan["max_model_calls"],
            private=private,
        )
    if manifest_fields:
        manifest.update(manifest_fields)
    if prepare_cell is None and manifest.get("version") == RUN_VERSION:
        for _ in read_cells(run_dir, manifest):
            pass
    version = manifest.get("version", LEGACY_RUN_VERSION)
    run_date = date.fromisoformat(manifest["run_date"])

    def off_study_day():
        current_date = plan.get("today_override") or datetime.now(UTC).date()
        return bool(manifest.get("baseline")) and current_date != run_date

    def check_study_day():
        if off_study_day():
            raise InsightError(
                f"November comparison calls are limited to {run_date} UTC"
            )

    if pending_unit is None and any(not cell["done"] for cell in plan["cells"]):
        check_study_day()
    table = load_price_table()
    save_json(manifest_path, manifest)
    statuses = plan.get("completed_statuses", COMPLETE)
    if followup_model is None and model is not None:
        followup_model = model.gap
    invalid_questions = {}

    def save(record):
        arm_id, qid = record["arm_id"], record["question_id"]
        record["version"] = version
        record.setdefault(
            "auth", "api-key" if auth_modes[arm_id] == "api-key" else "subscription"
        )
        if record["auth"] == "subscription":
            record["cost"] = {"usd": 0.0, "basis": "subscription", "credits": 0.0}
        save_cell(cell_path(run_dir, qid, arm_id), record, save_json, private=private)
        counts[record["status"]] = counts.get(record["status"], 0) + 1
        if progress:
            progress(
                f"[{arm_id:<24}] {qid:<6} {record['status']:<12} "
                f"{record.get('latency_ms', 0):>9.0f}ms ${record['cost']['usd']:.4f}"
            )

    def save_writer_failure(arm_id, qid, error):
        save(
            {
                "version": RUN_VERSION,
                "arm_id": arm_id,
                "question_id": qid,
                "status": "failed",
                "error_class": "writer_invalid",
                # The final violation text, so a lost question stays diagnosable.
                "error": error,
                "cost": {"usd": 0.0, "basis": "none"},
            }
        )

    def archive_interrupted_cell(arm_id: str, qid: str) -> None:
        path = cell_path(run_dir, qid, arm_id)
        previous = read_json(path) if path.is_file() else {}
        if _interrupted_subscription(previous):
            archived = run_dir / "cell-history" / qid / arm_id
            write_json(
                archived / f"{digest(previous)}.json", previous, private=private, durable=True
            )
            path.unlink()

    prepared = {}
    if prepare_cell is not None:
        # Prepare serially so query caches and the model budget have a single writer.
        for cell in plan["cells"]:
            if not cell["done"]:
                arm_id, qid = cell["arm_id"], cell["question_id"]
                if _completed(cell_path(run_dir, qid, arm_id), statuses):
                    continue
                archive_interrupted_cell(arm_id, qid)
                try:
                    values, hit = prepare_cell(profiles[arm_id], iset.question(qid))
                except WriterReplyError as exc:
                    save_writer_failure(arm_id, qid, str(exc))
                    continue
                if hit is None:
                    prepared[arm_id, qid] = values
                else:
                    save(
                        {
                            "version": version,
                            "arm_id": arm_id,
                            "question_id": qid,
                            "status": "blocked_term",
                            "error_class": "never_send",
                            "term_index": hit,
                            "cost": {"usd": 0.0, "basis": "none"},
                        }
                    )

    def one(arm_id: str, qid: str, pending=None) -> dict | None:
        if prepare_cell is None:
            archive_interrupted_cell(arm_id, qid)
        profile, question = profiles[arm_id], iset.question(qid)
        auth_mode = auth_modes[arm_id]
        subscription = auth_mode != "api-key"
        identity = {
            "version": version,
            "arm_id": arm_id,
            "question_id": qid,
            "profile_sha256": profile.sha256,
            "auth": "subscription" if subscription else "api-key",
            "auth_source": auth_mode,
        }
        credit_price = profile.credit_price(table)
        estimate = 0.0 if subscription else variant_estimate(profile)
        cell_cap = profile.max_usd_per_question
        estimate_cost = (
            {"usd": 0.0, "basis": "subscription", "credits": 0.0}
            if subscription
            else {"usd": estimate, "basis": "estimate", **credit_price}
        )
        if prepare_cell is not None:
            values = prepared[arm_id, qid]
        elif arm_id in baseline:
            values = plan["baseline_values"][arm_id, qid]
        else:
            if profile.needs_writer and qid in invalid_questions:
                save_writer_failure(arm_id, qid, invalid_questions[qid])
                return
            written = run_dir / "query-writer" / f"{qid}.json"
            values = placeholders(
                question,
                profile,
                shared,
                run_date,
                writer=read_json(written) if written.is_file() else None,
                extractor_model=manifest["extractor_model"],
                freshness_date=plan.get("baseline_date"),
            )
        reservation = {
            **identity,
            "reservation_id": uuid4().hex,
            "cost": estimate_cost,
            "submitted": False,
        }
        cell_unit = None
        if (
            units is not None
            and native_unit(profile, auth_mode)
            and (pending is not None or cell_cap is None or estimate <= cell_cap + 1e-9)
        ):
            cell_unit = units.cell(
                profile,
                question,
                values,
                auth_mode,
                version == LEGACY_RUN_VERSION,
                pending["unit_id"] if pending else None,
            )
            reservation["unit_id"] = cell_unit[0]["unit_id"]
        if pending is not None:
            if cell_unit is None or pending["unit_id"] != reservation.get("unit_id"):
                raise InsightError(
                    "Resume the reserved cell with its original collection inputs"
                )
            reservation = pending
            estimate = pending["cost"]["usd"]
            replace_stale = (
                subscription and not off_study_day() and units.needs_new_ref(cell_unit)
            )
            if replace_stale:
                units.record_retired_cell(cell_unit)
            if replace_stale or (
                cell_unit[2] is None and reservation.get("submitted") is False
            ):
                ledger.settle(
                    arm_id,
                    estimate,
                    0,
                    reservation_id=reservation["reservation_id"],
                    subscription=subscription,
                )
                if off_study_day():
                    return
                return one(arm_id, qid)
        elif (
            cell_cap is not None and estimate > cell_cap + 1e-9
        ) or not ledger.reserve(arm_id, estimate, cell=reservation):
            save(
                {
                    **identity,
                    "status": "skipped_cap",
                    "error_class": "spend_cap",
                    "cost": {"usd": 0.0, "basis": "none", **credit_price},
                }
            )
            return
        possibly_billed = False
        attempted = False

        def track_submission(value):
            nonlocal attempted, possibly_billed
            if prepare_cell is None:
                reservation["submitted"] = value
                ledger._save()
            possibly_billed = value
            attempted = attempted or value

        def save_async_handle(handle):
            if prepare_cell is None:
                reservation["async_run_handle"] = handle
                ledger._save()

        def local_cell():
            try:
                record = execute_cell(
                    profile,
                    question,
                    values=values,
                    transport=transport,
                    resolver=resolver,
                    sleep=sleep,
                    avoid_domains=avoid_domains,
                    price_table=table,
                    study_date=run_date,
                    followup_model=followup_model,
                    bench=manifest.get("bench", shared.bench),
                    legacy_content=version == LEGACY_RUN_VERSION,
                    on_submission=track_submission,
                    on_async_handle=save_async_handle,
                    harness_auth=auth_mode,
                    claude_broker_provider=claude_broker_provider,
                )
            except Exception as exc:  # noqa: BLE001 - one bad cell must not end the run
                record = {
                    **(reservation if prepare_cell is None else identity),
                    "status": "error",
                    "error_class": f"runner_exception:{type(exc).__name__}",
                    "cost": estimate_cost
                    if possibly_billed
                    else {
                        "usd": 0.0,
                        "basis": "none",
                        **credit_price,
                    },
                }
                if possibly_billed:
                    record["uncertain_submission"] = True
                record.pop("submitted", None)
            return record

        if cell_unit is not None:
            def mark_admitted():
                if not reservation["submitted"]:
                    reservation["submitted"] = True
                    ledger._save()

            can_retry = subscription and not off_study_day()
            if reservation["submitted"] and cell_unit[2] is None and not can_retry:
                result, reply = {"status": "unknown"}, None
            else:
                result, reply = units.collect(
                    cell_unit,
                    retry_terminal=can_retry,
                    on_admitted=mark_admitted,
                )
            if reply is None:
                reason = result.get("reason")
                terminal_subscription = subscription
                if profile.harness == CODEX_SPEC.id:
                    bases = {row["billing_basis"] for row in result.get("usage", ())}
                    if "metered-api" in bases:
                        terminal_subscription = False
                    elif "subscription" in bases:
                        terminal_subscription = True
                if terminal_subscription and reason in {
                    "model_pin_mismatch",
                    "max_tokens_exhausted",
                    "max_output_tokens_exhausted",
                }:
                    record = {
                        **identity,
                        "reservation_id": reservation["reservation_id"],
                        "status": "failed",
                        "error_class": reason,
                        "attempted": True,
                        "date": datetime.now(UTC).date().isoformat(),
                        "unit_usage": result.get("usage"),
                        "auth": "subscription",
                        "auth_source": auth_mode if subscription else "broker",
                        "cost": {"usd": 0.0, "basis": "subscription", "credits": 0.0},
                    }
                    save(record)
                    settle(record, estimate)
                    return None
                if terminal_subscription:
                    ledger.settle(
                        arm_id,
                        estimate,
                        0,
                        reservation_id=reservation["reservation_id"],
                        subscription=True,
                    )
                else:
                    # A terminal unit may have reached the model without a
                    # usable receipt. Keep the same paid-submission hold.
                    estimated_spend = estimate if not subscription else variant_estimate(profile)
                    ledger.settle(
                        arm_id,
                        estimate,
                        estimated_spend,
                        reservation_id=reservation["reservation_id"],
                        unreconciled={
                            "reason": "unreconciled_submission",
                            "question_id": qid,
                            "arm_id": arm_id,
                            "estimated_usd": estimated_spend,
                            "unit_id": reservation["unit_id"],
                        },
                    )
                return {
                    "reason": "unit_" + result["status"],
                    **({"detail": reason} if reason else {}),
                    "arm_id": arm_id,
                    "question_id": qid,
                }
            record, attempted = reply["record"], reply["attempted"]
            if (
                record["arm_id"] != arm_id
                or record["question_id"] != qid
                or record["profile_sha256"] != profile.sha256
                or (
                    record["auth"] != identity["auth"]
                    and not (
                        profile.harness == CODEX_SPEC.id
                        and record["auth"] in {"api-key", "subscription"}
                    )
                )
            ):
                raise InsightError(
                    "Collection unit output does not match its reserved cell"
                )
            if record["auth"] != identity["auth"]:
                auth_mode = "api-key" if record["auth"] == "api-key" else "broker"
        else:
            record = local_cell()
        record["reservation_id"] = reservation["reservation_id"]
        if prepare_cell is None:
            record["auth_source"] = auth_mode
            record["attempted"] = attempted and record["status"] != "unavailable"
            if attempted:
                record.setdefault("date", datetime.now(UTC).date().isoformat())
        overshoot = ledger.overshoot(arm_id, marginal(record["cost"]), cell_cap)
        if overshoot:
            record["cost"]["overshoot_usd"] = overshoot
        save(record)
        settle(record, estimate)
        gap = record.get("gap_call") or {}
        if gap.get("status") == "worker_class_stopped":
            return {
                "reason": "worker_class_stopped",
                "arm_id": arm_id,
                "question_id": qid,
                "reset_at": gap["reset_at"],
            }
        if profile.pace_seconds:
            sleep(profile.pace_seconds)
        return None

    # Estimates are not upper bounds. Settle each cell before admitting the next
    # so unknown spend can cross a run or arm cap by at most one cell.
    todo = {
        (cell["arm_id"], cell["question_id"])
        for cell in plan["cells"]
        if not cell["done"]
        and "unit_id"
        not in ledger.reconciled.get(f"{cell['question_id']}/{cell['arm_id']}", {})
    }
    if pending_unit is not None:
        arm_id, qid = pending_unit["arm_id"], pending_unit["question_id"]
        stop = one(arm_id, qid, pending=pending_unit)
        if stop or ledger.unreconciled:
            return summary(stop)
        if off_study_day():
            if _completed(cell_path(run_dir, qid, arm_id), statuses):
                todo.discard((arm_id, qid))
            return summary(
                {"reason": "study_day_ended", "remaining_cells": len(todo)}
                if todo
                else None
            )
        todo.discard((arm_id, qid))

    writer_questions = list(plan["query_writer_questions"])
    if model is not None and model.active_writer is not None:
        active_qid = model.active_writer["question_id"]
        if (run_dir / "query-writer" / f"{active_qid}.json").is_file():
            model.set_active_writer(None)
        elif units is None or active_qid not in writer_questions:
            raise InsightError(
                "Resume the active query writer with its kernel and question"
            )
        else:
            writer_questions.remove(active_qid)
            writer_questions.insert(0, active_qid)
    for qid in writer_questions:
        path = run_dir / "query-writer" / f"{qid}.json"
        if path.is_file():
            continue  # The plan may predate a concurrent invocation that completed.
        check_study_day()
        failed_usage = path.with_suffix(".failed-usage.json")
        receipt = read_json(failed_usage) if failed_usage.is_file() else []
        legacy_active_writer = None
        if isinstance(receipt, list):
            if receipt and units is not None:
                legacy_active_writer = model.active_writer
            receipt = {"usage": receipt, "units": []}
        usage = receipt["usage"]

        def save_failed_usage():
            save_json(failed_usage, receipt if receipt["units"] else usage)

        def record_unmeasured_usage():
            if None not in usage:
                usage.append(None)
                save_failed_usage()

        try:
            if units is None:
                out = write_queries(model.planner(usage), shared, iset.question(qid))
            else:
                result, reply = units.writer(
                    shared, iset.question(qid), model, on_retired_usage=record_unmeasured_usage
                )
                if reply is None:
                    model.set_active_writer(None)
                if result.get("reason") == "max_calls_exhausted":
                    raise ModelCallLimit
                if reply is None:
                    return summary(
                        {"reason": "unit_" + result["status"], "question_id": qid}
                    )
                unit_id = model.active_writer["unit_id"]
                if legacy_active_writer and unit_id == legacy_active_writer["unit_id"]:
                    # Legacy rows cannot distinguish a recollection from new usage.
                    record_unmeasured_usage()
                for prior in receipt["units"]:
                    if prior["unit_id"] == unit_id:
                        prior["usage"] = result["usage"]
                        break
                else:
                    receipt["units"].append({"unit_id": unit_id, "usage": result["usage"]})
                if "writer_error" in reply:
                    raise WriterReplyError(reply["writer_error"])
                out = reply["written"]
        except ModelCallLimit:
            if usage:
                save_failed_usage()
            raise InsightError(
                "query writer reached --max-model-calls for this run"
            ) from None
        except WorkerClassStop as exc:
            if usage:
                save_failed_usage()
            return summary(
                {
                    "reason": "worker_class_stopped",
                    "question_id": qid,
                    "reset_at": exc.reset_at,
                    "detail": exc.reason,
                }
            )
        except WriterReplyError as exc:
            save_failed_usage()
            if units is not None:
                model.set_active_writer(None)
            invalid_questions[qid] = str(exc)
            continue
        except BaseException:
            if usage:
                save_failed_usage()
            raise
        save_json(
            path,
            {
                **out,
                "usage": failed_writer_usage_rows(receipt),
                "question_id": qid,
                "shared_sha256": shared.sha256,
                "model": reply["model"]
                if units is not None
                else {
                    "harness": getattr(model.model, "harness_id", None),
                    "model": getattr(model.model, "model_id", None)
                    or manifest["extractor_model"],
                    "reported_models": getattr(model.model, "reported_models", []),
                    **(
                        {"worker_class": name}
                        if (name := getattr(model.model, "worker_class", None))
                        else {}
                    ),
                },
            },
        )
        failed_usage.unlink(missing_ok=True)
        if units is not None:
            model.set_active_writer(None)

    for qid in plan["questions"]:
        for arm_id in profiles:
            key = arm_id, qid
            if (
                key in todo
                and (prepare_cell is None or key in prepared)
                and not _completed(cell_path(run_dir, qid, arm_id), statuses)
            ):
                check_study_day()
                stop = one(arm_id, qid)
                if stop or ledger.unreconciled:
                    return summary(stop)
    return summary()
