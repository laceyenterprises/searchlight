"""Offline coverage of team mode: desk model roles as host work units."""

import ast
import errno
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from io import BytesIO
from pathlib import Path
from shutil import copyfile
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from jsonschema import Draft202012Validator

from sew.cost_model import model_cost
from sew.host import StandaloneHost
from sew.insight.catalog import parse_profile, request_body
from sew.insight.collection_units import (
    NATIVE_HARNESSES,
    native_unit,
    run_collection_task,
)
from sew.kernel import KernelError
from sew.kernel.contract import CONTRACT, validate
from sew.kernel.model import ROD_MAX_OUTPUT_TOKENS, environment_model, judge_model
from sew.kernel.runner import PROGRESS, Reply, RunnerStop, execute_calls
from sew.live_harness import ProcessOutcome
from sew.rod.team import list_price
from sew.providers import HttpResponse
from sew.rod import desk as desk_module, pipeline, team as team_module
from sew.rod.deployment import UNIT_HARNESSES
from sew.rod.jobs import Reservation, owner_id
from sew.rod.overlay import Overlay
from sew.rod.request import RodError
from sew.rod.runtime import LocalRun
from sew.rod.transport import TransportError
from sew.topic.artifacts import sha256
from test_rod_accounts import AUTH, client
from test_rod_service import (
    ACKS,
    QUESTION,
    TOPIC,
    Queue,
    _two_setups,
    api,
    eventually,
    request,
)
from test_rod_service import config as config
from test_rod_service import no_host_keys as no_host_keys

ADMIN = owner_id("admin")
KERNEL = {"name": "fixture-host", "version": "1"}
REFUSAL = "App unit endpoint returned invalid_request. (HTTP 403, model_denied)"
FACT = "A new buffer holds 32 entries."
PAGE_URL = "https://example.org/capacity"
CLASSES = {
    "query_writer": [{"class": "openai-writer-class", "vendor": "openai"}],
    "writer": [{"class": "anthropic-writer-class", "vendor": "anthropic"}],
    "extraction": [{"class": "anthropic-writer-class", "vendor": "anthropic"}],
    "verification": [{"class": "anthropic-writer-class", "vendor": "anthropic"}],
    "brief": [{"class": "anthropic-writer-class", "vendor": "anthropic"}],
    "judge": [
        {"class": "anthropic-judge-class", "vendor": "anthropic"},
        {"class": "anthropic-spare-judge-class", "vendor": "anthropic"},
        {"class": "openai-judge-class", "vendor": "openai"},
    ],
    "agent": [
        {"class": "openai-agent-class", "vendor": "openai"},
        {"class": "xai-agent-class", "vendor": "xai"},
    ],
}
# Unit usage: 60 fresh input, 40 cache reads, 20 cache writes and 30 output.
USAGE = {
    "tokens_in": 120,
    "tokens_out": 30,
    "tokens_cached": 40,
    "tokens_cache_write": 20,
}
TOKENS = {"input": 60, "output": 30, "cache_read": 40, "cache_write": 20}
UNIT_USD = 0.01
CAPS = {"monthly_usd": 200, "per_run_usd": 50}


class FakeKernel:
    """The host's unit kernel: each submitted bundle runs the test's responder."""

    def __init__(self, respond, *, refuse=(), holds=0):
        self.respond = respond
        self.refuse = set(refuse)
        self.holds = holds
        self.units, self.refused, self.watched = [], [], []
        self.watch = None
        self.submissions = []
        self._units, self._states, self._outputs, self._bundles = {}, {}, {}, {}

    def describe(self, app=None):
        return {
            "contract": CONTRACT,
            "kernel": KERNEL,
            "limits": {"max_inflight": None},
        }

    def submit(self, *, unit, bundle_dir, retry_after_attempt=None):
        self.submissions.append(unit["unit_id"])
        validate("unit", unit)
        if unit["model"] in self.refuse:
            # The host checks the model against the worker classes first.
            self.refused.append(unit)
            raise KernelError("invalid_request", REFUSAL)
        uid = unit["unit_id"]
        if self.watch is not None:
            self.watched.append(("submit", self.watch()))
        if uid in self._states:
            if unit["budget"] != self._units[uid]["budget"]:
                raise KernelError("invalid_request", "Unit budget changed")
            return self._states[uid]
        bundle = {}
        for row in unit["bundle"]["files"]:
            data = (Path(bundle_dir) / "files" / row["path"]).read_bytes()
            assert hashlib.sha256(data).hexdigest() == row["sha256"]
            bundle[row["path"]] = data
        self.units.append(unit)
        self._units[uid] = unit
        state = {"status": "succeeded", "attempt": 1, "unit_id": uid}
        if self.holds:
            self.holds -= 1
            self._bundles[uid] = bundle
            retry = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=1)
            state = {
                "status": "held",
                "attempt": 1,
                "unit_id": uid,
                "reason": "window_pacing",
                "retry_at": retry.isoformat().replace("+00:00", "Z"),
            }
        else:
            self._outputs[uid] = self.respond(unit, bundle)
        self._states[uid] = state
        return state

    def observe(self, *, app, unit_id):
        if unit_id not in self._states:
            raise KernelError("unknown_unit", "Unit is absent")
        state = self._states[unit_id]
        if self.watch is not None:
            self.watched.append(("observe", self.watch()))
        if state["status"] == "held":
            # The window reopens and a new attempt runs the same bundle.
            self._outputs[unit_id] = self.respond(
                self._units[unit_id], self._bundles.pop(unit_id)
            )
            state = {"status": "succeeded", "attempt": 2, "unit_id": unit_id}
            self._states[unit_id] = state
        return state

    def collect(self, *, app, unit_id, out_dir):
        state, unit = self._states[unit_id], self._units[unit_id]
        name, value = self._outputs[unit_id]
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        (Path(out_dir) / name).write_text(json.dumps(value))
        digest = hashlib.sha256(unit_id.encode()).hexdigest()
        return {
            "status": "succeeded",
            "attempt": state["attempt"],
            "outputs": [name],
            "checkpoint": {digest: {"output": name}},
            "usage": [
                {
                    "call_digest": digest,
                    "model": unit["model"],
                    **USAGE,
                    "billing_basis": "subscription",
                }
            ],
            "kernel": KERNEL,
            "worker_class": unit["worker_classes"][0],
            "cost": {
                "billing_basis": ["subscription"],
                "list_price_equivalent_usd": UNIT_USD,
                "amortized_subscription_usd": None,
            },
        }

    def cancel(self, *, app, unit_id):
        if unit_id not in self._states:
            raise KernelError("unknown_unit", "Unit is absent")
        self._bundles.pop(unit_id, None)
        self._states[unit_id] = {
            "status": "cancelled",
            "attempt": 1,
            "unit_id": unit_id,
        }
        return self._states[unit_id]

    def by_role(self, role):
        return [unit for unit in self.units if unit["role"] == role]


class FakeHost(StandaloneHost):
    """A host whose kernel() returns the fake unit kernel."""

    def __init__(self, env, plugin):
        super().__init__(env)
        self.plugin = plugin

    def kernel(self):
        return self.plugin


class RunnerKernel(FakeKernel):
    """Expose the runner's own Result and output files to the desk."""

    def __init__(self, root, run):
        self.root = root
        self.results = {}

        def execute(unit, bundle):
            uid = unit["unit_id"]
            out = root / uid
            out.mkdir()
            run(unit, bundle, out)
            self.results[uid] = json.loads((out / "result.json").read_bytes())

        super().__init__(execute)

    def submit(self, **kwargs):
        state = super().submit(**kwargs)
        result = self.results[state["unit_id"]]
        state.update(
            {key: result[key] for key in ("status", "reason") if key in result}
        )
        return state

    def collect(self, *, app, unit_id, out_dir):
        result = self.results[unit_id]
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        for name in result["outputs"]:
            copyfile(self.root / unit_id / name, Path(out_dir) / name)
        return {
            **result,
            "kernel": KERNEL,
            "worker_class": self._units[unit_id]["worker_classes"][0],
        }


def reply(payload):
    """A desk model reply keyed by the payload's response contract."""
    contract = payload["response_contract"]
    key = next(iter(contract))
    if key == "claims" and "report" in payload:
        brief = payload["report"]["brief"]
        return {
            "claims": [
                {"text": brief.rsplit(" [1]", 1)[0], "quote": brief, "sources": [1]}
            ]
        }
    if key == "claims":
        urls = [row["url"] for row in payload["sources"]]
        return {"claims": [{"text": FACT, "source": urls.index(PAGE_URL) + 1}]}
    if key in {"supported", "present"}:
        return {key: dict.fromkeys(contract[key], 1)}
    if key == "value":
        return {
            key: {
                label: {"score": 3, "reason": "Useful detail"}
                for label in contract[key]
            }
        }
    if key == "answer":
        marker = next(iter(payload["claims"]))
        return {
            "answer": [
                f"{FACT} [c:{marker}]",
                f"The capacity is 32 entries. [c:{marker}]",
            ],
            "gaps": [],
            "for_an_expert": [],
        }
    if key == "label":
        return {"label": "supported", "reason": "Matches the evidence."}
    if key == "dimensions":
        return {
            key: {
                label: {"preference": "tie", "reason": "Comparable reports."}
                for label in contract[key]
            }
        }
    if key == "brief":
        return {"brief": "Published guidance answers the question [1]."}
    if key == "questions":
        return {"questions": [QUESTION]}
    pytest.fail(f"Unexpected contract {key}")


def respond(unit, bundle):
    if unit["stage"] == "native-cell":
        inputs = json.loads(bundle["collection.json"])
        # The unit runner's own checks on a native cell bundle.
        profile = parse_profile(inputs["profile"], "collection.json")
        question = inputs["question"]
        body = request_body(profile, question, inputs["values"])
        assert profile.harness == unit["role"] and body["model"] == unit["model"]
        assert native_unit(profile, inputs["auth_mode"])
        record = {
            "arm_id": profile.arm_id,
            "question_id": question["id"],
            "auth": "subscription",
            "request": {
                "method": profile.method,
                "url": profile.endpoint,
                "body": body,
            },
            "status": "ok",
            "kind": "answer",
            "model": unit["model"],
            "response": f"{FACT} {PAGE_URL}",
            "items": [],
            "usage": {"input_tokens": 100, "output_tokens": 20},
            "tool_counts": {},
            "cost": {"usd": 0.0, "basis": "subscription", "credits": 0.0},
        }
        return "collection-result.json", {"record": record, "attempted": True}
    (payload,) = json.loads(bundle["calls.json"])
    return "replies.json", [reply(payload)]


class NoModelTransport:
    """HTTP collection stays Local; a model call over HTTP fails the test."""

    def __init__(self):
        fixture = json.loads(
            (
                Path(__file__).parent / "fixtures/insight-answers/xai-responses.json"
            ).read_bytes()
        )
        passage = " ".join(
            f"Buffer {index} has a dedicated maintenance schedule."
            for index in range(40)
        )
        fixture["output"][1]["content"][0]["text"] = f"{passage} {PAGE_URL}"
        self.fixture = fixture
        self.calls = []

    def request(self, method, url, **_):
        assert "api.x.ai" in url, url
        self.calls.append(url)
        return HttpResponse(200, {**self.fixture, "usage": {"cost_in_usd_ticks": 1000}})


class OutageKernel(FakeKernel):
    def __init__(self, stage):
        super().__init__(respond)
        self.outage = True
        self.stage = stage

    def submit(self, *, unit, bundle_dir, retry_after_attempt=None):
        uid = unit["unit_id"]
        cached = uid in self._states
        state = super().submit(unit=unit, bundle_dir=bundle_dir)
        if not cached and self.outage and unit["stage"] == self.stage:
            state.update(status="failed", reason="provider_unavailable")
        return state

    def collect(self, *, app, unit_id, out_dir):
        if self._states[unit_id]["status"] == "failed":
            return {
                "status": "failed",
                "reason": "provider_unavailable",
                "attempt": 1,
                "outputs": [],
                "checkpoint": {},
                "usage": [],
                "kernel": KERNEL,
                "worker_class": self._units[unit_id]["worker_classes"][0],
            }
        return super().collect(app=app, unit_id=unit_id, out_dir=out_dir)


class LocalModels(NoModelTransport):
    """Local API-key model routes answer with the same replies as units."""

    def __init__(self):
        super().__init__()
        self.models = []

    def request(self, method, url, *, json_body=None, **kwargs):
        if "api.x.ai" in url:
            return super().request(method, url, **kwargs)
        self.models.append(json_body["model"])
        text = json.dumps(reply(json.loads(json_body["messages"][0]["content"])))
        return HttpResponse(
            200,
            {
                "content": [{"type": "text", "text": text}],
                "stop_reason": "end_turn",
                "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                "usage": {
                    "input_tokens": 12,
                    "output_tokens": 9,
                    "prompt_tokens": 12,
                    "completion_tokens": 9,
                },
            },
        )


