"""Grade an insight run: extract claims, cluster them, verify each on its page, value clusters.

Every model step is a plain callable taking one JSON payload and returning one
JSON object (``HarnessJudgeTransport(contract="json")`` live, a stub in tests).
Each artifact is a file under ``grading/`` carrying a digest of its inputs, so a
rerun redoes only what is missing or stale.

Blinding: no payload sent to a judging step carries an arm label, and
``assert_blind`` refuses one that does. The value judge additionally sees the
tested vendors' brand names redacted (unless the question or reader context
names them), clusters in a seeded shuffle, and no URLs.
"""

from __future__ import annotations

import copy
import hashlib
import json
import random
import re
import threading
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from functools import partial
from itertools import combinations
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from ..cost_model import load_price_table, model_cost
from ..judge import BlindingError
from . import answers
from .capture import (
    capture_failed,
    capture_page,
    classify_text,
    is_grounding_redirect,
    page_capture_status,
)
from .catalog import _STOPWORDS, InsightError, InsightSet, load_set
from .run import now, read_json, write_json

GRADE_VERSION = "insight-grade-v1"
CLUSTER_VERSION = "insight-cluster-v3"
VERIFY_VERSION = "insight-verify-v2"
MAX_CLAIMS = 25
PAGE_CHARS = 60_000
BASELINE_CHARS = 60_000
PAIR_JACCARD = 0.2
BATCH = 50

Model = Callable[[Mapping[str, Any]], Mapping[str, Any]]

EXTRACT = (
    "Turn the retrieved material below into atomic claims that help answer the question. "
    "One claim states one specific fact, design detail, number, date, result or failure mode, "
    "self-contained (name the subject; no pronouns). Use only what the material states; never "
    "add knowledge of your own. Skip navigation, marketing adjectives and generic statements. "
    "Give each claim the number of the source that states it, or null if the material states "
    f"it without a source. At most {MAX_CLAIMS} claims, the most specific first."
)
EQUIVALENT = (
    "For each pair, answer 1 if claims a and b state the same fact (paraphrases, or one is a "
    "subset of the other with the same key number or detail), otherwise 0. Related but "
    "different facts are 0."
)
VERIFY = (
    "For each claim, answer 1 only if the page text states it (a faithful paraphrase counts), "
    "otherwise 0. A claim the page contradicts, or does not mention, is 0. Use only the page "
    "text, never your own knowledge."
)
VALUE = (
    "Value each finding for the reader described in reader_context, as an answer to the "
    "question. 3: a specific fact or measured result that could change an architecture "
    "decision. 2: a specific, new design detail. 1: corroborating or minor. 0: generic, "
    "trivia, marketing, or already stated in the baseline. Findings are verified on their "
    "sources; judge only their value. Give a one-sentence reason for each."
)
# Brand names a value judge could read as the arm's own voice ("Exa found ...").
BRANDS = {
    "exa": ("Exa", "exa.ai", "Websets"),
    "parallel": ("Parallel Web Systems", "Parallel Web", "Parallel AI", "parallel.ai"),
    "tavily": ("Tavily",),
    "firecrawl": ("Firecrawl",),
    "brave": ("Brave Search", "Brave Answers"),
    "perplexity": ("Perplexity",),
}
_WORD = re.compile(r"[a-z0-9][a-z0-9.+-]*")


