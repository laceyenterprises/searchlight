"""Score a graded insight run into a result bundle: summary.json, REPORT.md, dashboard.html.

Strict credit: an arm is credited with a cluster only when one of its own
claims in that cluster is supported by the page that claim cites. An insight is
a credited cluster the blind judge valued 1 or more; it is unique when exactly
one arm is credited. Everything here is offline arithmetic over run files.

Every metric and every claim in ``summary.json`` carries relative links to the
raw files it came from, written relative to ``<run>/report/``. The summary is
validated against ``config/insight/summary.schema.json`` before it is written,
and it is stable: re-reporting an unchanged run writes identical bytes.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
from collections import Counter
from math import comb
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..catalog import module_root
from ..retrieval_lane import pct, wilson
from ..worker_classes import model_change_caveats
from .accounts import account_method_lines, account_summary
from .catalog import InsightError, load_set
from .capture import page_capture_status
from .grade import (
    EXTRACT_V1,
    _answer_material,
    claim_urls,
    extract_matches_cell,
    grading_tree,
    judged_texts,
    load_claims,
    stale_valuation,
    supported_claims,
)
from .run import (
    LEGACY_RUN_VERSION,
    RUN_VERSION,
    count_archived_cells,
    now,
    read_cells,
    read_json,
    write_json,
)

SCHEMA_VERSION = 3
REPORT_VERSION = "insight-report-v5"
SCHEMA_PATH = Path("config/insight/summary.schema.json")
BOOTSTRAP = 2000
LOCAL_ONLY = "local-only:"
METRICS = (
    "insights",
    "weighted",
    "unique_insights",
    "unique_weighted",
    "share_of_pool",
    "unsupported_rate",
    "uncited_rate",
    "unverifiable_rate",
    "cost_usd",
    "cost_per_insight",
    "cost_per_unique_insight",
    "latency_p50_ms",
)

NO_SOURCE_NOTE = (
    "No extracted claim carried a source link, so none could be checked against a page."
)
LEGACY_NO_SOURCE_NOTE = (
    "No extracted claim carried a source link, so none could be checked against a page; "
    "this is not the same as finding nothing."
)
GOOGLE_COVERAGE = (
    "Google grounding cannot cite publishers who opt out via Google-Extended."
)


def arm_note(arm: Mapping[str, Any], *, legacy: bool = False) -> str:
    """Explain an entirely uncited extraction, including in older published summaries."""
    note = arm.get("note") or ""
    counts = arm.get("counts") or {}
    uncitable = counts.get("uncitable_cells")
    if uncitable and not legacy:
        label = "answer" if uncitable == 1 else "answers"
        citation_note = f"{uncitable} {label} carried no citations."
        if citation_note not in note:
            note = f"{note} {citation_note}".strip()
    if counts.get("claims", 0) > 0 and counts.get("uncited") == counts["claims"]:
        if NO_SOURCE_NOTE.removesuffix(".") not in note:
            message = LEGACY_NO_SOURCE_NOTE if legacy else NO_SOURCE_NOTE
            note = f"{note} {message}".strip()
    return note


# --------------------------------------------------------------------------
# Statistics
# --------------------------------------------------------------------------


def sign_test(wins: int, losses: int) -> float:
    """Exact two-sided sign test; ties are dropped."""
    n = wins + losses
    if n == 0:
        return 1.0
    tail = sum(comb(n, k) for k in range(min(wins, losses) + 1)) / 2**n
    return min(1.0, 2 * tail)


def holm(pvalues: Sequence[float]) -> list[float]:
    order = sorted(range(len(pvalues)), key=lambda i: pvalues[i])
    adjusted, running = [0.0] * len(pvalues), 0.0
    for rank, i in enumerate(order):
        running = max(running, min(1.0, (len(pvalues) - rank) * pvalues[i]))
        adjusted[i] = running
    return adjusted


def bootstrap_ci(
    values: Sequence[float], seed: int, n: int = BOOTSTRAP
) -> tuple[float, float]:
    """95% percentile interval of the total over a question resample."""
    if not values:
        return (0.0, 0.0)
    return percentile_ci(
        [sum(sample) for sample in question_resamples(values, seed, n)]
    )


def question_resamples(values, seed: int, n: int = BOOTSTRAP):
    """Resample whole questions with replacement, keeping the sample size fixed."""
    rng = random.Random(seed)
    for _ in range(n):
        yield [rng.choice(values) for _ in values]


def percentile_ci(values: Sequence[float]) -> tuple[float, float]:
    ordered = sorted(values)
    n = len(ordered)
    return ordered[int(0.025 * n)], ordered[max(0, int(0.975 * n) - 1)]


def _seed(*parts: Any) -> int:
    return int(hashlib.sha256(":".join(map(str, parts)).encode()).hexdigest()[:8], 16)


# --------------------------------------------------------------------------
# A tiny JSON Schema subset (type, enum, pattern, required, properties,
# additionalProperties, items, $ref, numeric and array bounds): enough to pin the summary
# contract without a new dependency.
# --------------------------------------------------------------------------

_TYPES = {"object": dict, "array": list, "string": str, "integer": int, "number": (int, float),
          "boolean": bool, "null": type(None)}


def validate(doc: Any, schema: Mapping[str, Any], root: Mapping[str, Any] | None = None,
             where: str = "$") -> list[str]:
    root = root or schema
    if "$ref" in schema:
        schema = root["$defs"][schema["$ref"].rsplit("/", 1)[-1]]
    errors: list[str] = []
    types = schema.get("type")
    if types:
        types = [types] if isinstance(types, str) else types
        ok = any(isinstance(doc, _TYPES[t]) and not (t in ("integer", "number") and isinstance(doc, bool))
                 for t in types)
        if not ok:
            return [f"{where}: expected {'/'.join(types)}"]
    if "enum" in schema and doc not in schema["enum"]:
        errors.append(f"{where}: {doc!r} not in {schema['enum']}")
    if isinstance(doc, str) and "pattern" in schema and not re.search(schema["pattern"], doc):
        errors.append(f"{where}: {doc!r} does not match {schema['pattern']}")
    if isinstance(doc, (int, float)) and not isinstance(doc, bool):
        if doc < schema.get("minimum", doc):
            errors.append(f"{where}: below minimum")
        if doc > schema.get("maximum", doc):
            errors.append(f"{where}: above maximum")
    if isinstance(doc, dict):
        props = schema.get("properties", {})
        errors += [f"{where}: missing {k}" for k in schema.get("required", []) if k not in doc]
        extra = schema.get("additionalProperties", True)
        for key, value in doc.items():
            if key in props:
                errors += validate(value, props[key], root, f"{where}.{key}")
            elif extra is False:
                errors.append(f"{where}: unexpected {key}")
            elif isinstance(extra, Mapping):
                errors += validate(value, extra, root, f"{where}.{key}")
    if isinstance(doc, list):
        if len(doc) < schema.get("minItems", len(doc)):
            errors.append(f"{where}: too few items")
        if len(doc) > schema.get("maxItems", len(doc)):
            errors.append(f"{where}: too many items")
        if "items" in schema:
            for i, item in enumerate(doc):
                errors += validate(item, schema["items"], root, f"{where}[{i}]")
    return errors


def load_schema() -> dict[str, Any]:
    return json.loads((module_root() / SCHEMA_PATH).read_text(encoding="utf-8"))


# --------------------------------------------------------------------------
# Scoring
# --------------------------------------------------------------------------


def _verify_key(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:20]  # the key grade.py files pages under


def _source_indices(
    cell: Mapping[str, Any], render: Mapping[str, Any] | None = None
) -> dict[str, int]:
    """Source numbers for a cell. ``cell`` stays the stored ``Cell``: it knows where
    its response sidecar is, which a copy of it would not."""
    render = (render if render is not None else cell.get("render")) or {}
    source_rows = render.get("sources")
    if source_rows is not None:
        return {
            s["url"]: s.get("n", n)
            for n, s in enumerate(source_rows, 1)
            if s.get("url")
        }
    if cell.get("items"):
        urls = [item["url"] for item in cell["items"]]
    elif cell.get("response") and cell.get("kind") != "results":
        _, urls = _answer_material(cell)
    else:
        urls = []
    return {url: n for n, url in enumerate(urls, 1)}


def _uncitable(cell: Mapping[str, Any], kind: str) -> bool:
    if kind != "answer":
        return False
    render = cell.get("render") or {}
    if "uncitable" in render:
        return render["uncitable"] is True
    count = render.get("citations_count", cell.get("citations_count"))
    return type(count) is int and count == 0


def _grading_spend(grading: Mapping[str, Any]) -> dict[str, Any] | None:
    meter = grading.get("grading_cost")
    if meter is None:
        return None
    by_role = meter["by_role"]
    known_usd = sum(role["known_usd"] for role in by_role.values())
    complete = not (
        meter["legacy_unmetered"]
        or meter.get("in_progress")
        or meter.get("interrupted")
        or any(role["unpriced_calls"] for role in by_role.values())
    )
    return {
        **meter,
        "known_usd": known_usd,
        "total_usd": known_usd if complete else None,
    }


def _report_dir(run_dir: Path, grading: str) -> Path:
    return run_dir / ("report" if grading == "grading" else f"report-{grading}")


def score(
    run_dir: Path,
    *,
    set_root: Path | None = None,
    grading: str = "grading",
    history: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    manifest = read_json(run_dir / "manifest.json")
    gdir = grading_tree(run_dir, grading)
    if not (gdir / "grading.json").is_file():
        raise InsightError(f"grading tree {grading!r} has no grading manifest")
    method = read_json(gdir / "grading.json")
    version = manifest.get("version", LEGACY_RUN_VERSION)
    audited = version == RUN_VERSION and not manifest.get("topic")
    baseline = manifest.get("baseline", {})
    arms = sorted(manifest["profiles"])
    qids = list(manifest["questions"])
    try:
        iset = load_set(manifest["set_id"], set_root)
        set_doc = iset.raw if iset.sha256 == manifest["set_sha256"] else {}
    except InsightError:
        set_doc = {}
    texts = {q["id"]: q for q in set_doc.get("questions", [])}

    def link(*parts: str) -> str | None:
        return "../" + "/".join(parts) if (run_dir.joinpath(*parts)).is_file() else None

    def links(*items: str | None) -> list[str]:
        return sorted({i for i in items if i})

    cells = {
        (doc["question_id"], doc["arm_id"]): doc
        for _, doc in read_cells(run_dir, manifest)
    }
    claims = load_claims(
        run_dir, grading=grading, current_cells=cells if audited else None
    )
    verify_version = method.get("verify_version", "insight-verify-v1")
    support = supported_claims(
        run_dir, claims, grading=grading, verify_version=verify_version
    )
    by_id = {(qid, c["id"]): c for qid, qc in claims.items() for c in qc}
    renders, graded_cells = {}, set()
    for path in (gdir / "extract").glob("*/*.json"):
        extract = read_json(path)
        key = path.parent.name, path.stem
        if audited and not extract_matches_cell(extract, cells.get(key, {})):
            continue
        graded_cells.add(key)
        if stats := extract.get("render"):
            renders[key] = stats
    source_indices = {
        key: _source_indices(cell, renders.get(key, cell.get("render")))
        for key, cell in cells.items()
        if key[0] in claims
    }
    urls = claim_urls(claims)
    captures = {}
    for path in (gdir / "verify").glob("*.json"):
        doc = read_json(path)
        if doc.get("url") in urls:
            captures[doc["url"]] = (doc.get("capture"), doc.get("resolved_url"))
    for url in sorted(urls - captures.keys()):
        path = gdir / "pages" / f"{_verify_key(url)}.json"
        if path.is_file():
            page = read_json(path)
            captures[url] = (page_capture_status(page), page.get("resolved_url"))

    def verdict(c: Mapping[str, Any]) -> str:
        if not c.get("url"):
            return "uncited"
        status, _ = captures.get(c["url"], (None, None))
        if status and status != "captured":
            return "unverifiable"
        return {1: "supported", 0: "unsupported", None: "unjudged"}[
            support.get((c["question_id"], c["id"]))
        ]

    def claim_view(c: Mapping[str, Any], qid: str) -> dict[str, Any]:
        key = _verify_key(c["url"]) if c.get("url") else None
        capture_status, resolved_url = captures.get(c.get("url"), (None, None))
        source_index = c.get("source_index", c.get("source"))
        if type(source_index) is not int:
            source_index = source_indices.get((qid, c["arm_id"]), {}).get(c.get("url"))
        return {
            "id": c["id"],
            "arm": c["arm_id"],
            "text": c["text"],
            "url": c.get("url"),
            "verdict": verdict(c),
            "source_index": source_index,
            "capture_status": capture_status,
            **(
                {"resolved_url": resolved_url}
                if resolved_url and resolved_url != c.get("url")
                else {}
            ),
            **{k: c[k] for k in ("quote", "quote_found") if k in c},
            "links": {
                "cell": link("cells", qid, f"{c['arm_id']}.json"),
                "extract": link(grading, "extract", qid, f"{c['arm_id']}.json"),
                "verify": link(grading, "verify", f"{key}.json") if key else None,
                "page": link(grading, "pages", f"{key}.json") if key else None,
            },
        }

    # Clusters per question, un-blinded: which arms found and which earned each one.
    questions, insights = [], {}
    grading_incomplete = set(method.get("incomplete_questions", ()))
    for qid in qids:
        cpath, jpath = gdir / "clusters" / f"{qid}.json", gdir / "judge" / f"{qid}.json"
        judge_doc = read_json(jpath) if jpath.is_file() else {}
        values = judge_doc.get("values", {})
        cluster_doc = (
            read_json(cpath) if qid not in grading_incomplete and cpath.is_file() else {}
        )
        if (
            audited
            and set_doc
            and cluster_doc
            and judge_doc
            and not cluster_doc.get("truncated")
            and stale_valuation(
                judge_doc,
                judged_texts(cluster_doc, claims.get(qid, []), support, qid),
                iset,
            )
        ):
            # A claim this valuation scored was rejected, so its score and reason are
            # void. Report the question as ungraded until the value step reruns.
            values, cluster_doc = {}, {}
            grading_incomplete.add(qid)
        views = []
        for cl in cluster_doc.get("clusters", []):
            members = [by_id[(qid, m)] for m in cl["members"] if (qid, m) in by_id]
            credited = sorted(
                {m["arm_id"] for m in members if verdict(m) == "supported"}
            )
            judged = (
                values.get(cl["id"], {})
                if credited and not cluster_doc.get("truncated")
                else {}
            )
            view = {"id": cl["id"], "value": judged.get("score"), "reason": judged.get("reason"),
                    "credited": credited, "found_by": sorted({m["arm_id"] for m in members}),
                    "unique": len(credited) == 1 and bool(judged.get("score")),
                    "claims": [claim_view(m, qid) for m in members]}
            views.append(view)
            if view["value"]:
                insights[cl["id"]] = {**view, "question_id": qid}
        views.sort(key=lambda v: (-(v["value"] or -1), v["id"]))
        questions.append(
            {
                "id": qid,
                "text": texts.get(qid, {}).get("text", ""),
                "freshness_days": texts.get(qid, {}).get("freshness_days"),
                "clusters": views,
                "dedup": {
                    k: cluster_doc[k]
                    for k in ("pairs_considered", "pairs_judged", "truncated")
                    if k in cluster_doc
                },
                "links": {
                    "clusters": link(grading, "clusters", f"{qid}.json"),
                    "judge": link(grading, "judge", f"{qid}.json"),
                    "query_writer": link("query-writer", f"{qid}.json"),
                },
            }
        )
    pooled = sum(c["value"] for c in insights.values())
    owned = {a: {cid for cid, c in insights.items() if a in c["credited"]} for a in arms}
    per_q = {a: {q: {"insights": 0, "weighted": 0, "unique_insights": 0, "unique_weighted": 0}
                 for q in qids} for a in arms}
    for c in insights.values():
        for a in c["credited"]:
            row = per_q[a][c["question_id"]]
            row["insights"] += 1
            row["weighted"] += c["value"]
            if c["unique"]:
                row["unique_insights"] += 1
                row["unique_weighted"] += c["value"]

    ledger_path = run_dir / "ledger.json"
    ledger = read_json(ledger_path) if ledger_path.is_file() else {"spent": {}}
    sponsor = set_doc.get("sponsor")
    arm_rows, metrics = [], {}
    # A set may run some arms on a subset of questions; score each arm on the questions it ran.
    ran = {a: [q for q in qids if (q, a) in cells] for a in arms}
    scored = {a: [q for q in ran[a] if q not in grading_incomplete] for a in arms}
    omissions = {}
    if audited:
        assignments = manifest.get("assignments", {})
        assigned = {a: set(assignments.get(a, ran[a])) for a in arms}
        same_day = any("questions" in entry for entry in baseline.values())

        def omitted(q, a):
            cell = cells.get((q, a))
            if cell is None:
                return "no_receipt" if q in assigned[a] else "not_assigned"
            if same_day and cell.get("date") not in (None, manifest["run_date"]):
                return "off_day"
            if cell.get("status") != "ok":
                return cell.get("status", "unknown")
            if (
                q in grading_incomplete
                or (q, a) not in graded_cells
            ):
                return "grading_incomplete"
            return None

        omissions = {a: {q: omitted(q, a) for q in qids} for a in arms}
        scored = {a: [q for q in qids if omissions[a][q] is None] for a in arms}
    elif version != LEGACY_RUN_VERSION:
        scored = {
            a: [q for q in scored[a] if cells[q, a].get("status") not in {"empty", "refused"}]
            for a in arms
        }
    reconciled = ledger.get("reconciled", {})
    for arm in arms:
        entry = manifest["profiles"][arm]
        profile, imported = entry.get("profile", {}), bool(entry.get("imported"))
        kind = profile.get("kind") or (
            "results" if arm.split(".")[1] == "search" else "answer"
        )
        arm_cells = [(q, cells[(q, arm)]) for q in qids if (q, arm) in cells]
        reconciled_without_cells = [
            receipt
            for q in qids
            if (q, arm) not in cells
            and "unit_id" in (receipt := reconciled.get(f"{q}/{arm}", {}))
        ]
        ok = [c for _, c in arm_cells if c.get("status") == "ok"]
        own = [c for qc in claims.values() for c in qc if c["arm_id"] == arm]
        verdicts = [verdict(c) for c in own]
        counts = {
            k: verdicts.count(k)
            for k in ("supported", "unsupported", "uncited", "unverifiable", "unjudged")
        }
        counts.update(
            claims=len(own),
            cells=len(arm_cells),
            cells_ok=len(ok),
            questions_run=len(ran[arm]),
            questions_with_insight=sum(1 for q in qids if per_q[arm][q]["weighted"]),
            uncitable_cells=sum(
                _uncitable(
                    {**c, "render": renders.get((q, arm), c.get("render"))},
                    c.get("kind") or kind,
                )
                for q, c in arm_cells
                if c.get("status") == "ok"
            ),
        )
        if audited:
            counts["questions_assigned"] = len(assigned[arm])
            counts["questions_attempted"] = sum(
                bool(c.get("attempted", c.get("status") == "ok")) for _, c in arm_cells
            ) + len(reconciled_without_cells)
        checked = counts["supported"] + counts["unsupported"]
        cost_known = not (imported and entry.get("cost_basis") == "unknown")
        cost = sum(
            float(
                reconciled.get(f"{q}/{arm}", {}).get(
                    "actual_usd", c.get("cost", {}).get("usd") or 0.0
                )
            )
            for q, c in arm_cells
        ) + sum(float(receipt["actual_usd"]) for receipt in reconciled_without_cells)
        latency = [
            float(c["latency_ms"]) for c in ok if c.get("latency_ms") is not None
        ]
        cell_links = links(
            *(link("cells", q, f"{arm}.json") for q, _ in arm_cells),
            link("ledger.json"),
        )
        extract_links = [link(grading, "extract", q, f"{arm}.json") for q in qids]
        insight_links = links(*extract_links, *(link(grading, n, f"{q}.json")
                                                for q in qids for n in ("clusters", "judge")))
        claim_links = links(*extract_links, *(link(grading, "verify", f"{_verify_key(c['url'])}.json")
                                              for c in own if c.get("url")))

        def boot(name: str) -> dict[str, Any]:
            vector = [per_q[arm][q][name] for q in scored[arm]]
            lo, hi = bootstrap_ci(vector, _seed(method["seed"], arm, name))
            return {"value": sum(vector), "n": len(vector), "ci95": [lo, hi], "links": insight_links}

        def plain(value: Any, n: int, source: list[str], ci: list[float] | None = None) -> dict[str, Any]:
            return {"value": value, "n": n, "ci95": ci, "links": source}

        def rate(name: str, n: int) -> dict[str, Any]:
            count = counts[name]
            return plain(
                round(count / n, 4) if n else None,
                n,
                claim_links,
                [round(x, 4) for x in wilson(count, n)] if n else None,
            )

        m = {name: boot(name) for name in ("insights", "weighted", "unique_insights", "unique_weighted")}
        n_scored = len(scored[arm])
        m.update(
            weighted_per_question=plain(
                round(m["weighted"]["value"] / n_scored, 2) if n_scored else None,
                n_scored,
                insight_links,
            ),
            share_of_pool=plain(
                round(m["weighted"]["value"] / pooled, 4) if pooled else None,
                len(insights),
                insight_links,
            ),
            uncited_rate=rate("uncited", len(own)),
            unsupported_rate=rate("unsupported", checked),
            unverifiable_rate=rate("unverifiable", len(own) - counts["uncited"]),
            cost_usd=plain(
                round(cost, 4) if cost_known else None,
                len(arm_cells) + len(reconciled_without_cells),
                cell_links,
            ),
            cost_per_insight=plain(
                round(cost / m["insights"]["value"], 4)
                if cost_known and m["insights"]["value"]
                else None,
                m["insights"]["value"],
                cell_links + insight_links,
            ),
            cost_per_unique_insight=plain(
                round(cost / m["unique_insights"]["value"], 4)
                if cost_known and m["unique_insights"]["value"]
                else None,
                m["unique_insights"]["value"],
                cell_links + insight_links,
            ),
            latency_p50_ms=plain(
                round(pct(latency, 0.5)) if latency else None, len(latency), cell_links
            ),
        )
        metrics[arm] = m
        docs = profile.get("docs") or entry.get("docs") or []
        note = entry.get("note")
        if profile.get("kind") == "answer" and profile.get("query_transform") == "harness-model-writes-queries":
            note = note or "harness arm"
        cost_reasons = Counter(
            cell["cost"]["reason"]
            for _, cell in arm_cells
            if cell.get("cost", {}).get("reason")
        )
        arm_rows.append(
            {
                "arm_id": arm,
                "vendor": profile.get("arm", arm.split(".")[0]),
                "operation": profile.get("operation", arm.split(".")[1]),
                "variant": profile.get("variant"),
                "kind": kind,
                "imported": imported,
                "label": entry.get("label"),
                "note": arm_note({"note": note, "counts": counts}) or None,
                "sponsor": bool(
                    sponsor and profile.get("arm") in sponsor.get("products", [])
                ),
                "profile_sha256": entry["sha256"],
                "docs": [d["url"] if isinstance(d, Mapping) else str(d) for d in docs],
                "unverified": list(entry.get("unverified") or []),
                "cost_basis": sorted(
                    {c.get("cost", {}).get("basis", "none") for _, c in arm_cells}
                ),
                **({"cost_reasons": dict(cost_reasons)} if cost_reasons else {}),
                "counts": counts,
                "links": {"manifest": link("manifest.json")},
            }
        )

    def cost_key(a: str) -> float:
        value = metrics[a]["cost_usd"]["value"]
        return float("inf") if value is None else value

    ranked = sorted(arms, key=lambda a: (-metrics[a]["weighted"]["value"], cost_key(a), a))
    greedy, covered, left = [], set(), list(arms)
    while left:
        def gain(a: str) -> int:
            return sum(insights[c]["value"] for c in owned[a] - covered)
        best = min(left, key=lambda a: (-gain(a), cost_key(a), a))
        added = gain(best)
        covered |= owned[best]
        left.remove(best)
        total = sum(insights[c]["value"] for c in covered)
        greedy.append({"arm": best, "added_weighted": added, "cumulative_weighted": total,
                       "cumulative_share": round(total / pooled, 4) if pooled else None})
    for q in questions:
        weights = {a: per_q[a][q["id"]]["weighted"] for a in arms}
        top = max(weights.values(), default=0)
        union = sum(bool(c["value"]) for c in q["clusters"])
        q.update(
            weighted=weights,
            top_weighted=top,
            winners=sorted(a for a in arms if top and weights[a] == top),
            pooled_headroom={
                "union_insights": union,
                "share_by_arm": {
                    a: round(per_q[a][q["id"]]["insights"] / union, 4)
                    if union
                    else None
                    for a in arms
                },
            },
        )
        if audited:
            q["cells"] = {
                arm: {
                    "assigned": q["id"] in assigned[arm],
                    "status": cells.get((q["id"], arm), {}).get("status"),
                    "omitted": omissions[arm][q["id"]],
                }
                for arm in arms
            }
            q["cells"].update(
                {
                    arm: {
                        "assigned": True,
                        "status": entry["status"],
                        "omitted": entry["status"],
                    }
                    for arm, entry in manifest.get("not_run", {}).items()
                    if q["id"] in assignments.get(arm, ())
                }
            )

    pairs = (
        [(entry["live_arm"], frozen) for frozen, entry in sorted(baseline.items())]
        if baseline
        else [(ranked[0], other) for other in ranked[1:]]
    )
    tests = []
    for leader, other in pairs:
        shared = [q for q in scored[leader] if q in scored[other]]
        diffs = [per_q[leader][q]["weighted"] - per_q[other][q]["weighted"] for q in shared]
        wins, losses = sum(d > 0 for d in diffs), sum(d < 0 for d in diffs)
        lo, hi = bootstrap_ci(diffs, _seed(method["seed"], leader, other))
        tests.append(
            {
                "leader": leader,
                "other": other,
                "n_questions": len(shared),
                "ahead": wins,
                "behind": losses,
                "p_sign": sign_test(wins, losses)
                if audited
                else round(sign_test(wins, losses), 4),
                "ci95_total_diff": [lo, hi],
                **({"questions": shared} if baseline else {}),
            }
        )
        if audited:
            tests[-1]["omitted_questions"] = {
                q: {a: omissions[a][q] for a in (leader, other) if omissions[a][q]}
                for q in qids
                if q in assigned[leader] | assigned[other] and q not in shared
            }
    if version != LEGACY_RUN_VERSION:
        for test in tests:
            leader, other = test["leader"], test["other"]
            joint = set(ran[leader]).intersection(ran[other])
            test["coverage_excluded"] = {
                arm: len(joint.difference(scored[arm])) for arm in (leader, other)
            }
    for test, adj in zip(tests, holm([t["p_sign"] for t in tests])):
        test["p_holm"] = adj if audited else round(adj, 4)

    shas = {a: manifest["profiles"][a]["sha256"] for a in arms}
    models = {k: method.get(k) for k in ("extractor", "judge")}
    default_render = method.get("answer_render_version", "render-v1")
    render_versions = {
        str(stats.get("version") or default_render) for stats in renders.values()
    }
    render_versions.update(
        str(c["render"]["version"])
        for c in cells.values()
        if (c.get("render") or {}).get("version")
    )
    marginal_costs = any(
        cost.get("marginal_usd", cost.get("usd")) != cost.get("usd")
        for cell in cells.values() if (cost := cell.get("cost"))
    )
    updated_report = version != LEGACY_RUN_VERSION or bool(grading_incomplete) or marginal_costs
    method_versions = {
        "extraction": method.get("extraction_version", EXTRACT_V1),
        "render": ", ".join(sorted(render_versions)) or default_render,
        "verify": verify_version,
        "report": REPORT_VERSION if updated_report else "insight-report-v3",
    }
    extract_mode = method.get("extract_mode", "per-cell")
    cluster_version = method.get("cluster_version", "insight-cluster-v1")
    key_inputs = [manifest["set_sha256"], shas, models]
    # The frozen v1 score keys can still be reconstructed from published data.
    if updated_report or (
        method_versions["extraction"],
        method_versions["render"],
        method_versions["verify"],
        extract_mode,
        cluster_version,
    ) != (
        EXTRACT_V1,
        "render-v1",
        "insight-verify-v1",
        "per-cell",
        "insight-cluster-v1",
    ):
        key_inputs.append([method_versions, extract_mode, cluster_version])
    versions = {cell.get("version") for cell in cells.values() if not cell.get("imported")}
    versions.add(manifest.get("version"))
    run_versions = sorted(v for v in versions if isinstance(v, str) and v.startswith("insight-run-"))
    if set(run_versions) - {"insight-run-v1", "insight-run-v2"}:
        key_inputs.append(run_versions)
    if version != LEGACY_RUN_VERSION:
        key_inputs.extend((version, manifest.get("bench")))
    if baseline:
        key_inputs.append(baseline)
    key = hashlib.sha256(json.dumps(key_inputs, sort_keys=True).encode()).hexdigest()[
        :16
    ]
    imported = [{"arm_id": r["arm_id"], "label": r["label"], "note": r["note"],
                 "cost_basis": manifest["profiles"][r["arm_id"]].get("cost_basis"),
                 "reported_usd": manifest["profiles"][r["arm_id"]].get("reported_usd"),
                 "source_sha256": manifest["profiles"][r["arm_id"]].get("source_sha256")}
                for r in arm_rows if r["imported"]]
    off_day = sorted(f"{q}/{a}" for (q, a), c in cells.items() if c.get("date") and c["date"] != manifest["run_date"])
    incomplete = sorted(f"{q}/{a}" for q in qids for a in arms if (q, a) in cells and cells[(q, a)].get("status") != "ok")
    stop_statuses = {"partial", "incomplete", "stopped", "budget_exhausted", "failed", "cancelled", "canceled"}
    vendor_stops = sorted(
        f"{q}/{a}"
        for (q, a), cell in cells.items()
        if (stop := cell.get("vendor_stop"))
        and (
            str(stop.get("reason") or "").casefold()
            not in ("", "schema_satisfied", "end_turn", "stop")
            or stop.get("status") in stop_statuses
        )
    )
    subset = sorted(a for a in arms if len(ran[a]) < len(qids))
    unverified = sum(len(r["unverified"]) for r in arm_rows)
    caveats = [f"One run on one day: n = {len(qids)} questions at most; treat small gaps as noise.",
               "The extractor and judges are models; verdicts and values were not checked by hand.",
               "Strict credit: an arm earns a finding only if its own cited page supports it."]
    if any(
        a["vendor"].startswith(("google", "gemini"))
        or a["arm_id"].startswith(("google", "gemini"))
        for a in arm_rows
    ):
        caveats.append(GOOGLE_COVERAGE)
    caveats.extend(method.get("capture_warnings", []))
    caveats.extend(model_change_caveats(method))
    if grading_incomplete:
        caveats.append(f"Excluded from scoring because grading is incomplete: {', '.join(sorted(grading_incomplete))}.")
    if marginal_costs:
        caveats.append("Arm costs include list-price equivalents for free allowance. Ledger spend uses marginal charges.")
    if truncated := [q["id"] for q in questions if q["dedup"].get("truncated")]:
        caveats.append(
            f"Deduplication stopped before judging every candidate for {', '.join(truncated)}."
        )
    if unjudged := sum(a["counts"]["unjudged"] for a in arm_rows):
        caveats.append(f"{unjudged} cited claims have no verification verdict.")
    if unverified:
        caveats.append(f"{unverified} profile fields are unverified against vendor docs; see the profile table.")
    if subset:
        caveats.append(f"{len(subset)} arms ran on a subset of questions ({', '.join(f'{a}: {len(ran[a])}' for a in subset)}). "
                       "Their totals cover only those questions; compare per question, and the significance "
                       "tests use only questions both arms ran.")
    if incomplete:
        caveats.append(f"{len(incomplete)} cells did not return ok and earn nothing.")
    if archived := count_archived_cells(run_dir):
        caveats.append(
            f"Archived {archived} interrupted subscription cell receipts before retrying."
        )
    if off_day:
        caveats.append(f"{len(off_day)} cells ran on a different day from the run date.")
    caveats += [f"{i['arm_id']} is imported: {i['note'] or 'produced outside this run'}." for i in imported]
    for arm, entry in sorted(manifest.get("not_run", {}).items()):
        terms_url = entry.get("terms_gate", {}).get("terms_url")
        detail = f"{arm} ({entry['status']}). {entry['reason']}."
        caveats.append(f"{detail} {terms_url}" if terms_url else detail)
    if sponsor:
        caveats.append(f"Sponsored by {sponsor['name']}: {sponsor['disclosure']}")
    # Corrections are editorial audit notes, not derived scores. Retain them
    # when rebuilding the run's report, while recomputing every metric.
    previous_path = _report_dir(run_dir, grading) / "summary.json"
    previous = read_json(previous_path) if previous_path.is_file() else {}
    grading_accounts = account_summary(method)
    return {
        **(
            {"corrections": previous["corrections"]}
            if "corrections" in previous
            else {}
        ),
        "schema": "sew-insight-summary",
        **(
            {"baseline": {arm: entry["live_arm"] for arm, entry in baseline.items()}}
            if baseline
            else {}
        ),
        "schema_version": SCHEMA_VERSION,
        "method_versions": method_versions,
        "run": {
            "run_id": manifest["run_id"],
            "run_date": manifest["run_date"],
            "set_sha256": manifest["set_sha256"],
            "shared_sha256": manifest.get("shared_sha256"),
            "seed": method["seed"],
            "graded_at": method.get("updated_at"),
            "extractor": models["extractor"],
            "judge": models["judge"],
            "comparable_key": key,
            "run_versions": run_versions,
            **({"grading_accounts": grading_accounts} if grading_accounts else {}),
            "links": {
                "manifest": link("manifest.json"),
                "ledger": link("ledger.json"),
                "grading": link(grading, "grading.json"),
            },
        },
        "set": {
            "set_id": manifest["set_id"],
            "title": set_doc.get("title") or manifest["set_id"],
            "context": set_doc.get("context_for_judges"),
            "questions": len(qids),
            "sponsor": sponsor,
        },
        "arms": arm_rows,
        "ranked": ranked,
        "metrics": metrics,
        "pool": {
            "clusters": sum(len(q["clusters"]) for q in questions),
            "insights": len(insights),
            "weighted": pooled,
        },
        "overlap": {
            "arms": arms,
            "matrix": [[len(owned[a] & owned[b]) for b in arms] for a in arms],
        },
        "greedy": greedy,
        "questions": questions,
        "paired_tests": tests,
        "spend": {
            "by_arm": {a: round(float(ledger["spent"].get(a, 0.0)), 4) for a in arms},
            "total_usd": round(sum(float(v) for v in ledger["spent"].values()), 4),
            "grading": _grading_spend(method),
            "max_usd": ledger.get("max_usd"),
            "links": links(link("ledger.json")),
        },
        "imported": imported,
        "caveats": caveats,
        "cells_to_note": {"incomplete": incomplete, "off_day": off_day, "vendor_stops": vendor_stops},
        "comparable_runs": [h for h in history if h.get("comparable_key") == key],
    }


# --------------------------------------------------------------------------
# REPORT.md
# --------------------------------------------------------------------------


def _money(value: float | None) -> str:
    return "n/a" if value is None else f"${value:,.4f}"


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def _ci(metric: Mapping[str, Any], fmt: Callable[[Any], str] = str) -> str:
    ci = metric.get("ci95")
    return f"{fmt(metric['value'])} ({fmt(ci[0])}-{fmt(ci[1])})" if ci and metric["value"] is not None \
        else fmt(metric["value"]) if metric["value"] is not None else "n/a"


def _cell(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def md_link(text: str, target: str | None) -> str:
    if not target:
        return "-"
    if target.startswith(LOCAL_ONLY):
        return f"{text} (local only)"
    return f"[{text}]({target.replace(' ', '%20')})"


def _model(desc: Mapping[str, Any] | None) -> str:
    return f"{desc.get('harness')} / {desc.get('model')}" if desc else "not recorded"


def _method_versions_line(versions: Mapping[str, str]) -> str:
    return (
        "Method versions — "
        + ", ".join(
            f"{stage} `{versions[stage]}`"
            for stage in ("extraction", "render", "verify", "report")
        )
        + "."
    )


def render(summary: Mapping[str, Any], *, base: str = "") -> str:
    """The human report. ``base`` prefixes the bundle's own files (summary, dashboard)."""
    run, metrics, n = summary["run"], summary["metrics"], summary["set"]["questions"]
    arms = {a["arm_id"]: a for a in summary["arms"]}
    split_rates = summary["schema_version"] >= 3

    def name(arm: str) -> str:
        tags = [t for t, on in (("imported", arms[arm]["imported"]), ("variant", arms[arm]["variant"]),
                                ("sponsor", arms[arm]["sponsor"])) if on]
        return arm + (f" ({', '.join(tags)})" if tags else "")

    lines = [f"# Insight bake-off: {summary['set']['title']} ({run['run_date']})", "",
             f"Run `{run['run_id']}`: {len(arms)} arms x {n} questions. Extractor {_model(run['extractor'])}; "
             f"judge {_model(run['judge'])}; seed {run['seed']}; comparable key `{run['comparable_key']}`. "
             f"{md_link('Interactive dashboard', base + 'dashboard.html')} | "
             f"{md_link('summary.json', base + 'summary.json')}", ""]
    versions = summary.get("method_versions") or {}
    if versions:
        lines += [_method_versions_line(versions), ""]
    if account_lines := account_method_lines(run.get("grading_accounts")):
        lines += ["## Grading accounts", "", *account_lines, ""]
    if summary["set"]["sponsor"]:
        s = summary["set"]["sponsor"]
        lines += [f"> **Sponsor disclosure.** {s['name']} sponsored this study. {s['disclosure']}", ""]
    if summary.get("corrections"):
        lines += (
            ["## Corrections", ""] + [f"- {c}" for c in summary["corrections"]] + [""]
        )
    lines += (
        ["## Read this first", ""]
        + [f"- {c}" for c in summary["caveats"]]
        + ["", "## Arms", ""]
    )
    if split_rates:
        lines += [
            "Uncited uses all claims. Unsupported uses claims judged on their cited pages. Unverifiable uses "
            "all cited claims and counts page capture failures. Rates show Wilson intervals. Insight counts "
            "and weighted scores show 95% question-bootstrap intervals.",
            "",
        ]
    else:
        lines += [
            "Insight counts and weighted scores carry 95% question-bootstrap intervals; "
            "the unsupported rate carries a Wilson interval.",
            "",
        ]
    cost_label = "Vendor cost" if split_rates else "Cost"
    table = [
        f"| Arm | Qs | Insights | Weighted | Weighted / Q | Unique | Share | {cost_label} | Per insight "
        "| Per unique | p50 latency | "
        + (
            "Uncited | Unsupported | Unverifiable | Uncitable cells | "
            if split_rates
            else "Unsupported | "
        )
        + "Cells ok |",
        "| --- |" + " ---: |" * (15 if split_rates else 12),
    ]
    baseline = summary.get("baseline", {})
    ranked = summary["ranked"]
    if baseline:
        ranked = sorted(ranked, key=lambda arm: arm in baseline)
        lines += ["### Live", ""]
    lines += table
    first_frozen = next((arm for arm in ranked if arm in baseline), None)
    for arm in ranked:
        if arm == first_frozen:
            lines += ["", "### Frozen 2026-11", "", *table]
        m, row = metrics[arm], arms[arm]
        latency = m["latency_p50_ms"]["value"]
        label = name(arm)
        if note := arm_note(row, legacy=not split_rates):
            label += (" — " if split_rates else ": ") + _cell(note)
        rate_cells = _ci(m["unsupported_rate"], _pct)
        if split_rates:
            rate_cells = (
                f"{_ci(m['uncited_rate'], _pct)} | {rate_cells} | "
                f"{_ci(m['unverifiable_rate'], _pct)} | {row['counts']['uncitable_cells']}"
            )
        lines.append(
            f"| {label} | {row['counts']['questions_run']} | {_ci(m['insights'])} | {_ci(m['weighted'])} "
            f"| {m['weighted_per_question']['value']} | {_ci(m['unique_insights'])} "
            f"| {_pct(m['share_of_pool']['value'])} | {_money(m['cost_usd']['value'])} "
            f"| {_money(m['cost_per_insight']['value'])} | {_money(m['cost_per_unique_insight']['value'])} "
            f"| {'n/a' if latency is None else f'{latency / 1000:.1f} s'} "
            f"| {rate_cells} | {row['counts']['cells_ok']}/{row['counts']['cells']} |"
        )
    pool = summary["pool"]
    lines += ["", f"Pooled: {pool['insights']} insights of {pool['clusters']} claim clusters, weighted "
              f"{pool['weighted']}. Shares overlap, because a shared insight counts for every arm that earned it.", ""]
    if summary["imported"]:
        lines += ["**Imported arms** were produced outside this run. Their claims were re-extracted and "
                  "verified like every other arm's, but they did not run under the run's profiles, date or ledger.", ""]
        lines += [f"- `{i['arm_id']}` (imported): {i['label']}. Caveat: {i['note'] or 'none recorded'}. "
                  f"Cost {'reported' if i['cost_basis'] == 'reported' else 'unknown'}; source sha256 "
                  f"`{(i['source_sha256'] or '')[:16]}`." for i in summary["imported"]] + [""]
    lines += ["## If you could only buy k", "", "| k | Add | Added weighted | Cumulative | Share |",
              "| ---: | --- | ---: | ---: | ---: |"]
    lines += [f"| {i + 1} | {g['arm']} | {g['added_weighted']} | {g['cumulative_weighted']} "
              f"| {_pct(g['cumulative_share'])} |" for i, g in enumerate(summary["greedy"])]
    ov = summary["overlap"]
    lines += ["", "## Overlap", "", "Insights both arms earned; the diagonal is the arm's total.", "",
              "| | " + " | ".join(ov["arms"]) + " |", "| --- |" + " ---: |" * len(ov["arms"])]
    lines += [f"| {a} | " + " | ".join(map(str, row)) + " |" for a, row in zip(ov["arms"], ov["matrix"])]
    lines += ["", "## Unique insights", "", "What exactly one arm found and its own page supported.", "",
              "| Value | Arm | Question | Finding | Source | Raw |", "| ---: | --- | --- | --- | --- | --- |"]
    for q in summary["questions"]:
        for cl in q["clusters"]:
            if cl["unique"]:
                claim = next(c for c in cl["claims"] if c["arm"] == cl["credited"][0] and c["verdict"] == "supported")
                lines.append(
                    f"| {cl['value']} | {cl['credited'][0]} | {q['id']} | {_cell(claim['text'])} "
                    f"| {md_link('page', claim.get('resolved_url') or claim['url'])} "
                    f"| {md_link('cell', claim['links']['cell'])}, "
                    f"{md_link('verify', claim['links']['verify'])}, {md_link('captured page', claim['links']['page'])} |"
                )
    lines += ["", "## Per question", ""]
    if split_rates:
        lines += [
            "Pooled headroom counts the union of distinct verified insights. Each arm's share is its insight "
            "count divided by that union.",
            "",
            "| Question | Top weighted | Winner(s) | Pooled insights | Share by arm | Raw |",
            "| --- | ---: | --- | ---: | --- | --- |",
        ]
    else:
        lines += [
            "| Question | Top weighted | Winner(s) | Insights | Raw |",
            "| --- | ---: | --- | ---: | --- |",
        ]
    for q in summary["questions"]:
        raw = ", ".join(md_link(k.replace("_", "-"), v) for k, v in q["links"].items() if v) or "-"
        found = str(sum(1 for c in q["clusters"] if c["value"]))
        if headroom := q.get("pooled_headroom"):
            shares = ", ".join(
                f"{a} {_pct(v)}" for a, v in headroom["share_by_arm"].items()
            )
            found = f"{headroom['union_insights']} | {shares}"
        lines.append(
            f"| {q['id']} | {q['top_weighted']} | {', '.join(q['winners']) or 'none'} "
            f"| {found} | {raw} |"
        )
    heading = "## Same-run November comparisons" if baseline else "## Is the lead real?"
    comparison = (
        "Live against frozen per question"
        if baseline
        else "Leader against each arm on per-question weighted insight"
    )
    lines += [
        "",
        heading,
        "",
        f"{comparison}: exact two-sided sign test (ties dropped), "
        f"Holm-adjusted, and a seeded {BOOTSTRAP}-resample question bootstrap of the total difference.",
        "",
        f"| {'Live | Frozen' if baseline else 'Leader | Other'} | n | Ahead / behind | Sign p | Holm p | 95% CI of difference |",
        "| --- | --- | ---: | --- | ---: | ---: | --- |",
    ]
    lines += [
        f"| {t['leader']} | {t['other']} | {t['n_questions']} | {t['ahead']} / {t['behind']} | {t['p_sign']:.3f} "
        f"| {t['p_holm']:.3f} | {t['ci95_total_diff'][0]:g} to {t['ci95_total_diff'][1]:g} |"
        for t in summary["paired_tests"]
    ]
    # Only audited comparisons carry omission accounting, even when none were omitted.
    if (
        baseline
        and versions.get("report") in ("insight-report-v4", REPORT_VERSION)
        and any("omitted_questions" in test for test in summary["paired_tests"])
    ):
        lines += [
            "",
            "Holm p uses the pairs shown here. The December confirmatory analysis uses the full 11-pair family.",
        ]
    coverage_notes = []
    for test in summary["paired_tests"]:
        excluded = test.get("coverage_excluded", {})
        if any(excluded.values()):
            counts = ", ".join(f"{arm} {count}" for arm, count in excluded.items())
            coverage_notes.append(f"- {test['leader']} vs {test['other']} ({counts})")
    if coverage_notes:
        lines += [
            "",
            "Coverage exclusions among questions both arms ran. A question can count for both arms.",
            "",
            *coverage_notes,
        ]
    omitted_notes = [
        f"- {test['leader']} vs {test['other']}, {qid} ({', '.join(f'{a} {reason}' for a, reason in reasons.items())})"
        for test in summary["paired_tests"]
        for qid, reasons in test.get("omitted_questions", {}).items()
    ]
    if omitted_notes:
        lines += ["", "Omitted pairs by question and reason.", "", *omitted_notes]
    lines += [
        "",
        "## Profiles",
        "",
        "| Arm | Profile sha256 | Docs | Unverified fields |",
        "| --- | --- | --- | --- |",
    ]
    for arm in summary["ranked"]:
        row = arms[arm]
        docs = ", ".join(md_link(str(i + 1), d) for i, d in enumerate(row["docs"][:3])) or "-"
        lines.append(f"| {name(arm)} | `{row['profile_sha256'][:12]}` | {docs} "
                     f"| {', '.join(f'`{f}`' for f in row['unverified']) or '-'} |")
    if summary["comparable_runs"][1:]:
        lines += ["", "## Comparable runs", "", "| Run | " + " | ".join(summary["ranked"]) + " |",
                  "| --- |" + " ---: |" * len(summary["ranked"])]
        lines += [f"| {h['run_id']} | " + " | ".join(str(h["weighted"].get(a, "-")) for a in summary["ranked"]) + " |"
                  for h in summary["comparable_runs"]]
    spend = summary["spend"]
    if split_rates:
        lines += ["", "## Spend", "", f"Vendor ledger {_money(spend['total_usd'])}."]
        for arm in summary["arms"]:
            for reason, count in sorted(arm.get("cost_reasons", {}).items()):
                detail = reason.rsplit(":", 1)[-1].replace("_", " ")
                cell = "cell" if count == 1 else "cells"
                lines.append(
                    f"- `{arm['arm_id']}` used estimated pricing for {count} {cell} ({detail})."
                )
        if grading := spend.get("grading"):
            cost = _money(grading["total_usd"])
            if grading["total_usd"] is None:
                cost = (
                    f"{_money(grading['known_usd'])} priced so far. Total unavailable"
                )
            lines += [
                f"Grading {cost}. Model prices and their sources are recorded with each role in `summary.json`.",
                *(
                    [
                        "A grading pass may have spend that is missing from the saved meter."
                    ]
                    if grading.get("interrupted") or grading.get("in_progress")
                    else []
                ),
                "",
                "| Grading role | Calls | Input | Cached input | Output | Reasoning | Priced spend | Unpriced calls |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
            for role, usage in grading["by_role"].items():
                tokens = " | ".join(
                    f"{usage['tokens'][k]:,}" if usage["usage_records"] else "n/a"
                    for k in ("input", "cached_input", "output", "reasoning")
                )
                lines.append(
                    f"| {role} | {usage['calls']} | {tokens} | {_money(usage['known_usd'])} "
                    f"| {usage['unpriced_calls']} |"
                )
        else:
            lines.append("Grading cost was unmetered.")
    lines += ["", "## Raw data", "",
              f"- Run manifest: {md_link('manifest.json', run['links']['manifest'])}; spend ledger: "
              f"{md_link('ledger.json', run['links']['ledger'])} (${spend['total_usd']:,.4f} recorded); "
              f"grading record: {md_link('grading.json', run['links']['grading'])}.",
              "- Every metric and claim in summary.json links to its cell, extract, cluster, verify and "
              "value files; the dashboard's Files view lists them all."]
    notes = summary["cells_to_note"]
    if notes["incomplete"]:
        lines.append(f"- Not ok (no claims, no credit): {', '.join(notes['incomplete'])}")
    if notes["off_day"]:
        lines.append(f"- Ran on a different day from the run date: {', '.join(notes['off_day'])}")
    if notes.get("vendor_stops"):
        lines.append(
            f"- Vendor-reported stops: {', '.join(notes['vendor_stops'])}. See `vendor_stop` in each cell."
        )
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# The bundle
# --------------------------------------------------------------------------


def write_bundle(
    directory: Path,
    summary: Mapping[str, Any],
    *,
    base: str = "",
    private: bool = False,
) -> dict[str, str]:
    from .dashboard import render_dashboard

    errors = validate(summary, load_schema())
    if errors:
        raise InsightError("summary.json fails its schema: " + "; ".join(errors[:5]))
    names = {
        "summary": "summary.json",
        "report": "REPORT.md",
        "dashboard": "dashboard.html",
    }
    contents = (
        json.dumps(summary, indent=1, sort_keys=True, ensure_ascii=False) + "\n",
        render(summary, base=base),
        render_dashboard(summary),
    )
    if private:
        from ..topic.artifacts import artifact_destinations, write_artifacts

        files = artifact_destinations(
            directory, names.values(), private=True, kind="insight report"
        )
        write_artifacts(
            files, (text.encode("utf-8") for text in contents), private=True
        )
    else:
        directory.mkdir(parents=True, exist_ok=True)
        for name, content in zip(names.values(), contents, strict=True):
            (directory / name).write_text(content, encoding="utf-8")
    return {key: str(directory / name) for key, name in names.items()}


def write_report(
    run_dir: Path, *, set_root: Path | None = None, grading: str = "grading"
) -> dict[str, Any]:
    """Score the run into ``<run>/report/`` and record it in the set's run history."""
    manifest = read_json(run_dir / "manifest.json")
    private = "private" in (
        manifest.get("visibility"),
        (manifest.get("topic") or {}).get("visibility"),
    )
    if private:
        from ..topic.run import _check_run_path

        run_dir = run_dir.parent.resolve() / run_dir.name
        _check_run_path(run_dir.absolute(), run_dir.absolute().parent, "private")
    first = score(run_dir, set_root=set_root, grading=grading)
    report_dir = _report_dir(run_dir, grading)
    if private:
        return {
            **write_bundle(report_dir, first, private=True),
            "ranked": first["ranked"],
            "reported_at": now(),
        }
    history_path = run_dir.parent.parent / "history" / f"{manifest['set_id']}.json"
    history = read_json(history_path) if history_path.is_file() else {"runs": {}}
    history_id = (
        manifest["run_id"]
        if grading == "grading"
        else f"{manifest['run_id']}/{first['run']['comparable_key']}"
    )
    comparable_key = first["run"]["comparable_key"]
    for key, entry in list(history["runs"].items()):
        if entry["run_id"] == manifest["run_id"] and entry["comparable_key"] == comparable_key:
            del history["runs"][key]
    history["runs"][history_id] = {
        "run_id": manifest["run_id"],
        "run_date": manifest["run_date"],
        "comparable_key": comparable_key,
        "grading": grading,
        "weighted": {a: m["weighted"]["value"] for a, m in first["metrics"].items()},
        "unique": {
            a: m["unique_insights"]["value"] for a, m in first["metrics"].items()
        },
        "cost_usd": {a: m["cost_usd"]["value"] for a, m in first["metrics"].items()},
    }
    write_json(history_path, history)
    runs = sorted(history["runs"].values(), key=lambda h: (h["run_date"], h["run_id"]))
    summary = score(run_dir, set_root=set_root, history=runs, grading=grading)
    paths = write_bundle(report_dir, summary)
    return {**paths, "history": str(history_path), "ranked": summary["ranked"], "reported_at": now()}
