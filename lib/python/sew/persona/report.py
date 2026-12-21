"""Render a persona study from its pinned run and graded results."""

from collections import defaultdict
import csv
from datetime import date
from decimal import Decimal
from math import isfinite
from io import StringIO
from pathlib import Path
from shlex import join
from tempfile import TemporaryDirectory
import re

import yaml

from ..catalog import module_root
from ..insight.report import validate
from ..runner import atomic_write_json
from .arms.evidence import opted_out
from .arms.records import profile, post_link
from .catalog import SET_DIR, TASK_FAMILIES, load_set
from .grade import FOLLOWER_LABELS
from .grade_scores import TIERS
from .policy import FOLLOWER_FLOOR, OptOuts, PersonaError, identifier, load_optouts
from .recipe import RECIPE_ARM, recipe_from_pin
from .run import (
    _legacy_sonar,
    Cell,
    cell_path,
    read_json,
    recipe_executors,
    run_lock,
    valid_step_reason,
)
from .spend import StudyLedger
from .spacing import (
    CAVEAT,
    MIN_RECALL,
    POST_HEADERS,
    SPACING_FIELDS,
    bucket_table,
    compare_posts,
    markdown_table,
    post_csv_rows,
    post_samples,
)

SCHEMA = "sew-persona-summary"
TASK_LABELS = {
    "discovery": "Discovery",
    "metrics": "Reach and cadence",
    "content": "Content",
    "communities": "Communities",
    "org_signals": "Organization signals",
}
PRIMARY = {
    "discovery": "relevant_voices",
    "content": "label_agreement",
    "communities": "claim_verification",
    "org_signals": "recall",
}
METRICS = {
    "discovery": "profile_verification relevance relevant_voices follower_tier_spread "
    "unique_verified_voices unique_relevant_voices",
    "metrics": "field_coverage staleness_days",
    "content": "theme_agreement format_agreement label_agreement",
    "communities": "claim_verification size_accuracy verified_communities unique_verified_communities",
    "org_signals": "recall precision pay_floor_accuracy experience_floor_accuracy",
}
LABELS = {
    "relevant_voices": "Verified relevant voices per persona",
    "claim_verification": "Community claims verified",
    "recall": "Matching open roles found",
    "label_agreement": "Agreement on themes and formats",
    "consensus_accuracy": "Leave-one-out consensus accuracy",
    "consensus_coverage": "Leave-one-out consensus coverage",
}
TRAPS = {
    "identity_mismatch": "Name-alike or mismatched account",
    "other_author": "Other author's post",
    "repost": "Repost in original-post results",
    "year_like_count": "Year-like follower count",
}
CELL_STATUSES = {"graded", "partial", "ungraded"}
_ARM = re.compile(r"[a-z][a-z0-9_-]*\.[a-z0-9][a-z0-9_-]*", re.ASCII)


def metric_label(metric):
    label = metric.replace("first_party", "first-party").replace(
        "public_page", "public-page"
    )
    return LABELS.get(metric, label.replace("_", " ").capitalize())


def _metric_names(task):
    names = set(METRICS[task].split())
    if task == "metrics":
        graded = {
            f"{tier}_{metric}"
            for tier in TIERS
            for metric in ("accuracy", "coverage", "cost_per_correct_answer")
        }
        return (
            names
            | graded
            | {
                f"spacing_{metric}"
                for metric in names | graded
                if not metric.endswith("_cost_per_correct_answer")
            }
        )
    if task == "discovery":
        names.update(f"followers_{label}" for label in FOLLOWER_LABELS)
    return names | {"cost_per_correct_answer"}


def _number(value):
    if type(value) not in (int, float) or not isfinite(value) or value < 0:
        raise PersonaError("invalid numeric persona score")
    return value


def _score(raw):
    value, interval = raw["value"], raw["ci95"]
    if value is None:
        if interval is not None:
            raise PersonaError("invalid persona score interval")
    elif (
        not isinstance(interval, list)
        or len(interval) != 2
        or _number(interval[0]) > _number(interval[1])
    ):
        raise PersonaError("invalid persona score interval")
    return {
        "value": None if value is None else _number(value),
        "ci95": interval,
        "numerator": _number(raw["numerator"]),
        "denominator": _number(raw["denominator"]),
    }


