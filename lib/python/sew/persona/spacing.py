"""Posting intervals, sample recall and within-voice comparisons."""

from collections import defaultdict
from dataclasses import astuple, dataclass
from datetime import date, datetime
from math import floor
from statistics import median, pstdev

from ..insight.report import bootstrap_ci, percentile_ci, question_resamples
from .arms.records import post_link, publication

WINDOW_DAYS = 90
MIN_RECALL = 0.8
SPACING_TOLERANCES = {
    "median_gap_days": (0.5, 0.25),
    "gap_cv": (0.15, 0),
    "max_gap_days": (1, 0.25),
    "active_week_share": (0.10, 0),
    "long_gap_share": (0.10, 0),
    "burst_share": (0.10, 0),
}
SPACING_FIELDS = (*SPACING_TOLERANCES, "spacing_posts", "spacing_window_days")
CAVEAT = (
    "observational; a voice's spacing, topics and formats change together; recent posts only; "
    "reach is public only where the platform shows view counts"
)
BUCKETS = ("same day", "next day", "2–3 days", "4–7 days", "more than 7 days")
BURST_BUCKET = "<12 hours"
SEED = 190


@dataclass(frozen=True)
class Post:
    url: str
    date: date
    timestamp: datetime | None = None
    reactions: int | None = None
    comments: int | None = None
    views: int | None = None

    @property
    def published(self):
        return (
            self.timestamp.isoformat(timespec="minutes")
            if self.timestamp
            else self.date.isoformat()
        )


@dataclass(frozen=True)
class SpacingRow:
    voice_id: str
    platform: str
    post_url: str
    published: str
    time_precision: str
    gap_before_days: float | None
    reactions: int | None
    comments: int | None
    views: int | None
    relative_engagement: float | None
    relative_views: float | None


POST_HEADERS = tuple(SpacingRow.__dataclass_fields__)


def _single(values):
    values = set(values)
    return next(iter(values)) if len(values) == 1 else None


def post_samples(records):
    """Index distinct original posts, keeping conflicting evidence out of the sample."""
    indexed = defaultdict(list)
    for row in records:
        if row["field"] in {"post", "reactions", "comments", "views"} and (
            link := post_link(row["source_url"])
        ):
            platform, _, url = link
            key = url.rsplit("/", 1)[-1] if platform == "x" else url
            indexed[platform, key].append(row)
    platforms = defaultdict(dict)
    for (platform, key), rows in indexed.items():
        own = [row for row in rows if row["field"] == "post" and row["value"] is True]
        published = _single(row["as_of"] for row in own if row["as_of"])
        timed = _single(row["published_at"] for row in own if row.get("published_at"))
        timestamp = datetime.fromisoformat(timed) if timed else None
        if not (published or timestamp):
            continue
        counts = {}
        for field in ("reactions", "comments", "views"):
            candidates = [row for row in rows if row["field"] == field]
            observed = max((row["as_of"] or "" for row in candidates), default="")
            counts[field] = _single(
                row["value"] for row in candidates if (row["as_of"] or "") == observed
            )
        post = Post(
            min(row["source_url"] for row in own),
            timestamp.date() if timestamp else date.fromisoformat(published),
            timestamp,
            **counts,
        )
        platforms[platform][key] = post, own
    return platforms


def ordered(posts):
    return sorted(posts, key=lambda post: (post.date, post.published, post.url))


def in_window(post, day):
    return 1 <= (day - post.date).days <= WINDOW_DAYS


def window_keys(sample, day):
    return {key for key, (post, _) in sample.items() if in_window(post, day)}


def gap_between(before, after):
    if before.timestamp is not None and after.timestamp is not None:
        return (after.timestamp - before.timestamp).total_seconds() / 86400, True
    return (after.date - before.date).days, False


