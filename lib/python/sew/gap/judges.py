"""Judge selection for GAP brief grading.

Briefs are graded by Claude Code (primary, decides the verdict) and codex (second
judge, measures agreement). ``SEW_GAP_JUDGES=claude-code`` grades with the primary
only, for example while codex quota is exhausted; the primary still decides the
verdict, so ``sew gap agree`` later adds the codex agreement measurement to the
stored grades without changing pass/fail.

``--judge-model`` and ``--second-judge-model`` pin each judge's model. The
resolved ids are recorded in the calibration and battery manifests, and a
battery must use the judges its calibration used. Without a flag a judge runs on
its harness default and the manifest records the model the harness reports, or
``unrecorded``, with a warning.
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


def default_brief_judges(harness_auth, judge_model=None, second_judge_model=None):
    from ..judge import Judge
    from ..judge_transport import HarnessJudgeTransport
    from ..oss import valid_model_id

    harnesses = brief_judge_harnesses()
    pins = (judge_model, second_judge_model)
    for flag, value in zip(("--judge-model", "--second-judge-model"), pins, strict=True):
        if value is not None and not valid_model_id(value):
            raise ValueError(f"{flag} must be an explicit, safe model identifier")
    if second_judge_model is not None and len(harnesses) < 2:
        raise ValueError(f"--second-judge-model needs the second judge; {ENV} selects the primary only")
    return [
        Judge(h, HarnessJudgeTransport(h, model_id=pin, harness_auth=harness_auth))
        for h, pin in zip(harnesses, pins, strict=False)
    ]


def judge_manifest(judges, environ=None):
    """The judges' resolved model ids, as recorded in a manifest.

    Each entry names the judge, its model id and where that id came from:
    ``explicit`` (a flag), the harness's own config, or ``unrecorded`` when the
    harness reports none. An unpinned judge also adds a warning, because a CLI
    update can change the model it runs on between batteries.
    """
    from ..live_harness import codex_profile_model

    entries, warnings = [], []
    for judge in judges:
        transport = judge.transport
        model = getattr(transport, "model_id", None)
        origin = getattr(transport, "model_id_origin", None) if model else None
        if not model and judge.judge_id == "codex":
            model, origin = codex_profile_model(os.environ if environ is None else environ, "default")
        if origin != "explicit":
            warnings.append(
                f"judge {judge.judge_id} model not pinned (--judge-model/--second-judge-model): "
                f"the harness default applies and is recorded as {model or UNRECORDED}"
            )
        entries.append(
            {
                "judge_id": judge.judge_id,
                "model_id": model or UNRECORDED,
                "model_origin": (origin or "reported") if model else UNRECORDED,
            }
        )
    return {"judges": entries, "judge_warnings": warnings}


def judge_model_id(transport):
    """A graded judge's model id, ``unrecorded`` when none is known."""
    return getattr(transport, "model_id", None) or UNRECORDED


def refuse_judge_mismatch(calibration, battery, against="calibration"):
    """Raise ValueError unless a battery graded with its calibration's judges.

    A calibration written before judge models were recorded has nothing to
    compare against and is let through; the battery manifest warns instead.
    """
    recorded = calibration.get("judges")
    used = battery["judges"]
    if recorded is None or not used or not recorded:
        return
    key = lambda entries: [(e["judge_id"], e["model_id"]) for e in entries]  # noqa: E731
    if key(recorded) != key(used):
        def show(entries):
            return ", ".join(f"{e['judge_id']}={e['model_id']}" for e in entries)

        raise ValueError(
            f"battery judges ({show(used)}) differ from {against} judges ({show(recorded)}); "
            f"{against} and battery must share judges: pass the same --judge-model and "
            "--second-judge-model, or recalibrate"
        )