def _top_group(scores):
    best = max(scores, key=lambda arm: (scores[arm]["value"], arm))
    low, high = scores[best]["ci95"]
    while True:
        tied = {
            arm: score["ci95"]
            for arm, score in scores.items()
            if score["ci95"][0] <= high and score["ci95"][1] >= low
        }
        bounds = min(ci[0] for ci in tied.values()), max(ci[1] for ci in tied.values())
        if bounds == (low, high):
            return sorted(tied)
        low, high = bounds


def _rank(scores):
    remaining = {
        arm: score for arm, score in scores.items() if score["value"] is not None
    }
    groups = []
    while remaining:
        group = _top_group(remaining)
        groups.append(group)
        for arm in group:
            del remaining[arm]
    return groups


def _task_summary(task, raw):
    names = _metric_names(task)
    arms = {}
    for arm, data in sorted(raw.items()):
        if not _ARM.fullmatch(arm):
            raise PersonaError("invalid persona grading arm")
        arms[arm] = {
            "scores": {
                name: _score(score)
                for name, score in data["scores"].items()
                if name in names
            },
            "cells": {
                key: _number(n)
                for key, n in data["cells"].items()
                if key in CELL_STATUSES
            },
            "traps": {
                key: _number(n)
                for key, n in data["traps"].items()
                if key in TRAPS and n
            },
        }
    candidates = (
        [f"{tier}_accuracy" for tier in TIERS] if task == "metrics" else [PRIMARY[task]]
    )
    for metric in candidates:
        scores = {
            arm: data["scores"][metric]
            for arm, data in arms.items()
            if metric in data["scores"]
        }
        if groups := _rank(scores):
            return {"metric": metric, "ranked": groups, "arms": arms}
    return {"metric": candidates[0], "ranked": [], "arms": arms}


def select_recipe(summary, pinned, executors):
    """Expand the input hybrid while retaining union and fallback execution order."""
    selected, sources = {}, {}
    for task in TASK_FAMILIES:
        data = summary["tasks"][task]
        metric = data["metric"]
        scores = {
            arm: row["scores"][metric]
            for arm, row in data["arms"].items()
            if (arm == RECIPE_ARM or task in executors.get(arm, ()))
            and metric in row["scores"]
            and row["scores"][metric]["value"] is not None
        }
        # Equal-ranked arms have no score order. Starting with the pinned
        # hybrid preserves its execution order when a step is shared.
        arms = _top_group(scores) if scores else [RECIPE_ARM]
        if RECIPE_ARM in arms:
            arms.remove(RECIPE_ARM)
            arms.insert(0, RECIPE_ARM)
        steps = []
        for arm in arms:
            if arm == RECIPE_ARM:
                for step in pinned.tasks[task]:
                    steps.append(step)
                    ancestors = pinned.sources.get(task, {}).get(step, [])
                    sources.setdefault(task, {})[step] = [pinned.identity(), *ancestors]
            else:
                steps.append(arm)
        selected[task] = list(dict.fromkeys(steps))
    return {
        "recipe": "persona-default",
        "from_study": summary["study"],
        "observation_date": summary["observation_date"],
        "tasks": selected,
        **({"sources": sources} if sources else {}),
    }


def _judge_id(judge):
    return judge["model"] if isinstance(judge, dict) else judge


def _grading_summary(raw):
    """The grading basis and per-role calls, or None for a grading that saved none."""
    if not isinstance(raw, dict):
        return None
    roles = {}
    for name in ("judge", "extractor"):
        data = raw["roles"][name]
        role = {"model": data["model"], "calls": int(_number(data["calls"]))}
        if "attempts" in data:
            role["attempts"] = int(_number(data["attempts"]))
        if data.get("harness") is not None:
            role["harness"] = data["harness"]
        role["usd"] = _number(float(data["usd"]))
        roles[name] = role
    return {
        "basis": raw["basis"],
        "roles": roles,
        **{
            key: raw[key]
            for key in ("harness_auth", "claude_broker_provider")
            if key in raw
        },
    }


