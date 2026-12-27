"""Plan and execute frozen topic sets through the INS runner."""

from __future__ import annotations

import math
import os
import re
from decimal import Decimal
from datetime import UTC, date, datetime
from errno import ELOOP
from fcntl import LOCK_EX, flock
from pathlib import Path
from uuid import uuid4

from ..catalog import module_root
from ..insight.catalog import placeholders, request_body, slots
from ..insight.queries import FACET_WRITERS, WriterReplyError
from ..insight.run import (
    COMPLETE,
    Ledger,
    ModelCallLimit as ModelCallLimit,
    QueryModel,
    RequestBlocked,
    cell_path,
    recover_topic_cells,
    dry_run_view,
    plan_run,
    read_json,
    request_target,
    run,
    write_json,
    write_queries,
)
from ..state import default_state_root
from .catalog import PRACTICE_TIERS, TopicError
from .freeze import frozen_set_path, read_frozen_topic
from .guards import OutboundGuard, private_path


class GuardedTransport:
    def __init__(self, transport, guard):
        self.transport = transport
        self.guard = guard

    def request(self, method, url, *, headers, json_body, timeout_seconds):
        if self.guard.match(url if json_body is None else [url, json_body]) is not None:
            raise RequestBlocked
        return self.transport.request(
            method,
            url,
            headers=headers,
            json_body=json_body,
            timeout_seconds=timeout_seconds,
        )


def _selected_questions(frozen, clusters, questions):
    for qid in questions or ():
        frozen.question(qid)
    known_clusters = {q.get("cluster") for q in frozen.questions}
    unknown = set(clusters or ()) - known_clusters
    if unknown:
        raise TopicError(
            f"no frozen questions for cluster(s) {', '.join(sorted(unknown))}"
        )
    selected = [
        q["id"]
        for q in frozen.questions
        if (clusters is None or q.get("cluster") in clusters)
        and (questions is None or q["id"] in questions)
    ]
    if not selected:
        raise TopicError("no frozen questions match --clusters and --questions")
    return selected


def _check_run_path(run_dir, state_root, visibility):
    if visibility == "private":
        private_path(run_dir)
        for path in run_dir.rglob("*"):
            if path.name == ".git":
                private_path(path.parent)
            if path.is_symlink():
                raise TopicError(
                    f"private run contains a symbolic link at {path}"
                )
    if run_dir.resolve() != run_dir or not run_dir.is_relative_to(state_root):
        raise TopicError(
            "runs must stay under the state root without symbolic links"
        )


def _resume_manifest(plan):
    path = Path(plan["run_dir"]) / "manifest.json"
    if not path.is_file():
        return {}
    manifest = read_json(path)
    required = {
        "overlay_digest": None,
        **plan["identity"],
        "shared_sha256": plan["shared"].sha256,
        "extractor_model": plan["extractor_model"],
    }
    for field, value in required.items():
        if manifest.get(field) != value:
            if field == "overlay_digest" and value is None:
                raise TopicError(
                    f"run {plan['run_id']} has a saved overlay_digest; pass "
                    f"--run {plan['run_id']} or the original --overlay-digest to resume"
                )
            raise TopicError(
                f"run {plan['run_id']} has different {field}; use a fresh state root"
            )
    for arm, profile in plan["profiles"].items():
        if manifest["profiles"][arm]["sha256"] != profile.sha256:
            raise TopicError(f"profile {arm} changed since run {plan['run_id']} began")
    return manifest


def _apply_resume_settings(plan, manifest):
    if manifest:
        plan["today"] = date.fromisoformat(manifest["run_date"])
        if plan["use_saved_spend_cap"]:
            plan["max_usd"] = manifest["max_usd"]
        if plan["use_saved_model_cap"]:
            plan["max_model_calls"] = manifest["max_model_calls"]


