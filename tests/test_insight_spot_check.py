"""Run spot checks through offline work units against a real fixture grade."""

from functools import partial
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import FakeModel, PAGES, _run
from sew import cli
from sew.insight import grade, grade_units, spot_check as spot
from sew.insight.catalog import InsightError
from sew.insight.run import read_json, write_json
from sew.kernel import KernelError, LocalKernel, run_units
from sew.kernel.runner import Reply
from sew.live_harness import LIVE_ENV
from sew.worker_classes import WorkerClassRole

PRODUCTION = "gpt-6.2-sol"
REFERENCE = "claude-fable-5-2"


def test_stratified_reproducible_sample():
    cells = [(f"q{q}", f"arm{a}") for q in range(5) for a in range(4)]
    first = spot.stratified_sample(cells, 4, 11)
    assert first == spot.stratified_sample(reversed(cells), 4, 11)
    assert first != spot.stratified_sample(cells, 4, 12)
    assert len({q for q, _ in first}) == len({a for _, a in first}) == 4
    assert len(set(spot.stratified_sample(cells, 22, 11))) == 20


def test_known_wilson_interval():
    agreement = spot._interval(56, 60)
    assert agreement["rate"] == pytest.approx(56 / 60)
    assert agreement["interval_95"] == pytest.approx([0.840746, 0.973771], abs=1e-6)


class FakeKernel(LocalKernel):
    metadata = {"name": "Fixture", "version": "1"}

    def __init__(self):
        super().__init__(
            model_factory=self.fake,
            worker_models={
                "claude-code": {REFERENCE},
                "ref": {REFERENCE},
                "first": {PRODUCTION},
                "second": {PRODUCTION},
                "codex": {PRODUCTION},
            },
        )
        self.submitted = {}

    def fake(self, unit, cancelled):
        def call(payload, tokens, timeout):
            reply = FakeModel([])(payload)
            if "value" in reply and unit["job"].endswith((":ref", ":noise-1")):
                for item in reply["value"].values():
                    item["score"] -= 1
            return Reply(reply, 10, 4, 2, 1, "subscription")

        return call

    def submit(self, unit, bundle_dir, retry_after_attempt=None):
        state = super().submit(unit, bundle_dir, retry_after_attempt)
        self.submitted[unit["unit_id"]] = unit
        return state

    def collect(self, app, unit_id, out_dir):
        result = super().collect(app, unit_id, out_dir)
        unit = self.submitted[unit_id]
        return {
            **result,
            "worker_class": unit["worker_classes"][0],
            "cost": {
                "billing_basis": ["subscription"],
                "list_price_equivalent_usd": None,
                "amortized_subscription_usd": len(result["usage"]) * 0.02,
            },
        }


@pytest.fixture
def study(tmp_path, monkeypatch):
    for module in (grade_units, spot):
        monkeypatch.setattr(module, "run_units", partial(run_units, poll_seconds=0.01))
    plan, _ = _run(tmp_path)
    run = Path(plan["run_dir"])
    with FakeKernel() as kernel:
        roles = {
            role: WorkerClassRole(("first",), PRODUCTION)
            for role in ("extractor", "judge")
        }
        pins = {role: {"model": PRODUCTION, "harness": "codex"} for role in roles}
        method = grade.grade_run(
            run,
            extractor=None,
            judge=None,
            seed=11,
            set_root=tmp_path,
            capture=PAGES.__getitem__,
            workers=1,
            progress=None,
            grade_kernel=grade_units.GradeKernel(
                kernel, roles, save_checkpoints=True, descriptors=(pins, pins)
            ),
        )
        assert method["errors"] == []
        prod_ids = set(kernel.submitted)
    return run, tmp_path, prod_ids


def _resolver(name, *, model):
    if name == "ref" and model == REFERENCE:
        return {"harness": "claude-code"}
    if name in {"first", "second"} and model == PRODUCTION:
        return {"harness": "codex"}
    raise ValueError("incompatible")


def _reports(run):
    return [
        read_json(file)
        for file in (run / "report" / "spot-check").glob("*/spot-check.json")
    ]


def _digests(path):
    return {
        file.relative_to(path): sha256(file.read_bytes()).hexdigest()
        for file in path.rglob("*")
        if file.is_file()
    }


