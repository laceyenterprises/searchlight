"""Plan and run a same-day persona study with a single durable spend cap."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import date
from decimal import Decimal
import fcntl
from hashlib import sha256
import json
from pathlib import Path
import re
from threading import Event
import time
from urllib.error import URLError

from .. import load_gate
from ..catalog import module_root
from ..harnesses.claude_code import SPEC as CLAUDE_CODE_SPEC
from ..state import default_state_root
from ..insight import catalog as profiles
from ..providers import CredentialResolver, CredentialUnavailable, UrllibTransport
from ..runner import atomic_write_json
from .arms.records import account_url
from .arms.search import (
    FIELDS,
    PROFILE_DIR,
    QueryWriterError,
    exception_class,
    load_search_profiles,
    run_search_arm,
    search_task,
    write_search_queries,
)
from .arms.structured import (
    EXA_PEOPLE,
    FIRECRAWL_STRUCTURED,
    METHOD_VERSION,
    PARALLEL_TASK,
    AlexandriaTool,
    ArmCell,
    ArmError,
    StructuredArms,
    _EXA_MAX_USD,
    _PARALLEL_USD,
    _groups,
)
from .artifacts import StudyCredentials, project, unsafe_text
from .billing import (
    HARNESS_MODEL_ID,
    MODEL_RATES,
    search_bounds,
    BillingShapeUnpinned,
    CallBlocked,
    HarnessModel,
    JsonModel,
    Meter,
    ObservationEnded,
    SearchTransport,
    SubscriptionLoginError,
    today,
)
from .catalog import TASK_FAMILIES, PersonaSpec, StudySet, TargetOrg, study_digest
from .policy import Creator, PersonaError
from .public_page import eligible_page
from .recipe import RECIPE_ARM, Recipe, load_recipe
from .spend import StudyLedger, _reservation_units, _units

SEED = Path("config/persona/recipes/persona-seed-v1.yaml")
_STRUCTURED = {
    EXA_PEOPLE: {"discovery", "metrics", "content"},
    FIRECRAWL_STRUCTURED: {"metrics", "content"},
    PARALLEL_TASK: set(TASK_FAMILIES),
}
_CREDENTIALS = {
    EXA_PEOPLE: "exa",
    FIRECRAWL_STRUCTURED: "firecrawl",
    PARALLEL_TASK: "parallel-web",
}
# Planning allowances include a model call and two source verifications for a
# typical search cell, and a separate blind grading allowance per cell.
_EXTRACTION_ESTIMATE = Decimal("0.015")
_WRITER_ESTIMATE = Decimal("0.004")
EXTRACTOR_HARNESSES = frozenset({"claude-code"})
_GRADE_ESTIMATE = Decimal("0.01")
_RETIRED_SONAR = "perplexity.sonar"


class _WriterInterrupted(Exception):
    """Carry run controls past query reply validation, which retries ValueError."""


def study_dir(study, override=None):
    return (
        Path(override)
        if override
        else default_state_root() / "persona" / "runs" / study.set_id
    )


def digest(data):
    return sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def recipe_executors(search=None):
    if search is None:
        search = {
            arm: prof for arm, prof in load_search_profiles().items() if prof.runnable
        }
    return {**{arm: set(FIELDS) for arm in search}, **_STRUCTURED}


def _legacy_sonar(manifest):
    if isinstance(manifest, dict) and _RETIRED_SONAR in manifest.get("arms", []):
        profile = load_search_profiles([_RETIRED_SONAR])[_RETIRED_SONAR]
        # The retirement changed only planning metadata. Recompute the old
        # profile hash so the approval still detects changes to the actual profile.
        raw = {
            key: value for key, value in profile.raw.items()
            if key not in {"default_arm", "retired_note"}
        }
        return replace(profile, sha256=profiles.digest(raw))
    return None


def load_tools(path):
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict) or not set(data) <= {"linkedin", "x"}:
            raise ValueError
        tools = {}
        for platform, contracts in data.items():
            if set(contracts) != {"profiles", "posts"}:
                raise ValueError
            for kind, raw in contracts.items():
                tool = AlexandriaTool(**raw)
                tool.call(platform, "example-voice")
                if (
                    not isinstance(tool.fields, dict)
                    or not all(isinstance(value, str) for value in tool.fields.values())
                    or (
                        kind == "posts"
                        and (not tool.limit_option or not tool.fields.get("is_quote"))
                    )
                ):
                    raise ValueError
                tools[platform, kind] = tool
        return tools
    except (OSError, ValueError, TypeError, AttributeError):
        raise PersonaError("invalid reviewed Firecrawl tool contracts") from None


@dataclass(frozen=True)
class Cell:
    task: str
    subject: str
    personas: tuple[PersonaSpec, ...]
    creator: Creator | None = None
    org: TargetOrg | None = None

    @property
    def accounts(self):
        if self.creator is None:
            return frozenset()
        return frozenset(_identity(account) for account in self.creator.accounts)

    def persona_values(self, field):
        return tuple(
            dict.fromkeys(
                value for persona in self.personas for value in getattr(persona, field)
            )
        )

    @property
    def id(self):
        return f"{self.task}-{self.subject}"


def study_cells(study):
    for task in study.task_families:
        if task in {"discovery", "communities"}:
            for persona in study.personas:
                yield Cell(task, persona.id, (persona,))
        elif task in {"metrics", "content"}:
            for creator in study.panel:
                yield Cell(task, creator.id, study.personas, creator=creator)
        else:
            for org in study.target_orgs:
                personas = tuple(
                    spec for spec in study.personas if org.id in spec.target_orgs
                )
                yield Cell(task, org.id, personas or study.personas, org=org)


@dataclass(frozen=True)
class RunPlan:
    study: StudySet
    directory: Path
    day: date
    cap: Decimal
    arm_cap: Decimal
    extractor_model: str
    recipe_path: Path
    recipe: Recipe
    executors: dict
    profiles: dict
    cells: tuple[Cell, ...]
    tools: dict
    workers: int
    view: dict

    @property
    def pin(self):
        return self.view["approval"]

    @property
    def method_version(self):
        return self.pin.get("method_version", 1)

    @property
    def optouts(self):
        return self.study.optouts


def _accounts(cell, arm):
    if not cell.creator:
        return (None,)
    return tuple(
        account
        for account in cell.creator.accounts
        if account_url(*_identity(account))
        and (arm != FIRECRAWL_STRUCTURED or _identity(account)[0] in {"linkedin", "x"})
    )


def _identity(account):
    platform = "x" if account.platform == "twitter" else account.platform
    return platform, account.handle.removeprefix("@").casefold()


def _step_cost(cell, arm, search, tools, extraction=_EXTRACTION_ESTIMATE):
    if arm in search:
        return Decimal(str(search[arm].est_cost_usd)) + extraction
    accounts = _accounts(cell, arm)
    if arm == EXA_PEOPLE:
        return Decimal(str(_EXA_MAX_USD)) * len(accounts)
    if arm == PARALLEL_TASK:
        return Decimal(str(_PARALLEL_USD)) * len(accounts)
    # For a dry-run without reviewed contracts use a labeled estimate for
    # supported accounts. The executor requires actual contracts before calling.
    credits = sum(
        tools[_identity(account)[0], kind].max_credits
        if (_identity(account)[0], kind) in tools
        else 100
        for account in cell.creator.accounts
        if _identity(account)[0] in {"linkedin", "x"}
        for kind in _groups(cell.task)
    )
    from ..insight.catalog import credit_reservation_rate

    return credits * Decimal(str(credit_reservation_rate("firecrawl")))


def _credential_missing(resolver, provider):
    """True when local configuration shows persona has no usable credential.

    A dry run never resolves a key, so this checks configuration, not the vault.
    An unknown provider is not reported.
    """
    try:
        return not resolver.locally_available(
            provider, allow_unresolved=True, allow_governed=False
        )
    except (KeyError, AttributeError, OSError):
        return False


def _step_block(cell, step, search, tools, resolver):
    """The reason a step is certain to block before any call, or None.

    `"not_applicable"` marks a step the task does not use.
    """
    if step in search:
        if step == _RETIRED_SONAR or not search_bounds(search[step]):
            return "billing_shape_unpinned"
        if _credential_missing(resolver, search[step].credential):
            return "missing_credential"
        return None
    if cell.task not in _STRUCTURED[step]:
        return "not_applicable"
    accounts = _accounts(cell, step)
    if not accounts:
        return "not_applicable"
    if step == FIRECRAWL_STRUCTURED and all(
        any((_identity(account)[0], kind) not in tools for kind in _groups(cell.task))
        for account in accounts
    ):
        return "tool_not_approved"
    if _credential_missing(resolver, _CREDENTIALS[step]):
        return "credential_unavailable"
    return None


def known_blocks(cells, executors, recipe, search, tools, resolver):
    """Every (task, arm) cell the plan already knows will block, by reason.

    The report never refuses a run. A recipe cell is listed when each of its steps
    is blocked or unused and at least one is blocked.
    """
    groups = {}
    for cell in cells:
        for arm in executors:
            if cell.task not in executors[arm]:
                continue
            reason = _step_block(cell, arm, search, tools, resolver)
            if reason not in (None, "not_applicable"):
                groups.setdefault((cell.task, arm, reason, ()), []).append(cell.id)
        reasons = {
            step: _step_block(cell, step, search, tools, resolver)
            for step in recipe.tasks[cell.task]
        }
        blocked = {
            step: reason for step, reason in reasons.items() if reason != "not_applicable"
        }
        if blocked and all(blocked.values()):
            steps = tuple(sorted(blocked.items()))
            groups.setdefault(
                (cell.task, RECIPE_ARM, "recipe_steps_blocked", steps), []
            ).append(cell.id)
    return [
        {
            "task": task,
            "arm": arm,
            "reason": reason,
            "cells": len(ids),
            **({"steps": dict(steps)} if steps else {}),
        }
        for (task, arm, reason, steps), ids in sorted(groups.items())
    ]


def plan_run(
    study,
    directory,
    *,
    recipe_path,
    extractor_model,
    max_usd,
    arm_max_usd=None,
    x_request_max_usd=None,
    firecrawl_tools=None,
    resolver=None,
    questions=None,
    workers=1,
    extractor_harness=None,
    worker_class=None,
    harness_auth=None,
    claude_broker_provider=None,
):
    if recipe_path is None:
        published = sorted(
            (module_root() / "reports").glob("*-persona-research-bakeoff/recipe.yaml")
        )
        if not published:
            raise PersonaError(
                "supply --recipe explicitly (use persona-seed-v1 for the first study)"
            )
        recipe_path = published[-1]
    if not 1 <= workers <= 16:
        raise PersonaError("persona workers must be between 1 and 16")
    if extractor_harness is None:
        if harness_auth or claude_broker_provider:
            raise PersonaError("harness authentication needs an extractor harness")
        if extractor_model not in MODEL_RATES:
            raise PersonaError("extractor model has no verified request bounds")
    else:
        if extractor_harness not in EXTRACTOR_HARNESSES and not worker_class:
            raise PersonaError("persona extractor harness must be claude-code")
        if not isinstance(extractor_model, str) or not HARNESS_MODEL_ID.fullmatch(
            extractor_model
        ):
            raise PersonaError("persona extractor harness needs a pinned model id")
        if harness_auth not in {"broker", "account"}:
            raise PersonaError("persona extractor harness needs broker or account auth")
        if claude_broker_provider is not None and (
            harness_auth != "broker"
            or claude_broker_provider not in {CLAUDE_CODE_SPEC.id, "claude-code-corp"}
        ):
            raise PersonaError("persona extractor broker provider needs broker auth and a valid provider")
    # A subscription extractor and query writer make no priced model call.
    extraction = Decimal(0) if extractor_harness else _EXTRACTION_ESTIMATE
    writer = Decimal(0) if extractor_harness else _WRITER_ESTIMATE
    cap = Decimal(_units(max_usd)) / 10**9
    arm_cap = cap if arm_max_usd is None else Decimal(_units(arm_max_usd)) / 10**9
    x_bound = (
        Decimal(0)
        if x_request_max_usd is None
        else Decimal(_reservation_units(x_request_max_usd)) / 10**9
    )
    resolver = resolver if resolver is not None else CredentialResolver()
    search = {
        arm: prof for arm, prof in load_search_profiles().items() if prof.runnable
    }
    manifest_path = directory / "manifest.json"
    prior = read_json(manifest_path) if manifest_path.is_file() else None
    if sonar := _legacy_sonar(prior):
        search = dict(sorted({**search, _RETIRED_SONAR: sonar}.items()))
    executors = recipe_executors(search)
    recipe = load_recipe(recipe_path, executors)
    if (
        recipe.from_study is None
        and recipe.pin() != load_recipe(module_root() / SEED, executors).pin()
    ):
        raise PersonaError("first study requires the shipped persona-seed-v1 recipe")
    tools = firecrawl_tools or {}
    cells = tuple(study_cells(study))
    arms = (*sorted(executors), RECIPE_ARM)
    stage_run = Decimal(0)
    for cell in cells:
        stage_run += writer if any(prof.needs_writer for prof in search.values()) else 0
        stage_run += sum(
            _step_cost(cell, arm, search, tools, extraction)
            for arm in executors
            if cell.task in executors[arm]
        )
        stage_run += sum(
            _step_cost(cell, arm, search, tools, extraction)
            for arm in recipe.tasks[cell.task]
        )
    platforms = {
        account.platform for creator in study.panel for account in creator.accounts
    }
    available = {
        platform
        for platform in {"youtube", "github", "x"} & platforms
        if resolver.locally_available(platform)
    }
    first_party = page = planned = 0
    if "metrics" in study.task_families:
        for creator in study.panel:
            for account in creator.accounts:
                planned += len(FIELDS["metrics"].split())
                first_party += account.platform == "bluesky" or (
                    account.platform in available
                    and (account.platform != "x" or x_bound > 0)
                )
                page += bool(
                    account.public_url
                    and account.platform != "linkedin"
                    and eligible_page(account.public_url)
                )
    # Reference capture reads all panel accounts even if the task list omits metrics.
    stage_truth = (
        2 * x_bound * sum(a.platform == "x" for c in study.panel for a in c.accounts)
    )
    stage_grade = _GRADE_ESTIMATE * len(cells) * len(arms)
    total = stage_truth + stage_run + stage_grade
    day = today()
    pin = {
        "schema": "sew-persona-run-v1",
        "run_id": digest(str(directory.resolve())),
        "set_id": study.set_id,
        "set_sha256": study_digest(study),
        "observation_date": day.isoformat(),
        "max_usd": str(cap),
        "arm_max_usd": str(arm_cap),
        "x_request_max_usd": str(x_bound),
        "extractor_model": extractor_model,
        "recipe": recipe.pin(),
        "profiles": {arm: prof.sha256 for arm, prof in search.items()},
        "shared_profile": profiles.load_shared(module_root() / PROFILE_DIR).sha256,
        "firecrawl_tools_sha256": digest(
            {"/".join(key): asdict(value) for key, value in tools.items()}
        ),
        "cells": [{"task": cell.task, "subject": cell.subject} for cell in cells],
        "arms": list(arms),
    }
    if prior is None or "method_version" in prior:
        pin["method_version"] = METHOD_VERSION
    if extractor_harness:
        # Absent for the API extractor, so existing manifests keep their pin.
        pin["extractor_harness"] = {
            "harness": extractor_harness,
            "harness_auth": harness_auth,
            **({"worker_class": worker_class} if worker_class else {}),
            **(
                {"claude_broker_provider": claude_broker_provider}
                if claude_broker_provider
                else {}
            ),
        }
    if questions and not set(questions) <= {cell.id for cell in cells}:
        raise PersonaError("unknown persona question id")
    view = {
        "approval": pin,
        "set": study.set_id,
        "personas": len(study.personas),
        "panel_creators": len(study.panel),
        "target_orgs": len(study.target_orgs),
        "tasks": dict(Counter(cell.task for cell in cells)),
        "arms": arms,
        "cells": len(cells) * len(arms),
        "estimated_study_usd": str(total),
        "cap_usd": str(cap),
        "estimated_seconds": round(
            sum(
                (p.timeout_seconds if p.poll else 10) * len(cells)
                for p in search.values()
            )
            / workers
        ),
        "workers": workers,
        "estimated_spend_by_stage_usd": {
            "truth_capture": str(stage_truth),
            "arm_run": str(stage_run),
            "grading": str(stage_grade),
        },
        "estimated_source_eligibility": {
            "planned_metric_fields": planned,
            "first_party_percent": round(100 * first_party / planned, 1)
            if planned
            else 0,
            "public_page_percent": round(100 * page / planned, 1) if planned else 0,
        },
        "measured_leave_one_out_consensus_coverage": "pending grading",
        "unverified_profile_fields": {
            arm: sorted(prof.unverified)
            for arm, prof in search.items()
            if prof.unverified
        },
        "unbounded_search_arms": [
            arm for arm, profile in search.items() if not search_bounds(profile)
        ],
        "reviewed_firecrawl_contracts_supplied": bool(tools),
        "opted_out": study.opted_out_count,
        "below_follower_floor": sum(
            not creator.meets_follower_floor for creator in study.panel
        ),
    }
    view["fits_cap"] = total <= cap
    blocks = known_blocks(cells, executors, recipe, search, tools, resolver)
    view["known_blocked_cells"] = sum(row["cells"] for row in blocks)
    view["known_blocked"] = blocks
    if questions:
        view["questions"] = [
            {
                "id": cell.id,
                "unverified_profile_fields": view["unverified_profile_fields"],
            }
            for cell in cells
            if cell.id in questions
        ]
    return RunPlan(
        study,
        directory,
        day,
        cap,
        arm_cap,
        extractor_model,
        recipe_path,
        recipe,
        executors,
        search,
        cells,
        tools,
        workers,
        view,
    )


@contextmanager
def run_lock(directory):
    with (directory / ".run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def cell_path(directory, cell, arm):
    return directory / "cells" / cell.id / f"{arm}.json"


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise PersonaError("invalid or missing persona run artifact") from None


def credentials_for(resolver, search_profiles, *, openai=True):
    return StudyCredentials(
        resolver,
        {
            *(("openai",) if openai else ()),
            "youtube",
            "github",
            "x",
            *_CREDENTIALS.values(),
            *(profile.credential for profile in search_profiles.values()),
        },
    )


def _status(status):
    return (
        status
        if status in {"ok", "unavailable", "timeout", "rate_limited", "refused"}
        else "failed"
    )


# A saved step reason is one of these codes, never vendor text, secrets or page
# content. Provider HTTP codes are the only parameterized form.
STEP_REASONS = frozenset(
    {
        "arm_error",
        "async_run_failed",
        "async_run_handle_missing",
        "async_status_blocked_term",
        "async_stop_blocked_term",
        "billing_shape_unpinned",
        "blocked_term",
        "call_blocked",
        "credential_unavailable",
        "extractor_invalid_claims",
        "invalid_data",
        "io_error",
        "missing_credential",
        "no_usable_evidence",
        "persona_error",
        "poll_response_missing",
        "poll_timeout",
        "pre_send_error",
        "provider_error",
        "query_writer_error",
        "query_writer_invalid_reply",
        "query_writer_unavailable",
        "query_writer_unsafe_output",
        "timeout",
        "tool_not_approved",
        "transport_error",
        "unspecified",
    }
)
_HTTP_REASON = re.compile(r"(?:post_step_)?http_[1-5][0-9]{2}", re.ASCII)
_POST_STEP_REASON = re.compile(
    r"post_step_(?:blocked_term|failed|pre_send_error|rate_limited|refused|timeout|transport_error|unavailable)",
    re.ASCII,
)


def step_reason(error):
    """Map a search arm's error string into the fixed step reason vocabulary."""
    if not isinstance(error, str) or not error:
        return "unspecified"
    if error in STEP_REASONS or _HTTP_REASON.fullmatch(error):
        return error
    if _POST_STEP_REASON.fullmatch(error):
        return error
    if error.startswith("run_"):
        return "async_run_failed"
    return "provider_error"