def plan_topic_run(
    topic_path,
    *,
    extractor_model,
    run_id=None,
    clusters=None,
    questions=None,
    max_usd=None,
    max_model_calls=None,
    state_root=None,
    expect_topic_digest=None,
    expect_set_digest=None,
    profile_dir=None,
    today=None,
    overlay_digest=None,
):
    topic, frozen, set_digest = read_frozen_topic(
        topic_path,
        expect_topic_digest=expect_topic_digest,
        expect_set_digest=expect_set_digest,
    )
    if expect_topic_digest is not None and not topic.arms:
        raise TopicError("--expect-topic-digest requires arms in the topic file")
    return _plan_frozen_run(
        topic_path,
        topic,
        frozen,
        set_digest,
        extractor_model=extractor_model,
        run_id=run_id,
        clusters=clusters,
        questions=questions,
        max_usd=max_usd,
        max_model_calls=max_model_calls,
        state_root=state_root,
        profile_dir=profile_dir,
        today=today,
        overlay_digest=overlay_digest,
    )


def _plan_frozen_run(
    topic_path,
    topic,
    frozen,
    set_digest,
    *,
    extractor_model,
    run_id=None,
    clusters=None,
    questions=None,
    max_usd=None,
    max_model_calls=None,
    state_root=None,
    profile_dir=None,
    today=None,
    lineage=None,
    arms=None,
    overlay_digest=None,
):
    if overlay_digest is not None and (
        not isinstance(overlay_digest, str)
        or not re.fullmatch(r"sha256:[a-f0-9]{64}", overlay_digest)
    ):
        raise TopicError("overlay_digest must be sha256:<64 lowercase hex digits>")
    arms = arms or list(
        topic.arms or read_json(module_root() / "config/topic/defaults.json")["arms"]
    )
    extractor_model = extractor_model.strip()
    if not extractor_model:
        raise TopicError("pin --extractor-model to a non-empty model id")
    cap = topic.max_usd if max_usd is None else max_usd
    cap = 25.0 if cap is None else cap
    if not math.isfinite(cap) or cap < 0:
        raise TopicError("--max-usd must be finite and non-negative")
    use_saved_model_cap = max_model_calls is None
    if use_saved_model_cap:
        # Two attempts at the shared query.
        calls_per_question = 2
        if topic.kind == "practice":
            calls_per_question += 1  # One batched claim-kind judgment.
        max_model_calls = len(frozen.questions) * calls_per_question
    if max_model_calls < 0:
        raise TopicError("--max-model-calls must be non-negative")

    root = Path(state_root or default_state_root()).expanduser()
    root = private_path(root) if topic.visibility == "private" else root.resolve()
    today = today or datetime.now(UTC).date()
    runs = root / "topic" / "runs"
    resume = run_id is not None
    if resume and (not run_id or Path(run_id).name != run_id or run_id in {".", ".."}):
        raise TopicError("--run must be an existing topic run ID, not a path")
    run_id = run_id if resume else f"{topic.topic}-{today:%Y%m%d}"
    if lineage:
        run_id = f"{run_id}-{uuid4().hex[:12]}"
    _check_run_path(runs / run_id, root, topic.visibility)
    manifest_path = runs / run_id / "manifest.json"
    if resume and manifest_path.is_file():
        saved = read_json(manifest_path)
        if overlay_digest is None:
            overlay_digest = saved.get("overlay_digest")
        if saved.get("previous_run"):
            lineage = {
                field: saved[field]
                for field in ("previous_run", "previous_run_dir")
                if field in saved
            }
            arms = saved["arms"]
            if questions is None:
                questions = saved["questions"]
            elif set(questions) - set(saved["questions"]):
                raise TopicError("cannot add questions when resuming a topic refresh")
    options = {
        "arms": arms,
        "question_ids": _selected_questions(frozen, clusters, questions),
        "max_usd": cap,
        "run_id": run_id,
        "today": today,
        "extractor_model": extractor_model,
        "profile_dir": profile_dir,
        "run_root": runs,
        "completed_statuses": COMPLETE | {"blocked_term"},
    }
    plan = plan_run(frozen, **options)
    if set(plan["profiles"]) != set(arms):
        raise TopicError("topic arms must name exact runnable INS profile IDs")
    if use_saved_model_cap:
        rewrite_attempts = 2 if plan["shared"].writer_version in FACET_WRITERS else 1
        max_model_calls += len(frozen.questions) * sum(
            int(bool(profile.followup)) + rewrite_attempts * (not profile.query_variant)
            for profile in plan["profiles"].values()
        )
    plan.update(
        options=options,
        topic=topic,
        topic_path=str(Path(topic_path).expanduser().absolute()),
        state_root=root,
        identity={
            "topic": {
                "id": topic.topic,
                "digest": frozen.raw["topic_digest"],
                "visibility": topic.visibility,
                **({"kind": topic.kind} if topic.kind == "practice" else {}),
            },
            "set_digest": set_digest,
            "arms": list(plan["profiles"]),
            **(
                {"overlay_digest": overlay_digest} if overlay_digest is not None else {}
            ),
            **(lineage or {}),
        },
        set_path=str(frozen_set_path(topic_path).absolute()),
        max_model_calls=max_model_calls,
        use_saved_spend_cap=max_usd is None,
        use_saved_model_cap=use_saved_model_cap,
    )
    manifest = _resume_manifest(plan)
    if resume and not manifest:
        raise TopicError(f"no existing topic run {run_id!r} under {runs}")
    _apply_resume_settings(plan, manifest)
    return plan


