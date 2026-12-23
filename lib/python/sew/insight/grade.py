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
import math
import os
import random
import re
import threading
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date
from functools import partial
from itertools import combinations, islice, zip_longest
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, NoReturn, Sequence
from urllib.parse import parse_qsl, urlsplit

from .. import page_capture
from ..cost_model import load_price_table, model_cost
from ..harnesses.claude_code import SPEC as CLAUDE_CODE_SPEC
from ..harnesses.codex import SPEC as CODEX_SPEC
from ..judge import BlindingError
from ..judge_transport import (
    HARNESS_RETRY_REASONS,
    TRANSIENT_JUDGE_REASONS,
    ClaudeUsageLimit,
    CodexProviderChanged,
    HarnessUsageLimit,
    HarnessJudgeTransport,
    JudgeTransportError,
)
from ..worker_classes import WorkerClassRouter, WorkerClassStop
from . import answers
from .accounts import (
    AUTH_FAILURE as _AUTH_FAILURE,
    DEFAULT_MAX_ACCOUNT_SWITCHES,
    AccountRouter,
    GradeUsageLimit as GradeUsageLimit,
    adopt_legacy_codex_providers,
    auth_failure as _auth_failure,
    check_requests,
    consumer_tag,
    record_switch,
)
from .capture import (
    capture_page,
    capture_with_retries,
    failed_reason,
    is_grounding_redirect,
    page_capture_status,
    pdf_reader_info,
)
from .catalog import _STOPWORDS, InsightError, InsightSet, load_set
from .receipts import is_truncated_receipt, read_cell
from .run import (
    RUN_VERSION,
    _wait_for_lock,
    json_text,
    now,
    read_cells,
    read_json,
    write_json,
)

if TYPE_CHECKING:
    from .grade_units import GradeKernel

GRADE_VERSION = "insight-grade-v1"
CLUSTER_VERSION = "insight-cluster-v6"
VERIFY_VERSION = "insight-verify-v4"
EXTRACT_V1 = "extract-v1"
EXTRACT_V2 = "extract-v2"
EXTRACT_VERSIONS = (EXTRACT_V1, EXTRACT_V2)
EXTRACT_MODES = ("per-cell", "per-result")
MAX_CLAIMS = 25
MAX_CLAIMS_PER_RESULT = 8
MAX_V2_CELL_CLAIMS = 60
MAX_QUOTE_CHARS = 200
RAW_REPLIES = "raw-replies"
PAGE_CHARS = 60_000
BASELINE_CHARS = 60_000
# Cluster candidate bounds (insight-cluster-v4). A pair reaches the judge only if
# either claim keeps the other among its K_NEIGHBORS most similar partners (by
# IDF-weighted Jaccard, at least PAIR_FLOOR), or the two share a number that at most
# NUMBER_POSTING_CAP claims carry. The candidate count is therefore at most
# n * K_NEIGHBORS plus the capped number anchors, whatever the topic overlap.
K_NEIGHBORS = 8
# Topic stance pairing keeps the pre-v4 rule; it is capped by the topic grader.
STANCE_PAIR_JACCARD = 0.2
PAIR_FLOOR = 0.15
NUMBER_POSTING_CAP = 6
BATCH = 50
# A cluster round judges up to BATCH * ROUND_BATCHES candidates. It does not depend on
# --workers, which only sets how many of the round's batches run at once.
ROUND_BATCHES = 8
# Merge probe (insight-cluster-v6): before a merge applies, the surviving representative
# must also be judged equivalent to up to this many other members of the absorbed cluster.
PROBE_MEMBERS = 2
DEFAULT_AUTH_FAILURE_THRESHOLD = 5

Model = Callable[[Mapping[str, Any]], Mapping[str, Any]]


class GradeAuthAbort(InsightError):
    def __init__(self, count: int) -> None:
        replies = "reply" if count == 1 else "replies"
        super().__init__(
            f"Grading stopped after {count} consecutive {_AUTH_FAILURE} {replies}. "
            "Restore the model sign-in and resume grading."
        )


class _GradePaused(Exception):
    """A concurrent call stopped the grade before this call started."""


class _GradeCallLimit(InsightError):
    """The current invocation has no free model-call slots."""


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
_SOURCE_NUMBER = re.compile(r"\[\s*([0-9]+)\s*\]|(?:[s#]|source\s+)?([0-9]+)", re.I)
_REPLY_ERRORS = (InsightError, ValueError, KeyError, TypeError)


def _sha(value: Any) -> str:
    return hashlib.sha256(json_text(value).encode("utf-8")).hexdigest()[:16]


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


ASK_REPLY_ATTEMPTS = 2
ASK_HARNESS_RETRIES = 1


def _ask(
    model: Model,
    payload: Mapping[str, Any],
    check: Callable[[Any], Any],
    *,
    repair: Callable[[Exception], Mapping[str, Any] | None] | None = None,
) -> Any:
    """One model call, retried once on a malformed reply, and once more when a
    subscription harness times out or its process fails. A paid API model is never
    retried on transport failure here: only a harness transport raises
    ``JudgeTransportError``. An optional repair callback can supply additional
    payloads after the ordinary reply attempts are exhausted. Each repair payload
    gets one attempt before retryable failures return to the callback."""
    error: Exception | None = None
    replies, harness = ASK_REPLY_ATTEMPTS, ASK_HARNESS_RETRIES
    repairing = False
    while True:
        if not replies:
            assert error is not None
            if repair is None or (updated := repair(error)) is None:
                break
            payload = updated
            replies = 1
            repairing = True
        try:
            reply = model(copy.deepcopy(dict(payload)))
        except HarnessUsageLimit:
            raise
        except JudgeTransportError as exc:
            error = exc
            harness_failure = str(exc) in HARNESS_RETRY_REASONS
            if harness_failure and harness and not repairing:
                harness -= 1
                continue
            if not (exc.retryable_reply or (repairing and harness_failure)):
                raise InsightError(f"model reply unusable: {exc}") from exc
            replies -= 1
            continue
        try:
            return check(reply)
        except _REPLY_ERRORS as exc:
            error = exc
            replies -= 1
    raise InsightError(f"model reply unusable: {type(error).__name__}: {error}")


