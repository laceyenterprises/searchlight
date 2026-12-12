"""Execute an insight run: every selected question on every arm, under a spend ledger.

A cell is one question on one arm. It sends the profile's exact body (polling
async research runs to completion, stopping one at its frozen timeout, and
running fetch post-steps), records the request, the raw response, cost and
latency, and writes one file. A rerun skips cells already ``ok`` or
deterministically ``failed``. Credentials come only from ``CredentialResolver``;
a resolved key fills the profile's header slot and is scrubbed from every file.

Before any arm runs, the shared query-writer runs once per question when a
selected profile asks for ``{{OBJECTIVE}}`` or ``{{KEYWORD_QUERIES}}``, and its
output is stored with the run.
"""

from __future__ import annotations

import copy
import errno
import json
import os
import socket
import ssl
import threading
import time
import urllib.error
from datetime import UTC, date, datetime
from fcntl import LOCK_EX, LOCK_NB, flock
from functools import partial
from http.client import IncompleteRead
from pathlib import Path
from statistics import median
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

from ..async_poll import is_valid_async_run_handle
from ..backoff import bounded_exponential_delay
from ..cost_model import PriceTable, load_price_table
from ..providers import (
    CredentialResolver,
    CredentialUnavailable,
    HttpResponse,
    HttpTransport,
    UrllibTransport,
    classify_http_status,
    http_error_body,
    is_timeout_error,
    make_provider,
)
from ..state import default_state_root
from .catalog import _KEY_SLOT, VENDOR_TERMS_STATUS, InsightError, InsightSet, Profile, Shared
from .catalog import (
    check_sponsor,
    load_profiles,
    load_set,
    load_set_file,
    load_shared,
    parse_profile,
    placeholders,
    render,
    request_body,
)
from .cost import (
    COUNTED_QUERIES,
    FREE_ALLOWANCE,
    billing_request,
    brave_event,
    number,
    price_usage,
    usage_evidence,
)

RUN_VERSION = "insight-run-v3"
ITEM_CHARS = 6000  # per-result returned text kept for extraction, the same for every arm
PAGE_CHARS = 20000  # per-page text from a fetch post-step
RAW_CHARS = 1_000_000
RETRY_CODES = frozenset({429, 500, 502, 503, 504})
COMPLETE = frozenset({"ok", "failed"})  # a rerun skips these; anything else is retried
Model = Callable[[Mapping[str, Any]], Mapping[str, Any]]


class RequestBlocked(Exception):
    """A transport policy refused to send a request."""


def now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def write_json(path: Path, data: Any, *, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{uuid4().hex}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600 if private else 0o666)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=1, sort_keys=True, ensure_ascii=False, default=str)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def runs_root(state_root: Path | None = None) -> Path:
    return (state_root or default_state_root()) / "insight" / "runs"


def resolve_run(run: str, state_root: Path | None = None) -> Path:
    path = Path(run)
    if not (path / "manifest.json").is_file():
        path = runs_root(state_root) / run
    if not (path / "manifest.json").is_file():
        raise InsightError(f"no insight run {run!r} (looked for {path}/manifest.json)")
    return path


def cell_path(run_dir: Path, qid: str, arm_id: str) -> Path:
    return run_dir / "cells" / qid / f"{arm_id}.json"


