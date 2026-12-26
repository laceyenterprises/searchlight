"""Research desk application shared by the HTTP and CLI adapters."""

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
from threading import Event
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import yaml

from ..host import HostUnavailable
from ..kernel import HostKernel, KernelError
from ..topic.artifacts import json_bytes, write_artifact
from ..topic.catalog import TopicError, parse_topic
from ..topic.expansion import topic_document
from .accounts import Accounts
from .admin import AdminSettings
from .credentials import HOSTS, RunKeys, check_key, redact
from .deployment import pool_route, pooled
from .drafts import Draft, expand, freeze, require_acknowledgements
from .jobs import TERMINAL, JobStore, encode, now, owner_id
from .options import ExpansionOptions, evaluate
from .pipeline import (
    RunControl,
    key_providers,
    run_pipeline,
    seconds_until_deadline,
    validate_execution,
    validate_keys,
)
from .planner import plan
from .request import RodError, finite_amount, validate_request
from .retention import Receipt
from .runtime import PROVIDER_HOLD_REASONS
from .team import APP, unit_expansion
from .transport import TransportError


LOGGER = logging.getLogger(__name__)


class Refusal(RodError):
    def __init__(self, status, reason):
        super().__init__(reason)
        self.status = status


def missing():
    return Refusal(404, "Not found.")


def _draft_document(draft):
    return {
        "topic": topic_document(draft.topic),
        "reviewed": topic_document(draft.reviewed) if draft.reviewed else None,
        "frozen_set": draft.frozen_set,
    }


def _restore_draft(record, document):
    return Draft(
        record["id"],
        record["state"],
        _topic(document["topic"]),
        record["retention"],
        record["keys"],
        None,
        reviewed=_topic(document["reviewed"]) if document["reviewed"] else None,
        receipt=record["receipt"],
        frozen_set=document["frozen_set"],
    )


def _topic(value):
    if not isinstance(value, (str, dict)):
        raise RodError("Provide a topic document.")
    try:
        return parse_topic(
            yaml.safe_dump(value, allow_unicode=True)
            if isinstance(value, dict)
            else value
        )
    except (TopicError, ValueError, yaml.YAMLError):
        raise RodError("Invalid topic document.") from None


def _acknowledge(retention, body):
    require_acknowledgements(
        retention,
        acknowledged_no_retention=body.get("acknowledged_no_retention", False),
        acknowledged_non_reproducible=body.get("acknowledged_non_reproducible", False),
    )


def _digest(document):
    return sha256(encode(document).encode()).hexdigest()


