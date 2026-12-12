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
import os
import re
import threading
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime
from functools import cached_property, partial
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

from yaml import YAMLError

from ..async_poll import is_valid_async_run_handle
from ..backoff import bounded_exponential_delay
from ..bakeoff_report import _priceable_usage
from ..cost_model import PriceTableError, load_price_table, model_cost
from ..meter_pricing import measured_spend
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
    digest,
    load_profiles,
    load_set,
    load_set_file,
    load_shared,
    parse_shared,
    placeholders,
    render,
    request_body,
)
from .queries import (
    GAP_CALL_ESTIMATE_USD,
    WRITER_VERSION,
    GapModel,
    Model as Model,
    WriterReplyError,
    retrieve_rounds,
    variant_estimate,
    write_queries as write_queries,
)

RUN_VERSION = "insight-run-v3"
ITEM_CHARS = 6000  # per-result returned text kept for extraction, the same for every arm
PAGE_CHARS = 20000  # per-page text from a fetch post-step
RAW_CHARS = 1_000_000
RETRY_CODES = frozenset({429, 500, 502, 503, 504})
COMPLETE = frozenset({"ok", "failed"})  # a rerun skips these; anything else is retried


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


class ModelCallLimit(RuntimeError):
    """The run has used its model-call allowance."""


class QueryModel:
    """Share and persist one model-call allowance for writing and gap checks."""

    def __init__(self, run_dir, writer, model_id, limit, *, private=False):
        self.path = run_dir / "model-calls.json"
        self.calls = read_json(self.path)["calls"] if self.path.is_file() else 0
        self.writer, self.model_id, self.limit, self.private = (
            writer,
            model_id,
            limit,
            private,
        )
        self.model = None
        self.lock = threading.Lock()

    def _call(self, payload):
        if self.calls >= self.limit:
            raise ModelCallLimit
        if self.writer is None:
            raise InsightError("a query model is required")
        if self.model is None:
            self.model = self.writer()
        self.calls += 1
        write_json(self.path, {"calls": self.calls}, private=self.private)
        return self.model(payload)

    def __call__(self, payload):
        with self.lock:
            return self._call(payload)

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
            except Exception as exc:
                # A failed gap check still leaves round-one evidence.
                reply = None
                call.update(status="model_error", error_class=type(exc).__name__)
            call["model_calls"] = self.calls - before
            if call["model_calls"]:
                usage = getattr(self.model, "usage", None)
                call["usage"] = usage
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
                    call["cost"] = {"usd": None, "basis": "unknown", "reason": "pricing_error"}
            return reply, call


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

    def _save(self) -> None:
        data = {"spent": self.spent, "max_usd": self.max_usd, "arm_caps": self.arm_caps}
        if self.credits:
            data["credits"] = self.credits
        if self.persist_reservations:
            data["reserved"] = {
                arm: usd for arm, usd in self.reserved.items() if usd > 1e-9
            }
        write_json(self.path, data, private=self.private)

    def total(self) -> float:
        return sum(self.spent.values()) + sum(self.reserved.values())

    def reserve(self, arm: str, usd: float) -> bool:
        with self._lock:
            arm_total = self.spent.get(arm, 0.0) + self.reserved.get(arm, 0.0) + usd
            if self.total() + usd > self.max_usd + 1e-9:
                return False
            if arm_total > self.arm_caps.get(arm, self.max_usd) + 1e-9:
                return False
            self.reserved[arm] = self.reserved.get(arm, 0.0) + usd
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

    def settle(self, arm: str, reserved: float, usd: float, *, credits: float | None = None) -> None:
        with self._lock:
            self.reserved[arm] = max(0.0, self.reserved.get(arm, 0.0) - reserved)
            self.spent[arm] = self.spent.get(arm, 0.0) + usd
            if credits is not None:
                self.credits[arm] = self.credits.get(arm, 0.0) + credits
            self._save()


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
) -> tuple[HttpResponse | None, str | None]:
    """Send a request with optional backoff on transient HTTP and transport errors."""
    url, body = request_target(method, url, body)
    response, error = None, None
    for attempt in range(retries + 1):
        try:
            response, error = transport.request(
                method, url, headers=headers, json_body=body, timeout_seconds=timeout
            ), None
        except urllib.error.HTTPError as exc:
            response, error = HttpResponse(exc.code, http_error_body(exc)), None
        except RequestBlocked:
            return None, "blocked_term"
        except OSError as exc:
            response, error = (
                None,
                ("timeout" if is_timeout_error(exc) else "transport_error"),
            )
        if response is not None and response.status_code not in RETRY_CODES:
            return response, None
        if attempt < retries:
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
    return next((_field(body, name) for name in names if _field(body, name)), None)