def _completed(path: Path, statuses: frozenset[str]) -> bool:
    if not path.is_file():
        return False
    record = read_json(path)
    return (
        record.get("status") in statuses
        or bool(record.get("uncertain_submission"))
        or bool(record.get("submission_accepted"))
        or (
            _field(record, "request.method") == "POST"
            and record.get("error_class") in {
                "poll_timeout", "timeout", "transport_error", "http_408", "http_504",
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
        self.spent: dict[str, float] = {k: float(v) for k, v in data.get("spent", {}).items()}
        self.credits: dict[str, float] = {k: float(v) for k, v in data.get("credits", {}).items()}
        self.reserved: dict[str, float] = (
            {k: float(v) for k, v in data.get("reserved", {}).items()}
            if persist_reservations
            else {}
        )
        self.pending = data.get("pending")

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
        write_json(self.path, data, private=self.private)

    def total(self) -> float:
        return sum(self.spent.values()) + sum(self.reserved.values())

    def reserve(
        self, arm: str, usd: float, *, cell: Mapping[str, Any] | None = None
    ) -> bool:
        with self._lock:
            arm_total = self.spent.get(arm, 0.0) + self.reserved.get(arm, 0.0) + usd
            if self.pending is not None or self.total() + usd > self.max_usd + 1e-9:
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
                raise InsightError(f"release amount must be positive and at most ${held:g} held for {arm}")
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
    ) -> None:
        with self._lock:
            if self.pending is not None:
                if self.pending["reservation_id"] != reservation_id:
                    raise InsightError("settlement does not match the pending cell")
                self.pending = None
            self.reserved[arm] = max(0.0, self.reserved.get(arm, 0.0) - reserved)
            self.spent[arm] = self.spent.get(arm, 0.0) + usd
            if credits is not None:
                self.credits[arm] = self.credits.get(arm, 0.0) + credits
            self._save()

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
    on_submission: Callable[[bool], None] | None = None,
) -> tuple[HttpResponse | None, str | None]:
    """Back off on transient GET failures and, when enabled, rejected POSTs."""
    url, body = request_target(method, url, body)
    retryable_codes = (
        RETRY_CODES if method == "GET" else {429} if method == "POST" and retry_post_429 else ()
    )
    response, error = None, None
    for attempt in range(retries + 1):
        try:
            if on_submission is not None:
                on_submission(True)
            response, error = transport.request(
                method, url, headers=headers, json_body=body, timeout_seconds=timeout
            ), None
        except urllib.error.HTTPError as exc:
            response, error = HttpResponse(exc.code, http_error_body(exc)), None
        except RequestBlocked:
            if on_submission is not None:
                on_submission(False)
            return None, "blocked_term"
        except (OSError, IncompleteRead) as exc:
            response = None
            cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            if isinstance(cause, (socket.gaierror, ConnectionRefusedError)):
                error = "pre_send_error"
                if on_submission is not None:
                    on_submission(False)
            else:
                error = "timeout" if is_timeout_error(exc) else "transport_error"
                # Certificate validation happens during connection setup. Other
                # TLS failures can also occur after a POST has been transmitted.
                if isinstance(cause, ssl.SSLCertVerificationError) or (
                    isinstance(cause, OSError)
                    and cause.errno in {errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN}
                ):
                    error = "pre_send_error"
                    if on_submission is not None:
                        on_submission(False)
        if response is not None and on_submission is not None:
            if 300 <= response.status_code < 500 and response.status_code != 408:
                on_submission(False)
        if response is not None and response.status_code not in retryable_codes:
            return response, None
        if response is None and method != "GET":
            return None, error
        if attempt < retries:
            if on_retry is not None:
                reason = (
                    f"http_{response.status_code}"
                    if response is not None
                    else error or "transport_error"
                )
                on_retry(attempt + 2, reason)
            sleep(bounded_exponential_delay(attempt, base_seconds=4.0, max_seconds=30.0))
    return response, error


# Persona search still uses the original transport helper name.
_send = send_http_request


def _field(body: Any, dotted: str) -> Any:
    for part in dotted.split("."):
        body = body.get(part) if isinstance(body, Mapping) else None
    return body


_ASYNC_GUARD_ERRORS = frozenset({
    "async_status_blocked_term", "async_stop_blocked_term", "async_result_blocked_term",
})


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


def _run_status(body):
    status = _field(body, "run.status") or _field(body, "status")
    return status if isinstance(status, str) else None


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
            on_retry=partial(trace, stage) if trace is not None else None,
        )
        if got is not None and observe is not None:
            observe(got.body, include_usage=stage != "stop" and got.status_code < 300)
        return got, error

    if state not in done:
        if state in poll["failed"]:
            return response, f"run_{state}", False
        if not is_valid_async_run_handle(handle):
            return first, "async_run_handle_missing", False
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
                    return response, "async_status_blocked_term", True
                return (got if got is not None and got.status_code < 300 else response), None, True
            sleep(poll["interval_seconds"])
            got, error = send("poll", "GET", poll["status_url"], 60.0)
            if error == "blocked_term":
                return response, "async_status_blocked_term", False
            if got is None or got.status_code >= 300:
                if (
                    got is not None
                    and got.status_code < 500
                    and got.status_code not in RETRY_CODES
                ):
                    return got, f"poll_http_{got.status_code}", False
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
            return got or first, error or f"result_http_{getattr(got, 'status_code', 'none')}", False
        return got, None, False
    return response, None, False


def _walk_items(body: Any) -> list[Mapping[str, Any]]:
    """Fallback for response shapes no adapter knows: any object with a web URL."""
    found: list[Mapping[str, Any]] = []
    stack = [body]
    while stack:
        node = stack.pop(0)
        if isinstance(node, Mapping):
            if str(node.get("url") or "").startswith("http"):
                found.append(node)
                continue
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return found


_TEXT_KEYS = ("snippet", "text", "content", "markdown", "full_content", "raw_content",
              "snippets", "excerpts", "description")
