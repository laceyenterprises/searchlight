"""Refresh the public accounts in a research pack and compare local observations."""

from collections import defaultdict
from contextlib import suppress
import csv
from datetime import date
from decimal import Decimal, InvalidOperation
from fcntl import LOCK_EX, flock
import json
import os
from pathlib import Path
import re
from statistics import median
from tempfile import TemporaryDirectory
import time

from ..providers import CredentialResolver, UrllibTransport
from .arms.records import profile
from .artifacts import unsafe_text
from .billing import JsonModel, MODEL_RATES, today
from .catalog import PersonaSpec
from .grade import FOLLOWER_LABELS
from .pack import (
    _HEADERS,
    _METRICS,
    _content,
    _markdown,
    _metric_data,
    _private_optouts,
    _write_csv,
)
from .policy import Creator, PersonaError, PublicAccount
from .recipe import load_recipe
from .research import (
    DEFAULT_MODEL,
    Voice,
    _eligible_to_name,
    _Execution,
    _optout_files,
    _optouts,
    _PackLedger,
    _Research,
    _validate_persona,
    load_search_profiles,
)
from .run import Cell, credentials_for, load_tools, recipe_executors
from .spend import _units

_FIELDS = ("followers", "posts_per_week", "engagement_rate")
_CHANGE_HEADERS = (
    "voice_id",
    "tier",
    "metric",
    "previous",
    "previous_as_of",
    "current",
    "current_as_of",
    "change",
    "change_unit",
    "status",
)


def _csv(path, fields, *, subset=False):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        header = reader.fieldnames or []
        if (
            not header
            or len(set(header)) != len(header)
            or (not set(header) <= set(fields) if subset else tuple(header) != fields)
        ):
            raise ValueError
        rows = list(reader)
        if any(None in row or None in row.values() for row in rows):
            raise ValueError
        return rows


def _number(value, field):
    if not re.fullmatch(
        r"\+?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?", value
    ):
        raise ValueError
    number = Decimal(value)
    if field == "followers" and number != number.to_integral_value():
        raise ValueError
    return number


def _history(pack):
    try:
        voices = {}
        accounts = set()
        for row in _csv(pack / "voices.csv", _HEADERS):
            key = row["voice_id"]
            # Undo the pack writer's spreadsheet escaping before identity checks.
            for field, value in row.items():
                if value.startswith("'") and value[1:].lstrip().startswith(
                    ("=", "+", "-", "@")
                ):
                    row[field] = value[1:]
            identity = (row["platform"], row["handle"], row["profile_url"])
            if (
                not re.fullmatch(r"voice-[0-9]{2,}", key)
                or key in voices
                or row["tier"] not in FOLLOWER_LABELS
            ):
                raise ValueError
            if any(identity):
                if (
                    profile(identity[2]) != identity
                    or identity in accounts
                    or row["tier"] in {"unknown", "below_10k"}
                ):
                    raise ValueError
                accounts.add(identity)
            voices[key] = row
        previous = {}
        for row in _csv(pack / "metrics.csv", _METRICS):
            key, field = row["voice_id"], row["metric"]
            if (
                key not in voices
                or not row["platform"]
                or row["platform"] != voices[key]["platform"]
            ):
                raise ValueError
            if field not in _FIELDS:
                continue
            observed = row["as_of"]
            if (key, field) in previous or (
                observed != "undated"
                and date.fromisoformat(observed).isoformat() != observed
            ):
                raise ValueError
            previous[key, field] = (_number(row["value"], field), observed)
        return voices, previous
    except (OSError, ValueError, csv.Error, InvalidOperation):
        raise PersonaError(
            "could not read the pack's voices.csv or metrics.csv"
        ) from None


def _settings(path, max_usd):
    try:
        if path.name == "measurement.json":
            data = json.loads(path.read_text(encoding="utf-8"))
            themes = data["themes"]
            if not isinstance(themes, list) or not all(
                isinstance(t, str) for t in themes
            ):
                raise ValueError
            saved_cap = data["max_usd"]
        else:
            # Original research packs recorded their cap in the guide.
            guide = path.read_text(encoding="utf-8")
            match = re.search(
                r"^Observed .* · \$[\d.]+ committed of \$([\d.]+)$", guide, re.M
            )
            if max_usd is None and not match:
                raise ValueError
            saved_cap, themes = (match[1] if match else None), []
    except (OSError, ValueError, KeyError, TypeError):
        raise PersonaError("could not read the pack's measurement settings") from None
    return Decimal(_units(saved_cap if max_usd is None else max_usd)) / 10**9, tuple(
        themes
    )


def _baseline(path):
    try:
        (row,) = _csv(path, _FIELDS, subset=True)
        values = {field: _number(value, field) for field, value in row.items() if value}
        if not values:
            raise ValueError
        return values
    except (OSError, ValueError, csv.Error, InvalidOperation):
        raise PersonaError(
            "baseline CSV must contain one numeric row with followers, posts_per_week or engagement_rate columns"
        ) from None