def capture_summary(pages: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Counts of page outcomes by reason, transient ones apart from permanent ones.

    Read after the sweep, so a transient reason is one that stayed transient. The
    summary is printed with the command result and never enters a pin or digest.
    """
    captured, transient, permanent = 0, Counter(), Counter()
    for page in pages:
        reason = failed_reason(page)
        if reason is None:
            captured += page.get("status") == "captured"
        elif page_capture.is_transient(reason):
            transient[reason] += 1
        else:
            permanent[reason] += 1
    return {
        "captured": captured,
        "transient": dict(sorted(transient.items())),
        "permanent": dict(sorted(permanent.items())),
    }


def _transient_failure(exc: BaseException) -> bool:
    cause = exc if isinstance(exc, JudgeTransportError) else exc.__cause__
    return isinstance(cause, JudgeTransportError) and str(cause) in TRANSIENT_JUDGE_REASONS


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


def _rendered(record: Mapping[str, Any]) -> answers.RenderedAnswer:
    rendered = record.get("_rendered_answer")
    if not isinstance(rendered, answers.RenderedAnswer):
        rendered = answers.render(record)
    return rendered


def _answer_material(record: Mapping[str, Any]) -> tuple[str, list[str]]:
    rendered = _rendered(record)
    return rendered.answer_text, [source["url"] for source in rendered.sources]


def _has_answer_material(record: Mapping[str, Any]) -> bool:
    return (
        not record.get("items")
        and record.get("kind") != "results"
        and record.get("response") not in (None, {}, [], "")
    )


def _extract_v1(
    model: Model, question: str, record: Mapping[str, Any]
) -> list[dict[str, Any]]:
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
        rendered = _rendered(record)
        if rendered.render.get("truncated_receipt"):
            return []  # The answer was lost with the receipt; do not extract from a dump.
        answer, urls = rendered.answer_text, [s["url"] for s in rendered.sources]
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


def _url_key(value: str) -> tuple | None:
    """Compare citation URLs without rewriting the original URL used for verification."""
    if not value or any(c.isspace() for c in value):
        return None
    try:
        url = urlsplit(
            value if "://" in value or value.startswith("//") else f"//{value}"
        )
        if (
            url.scheme not in ("", "http", "https")
            or not url.hostname
            or url.username
            or url.password
        ):
            return None
        query = tuple(sorted(
            (key, val)
            for key, val in parse_qsl(url.query, keep_blank_values=True)
            if not key.lower().startswith("utm_")
        ))
        default_ports = {"": (80, 443), "http": (80,), "https": (443,)}
        port = None if url.port in default_ports[url.scheme] else url.port
        return url.hostname.removeprefix("www."), port, url.path.rstrip("/"), query
    except ValueError:
        return None


def _resolve_source(
    value: Any, sources: Sequence[Mapping[str, Any]]
) -> Mapping[str, Any] | None:
    for entry in value if isinstance(value, list) else [value]:
        if isinstance(entry, str):
            entry = entry.strip()
            match = _SOURCE_NUMBER.fullmatch(entry)
            if not match:
                exact = next(
                    (source for source in sources if source["url"] == entry), None
                )
                if exact is not None:
                    return exact
                key = _url_key(entry)
                if key is not None:
                    for source in sources:
                        if _url_key(source["url"]) == key:
                            return source
                continue
            digits = (match[1] or match[2]).lstrip("0")
            entry = (
                int(digits or "0") if len(digits) <= len(str(len(sources))) else None
            )
        if type(entry) is int and 1 <= entry <= len(sources):
            return sources[entry - 1]
    return None


def _quote_key(text: str) -> str:
    return " ".join(text.casefold().split())


def _extract_v2(
    model: Model,
    question: str,
    record: Mapping[str, Any],
    sources: list[dict[str, Any]],
    *,
    answer: str | None,
    implicit: bool,
    cap: int,
) -> list[dict[str, Any]]:
    source_rule = (
        "The source is implicit. Omit the source field."
        if implicit
        else "Set source to the integer n of the single source that states the fact. "
        "If the answer has an inline [n] citation for the fact, use that source number. "
        "Use JSON null only when the answer states the fact without a citation. "
        "If a comparison needs several sources, write separate claims."
    )
    payload = {
        "sources": sources,
        "answer": answer,
        "vendor_notices": record.get("notices"),
        "question": question,
        "instructions": (
            "Extract atomic claims that help answer the question. Use only the supplied evidence. "
            "For each claim, first select a short verbatim quote from its source text or page_text. "
            "For answer claims without source text, quote the corresponding answer passage. "
            f"Keep quotes to at most {MAX_QUOTE_CHARS} characters. Then state one specific fact "
            "supported by the quote, naming the subject. Skip navigation, marketing and generalities. "
            f"{source_rule} Return at most {cap} claims, most specific first."
        ),
        "response_contract": {
            "claims": [
                {
                    "text": "<one atomic claim>",
                    "quote": "<verbatim span>",
                    **({} if implicit else {"source": 1}),
                }
            ]
        },
    }
    source_texts = {
        source["n"]: tuple(
            _quote_key(source.get(field) or "") for field in ("text", "page_text")
        )
        for source in sources
    }

    def check(reply: Any) -> list[dict[str, Any]]:
        if not isinstance(reply, Mapping) or not isinstance(reply.get("claims"), list):
            raise InsightError("extractor reply needs a claims array")
        claims = []
        for row in reply["claims"][:cap]:
            if not isinstance(row, Mapping) or not isinstance(row.get("text"), str):
                continue
            text = row["text"].strip()[:600]
            if not text:
                continue
            source = (
                sources[0] if implicit else _resolve_source(row.get("source"), sources)
            )
            quote = row.get("quote")
            quote = quote[:MAX_QUOTE_CHARS] if isinstance(quote, str) else ""
            key = _quote_key(quote)
            found = bool(
                source
                and key
                and any(key in text for text in source_texts[source["n"]])
            )
            claims.append(
                {
                    "text": text,
                    "url": source["url"] if source else None,
                    "quote": quote,
                    "quote_found": found,
                }
            )
        return claims

    first = None
    reply = model(copy.deepcopy(payload))
    try:
        first = check(reply)
    except _REPLY_ERRORS:
        pass
    cited = sum(claim["url"] is not None for claim in first or ())
    if first is not None and (not sources or cited * 2 >= len(first)):
        return first
    payload["instructions"] += (
        " Retry: return a JSON object with a claims array. "
        + source_rule
        + (
            " Use bare JSON integers (for example 1), with no quotes or brackets."
            if not implicit
            else ""
        )
    )
    try:
        reply = model(payload)
    except HarnessUsageLimit:
        raise
    except JudgeTransportError as exc:
        if first is not None and not _auth_failure(exc):
            return first
        raise
    try:
        retry = check(reply)
    except _REPLY_ERRORS as exc:
        if first is not None:
            return first
        raise InsightError(
            f"model reply unusable: {type(exc).__name__}: {exc}"
        ) from exc
    if first is not None and cited >= sum(claim["url"] is not None for claim in retry):
        return first
    return retry


def _check_method(extraction_version: str, extract_mode: str) -> None:
    if extraction_version not in EXTRACT_VERSIONS or extract_mode not in EXTRACT_MODES:
        raise InsightError("unknown extraction version or mode")
    if extraction_version == EXTRACT_V1 and extract_mode != "per-cell":
        raise InsightError("extract-v1 requires per-cell mode")


def _source_document(n: int, url: str, item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "n": n,
        "url": url,
        "title": item.get("title") or "",
        "published": item.get("published"),
        "text": item.get("text"),
        **({"page_text": item["page_text"]} if item.get("page_text") else {}),
    }


def extract_cell(
    model: Model,
    question: str,
    record: Mapping[str, Any],
    *,
    extraction_version: str = EXTRACT_V2,
    extract_mode: str = "per-cell",
) -> list[dict[str, Any]]:
    _check_method(extraction_version, extract_mode)
    if extraction_version == EXTRACT_V1:
        return _extract_v1(model, question, record)
    items = record.get("items") or []
    is_results = record.get("kind") == "results" or (
        record.get("kind") != "answer" and bool(items)
    )
    if is_results:
        sources = [
            _source_document(i, item["url"], item) for i, item in enumerate(items, 1)
        ]
        if not sources:
            return []
        if extract_mode == "per-result":
            per_result = [
                _extract_v2(
                    model,
                    question,
                    record,
                    [source],
                    answer=None,
                    implicit=True,
                    cap=MAX_CLAIMS_PER_RESULT,
                )
                for source in sources
            ]
            by_depth = (
                claim
                for row in zip_longest(*per_result)
                for claim in row
                if claim is not None
            )
            return list(islice(by_depth, MAX_V2_CELL_CLAIMS))
        return _extract_v2(
            model,
            question,
            record,
            sources,
            answer=None,
            implicit=False,
            cap=MAX_CLAIMS,
        )
    if record.get("response") in (None, {}, [], ""):
        return []
    rendered = _rendered(record)
    if rendered.render.get("truncated_receipt"):
        return []
    items_by_url = {item["url"]: item for item in items}
    sources = []
    for n, source in enumerate(rendered.sources, 1):
        url = source["url"]
        item = items_by_url.get(url, {})
        document = _source_document(n, url, {**source, **item})
        document["title"] = document["title"] or source.get("title", "")
        document["published"] = document["published"] or source.get("published")
        sources.append(document)
    return _extract_v2(
        model,
        question,
        record,
        sources,
        answer=rendered.answer_text,
        implicit=False,
        cap=MAX_V2_CELL_CLAIMS,
    )


# --------------------------------------------------------------------------
# 2. Cluster
# --------------------------------------------------------------------------


def _similarity_model(claims: Sequence[Mapping[str, Any]]):
    """IDF-weighted Jaccard over the given claims, shared by candidates and merge probes.

    Returns ``(tokens, postings, idf, similarity, pair_similarity)``. ``similarity(i, j,
    shared)`` scores a pair from the summed IDF of its shared tokens; ``pair_similarity(i,
    j)`` computes that sum itself.
    """
    n = len(claims)
    tokens = [content_tokens(c["text"]) for c in claims]
    postings: dict[str, list[int]] = defaultdict(list)
    for i in range(n):
        for token in tokens[i]:
            postings[token].append(i)
    idf = {t: math.log((n + 1) / len(ix)) for t, ix in postings.items()}
    weight = [math.fsum(idf[t] for t in toks) for toks in tokens]

    def similarity(i: int, j: int, shared: float) -> float:
        union = weight[i] + weight[j] - shared
        return shared / union if union > 0 else 0.0

    def pair_similarity(i: int, j: int) -> float:
        return similarity(i, j, math.fsum(idf[t] for t in tokens[i] & tokens[j]))

    return tokens, postings, idf, similarity, pair_similarity


def candidate_pairs(claims: Sequence[Mapping[str, Any]]) -> list[tuple[int, int, float]]:
    """Bounded candidate pairs: nearest neighbours by IDF-weighted Jaccard plus rare numbers.

    ``idf(t) = log((n + 1) / df(t))`` over the given claims. Terms in every claim
    receive the smallest positive weight. ``sim = sum idf(shared) / sum idf(union)``. Each claim keeps its
    ``K_NEIGHBORS`` best partners with ``sim >= PAIR_FLOOR`` (ties broken by index);
    a pair is kept when either end keeps it. Pairs sharing a number carried by at
    most ``NUMBER_POSTING_CAP`` claims are added at any score.
    """
    n = len(claims)
    tokens, postings, idf, similarity, _ = _similarity_model(claims)
    numbers: dict[str, list[int]] = defaultdict(list)
    for i, claim in enumerate(claims):
        for number in {m.replace(",", "") for m in re.findall(r"\d+(?:[.,]\d+)*", claim["text"])}:
            numbers[number].append(i)

    kept: dict[tuple[int, int], float] = {}
    for i in range(n):
        shared: dict[int, float] = defaultdict(float)
        for token in sorted(tokens[i]):
            for j in postings[token]:
                if j != i:
                    shared[j] += idf[token]
        scored = [(similarity(i, j, w), j) for j, w in shared.items()]
        scored = [(s, j) for s, j in scored if s >= PAIR_FLOOR]
        scored.sort(key=lambda sj: (-sj[0], sj[1]))
        for score, j in scored[:K_NEIGHBORS]:
            kept[(min(i, j), max(i, j))] = score
    for indices in numbers.values():
        if len(indices) <= NUMBER_POSTING_CAP:
            for i, j in combinations(indices, 2):
                if (i, j) not in kept:
                    common = tokens[i] & tokens[j]
                    kept[(i, j)] = similarity(i, j, math.fsum(idf[t] for t in common))
    pairs = [(i, j, score) for (i, j), score in kept.items()]
    pairs.sort(key=lambda p: (-p[2], p[0], p[1]))
    return pairs


def stance_candidate_pairs(
    claims: Sequence[Mapping[str, Any]],
) -> list[tuple[int, int, float]]:
    """Topic stance pairs: lexical similarity plus distinctive terms or numbers at any score.

    This is the pre-v4 cluster rule. Insight clustering no longer uses it because
    its anchor postings grow quadratically with the claim count.
    """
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
        if score >= STANCE_PAIR_JACCARD or (i, j) in anchors:
            pairs.append((i, j, score))
    pairs.sort(key=lambda p: (-p[2], p[0], p[1]))
    return pairs


def _run_workers(
    pool: ThreadPoolExecutor,
    width: int,
    fn: Callable[[Any], None],
    jobs: Sequence[Any] | Mapping[Any, Any],
    stopped: threading.Event | None,
) -> None:
    """Give each worker one job at a time so a stop leaves no queued jobs."""
    pending = iter(jobs)
    lock = threading.Lock()

    def work(_: int) -> None:
        while True:
            with lock:
                if stopped is not None and stopped.is_set():
                    return
                try:
                    job = next(pending)
                except StopIteration:
                    return
            fn(job)

    list(pool.map(work, range(min(width, len(jobs)))))


def cluster_claims(
    model: Model,
    claims: Sequence[Mapping[str, Any]],
    *,
    rng: random.Random,
    arm_ids: Sequence[str],
    exact_duplicates: bool = False,
    checkpoint: Mapping[str, Any] | None = None,
    record_progress: Callable[[dict[str, Any]], None] | None = None,
    announce: Callable[[str], None] | None = None,
    workers: int = 1,
    stopped: threading.Event | None = None,
) -> tuple[list[list[str]], int]:
    """Agglomerative clustering through representatives and merge probes (insight-cluster-v6).

    Exact duplicates fold first. Every cluster then has one representative claim,
    and two clusters merge only when the judge says their two representatives are
    equivalent, so a chain A~B~C~D cannot join A and D unless a representative
    comparison says so. The representative of a merged cluster is that of the larger
    cluster, ties going to the lower claim index.

    Candidates come from ``candidate_pairs`` in descending similarity. Each round
    takes the next ``BATCH * ROUND_BATCHES`` candidates, maps them to their current
    representative pairs, drops same-cluster pairs, duplicates and pairs already in
    the verdict cache, judges the rest in batches (concurrently over ``workers``),
    and applies the merges in candidate order. A merge applies only while both
    representatives still represent distinct clusters; otherwise the candidate is
    re-queued for the next round. Round contents never depend on ``workers``, so the
    clusters do not either. ``rng`` is unused: the order is fully determined.
    Progress is recorded after every round. If a batch fails, the checkpoint
    saves successful verdicts and resumes from the start of that round.

    Merge probe (v6). Representatives alone still chain across merge levels: a member
    joined its cluster because it matched that cluster's representative, and that
    representative then matched another. So a merge also needs the surviving
    representative to be judged equivalent to up to ``PROBE_MEMBERS`` other members of
    the absorbed cluster Y: the members least similar to it by the ``candidate_pairs``
    measure, ties going to the lower claim index. Exact-duplicate members are not
    probed, since they carry the text of one already probed. A Y with no other member
    needs no probe. Each round judges its representative pairs, then the probes of
    the accepted ones, then applies merges in candidate order. A merge is blocked
    when any probe is judged not equivalent. It is re-queued when the absorbed
    cluster changed or the surviving representative no longer survives since the probes
    were chosen. Probe verdicts share the verdict cache and the checkpoint.

    Known negatives. The probes cover only the two least similar members, and the
    absorbed cluster can change after a block. So a merge never applies while any cached
    verdict says the surviving representative differs from any current member of the
    absorbed cluster. The check runs when probes are planned, so a merge already known
    to fail is not probed again, and again when merges apply. It reads a per-claim set
    of cached negative verdicts, rebuilt from the checkpoint's verdicts on resume, and
    resolves each member's cluster at that moment, which stays correct as clusters
    grow by union. Each blocked (survivor, absorbed) pair is recorded once, with the
    members whose verdicts blocked it.
    """
    del rng  # kept for the caller's signature; there is no random step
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
    distinct = list(seen.values())
    pairs = [
        (distinct[i], distinct[j])
        for i, j, _ in candidate_pairs([claims[i] for i in distinct])
    ]

    # Cluster state over claim indices: the representative and the size of each
    # root. Duplicate folding above fixed the starting roots; the first distinct
    # claim of each text is the representative of its folded cluster.
    size = [0] * len(claims)
    for i in range(len(claims)):
        size[find(i)] += 1
    rep_of = {find(i): i for i in distinct}  # root -> representative claim index
    is_rep = {i: find(i) for i in distinct}  # representative -> its root

    ids = {c["id"]: i for i, c in enumerate(claims)}
    verdicts: dict[tuple[int, int], int] = {}
    # Claims each claim was judged not equivalent to, in both directions.
    negatives: dict[int, set[int]] = defaultdict(set)
    judged = probes_judged = scanned = requeued = 0
    # (survivor, absorbed) representative pair of every blocked merge, by claim index,
    # mapped to the absorbed members whose verdicts blocked it.
    blocked: dict[tuple[int, int], tuple[int, ...]] = {}

    def learn(pair: tuple[int, int], same: int) -> None:
        verdicts[pair] = same
        if not same:
            negatives[pair[0]].add(pair[1])
            negatives[pair[1]].add(pair[0])

    requeue: list[int] = []  # candidate positions taken earlier and still unresolved
    pending_probes: list[tuple[int, int]] | None = None
    if checkpoint:
        # Restore clusters and their representatives from the checkpoint.
        rep_of, is_rep = {}, {}
        for cluster in checkpoint["clusters"]:
            members = [ids[cid] for cid in cluster["members"]]
            root = members[0]
            for member in members[1:]:
                parent[find(member)] = find(root)
            root = find(root)
            size[root] = len(members)
            rep = ids[cluster["representative"]] if cluster.get("representative") else min(members)
            rep_of[root] = rep
            is_rep[rep] = root
        for a, b, same in checkpoint.get("verdicts", []):
            learn(_key(ids[a], ids[b]), int(same))
        judged = checkpoint.get("rep_pairs_judged", checkpoint["pairs_judged"])
        probes_judged = checkpoint.get("probe_pairs_judged", 0)
        for kept, dropped, probed in checkpoint.get("blocked_merges", []):
            blocked.setdefault((ids[kept], ids[dropped]), tuple(ids[m] for m in probed))
        scanned = checkpoint.get("pairs_scanned", 0)
        requeued = checkpoint.get("requeued", 0)
        requeue = list(checkpoint.get("requeue", []))
        if "pending_probes" in checkpoint:
            pending_probes = [_key(ids[a], ids[b]) for a, b in checkpoint["pending_probes"]]

    distinct_by_root: dict[int, set[int]] = defaultdict(set)
    for member in distinct:
        distinct_by_root[find(member)].add(member)

    def clusters() -> list[tuple[list[str], str]]:
        members: dict[int, list[str]] = {}
        for i, c in enumerate(claims):
            members.setdefault(find(i), []).append(c["id"])
        return sorted(
            ((sorted(g), claims[rep_of[r]]["id"]) for r, g in members.items()),
            key=lambda gr: gr[0][0],
        )

    def distribution() -> dict[str, Any]:
        sizes = sorted((len(g) for g, _ in clusters()), reverse=True)
        return {
            "largest": sizes[:5],
            "singletons": sum(1 for n in sizes if n == 1),
            "clusters": len(sizes),
        }

    def record() -> None:
        if record_progress is None:
            return
        groups = clusters()
        record_progress(
            {
                "groups": [g for g, _ in groups],
                "representatives": [r for _, r in groups],
                "pairs_considered": len(pairs),
                "pairs_judged": judged + probes_judged,
                "rep_pairs_judged": judged,
                "probe_pairs_judged": probes_judged,
                "merges_blocked_by_probe": len(blocked),
                "blocked_merges": [
                    [claims[a]["id"], claims[b]["id"], [claims[m]["id"] for m in probed]]
                    for (a, b), probed in blocked.items()
                ],
                "requeued": requeued,
                "pairs_scanned": scanned,
                "requeue": list(requeue),
                **({"pending_probes": [[claims[a]["id"], claims[b]["id"]] for a, b in pending_probes]}
                   if pending_probes is not None else {}),
                "verdicts": [
                    [claims[i]["id"], claims[j]["id"], same]
                    for (i, j), same in sorted(verdicts.items())
                ],
                "cluster_sizes": distribution(),
                "truncated": bool(requeue) or scanned < len(pairs),
            }
        )

    def request(batch: Sequence[tuple[int, int]]) -> tuple[list[str], dict[str, Any]]:
        """Labels and the blinded payload for one batch of pairs, representative or probe."""
        labels = [f"p{n + 1}" for n in range(len(batch))]
        payload = {
            "instructions": EQUIVALENT,
            "pairs": [{"p": lab, "a": claims[i]["text"], "b": claims[j]["text"]}
                      for lab, (i, j) in zip(labels, batch)],
            "response_contract": {"same": {lab: "<0 or 1>" for lab in labels}},
        }
        assert_blind(payload, arm_ids)
        return labels, payload

    def current(i: int, j: int) -> tuple[int, int] | None:
        """The candidate's representative pair, or None when already one cluster."""
        ri, rj = find(i), find(j)
        if ri == rj:
            return None
        return _key(rep_of[ri], rep_of[rj])

    def merge(a: int, b: int) -> None:
        """Join the clusters represented by ``a`` and ``b``; the larger one keeps its representative."""
        keep, drop = survivor(a, b)
        rk, rd = is_rep[keep], is_rep[drop]
        parent[rd] = rk
        size[rk] += size[rd]
        distinct_by_root[rk].update(distinct_by_root.pop(rd))
        del is_rep[drop], rep_of[rd]

    def survivor(a: int, b: int) -> tuple[int, int]:
        """The representative that survives a merge of ``a`` and ``b``, then the absorbed one."""
        return (a, b) if (-size[is_rep[a]], a) < (-size[is_rep[b]], b) else (b, a)

    def known_negatives(keep: int, drop: int) -> tuple[int, ...]:
        """Current members of the absorbed cluster that ``keep`` was judged not equivalent to."""
        return tuple(sorted(negatives[keep] & distinct_by_root[is_rep[drop]]))

    position_of = {claim: n for n, claim in enumerate(distinct)}
    _, _, _, _, pair_similarity = _similarity_model([claims[i] for i in distinct])

    def probe_plan(keep: int, drop: int) -> tuple[int, int, int, tuple[int, ...]]:
        """Survivor, absorbed representative, absorbed size and the members to probe."""
        root = is_rep[drop]
        others = list(distinct_by_root[root] - {drop})
        others.sort(key=lambda m: (pair_similarity(position_of[m], position_of[keep]), m))
        return keep, drop, size[root], tuple(others[:PROBE_MEMBERS])

    if announce is not None:
        remaining = -(-(len(pairs) - scanned + len(requeue)) // BATCH)
        announce(
            f"{len(distinct)} distinct claims, {len(pairs)} candidate pairs, "
            f"unfiltered batch count before re-queuing is {remaining}"
            + (f" (resuming after {scanned} pairs)" if scanned else "")
        )
    # A grade waiting on its first verdict has nothing to checkpoint if auth fails.
    if stopped is None or (scanned >= len(pairs) and not requeue):
        record()
    width = max(1, workers)
    pool = ThreadPoolExecutor(max_workers=width) if width > 1 else None

    def judge(todo: Sequence[tuple[int, int]]) -> tuple[int, BaseException | None]:
        """Judge pairs in batches; return how many were judged and the first failure."""
        batches = [todo[start : start + BATCH] for start in range(0, len(todo), BATCH)]
        # Checkpoints record successful batches in full. Preserve the original
        # boundaries and labels for batches that had no verdicts saved.
        jobs = [(batch, *request(batch)) for batch in batches
                if any(pair not in verdicts for pair in batch)]
        outcomes: list[tuple[Any, BaseException | None] | None] = [None] * len(jobs)

        def judge_batch(index: int) -> None:
            _, labels, payload = jobs[index]
            try:
                outcomes[index] = (
                    _ask(model, payload, _binary_map("same", labels)),
                    None,
                )
            except Exception as exc:
                outcomes[index] = (None, exc)

        if pool is None:
            for index in range(len(jobs)):
                judge_batch(index)
                outcome = outcomes[index]
                if outcome is not None and outcome[1] is not None:
                    break
        else:
            _run_workers(pool, width, judge_batch, range(len(jobs)), stopped)
        failure = None
        done = 0
        for (batch, labels, _), outcome in zip(jobs, outcomes):
            if outcome is None:
                failure = failure or _GradePaused()
                continue
            same, error = outcome
            if error is not None:
                if failure is None or _auth_failure(error):
                    failure = error
                continue
            for lab, pair in zip(labels, batch):
                learn(pair, same[lab])
            done += len(batch)
        return done, failure

    def checkpoint_failure(failure: BaseException, done: int) -> NoReturn:
        if done or not (_auth_failure(failure) or isinstance(failure, _GradePaused)):
            record()
        raise failure

    try:
        while scanned < len(pairs) or requeue:
            fresh = min(len(pairs), scanned + max(0, BATCH * ROUND_BATCHES - len(requeue)))
            taken = requeue + list(range(scanned, fresh))
            # Map the round to representative pairs as the clusters stand now.
            mapped: dict[int, tuple[int, int]] = {}
            to_judge: list[tuple[int, int]] = []
            queued: set[tuple[int, int]] = set()
            for position in taken:
                rep_pair = current(*pairs[position])
                if rep_pair is None:
                    continue
                mapped[position] = rep_pair
                if rep_pair not in verdicts and rep_pair not in queued:
                    queued.add(rep_pair)
                    to_judge.append(rep_pair)
            # Phase 1: the representative pairs. Keep the round's starting clusters and
            # candidate positions until all verdicts are available. Resume maps the same
            # round and reuses the cache.
            reps_done, failure = judge(to_judge)
            judged += reps_done
            if failure is not None:
                checkpoint_failure(failure, reps_done)

            # Phase 2: probe the merges the judge accepted. No merge has applied yet, so
            # each plan reads the clusters as they stood when the round began.
            plans: dict[tuple[int, int], tuple[int, int, int, tuple[int, ...]]] = {}
            probe_todo: list[tuple[int, int]] = []
            probe_queued: set[tuple[int, int]] = set()
            for rep_pair in dict.fromkeys(mapped.values()):
                if not verdicts[rep_pair]:
                    continue
                keep, drop = survivor(*rep_pair)
                if known_negatives(keep, drop):
                    continue  # already known to fail: judge no new probes for it
                plans[rep_pair] = plan = probe_plan(keep, drop)
                for member in plan[3]:
                    probe = _key(plan[0], member)
                    if probe not in verdicts and probe not in probe_queued:
                        probe_queued.add(probe)
                        probe_todo.append(probe)
            if pending_probes is None:
                pending_probes = probe_todo
            done, failure = judge(pending_probes)
            probes_judged += done
            if failure is not None:
                checkpoint_failure(failure, reps_done + done)
            pending_probes = None

            left: list[int] = []
            for position, rep_pair in mapped.items():
                i, j = pairs[position]
                if find(i) == find(j):
                    continue
                if not verdicts[rep_pair]:
                    continue
                a, b = rep_pair
                if a not in is_rep or b not in is_rep:
                    requeued += 1
                    left.append(position)
                    continue
                keep, drop = survivor(a, b)
                failing = known_negatives(keep, drop)
                if failing:
                    blocked.setdefault((keep, drop), failing)
                    continue
                # The probes hold only while the absorbed cluster is as it was and the
                # same representative still survives. The survivor may have grown.
                plan = plans.get(rep_pair)
                if plan is None or plan[:2] != (keep, drop) or size[is_rep[drop]] != plan[2]:
                    requeued += 1
                    left.append(position)
                else:
                    merge(a, b)
            requeue = sorted(left)
            scanned = fresh
            record()
    finally:
        if pool is not None:
            pool.shutdown(wait=True)
    if announce is not None:
        sizes = distribution()
        announce(
            f"{len(pairs)} candidate pairs, {judged} representative pairs judged, "
            f"{requeued} requeued; largest clusters {sizes['largest']}, "
            f"{sizes['singletons']} singletons; {probes_judged} probe pairs judged, "
            f"{len(blocked)} merges blocked by probe"
        )
    return [g for g, _ in clusters()], judged + probes_judged


def _key(i: int, j: int) -> tuple[int, int]:
    return (i, j) if i < j else (j, i)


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
    model: Model,
    page: str,
    texts: Sequence[str],
    *,
    rng: random.Random,
    arm_ids: Sequence[str],
) -> dict[str, int]:
    verdicts: dict[str, int] = {}
    for batch, labels, payload in verification_batches(page, texts, rng, arm_ids):
        got = _ask(model, payload, _binary_map("supported", labels))
        verdicts.update({t: got[lab] for lab, t in zip(labels, batch)})
    return verdicts


def verification_batches(page, texts, rng, arm_ids):
    order = list(texts)
    rng.shuffle(order)
    for batch in _batches(order, 40):
        labels = [f"c{n + 1}" for n in range(len(batch))]
        payload = {
            "instructions": VERIFY,
            "page": excerpt(page, batch),
            "claims": [{"c": lab, "text": t} for lab, t in zip(labels, batch)],
            "response_contract": {"supported": {lab: "<0 or 1>" for lab in labels}},
        }
        assert_blind(payload, arm_ids)
        yield batch, labels, payload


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
        **(
            {"worker_class": name}
            if (name := getattr(model, "worker_class", None))
            else {}
        ),
        **(
            {"reported_models": list(reported)}
            if (reported := getattr(model, "reported_models", ()))
            else {}
        ),
    }