# A fetched page: the body before any excerpt view an adapter put in `snippet`.
_PAGE_KEYS = ("full_content", "raw_content", "markdown", "text", "content", *_TEXT_KEYS)


def _normalized(profile: Profile, body: Any) -> list[Mapping[str, Any]]:
    """Response records through the vendor adapter's own parser, else a generic walk."""
    adapter = make_provider("brave" if profile.credential == "brave-answers" else profile.credential)
    raw = [adapter._normalize_item(i) for i in adapter._extract_items(body)]
    if not any(str(i.get("url") or "").startswith("http") for i in raw):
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


def items_from(profile: Profile, body: Any) -> list[dict[str, Any]]:
    """The first ``top_k`` unique result URLs in returned order, at a common text budget."""
    items: dict[str, dict[str, Any]] = {}
    for item in _normalized(profile, body):
        url = str(item.get("url") or item.get("link") or "")
        if not url.startswith("http"):
            continue
        text = _text(item)
        if url in items:  # a multi-query or multi-section response repeats URLs
            if len(text) > items[url]["chars_delivered"]:
                items[url].update(text=text[:ITEM_CHARS], chars_delivered=len(text))
            continue
        items[url] = {"url": url, "title": str(item.get("title") or "")[:300],
                      "published": item.get("published_at") or item.get("publishedDate"),
                      "text": text[:ITEM_CHARS], "chars_delivered": len(text)}
    return list(items.values())[: profile.top_k]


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
    cells = [read_json(path) for path in sorted((run_dir / "cells").glob("*/*.json"))]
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
        if profile and old.get("basis") in {
            "measured",
            "estimate",
            FREE_ALLOWANCE,
            COUNTED_QUERIES,
        }:
            if isinstance(old.get("usage"), list):
                cost = price_usage(profile, old["usage"], old["billed_calls"], table)
            else:
                request = cell.get("request") or {}
                params = request.get("body") or profile.raw.get("params") or {}
                response = usage_evidence(cell.get("response"))
                call = {
                    "request": billing_request(
                        request.get("url", profile.endpoint), params
                    ),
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
                cost = price_usage(
                    profile, [call], 1 + int(has_missing_fetch and not rate), table
                )
                if old.get("basis") == "measured" and cost["basis"] == "estimate":
                    cost = {**old, **rate}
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


def _vendor_stop(profile, response, request):
    if profile.operation != "research":
        return None
    if profile.arm == "brave" and isinstance(response, str):
        progress = brave_event(response, "progress")
        iterations = number(progress.get("number_of_iterations"))
        limit = number(request.get("research_maximum_number_of_iterations"))
        if limit and iterations is not None and iterations >= limit:
            return {
                "reason": "iteration_limit_reached",
                "iterations": iterations,
                "limit": limit,
            }
        seconds = number(
            progress.get("elapsed_seconds", progress.get("elasped_seconds"))
        )
        limit = number(request.get("research_maximum_number_of_seconds"))
        if limit and seconds is not None and seconds >= limit:
            return {
                "reason": "time_limit_reached",
                "elapsed_seconds": seconds,
                "limit": limit,
            }
    status = _run_status(response)
    message = _field(response, "message")
    reason = next(
        (
            value
            for key in (
                "stopReason",
                "stopped_reason",
                "stop_reason",
                "incomplete_details.reason",
                "run.stopped_reason",
                "run.stop_reason",
            )
            if (value := _field(response, key))
        ),
        None,
    )
    if not reason and profile.arm == "firecrawl" and isinstance(message, str):
        words = message.casefold()
        if "credit" in words and any(
            s in words for s in ("exhaust", "limit", "budget")
        ):
            reason = "credit_limit_reached"
    if not reason and (
        _field(response, "partial") is True
        or _field(response, "partialSchemaValid") is True
    ):
        reason = "partial"
    if reason is not None or status:
        return {
            key: value
            for key, value in (
                ("reason", reason),
                ("status", status),
                ("message", message),
            )
            if value is not None
        }
    return None


def _post_steps(
    profile, items, values, transport, headers, sleep, cost_calls, observe, trace
) -> int:
    """Fetch the top results' pages: one batch call for {{TOP_K_URLS}}, else one per {{URL}}."""
    calls = 0
    for step in profile.post_steps:
        method, _, url = step["endpoint"].strip().rpartition(" ")
        targets = [i for i in items[: int(step.get("top_k") or 3)]
                   if not _skip(i["url"], step.get("skip_domains") or ())]
        batched = "{{TOP_K_URLS}}" in json.dumps(step["params"])
        for batch in ([targets] if batched else [[t] for t in targets]):
            if not batch:
                continue
            body = render(step["params"], {**values, "TOP_K_URLS": [t["url"] for t in batch],
                                           "URL": batch[0]["url"]})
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
            )
            if got is None or got.status_code != 429:
                calls += 1
            if got is not None:
                observe(got.body, include_usage=False)
            if got is None or got.status_code >= 300:
                for t in batch:
                    t["post_step"] = f"fetch_failed_{getattr(got, 'status_code', error)}"
                continue
            cost_calls.append(
                {
                    "request": billing_request(url, body),
                    "response": usage_evidence(got.body),
                }
            )
            fetched = _normalized(profile, got.body)
            pages = {str(p.get("url") or "").rstrip("/"): _text(p, _PAGE_KEYS) for p in fetched}
            for t in batch:
                text = pages.get(t["url"].rstrip("/"))
                if text is None and len(batch) == 1 and fetched:
                    text = _text(fetched[0], _PAGE_KEYS)  # a single-page response may omit the URL
                t["post_step"] = "fetched" if text else "fetch_empty"
                if text:
                    t["page_text"], t["page_chars_delivered"] = text[:PAGE_CHARS], len(text)
    return calls


