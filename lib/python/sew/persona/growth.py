"""Follower growth comparisons over two dated observations."""

from itertools import groupby
from statistics import StatisticsError, correlation

from ..insight.report import percentile_ci, question_resamples
from .spacing import SEED

GROWTH_FIELDS = ("posts_per_week", "gap_cv", "active_week_share", "long_gap_share")
GROWTH_HEADERS = (
    "voice_id",
    "platform",
    "days_between_observations",
    "growth_per_30d",
    *GROWTH_FIELDS,
    "sample_covers_interval",
)
CAVEAT = "Larger and smaller accounts grow differently, so these correlations are descriptive."


def _spearman(pairs):
    def ranks(values):
        ranked = [0.0] * len(values)
        position = 0
        for _, group in groupby(
            sorted(range(len(values)), key=values.__getitem__), values.__getitem__
        ):
            indices = list(group)
            rank = position + (len(indices) + 1) / 2
            for index in indices:
                ranked[index] = rank
            position += len(indices)
        return ranked

    x, y = zip(*pairs)
    try:
        return correlation(ranks(x), ranks(y))
    except StatisticsError:
        return None


def growth_summary(rows, tiers):
    groups = {"All voices": rows}
    for tier in tiers:
        groups[tier] = [row for row in rows if row[0] == tier]
    results = []
    for group, entries in groups.items():
        minimum = 8 if group == "All voices" else 5
        for field in ("gap_cv", "posts_per_week", "active_week_share"):
            column = GROWTH_HEADERS.index(field)
            available = [row for _, row in entries if row[column] is not None]
            if len({row[0] for row in available}) < minimum:
                continue
            pairs = [(float(row[column]), float(row[3])) for row in available]
            if (rho := _spearman(pairs)) is None:
                continue
            sampled = [
                value
                for sample in question_resamples(pairs, SEED)
                if (value := _spearman(sample)) is not None
            ]
            interval = percentile_ci(sampled) if sampled else (rho, rho)
            results.append((group, field, len(pairs), rho, *interval))
    return results


def growth_markdown(rows, tiers):
    lines = ["# Follower growth and spacing", "", CAVEAT, ""]
    results = (
        growth_summary(rows, tiers) if len({row[0] for _, row in rows}) >= 8 else []
    )
    if results:
        lines.extend(
            (
                "| Panel | Metric | n | Spearman ρ | 95% CI |",
                "| --- | --- | ---: | ---: | ---: |",
            )
        )
        for group, field, n, rho, low, high in results:
            lines.append(
                f"| {group} | `{field}` | {n} | {rho:.3f} | {low:.3f} to {high:.3f} |"
            )
    else:
        lines.append(
            "Correlations require at least eight voices and variation in both measurements."
        )
    return "\n".join(lines) + "\n"
