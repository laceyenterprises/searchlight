"""Replay a private Host grade with the Local kernel and saved replies only."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from pathlib import Path
from shutil import copy2, copytree
from threading import Lock

from ..kernel import LocalKernel
from ..kernel.contract import validate_checkpoint
from ..kernel.runner import Reply, RunnerStop
from ..worker_classes import WorkerClassRole
from .catalog import InsightError
from .grade import _page_key, grade_run, grading_tree
from .grade_units import GradeKernel
from .run import read_json, runs_root

METADATA_EXCLUSIONS = frozenset({"created_at", "updated_at", "grading_cost"})


def compare_grading_trees(expected, actual):
    def files(root):
        return {
            path.relative_to(root)
            for path in root.rglob("*")
            if path.is_file() and path.relative_to(root) != Path("units.json")
        }

    expected_files, actual_files = files(expected), files(actual)
    if expected_files != actual_files or Path("grading.json") not in actual_files:
        missing = sorted(map(str, expected_files - actual_files))
        extra = sorted(map(str, actual_files - expected_files))
        raise InsightError(f"Grading files differ (missing {missing}, extra {extra})")
    for path in sorted(expected_files):
        if path == Path("grading.json"):
            before, after = (read_json(root / path) for root in (expected, actual))
            changed = {
                key
                for key in (before.keys() | after.keys()) - METADATA_EXCLUSIONS
                if key not in before or key not in after or before[key] != after[key]
            }
            if changed:
                raise InsightError(
                    f"grading.json keys differ: {', '.join(sorted(changed))}"
                )
        elif (expected / path).read_bytes() != (actual / path).read_bytes():
            raise InsightError(f"Grading file differs: {path}")


class _Replies:
    def __init__(self, directory):
        self.pending = {}
        self.missing = set()
        self.lock = Lock()
        if not directory.is_dir():
            raise InsightError("Replay checkpoint directory does not exist")
        for path in sorted(directory.glob("*.json")):
            data = read_json(path)
            validate_checkpoint(data["checkpoint"], data["usage"])
            for row in data["usage"]:
                digest = row["call_digest"]
                if digest in self.pending:
                    raise InsightError(
                        f"Duplicate replay reply for call digest {digest}"
                    )
                reply = data["checkpoint"][digest]
                self.pending[digest] = Reply(
                    reply["value"],
                    row["tokens_in"],
                    row["tokens_out"],
                    row["tokens_cached"],
                    row["tokens_cache_write"],
                    row["billing_basis"],
                    row["model"],
                    tuple(reply["raw"]),
                    reply["error"],
                )

    def take(self, digest):
        with self.lock:
            if digest in self.pending:
                return self.pending.pop(digest)
            self.missing.add(digest)
            raise RunnerStop("failed", "replay_reply_missing")

    def check(self):
        if self.missing:
            raise InsightError(
                f"Replay missing replies for {len(self.missing)} call digest(s)"
            )
        if self.pending:
            raise InsightError(f"Replay has {len(self.pending)} unused replies")


def replay_grade(
    host_state_root, checkpoint, replay_state_root, run, grading="grading", **options
):
    if Path(run).name != run or run in {"", ".", ".."}:
        raise InsightError("Replay requires a run ID")
    source = runs_root(host_state_root) / run
    source_grade = grading_tree(source, grading)
    target = runs_root(replay_state_root) / run
    if target.exists() or target.is_symlink():
        raise InsightError("Replay requires a fresh run destination")
    method = read_json(source_grade / "grading.json")
    if method.get("incomplete_questions"):
        raise InsightError("Replay requires a completed host grade")
    settings = read_json(source / ".grade-units" / grading / "settings.json")
    replies = _Replies(checkpoint)
    roles = {}
    worker_models = defaultdict(set)
    for role, config in settings["roles"].items():
        candidates, model = config["worker_classes"], config["model"]
        roles[role] = WorkerClassRole(
            tuple(candidates), model, config["model_change_reason"]
        )
        for candidate in candidates:
            worker_models[candidate].add(model)

    def capture(url):
        page = read_json(source_grade / "pages" / f"{_page_key(url)}.json")
        if page["url"] != url:
            raise InsightError("Replay capture URL differs from the request")
        return page

    target.mkdir(mode=0o700, parents=True)
    copy2(source / "manifest.json", target / "manifest.json")
    cells = source / "cells"
    if cells.is_dir():
        copytree(cells, target / "cells")
    with LocalKernel(
        reply_by_digest=replies.take, worker_models=worker_models
    ) as kernel:
        summary = grade_run(
            target,
            extractor=None,
            judge=None,
            capture=capture,
            grading=grading,
            extraction_version=method["extraction_version"],
            extract_mode=method["extract_mode"],
            seed=method["seed"],
            sweep=False,
            # A replay spends no model calls, including for runs with a saved cap.
            max_model_calls=2**53 - 1,
            grade_kernel=GradeKernel(
                kernel,
                roles,
                settings["unit_size"],
                descriptors=(
                    method["requests"],
                    {role: method[role] for role in roles},
                ),
                call_timeout=settings["call_timeout"],
                evidence_date=date.fromisoformat(method["created_at"][:10]),
            ),
            **options,
        )
    replies.check()
    if summary["errors"]:
        raise InsightError("Grading replay did not complete")
    compare_grading_trees(source_grade, target / grading)
    return summary