def _headers(profile: Profile, secret: str) -> dict[str, str]:
    raw = profile.headers or {"Authorization": "Bearer <KEY>"}
    return {k: _KEY_SLOT.sub(lambda _: secret, str(v)) for k, v in raw.items()}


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
    price_table: PriceTable | None = None,
    on_submission: Callable[[bool], None] | None = None,
    on_async_handle: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    if profile.terms_pending:
        return {
            "version": RUN_VERSION, "arm_id": profile.arm_id, "question_id": question["id"],
            "status": VENDOR_TERMS_STATUS, "detail": profile.not_runnable,
            "cost": {"usd": 0.0, "basis": "none", "credits": 0.0},
        }
    if profile.credential == "gemini-platform":
        from .native import resolve_gemini_project

        profile = resolve_gemini_project(profile)
    body = request_body(profile, question, values)
    table = price_table or load_price_table()
    credit_price = profile.credit_price(table)
    record: dict[str, Any] = {
        "version": RUN_VERSION,
        "arm_id": profile.arm_id,
        "question_id": question["id"],
        "profile_sha256": profile.sha256,
        "date": datetime.now(UTC).date().isoformat(),
        "started_at": now(),
        "request": {
            "method": profile.method,
            "url": profile.endpoint,
            "headers": profile.headers,
            "body": body,
        },
        "cost": {"usd": 0.0, "basis": "none", "credits": 0.0, **credit_price},
    }
    try:
        secret, _ = resolver.resolve(profile.credential)
    except CredentialUnavailable as exc:
        return {**record, "status": "unavailable", "error_class": "missing_credential",
                "detail": str(exc)[:200]}
    if on_submission is not None and (profile.harness or profile.max_resumes is not None):
        # Native helpers manage their own multi-step submissions. Once entered,
        # an interrupt can leave paid work in flight.
        on_submission(True)
    if profile.harness:
        from .native import harness_cell

        return harness_cell(profile, record, secret=secret, clock=clock)
    headers = _headers(profile, secret)
    if profile.max_resumes is not None:
        from .native import anthropic_cell

        return anthropic_cell(
            profile, record, transport=transport, headers=headers, secret=secret, sleep=sleep, clock=clock,
        )
    native_http = profile.arm in ("openai-responses", "xai-grok", "gemini")
    retries, warnings = [], []
    receipt, vendor_stop = {}, None

    def trace(stage, attempt, reason):
        retries.append({"request": stage, "attempt": attempt, "reason": reason})

    def observe(payload, *, include_usage=True):
        nonlocal vendor_stop
        for reported in (_field(payload, "warnings"), _field(payload, "run.warnings")):
            for warning in (
                reported
                if isinstance(reported, list)
                else ([] if reported is None else [reported])
            ):
                if warning not in warnings:
                    warnings.append(warning)
        if include_usage:
            evidence = usage_evidence(payload)
            if "run" in evidence:
                evidence["run"] = {**receipt.get("run", {}), **evidence["run"]}
            receipt.update(evidence)
            stop = _vendor_stop(profile, payload, body)
            if stop is not None:
                vendor_stop = {**(vendor_stop or {}), **stop}

    t0 = clock()
    response, error = send_http_request(
        transport,
        profile.method,
        profile.endpoint,
        headers,
        body,
        timeout=180.0 if profile.poll else profile.timeout_seconds,
        sleep=sleep,
        on_retry=partial(trace, "submit"),
        retry_post_429=True,
        on_submission=on_submission,
    )
    status = (
        classify_http_status(response.status_code) if response is not None else error
    )
    handle = None
    if status == "ok" and profile.poll:
        handle = _run_handle(profile.poll, response.body)
        if on_async_handle is not None and is_valid_async_run_handle(handle) and secret not in handle:
            on_async_handle(handle)
    if response is not None:
        observe(response.body)
    # A lost POST response may hide a paid call.
    uncertain_submission = profile.method == "POST" and (
        error in {"timeout", "transport_error"}
        or (
            response is not None
            and (response.status_code >= 500 or response.status_code == 408)
        )
    )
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
            trace=trace,
        )
        record["submission_accepted"] = True
        if error in _ASYNC_GUARD_ERRORS:
            record["async_run_handle"] = handle
        elif is_valid_async_run_handle(handle):
            record["async_run_handle"] = handle
        status = "timeout" if error == "poll_timeout" else ("failed" if error else "ok")
    final = response.body if response is not None else None
    cost_calls, billed, items = (
        [{"request": billing_request(profile.endpoint, body), "response": receipt}],
        1,
        [],
    )
    if status == "ok" and profile.kind == "results":
        items = items_from(profile, final)
        if avoid_domains:
            items = [item for item in items if not _skip(item["url"], avoid_domains)]
        billed += _post_steps(
            profile,
            items,
            values,
            transport,
            headers,
            sleep,
            cost_calls,
            observe,
            trace,
        )
    notices = final.get("notices") if isinstance(final, Mapping) else None
    raw = json.dumps(final, default=str)
    redact_before_truncation = avoid_domains is not None or native_http
    redaction = json.dumps(secret)[1:-1] if redact_before_truncation else secret
    if redact_before_truncation and redaction:
        # Scrub before truncating a response and embedding it as a JSON string.
        raw = raw.replace(redaction, "<redacted:credential>")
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
        response=final if len(raw) <= RAW_CHARS else {"_truncated": raw[:RAW_CHARS]},
        retries=retries,
        warnings=warnings,
    )
    if vendor_stop is not None:
        record["vendor_stop"] = vendor_stop
    if uncertain_submission:
        record["uncertain_submission"] = True
    if accepted:
        record["cost"] = price_usage(profile, cost_calls, billed, table)
        if native_http and not uncertain_submission:
            from .native import http_metadata

            record.update(http_metadata(profile, final, str(values.get("RUN_DATE", record["date"])),
                                        record["cost"]))
    if avoid_domains:
        record["avoid_domains"] = list(avoid_domains)
        record["kind"] = profile.kind
    text = json.dumps(record, default=str)
    if redaction and redaction in text:
        record = json.loads(text.replace(redaction, "<redacted:credential>"))
    return record