def _step_failures(directory, manifest):
    """Count steps with diagnostics by arm and reason from the saved cells.

    A cell saved before reasons were recorded counts as `not_recorded`.
    """
    counts = defaultdict(int)
    for item in manifest["cells"]:
        subject = identifier(item["subject"], "persona subject")
        cell = Cell(item["task"], subject, ())
        for arm in manifest["arms"]:
            path = cell_path(directory, cell, arm)
            if not path.is_file():
                continue
            steps = read_json(path).get("steps", [])
            for step in steps if isinstance(steps, list) else ():
                if not isinstance(step, dict):
                    continue
                name, status = step.get("arm"), step.get("status")
                if (
                    not isinstance(name, str)
                    or not _ARM.fullmatch(name)
                    or status == "not_applicable"
                    or (status == "ok" and step.get("reason") != "no_usable_evidence")
                ):
                    continue
                reason = step.get("reason")
                if "reason" not in step:
                    reason = "not_recorded"
                elif not valid_step_reason(reason):
                    reason = "unrecognized"
                counts[name, reason] += 1
    return [
        {"arm": arm, "reason": reason, "count": count}
        for (arm, reason), count in sorted(counts.items())
    ]


def _spend_by_arm(directory, manifest):
    """Use ledger totals and show the portion absent from saved cell costs."""
    saved = {arm: [Decimal(0), Decimal(0)] for arm in manifest["arms"]}
    for item in manifest["cells"]:
        cell = Cell(item["task"], identifier(item["subject"], "persona subject"), ())
        for arm in manifest["arms"]:
            path = cell_path(directory, cell, arm)
            if not path.is_file():
                continue
            cost = read_json(path).get("cost")
            if not isinstance(cost, dict):
                continue
            for index, key in enumerate(("usd", "unreconciled_usd")):
                value = cost.get(key, 0)
                if type(value) in (int, float) and isfinite(value) and value >= 0:
                    saved[arm][index] += Decimal(str(value))
    path = directory / "spend.sqlite3"
    ledger = StudyLedger.run_balances(path) if path.is_file() else None
    rows = []
    for arm, cell_costs in sorted(saved.items()):
        if not _ARM.fullmatch(arm):
            continue
        spent, open_usd = cell_costs if ledger is None else ledger.get(arm, (0, 0))
        row = {"arm": arm, "spent_usd": float(spent), "unreconciled_usd": float(open_usd)}
        if ledger is not None:
            row["outside_cells_usd"] = float(max(0, round(spent - cell_costs[0], 9)))
        rows.append(row)
    return rows


def _public_voices(directory, grading, optouts):
    verified = {}
    names = defaultdict(set)
    for row in grading["cells"]:
        if row["task"] != "discovery":
            continue
        profiles = (
            row["details"].get("profiles", [])
            if row["status"] in {"graded", "partial"}
            else []
        )
        for item in profiles:
            count = item.get("followers")
            if not item.get("verified") or not (account := profile(item["source_url"])):
                continue
            values = verified.setdefault(account, set())
            if type(count) is int and 0 <= count <= 10**18:
                values.add(count)
        arm = row["arm"]
        if not _ARM.fullmatch(arm):
            raise PersonaError("invalid persona grading arm")
        cell = Cell("discovery", identifier(row["subject"], "discovery subject"), ())
        path = cell_path(directory, cell, arm)
        if path.is_file():
            for item in read_json(path).get("records", []):
                if (
                    item.get("field") == "creator_name"
                    and isinstance(value := item.get("value"), str)
                    and (value := value.strip())
                    and (account := profile(item.get("source_url")))
                ):
                    names[account].add(value)
    withdrawn = {
        account
        for account in verified.keys() | names.keys()
        if opted_out(account[2], optouts)
        or any(opted_out(name, optouts) for name in names[account])
    }
    withdrawn_names = {
        name.casefold() for account in withdrawn for name in names[account]
    }
    voices = []
    anonymous = 0
    for platform, handle, url in sorted(verified):
        account = platform, handle, url
        if account in withdrawn or any(
            name.casefold() in withdrawn_names for name in names[account]
        ):
            continue
        # If independent judgments disagree, require every observed count to satisfy the floor.
        count = min(verified[account], default=None)
        if count is not None and count >= FOLLOWER_FLOOR:
            voice = f"@{handle} ({platform})"
        else:
            anonymous += 1
            voice = f"voice-{anonymous:02d}"
        voices.append({"voice": voice, "followers": count})
    return sorted(voices, key=lambda row: row["voice"])


