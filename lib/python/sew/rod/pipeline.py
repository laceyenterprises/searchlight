"""Run the desk's frozen plan using the bench's collection and grading stages."""

import html
import json
import random
import time
from collections import defaultdict
from dataclasses import fields
from datetime import UTC, datetime
from threading import Event
from types import SimpleNamespace
from urllib.parse import urlsplit

from ..insight import grade, receipts, rubric, rubric_reports
from ..insight.catalog import load_shared
from ..insight.queries import write_queries
from ..judge_transport import JudgeTransportError
from ..kernel import HostKernel, KernelError, run_units
from ..kernel.contract import parse_timestamp
from ..topic.artifacts import json_bytes, sha256, write_artifact
from ..topic.catalog import TopicError, parse_topic
from ..topic.brief import _question_brief
from ..topic.citations import check_answer
from ..topic.grade import _redact_stance_text, stance_pairs, source_tier
from ..topic.guards import OutboundGuard
from .credentials import RunKeys
from .deployment import ModelRoute
from .estimate import GRADE_TOKENS, QUERY_TOKENS, REPORT_TOKENS
from .jobs import TERMINAL
from .request import RodError, decode_json
from .retention import Receipt
from .runtime import MAX_MODEL_OUTPUT_TOKENS, LocalRun, ModelCallFailed
from .transport import RunTransport, TransportError, model_target, profile_targets

HTML_POLICY = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'"


class _QueryStop(Exception):
    """Pass run stops through the shared writer's ValueError handler."""


def seconds_until_deadline(document, record):
    minutes = document["caps"]["deadline_minutes"]
    if minutes is None:
        return None
    elapsed = (
        datetime.now(UTC) - datetime.fromisoformat(record["created_at"])
    ).total_seconds()
    return minutes * 60 - elapsed


class RunControl:
    def __init__(self, desk, owner, identifier, hooks, *, request=None):
        self.desk = desk
        self.owner = owner
        self.id = identifier
        self.hooks = hooks
        self.request = request
        self.stage = "queued"
        self.cancelled = Event()
        self.stopping = Event()
        self.run_dir = desk.store.run_dir(identifier)

    def check(self):
        if self.cancelled.is_set() or self.stopping.is_set():
            raise TransportError("run_interrupted")

    def record(self):
        return self.desk.store.rows("jobs", self.id)[0][2]

    def _update(self, apply):
        store = self.desk.store
        with store.transaction():
            _, owner, record, document = store.rows("jobs", self.id)[0]
            if record["state"] in TERMINAL:
                raise TransportError("run_interrupted")
            apply(record)
            store.put_job(owner, record, document)

    def update(self, state, *, reason=None, retry_at=None):
        self.check()
        self._update(
            lambda record: self.desk._set_state(record, state, reason, retry_at)
        )
        self.stage = state

    def progress(self, stage, done, total):
        self._update(
            lambda record: record["progress"].update(
                {stage: {"done": done, "total": total}}
            )
        )

    def _unit_state(self, state, stage):
        if state["status"] == "held":
            reason = state.get("reason")
            if reason not in {
                "provider_quota_exhausted",
                "sign_in_required",
                "window_pacing",
                "worker_unavailable",
            }:
                reason = "unit_held"
            try:
                retry = parse_timestamp(state["retry_at"]).isoformat()
            except (KeyError, ValueError, TypeError):
                retry = None
            self.update("held", reason=reason, retry_at=retry)
        elif self.record()["state"] == "held":
            self.update(stage)

    def run_units(self, app, planned, *, stage):
        """Drive an SDK unit batch and publish its live holds on the run."""
        self.check()
        if self.record()["retention"] != "standard":
            raise TransportError("local_api_route_required")
        kernel = self.desk.kernel or HostKernel(self.desk.config.host)
        active = set()

        def state_changed(item, state):
            unit = item.unit["unit_id"]
            if state["status"] in TERMINAL:
                active.discard(unit)
            else:
                active.add(unit)
            self._unit_state(state, stage)

        def pause(seconds):
            stop = time.monotonic() + seconds
            while (remaining := stop - time.monotonic()) > 0:
                self.check()
                self.cancelled.wait(min(0.25, remaining))

        try:
            return list(
                run_units(kernel, app, planned, sleep=pause, on_state=state_changed)
            )
        finally:
            if self.cancelled.is_set():
                for unit in active:
                    try:
                        kernel.cancel(app, unit)
                    except KernelError:
                        continue

    def save_receipt(self, receipt):
        document = self.desk.store.receipt(receipt)
        self._update(
            lambda record: record.update(receipt=document, spend_usd=receipt.cost_usd)
        )

    def reserve(self, upper, model):
        def apply(record):
            accounting = record.setdefault(
                "accounting", {"allowance_usd": 0.0, "model_calls": 0}
            )
            accounting["allowance_usd"] += upper
            accounting["model_calls"] += int(model)

        self._update(apply)

    def release(self, upper, charged):
        def apply(record):
            accounting = record["accounting"]
            accounting["allowance_usd"] = max(
                0.0, accounting["allowance_usd"] - upper + charged
            )

        self._update(apply)