def _request_identity(
    model: Model, *, require_provider: bool = True, role: str | None = None
) -> dict[str, Any]:
    """Identity confirmed before calling a model; receipts remain separate evidence."""
    descriptor = _describe(model)
    descriptor.pop("reported_models", None)
    if "worker_class" in descriptor:
        return {**descriptor, "auth_source": "broker"}
    if hasattr(model, "harness_auth"):
        from ..broker_auth import auth_source

        descriptor["auth_source"] = auth_source(model.harness_auth)
        if descriptor["harness"] == CODEX_SPEC.id:
            provider = getattr(model, "codex_broker_provider", None)
            if (
                isinstance(model, HarnessJudgeTransport)
                and descriptor["auth_source"] == "broker"
                and role is not None
            ):
                try:
                    provider = model.resolve_codex_broker_provider()
                except JudgeTransportError as exc:
                    raise InsightError(
                        f"The {role} Codex broker preflight failed: {exc}. "
                        "Restore the model sign-in and rerun grading."
                    ) from None
        else:
            provider = getattr(model, "claude_broker_provider", None)
        if (
            require_provider
            and isinstance(model, HarnessJudgeTransport)
            and model.harness_id == CLAUDE_CODE_SPEC.id
            and descriptor["auth_source"] == "broker"
            and provider is None
        ):
            raise InsightError("Claude Code broker grading requires a provider on the transport")
        descriptor["broker_provider"] = provider
    return descriptor