class _StepResult(tuple):
    """`(status, records, traps)` that also carries the step's reason code."""

    reason = None
    reply_shapes = ()
    detail = {}


def step_result(status, records, traps, reason=None, reply_shapes=(), **detail):
    result = _StepResult((status, records, traps))
    result.reason = reason
    result.reply_shapes = tuple(reply_shapes)
    result.detail = {key: value for key, value in detail.items() if value is not None}
    return result


# A failed step saves the class of its exception and the stage it failed in. These
# are the only parts of a failure a saved cell keeps: never a message, URL, query or
# reply. A provider's own error status saves `ProviderError`.
STAGES = ("search", "post_step", "extract", "poll", "timeout")
WRITER_FILTERS = ("secret", "unsafe_text")
_FAILED = frozenset({"failed", "timeout", "rate_limited", "refused"})
_CLASS_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}", re.ASCII)


def _saved_detail(detail):
    """The whitelisted, content-free part of a step's failure detail."""
    saved = {}
    name = detail.get("error_class")
    if isinstance(name, str) and _CLASS_NAME.fullmatch(name):
        saved["error_class"] = name
    stage = detail.get("stage")
    if stage in STAGES:
        saved["stage"] = stage
        limit = detail.get("timeout_seconds")
        if (
            stage == "timeout"
            and type(limit) in (int, float)
            and 0 < limit < float("inf")
        ):
            saved["timeout_seconds"] = limit
    if detail.get("filter") in WRITER_FILTERS:
        saved["filter"] = detail["filter"]
    return saved


