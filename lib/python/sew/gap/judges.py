"""Judge selection for GAP brief grading.

Briefs are graded by Claude Code (primary, decides the verdict) and codex (second
judge, measures agreement). ``SEW_GAP_JUDGES=claude-code`` grades with the primary
only, for example while codex quota is exhausted; the primary still decides the
verdict, so ``sew gap agree`` later adds the codex agreement measurement to the
stored grades without changing pass/fail.

``--judge-model`` and ``--second-judge-model`` pin each judge's model. The
resolved ids are recorded in the calibration and battery manifests, and a
battery must use the judges its calibration used. Without a flag, a known Codex
config model is fixed for the invocation. Unknown model identities are recorded
as ``unrecorded`` with a warning.
"""
from __future__ import annotations

import os

DEFAULT_BRIEF_JUDGES = ("claude-code", "codex")
ENV = "SEW_GAP_JUDGES"
UNRECORDED = "unrecorded"


def brief_judge_harnesses(environ=None) -> tuple[str, ...]:
    raw = (os.environ if environ is None else environ).get(ENV, "")
    if not raw.strip():
        return DEFAULT_BRIEF_JUDGES
    names = tuple(name.strip() for name in raw.split(",") if name.strip())
    if names not in (DEFAULT_BRIEF_JUDGES, DEFAULT_BRIEF_JUDGES[:1]):
        raise ValueError(f"{ENV} must be 'claude-code,codex' (default) or 'claude-code' (primary only)")
    return names


def default_brief_judges(
    harness_auth, judge_model=None, second_judge_model=None, *, role_transport=None
):
    from ..judge import Judge
    from ..judge_transport import HarnessJudgeTransport
    from ..live_harness import codex_profile_model
    from ..oss import valid_model_id

    harnesses = brief_judge_harnesses()
    pins = (judge_model, second_judge_model)
    for flag, value in zip(("--judge-model", "--second-judge-model"), pins, strict=True):
        if value is not None and not valid_model_id(value):
            raise ValueError(f"{flag} must be an explicit, safe model identifier")
    if second_judge_model is not None and len(harnesses) < 2:
        raise ValueError(f"--second-judge-model needs the second judge; {ENV} selects the primary only")
    judges = []
    for role, harness, pin in zip(
        ("judge", "second-judge"), harnesses, pins, strict=False
    ):
        transport = role_transport(role, pin) if role_transport is not None else None
        if transport is None:
            transport = HarnessJudgeTransport(
                harness, model_id=pin, harness_auth=harness_auth
            )
            if harness == "codex" and pin is None:
                transport.model_id, transport.model_id_origin = codex_profile_model(
                    os.environ, "default"
                )
        if transport.harness_id != harness:
            raise ValueError(f"the GAP {role} role requires the {harness} harness")
        judges.append(Judge(transport.harness_id, transport))
    return judges


def judge_manifest(judges):
    """Record the transports' model IDs and origins without rereading config."""

    entries, warnings = [], []
    for judge in judges:
        transport = judge.transport
        model = getattr(transport, "model_id", None)
        origin = getattr(transport, "model_id_origin", None) if model else None
        if not model:
            warnings.append(
                f"judge {judge.judge_id} model not pinned (--judge-model/--second-judge-model): "
                f"the harness default is {UNRECORDED}"
            )
        elif origin and origin.startswith("codex_config:"):
            warnings.append(
                f"judge {judge.judge_id} model {model} was pinned from {origin} for this invocation; "
                "use --second-judge-model to pin it across config changes"
            )
        entries.append(
            {
                "judge_id": judge.judge_id,
                "model_id": model or UNRECORDED,
                "model_origin": (origin or "reported") if model else UNRECORDED,
                **(
                    {"worker_class": name, "harness": transport.harness_id}
                    if (name := getattr(transport, "worker_class", None))
                    else {}
                ),
            }
        )
    return {"judges": entries, "judge_warnings": warnings}


def judge_model_id(transport):
    """A graded judge's model id, ``unrecorded`` when none is known."""
    return getattr(transport, "model_id", None) or UNRECORDED


def compare_judge_models(recorded, current, against):
    """Raise for known mismatches or return a reason compatibility is unverified."""
    if not recorded:
        return f"{against} has no recorded judges"
    recorded_ids = [entry.get("judge_id") for entry in recorded]
    current_ids = [entry["judge_id"] for entry in current]
    pairs = [
        (old.get("model_id"), new["model_id"]) for old, new in zip(recorded, current)
    ]
    harnesses_differ = any(
        (old.get("harness") or old.get("judge_id"))
        != (new.get("harness") or new["judge_id"])
        for old, new in zip(recorded, current)
    )
    unknown = (None, "", UNRECORDED)
    if recorded_ids != current_ids or harnesses_differ or any(
        old != new and old not in unknown and new not in unknown for old, new in pairs
    ):

        def show(entries):
            return ", ".join(
                f"{entry.get('judge_id')}={entry.get('model_id')}"
                + (f" ({entry['harness']})" if entry.get("harness") else "")
                for entry in entries
            )

        raise ValueError(
            f"current judges ({show(current)}) differ from {against} judges ({show(recorded)})"
        )
    unverified = [
        judge
        for judge, (old, new) in zip(current_ids, pairs, strict=True)
        if old in unknown or new in unknown
    ]
    if unverified:
        return f"judge model identity is unrecorded for {', '.join(unverified)} when comparing with {against}"
    return None


def require_resume_judges(recorded, current, against):
    """Require known model identities and preserve the original pin origins."""
    if not recorded:
        raise ValueError(
            f"cannot resume a brief run without recorded judges in {against}"
        )
    if not current:
        raise ValueError("resume requires the original brief judges")
    unverified = compare_judge_models(recorded, current, against)
    if unverified:
        raise ValueError(f"cannot resume: {unverified}")
    if [entry.get("model_origin") for entry in recorded] != [
        entry["model_origin"] for entry in current
    ]:
        raise ValueError(
            f"resume judge model origins differ from {against}; use the original judge pin flags and harness config"
        )