def spacing_metrics(sample, day):
    posts = ordered(post for post, _ in sample.values() if post.date <= day)
    window = [post for post in posts if in_window(post, day)]
    if len(window) < 5:
        return {}
    oldest_age = (day - posts[0].date).days
    observed_days = min(WINDOW_DAYS, oldest_age)
    # Complete blocks exclude the oldest post's day.
    weeks = min(WINDOW_DAYS, oldest_age - 1) // 7
    if weeks < 4:
        return {}
    pairs = [gap_between(a, b) for a, b in zip(window, window[1:])]
    gaps = [gap for gap, _ in pairs]
    timed = [gap for gap, minute in pairs if minute]
    # The first block spans ages 1 through 7, inclusive.
    active = {((day - post.date).days - 1) // 7 for post in window}
    mean = sum(gaps) / len(gaps)
    typical = median(gaps)
    metrics = {
        "median_gap_days": typical if timed else floor(typical + 0.5),
        "gap_cv": pstdev(gaps) / mean if mean else 0.0,
        "max_gap_days": max(gaps),
        "active_week_share": len(active & set(range(weeks))) / weeks,
        "long_gap_share": sum(gap > 7 for gap in gaps) / len(gaps),
        "spacing_posts": len(window),
        "spacing_window_days": observed_days,
    }
    if len(timed) / len(gaps) >= 0.8:
        metrics["burst_share"] = sum(gap < 0.5 for gap in timed) / len(timed)
    return metrics


def truth_samples(refs, day, source_allowed):
    samples = {}
    for ref in refs:
        if not ref.field.endswith(".posts") or not isinstance(ref.value, list):
            continue
        platform = ref.field.split(".")[0]
        records = []
        for post in ref.value:
            if not isinstance(post, dict) or any(
                post.get(key)
                for key in (
                    "is_repost",
                    "is_quote",
                    "is_reply",
                    "repost_of",
                    "in_reply_to",
                )
            ):
                continue
            url = post.get("source_url") or post.get("url")
            link = post_link(url)
            published = publication(
                post.get("published_on")
                or post.get("published_at")
                or post.get("as_of")
            )
            if link and link[0] == platform and published and source_allowed(url):
                as_of, timestamp = published
                if as_of <= day.isoformat():
                    records.append(
                        {
                            "source_url": url,
                            "field": "post",
                            "value": True,
                            "as_of": as_of,
                            "published_at": timestamp,
                        }
                    )
        if records or not ref.value:
            sample = post_samples(records).get(platform, {})
            key = platform, ref.tier
            samples.setdefault(key, {}).update(sample)
    return samples


def sample_recall(sample, reference, day):
    return (
        len(window_keys(sample, day) & reference) / len(reference)
        if reference
        else None
    )


def compare_posts(voice, platform, posts, day):
    eligible = ordered(
        post for post in posts if 7 <= (day - post.date).days <= WINDOW_DAYS
    )
    if len(eligible) < 5:
        return []
    totals = [
        post.reactions + post.comments
        if post.reactions is not None and post.comments is not None
        else None
        for post in eligible
    ]
    engagements = [value for value in totals if value is not None]
    views = [post.views for post in eligible if post.views is not None]
    typical = median(engagements) if engagements else None
    typical_views = median(views) if views else None
    results = []
    for index, (post, total) in enumerate(zip(eligible, totals)):
        gap, minute, bucket = None, False, None
        if index:
            before = eligible[index - 1]
            gap, minute = gap_between(before, post)
            days = (post.date - before.date).days
            bucket = next(
                (label for limit, label in zip((0, 1, 3, 7), BUCKETS) if days <= limit),
                BUCKETS[-1],
            )
        results.append(
            (
                SpacingRow(
                    voice,
                    platform,
                    post.url,
                    post.published,
                    "minute" if post.timestamp else "day",
                    gap,
                    post.reactions,
                    post.comments,
                    post.views,
                    total / typical if total is not None and typical else None,
                    post.views / typical_views
                    if post.views is not None and typical_views
                    else None,
                ),
                bucket,
                minute,
            )
        )
    return results


def _median_ci(groups):
    if not groups:
        return None
    value = median(item for group in groups for item in group)
    if len(groups) == 1 and len(groups[0]) == 1:
        interval = bootstrap_ci([value], SEED)
    else:
        if len(groups) == 1:
            groups = [(item,) for item in groups[0]]
        interval = percentile_ci(
            [
                median(item for group in sample for item in group)
                for sample in question_resamples(groups, SEED)
            ]
        )
    return {"median": value, "ci95": list(interval)}


def bucket_table(results, *, min_view_voices=3):
    buckets = {name: [] for name in BUCKETS}
    for row, bucket, minute in results:
        if bucket is not None:
            buckets[bucket].append(row)
        if minute:
            short = buckets.setdefault(BURST_BUCKET, [])
            if row.gap_before_days < 0.5:
                short.append(row)
    table = []
    for name, rows in buckets.items():
        engagement, views = defaultdict(list), defaultdict(list)
        for row in rows:
            if row.relative_engagement is not None:
                engagement[row.voice_id].append(row.relative_engagement)
            if row.relative_views is not None:
                views[row.voice_id].append(row.relative_views)
        table.append(
            {
                "bucket": name,
                "posts": len(rows),
                "voices": len({row.voice_id for row in rows}),
                "engagement": _median_ci(list(engagement.values())),
                "views": _median_ci(list(views.values()))
                if len(views) >= min_view_voices
                else None,
            }
        )
    return table


def table_rows(table):
    for row in table:
        yield (
            row["bucket"],
            row["posts"],
            row["voices"],
            *(
                "—"
                if (measure := row[field]) is None
                else f"{measure['median']:.3f} ({measure['ci95'][0]:.3f}–{measure['ci95'][1]:.3f})"
                for field in ("engagement", "views")
            ),
        )


def markdown_table(table, *, reach="views"):
    lines = [
        f"| Gap before post | Posts | Voices | Relative engagement (95% CI) | Relative {reach} (95% CI) |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    lines.extend("| " + " | ".join(map(str, row)) + " |" for row in table_rows(table))
    return "\n".join(lines)


def post_csv_rows(results):
    return [astuple(row) for row, _, _ in results]