def _reason_detail(reason):
    """Class and stage implied by a returned failure's reason code alone."""
    if reason == "extractor_invalid_claims":
        return {"error_class": "InvalidExtractorClaims", "stage": "extract"}
    stage = "search"
    if isinstance(reason, str):
        if reason.startswith(("poll_", "async_", "run_")):
            stage = "poll"
        elif reason.startswith("post_step_"):
            stage = "post_step"
        if reason in {"timeout", "poll_timeout", "post_step_timeout"}:
            stage = "timeout"
    return {"error_class": "ProviderError", "stage": stage}


def _raised(exc, default_stage="search"):
    """Failure detail for an exception: its class, and the stage it was tagged with."""
    stage = getattr(exc, "persona_stage", None)
    return {
        "error_class": (
            "ProviderError"
            if isinstance(exc, ArmError) and exc.provider_response
            else exception_class(exc)
        ),
        "stage": stage if stage in STAGES else default_stage,
        "timeout_seconds": getattr(exc, "timeout_seconds", None),
    }


class WriterFailure:
    """Why a task has no written queries, for each step that needed them."""

    def __init__(self, reason, *, error_class=None, reply_shapes=(), filter=None):
        self.reason = reason
        self.detail = {"error_class": error_class, "filter": filter}
        self.reply_shapes = tuple(reply_shapes)

    @classmethod
    def raised(cls, exc):
        return cls(
            exc.reason, error_class=exc.error_class, reply_shapes=exc.reply_shapes
        )

    def result(self, status):
        return step_result(
            status, [], [], self.reason, self.reply_shapes, **self.detail
        )