def _spacing_summary(grading, day, optouts, eligible_subjects):
    by_voice = defaultdict(list)
    for row in grading["cells"]:
        if "spacing_accounts" in row["details"]:
            by_voice[row["subject"]].append(row)
    comparisons, public_posts, measurements = [], [], []
    index = 0
    for subject, rows in sorted(by_voice.items()):
        if eligible_subjects is not None and subject not in eligible_subjects:
            continue
        details = [row["details"] for row in rows]
        if any(
            opted_out(identity, optouts)
            for item in details
            for identity in (item["spacing_name"], *item["spacing_accounts"])
        ):
            continue
        evidence = [
            record for item in details for record in item.get("spacing_evidence", ())
        ]
        if any(opted_out(record["source_url"], optouts) for record in evidence):
            continue
        index += 1
        voice = f"spacing-voice-{index:02d}"
        for row in rows:
            item = row["details"]
            metrics = defaultdict(dict)
            for field in item.get("spacing_fields", ()):
                if field["value"] is not None:
                    platform, key = field["field"].split(".", 1)
                    metrics[platform][key] = field["value"]
            for field, value in item["spacing_counts"].items():
                platform, key = field.split(".", 1)
                metrics[platform][key] = value
            recall = item["post_recall"]
            for platform in sorted(metrics.keys() | recall.keys()):
                measurements.append(
                    {
                        "voice_id": voice,
                        "arm": row["arm"],
                        "platform": platform,
                        "metrics": metrics[platform],
                        "recall": recall.get(platform),
                    }
                )
        for platform, sample in post_samples(evidence).items():
            results = compare_posts(
                voice, platform, (post for post, _ in sample.values()), day
            )
            comparisons.extend(results)
            counts = [
                record
                for record in evidence
                if record["field"] == "followers"
                and (
                    account := profile(record["source_url"])
                    or post_link(record["source_url"])
                )
                and account[0] == platform
            ]
            if any(row["as_of"] for row in counts) and all(
                row["value"] >= FOLLOWER_FLOOR for row in counts
            ):
                public_posts.extend(
                    dict(zip(POST_HEADERS, row)) for row in post_csv_rows(results)
                )
    if by_voice:
        return {
            "measurements": measurements,
            "buckets": bucket_table(comparisons),
            "posts": public_posts,
        }
    return None


def validate_summary(summary):
    schema = read_json(module_root() / "config/persona/summary.schema.json")
    if validate(summary, schema):
        raise PersonaError("invalid persona summary schema")
    executors = {arm: set(tasks) for arm, tasks in summary["recipe_executors"].items()}
    pinned = recipe_from_pin(summary["input_recipe"], executors)
    selection = select_recipe(summary, pinned, executors)
    if summary["recipe"] != selection:
        raise PersonaError("persona recipe differs from the ranked selection")
    for task, data in summary["tasks"].items():
        if data != _task_summary(task, data["arms"]):
            raise PersonaError("persona summary differs from the ranked scores")
    for row in summary["discovered_voices"]:
        if row["voice"].startswith("@") and (row["followers"] or 0) < FOLLOWER_FLOOR:
            raise PersonaError(
                "named persona profile lacks a verified follower count at the floor"
            )
    return executors


