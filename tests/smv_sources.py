"""Read real enums and every status writer; independent of contract generation."""

import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def sources():
    base = ROOT / "lib/python/sew"
    # Synthetic smoke assertions are consumers, not production status writers.
    return {
        p.relative_to(base).as_posix(): p.read_text(encoding="utf-8")
        for p in base.rglob("*.py")
        if p.name != "smv.py"
    }


def assignments(text):
    for node in ast.parse(text).body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and node.value is not None:
                    yield target.id, node.value


def literal(text, symbol):
    for name, value in assignments(text):
        if name == symbol:
            return ast.literal_eval(
                value.args[0] if isinstance(value, ast.Call) else value
            )
    raise AssertionError("missing enum " + symbol)


def audit(src):
    schema = src["schema.py"]
    runs = set(literal(schema, "RUN_STATUSES"))
    calls = set(literal(schema, "PROVIDER_CALL_STATUSES"))
    outcomes = set(literal(schema, "EVALUATION_OUTCOMES"))
    mapping = literal(src["providers.py"], "SCHEMA_STATUS_BY_RESULT_STATUS")
    assert set(mapping.values()) == calls
    result = {}
    for id, names in [
        ("run", runs),
        ("provider-call", calls),
        ("provider-result", set(mapping)),
        ("evaluation", outcomes),
    ]:
        result["searchlight." + id] = [(n, "[*]", n) for n in sorted(names)] + [
            ("end." + n, n, "[*]") for n in sorted(names)
        ]
    # GAP reclassifies already-written records. Availability uses a closed
    # eligibility collection resolved from harness STATUS_* constants.
    constants = {
        name: value.value
        for name, value in assignments(src["harness.py"])
        if isinstance(value, ast.Constant)
    }
    node = next(
        value
        for name, value in assignments(src["harness.py"])
        if name == "PROVIDER_AVAILABILITY_STATUSES"
    )
    eligible = {
        constants[n.id]
        for n in ast.walk(node)
        if isinstance(n, ast.Name) and n.id in constants
    }
    result["searchlight.run"] += [
        ("unavailable." + n, n, "provider_unavailable") for n in sorted(eligible)
    ]
    result["searchlight.run"] += [
        ("contaminated." + n, n, "contaminated")
        for n in sorted(runs)
        if n != "contaminated"
    ]
    result["searchlight.run"] += [("budget", "succeeded", "budget_exhausted")]
    runner = src["runner.py"]
    assert "index.append(entry)" in runner and "index.remove(failed)" in runner
    assert "deferred[cell.key] = deferral" in runner
    assert "completed_keys" in runner and "_write_state" in runner
    result["searchlight.index"] = [
        ("create", "[*]", "unindexed"),
        ("persist", "unindexed", "indexed"),
        ("defer", "indexed", "deferred"),
        ("defer-unindexed", "unindexed", "deferred"),
        ("resume", "deferred", "indexed"),
        ("replay", "indexed", "indexed"),
    ]
    # Brief grading statuses are local result snapshots; nested agreement
    # statuses are separately inventoried derived observations.
    brief = src["gap/brief_grade.py"]
    values = {
        v.value
        for n in ast.walk(ast.parse(brief))
        if isinstance(n, ast.Dict)
        for k, v in zip(n.keys, n.values)
        if isinstance(k, ast.Constant)
        and k.value == "status"
        and isinstance(v, ast.Constant)
    } - {"not_measured", "measured"}
    result["searchlight.brief-grade"] = [(n, "[*]", n) for n in sorted(values)] + [
        ("end." + n, n, "[*]") for n in sorted(values)
    ]
    local = {
        (owner.name, method.name): ast.unparse(method)
        for owner in ast.parse(src["kernel/local.py"]).body
        if isinstance(owner, ast.ClassDef)
        for method in owner.body
        if isinstance(method, ast.FunctionDef)
    }
    terminal = set(literal(src["kernel/contract.py"], "TERMINAL"))
    assert "status: str = 'queued'" in ast.unparse(ast.parse(src["kernel/local.py"]))
    assert "self.status = 'queued'" in local["_Unit", "enqueue"]
    submit = local["LocalKernel", "submit"]
    assert (
        "if current is None:\n" in submit
        and "_Unit(unit, files, checkpoint, usage)" in submit
    )
    retry = ast.parse(submit).body[0]
    assert any(
        ast.unparse(node) == "current.status not in {'failed', 'cancelled'}"
        for node in ast.walk(retry)
        if isinstance(node, ast.Compare)
    )
    assert "current.enqueue(" in submit
    assert any(
        isinstance(node, ast.Try)
        and any(ast.unparse(stmt) == "self._schedule()" for stmt in node.body)
        and any(
            handler.type is not None
            and ast.unparse(handler.type) == "RuntimeError"
            and any(
                ast.unparse(stmt)
                == "self._publish(current, self._failure(current, current.attempt), {})"
                for stmt in handler.body
            )
            for handler in node.handlers
        )
        for node in ast.walk(retry)
    )
    advance = local["LocalKernel", "_advance"]
    assert "if entry.status == 'held' and (not entry.admission_hold):" in advance
    assert "entry.enqueue(entry.unit)" in advance
    assert "if entry.status != 'queued' and (not entry.admission_hold):" in advance
    assert "if pause == 'admission':\n" in advance
    assert "entry.status, entry.admission_hold = ('held', True)" in advance
    assert "entry.status, entry.admission_hold = ('running', False)" in advance
    assert (
        "entry.status == 'running' and entry.attempt == attempt"
        in local["LocalKernel", "_run"]
    )
    assert "self._publish(entry, result, outputs)" in local["LocalKernel", "_run"]
    publish = local["LocalKernel", "_publish"]
    assert (
        "entry.status = result['status']" in publish
        and "if entry.status == 'held':" in publish
    )
    cancel = local["LocalKernel", "_cancel"]
    assert "if entry.status in TERMINAL:" in cancel and "status='cancelled'" in cancel
    assert "self._publish(" in cancel
    runner = ast.unparse(ast.parse(src["kernel/runner.py"]))
    assert (
        "status, reason, retry_at = (stop.status, stop.reason, stop.retry_at)" in runner
    )
    assert "if status == 'held':" in runner
    assert any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "RunnerStop"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "held"
        for node in ast.walk(ast.parse(src["kernel/model.py"]))
    )
    result["searchlight.work-unit"] = [
        ("submit", "[*]", "queued"),
        ("start", "queued", "running"),
        ("pace", "queued", "held"),
        ("start-failed", "queued", "failed"),
        ("release", "held", "running"),
        ("resume", "held", "queued"),
        ("hold", "running", "held"),
        ("cancel-queued", "queued", "cancelled"),
        ("cancel-held", "held", "cancelled"),
        ("retry-failed", "failed", "queued"),
        ("retry-cancelled", "cancelled", "queued"),
        *((status, "running", status) for status in sorted(terminal)),
    ]
    drafts = ast.unparse(ast.parse(src["rod/drafts.py"]))
    assert "Draft(draft_id or uuid4().hex, 'expanding'" in drafts
    assert "replace(draft, state='awaiting_review'" in drafts
    assert "draft.state != 'awaiting_review'" in drafts
    assert "draft.state == 'frozen' and questions is not None" in drafts
    assert "replace(draft, state='frozen'" in drafts
    result["searchlight.rod-topic-draft"] = [
        ("admit", "[*]", "expanding"),
        ("propose", "expanding", "awaiting_review"),
        ("freeze", "awaiting_review", "frozen"),
        ("revise", "frozen", "frozen"),
    ]
    receipts = ast.unparse(ast.parse(src["rod/retention.py"]))
    runtime = ast.unparse(ast.parse(src["rod/runtime.py"]))
    assert "status: str = field(default='running'" in receipts
    assert "self.status = 'failed' if reason else 'succeeded'" in receipts
    assert "UPDATE receipts SET status='failed'" in receipts
    assert "'$.reason', 'not_resumable', '$.status', 'failed'" in receipts
    assert "WHERE status='running'" in receipts
    assert "store.save(receipt)\n        guarded.preflight()" in runtime
    assert (
        "store.artifacts.put(owner, receipt.run_id, report)\n        reason = None"
        in runtime
    )
    assert "receipt.finish(reason)" in runtime
    result["searchlight.rod-private-run-receipt"] = [
        ("admit", "[*]", "running"),
        ("store-report", "running", "succeeded"),
        ("fail", "running", "failed"),
        ("restart", "running", "failed"),
    ]
    jobs = ast.unparse(ast.parse(src["rod/jobs.py"]))
    assert "INSERT INTO budget_operations" in jobs
    assert "settled_month IS NULL" in jobs
    assert "UPDATE budget_operations SET charged_usd=?, settled_month=?" in jobs
    assert "pending = calls.intersection(recoverable)" in jobs
    assert "if pending != calls:\n                self._record(cost, pending, True)" in jobs
    result["searchlight.rod-budget-reservation"] = [
        ("admit", "[*]", "open"),
        ("interrupt", "open", "open"),
        ("settle", "open", "settled"),
    ]
    desk = ast.unparse(ast.parse(src["rod/desk.py"]))
    pipeline = ast.unparse(ast.parse(src["rod/pipeline.py"]))
    assert "return {'state': 'planned'" in desk
    assert "'state': 'queued'" in desk and "hooks.admit(request.budget.max_usd)" in desk
    assert "control.update('collecting')" in desk
    assert (
        "control.update('grading')" in pipeline
        and "control.update('writing')" in pipeline
    )
    assert "self.update('held', reason=reason, retry_at=retry)" in pipeline
    assert "self.update(stage)" in pipeline
    assert "self._finish(control, 'succeeded', None)" in desk
    assert "state, reason = ('failed', 'run_failed')" in desk
    assert "state, reason = ('cancelled', None)" in desk
    assert "self._set_state(record, 'held', 'keys_required')" in desk
    assert "self._set_state(record, 'queued')" in desk
    assert "self._set_state(record, 'failed', 'not_resumable')" in desk
    assert (
        "record['retention'] != 'standard' and record['state'] not in TERMINAL" in desk
    )
    assert "if exc.reason in PROVIDER_HOLD_REASONS:" in desk
    assert "self._set_state(record, 'failed', 'deadline_exceeded')" in desk
    assert (
        "if document['retention'] == 'standard':\n                    state = 'held'"
        in desk
    )
    # The live wait records cancellation intent before desk finalization.
    assert "raise TransportError('deadline_exceeded')" in pipeline
    assert "clock=self.unit_clock, sleep=pause, on_state=state_changed" in pipeline
    assert (
        "if active and (self.cancelled.is_set() or expired):\n"
        "                self._update(lambda record: self.desk._record_cancellations(record, active))"
        in pipeline
    )
    assert (
        "if cancel_units:\n            self._cancel_units('jobs', control.id)" in desk
    )
    assert "elif exc.reason in {'deadline_exceeded'," in desk
    stages = ("collecting", "grading", "writing")
    active = ("queued", "held", *stages)
    result["searchlight.rod-job"] = [
        ("plan", "[*]", "planned"),
        ("admit", "planned", "queued"),
        ("start", "queued", "collecting"),
        ("grade", "collecting", "grading"),
        ("write-quick", "collecting", "writing"),
        ("write", "grading", "writing"),
        ("rubric", "writing", "grading"),
        ("complete", "writing", "succeeded"),
        ("resume", "held", "queued"),
        *((f"hold-{stage}", stage, "held") for stage in stages),
        *((f"hold-model-unavailable-{stage}", stage, "held") for stage in stages),
        ("hold-collection-unavailable", "collecting", "held"),
        ("expire-held-live", "held", "failed"),
        ("expire-held", "held", "failed"),
        *((f"release-{stage}", "held", stage) for stage in stages),
        *((f"cancel-{stage}", stage, "cancelled") for stage in active),
        *((f"fail-{stage}", stage, "failed") for stage in active),
        *((f"recover-{stage}", stage, "queued") for stage in active),
        *((f"recover-keys-{stage}", stage, "held") for stage in active),
        *((f"recover-lost-{stage}", stage, "failed") for stage in active),
    ]
    return result