# --------------------------------------------------------------------------
# The shared query-writer
# --------------------------------------------------------------------------


def write_queries(
    model: Model,
    shared: Shared,
    question: Mapping[str, Any],
    *,
    instruction: str = "",
    attempts: int = 2,
) -> dict[str, Any]:
    """One objective and 2-3 keyword queries, for the vendors whose docs prescribe them."""
    payload = {
        "instructions": shared.writer_prompt.replace("{{QUERY}}", str(question["text"]))
        + instruction,
        "response_contract": {"objective": "<string>", "keyword_queries": ["<string>"]},
    }
    error: Exception | None = None
    for _ in range(attempts):
        try:
            reply = model(copy.deepcopy(payload))
            objective = str(reply["objective"]).strip()
            queries = [str(q).strip()[:200] for q in reply["keyword_queries"] if str(q).strip()][:3]
            if objective and queries:
                return {"objective": objective[:5000], "keyword_queries": queries}
            error = ValueError("empty objective or keyword_queries")
        except (KeyError, TypeError, ValueError) as exc:
            error = exc
    raise InsightError(f"query-writer reply unusable for {question['id']}: {error}")


# --------------------------------------------------------------------------
# A run
# --------------------------------------------------------------------------


def _manifest(run_dir, iset: InsightSet, shared: Shared, profiles, qids, run_date, extractor_model,
              not_run):
    path = run_dir / "manifest.json"
    if path.is_file():
        manifest = read_json(path)
        if manifest["set_sha256"] != iset.sha256:
            raise InsightError(f"set {iset.set_id} changed since run {run_dir.name} began")
        if manifest["shared_sha256"] != shared.sha256:
            raise InsightError(f"_shared.json changed since run {run_dir.name} began; start a new run")
        if extractor_model and manifest.get("extractor_model") not in (None, extractor_model):
            raise InsightError(f"run {run_dir.name} pinned extractor {manifest['extractor_model']}")
        hashes = {arm_id: p.sha256 for arm_id, p in profiles.items()}
        hashes.update((arm_id, entry["sha256"]) for arm_id, entry in not_run.items()
                      if arm_id in manifest["profiles"])
        for arm_id, sha256 in hashes.items():
            frozen = manifest["profiles"].get(arm_id)
            # A profile first recorded as gated can join only a new run.
            changed = (frozen["sha256"] != sha256 if frozen
                       else arm_id in manifest.get("not_run", {}))
            if changed:
                raise InsightError(f"profile {arm_id} changed since run {run_dir.name} began; "
                                   "start a new run")
    else:
        manifest = {"version": RUN_VERSION, "run_id": run_dir.name, "set_id": iset.set_id,
                    "set_sha256": iset.sha256, "shared_sha256": shared.sha256,
                    "shared": shared.raw, "run_date": run_date.isoformat(), "created_at": now(),
                    "questions": [], "profiles": {},
                    "bench": {"item_chars": ITEM_CHARS, "page_chars": PAGE_CHARS}}
    manifest["extractor_model"] = manifest.get("extractor_model") or extractor_model
    manifest["questions"] = sorted(set(manifest["questions"]) | set(qids))
    for arm_id, profile in profiles.items():
        manifest["profiles"].setdefault(arm_id, {"sha256": profile.sha256, "profile": profile.raw,
                                                 "unverified": profile.unverified})
    if not_run:
        manifest.setdefault("not_run", {}).update(not_run)
    if any(p.harness or p.max_resumes is not None or p.arm in ("gemini", "openai-responses", "xai-grok")
           for p in profiles.values()):
        manifest.setdefault("bench", {})["native_method"] = "insight-native-v1"
    return manifest