def _setups(document, deployment):
    return [
        deployment.setups[arm]
        for arm in dict.fromkeys(cell["arm_id"] for cell in document["cells"])
    ]


def _targets(document, deployment):
    return [
        *(
            target
            for setup in _setups(document, deployment)
            if not setup.profile.harness
            for target in profile_targets(setup)
        ),
        *(
            model_target(ModelRoute(step["provider"], step["model"]))
            for step in document["steps"]
            if "model" in step
        ),
    ]


def validate_execution(document, deployment):
    if (
        document["retention"] == "standard"
        and deployment.kernel != "local"
        and (
            any("model" in step for step in document["steps"])
            or any(setup.route == "agent" for setup in _setups(document, deployment))
        )
    ):
        raise TransportError("kernel_unavailable")


def validate_keys(mode, byok, document, deployment):
    if not isinstance(byok, dict):
        raise RodError("Provide BYOK keys as a provider-to-key object.")
    with RunKeys(mode, byok).scope() as keys:
        if keys.contains(document):
            raise RodError("An API key appears in the plan.")
        if mode == "byok":
            if any(setup.profile.harness for setup in _setups(document, deployment)):
                raise RodError("Subscription agent setups require host keys.")
            for target in _targets(document, deployment):
                keys.resolve(target.credential)


class _Checkpoints:
    def __init__(self, control, keys, standard):
        self.control = control
        self.keys = keys
        self.root = control.run_dir / "checkpoints" if standard else None
        self.memory = {}

    def get(self, key, run):
        self.control.check()
        if key in self.memory:
            return self.memory[key]
        path = self.root / (sha256(key.encode()) + ".json") if self.root else None
        if path and path.is_file():
            result = json.loads(path.read_bytes())
        else:
            result = run()
            if self.keys.contains(result):
                raise TransportError("credential_in_response")
            if path:
                write_artifact(path, json_bytes(result))
        self.memory[key] = result
        return result


def _output_limit_reached(target, body):
    try:
        if target.provider == "anthropic":
            return body.get("stop_reason") == "max_tokens"
        if target.provider == "xai":
            return body["incomplete_details"]["reason"] == "max_output_tokens"
        return body["choices"][0].get("finish_reason") == "length"
    except (AttributeError, IndexError, KeyError, TypeError):
        return False


def _json_reply(target, body):
    try:
        if target.provider == "anthropic":
            text = "".join(
                part["text"] for part in body["content"] if part["type"] == "text"
            )
        elif target.provider == "xai":
            text = body.get("output_text") or "".join(
                part["text"]
                for item in body["output"]
                for part in item.get("content", [])
                if part["type"] == "output_text"
            )
        else:
            text = body["choices"][0]["message"]["content"]
        text = text.strip()
        if text.startswith("```json\n") and text.endswith("```"):
            text = text[8:-3]
        reply = decode_json(text.encode("utf-8"))
        if not isinstance(reply, dict):
            raise ValueError
        return reply
    except (
        AttributeError,
        IndexError,
        KeyError,
        RecursionError,
        TypeError,
        ValueError,
    ):
        raise JudgeTransportError("response_not_json", retryable_reply=True) from None