def test_spot_check_isolated_noise_routes_and_cost(study, monkeypatch, capsys):
    run, root, prod_ids = study
    receipts_path = run / "grading" / "units.json"
    receipts = read_json(receipts_path)
    plans = run / ".grade-units" / "grading" / "plans" / "value"
    second = sorted(plans.glob("*.json"))[0].stem
    receipts[second]["worker_class"] = "second"
    write_json(receipts_path, receipts)
    before = _digests(run / "grading")
    state_before = _digests(run / ".grade-units")
    kernel = FakeKernel()
    monkeypatch.setattr(spot, "HostKernel", lambda: kernel)
    monkeypatch.setattr(
        spot,
        "worker_class_sdk",
        lambda: SimpleNamespace(resolve_worker_class=_resolver),
    )
    monkeypatch.setenv(LIVE_ENV, "1")
    with kernel:
        assert (
            cli.main(
                [
                    "insight",
                    "spot-check",
                    "--run",
                    str(run),
                    "--set-root",
                    str(root),
                    "--reference-model",
                    REFERENCE,
                    "--reference-worker-class",
                    "ref",
                    "--sample",
                    "20",
                    "--noise-reruns",
                    "2",
                    "--kernel",
                    "host",
                ]
            )
            == 0
        )
    [report] = _reports(run)
    assert report["agreement"]["rate"] == 0
    assert report["production_noise"]["rate"] == 0.5
    assert report["within_noise"] == {
        "count": len(report["cells"]),
        "disagreements": len(report["cells"]),
    }
    assert report["scores"]["mean_delta"] == -1
    assert report["cost"]["Reference"]["amortized_usd"] > 0
    assert report["cost"]["Noise re-runs"]["amortized_usd"] == pytest.approx(
        2 * report["cost"]["Reference"]["amortized_usd"]
    )
    assert report["cost"]["Total"]["amortized_usd"] == pytest.approx(
        3 * report["cost"]["Reference"]["amortized_usd"]
    )
    assert kernel.submitted.keys().isdisjoint(prod_ids)
    assert {unit["job"] for unit in kernel.submitted.values()} == {
        f"{run.name}:spot-check:0:{tag}" for tag in ("ref", "noise-1", "noise-2")
    }
    assert {
        tuple(unit["worker_classes"])
        for unit in kernel.submitted.values()
        if ":noise-" in unit["job"]
    } == {("first",), ("second",)}
    assert before == _digests(run / "grading")
    assert state_before == _digests(run / ".grade-units")
    assert "Production re-run disagreement 50.0%" in capsys.readouterr().out


def test_local_default_and_noise_disabled_for_null_classes(study, monkeypatch):
    run, root, _ = study
    path = run / "grading" / "units.json"
    receipts = read_json(path)
    for row in receipts.values():
        row["worker_class"] = None
    write_json(path, receipts)
    kernel = FakeKernel()
    monkeypatch.setattr(spot, "LocalKernel", lambda: kernel)
    with pytest.raises(InsightError, match="--production-worker-class is required"):
        spot.spot_check(run, sample=1, set_root=root, reference_model=REFERENCE)
    assert not kernel.submitted
    markdown = spot.spot_check(
        run,
        sample=2,
        role="extractor",
        set_root=root,
        reference_model=REFERENCE,
        noise_reruns=0,
    )
    [report] = _reports(run)
    assert report["production_noise"] is None
    assert report["agreement"]["rate"] == 1
    assert "Production re-run disagreement not available" in markdown
    assert all(
        unit["worker_classes"] == ["claude-code"] for unit in kernel.submitted.values()
    )
    with pytest.raises(InsightError, match="No Local worker class"):
        spot.spot_check(
            run, sample=1, reference_model="fixture-unmapped", noise_reruns=0
        )