def summarize(directory: Path, study_id=None, *, optout_path=None, publishing=False):
    manifest = read_json(directory / "manifest.json")
    grading = read_json(directory / "grading/grading.json")
    if (
        manifest.get("schema") != "sew-persona-run-v1"
        or grading.get("schema") != "sew-persona-grading-v1"
        or grading.get("run_id") != manifest.get("run_id")
        or grading.get("recipe") != manifest.get("recipe")
    ):
        raise PersonaError("persona grading does not match the run manifest")
    if publishing and any(
        row.get("reason") in {"run_cell_missing", "run_cell_off_day"}
        for row in grading["cells"]
    ):
        raise PersonaError("cannot publish an incomplete or mixed-day persona run")
    set_id = identifier(manifest["set_id"], "persona set id")
    try:
        day = date.fromisoformat(manifest["observation_date"]).isoformat()
        committed = _number(float(grading["study_committed_usd"]))
        cap = _number(float(manifest["max_usd"]))
    except (TypeError, ValueError):
        raise PersonaError("invalid persona observation date or spend") from None
    study_id = identifier(
        study_id or f"{day}-persona-research-bakeoff", "selecting study"
    )
    executors = recipe_executors()
    if sonar := _legacy_sonar(manifest):
        executors[sonar.arm_id] = set(TASK_FAMILIES)
    pinned = recipe_from_pin(manifest["recipe"], executors)
    catalog = module_root() / SET_DIR
    policies = [load_optouts(catalog / "optout.txt")]
    if optout_path:
        policies.append(load_optouts(optout_path))
    study = load_set(set_id) if (catalog / f"{set_id}.yaml").is_file() else None
    if study:
        policies.append(study.optouts)
    optouts = OptOuts(
        frozenset().union(*(policy.handles for policy in policies)),
        frozenset().union(*(policy.accounts for policy in policies)),
        frozenset().union(*(policy.names for policy in policies)),
    )
    eligible_subjects = None
    if study:
        eligible, optouts = optouts.exclude(study.panel)
        eligible_subjects = {creator.id for creator in eligible}
    summary = {
        "schema": SCHEMA,
        "schema_version": 1,
        "study": study_id,
        "observation_date": day,
        "set": {
            "set_id": set_id,
            "title": f"Persona research bake-off · {set_id}",
            "cells": len(manifest["cells"]),
            "sha256": manifest["set_sha256"],
        },
        "seed": grading["seed"],
        "extractor": grading["extractor"],
        "judge": _judge_id(grading["judge"]),
        "truth_sha256": grading["truth_sha256"],
        "spend": {"committed_usd": committed, "cap_usd": cap},
        "input_recipe": pinned.pin(),
        "tasks": {
            task: _task_summary(task, grading["scores"].get(task, {}))
            for task in TASK_FAMILIES
        },
        "discovered_voices": _public_voices(directory, grading, optouts),
        "step_failures": _step_failures(directory, manifest),
        "spend_by_arm": _spend_by_arm(directory, manifest),
    }
    if recorded := _grading_summary(grading.get("grading")):
        summary["grading"] = recorded
    if spacing := _spacing_summary(
        grading, date.fromisoformat(day), optouts, eligible_subjects
    ):
        summary["spacing"] = spacing
    # Freeze only the executable arms that matter to this study's ranking or
    # input recipe. Catalog retirement can then leave historical bundles intact.
    frozen = defaultdict(list)
    for task in TASK_FAMILIES:
        candidates = set(summary["tasks"][task]["arms"]) | set(pinned.tasks[task])
        for arm in sorted(candidates):
            if task in executors.get(arm, ()):
                frozen[arm].append(task)
    summary["recipe_executors"] = dict(frozen)
    summary["recipe"] = select_recipe(summary, pinned, executors)
    validate_summary(summary)
    return summary


def score_text(metric, score):
    if score["value"] is None:
        return "Ungraded"
    if metric.endswith("cost_per_correct_answer"):
        fmt = "$%.3f"
    elif metric.endswith(
        ("accuracy", "coverage", "verification", "agreement")
    ) or metric in {"recall", "precision"}:
        fmt = "%.1f%%"
    else:
        fmt = "%.2f"
    scale = 100 if fmt.endswith("%%") else 1
    point, lo, hi = (
        fmt % (value * scale) for value in [score["value"], *score["ci95"]]
    )
    return f"{point} ({lo}–{hi})"


def ranking_text(data):
    groups = data["ranked"]
    if not groups:
        return "No graded scores for the ranking measure."
    leaders = groups[0]
    if len(leaders) == 1:
        return f"{leaders[0]} leads."
    return f"Top ranges overlap for {', '.join(leaders)}."