def _poll(profile, first, transport, headers, deadline, sleep, clock):
    """Poll an accepted run. Returns (final response, error class, stopped at timeout)."""
    poll = profile.poll
    state = _field(first.body, "status")
    handle = _run_handle(poll, first.body)
    response = first

    def url(template: str) -> str:
        return template.replace("{" + poll["id_name"] + "}", str(handle))

    if state not in poll["done"]:
        if not is_valid_async_run_handle(handle):
            return first, "async_run_handle_missing", False
        while state not in poll["done"]:
            if clock() >= deadline:
                if not poll.get("stop"):
                    return response, "poll_timeout", False
                # The frozen budget is spent: stop the run and keep what it gathered.
                method, stop_url = poll["stop"]
                _, stop_error = send_http_request(
                    transport,
                    method,
                    url(stop_url),
                    headers,
                    {},
                    timeout=60.0,
                    sleep=sleep,
                )
                if stop_error == "blocked_term":
                    return response, "async_stop_blocked_term", False
                got, error = send_http_request(
                    transport,
                    "GET",
                    url(poll["status_url"]),
                    headers,
                    None,
                    timeout=60.0,
                    sleep=sleep,
                )
                if error == "blocked_term":
                    return response, "async_status_blocked_term", True
                return (got if got is not None and got.status_code < 300 else response), None, True
            sleep(poll["interval_seconds"])
            got, error = send_http_request(
                transport,
                "GET",
                url(poll["status_url"]),
                headers,
                None,
                timeout=60.0,
                sleep=sleep,
            )
            if error == "blocked_term":
                return response, "async_status_blocked_term", False
            if got is None or got.status_code >= 300:
                if got is not None and got.status_code < 500:
                    return got, f"poll_http_{got.status_code}", False
                continue
            response, state = got, _field(got.body, "status")
            if state in poll["failed"]:
                return response, f"run_{state}", False
    if poll.get("result_url") and handle:
        got, error = send_http_request(
            transport,
            "GET",
            url(poll["result_url"]),
            headers,
            None,
            timeout=120.0,
            sleep=sleep,
        )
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


_STREAMED_COST = re.compile(r'\\?"X-Request-Total-Cost\\?": ?([0-9.]+)')


def _cost(profile: Profile, bodies: list[Any], billed_calls: int) -> dict[str, Any]:
    usd, credits, measured = 0.0, 0.0, 0
    for body in bodies:
        # Brave Answers streams its bill in a <usage> block (X-Request-Total-Cost, USD).
        streamed = _STREAMED_COST.findall(body) if isinstance(body, str) else []
        if streamed:
            usd += float(streamed[-1])
            measured += 1
            continue
        spend = measured_spend([body])
        if "provider_cost" in spend:
            usd += float(spend["provider_cost"]["total"])
            measured += 1
        elif "provider_units" in spend and profile.usd_per_credit is not None:
            credits += float(spend["provider_units"]["credits_used"])
            measured += 1
    usd += credits * (profile.usd_per_credit or 0.0)
    if measured < billed_calls:
        # Any unpriced call makes the whole cell an estimate; never below the profile's.
        return {"usd": max(usd, profile.est_cost_usd), "basis": "estimate", "credits": credits}
    return {"usd": usd, "basis": "measured", "credits": credits}