class QueryWriter:
    """Share the first query per question and keep rewrites local to their cell."""

    def __init__(self, plan, writer=None):
        self.plan = plan
        run_dir = Path(plan["run_dir"])
        self.directory = run_dir / "query-writer"
        self.guard = OutboundGuard(plan["topic"].never_send)
        self.private = plan["topic"].visibility == "private"
        self.model = QueryModel(
            run_dir,
            writer,
            plan["extractor_model"],
            plan["max_model_calls"],
            private=self.private,
        )
        self.shared_queries = {}
        # Sanitized final violation text by question, shared by every affected arm.
        self.invalid_questions = {}

    @property
    def calls(self):
        return self.model.calls

    def gap(self, payload):
        if self.guard.match(payload) is not None:
            return None, {"status": "blocked_term", "model_calls": 0}
        return self.model.gap(payload)

    def _guarded_writer(self, payload, write):
        hit = self.guard.match(payload)
        if hit is not None:
            raise WriterReplyError(
                f"query-writer request blocked by never_send term at index {hit}"
            )
        return write(payload)

    def _write(self, path, question, *, rewrite=False):
        if self.model.writer is None:
            raise TopicError("this topic requires a query writer")
        failed_usage = path.with_suffix(".failed-usage.json")
        usage = read_json(failed_usage) if failed_usage.is_file() else []
        write = self.model.planner(usage)
        try:
            out = write_queries(
                lambda payload: self._guarded_writer(payload, write),
                self.plan["shared"],
                question,
                blocked_text=lambda text: self.guard.match(text) is not None,
                instruction=(
                    "\nRewrite from the original question. Leave out the idea that "
                    "triggered the outbound guard. Use only the original question's "
                    "public research scope."
                    if rewrite
                    else ""
                ),
                attempts=(
                    1 if rewrite and self.plan["shared"].writer_version not in FACET_WRITERS else 2
                ),
            )
        except ModelCallLimit:
            if usage:
                write_json(failed_usage, usage, private=self.private, durable=True)
            raise TopicError(
                "query writer reached --max-model-calls for this run"
            ) from None
        except BaseException:
            if usage:
                write_json(failed_usage, usage, private=self.private, durable=True)
            raise
        baseline = {key: value for key, value in out.items() if key != "facets"}
        if self.guard.match(baseline) is None:
            facet_hit = self.guard.match(out.get("facets", []))
            if facet_hit is not None:
                # Keep reusable baseline inputs without retaining blocked text.
                out = {**baseline, "facets_blocked_term_index": facet_hit}
            write_json(
                path,
                {
                    **out,
                    "usage": usage,
                    "question_id": question["id"],
                    "shared_sha256": self.plan["shared"].sha256,
                    "model": {
                        "harness": getattr(self.model.model, "harness_id", None),
                        "model": getattr(self.model.model, "model_id", None)
                        or self.plan["extractor_model"],
                    },
                },
                private=self.private,
            )
            failed_usage.unlink(missing_ok=True)
        elif usage:
            write_json(failed_usage, usage, private=self.private, durable=True)
        return out

    def _paths(self, profile, question):
        qid = question["id"]
        return (
            self.directory / f"{qid}.json",
            self.directory / qid / f"{profile.arm_id}.json",
        )

    def _render(self, profile, question, written, *, rewrite=False):
        # Verbatim and research-brief profiles also get one chance to use a safe rewrite.
        facet_hit = (written or {}).get("facets_blocked_term_index")
        if facet_hit is not None and (profile.query_variant or "FACETS" in slots(profile.params)):
            return {}, facet_hit
        effective = {**question, "text": written["objective"]} if rewrite else question
        values = placeholders(
            effective,
            profile,
            self.plan["shared"],
            self.plan["today"],
            writer=written,
            extractor_model=self.plan["extractor_model"],
        )
        body = request_body(profile, effective, values)
        url, body = request_target(profile.method, profile.endpoint, body)
        return values, self.guard.match(url if body is None else [url, body])

    def prepare(self, profile, question):
        base, retry = self._paths(profile, question)
        if retry.is_file():
            return self._render(profile, question, read_json(retry), rewrite=True)
        written = None
        if profile.needs_writer:
            qid = question["id"]
            if qid in self.invalid_questions:
                raise WriterReplyError(self.invalid_questions[qid])
            if qid not in self.shared_queries:
                try:
                    self.shared_queries[qid] = (
                        read_json(base) if base.is_file() else self._write(base, question)
                    )
                except WriterReplyError as exc:
                    self.invalid_questions[qid] = str(exc)
                    raise
            written = self.shared_queries[qid]
        values, hit = self._render(profile, question, written)
        if hit is None or profile.query_variant:
            return values, hit
        return self._render(
            profile, question, self._write(retry, question, rewrite=True), rewrite=True
        )

    def coverage(self):
        covered, pending = [], []
        for cell in self.plan["cells"]:
            qid, arm = cell["question_id"], cell["arm_id"]
            label = f"{qid}/{arm}"
            if cell["done"]:
                record = read_json(cell_path(Path(self.plan["run_dir"]), qid, arm))
                entry = {"cell": label, "blocked": record["status"] == "blocked_term"}
                if record.get("async_run_handle"):
                    entry["async_followup_error"] = record["error_class"]
                covered.append(entry)
                continue
            profile, question = (
                self.plan["profiles"][arm],
                self.plan["set"].question(qid),
            )
            base, retry = self._paths(profile, question)
            if retry.is_file():
                _, hit = self._render(profile, question, read_json(retry), rewrite=True)
            elif profile.needs_writer and base.is_file():
                _, hit = self._render(profile, question, read_json(base))
            elif not profile.needs_writer:
                _, hit = self._render(profile, question, None)
            else:
                pending.append(label)
                continue
            covered.append({"cell": label, "blocked": hit is not None})
        return covered, pending


