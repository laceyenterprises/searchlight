"""Numerical persona scoring and first-party listing comparisons."""

import random
import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from statistics import median
from urllib.parse import urlsplit

from ..insight.report import BOOTSTRAP, bootstrap_ci
from .arms.records import post_link, profile
from .arms.search import FIELDS
from .arms.structured import _job_url
from .first_party import _JOB_HOSTS
from .run import _identity
from .spacing import SPACING_TOLERANCES, post_samples, spacing_metrics
from .truth import FieldAnswer, truth_by_tier

METRIC_FIELDS = tuple(FIELDS["metrics"].split())
TIERS = ("first_party", "public_page", "consensus")


def within(value, reference, percent, *, absolute=None):
    value, reference = Decimal(str(value)), Decimal(str(reference))
    limit = (
        Decimal(str(absolute))
        if absolute is not None
        else abs(reference) * Decimal(str(percent))
    )
    return abs(value - reference) <= limit


def unique_value(values):
    values = set(values)
    return next(iter(values)) if len(values) == 1 else None


def metric_rows(records, day):
    """Index atomic and sample-derived observations by platform and field."""
    metrics, posts = (
        defaultdict(list),
        defaultdict(lambda: defaultdict(lambda: defaultdict(list))),
    )
    for row in records:
        url, field = row["source_url"], row["field"]
        account, post = profile(url), post_link(url)
        if field in METRIC_FIELDS and (account or post):
            metrics[f"{(account or post)[0]}.{field}"].append(row)
        elif post and field in {"post", "reactions", "comments"}:
            # X sometimes cites one ID via both a handle and a generic permalink.
            key = url.rsplit("/", 1)[-1] if post[0] == "x" else post[2]
            posts[post[0]][key][field].append(row)
    cutoff = (day - timedelta(days=28)).isoformat()
    for platform, sample in posts.items():
        dated = [
            (fields, unique_value(row["as_of"] for row in fields["post"]))
            for fields in sample.values()
        ]
        recent = [
            fields for fields, published in dated if published and published > cutoff
        ]
        derived = {}
        if any(published and published <= cutoff for _, published in dated):
            derived["posts_per_week"] = len(recent) / 4
        for field in ("reactions", "comments"):
            counts = [
                unique_value(row["value"] for row in fields[field]) for fields in recent
            ]
            if counts and None not in counts:
                derived[f"median_{field}"] = median(counts)
        followers = unique_value(
            row["value"]
            for row in metrics[f"{platform}.followers"]
            if row["as_of"] == day.isoformat()
        )
        if followers and {"median_reactions", "median_comments"} <= derived.keys():
            # Use the median total per post, measured as a fraction of followers.
            derived["engagement_rate"] = (
                median(
                    unique_value(row["value"] for row in fields["reactions"])
                    + unique_value(row["value"] for row in fields["comments"])
                    for fields in recent
                )
                / followers
            )
        all_rows = [
            row
            for fields in sample.values()
            for bucket in fields.values()
            for row in bucket
        ]
        if "engagement_rate" in derived:
            all_rows += metrics[f"{platform}.followers"]
        sources = provenance(all_rows)
        for field, value in derived.items():
            key = f"{platform}.{field}"
            if not metrics[key]:
                metrics[key].append(
                    {
                        "value": value,
                        "as_of": day.isoformat(),
                        "source_arms": sources,
                        "source_urls": sorted({row["source_url"] for row in all_rows}),
                    }
                )
    for platform, sample in post_samples(records).items():
        sources = [row for _, rows in sample.values() for row in rows]
        for field, value in spacing_metrics(sample, day).items():
            metrics[f"{platform}.{field}"].append(
                {
                    "value": value,
                    "as_of": day.isoformat(),
                    "source_arms": provenance(sources),
                    "source_urls": sorted({row["source_url"] for row in sources}),
                }
            )
    return metrics


def provenance(records):
    if not records or any(not row.get("source_arms") for row in records):
        return None
    return tuple(sorted({source for row in records for source in row["source_arms"]}))


def field_answer(subject, field, arm, records):
    latest = max((row["as_of"] or "" for row in records), default="")
    rows = [row for row in records if (row["as_of"] or "") == latest]
    value = unique_value(row["value"] for row in rows)
    return FieldAnswer(subject, field, value, arm, provenance(rows)), latest


