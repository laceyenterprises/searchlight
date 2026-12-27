"""Run the desk's frozen plan using the bench's collection and grading stages."""

import json
import random
import time
from collections import Counter, defaultdict
from dataclasses import fields, replace
from datetime import UTC, datetime
from threading import Event
from types import SimpleNamespace
from urllib.parse import urlsplit

from ..insight import grade, receipts, rubric, rubric_reports
from ..insight.catalog import load_shared
from ..insight.queries import write_queries
from ..judge_transport import JudgeTransportError
from ..kernel import KernelError, run_units
from ..kernel.contract import parse_timestamp
from ..kernel.submission import (
    TRANSIENT_READ_ERRORS,
    UnitSubmissionRejected,
    retry_internal_error,
)
from ..topic.artifacts import json_bytes, sha256, write_artifact
from ..topic.catalog import TopicError, parse_topic
from ..topic.brief import _question_brief
from ..topic.citations import check_answer
from ..topic.grade import _redact_stance_text, stance_pairs, source_tier
from ..topic.guards import OutboundGuard
from .credentials import ALIASES, DirectKeyUnavailable, RunKeys
from .deployment import ModelRoute, pool_route, pooled, unit_agent
from .estimate import GRADE_TOKENS, QUERY_TOKENS, REPORT_TOKENS, STEP_ROLES
from .jobs import TERMINAL, encode
from .options import provider_option
from .report import render_bundle
from .report_cost import call_charge, cost_receipt
from .request import RodError, decode_json
from .retention import Receipt
from .runtime import (
    MAX_MODEL_OUTPUT_TOKENS,
    LocalRun,
    ModelCallFailed,
    UnitAttachmentUnavailable,
)
from .team import AgreementJudgeUnavailable, TeamUnits, UnitOutputLimit
from .transport import RunTransport, TransportError, model_target, profile_targets


class _QueryStop(Exception):
    """Pass run stops through the shared writer's ValueError handler."""


def _evidence_digest(document):
    return sha256(encode(document).encode("utf-8"))


def seconds_until_deadline(document, record):
    minutes = document["caps"]["deadline_minutes"]
    if minutes is None:
        return None
    elapsed = (
        datetime.now(UTC) - datetime.fromisoformat(record["created_at"])
    ).total_seconds()
    return minutes * 60 - elapsed