def _ledger(plan):
    return Ledger(
        Path(plan["run_dir"]) / "ledger.json",
        max_usd=plan["max_usd"],
        arm_caps=plan["arm_caps_usd"],
        persist_reservations=True,
        private=plan["topic"].visibility == "private",
    )


def _arm_cap_shortfalls(plan, ledger):
    estimates = {}
    for cell in plan["cells"]:
        if not cell["done"]:
            arm = cell["arm_id"]
            estimates[arm] = estimates.get(arm, 0.0) + cell["est_usd"]
    shortfalls = []
    for arm, estimate in estimates.items():
        cap = ledger.arm_caps[arm]
        spent = ledger.spent.get(arm, 0.0)
        held = ledger.reserved.get(arm, 0.0)
        if spent + held + estimate > cap + 1e-9:
            shortfalls.append(
                {
                    "arm_id": arm,
                    "cap_usd": cap,
                    "spent_usd": spent,
                    "held_usd": held,
                    "est_usd": round(estimate, 10),
                }
            )
    return shortfalls


def topic_dry_run(plan):
    queries = QueryWriter(plan)
    covered, pending = queries.coverage()
    questions = [plan["set"].question(qid) for qid in plan["questions"]]
    ledger = _ledger(plan)
    shortfalls = _arm_cap_shortfalls(plan, ledger)
    view = dry_run_view(plan)
    view.update(
        **plan["identity"],
        extractor_model=plan["extractor_model"],
        frozen_on=plan["set"].raw.get("frozen_on"),
        question_metadata=[
            {key: q.get(key) for key in ("id", "cluster", "generated", "priority")}
            for q in questions
        ],
        spent_usd=round(sum(ledger.spent.values()), 4),
        held_usd=round(sum(ledger.reserved.values()), 4),
        fits_cap=ledger.total() + plan["est_usd_total"] <= plan["max_usd"] + 1e-9,
        fits_arm_caps=not shortfalls,
        arm_cap_shortfalls=shortfalls,
        max_model_calls=plan["max_model_calls"],
        model_calls_used=queries.calls,
        outbound_guard={
            "never_send_terms": len(plan["topic"].never_send),
            "static_check": "questions and context clean",
            "final_request_block_count": "checked at run time",
            "cached_block_count": sum(entry["blocked"] for entry in covered),
            "cached_cells": covered,
            "unchecked_cells": pending,
            "cached_check_note": "First-request hits on unfinished cells can trigger a rewrite at run time.",
        },
        execution="No calls made. Nothing written.",
    )
    return view