def writer_filter(written, credentials, optouts):
    """Name the filter that rejects written queries, or None when they are safe."""
    if credentials.contains_secret(written):
        return "secret"
    if any(
        unsafe_text(text, credentials, optouts)
        for text in (written["objective"], *written["keyword_queries"])
    ):
        return "unsafe_text"
    return None


def write_queries_for(query, writer_profiles, ask, credentials, optouts):
    """Write one task's shared queries: `(written, failure)`, one of them None.

    Run controls raised by `ask` that are not `ValueError`s pass through.
    """
    try:
        written = write_search_queries(
            query,
            writer_profiles,
            writer=ask,
            optouts=optouts,
            safe=lambda text: not unsafe_text(text, credentials, optouts),
        )
    except QueryWriterError as exc:
        return None, WriterFailure.raised(exc)
    if written is None:
        return None, None
    if tripped := writer_filter(written, credentials, optouts):
        return None, WriterFailure("query_writer_unsafe_output", filter=tripped)
    return written, None


def valid_step_reason(reason):
    return isinstance(reason, str) and (
        reason in STEP_REASONS
        or bool(_HTTP_REASON.fullmatch(reason))
        or bool(_POST_STEP_REASON.fullmatch(reason))
    )


def _task_request(plan, cell, credentials):
    optouts = plan.optouts
    persona = cell.personas[0]
    fields = ("skills", "themes", "audiences", "platforms", "exclusions")
    context = {
        name: tuple(
            text
            for text in cell.persona_values(name)
            if not unsafe_text(text, credentials, optouts)
        )
        for name in fields
    }
    context["description"] = " ".join(
        text
        for text in dict.fromkeys(spec.description for spec in cell.personas)
        if not unsafe_text(text, credentials, optouts)
    )
    for value in [
        cell.subject,
        *(part for identity in cell.accounts for part in identity),
        *([cell.creator.name] if cell.creator else []),
        *(
            [cell.org.name, *(board.id for board in cell.org.job_boards)]
            if cell.org
            else []
        ),
    ]:
        if unsafe_text(value, credentials, optouts):
            raise CallBlocked("study target includes disallowed information")
    return search_task(
        cell.task,
        replace(persona, id=cell.subject, **context),
        creator=cell.creator,
        org=cell.org,
        optouts=optouts,
    )