def run_pipeline(control, document, byok):
    deployment = control.desk.deployment
    standard = document["retention"] == "standard"
    record = control.record()
    request = control.request or SimpleNamespace(
        retention="standard", keys=document["keys"]
    )
    validate_execution(document, deployment)
    remaining = seconds_until_deadline(document, record)
    deadline = time.monotonic() + remaining if remaining is not None else None
    topic = parse_topic(document["topic_yaml"])
    receipt = Receipt(tuple(record["receipt"]["setups"]))
    for attr in fields(Receipt):
        setattr(receipt, attr.name, record["receipt"][attr.name])
    with RunKeys(document["keys"], byok).scope(private=not standard) as keys:
        checkpoints = _Checkpoints(control, keys, standard)
        if standard:
            control.run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

        def save_probe(fee):
            receipt.collection_fees.append(fee)
            receipt.meter(fee["usd"], fee["tokens"])
            control.save_receipt(receipt)

        http = RunTransport(
            request,
            deployment,
            keys,
            _targets(document, deployment),
            guard=OutboundGuard(topic.never_send),
            cap=document["caps"]["max_usd"],
            transport=control.desk.transport,
            hooks=control.hooks,
            deadline=deadline,
            record_probe=save_probe,
            before_send=control.check,
            current_deployment=lambda: control.desk.deployment,
        )
        local = None
        try:
            receipt.zdr_basis.update(http.bases)
            control.save_receipt(receipt)
            http.preflight()
            accounting = record.get("accounting", {})
            local = LocalRun(
                {
                    **document,
                    "run_date": datetime.fromisoformat(record["created_at"]).date(),
                },
                deployment,
                keys,
                http,
                receipt,
                control.save_receipt,
                control.hooks,
                fetch_page=None,
                deadline=deadline,
                before_call=control.check,
                reserve=control.reserve,
                release=control.release,
                spent=accounting.get("allowance_usd", 0),
                model_calls=accounting.get("model_calls", 0),
            )
            report, evidence = _run_steps(
                control, local, checkpoints, document, deployment, topic
            )
            if http.failure:
                raise TransportError(http.failure)
            if keys.contains([report, evidence]):
                raise TransportError("credential_in_response")
            if standard and document["publication_grade"]:
                write_artifact(control.run_dir / "evidence.json", json_bytes(evidence))
            report["receipt"] = control.desk.store.receipt(receipt)
            return _bundle(report)
        finally:
            if local is not None:
                local.close()
            http.close()


