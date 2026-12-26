"""Run a published persona recipe against standalone professional criteria."""

from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time

from ..catalog import module_root
from ..insight.run import Ledger
from ..judge_transport import APPROVAL_REQUESTED
from ..providers import CredentialResolver, UrllibTransport
from .arms.evidence import _URL_IN_VALUE
from .arms.records import post_link, profile
from .arms.search import load_search_profiles
from .arms.structured import _community_url, _job_url
from .artifacts import unsafe_text
from .billing import (
    CallBlocked,
    JsonModel,
    Meter,
    MODEL_RATES,
    ModelApprovalRequested,
    SubscriptionLoginError,
    search_bounds,
    today,
)
from .catalog import JobBoard, SET_DIR, TargetOrg, load_persona
from .first_party import _BOARD_URLS
from .policy import (
    FOLLOWER_FLOOR,
    Creator,
    OptOuts,
    PersonaError,
    PublicAccount,
    _name_key,
    load_optouts,
)
from .recipe import load_recipe
from .report import SCHEMA
from .run import (
    Cell,
    _CREDENTIALS,
    _STRUCTURED,
    _WriterInterrupted,
    _execute_step,
    step_result,
    _task_request,
    collect_steps,
    credentials_for,
    recipe_executors,
    write_queries_for,
)
from .spend import _units

DEFAULT_MODEL = next(iter(MODEL_RATES))


def init_persona(path: Path):
    template = (module_root() / SET_DIR / "persona.template.yaml").read_text(
        encoding="utf-8"
    )
    try:
        with path.open("x", encoding="utf-8") as stream:
            stream.write(template)
    except OSError:
        raise PersonaError("cannot write persona template to a new file") from None