class RunControl:
    def __init__(self, desk, owner, identifier, hooks, *, kernel_name, request=None):
        self.desk = desk
        self.owner = owner
        self.id = identifier
        self.hooks = hooks
        self.request = request
        self.kernel_name = kernel_name
        self.stage = "queued"
        # The last working stage, which a resumed unit returns the job to.
        self.phase = "collecting"
        self.checkpoint = None
        self.previous_checkpoints = {}
        self._kernel = None
        self.deadline = None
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
        if state != "held":
            self.phase = state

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

    def kernel(self):
        if self._kernel is None:
            self._kernel = self.desk.unit_kernel(self.kernel_name)
        return self._kernel

    def unit_clock(self):
        self.check()
        now = time.monotonic()
        if self.deadline is not None and now >= self.deadline:
            raise TransportError("deadline_exceeded")
        return now

    def run_units(
        self,
        app,
        planned,
        *,
        stage,
        reattach=False,
        allow_submit=True,
        before_submit=None,
    ):
        """Drive an SDK unit batch and publish its live holds on the run."""
        active = {item.unit["unit_id"] for item in planned} if reattach else set()
        admitted = set()
        expired = False

        def state_changed(item, state):
            unit = item.unit["unit_id"]
            admitted.add(unit)
            if state["status"] in TERMINAL:
                active.discard(unit)
            else:
                active.add(unit)
            self.unit_clock()
            self._unit_state(state, stage)

        def pause(seconds):
            stop = self.unit_clock() + seconds
            if self.deadline is not None:
                stop = min(stop, self.deadline)
            while (remaining := stop - self.unit_clock()) > 0:
                self.cancelled.wait(min(0.25, remaining))

        def attachment_unavailable(item):
            reason = (
                "collection_temporarily_unavailable"
                if item.unit["stage"] == "native-cell"
                else "model_temporarily_unavailable"
            )
            return UnitAttachmentUnavailable(reason)

        try:
            self.unit_clock()
            if self.record()["retention"] != "standard":
                raise TransportError("local_api_route_required")
            try:
                kernel = self.kernel()
            except TransportError as exc:
                if exc.reason == "kernel_unavailable":
                    raise attachment_unavailable(planned[0]) from exc
                raise
            if reattach:
                attached = []
                for item in planned:
                    uid = item.unit["unit_id"]
                    active.add(uid)
                    try:
                        observed = retry_internal_error(
                            kernel.observe,
                            app,
                            uid,
                            sleep=pause,
                            codes=TRANSIENT_READ_ERRORS,
                        )
                    except KernelError as exc:
                        if exc.code in TRANSIENT_READ_ERRORS:
                            raise attachment_unavailable(item) from exc
                        if exc.code != "unknown_unit" or not allow_submit:
                            raise
                        observed = None
                    attached.append(replace(item, observed=observed))
                planned = attached
            # A submit can be admitted before the host returns its first State.
            active.update(
                item.unit["unit_id"]
                for item in planned
                if item.observed is None or item.observed["status"] not in TERMINAL
            )
            results = list(
                run_units(
                    kernel,
                    app,
                    planned,
                    clock=self.unit_clock,
                    sleep=pause,
                    on_state=state_changed,
                    before_submit=before_submit,
                )
            )
            # The caller settles a collected Result before checking the deadline.
            self.check()
            return results
        except TransportError as exc:
            expired = exc.reason == "deadline_exceeded"
            raise
        except OSError as exc:
            if reattach or admitted:
                raise attachment_unavailable(planned[0]) from exc
            raise
        except KernelError as exc:
            if exc.code in TRANSIENT_READ_ERRORS and (
                reattach
                or admitted
                or all(item.observed is not None for item in planned)
            ):
                raise attachment_unavailable(planned[0]) from exc
            # A failed admission reply can leave an admitted unit without a State.
            if reattach or not isinstance(exc, UnitSubmissionRejected):
                units = {item.unit["unit_id"] for item in planned}
                self._update(
                    lambda record: self.desk._record_cancellations(record, units)
                )
            if reattach and isinstance(exc, UnitSubmissionRejected):
                # A refusal of the resubmission does not establish what the
                # earlier submission spent.
                raise TransportError("kernel_unavailable") from None
            raise
        finally:
            if active and (self.cancelled.is_set() or expired):
                self._update(
                    lambda record: self.desk._record_cancellations(record, active)
                )

    def save_receipt(self, receipt):
        document = self.desk.store.receipt(receipt)
        self._update(
            lambda record: record.update(receipt=document, spend_usd=receipt.cost_usd)
        )

    def reserve(self, upper, model, *, unit=None, key=None, spec=None):
        def apply(record):
            accounting = record.setdefault(
                "accounting", {"allowance_usd": 0.0, "model_calls": 0}
            )
            accounting["allowance_usd"] += upper
            accounting["model_calls"] += int(model)
            if unit is not None:
                accounting.setdefault("pending_units", {})[unit] = upper
                accounting.setdefault("unit_specs", {})[key] = spec

        self._update(apply)

    def release(
        self, upper, charged, *, unit=None, receipt=None, cost=None, refund_model=False
    ):
        def apply(record):
            accounting = record["accounting"]
            accounting["model_calls"] -= int(refund_model)
            accounting["allowance_usd"] = max(
                0.0, accounting["allowance_usd"] - upper + charged
            )
            if unit is not None:
                accounting["pending_units"].pop(unit)
                record.update(
                    receipt=self.desk.store.receipt(receipt), spend_usd=receipt.cost_usd
                )
                self.hooks.call_finished(unit, cost)

        self._update(apply)


def _setups(document, deployment):
    return [
        deployment.setups[arm]
        for arm in dict.fromkeys(cell["arm_id"] for cell in document["cells"])
    ]


def _targets(document, deployment):
    # Team-mode model roles run as units; only HTTP collection stays Local.
    team = pooled(deployment, document["retention"], document["keys"])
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
            if "model" in step and not team
        ),
    ]


