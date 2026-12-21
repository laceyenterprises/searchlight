"""Render the public projection of a research session in portable local files."""

from collections import Counter, defaultdict
import csv
from html import escape
import json
import re
from statistics import median
from urllib.parse import urlsplit

import yaml

from .arms.records import post_link
from .arms.structured import METHOD_VERSION
from .artifacts import unsafe_text
from .grade import FOLLOWER_TIERS
from .grade_scores import field_answer, metric_rows, unique_value
from .policy import OptOuts, _name_key
from .spacing import (
    CAVEAT,
    MIN_RECALL,
    POST_HEADERS,
    SPACING_FIELDS,
    bucket_table,
    compare_posts,
    post_csv_rows,
    post_samples,
    sample_recall,
    table_rows,
    window_keys,
)

_HEADERS = ("voice_id", "voice", "tier", "platform", "handle", "profile_url")
_METRICS = (
    "voice_id",
    "platform",
    "metric",
    "value",
    "as_of",
    "truth_tier",
    "source_urls",
    "source_arms",
)
_FILES = {
    "voices.csv": "Voices CSV",
    "metrics.csv": "Metrics CSV",
    "spacing.csv": "Spacing CSV",
    "content.md": "Content notes",
    "places.md": "Places notes",
    "signals.md": "Organization signals",
    "README.md": "Pack guide",
    "recipe.yaml": "Recipe",
}
_STYLE = """
html { color-scheme: light dark; }
body { margin: 0; font: 1rem/1.55 system-ui, sans-serif; }
main { max-width: 68rem; margin: auto; padding: clamp(1rem, 4vw, 2.5rem); }
h1, h2, h3 { line-height: 1.2; }
nav { display: flex; flex-wrap: wrap; gap: .5rem 1rem; }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 26rem), 1fr)); gap: 1rem; }
section { min-width: 0; border: 1px solid currentColor; border-radius: .5rem; padding: 1rem; overflow-wrap: anywhere; }
section h2 { margin-top: 0; }
ul { padding-inline-start: 1.25rem; }
li + li, details + details { margin-block-start: .5rem; }
summary { cursor: pointer; }
"""