def test_extractor_detects_text_and_citation_changes(study, monkeypatch):
    run, root, _ = study

    class ExtractorKernel(FakeKernel):
        def fake(self, unit, cancelled):
            def call(payload, tokens, timeout):
                reply = FakeModel([])(payload)
                for claim in reply["claims"]:
                    if unit["job"].endswith(":ref"):
                        claim["text"] += " Changed wording."
                    else:
                        claim["source"] = None
                return Reply(reply, 10, 4, 2, 1, "subscription")

            return call

    with ExtractorKernel() as kernel:
        monkeypatch.setattr(spot, "LocalKernel", lambda: kernel)
        monkeypatch.setattr(
            spot,
            "worker_class_sdk",
            lambda: SimpleNamespace(resolve_worker_class=_resolver),
        )
        spot.spot_check(
            run, sample=2, role="extractor", set_root=root, reference_model=REFERENCE
        )
    [report] = _reports(run)
    assert report["agreement"]["rate"] == 0
    assert report["production_noise"]["rate"] == 0.5
    for cell in report["cells"]:
        [noise] = cell["noise"]
        assert not cell["reference"]["agrees"] and cell["reference"]["score_delta"] == 0
        assert noise["score_delta"] == 0
        assert noise["agrees"] == (cell["arm"] == "tavily.search")
    assert {
        (unit["model"], tuple(unit["worker_classes"]))
        for unit in kernel.submitted.values()
        if unit["job"].endswith(":noise-1")
    } == {(PRODUCTION, ("first",))}


@pytest.mark.parametrize("command", [None, " \t"])
def test_command_requires_prefix_before_run_lock(tmp_path, monkeypatch, command):
    monkeypatch.setattr(
        spot, "run_locks", lambda *a, **kw: pytest.fail("unexpected lock")
    )
    with pytest.raises(InsightError, match="--kernel-command is required"):
        spot.spot_check(
            tmp_path,
            reference_model=REFERENCE,
            reference_worker_class="ref",
            sample=1,
            kernel_kind="command",
            kernel_command=command,
        )


@pytest.mark.parametrize("kernel_kind", ["local", "host", "command"])
def test_refuse_reference_class_before_any_call(kernel_kind, tmp_path, monkeypatch):
    monkeypatch.setattr(
        spot,
        "worker_class_sdk",
        lambda: SimpleNamespace(resolve_worker_class=_resolver),
    )
    with pytest.raises(InsightError, match="does not serve"):
        spot.spot_check(
            tmp_path,
            reference_model=REFERENCE,
            reference_worker_class="first",
            sample=1,
            kernel_kind=kernel_kind,
            kernel_command="fixture" if kernel_kind == "command" else None,
        )
    assert not (tmp_path / "report").exists()


def test_validate_even_unused_production_override(study, monkeypatch):
    run, root, _ = study
    monkeypatch.setattr(
        spot, "LocalKernel", lambda: pytest.fail("unexpected kernel startup")
    )
    with pytest.raises(InsightError, match="does not serve"):
        spot.spot_check(
            run,
            reference_model=REFERENCE,
            sample=1,
            noise_reruns=0,
            production_worker_class="claude-code",
            set_root=root,
        )


def test_standalone_command_validates_pins_at_admission(study, monkeypatch):
    import shlex

    from sew.host import HostUnavailable
    from sew.kernel import KernelError
    from test_work_unit import command_fixture

    run, root, _ = study

    def unavailable():
        raise HostUnavailable("no class resolver")

    monkeypatch.setattr(spot, "worker_class_sdk", unavailable)
    with FakeKernel() as kernel, command_fixture(root, kernel) as (argv, requests):
        options = dict(
            set_root=root,
            sample=1,
            noise_reruns=0,
            kernel_kind="command",
            kernel_command=shlex.join(argv),
            reference_model=REFERENCE,
        )
        with pytest.raises(KernelError, match="invalid_request"):
            spot.spot_check(run, reference_worker_class="first", **options)
        assert not kernel.submitted
        assert not _reports(run)
        spot.spot_check(run, reference_worker_class="ref", **options)
        assert kernel.submitted
        assert [op for op, _ in requests].count("submit") == 2
    [report] = _reports(run)
    assert report["agreement"]["rate"] == 0