UNRECONCILED_NOTE = (
    "Spent is each arm's run spend. The ledger excludes attempts linked to grading "
    "and can include older grading attempts without those links. Unreconciled dollars are "
    "reservations that never settled to a measured charge, such as after a timed-out "
    "step. They count toward Spent at their reserved amount. Outside saved cells "
    "shows ledger spend missing from the run costs used for cost per correct answer. "
    "A dash means the comparison to the ledger is unavailable."
)

_BASIS = {
    "subscription": "subscription calls with no dollar charge",
    "api": "paid API calls charged to the study ledger",
    "mixed": "subscription calls with no dollar charge, and paid API calls charged "
    "to the study ledger",
}


def grading_text(grading):
    """Name each grading role and state what its calls cost."""
    roles = []
    for name in ("judge", "extractor"):
        role = grading["roles"][name]
        where = (
            f"the `{role['harness']}` subscription harness"
            if "harness" in role
            else "the paid API"
        )
        answers = f"{role['calls']} accepted {'answer' if role['calls'] == 1 else 'answers'}"
        if "attempts" in role:
            attempts = role["attempts"]
            answers = f"{attempts} recorded {'attempt' if attempts == 1 else 'attempts'}, {answers}"
        roles.append(f"The {name} ran `{role['model']}` on {where} ({answers}).")
    return (
        f"Grading basis: {_BASIS[grading['basis']]}. "
        + " ".join(roles)
        + " Dollar totals include only API calls."
    )


def render(summary):
    lines = [
        f"# {summary['set']['title']}",
        "",
        f"Observed {summary['observation_date']} UTC. "
        "Each task family has its own ranking and 95% bootstrap ranges.",
        "",
        "[Dashboard](dashboard.html) · [Summary data](summary.json) · [Selected recipe](recipe.yaml) · "
        "[Methodology](methodology.md) · [Reproduce](reproduce.md)",
        "",
    ]
    if summary.get("grading"):
        lines += [grading_text(summary["grading"]), ""]
    for task, label in TASK_LABELS.items():
        data = summary["tasks"][task]
        metric = data["metric"]
        lines += [
            f"## {label}",
            "",
            f"**{metric_label(metric)}.** {ranking_text(data)}",
            "",
            "| Rank | Arm | Score (95% range) | Graded / partial / ungraded | Traps |",
            "| --- | --- | --- | --- | --- |",
        ]
        ranked = {
            arm: rank for rank, group in enumerate(data["ranked"], 1) for arm in group
        }
        for arm in [*ranked, *sorted(data["arms"].keys() - ranked.keys())]:
            row = data["arms"][arm]
            score = score_text(metric, row["scores"].get(metric, {"value": None}))
            counts = " / ".join(
                str(row["cells"].get(status, 0))
                for status in ("graded", "partial", "ungraded")
            )
            traps = ", ".join(
                f"{TRAPS[key]} ({n})" for key, n in sorted(row["traps"].items())
            )
            lines.append(
                f"| {ranked.get(arm, '—')} | `{arm}` | {score} | {counts} | {traps or '—'} |"
            )
        lines += ["", "| Measure | Arm | Score (95% range) |", "| --- | --- | --- |"]
        for arm, row in sorted(data["arms"].items()):
            for name, score in sorted(row["scores"].items()):
                if name != metric and not name.startswith("spacing_"):
                    lines.append(
                        f"| {metric_label(name)} | `{arm}` | {score_text(name, score)} |"
                    )
        steps = ", ".join(f"`{arm}`" for arm in summary["recipe"]["tasks"][task])
        rule = "union" if task == "discovery" else "fallback order"
        lines += ["", f"Recipe {rule} — {steps}.", ""]
    if spacing := summary.get("spacing"):
        lines += [
            "## Spacing",
            "",
            CAVEAT,
            "",
            "[Post data](spacing.csv) includes voices eligible for public naming.",
            "",
            markdown_table(spacing["buckets"]),
            "",
            "| Spacing score | Arm | Score (95% range) |",
            "| --- | --- | --- |",
        ]
        for arm, row in sorted(summary["tasks"]["metrics"]["arms"].items()):
            for name, score in sorted(row["scores"].items()):
                if name.startswith("spacing_"):
                    lines.append(
                        f"| {metric_label(name)} | `{arm}` | {score_text(name, score)} |"
                    )
        lines += [
            "",
            "| Voice | Platform | Arm | Post recall | Spacing measurements |",
            "| --- | --- | --- | --- | --- |",
        ]
        for row in spacing["measurements"]:
            recall = row["recall"]
            completeness = (
                f"{recall['value']:.0%} ({recall['basis'].replace('_', ' ')})"
                if recall
                else "—"
            )
            if recall and recall["value"] < MIN_RECALL:
                completeness += " · incomplete sample"
            metrics = ", ".join(
                f"`{field}` {row['metrics'][field]:.3g}"
                for field in SPACING_FIELDS
                if field in row["metrics"]
            )
            lines.append(
                f"| {row['voice_id']} | {row['platform']} | `{row['arm']}` | {completeness} | {metrics or '—'} |"
            )
        lines.append("")
    if summary["discovered_voices"]:
        lines += [
            "## Verified discovery profiles",
            "",
            "| Voice | Verified follower count |",
            "| --- | ---: |",
        ]
        for row in summary["discovered_voices"]:
            count = row["followers"]
            lines.append(
                f"| `{row['voice']}` | {count if count is not None else 'Unknown'} |"
            )
        lines.append("")
    if summary.get("step_failures"):
        lines += [
            "## Step failures",
            "",
            "Steps that did not return usable evidence, by arm and reason. "
            "`not_recorded` marks a cell saved before reasons were kept.",
            "",
            "| Arm | Reason | Steps |",
            "| --- | --- | ---: |",
        ]
        lines += [
            f"| `{row['arm']}` | `{row['reason']}` | {row['count']} |"
            for row in summary["step_failures"]
        ]
        lines.append("")
    if summary.get("spend_by_arm"):
        lines += [
            "## Spend by arm",
            "",
            "| Arm | Spent | Unreconciled | Outside saved cells |",
            "| --- | ---: | ---: | ---: |",
        ]
        for row in summary["spend_by_arm"]:
            outside = row.get("outside_cells_usd")
            display = "—" if outside is None else f"${outside:.3f}"
            lines.append(
                f"| `{row['arm']}` | ${row['spent_usd']:.3f} | "
                f"${row['unreconciled_usd']:.3f} | {display} |"
            )
        lines += ["", UNRECONCILED_NOTE, ""]
    return "\n".join(lines).rstrip() + "\n"


