"""Pair scheduling, agreement and question-level report-quality estimates."""

from __future__ import annotations

import math
import random
from collections import Counter, defaultdict
from functools import lru_cache

from .catalog import InsightError
from .report import _seed, bootstrap_ci, percentile_ci, question_resamples

DIMENSIONS = ("synthesis", "calibration", "source_quality", "directness")
PREFERENCES = ("A", "B", "tie")
LENGTH_FACTOR = 1.5


class _FitDidNotConverge(InsightError):
    pass


def schedule(arms, opponents, seed):
    """Use a seeded cyclic design, with an almost-regular matching for odd parity."""
    order = sorted(arms)
    random.Random(seed).shuffle(order)
    n = len(order)
    degree = min(opponents, n - 1)
    pairs = set()

    def add(i, j):
        pairs.add(tuple(sorted((order[i], order[j % n]))))

    for offset in range(1, degree // 2 + 1):
        for i in range(n):
            add(i, i + offset)
    if degree > 0 and degree % 2:
        if n % 2 == 0:
            for i in range(n // 2):
                add(i, i + n // 2)
        else:
            # This unused offset traces an odd cycle. Alternate along it, omitting one vertex.
            cycle = [i * (n // 2) % n for i in range(n)]
            for i in range(0, n - 1, 2):
                add(cycle[i], cycle[i + 1])
    return sorted(pairs)


def reconcile(forward, reverse):
    opposite = {"A": "B", "B": "A", "tie": "tie"}
    return {
        d: forward[d]["preference"]
        if forward[d]["preference"] == opposite[reverse[d]["preference"]]
        else "tie"
        for d in DIMENSIONS
    }


def agreement(pairs):
    n = len(pairs)
    if not n:
        return {"label_pairs": 0, "exact_agreement": None, "cohens_kappa": None}
    left = Counter(a for a, _ in pairs)
    right = Counter(b for _, b in pairs)
    observed = sum(a == b for a, b in pairs)
    expected = sum(left[label] * right[label] for label in left)
    return {
        "label_pairs": n,
        "exact_agreement": observed / n,
        "cohens_kappa": (observed * n - expected) / (n * n - expected)
        if expected < n * n
        else None,
    }


def length_matched(left, right):
    return max(left, right) <= LENGTH_FACTOR * min(left, right)


def _games(rows, judge, dimension):
    return tuple(
        sorted(
            (
                *row["arms"],
                {"A": 1.0, "B": 0.0, "tie": 0.5}[
                    row["judges"][judge]["preference"][dimension]
                ],
            )
            for row in rows
            if row["judges"][judge]["preference"] is not None
        )
    )


def _neighbors(games):
    counts = defaultdict(Counter)
    wins = Counter()
    for a, b, count, a_wins in games:
        counts[a][b] += count
        counts[b][a] += count
        wins[a] += a_wins
        wins[b] += count - a_wins
    return counts, wins


@lru_cache(maxsize=256)
def _fit(games):
    """Ridge-regularized Bradley–Terry log strengths (penalty beta²/2 per setup)."""
    counts, wins = _neighbors(games)
    strengths = dict.fromkeys(sorted(counts), 0.0)
    for _ in range(500):
        largest = 0.0
        for arm, beta in strengths.items():
            gradient = wins[arm] - beta
            curvature = 1.0
            for other, count in counts[arm].items():
                p = 1 / (1 + math.exp(strengths[other] - beta))
                gradient -= count * p
                curvature += count * p * (1 - p)
            # A bounded coordinate step is stable for a completely separated comparison.
            step = max(-1.0, min(1.0, gradient / curvature))
            strengths[arm] += step
            largest = max(largest, abs(step))
        if largest < 1e-7:
            return strengths
    raise _FitDidNotConverge("Bradley–Terry fit did not converge")


def _aggregate(samples):
    counts = Counter(game for question in samples for game in question)
    by_pair = defaultdict(lambda: [0, 0.0])
    for (a, b, score), count in sorted(counts.items()):
        by_pair[a, b][0] += count
        by_pair[a, b][1] += count * score
    return tuple((a, b, count, wins) for (a, b), (count, wins) in by_pair.items())


def _components(counts):
    remaining = set(counts)
    groups = []
    while remaining:
        frontier = [min(remaining)]
        seen = set(frontier)
        for arm in frontier:
            new = counts[arm].keys() - seen
            seen.update(new)
            frontier.extend(sorted(new))
        remaining -= seen
        groups.append(sorted(seen))
    return groups


def strengths(qids, rows, arms, judge, dimension, seed):
    by_question = defaultdict(list)
    for row in rows:
        by_question[row["question"]].append(row)
    questions = [_games(by_question[qid], judge, dimension) for qid in qids]
    pooled = _aggregate(questions)
    fit_failed = False
    try:
        fitted = _fit(pooled)
    except _FitDidNotConverge:
        fitted = {}
        fit_failed = True
    counts, _ = _neighbors(pooled)
    replicates = defaultdict(list)
    failed_replicates = 0
    if fitted:
        for sample in question_resamples(questions, seed):
            try:
                resampled = _fit(_aggregate(sample))
            except _FitDidNotConverge:
                failed_replicates += 1
                continue
            for arm, value in resampled.items():
                replicates[arm].append(value)
    return {
        "fit_failed": fit_failed,
        "failed_bootstrap_replicates": failed_replicates,
        "components": _components(counts),
        "setups": {
            arm: {
                "log_strength": fitted.get(arm),
                "ci95": list(percentile_ci(replicates[arm]))
                if replicates[arm]
                else None,
                "pairs": sum(counts[arm].values()),
                "bootstrap_replicates": len(replicates[arm]),
            }
            for arm in arms
        },
    }


def pairwise_summary(qids, arms, rows, judges, seed):
    views = {
        "all": rows,
        "length_matched": [row for row in rows if row["length_matched"]],
    }
    return {
        view: {
            dimension: {
                "pairs": len(pairs),
                "judges": {
                    judge: strengths(
                        qids, pairs, arms, judge, dimension, _seed(seed, "bt")
                    )
                    for judge in judges
                },
                "agreement": agreement(
                    [
                        tuple(
                            row["judges"][judge]["preference"][dimension]
                            for judge in judges
                        )
                        for row in pairs
                        if not row.get("same_vendor")
                        and all(
                            row["judges"][judge]["preference"] is not None
                            for judge in judges
                        )
                    ]
                ),
            }
            for dimension in DIMENSIONS
        }
        for view, pairs in views.items()
    }


def metric_summary(rows, arms, judges, seed):
    summary = {}
    for metric in ("coverage", "faithfulness"):
        summary[metric] = {}
        for judge in judges:
            by_arm = {arm: [] for arm in arms}
            unavailable = Counter()
            for row in rows:
                verdict = row["judges"][judge][metric]
                score = verdict["score"]
                if score is not None:
                    by_arm[row["arm"]].append(score)
                if metric == "faithfulness":
                    unavailable[row["arm"]] += verdict["unavailable_cited_pages"]
            summary[metric][judge] = {
                arm: {
                    "mean": sum(values) / len(values) if values else None,
                    "ci95": [
                        v / len(values)
                        for v in bootstrap_ci(values, _seed(seed, metric, arm))
                    ]
                    if values
                    else None,
                    "questions": len(values),
                    **(
                        {"unavailable_cited_pages": unavailable[arm]}
                        if metric == "faithfulness"
                        else {}
                    ),
                }
                for arm, values in by_arm.items()
            }
    return summary


def metric_agreement(rows, judges, *, include=None):
    primary, secondary = judges
    fact_labels, claim_labels = [], []
    for row in rows:
        a = row["judges"][primary]
        b = row["judges"][secondary]
        fact_labels.extend(
            (label, b["coverage"]["labels"][key])
            for key, label in a["coverage"]["labels"].items()
            if key in b["coverage"]["labels"]
            and (include is None or include(row, "coverage", key))
        )
        claim_labels.extend(
            (left["supported"], right["supported"])
            for left, right in zip(
                a["faithfulness"]["claims"], b["faithfulness"]["claims"], strict=True
            )
            if left["supported"] is not None
            and right["supported"] is not None
            and (include is None or include(row, "faithfulness", left))
        )
    return {"coverage": agreement(fact_labels), "faithfulness": agreement(claim_labels)}
