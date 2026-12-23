"""Question sets and frozen arm profiles for the insight bench.

A question set is ``catalogs/insight/<set_id>.json``. A profile is
``config/insight/profiles/<arm>.<operation>[.<variant>].json``: the exact request
one vendor operation receives, with ``{{PLACEHOLDER}}`` slots for the question,
and ``_shared.json`` holds the shared research brief and query-writer prompt.
Everything is hashed into the run manifest, so a resumed run refuses a change.

Profiles name an HTTPS API or a supported native harness. A profile with
pending vendor terms or an unsupported execution surface cannot run.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import cache
from pathlib import Path
from typing import Any, Mapping

from ..catalog import module_root
from ..cost_model import PriceTable, load_price_table
from ..harnesses import claude_code as claude_code_harness
from ..schema import SchemaError

SET_DIR = Path("catalogs/insight")
PROFILE_DIR = Path("config/insight/profiles")
# Key slot named in a profile header ("<EXA_API_KEY>") -> CredentialResolver id.
KEY_SLOTS = {
    "EXA_API_KEY": "exa",
    "PARALLEL_API_KEY": "parallel-web",
    "TAVILY_API_KEY": "tavily",
    "BRAVE_API_KEY": "brave",
    "BRAVE_ANSWERS_KEY": "brave-answers",
    "FIRECRAWL_API_KEY": "firecrawl",
    "PERPLEXITY_API_KEY": "perplexity",
    "ANTHROPIC_API_KEY": "anthropic",
    "OPENAI_API_KEY": "openai",
    "XAI_API_KEY": "xai",
    "GEMINI_API_KEY": "gemini",
    "GEMINI_PLATFORM_ACCESS_TOKEN": "gemini-platform",
}
NATIVE_HARNESSES = {
    "claude-native": "claude-code",
    "codex-native": "codex",
    "grok-native": "grok",
}
VENDOR_TERMS_STATUS = "not run: vendor terms"
_GEMINI_PLATFORM_TOOLS = {"google_search": "googleSearch", "url_context": "urlContext"}
WRITER_SLOTS = frozenset({"OBJECTIVE", "KEYWORD_QUERIES", "FACETS"})
SUCCESS_STATES = frozenset({"completed", "succeeded", "success", "done"})
DEFAULT_BENCH = {"item_chars": 6000, "page_chars": 20000}
_PLACEHOLDER = re.compile(r"\{\{([A-Z_]+)(\.\.\.)?\}\}")
_KEY_SLOT = re.compile(r"<([A-Z_]+)>")
_STOPWORDS = frozenset(
    """a an and are as at be been by can could do does did for from has have how if in into is
    it its of on or so such than that the their them then there these they this those to was
    were what when where which who whom why will with within without about across any each
    other our your you we us also both more most some very""".split()
)


@cache
def _default_price_table() -> PriceTable:
    return load_price_table()


def credit_reservation_rate(vendor: str) -> float:
    """Use the account-independent upper bound for legacy reservations."""
    row = _default_price_table().vendors[vendor]
    return row.get("usd_per_credit_upper_bound", row["usd_per_credit"])


class InsightError(SchemaError):
    """A question set, profile or run cannot be used as given."""


@dataclass(frozen=True)
class InsightSet:
    set_id: str
    title: str
    sha256: str
    context: str
    questions: tuple[Mapping[str, Any], ...]
    baseline: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)

    @property
    def sponsor(self) -> Mapping[str, Any] | None:
        return self.raw.get("sponsor")

    def question(self, qid: str) -> Mapping[str, Any]:
        for question in self.questions:
            if question["id"] == qid:
                return question
        raise InsightError(f"set {self.set_id} has no question {qid}")


@dataclass(frozen=True)
class Shared:
    sha256: str
    research_brief: str
    extractor_brief: str
    writer_prompt: str
    raw: Mapping[str, Any] = field(default_factory=dict)
    bench: Mapping[str, int] = field(default_factory=lambda: dict(DEFAULT_BENCH))

    @property
    def legacy_content(self) -> bool:
        return self.raw.get("frozen_on") == "2026-11-11" and "bench" not in self.raw

    @property
    def writer_version(self) -> str:
        return self.raw.get("query_writer", {}).get("version", "writer-v1")


@dataclass(frozen=True)
class Profile:
    arm_id: str
    arm: str
    operation: str
    kind: str  # "results" (ranked pages) or "answer" (a vendor-written report)
    sha256: str
    raw: Mapping[str, Any]
    est_cost_usd: float
    runnable: bool = True
    not_runnable: str | None = None
    method: str = "POST"
    endpoint: str = ""
    credential: str | None = None
    params: Mapping[str, Any] = field(default_factory=dict)
    post_steps: tuple[Mapping[str, Any], ...] = ()
    poll: Mapping[str, Any] | None = None
    top_k: int = 10
    pace_seconds: float = 0.0
    timeout_seconds: float = 120.0
    default_arm: bool = True
    variant: str | None = None
    harness: str | None = None
    max_resumes: int | None = None
    est_post_steps_usd: float = 0.0
    fanout: int = 0
    followup: Mapping[str, Any] | None = None
    text_fields: tuple[str, ...] = ()
    keep_unique: int | None = None
    max_usd_per_question: float | None = None

    @property
    def headers(self) -> Mapping[str, str]:
        if self.credential == "gemini-platform":
            return {"Authorization": "Bearer <GEMINI_PLATFORM_ACCESS_TOKEN>"}
        return dict(self.raw.get("headers") or {})

    @property
    def reservation_usd(self) -> float:
        if self.harness == claude_code_harness.SPEC.id:
            return max(self.est_cost_usd, float(self.params["max_budget_usd"]))
        return self.est_cost_usd

    @property
    def terms_pending(self) -> bool:
        return (self.raw.get("terms_gate") or {}).get("status") == "pending"

    @property
    def usd_per_credit(self) -> float | None:
        return self.credit_price(_default_price_table()).get("credit_usd")

    def credit_price(self, table: PriceTable) -> dict[str, Any]:
        entry = table.vendors.get(self.credential or self.arm, {})
        if entry.get("meter") == "credits":
            return {
                "credit_usd": entry["usd_per_credit"],
                "credit_usd_source": entry["source"],
                "credit_usd_basis": entry["rate_basis"],
                "credit_usd_as_of": entry["as_of"],
            }
        model = self.raw.get("cost_model")
        value = model.get("usd_per_credit") if isinstance(model, Mapping) else None
        if type(value) in (int, float) and value >= 0:
            return {
                "credit_usd": float(value),
                "credit_usd_source": "profile.cost_model",
            }
        return {}

    @property
    def needs_writer(self) -> bool:
        return self.query_variant or bool(
            slots(
                [self.params, list(self.post_steps), self.raw.get("freshness_overlay")]
            )
            & WRITER_SLOTS
        )

    @property
    def query_variant(self) -> bool:
        return bool(self.fanout or self.followup)

    @property
    def unverified(self) -> list[str]:
        fields = self.raw.get("unverified_fields")
        names = sorted(fields) if isinstance(fields, Mapping) else list(fields or [])
        flag = self.raw.get("unverified")
        if isinstance(flag, list):
            names += [str(item) for item in flag]
        elif flag is True and not names:
            names.append("profile")
        return names


def digest(document: Any) -> str:
    text = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read_json(path: Path, data: bytes | None = None) -> dict[str, Any]:
    try:
        value = json.loads(
            path.read_text(encoding="utf-8") if data is None else data.decode("utf-8")
        )
    except (OSError, json.JSONDecodeError) as exc:
        raise InsightError(f"cannot load {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise InsightError(f"{path} must hold a JSON object")
    return value


def slots(value: Any) -> set[str]:
    return {m.group(1) for m in _PLACEHOLDER.finditer(json.dumps(value))}


def load_set(set_id: str, root: Path | None = None) -> InsightSet:
    path = (root or module_root()) / SET_DIR / f"{set_id}.json"
    return _load_set(path, set_id)


def load_set_file(path: str | Path, *, data: bytes | None = None) -> InsightSet:
    """Load an INS set from a path or from bytes already read and approved for it."""
    path = Path(path)
    return _load_set(
        path, path.stem, topic_filename=path.name.endswith(".set.json"), data=data
    )


def _load_set(
    path: Path, set_id: str, *, topic_filename: bool = False, data: bytes | None = None
) -> InsightSet:
    doc = _read_json(path, data)
    if topic_filename and doc.get("set_id") == set_id.removesuffix(".set"):
        set_id = set_id.removesuffix(".set")
    if doc.get("set_id") != set_id:
        raise InsightError(f"{path}: set_id must equal the file name ({set_id})")
    context = doc.get("context_for_judges")
    if not isinstance(context, str) or not context.strip():
        raise InsightError(f"{path}: context_for_judges is required")
    questions = doc.get("questions")
    if not isinstance(questions, list) or not questions:
        raise InsightError(f"{path}: questions must be a non-empty list")
    seen: set[str] = set()
    for q in questions:
        qid = q.get("id") if isinstance(q, dict) else None
        if not isinstance(qid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", qid) or qid in seen:
            raise InsightError(f"{path}: question ids must be unique short identifiers ({qid!r})")
        seen.add(qid)
        if not isinstance(q.get("text"), str) or not q["text"].strip():
            raise InsightError(f"{path}: question {qid} has no text")
        days = q.get("freshness_days")
        if days is not None and (not isinstance(days, int) or isinstance(days, bool) or days < 1):
            raise InsightError(f"{path}: question {qid} freshness_days must be a positive integer")
    sponsor = doc.get("sponsor")
    if sponsor is not None and not (
        isinstance(sponsor, dict) and isinstance(sponsor.get("name"), str) and sponsor["name"].strip()
        and isinstance(sponsor.get("disclosure"), str) and sponsor["disclosure"].strip()
        and isinstance(sponsor.get("products", []), list)
    ):
        raise InsightError(f"{path}: sponsor needs a name, a disclosure and a list of products (vendor arms)")
    baseline = None
    if doc.get("baseline"):
        set_directory = path.parent.resolve()
        baseline_path = (set_directory / str(doc["baseline"])).resolve()
        if set_directory not in baseline_path.parents:
            raise InsightError(f"{path}: baseline must live under the set file's directory")
        try:
            baseline = baseline_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise InsightError(f"cannot read baseline {baseline_path}: {exc}") from exc
    return InsightSet(set_id=set_id, title=str(doc.get("title") or set_id),
                      sha256=digest({"set": doc, "baseline": baseline}), context=context,
                      questions=tuple(questions), baseline=baseline, raw=doc)


def parse_shared(doc: Mapping[str, Any], where: str) -> Shared:
    bench = doc.get("bench", {})
    if not isinstance(bench, Mapping):
        raise InsightError(f"{where}: bench must be an object")
    budgets = {
        key: _positive_int(bench.get(key, default), key, where)
        for key, default in DEFAULT_BENCH.items()
    }
    try:
        return Shared(
            sha256=digest(doc),
            research_brief=str(doc["research_brief_template"]),
            extractor_brief=str(doc.get("extractor_brief_template") or ""),
            writer_prompt=str(doc["query_writer"]["prompt"]),
            raw=doc,
            bench=budgets,
        )
    except (KeyError, TypeError) as exc:
        raise InsightError(
            f"{where}: needs research_brief_template and query_writer.prompt"
        ) from exc


def load_shared(directory: Path | None = None) -> Shared:
    path = (directory or module_root() / PROFILE_DIR) / "_shared.json"
    return parse_shared(_read_json(path), str(path))


def _endpoint(raw: Any) -> tuple[str, str] | None:
    """``"POST https://..."`` or a bare URL; None when it is not an HTTPS API."""
    text = str(raw or "").strip()
    method = "POST"
    if text.split(" ", 1)[0] in ("GET", "POST"):
        method, text = (part.strip() for part in text.split(" ", 1))
    return (method, text) if re.fullmatch(r"https://\S+", text) else None


def _poll(spec: Any, where: str) -> tuple[dict[str, Any] | None, float | None]:
    if not isinstance(spec, Mapping):
        return None, None
    timeout = spec.get("timeout_s")
    timeout = float(timeout) if isinstance(timeout, (int, float)) else None
    if not spec.get("poll_endpoint"):
        return None, timeout  # synchronous or one streamed response: read whole
    status = _endpoint(spec["poll_endpoint"])
    names = re.findall(r"\{(\w+)\}", status[1]) if status else []
    if not names:
        raise InsightError(f"{where}: async.poll_endpoint must be an https URL with an {{id}} slot")
    terminal = list(spec.get("terminal_states") or ("completed", "failed", "cancelled"))
    done = [s for s in terminal if s in SUCCESS_STATES] or ["completed"]
    result = _endpoint(spec.get("result_endpoint"))
    stop = _endpoint(str(spec.get("on_timeout") or "").split(" (")[0])
    return {
        "status_url": status[1], "id_name": names[-1],
        "result_url": result[1] if result else None,
        "stop": stop, "interval_seconds": float(spec.get("interval_s") or 10),
        "done": done, "failed": [s for s in terminal if s not in done] or ["failed", "cancelled"],
    }, timeout


def _query_limit(spec: Any, field: str, upper: int, where: str) -> int:
    limit = spec.get("max_queries") if isinstance(spec, Mapping) else None
    if type(limit) is not int or not 1 <= limit <= upper:
        raise InsightError(
            f"{where}: {field}.max_queries must be an integer from 1 to {upper}"
        )
    return limit


def _positive_int(value: Any, field_name: str, where: str) -> int:
    if type(value) is not int or value < 1:
        raise InsightError(f"{where}: {field_name} must be a positive integer")
    return value


def parse_profile(doc: Mapping[str, Any], where: str) -> Profile:
    arm, operation = doc.get("arm"), doc.get("operation")
    if not isinstance(arm, str) or not re.fullmatch(r"[a-z][a-z0-9-]{1,31}", arm):
        raise InsightError(f"{where}: arm must be a short lowercase vendor name")
    if not isinstance(operation, str) or not re.fullmatch(r"[a-z][a-z-]{1,23}", operation):
        raise InsightError(f"{where}: operation must be a short lowercase name")
    variant = doc.get("variant")
    if variant is not None and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,23}", str(variant)):
        raise InsightError(f"{where}: variant must be a short lowercase name")
    est = doc.get("est_cost_usd_per_question")
    if type(est) not in (int, float) or not math.isfinite(est) or est < 0:
        raise InsightError(
            f"{where}: est_cost_usd_per_question must be a finite non-negative number"
        )
    post_est = doc.get("est_cost_usd_post_steps", 0.0)
    if type(post_est) not in (int, float) or not 0 <= post_est <= est or (
        post_est and not doc.get("post_steps")
    ):
        raise InsightError(f"{where}: est_cost_usd_post_steps must be within the total estimate and backed by post_steps")
    max_usd = doc.get("max_usd_per_question")
    if max_usd is not None and (
        type(max_usd) not in (int, float) or not 0 <= max_usd < float("inf")
    ):
        raise InsightError(
            f"{where}: max_usd_per_question must be a finite non-negative number"
        )
    kind = str(doc.get("kind") or ("results" if operation == "search" else "answer"))
    if kind not in ("results", "answer"):
        raise InsightError(f"{where}: kind must be results or answer")
    text_fields = doc.get("text_fields", [])
    if not isinstance(text_fields, list) or not all(
        isinstance(key, str) and key.strip() for key in text_fields
    ):
        raise InsightError(
            f"{where}: text_fields must be an ordered list of field names"
        )
    keep_unique = doc.get("keep_unique")
    if keep_unique is not None:
        keep_unique = _positive_int(keep_unique, "keep_unique", where)
    base = dict(
        arm_id=".".join(filter(None, (arm, operation, variant))),
        arm=arm,
        operation=operation,
        kind=kind,
        sha256=digest(doc),
        raw=copy.deepcopy(dict(doc)),
        est_cost_usd=float(est),
        est_post_steps_usd=float(post_est),
        variant=variant,
        default_arm=doc.get("default_arm", not doc.get("optional") and variant is None)
        is not False,
        text_fields=tuple(text_fields),
        keep_unique=keep_unique,
        max_usd_per_question=max_usd,
    )
    if doc.get("structured_answer") and (
        base["default_arm"]
        or kind != "answer"
        or operation != "research"
        or arm not in ("exa", "parallel", "tavily")
    ):
        raise InsightError(
            f"{where}: structured_answer requires a supported opt-in research profile"
        )
    excluded = doc.get("source_exclude_domains", [])
    if (
        not isinstance(excluded, list)
        or any(
            not isinstance(domain, str)
            or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,}", domain)
            for domain in excluded
        )
        or (excluded and base["default_arm"])
    ):
        raise InsightError(
            f"{where}: source_exclude_domains requires lowercase hostnames on an opt-in profile"
        )
    gate = doc.get("terms_gate")
    if "terms_gate" in doc and (
        not isinstance(gate, Mapping) or gate.get("status") not in ("allowed", "granted", "pending")
    ):
        raise InsightError(f"{where}: terms_gate.status must be allowed, granted or pending")
    if gate and gate["status"] == "pending":
        requirements = gate.get("requires")
        if not isinstance(requirements, list) or not requirements or not all(
            isinstance(item, str) and item.strip() for item in requirements
        ):
            raise InsightError(f"{where}: pending terms_gate requires a nonempty list of requirements")
        base.update(runnable=False, not_runnable="terms gate: " + ", ".join(requirements))
    harness = doc.get("harness")
    if harness is not None and (
        kind != "answer"
        or operation not in ("search", "research")
        or NATIVE_HARNESSES.get(arm) != harness
    ):
        raise InsightError(f"{where}: unsupported native harness {harness!r}")
    platform = doc.get("platform", "developer")
    if arm == "gemini" and platform not in ("developer", "gemini-platform"):
        raise InsightError(f"{where}: platform must be developer or gemini-platform")
    cloud = arm == "gemini" and platform == "gemini-platform"
    surface = doc.get("gemini_platform") if cloud else doc
    if not isinstance(surface, Mapping):
        raise InsightError(f"{where}: gemini_platform must describe the Cloud request")
    endpoint = _endpoint(surface.get("endpoint"))
    key_slots = {m for v in (doc.get("headers") or {}).values() for m in _KEY_SLOT.findall(str(v))}
    credential = {
        "claude-code": "anthropic", "codex": "openai",
    }.get(harness) if harness else (
        "gemini-platform" if cloud else next((KEY_SLOTS[s] for s in sorted(key_slots) if s in KEY_SLOTS), None)
    )
    if harness is None and (endpoint is None or credential is None):
        reason = (
            "not an HTTPS API (harness or SDK arm)" if endpoint is None
            else f"no CredentialResolver id for key slot(s) {sorted(key_slots)}"
        )
        return Profile(**{"runnable": False, "not_runnable": reason, **base})
    params = doc.get("params")
    query_slots = WRITER_SLOTS | {"QUERY"}
    input_slots = query_slots | {"RESEARCH_BRIEF"}
    if kind == "answer" and doc.get("query_transform") == "harness-model-writes-queries":
        input_slots |= {"EXTRACTOR_BRIEF"}
    if not isinstance(params, dict) or not slots(params) & input_slots:
        raise InsightError(f"{where}: params must carry a question or brief placeholder")
    if harness and (operation == "research" or harness == "grok"):
        for budget in ("max_turns", "max_searches", "max_fetches"):
            _positive_int(params.get(budget), f"params.{budget}", where)
    if harness == claude_code_harness.SPEC.id:
        budget = params.get("max_budget_usd")
        if type(budget) not in (int, float) or not 0 < budget < math.inf:
            raise InsightError(
                f"{where}: max_budget_usd must be a positive finite number"
            )
    steps = doc.get("post_steps") or []
    for step in steps:
        if (
            not isinstance(step, dict)
            or step.get("op") not in ("fetch", "perplexity_context")
            or not _endpoint(step.get("endpoint"))
        ):
            raise InsightError(
                f"{where}: post_steps require op fetch or perplexity_context and an HTTPS endpoint"
            )
        if not slots(step.get("params")) & {"TOP_K_URLS", "URL"}:
            raise InsightError(
                f"{where}: a fetch post_step needs {{{{TOP_K_URLS}}}} or {{{{URL}}}}"
            )
        if step["op"] == "perplexity_context" and credential != "perplexity":
            raise InsightError(f"{where}: perplexity_context requires a Perplexity key")
        if step.get("top_k") is not None:
            _positive_int(step["top_k"], "post_steps.top_k", where)
    async_spec = surface.get("async")
    poll, timeout = _poll(async_spec, where)
    resumes = async_spec.get("max_resumes") if isinstance(async_spec, Mapping) else None
    if resumes is not None and (
        credential != "anthropic" or params.get("stream") is not True or poll
        or type(resumes) is not int or not 0 <= resumes <= 5
    ):
        raise InsightError(f"{where}: max_resumes must be 0 to 5 for streamed Anthropic Messages")
    method, url = endpoint or ("CLI", str(doc.get("endpoint") or harness))
    fanout, followup = doc.get("fanout"), doc.get("followup")
    fanout_limit = 0
    if fanout is not None or followup is not None:
        if (
            not variant
            or base["default_arm"]
            or kind != "results"
            or operation != "search"
            or poll
        ):
            raise InsightError(
                f"{where}: fanout and followup require an opt-in synchronous search variant"
            )
        if not slots(params) & query_slots:
            raise InsightError(
                f"{where}: query variants need a search query placeholder in params"
            )
    if fanout is not None:
        fanout_limit = _query_limit(fanout, "fanout", 4, where)
        if fanout.get("source") != "facets" or fanout.get("merge") != "round_robin":
            raise InsightError(
                f"{where}: fanout requires source=facets and merge=round_robin"
            )
    if followup is not None:
        _query_limit(followup, "followup", 2, where)
        if followup.get("model") != "{{EXTRACTOR_MODEL}}":
            raise InsightError(
                f"{where}: followup.model must be {{{{EXTRACTOR_MODEL}}}}"
            )
    return Profile(
        **base, method=method, endpoint=url, credential=credential, params=params,
        harness=harness, max_resumes=resumes,
        post_steps=tuple(steps), poll=poll,
        fanout=fanout_limit, followup=copy.deepcopy(followup),
        top_k=int(doc.get("top_k") or 10), pace_seconds=float(doc.get("pace_seconds") or 0.0),
        timeout_seconds=timeout or (1800.0 if poll else 120.0),
    )


def load_profiles(
    arms: list[str] | None = None,
    *,
    directory: Path | None = None,
    include_pending: bool = False,
    include_variants: bool = False,
) -> dict[str, Profile]:
    """Every default arm, or the named arm ids (``exa.search``) or vendors (``exa``)."""
    folder = directory or module_root() / PROFILE_DIR
    profiles: dict[str, Profile] = {}
    for path in sorted(folder.glob("*.json")):
        if path.name.startswith("_"):
            continue
        profile = parse_profile(_read_json(path), str(path))
        if path.name != f"{profile.arm_id}.json":
            raise InsightError(f"{path}: file name must be {profile.arm_id}.json")
        profiles[profile.arm_id] = profile
    defaults = {
        k: p
        for k, p in profiles.items()
        if p.default_arm or (include_pending and p.terms_pending)
    }
    if not arms:
        return profiles if include_variants else defaults
    chosen: dict[str, Profile] = {}
    for name in arms:
        exact = {k: p for k, p in profiles.items() if k == name}
        vendor = {k: p for k, p in defaults.items() if p.arm == name}
        if not (exact or vendor):
            raise InsightError(f"no profile for arm {name!r}; known: {', '.join(sorted(profiles))}")
        chosen.update(exact or vendor)
    return dict(sorted(chosen.items()))


def placeholders(
    question: Mapping[str, Any],
    profile: Profile,
    shared: Shared,
    run_date: date,
    *,
    writer: Mapping[str, Any] | None = None,
    extractor_model: str | None = None,
    freshness_date: date | None = None,
) -> dict[str, Any]:
    text = str(question["text"])
    until = freshness_date or run_date
    since = until - timedelta(days=int(question.get("freshness_days") or 0))
    values: dict[str, Any] = {
        "QUERY": text,
        "RESEARCH_BRIEF": shared.research_brief.replace("{{QUERY}}", text),
        "EXTRACTOR_BRIEF": shared.extractor_brief.replace("{{QUERY}}", text),
        "EXTRACTOR_MODEL": extractor_model or "unpinned",
        "SESSION_ID": f"sl-{profile.arm_id}-{question['id']}-{run_date.isoformat()}",
        "AFTER_DATE": since.isoformat(),
        "AFTER_DATE_MDY": since.strftime("%m/%d/%Y"),
        "RUN_DATE": until.isoformat(),
        "RUN_DATE_MDY": until.strftime("%m/%d/%Y"),
    }
    if writer:
        values.update(OBJECTIVE=writer["objective"], KEYWORD_QUERIES=list(writer["keyword_queries"]))
        if "facets" in writer:
            values["FACETS"] = list(writer["facets"])
    return values


def render(value: Any, values: Mapping[str, Any]) -> Any:
    """Fill ``{{NAME}}`` slots; a whole-string list slot becomes the list, ``{{NAME...}}`` spreads."""
    if isinstance(value, str):
        whole = _PLACEHOLDER.fullmatch(value)
        if whole and isinstance(values.get(whole.group(1)), list):
            return list(values[whole.group(1)])
        return _PLACEHOLDER.sub(lambda m: str(values.get(m.group(1), m.group(0))), value)
    if isinstance(value, Mapping):
        return {k: render(v, values) for k, v in value.items()}
    if isinstance(value, list):
        out: list[Any] = []
        for item in value:
            spread = _PLACEHOLDER.fullmatch(item) if isinstance(item, str) else None
            if spread and spread.group(2) and isinstance(values.get(spread.group(1)), list):
                out.extend(values[spread.group(1)])
            else:
                out.append(render(item, values))
        return out
    return value


def _path(path: str) -> list[str | int]:
    return [int(p[1:-1]) if p.startswith("[") else p for p in re.findall(r"\[\d+\]|[^.\[\]]+", path)]


def _set(doc: Any, path: list[str | int], value: Any) -> None:
    for part in path[:-1]:
        doc = doc[part] if isinstance(part, int) else doc.setdefault(part, {})
    last = path[-1]
    if isinstance(value, Mapping) and isinstance(doc[last] if isinstance(last, int) else doc.get(last), Mapping):
        doc[last] = {**doc[last], **value}
    else:
        doc[last] = value


def _get(doc: Any, path: list[str | int]) -> Any:
    for part in path:
        doc = doc[part] if isinstance(part, int) else doc.get(part)
    return doc


def apply_overlay(params: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    """Dotted-path keys set or merge; ``<path>_suffix`` appends text to the string at path."""
    out = copy.deepcopy(dict(params))
    for key, value in overlay.items():
        if key.endswith("_suffix"):
            path = _path(key[: -len("_suffix")])
            _set(out, path, f"{_get(out, path)}\n\n{value}")
        else:
            _set(out, _path(key), copy.deepcopy(value))
    return out


def request_body(profile: Profile, question: Mapping[str, Any], values: Mapping[str, Any]) -> dict[str, Any]:
    """The exact body this profile sends for one question."""
    params = dict(profile.params)
    overlay = profile.raw.get("freshness_overlay")
    if question.get("freshness_days") and isinstance(overlay, Mapping):
        params = apply_overlay(params, overlay)
    body = render(params, values)
    if (
        profile.credential == "perplexity"
        and profile.keep_unique
        and isinstance(body.get("query"), list)
    ):
        # Search's combined result allowance is capped at 20 for web and fast.
        requested = body.get("max_results")
        limit = 0 if requested is None else _positive_int(
            requested, "max_results", profile.arm_id
        )
        body["max_results"] = min(20, max(limit, 2 * profile.keep_unique))
    left = slots(body)
    if left:
        raise InsightError(f"{profile.arm_id}: unresolved placeholder(s) {sorted(left)}")
    if profile.credential == "gemini-platform" and "model" in body:
        return {
            "contents": [{"role": "user", "parts": [{"text": body["input"]}]}],
            "tools": [{_GEMINI_PLATFORM_TOOLS[tool["type"]]: {}} for tool in body["tools"]],
        }
    return body



def check_sponsor(iset: InsightSet, profiles: Mapping[str, Profile]) -> None:
    """A sponsor may request arms for its own products, never tune another vendor's."""
    sponsor = iset.sponsor
    for profile in profiles.values():
        requester = profile.raw.get("requested_by")
        if requester is None:
            continue
        if not sponsor or requester != sponsor["name"]:
            raise InsightError(f"{profile.arm_id}: requested_by {requester!r} is not this set's sponsor")
        if profile.arm not in sponsor.get("products", []):
            raise InsightError(f"{profile.arm_id}: a sponsor may request arms only for its own products")