def _capture(runner, persona, voices):
    captured = {}
    for key, row in voices.items():
        url = row["profile_url"]
        if not url or any(
            unsafe_text(row[field], runner.credentials, runner.plan.optouts)
            for field in ("voice", "profile_url")
        ):
            continue
        platform, handle = row["platform"], row["handle"]
        account = PublicAccount(platform, handle, public_url=url)
        creator = Creator(key, f"@{handle}", True, (account,))
        metrics = runner.cell(Cell("metrics", key, (persona,), creator=creator))
        counts = [record for record in metrics if record["field"] == "followers"]
        named = _eligible_to_name(counts)
        content = []
        if named and not unsafe_text(url, runner.credentials, runner.plan.optouts):
            content = runner.cell(Cell("content", key, (persona,), creator=creator))
        names = (
            row["voice"],
            *(r["value"] for r in metrics if r["field"] == "creator_name"),
        )
        captured[key] = Voice(account, names, counts, named, metrics, content)
    return captured


def _change(before, after, field):
    old, old_day = before
    new, new_day = after
    unit = {
        "followers": "percent",
        "posts_per_week": "posts/week",
        "engagement_rate": "percentage points",
    }[field]
    if new is None:
        return None, unit, "missing"
    if old is None:
        return None, unit, "no_previous"
    if "undated" in (old_day, new_day):
        return None, unit, "undated"
    if new_day <= old_day:
        return None, unit, "not_newer"
    if field == "followers":
        return (
            ((new - old) / old * 100, unit, "compared")
            if old
            else (None, unit, "zero_previous")
        )
    return (new - old) * (100 if field == "engagement_rate" else 1), unit, "compared"


def _write_diff(directory, day, runner, voices, previous, captured, baseline):
    private = _private_optouts(runner.plan.optouts, captured.values())

    def visible(records):
        return [
            row
            for row in records
            if not unsafe_text(row["source_url"], runner.credentials, private)
            and (
                not isinstance(row["value"], str)
                or not unsafe_text(row["value"], runner.credentials, private)
            )
        ]

    voice_rows, metrics, changes, content = [], [], [], []
    samples = defaultdict(list)
    excluded = 0
    for key, row in voices.items():
        tier, url = row["tier"], row["profile_url"]
        if not url:
            voice_rows.append((key, tier, "anonymous", "anonymous"))
            continue
        if any(
            unsafe_text(row[field], runner.credentials, runner.plan.optouts)
            for field in ("voice", "profile_url")
        ):
            excluded += 1
            continue
        voice = captured[key]
        if not voice.named or unsafe_text(url, runner.credentials, private):
            voice_rows.append((key, tier, "withheld", "withheld"))
            continue
        fresh = list(_metric_data(key, row["platform"], visible(voice.metrics), day))
        metrics.extend(
            (*entry[:6], " ".join(entry[6]), " ".join(entry[7])) for entry in fresh
        )
        notes = _content(visible(voice.content))
        content.append((key, notes))
        voice_rows.append(
            (
                key,
                tier,
                "observed" if fresh else "missing",
                "observed" if notes else "missing",
            )
        )
        current = {entry[2]: (Decimal(str(entry[3])), entry[4]) for entry in fresh}
        for field in _FIELDS:
            before = previous.get((key, field), (None, ""))
            after = current.get(field, (None, ""))
            delta, unit, status = _change(before, after, field)
            changes.append((key, tier, field, *before, *after, delta, unit, status))
            if (
                after[0] is not None
                and after[1] != "undated"
                and (not before[1] or before[1] == "undated" or after[1] > before[1])
            ):
                samples[tier, field].append(after[0])

    _write_csv(
        directory / "voices.csv",
        ("voice_id", "tier", "metrics_status", "content_status"),
        voice_rows,
    )
    _write_csv(directory / "metrics.csv", _METRICS, metrics)
    _write_csv(directory / "changes.csv", _CHANGE_HEADERS, changes)
    _markdown(directory / "content.md", "Refreshed content", content)
    if baseline is not None:
        gaps = []
        for tier in FOLLOWER_LABELS:
            for field, own in baseline.items():
                values = samples[tier, field]
                typical = median(values) if values else None
                gap = (
                    (typical - own) * (100 if field == "engagement_rate" else 1)
                    if values
                    else None
                )
                unit = {
                    "followers": "followers",
                    "posts_per_week": "posts/week",
                    "engagement_rate": "percentage points",
                }[field]
                gaps.append((tier, field, len(values), typical, gap, unit))
        _write_csv(
            directory / "tier-gaps.csv",
            (
                "tier",
                "metric",
                "sample_size",
                "tier_median",
                "tier_minus_baseline",
                "gap_unit",
            ),
            gaps,
        )
    missing = sum(status == "missing" for _, _, status, _ in voice_rows)
    observed = sum(status == "observed" for _, _, status, _ in voice_rows)
    withheld = sum(status == "withheld" for _, _, status, _ in voice_rows)
    started = runner.plan.day
    window = f"on {day}" if started == day else f"from {started} to {day}"
    (directory / "README.md").write_text(
        f"# Persona remeasurement\n\nRefreshed {window} UTC. "
        f"${runner.ledger.total():f} committed of ${runner.cap:f}. "
        f"{observed} voices with current metrics, {missing} missing metrics, "
        f"{withheld} withheld, {excluded} excluded.\n\n"
        "[Voice statuses](voices.csv) use the original pack's IDs and follower tiers. "
        "Anonymous voices have no saved identity. Withheld voices no longer qualify for named output.\n\n"
        "[Metric changes](changes.csv) require a later dated observation. "
        "Engagement rates are fractions and their changes are percentage points. "
        "[Current metrics and sources](metrics.csv) are unverified. [Content](content.md) shows refreshed public evidence.\n"
        + (
            "\n[Local tier gaps](tier-gaps.csv) show the tier median minus your baseline using newly dated current observations. "
            "Empty cells indicate no eligible observations. These gaps are private to your comparison.\n"
            if baseline is not None
            else ""
        ),
        encoding="utf-8",
    )
    return observed, missing


