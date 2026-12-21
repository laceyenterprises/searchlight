"""Offline fixtures for posting gaps, sample recall and comparisons."""

from datetime import date, datetime, timedelta
from json import dumps
from types import SimpleNamespace

import pytest

from sew.persona import artifacts, grade_scores, spacing
from sew.persona.arms import records
from sew.persona.grade import _spacing_references
from sew.persona.growth import growth_summary
from sew.persona.pack import _metric_data, _post_recall
from sew.persona.policy import Creator, OptOuts, PublicAccount
from sew.persona.run import Cell
from sew.persona.truth import TruthValue
from sew.providers import CredentialResolver

DAY = date(2026, 12, 20)
PROFILE = "https://example.com/voice-a"


@pytest.fixture
def links(monkeypatch):
    def post_link(url):
        if url.startswith(f"{PROFILE}/"):
            return "x", "voice-a", url
        return None

    for module in (records, grade_scores, spacing):
        monkeypatch.setattr(module, "post_link", post_link)
    monkeypatch.setattr(
        grade_scores,
        "profile",
        lambda url: ("x", "voice-a", url) if url == PROFILE else None,
    )


def observations(ages, arm="fixture.a"):
    return [
        {
            "field": "post",
            "value": True,
            "source_url": f"{PROFILE}/{age}",
            "as_of": (DAY - timedelta(days=age)).isoformat(),
            "source_arms": [arm],
        }
        for age in ages
    ]


def sample(posts):
    return {str(index): (post, []) for index, post in enumerate(posts)}


def test_bad_post_timestamp_keeps_dated_post():
    cell = Cell(
        "metrics",
        "voice-a",
        (),
        creator=Creator("voice-a", "fixture", True, (PublicAccount("x", "fixture"),)),
    )
    evidence = {
        "task": "metrics",
        "persona_or_subject": "voice-a",
        "field": "post",
        "value": True,
        "source_url": "https://x.com/fixture/status/101",
        "as_of": "2026-12-01",
        "published_at": "invalid",
        "time_precision": "minute",
    }
    credentials = artifacts.StudyCredentials(CredentialResolver(environ={}), ())
    row = artifacts.project(evidence, cell, "fixture.arm", DAY, credentials, OptOuts())
    assert row["as_of"] == "2026-12-01"
    assert row["time_precision"] == "day"
    assert row["published_at"] is None


def test_day_spacing_uses_complete_weeks_and_window(links):
    posts = observations([91, 90, 29, 21, 14, 7, 1, 0])
    values = grade_scores.metric_rows(posts, DAY)
    spacing_values = {
        key.split(".")[1]: items[0]["value"] for key, items in values.items() if items
    }
    assert spacing_values == {
        "median_gap_days": 7,
        "max_gap_days": 61,
        "gap_cv": pytest.approx(1.2140032177),
        "active_week_share": 4 / 12,
        "long_gap_share": 2 / 5,
        "spacing_posts": 6,
        "spacing_window_days": 90,
        "posts_per_week": 1.25,
    }
    assert values["x.gap_cv"][0]["source_arms"] == ("fixture.a",)


@pytest.mark.parametrize(
    ("ages", "span", "share"),
    [(range(1, 65, 7), 64, 1.0), ([1, 8, 15, 16, 29], 29, 0.75)],
)
def test_partial_spacing_uses_observed_weeks_and_span(ages, span, share, links):
    rows = {
        row[2]: row[3] for row in _metric_data("voice-a", "x", observations(ages), DAY)
    }
    assert rows["active_week_share"] == share
    assert rows["spacing_window_days"] == span
    assert rows["spacing_posts"] == len(ages)