def key_providers(document, deployment):
    """List the provider keys a BYOK plan needs, without reading any key."""
    if document["keys"] != "byok":
        return []
    try:
        targets = _targets(document, deployment)
    except TransportError:
        # Launch reports the unusable route with its own reason.
        return []
    return sorted(
        {
            ALIASES.get(target.credential, target.credential)
            for target in targets
            if target.credential
        }
    )


def validate_execution(document, deployment, kernel=None):
    """Enforce public profile restrictions and check team routes before dispatch.

    `kernel` returns the run's unit kernel. It is checked only when the run
    sends units, so a refusal comes before any provider call.
    """
    if deployment.profile == "public":
        if document["retention"] not in deployment.retention_modes:
            raise RodError("This retention mode is disabled in the public profile.")
        if document["keys"] != "byok":
            raise RodError("The public profile requires your own API keys.")
        if any(setup.route == "agent" for setup in _setups(document, deployment)):
            raise RodError("The agent route is disabled in the public profile.")
        return
    if not pooled(deployment, document["retention"], document["keys"]):
        return
    routes = []
    try:
        for step in document["steps"]:
            if "model" in step and step["id"] in STEP_ROLES:
                routes.append(
                    pool_route(
                        deployment,
                        STEP_ROLES[step["id"]],
                        judge="agreement"
                        if step["id"] == "rubric_agreement"
                        else "primary",
                    ).model_route
                )
        for setup in _setups(document, deployment):
            if setup.route == "agent":
                if not unit_agent(setup):
                    raise RodError("This agent setup is not a pool unit.")
                routes.append(
                    pool_route(
                        deployment,
                        "agent",
                        vendor=setup.provider,
                        pinned=setup.profile.params.get("model"),
                    ).model_route
                )
    except RodError:
        raise TransportError("kernel_unavailable") from None
    request = SimpleNamespace(retention=document["retention"], keys=document["keys"])
    for route in routes:
        option = provider_option(
            request, deployment, route.provider, route.route, route.execution
        )
        if not option["available"]:
            raise RodError(option["reason"])
    if routes and kernel is not None:
        kernel()


def validate_keys(mode, byok, document, deployment, *, check_host=False):
    if deployment.profile == "public":
        validate_execution(document, deployment)
    if not isinstance(byok, dict):
        raise RodError("Provide BYOK keys as a provider-to-key object.")
    with RunKeys(mode, byok).scope() as keys:
        if keys.contains(document):
            raise RodError("An API key appears in the plan.")
        if mode == "byok":
            if any(setup.profile.harness for setup in _setups(document, deployment)):
                raise RodError("Subscription agent setups require host keys.")
        if mode == "byok" or check_host:
            for target in _targets(document, deployment):
                keys.resolve(target.credential)