def _write_csv(path, header, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(header)
        writer.writerows(
            tuple(
                "'" + value
                if isinstance(value, str)
                and value.lstrip().startswith(("=", "+", "-", "@"))
                else value
                for value in row
            )
            for row in rows
        )


def _metric_data(voice_id, platform, records, day, *, recall=None):
    spacing_tier = "unverified"
    if recall is None:
        spacing_tier = "recall_unmeasured"
    elif recall < MIN_RECALL:
        spacing_tier = "incomplete_sample"
    for key, rows in sorted(metric_rows(records, day).items()):
        answer, observed = field_answer(voice_id, key, "research", rows)
        if answer.value is None:
            continue
        urls = {
            url
            for row in rows
            if (row["as_of"] or "") == observed
            for url in (row.get("source_urls") or [row["source_url"]])
        }
        field = key.split(".", 1)[1]
        yield (
            voice_id,
            platform,
            field,
            answer.value,
            observed or "undated",
            spacing_tier if field in SPACING_FIELDS else "unverified",
            sorted(urls),
            answer.source_arms or (),
        )


def _post_recall(sample, comparison, platform, day):
    by_arm = defaultdict(list)
    for row in comparison:
        for arm in row["source_arms"]:
            by_arm[arm].append(row)
    samples = [
        window_keys(post_samples(rows).get(platform, {}), day)
        for rows in by_arm.values()
    ]
    observed = [keys for keys in samples if keys]
    if len(observed) < 2:
        return None
    reference = window_keys(sample, day).union(*observed)
    return sample_recall(sample, reference, day)


def _spacing_html(results):
    header = (
        "Gap before post",
        "Posts",
        "Voices",
        "Relative engagement (95% CI)",
        "Relative views (95% CI)",
    )
    table = (
        "<thead><tr>"
        + "".join(f"<th>{label}</th>" for label in header)
        + "</tr></thead>"
    )
    rows = "".join(
        "<tr>" + "".join(f"<td>{escape(str(value))}</td>" for value in row) + "</tr>"
        for row in table_rows(bucket_table(results))
    )
    return f"<p>{escape(CAVEAT)}</p><table>{table}<tbody>{rows}</tbody></table>"


def _content(rows):
    evidence = {
        (f"{_label(row['field'])} · {row['value']}", row["source_url"])
        for row in rows
        if row["field"] in {"theme", "format"}
    }
    posts = defaultdict(lambda: defaultdict(set))
    urls = defaultdict(set)
    for row in rows:
        source = row["source_url"]
        if row["field"] == "above_median_post":
            evidence.add(("Above own median (source observation)", source))
        post = post_link(source)
        if post and row["field"] in {"post", "reactions", "comments"}:
            key = (post[0], source.rsplit("/", 1)[-1] if post[0] == "x" else post[2])
            posts[key][row["field"]].add(row["value"])
            urls[key].add(source)
    sample = {}
    originals = [key for key, fields in posts.items() if fields["post"] == {True}]
    for key in originals:
        reactions, comments = (
            unique_value(posts[key][field]) for field in ("reactions", "comments")
        )
        if reactions is not None and comments is not None:
            sample[key] = reactions + comments
    if len(sample) >= 2 and len(sample) == len(originals):
        typical = median(sample.values())
        for key, engagement in sample.items():
            if engagement > typical:
                evidence.add(
                    (
                        "Above own median (original post sample)",
                        min(urls[key]),
                    )
                )
    return sorted(evidence, key=lambda item: (item[0], item[1] or ""))


def _label(field):
    return field.replace("_", " ").capitalize()


def _observations(rows):
    entries = set()
    for row in rows:
        field, value, source = (row[key] for key in ("field", "value", "source_url"))
        if value is True:
            name = f"{_label(field)} · {urlsplit(source).path.strip('/')}"
        else:
            name = f"{_label(field)} · {value}"
        if type(value) in (int, float):
            name += f" ({row['as_of'] or 'undated'}, unverified)"
        entries.add((name, source))
    return sorted(entries)


def _markdown_text(value):
    return re.sub(r"([\\`*_[\]<>#])", r"\\\1", escape(value, quote=False))


def _markdown(path, title, sections):
    lines = [f"# {title}"]
    for heading, entries in sections:
        lines.extend(("", f"## {_markdown_text(heading)}", ""))
        lines.extend(
            f"- {_markdown_text(label)}" + (f" · [Source]({url})" if url else "")
            for label, url in entries
        )
        if not entries:
            lines.append("No public evidence available.")
    if not sections:
        lines.extend(("", "No public evidence available."))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _html_list(items):
    if not items:
        return "<p>No public evidence available.</p>"
    return "<ul>" + "".join(items) + "</ul>"


def _html_sections(sections):
    if not sections:
        return _html_list([])
    return "".join(
        f"<h3>{escape(title)}</h3>"
        + _html_list(
            [
                f"<li>{escape(label)}"
                + (f' · <a href="{escape(url)}">Source</a>' if url else "")
                + "</li>"
                for label, url in entries
            ]
        )
        for title, entries in sections
    )


def _html_voices(voices, metrics):
    indexed = defaultdict(list)
    for voice_id, _, metric, value, observed, tier, urls, _ in metrics:
        links = ", ".join(
            f'<a href="{escape(url)}">Source {i}</a>' for i, url in enumerate(urls, 1)
        )
        indexed[voice_id].append(
            f"<li>{_label(metric)} · {value} · {observed} · {tier} · {links}</li>"
        )
    return "".join(
        f"<details><summary>{escape(name)} · {escape(tier)}</summary>"
        + (f'<p><a href="{escape(url)}">Public profile</a></p>' if url else "")
        + _html_list(indexed[voice_id])
        + "</details>"
        for voice_id, name, tier, _, _, url in voices
    ) or _html_list([])


def _html(path, persona, run_line, cards):
    links = "".join(f'<a href="{name}">{label}</a>' for name, label in _FILES.items())
    sections = "".join(
        f"<section><h2>{title}</h2>{body}</section>" for title, body in cards
    )
    path.write_text(
        '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{escape(persona)} research pack</title><style>{_STYLE}</style></head>"
        f"<body><main><h1>{escape(persona)} research pack</h1><p>{escape(run_line)}</p>"
        f'<nav aria-label="Pack files">{links}</nav><hr><div class="grid">{sections}</div></main></body></html>\n',
        encoding="utf-8",
    )


def _private_optouts(optouts, voices):
    return OptOuts(
        optouts.handles | {voice.account.handle for voice in voices if not voice.named},
        optouts.accounts,
        optouts.names
        | {
            key
            for voice in voices
            if not voice.named
            for name in voice.names
            if (key := _name_key(name))
        },
    )


def write_pack(directory, persona, runner, voices, places, signals, finished_on):
    directory.mkdir()
    day, recipe = runner.plan.day, runner.recipe
    private = _private_optouts(runner.plan.optouts, voices)

    def safe(value):
        return not unsafe_text(value, runner.credentials, private)

    def visible(rows):
        return [
            row
            for row in rows
            if safe(row["source_url"])
            and (not isinstance(row["value"], str) or safe(row["value"]))
        ]

    voice_rows, metrics, content, spacing = [], [], [], []
    for index, voice in enumerate(voices, 1):
        platform, handle, url = (
            voice.account.platform,
            voice.account.handle,
            voice.account.public_url,
        )
        voice_id = f"voice-{index:02d}"
        count = min(
            (
                row["value"]
                for row in voice.counts + voice.comparison_records
                if row["field"] == "followers"
            ),
            default=None,
        )
        tier = next(
            (
                name
                for floor, name in FOLLOWER_TIERS
                if count is not None and count >= floor
            ),
            "unknown",
        )
        if voice.named and safe(url):
            label = next(
                (name for name in voice.names if safe(name)), f"{handle} ({platform})"
            )
            voice_rows.append((voice_id, label, tier, platform, handle, url))
            records = visible(voice.counts + voice.metrics)
            sample = post_samples(records).get(platform, {})
            recall = _post_recall(
                sample, visible(voice.comparison_records), platform, finished_on
            )
            metrics.extend(
                _metric_data(voice_id, platform, records, finished_on, recall=recall)
            )
            spacing.extend(
                compare_posts(
                    voice_id,
                    platform,
                    (post for post, _ in sample.values()),
                    finished_on,
                )
            )
            content.append((label, _content(visible(voice.content))))
        else:
            voice_rows.append((voice_id, voice_id, tier, "", "", ""))
    _write_csv(directory / "voices.csv", _HEADERS, voice_rows)
    _write_csv(directory / "spacing.csv", POST_HEADERS, post_csv_rows(spacing))
    _write_csv(
        directory / "metrics.csv",
        _METRICS,
        [(*row[:6], " ".join(row[6]), " ".join(row[7])) for row in metrics],
    )
    sections = {
        "Content": ("content.md", content),
        "Places": (
            "places.md",
            [("Communities and conversations", _observations(visible(places)))],
        ),
        "Organization signals": (
            "signals.md",
            [
                (org, _observations(visible(rows)))
                for org, rows in signals.items()
                if safe(org)
            ],
        ),
    }
    for title, (file, groups) in sections.items():
        _markdown(directory / file, title, groups)
    (directory / "measurement.json").write_text(
        json.dumps(
            {
                "max_usd": str(runner.cap),
                "method_version": METHOD_VERSION,
                "themes": [theme for theme in persona.themes if safe(theme)],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    persona = persona.id if safe(persona.id) else "Persona"
    observed = str(day) if day == finished_on else f"{day} to {finished_on}"
    run_line = f"Observed {observed} UTC · {recipe.name} ({recipe.from_study or 'seed recipe'}) · ${runner.ledger.total():f} committed of ${runner.cap:f}"
    _html(
        directory / "pack.html",
        persona,
        run_line,
        [
            ("Voices and metrics", _html_voices(voice_rows, metrics)),
            ("Spacing", _spacing_html(spacing)),
            *(
                (title, _html_sections(groups))
                for title, (_, groups) in sections.items()
            ),
        ],
    )
    (directory / "recipe.yaml").write_text(
        yaml.safe_dump(recipe.document(), sort_keys=False), encoding="utf-8"
    )
    statuses = Counter(
        outcome["status"]
        for outcomes in runner.outcomes.values()
        for outcome in outcomes
    )
    status_line = ", ".join(
        f"{n} {status.replace('_', ' ')}" for status, n in sorted(statuses.items())
    )
    comparison = Counter(outcome["status"] for outcome in runner.comparison_outcomes)
    comparison_line = ", ".join(
        f"{n} {status.replace('_', ' ')}" for status, n in sorted(comparison.items())
    )
    (directory / "README.md").write_text(
        f"# {_markdown_text(persona)} research pack\n\n{run_line}\n\n"
        f"[Open the pack](pack.html). Selected recipe SHA-256 `{recipe.digest}`. "
        "The saved recipe includes the resolved steps and their study provenance.\n\n"
        f"Arm outcomes · {status_line or 'none'}. "
        + (
            f"Post recall comparison outcomes · {comparison_line}. "
            if comparison_line
            else ""
        )
        + "Committed spend includes unresolved reservations. "
        + (
            "A provider reported a charge above its reserved limit. Further paid calls were blocked. "
            if runner.ledger.overrun
            else ""
        )
        + "Metrics are vendor observations or derived from a vendor sample. The `unverified` tier indicates no independent truth was collected. "
        "`undated` indicates that the source supplied no observation date. Sample medians use reactions and comments on original posts. "
        "Target organization IDs are used as public job-board slugs. Recurring asks are listed per cited opening.\n\n"
        "`incomplete_sample` marks spacing estimates with post recall below 80% against available recipe arms. "
        "`recall_unmeasured` means fewer than two arms supplied posts in the recall window. "
        "[Spacing data](spacing.csv) uses public counts on posts at least seven days old.\n\n"
        "The pack uses public professional evidence. Profiles without a dated count at or above 10,000 followers are anonymous. "
        "If sources disagree on eligibility, the lower count controls naming. Anonymous rows carry a tier only.\n\n"
        "To remove a profile from a shared pack, ask its publisher to remove the shared copy, add the public handle to `optout.txt`, "
        "and regenerate the pack. Keep your own public handle in the same local file to exclude it from research.\n",
        encoding="utf-8",
    )