def _dollars(amount):
    return format(Decimal(str(amount)).normalize(), "f")


def _check_cap(plan):
    ledger = _ledger(plan)
    estimate = plan["est_usd_total"]
    cap = plan["max_usd"]
    if ledger.total() + estimate > cap + 1e-9:
        held = sum(ledger.reserved.values())
        spent = sum(ledger.spent.values())
        across_resumes = (
            f" plus ${held:.2f} held for interrupted requests" if held else ""
        )
        raise TopicError(
            f"estimated ${estimate:.2f} plus ${spent:.2f} already spent{across_resumes} "
            f"exceeds --max-usd ${cap:.2f}. "
            "Drop generated questions first, then low-priority questions using --questions."
        )
    shortfalls = _arm_cap_shortfalls(plan, ledger)
    if shortfalls:
        details = []
        for item in shortfalls:
            held = item["held_usd"]
            across_resumes = (
                f" plus ${_dollars(held)} held for interrupted requests" if held else ""
            )
            details.append(
                f"{item['arm_id']}: estimated ${_dollars(item['est_usd'])} plus "
                f"${_dollars(item['spent_usd'])} already spent{across_resumes} "
                f"exceeds arm cap ${_dollars(item['cap_usd'])}"
            )
        if any(item["held_usd"] for item in shortfalls):
            details.append("Use --release-confirmed-hold for requests confirmed not to have incurred spend.")
        details.append("Use --questions to narrow the pass.")
        raise TopicError("\n".join(details))