def _execute_step(
    plan,
    cell,
    step,
    meter,
    transport,
    model,
    credentials,
    query,
    written,
    sleep,
    *,
    writer_blocked,
    writer_failure=None,
    current_day=None,
    source_allowed=None,
    source_text_allowed=None,
    on_withdrawn=None,
    metrics_names=False,
):
    optouts = plan.optouts
    if step in plan.profiles:
        prof = plan.profiles[step]
        if step == _RETIRED_SONAR or not search_bounds(prof):
            raise BillingShapeUnpinned("search arm has no pinned billing shape")
        if prof.credential not in credentials.credentials:
            return step_result("unavailable", [], [], "missing_credential")
        if prof.needs_writer and written is None:
            if writer_blocked:
                raise CallBlocked("query writer blocked")
            if writer_failure is not None:
                return writer_failure.result("unavailable")
            return step_result("unavailable", [], [], "query_writer_unavailable")
        search = run_search_arm(
            prof,
            query,
            run_date=plan.day,
            current_day=current_day,
            extractor_model=plan.extractor_model,
            extractor=lambda payload: model.ask(payload, meter),
            transport=SearchTransport(transport, prof, meter),
            resolver=credentials,
            written_queries=written,
            optouts=optouts,
            sleep=sleep,
            source_allowed=source_allowed,
            source_text_allowed=source_text_allowed,
            on_withdrawn=on_withdrawn,
        )
        traps = [{"reason": drop.reason} for drop in search.evidence.dropped]
        status = _status(search.status)
        reason = None if status == "ok" else step_reason(search.error)
        return step_result(
            status,
            search.evidence.records,
            traps,
            reason,
            search.reply_shapes or search.evidence.reply_shapes,
            **(
                {
                    "error_class": search.error_class,
                    "stage": search.stage,
                    "timeout_seconds": search.timeout_seconds,
                }
                if status in _FAILED
                else {}
            ),
        )
    if cell.task not in _STRUCTURED[step]:
        return "not_applicable", [], []
    accounts = _accounts(cell, step)
    if not accounts:
        return "not_applicable", [], []
    runner = StructuredArms(
        transport=transport,
        resolver=credentials,
        ledger=meter,
        firecrawl_tools=plan.tools,
        sleep=sleep,
        request_allowed=meter.check_day,
    )
    records, traps = [], []
    status, reason, detail = "ok", None, {}
    for account in accounts:
        if step == FIRECRAWL_STRUCTURED and any(
            (_identity(account)[0], kind) not in plan.tools
            for kind in _groups(cell.task)
        ):
            status, reason = "blocked", reason or "tool_not_approved"
            continue
        try:
            result = runner.execute(
                step,
                ArmCell(
                    cell.task,
                    cell.subject,
                    plan.day,
                    query.query,
                    account,
                    cell.org,
                    optouts,
                    on_withdrawn,
                    metrics_names=metrics_names,
                    method_version=getattr(plan, "method_version", METHOD_VERSION),
                ),
            )
        except CallBlocked:
            status, reason = "blocked", "call_blocked"
            continue
        except ArmError as exc:
            if status != "blocked":
                status, reason = "failed", "arm_error"
                detail = detail or _raised(exc)
            continue
        records.extend(result.records)
        traps.extend(asdict(trap) for trap in result.traps)
    return step_result(
        status,
        records,
        traps,
        None if status == "ok" else reason,
        **(detail if status == "failed" else {}),
    )