class _Checkpoints:
    def __init__(self, control, keys, standard):
        self.control = control
        self.keys = keys
        self.root = control.run_dir / "checkpoints" if standard else None
        self.memory = {}

    def get(self, key, run, *, previous=None, restore_previous=None):
        self.control.check()
        if key in self.memory:
            return self.memory[key]
        path = self.root / (sha256(key.encode()) + ".json") if self.root else None
        saved = path if path and path.is_file() else None
        if saved is None and self.root and previous:
            for alias, vendor in previous.items():
                if vendor is not None:
                    candidate = self.root / (sha256(alias.encode()) + ".json")
                    if candidate.is_file():
                        saved = candidate
                        break
        if saved:
            result = json.loads(saved.read_bytes())
            if saved != path and restore_previous is not None:
                result = restore_previous(result)
        else:
            old_key = self.control.checkpoint
            old_aliases = self.control.previous_checkpoints
            self.control.checkpoint = key
            self.control.previous_checkpoints = previous or {}
            try:
                result = run()
            finally:
                self.control.checkpoint = old_key
                self.control.previous_checkpoints = old_aliases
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
    deployment = replace(control.desk.deployment, kernel=control.kernel_name)
    standard = document["retention"] == "standard"
    record = control.record()
    request = control.request or SimpleNamespace(
        retention="standard", keys=document["keys"]
    )
    team = pooled(deployment, document["retention"], document["keys"])
    if deployment.profile == "public":
        validate_execution(document, deployment)
    if not team and any(
        setup.profile.harness and setup.provider in deployment.disabled_providers
        for setup in _setups(document, deployment)
    ):
        raise TransportError("provider_disabled")
    remaining = seconds_until_deadline(document, record)
    deadline = control.deadline = (
        time.monotonic() + remaining if remaining is not None else None
    )
    topic = parse_topic(document["topic_yaml"])
    saved = record["receipt"]
    receipt = Receipt(tuple(saved["setups"]))
    for attr in fields(Receipt):
        if attr.name in saved:
            setattr(receipt, attr.name, saved[attr.name])
    if "calls" not in saved and (
        saved["cost_usd"] or saved["cost_unknown"] or saved["tokens"]
    ):
        receipt.calls.append(
            call_charge("earlier_calls", None, collection=True, model_call=True)
        )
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
            admission_lock=control.desk.store.lock,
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
            units = None
            if team:
                units = local.units = TeamUnits(control, local, deployment)
            report, evidence = _run_steps(
                control, local, checkpoints, document, deployment, topic, units
            )
            if http.failure:
                raise TransportError(http.failure)
            report["receipt"] = control.desk.store.receipt(receipt)
            report["grade_card"]["zdr_basis"] = receipt.zdr_basis
            report["cost_receipt"] = cost_receipt(
                report["receipt"],
                control.record().get("pool_cost", []),
                keys=document["keys"],
            )
            bundle = render_bundle(report)
            if keys.contains([bundle, evidence]):
                raise TransportError("credential_in_response")
            if standard:
                write_artifact(
                    control.run_dir / "manifest.json",
                    encode(evidence["manifest"]).encode("utf-8"),
                )
                if report["grade_card"]["evidence"]["pack_available"]:
                    write_artifact(
                        control.run_dir / "evidence.json", json_bytes(evidence)
                    )
            return bundle
        except DirectKeyUnavailable:
            raise TransportError("provider_credential_unavailable") from None
        except grade.ModelReplyUnusable:
            raise TransportError("model_reply_unusable") from None
        finally:
            if local is not None:
                local.close()
            http.close()