def bundle_files(summary):
    from .dashboard import render_dashboard

    files = {
        "REPORT.md": render(summary),
        "dashboard.html": render_dashboard(summary),
        "recipe.yaml": yaml.safe_dump(summary["recipe"]),
        "methodology.md": _methodology(summary),
        "reproduce.md": _reproduce(summary),
    }
    if spacing := summary.get("spacing"):
        stream = StringIO(newline="")
        writer = csv.DictWriter(stream, POST_HEADERS)
        writer.writeheader()
        writer.writerows(spacing["posts"])
        files["spacing.csv"] = stream.getvalue()
    return files


def _methodology(summary):
    grading = f"\n{grading_text(summary['grading'])}" if summary.get("grading") else ""
    unreconciled = (
        " Unreconciled reservations in saved cell costs count at their reserved "
        "amount. Run spend outside saved cells is excluded."
        if summary.get("spend_by_arm")
        else ""
    )
    return f"""# Persona research methodology

The `{summary["set"]["set_id"]}` study ran on {summary["observation_date"]} UTC.
Extractor `{summary["extractor"]}`, judge `{summary["judge"]}`, seed {summary["seed"]}.
The shared ledger committed ${summary["spend"]["committed_usd"]:.2f} against a
${summary["spend"]["cap_usd"]:.2f} cap, including outstanding reservations.{grading}

- Discovery ranks verified voices with blind relevance of at least 2 out of 3 per persona.
- Reach and cadence rank the highest available truth tier across the study. First-party,
  public-page and leave-one-out consensus scores use separate denominators. Count tolerance
  is 2%, median tolerance is 10%, and cadence tolerance is 0.5 posts per week.
- Content ranks agreement on themes and formats against independent reference samples.
- Communities rank the share of claims verified on the cited page. Size tolerance is 10%.
- Organization signals rank recall of matching open roles on first-party job boards.

The grader bootstraps whole cells. Overlapping 95% ranges form tied groups, including
when one range overlaps two others. The report lists tied arms alphabetically within
each group.
Spend per correct answer includes attributable run and grading cost.{unreconciled}
Ungraded cells can reflect missing truth, an unavailable arm, or a budget refusal.

The recipe uses the highest-ranked executable arms. Imports participate in the report
ranking. Tied discovery arms run as a union. Other ties use fallback order. Both start
with the hybrid's pinned steps if it is tied, then use alphabetical order for other arms.
A family without a graded executable arm carries forward the input steps.
The input recipe digest and the source identities in `recipe.yaml` trace carried steps.

The bundle contains aggregate scores and verified discovery counts. Profiles below
{FOLLOWER_FLOOR:,} followers or without a verified count use pseudonyms. If a creator opts
out after grading, publication removes their profile row and retains the recorded aggregate
scores. To request removal, [open a Searchlight issue](https://github.com/laceyenterprises/searchlight/issues/new)
with the public profile or report reference. Future publications use `catalogs/persona/optout.txt`.
"""