def plan_run(
    set_id: str | Path | InsightSet,
    *,
    arms: list[str] | None = None,
    question_ids: list[str] | None = None,
    max_usd: float = 25.0,
    arm_max_usd: float | None = None,
    run_id: str | None = None,
    state_root: Path | None = None,
    today: date | None = None,
    extractor_model: str | None = None,
    set_root: Path | None = None,
    profile_dir: Path | None = None,
    run_root: Path | None = None,
    completed_statuses: frozenset[str] = COMPLETE,
) -> dict[str, Any]:
    """Plan a catalog ID or explicit Path, without any calls or writes."""
    if number(max_usd) is None or (
        arm_max_usd is not None and number(arm_max_usd) is None
    ):
        raise InsightError("spend caps must be finite non-negative numbers")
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
    qids = question_ids or [q["id"] for q in iset.questions]
    for qid in qids:
        iset.question(qid)
    today = today or datetime.now(UTC).date()
    run_id = run_id or f"{set_id}-{today:%Y%m%d}"
    run_dir = (run_root or runs_root(state_root)) / run_id
    cells = []
    for arm_id, profile in profiles.items():
        for qid in qids:
            path = cell_path(run_dir, qid, arm_id)
            done = _completed(path, completed_statuses)
            cell = {
                "question_id": qid,
                "arm_id": arm_id,
                "done": done,
                "est_usd": 0.0 if done else profile.est_cost_usd,
            }
            if profile.max_usd_per_question is not None:
                cell["max_usd"] = profile.max_usd_per_question
            cells.append(cell)
    est = {a: round(sum(c["est_usd"] for c in cells if c["arm_id"] == a), 4) for a in profiles}
    caps = {a: float(arm_max_usd) if arm_max_usd is not None
            else round(max(2 * profiles[a].est_cost_usd * len(qids), 0.05), 4) for a in profiles}
    needs_writer = any(p.needs_writer for p in profiles.values())
    return {
        "run_id": run_id, "run_dir": str(run_dir), "set_id": set_id, "set": iset, "shared": shared,
        "profiles": profiles, "questions": qids, "cells": cells, "today": today,
        "extractor_model": extractor_model, "completed_statuses": completed_statuses,
        "est_usd_by_arm": est, "est_usd_total": round(sum(est.values()), 4),
        "max_usd": float(max_usd), "arm_caps_usd": caps,
        "not_runnable": {k: p.not_runnable for k, p in every.items() if not p.runnable},
        "not_run": {
            k: {"status": VENDOR_TERMS_STATUS, "reason": p.not_runnable,
                "sha256": p.sha256, "terms_gate": p.raw["terms_gate"]}
            for k, p in every.items() if p.terms_pending
        },
        "unverified_fields": {k: p.unverified for k, p in profiles.items() if p.unverified},
        "query_writer_questions": [q for q in qids if needs_writer
                                   and not (run_dir / "query-writer" / f"{q}.json").is_file()],
    }