def _post_steps(profile, items, values, transport, headers, sleep, cost_bodies) -> int:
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
            )
            calls += 1
            if got is None or got.status_code >= 300:
                for t in batch:
                    t["post_step"] = f"fetch_failed_{getattr(got, 'status_code', error)}"
                continue
            cost_bodies.append(got.body)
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
    followup_model: GapModel | None = None,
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
        )
    body = request_body(profile, question, values)
    record: dict[str, Any] = {
        "version": RUN_VERSION, "arm_id": profile.arm_id, "question_id": question["id"],
        "profile_sha256": profile.sha256, "date": datetime.now(UTC).date().isoformat(),
        "started_at": now(),
        "request": {"method": profile.method, "url": profile.endpoint, "headers": profile.headers,
                    "body": body},
        "cost": {"usd": 0.0, "basis": "none", "credits": 0.0},
    }
    try:
        secret, _ = resolver.resolve(profile.credential)
    except CredentialUnavailable as exc:
        return {**record, "status": "unavailable", "error_class": "missing_credential",
                "detail": str(exc)[:200]}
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
    single_submit = profile.method == "POST" and (profile.poll is not None or native_http)
    t0 = clock()
    response, error = send_http_request(
        transport,
        profile.method,
        profile.endpoint,
        headers,
        body,
        timeout=180.0 if profile.poll else profile.timeout_seconds,
        sleep=sleep,
        retries=0 if single_submit else 3,
    )
    status = classify_http_status(response.status_code) if response is not None else error
    # A timed-out/5xx task submission may already have created a paid run.
    uncertain_submission = single_submit and (
        error in ("timeout", "transport_error")
        or (response is not None and response.status_code >= 500)
    )
    accepted, stopped = status == "ok" or uncertain_submission, False
    if status == "ok" and profile.poll:
        first = response
        response, error, stopped = _poll(profile, first, transport, headers,
                                         t0 + profile.timeout_seconds, sleep, clock)
        if error in _ASYNC_GUARD_ERRORS:
            record["async_run_handle"] = _run_handle(profile.poll, first.body)
        status = "timeout" if error == "poll_timeout" else ("failed" if error else "ok")
    final = response.body if response is not None else None
    cost_bodies, billed, items = [final], 1, []
    if status == "ok" and profile.kind == "results":
        items = items_from(profile, final)
        if avoid_domains:
            items = [item for item in items if not _skip(item["url"], avoid_domains)]
        billed += _post_steps(profile, items, values, transport, headers, sleep, cost_bodies)
    notices = final.get("notices") if isinstance(final, Mapping) else None
    raw = json.dumps(final, default=str)
    redact_before_truncation = avoid_domains is not None or native_http
    redaction = json.dumps(secret)[1:-1] if redact_before_truncation else secret
    if redact_before_truncation and redaction:
        # Scrub before truncating a response and embedding it as a JSON string.
        raw = raw.replace(redaction, "<redacted:credential>")
    record.update(
        status=status,
        error_class=None if status == "ok" else (error or f"http_{response.status_code}"),
        http_status=response.status_code if response is not None else None,
        latency_ms=round((clock() - t0) * 1000.0, 1), ended_at=now(), items=items,
        notices=notices or None, stopped_at_timeout=stopped,
        response=final if len(raw) <= RAW_CHARS else {"_truncated": raw[:RAW_CHARS]},
    )
    if accepted:
        record["cost"] = _cost(profile, cost_bodies, billed)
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
):
    single = replace(profile, fanout=0, followup=None, post_steps=())
    started_at, t0 = now(), clock()

    def search(inputs):
        return execute_cell(
            single,
            question,
            values=inputs,
            transport=transport,
            resolver=resolver,
            sleep=sleep,
            clock=clock,
            avoid_domains=avoid_domains,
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
    try:
        secret, _ = resolver.resolve(profile.credential)
    except CredentialUnavailable:
        secret = ""
    if profile.post_steps and record["items"] and secret:
        bodies = []
        post_calls = _post_steps(
            profile,
            record["items"],
            values,
            transport,
            _headers(profile, secret),
            sleep,
            bodies,
        )
        if post_calls:
            # Search estimates already budget for one set of post-steps. Add
            # known fetch charges and keep that floor when any fetch is unpriced.
            cost = _cost(replace(profile, est_cost_usd=0.0), bodies, post_calls)
            usd += cost["usd"]
            credits += cost["credits"]
            if cost["basis"] == "estimate":
                basis, usd = "estimate", max(usd, profile.est_cost_usd)
    gap_call = record["gap_call"] or {}
    gap_cost = gap_call.get("cost")
    if gap_call.get("model_calls"):
        gap_usd = (gap_call.get("cost") or {}).get("usd")
        usd += GAP_CALL_ESTIMATE_USD if gap_usd is None else gap_usd
        basis = "estimate"  # Model list rates or a flat estimate.
    record.update(
        started_at=started_at,
        ended_at=now(),
        latency_ms=round((clock() - t0) * 1000.0, 1),
        billed_calls=len(costs),
        post_step_calls=post_calls,
        cost={
            "usd": usd,
            "basis": basis if costs or post_calls or gap_cost else "none",
            "credits": credits,
        },
    )
    redaction = json.dumps(secret)[1:-1]
    if redaction:
        record = json.loads(
            json.dumps(record, default=str).replace(redaction, "<redacted:credential>")
        )
    return record


# --------------------------------------------------------------------------
# A run
# --------------------------------------------------------------------------


def _resume_shared(shared: Shared, manifest: Mapping[str, Any]) -> Shared:
    """Allow the writer-v1 snapshot when only the live writer was upgraded."""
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

    if pinned.writer_version == "writer-v1" and without_writer(saved) == without_writer(
        shared.raw
    ):
        return pinned
    return shared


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
        manifest = {
            "version": RUN_VERSION,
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
            "bench": {"item_chars": ITEM_CHARS, "page_chars": PAGE_CHARS},
        }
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
    max_model_calls: int | None = None,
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
    manifest_path = run_dir / "manifest.json"
    saved = read_json(manifest_path) if manifest_path.is_file() else {}
    shared = _resume_shared(shared, saved)
    extractor_model = extractor_model or saved.get("extractor_model")
    cells = []
    for arm_id, profile in profiles.items():
        for qid in qids:
            path = cell_path(run_dir, qid, arm_id)
            saved_cell = read_json(path) if path.is_file() else {}
            done = saved_cell.get("status") in completed_statuses
            if done and profile.fanout and saved_cell.get("status") == "ok":
                # Older cells used the first successful facet's status.
                rounds = saved_cell.get("search_rounds")
                if rounds:
                    done = all(call["status"] == "ok" for call in rounds[0])
            cells.append(
                {
                    "question_id": qid,
                    "arm_id": arm_id,
                    "done": done,
                    "est_usd": 0.0 if done else variant_estimate(profile),
                }
            )
    est = {a: round(sum(c["est_usd"] for c in cells if c["arm_id"] == a), 4) for a in profiles}
    caps = {
        a: float(arm_max_usd)
        if arm_max_usd is not None
        else round(max(2 * variant_estimate(profiles[a]) * len(qids), 0.05), 4)
        for a in profiles
    }
    writer_questions = {
        c["question_id"] for c in cells
        if not c["done"] and profiles[c["arm_id"]].needs_writer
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
        "questions": qids,
        "cells": cells,
        "today": today,
        "extractor_model": extractor_model,
        "est_usd_by_arm": est,
        "est_usd_total": round(sum(est.values()), 4),
        "max_usd": float(max_usd),
        "arm_caps_usd": caps,
        "max_model_calls": max_model_calls,
        "model_call_cap_explicit": explicit,
        "not_runnable": {k: p.not_runnable for k, p in every.items() if not p.runnable},
        "not_run": {
            k: {"status": VENDOR_TERMS_STATUS, "reason": p.not_runnable,
                "sha256": p.sha256, "terms_gate": p.raw["terms_gate"]}
            for k, p in every.items() if p.terms_pending
        },
        "unverified_fields": {
            k: p.unverified for k, p in profiles.items() if p.unverified
        },
        "query_writer_questions": [
            q
            for q in qids
            if q in writer_questions and not (run_dir / "query-writer" / f"{q}.json").is_file()
        ],
        "followup_cells": len(followup_cells),
    }


def dry_run_view(plan: Mapping[str, Any]) -> dict[str, Any]:
    keys = (
        "run_id",
        "run_dir",
        "set_id",
        "questions",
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
    followup_model: GapModel | None = None,
) -> dict[str, Any]:
    """Execute a prepared plan or plan and execute a set path with defaults."""
    save_json = partial(write_json, private=private)
    if isinstance(plan, Path):
        plan = plan_run(plan)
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
    if plan.get("followup_cells") and followup_model is None and writer is None:
        raise InsightError(
            "followup requires the shared query model; pin --extractor-model"
        )
    if (
        any(p.query_variant for p in profiles.values())
        and shared.writer_version != WRITER_VERSION
    ):
        raise InsightError("query variants require a run with writer-v2")
    manifest = _manifest(run_dir, iset, shared, profiles, plan["questions"], plan["today"],
                         plan["extractor_model"], plan.get("not_run", {}))
    model = None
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
        if followup_model is None:
            followup_model = model.gap
    if manifest_fields:
        manifest.update(manifest_fields)
    save_json(run_dir / "manifest.json", manifest)
    run_date = date.fromisoformat(manifest["run_date"])
    invalid_questions = set()
    if plan["query_writer_questions"]:
        for qid in plan["query_writer_questions"]:
            try:
                out = write_queries(model, shared, iset.question(qid))
            except ModelCallLimit:
                raise InsightError(
                    "query writer reached --max-model-calls for this run"
                ) from None
            except WriterReplyError:
                invalid_questions.add(qid)
                continue
            save_json(
                run_dir / "query-writer" / f"{qid}.json",
                {
                    **out,
                    "question_id": qid,
                    "shared_sha256": shared.sha256,
                    "model": {
                        "harness": getattr(model.model, "harness_id", None),
                        "model": getattr(model.model, "model_id", None)
                        or manifest["extractor_model"],
                    },
                },
            )
    transport = transport or UrllibTransport()
    resolver = resolver or CredentialResolver()
    ledger = Ledger(
        run_dir / "ledger.json",
        max_usd=plan["max_usd"],
        arm_caps=plan["arm_caps_usd"],
        persist_reservations=prepare_cell is not None,
        private=private,
    )
    lock = threading.Lock()
    counts: dict[str, int] = {}

    def save(record):
        arm_id, qid = record["arm_id"], record["question_id"]
        save_json(cell_path(run_dir, qid, arm_id), record)
        with lock:
            counts[record["status"]] = counts.get(record["status"], 0) + 1
        if progress:
            progress(
                f"[{arm_id:<24}] {qid:<6} {record['status']:<12} "
                f"{record.get('latency_ms', 0):>9.0f}ms ${record['cost']['usd']:.4f}"
            )

    def save_writer_failure(arm_id, qid):
        save({
            "version": RUN_VERSION,
            "arm_id": arm_id,
            "question_id": qid,
            "status": "failed",
            "error_class": "writer_invalid",
            "cost": {"usd": 0.0, "basis": "none"},
        })

    prepared = {}
    if prepare_cell is not None:
        # Prepare serially so query caches and the model budget have a single writer.
        for cell in plan["cells"]:
            if not cell["done"]:
                arm_id, qid = cell["arm_id"], cell["question_id"]
                try:
                    values, hit = prepare_cell(profiles[arm_id], iset.question(qid))
                except WriterReplyError:
                    save_writer_failure(arm_id, qid)
                    continue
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
        if prepare_cell is not None:
            values = prepared[arm_id, qid]
        else:
            if profile.needs_writer and qid in invalid_questions:
                save_writer_failure(arm_id, qid)
                return
            written = run_dir / "query-writer" / f"{qid}.json"
            values = placeholders(
                question,
                profile,
                shared,
                run_date,
                writer=read_json(written) if written.is_file() else None,
                extractor_model=manifest["extractor_model"],
            )
        estimate = variant_estimate(profile)
        if not ledger.reserve(arm_id, estimate):
            record = {"version": RUN_VERSION, "arm_id": arm_id, "question_id": qid,
                      "status": "skipped_cap", "error_class": "spend_cap",
                      "cost": {"usd": 0.0, "basis": "none"}}
        else:
            try:
                record = execute_cell(
                    profile,
                    question,
                    values=values,
                    transport=transport,
                    resolver=resolver,
                    sleep=sleep,
                    avoid_domains=avoid_domains,
                    followup_model=followup_model,
                )
            except Exception as exc:  # noqa: BLE001 - one bad cell must not end the run
                record = {
                    "version": RUN_VERSION,
                    "arm_id": arm_id,
                    "question_id": qid,
                    "status": "error",
                    "error_class": f"runner_exception:{type(exc).__name__}",
                    "cost": {"usd": estimate, "basis": "estimate"},
                }
                if prepare_cell is None:
                    record["detail"] = str(exc)[:300]
            ledger.settle(arm_id, estimate, float(record["cost"]["usd"]))
            if profile.pace_seconds:
                sleep(profile.pace_seconds)
        save(record)

    def drive(arm_id: str) -> None:
        # Each arm walks the questions in set order; arms run side by side.
        todo = [
            c["question_id"]
            for c in plan["cells"]
            if c["arm_id"] == arm_id
            and not c["done"]
            and (prepare_cell is None or (arm_id, c["question_id"]) in prepared)
        ]
        profile = profiles[arm_id]
        # Variant requests overlap within a round. Keep rounds from different
        # questions from multiplying the arm's request rate.
        with ThreadPoolExecutor(
            max_workers=1 if profile.query_variant else max(1, profile.concurrency)
        ) as pool:
            list(pool.map(lambda qid: one(arm_id, qid), todo))

    threads = [threading.Thread(target=drive, args=(a,)) for a in profiles]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return {
        "run_id": manifest["run_id"],
        "run_dir": str(run_dir),
        "status_counts": counts,
        **({"model_calls_used": model.calls} if model is not None else {}),
        "spent_usd": {k: round(v, 4) for k, v in ledger.spent.items()},
        "spent_usd_total": round(sum(ledger.spent.values()), 4),
        **({"not_run": manifest["not_run"]} if manifest.get("not_run") else {}),
    }