def collect_steps(
    plan,
    cell,
    steps,
    execute,
    credentials,
    *,
    benchmark_arm=None,
    current_day=None,
    comparison_records=None,
):
    """Union discovery evidence and stop at the first usable result for other tasks."""
    records, traps, outcomes = {}, [], []
    selected = None
    for step in steps:
        if selected is not None and step not in _STRUCTURED:
            continue
        usable = False
        outcome = None
        detail = {}
        try:
            outcome = execute(step)
            status, raw, hits = outcome
            reason = getattr(outcome, "reason", None)
            traps.extend(hits)
            for row in raw:
                evidence = project(
                    row,
                    cell,
                    benchmark_arm or step,
                    current_day() if current_day else plan.day,
                    credentials,
                    plan.optouts,
                    metrics_names=benchmark_arm is None,
                )
                if evidence is not None:
                    usable = True
                    key = tuple(
                        value for key, value in evidence.items() if key != "via"
                    )
                    record = records.setdefault(key, {**evidence, "source_arms": []})
                    if step not in record["source_arms"]:
                        record["source_arms"].append(step)
        except (ObservationEnded, SubscriptionLoginError):
            raise
        except BillingShapeUnpinned:
            status, reason = "blocked", "billing_shape_unpinned"
        except CallBlocked:
            status, reason = "blocked", "call_blocked"
        except CredentialUnavailable:
            status, reason = "unavailable", "credential_unavailable"
        except ArmError as exc:
            status, reason, detail = "failed", "arm_error", _raised(exc)
        except PersonaError as exc:
            status, reason, detail = "failed", "persona_error", _raised(exc)
        except (OSError, URLError) as exc:
            status, reason, detail = "failed", "io_error", _raised(exc)
        except (ValueError, TypeError, KeyError) as exc:
            status, reason, detail = "failed", "invalid_data", _raised(exc)
        saved = {"arm": step, "status": status}
        if status not in {"ok", "not_applicable"}:
            saved["reason"] = reason if valid_step_reason(reason) else "unspecified"
        elif status == "ok" and not usable:
            saved["reason"] = "no_usable_evidence"
        if shapes := getattr(outcome, "reply_shapes", ()):
            saved["reply_shapes"] = list(shapes)
        detail = {**getattr(outcome, "detail", {}), **detail}
        if status != "ok" and status != "not_applicable":
            saved.update(_saved_detail(detail))
        if status in _FAILED:
            # Every failed step explains itself: a step that carried no detail gets
            # the stage its reason code names.
            for key, value in _reason_detail(saved.get("reason")).items():
                saved.setdefault(key, value)
        outcomes.append(saved)
        if (
            selected is None
            and cell.task != "discovery"
            and any(record["field"] != "creator_name" for record in records.values())
        ):
            if comparison_records is None:
                break
            selected = [
                {**row, "source_arms": list(row["source_arms"])}
                for row in records.values()
            ]
    if comparison_records is not None:
        comparison_records.extend(
            row for row in records.values() if row["field"] in {"post", "followers"}
        )
    return selected if selected is not None else list(records.values()), traps, outcomes