def _run_steps(control, local, checkpoints, document, deployment, topic):
    frozen = document["frozen_set"]
    questions = {q["id"]: q for q in frozen["questions"]}
    arms = [setup.profile.arm_id for setup in _setups(document, deployment)]
    shared = load_shared()
    guard = OutboundGuard(topic.never_send)

    def model(target, limit, *, grow_on_length=False):
        def send(payload):
            nonlocal limit
            try:
                body = local.model(target, payload, max_output_tokens=limit)
            except TopicError:
                raise TransportError("never_send_blocked") from None
            if grow_on_length and _output_limit_reached(target, body):
                limit = min(MAX_MODEL_OUTPUT_TOKENS, 2 * limit)
                raise JudgeTransportError("model_output_limit", retryable_reply=True)
            return _json_reply(target, body)

        return send

    query = model(deployment.query_writer, QUERY_TOKENS[1][1])
    writer = verify = model(deployment.writer, GRADE_TOKENS[1][1])
    report_writer = model(deployment.writer, REPORT_TOKENS[1][1])

    def query_for_writer(payload):
        try:
            return query(payload)
        except TransportError as exc:
            raise _QueryStop from exc

    def collect(qid, arm):
        setup = deployment.setups[arm]
        question = questions[qid]
        written = None
        if setup.profile.needs_writer:
            try:
                written = checkpoints.get(
                    f"query:{qid}",
                    lambda: write_queries(
                        query_for_writer,
                        shared,
                        question,
                        blocked_text=lambda text: guard.match(text) is not None,
                    ),
                )
            except _QueryStop as exc:
                raise exc.__cause__ from None

        def gap(payload):
            if guard.match(payload) is not None:
                return None, {"model_calls": 0, "status": "blocked_term"}
            try:
                return query(payload), {"model_calls": 1, "status": "ok"}
            except (JudgeTransportError, ModelCallFailed):
                return None, {"model_calls": 1, "status": "model_error"}

        return local.collect(
            arm,
            question,
            writer=written,
            followup_model=gap,
            avoid_domains=topic.sources.avoid,
        )

    def capture(url):
        try:
            page = local.capture(url)
            guard.check(page.get("text", ""))
            return page
        except TopicError:
            return {"status": "capture_failed"}

    cells, available = {}, set()
    for index, cell in enumerate(document["cells"], 1):
        qid, arm = cell["question_id"], cell["arm_id"]
        if deployment.setups[arm].profile.sha256 != cell["profile_digest"]:
            raise TransportError("profile_changed")
        cell = checkpoints.get(
            f"cell:{qid}:{arm}", lambda: _inline_cell_response(collect(qid, arm))
        )
        cell = _inline_cell_response(cell)
        if cell.get("status") in {"ok", "partial"}:
            if deployment.setups[arm].profile.kind == "results":
                items = [
                    item for item in cell.get("items", ()) if guard.match(item) is None
                ]
                cell = {**cell, "items": items}
                if items:
                    available.add((qid, arm))
            elif (material := rubric_reports.native_material(cell)) and guard.match(
                material
            ) is None:
                available.add((qid, arm))
        cells[qid, arm] = cell
        control.progress("collect", index, len(document["cells"]))
    if not available:
        raise TransportError("collection_failed")

    claims = defaultdict(list)
    clusters, pages, pairs, sources, pool = {}, {}, {}, {}, {}
    seed = None
    if document["diligence"] == "verified":
        control.update("grading")
        seed = checkpoints.get(
            "grading-seed", lambda: random.SystemRandom().getrandbits(32)
        )
        for index, ((qid, arm), cell) in enumerate(cells.items(), 1):
            if (qid, arm) not in available:
                control.progress("extract", index, len(cells))
                continue
            extracted = checkpoints.get(
                f"extract:{qid}:{arm}",
                lambda: grade.extract_cell(
                    writer,
                    questions[qid]["text"],
                    cell,
                    extraction_version=grade.EXTRACT_V1,
                ),
            )
            claims[qid].extend(
                {**claim, "id": f"{arm}#{i}", "arm_id": arm, "question_id": qid}
                for i, claim in enumerate(extracted, 1)
            )
            control.progress("extract", index, len(cells))
        texts = defaultdict(set)
        for claim in (claim for rows in claims.values() for claim in rows):
            if claim.get("url"):
                texts[claim["url"]].add(claim["text"])
        verified = {}
        for index, (url, values) in enumerate(sorted(texts.items()), 1):
            page = pages[url] = checkpoints.get(f"page:{url}", lambda: capture(url))
            sources[url] = _source(
                url, topic.sources.prefer, [q["text"] for q in questions.values()]
            )
            sources[url]["capture_status"] = page["status"]
            verified[url] = checkpoints.get(
                f"verify:{url}",
                lambda: (
                    grade.verify_page(
                        verify,
                        page["text"],
                        sorted(values),
                        rng=random.Random(f"{seed}:{grade._page_key(url)}"),
                        arm_ids=arms,
                    )
                    if page["status"] == "captured"
                    else {}
                ),
            )
            control.progress("verify", index, len(texts))
        for qid, rows in claims.items():
            groups, _ = checkpoints.get(
                f"cluster:{qid}",
                lambda: grade.cluster_claims(
                    verify,
                    rows,
                    rng=random.Random(f"{seed}:{qid}:pairs"),
                    arm_ids=arms,
                    exact_duplicates=True,
                ),
            )
            supported = {
                claim["id"]: claim
                for claim in rows
                if verified.get(claim["url"], {}).get(claim["text"]) == 1
            }
            cluster = {
                "clusters": [
                    {"id": f"{qid}-k{i}", "members": group}
                    for i, group in enumerate(groups, 1)
                ]
            }
            clusters[qid] = {
                row["id"]: [
                    supported[key] for key in row["members"] if key in supported
                ]
                for row in cluster["clusters"]
                if supported.keys() & set(row["members"])
            }
            if document["publication_grade"]:
                support = {(qid, key): 1 for key in supported}
                findings = grade.judged_texts(cluster, rows, support, qid)
                values = checkpoints.get(
                    f"value:{qid}",
                    lambda: grade.value_findings(
                        verify,
                        findings,
                        question=questions[qid]["text"],
                        context=frozen["context_for_judges"],
                        baseline=None,
                        rng=random.Random(f"{seed}:{qid}:value"),
                        arm_ids=arms,
                    ),
                )
                pool[qid] = rubric.pooled_facts(
                    qid, rows, cluster, {"values": values}, support, pages
                )
            redact = _redact_stance_text(arms, question=questions[qid]["text"])
            findings = [
                {
                    "id": key,
                    "text": redact(
                        min(
                            (claim["text"] for claim in group),
                            key=lambda text: (-len(text), text),
                        )
                    ),
                }
                for key, group in clusters[qid].items()
            ]
            pairs[qid] = checkpoints.get(
                f"stance:{qid}", lambda: stance_pairs(qid, findings, arms, seed, verify)
            )

    control.update("writing")
    reports = {}
    for (qid, arm), cell in cells.items():
        if (qid, arm) not in available:
            reports[qid, arm] = ("", [])
        elif deployment.setups[arm].profile.kind == "results":
            material = checkpoints.get(
                f"report:{qid}:{arm}",
                lambda: grade._ask(
                    report_writer,
                    rubric_reports.writer_payload(questions[qid]["text"], cell),
                    rubric_reports.writer_brief,
                ),
            )
            reports[qid, arm] = material, [item["url"] for item in cell["items"]]
        else:
            reports[qid, arm] = rubric_reports.native_material(cell) or ("", [])
    briefs = []
    for qid, question in questions.items():
        if document["diligence"] == "verified":

            def brief():
                conflicts = [
                    pair for pair in pairs.get(qid, []) if pair["label"] == "conflict"
                ]
                return _question_brief(
                    question,
                    clusters.get(qid, {}),
                    conflicts,
                    sources,
                    writer=writer,
                    checker=lambda answer, evidence: check_answer(
                        answer, evidence, judge=query, arms=arms
                    ),
                )

            briefs.append(checkpoints.get(f"brief:{qid}", brief))
        elif document["diligence"] == "cited":

            def cited():
                evidence = {
                    f"k{i}": [{"text": text, "url": url} for url in urls]
                    for i, ((question_id, _), (text, urls)) in enumerate(
                        reports.items(), 1
                    )
                    if question_id == qid and urls
                }
                return _question_brief(
                    question,
                    evidence,
                    [],
                    {
                        url: _source(url, topic.sources.prefer, [question["text"]])
                        for group in evidence.values()
                        for claim in group
                        if (url := claim["url"])
                    },
                    writer=writer,
                    checker=lambda answer, claims: check_answer(
                        answer, claims, judge=query, arms=arms
                    ),
                )

            briefs.append(checkpoints.get(f"brief:{qid}", cited))

    rubric_result = None
    if document["publication_grade"]:
        control.update("grading")
        rubric_result = _publication(
            checkpoints, document, cells, reports, questions, pages, pool, seed, model
        )
        control.update("writing")
    manifest = {
        "topic_digest": frozen["topic_digest"],
        "set_digest": sha256(json_bytes(frozen)),
        "cells": document["cells"],
        "steps": document["steps"],
        **(
            {
                "seed": seed,
                "extraction_version": grade.EXTRACT_V1,
                "extract_mode": "per-cell",
                "cluster_version": grade.CLUSTER_VERSION,
                "verify_version": grade.VERIFY_VERSION,
            }
            if seed is not None
            else {}
        ),
        **document["manifest_fields"],
    }
    evidence = {
        "manifest": manifest,
        "pages": [
            {"url": url, "sha256": sha256(json_bytes(page)), "page": page}
            for url, page in sorted(pages.items())
        ],
    }
    report = {
        "title": frozen["title"],
        "retention": document["retention"],
        "diligence": document["diligence"],
        "questions": [
            {
                "question": questions[qid]["text"],
                "setup": arm,
                "answer": text,
                "sources": urls,
                **(
                    {"collection_status": _skipped_status(cells[qid, arm])}
                    if (qid, arm) not in available
                    else {}
                ),
            }
            for (qid, arm), (text, urls) in reports.items()
        ],
        "briefs": briefs,
        "rubric": rubric_result,
        "kit": document["kit"],
        "kit_fields": document["kit_fields"],
        "verification": {
            "claims": sum(map(len, claims.values())),
            "supported": sum(
                len(group)
                for by_question in clusters.values()
                for group in by_question.values()
            ),
            "contested_pairs": sum(
                pair["label"] == "conflict"
                for findings in pairs.values()
                for pair in findings
            ),
        },
        "manifest_digest": sha256(json_bytes(manifest))
        if document["retention"] == "standard"
        else None,
    }
    return report, evidence