def dry_run_view(plan: Mapping[str, Any]) -> dict[str, Any]:
    keys = ("run_id", "run_dir", "set_id", "questions", "est_usd_by_arm", "est_usd_total", "max_usd",
            "arm_caps_usd", "not_runnable", "unverified_fields", "query_writer_questions")
    todo = [c for c in plan["cells"] if not c["done"]]
    return {**{k: plan[k] for k in keys},
            **({"not_run": plan["not_run"]} if plan.get("not_run") else {}),
            "fits_cap": plan["est_usd_total"] <= plan["max_usd"],
            "cells_planned": len(todo), "cells_done": len(plan["cells"]) - len(todo), "cells": todo}


def run(
    plan: Mapping[str, Any] | Path,
    *,
    writer: Callable[[], Model] | None = None,
    transport: HttpTransport | None = None,
    resolver: CredentialResolver | None = None,
    sleep: Callable[[float], None] = time.sleep,
    progress: Callable[[str], None] | None = print,
    manifest_fields: Mapping[str, Any] | None = None,
    prepare_cell: Callable[
        [Profile, Mapping[str, Any]], tuple[Mapping[str, Any], int | None]
    ]
    | None = None,
    avoid_domains: tuple[str, ...] | None = None,
    private: bool = False,
) -> dict[str, Any]:
    """Execute a prepared plan or plan and execute a set path with defaults."""
    if isinstance(plan, Path):
        plan = plan_run(plan)
    execute = partial(
        _run_plan,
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
    )
    if prepare_cell is not None:
        return execute()  # The topic runner already owns the run directory lock.
    run_dir = Path(plan["run_dir"])
    run_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(run_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            flock(fd, LOCK_EX | LOCK_NB)
        except BlockingIOError:
            raise InsightError(
                f"insight run {plan['run_id']} is already active"
            ) from None
        return execute()
    finally:
        os.close(fd)


def _run_plan(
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
):
    save_json = partial(write_json, private=private)
    run_dir = Path(plan["run_dir"])
    profiles: Mapping[str, Profile] = plan["profiles"]
    iset, shared = plan["set"], plan["shared"]
    if plan["est_usd_total"] > plan["max_usd"]:
        # Refuse rather than let whichever arms start first spend the budget:
        # a partial run would hand later arms fewer questions.
        raise InsightError(f"estimated ${plan['est_usd_total']:.2f} exceeds --max-usd "
                           f"{plan['max_usd']:.2f}; raise the cap or narrow --arms/--questions")
    if plan["query_writer_questions"] and writer is None:
        raise InsightError("these profiles need the shared query-writer; pin --extractor-model")
    if prepare_cell is not None and any(p.harness for p in profiles.values()):
        raise InsightError("native CLI arms require the insight bench's per-question runner")
    manifest = _manifest(run_dir, iset, shared, profiles, plan["questions"], plan["today"],
                         plan["extractor_model"], plan.get("not_run", {}))
    if manifest_fields:
        manifest.update(manifest_fields)
    save_json(run_dir / "manifest.json", manifest)
    run_date = date.fromisoformat(manifest["run_date"])
    if plan["query_writer_questions"]:
        model = writer()
        for qid in plan["query_writer_questions"]:
            out = write_queries(model, shared, iset.question(qid))
            save_json(run_dir / "query-writer" / f"{qid}.json", {
                **out, "question_id": qid, "shared_sha256": shared.sha256,
                "model": {"harness": getattr(model, "harness_id", None),
                          "model": getattr(model, "model_id", None) or manifest["extractor_model"]}})
    transport = transport or UrllibTransport()
    resolver = resolver or CredentialResolver()
    table = load_price_table()
    statuses = plan.get("completed_statuses", COMPLETE)
    ledger = Ledger(
        run_dir / "ledger.json",
        max_usd=plan["max_usd"],
        arm_caps=plan["arm_caps_usd"],
        persist_reservations=True,
        private=private,
    )
    counts: dict[str, int] = {}

    def settle(record, estimate):
        cost = record["cost"]
        ledger.settle(
            record["arm_id"],
            estimate,
            float(cost["usd"]),
            credits=cost.get("credits") if "credit_usd" in cost else None,
            reservation_id=record.get("reservation_id"),
        )

    if ledger.pending is not None:
        pending = ledger.pending
        path = cell_path(run_dir, pending["question_id"], pending["arm_id"])
        record = read_json(path) if path.is_file() else {}
        estimate = pending["cost"]["usd"]
        if record.get("reservation_id") != pending["reservation_id"]:
            record = {
                **pending,
                "status": "error",
                "error_class": "interrupted_submission",
                "uncertain_submission": True,
            }
            if record.pop("submitted", None) is False:
                record.pop("uncertain_submission")
                record["error_class"] = "interrupted_before_submission"
                record["cost"] = {**pending["cost"], "usd": 0.0, "basis": "none"}
            save_json(path, record)
        settle(record, estimate)

    def save(record):
        arm_id, qid = record["arm_id"], record["question_id"]
        save_json(cell_path(run_dir, qid, arm_id), record)
        counts[record["status"]] = counts.get(record["status"], 0) + 1
        if progress:
            progress(
                f"[{arm_id:<24}] {qid:<6} {record['status']:<12} "
                f"{record.get('latency_ms', 0):>9.0f}ms ${record['cost']['usd']:.4f}"
            )

    prepared = {}
    if prepare_cell is not None:
        # Prepare serially so query caches and the model budget have a single writer.
        for cell in plan["cells"]:
            if not cell["done"]:
                arm_id, qid = cell["arm_id"], cell["question_id"]
                if _completed(cell_path(run_dir, qid, arm_id), statuses):
                    continue
                values, hit = prepare_cell(profiles[arm_id], iset.question(qid))
                if hit is None:
                    prepared[arm_id, qid] = values
                else:
                    save(
                        {
                            "version": RUN_VERSION,
                            "arm_id": arm_id,
                            "question_id": qid,
                            "status": "blocked_term",
                            "error_class": "never_send",
                            "term_index": hit,
                            "cost": {"usd": 0.0, "basis": "none"},
                        }
                    )

    def one(arm_id: str, qid: str) -> None:
        profile, question = profiles[arm_id], iset.question(qid)
        identity = {"version": RUN_VERSION, "arm_id": arm_id, "question_id": qid}
        credit_price = profile.credit_price(table)
        estimate, cell_cap = profile.est_cost_usd, profile.max_usd_per_question
        estimate_cost = {"usd": estimate, "basis": "estimate", **credit_price}
        if prepare_cell is not None:
            values = prepared[arm_id, qid]
        else:
            written = run_dir / "query-writer" / f"{qid}.json"
            values = placeholders(
                question,
                profile,
                shared,
                run_date,
                writer=read_json(written) if written.is_file() else None,
                extractor_model=manifest["extractor_model"],
            )
        reservation = None
        if prepare_cell is None:
            reservation = {**identity, "reservation_id": uuid4().hex, "cost": estimate_cost}
            reservation["submitted"] = False
        if (cell_cap is not None and estimate > cell_cap + 1e-9) or not ledger.reserve(
            arm_id, estimate, cell=reservation
        ):
            save({
                **identity, "status": "skipped_cap", "error_class": "spend_cap",
                "cost": {"usd": 0.0, "basis": "none", **credit_price},
            })
            return
        possibly_billed = False

        def track_submission(value):
            nonlocal possibly_billed
            if reservation is not None:
                reservation["submitted"] = value
                ledger._save()
            possibly_billed = value

        def save_async_handle(handle):
            if reservation is not None:
                reservation["async_run_handle"] = handle
                ledger._save()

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
                on_submission=track_submission,
                on_async_handle=save_async_handle,
            )
        except Exception as exc:  # noqa: BLE001 - one bad cell must not end the run
            record = {
                **(reservation or identity),
                "status": "error",
                "error_class": f"runner_exception:{type(exc).__name__}",
                "cost": estimate_cost if possibly_billed else {
                    "usd": 0.0, "basis": "none", **credit_price,
                },
            }
            if profile.method == "POST" and possibly_billed:
                record["uncertain_submission"] = True
            record.pop("submitted", None)
        if reservation:
            record["reservation_id"] = reservation["reservation_id"]
        overshoot = ledger.overshoot(arm_id, record["cost"]["usd"], cell_cap)
        if overshoot:
            record["cost"]["overshoot_usd"] = overshoot
        save(record)
        settle(record, estimate)
        if profile.pace_seconds:
            sleep(profile.pace_seconds)

    # Estimates are not upper bounds. Settle each cell before admitting the next
    # so unknown spend can cross a run or arm cap by at most one cell.
    todo = {
        (cell["arm_id"], cell["question_id"])
        for cell in plan["cells"]
        if not cell["done"]
    }
    for qid in plan["questions"]:
        for arm_id in profiles:
            key = arm_id, qid
            if (
                key in todo
                and (prepare_cell is None or key in prepared)
                and not _completed(cell_path(run_dir, qid, arm_id), statuses)
            ):
                one(arm_id, qid)
    return {"run_id": manifest["run_id"], "run_dir": str(run_dir), "status_counts": counts,
            "spent_usd": {k: round(v, 4) for k, v in ledger.spent.items()},
            "spent_usd_total": round(sum(ledger.spent.values()), 4),
            **({"not_run": manifest["not_run"]} if manifest.get("not_run") else {})}