def _sha(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def content_tokens(text: str) -> set[str]:
    return {w.strip(".") for w in _WORD.findall(text.lower()) if w not in _STOPWORDS and len(w) > 1}


def assert_blind(payload: Mapping[str, Any], arm_ids: Iterable[str]) -> None:
    """Refuse a judging payload that names an arm or carries an arm-shaped key."""
    text = json.dumps(payload, ensure_ascii=False)
    leaks = [a for a in arm_ids if re.search(rf"(?<![\w.]){re.escape(a)}(?![\w])", text)]
    leaks += [k for k in ('"arm"', '"arm_id"', '"provider"', '"provider_id"') if k in text]
    if leaks:
        raise BlindingError(f"judge payload names an arm: {', '.join(sorted(set(leaks)))}")


def redact_brands(text: str, arms: Iterable[str], keep: str) -> str:
    for arm in arms:
        for brand in BRANDS.get(arm, ()):
            if brand.lower() not in keep.lower():
                text = re.sub(rf"(?<![\w.]){re.escape(brand)}(?![\w])", "[search vendor]", text)
    return text


def _ask(model: Model, payload: Mapping[str, Any], check: Callable[[Any], Any]) -> Any:
    """One model call, retried once on a malformed reply."""
    error: Exception | None = None
    for _ in range(2):
        try:
            return check(model(copy.deepcopy(dict(payload))))
        except (InsightError, ValueError, KeyError, TypeError) as exc:
            error = exc
    raise InsightError(f"model reply unusable: {type(error).__name__}: {error}")


def _binary_map(key: str, labels: Sequence[str]) -> Callable[[Any], dict[str, int]]:
    def check(reply: Any) -> dict[str, int]:
        got = reply[key]
        out = {label: got[label] for label in labels}
        out = {k: int(v.strip()) if isinstance(v, str) and v.strip() in ("0", "1") else v
               for k, v in out.items()}
        if any(v not in (0, 1) or isinstance(v, bool) for v in out.values()):
            raise InsightError(f"{key} values must be 0 or 1")
        return out

    return check


def _batches(items: Sequence[Any], size: int = BATCH) -> Iterable[Sequence[Any]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


# --------------------------------------------------------------------------
# 1. Extract
# --------------------------------------------------------------------------


def _answer_material(record: Mapping[str, Any]) -> tuple[str, list[str]]:
    rendered = record.get("_rendered_answer")
    if not isinstance(rendered, answers.RenderedAnswer):
        rendered = answers.render(record)
    return rendered.answer_text, [source["url"] for source in rendered.sources]


def _has_answer_material(record: Mapping[str, Any]) -> bool:
    return (
        not record.get("items")
        and record.get("kind") != "results"
        and record.get("response") not in (None, {}, [], "")
    )


def extract_cell(model: Model, question: str, record: Mapping[str, Any]) -> list[dict[str, Any]]:
    if record.get("items"):
        sources = [{"n": i + 1, "url": it["url"], "title": it.get("title", ""), "text": it["text"],
                    **({"page_text": it["page_text"]} if it.get("page_text") else {})}
                   for i, it in enumerate(record["items"])]
        answer = None
    else:
        if record.get("kind") == "results" or record.get("response") in (
            None,
            {},
            [],
            "",
        ):
            return []
        answer, urls = _answer_material(record)
        sources = [{"n": i + 1, "url": u} for i, u in enumerate(urls)]
    payload = {
        "instructions": EXTRACT,
        "question": question,
        "sources": sources,
        "answer": answer,
        "vendor_notices": record.get("notices"),
        "response_contract": {"claims": [{"text": "<one atomic claim>", "source": "<n or null>"}]},
    }

    def check(reply: Any) -> list[dict[str, Any]]:
        claims = []
        for c in reply["claims"][:MAX_CLAIMS]:
            text, n = str(c["text"]).strip()[:600], c.get("source")
            if not text:
                continue
            ok = isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= len(sources)
            claims.append({"text": text, "url": sources[n - 1]["url"] if ok else None})
        return claims

    return _ask(model, payload, check)


# --------------------------------------------------------------------------
# 2. Cluster
# --------------------------------------------------------------------------


def candidate_pairs(claims: Sequence[Mapping[str, Any]]) -> list[tuple[int, int, float]]:
    """Retain lexical similarity and admit distinctive terms or numbers at any score."""
    tokens = [content_tokens(c["text"]) for c in claims]
    postings = defaultdict(list)
    numbers = defaultdict(list)
    for i, claim in enumerate(claims):
        for token in tokens[i]:
            postings[token].append(i)
        numeric_tokens = {number.replace(",", "") for number in re.findall(r"\d+(?:[.,]\d+)*", claim["text"])}
        for number in numeric_tokens:
            numbers[number].append(i)
    overlap = Counter(
        pair for indices in postings.values() for pair in combinations(indices, 2)
    )
    rare_limit = max(2, len(claims) // 10)
    anchors = {
        pair
        for indices in postings.values()
        if len(indices) <= rare_limit
        for pair in combinations(indices, 2)
    }
    anchors.update(
        pair
        for indices in numbers.values()
        if len(indices) <= max(4, len(claims) // 2)
        for pair in combinations(indices, 2)
    )
    pairs = []
    for i, j in overlap.keys() | anchors:
        common = overlap[i, j]
        union = len(tokens[i]) + len(tokens[j]) - common
        score = common / union if union else 0.0
        if score >= PAIR_JACCARD or (i, j) in anchors:
            pairs.append((i, j, score))
    pairs.sort(key=lambda p: (-p[2], p[0], p[1]))
    return pairs


def cluster_claims(
    model: Model,
    claims: Sequence[Mapping[str, Any]],
    *,
    rng: random.Random,
    arm_ids: Sequence[str],
    exact_duplicates: bool = False,
    checkpoint: Mapping[str, Any] | None = None,
    record_progress: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[list[list[str]], int]:
    """Union-find over exact duplicates and model-confirmed equivalent pairs."""
    parent = list(range(len(claims)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    seen: dict[str, int] = {}
    for i, c in enumerate(claims):
        # Only surface formatting can be ignored here. A bag of words can
        # collapse claims with opposite direction or different qualifiers.
        key = (
            c["text"]
            if exact_duplicates
            else " ".join(c["text"].split()).removesuffix(".")
        )
        if key in seen:
            parent[find(i)] = find(seen[key])
        seen.setdefault(key, i)
    reps = list(seen.values())
    pairs = [
        (reps[i], reps[j]) for i, j, _ in candidate_pairs([claims[i] for i in reps])
    ]
    rng.shuffle(pairs)

    def groups() -> list[list[str]]:
        members: dict[int, list[str]] = {}
        for i, c in enumerate(claims):
            members.setdefault(find(i), []).append(c["id"])
        return sorted((sorted(g) for g in members.values()), key=lambda g: g[0])

    judged = 0
    if checkpoint:
        indices = {c["id"]: i for i, c in enumerate(claims)}
        for cluster in checkpoint["clusters"]:
            root, *members = (indices[cid] for cid in cluster["members"])
            for member in members:
                parent[find(member)] = find(root)
        judged = checkpoint["pairs_judged"]

    def record() -> None:
        if record_progress is not None:
            record_progress(
                {
                    "groups": groups(),
                    "pairs_considered": len(pairs),
                    "pairs_judged": judged,
                    "truncated": judged < len(pairs),
                }
            )

    record()
    for batch in _batches(pairs[judged:]):
        labels = [f"p{n + 1}" for n in range(len(batch))]
        payload = {
            "instructions": EQUIVALENT,
            "pairs": [{"p": lab, "a": claims[i]["text"], "b": claims[j]["text"]}
                      for lab, (i, j) in zip(labels, batch)],
            "response_contract": {"same": {lab: "<0 or 1>" for lab in labels}},
        }
        assert_blind(payload, arm_ids)
        same = _ask(model, payload, _binary_map("same", labels))
        for lab, (i, j) in zip(labels, batch):
            if same[lab]:
                parent[find(j)] = find(i)
        judged += len(batch)
        record()
    return groups(), judged


# --------------------------------------------------------------------------
# 3. Verify
# --------------------------------------------------------------------------


def excerpt(text: str, claims: Sequence[str], limit: int = PAGE_CHARS) -> str:
    """The page, or its paragraphs that share the most terms with the claims."""
    if len(text) <= limit:
        return text
    chunk = max(1, limit // 3)
    paras = [
        p[start : start + chunk]
        for p in text.splitlines()
        if p.strip()
        for start in range(0, len(p), chunk)
    ]
    terms = set().union(*(content_tokens(c) for c in claims))
    order = sorted(range(len(paras)), key=lambda i: (-len(content_tokens(paras[i]) & terms), i))
    keep: set[int] = set()
    used = 0
    for i in order:
        for j in (i - 1, i, i + 1):
            if 0 <= j < len(paras) and j not in keep and used + len(paras[j]) < limit:
                keep.add(j)
                used += len(paras[j]) + 1
        if used >= limit * 0.95:
            break
    return "\n".join(paras[i] for i in sorted(keep))


def verify_page(
    model: Model, page: str, texts: Sequence[str], *, rng: random.Random, arm_ids: Sequence[str]
) -> dict[str, int]:
    order = list(texts)
    rng.shuffle(order)
    verdicts: dict[str, int] = {}
    for batch in _batches(order, 40):
        labels = [f"c{n + 1}" for n in range(len(batch))]
        payload = {
            "instructions": VERIFY,
            "page": excerpt(page, batch),
            "claims": [{"c": lab, "text": t} for lab, t in zip(labels, batch)],
            "response_contract": {"supported": {lab: "<0 or 1>" for lab in labels}},
        }
        assert_blind(payload, arm_ids)
        got = _ask(model, payload, _binary_map("supported", labels))
        verdicts.update({t: got[lab] for lab, t in zip(labels, batch)})
    return verdicts


# --------------------------------------------------------------------------
# 4. Value
# --------------------------------------------------------------------------


def value_findings(
    model: Model,
    findings: Mapping[str, str],
    *,
    question: str,
    context: str,
    baseline: str | None,
    rng: random.Random,
    arm_ids: Sequence[str],
) -> dict[str, dict[str, Any]]:
    """Blind 0-3 values for cluster texts, keyed by cluster id; the order sent is shuffled."""
    order = sorted(findings)
    rng.shuffle(order)
    arms = {a.split(".")[0] for a in arm_ids}
    keep = f"{question}\n{context}"
    values: dict[str, dict[str, Any]] = {}
    for batch in _batches(order):
        labels = [f"k{n + 1}" for n in range(len(batch))]
        payload = {
            "instructions": VALUE,
            "question": question,
            "reader_context": context,
            "baseline": baseline[:BASELINE_CHARS] if baseline else None,
            "findings": [{"k": lab, "text": redact_brands(findings[cid], arms, keep)}
                         for lab, cid in zip(labels, batch)],
            "response_contract": {"value": {lab: {"score": "<0-3>", "reason": "<one sentence>"}
                                            for lab in labels}},
        }
        assert_blind(payload, arm_ids)

        def check(reply: Any, labels: list[str] = labels) -> dict[str, dict[str, Any]]:
            out = {}
            for lab in labels:
                score, reason = reply["value"][lab]["score"], reply["value"][lab]["reason"]
                # The contract shows "<0-3>", so judges often answer "3"; accept integer strings.
                if isinstance(score, str) and score.strip() in ("0", "1", "2", "3"):
                    score = int(score.strip())
                if isinstance(score, bool) or score not in (0, 1, 2, 3) or not str(reason).strip():
                    raise InsightError(f"value for {lab} must be 0-3 with a reason")
                out[lab] = {"score": int(score), "reason": str(reason).strip()[:400]}
            return out

        got = _ask(model, payload, check)
        values.update({cid: {**got[lab], "position": order.index(cid)}
                       for lab, cid in zip(labels, batch)})
    return values


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------


def _describe(model: Model) -> dict[str, Any]:
    return {
        "harness": getattr(model, "harness_id", None),
        "model": getattr(model, "model_id", None) or "harness default",
        "kind": type(model).__name__,
        "auth_source": getattr(model, "auth_source", None),
        "broker_provider": getattr(model, "broker_provider", None),
    }


def _request_identity(model: Model) -> dict[str, Any]:
    """Identity known before calling a model; receipts remain separate evidence."""
    descriptor = _describe(model)
    if hasattr(model, "harness_auth"):
        from ..broker_auth import auth_source

        descriptor["auth_source"] = auth_source(model.harness_auth)
        descriptor["broker_provider"] = getattr(model, "claude_broker_provider", None)
    return descriptor


def load_claims(
    run_dir: Path, *, question_id: str | None = None
) -> dict[str, list[dict[str, Any]]]:
    """Extracted claims per question, each with a stable id ``<arm_id>#<n>``.

    Ids are unique only within a question; anything keyed across questions must use
    ``(question_id, id)``.
    """
    out: dict[str, list[dict[str, Any]]] = {}
    extracts = run_dir / "grading" / "extract"
    paths = (
        extracts.glob("*/*.json")
        if question_id is None
        else (extracts / question_id).glob("*.json")
    )
    for path in sorted(paths):
        doc = read_json(path)
        out.setdefault(doc["question_id"], []).extend(
            {"id": f"{doc['arm_id']}#{n + 1}", "arm_id": doc["arm_id"], "question_id": doc["question_id"], **c}
            for n, c in enumerate(doc["claims"])
        )
    return out


def _cluster_digest(claims):
    return _sha([(claim["id"], claim["text"]) for claim in claims])


def _meter_call(meter, instance, prices):
    tokens = ("input", "cached_input", "output", "reasoning")
    usage = getattr(instance, "usage", None) or {}
    attempts = getattr(instance, "attempts", 1)
    meter["calls"] += attempts
    for key in tokens:
        meter["tokens"][key] += usage.get(key) or 0
    if usage:
        meter["usage_records"] += 1
    # Harness usage already includes cache writes in input, with write counts
    # as pricing metadata. Reasoning is separate and billed at the output rate.
    billable = (
        {
            **usage,
            "output": usage["output"] + (usage.get("reasoning") or 0),
            "accounting_source": "measured",
            "source_kind": "harness_usage_rows",
        }
        if usage.get("output") is not None
        else None
    )
    cost = model_cost(getattr(instance, "model_id", None), billable, prices)
    if cost["amount_usd"] is None:
        meter["unpriced_calls"] += attempts
    else:
        meter["known_usd"] += cost["amount_usd"]
    basis = {
        key: value
        for key, value in cost.items()
        if key not in ("quantity", "amount_usd", "kind")
    }
    if basis not in meter["pricing"]:
        meter["pricing"].append(basis)
        meter["pricing"].sort(key=lambda row: json.dumps(row, sort_keys=True))


def _grade_meter(meta: dict) -> dict:
    return meta.setdefault(
        "grading_cost",
        {
            "legacy_unmetered": False,
            "by_role": {
                kind: {
                    "calls": 0,
                    "usage_records": 0,
                    "unpriced_calls": 0,
                    "known_usd": 0.0,
                    "tokens": dict.fromkeys(
                        ("input", "cached_input", "output", "reasoning"), 0
                    ),
                    "pricing": [],
                }
                for kind in ("extractor", "judge")
            },
        },
    )


def grade_run(
    run_dir: Path,
    *,
    extractor: Callable[[], Model],
    judge: Callable[[], Model],
    capture: Callable[[str], str | dict[str, Any]] | None = None,
    seed: int | None = None,
    workers: int = 4,
    set_root: Path | None = None,
    progress: Callable[[str], None] | None = print,
    value_arms: bool = True,
    insight_set: InsightSet | None = None,
    before_grading: Callable[[], None] | None = None,
    before_model_call: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Grade a run. ``extractor`` and ``judge`` build one model per worker thread."""
    manifest = read_json(run_dir / "manifest.json")
    iset = insight_set or load_set(manifest["set_id"], set_root)
    if iset.set_id != manifest["set_id"] or iset.sha256 != manifest["set_sha256"]:
        raise InsightError(f"set {iset.set_id} changed since this run; grade with the old set")
    topic = manifest.get("topic", {})
    save = partial(write_json, private=topic.get("visibility") == "private")
    gdir = run_dir / "grading"
    meta_path = gdir / "grading.json"
    started_at = now()
    meta = (
        read_json(meta_path)
        if meta_path.is_file()
        else {
            "version": GRADE_VERSION,
            "seed": seed if seed is not None else random.SystemRandom().getrandbits(32),
            "created_at": started_at,
        }
    )
    if seed is not None and seed != meta["seed"]:
        raise InsightError(f"run was graded with seed {meta['seed']}; regrade in a fresh copy")
    if meta.get("answer_render_version", "render-v1") != answers.VERSION:
        for cached in gdir.glob("extract/*/*.json"):
            cell = run_dir / "cells" / cached.parent.name / cached.name
            if not cell.is_file() or _has_answer_material(read_json(cell)):
                raise InsightError(
                    "answer rendering version changed; regrade in a fresh copy without grading/"
                )
    meta["answer_render_version"] = answers.VERSION
    initial_models = {"extractor": extractor(), "judge": judge()}
    requests = {kind: _request_identity(instance) for kind, instance in initial_models.items()}
    previous_requests = meta.get("requests")
    if previous_requests is None and any(gdir.glob("extract/*/*.json")):
        previous_requests = {kind: meta.get(kind) for kind in requests}
    if previous_requests is not None and previous_requests != requests:
        raise InsightError("grading model/auth identity changed; regrade in a fresh copy without grading/")
    meta["requests"] = requests
    for kind, instance in initial_models.items():
        meta.setdefault(kind, _describe(instance))
    legacy_unmetered = "grading_cost" not in meta and any(gdir.glob("extract/*/*.json"))
    meter = _grade_meter(meta)
    if legacy_unmetered:
        meter["legacy_unmetered"] = True
    prices = load_price_table()
    warnings: list[str] = []
    if before_grading is not None:
        before_grading()
    save(meta_path, meta)
    local = threading.local()
    lock = threading.Lock()
    arm_ids = sorted(manifest["profiles"])
    errors: list[str] = []
    failed_questions: set[str] = set()
    stats = {"model_calls": 0}

    def model(kind: str) -> Model:
        if not hasattr(local, kind):
            setattr(local, kind, (extractor if kind == "extractor" else judge)())

        def call(payload):
            instance = getattr(local, kind)
            if before_model_call is not None:
                before_model_call()
            with lock:
                stats["model_calls"] += 1
            try:
                return instance(payload)
            finally:
                with lock:
                    meta[kind] = _describe(instance)
                    _meter_call(meter["by_role"][kind], instance, prices)

        return call

    def rng(*parts: str) -> random.Random:
        return random.Random(f"{meta['seed']}:" + ":".join(parts))

    def parallel(
        fn: Callable[[Any], None],
        jobs: Sequence[Any],
        questions_for_job: Callable[[Any], Iterable[str]],
    ) -> None:
        def safe(job: Any) -> None:
            try:
                fn(job)
            except (InsightError, BlindingError) as exc:
                label = job if isinstance(job, str) else f"{job.parent.name}/{job.stem}"
                with lock:
                    errors.append(f"{label}: {exc}")
                    if topic:
                        failed_questions.update(questions_for_job(job))
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            list(pool.map(safe, jobs))

    try:
        # 1. extract
        def extract(path: Path) -> None:
            record = read_json(path)
            out = gdir / "extract" / record["question_id"] / f"{record['arm_id']}.json"
            digest = _sha(record)
            if out.is_file():
                cached = read_json(out)
                if (
                    cached.get("cell_sha") == digest
                    and cached.get("question_id") == record["question_id"]
                ):
                    return
            question = iset.question(record["question_id"])["text"]
            artifact = {
                "question_id": record["question_id"],
                "arm_id": record["arm_id"],
                "cell_sha": digest,
            }
            if _has_answer_material(record):
                rendered = answers.render(record)
                artifact["render"] = rendered.render
                record = {**record, "_rendered_answer": rendered}
            artifact["claims"] = extract_cell(model("extractor"), question, record)
            save(out, artifact)

        cells, cell_dates = [], {}
        for path in sorted((run_dir / "cells").glob("*/*.json")):
            record = read_json(path)
            if record.get("status") == "ok":
                cells.append(path)
                cell_dates[(record["question_id"], record["arm_id"])] = (
                    record.get("date") or manifest.get("run_date")
                )
        parallel(extract, cells, lambda path: (path.parent.name,))
        claims = load_claims(run_dir)

        by_url: dict[str, set[str]] = {}
        questions_by_url: dict[str, set[str]] = {}
        late_cells: set[str] = set()
        capture_cache_hits: dict[str, bool] = {}
        started_day = date.fromisoformat(started_at[:10])
        for qid, qclaims in claims.items():
            for c in qclaims:
                if url := c.get("url"):
                    by_url.setdefault(url, set()).add(c["text"])
                    questions_by_url.setdefault(url, set()).add(qid)
                    if is_grounding_redirect(url):
                        cell_day = str(cell_dates.get((qid, c["arm_id"])) or "")[:10]
                        if url not in capture_cache_hits:
                            key = hashlib.sha256(url.encode()).hexdigest()[:20]
                            cached = gdir / "pages" / f"{key}.json"
                            capture_cache_hits[url] = (
                                cached.is_file() and read_json(cached).get("version") == VERIFY_VERSION
                            )
                        if capture_cache_hits[url]:
                            continue
                        if (
                            cell_day
                            and (started_day - date.fromisoformat(cell_day)).days > 7
                        ):
                            late_cells.add(f"{qid}/{c['arm_id']}")
        if late_cells:
            warning = (
                "Google grounding redirects may have expired. Grading started more than seven days "
                f"after these cells ran: {', '.join(sorted(late_cells))}."
            )
            warnings.append(warning)
            if progress:
                progress(warning)

        def ensure_page(url: str) -> dict[str, Any]:
            key = hashlib.sha256(url.encode()).hexdigest()[:20]
            path = gdir / "pages" / f"{key}.json"
            if path.is_file():
                page = read_json(path)
                if page.get("version") == VERIFY_VERSION:
                    return page
            try:
                result = (capture or _default_capture)(url)
                page = classify_text(result) if isinstance(result, str) else result
            except (
                Exception
            ) as exc:  # An unreadable page is evidence of a capture failure.
                page = {**capture_failed("fetch_failed"), "error": type(exc).__name__}
            page = {
                **page,
                "url": url,
                "capture_date": now()[:10],
                "version": VERIFY_VERSION,
            }
            save(path, page)
            return page

        # Resolve temporary links as soon as their citations are known, before
        # any equivalence or verification judge calls can delay the fetch.
        parallel(
            ensure_page,
            [url for url in sorted(by_url) if is_grounding_redirect(url)],
            questions_by_url.__getitem__,
        )

        # 2. cluster
        def cluster(qid: str) -> None:
            out = gdir / "clusters" / f"{qid}.json"
            digest = _cluster_digest(claims[qid])
            checkpoint = read_json(out) if out.is_file() else {}
            if (
                checkpoint.get("digest") != digest
                or checkpoint.get("version") != CLUSTER_VERSION
            ):
                checkpoint = {}
            if checkpoint and not checkpoint["truncated"]:
                return
            latest = {}

            def record(stats):
                groups = stats.pop("groups")
                latest.update(
                    digest=digest,
                    version=CLUSTER_VERSION,
                    **stats,
                    pairs_checked=stats["pairs_judged"],
                    clusters=[
                        {"id": f"{qid}-k{n + 1}", "members": g}
                        for n, g in enumerate(groups)
                    ],
                )
                if before_model_call is not None:
                    save(out, latest)

            cluster_claims(
                model("judge"),
                claims[qid],
                rng=rng(qid, "pairs"),
                arm_ids=arm_ids,
                exact_duplicates=bool(topic),
                checkpoint=checkpoint,
                record_progress=record,
            )
            if before_model_call is None:
                save(out, latest)

        parallel(cluster, sorted(claims.keys() - failed_questions), lambda qid: (qid,))
        meta["cluster_version"] = CLUSTER_VERSION

        # 3. verify, once per cited page
        def verify(url: str) -> None:
            key = hashlib.sha256(url.encode()).hexdigest()[:20]
            out = gdir / "verify" / f"{key}.json"
            texts = sorted(by_url[url])
            page = ensure_page(url)
            digest = _sha([texts, page])
            if out.is_file() and read_json(out).get("digest") == digest:
                return
            out.unlink(
                missing_ok=True
            )  # A failed re-judge must not leave old verdicts active.
            verdicts = (verify_page(model("judge"), page["text"], texts, rng=rng(key), arm_ids=arm_ids)
                        if page["status"] == "captured" else {t: None for t in texts})
            save(
                out,
                {
                    "url": url,
                    "digest": digest,
                    "capture": page_capture_status(page),
                    "resolved_url": page.get("resolved_url"),
                    "version": VERIFY_VERSION,
                    "verdicts": verdicts,
                },
            )

        parallel(verify, sorted(by_url), questions_by_url.__getitem__)
        meta["verify_version"] = VERIFY_VERSION

        # 4. value the clusters that have at least one supported claim
        def value(qid: str) -> None:
            path = gdir / "clusters" / f"{qid}.json"
            if not path.is_file():
                return
            cluster_doc = read_json(path)
            if cluster_doc.get("truncated"):
                return
            texts = {}
            for cl in cluster_doc["clusters"]:
                ok = [c["text"] for c in claims[qid] if c["id"] in cl["members"] and support.get((qid, c["id"])) == 1]
                if ok:
                    texts[cl["id"]] = sorted(ok, key=lambda t: (-len(t), t))[0]
            out = gdir / "judge" / f"{qid}.json"
            digest = _sha([texts, iset.context, iset.baseline])
            if out.is_file() and read_json(out).get("digest") == digest:
                return
            values = value_findings(model("judge"), texts, question=iset.question(qid)["text"],
                                    context=iset.context, baseline=iset.baseline,
                                    rng=rng(qid, "value"), arm_ids=arm_ids) if texts else {}
            save(out, {"digest": digest, "values": values})

        if value_arms:
            support = supported_claims(run_dir, claims)
            parallel(value, sorted(claims.keys() - failed_questions), lambda qid: (qid,))
    finally:
        meta["capture_warnings"] = list(
            dict.fromkeys([*meta.get("capture_warnings", []), *warnings])
        )
        meta["updated_at"] = now()
        save(meta_path, meta)
    summary = {
        "run_dir": str(run_dir),
        "seed": meta["seed"],
        "cells_graded": len(cells),
        "claims": sum(len(v) for v in claims.values()),
        "pages": len(by_url),
        "model_calls": stats["model_calls"],
        "errors": errors,
        "warnings": warnings,
    }
    if topic:
        summary["incomplete_questions"] = sorted(failed_questions)
    if progress:
        progress(json.dumps(summary, indent=2))
    return summary


def supported_claims(
    run_dir: Path, claims: Mapping[str, list[Mapping[str, Any]]]
) -> dict[tuple[str, str], int | None]:
    """(question id, claim id) -> 1 supported, 0 unsupported, None unverifiable; uncited claims are absent."""
    verdicts: dict[tuple[str, str], int | None] = {}
    for path in (run_dir / "grading" / "verify").glob("*.json"):
        doc = read_json(path)
        for text, verdict in doc["verdicts"].items():
            verdicts[(doc["url"], text)] = verdict
    return {(qid, c["id"]): verdicts.get((c["url"], c["text"]))
            for qid, qclaims in claims.items() for c in qclaims if c.get("url")}


def _default_capture(url: str) -> dict[str, Any]:
    return capture_page(url)