def test_minute_precision_and_burst_threshold(links):
    raw = records.Evidence(
        "metrics", "voice-a", DAY, "fixture.a", OptOuts(), PublicAccount("x", "voice-a")
    )
    posts = raw.posts(
        [
            {
                "source_url": f"{PROFILE}/1",
                "is_repost": False,
                "is_quote": False,
                "published_on": "2026-12-09T23:45:59-02:00",
            },
            {
                "source_url": f"{PROFILE}/2",
                "is_repost": False,
                "is_quote": False,
                "published_on": "2026-12-11",
            },
        ]
    ).records
    assert (posts[0].as_of, posts[0].published_at, posts[0].time_precision) == (
        "2026-12-09",
        "2026-12-10T01:45+00:00",
        "minute",
    )
    assert (posts[1].published_at, posts[1].time_precision) == (None, "day")
    times = [
        datetime.fromisoformat(value)
        for value in (
            "2026-11-10T12:00+00:00",
            "2026-11-10T18:00+00:00",
            "2026-11-11T00:00+00:00",
            "2026-11-11T06:00+00:00",
            "2026-11-11T18:00+00:00",
            "2026-12-10T12:00+00:00",
        )
    ]
    timed = [
        spacing.Post(f"{PROFILE}/{i}", time.date(), time)
        for i, time in enumerate(times)
    ]
    assert spacing.spacing_metrics(sample(timed), DAY)["median_gap_days"] == 0.25
    assert spacing.spacing_metrics(sample(timed), DAY)["burst_share"] == 3 / 5
    timed[-1] = spacing.Post(timed[-1].url, timed[-1].date)
    assert spacing.spacing_metrics(sample(timed), DAY)["burst_share"] == 3 / 4
    timed[0] = spacing.Post(timed[0].url, timed[0].date)
    assert "burst_share" not in spacing.spacing_metrics(sample(timed), DAY)


@pytest.mark.parametrize(
    "ages", [[45, 20, 14, 7], [25, 21, 14, 7, 1], [28, 22, 15, 8, 1], [90, 22, 15, 8]]
)
def test_short_or_sparse_samples_omit_spacing(ages, links):
    indexed = grade_scores.metric_rows(observations(ages), DAY)
    assert not any(f"x.{name}" in indexed for name in spacing.SPACING_FIELDS)


def test_post_recall_measures_phantom_gap_and_pack_marks_incomplete(links):
    ages = [50, 42, 34, 26, 18, 10, 2]
    full = observations(ages, "fixture.a")
    missing_one = observations([age for age in ages if age != 34], "fixture.b")
    missing_two = observations(
        [age for age in ages if age not in {34, 26}], "fixture.c"
    )
    cell = SimpleNamespace(
        subject="voice-a",
        creator=SimpleNamespace(accounts=(PublicAccount("x", "voice-a"),)),
    )
    arms = {
        arm: ({}, rows)
        for arm, rows in zip(
            ("fixture.a", "fixture.b", "fixture.c"), (full, missing_one, missing_two)
        )
    }
    _, recall = _spacing_references(cell, arms, [], DAY, lambda _: True)
    assert recall["fixture.b"]["x"] == {"value": 6 / 7, "basis": "arm_union"}
    assert recall["fixture.c"]["x"]["value"] == 5 / 7
    assert grade_scores.metric_rows(full, DAY)["x.max_gap_days"][0]["value"] == 8
    assert (
        grade_scores.metric_rows(missing_one, DAY)["x.max_gap_days"][0]["value"] == 16
    )
    chosen = spacing.post_samples(missing_two)["x"]
    assert _post_recall(chosen, missing_two, "x", DAY) is None
    assert any(
        row[5] == "recall_unmeasured"
        for row in _metric_data("voice-a", "x", missing_two, DAY)
    )
    measured = _post_recall(chosen, full + missing_two, "x", DAY)
    pack_rows = {
        row[2]: row
        for row in _metric_data("voice-a", "x", missing_two, DAY, recall=measured)
    }
    assert pack_rows["max_gap_days"][3:6] == (24, DAY.isoformat(), "incomplete_sample")
    assert pack_rows["posts_per_week"][5] == "unverified"
    truth = TruthValue(
        "voice-a",
        "x.posts",
        [
            {"source_url": row["source_url"], "published_on": row["as_of"]}
            for row in missing_one
        ],
        DAY.isoformat(),
        PROFILE,
        "first_party",
    )
    refs, recall = _spacing_references(cell, arms, [truth], DAY, lambda _: True)
    assert recall["fixture.b"]["x"] == {"value": 1, "basis": "first_party"}
    assert recall["fixture.c"]["x"]["value"] == 5 / 6
    _, fields = grade_scores.score_metrics(
        cell,
        "fixture.a",
        grade_scores.metric_rows(full, DAY),
        refs,
        {},
        DAY,
        spacing=True,
    )
    maximum = next(field for field in fields if field["field"] == "x.max_gap_days")
    assert maximum["truth"]["first_party"]["correct"] is False


