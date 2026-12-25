"""Offline reservation and restart coverage with fake desk workers."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import pytest

from sew.rod import desk as desk_module, jobs
from sew.rod.desk import Desk
from sew.rod.drafts import ExpansionReply
from sew.rod.jobs import owner_id
from sew.rod.request import RodError
from test_rod_accounts import AUTH, client
from test_rod_service import ACKS, QUESTION, TOPIC, FakeTransport, Queue, api, request
from test_rod_service import config as config
from test_rod_service import no_host_keys as no_host_keys

LOGIN = "researcher"
OWNER = owner_id(LOGIN)


def expansion(cap=5):
    return {"topic": TOPIC, "max_usd": cap}


def byok():
    return {"xai": uuid4().hex}


def ok_report(*args):
    return {"md": "fixture", "html": "fixture", "json": {}}


@pytest.fixture
def budgeted(config, monkeypatch):
    make, _ = config
    monkeypatch.setattr(desk_module, "ThreadPoolExecutor", Queue)
    return make(auth=AUTH, budgets={"monthly_usd": 5, "per_run_usd": 5})


def enqueue(desk, *, mode="byok", retention="standard", cap=5):
    work = request(retention, keys=mode)
    work["budget"]["max_usd"] = cap
    plan = desk.make_plan(OWNER, {"request": work})
    record = desk.launch(
        OWNER,
        {
            "confirm_token": plan["confirm_token"],
            "byok": byok() if mode == "byok" else {},
            **ACKS,
        },
    )
    return record["id"]


def replay_calls(hooks, steps):
    for call, cost in steps:
        if cost == "start":
            hooks.call_started(call)
        else:
            hooks.call_finished(call, cost)


def totals(desk):
    spend, held = desk.store.budget_totals(OWNER)
    return spend["host"], spend["byok"], held


def test_expansion_admits_before_queue_and_self_admission_is_idempotent(budgeted):
    def fake_model(_):
        assert totals(desk) == (0, 0, 5)
        assert desk.store.db.execute(
            "SELECT COUNT(*) FROM budget_operations"
        ).fetchone() == (1,)
        return ExpansionReply({"questions": [QUESTION]}, {"input": 15, "output": 9})

    with api(budgeted, expander=fake_model, pipeline=ok_report) as (call, desk):
        desk.accounts.add(LOGIN, "researcher", {})
        send = client(call, budgeted, LOGIN)
        status, _, result = send("POST", "/v1/topics", expansion())
        assert status == 202 and result["state"] == "expanding"
        assert totals(desk) == (0, 0, 5)
        assert send("POST", "/v1/topics", expansion())[0] == 400
        assert len(desk._expansions.tasks) == 1
        assert desk.store.db.execute(
            "SELECT COUNT(*) FROM budget_operations"
        ).fetchone() == (1,)
        desk._expansions.drain()
        draft = send("GET", f"/v1/topics/{result['id']}")[2]
        assert draft["state"] == "awaiting_review"
        host, own, held = totals(desk)
        assert own == held == 0 and 0 < host < 5
        assert float(host) == draft["receipt"]["cost_usd"]


@pytest.mark.parametrize(
    "operations", [("run", "run"), ("expansion", "expansion"), ("expansion", "run")]
)
def test_concurrent_admission_shares_one_limit(budgeted, operations):
    with api(budgeted, pipeline=ok_report) as (call, desk):
        desk.accounts.add(LOGIN, "researcher", {})
        send = client(call, budgeted, LOGIN)
        gate = Barrier(2, timeout=3)

        def submit(path, payload):
            gate.wait()
            return send("POST", path, payload)

        attempts = []
        for operation in operations:
            if operation == "run":
                plan = send("POST", "/v1/plans", {"request": request()})[2]
                attempts.append(
                    (
                        "/v1/runs",
                        {"confirm_token": plan["confirm_token"], "byok": byok()},
                    )
                )
            else:
                attempts.append(("/v1/topics", expansion()))
        with ThreadPoolExecutor(max_workers=2) as clients:
            futures = [clients.submit(submit, *attempt) for attempt in attempts]
            responses = [future.result(timeout=5) for future in futures]
        assert sorted(response[0] for response in responses) == [202, 400]
        assert "remaining monthly budget" in next(
            response[2]["error"] for response in responses if response[0] == 400
        )
        assert totals(desk) == (0, 0, 5)
        assert len(desk._executor.tasks) + len(desk._expansions.tasks) == 1
        assert len(desk.store.rows("jobs")) + len(desk.store.rows("topics")) == 1


def test_budget_checks_and_month_rollover(budgeted, monkeypatch):
    month = "2026-01"
    monkeypatch.setattr(jobs, "budget_month", lambda: month)

    def pipeline(control, document, keys):
        replay_calls(control.hooks, [("call", "start"), ("call", 2.5)])
        return ok_report()

    with api(budgeted, pipeline=pipeline) as (call, desk):
        desk.accounts.add(LOGIN, "researcher", {})
        send = client(call, budgeted, LOGIN)
        work = request()

        def decide(cap):
            work["budget"]["max_usd"] = cap
            body = {"request": work}
            return send("POST", "/v1/options/evaluate", body)[2], send(
                "POST", "/v1/plans", body
            )

        decision, result = decide(6)
        assert not decision["available"] and result[0] == 400
        assert "per-run cap" in result[2]["error"]
        decision, result = decide(4)
        assert decision["available"] and result[2]["estimate"]["high_usd"] < 4
        token = result[2]["confirm_token"]
        assert (
            send("POST", "/v1/runs", {"confirm_token": token, "byok": byok()})[0] == 202
        )
        month = "2026-02"
        assert totals(desk) == (0, 0, 4)  # Keep open reservations into the next month.
        desk._executor.drain()
        decision, result = decide(4)
        assert not decision["available"] and result[0] == 400
        assert "remaining monthly budget" in result[2]["error"]
        assert decide(2.5)[0]["available"]
        row = send("GET", "/v1/catalog")[2]["user"]
        assert row["spent_usd"] == {"host_list_price": 0.0, "byok_metered": 2.5}
        month = "2026-03"
        assert totals(desk) == (0, 0, 0)
        assert decide(5)[0]["available"]


def test_never_admitted_refused_and_unreadable_receipts(budgeted):
    desk = Desk(budgeted, pipeline=ok_report)
    try:
        desk.accounts.add(LOGIN, "researcher", {})
        never = desk.store.hooks("run", OWNER, uuid4().hex)
        assert never.settle() is None
        refused = desk.store.hooks("expansion", OWNER, uuid4().hex)
        assert not refused.admit(6)
        assert refused.settle() is None
        assert desk.store.db.execute(
            "SELECT COUNT(*) FROM budget_operations"
        ).fetchone() == (0,)
        identifier = enqueue(desk)
        with desk.store.transaction():
            desk.store.db.execute(
                "UPDATE budget_operations SET receipt=NULL WHERE id=?", (identifier,)
            )
        assert desk.cancel(OWNER, identifier)["state"] == "cancelled"
        assert totals(desk) == (0, 5, 0)
    finally:
        desk.close()


def test_queued_cancel_and_cancel_racing_completion_settle_once(budgeted):
    def pipeline(control, document, keys):
        control.hooks.call_started("provider")
        assert desk.cancel(OWNER, control.id)["state"] == "collecting"
        control.hooks.call_finished("provider", 0.5)
        return ok_report()

    desk = Desk(budgeted, pipeline=pipeline)
    try:
        desk.accounts.add(LOGIN, "researcher", {})
        queued = enqueue(desk)
        desk.cancel(OWNER, queued)
        assert totals(desk) == (0, 0, 0)
        assert desk.store.hooks("run", OWNER, queued).settle() is None
        active = enqueue(desk)
        desk._executor.drain()
        assert desk.run(OWNER, active, None)["state"] == "cancelled"
        assert desk.store.hooks("run", OWNER, active).settle() is None
        assert desk.cancel(OWNER, active)["state"] == "cancelled"
        assert totals(desk) == (0, Decimal("0.5"), 0)
    finally:
        desk.close()


COMPLETED = [("one", "start"), ("one", 0.25)]
TIMEOUT_THEN_SUCCESS = [
    ("one", "start"),
    ("one", "unknown"),
    ("two", "start"),
    ("two", 0.25),
]


@pytest.mark.parametrize(
    ("steps", "restart", "charge"),
    [
        (COMPLETED, True, "0.25"),  # A crash between calls.
        (TIMEOUT_THEN_SUCCESS, False, "5"),
        (TIMEOUT_THEN_SUCCESS, True, "5"),
        (COMPLETED + [("two", "start")], True, "5"),
        ([("one", "start"), ("two", "start"), ("one", 0.25)], True, "5"),
    ],
)
def test_settlement_uses_sticky_unknown_and_individual_in_flight_ids(
    budgeted, steps, restart, charge
):
    def pipeline(control, *_):
        replay_calls(control.hooks, steps)
        return ok_report()

    desk = Desk(budgeted, pipeline=pipeline)
    try:
        desk.accounts.add(LOGIN, "researcher", {})
        identifier = enqueue(desk, retention="no_capture")
        if restart:
            replay_calls(desk.store.hooks("run", OWNER, identifier), steps)
            desk.close()
            desk = Desk(budgeted, pipeline=pipeline)
            assert desk.run(OWNER, identifier, None)["reason"] == "not_resumable"
        else:
            desk._executor.drain()
            assert desk.run(OWNER, identifier, None)["state"] == "succeeded"
        assert totals(desk) == (0, Decimal(charge), 0)
    finally:
        desk.close()


@pytest.mark.parametrize("mode", ["host", "byok"])
def test_restart_holds_cap_and_preserves_unknown_for_later_settlement(budgeted, mode):
    def pipeline(control, *_):
        replay_calls(control.hooks, [("resumed", "start"), ("resumed", 0.25)])
        return ok_report()

    desk = Desk(budgeted, pipeline=pipeline)
    try:
        desk.accounts.add(LOGIN, "researcher", {})
        identifier = enqueue(desk, mode=mode)
        desk.store.hooks("run", OWNER, identifier).call_started("interrupted")
    finally:
        desk.close()
    desk = Desk(budgeted, pipeline=pipeline)
    try:
        assert totals(desk) == (0, 0, 5)
        with pytest.raises(RodError, match="remaining monthly budget"):
            enqueue(desk)
        if mode == "host":
            assert desk.run(OWNER, identifier, None)["state"] == "queued"
            desk._executor.drain()
            assert desk.run(OWNER, identifier, None)["state"] == "succeeded"
            assert totals(desk) == (5, 0, 0)
        else:
            assert desk.run(OWNER, identifier, None)["reason"] == "keys_required"
            desk.cancel(OWNER, identifier)
            assert totals(desk) == (0, 5, 0)
    finally:
        desk.close()


def test_restart_settles_unfinished_expansion(budgeted):
    desk = Desk(budgeted, pipeline=ok_report)
    try:
        desk.accounts.add(LOGIN, "researcher", {})
        identifier = desk.create_topic(OWNER, expansion())["id"]
        desk.store.hooks("expansion", OWNER, identifier).call_started("interrupted")
    finally:
        desk.close()
    desk = Desk(budgeted, pipeline=ok_report)
    try:
        assert desk.topic(OWNER, identifier, None)["reason"] == "not_resumable"
        assert totals(desk) == (5, 0, 0)
    finally:
        desk.close()


@pytest.mark.parametrize("restart", [False, True])
def test_timed_out_provider_then_successful_resume_charges_reservation(
    budgeted, restart
):
    class TimeoutThenReply(FakeTransport):
        def request(self, *args, **kwargs):
            response = super().request(*args, **kwargs)
            if len(self.calls) == 1:
                raise TimeoutError
            return response

    transport = TimeoutThenReply()
    desk = Desk(budgeted, transport=transport)
    try:
        desk.accounts.add(LOGIN, "researcher", {})
        identifier = enqueue(desk)
        desk._executor.drain()
        assert (
            desk.run(OWNER, identifier, None)["reason"]
            == "collection_temporarily_unavailable"
        )
        assert totals(desk) == (0, 0, 5)
    finally:
        if restart:
            desk.close()
    if restart:
        desk = Desk(budgeted, transport=transport)
    try:
        desk.resume(OWNER, identifier, {"byok": byok()})
        desk._executor.drain()
        record = desk.run(OWNER, identifier, None)
        assert record["state"] == "succeeded"
        assert len(transport.calls) == 2
        assert 0 < record["spend_usd"] < 5
        assert totals(desk) == (0, 5, 0)
    finally:
        desk.close()


def test_single_user_restart_settles_a_proxy_reservation(budgeted, config):
    make, _ = config
    desk = Desk(budgeted, pipeline=ok_report)
    try:
        desk.accounts.add(LOGIN, "researcher", {})
        identifier = enqueue(desk, retention="no_capture")
        replay_calls(
            desk.store.hooks("run", OWNER, identifier), [("a", "start"), ("a", 0.5)]
        )
    finally:
        desk.close()
    desk = Desk(make(), pipeline=ok_report)
    try:
        assert desk.run(OWNER, identifier, None)["reason"] == "not_resumable"
    finally:
        desk.close()
    desk = Desk(budgeted, pipeline=ok_report)
    try:
        assert totals(desk) == (0, Decimal("0.5"), 0)
    finally:
        desk.close()


@pytest.mark.parametrize("statuses", [[401, 401], [429, 200]])
def test_zdr_probe_rejections_do_not_consume_reservation(budgeted, statuses):
    from sew.providers import HttpResponse
    from test_rod_service import response

    class Provider(FakeTransport):
        def request(self, *args, **kwargs):
            super().request(*args, **kwargs)
            index = len(self.calls) - 1
            if index < len(statuses) and statuses[index] != 200:
                return HttpResponse(statuses[index], {})
            return response()

    provider = Provider()
    desk = Desk(budgeted, transport=provider)
    try:
        desk.accounts.add(LOGIN, "researcher", {})
        identifier = enqueue(desk, retention="zdr")
        desk._executor.drain()
        run = desk.run(OWNER, identifier, None)
        assert run["receipt"]["cost_unknown"] is False
        assert run["receipt"]["collection_fees"][0]["usd"] == 0
        if statuses[0] == 401:
            assert run["reason"] == "zdr_preflight_unavailable"
            assert totals(desk) == (0, 0, 0)
        else:
            assert run["state"] == "succeeded", run
            assert 0 < totals(desk)[1] < 5
    finally:
        desk.close()
