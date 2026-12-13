"""Shared telemetry for Insight HTTP cells."""

from collections.abc import Mapping

from .cost import brave_event, number, stream_frames

VERSION = "insight-http-v2"
_ENVELOPES = ("run", "output", "response", "metadata", "error")
_WARNING_FIELDS = ("warning", "warnings")
_STOP_FIELDS = (
    "stopReason",
    "stopped_reason",
    "stop_reason",
    "finishReason",
    "finish_reason",
)


def field(body, dotted):
    for part in dotted.split("."):
        body = body.get(part) if isinstance(body, Mapping) else None
    return body


def run_status(body):
    state = field(body, "run.status") or field(body, "status")
    return state if isinstance(state, str) else None


def _envelopes(body):
    if isinstance(body, str):
        yield from stream_frames(body)
    elif isinstance(body, Mapping):
        yield body
        for name in _ENVELOPES:
            if isinstance(nested := body.get(name), Mapping):
                yield nested


def collect_warnings(body, warnings):
    for envelope in _envelopes(body):
        for name in _WARNING_FIELDS:
            reported = envelope.get(name)
            for warning in reported if isinstance(reported, list) else [reported]:
                if warning is not None and warning not in warnings:
                    warnings.append(warning)


def vendor_stop(profile, response, request):
    if profile.kind != "answer":
        return None
    stop = {}
    if profile.arm == "brave" and isinstance(response, str):
        progress = brave_event(response, "progress")
        for value, cap, reason in (
            ("number_of_iterations", "iterations", "iteration_limit_reached"),
            ("elapsed_seconds", "seconds", "time_limit_reached"),
        ):
            limit = number(request.get(f"research_maximum_number_of_{cap}"))
            observed = number(
                progress.get(
                    value, progress.get("elasped_seconds") if cap == "seconds" else None
                )
            )
            if observed is not None and limit:
                stop[value if cap == "seconds" else cap] = observed
                stop[f"{cap}_limit"] = limit
                if observed >= limit:
                    stop.setdefault("reason", reason)
                    stop.setdefault("limit", limit)

    state = run_status(response)
    if state:
        stop["status"] = state
    message = field(response, "message") or field(response, "error.message")
    if isinstance(message, str) and (state or profile.arm == "firecrawl"):
        stop["message"] = message
    reasons = []
    for envelope in _envelopes(response):
        for key in (*_STOP_FIELDS, "incomplete_details.reason"):
            if isinstance(value := field(envelope, key), str) and value:
                reasons.append(value)
        for name in ("choices", "candidates"):
            entries = envelope.get(name)
            for entry in entries if isinstance(entries, list) else ():
                value = field(entry, "finish_reason") or field(entry, "finishReason")
                if isinstance(value, str) and value:
                    reasons.append(value)
    if reasons:
        default = reasons[-1] if isinstance(response, str) else reasons[0]
        stop.setdefault("reason", default)
        reasons = list(dict.fromkeys(reasons))
        if len(reasons) > 1 or stop["reason"] not in reasons:
            stop["finish_reasons"] = reasons
    if profile.arm == "firecrawl" and isinstance(message, str):
        words = message.casefold()
        if "credit" in words and any(
            word in words for word in ("exhaust", "limit", "budget")
        ):
            stop.setdefault("reason", "credit_limit_reached")
    if (
        field(response, "partial") is True
        or field(response, "partialSchemaValid") is True
    ):
        stop.setdefault("reason", "partial")
    return stop or None