def release_topic_hold(plan, release):
    arm, _, amount = release.partition("=")
    try:
        usd = float(amount)
    except ValueError:
        raise TopicError("--release-confirmed-hold requires ARM=USD") from None
    run_dir = Path(plan["run_dir"])
    _check_run_path(run_dir, plan["state_root"], plan["topic"].visibility)
    try:
        fd = os.open(run_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except (FileNotFoundError, NotADirectoryError):
        raise TopicError("releasing a hold requires an existing topic run") from None
    except OSError as exc:
        if exc.errno == ELOOP:
            raise TopicError(
                "releasing a hold requires a topic run without symbolic links"
            ) from None
        raise
    try:
        flock(fd, LOCK_EX)
        previous = _resume_manifest(plan)
        if not previous:
            raise TopicError("releasing a hold requires an existing topic run")
        recovery_plan = {**plan, "max_usd": previous["max_usd"]}
        recover_topic_cells(recovery_plan, private=plan["topic"].visibility == "private")
        ledger = _ledger(recovery_plan)
        ledger.release_confirmed_hold(arm, usd)
        return {"run_id": plan["run_id"], "held_usd": ledger.reserved[arm]}
    finally:
        os.close(fd)


def _practice_tiers(sources):
    defaults = read_json(module_root() / "config/topic/practice-tiers.json")
    return {
        tier: list(dict.fromkeys([*defaults[tier], *sources.get(tier, ())]))
        for tier in PRACTICE_TIERS
    }


def execute_topic_run(plan, *, writer=None, transport=None, **runner_options):
    run_dir = Path(plan["run_dir"])
    topic = plan["topic"]
    private = topic.visibility == "private"
    _check_run_path(run_dir, plan["state_root"], topic.visibility)
    if not run_dir.exists():
        _check_cap(plan)
    run_dir.mkdir(mode=0o700 if private else 0o777, parents=True, exist_ok=True)
    # A single process owns the model counter, spend ledger and cell cache.
    fd = os.open(run_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        flock(fd, LOCK_EX)
        if private:
            os.fchmod(fd, 0o700)
        fresh = plan_run(plan["set"], **plan["options"])
        plan = {**plan, **fresh, "max_model_calls": plan["max_model_calls"]}
        previous = _resume_manifest(plan)
        _apply_resume_settings(plan, previous)
        # A response staged by a stopped run is finished before the cap is checked or
        # any cell is admitted: its held estimate is replaced by its recorded cost.
        if recover_topic_cells(plan, private=private):
            fresh = plan_run(plan["set"], **plan["options"])  # Finished cells are done.
            plan = {**plan, **fresh, "max_model_calls": plan["max_model_calls"]}
            _apply_resume_settings(plan, previous)
        _check_cap(plan)
        queries = QueryWriter(plan, writer)
        if queries.calls > plan["max_model_calls"]:
            raise TopicError(
                "this run has already exceeded the requested --max-model-calls"
            )
        clusters = {
            **previous.get("question_clusters", {}),
            **{
                qid: plan["set"].question(qid).get("cluster")
                for qid in plan["questions"]
            },
        }
        sources = {
            "prefer": list(topic.sources.prefer),
            "avoid": list(topic.sources.avoid),
            **{
                tier: list(getattr(topic.sources, tier))
                for tier in PRACTICE_TIERS
                if topic.kind == "practice"
            },
        }
        practice_tiers = previous.get("practice_tiers")
        if topic.kind == "practice" and practice_tiers is None:
            practice_tiers = _practice_tiers(sources)
        result = run(
            {**plan, "query_writer_questions": []},
            manifest_fields={
                **plan["identity"],
                "topic_path": previous.get("topic_path", plan["topic_path"]),
                "set_path": plan["set_path"],
                "default_freshness_days": topic.defaults.freshness_days,
                "question_clusters": clusters,
                "max_usd": previous.get("max_usd", plan["max_usd"]),
                "max_model_calls": previous.get(
                    "max_model_calls", plan["max_model_calls"]
                ),
                "sources": sources,
                **(
                    {"practice_tiers": practice_tiers}
                    if practice_tiers is not None
                    else {}
                ),
            },
            prepare_cell=queries.prepare,
            followup_model=queries.gap,
            avoid_domains=topic.sources.avoid,
            private=private,
            transport=transport,
            wrap_transport=lambda inner: GuardedTransport(inner, queries.guard),
            **runner_options,
        )
        held = sum(_ledger(plan).reserved.values())
        if "previous_run" in plan["identity"]:
            result.update(
                previous_run=plan["identity"]["previous_run"],
                questions=plan["questions"],
            )
        return {**result, "model_calls_used": queries.calls, "held_usd": round(held, 4)}
    finally:
        os.close(fd)