def test_gap_buckets_pool_within_voices_and_exclude_young_posts():
    results = []
    for index, scale in enumerate((1, 10, 100)):
        posts = [
            spacing.Post(
                f"{PROFILE}/{i}",
                DAY - timedelta(days=age),
                None,
                total * scale,
                0,
                total * scale * 2,
            )
            for i, (age, total) in enumerate(
                zip((40, 32, 28, 26, 25, 25, 1), (10, 10, 20, 20, 30, 30, 10000))
            )
        ]
        results.extend(spacing.compare_posts(f"voice-{index:02d}", "x", posts, DAY))
        assert not spacing.compare_posts("creator-b", "x", posts[3:], DAY)
    assert len(results) == 18
    assert len([row for row, _, _ in results if row.gap_before_days is None]) == 3
    table = {row["bucket"]: row for row in spacing.bucket_table(results)}
    assert list(table) == list(spacing.BUCKETS)
    assert table["same day"] == {
        "bucket": "same day",
        "posts": 3,
        "voices": 3,
        "engagement": {"median": 1.5, "ci95": [1.5, 1.5]},
        "views": {"median": 1.5, "ci95": [1.5, 1.5]},
    }
    assert table["more than 7 days"]["engagement"]["median"] == 0.5
    assert spacing.bucket_table(results[:12])[0]["views"] is None


def test_growth_correlations_use_ties_and_panel_thresholds():
    rows = [
        (
            "10k_to_100k" if i < 5 else "100k_to_1m",
            (
                f"voice-{i:02d}",
                "x",
                90,
                i // 2,
                7 - i // 2,
                i // 2,
                1,
                None,
                "yes",
            ),
        )
        for i in range(8)
    ]
    results = growth_summary(rows, ("10k_to_100k", "100k_to_1m"))
    assert [(group, field, n, rho) for group, field, n, rho, _, _ in results] == [
        ("All voices", "gap_cv", 8, 1),
        ("All voices", "posts_per_week", 8, -1),
        ("10k_to_100k", "gap_cv", 5, 1),
        ("10k_to_100k", "posts_per_week", 5, -1),
    ]


def test_legacy_date_only_artifact_preserves_existing_values_and_scores(links):
    posts = observations([40, 24, 18, 12, 6, 1])
    rows = posts + [
        {
            "source_url": PROFILE,
            "field": "followers",
            "value": 10000,
            "as_of": DAY.isoformat(),
            "source_arms": ["fixture.a"],
        }
    ]
    for post in posts:
        rows.extend(
            {**post, "as_of": DAY.isoformat(), "field": field, "value": count}
            for field, count in (("reactions", 18), ("comments", 2))
        )
    indexed = grade_scores.metric_rows(rows, DAY)
    legacy = {
        key: indexed[f"x.{key}"][0]["value"] for key in grade_scores.METRIC_FIELDS
    }
    assert dumps(legacy, sort_keys=True) == (
        '{"engagement_rate": 0.002, "followers": 10000, "median_comments": 2, '
        '"median_reactions": 18, "posts_per_week": 1.25}'
    )
    cell = SimpleNamespace(
        subject="voice-a",
        creator=SimpleNamespace(accounts=(PublicAccount("x", "voice-a"),)),
    )
    stats, _ = grade_scores.score_metrics(cell, "fixture.a", indexed, [], {}, DAY)
    assert dumps(stats, sort_keys=True) == (
        '{"consensus_coverage": [0, 5], "field_coverage": [5, 5], "first_party_coverage": [0, 5], '
        '"public_page_coverage": [0, 5], "staleness_days": [0, 5]}'
    )