def _inline_cell_response(cell):
    if receipts.PENDING_KEY in cell:
        cell = {**cell, "response": receipts.full_response(cell)}
        del cell[receipts.PENDING_KEY]
    return cell


def _skipped_status(cell):
    status = cell.get("status")
    if status in {"empty", "refused", "temporarily_unavailable"}:
        return status
    if status in {"ok", "partial"}:
        return "no_usable_material"
    return "failed"


def _source(url, preferred, questions):
    parts = urlsplit(url)
    domain = parts.hostname or ""
    return {
        "tier": source_tier(domain, parts.path, questions, preferred),
        "domain": domain,
    }


def _publication(
    checkpoints, document, cells, reports, questions, pages, pool, seed, model
):
    pins = {
        role: ModelRoute(step["provider"], step["model"])
        for step in document["steps"]
        for role in rubric.ROLES
        if step["id"] == f"rubric_{role}"
    }
    profiles = {arm: {} for _, arm in cells}

    class Pages(dict):
        def get(self, key, default=None):
            return super().get(key, {} if default is None else default)

    pages = Pages(pages)
    blind = rubric_reports.Blinding(profiles, cells.values(), pages)
    blind.register(
        [
            *(url for _, urls in reports.values() for url in urls),
            *(fact["source_url"] for view in pool.values() for fact in view["facts"]),
        ]
    )
    context = document["frozen_set"]["context_for_judges"]
    blinding = {
        qid: blind.for_question(question["text"], context)
        for qid, question in questions.items()
    }
    normalized, evidence, materials, missing = {}, {}, {}, []
    for key, (text, urls) in reports.items():
        if not text:
            missing.append(
                {"question": key[0], "arm": key[1], "reason": "no report material"}
            )
            continue
        report, evidence[key] = rubric_reports.normalize(text, urls, blinding[key[0]])
        normalized[key] = {"report": report, "words": rubric_reports.length(report)}
        materials[key] = ("written", text, urls)
    fact_batches = {
        qid: list(
            rubric._fact_batches(
                pool.get(qid, {}).get("facts", []), pages, blinding[qid]
            )
        )
        for qid in questions
    }
    schedule = rubric._plan(
        sorted(questions), sorted(profiles), materials, missing, fact_batches, 6, seed
    )

    class Calls:
        def batch(self, tasks):
            for task in tasks:
                target = pins[task.role]
                limit = REPORT_TOKENS[1][1]
                if task.stage == "claim_inventory":
                    # Allow for the verbatim quote, restated claim and JSON fields.
                    report_bytes = len(task.payload["report"]["brief"].encode("utf-8"))
                    limit = min(MAX_MODEL_OUTPUT_TOKENS, max(limit, report_bytes))

                send = model(target, limit, grow_on_length=True)

                def invoke():
                    if task.stage == "claim_inventory":
                        return rubric._inventory(
                            lambda *_: send, task.payload, task.blind
                        )
                    return grade._ask(
                        send, task.payload, rubric._check(task.stage, task.payload)
                    )

                yield checkpoints.get(f"rubric:{task.key(target.model)}", invoke)

    calls = Calls()
    coverage = rubric._coverage(schedule, fact_batches, normalized, pool, calls)
    pairwise, _ = rubric._pairs(
        schedule,
        normalized,
        {
            qid: blinding[qid].text(question["text"])
            for qid, question in questions.items()
        },
        {qid: blinding[qid].text(context) for qid in questions},
        rubric._rubric(),
        calls,
    )
    faithfulness, _ = rubric._faithfulness(
        normalized, evidence, pages, blinding, calls, seed
    )
    rows = [
        {
            "question": qid,
            "arm": arm,
            "judges": {
                role: {
                    "coverage": coverage[qid, arm, role],
                    "faithfulness": faithfulness[qid, arm, role],
                }
                for role in rubric.ROLES
            },
        }
        for qid, arm in normalized
    ]
    return {
        "version": rubric.VERSION,
        "judges": {role: target.provider for role, target in pins.items()},
        "rows": rows,
        "skipped_cells": missing,
        "binary_agreement": rubric.stats.metric_agreement(rows, rubric.ROLES),
        "pairwise": rubric.stats.pairwise_summary(
            sorted(questions), sorted(profiles), pairwise, rubric.ROLES, seed
        ),
    }


def _bundle(report):
    lines = [f"# {report['title']}"]
    if report["retention"] != "standard":
        lines += [
            "",
            "This run cannot be reproduced or re-graded. The report expires after one hour.",
        ]
    for row in report["briefs"]:
        lines += ["", f"## {row['question']}", "", *(row["answer"] or row["gaps"])]
    for row in report["questions"]:
        lines += [
            "",
            f"## {row['question']} ({row['setup']})",
            "",
            row["answer"],
            "",
            *row["sources"],
        ]
        if "collection_status" in row:
            status = row["collection_status"].replace("_", " ")
            lines.append(f"Collection skipped: {status}.")
    text = "\n".join(lines) + "\n"
    markup = f'<!doctype html><html lang="en"><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="{html.escape(HTML_POLICY, quote=True)}"><title>Research report</title><pre>{html.escape(text)}</pre></html>'
    return {"md": text, "html": markup, "json": report}