def _cell_result(plan, cell, arm, execute, meter, credentials):
    started = time.monotonic()
    steps = plan.recipe.tasks[cell.task] if arm == RECIPE_ARM else (arm,)
    records, traps, outcomes = collect_steps(
        plan, cell, steps, execute, credentials, benchmark_arm=arm
    )
    status = "ok" if records else outcomes[-1]["status"]
    return {
        "status": status,
        "arm": arm,
        "observation_date": plan.day.isoformat(),
        "request": {
            "task": cell.task,
            "subject": cell.subject,
            "steps": list(steps),
            "accounts": [list(identity) for identity in sorted(cell.accounts)],
            "job_boards": [asdict(board) for board in cell.org.job_boards]
            if cell.org
            else [],
        },
        "steps": outcomes,
        "records": records,
        "traps": traps,
        "cost": meter.cost,
        "latency_ms": round((time.monotonic() - started) * 1000, 3),
    }


def _run_task(plan, cell, ledger, credentials, transport, model, sleep, *, check_stopped=None):
    counts = Counter()
    arms = plan.pin["arms"]
    if today() != plan.day:
        raise ObservationEnded("the study's UTC observation day has ended")
    remaining = [
        arm for arm in arms if not cell_path(plan.directory, cell, arm).is_file()
    ]
    counts["resumed"] += len(arms) - len(remaining)
    if not remaining:
        return counts
    query = _task_request(plan, cell, credentials)
    written = None
    writer_blocked = False
    writer_steps = set(remaining)
    if RECIPE_ARM in writer_steps:
        writer_steps.update(plan.recipe.tasks[cell.task])
    writer_profiles = [
        prof
        for arm, prof in plan.profiles.items()
        if arm != _RETIRED_SONAR
        and arm in writer_steps
        and prof.needs_writer
        and prof.credential in credentials.credentials
    ]
    writer_arm = next(
        (prof.arm_id for prof in writer_profiles if prof.arm_id in remaining),
        RECIPE_ARM,
    )
    writer_failure = None
    if writer_profiles:
        writer_meter = Meter(
            ledger, writer_arm, plan.arm_cap, plan.day,
            run_cell=cell.id, check_stopped=check_stopped,
        )

        def write(payload):
            try:
                return model.ask(payload, writer_meter)
            except (CallBlocked, ObservationEnded, SubscriptionLoginError) as exc:
                raise _WriterInterrupted from exc

        try:
            written, writer_failure = write_queries_for(
                query, writer_profiles, write, credentials, plan.study.optouts
            )
        except _WriterInterrupted as exc:
            # A signed-out subscription fails every later call: stop the run.
            if isinstance(exc.__cause__, (ObservationEnded, SubscriptionLoginError)):
                raise exc.__cause__ from None
            writer_blocked = True
    for arm in remaining:
        meter = Meter(
            ledger, arm, plan.arm_cap, plan.day,
            run_cell=cell.id, check_stopped=check_stopped,
        )
        if arm == writer_arm and writer_profiles:
            meter.credits = writer_meter.credits

        def execute(step):
            meter.check_day()
            return _execute_step(
                plan,
                cell,
                step,
                meter,
                transport,
                model,
                credentials,
                query,
                written,
                sleep,
                writer_blocked=writer_blocked,
                writer_failure=writer_failure,
            )

        result = _cell_result(plan, cell, arm, execute, meter, credentials)
        spent, unreconciled = ledger.run_cell_balance(arm, cell.id)
        result["cost"].update(usd=float(spent), unreconciled_usd=float(unreconciled))
        if credentials.contains_secret(result):
            raise PersonaError("study artifact includes disallowed information")
        atomic_write_json(cell_path(plan.directory, cell, arm), result)
        counts[result["status"]] += 1
    return counts