@pytest.fixture
def team(config, monkeypatch):
    """A team-mode desk config whose host supplies the fake unit kernel."""
    make, _ = config
    now = time.monotonic()

    class UnitEvent(Event):
        def wait(self, timeout):
            nonlocal now
            assert pipeline.time is clock
            now += timeout
            return self.is_set()

    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(pipeline, "time", clock)
    monkeypatch.setattr(pipeline, "Event", UnitEvent)
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    monkeypatch.setattr(LocalRun, "_sleep", lambda *_: None)
    monkeypatch.setattr(
        "sew.rod.credentials.CredentialResolver.resolve",
        lambda *_: ("fixture-host-key", "fixture"),
    )
    monkeypatch.setattr(
        "sew.rod.runtime.capture_page",
        lambda url, **_: {"status": "captured", "text": FACT, "resolved_url": url},
    )

    def build(kernel, classes=CLASSES):
        cfg = make(auth=AUTH, kernel="host", worker_classes=classes)
        return replace(cfg, host=FakeHost(cfg.host.env, kernel))

    return build


def _desk(cfg, **kwargs):
    desk = desk_module.Desk(cfg, **kwargs)
    with suppress(RodError):  # Already enrolled in this state root.
        desk.accounts.add("admin", "admin", CAPS)
    return desk


def _launch(desk, work, **body):
    planned = desk.make_plan(ADMIN, {"request": work})
    return desk.launch(ADMIN, {"confirm_token": planned["confirm_token"], **body})["id"]