def score_metrics(cell, arm, indexed, refs, votes, day, *, spacing=False):
    stats = defaultdict(lambda: [0, 0])
    fields = []
    for platform in sorted(
        {_identity(account)[0] for account in cell.creator.accounts}
    ):
        for field in SPACING_TOLERANCES if spacing else METRIC_FIELDS:
            key = f"{platform}.{field}"
            if (
                spacing
                and key not in indexed
                and key not in votes
                and not any(ref.field == key for ref in refs)
            ):
                continue
            answer, observed = field_answer(
                cell.subject, key, arm, indexed.get(key, ())
            )
            value = answer.value
            stats["field_coverage"][0] += value is not None
            stats["field_coverage"][1] += 1
            if value is not None and observed:
                stats["staleness_days"][0] += (day - date.fromisoformat(observed)).days
                stats["staleness_days"][1] += 1
            tiers = truth_by_tier(answer, refs, votes.get(key, ()), as_of=day)
            verdicts = {}
            for tier in TIERS:
                matched = tiers.get(tier, [])
                truth = unique_value(
                    row.value for row in matched if type(row.value) in (int, float)
                )
                stats[f"{tier}_coverage"][0] += truth is not None
                stats[f"{tier}_coverage"][1] += 1
                if truth is None:
                    continue
                if spacing:
                    floor, percent = SPACING_TOLERANCES[field]
                    absolute = max(
                        Decimal(str(floor)),
                        abs(Decimal(str(truth))) * Decimal(str(percent)),
                    )
                else:
                    absolute = 0.5 if field == "posts_per_week" else None
                correct = value is not None and within(
                    value,
                    truth,
                    0.02 if field == "followers" else 0.10,
                    absolute=absolute,
                )
                stats[f"{tier}_accuracy"][0] += correct
                stats[f"{tier}_accuracy"][1] += 1
                verdicts[tier] = {
                    "correct": correct,
                    "reference": truth,
                    "as_of": matched[0].as_of,
                }
                if tier == "consensus":
                    verdicts[tier]["source_arms"] = matched[0].source_arms
            fields.append(
                {
                    "field": key,
                    "value": value,
                    "as_of": observed or None,
                    "truth": verdicts,
                }
            )
    return (
        {f"spacing_{key}": value for key, value in stats.items()}
        if spacing
        else dict(stats)
    ), fields


def _title_matches(title, terms):
    words = " ".join(re.findall(r"\w+", title.casefold()))
    return any(
        f" {term} " in f" {words} "
        for label in terms
        if (term := " ".join(re.findall(r"\w+", label.casefold())))
    )


def _provider(url):
    host = urlsplit(url).netloc.lower()
    return next(
        (name for name, hosts in _JOB_HOSTS.items() if host in hosts),
        None,
    )


def _period(value):
    return {
        "hourly": "hour",
        "daily": "day",
        "weekly": "week",
        "monthly": "month",
        "yearly": "year",
    }.get(value, value)


def _pay_correct(job, claims):
    floor, currency, period = (
        unique_value(claims[field])
        for field in ("pay_min", "pay_currency", "pay_period")
    )
    annual_usd = unique_value(claims["annual_pay_min_usd"])
    if annual_usd is not None:
        if floor is not None and (floor, currency, _period(period)) != (
            annual_usd,
            "USD",
            "year",
        ):
            return False
        floor, currency, period = annual_usd, "USD", "year"
    comparable = [
        row["min"]
        for row in job["salary_ranges"]
        if (row["currency"], _period(row["interval"])) == (currency, _period(period))
    ]
    return bool(comparable) and floor == min(comparable)


def score_org_signals(cell, records, refs):
    boards = {
        ref.field.removesuffix(".jobs"): ref.value
        for ref in refs
        if ref.tier == "first_party"
        and ref.field.endswith(".jobs")
        and isinstance(ref.value, list)
    }
    if not boards:
        return {}, {"reason": "first_party_job_board_unavailable"}
    terms = (*cell.persona_values("skills"), *cell.persona_values("themes"))
    jobs = {}
    for provider, listings in boards.items():
        # Join through the board's listing ID, which is stable across official host aliases.
        for job in listings:
            url = _job_url(job.get("url"), cell.org)
            if url and job.get("title") and _title_matches(job["title"], terms):
                jobs[provider, url.rsplit("/", 1)[-1]] = job
    claims = defaultdict(lambda: defaultdict(list))
    nominated = set()
    for row in records:
        url, field = row["source_url"], row["field"]
        if (provider := _provider(url)) not in boards:
            continue
        key = provider, url.rsplit("/", 1)[-1]
        claims[key][field].append(row["value"])
        if field in {"opening", "role_title"}:
            nominated.add(key)
    correct = set(jobs) & nominated
    pay = [key for key in jobs if jobs[key].get("salary_ranges")]
    experience = [
        key for key in jobs if jobs[key].get("experience_years_min") is not None
    ]
    return {
        "recall": [len(correct), len(jobs)],
        "precision": [len(correct), len(nominated)],
        "pay_floor_accuracy": [
            sum(key in correct and _pay_correct(jobs[key], claims[key]) for key in pay),
            len(pay),
        ],
        "experience_floor_accuracy": [
            sum(
                key in correct
                and unique_value(
                    claims[key]["experience_years_min"]
                    + claims[key]["experience_years"]
                )
                == jobs[key]["experience_years_min"]
                for key in experience
            ),
            len(experience),
        ],
    }, {"captured_boards": sorted(boards)}


def estimate(pairs, seed):
    """Resample whole cells so answers from the same subject stay together."""
    top, bottom = map(sum, zip(*pairs)) if pairs else (0, 0)
    if not bottom:
        return {"value": None, "ci95": None, "numerator": top, "denominator": bottom}
    if all(denominator == pairs[0][1] for _, denominator in pairs):
        bounds = [
            value / bottom for value in bootstrap_ci([num for num, _ in pairs], seed)
        ]
    else:
        rng = random.Random(seed)
        sampled = []
        for _ in range(BOOTSTRAP):
            num, den = map(sum, zip(*rng.choices(pairs, k=len(pairs))))
            if den:
                sampled.append(num / den)
        sampled.sort()
        bounds = (
            [
                sampled[int(0.025 * len(sampled))],
                sampled[max(0, int(0.975 * len(sampled)) - 1)],
            ]
            if sampled
            else [top / bottom, top / bottom]
        )
    return {
        "value": top / bottom,
        "ci95": bounds,
        "numerator": top,
        "denominator": bottom,
    }