def _run_steps(control, local, checkpoints, document, deployment, topic, units=None):
    frozen = document["frozen_set"]
    questions = {q["id"]: q for q in frozen["questions"]}
    arms = [setup.profile.arm_id for setup in _setups(document, deployment)]
    shared = load_shared()
    guard = OutboundGuard(topic.never_send)

    def model(
        target,
        limit,
        role,
        *,
        grow_on_length=False,
        judge="primary",
        vendor=None,
        on_reply=None,
    ):
        def output_limit():
            retry = model(
                target,
                min(MAX_MODEL_OUTPUT_TOKENS, 2 * limit),
                role,
                grow_on_length=True,
                judge=judge,
                vendor=vendor,
                on_reply=on_reply,
            )
            return grade.RetryModelReply("model_output_limit", retry)

        def send(payload):
            if units is not None:
                # The payload is unchanged; only the transport is a unit.
                try:
                    guard.check(payload)
                except TopicError:
                    raise TransportError("never_send_blocked") from None
                try:
                    return units.model(
                        role,
                        payload,
                        max_output_tokens=limit,
                        judge=judge,
                        vendor=vendor,
                        on_reply=on_reply,
                    )
                except UnitOutputLimit:
                    if not grow_on_length:
                        raise JudgeTransportError(
                            "response_not_json", retryable_reply=True
                        ) from None
                    raise output_limit() from None
            try:
                body = local.model(target, payload, max_output_tokens=limit, role=role)
            except TopicError:
                raise TransportError("never_send_blocked") from None
            if grow_on_length and _output_limit_reached(target, body):
                raise output_limit()
            return _json_reply(target, body)

        return send

    query = model(deployment.query_writer, QUERY_TOKENS[1][1], "query_writer")
    extract = model(
        deployment.writer, GRADE_TOKENS[1][1], "extraction", grow_on_length=True
    )
    verify = model(
        deployment.writer, GRADE_TOKENS[1][1], "verification", grow_on_length=True
    )
    writer = model(
        deployment.writer, REPORT_TOKENS[1][1], "writer", grow_on_length=True
    )
    brief_writer = model(deployment.writer, GRADE_TOKENS[1][1], "brief")
    citation_check = model(deployment.query_writer, QUERY_TOKENS[1][1], "verification")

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
                reply = query(payload)
                candidates = reply.get("queries")
                if isinstance(candidates, list):
                    reply = {
                        "queries": [
                            item for item in candidates if guard.match(item) is None
                        ]
                    }
                    if candidates and not reply["queries"]:
                        return None, {"model_calls": 1, "status": "blocked_term"}
                return reply, {"model_calls": 1, "status": "ok"}
            except (JudgeTransportError, ModelCallFailed):
                return None, {"model_calls": 1, "status": "model_error"}

        def save_handle(handle):
            if checkpoints.keys.contains(handle):
                raise TransportError("credential_in_response")
            write_artifact(handle_path, json_bytes(handle))

        handle_path = (
            checkpoints.root / (sha256(f"handle:{qid}:{arm}".encode()) + ".json")
            if checkpoints.root is not None and setup.profile.poll
            else None
        )
        saved_handle = (
            json.loads(handle_path.read_bytes())
            if handle_path is not None and handle_path.is_file()
            else None
        )
        return local.collect(
            arm,
            question,
            writer=written,
            followup_model=gap,
            avoid_domains=topic.sources.avoid,
            resume_async_handle=saved_handle,
            on_async_handle=save_handle if handle_path is not None else None,
            collection_id=handle_path.stem if handle_path is not None else None,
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
    verified = {}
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
                    extract,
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
                    writer,
                    rubric_reports.writer_payload(questions[qid]["text"], cell),
                    rubric_reports.writer_brief,
                ),
            )
            reports[qid, arm] = material, [item["url"] for item in cell["items"]]
        else:
            reports[qid, arm] = rubric_reports.native_material(cell) or ("", [])
        if (qid, arm) in available:
            source_rows = cell.get("items") or grade._rendered(cell).sources
            for row in source_rows:
                if row["url"] not in reports[qid, arm][1]:
                    continue
                source = sources.setdefault(
                    row["url"],
                    _source(row["url"], topic.sources.prefer, [questions[qid]["text"]]),
                )
                for key, text in (
                    ("title", row.get("title")),
                    ("snippet", row.get("snippet") or row.get("text")),
                ):
                    if isinstance(text, str) and text:
                        source.setdefault(key, text)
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
                    writer=brief_writer,
                    checker=lambda answer, evidence, **options: check_answer(
                        answer, evidence, judge=citation_check, arms=arms, **options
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
                    writer=brief_writer,
                    checker=lambda answer, claims, **options: check_answer(
                        answer, claims, judge=citation_check, arms=arms, **options
                    ),
                )

            briefs.append(checkpoints.get(f"brief:{qid}", cited))

    rubric_result = None
    if document["publication_grade"]:
        control.update("grading")
        rubric_result = _publication(
            checkpoints,
            document,
            cells,
            reports,
            questions,
            pages,
            pool,
            seed,
            model,
            units,
            deployment,
        )
        control.update("writing")
    captured = [
        {"url": url, "sha256": _evidence_digest(page), "page": page}
        for url, page in sorted(pages.items())
        if page["status"] == "captured"
    ]
    manifest = {
        "topic_digest": frozen["topic_digest"],
        "set_digest": sha256(json_bytes(frozen)),
        "cells": document["cells"],
        "steps": document["steps"],
        "pages": [{"url": row["url"], "sha256": row["sha256"]} for row in captured],
        **(
            {
                "rubric_id": rubric_result["version"],
                "rubric_sha256": rubric_result["sha256"],
            }
            if rubric_result is not None
            else {}
        ),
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
    standard = document["retention"] == "standard"
    evidence = {"manifest": manifest, "pages": captured}
    outcomes = Counter(
        {key: 0 for key in ("page_verified", "unsupported", "uncaptured", "uncited")}
    )
    for rows in claims.values():
        for claim in rows:
            url = claim["url"]
            verdict = verified.get(url, {}).get(claim["text"])
            outcome = {
                1: "page_verified",
                0: "unsupported",
                None: "uncaptured" if url else "uncited",
            }[verdict]
            outcomes[outcome] += 1
    diligence = (
        "verified"
        if any(verified.values())
        else "cited"
        if any(attempt["judgments"] for row in briefs for attempt in row["attempts"])
        else "quick"
    )
    template = document["report_template"]
    kit = deployment.kits[document["kit"]]
    # Keep source rows for citations even when the provider returned only URLs.
    for url in dict.fromkeys(url for _, urls in reports.values() for url in urls):
        sources.setdefault(url, _source(url, topic.sources.prefer, []))
    report = {
        "schema": "rod-report/v1",
        "title": frozen["title"],
        "retention": document["retention"],
        "estimate": document["estimate"],
        "questions": [
            {
                "id": qid,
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
        "kit": document["kit"],
        "kit_label": kit.document.get("label", document["kit"]),
        "kit_fields": document["kit_fields"],
        "field_labels": {key: spec["label"] for key, spec in kit.intake.items()},
        "template": template,
        "sources": sources,
        "grade_card": {
            "diligence_requested": document["diligence"],
            "diligence_reached": diligence,
            "setups": [
                {
                    "id": arm,
                    "status": (
                        "completed"
                        if all((qid, arm) in available for qid in questions)
                        else "partial"
                        if any((qid, arm) in available for qid in questions)
                        else "unavailable"
                    ),
                }
                for arm in arms
            ],
            "claims": {"extracted": sum(outcomes.values()), **outcomes},
            "contested_pairs": sum(
                pair["label"] == "conflict"
                for findings in pairs.values()
                for pair in findings
            ),
            "rubric": rubric_result,
            "evidence": {
                "reproducible": standard,
                "reason": None if standard else document["retention"],
                "manifest_digest": _evidence_digest(manifest) if standard else None,
                "captured_pages": len(captured) if standard else None,
                "pack_available": standard and rubric_result is not None,
            },
        },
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
    try:
        parts = urlsplit(url)
        domain, path = parts.hostname or "", parts.path
    except ValueError:
        domain, path = "", ""
    return {
        "tier": source_tier(domain, path, questions, preferred),
        "domain": domain,
    }


def _publication(
    checkpoints,
    document,
    cells,
    reports,
    questions,
    pages,
    pool,
    seed,
    model,
    units,
    deployment,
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

    previous_pins = units.previous_judge_pins() if units is not None else ()
    assignment = units.judge_assignment(pins) if units is not None else {}
    judges_used, judge_models = {}, {}
    judge_vendors = defaultdict(set)
    verdict_routes = []
    primary_vendors = {}
    pairwise_vendors = defaultdict(lambda: defaultdict(set))
    excluded = set()
    excluded_facts = defaultdict(set)
    excluded_claims = defaultdict(set)

    class Calls:
        def batch(self, tasks):
            for task in tasks:
                target = pins[task.role]
                primary_key = replace(task, role="primary").key(None)
                primary = primary_vendors.get(primary_key)
                assigned = assignment.get(task.role)
                if task.role == "agreement" and assigned == primary and assignment:
                    assigned = assignment["primary"]
                limit = REPORT_TOKENS[1][1]
                if task.stage == "claim_inventory":
                    # Allow for the verbatim quote, restated claim and JSON fields.
                    report_bytes = len(task.payload["report"]["brief"].encode("utf-8"))
                    limit = min(MAX_MODEL_OUTPUT_TOKENS, max(limit, report_bytes))

                def invoke():
                    vendor, model_id = target.provider, target.model

                    def on_reply(actual_vendor, actual_model):
                        nonlocal vendor, model_id
                        vendor, model_id = actual_vendor, actual_model

                    send = model(
                        target,
                        limit,
                        "judge",
                        grow_on_length=True,
                        judge=task.role,
                        vendor=assigned,
                        on_reply=on_reply,
                    )
                    if task.stage == "claim_inventory":
                        verdict = rubric._inventory(
                            lambda *_: send, task.payload, task.blind
                        )
                    else:
                        verdict = grade._ask(
                            send, task.payload, rubric._check(task.stage, task.payload)
                        )
                    return {
                        "vendor": vendor,
                        "model": model_id,
                        "verdict": verdict,
                    }

                def restore_local(verdict):
                    return {
                        "vendor": target.provider,
                        "model": target.model,
                        "verdict": verdict,
                    }

                if units is None:
                    pin = [target.provider, target.model, None]
                    previous = {f"rubric:{task.key(target.model)}": target.provider}
                else:
                    pin = None
                    previous = {
                        f"rubric:{task.key(list(old_pin))}": old_pin[0]
                        for old_pin in previous_pins
                    }
                    previous[f"rubric:{task.key('team')}"] = None
                try:
                    result = checkpoints.get(
                        f"rubric:{task.key(pin)}",
                        invoke,
                        previous=previous,
                        restore_previous=restore_local if units is None else None,
                    )
                except AgreementJudgeUnavailable:
                    result = None
                vendor = result["vendor"] if result is not None else None
                if task.role == "primary":
                    primary_vendors[primary_key] = vendor
                if task.stage == "pairwise":
                    pairwise_vendors[task.job[:3]][task.role].add(vendor)
                elif task.role == "agreement" and (
                    vendor is None or primary is None or vendor == primary
                ):
                    excluded.add((task.stage, task.job))
                    if task.stage == "coverage":
                        excluded_facts[task.job[:2]].update(
                            task.payload["response_contract"]["present"]
                        )
                    elif task.stage == "verify":
                        excluded_claims[task.job].update(
                            claim["text"] for claim in task.payload["claims"]
                        )
                if result is None:
                    yield None
                    continue
                if vendor is not None:
                    judges_used[task.role] = vendor
                judge_vendors[task.role].add(vendor)
                judge_models[task.role] = result["model"]
                verdict_routes.append(
                    {
                        "role": task.role,
                        "stage": task.stage,
                        "job": list(task.job),
                        "vendor": result["vendor"],
                        "model": result["model"],
                    }
                )
                yield result["verdict"]

    calls = Calls()
    coverage = rubric._coverage(schedule, fact_batches, normalized, pool, calls)
    rubric_definition = rubric._rubric()
    pairwise, _ = rubric._pairs(
        schedule,
        normalized,
        {
            qid: blinding[qid].text(question["text"])
            for qid, question in questions.items()
        },
        {qid: blinding[qid].text(context) for qid in questions},
        rubric_definition,
        calls,
    )
    faithfulness, _ = rubric._faithfulness(
        normalized, evidence, pages, blinding, calls, seed
    )
    for job, roles in pairwise_vendors.items():
        left, right = (roles[role] for role in rubric.ROLES)
        if None in left | right or left & right:
            excluded.add(("pairwise", job))
    for row in pairwise:
        if ("pairwise", (row["question"], *row["arms"])) in excluded:
            row["same_vendor"] = True

    def cross_vendor(row, metric, label):
        qid, arm = row["question"], row["arm"]
        if metric == "coverage":
            return label not in excluded_facts.get((qid, arm), ())
        return all(
            label["text"]
            not in excluded_claims.get((qid, evidence[qid, arm][n - 1]), ())
            for n in label["sources"]
        )

    rows = [
        {
            "question": qid,
            "arm": arm,
            "evidence_provider": deployment.setups[arm].provider,
            "judges": {
                role: {
                    "coverage": coverage[qid, arm, role],
                    "faithfulness": faithfulness[qid, arm, role],
                    "independent_of_evidence_provider": (
                        deployment.setups[arm].provider not in judge_vendors[role]
                        if judge_vendors[role] and None not in judge_vendors[role]
                        else None
                    ),
                }
                for role in rubric.ROLES
            },
        }
        for qid, arm in normalized
    ]
    return {
        "version": rubric.VERSION,
        "sha256": rubric.sha(rubric_definition),
        "judges": judges_used,
        "judge_models": judge_models,
        "verdict_routes": verdict_routes,
        "same_vendor": [
            {"stage": stage, "job": list(job)} for stage, job in sorted(excluded)
        ],
        "rows": rows,
        "skipped_cells": missing,
        "binary_agreement": rubric.stats.metric_agreement(
            rows, rubric.ROLES, include=cross_vendor
        ),
        "pairwise": rubric.stats.pairwise_summary(
            sorted(questions), sorted(profiles), pairwise, rubric.ROLES, seed
        ),
    }