@pytest.mark.parametrize("persistent", [False, True])
def test_spot_check_reuses_paid_units_and_replaces_unusable_reply(
    study, monkeypatch, persistent
):
    run, root, _ = study

    class FailingKernel(FakeKernel):
        broken = None
        fail = True

        def fake(self, unit, cancelled):
            if self.fail and self.broken is None:
                self.broken = unit["unit_id"]
            if self.fail and self.broken == unit["unit_id"]:
                return lambda *args: Reply({}, 10, 4)
            return super().fake(unit, cancelled)

    first = FailingKernel()
    second = first if persistent else FakeKernel()
    monkeypatch.setattr(
        spot,
        "worker_class_sdk",
        lambda: SimpleNamespace(resolve_worker_class=_resolver),
    )

    def check():
        return spot.spot_check(
            run,
            reference_model=REFERENCE,
            reference_worker_class="ref",
            kernel_kind="host",
            sample=2,
            noise_reruns=0,
            set_root=root,
        )

    with first, second if second is not first else spot.nullcontext():
        monkeypatch.setattr(spot, "HostKernel", lambda: first)
        with pytest.raises(InsightError, match="grading_reply_unusable") as error:
            check()
        assert first.broken in str(error.value)
        assert len(first.submitted) == 2
        saved = next((run / "report" / "spot-check").glob(f"*/{first.broken}.json"))
        assert read_json(saved)["reason"] == "grading_reply_unusable"
        before = set(second.submitted)
        first.fail = False
        monkeypatch.setattr(spot, "HostKernel", lambda: second)
        check()
        assert len(set(second.submitted) - before) == 1
        (report,) = _reports(run)
        assert len(report["unit_costs"]) == 3


@pytest.mark.parametrize("unusable", [False, True])
def test_spot_check_retries_terminal_unit_with_unavailable_result(
    study, monkeypatch, unusable
):
    run, root, _ = study

    class MissingResultKernel(FakeKernel):
        fail = True
        retry = None

        def fake(self, unit, cancelled):
            if self.fail:
                raise RuntimeError("fixture worker failure")
            return super().fake(unit, cancelled)

        def observe(self, app, unit_id):
            state = super().observe(app, unit_id)
            if unusable and state["status"] == "failed":
                state["reason"] = "grading_reply_unusable"
            return state

        def collect(self, app, unit_id, out_dir):
            if out_dir.name == "prior":
                raise KernelError("result_unavailable", "fixture result was lost")
            return super().collect(app, unit_id, out_dir)

        def submit(self, unit, bundle_dir, retry_after_attempt=None):
            if retry_after_attempt is not None:
                self.retry = unit["unit_id"], retry_after_attempt
            return super().submit(unit, bundle_dir, retry_after_attempt)

    monkeypatch.setattr(
        spot,
        "worker_class_sdk",
        lambda: SimpleNamespace(resolve_worker_class=_resolver),
    )
    check = partial(
        spot.spot_check,
        run,
        reference_model=REFERENCE,
        reference_worker_class="ref",
        kernel_kind="host",
        sample=1,
        noise_reruns=0,
        set_root=root,
    )
    with MissingResultKernel() as kernel:
        monkeypatch.setattr(spot, "HostKernel", lambda: kernel)
        with pytest.raises(InsightError, match="did not complete the sample"):
            check()
        [uid] = kernel.submitted
        [receipt] = (run / "report" / "spot-check").glob(f"*/{uid}.json")
        assert read_json(receipt)["status"] == "failed"
        kernel.fail = False
        check()
        if unusable:
            assert kernel.retry is None
            assert len(kernel.submitted) == 2
            assert read_json(receipt)["attempt"] == 1
        else:
            assert kernel.retry == (uid, 1)
            assert read_json(receipt)["attempt"] == 2
    assert len(_reports(run)) == 1


def test_spot_check_retries_class_resolution(monkeypatch):
    attempts = 0

    def resolve(name, *, model):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TimeoutError
        return _resolver(name, model=model)

    monkeypatch.setattr(
        spot, "worker_class_sdk", lambda: SimpleNamespace(resolve_worker_class=resolve)
    )
    assert spot._resolve_class("ref", REFERENCE, "host") == "ref"
    assert attempts == 2


def test_spot_check_loads_prices_before_kernel(study, monkeypatch):
    from sew.schema import SchemaError

    run, root, _ = study

    def missing_prices():
        raise FileNotFoundError

    monkeypatch.setattr(spot, "load_price_table", missing_prices)
    monkeypatch.setattr(
        spot,
        "LocalKernel",
        lambda: pytest.fail("Started kernel before checking prices"),
    )
    with pytest.raises(SchemaError, match="Could not load spot-check prices"):
        spot.spot_check(
            run, reference_model=REFERENCE, sample=1, noise_reruns=0, set_root=root
        )