def inventory(src=None):
    facts = {}
    for path, text in (src or sources()).items():
        selected = set()
        for n in ast.walk(ast.parse(text)):
            if isinstance(n, ast.keyword) and n.arg in {"status", "state", "outcome"}:
                selected.add(ast.unparse(n))
            if isinstance(n, (ast.Assign, ast.AnnAssign)):
                targets = n.targets if isinstance(n, ast.Assign) else [n.target]
                if any(
                    any(w in ast.unparse(t).lower() for w in ("status", "outcome"))
                    for t in targets
                ):
                    selected.add(ast.unparse(n))
            if isinstance(n, ast.Dict):
                for k, v in zip(n.keys, n.values):
                    if isinstance(k, ast.Constant) and k.value in {
                        "status",
                        "state",
                        "outcome",
                    }:
                        selected.add(str(k.value) + ": " + ast.unparse(v))
            if isinstance(n, ast.Compare) and any(
                w in ast.unparse(n.left).lower() for w in ("status", "outcome")
            ):
                selected.add(ast.unparse(n))
        if selected:
            facts[path] = sorted(selected)
    return facts


def definition():
    return json.loads((ROOT / "state-machines.json").read_text(encoding="utf-8"))


def verify(doc, src=None):
    src = src or sources()
    expected = audit(src)
    assert doc["sourceInventory"] == inventory(src)
    assert {o["id"] for o in doc["objects"]} == set(expected)
    for obj in doc["objects"]:
        edges = expected[obj["id"]]
        assert {
            (e["id"].removeprefix(obj["id"] + "."), e["from"], e["to"])
            for e in obj["transitions"]
        } == set(edges)
        assert {s["name"] for s in obj["states"]} == {
            x for _, a, b in edges for x in (a, b)
        } - {"[*]"}
        for state in obj["states"]:
            if not state["terminal"]:
                assert state["exitOwner"]
                if state["maxDurationSeconds"] is None:
                    unbounded = {
                        "searchlight.work-unit": {"queued", "held", "running"},
                        "searchlight.rod-topic-draft": {
                            "expanding",
                            "awaiting_review",
                            "frozen",
                        },
                        "searchlight.rod-private-run-receipt": {"running"},
                        "searchlight.rod-budget-reservation": {"open"},
                        "searchlight.rod-job": {
                            "queued",
                            "collecting",
                            "grading",
                            "writing",
                            "held",
                        },
                    }
                    assert state["name"] in unbounded.get(obj["id"], set())
                    assert (
                        state["overdueRecipient"] is None and state["deadEndEvidence"]
                    )
                    # The Local kernel enforces the deadline supplied by each Unit.
                    assert state["enforcement"] == (
                        "present"
                        if obj["id"] == "searchlight.work-unit"
                        and state["name"] == "running"
                        else "missing"
                    )
                else:
                    assert state["overdueRecipient"]
                    assert 0 < state["maxDurationSeconds"] < float("inf")
                assert state["enforcement"] in {"missing", "present"}
                if state["enforcement"] == "missing":
                    assert state["deadEndEvidence"]