def test_team_publication_run_through_host_kernel(team):
    kernel = FakeKernel(respond, holds=1)
    cfg, setups = _two_setups(team(kernel))
    transport = NoModelTransport()
    desk = _desk(cfg, transport=transport)
    try:
        primary = CLASSES["judge"][0]["class"]
        changed = cfg.deployment.writer.model

        def change_after_first_judge(unit, bundle):
            if unit["role"] == "judge" and len(kernel.by_role("judge")) == 1:
                desk.admin.settings("models", {"judge": {primary: changed}})
            return respond(unit, bundle)

        kernel.respond = change_after_first_judge
        # Admin defaults for both judge classes; other roles keep class defaults.
        desk.admin.settings(
            "models",
            {
                "judge": {
                    "anthropic-judge-class": "claude-opus-5",
                    "openai-judge-class": "gpt-6.1-sol",
                }
            },
        )
        work = {
            **request(keys="host"),
            "diligence": "verified",
            "setups": setups,
            "publication_grade": True,
            "budget": {"max_usd": 40},
        }
        options = desk.evaluate(ADMIN, {"request": work})
        assert options["available"], options
        assert options["kernel"] == "host"
        identifier = _launch(desk, work)
        kernel.watch = lambda: desk.run(ADMIN, identifier, None)
        desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        assert record["state"] == "succeeded", record

        # The first unit was held with its retry time, then resumed: the job
        # went back to its working stage before the next unit was submitted.
        (_, before), (event, held), (_, after) = kernel.watched[:3]
        assert event == "observe"
        assert (held["state"], held["reason"]) == ("held", "window_pacing")
        assert held["retry_at"]
        assert before["state"] == after["state"] == "grading"

        # Model roles ran only as units; HTTP collection stayed Local.
        assert len(transport.calls) == 2
        judges = kernel.by_role("judge")
        assert {(*unit["worker_classes"], unit["model"]) for unit in judges} == {
            ("anthropic-judge-class", "claude-opus-5"),
            ("openai-judge-class", "gpt-6.1-sol"),
            (primary, changed),
        }
        primary_units = [unit for unit in judges if unit["worker_classes"] == [primary]]
        assert primary_units[0]["model"] != changed
        assert all(unit["model"] == changed for unit in primary_units[1:])
        assert {unit["stage"] for unit in judges} == {"rod-judge"}
        roles = {unit["role"] for unit in kernel.units}
        assert {"extraction", "verification", "brief", "judge"} <= roles
        for unit in kernel.units:
            if unit["role"] != "judge":
                # No admin default: the class default, the desk's model of its vendor.
                assert unit["worker_classes"] == ["anthropic-writer-class"]
                assert unit["model"] == cfg.deployment.writer.model
            assert not unit["allow_model_change"]

        # Each unit's Result.cost lands once in pool_cost, read by the receipt.
        pool = record["pool_cost"]
        assert sorted(row["unit"] for row in pool) == sorted(
            unit["unit_id"] for unit in kernel.units
        )
        by_id = {unit["unit_id"]: unit for unit in kernel.units}
        for row in pool:
            unit = by_id[row["unit"]]
            assert row["role"] == unit["role"]
            assert row["worker_class"] == unit["worker_classes"][0]
            assert row["usd"] == UNIT_USD
            assert row["tokens"] == TOKENS
        report = desk.report(ADMIN, identifier, None)["json"]
        schema = json.loads(
            files("sew.rod").joinpath("rod-report-v1.schema.json").read_bytes()
        )
        Draft202012Validator(schema).validate(report)
        receipt = report["cost_receipt"]
        assert receipt["pool_cost"] == pool
        assert receipt["pool_spend"]["usd"] == pytest.approx(UNIT_USD * len(pool))
        unit_calls = [call for call in receipt["calls"] if "unit" in call]
        assert len(unit_calls) == len(pool)
        assert all(call["model_list_usd"] == UNIT_USD for call in unit_calls)
        assert receipt["tokens"]["cached_input"] >= 40 * len(pool)
        assert receipt["tokens"]["cache_write"] >= 20 * len(pool)
        assert set(report["grade_card"]["rubric"]["judges"].values()) == {
            "anthropic",
            "openai",
        }
        routes = report["grade_card"]["rubric"]["verdict_routes"]
        assert [row["model"] for row in routes] == [unit["model"] for unit in judges]
        assert [row["vendor"] for row in routes] == [
            next(
                worker["vendor"]
                for worker in CLASSES["judge"]
                if [worker["class"]] == unit["worker_classes"]
            )
            for unit in judges
        ]
        assert "Host pool spend" in desk.report(ADMIN, identifier, None)["md"]
    finally:
        desk.close()


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("remove_agreement", [False, True])
def test_publication_reconciles_saved_agreement_unit(
    team, monkeypatch, legacy, remove_agreement
):
    kernel = FakeKernel(respond)
    cfg, setups = _two_setups(team(kernel))
    work = {
        **request(keys="host"),
        "diligence": "verified",
        "setups": setups,
        "publication_grade": True,
        "budget": {"max_usd": 40},
    }
    with api(cfg, transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        baseline_id = _launch(desk, work)
        desk._executor.drain()
        baseline = desk.run(ADMIN, baseline_id, None)
        assert baseline["state"] == "succeeded", baseline
        call_cap = len(kernel.units)
        judge_count = len(kernel.by_role("judge"))

    kernel.units.clear()
    kernel.submissions.clear()
    with api(cfg, transport=NoModelTransport()) as (_, desk):
        identifier = _launch(desk, work)
        # Planning requires a worst-case call allowance. Exercise replay at the
        # lower cap for the exact number of calls this fixture makes.
        with desk.store.transaction():
            _, owner, record, document = desk.store.rows("jobs", identifier)[0]
            document["caps"]["max_model_calls"] = call_cap
            desk.store.put_job(owner, record, document)
        # The queued worker already has a copy of the frozen plan.
        _, (_, queued, _) = desk._executor.tasks[0]
        queued["caps"]["max_model_calls"] = call_cap
        collect = kernel.collect

        def stop_before_last_collection(**kwargs):
            if len(kernel.by_role("judge")) == judge_count:
                raise KernelError("result_unavailable", "Host result unavailable")
            return collect(**kwargs)

        with monkeypatch.context() as patch:
            if legacy:
                key = pipeline.rubric.RubricTask.key
                reserve = pipeline.RunControl.reserve

                def route_key(task, pin):
                    if pin is None:
                        index = 0 if task.role == "primary" else -1
                        route = cfg.deployment.judges[index]
                        pin = [
                            route.provider,
                            route.model,
                            CLASSES["judge"][index]["class"],
                        ]
                    return key(task, pin)

                def legacy_spec(control, *args, spec=None, **kwargs):
                    if spec is not None:
                        spec.pop("judge_vendor", None)
                    return reserve(control, *args, spec=spec, **kwargs)

                patch.setattr(pipeline.rubric.RubricTask, "key", route_key)
                patch.setattr(pipeline.RunControl, "reserve", legacy_spec)
            patch.setattr(kernel, "collect", stop_before_last_collection)
            desk._executor.drain()
        held = desk.store.rows("jobs", identifier)[0][2]
        assert (held["state"], held["reason"]) == (
            "held",
            "model_temporarily_unavailable",
        )
        uid = kernel.units[-1]["unit_id"]
        assert set(held["accounting"]["pending_units"]) == {uid}
        assert held["accounting"]["model_calls"] == call_cap

    primary, spare, agreement = CLASSES["judge"]
    classes = {
        **CLASSES,
        "judge": [primary, spare] if remove_agreement else [agreement, primary, spare],
    }
    new_cfg, _ = _two_setups(team(kernel, classes))
    collected = []

    def track_collection(**kwargs):
        collected.append(kwargs["unit_id"])
        return collect(**kwargs)

    monkeypatch.setattr(kernel, "collect", track_collection)
    with api(new_cfg, transport=NoModelTransport()) as (_, desk):
        desk.resume(ADMIN, identifier, {})
        desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        assert record["state"] == "succeeded", record
        assert len(kernel.submissions) == call_cap
        assert collected == [uid]
        (settled,) = [
            call for call in record["receipt"]["calls"] if call.get("unit") == uid
        ]
        assert settled["model_list_usd"] == UNIT_USD
        accounting = desk.store.rows("jobs", identifier)[0][2]["accounting"]
        assert accounting["model_calls"] == call_cap
        assert not accounting["pending_units"]
        (charged,) = desk.store.db.execute(
            "SELECT charged_usd FROM budget_operations WHERE id=?", (identifier,)
        ).fetchone()
        assert float(charged) == pytest.approx(baseline["spend_usd"])
        result = desk.report(ADMIN, identifier, None)["json"]["grade_card"]["rubric"]
        assert not result["same_vendor"]
        for role, worker in (("primary", primary), ("agreement", agreement)):
            models = {
                unit["model"]
                for unit in kernel.by_role("judge")
                if unit["worker_classes"] == [worker["class"]]
            }
            assert result["judges"][role] == worker["vendor"]
            assert models == {result["judge_models"][role]}
        for row in result["rows"]:
            assert (
                row["evidence_provider"]
                == new_cfg.deployment.setups[row["arm"]].provider
            )
            for role, verdict in row["judges"].items():
                assert verdict["independent_of_evidence_provider"] == (
                    result["judges"][role] != row["evidence_provider"]
                )


@pytest.mark.parametrize(
    "stage, outcome",
    [
        ("coverage", "reordered"),
        ("pairwise", "reordered"),
        ("coverage", "unavailable"),
        ("pairwise", "unavailable"),
        ("coverage", "saved_same_vendor"),
        ("pairwise", "saved_same_vendor"),
        ("verify", "saved_same_vendor"),
    ],
)
def test_publication_resumes_between_judges(team, monkeypatch, stage, outcome):
    kernel = FakeKernel(respond)
    cfg, setups = _two_setups(team(kernel))
    primary, spare, agreement = CLASSES["judge"]
    work = {
        **request(keys="host"),
        "diligence": "verified",
        "setups": setups,
        "publication_grade": True,
        "budget": {"max_usd": 40},
    }
    task_key = pipeline.rubric.RubricTask.key
    invoke = team_module.TeamUnits.model
    get = pipeline._Checkpoints.get
    current = None
    interrupted = None

    def remember_task(task, pin):
        nonlocal current
        current = task
        return task_key(task, pin)

    def interrupt_or_replay_old_route(units, role, payload, **kwargs):
        nonlocal interrupted
        if (
            role == "judge"
            and kwargs["judge"] == "agreement"
            and current.stage == stage
            and interrupted is None
        ):
            interrupted = current.job
            if outcome == "saved_same_vendor":
                return invoke(
                    units, role, payload, **{**kwargs, "vendor": primary["vendor"]}
                )
            units.control.stopping.set()
            raise TransportError("run_interrupted")
        return invoke(units, role, payload, **kwargs)

    def stop_after_saved(checkpoints, *args, **kwargs):
        result = get(checkpoints, *args, **kwargs)
        if interrupted is not None and outcome == "saved_same_vendor":
            checkpoints.control.stopping.set()
            checkpoints.control.check()
        return result

    with api(cfg, transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier = _launch(desk, work)
        with monkeypatch.context() as patch:
            patch.setattr(pipeline.rubric.RubricTask, "key", remember_task)
            patch.setattr(team_module.TeamUnits, "model", interrupt_or_replay_old_route)
            patch.setattr(pipeline._Checkpoints, "get", stop_after_saved)
            desk._executor.drain()
        interrupted_record = desk.store.rows("jobs", identifier)[0][2]
        assert interrupted is not None
        assert interrupted_record["state"] == "grading"
        assert not interrupted_record["accounting"]["pending_units"]
        assert interrupted_record["judge_vendors"] == {
            "primary": primary["vendor"],
            "agreement": agreement["vendor"],
        }
        paid = len(kernel.submissions)

    classes = (
        [primary, spare] if outcome == "unavailable" else [agreement, primary, spare]
    )
    new_cfg, _ = _two_setups(team(kernel, {**CLASSES, "judge": classes}))
    with api(new_cfg, transport=NoModelTransport()) as (_, desk):
        desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        assert record["state"] == "succeeded", record
        report = desk.report(ADMIN, identifier, None)
        result = report["json"]["grade_card"]["rubric"]
        by_role = {
            row["role"]: row["vendor"]
            for row in result["verdict_routes"]
            if row["stage"] == stage and row["job"] == list(interrupted)
        }
        assert by_role["primary"] == primary["vendor"]
        if outcome == "reordered":
            assert by_role["agreement"] == agreement["vendor"]
            assert not result["same_vendor"]
            assert any(
                unit["worker_classes"] == [agreement["class"]]
                for unit in kernel.units[paid:]
            )
        else:
            comparison = list(interrupted[:3] if stage == "pairwise" else interrupted)
            assert {"stage": stage, "job": comparison} in result["same_vendor"]
            assert "Same-vendor comparisons excluded" in report["md"]
            if outcome == "unavailable":
                assert "agreement" not in by_role
            else:
                assert by_role["agreement"] == primary["vendor"]
            if stage == "pairwise":
                assert {
                    stats["agreement"]["label_pairs"]
                    for stats in result["pairwise"]["all"].values()
                } == {0}
            else:
                metric = "coverage" if stage == "coverage" else "faithfulness"
                if outcome == "unavailable" or stage == "verify":
                    assert result["binary_agreement"][metric]["label_pairs"] == 0
                else:
                    assert result["binary_agreement"][metric]["label_pairs"] == 1
        assert len(kernel.submissions) == len(set(kernel.submissions))
        assert record["spend_usd"] == pytest.approx(
            interrupted_record["spend_usd"]
            + UNIT_USD * (len(kernel.submissions) - paid)
        )


def test_local_publication_replays_legacy_verdicts_at_call_cap(config, monkeypatch):
    make, _ = config
    cfg, setups = _two_setups(make(auth=AUTH))
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    monkeypatch.setattr(
        LocalRun,
        "capture",
        lambda *_, **__: {
            "status": "captured",
            "text": FACT,
            "resolved_url": PAGE_URL,
        },
    )
    models = LocalModels()
    get = pipeline._Checkpoints.get
    task_key = pipeline.rubric.RubricTask.key
    legacy_keys = {}

    def track_key(task, pin):
        key = task_key(task, pin)
        if isinstance(pin, list):
            legacy_keys[f"rubric:{key}"] = f"rubric:{task_key(task, pin[1])}"
        return key

    def write_legacy(checkpoints, key, run, **kwargs):
        result = get(checkpoints, key, run, **kwargs)
        if key in legacy_keys:
            root = checkpoints.root
            old_path = root / (sha256(legacy_keys[key].encode()) + ".json")
            old_path.write_text(json.dumps(result["verdict"]))
            (root / (sha256(key.encode()) + ".json")).unlink()
        return result

    work = {
        **request(),
        "diligence": "verified",
        "setups": setups,
        "publication_grade": True,
        "budget": {"max_usd": 40},
    }
    keys = {
        vendor: uuid4().hex
        for vendor in {setup.provider for setup in cfg.deployment.setups.values()}
    }
    with api(cfg, transport=models) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier = _launch(desk, work, byok=keys)
        write_artifact = pipeline.write_artifact

        def stop_before_manifest(path, data):
            if path.name == "manifest.json":
                control = desk._active[identifier]
                control.stopping.set()
                control.check()
            return write_artifact(path, data)

        with monkeypatch.context() as patch:
            patch.setattr(pipeline.rubric.RubricTask, "key", track_key)
            patch.setattr(pipeline._Checkpoints, "get", write_legacy)
            patch.setattr(pipeline, "write_artifact", stop_before_manifest)
            desk._executor.drain()
        assert legacy_keys
        with desk.store.transaction():
            _, owner, saved, document = desk.store.rows("jobs", identifier)[0]
            assert saved["spend_usd"] > 0
            document["caps"]["max_model_calls"] = saved["accounting"]["model_calls"]
            desk.store.put_job(owner, saved, document)

    count = len(models.models)
    with api(cfg, transport=models) as (_, desk):
        desk.resume(ADMIN, identifier, {"byok": keys})
        desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        assert record["state"] == "succeeded", record
        assert len(models.models) == count
        assert record["spend_usd"] == saved["spend_usd"]
        rubric = desk.report(ADMIN, identifier, None)["json"]["grade_card"]["rubric"]
        assert rubric["binary_agreement"]["coverage"]["exact_agreement"] == 1
        assert rubric["judges"] == {
            role: next(
                s["provider"] for s in document["steps"] if s["id"] == f"rubric_{role}"
            )
            for role in ("primary", "agreement")
        }


@pytest.mark.parametrize(
    "agreement,reason",
    [
        (
            {"class": "anthropic-spare-judge-class", "vendor": "anthropic"},
            "Publication grade in team mode needs judge worker classes from two vendors.",
        ),
        (
            {"class": "xai-judge-class", "vendor": "xai"},
            "Set an admin model default for the judge worker class xai-judge-class.",
        ),
    ],
)
def test_unavailable_judge_route_greys_publication_grade(team, agreement, reason):
    classes = {
        **CLASSES,
        "judge": [CLASSES["judge"][0], agreement],
    }
    cfg, setups = _two_setups(team(FakeKernel(respond), classes))
    desk = _desk(cfg)
    try:
        work = {
            **request(keys="host"),
            "diligence": "verified",
            "setups": setups,
            "publication_grade": True,
        }
        result = desk.evaluate(ADMIN, {"request": work})
        assert result["publication_grade"] == {"available": False, "reason": reason}
        assert not result["available"] and reason in result["reasons"]
        # Without publication grade the same request runs on team classes.
        plain = {**work, "publication_grade": False}
        options = desk.evaluate(ADMIN, {"request": plain})
        assert options["available"], options["reasons"]
    finally:
        desk.close()


def test_worker_class_cannot_claim_conflicting_judge_vendors(team):
    first = CLASSES["judge"][0]
    classes = {**CLASSES, "judge": [first, {**first, "vendor": "openai"}]}
    with pytest.raises(RodError, match="conflicting vendor assignments"):
        team(FakeKernel(respond), classes)


def _bounded_agents(cfg):
    # The default agent prior crosses Grok's long-context price band, which
    # leaves no budget upper bound; a deployment overlay keeps it inside.
    overlay = Overlay(cost_priors={"agent": ((48000, 4000), (150000, 16000))})
    return replace(cfg, deployment=replace(cfg.deployment, overlay=overlay))


def test_grok_agent_setup_uses_only_the_xai_agent_class(team, tmp_path, monkeypatch):
    def run(unit, bundle, out):
        inputs = json.loads(bundle["collection.json"])
        event = {
            "type": "assistant",
            "message": {
                "model": unit["model"],
                "content": [{"type": "text", "text": f"{FACT} {PAGE_URL}"}],
                "usage": {
                    "input_tokens": 60,
                    "cache_read_input_tokens": 40,
                    "output_tokens": 30,
                },
            },
        }
        monkeypatch.setattr(
            "sew.live_harness.spawn_and_capture",
            lambda *_, **__: ProcessOutcome(events=[{"event": event}], exit_code=0),
        )
        run_collection_task(
            unit, 1, inputs, out, {}, [], None, started=time.monotonic(), cancelled=None
        )

    monkeypatch.setattr(
        "sew.insight.grok._unit_credentials",
        lambda *_: (None, {"GROK_HOME": str(tmp_path)}, []),
    )
    kernel = RunnerKernel(tmp_path, run)
    desk = _desk(_bounded_agents(team(kernel)), transport=NoModelTransport())
    try:
        work = {
            **request(keys="host"),
            "routes": ["agent"],
            "setups": ["grok-native.research"],
            "budget": {"max_usd": 40},
        }
        assert desk.evaluate(ADMIN, {"request": work})["available"]
        identifier = _launch(desk, work)
        desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        assert record["state"] == "succeeded", record
        (unit,) = kernel.units
        assert unit["stage"] == "native-cell" and unit["role"] == "grok"
        assert unit["worker_classes"] == ["xai-agent-class"]
        assert unit["model"] == "grok-4.6"
        (row,) = record["pool_cost"]
        assert (row["role"], row["worker_class"]) == ("agent", "xai-agent-class")
        (call,) = record["receipt"]["calls"]
        assert (
            call["tokens"]
            == row["tokens"]
            == {"input": 60, "cache_read": 40, "output": 30}
        )
        price = model_cost(
            unit["model"],
            {
                "input": 60,
                "cached_input": 40,
                "output": 30,
                "accounting_source": "measured",
            },
            desk.deployment.prices,
        )["amount_usd"]
        assert price > 0
        assert call["model_list_usd"] == row["usd"] == record["spend_usd"] == price
        receipt = desk.report(ADMIN, identifier, None)["json"]["cost_receipt"]
        assert receipt["model_list"]["usd"] == receipt["pool_spend"]["usd"] == price
        assert receipt["tokens"] == {
            "input": 60,
            "output": 30,
            "cached_input": 40,
        }
    finally:
        desk.close()
    without_xai = {**CLASSES, "agent": CLASSES["agent"][:1]}
    desk = _desk(team(FakeKernel(respond), without_xai))
    try:
        result = desk.evaluate(ADMIN, {"request": work})
        setup = result["setups"]["grok-native.research"]
        reason = "Team mode needs an agent worker class for xai."
        assert (setup["available"], setup["reason"]) == (False, reason)
        assert not result["available"]
    finally:
        desk.close()


def _writer_run(monkeypatch):
    monkeypatch.setattr("sew.rod.pipeline.write_queries", lambda *_, **__: {})
    monkeypatch.setattr(
        LocalRun,
        "collect",
        lambda *_, **__: {
            "status": "ok",
            "items": [{"url": PAGE_URL, "text": "Public standards"}],
        },
    )
    return {
        **request(keys="host"),
        "input": {"questions": [QUESTION, "Which standards describe gallery heat?"]},
        "routes": ["search_writer"],
        "setups": ["brave.search"],
    }


def _one_native_call():
    return {
        **request(keys="host"),
        "routes": ["agent"],
        "setups": ["grok-native.research"],
        "budget": {"max_usd": 40, "max_model_calls": 1},
    }


def _hold_paid_unit(desk, kernel, monkeypatch):
    def unavailable(**_):
        raise KernelError("result_unavailable", "Result temporarily unavailable")

    identifier = _launch(desk, _one_native_call())
    with monkeypatch.context() as patch:
        patch.setattr(kernel, "collect", unavailable)
        desk._executor.drain()
    (uid,) = kernel.submissions
    record = desk.run(ADMIN, identifier, None)
    assert record["state"] == "held"
    assert kernel._states[uid]["status"] == "succeeded"
    assert set(record["accounting"]["pending_units"]) == {uid}
    assert record["accounting"]["model_calls"] == 1
    return identifier, uid, record["accounting"]["pending_units"]


def _track_settlements(monkeypatch):
    settled = []
    settle = Reservation.settle

    def track(reservation):
        charge = settle(reservation)
        settled.append(charge)
        return charge

    monkeypatch.setattr(Reservation, "settle", track)
    return settled


def _assert_paid_unit(desk, kernel, identifier, uid):
    record = desk.run(ADMIN, identifier, None)
    assert record["state"] == "succeeded", record
    assert record["accounting"]["model_calls"] == 1
    assert not record["accounting"]["pending_units"]
    assert not record["receipt"]["cost_unknown"]
    assert record["spend_usd"] == UNIT_USD
    (call,) = record["receipt"]["calls"]
    assert call["unit"] == uid
    assert [unit["unit_id"] for unit in kernel.units] == [uid]
    spent, reserved = desk.store.budget_totals(ADMIN)
    assert float(spent["host"]) == UNIT_USD
    assert not reserved


@pytest.mark.parametrize("stored_kernel", ["record", "plan"])
@pytest.mark.parametrize(
    "outcome", ["collect", "hold_then_collect", "hold_then_cancel"]
)
def test_restart_with_local_keeps_admitted_host_kernel(
    team, monkeypatch, stored_kernel, outcome
):
    kernel = FakeKernel(respond)
    cfg = _bounded_agents(team(kernel))
    settlements = _track_settlements(monkeypatch)
    with api(cfg, transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier, uid, pending = _hold_paid_unit(desk, kernel, monkeypatch)
        _, owner, record, document = desk.store.rows("jobs", identifier)[0]
        assert record["kernel"] == "host"
        if stored_kernel == "plan":
            del record["kernel"]
            with desk.store.transaction():
                desk.store.put_job(owner, record, document)

    cfg = replace(cfg, deployment=replace(cfg.deployment, kernel="local"))
    transport = NoModelTransport()
    with api(cfg, transport=transport) as (_, desk):
        if outcome != "collect":
            with monkeypatch.context() as patch:
                patch.setattr(cfg.host, "plugin", None)
                desk.resume(ADMIN, identifier, {})
                desk._executor.drain()
            held = desk.run(ADMIN, identifier, None)
            assert (held["state"], held["reason"]) == (
                "held",
                "collection_temporarily_unavailable",
            )
            assert held["accounting"]["pending_units"] == pending
            assert settlements == []
        if outcome == "hold_then_cancel":
            assert desk.cancel(ADMIN, identifier)["state"] == "cancelled"
            assert kernel._states[uid]["status"] == "cancelled"
            assert len(settlements) == 1
        else:
            desk.resume(ADMIN, identifier, {})
            desk._executor.drain()
            _assert_paid_unit(desk, kernel, identifier, uid)
            assert settlements == [UNIT_USD]
        assert transport.calls == []
        assert kernel.submissions == [uid]


@pytest.mark.parametrize("code", ["internal_error", "result_unavailable"])
@pytest.mark.parametrize(
    "unavailable_read", [None, "observe", "collect", "acquire", "rejected"]
)
def test_restart_reattaches_at_the_call_cap(team, monkeypatch, unavailable_read, code):
    settled = unavailable_read is None
    failed_reads = []
    settlements = _track_settlements(monkeypatch)

    def result_unavailable(**kwargs):
        failed_reads.append(kwargs["unit_id"])
        raise KernelError("result_unavailable", "Host result is not ready")

    kernel = FakeKernel(respond)
    cfg = _bounded_agents(team(kernel))
    work = {
        **request(keys="host"),
        "routes": ["agent"],
        "setups": ["grok-native.research"],
        "budget": {"max_usd": 40, "max_model_calls": 1, "deadline_minutes": 1},
    }
    with api(cfg, transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier = _launch(desk, work)
        write_artifact = pipeline.write_artifact
        collect = kernel.collect

        def stop_before_checkpoint(path, data):
            if path.parent.name == "checkpoints":
                control = desk._active[identifier]
                control.stopping.set()
                control.check()
            return write_artifact(path, data)

        def stop_during_collection(**kwargs):
            result = collect(**kwargs)
            desk._active[identifier].stopping.set()
            return result

        with monkeypatch.context() as patch:
            if settled:
                patch.setattr(pipeline, "write_artifact", stop_before_checkpoint)
            else:
                patch.setattr(kernel, "collect", stop_during_collection)
            desk._executor.drain()
        _, _, recorded, _ = desk.store.rows("jobs", identifier)[0]
        assert recorded["accounting"]["model_calls"] == 1
        assert bool(recorded["receipt"]["calls"]) == settled
        assert bool(recorded["accounting"]["pending_units"]) != settled

    changed_ref = "e" * 40
    assert kernel.units[0]["code_ref"] != changed_ref
    monkeypatch.setattr("sew.rod.team.code_ref", lambda: changed_ref)
    observe = kernel.observe
    observations = []

    if not settled:
        uid = kernel.units[0]["unit_id"]
        reservation = recorded["accounting"]["pending_units"]

        def unavailable(**kwargs):
            failed_reads.append(kwargs["unit_id"])
            if len(failed_reads) == 1:
                return {"status": "running", "attempt": 1, "unit_id": uid}
            raise KernelError("internal_error", "Host read unavailable")

        with monkeypatch.context() as patch:
            if unavailable_read == "observe":
                patch.setattr(kernel, "observe", unavailable)
            elif unavailable_read == "rejected":

                def reject_saved_read(**kwargs):
                    failed_reads.append(kwargs["unit_id"])
                    raise KernelError("invalid_request", "Saved unit read refused")

                patch.setattr(kernel, "observe", reject_saved_read)
            elif unavailable_read == "acquire":
                patch.setattr(cfg.host, "plugin", None)
            else:
                patch.setattr(kernel, "collect", result_unavailable)
            with api(cfg, transport=NoModelTransport()) as (_, desk):
                desk._executor.drain()
                _, _, held, _ = desk.store.rows("jobs", identifier)[0]
                if unavailable_read == "rejected":
                    assert (held["state"], held["reason"]) == (
                        "failed",
                        "kernel_unavailable",
                    )
                    assert held["receipt"]["cost_unknown"]
                    assert not held["accounting"]["pending_units"]
                    assert failed_reads == kernel.submissions == [uid]
                    (charged,) = desk.store.db.execute(
                        "SELECT charged_usd FROM budget_operations WHERE id=?",
                        (identifier,),
                    ).fetchone()
                    assert float(charged) == work["budget"]["max_usd"]
                    return
                assert (held["state"], held["reason"]) == (
                    "held",
                    "collection_temporarily_unavailable",
                )
                assert held["accounting"]["pending_units"] == reservation
                assert held["accounting"]["model_calls"] == 1
                assert (
                    failed_reads
                    == [uid]
                    * {"observe": 5, "collect": 4, "acquire": 0}[unavailable_read]
                )
                assert kernel.submissions == [uid]
                assert kernel._states[uid]["status"] == "succeeded"
                assert not held.get("cancel_units")

    def observe_with_transient_failure(**kwargs):
        observations.append(kwargs["unit_id"])
        if not settled:
            current = desk.run(ADMIN, identifier, None)
            assert current["accounting"]["pending_units"] == reservation
        if len(observations) == 1:
            raise KernelError(code, "Host read unavailable")
        return observe(**kwargs)

    monkeypatch.setattr(kernel, "observe", observe_with_transient_failure)
    with api(cfg, transport=NoModelTransport()) as (_, desk):
        if not settled:
            desk.resume(ADMIN, identifier, {})
        desk._executor.drain()
        _, _, recorded, _ = desk.store.rows("jobs", identifier)[0]
        assert recorded["state"] == "succeeded", recorded
        assert recorded["accounting"]["model_calls"] == 1
        assert not recorded["accounting"]["pending_units"]
        assert recorded["spend_usd"] == UNIT_USD
        (unit,) = kernel.units
        (row,) = recorded["receipt"]["calls"]
        assert row["unit"] == unit["unit_id"]
        assert kernel.submissions == [unit["unit_id"]]
        assert observations[:2] == [unit["unit_id"]] * 2
        assert settlements == [UNIT_USD]

        (charged,) = desk.store.db.execute(
            "SELECT charged_usd FROM budget_operations WHERE id=?", (identifier,)
        ).fetchone()
        assert float(charged) == UNIT_USD


def test_disabled_provider_cannot_resubmit_a_missing_saved_unit(team, monkeypatch):
    kernel = FakeKernel(respond)
    cfg = _bounded_agents(team(kernel))
    with api(cfg, transport=NoModelTransport()) as (call, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier, uid, pending = _hold_paid_unit(desk, kernel, monkeypatch)
        state = kernel._states.pop(uid)
        settlements = _track_settlements(monkeypatch)
        admin = client(call, cfg, "admin")
        provider = cfg.deployment.setups[_one_native_call()["setups"][0]].provider
        assert admin("PATCH", "/v1/admin/providers", {provider: False})[0] == 200
        desk.resume(ADMIN, identifier, {})
        desk._executor.drain()
        held = desk.run(ADMIN, identifier, None)
        assert (held["state"], held["reason"]) == ("held", "provider_disabled")
        assert held["accounting"]["pending_units"] == pending
        assert kernel.submissions == [uid]
        assert settlements == []

        # Existing results can be collected while fresh work is disabled.
        kernel._states[uid] = state
        desk.resume(ADMIN, identifier, {})
        desk._executor.drain()
        _assert_paid_unit(desk, kernel, identifier, uid)
        assert kernel.submissions == [uid]
        assert settlements == [UNIT_USD]


def test_cache_writes_are_included_in_both_receipts(team, monkeypatch):
    kernel = FakeKernel(respond)
    collect = kernel.collect

    def with_cache_usage(**kwargs):
        result = collect(**kwargs)
        result["usage"][0].update(
            tokens_in=100, tokens_cached=10, tokens_cache_write=20
        )
        return result

    monkeypatch.setattr(kernel, "collect", with_cache_usage)
    with api(_bounded_agents(team(kernel)), transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier = _launch(desk, _one_native_call())
        desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        (pool,) = record["pool_cost"]
        report = desk.report(ADMIN, identifier, None)["json"]["cost_receipt"]
        assert pool["tokens"] == {
            "input": 70,
            "output": 30,
            "cache_read": 10,
            "cache_write": 20,
        }
        assert (
            record["receipt"]["tokens"]
            == report["tokens"]
            == {
                "input": 90,
                "output": 30,
                "cached_input": 10,
                "cache_write": 20,
            }
        )
        assert record["spend_usd"] == report["pool_spend"]["usd"] == UNIT_USD


@pytest.mark.parametrize("host_price", [False, True])
def test_native_search_fees_reach_monthly_settlement(team, monkeypatch, host_price):
    def native_reply(unit, bundle):
        name, value = respond(unit, bundle)
        value["record"]["tool_counts"] = {"searches": 2}
        return name, value

    kernel = FakeKernel(native_reply)
    collect = kernel.collect
    cfg = _bounded_agents(team(kernel))
    provider = cfg.deployment.setups[_one_native_call()["setups"][0]].provider
    fee = 2 * cfg.deployment.prices.vendors[provider]["usd_per_request"]["web_search"]
    model_usd = []

    def price_result(**kwargs):
        result = collect(**kwargs)
        result["usage"][0].update(
            tokens_in=100, tokens_out=20, tokens_cached=0, tokens_cache_write=None
        )
        result["cost"]["list_price_equivalent_usd"] = None
        model_usd.append(
            model_cost(
                result["usage"][0]["model"],
                {"input": 100, "output": 20, "accounting_source": "measured"},
                cfg.deployment.prices,
            )["amount_usd"]
        )
        if host_price:
            result["cost"]["list_price_equivalent_usd"] = model_usd[-1] + fee
        return result

    monkeypatch.setattr(kernel, "collect", price_result)
    with api(cfg, transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier = _launch(desk, _one_native_call())
        desk._executor.drain()
        (model_amount,) = model_usd
        assert model_amount > 0
        assert fee > 0
        total = pytest.approx(model_amount + fee)
        record = desk.run(ADMIN, identifier, None)
        spent, reserved = desk.store.budget_totals(ADMIN)
        assert float(spent["host"]) == total
        assert not reserved
        assert record["spend_usd"] == total
        (pool,) = record["pool_cost"]
        assert pool["usd"] == total
        report = desk.report(ADMIN, identifier, None)["json"]["cost_receipt"]
        assert report["collection_list"]["usd"] == fee
        assert report["model_list"]["usd"] == pytest.approx(model_amount)
        assert report["total_list"]["usd"] == report["pool_spend"]["usd"] == total


@pytest.mark.parametrize("visible", [True, False])
def test_lost_admission_reply_followed_by_rejection(team, monkeypatch, visible):
    kernel = FakeKernel(respond)
    submit = kernel.submit
    attempts = []

    def lose_then_reject(**kwargs):
        uid = kwargs["unit"]["unit_id"]
        attempts.append(uid)
        if len(attempts) == 1:
            state = submit(**kwargs)
            if not visible:
                kernel._states.pop(uid)
            assert state["status"] == "succeeded"
            raise KernelError("internal_error", "Admission reply lost")
        raise KernelError("invalid_request", "Submission retry refused")

    monkeypatch.setattr(kernel, "submit", lose_then_reject)
    settlements = _track_settlements(monkeypatch)
    with api(_bounded_agents(team(kernel)), transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier = _launch(desk, _one_native_call())
        desk._executor.drain()
        (uid,) = kernel.submissions
        assert attempts == [uid, uid]
        if visible:
            _assert_paid_unit(desk, kernel, identifier, uid)
            assert settlements == [UNIT_USD]
        else:
            record = desk.run(ADMIN, identifier, None)
            assert (record["state"], record["reason"]) == (
                "failed",
                "kernel_unavailable",
            )
            assert record["receipt"]["cost_unknown"]
            assert settlements == [_one_native_call()["budget"]["max_usd"]]
        assert len(kernel.units) == 1


def test_unrelated_status_read_completes_during_cancellation(team, monkeypatch):
    kernel = FakeKernel(respond)
    with api(_bounded_agents(team(kernel)), transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier, uid, _ = _hold_paid_unit(desk, kernel, monkeypatch)
        other = _launch(desk, _one_native_call())
        cancel = kernel.cancel
        entered, release = Event(), Event()

        def stalled_cancel(**kwargs):
            entered.set()
            assert release.wait(5)
            return cancel(**kwargs)

        monkeypatch.setattr(kernel, "cancel", stalled_cancel)
        with ThreadPoolExecutor(max_workers=2) as workers:
            cancelled = workers.submit(desk.cancel, ADMIN, identifier)
            try:
                assert entered.wait(2)
                status = workers.submit(desk.run, ADMIN, other, None)
                assert status.result(timeout=2)["state"] == "queued"
                pending = desk.run(ADMIN, identifier, None)
                assert pending["state"] == "cancelled"
                assert pending["cancel_units"] == [uid]
            finally:
                release.set()
            assert not cancelled.result(timeout=2)["cancel_units"]


@pytest.mark.parametrize("fault", ["bundle", "legacy_collect"])
def test_paid_unit_recovers_from_scratch_failure(team, monkeypatch, fault):
    kernel = FakeKernel(respond)
    cfg = _bounded_agents(team(kernel))
    settlements = _track_settlements(monkeypatch)
    with api(cfg, transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier, uid, pending = _hold_paid_unit(desk, kernel, monkeypatch)

    def no_space(*_, **__):
        raise OSError(errno.ENOSPC, "Scratch full")

    def materialization_failed(**_):
        raise KernelError(
            "invalid_request", "Unable to materialize outputs under out_dir."
        )

    with api(cfg, transport=NoModelTransport()) as (_, desk):
        with monkeypatch.context() as patch:
            if fault == "bundle":
                patch.setattr(team_module, "write_bundle", no_space)
            else:
                patch.setattr(kernel, "collect", materialization_failed)
            desk.resume(ADMIN, identifier, {})
            desk._executor.drain()
        if fault == "legacy_collect":
            held = desk.run(ADMIN, identifier, None)
            assert (held["state"], held["reason"]) == (
                "held",
                "collection_temporarily_unavailable",
            )
            assert held["accounting"]["pending_units"] == pending
            assert not held.get("cancel_units")
            assert settlements == []
            desk.resume(ADMIN, identifier, {})
            desk._executor.drain()
        _assert_paid_unit(desk, kernel, identifier, uid)
        assert kernel.submissions == [uid]
        assert settlements == [UNIT_USD]


@pytest.mark.parametrize(
    "fault",
    ["bundle", "collect", "legacy_collect", "read", "cleanup", "collect_cleanup"],
)
def test_first_wait_scratch_failure_preserves_admitted_unit(team, monkeypatch, fault):
    kernel = FakeKernel(respond)
    cfg = _bounded_agents(team(kernel))
    settlements = _track_settlements(monkeypatch)

    def no_space(*_, **__):
        if fault == "collect_cleanup":
            raise OSError(errno.EIO, "Scratch I/O failure")
        raise OSError(errno.ENOSPC, "Scratch full")

    def materialization_failed(**_):
        raise KernelError(
            "invalid_request", "Unable to materialize outputs under out_dir."
        )

    class ScratchCleanupFailure(team_module.TemporaryDirectory):
        def __exit__(self, *exc):
            super().__exit__(*exc)
            no_space()

    with api(cfg, transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier = _launch(desk, _one_native_call())
        with monkeypatch.context() as patch:
            if fault == "bundle":
                patch.setattr(team_module, "write_bundle", no_space)
            elif fault == "read":
                patch.setattr(team_module, "read_file", no_space)
            elif fault in {"collect", "legacy_collect", "collect_cleanup"}:
                patch.setattr(
                    kernel,
                    "collect",
                    materialization_failed if fault == "legacy_collect" else no_space,
                )
            if fault in {"cleanup", "collect_cleanup"}:
                patch.setattr(team_module, "TemporaryDirectory", ScratchCleanupFailure)
            desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        if fault == "bundle":
            assert (record["state"], record["reason"]) == ("failed", "run_failed")
            assert not kernel.submissions
            assert not record["accounting"]["pending_units"]
            assert settlements == [_one_native_call()["budget"]["max_usd"]]
            return

        (uid,) = kernel.submissions
        assert kernel._states[uid]["status"] == "succeeded"
        assert (record["state"], record["reason"]) == (
            "held",
            "collection_temporarily_unavailable",
        )
        assert list(record["accounting"]["pending_units"]) == [uid]
        assert not record.get("cancel_units")
        assert settlements == []

        desk.resume(ADMIN, identifier, {})
        desk._executor.drain()
        _assert_paid_unit(desk, kernel, identifier, uid)
        assert kernel.submissions == [uid]
        assert settlements == [UNIT_USD]


@pytest.mark.parametrize("read_code", ["internal_error", "result_unavailable"])
def test_first_wait_uncertain_submission_settles_unknown_spend(
    team, monkeypatch, read_code
):
    kernel = FakeKernel(respond)
    cfg = _bounded_agents(team(kernel))
    settlements = _track_settlements(monkeypatch)
    submit = kernel.submit
    reads = []

    def lost_reply(**kwargs):
        submit(**kwargs)
        raise KernelError("internal_error", "Submission reply lost")

    def unavailable(app, unit_id):
        reads.append(unit_id)
        raise KernelError(read_code, "Unit state unavailable")

    with api(cfg, transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        with monkeypatch.context() as patch:
            patch.setattr(kernel, "submit", lost_reply)
            patch.setattr(kernel, "observe", unavailable)
            identifier = _launch(desk, _one_native_call())
            desk._executor.drain()

        (uid,) = kernel._states
        assert kernel.submissions == [uid] * 4
        assert reads == [uid] * 4
        record = desk.run(ADMIN, identifier, None)
        assert (record["state"], record["reason"]) == ("failed", "kernel_unavailable")
        assert record["receipt"]["cost_unknown"]
        assert settlements == [_one_native_call()["budget"]["max_usd"]]


@pytest.mark.parametrize(
    "read_code", ["internal_error", "result_unavailable", "unknown_unit"]
)
def test_resubmission_outage_preserves_pending_unit(team, monkeypatch, read_code):
    kernel = FakeKernel(respond)
    cfg = _bounded_agents(team(kernel))
    settlements = _track_settlements(monkeypatch)
    resubmissions = []
    reads = []

    def lost_reply(**kwargs):
        resubmissions.append(kwargs["unit"]["unit_id"])
        raise KernelError("internal_error", "Submission reply lost")

    def unavailable(**kwargs):
        reads.append(kwargs["unit_id"])
        code = read_code if resubmissions else "unknown_unit"
        raise KernelError(code, "Unit state unavailable")

    with api(cfg, transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier, uid, pending = _hold_paid_unit(desk, kernel, monkeypatch)
        with monkeypatch.context() as patch:
            patch.setattr(kernel, "observe", unavailable)
            patch.setattr(kernel, "submit", lost_reply)
            desk.resume(ADMIN, identifier, {})
            desk._executor.drain()
        assert resubmissions == [uid] * 4
        record = desk.run(ADMIN, identifier, None)
        if read_code == "unknown_unit":
            assert reads == [uid] * 2
            assert (record["state"], record["reason"]) == (
                "failed",
                "kernel_unavailable",
            )
            assert record["receipt"]["cost_unknown"]
            assert settlements == [_one_native_call()["budget"]["max_usd"]]
            return

        assert reads == [uid] * 5
        assert (record["state"], record["reason"]) == (
            "held",
            "collection_temporarily_unavailable",
        )
        assert record["accounting"]["pending_units"] == pending
        assert not record.get("cancel_units")
        assert settlements == []

        desk.resume(ADMIN, identifier, {})
        desk._executor.drain()
        _assert_paid_unit(desk, kernel, identifier, uid)
        assert kernel.submissions == [uid]
        assert settlements == [UNIT_USD]


@pytest.mark.parametrize("operation", ["observe", "collect"])
@pytest.mark.parametrize("code", ["internal_error", "result_unavailable"])
def test_owner_resume_after_first_wait_read_outage(team, monkeypatch, operation, code):
    kernel = FakeKernel(respond, holds=int(operation == "observe"))
    cfg = _bounded_agents(team(kernel))
    reads = []

    def unavailable(**kwargs):
        reads.append(kwargs["unit_id"])
        raise KernelError(code, "Host read unavailable")

    with api(cfg, transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier = _launch(
            desk,
            {
                **request(keys="host"),
                "routes": ["agent"],
                "setups": ["grok-native.research"],
                "budget": {"max_usd": 40, "max_model_calls": 1},
            },
        )
        with monkeypatch.context() as patch:
            patch.setattr(kernel, operation, unavailable)
            desk._executor.drain()
        (uid,) = kernel.submissions
        assert reads == [uid] * 4
        held = desk.store.rows("jobs", identifier)[0][2]
        assert (held["state"], held["reason"]) == (
            "held",
            "collection_temporarily_unavailable",
        )
        assert set(held["accounting"]["pending_units"]) == {uid}
        assert not held.get("cancel_units")

        desk.resume(ADMIN, identifier, {})
        desk._executor.drain()
        record = desk.store.rows("jobs", identifier)[0][2]
        assert record["state"] == "succeeded", record
        assert not record["accounting"]["pending_units"]
        assert kernel.submissions == [uid]
        (row,) = record["receipt"]["calls"]
        assert (row["unit"], row["model_list_usd"]) == (uid, UNIT_USD)
        (charged,) = desk.store.db.execute(
            "SELECT charged_usd FROM budget_operations WHERE id=?", (identifier,)
        ).fetchone()
        assert float(charged) == UNIT_USD


def test_deadline_during_saved_unit_bundle_preparation(team, monkeypatch):
    kernel = FakeKernel(respond, holds=1)
    cfg = _bounded_agents(team(kernel))
    with api(cfg, transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier = _launch(
            desk,
            {
                **request(keys="host"),
                "routes": ["agent"],
                "setups": ["grok-native.research"],
                "budget": {"max_usd": 40, "deadline_minutes": 1},
            },
        )

        def unavailable(**kwargs):
            raise KernelError("result_unavailable", "Host state unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(kernel, "observe", unavailable)
            desk._executor.drain()
        assert desk.run(ADMIN, identifier, None)["state"] == "held"

        write_bundle = team_module.write_bundle
        now = time.monotonic()
        monkeypatch.setattr(pipeline, "time", SimpleNamespace(monotonic=lambda: now))

        def expire_during_bundle(*args):
            nonlocal now
            write_bundle(*args)
            now += 61

        def missing(**kwargs):
            raise KernelError("unknown_unit", "Saved unit is temporarily absent")

        monkeypatch.setattr(kernel, "observe", missing)
        monkeypatch.setattr(team_module, "write_bundle", expire_during_bundle)
        desk.resume(ADMIN, identifier, {})
        desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        assert (record["state"], record["reason"]) == ("failed", "deadline_exceeded")
        (uid,) = kernel.submissions
        assert kernel._states[uid]["status"] == "cancelled"
        assert not kernel._outputs


@pytest.mark.parametrize("restart", [False, True])
def test_deadline_cancels_a_held_unit(team, monkeypatch, restart):
    kernel = FakeKernel(respond, holds=1)
    now = time.monotonic()
    tick = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(pipeline, "time", tick)
    original_state = pipeline.RunControl._unit_state

    def advance_when_held(control, state, stage):
        nonlocal now
        original_state(control, state, stage)
        if state["status"] == "held":
            assert control.record()["state"] == "held"
            if restart:
                control.stopping.set()
            else:
                now += 61

    monkeypatch.setattr(pipeline.RunControl, "_unit_state", advance_when_held)
    cfg = _bounded_agents(team(kernel))
    desk = _desk(cfg, transport=NoModelTransport())
    try:
        identifier = _launch(
            desk,
            {
                **request(keys="host"),
                "routes": ["agent"],
                "setups": ["grok-native.research"],
                "budget": {"max_usd": 40, "deadline_minutes": 1},
            },
        )
        desk._executor.drain()
        if restart:
            _, owner, recorded, document = desk.store.rows("jobs", identifier)[0]
            assert recorded["state"] == "held"
            recorded["created_at"] = (
                datetime.now(UTC) - timedelta(minutes=2)
            ).isoformat()
            with desk.store.transaction():
                desk.store.put_job(owner, recorded, document)
            desk.close()
            desk = _desk(cfg, transport=NoModelTransport())
            desk._recovery_cancellations.drain()
        recorded = desk.run(ADMIN, identifier, None)
        assert (recorded["state"], recorded["reason"]) == (
            "failed",
            "deadline_exceeded",
        )
        assert recorded["receipt"]["cost_unknown"]
        (unit,) = kernel.units
        assert unit["budget"]["deadline_seconds"] <= 60
        assert (
            kernel.observe(app="searchlight", unit_id=unit["unit_id"])["status"]
            == "cancelled"
        )
        assert not kernel._outputs
    finally:
        desk.close()


def test_deadline_cancels_unit_after_lost_admission_reply(team, monkeypatch):
    kernel = FakeKernel(respond, holds=1)
    submit = kernel.submit
    now = time.monotonic()
    monkeypatch.setattr(pipeline, "time", SimpleNamespace(monotonic=lambda: now))

    def lose_reply(**kwargs):
        nonlocal now
        assert submit(**kwargs)["status"] == "held"
        now += 61
        raise KernelError("internal_error", "Host admission reply lost")

    monkeypatch.setattr(kernel, "submit", lose_reply)
    cfg = _bounded_agents(team(kernel))
    with api(cfg, transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier = _launch(
            desk,
            {
                **request(keys="host"),
                "routes": ["agent"],
                "setups": ["grok-native.research"],
                "budget": {"max_usd": 40, "deadline_minutes": 1},
            },
        )
        desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        assert (record["state"], record["reason"]) == ("failed", "deadline_exceeded")
        (uid,) = kernel.submissions
        assert kernel._states[uid]["status"] == "cancelled"
        assert not kernel._outputs


@pytest.mark.parametrize(
    "stage,hold,attempts,nested_timeout",
    [
        ("rod-writer", "model_temporarily_unavailable", 3, False),
        ("native-cell", "collection_temporarily_unavailable", 1, False),
        ("native-cell", "collection_temporarily_unavailable", 1, True),
    ],
)
def test_owner_resume_retries_failed_units(
    team, monkeypatch, stage, hold, attempts, nested_timeout
):
    outage = True

    def respond_with_timeout(unit, bundle):
        name, reply = respond(unit, bundle)
        if outage:
            reply["record"].update(status="timeout", usage={})
        return name, reply

    kernel = FakeKernel(respond_with_timeout) if nested_timeout else OutageKernel(stage)
    cfg = _bounded_agents(team(kernel))
    if stage == "native-cell":
        work = {
            **request(keys="host"),
            "routes": ["agent"],
            "setups": ["grok-native.research"],
            "budget": {"max_usd": 40, "max_model_calls": 2},
        }
    else:
        work = {**_writer_run(monkeypatch), "budget": {"max_usd": 40}}
    with api(cfg, transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier = _launch(desk, work)
        desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        assert (record["state"], record["reason"]) == ("held", hold), record
        failed = {unit["unit_id"] for unit in kernel.units if unit["stage"] == stage}
        assert len(failed) == attempts
        if nested_timeout:
            (cost,) = record["pool_cost"]
            assert cost["usd"] is None and cost["tokens"] == {}
            assert record["receipt"]["cost_unknown"]
            _, _, stored, _ = desk.store.rows("jobs", identifier)[0]
            assert stored["accounting"]["allowance_usd"] > 0

    outage = False
    if isinstance(kernel, OutageKernel):
        kernel.outage = False
    with api(cfg, transport=NoModelTransport()) as (call, desk):
        admin = client(call, cfg, "admin")
        status, _, body = admin("POST", f"/v1/runs/{identifier}/resume", {})
        assert status == 202, body
        desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        assert record["state"] == "succeeded", record["reason"]
        succeeded = {unit["unit_id"] for unit in kernel.units if unit["stage"] == stage}
        assert succeeded - failed
        metered = [row["unit"] for row in record["receipt"]["calls"] if "unit" in row]
        assert len(set(metered)) == len(metered)
        assert failed <= set(metered)
        if nested_timeout:
            (charged,) = desk.store.db.execute(
                "SELECT charged_usd FROM budget_operations WHERE id=?", (identifier,)
            ).fetchone()
            assert float(charged) == work["budget"]["max_usd"]


def test_provider_disabled_after_queue_prevents_team_submission(team, monkeypatch):
    kernel = FakeKernel(respond)
    cfg = team(kernel)
    with api(cfg, transport=NoModelTransport()) as (call, desk):
        desk.accounts.add("admin", "admin", CAPS)
        admin = client(call, cfg, "admin")
        identifier = _launch(desk, _writer_run(monkeypatch))
        assert desk.run(ADMIN, identifier, None)["state"] == "queued"
        assert admin("PATCH", "/v1/admin/providers", {"anthropic": False})[0] == 200
        desk._executor.drain()
        held = desk.run(ADMIN, identifier, None)
        assert (held["state"], held["reason"]) == ("held", "provider_disabled")
        assert kernel.submissions == []
        provider = cfg.deployment.writer.provider
        assert admin("PATCH", "/v1/admin/providers", {provider: True})[0] == 200
        desk.resume(ADMIN, identifier, {})
        desk._executor.drain()
        assert desk.run(ADMIN, identifier, None)["state"] == "succeeded"


def test_admin_writer_default_reaches_next_unit_and_refusal_fails_first(
    team, monkeypatch
):
    work = _writer_run(monkeypatch)
    patched = "claude-opus-5-5"
    refused = "claude-haiku-5-5"
    state = {}

    def patch_after_first_writer(unit, bundle):
        if unit["role"] == "writer" and "admin" not in state:
            status, _, body = state["send"](
                "PATCH",
                "/v1/admin/models",
                {"writer": {"anthropic-writer-class": patched}},
            )
            state["admin"] = (status, body)
        return respond(unit, bundle)

    kernel = FakeKernel(patch_after_first_writer, refuse={refused})
    cfg = team(kernel)
    with api(cfg) as (call, desk):
        desk.accounts.add("admin", "admin", CAPS)
        state["send"] = admin = client(call, cfg, "admin")
        identifier = _launch(desk, work)
        desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        assert record["state"] == "succeeded", record
        assert state["admin"] == (200, {"writer": {"anthropic-writer-class": patched}})
        first, second = kernel.by_role("writer")
        assert first["model"] == cfg.deployment.writer.model
        assert second["model"] == patched
        assert first["stage"] == second["stage"] == "rod-writer"

        assert (
            admin(
                "PATCH",
                "/v1/admin/models",
                {"writer": {"anthropic-writer-class": refused}},
            )[0]
            == 200
        )
        sent = len(kernel.units)
        identifier = _launch(desk, work)
        desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        assert (record["state"], record["reason"]) == ("failed", "unit_refused")
        assert record["detail"] == (
            "The host refused the writer unit for worker class anthropic-writer-class "
            f"and model {refused}: {REFUSAL}"
        )
        # The refusal came before any provider call.
        assert len(kernel.units) == sent
        assert [unit["model"] for unit in kernel.refused] == [refused]
        assert record["spend_usd"] == 0
        assert record["pool_cost"] == []


def test_missing_materialized_file_is_a_model_call_failure(team, monkeypatch):
    work = _writer_run(monkeypatch)

    class MissingFileKernel(FakeKernel):
        def collect(self, *, app, unit_id, out_dir):
            result = super().collect(app=app, unit_id=unit_id, out_dir=out_dir)
            for name in result["outputs"]:
                (Path(out_dir) / name).unlink()
            return result

    with api(team(MissingFileKernel(respond))) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier = _launch(desk, work)
        desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        assert (record["state"], record["reason"]) == ("failed", "model_call_failed")
        assert not record["accounting"]["pending_units"]


def test_refusal_survives_scratch_cleanup_failure(team, monkeypatch):
    work = _writer_run(monkeypatch)
    kernel = FakeKernel(respond)

    def refuse(**_):
        raise KernelError("invalid_request", REFUSAL)

    class CleanupFailure(team_module.TemporaryDirectory):
        def __exit__(self, *exc):
            super().__exit__(*exc)
            raise OSError(errno.EIO, "Scratch cleanup failed")

    monkeypatch.setattr(kernel, "submit", refuse)
    monkeypatch.setattr(team_module, "TemporaryDirectory", CleanupFailure)
    with api(team(kernel)) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier = _launch(desk, work)
        desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        assert (record["state"], record["reason"]) == ("failed", "unit_refused")
        assert REFUSAL in record["detail"]
        assert record["spend_usd"] == 0


class LostResultKernel(FakeKernel):
    """The host admits the unit, then rejects the Result read."""

    def collect(self, *, app, unit_id, out_dir):
        raise KernelError("invalid_request", "Result read refused.")


def test_rejection_after_admission_is_not_a_refusal_before_any_call(team, monkeypatch):
    work = _writer_run(monkeypatch)
    kernel = LostResultKernel(respond)
    with api(team(kernel)) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier = _launch(desk, work)
        desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        # The unit may have made calls, so its cost is unknown, not zero.
        assert (record["state"], record["reason"]) == ("failed", "kernel_unavailable")
        assert "detail" not in record
        assert len(kernel.units) == 1
        assert record["receipt"]["cost_unknown"]


@pytest.mark.parametrize("retention", ["no_capture", "zdr"])
def test_private_team_request_uses_local_models_or_is_refused(team, retention):
    kernel = FakeKernel(respond)
    cfg, setups = _two_setups(team(kernel))
    transport = LocalModels()
    desk = _desk(cfg, transport=transport)
    try:
        # Host model defaults for every class, which private runs must ignore.
        desk.admin.settings(
            "models",
            {
                role: {entry["class"]: "claude-opus-5" for entry in entries}
                for role, entries in CLASSES.items()
            },
        )
        work = {
            **request(retention, keys="host"),
            "diligence": "verified",
            "setups": setups,
            "budget": {"max_usd": 40},
        }
        result = desk.evaluate(ADMIN, {"request": work})
        assert result["kernel"] == "local"
        agent = {**work, "routes": ["agent"], "setups": ["grok-native.research"]}
        setup = desk.evaluate(ADMIN, {"request": agent})["setups"][
            "grok-native.research"
        ]
        assert (setup["available"], setup["reason"]) == (
            False,
            "This route stores content. No capture and ZDR require Local API-key access.",
        )
        if retention == "zdr":
            # Host keys need an admin ZDR attestation, so the request is refused.
            assert not result["available"]
            assert result["reason"].endswith(
                "The paying host account has no active admin ZDR attestation."
            )
            return
        assert result["available"], result["reasons"]
        local = cfg.deployment
        planned = desk.make_plan(ADMIN, {"request": work})
        steps = {
            step["id"]: (step["provider"], step["model"])
            for step in planned["plan"]["steps"]
            if "model" in step
        }
        assert steps["extract"] == (local.writer.provider, local.writer.model)
        assert steps["citation_support"] == (
            local.query_writer.provider,
            local.query_writer.model,
        )
        identifier = desk.launch(
            ADMIN, {"confirm_token": planned["confirm_token"], **ACKS}
        )["id"]
        desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        assert record["state"] == "succeeded", record
        # Every model call used a Local route and Local default; no unit ran.
        assert set(transport.models) == {local.writer.model, local.query_writer.model}
        assert kernel.units == []
        assert record["pool_cost"] == []
    finally:
        desk.close()


def test_team_mode_needs_standard_retention_and_host_keys(team):
    kernel = FakeKernel(respond)
    desk = _desk(team(kernel))
    try:
        byok = {**request(keys="byok"), "diligence": "cited"}
        assert desk.evaluate(ADMIN, {"request": byok})["kernel"] == "local"
        host = {**byok, "keys": "host"}
        assert desk.evaluate(ADMIN, {"request": host})["kernel"] == "host"
    finally:
        desk.close()


def test_team_launch_without_a_host_kernel_is_refused_before_queueing(team):
    # The host provides no unit kernel, so HostKernel cannot be built.
    cfg, setups = _two_setups(team(None))
    transport = NoModelTransport()
    desk = _desk(cfg, transport=transport)
    try:
        work = {
            **request(keys="host"),
            "diligence": "verified",
            "setups": setups,
            "budget": {"max_usd": 40},
        }
        planned = desk.make_plan(ADMIN, {"request": work})
        with pytest.raises(RodError, match="kernel_unavailable"):
            desk.launch(ADMIN, {"confirm_token": planned["confirm_token"]})
        assert desk.store.rows("jobs") == []
        assert transport.calls == []
    finally:
        desk.close()


def test_team_topic_expansion_runs_on_the_query_writer_class(team):
    def capped_reply(unit, bundle):
        (payload,) = json.loads(bundle["calls.json"])
        assert payload[ROD_MAX_OUTPUT_TOKENS] == 2048
        return respond(unit, bundle)

    kernel = FakeKernel(capped_reply)
    cfg = team(kernel)
    desk = _desk(cfg)
    try:
        record = desk.create_topic(
            ADMIN, {"topic": TOPIC, "retention": "standard", "keys": "host"}
        )
        desk._expansions.drain()
        final = desk.topic(ADMIN, record["id"], None)
        assert final["reason"] is None, final
        (unit,) = kernel.units
        assert (unit["role"], unit["stage"]) == ("query_writer", "rod-query-writer")
        assert unit["worker_classes"] == ["openai-writer-class"]
        assert unit["model"] == cfg.deployment.expansion.model
    finally:
        desk.close()


def test_expansion_settings_error_settles_admitted_reservation(team, monkeypatch):
    kernel = FakeKernel(respond)
    desk = _desk(team(kernel))
    try:
        record = desk.create_topic(ADMIN, {"topic": TOPIC})

        def unreadable():
            raise RodError("Settings unavailable")

        monkeypatch.setattr(desk.admin, "deployment", unreadable)
        desk._expansions.drain()
        topic = desk.topic(ADMIN, record["id"], None)
        assert (topic["state"], topic["reason"]) == ("expanding", "expansion_failed")
        assert not kernel.submissions
        settled, charged = desk.store.db.execute(
            "SELECT settled_month, charged_usd FROM budget_operations WHERE id=?",
            (record["id"],),
        ).fetchone()
        assert settled is not None and float(charged) == 0
    finally:
        desk.close()


def test_topic_replay_hides_active_unit_tracking(team):
    kernel = FakeKernel(respond)
    with api(team(kernel)) as (call, desk):
        desk.accounts.add("admin", "admin", CAPS)
        admin = client(call, desk.config, "admin")
        body = {"topic": TOPIC, "idempotency_key": uuid4().hex}
        status, _, admitted = admin("POST", "/v1/topics", body)
        assert status == 202

        def during_submission():
            identifier = admitted["id"]
            stored = desk.store.rows("topics", identifier)[0][2]
            assert stored["cancel_units"]
            status, _, replay = admin("POST", "/v1/topics", body)
            assert status == 202 and replay["id"] == identifier
            status, _, polled = admin("GET", f"/v1/topics/{identifier}")
            assert status == 200
            assert "cancel_units" not in replay and "cancel_units" not in polled
            assert all(polled[key] == value for key, value in replay.items())

        kernel.watch = during_submission
        desk._expansions.drain()
        assert desk.topic(ADMIN, admitted["id"], None)["state"] == "awaiting_review"


def test_late_topic_expansion_keeps_usage_without_publishing(team, monkeypatch):
    kernel = FakeKernel(respond)
    collect = kernel.collect
    now = 0

    def late_collect(**kwargs):
        nonlocal now
        result = collect(**kwargs)
        now += kernel.units[0]["budget"]["deadline_seconds"]
        return result

    monkeypatch.setattr(kernel, "collect", late_collect)
    monkeypatch.setattr(team_module, "time", SimpleNamespace(monotonic=lambda: now))
    desk = _desk(team(kernel))
    try:
        record = desk.create_topic(ADMIN, {"topic": TOPIC})
        desk._expansions.drain()
        topic = desk.topic(ADMIN, record["id"], None)
        assert (topic["state"], topic["reason"]) == ("expanding", "expansion_failed")
        assert topic["receipt"]["tokens"] == {
            "input": 80,
            "output": 30,
            "cached_input": 40,
            "cache_write": 20,
        }
        settled, charged = desk.store.db.execute(
            "SELECT settled_month, charged_usd FROM budget_operations WHERE id=?",
            (record["id"],),
        ).fetchone()
        assert settled is not None
        assert (
            0
            < float(charged)
            == topic["receipt"]["cost_usd"]
            < topic["receipt"]["max_usd"]
        )
    finally:
        desk.close()


def test_native_team_bundle_blocks_term_from_shared_brief(team):
    kernel = FakeKernel(respond)
    desk = _desk(_bounded_agents(team(kernel)), transport=NoModelTransport())
    try:
        native = next(
            setup
            for setup in desk.deployment.setups.values()
            if setup.profile.harness == "grok"
        )
        work = {
            **request(keys="host"),
            "routes": ["agent"],
            "setups": [native.profile.arm_id],
            "never_send": ["independent reporting"],
            "budget": {"max_usd": 40},
        }
        identifier = _launch(desk, work)
        desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        assert (record["state"], record["reason"]) == ("failed", "never_send_blocked")
        assert not kernel.submissions
        assert record["spend_usd"] == 0
        assert not desk.store.rows("jobs", identifier)[0][2].get("accounting")
    finally:
        desk.close()


@pytest.mark.parametrize("stored_kernel", [True, False])
def test_team_topic_retries_failed_cancellation_on_restart(
    team, monkeypatch, stored_kernel
):
    kernel = FakeKernel(respond, holds=1)
    cfg = team(kernel)
    desk = _desk(cfg)
    submit = kernel.submit

    def stop_after_admission(**kwargs):
        ((_, _, record, _),) = desk.store.rows("topics")
        assert record["kernel"] == "host"
        assert record["cancel_units"] == [kwargs["unit"]["unit_id"]]
        state = submit(**kwargs)
        desk._closing.set()
        return state

    def fail_cancel(**kwargs):
        raise KernelError("internal_error", "Host cancellation unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(kernel, "submit", stop_after_admission)
        patch.setattr(kernel, "cancel", fail_cancel)
        try:
            record = desk.create_topic(
                ADMIN, {"topic": TOPIC, "retention": "standard", "keys": "host"}
            )
            assert "kernel" not in record
            desk._expansions.drain()
            (uid,) = kernel.submissions
            ((_, _, stored, _),) = desk.store.rows("topics", record["id"])
            assert stored["cancel_units"] == [uid]
            assert stored["reason"]
        finally:
            desk.close()

    with monkeypatch.context() as patch:
        patch.setattr(kernel, "cancel", lambda **_: kernel._states[uid])
        desk = _desk(cfg)
        try:
            desk._recovery_cancellations.drain()
            ((_, owner, stored, document),) = desk.store.rows("topics", record["id"])
            assert kernel._states[uid]["status"] == "held"
            assert stored["cancel_units"] == [uid]
            if not stored_kernel:
                del stored["kernel"]
                with desk.store.transaction():
                    desk.store.put_topic(owner, stored, document)
        finally:
            desk.close()

    if stored_kernel:
        cfg = replace(cfg, deployment=replace(cfg.deployment, kernel="local"))
    desk = _desk(cfg)
    try:
        desk._recovery_cancellations.drain()
        assert kernel._states[uid]["status"] == "cancelled"
        assert not kernel._outputs
        ((_, _, stored, _),) = desk.store.rows("topics", record["id"])
        assert not stored["cancel_units"]
    finally:
        desk.close()


@pytest.mark.parametrize("before_queue", [True, False])
def test_team_topic_expansion_requires_kernel(team, monkeypatch, before_queue):
    transport = LocalModels()
    monkeypatch.setattr(
        "sew.rod.cli._direct_expansion",
        lambda *_: pytest.fail("Team expansion called the direct adapter"),
    )
    desk = _desk(
        team(None if before_queue else FakeKernel(respond)), transport=transport
    )
    body = {"topic": TOPIC, "retention": "standard", "keys": "host"}
    try:
        if before_queue:
            with pytest.raises(RodError, match="kernel_unavailable"):
                desk.create_topic(ADMIN, body)
            assert desk.store.rows("topics") == []
        else:
            record = desk.create_topic(ADMIN, body)
            desk.config = replace(
                desk.config, host=FakeHost(desk.config.host.env, None)
            )
            desk._expansions.drain()
            assert (
                desk.topic(ADMIN, record["id"], None)["reason"] == "kernel_unavailable"
            )
        assert transport.calls == transport.models == []
    finally:
        desk.close()


def test_team_model_route_uses_requested_output_limit(monkeypatch):
    requests = []

    class Opener:
        def open(self, request, **_):
            requests.append(json.loads(request.data))
            return BytesIO(
                b'{"choices":[{"message":{"content":"{}"}}],'
                b'"usage":{"prompt_tokens":5,"completion_tokens":2}}'
            )

    monkeypatch.setattr("sew.kernel.model.build_opener", lambda *_: Opener())
    monkeypatch.setenv("WORK_UNIT_MODEL_BASE_URL", "https://model.example")
    monkeypatch.setenv("WORK_UNIT_MODEL_TOKEN", "fixture-token")
    monkeypatch.setenv("WORK_UNIT_MODEL_MAX_OUTPUT_TOKENS", "6000")
    unit = {"model": "fixture-model", "stage": "rod-judge"}
    model = environment_model(unit, None)
    for limit in (3000, 5000, 10000):
        model({"instructions": "Return JSON", ROD_MAX_OUTPUT_TOKENS: limit}, 20000, 5)
    assert [row["max_completion_tokens"] for row in requests] == [3000, 5000, 6000]
    assert all(
        json.loads(row["messages"][1]["content"]) == {"instructions": "Return JSON"}
        for row in requests
    )


def test_capped_model_failure_keeps_provider_usage(team, tmp_path, monkeypatch):
    class Opener:
        def open(self, request, **_):
            return BytesIO(
                b'{"choices":[{"finish_reason":"length"}],'
                b'"usage":{"prompt_tokens":120,"completion_tokens":30}}'
            )

    cfg = team(None)
    monkeypatch.setattr("sew.kernel.model.build_opener", lambda *_: Opener())
    monkeypatch.setenv("WORK_UNIT_MODEL_BASE_URL", "https://model.example")
    monkeypatch.setenv("WORK_UNIT_MODEL_TOKEN", "fixture-token")
    unit = {
        "model": cfg.deployment.writer.model,
        "stage": "rod-writer",
        "allow_model_change": False,
        "budget": {"max_calls": 1, "max_tokens": 4096, "deadline_seconds": 30},
    }
    out = tmp_path / "out"
    out.mkdir()
    assert (
        execute_calls(
            unit,
            1,
            [{ROD_MAX_OUTPUT_TOKENS: 30}],
            out,
            {},
            [],
            environment_model(unit, None),
            started=time.monotonic(),
        )
        == 1
    )
    result = json.loads((out / "result.json").read_text())
    assert result["reason"] == "max_output_tokens_exhausted"
    (usage,) = result["usage"]
    assert (usage["tokens_in"], usage["tokens_out"]) == (120, 30)
    price = list_price(result, cfg.deployment.prices)
    assert price > 0


def test_deadline_settles_committed_model_usage(team, tmp_path, monkeypatch):
    desk_now = time.monotonic()
    monkeypatch.setattr(pipeline, "time", SimpleNamespace(monotonic=lambda: desk_now))

    def run(unit, bundle, out):
        def clock():
            # Cross the unit deadline only after the runner has persisted usage.
            progress = out / PROGRESS
            if progress.exists():
                assert json.loads(progress.read_bytes())["usage"][0]["tokens_out"] == 30
                return unit["budget"]["deadline_seconds"] + 1
            return 0

        execute_calls(
            unit,
            1,
            json.loads(bundle["calls.json"]),
            out,
            {},
            [],
            lambda *_: Reply({}, 120, 30),
            started=0,
            clock=clock,
        )

    kernel = RunnerKernel(tmp_path, run)
    cfg = team(kernel)
    with api(cfg, transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        work = _writer_run(monkeypatch)
        work["budget"]["deadline_minutes"] = 1
        identifier = _launch(desk, work)
        collect = kernel.collect

        def collect_at_deadline(**kwargs):
            nonlocal desk_now
            desk_now = desk._active[identifier].deadline
            return collect(**kwargs)

        monkeypatch.setattr(kernel, "collect", collect_at_deadline)
        desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        assert (record["state"], record["reason"]) == ("failed", "deadline_exceeded")
        (unit,) = kernel.units
        result = kernel.results[unit["unit_id"]]
        assert result["reason"] == "deadline_exceeded"
        assert result["outputs"] == []
        expected = model_cost(
            unit["model"],
            {"input": 120, "output": 30, "accounting_source": "measured"},
            cfg.deployment.prices,
        )["amount_usd"]
        assert expected > 0
        (row,) = record["pool_cost"]
        assert row["usd"] == record["spend_usd"] == expected
        (charged,) = desk.store.db.execute(
            "SELECT charged_usd FROM budget_operations WHERE id=?", (identifier,)
        ).fetchone()
        assert float(charged) == expected


@pytest.mark.parametrize("mode", ["run", "expansion", "restart"])
def test_truncated_unit_settles_reported_usage(team, monkeypatch, mode):
    expansion = mode == "expansion"
    stage = "rod-query-writer" if expansion else "rod-writer"

    class TruncatingKernel(FakeKernel):
        truncated = None

        def submit(self, **kwargs):
            state = super().submit(**kwargs)
            if self.truncated is None and kwargs["unit"]["stage"] == stage:
                self.truncated = state["unit_id"]
                state.update(status="failed", reason="max_output_tokens_exhausted")
            return state

        def collect(self, **kwargs):
            result = super().collect(**kwargs)
            if kwargs["unit_id"] == self.truncated:
                result.pop("cost")
                result.update(
                    status="failed",
                    reason="max_output_tokens_exhausted",
                    outputs=[],
                    checkpoint={
                        row["call_digest"]: {
                            "value": None,
                            "raw": [],
                            "error": "max_output_tokens_exhausted",
                        }
                        for row in result["usage"]
                    },
                )
                self.amount = list_price(result, cfg.deployment.prices)
            return result

    kernel = TruncatingKernel(respond)
    cfg = team(kernel)
    if mode == "restart":
        limits = []
        original_submit, original_collect = kernel.submit, kernel.collect

        def track_limit(*, unit, bundle_dir, **kwargs):
            if unit["role"] == "writer":
                (payload,) = json.loads(
                    (Path(bundle_dir) / "files" / "calls.json").read_bytes()
                )
                limits.append(payload[ROD_MAX_OUTPUT_TOKENS])
            return original_submit(unit=unit, bundle_dir=bundle_dir, **kwargs)

        monkeypatch.setattr(kernel, "submit", track_limit)
        with api(cfg, transport=NoModelTransport()) as (_, desk):
            desk.accounts.add("admin", "admin", CAPS)
            identifier = _launch(desk, _writer_run(monkeypatch))

            def interrupt(**kwargs):
                if len(kernel.units) == 3:
                    desk._active[identifier].stopping.set()
                return original_collect(**kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(kernel, "collect", interrupt)
                desk._executor.drain()
            _, _, saved, _ = desk.store.rows("jobs", identifier)[0]
            assert len(saved["receipt"]["calls"]) == 2
            uid = kernel.units[-1]["unit_id"]
            assert set(saved["accounting"]["pending_units"]) == {uid}
            assert saved["accounting"]["model_calls"] == 3
            initial = pipeline.REPORT_TOKENS[1][1]
            assert limits == [initial, initial * 2, initial]

        with api(cfg, transport=NoModelTransport()) as (_, desk):
            submitted = kernel.submissions.copy()
            desk._executor.drain()
            _, _, record, _ = desk.store.rows("jobs", identifier)[0]
            assert record["state"] == "succeeded", record
            assert kernel.submissions == submitted
            assert record["accounting"]["model_calls"] == 3
            assert (
                record["accounting"]["unit_specs"] == saved["accounting"]["unit_specs"]
            )
            assert not record["accounting"]["pending_units"]
            assert record["receipt"]["calls"][-1]["unit"] == uid
        return

    with api(cfg, transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        if expansion:
            identifier = desk.create_topic(
                ADMIN, {"topic": TOPIC, "retention": "standard", "keys": "host"}
            )["id"]
            desk._expansions.drain()
            record = desk.topic(ADMIN, identifier, None)
            assert record["reason"] == "expansion_failed"
            assert record["receipt"]["cost_usd"] == pytest.approx(kernel.amount)
            total = kernel.amount
        else:
            identifier = _launch(desk, _writer_run(monkeypatch))
            desk._executor.drain()
            record = desk.run(ADMIN, identifier, None)
            assert record["state"] == "succeeded", record
            assert not record["receipt"]["cost_unknown"]
            writer_ids = [unit["unit_id"] for unit in kernel.by_role("writer")]
            assert len(writer_ids) == 3 and writer_ids[0] == kernel.truncated
            for uid in writer_ids:
                (attempt,) = [
                    row for row in record["receipt"]["calls"] if row.get("unit") == uid
                ]
                assert attempt["model_list_usd"] == pytest.approx(
                    kernel.amount if uid == kernel.truncated else UNIT_USD
                )
            total = sum(row["usd"] for row in record["pool_cost"])
        (charged,) = desk.store.db.execute(
            "SELECT charged_usd FROM budget_operations WHERE id=?", (identifier,)
        ).fetchone()
        assert float(charged) == pytest.approx(total)


def test_team_model_harness_refuses_unenforceable_output_limit(monkeypatch):
    def unexpected_transport(*args, **kwargs):
        pytest.fail("The capped call reached the harness")

    monkeypatch.setattr("sew.kernel.model.HarnessJudgeTransport", unexpected_transport)
    unit = {"stage": "rod-query-writer", "model": "fixture"}
    call = judge_model(unit, "codex", Event())
    with pytest.raises(RunnerStop) as exc:
        call({ROD_MAX_OUTPUT_TOKENS: 2048}, 4096, 30)
    assert (exc.value.status, exc.value.reason) == ("failed", "runner_failure")


def test_unit_harnesses_match_collection_units():
    assert UNIT_HARNESSES == set(NATIVE_HARNESSES)


def test_no_host_sdk_import_outside_host_seam():
    root = Path(__file__).parents[1] / "lib/python/sew"
    seam = root / "host.py"
    offenders = []
    for path in sorted(root.rglob("*.py")):
        if path == seam:
            continue
        for node in ast.walk(ast.parse(path.read_bytes(), str(path))):
            names = (
                [alias.name for alias in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom) and not node.level
                else []
            )
            offenders.extend(
                f"{path.relative_to(root)}:{node.lineno}"
                for name in names
                if name.split(".")[0].startswith("agent_os")
            )
    assert offenders == []


def test_pipeline_query_writer_dispatch(team, monkeypatch):
    queries = [
        "museum humidity storage standards",
        "gallery heat preservation standards",
    ]
    received = []

    def answer(unit, bundle):
        if unit["role"] == "query_writer":
            return "replies.json", [
                {
                    "objective": "Find preservation standards for galleries.",
                    "keyword_queries": queries,
                    "facets": ["Humidity in storage", "Heat in galleries"],
                }
            ]
        return respond(unit, bundle)

    def collect(self, arm, question, *, writer, **kwargs):
        received.append(writer["keyword_queries"])
        return {"status": "ok", "items": [{"url": PAGE_URL, "text": FACT}]}

    kernel = FakeKernel(answer)
    monkeypatch.setattr(LocalRun, "collect", collect)
    with api(team(kernel), transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier = _launch(
            desk,
            {
                **request(keys="host"),
                "routes": ["search_writer"],
                "setups": ["brave.search.split"],
            },
        )
        desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        assert record["state"] == "succeeded", record
        assert received and all(query == queries for query in received)
        assert len(kernel.by_role("query_writer")) == len(received)
        assert all(
            unit["worker_classes"] == ["openai-writer-class"]
            for unit in kernel.by_role("query_writer")
        )


def test_lost_admission_cancellation_is_retried_on_restart(team, monkeypatch):
    kernel = FakeKernel(respond, holds=1)
    submit = kernel.submit
    now = time.monotonic()
    monkeypatch.setattr(pipeline, "time", SimpleNamespace(monotonic=lambda: now))
    cfg = _bounded_agents(team(kernel))

    def lose_reply(**kwargs):
        nonlocal now
        assert submit(**kwargs)["status"] == "held"
        now += 61
        raise KernelError("internal_error", "Host admission reply lost")

    def fail_cancel(**kwargs):
        raise KernelError("internal_error", "Host cancellation unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(kernel, "submit", lose_reply)
        patch.setattr(kernel, "cancel", fail_cancel)
        with api(cfg, transport=NoModelTransport()) as (_, desk):
            desk.accounts.add("admin", "admin", CAPS)
            identifier = _launch(
                desk,
                {
                    **request(keys="host"),
                    "routes": ["agent"],
                    "setups": ["grok-native.research"],
                    "budget": {"max_usd": 40, "deadline_minutes": 1},
                },
            )
            desk._executor.drain()
            (uid,) = kernel.submissions
            _, _, stored, _ = desk.store.rows("jobs", identifier)[0]
            assert (stored["state"], stored["reason"]) == (
                "failed",
                "deadline_exceeded",
            )
            assert stored["cancel_units"] == [uid]
            assert kernel._states[uid]["status"] == "held"

    with api(cfg, transport=NoModelTransport()) as (_, desk):
        desk._recovery_cancellations.drain()
        _, _, stored, _ = desk.store.rows("jobs", identifier)[0]
        assert not stored["cancel_units"]
        assert kernel._states[uid]["status"] == "cancelled"
        assert not kernel._outputs


def test_cancellation_skips_kernel_lookup_after_shutdown_starts(team, monkeypatch):
    cfg = _bounded_agents(team(FakeKernel(respond)))
    with api(cfg, transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier = _launch(desk, _one_native_call())
        desk._executor.drain()
        _, owner, record, document = desk.store.rows("jobs", identifier)[0]
        units = [uuid4().hex]
        with desk.store.transaction():
            desk.store.put_job(owner, {**record, "cancel_units": units}, document)

        def start_shutdown(*_):
            desk._closing.set()
            return record["kernel"]

        monkeypatch.setattr(desk, "_run_kernel", start_shutdown)
        monkeypatch.setattr(
            desk, "unit_kernel", lambda _: pytest.fail("Kernel lookup after shutdown")
        )
        desk._cancel_units("jobs", identifier)
        assert desk.store.rows("jobs", identifier)[0][2]["cancel_units"] == units


def test_recovery_cancellations_leave_runs_and_shutdown_available(team, monkeypatch):
    kernel = FakeKernel(respond)
    cfg = _bounded_agents(team(kernel))
    with api(cfg, transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier = _launch(desk, _one_native_call())
        desk._executor.drain()
        _, owner, record, document = desk.store.rows("jobs", identifier)[0]
        assert record["state"] == "succeeded"
        with desk.store.transaction():
            for _ in range(5):
                units = sorted([uuid4().hex, uuid4().hex])
                desk.store.put_job(
                    owner,
                    {**record, "id": uuid4().hex, "cancel_units": units},
                    document,
                )

    entered, release = Event(), Event()
    attempted = []

    def stalled_cancel(**kwargs):
        attempted.append(kwargs["unit_id"])
        entered.set()
        assert release.wait(10)
        return {"status": "cancelled"}

    monkeypatch.setattr(kernel, "cancel", stalled_cancel)
    with monkeypatch.context() as patch:
        patch.setattr(desk_module, "ThreadPoolExecutor", ThreadPoolExecutor)
        desk = _desk(cfg, transport=NoModelTransport())
        with ThreadPoolExecutor(max_workers=1) as workers:
            closed = None
            try:
                assert entered.wait(2)
                identifier = _launch(desk, _one_native_call())
                eventually(
                    lambda: desk.run(ADMIN, identifier, None),
                    lambda record: record["state"] == "succeeded",
                )
                closed = workers.submit(desk.close)
                closed.result(timeout=2)
            finally:
                release.set()
                if closed is None:
                    desk.close()
                desk._recovery_cancellations.shutdown(wait=True)

    assert len(attempted) == 1
    desk = _desk(cfg)
    try:
        pending = [
            unit
            for _, _, row, _ in desk.store.rows("jobs")
            for unit in row.get("cancel_units", ())
        ]
        assert len(pending) == 10
        assert attempted[0] in pending
    finally:
        desk.close()


def test_late_native_result_settles_known_usage(team, monkeypatch):
    def native_reply(unit, bundle):
        name, value = respond(unit, bundle)
        value["record"]["usage"] = {"input": 60, "output": 20, "reasoning": 10}
        return name, value

    kernel = FakeKernel(native_reply)
    collect = kernel.collect
    now = time.monotonic()
    monkeypatch.setattr(pipeline, "time", SimpleNamespace(monotonic=lambda: now))

    def collect_late(**kwargs):
        nonlocal now
        result = collect(**kwargs)
        cell_path = Path(kwargs["out_dir"]) / "collection-result.json"
        usage = json.loads(cell_path.read_text())["record"]["usage"]
        result["usage"][0].update(
            tokens_in=usage["input"],
            tokens_out=usage["output"] + usage["reasoning"],
            tokens_cached=0,
            tokens_cache_write=None,
        )
        now += 61
        return result

    monkeypatch.setattr(kernel, "collect", collect_late)
    cfg = _bounded_agents(team(kernel))
    with api(cfg, transport=NoModelTransport()) as (_, desk):
        desk.accounts.add("admin", "admin", CAPS)
        identifier = _launch(
            desk,
            {
                **request(keys="host"),
                "routes": ["agent"],
                "setups": ["codex-native.research"],
                "budget": {"max_usd": 40, "deadline_minutes": 1},
            },
        )
        desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        assert (record["state"], record["reason"]) == ("failed", "deadline_exceeded")
        assert not record["receipt"]["cost_unknown"]
        (pool,) = record["pool_cost"]
        (call,) = record["receipt"]["calls"]
        for tokens in (pool["tokens"], call["tokens"], record["receipt"]["tokens"]):
            assert (tokens["output"], tokens["reasoning"]) == (20, 10)
        (charged,) = desk.store.db.execute(
            "SELECT charged_usd FROM budget_operations WHERE id=?", (identifier,)
        ).fetchone()
        assert float(charged) == pytest.approx(UNIT_USD)


def test_writer_retry_uses_updated_admin_default(team, monkeypatch):
    kernel = OutageKernel("rod-writer")
    collect = kernel.collect
    patched = "claude-opus-5-5"
    cfg = team(kernel)
    with api(cfg, transport=NoModelTransport()) as (call, desk):
        desk.accounts.add("admin", "admin", CAPS)
        admin = client(call, cfg, "admin")

        def recover_after_failure(**kwargs):
            result = collect(**kwargs)
            if result["status"] == "failed":
                assert (
                    admin(
                        "PATCH",
                        "/v1/admin/models",
                        {"writer": {"anthropic-writer-class": patched}},
                    )[0]
                    == 200
                )
                kernel.outage = False
            return result

        monkeypatch.setattr(kernel, "collect", recover_after_failure)
        identifier = _launch(desk, _writer_run(monkeypatch))
        desk._executor.drain()
        record = desk.run(ADMIN, identifier, None)
        assert record["state"] == "succeeded", record
        first, retry, *_ = kernel.by_role("writer")
        assert first["model"] == cfg.deployment.writer.model
        assert retry["model"] == patched