class Desk:
    def __init__(
        self,
        config,
        *,
        store=None,
        pipeline=run_pipeline,
        expander=None,
        transport=None,
        kernel=None,
    ):
        self.config = config
        self.store = (
            store
            if store is not None
            else JobStore(config.host.state_root("sew") / "rod")
        )
        self.accounts = None
        self.admin = None
        self.pipeline = pipeline
        self.expander = expander
        self.transport = transport
        self.kernel = kernel
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="desk")
        self._expansions = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="desk-topic"
        )
        self._recovery_cancellations = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="desk-recovery-cancel"
        )
        self._active = {}
        self._closing = Event()
        try:
            if config.auth_mode != "single-user":
                self.accounts = Accounts(self.store.root, config.budgets)
                self.store.accounts = self.accounts
                self.admin = AdminSettings(self.store, config)
            self._recover()
        except Exception:
            self.close()
            raise

    @property
    def deployment(self):
        return self.admin.deployment() if self.admin else self.config.deployment

    def model_defaults(self):
        return self.admin.model_defaults() if self.admin else {}

    def unit_kernel(self, name=None):
        """The injected kernel, else the host's kernel() through HostKernel."""
        configured = self.config.deployment.kernel
        if name is None:
            name = configured
        if self.kernel is not None and name == configured:
            return self.kernel
        if name != "host":
            # A command kernel client must be supplied by the embedding caller.
            raise TransportError("kernel_unavailable")
        try:
            return HostKernel(self.config.host)
        except (KernelError, HostUnavailable):
            raise TransportError("kernel_unavailable") from None

    @staticmethod
    def _run_kernel(record, document):
        # Standard runs admitted before the record carried a kernel have it
        # in the frozen plan. Plans predating team mode ran on Local.
        return record.get("kernel") or (document or {}).get("compatibility", {}).get(
            "kernel", "local"
        )

    def authenticate(self, login):
        if self.accounts is None:
            return None
        user = self.accounts.users().get(login)
        if user is None:
            if self.config.unknown_identity == "refuse":
                raise Refusal(403, "not enrolled; ask an admin")
            user = self.accounts.candidate(login)
        return user

    def enroll(self, user):
        with self.store.transaction():
            enrolled, added = self.accounts.enroll(user)
            if added:
                self.store.audit(owner_id(user.login), "enroll", target=user.login)
        return enrolled

    def _require_admin(self, user):
        if (
            user is None
            or self.accounts is None
            or (current := self.accounts.users().get(user.login)) is None
            or current.role != "admin"
        ):
            raise Refusal(403, "An enrolled admin is required.")

    def administer(self, user, method, resource, login, body):
        binding = None
        if resource == "zdr-attestations" and login is None and method == "POST":
            # Resolving a host key can call a secret plugin, so do it before
            # taking the desk lock. The role is checked again inside it.
            self._require_admin(user)
            binding = self.admin.attestation_binding(body)
        with self.store.transaction():
            self._require_admin(user)
            if resource == "users":
                if method == "GET" and login is None:
                    return 200, {
                        "users": [
                            self.admin.user_status(row)
                            for row in self.accounts.users().values()
                        ]
                    }
                allowed = {"role", "monthly_usd", "per_run_usd"}
                if (
                    method == "POST"
                    and login is None
                    and not body.keys() - (allowed | {"login"})
                ):
                    added = self.accounts.add(
                        body.get("login"),
                        body.get("role"),
                        {
                            field: body[field]
                            for field in allowed - {"role"}
                            if field in body
                        },
                        actor=user.login,
                    )
                    result = 201, self.admin.user_status(added)
                elif (
                    method == "PATCH"
                    and login is not None
                    and not body.keys() - allowed
                ):
                    result = (
                        200,
                        self.admin.user_status(
                            self.accounts.update(login, body, actor=user.login)
                        ),
                    )
                else:
                    raise RodError(
                        "Supply login, role and budget caps for a user change."
                    )
            elif (
                resource in {"providers", "models"}
                and login is None
                and method in {"GET", "PATCH"}
            ):
                result = (
                    200,
                    self.admin.settings(resource, body if method == "PATCH" else None),
                )
            elif resource == "zdr-attestations" and login is None:
                if method == "GET":
                    return 200, self.admin.attestation_status()
                if method not in {"POST", "DELETE"}:
                    raise missing()
                result = (
                    (201 if method == "POST" else 200),
                    self.admin.change_attestation(
                        body, actor=user, revoke=method == "DELETE", binding=binding
                    ),
                )
            elif resource == "audit" and login is None and method == "GET":
                return 200, {"audit": self.store.audit_entries()}
            else:
                raise missing()
            if method != "GET":
                if resource == "users":
                    target = login or body["login"]
                elif resource == "zdr-attestations":
                    target = f"{body['provider']}/{body['account']}"
                else:
                    target = ",".join(sorted(body))
                self.store.audit(
                    owner_id(user.login),
                    f"admin.{resource}.{method.lower()}",
                    target=target,
                )
            return result

    def close(self):
        self._closing.set()
        self._recovery_cancellations.shutdown(wait=False, cancel_futures=True)
        with self.store.lock:
            for control in self._active.values():
                control.stopping.set()
        self._executor.shutdown(wait=True)
        self._expansions.shutdown(wait=True)
        self.store.close()

    def _recover(self):
        ready = []
        cancellations = []
        with self.store.transaction():
            jobs = self.store.rows("jobs")
            self.store.interrupt_calls(
                {
                    identifier: record.get("accounting", {}).get("pending_units", {})
                    for identifier, _, record, _ in jobs
                    if record["retention"] == "standard"
                    and record["state"] not in TERMINAL
                }
            )
            for identifier, owner, record, document in jobs:
                if record["state"] in TERMINAL and record.get("cancel_units"):
                    cancellations.append(("jobs", identifier))
                if (
                    record["retention"] != "standard"
                    and record["state"] not in TERMINAL
                ):
                    hooks = self.store.hooks("run", owner, identifier)
                    self._set_state(record, "failed", "not_resumable")
                    self.store.put_job(owner, record, None)
                    self.store.save_receipt(identifier, record["receipt"])
                    hooks.settle()
                elif (
                    record["retention"] == "standard"
                    and record["state"] not in TERMINAL
                ):
                    if record["state"] == "held" and self._expire_hold(
                        owner, record, document
                    ):
                        if record.get("cancel_units"):
                            cancellations.append(("jobs", identifier))
                        continue
                    if (
                        record["keys"] == "host"
                        and record["reason"] in PROVIDER_HOLD_REASONS
                    ):
                        continue
                    hooks = self.store.hooks("run", owner, identifier)
                    if record["keys"] == "byok":
                        self._set_state(record, "held", "keys_required")
                    else:
                        self._set_state(record, "queued")
                        ready.append((owner, record, document, {}, hooks))
                    self.store.put_job(owner, record, document)
            for identifier, owner, record, document in self.store.rows("topics"):
                if record.get("cancel_units"):
                    cancellations.append(("topics", identifier))
                if record["state"] == "expanding" and record["reason"] is None:
                    record["reason"] = "not_resumable"
                    self.store.put_topic(owner, record, document)
                    self.store.hooks("expansion", owner, identifier).settle()
        for args in ready:
            self._queue(*args)
        for table, identifier in cancellations:
            self._recovery_cancellations.submit(self._cancel_units, table, identifier)

    def _draft(self, owner, identifier):
        rows = self.store.rows("topics", identifier)
        if not rows or rows[0][1] != owner:
            raise missing()
        _, _, record, document = rows[0]
        if record["retention"] != "standard":
            draft = self.store.artifacts.get(owner, f"topic:{identifier}")
            if draft is None:
                raise missing()
            if draft.expires_at is not None and draft.expires_at <= datetime.now(UTC):
                raise missing()
        else:
            draft = _restore_draft(record, document) if document else None
        return record, draft

    def topic(self, owner, identifier, fetch_site):
        with self.store.lock:
            record, draft = self._draft(owner, identifier)
            self._private_read(record, fetch_site)
            return {
                **self._public_topic(record),
                **(_draft_document(draft) if draft else {}),
            }

    @staticmethod
    def _public_topic(record):
        return {
            key: value
            for key, value in record.items()
            if key not in {"kernel", "cancel_units"}
        }

    def _draft_for(self, owner, request):
        if request.topic_draft is None:
            return None, None
        try:
            record, draft = self._draft(owner, request.topic_draft)
        except Refusal:
            return None, None
        return draft, record["revision"]

    def evaluate(self, owner, body, *, user=None):
        request = validate_request(body["request"], draft=True)
        with self.store.lock:
            draft, _ = self._draft_for(owner, request)
            count = (
                len(draft.frozen_set["questions"])
                if draft and draft.frozen_set
                else None
            )
            return evaluate(
                request,
                self.deployment,
                (
                    self.store.budget_context(owner, user=user)
                    if user is not None
                    else self.store.budget_context(owner)
                ),
                question_count=count,
            )

    def make_plan(self, owner, body):
        request = validate_request(body["request"])
        with self.store.lock:
            draft, revision = self._draft_for(owner, request)
            document = plan(
                request,
                self.deployment,
                self.store.budget_context(owner),
                get_draft=lambda _: draft,
            )
            token = uuid4().hex
            digest = _digest(document)
            self.store.artifacts.put(
                owner, f"plan:{token}", (request, digest, revision, document)
            )
        return {
            "state": "planned",
            "plan": document,
            "estimate": document["estimate"],
            "plan_digest": digest,
            "confirm_token": token,
            "key_providers": key_providers(document, self.deployment),
        }

    def create_topic(self, owner, body):
        if "idempotency_key" not in body:
            return self._create_topic(owner, body, uuid4().hex)
        key = body["idempotency_key"]
        try:
            key = UUID(key).hex if isinstance(key, str) else None
        except ValueError:
            key = None
        if key is None:
            raise RodError("The expansion idempotency key must be a UUID.")
        identifier = uuid5(NAMESPACE_URL, encode(["sew.rod.topic", owner, key])).hex
        replay = self._topic_admission(owner, identifier)
        if replay is not None:
            return replay
        return self._create_topic(owner, body, identifier, replayable=True)

    def _topic_admission(self, owner, identifier):
        rows = self.store.rows("topics", identifier)
        if not rows:
            return None
        _, actual, record, _ = rows[0]
        if actual != owner:
            raise Refusal(409, "The expansion identifier is unavailable.")
        return self._public_topic(record)

    def _create_topic(self, owner, body, identifier, *, replayable=False):
        # An expansion accepts a TRP topic in `topic` and the launch settings
        # in `request`, or accepts the expansion settings beside `topic`.
        settings = body.get("request", body)
        if not isinstance(settings, dict):
            raise RodError("Invalid expansion request.")
        topic = _topic(body.get("topic", settings.get("topic")))
        retention = settings.get("retention", "standard")
        keys = settings.get("keys", "host")
        sharing = settings.get("sharing", "private")
        attested = body.get("zdr_self_attested", settings.get("zdr_self_attested", []))
        cap = settings.get("max_usd", 0.25)
        if (
            retention not in ("standard", "no_capture", "zdr")
            or keys not in ("host", "byok")
            or sharing not in ("private", "team")
            or not finite_amount(cap)
            or not isinstance(attested, list)
            or not all(isinstance(item, str) and item in HOSTS for item in attested)
        ):
            raise RodError("Invalid expansion settings.")
        options = ExpansionOptions(retention, keys, tuple(attested), sharing, cap)
        _acknowledge(retention, body)
        byok = body.get("byok", {})
        if not isinstance(byok, dict):
            raise RodError("Provide BYOK keys as a provider-to-key object.")
        with RunKeys(keys, byok).scope() as key_scope:
            if key_scope.contains(topic_document(topic)):
                raise RodError("An API key appears in the topic.")
            if keys == "byok":
                key_scope.resolve(self.deployment.expansion.provider)
        hooks = self.store.hooks("expansion", owner, identifier, keys)
        draft = Draft(identifier, "expanding", topic, retention, keys, None)
        record = {
            "id": identifier,
            "state": draft.state,
            "retention": retention,
            "keys": keys,
            "reason": None,
            "revision": 0,
            "receipt": {
                "draft_id": identifier,
                "tokens": {},
                "cost_usd": 0.0,
                "max_usd": cap,
            },
        }
        document = _draft_document(draft) if retention == "standard" else None
        with self.store.lock:
            with self.store.transaction():
                if replayable:
                    replay = self._topic_admission(owner, identifier)
                    if replay is not None:
                        return replay
                context = self.store.budget_context(owner)
                deployment = self.deployment
                record["kernel"] = deployment.kernel
                decision = evaluate(options, deployment, context)
                if not decision["available"]:
                    raise RodError(decision["reason"])
                if self.expander is None and pooled(deployment, retention, keys):
                    self.unit_kernel(record["kernel"])
                if not hooks.admit(cap):
                    raise Refusal(409, "The budget did not admit the expansion cap.")
                self.store.put_topic(owner, record, document)
            if retention != "standard":
                self.store.artifacts.put(owner, f"topic:{identifier}", draft)
            self._expansions.submit(
                self._expand,
                owner,
                draft,
                options,
                dict(byok),
                hooks,
                record.copy(),
                context,
            )
        return self._public_topic(record)

    def _expand(self, owner, draft, options, byok, hooks, record, context):
        receipt = record["receipt"]

        def track_unit(uid):
            record["cancel_units"] = [uid] if uid is not None else []
            save(receipt)

        def save(value):
            nonlocal receipt
            receipt = value
            with self.store.transaction():
                # Preserve a completed call's receipt even if expansion fails
                # validation or the process stops before publishing the draft.
                self.store.put_topic(
                    owner,
                    {**record, "receipt": receipt},
                    _draft_document(draft) if options.retention == "standard" else None,
                )

        try:
            from .cli import _direct_expansion

            deployment = self.deployment
            model = self.expander or partial(
                _direct_expansion,
                current_deployment=lambda: self.deployment,
                admission_lock=self.store.lock,
            )
            if self.expander is None and pooled(
                deployment, options.retention, options.keys
            ):
                route = pool_route(
                    deployment, "query_writer", defaults=self.model_defaults()
                )
                deployment = replace(deployment, expansion=route.model_route)
                model = unit_expansion(
                    self.unit_kernel(record["kernel"]),
                    self.store.root / "units",
                    route,
                    f"rod-topic:{draft.id}",
                    stopping=self._closing,
                    track_unit=track_unit,
                )
            result = expand(
                draft.topic,
                deployment,
                model=model,
                options=options,
                hooks=hooks,
                budget_context=context,
                byok=byok,
                draft_id=draft.id,
                acknowledged_no_retention=True,
                acknowledged_non_reproducible=True,
                record_receipt=save,
            )
            final = {**record, "state": result.state, "receipt": receipt}
        except TransportError as exc:
            result = None
            final = {**record, "reason": exc.reason, "receipt": receipt}
        except Exception:
            result = None
            final = {**record, "reason": "expansion_failed", "receipt": receipt}
        finally:
            byok.clear()
        with self.store.transaction():
            content = (
                _draft_document(result or draft)
                if options.retention == "standard"
                else None
            )
            self.store.put_topic(owner, final, content)
            hooks.settle()
            if result and options.retention != "standard":
                self.store.artifacts.put(owner, f"topic:{draft.id}", result)
        if final.get("cancel_units"):
            self._cancel_units("topics", draft.id)

    def freeze_topic(self, owner, identifier, body):
        with self.store.transaction():
            record, draft = self._draft(owner, identifier)
            if draft is None or record["reason"]:
                raise Refusal(409, "Topic draft is unavailable for review.")
            if "expected_revision" in body:
                expected = body["expected_revision"]
                if type(expected) is not int or expected < 0:
                    raise RodError("The expected draft revision must be a non-negative integer.")
                if expected != record["revision"]:
                    raise Refusal(409, "The topic draft changed. Review its current revision.")
            try:
                frozen = freeze(draft, questions=body.get("questions"))
            except TopicError:
                raise RodError("The reviewed questions could not be frozen.") from None
            record.update(state=frozen.state, revision=record["revision"] + 1)
            self.store.put_topic(
                owner,
                record,
                _draft_document(frozen) if frozen.retention == "standard" else None,
            )
            if frozen.retention != "standard":
                ttl = max(0, (frozen.expires_at - datetime.now(UTC)).total_seconds())
                self.store.artifacts.put(owner, f"topic:{identifier}", frozen, ttl=ttl)
        return {
            **self._public_topic(record),
            **_draft_document(frozen),
        }

    @staticmethod
    def check_key(body, *, transport=None):
        if not isinstance(body.get("provider"), str):
            raise RodError("Provide a provider and key.")
        return check_key(body["provider"], body.get("key"), transport=transport)

    @staticmethod
    def _launch_admission(owner, body):
        token = body.get("confirm_token")
        if not isinstance(token, str) or len(token) != 32:
            raise Refusal(409, "Invalid or expired confirmation.")
        key = body.get("idempotency_key")
        try:
            key = UUID(key).hex if isinstance(key, str) else None
        except ValueError:
            key = None
        if key is None:
            raise RodError("The launch idempotency key must be a UUID.")
        return token, uuid5(NAMESPACE_URL, encode(["sew.rod.run", owner, token, key])).hex

    def _admitted_run(self, owner, identifier):
        rows = self.store.rows("jobs", identifier)
        if not rows:
            return None
        _, actual, record, _ = rows[0]
        if actual != owner:
            raise Refusal(409, "The launch identifier is unavailable.")
        return record

    def recover_launch(self, owner, body):
        token, identifier = self._launch_admission(owner, body)
        # Share the launch lock so a delayed POST cannot admit after recovery
        # reports that the original attempt did not produce a run.
        with self.store.lock:
            record = self._admitted_run(owner, identifier)
            if record is None:
                self.store.artifacts.discard(owner, f"plan:{token}")
            return {"run": record}

    def launch(self, owner, body):
        replayable = "idempotency_key" in body
        if replayable:
            token, identifier = self._launch_admission(owner, body)
        else:
            token = body.get("confirm_token")
            if not isinstance(token, str) or len(token) != 32:
                raise Refusal(409, "Invalid or expired confirmation.")
            identifier = uuid4().hex
        with self.store.lock:
            entry = self.store.artifacts.get(owner, f"plan:{token}")
            if entry is None:
                return self._launch(owner, body, token, identifier, replayable)
        request, _, _, document = entry
        if self.pipeline is run_pipeline and request.keys == "host":
            _acknowledge(request.retention, body)
            # A host resolver can call a secret plugin. Keep that I/O outside
            # the store lock and recheck confirmation and admission inside it.
            validate_keys(
                request.keys,
                body.get("byok", {}),
                document,
                self.deployment,
                check_host=True,
            )
        with self.store.lock:
            return self._launch(owner, body, token, identifier, replayable)

    def _launch(self, owner, body, token, identifier, replayable):
        with self.store.transaction():
            if replayable:
                record = self._admitted_run(owner, identifier)
                if record is not None:
                    return record
            entry = self.store.artifacts.get(owner, f"plan:{token}")
            if entry is None:
                raise Refusal(409, "Invalid or expired confirmation.")
            request, digest, revision, _ = entry
            _acknowledge(request.retention, body)
            draft, current = self._draft_for(owner, request)
            if current != revision:
                raise Refusal(409, "The topic draft has changed. Create a new plan.")
            document = plan(
                request,
                self.deployment,
                self.store.budget_context(owner),
                get_draft=lambda _: draft,
            )
            if _digest(document) != digest or (
                "plan" in body and _digest(body["plan"]) != digest
            ):
                raise Refusal(409, "The plan has changed. Create a new plan.")
            if self.pipeline is run_pipeline:
                validate_execution(document, self.deployment, self.unit_kernel)
            byok = body.get("byok", {})
            validate_keys(request.keys, byok, document, self.deployment)
            receipt = Receipt(request.setups)
            receipt.run_id = identifier
            record = {
                "id": identifier,
                "state": "queued",
                "reason": None,
                "retry_at": None,
                "retention": request.retention,
                "keys": request.keys,
                "kernel": document["compatibility"]["kernel"],
                "sharing": request.sharing,
                "plan_digest": digest,
                "publication_grade": request.publication_grade,
                "created_at": now(),
                "progress": {"collect": {"done": 0, "total": len(document["cells"])}},
                "spend_usd": 0.0,
                "pool_cost": [],
                "receipt": asdict(receipt),
            }
            hooks = self.store.hooks("run", owner, identifier, request.keys)
            if not hooks.admit(request.budget.max_usd):
                raise Refusal(409, "The budget did not admit the run cap.")
            self.store.put_job(
                owner, record, document if request.retention == "standard" else None
            )
            self.store.audit(owner, "launch", digest, 0.0)
        # A subsequent launch must hold this same lock until confirmation is consumed.
        self.store.artifacts.discard(owner, f"plan:{token}")
        self._queue(owner, record, document, dict(byok), hooks, request=request)
        return record

    def _queue(self, owner, record, document, byok, hooks, *, request=None):
        identifier = record["id"]
        control = RunControl(
            self,
            owner,
            identifier,
            hooks,
            kernel_name=self._run_kernel(record, document),
            request=request,
        )
        with self.store.lock:
            self._active[identifier] = control
            self._executor.submit(self._work, control, document, byok)

    def _work(self, control, document, byok):
        state, reason = "failed", "run_failed"
        detail = None
        try:
            with redact(byok.values(), private=document["retention"] != "standard"):
                control.update("collecting")
                bundle = self.pipeline(control, document, byok)
                control.check()
                with self.store.lock:
                    control.check()
                    if document["retention"] == "standard":
                        control.run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                        write_artifact(
                            control.run_dir / "report.json", json_bytes(bundle)
                        )
                    else:
                        self.store.artifacts.put(
                            control.owner, f"report:{control.id}", bundle
                        )
                    cancel_units = self._finish(control, "succeeded", None)
                if cancel_units:
                    self._cancel_units("jobs", control.id)
                return
        except TransportError as exc:
            if exc.reason in PROVIDER_HOLD_REASONS:
                reason = exc.reason
                if document["retention"] == "standard":
                    state = "held"
            elif exc.reason in {
                "deadline_exceeded",
                "run_model_call_limit",
                "run_budget_exhausted",
                "zdr_preflight_unavailable",
                "zdr_attestation_required",
                "zdr_route_unavailable",
                "collection_failed",
                "never_send_blocked",
                "model_call_failed",
                "credential_in_response",
                "kernel_unavailable",
                "unit_refused",
            }:
                reason = exc.reason
                detail = getattr(exc, "detail", None)
        except Exception as exc:
            LOGGER.warning(
                "Desk run %s failed during %s (%s)",
                control.id,
                control.stage,
                type(exc).__name__,
            )
        finally:
            byok.clear()
        with self.store.lock:
            if control.cancelled.is_set():
                state, reason = "cancelled", None
            elif control.stopping.is_set():
                self._active.pop(control.id, None)
                return
            cancel_units = self._finish(control, state, reason, detail)
        if cancel_units:
            self._cancel_units("jobs", control.id)

    @staticmethod
    def _set_state(record, state, reason=None, retry_at=None):
        record.update(state=state, reason=reason, retry_at=retry_at)
        if state in TERMINAL:
            record["receipt"].update(status=state, reason=reason, finished_at=now())

    def _finish(self, control, state, reason, detail=None):
        cancel_units = False
        with self.store.transaction():
            _, owner, record, document = self.store.rows("jobs", control.id)[0]
            if record["state"] not in TERMINAL:
                if state in TERMINAL:
                    pending = record.get("accounting", {}).get("pending_units", {})
                    self._record_cancellations(record, pending)
                    cancel_units = bool(record.get("cancel_units"))
                self._set_state(record, state, reason)
                if detail:
                    # The host's own refusal, which names no request content.
                    record["detail"] = detail
                self.store.put_job(owner, record, document)
                self.store.save_receipt(control.id, record["receipt"])
                if state in TERMINAL:
                    charge = control.hooks.settle()
                    if state == "cancelled":
                        self.store.audit(
                            owner,
                            "cancel",
                            record.get("plan_digest")
                            or (_digest(document) if document else None),
                            record["spend_usd"] if charge is None else charge,
                        )
            self._active.pop(control.id, None)
        return cancel_units

    @staticmethod
    def _private_read(record, fetch_site):
        if record["retention"] != "standard" and fetch_site in {
            "cross-site",
            "same-site",
        }:
            raise Refusal(403, "Private retention requires a same-origin read.")

    def _job(
        self,
        owner,
        identifier,
        *,
        write=False,
        fetch_site=None,
        shared_only=False,
        include_run_access=False,
    ):
        rows = self.store.rows("jobs", identifier)
        if not rows:
            raise missing()
        _, actual, record, document = rows[0]
        if (actual != owner or shared_only) and (
            write or record["sharing"] != "team" or record["retention"] != "standard"
        ):
            raise missing()
        if not write:
            self._private_read(record, fetch_site)
        if include_run_access:
            record = {**record, "can_write": actual == owner and not shared_only}
            if (
                record["can_write"]
                and document is not None
                and record["state"] == "held"
                and record["keys"] == "byok"
            ):
                deployment = self.config.deployment
                if any(
                    cell["arm_id"] not in deployment.setups for cell in document["cells"]
                ):
                    record["resume_unavailable"] = (
                        "A setup used by this run is no longer available."
                    )
                else:
                    record["key_providers"] = key_providers(document, deployment)
        return record, document

    def runs(self, owner, fetch_site, *, limit, before):
        visible, cursor = self.store.visible_jobs(owner, limit=limit, before=before)
        for record in visible:
            self._private_read(record, fetch_site)
            # Per-call rows stay on the single-run and report routes.
            record["receipt"].pop("calls", None)
        return visible, cursor

    def run(self, owner, identifier, fetch_site, *, shared_only=False):
        return self._job(
            owner,
            identifier,
            fetch_site=fetch_site,
            shared_only=shared_only,
            include_run_access=True,
        )[0]

    def cancel(self, owner, identifier):
        cancel_units = False
        with self.store.lock:
            record, document = self._job(owner, identifier, write=True)
            if record["state"] in TERMINAL:
                return record
            control = self._active.get(identifier)
            if control:
                control.cancelled.set()
            if not control or record["state"] == "queued":
                cancel_units = self._finish(
                    control
                    or RunControl(
                        self,
                        owner,
                        identifier,
                        self.store.hooks("run", owner, identifier),
                        kernel_name=self._run_kernel(record, document),
                    ),
                    "cancelled",
                    None,
                )
        if cancel_units:
            self._cancel_units("jobs", identifier)
        return self.run(owner, identifier, None)

    @staticmethod
    def _record_cancellations(record, units):
        if units:
            record["cancel_units"] = sorted(
                set(record.get("cancel_units", ())) | set(units)
            )

    def _cancel_units(self, table, identifier):
        with self.store.lock:
            if self._closing.is_set():
                return
            rows = self.store.rows(table, identifier)
        if not rows:
            return
        _, _, record, document = rows[0]
        units = record.get("cancel_units", ())
        if not units:
            return
        name = (
            self._run_kernel(record, document)
            if table == "jobs"
            else record.get("kernel")
        )
        if self._closing.is_set():
            return
        try:
            kernel = self.unit_kernel(name)
        except TransportError:
            return
        confirmed = set()
        for uid in units:
            if self._closing.is_set():
                return
            try:
                if kernel.cancel(APP, uid)["status"] in TERMINAL:
                    confirmed.add(uid)
            except KernelError as exc:
                if exc.code == "unknown_unit":
                    confirmed.add(uid)
        if confirmed:
            # A recovery call can return after close has shut the store.
            with self.store.lock:
                if self._closing.is_set():
                    return
                with self.store.transaction():
                    rows = self.store.rows(table, identifier)
                    if rows:
                        _, owner, record, document = rows[0]
                        record["cancel_units"] = sorted(
                            set(record.get("cancel_units", ())) - confirmed
                        )
                        put = (
                            self.store.put_job
                            if table == "jobs"
                            else self.store.put_topic
                        )
                        put(owner, record, document)

    def _expire_hold(self, owner, record, document):
        remaining = seconds_until_deadline(document, record)
        if remaining is None or remaining > 0:
            return False
        identifier = record["id"]
        pending = record.get("accounting", {}).get("pending_units", {})
        self._record_cancellations(record, pending)
        self._set_state(record, "failed", "deadline_exceeded")
        if pending:
            record["receipt"]["cost_unknown"] = True
        self.store.put_job(owner, record, document)
        self.store.save_receipt(identifier, record["receipt"])
        self.store.hooks("run", owner, identifier).settle()
        return True

    def resume(self, owner, identifier, body):
        with self.store.lock:
            with self.store.transaction():
                record, document = self._job(owner, identifier, write=True)
                if record["state"] != "held" or record["reason"] not in (
                    PROVIDER_HOLD_REASONS | {"keys_required"}
                ):
                    raise Refusal(409, "The run is not ready to resume.")
                expired = self._expire_hold(owner, record, document)
                if not expired:
                    byok = body.get("byok", {})
                    validate_keys(record["keys"], byok, document, self.deployment)
                    self._set_state(record, "queued")
                    self.store.put_job(owner, record, document)
            if not expired:
                self._queue(
                    owner,
                    record,
                    document,
                    dict(byok),
                    self.store.hooks("run", owner, identifier),
                )
        if expired:
            self._cancel_units("jobs", identifier)
            raise Refusal(409, "The run deadline has expired (deadline_exceeded).")
        return record

    def share(self, owner, identifier, body):
        with self.store.transaction():
            record, document = self._job(owner, identifier, write=True)
            sharing = body.get("sharing")
            if record["retention"] != "standard" or sharing not in ("private", "team"):
                raise RodError("Set private or team sharing on a standard run.")
            record["sharing"] = sharing
            self.store.put_job(owner, record, document)
            self.store.audit(
                owner,
                "share",
                record.get("plan_digest") or (_digest(document) if document else None),
                record["spend_usd"],
            )
        return record

    def discard(self, owner, identifier):
        with self.store.lock:
            record, _ = self._job(owner, identifier, write=True)
            if record["retention"] == "standard" or record["state"] not in TERMINAL:
                raise Refusal(
                    409, "Only a finished no-capture or ZDR report can be discarded."
                )
            self.store.artifacts.discard(owner, f"report:{identifier}")
        return {"discarded": True}

    def report(self, owner, identifier, fetch_site, *, shared_only=False):
        with self.store.lock:
            record, _ = self._job(
                owner, identifier, fetch_site=fetch_site, shared_only=shared_only
            )
            if record["state"] != "succeeded":
                raise missing()
            if record["retention"] != "standard":
                bundle, remaining = self.store.artifacts.get_with_ttl(
                    owner, f"report:{identifier}"
                )
                if bundle is None:
                    raise missing()
                bundle["expires_in_ms"] = int(remaining * 1000)
            else:
                bundle = self._artifact(identifier, "report.json")
            if isinstance(bundle.get("json"), dict) and "receipt" in bundle["json"]:
                bundle["json"]["receipt"] = record["receipt"]
            return bundle

    def evidence(self, owner, identifier, fetch_site, *, shared_only=False):
        record, _ = self._job(
            owner, identifier, fetch_site=fetch_site, shared_only=shared_only
        )
        if (
            record["retention"] != "standard"
            or not record["publication_grade"]
            or record["state"] != "succeeded"
        ):
            raise missing()
        return self._artifact(identifier, "evidence.json")

    def _artifact(self, identifier, filename):
        try:
            return json.loads((self.store.run_dir(identifier) / filename).read_bytes())
        except FileNotFoundError:
            raise missing() from None