def remeasure(
    pack: Path,
    *,
    baseline_path=None,
    max_usd=None,
    extractor_model=DEFAULT_MODEL,
    tools_path=None,
    optout_path=None,
    resolver=None,
    transport=None,
    model=None,
    sleep=time.sleep,
):
    day = today()
    directory = pack / f"remeasure-{day}"
    recipe_path = pack / "recipe.yaml"
    voices_path = pack / "voices.csv"
    settings = pack / "measurement.json"
    if not settings.exists():
        settings = pack / "README.md"
    adjacent_optout = pack.parent / "optout.txt"
    extras = (adjacent_optout if adjacent_optout.is_file() else None, optout_path)
    if baseline_path is not None:
        if not baseline_path.is_file() or not os.access(baseline_path, os.R_OK):
            raise PersonaError("baseline CSV must be a readable file")
        # Refuse aliases of any input that would be read before the local diff.
        for path in (
            recipe_path,
            voices_path,
            pack / "metrics.csv",
            settings,
            tools_path,
            *_optout_files(voices_path, *extras),
        ):
            if path is not None:
                with suppress(FileNotFoundError):
                    if baseline_path.samefile(path):
                        raise PersonaError(
                            "baseline CSV must be separate from capture inputs"
                        )
    voices, previous = _history(pack)
    cap, themes = _settings(settings, max_usd)
    profiles = {arm: p for arm, p in load_search_profiles().items() if p.runnable}
    recipe = load_recipe(recipe_path, recipe_executors(profiles))
    optouts = _optouts(voices_path, *extras)
    if extractor_model not in MODEL_RATES or (
        model is not None and model.model_id != extractor_model
    ):
        raise PersonaError("extractor model has no matching verified request bounds")
    plan = _Execution(optouts, profiles, load_tools(tools_path), extractor_model, day)
    credentials = credentials_for(
        resolver if resolver is not None else CredentialResolver(), profiles
    )
    persona = PersonaSpec(
        "remeasure",
        "",
        (),
        tuple(t for t in themes if not unsafe_text(t, credentials, optouts)),
        (),
        (),
        (),
    )
    _validate_persona(persona, recipe, credentials, optouts)
    if transport is None:
        transport = UrllibTransport(follow_redirects=False)
    if model is None:
        model = JsonModel(extractor_model, transport, credentials)

    # Serialize paid refreshes, with a lock the OS releases if a process dies.
    fd = None
    ledger = None
    try:
        fd = os.open(pack, os.O_RDONLY | os.O_DIRECTORY)
        flock(fd, LOCK_EX)
        if directory.is_symlink() or directory.exists():
            try:
                directory.rmdir()  # An older interrupted refresh may leave this empty.
            except OSError:
                raise PersonaError(
                    "remeasure requires a new dated directory inside the pack"
                ) from None
        with TemporaryDirectory(dir=pack, prefix=".persona-remeasure-") as work:
            ledger = _PackLedger(Path(work) / "ledger.json", cap)
            runner = _Research(
                plan, recipe, ledger, cap, credentials, transport, model, sleep
            )
            captured = _capture(runner, persona, voices)
            baseline, baseline_error = None, None
            if baseline_path is not None:
                try:
                    baseline = _baseline(baseline_path)
                except PersonaError as exc:
                    baseline_error = exc
            output = Path(work) / "capture"
            output.mkdir(mode=0o700)
            observed, missing = _write_diff(
                output, today(), runner, voices, previous, captured, baseline
            )
            output.rename(directory)
        if baseline_error is not None:
            raise PersonaError(f"{baseline_error}. Refresh saved to {directory}") from None
    except OSError:
        spend = f" (${ledger.total():f} committed)" if ledger is not None else ""
        raise PersonaError(f"could not write the remeasurement{spend}") from None
    finally:
        if fd is not None:
            os.close(fd)
    return {"directory": str(directory), "observed": observed, "missing": missing}