def extractor_basis(pin):
    """The extractor's billing basis in a run pin: "api", or its harness and auth."""
    harness = pin.get("extractor_harness") if isinstance(pin, dict) else None
    return "api" if not isinstance(harness, dict) else dict(harness)


def _describe_basis(basis):
    if basis == "api":
        return "the paid OpenAI extractor"
    detail = [f"{basis.get('harness_auth')} auth"]
    if basis.get("claude_broker_provider"):
        detail.append(f"{basis['claude_broker_provider']} broker provider")
    return f"the {basis.get('harness')} subscription extractor ({', '.join(detail)})"


def _harness_model(plan, factory):
    harness = plan.pin["extractor_harness"]["harness"]
    if factory is None:
        raise PersonaError("persona harness extraction needs a harness transport")
    return HarnessModel(
        factory(harness, plan.extractor_model), harness, plan.extractor_model
    )


def run(
    plan,
    *,
    approved=None,
    transport=None,
    resolver=None,
    model=None,
    sleep=time.sleep,
    harness_transport=None,
):
    if Decimal(plan.view["estimated_study_usd"]) > plan.cap:
        raise PersonaError("full-study estimate exceeds the approved cap")
    if load_recipe(plan.recipe_path, plan.executors).pin() != plan.recipe.pin():
        raise PersonaError("approved persona recipe changed")
    if (
        profiles.load_shared(module_root() / PROFILE_DIR).sha256
        != plan.pin["shared_profile"]
    ):
        raise PersonaError("approved shared persona query configuration changed")
    if today() != plan.day:
        raise ObservationEnded("the study's UTC observation day has ended")
    manifest = plan.directory / "manifest.json"
    if manifest.is_file():
        started = extractor_basis(read_json(manifest))
        if started != extractor_basis(plan.pin):
            raise PersonaError(
                f"persona run started on {_describe_basis(started)} and cannot "
                f"resume on {_describe_basis(extractor_basis(plan.pin))}; "
                "rerun with the original extractor flags"
            )
    pin = (
        approved
        if approved is not None
        else (read_json(manifest) if manifest.is_file() else None)
    )
    if pin != plan.pin:
        raise PersonaError("persona run requires a matching approved dry-run plan")
    subscription = "extractor_harness" in plan.pin
    # A subscription writer and extractor need no OpenAI key: never read one.
    credentials = credentials_for(
        resolver if resolver is not None else CredentialResolver(),
        plan.profiles,
        openai=not subscription,
    )
    if credentials.contains_secret(plan.pin):
        raise PersonaError("study metadata contains disallowed information")
    transport = (
        transport if transport is not None else UrllibTransport(follow_redirects=False)
    )
    if model is None:
        model = (
            _harness_model(plan, harness_transport)
            if subscription
            else JsonModel(plan.extractor_model, transport, credentials)
        )
    if model.model_id != plan.extractor_model:
        raise PersonaError("persona extractor must match the approved model")
    ledger = StudyLedger(plan.directory, max_usd=plan.cap)
    with run_lock(plan.directory):
        if manifest.is_file() and read_json(manifest) != plan.pin:
            raise PersonaError("persona run differs from the existing study manifest")
        ledger.bind("set_sha256", plan.pin["set_sha256"])
        ledger.bind("observation_date", plan.pin["observation_date"])
        ledger.bind("x_request_bound_units", str(_units(plan.pin["x_request_max_usd"])))
        if not manifest.is_file():
            atomic_write_json(manifest, plan.pin)
        counts = Counter()

        stopped = Event()
        stop_reason = {}

        def check_stopped():
            if stopped.is_set():
                raise SubscriptionLoginError(stop_reason["login"])

        def execute_task(cell):
            load_gate.wait(stop=lambda: stopped.is_set() or today() != plan.day)
            check_stopped()
            try:
                return _run_task(
                    plan, cell, ledger, credentials, transport, model, sleep,
                    check_stopped=check_stopped,
                )
            except SubscriptionLoginError as exc:
                stop_reason.setdefault("login", str(exc))
                stopped.set()
                raise

        if plan.workers == 1:
            for cell in plan.cells:
                counts.update(execute_task(cell))
        else:
            with ThreadPoolExecutor(max_workers=plan.workers) as pool:
                futures = [pool.submit(execute_task, cell) for cell in plan.cells]
                try:
                    for future in as_completed(futures):
                        counts.update(future.result())
                except SubscriptionLoginError:
                    for future in futures:
                        future.cancel()
                    raise
        return {
            "cells_by_status": dict(counts),
            "study_committed_usd": str(ledger.total()),
        }