def newest_recipe(root: Path | None = None) -> Path:
    root = root or module_root()
    found = []
    for reports in dict.fromkeys((Path.cwd() / "reports", root / "reports")):
        for summary in reports.glob("[0-9][0-9][0-9][0-9]-*/summary.json"):
            recipe = summary.with_name("recipe.yaml")
            if not recipe.is_file():
                continue
            try:
                day = date.fromisoformat(summary.parent.name[:10])
                data = json.loads(summary.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("schema") == SCHEMA:
                found.append((day, summary.parent.name, recipe))
    if not found:
        raise PersonaError("no published persona recipe is available; supply --recipe")
    # In a date/name tie prefer the first location (the current checkout).
    return max(found, key=lambda entry: entry[:2])[2]


def _optout_files(persona_path, *extra):
    shipped = module_root() / SET_DIR / "optout.txt"
    local = persona_path.with_name("optout.txt")
    paths = [shipped]
    if local.is_file():
        paths.append(local)
    paths.extend(path for path in extra if path is not None)
    return tuple(dict.fromkeys(paths))


def _optouts(persona_path, *extra):
    result = OptOuts()
    for path in _optout_files(persona_path, *extra):
        more = load_optouts(path)
        result = OptOuts(
            result.handles | more.handles,
            result.accounts | more.accounts,
            result.names | more.names,
        )
    return result


class _PackLedger:
    """Give the shared per-attempt meter the INS ledger's reservation interface."""

    def __init__(self, path, cap):
        self.cap_units = _units(cap)
        self.committed_units = 0
        self.ledger = Ledger(
            path,
            max_usd=float(cap),
            arm_caps={},
            persist_reservations=True,
            private=True,
        )
        self.overrun = False

    def reserve(self, arm, bound, *, arm_max_usd):
        # The INS ledger uses float amounts and a tolerance. Research checks in
        # exact nanodollars before asking it to reserve.
        units = _units(bound)
        if self.overrun or self.committed_units + units > self.cap_units:
            return None
        if not self.ledger.reserve(arm, float(bound)):
            return None
        self.committed_units += units
        return arm, bound

    def settle(self, attempt, charge):
        arm, bound = attempt
        self.ledger.settle(arm, float(bound), float(charge))
        self.committed_units += _units(charge) - _units(bound)
        if charge > bound:
            self.overrun = True
            raise CallBlocked("provider charged more than its reserved bound")

    def total(self):
        return Decimal(self.committed_units) / 10**9


@dataclass(frozen=True)
class _Execution:
    optouts: OptOuts
    profiles: dict
    tools: dict
    extractor_model: str
    day: date


@dataclass(frozen=True)
class Voice:
    account: PublicAccount
    names: tuple[str, ...]
    counts: list[dict]
    named: bool
    metrics: list[dict]
    content: list[dict]
    comparison_records: list[dict] = field(default_factory=list)


class _Research:
    def __init__(self, plan, recipe, ledger, cap, credentials, transport, model, sleep):
        self.plan, self.recipe, self.ledger, self.cap = plan, recipe, ledger, cap
        self.credentials, self.transport, self.model, self.sleep = (
            credentials,
            transport,
            model,
            sleep,
        )
        self.outcomes = defaultdict(list)
        self.comparison_records = {}
        self.comparison_outcomes = []
        self._pending_comparisons = []

    def withdraw(self, url, name):
        if account := profile(url):
            optouts = self.plan.optouts
            key = _name_key(name) if name else ""
            names = optouts.names | {key} if key else optouts.names
            self.plan = replace(
                self.plan,
                optouts=replace(
                    optouts, accounts=optouts.accounts | {account[:2]}, names=names
                ),
            )

    def cell(self, cell):
        plan = replace(self.plan, day=today())
        try:
            query = _task_request(plan, cell, self.credentials)
        except PersonaError as exc:
            reason = "call_blocked" if isinstance(exc, CallBlocked) else "persona_error"
            self.outcomes[cell.task].append({"status": "blocked", "reason": reason})
            return []
        steps = self.recipe.tasks[cell.task]
        written = None
        writer_failure = None
        writer_attempted = False
        writer_block_reason = None

        def safe(raw):
            return not unsafe_text(raw, self.credentials, self.plan.optouts)

        def source_allowed(url):
            if not safe(url):
                return False
            if cell.task == "discovery":
                return profile(url) is not None
            if cell.org:
                return _job_url(url, cell.org) is not None
            if cell.task == "communities":
                return _community_url(url) is not None
            evidence = profile(url) or post_link(url)
            return bool(
                evidence
                and any(
                    evidence[0] == platform and evidence[1] in (handle, None)
                    for platform, handle in cell.accounts
                )
            )

        def execute(step):
            nonlocal written, writer_failure, writer_attempted, writer_block_reason
            prof = self.plan.profiles.get(step)
            credential = prof.credential if prof else _CREDENTIALS[step]
            if credential not in self.credentials.credentials:
                return step_result("unavailable", [], [], "missing_credential")
            if (
                prof
                and isinstance(self.model, JsonModel)
                and "openai" not in self.credentials.credentials
            ):
                return step_result("unavailable", [], [], "missing_credential")
            if prof and not search_bounds(prof):
                return step_result("blocked", [], [], "billing_shape_unpinned")
            # Research can span UTC dates while retaining one spend cap.
            meter = Meter(self.ledger, step, self.cap, day=None)
            if prof and prof.needs_writer:
                if not writer_attempted:
                    writer_attempted = True

                    def write(payload):
                        try:
                            return self.model.ask(payload, meter)
                        except (
                            CallBlocked,
                            ModelApprovalRequested,
                            SubscriptionLoginError,
                        ) as exc:
                            raise _WriterInterrupted from exc

                    try:
                        written, writer_failure = write_queries_for(
                            query,
                            [prof],
                            write,
                            self.credentials,
                            self.plan.optouts,
                        )
                    except _WriterInterrupted as exc:
                        if isinstance(exc.__cause__, SubscriptionLoginError):
                            raise exc.__cause__ from None
                        writer_block_reason = (
                            APPROVAL_REQUESTED
                            if isinstance(exc.__cause__, ModelApprovalRequested)
                            else "call_blocked"
                        )
                if writer_block_reason:
                    return step_result("blocked", [], [], writer_block_reason)
                if written is None:
                    if writer_failure is not None:
                        return writer_failure.result("blocked")
                    return step_result("blocked", [], [], "query_writer_unavailable")
            return _execute_step(
                replace(self.plan, day=plan.day),
                cell,
                step,
                meter,
                self.transport,
                self.model,
                self.credentials,
                query,
                written,
                self.sleep,
                writer_block_reason=None,
                current_day=today,
                source_allowed=source_allowed,
                source_text_allowed=safe,
                on_withdrawn=self.withdraw,
                metrics_names=True,
            )

        records, _, outcomes = collect_steps(
            plan, cell, steps, execute, self.credentials, current_day=today
        )
        self.outcomes[cell.task].extend(outcomes)
        if cell.task == "metrics":
            comparison = self.comparison_records.setdefault(cell.subject, [])
            comparison.extend(
                row for row in records if row["field"] in {"post", "followers"}
            )
            remaining = [step for step in steps[len(outcomes) :] if step in _STRUCTURED]
            if remaining:
                self._pending_comparisons.append((cell, remaining, execute, comparison))
        return records

    def complete_comparisons(self, voices):
        for cell, steps, execute, comparison in self._pending_comparisons:
            try:
                _task_request(self.plan, cell, self.credentials)
            except CallBlocked:
                continue
            records, _, outcomes = collect_steps(
                self.plan,
                cell,
                steps,
                execute,
                self.credentials,
                current_day=today,
                collect_all=True,
            )
            comparison.extend(
                row for row in records if row["field"] in {"post", "followers"}
            )
            self.comparison_outcomes.extend(outcomes)
        self._pending_comparisons.clear()
        finalized = []
        for voice in voices:
            counts = voice.counts + [
                row for row in voice.comparison_records if row["field"] == "followers"
            ]
            if voice.named and not _eligible_to_name(counts):
                names = set(voice.names) | {
                    row["value"]
                    for row in voice.metrics
                    if row["field"] == "creator_name"
                }
                voice = replace(voice, named=False, names=tuple(sorted(names)))
            finalized.append(voice)
        return finalized

    def discover(self, persona):
        rows = self.cell(Cell("discovery", "research", (persona,)))
        for row in rows:
            if row["field"] == "creator_name" and self.plan.optouts.matches_name(
                row["value"]
            ):
                self.withdraw(row["source_url"], row["value"])
        allowed_platforms = {
            "x" if platform == "twitter" else platform for platform in persona.platforms
        }
        by_profile = defaultdict(list)
        for row in rows:
            platform, handle, url = profile(row["source_url"])
            if platform in allowed_platforms and not unsafe_text(
                url, self.credentials, self.plan.optouts
            ):
                by_profile[platform, handle, url].append(row)
        return sorted(by_profile.items())


def _mkdir_pack(directory, created):
    missing = []
    for parent in directory.parents:
        if parent.is_dir():
            break
        missing.append(parent)
    for parent in reversed(missing):
        try:
            parent.mkdir()
        except FileExistsError:
            if not parent.is_dir():
                raise
        else:
            created.append(parent)
    directory.mkdir()
    created.append(directory)


def research(
    persona_path: Path,
    directory: Path,
    *,
    max_usd,
    recipe_path=None,
    extractor_model=DEFAULT_MODEL,
    tools=None,
    optout_path=None,
    resolver=None,
    transport=None,
    model=None,
    sleep=time.sleep,
):
    from .pack import write_pack

    persona = load_persona(persona_path)
    profiles = {
        arm: prof for arm, prof in load_search_profiles().items() if prof.runnable
    }
    recipe = load_recipe(recipe_path or newest_recipe(), recipe_executors(profiles))
    if extractor_model not in MODEL_RATES or (
        model is not None and model.model_id != extractor_model
    ):
        raise PersonaError("extractor model has no matching verified request bounds")
    cap = Decimal(_units(max_usd)) / 10**9
    optouts = _optouts(persona_path, optout_path)
    plan = _Execution(optouts, profiles, tools or {}, extractor_model, today())
    created = []
    published = False
    ledger = None
    try:
        try:
            _mkdir_pack(directory, created)
        except OSError:
            raise PersonaError("research requires a new pack directory") from None
        credentials = credentials_for(
            resolver if resolver is not None else CredentialResolver(), profiles
        )
        _validate_persona(persona, recipe, credentials, optouts)
        if transport is None:
            transport = UrllibTransport(follow_redirects=False)
        if model is None:
            model = JsonModel(extractor_model, transport, credentials)
        with TemporaryDirectory(dir=directory.parent, prefix=".persona-pack-") as work:
            ledger = _PackLedger(Path(work) / "ledger.json", cap)
            runner = _Research(
                plan, recipe, ledger, cap, credentials, transport, model, sleep
            )
            voices = _voices(runner, persona)
            places = runner.cell(Cell("communities", "research", (persona,)))
            signals = {
                org: runner.cell(Cell("org_signals", org, (persona,), org=_target(org)))
                for org in persona.target_orgs
            }
            voices = runner.complete_comparisons(voices)
            bundle = Path(work) / "pack"
            write_pack(bundle, persona, runner, voices, places, signals, today())
            bundle.rename(directory)
            published = True
        return {
            "directory": str(directory),
            "committed_usd": str(ledger.total()),
            "cap_usd": str(cap),
        }
    except OSError:
        spend = f" (${ledger.total():f} committed)" if ledger is not None else ""
        raise PersonaError(f"could not write the persona research pack{spend}") from None
    finally:
        if not published:
            for path in reversed(created):
                with suppress(OSError):
                    path.rmdir()


def _validate_persona(persona, recipe, credentials, optouts):
    values = (
        persona.id,
        persona.description,
        *persona.skills,
        *persona.themes,
        *persona.audiences,
        *persona.platforms,
        *persona.exclusions,
        *persona.target_orgs,
    )
    if any(
        unsafe_text(value, credentials, optouts)
        or _URL_IN_VALUE.search(value)
        or re.search(r"(?<!\w)@[\w.-]+", value)
        for value in values
    ):
        raise PersonaError(
            "use public research criteria and list excluded identities in optout.txt"
        )
    if credentials.contains_secret(recipe.pin()):
        raise PersonaError("recipe metadata includes disallowed information")


def _target(org):
    return TargetOrg(
        org, org, tuple(JobBoard(provider, org) for provider in _BOARD_URLS)
    )


def _eligible_to_name(counts):
    return any(row["as_of"] for row in counts) and all(
        row["value"] >= FOLLOWER_FLOOR for row in counts
    )


def _voices(runner, persona):
    voices = []
    for index, ((platform, handle, url), discovery) in enumerate(
        runner.discover(persona), 1
    ):
        subject = f"account-{index:02d}"
        names = {row["value"] for row in discovery if row["field"] == "creator_name"}
        counts = [row for row in discovery if row["field"] == "followers"]
        can_name = _eligible_to_name(counts)
        account = PublicAccount(platform, handle, public_url=url)
        metrics, content = [], []
        comparison = []
        if can_name:
            creator = Creator(subject, f"@{handle}", True, (account,))
            metrics = runner.cell(Cell("metrics", subject, (persona,), creator=creator))
            counts.extend(row for row in metrics if row["field"] == "followers")
            comparison = runner.comparison_records.get(subject, [])
            can_name = _eligible_to_name(counts)
            if can_name:
                content = runner.cell(
                    Cell("content", subject, (persona,), creator=creator)
                )
        if not can_name:
            names.update(
                row["value"] for row in metrics if row["field"] == "creator_name"
            )
        voices.append(
            Voice(
                account,
                tuple(sorted(names)),
                counts,
                can_name,
                metrics,
                content,
                comparison,
            )
        )
    return voices