def _preflight_models(
    models: Mapping[str, Model],
    requests: Mapping[str, dict[str, Any]],
    router: AccountRouter | None = None,
) -> None:
    def no_retry() -> NoReturn:
        raise JudgeTransportError("preflight_retry_skipped")

    checked = []
    for role, request in requests.items():
        if request["auth_source"] != "broker" or request in checked:
            continue
        checked.append(request)
        payload = {
            "instructions": "Return the JSON object shown in response_contract.",
            "response_contract": {"ok": True},
        }
        instance = models[role]

        def probe(provider=None, generation=None):
            if provider is not None:
                instance.claude_broker_provider = provider
            if isinstance(instance, HarnessJudgeTransport):
                return instance(payload, before_retry=no_retry)
            return instance(payload)

        try:
            if router is not None and request.get("pool"):
                router.call(role, probe)
            else:
                probe()
        except HarnessUsageLimit as exc:
            raise GradeUsageLimit.from_refusal(
                exc, role, during_preflight=True
            ) from None
        except JudgeTransportError as exc:
            if _auth_failure(exc):
                roles = "/".join(
                    name for name, identity in requests.items() if identity == request
                )
                provider = request["broker_provider"] or request["harness"]
                raise InsightError(
                    f"The {roles} transport using broker provider {provider} returned {_AUTH_FAILURE}. "
                    "Restore the model sign-in and rerun grading."
                ) from None


def grading_tree(run_dir: Path, name: str, *, for_write: bool = False) -> Path:
    """Resolve a tree name, rejecting symlinks when grading would write into it."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        raise InsightError("grading tree name must be a single directory name")
    path = run_dir / name
    if for_write and path.is_symlink():
        raise InsightError("grading tree cannot be a symbolic link")
    return path


def _lost_answer(cell: Mapping[str, Any]) -> bool:
    """A legacy answer cell whose receipt was cut. Its answer cannot be read back.

    A cell that kept result items is not one: those items were the extraction input.
    """
    response = cell.get("response")
    # A published cell keeps no response, only a flag saying its receipt was cut.
    cut = is_truncated_receipt(response) or (
        isinstance(response, Mapping)
        and response.get("local_only") is True
        and response.get("truncated_receipt") is True
    )
    return _has_answer_material(cell) and cut


def extract_matches_cell(extract: Mapping[str, Any], cell: Mapping[str, Any]) -> bool:
    response = cell.get("response")
    public_stub = isinstance(response, Mapping) and response.get("local_only") is True
    return (
        cell.get("status") == "ok"
        and not _lost_answer(cell)
        and (public_stub or _sha(cell) == extract.get("cell_sha"))
    )


def load_claims(
    run_dir: Path,
    *,
    question_id: str | None = None,
    grading: str = "grading",
    current_cells: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Extracted claims per question, each with a stable id ``<arm_id>#<n>``.

    Ids are unique only within a question; anything keyed across questions must use
    ``(question_id, id)``.
    """
    out: dict[str, list[dict[str, Any]]] = {}
    extracts = grading_tree(run_dir, grading) / "extract"
    paths = (
        extracts.glob("*/*.json")
        if question_id is None
        else (extracts / question_id).glob("*.json")
    )
    for path in sorted(paths):
        doc = read_json(path)
        key = doc["question_id"], doc["arm_id"]
        if current_cells is not None:
            if not extract_matches_cell(doc, current_cells.get(key, {})):
                continue
        else:
            stored = run_dir / "cells" / key[0] / f"{key[1]}.json"
            if stored.is_file() and _lost_answer(read_json(stored)):
                continue  # An older extract must not keep credit for a lost answer.
        out.setdefault(doc["question_id"], []).extend(
            {"id": f"{doc['arm_id']}#{n + 1}", "arm_id": doc["arm_id"], "question_id": doc["question_id"], **c}
            for n, c in enumerate(doc["claims"])
        )
    return out


def judged_texts(
    cluster_doc: Mapping[str, Any],
    claims: Sequence[Mapping[str, Any]],
    support: Mapping[tuple[str, str], int | None],
    qid: str,
) -> dict[str, str]:
    """The text the judge values for each cluster: its longest supported claim."""
    texts = {}
    for cl in cluster_doc["clusters"]:
        ok = [
            c["text"]
            for c in claims
            if c["id"] in cl["members"] and support.get((qid, c["id"])) == 1
        ]
        if ok:
            texts[cl["id"]] = sorted(ok, key=lambda t: (-len(t), t))[0]
    return texts


def judge_digest(texts: Mapping[str, str], iset) -> str:
    """Identify a valuation by the texts it scored, so a rejected claim voids it."""
    return _sha([texts, iset.context, iset.baseline])


def judged_text_digests(texts: Mapping[str, str]) -> dict[str, str]:
    """One digest per valued cluster, so a report can tell which valuation went stale."""
    return {cid: _sha(text) for cid, text in texts.items()}


def stale_valuation(
    judge: Mapping[str, Any], texts: Mapping[str, str], iset
) -> bool:
    """True when the judge scored a text that is no longer what this cluster is valued on.

    A cluster whose every claim was rejected has no text now and cannot be credited, so
    only clusters that still have a supported claim are compared. A valuation saved
    before per-cluster digests existed can only be checked as a whole.
    """
    saved = judge.get("text_digests")
    if isinstance(saved, Mapping):
        context_digest = judge.get("context_digest")
        if context_digest is not None and context_digest != _sha([iset.context, iset.baseline]):
            return True
        if context_digest is None and saved.keys() == texts.keys():
            return judge.get("digest") != judge_digest(texts, iset)
        return any(saved.get(cid) != digest for cid, digest in judged_text_digests(texts).items())
    return judge.get("digest") != judge_digest(texts, iset)


def _cluster_digest(claims):
    return _sha([CLUSTER_VERSION, [(claim["id"], claim["text"]) for claim in claims]])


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


def _meter_provider_calls(meter, instance, provider, *, launched):
    counts = getattr(instance, "claude_calls_by_provider", None)
    if counts is None:
        counts = {provider: 1} if provider and launched else {}
    if counts:
        by_provider = meter.setdefault("claude_calls_by_provider", {})
        for provider, count in counts.items():
            by_provider[provider] = by_provider.get(provider, 0) + count


def _grade_meter(
    meta: dict, roles=("extractor", "judge"), *, key="grading_cost"
) -> dict:
    return meta.setdefault(
        key,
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
                for kind in roles
            },
        },
    )


def require_pdf_reader() -> dict[str, str]:
    """The PDF reader that will extract cited PDFs, or a clear error.

    Without it every cited PDF would be recorded as unverifiable and the cause
    would be invisible, so grading refuses to start.
    """
    try:
        return pdf_reader_info()
    except ImportError as exc:
        raise InsightError(
            "grading needs a PDF reader to verify cited PDFs; install the 'pdf' extra "
            "(pip install 'searchlight[pdf]') and grade again"
        ) from exc


def _reusable_page(
    path: Path, url: str, pdf_reader: dict[str, str]
) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    page = read_json(path)
    if page.get("url") != url or not _current_capture_method(page, pdf_reader):
        return None
    # A transient failure is captured again on the next pass. So is a record that
    # predates typed failures (``fetch_failed``). Permanent outcomes are reused.
    reason = page.get("reason") or ""
    if reason == "fetch_failed" or page_capture.is_transient(reason):
        return None
    return page


def _clean_captured_page(page: dict[str, Any]) -> dict[str, Any]:
    """Apply the JSON writer's surrogate handling before grading uses the page."""
    return json.loads(json_text(page))


def _digest_page(page: Mapping[str, Any]) -> dict[str, Any]:
    """The page as verification digests it: retry bookkeeping is not evidence."""
    return {k: v for k, v in page.items() if k not in ("attempts", "attempt_reasons")}


def _current_capture_method(page: Mapping[str, Any], pdf_reader: dict[str, str]) -> bool:
    # Older captures did not distinguish non-PDF pages from PDF text with
    # unknown provenance. Refetch those pages as well as PDFs from another reader.
    return (
        page.get("version") == VERIFY_VERSION
        and "pdf_reader" in page
        and page["pdf_reader"] in (None, pdf_reader)
    )


def _extract_input(record):
    digest = _sha(record)
    rendered = answers.render(record) if _has_answer_material(record) else None
    render_sha = (
        _sha([rendered.answer_text, rendered.sources, rendered.render])
        if rendered
        else None
    )
    return digest, rendered, render_sha


def _current_extract(cached, record, digest, render_sha):
    return (
        cached.get("cell_sha") == digest
        and cached.get("question_id") == record["question_id"]
        and cached.get("arm_id") == record["arm_id"]
        and cached.get("render_sha") == render_sha
    )


def _cluster_checkpoint(path, digest):
    saved = read_json(path) if path.is_file() else {}
    return (
        saved
        if saved.get("digest") == digest and saved.get("version") == CLUSTER_VERSION
        else {}
    )