def _reproduce(summary):
    dry_run = ["sew", "persona", "run", "--dry-run"]
    command = ["sew", "persona", "grade", "--seed", str(summary["seed"])]
    run_inputs = "the frozen set, that recipe, the extractor"
    if grading := summary.get("grading"):
        for key in ("harness_auth", "claude_broker_provider"):
            if key in grading:
                command.extend(("--" + key.replace("_", "-"), grading[key]))
        for name in ("judge", "extractor"):
            role = grading["roles"][name]
            if "harness" in role:
                command.extend((f"--{name}-harness", role["harness"]))
            if name == "judge" or "harness" in role:
                command.extend((f"--{name}-model", role["model"]))
        dry_run.extend(("--extractor-model", summary["extractor"]))
        run_inputs = "the frozen set, that recipe"
    return f"""# Reproduce this persona report

Use the frozen `{summary["set"]["set_id"]}` study set (SHA-256 `{summary["set"]["sha256"]}`)
and the original run directory with its manifest and grading output. Grading used seed
{summary["seed"]} and reference data with digest `{summary["truth_sha256"]}`. The input
recipe SHA-256 is `{summary["input_recipe"]["sha256"]}`. The selected recipe is available
in [recipe.yaml](recipe.yaml).

Render the existing results offline with `sew persona report --run-dir DIR`. To
rebuild the publication, use `sew persona publish --run-dir DIR --to REPORT_DIR`.
Add `--replace` to refresh the same bundle after updating the opt-out list.
The shared study ledger, evidence and raw inputs stay local.

For a new observation date, obtain the original recipe file and check its digest.
Run `{join(dry_run)}` with {run_inputs}
and the proposed budget. After approval, use `sew persona truth capture`,
`sew persona run --approved-plan PLAN` and `{join(command)}`.
Use the same study directory, cap and UTC observation date through all three stages.
Then render and publish the new study with the commands above.
"""


def write_bundle(directory, summary):
    files = bundle_files(summary)
    atomic_write_json(directory / "summary.json", summary)
    for name, contents in files.items():
        (directory / name).write_bytes(contents.encode("utf-8"))
    return directory


def replace_bundle_files(bundle, directory):
    # Once staging succeeds, replace complete files. Commit the summary last.
    if not (bundle / "spacing.csv").exists():
        (directory / "spacing.csv").unlink(missing_ok=True)
    for path in sorted(bundle.iterdir(), key=lambda path: path.name == "summary.json"):
        path.replace(directory / path.name)


def write_report(run_dir, *, optout_path=None):
    if not run_dir.is_dir():
        raise PersonaError("persona run directory does not exist")
    output = run_dir / "report"
    with run_lock(run_dir):
        if output.is_symlink() or (output.exists() and not output.is_dir()):
            raise PersonaError("persona report path must be a directory")
        summary = summarize(run_dir, optout_path=optout_path)
        with TemporaryDirectory(dir=run_dir, prefix=".persona-") as work:
            bundle = write_bundle(Path(work) / "report", summary)
            if output.is_dir():
                replace_bundle_files(bundle, output)
            else:
                bundle.rename(output)
    return output
