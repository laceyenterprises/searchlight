"""Grok native fleet cells; search arms stay unavailable until isolation is proven."""

from .registry import HarnessSpec

UNAVAILABLE = "unavailable: Grok 1.0.70 search-arm tool isolation is not qualified"


def request_usage(usage):
    """Normalize one Messages usage record. Input excludes cache reads/writes."""
    if any(
        type(usage.get(key)) is not int or usage[key] < 0
        for key in (
            "input_tokens",
            "output_tokens",
        )
    ):
        return None
    cached = usage.get("cache_read_input_tokens", 0)
    writes = usage.get("cache_creation_input_tokens", 0)
    if any(type(value) is not int or value < 0 for value in (cached, writes)):
        return None
    prompt = usage["input_tokens"] + cached + writes
    row = {
        "tokens_in": prompt,
        "tokens_cached": cached,
        "tokens_cache_write": writes,
        "tokens_out": usage["output_tokens"],
        "prompt_tokens": prompt,
    }
    details = usage.get("output_tokens_details")
    reasoning = usage.get("reasoning_tokens")
    if reasoning is None and isinstance(details, dict):
        reasoning = details.get("reasoning_tokens", details.get("thinking_tokens"))
    if type(reasoning) is int and reasoning >= 0:
        row["reasoning_tokens"] = reasoning
    return row


def arm_spawn(*args, **kwargs):
    from sew.schema import SchemaError

    raise SchemaError(UNAVAILABLE)


def fleet_cells(*, opt_in=False, timeout=240):
    """Delegate fleet cells, raising SchemaError if the optional adapter cannot load."""
    try:
        from cwp_dispatch.grok_smoke import KINDS, ROLES, run_cell
    except ImportError as exc:
        from sew.schema import SchemaError

        raise SchemaError(
            "unavailable: Grok fleet smoke requires the Agent OS fleet adapter "
            "(cwp_dispatch.grok_smoke); use an entitled fleet host with the "
            "adapter and its dependencies installed and importable"
        ) from exc

    return [
        run_cell(role, kind, opt_in=opt_in, timeout=timeout) for role in ROLES for kind in KINDS
    ]


SPEC = HarnessSpec(
    id="grok",
    label="Grok Build (fleet smoke; search arms unavailable)",
    arm_spawn=arm_spawn,
    minimum_version="1.0.70",
)