def _page_key(url):
    return hashlib.sha256(url.encode()).hexdigest()[:20]


def _current_verdicts(record, evidence):
    cached = record.get("verdicts", {})
    if record.get("version") == VERIFY_VERSION and record.get("digest") == _sha(
        [VERIFY_VERSION, sorted(cached), evidence]
    ):
        return cached
    return None


def _remaining_roles(
    run_dir, gdir, grading, cells, current_cells, pdf_reader, iset, value_arms
):
    for path in cells:
        cell = read_cell(path)
        out = gdir / "extract" / cell["question_id"] / f"{cell['arm_id']}.json"
        if not out.is_file():
            return {"extractor", "judge"}
        digest, _, render_sha = _extract_input(cell)
        if not _current_extract(read_json(out), cell, digest, render_sha):
            return {"extractor", "judge"}
    claims = load_claims(run_dir, grading=grading, current_cells=current_cells)
    clusters = {}
    texts_by_url = {}
    for qid, rows in claims.items():
        checkpoint = _cluster_checkpoint(
            gdir / "clusters" / f"{qid}.json", _cluster_digest(rows)
        )
        if not checkpoint or checkpoint["truncated"]:
            return {"judge"}
        clusters[qid] = checkpoint
        for row in rows:
            if url := row.get("url"):
                texts_by_url.setdefault(url, set()).add(row["text"])
    for url, texts in texts_by_url.items():
        key = _page_key(url)
        page = _reusable_page(gdir / "pages" / f"{key}.json", url, pdf_reader)
        if page is None:
            return {"judge"}
        out = gdir / "verify" / f"{key}.json"
        verdicts = (
            _current_verdicts(read_json(out), _digest_page(page))
            if out.is_file()
            else None
        )
        if page["status"] == "captured" and (
            verdicts is None or texts - verdicts.keys()
        ):
            return {"judge"}
        if verdicts is None or texts - verdicts.keys():
            # A changed verification result can invalidate the cached valuation.
            if value_arms:
                return {"judge"}
    if value_arms:
        support = supported_claims(run_dir, claims, grading=grading)
        for qid, rows in claims.items():
            texts = judged_texts(clusters[qid], rows, support, qid)
            out = gdir / "judge" / f"{qid}.json"
            if texts and (
                not out.is_file()
                or read_json(out).get("digest") != judge_digest(texts, iset)
            ):
                return {"judge"}
    return set()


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
    extraction_version: str | None = None,
    extract_mode: str | None = None,
    grading: str = "grading",
    fresh_tree: bool = False,
    max_model_calls: int | None = None,
    auth_failure_threshold: int | None = None,
    claude_token_pool: str | None = None,
    max_account_switches: int = DEFAULT_MAX_ACCOUNT_SWITCHES,
    account_switch_reason: str | None = None,
    sweep: bool = True,
    lock_deadline: float = 0,
    worker_classes=None,
    worker_transport=HarnessJudgeTransport,
    grade_kernel: GradeKernel | None = None,
    retry_capture: bool = True,
) -> dict[str, Any]:
    """Grade a run. ``extractor`` and ``judge`` build one model per worker thread.

    With ``sweep`` (the default) every page and question that ended on a transient
    outcome gets one more attempt in this process before the result is written.
    Topic grading uses its own model budget and leaves the auth gate disabled
    when it does not pass an auth failure threshold.
    """
    pdf_reader = require_pdf_reader()  # Before any tree is created or page captured.
    manifest = read_json(run_dir / "manifest.json")
    iset = insight_set or load_set(manifest["set_id"], set_root)
    if iset.set_id != manifest["set_id"] or iset.sha256 != manifest["set_sha256"]:
        raise InsightError(f"set {iset.set_id} changed since this run; grade with the old set")
    topic = manifest.get("topic") or {}
    private = "private" in (manifest.get("visibility"), topic.get("visibility"))
    if private and not topic:
        from ..topic.run import _check_run_path

        run_dir = run_dir.parent.resolve() / run_dir.name
        _check_run_path(run_dir.absolute(), run_dir.absolute().parent, "private")
    save = partial(write_json, private=private)
    cells, cell_dates, current_cells = [], {}, {}
    for path, record in read_cells(run_dir, manifest):
        if record.get("status") == "ok":
            cells.append(path)
            key = (record["question_id"], record["arm_id"])
            cell_dates[key] = record.get("date") or manifest.get("run_date")
            if manifest.get("version") == RUN_VERSION:
                current_cells[key] = record
    # The automatic run budget covers query writing and follow-up planning.
    # Keep honoring saved caps on older manifests without an explicitness flag.
    if max_model_calls is None and not topic and manifest.get("model_call_cap_explicit", True):
        max_model_calls = manifest.get("max_model_calls")
    if max_model_calls is not None and max_model_calls < 0:
        raise InsightError("--max-model-calls must be non-negative")
    if auth_failure_threshold is None and not topic:
        auth_failure_threshold = DEFAULT_AUTH_FAILURE_THRESHOLD
    if auth_failure_threshold is not None and auth_failure_threshold < 1:
        raise InsightError("--auth-failure-threshold must be positive")
    if max_account_switches < 0:
        raise InsightError("--max-account-switches must be non-negative")
    if account_switch_reason is not None and (
        claude_token_pool or not account_switch_reason.strip()
    ):
        raise InsightError(
            "--account-switch-reason requires non-empty text and no token pool"
        )
    gdir = grading_tree(run_dir, grading, for_write=True)
    tree_exists = gdir.exists()
    if tree_exists and fresh_tree:
        raise InsightError(f"grading tree {grading!r} already exists")

    worker_classes = worker_classes or {}
    if grade_kernel is not None:
        from .grade_units import GradeTask, GradeUnits

        if worker_classes or claude_token_pool or before_model_call:
            raise InsightError(
                "Kernel grading handles worker selection and model budgeting in the kernel"
            )
    factories = {"extractor": extractor, "judge": judge}
    legacy_roles = factories.keys() - worker_classes.keys()
    needed = set(factories) if cells else set()

    def describe_transports(previous=None):
        if grade_kernel is not None and grade_kernel.descriptors is not None:
            requests, descriptors = grade_kernel.descriptors
            return {}, requests, descriptors
        models = {
            kind: factory()
            for kind, factory in factories.items()
            if kind in legacy_roles
        }
        identities = {
            kind: _request_identity(
                instance,
                require_provider=grade_kernel is None
                and not topic
                and not claude_token_pool
                and kind in needed,
                role=kind
                if grade_kernel is None and not topic and kind in needed
                else None,
            )
            for kind, instance in models.items()
        }
        for kind in legacy_roles - needed:
            identity = identities[kind]
            old = (previous or {}).get(kind) or {}
            if (
                identity["harness"] == CODEX_SPEC.id
                and identity["broker_provider"] is None
            ):
                if old and "broker_provider" not in old:
                    identity.pop("broker_provider")
                else:
                    identity["broker_provider"] = old.get("broker_provider")
        descriptors = {kind: _describe(instance) for kind, instance in models.items()}
        return models, identities, descriptors

    lock = threading.RLock()
    meta = {}
    meta_path = gdir / "grading.json"
    persist = partial(write_json, meta_path, meta, private=private, durable=True)
    consumer = consumer_tag("grade", manifest.get("run_id", run_dir.name), grading)
    router = (
        AccountRouter(
            claude_token_pool,
            consumer,
            max_account_switches,
            auth_failure_threshold or DEFAULT_AUTH_FAILURE_THRESHOLD,
            lock,
            meta,
            persist,
        )
        if claude_token_pool
        else None
    )
    workers_router = (
        WorkerClassRouter(
            worker_classes,
            consumer,
            lock,
            meta,
            persist,
            max_switches=max_account_switches,
            auth_threshold=auth_failure_threshold or DEFAULT_AUTH_FAILURE_THRESHOLD,
            other_switches=lambda: router.generation if router else 0,
        )
        if worker_classes
        else None
    )
    if router is not None and workers_router is not None:
        router.other_switches = lambda: workers_router.switches
    # Fresh regrades must be able to retry initial account selection with the
    # same output name. Probes that can switch accounts still need the tree lock.
    bound_fresh = fresh_tree and router is not None
    probed = (
        grade_kernel is None
        and auth_failure_threshold is not None
        and not tree_exists
        and not claude_token_pool
    )
    described = probed or (router is not None and not tree_exists)
    if described:
        initial_models, requests, initial_descriptors = describe_transports()
    if bound_fresh:
        requests = router.bind(requests, None, roles=needed)
        meta.pop("requests")
    if probed:
        _preflight_models(
            initial_models,
            {role: requests[role] for role in requests if role in needed},
        )
    elif not tree_exists and router is not None:
        _preflight_models(
            initial_models,
            {
                role: request
                for role, request in requests.items()
                if role in needed and request["harness"] == CODEX_SPEC.id
            },
        )
    try:
        gdir.mkdir(mode=0o700 if private else 0o777, exist_ok=not fresh_tree)
    except FileExistsError as exc:
        raise InsightError(f"grading tree {grading!r} already exists") from exc

    # Pin the method before any worker writes an artifact. Two concurrent
    # invocations must agree even when the tree started empty.
    local = threading.local()
    arm_ids = sorted(manifest["profiles"])
    errors: list[str] = []
    failed_questions: set[str] = set()
    # (message, questions, transient) for every failed job, so a sweep can drop
    # the transient ones and keep the rest.
    failures: list[tuple[str, frozenset[str], bool]] = []
    sweep_pages: set[str] = set()
    stats = {"model_calls": 0}
    stopped = threading.Event()
    auth_failures = 0
    usage_stop = None
    pool_stop = None
    provider_stop = None
    legacy_switches = 0
    fd = os.open(gdir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _wait_for_lock(
            fd,
            f"grading tree {grading!r}",
            f"grading tree {grading!r} is in use",
            lock_deadline,
        )
        started_at = now()
        if meta_path.is_file():
            meta.update(read_json(meta_path))
            recorded = meta.get("extraction_version", EXTRACT_V1)
            recorded_mode = meta.get("extract_mode", "per-cell")
            if extraction_version not in (None, recorded) or extract_mode not in (
                None,
                recorded_mode,
            ):
                raise InsightError(
                    "extraction version or mode differs from this grading tree; regrade into a new tree"
                )
            extraction_version, extract_mode = recorded, recorded_mode
        else:
            if any(gdir.iterdir()):
                raise InsightError(
                    "grading tree has artifacts without a grading manifest"
                )
            extraction_version = extraction_version or (
                EXTRACT_V1 if topic else EXTRACT_V2
            )
            extract_mode = extract_mode or (
                "per-cell" if extraction_version == EXTRACT_V1 else "per-result"
            )
            meta.update(
                version=GRADE_VERSION,
                created_at=started_at,
                seed=seed
                if seed is not None
                else random.SystemRandom().getrandbits(32),
            )
        _check_method(extraction_version, extract_mode)
        meta.update(extraction_version=extraction_version, extract_mode=extract_mode)
        if seed is not None and seed != meta["seed"]:
            raise InsightError(
                f"run was graded with seed {meta['seed']}; regrade in a new tree"
            )
        if meta.get("answer_render_version", "render-v1") != answers.VERSION:
            for cached in gdir.glob("extract/*/*.json"):
                cell = run_dir / "cells" / cached.parent.name / cached.name
                if not cell.is_file() or _has_answer_material(read_json(cell)):
                    raise InsightError(
                        "answer rendering version changed; regrade in a new tree"
                    )
        meta["answer_render_version"] = answers.VERSION
        # A tree says which reader produced its PDF text; a later resume with
        # another reader keeps the earlier one on record.
        if meta.get("pdf_reader") not in (None, pdf_reader):
            meta["pdf_readers_earlier"] = [
                *meta.get("pdf_readers_earlier", []),
                meta["pdf_reader"],
            ]
        meta["pdf_reader"] = pdf_reader
        if tree_exists:
            needed = _remaining_roles(
                run_dir,
                gdir,
                grading,
                cells,
                current_cells if manifest.get("version") == RUN_VERSION else None,
                pdf_reader,
                iset,
                value_arms,
            )
        previous_requests = meta.get("requests")
        if previous_requests is None and any(gdir.glob("extract/*/*.json")):
            previous_requests = {kind: meta.get(kind) for kind in legacy_roles}
        previous_classes = meta.get("worker_class_roles", {})
        if grade_kernel is not None:
            for role, config in grade_kernel.roles.items():
                previous = previous_classes.get(role) or (previous_requests or {}).get(
                    role
                )
                if previous and previous.get("model") != config.model:
                    raise InsightError(
                        f"The {role} model pin differs from the saved grading method"
                    )
        elif previous_classes.keys() - worker_classes.keys() or (
            worker_classes
            and previous_requests
            and previous_requests.keys() & worker_classes.keys()
        ):
            raise InsightError(
                "grading model/auth identity changed; regrade in a new tree"
            )
        if not described:
            initial_models, requests, initial_descriptors = describe_transports(
                previous_requests
            )
        def record_skipped_roles():
            skipped = sorted(factories.keys() - needed)
            if skipped and not topic and grade_kernel is None:
                meta.setdefault("skipped_model_roles", []).append(
                    {"time": started_at, "roles": skipped}
                )
                if meta_path.is_file():
                    persist()

        if grade_kernel is not None:
            meta.setdefault("requests", requests)
        elif router is not None:
            if bound_fresh and previous_requests is None:
                meta["requests"] = requests
            else:
                try:
                    requests = router.bind(requests, previous_requests, roles=needed)
                except GradeUsageLimit:
                    record_skipped_roles()
                    raise
            record_skipped_roles()
        else:
            comparable = adopt_legacy_codex_providers(previous_requests, requests)
            check_requests(
                comparable,
                requests,
                account_switch_reason is not None,
                allow_codex_provider_change=True,
            )
            switched = comparable is not None and comparable != requests
            if switched and max_account_switches == 0:
                raise GradeUsageLimit(
                    None,
                    reason="Account switch limit reached",
                    recovery="Raise --max-account-switches or resume with the original provider.",
                )
            record_skipped_roles()
            if (
                grade_kernel is None
                and auth_failure_threshold is not None
                and not probed
            ):
                _preflight_models(
                    initial_models,
                    {role: requests[role] for role in requests if role in needed},
                )
            if switched:
                record_switch(
                    meta,
                    previous_requests,
                    requests,
                    "operator",
                    None,
                    consumer,
                    decision=account_switch_reason,
                )
                persist()
                legacy_switches += 1
                if workers_router is not None:
                    workers_router.switches += 1
            meta["requests"] = requests
        for kind, descriptor in initial_descriptors.items():
            meta.setdefault(kind, descriptor)
        legacy_unmetered = "grading_cost" not in meta and any(gdir.glob("extract/*/*.json"))
        meter = _grade_meter(meta)
        if legacy_unmetered:
            meter["legacy_unmetered"] = True
        if meter.get("in_progress"):
            meter["interrupted"] = True
        meter["in_progress"] = True
        prices = load_price_table()
        warnings: list[str] = []
        if before_grading is not None:
            before_grading()
        units = (
            GradeUnits(grade_kernel, run_dir, gdir, meter, max_model_calls, progress)
            if grade_kernel is not None
            else None
        )
        save(meta_path, meta)
    except BaseException:
        os.close(fd)
        raise

    prepared = needed.copy()

    def prepare_legacy(kind):
        nonlocal legacy_switches
        with lock:
            if kind in prepared or auth_failure_threshold is None:
                prepared.add(kind)
                return
            if stopped.is_set():
                raise _GradePaused
            initial = initial_models[kind]
            if requests[kind].get("pool"):
                if router.provider is None:
                    requests.update(
                        router.bind(requests, meta["requests"], roles={kind})
                    )
                _preflight_models({kind: initial}, {kind: requests[kind]}, router)
            else:
                identity = _request_identity(initial, role=kind)
                current = {kind: identity}
                comparable = adopt_legacy_codex_providers(
                    {kind: requests[kind]}, current
                )
                check_requests(
                    comparable,
                    current,
                    router is None and account_switch_reason is not None,
                    allow_codex_provider_change=True,
                )
                switched = comparable != current
                switches = workers_router.switches if workers_router else legacy_switches
                if switched and switches >= max_account_switches:
                    record_switch(
                        meta, dict(requests), None, "pool_exhausted", None, consumer
                    )
                    persist()
                    raise GradeUsageLimit(None, reason="Account switch limit reached")
                _preflight_models({kind: initial}, current, router)
                previous = dict(requests)
                requests[kind] = identity
                if switched:
                    record_switch(
                        meta,
                        previous,
                        dict(requests),
                        "operator",
                        None,
                        consumer,
                        decision=account_switch_reason,
                    )
                    legacy_switches += 1
                    if workers_router is not None:
                        workers_router.switches += 1
                    persist()
            prepared.add(kind)

    def model(
        kind: str,
        record_reply: Callable[[Mapping[str, Any], Any], None] | None = None,
    ) -> Model:
        def instance_for_thread(provider, generation, worker_binding) -> Model:
            # Cluster rounds judge on their own threads, each with its own model.
            binding = getattr(local, kind, None)
            key = worker_binding if worker_binding is not None else generation
            if binding is None or binding[0] != key:
                instance = (
                    workers_router.transport(kind, worker_binding, worker_transport)
                    if worker_binding is not None
                    else factories[kind]()
                )
                if worker_binding is None and generation is not None:
                    instance.claude_broker_provider = provider
                elif (
                    worker_binding is None
                    and isinstance(instance, HarnessJudgeTransport)
                    and (not topic or requests[kind]["broker_provider"] is not None)
                    and requests[kind]["harness"] == CODEX_SPEC.id
                    and requests[kind]["auth_source"] == "broker"
                ):
                    instance.expected_codex_provider = requests[kind]["broker_provider"]
                binding = (key, instance)
                setattr(local, kind, binding)
            return binding[1]

        def count_attempt():
            if before_model_call is not None:
                if stopped.is_set():
                    raise _GradePaused
                before_model_call()
            with lock:
                if stopped.is_set():
                    raise _GradePaused
                if (
                    max_model_calls is not None
                    and stats["model_calls"] >= max_model_calls
                ):
                    raise _GradeCallLimit(
                        f"grading reached --max-model-calls ({max_model_calls})"
                    )
                stats["model_calls"] += 1

        def count_retry(generation, worker_binding):
            nonlocal auth_failures
            with lock:
                if worker_binding is not None:
                    workers_router.clear_auth_failures(kind, worker_binding)
                elif generation is not None:
                    router.clear_auth_failures(generation)
                elif not stopped.is_set():
                    auth_failures = 0
            count_attempt()

        def dispatch(payload, provider=None, generation=None, worker_binding=None):
            nonlocal auth_failures, provider_stop, usage_stop
            if stopped.is_set():
                raise _GradePaused
            instance = instance_for_thread(provider, generation, worker_binding)
            count_attempt()
            refused = False
            auth_failed = False
            try:
                if isinstance(instance, HarnessJudgeTransport):
                    if record_reply is not None:
                        return instance(
                            payload,
                            before_retry=partial(
                                count_retry, generation, worker_binding
                            ),
                            preserve_payload_order=True,
                            record_reply=lambda reply: record_reply(payload, reply),
                        )
                    return instance(
                        payload,
                        before_retry=partial(count_retry, generation, worker_binding),
                    )
                reply = instance(payload)
                if record_reply is not None:
                    record_reply(payload, reply)
                return reply
            except HarnessUsageLimit as exc:
                refused = True
                with lock:
                    stats["model_calls"] -= 1
                    if generation is None and worker_binding is None:
                        if usage_stop is None or (
                            not usage_stop.reset_at and exc.reset_at
                        ):
                            usage_stop = GradeUsageLimit.from_refusal(exc, kind)
                        stopped.set()
                raise
            except CodexProviderChanged as exc:
                refused = True
                with lock:
                    stats["model_calls"] -= 1
                    provider_stop = exc
                    stopped.set()
                raise _GradePaused from exc
            except JudgeTransportError as exc:
                auth_failed = _auth_failure(exc)
                if auth_failed and worker_binding is not None:
                    with lock:
                        stats["model_calls"] -= 1
                raise
            finally:
                with lock:
                    if (
                        generation is None
                        and worker_binding is None
                        and auth_failure_threshold is not None
                        and not stopped.is_set()
                    ):
                        auth_failures = auth_failures + 1 if auth_failed else 0
                        if auth_failures >= auth_failure_threshold:
                            stopped.set()
                    descriptor = _describe(instance)
                    reported = set(meta.get(kind, {}).get("reported_models", ())) | set(
                        descriptor.get("reported_models", ())
                    )
                    if reported:
                        descriptor["reported_models"] = sorted(reported)
                    if worker_binding is not None:
                        if workers_router.bindings[kind] is worker_binding:
                            meta[kind] = {
                                **descriptor,
                                "worker_class": worker_binding["worker_class"],
                            }
                        elif reported:
                            meta.setdefault(kind, {})["reported_models"] = sorted(
                                reported
                            )
                    elif generation is None or generation == router.generation:
                        if generation is not None:
                            descriptor.update(
                                broker_provider=provider, pool=claude_token_pool
                            )
                        meta[kind] = descriptor
                    elif reported:
                        meta[kind]["reported_models"] = sorted(reported)
                    if not refused or getattr(instance, "attempts", 0):
                        _meter_call(meter["by_role"][kind], instance, prices)
                    if router is not None or meta.get("request_identity_history"):
                        _meter_provider_calls(
                            meter,
                            instance,
                            provider or requests.get(kind, {}).get("broker_provider"),
                            launched=not (refused or auth_failed),
                        )

        def call(payload):
            nonlocal pool_stop
            if stopped.is_set():
                raise _GradePaused
            try:
                if kind in worker_classes:
                    return workers_router.call(
                        kind, lambda binding: dispatch(payload, worker_binding=binding)
                    )
                prepare_legacy(kind)
                if router is None or not requests[kind].get("pool"):
                    return dispatch(payload)
                return router.call(kind, partial(dispatch, payload))
            except (GradeUsageLimit, WorkerClassStop) as exc:
                stop = (
                    exc
                    if isinstance(exc, GradeUsageLimit)
                    else GradeUsageLimit(exc.reset_at, reason=exc.reason)
                )
                with lock:
                    pool_stop = stop
                    stopped.set()
                raise ClaudeUsageLimit(stop.reset_at) from None
            except InsightError as exc:
                if kind not in prepared:
                    with lock:
                        pool_stop = exc
                        stopped.set()
                    raise _GradePaused from exc
                raise

        return call

    @contextmanager
    def resumable_model(kind, out, input_digest, record_reply=None):
        # Clustering already saves verdicts by batch. These jobs commit their
        # verdicts together, so retain successful replies if Codex stops mid-job.
        if kind not in worker_classes and requests[kind]["harness"] != CODEX_SPEC.id:
            yield model(kind, record_reply)
            return
        checkpoint = (
            gdir / RAW_REPLIES / "pending" / f"{_sha(out.relative_to(gdir).parts)}.json"
        )
        saved = read_json(checkpoint) if checkpoint.is_file() else {}
        replies = saved["replies"] if saved.get("input_digest") == input_digest else {}
        next_reply = Counter()
        raw = []

        def capture_reply(payload, reply):
            raw.append(reply)
            record_reply(payload, reply)

        transport = model(kind, capture_reply if record_reply is not None else None)

        def call(payload):
            key = _sha(payload)
            prior = replies.setdefault(key, [])
            index = next_reply[key]
            if index < len(prior):
                saved_reply = prior[index]
                for reply in saved_reply["raw"]:
                    record_reply(payload, reply)
                result = copy.deepcopy(saved_reply["reply"])
            else:
                raw.clear()
                result = transport(payload)
                prior.append({"reply": copy.deepcopy(result), "raw": raw.copy()})
            next_reply[key] += 1
            return result

        try:
            yield call
        except (_GradePaused, InsightError, JudgeTransportError):
            replies = {key: values for key, values in replies.items() if values}
            if stopped.is_set() and replies:
                write_json(
                    checkpoint,
                    {"input_digest": input_digest, "replies": replies},
                    private=True,
                    durable=True,
                )
            raise
        else:
            checkpoint.unlink(missing_ok=True)

    def seed_for(*parts: str) -> str:
        return f"{meta['seed']}:" + ":".join(parts)

    def rng(*parts: str) -> random.Random:
        return random.Random(seed_for(*parts))

    def parallel(
        fn: Callable[[Any], None],
        jobs: Sequence[Any],
        questions_for_job: Callable[[Any], Iterable[str]],
        *,
        worker_limit: int = workers,
    ) -> None:
        capped = []

        def record_failure(job, exc):
            label = job if isinstance(job, str) else f"{job.parent.name}/{job.stem}"
            questions = frozenset(questions_for_job(job))
            errors.append(f"{label}: {exc}")
            failed_questions.update(questions)
            failures.append((errors[-1], questions, _transient_failure(exc)))

        def safe(job: Any) -> None:
            if stopped.is_set():
                return
            try:
                fn(job)
            except (HarnessUsageLimit, _GradePaused):
                return
            except _GradeCallLimit as exc:
                # Another call can still give its slot back if Claude refuses it.
                with lock:
                    capped.append((job, exc))
            except (InsightError, BlindingError, JudgeTransportError) as exc:
                with lock:
                    record_failure(job, exc)

        width = max(1, worker_limit)
        with ThreadPoolExecutor(max_workers=width) as pool:
            _run_workers(pool, width, safe, jobs, stopped)
        if provider_stop is not None:
            raise provider_stop
        if auth_failure_threshold is not None and auth_failures >= auth_failure_threshold:
            raise GradeAuthAbort(auth_failures)
        if pool_stop is not None:
            raise pool_stop
        if usage_stop is not None:
            raise usage_stop
        for job, exc in capped:
            record_failure(job, exc)

    def run_stage(stage, fn, jobs, questions_for_job, *, worker_limit=workers):
        if units is None:
            parallel(fn, jobs, questions_for_job, worker_limit=worker_limit)
            return
        planned = {}

        def plan(job):
            task = fn(job)
            if task is not None:
                key = job if isinstance(job, str) else f"{job.parent.name}/{job.name}"
                planned[job] = (key, task)

        parallel(plan, jobs, questions_for_job, worker_limit=worker_limit)
        tasks = {planned[job][0]: planned[job][1] for job in jobs if job in planned}
        by_key = {key: job for job, (key, _) in planned.items()}
        for key, error in units.run(stage, tasks):
            questions = frozenset(questions_for_job(by_key[key]))
            errors.append(f"{key}: {error}")
            failed_questions.update(questions)
            failures.append((errors[-1], questions, False))
        stats["model_calls"] = units.calls

    def page_path(url: str) -> Path:
        return gdir / "pages" / f"{_page_key(url)}.json"

    pending_extract_sources = dict.fromkeys(cells) if units is not None else {}

    try:
        if router is not None:
            _preflight_models(
                initial_models,
                {
                    role: request
                    for role, request in requests.items()
                    if role in needed
                    and (tree_exists or request["harness"] != CODEX_SPEC.id)
                },
                router,
            )
        if workers_router is not None:
            for role in factories:
                if role in needed and role in worker_classes:
                    try:
                        workers_router.bind(role)
                    except WorkerClassStop as exc:
                        raise GradeUsageLimit(exc.reset_at, reason=exc.reason) from None
        for sweeping in (False, True):
            if sweeping:
                # One more attempt for what ended on a transient outcome: drop those
                # failures, and redo only the artifacts they left missing or stale.
                with lock:
                    kept = [f for f in failures if not f[2]]
                    failures[:] = kept
                    errors[:] = [message for message, _, _ in kept]
                    failed_questions.clear()
                    failed_questions.update(q for _, qs, _ in kept for q in qs)

            # 1. extract
            def extract(path: Path) -> GradeTask | None:
                record = read_cell(path)
                out = (
                    gdir
                    / "extract"
                    / record["question_id"]
                    / f"{record['arm_id']}.json"
                )
                digest, rendered, render_sha = _extract_input(record)
                if out.is_file():
                    if _current_extract(read_json(out), record, digest, render_sha):
                        pending_extract_sources.pop(path, None)
                        return
                    out.unlink()
                question = iset.question(record["question_id"])["text"]
                artifact = {
                    "question_id": record["question_id"],
                    "arm_id": record["arm_id"],
                    "cell_sha": digest,
                }
                recorder = None
                attempts = []
                raw_path = out.parent / RAW_REPLIES / out.name
                if extraction_version == EXTRACT_V2:
                    profile = manifest["profiles"][record["arm_id"]].get("profile", {})
                    if not record.get("kind") and profile.get("operation"):
                        kind = profile.get("kind") or (
                            "results" if profile["operation"] == "search" else "answer"
                        )
                        record["kind"] = kind
                    def recorder(payload, reply):
                        attempts.append(
                            {
                                "sources": [s["n"] for s in payload["sources"]],
                                "reply": reply,
                            }
                        )

                if rendered is not None:
                    artifact["render_sha"] = render_sha
                    artifact["render"] = rendered.render
                    record["_rendered_answer"] = rendered
                if units is not None:

                    def merge(result):
                        if recorder is not None and result["attempts"]:
                            write_json(
                                raw_path,
                                {"cell_sha": digest, "attempts": result["attempts"]},
                                private=True,
                            )
                        save(out, {**artifact, "claims": result["claims"]})
                        del pending_extract_sources[path]

                    # The runner needs only the material used by extract_cell.
                    material = {
                        key: record[key] for key in ("kind", "notices") if key in record
                    }
                    material["items"] = [
                        {
                            key: item[key]
                            for key in (
                                "url",
                                "title",
                                "published",
                                "text",
                                "page_text",
                            )
                            if key in item
                        }
                        for item in record.get("items") or ()
                    ]
                    material["response"] = bool(record.get("response"))
                    unit_rendered = rendered
                    if (
                        unit_rendered is None
                        and material["response"]
                        and (
                            not record.get("items")
                            or (
                                extraction_version == EXTRACT_V2
                                and record.get("kind") == "answer"
                            )
                        )
                    ):
                        unit_rendered = _rendered(record)
                    pending_extract_sources[path] = {
                        source["url"]
                        for source in [
                            *material["items"],
                            *(
                                unit_rendered.sources
                                if unit_rendered is not None
                                else ()
                            ),
                        ]
                        if source.get("url")
                    }
                    return GradeTask(
                        {
                            "input_digest": digest,
                            "question": question,
                            "record": material,
                            "rendered": [
                                unit_rendered.answer_text,
                                unit_rendered.sources,
                                unit_rendered.render,
                            ]
                            if unit_rendered is not None
                            else None,
                            "extraction_version": extraction_version,
                            "extract_mode": extract_mode,
                        },
                        merge,
                    )
                with resumable_model(
                    "extractor", out, digest, recorder
                ) as extract_model:
                    try:
                        artifact["claims"] = extract_cell(
                            extract_model,
                            question,
                            record,
                            extraction_version=extraction_version,
                            extract_mode=extract_mode,
                        )
                    except BaseException as exc:
                        if _auth_failure(exc) or isinstance(exc, _GradePaused):
                            attempts.clear()
                        raise
                    finally:
                        if attempts:
                            write_json(
                                raw_path,
                                {"cell_sha": digest, "attempts": attempts},
                                private=True,
                            )
                    save(out, artifact)

            run_stage(
                "extract",
                extract,
                [p for p in cells if p.parent.name not in failed_questions],
                lambda path: (path.parent.name,),
            )
            claims = load_claims(
                run_dir,
                grading=grading,
                current_cells=current_cells
                if manifest.get("version") == RUN_VERSION
                else None,
            )

            by_url: dict[str, set[str]] = {}
            questions_by_url: dict[str, set[str]] = {}
            late_cells: set[str] = set()

            def reusable_page(url: str) -> dict[str, Any] | None:
                return _reusable_page(page_path(url), url, pdf_reader)

            grounding_pages: dict[str, dict[str, Any] | None] = {}
            started_day = (
                grade_kernel.evidence_date
                if grade_kernel is not None and grade_kernel.evidence_date is not None
                else date.fromisoformat(started_at[:10])
            )
            for qid, qclaims in claims.items():
                if units is None and qid in failed_questions:
                    continue
                for c in qclaims:
                    if url := c.get("url"):
                        by_url.setdefault(url, set()).add(c["text"])
                        questions_by_url.setdefault(url, set()).add(qid)
                        if is_grounding_redirect(url):
                            cell_day = str(cell_dates.get((qid, c["arm_id"])) or "")[:10]
                            if url not in grounding_pages:
                                grounding_pages[url] = reusable_page(url)
                            if grounding_pages[url] is not None:
                                continue
                            if (
                                cell_day
                                and (started_day - date.fromisoformat(cell_day)).days > 7
                            ):
                                late_cells.add(f"{qid}/{c['arm_id']}")
            if late_cells and not sweeping:
                warning = (
                    "Google grounding redirects may have expired. Grading started more than seven days "
                    f"after these cells ran: {', '.join(sorted(late_cells))}."
                )
                warnings.append(warning)
                if progress:
                    progress(warning)

            def archive_evidence(path: Path, record: Mapping[str, Any]) -> None:
                # A content-addressed copy survives retries and later reader changes.
                archived = gdir / "verification-history" / path.parent.name / path.stem
                save(archived / f"{_sha(record)}.json", record, durable=True)

            def ensure_page(url: str) -> dict[str, Any]:
                path = page_path(url)
                page = (
                    grounding_pages[url] if url in grounding_pages else reusable_page(url)
                )
                if page is not None:
                    return page
                if path.is_file():
                    previous = read_json(path)
                    if not _current_capture_method(previous, pdf_reader):
                        archive_evidence(path, previous)
                        verdict_path = gdir / "verify" / path.name
                        if verdict_path.is_file():
                            archive_evidence(verdict_path, read_json(verdict_path))
                # The sweep gives a page that already failed transiently one more attempt.
                page = capture_with_retries(
                    capture or _default_capture,
                    url,
                    **({"delays": ()} if not retry_capture or url in sweep_pages else {}),
                )
                if url in sweep_pages and path.is_file():
                    # Keep the history of the attempts that made this page a sweep case.
                    earlier = read_json(path)
                    reasons = [
                        *earlier.get("attempt_reasons", []),
                        *page.get("attempt_reasons", []),
                    ]
                    page["attempts"] += earlier.get("attempts", 1)
                    if reasons:
                        page["attempt_reasons"] = reasons
                page = {
                    **page,
                    "url": url,
                    "capture_date": page.get("capture_date") or now()[:10],
                    "version": VERIFY_VERSION,
                    "pdf_reader": page.get("pdf_reader"),
                }
                page = _clean_captured_page(page)
                save(path, page)
                return page

            # Resolve temporary links as soon as their citations are known, before
            # any equivalence or verification judge calls can delay the fetch.
            def capture_grounding(url: str) -> None:
                grounding_pages[url] = ensure_page(url)

            parallel(
                capture_grounding, sorted(grounding_pages), questions_by_url.__getitem__
            )

            # 2. cluster
            pending_clusters = {}
            for qid in sorted(claims.keys() - failed_questions):
                out = gdir / "clusters" / f"{qid}.json"
                digest = _cluster_digest(claims[qid])
                checkpoint = _cluster_checkpoint(out, digest)
                if not checkpoint:
                    out.unlink(missing_ok=True)
                    (gdir / "judge" / f"{qid}.json").unlink(missing_ok=True)
                if not checkpoint or checkpoint["truncated"]:
                    pending_clusters[qid] = (out, digest, checkpoint)

            # A judge batch may retry. Apply call limits in batch order, including retries.
            cluster_slots = (
                1 if max_model_calls is not None or before_model_call is not None else max(1, workers)
            )
            question_workers = min(cluster_slots, max(1, len(pending_clusters)))
            cluster_workers = cluster_slots // question_workers

            def cluster(qid: str) -> GradeTask | None:
                out, digest, checkpoint = pending_clusters[qid]
                latest = {}

                def record(stats):
                    groups = stats.pop("groups")
                    reps = stats.pop("representatives")
                    latest.pop("pending_probes", None)
                    latest.update(
                        digest=digest,
                        version=CLUSTER_VERSION,
                        **stats,
                        pairs_checked=stats["pairs_judged"],
                        clusters=[
                            {"id": f"{qid}-k{n + 1}", "members": g, "representative": r}
                            for n, (g, r) in enumerate(zip(groups, reps))
                        ],
                    )
                    save(out, latest)

                if units is not None:
                    return GradeTask(
                        {
                            "claims": claims[qid],
                            "seed": seed_for(qid, "pairs"),
                            "arm_ids": arm_ids,
                            "exact_duplicates": bool(topic),
                            "checkpoint": checkpoint,
                        },
                        record,
                    )
                cluster_claims(
                    model("judge"),
                    claims[qid],
                    rng=rng(qid, "pairs"),
                    arm_ids=arm_ids,
                    exact_duplicates=bool(topic),
                    checkpoint=checkpoint,
                    record_progress=record,
                    announce=(
                        (lambda line: progress(f"cluster {qid}: {line}"))
                        if progress
                        else None
                    ),
                    workers=cluster_workers,
                    stopped=stopped if auth_failure_threshold is not None else None,
                )

            run_stage(
                "cluster",
                cluster,
                pending_clusters,
                lambda qid: (qid,),
                worker_limit=question_workers,
            )
            meta["cluster_version"] = CLUSTER_VERSION

            # 3. verify, once per cited page
            def verify(url: str) -> GradeTask | None:
                key = _page_key(url)
                out = gdir / "verify" / f"{key}.json"
                texts = sorted(by_url[url])
                page = grounding_pages.get(url) or ensure_page(url)
                evidence = _digest_page(page)
                verdicts = {}
                if out.is_file():
                    record = read_json(out)
                    cached = _current_verdicts(record, evidence)
                    if cached is not None:
                        verdicts = cached
                    else:
                        if record.get("version") != VERIFY_VERSION:
                            archive_evidence(out, record)
                        # Verdicts for different evidence cannot be reported as current.
                        out.unlink()
                missing = sorted(set(texts) - verdicts.keys())
                if not missing and out.is_file():
                    return

                def merge(result):
                    verdicts.update(result)
                    digest = _sha([VERIFY_VERSION, sorted(verdicts), evidence])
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

                if page["status"] != "captured":
                    if units is not None:
                        units.forget_replay_task("verify", url)
                    merge(dict.fromkeys(missing))
                    return

                if units is not None:
                    return GradeTask(
                        {
                            "input_digest": _sha([VERIFY_VERSION, missing, evidence]),
                            "page": page["text"],
                            "texts": missing,
                            "seed": seed_for(key),
                            "arm_ids": arm_ids,
                            "captured": True,
                        },
                        merge,
                    )
                with resumable_model(
                    "judge", out, _sha([VERIFY_VERSION, missing, evidence])
                ) as verify_model:
                    merge(
                        verify_page(
                            verify_model,
                            page["text"],
                            missing,
                            rng=rng(key),
                            arm_ids=arm_ids,
                        )
                    )

            verify_questions = (
                {url: qids - failed_questions for url, qids in questions_by_url.items()}
                if units is not None
                else questions_by_url
            )
            # An unfinished extraction can still add texts to any of its source
            # pages. Wait to verify those pages in one unit so replay can use
            # the same claim set. Clustering does not change the extracted texts.
            deferred_pages = set()
            for sources in pending_extract_sources.values():
                if sources is None:
                    deferred_pages.update(verify_questions)
                    break
                deferred_pages.update(sources & verify_questions.keys())
            for url in sorted(deferred_pages):
                if qids := verify_questions.pop(url):
                    message = f"Verification deferred for {url} pending extraction"
                    errors.append(message)
                    failed_questions.update(qids)
            run_stage(
                "verify",
                verify,
                sorted(url for url, qids in verify_questions.items() if qids),
                verify_questions.__getitem__,
            )
            meta["verify_version"] = VERIFY_VERSION

            # 4. value the clusters that have at least one supported claim
            def value(qid: str) -> GradeTask | None:
                path = gdir / "clusters" / f"{qid}.json"
                if not path.is_file():
                    return
                cluster_doc = read_json(path)
                if (
                    cluster_doc.get("truncated")
                    or cluster_doc.get("version") != CLUSTER_VERSION
                    or cluster_doc.get("digest") != _cluster_digest(claims[qid])
                ):
                    return
                texts = judged_texts(cluster_doc, claims[qid], support, qid)
                out = gdir / "judge" / f"{qid}.json"
                digest = judge_digest(texts, iset)
                context_digest = _sha([iset.context, iset.baseline])
                if out.is_file():
                    previous = read_json(out)
                    if previous.get("digest") == digest:
                        if previous.get("context_digest") != context_digest:
                            save(out, {**previous, "context_digest": context_digest})
                        return

                def merge(values):
                    save(
                        out,
                        {
                            "digest": digest,
                            "values": values,
                            "text_digests": judged_text_digests(texts),
                            "context_digest": context_digest,
                        },
                    )

                if not texts:
                    if units is not None:
                        units.forget_replay_task("value", qid)
                    merge({})
                    return

                if units is not None:
                    return GradeTask(
                        {
                            "findings": texts,
                            "question": iset.question(qid)["text"],
                            "context": iset.context,
                            "baseline": iset.baseline,
                            "seed": seed_for(qid, "value"),
                            "arm_ids": arm_ids,
                        },
                        merge,
                    )
                with resumable_model(
                    "judge", out, _sha([digest, context_digest])
                ) as value_model:
                    merge(
                        value_findings(
                            value_model,
                            texts,
                            question=iset.question(qid)["text"],
                            context=iset.context,
                            baseline=iset.baseline,
                            rng=rng(qid, "value"),
                            arm_ids=arm_ids,
                        )
                    )

            if value_arms:
                support = supported_claims(run_dir, claims, grading=grading)
                run_stage(
                    "value",
                    value,
                    sorted(claims.keys() - failed_questions),
                    lambda qid: (qid,),
                )

            if sweeping or not sweep:
                break
            sweep_pages.update(
                url
                for url in by_url
                if page_path(url).is_file()
                and page_capture.is_transient(read_json(page_path(url)).get("reason"))
            )
            if not sweep_pages and not any(f[2] for f in failures):
                break
            if progress:
                progress(
                    f"sweep: {len(sweep_pages)} pages and "
                    f"{len(set().union(*(f[1] for f in failures if f[2])))} questions "
                    "ended on a transient outcome; trying each once more"
                )
    finally:
        try:
            meta["capture_warnings"] = list(
                dict.fromkeys([*meta.get("capture_warnings", []), *warnings])
            )
            meta["updated_at"] = now()
            meta["incomplete_questions"] = sorted(failed_questions)
            meter.pop("in_progress", None)
            if units is not None:
                meta["grading_cost"] = units.meter(prices)
            save(meta_path, meta)
        finally:
            os.close(fd)
    summary = {
        "run_dir": str(run_dir),
        "grading": grading,
        "seed": meta["seed"],
        "cells_graded": len(cells),
        "claims": sum(len(v) for v in claims.values()),
        "pages": len(by_url),
        "model_calls": stats["model_calls"],
        "errors": errors,
        "warnings": warnings,
        "capture": capture_summary(
            read_json(page_path(url)) for url in by_url if page_path(url).is_file()
        ),
    }
    if sweep_pages:
        summary["capture"]["swept_pages"] = len(sweep_pages)
    if topic:
        summary["incomplete_questions"] = sorted(failed_questions)
    if progress and units is None:
        progress(json.dumps(summary, indent=2))
    return summary


def regrade_run(
    run_dir: Path,
    *,
    extraction_version: str,
    out: str | None = None,
    resume: bool = False,
    capture: Callable[[str], str | dict[str, Any]] | None = None,
    **options: Any,
) -> dict[str, Any]:
    """Replay stored cells, reusing independently captured pages."""
    if extraction_version != EXTRACT_V2:
        raise InsightError("regrade requires extract-v2")
    grading = out if out is not None else f"grading-{extraction_version}"
    if grading in {
        "grading",
        "cells",
        "cell-history",
        "report",
        "manifest.json",
        "ledger.json",
        "query-writer",
    } or grading.startswith("report-"):
        raise InsightError("--out must name a separate grading directory")
    if resume and not grading_tree(run_dir, grading, for_write=True).is_dir():
        raise InsightError(f"grading tree {grading!r} does not exist")
    manifest = read_json(run_dir / "manifest.json")
    if manifest.get("topic"):
        raise InsightError("topic runs use sew topic grade")
    previous = grading_tree(run_dir, "grading")
    pdf_reader = require_pdf_reader()
    if options.get("seed") is None and (previous / "grading.json").is_file():
        options["seed"] = read_json(previous / "grading.json")["seed"]

    def capture_page(url: str) -> str | dict[str, Any]:
        path = (
            previous / "pages" / f"{hashlib.sha256(url.encode()).hexdigest()[:20]}.json"
        )
        if (page := _reusable_page(path, url, pdf_reader)) is not None:
            return page
        return (capture or _default_capture)(url)

    return grade_run(
        run_dir,
        extraction_version=extraction_version,
        grading=grading,
        fresh_tree=not resume,
        capture=capture_page,
        **options,
    )


def claim_urls(claims: Mapping[str, list[Mapping[str, Any]]]) -> set[str]:
    return {url for qclaims in claims.values() for claim in qclaims if (url := claim.get("url"))}


def supported_claims(
    run_dir: Path,
    claims: Mapping[str, list[Mapping[str, Any]]],
    *,
    grading: str = "grading",
    verify_version: str | None = None,
) -> dict[tuple[str, str], int | None]:
    """(question id, claim id) -> 1 supported, 0 unsupported, None unverifiable; uncited claims are absent."""
    verdicts: dict[tuple[str, str], int | None] = {}
    urls = claim_urls(claims)
    for path in (grading_tree(run_dir, grading) / "verify").glob("*.json"):
        doc = read_json(path)
        if doc.get("url") not in urls:
            continue
        if (
            verify_version is not None
            and doc.get("version", "insight-verify-v1") != verify_version
        ):
            raise InsightError(
                f"grading tree {grading!r} has verdicts that differ from its verification "
                "version; finish grading or regrade into a new tree"
            )
        for text, verdict in doc["verdicts"].items():
            verdicts[(doc["url"], text)] = verdict
    return {(qid, c["id"]): verdicts.get((c["url"], c["text"]))
            for qid, qclaims in claims.items() for c in qclaims if c.get("url")}


def _default_capture(url: str) -> dict[str, Any]:
    return capture_page(url)
