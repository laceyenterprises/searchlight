"""Small SEW validation CLI for fixture-mode tests."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import functools

from . import broker_auth, load_gate
from . import harnesses as harness_registry
from .harnesses.claude_code import SPEC as CLAUDE_CODE_SPEC
from .harnesses.codex import SPEC as CODEX_SPEC
from .harnesses.grok import SPEC as GROK_SPEC
from .host import HostUnavailable
from .agent_lane import AGENT_ARMS, CONTROL_ARM, TIERS, AgentLaneError
from .agent_lane import run_lane as run_agent_lane
from .bakeoff_bundle import (
    assemble_bundle,
    explain_task,
    render_task_explain,
    resolve_run,
    verify_bundle,
)
from .bakeoff_report import generate_bakeoff_report
from .catalog import module_root, validate_domain_catalog, validate_lighthouse_catalog
from .entity_resolution import (
    load_entity_resolution_suite,
    validate_entity_resolution_suite,
)
from .domain_suites import (
    SuiteError,
    available_domains,
    load_domain_suite,
    resolve_suite_surfaces,
    verify_ground_truth,
)
from .domain_report import DomainReportError, explain_hypothesis, generate_domain_report
from .evaluator import evaluate_run, load_evaluation_input
from .harness import HarnessRunConfig, run_acceptance_fixture_matrix, run_harness
from .pi_driver import PiHarnessDriver
from .production_catalog import (
    load_production_catalog,
    publication_blockers,
    validate_production_catalog,
)
from .report import ReportError, generate_report
from .live_harness import LIVE_ENV
from .grading import grade_run
from .judge import Judge
from .judge_transport import (
    DEFAULT_JUDGE_MAX_TOTAL_TOKENS,
    DEFAULT_JUDGE_TIMEOUT_SECONDS,
    HarnessJudgeTransport,
)
from .retrieval_lane import RETRIEVAL_PROVIDERS, RetrievalLaneError, run_lane
from .runner import (
    LiveCellExecutor,
    OperatorBudgets,
    RunnerError,
    SuiteRunner,
    load_provider_exposures,
)
from .schema import SchemaError, validate_fixture_tree

from .state import default_state_root


def _validate_fixtures(args: argparse.Namespace) -> int:
    root = (
        Path(args.fixture_root)
        if args.fixture_root
        else module_root() / "fixtures" / "runs"
    )
    task_ids = validate_lighthouse_catalog(module_root())
    results = validate_fixture_tree(root)
    print(f"state_root={default_state_root()}")
    print(f"catalog=lighthouse tasks={len(task_ids)}")
    for result in results:
        print(
            f"fixture={result.run_id} status={result.status} "
            f"metrics={result.metrics_ref} evaluation={result.evaluation_ref}"
        )
    return 0


def _validate_domain_catalog(args: argparse.Namespace) -> int:
    task_ids = validate_domain_catalog(module_root())
    print(f"catalog=domains tasks={len(task_ids)}")
    return 0


def _validate_entity_resolution_suite(args: argparse.Namespace) -> int:
    instance_ids = validate_entity_resolution_suite(module_root())
    print(f"suite=entity-resolution-v1 instances={len(instance_ids)}")
    for instance in load_entity_resolution_suite(module_root()):
        evaluator = instance.validator_kind or (instance.judge_binding or {}).get(
            "rubric_id"
        )
        # `revalidate` is the operator-facing half: a true here means the
        # instance's ground truth can go stale and DSB-07 must re-verify it
        # before a live publication run, not that the suite is broken.
        print(
            f"instance={instance.instance_id} task={instance.task_id} "
            f"evaluator={evaluator} claimant_outcome={instance.expected_claimant_outcome} "
            f"revalidate={bool(instance.ground_truth.get('revalidate_before_live_run'))}"
        )


def _validate_production_catalog(args: argparse.Namespace) -> int:
    root = module_root()
    task_ids = validate_production_catalog(root)
    catalog = load_production_catalog(root)["catalog"]
    by_class: dict[str, int] = {}
    expected_fail: list[str] = []
    for task in catalog["tasks"]:
        by_class[task["task_class"]] = by_class.get(task["task_class"], 0) + 1
        if task["expected_outcome"] == "expected_fail":
            expected_fail.append(task["id"])
    print(f"catalog=production tasks={len(task_ids)}")
    print(
        "classes="
        + " ".join(f"{name}:{count}" for name, count in sorted(by_class.items()))
    )
    print(f"expected_fail={len(expected_fail)} {' '.join(sorted(expected_fail))}")
    # A publication run must not quote accuracy against truth nobody re-checked,
    # so the gate prints the blockers rather than only the green count.
    blockers = publication_blockers(catalog)
    print(f"publication_blockers={len(blockers)}")
    for blocker in blockers:
        print(f"  {blocker['reason']} {blocker['task_id']}: {blocker['detail']}")
    return 0


def _domain_capabilities() -> dict[str, object]:
    from .domain_surfaces import PROVIDERS
    from .providers import make_provider

    return {
        provider_id: make_provider(provider_id, live_enabled=False).capabilities
        for provider_id in sorted(PROVIDERS)
    }


def _validate_domain_suite(args: argparse.Namespace) -> int:
    root = module_root()
    domains = [args.domain] if args.domain else available_domains(root)
    if not domains:
        raise SuiteError(
            "no domain suite manifests found under catalogs/domains/suites"
        )
    capabilities = _domain_capabilities()
    for domain in domains:
        suite = load_domain_suite(domain, root)
        records = resolve_suite_surfaces(suite, capabilities)
        generic = sum(1 for record in records if record["generic_surface"])
        print(
            f"suite={suite.suite_id} domain={suite.domain} hypothesis={suite.hypothesis_id} "
            f"instances={len(suite.instances)} surface_cells={len(records)} "
            f"generic_surface_cells={generic}"
        )
        for instance in suite.instances:
            scoring = (
                f"validator={instance.validator['kind']}"
                if instance.validator
                else f"rubric={instance.rubric['rubric_id']}"
            )
            print(
                f"  instance={instance.instance_id} task={instance.task_id} "
                f"repository={instance.repository} references={len(instance.references)} {scoring}"
            )
        if args.surfaces:
            for record in records:
                print(
                    f"    surface instance={record['instance_id']} "
                    f"provider={record['provider_id']} surface={record['surface_id']} "
                    f"generic={record['generic_surface']} reason={record['downgrade_reason']}"
                )
    return 0


def _verify_domain_ground_truth(args: argparse.Namespace) -> int:
    """Re-resolve a suite's ground truth against the live GitHub API.

    Skip-safe by default: the offline gate is `validate-domain-suite`, and a
    contributor without network access must not see a red check for it.
    """
    if os.environ.get("SEW_GROUND_TRUTH_LIVE") != "1":
        print("ground_truth_verification=skipped reason=SEW_GROUND_TRUTH_LIVE!=1")
        return 0
    suite = load_domain_suite(args.domain, module_root())
    checks = verify_ground_truth(
        suite,
        token=os.environ.get("SEW_GROUND_TRUTH_TOKEN") or os.environ.get("GH_TOKEN"),
        timeout_seconds=args.timeout_seconds,
    )
    for check in checks:
        status = "resolved" if check.resolved else "unresolved"
        print(
            f"{status} instance={check.instance_id} role={check.role} "
            f"detail={check.detail} url={check.url}"
        )
    unresolved = [check for check in checks if not check.resolved]
    print(f"ground_truth_checks={len(checks)} unresolved={len(unresolved)}")
    return 1 if unresolved else 0


def _run_fixture_harnesses(args: argparse.Namespace) -> int:
    output_root = (
        Path(args.output_root) if args.output_root else default_state_root() / "runs"
    )
    results = run_acceptance_fixture_matrix(
        output_root,
        task_id=args.task_id,
        provider_id=args.external_provider,
    )
    for result in results:
        print(
            f"run={result.run_id} status={result.status} "
            f"bundle={result.bundle_dir / result.evidence_bundle_ref} "
            f"tokens={result.token_accounting_source}"
        )
    return 0


def _run_live_harness(args: argparse.Namespace) -> int:
    from .oss import cell_plan, require_enabled, valid_model_id
    from .host import HostUnavailable

    if args.claude_broker_provider:
        _claude_provider_auth(args, [args.harness])
    if args.model_id and not valid_model_id(args.model_id):
        raise HostUnavailable("model must be an explicit, safe model identifier")
    require_enabled(args.harness, args.model_id)
    if args.dry_run:
        print(
            cell_plan(
                args.harness, args.model_id, args.arm, requested_auth=args.harness_auth
            )
        )
        return 0
    if args.harness not in harness_registry.ids(live=True):
        raise HostUnavailable(f"{args.harness} live adapter is not installed")
    exposure = None
    if args.arm not in {"native", "no-search"}:
        if not args.provider_mcp_config:
            raise HostUnavailable("provider arm requires --provider-mcp-config")
        from .arms import PROVIDER_SERVER_NAMES
        from .harness import ProviderExposure

        exposure = ProviderExposure(
            provider_id=args.arm,
            tool_name="web_search",
            mcp_server_name=PROVIDER_SERVER_NAMES[args.arm],
            mcp_server_config=json.loads(Path(args.provider_mcp_config).read_text()),
        )
    output_root = (
        Path(args.output_root) if args.output_root else default_state_root() / "live"
    )
    result = run_harness(
        HarnessRunConfig(
            harness_id=args.harness,
            provider_id=args.arm,
            external_provider=exposure,
            native_search_available=args.arm == "native",
            task_id=args.task_id,
            mode="live",
            prompt_text=args.prompt_text,
            model_id=args.model_id,
            timeout_seconds=args.timeout_seconds,
            boot_timeout_seconds=args.boot_timeout_seconds,
            max_total_tokens=args.max_total_tokens,
            harness_auth=args.harness_auth,
            claude_broker_provider=args.claude_broker_provider,
        ),
        output_root,
    )
    print(
        f"run={result.run_id} status={result.status} "
        f"category={result.failure_category or '-'} "
        f"bundle={result.bundle_dir / result.evidence_bundle_ref} "
        f"tokens={result.token_accounting_source}"
    )
    return 0 if result.status == "succeeded" else 1


def _evaluate_fixture(args: argparse.Namespace) -> int:
    root = module_root()
    run_dir = Path(args.run_dir)
    task_id = str(args.task_id)
    data = load_evaluation_input(run_dir, root / "tasks" / task_id)
    record = evaluate_run(data)
    print(json.dumps(record, indent=2, sort_keys=True))
    return 0


def _pi_fixture(args: argparse.Namespace) -> int:
    driver = PiHarnessDriver.from_config()
    profile_ids = args.profile or None
    results = driver.run_lighthouse_fixture(
        Path(args.output_root),
        profile_ids=profile_ids,
        provider_id=args.provider,
    )
    print(f"pi_fixture_runs={len(results)} output_root={args.output_root}")
    for result in results:
        print(f"run={result.run_id} status={result.status} dir={result.run_dir}")
    return 0


def _pi_live_smoke(args: argparse.Namespace) -> int:
    driver = PiHarnessDriver.from_config()
    result = driver.run_live_smoke(
        Path(args.output_root),
        profile_id=args.profile,
        provider_id=args.provider,
        task_id=args.task,
    )
    print(f"pi_live_smoke={result.status} reason={result.reason}")
    if result.run_dir is not None:
        print(f"dir={result.run_dir}")
    return 0


def _runner_budgets(args: argparse.Namespace) -> OperatorBudgets | None:
    values = (
        args.max_provider_calls,
        args.max_provider_result_chars,
        args.max_total_tokens,
        args.max_wall_clock_seconds,
    )
    if all(value is None for value in values):
        return None
    if any(value is None for value in values):
        raise RunnerError("operator budgets require all four --max-* options")
    return OperatorBudgets(
        max_provider_calls=args.max_provider_calls,
        max_provider_result_chars=args.max_provider_result_chars,
        max_total_tokens=args.max_total_tokens,
        max_wall_clock_seconds=args.max_wall_clock_seconds,
    )


def _run_suite(args: argparse.Namespace) -> int:
    live_executor = None
    if args.mode == "live":
        provider_exposures = (
            load_provider_exposures(Path(args.provider_mcp_config))
            if args.provider_mcp_config
            else None
        )
        selected_auth = broker_auth.auth_source(args.harness_auth)
        print(
            f"harness auth source: {selected_auth} "
            f"({'explicit' if args.harness_auth else 'auto-selected'})",
            file=sys.stderr,
        )
        if not args.dry_run:
            live_executor = LiveCellExecutor(
                provider_exposures=provider_exposures,
                harness_auth=selected_auth,
            )
    runner = SuiteRunner(
        state_root=Path(args.state_root) if args.state_root else None,
        live_executor=live_executor,
    )
    if args.dry_run:
        result = runner.dry_run(
            args.suite, repetitions=args.repetitions, seed=args.seed, mode=args.mode
        )
    else:
        result = runner.run(
            args.suite,
            mode=args.mode,
            repetitions=args.repetitions,
            seed=args.seed,
            run_id=args.run_id,
            resume=not args.no_resume,
            max_cells=args.max_cells,
            operator_budgets=_runner_budgets(args),
        )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def _report(args: argparse.Namespace) -> int:
    run_root = Path(args.run_root)
    artifacts = generate_report(run_root)
    print(
        json.dumps(
            {
                "json_report": str(artifacts.json_path),
                "markdown_report": str(artifacts.markdown_path),
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _bakeoff_report(args: argparse.Namespace) -> int:
    artifacts = generate_bakeoff_report(
        Path(args.run_root),
        output_dir=Path(args.output_dir) if args.output_dir else None,
        price_table_path=Path(args.price_table) if args.price_table else None,
    )
    print(
        json.dumps(
            {
                "json_report": str(artifacts.json_path),
                "markdown_report": str(artifacts.markdown_path),
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _bakeoff_grade(args: argparse.Namespace) -> int:
    target = Path(args.run_dir).expanduser().resolve()
    if (target / "run.json").is_file():
        run_dirs = [target]
        suite_root = next(
            (
                parent
                for parent in target.parents
                if (parent / "runner-state.json").is_file()
            ),
            None,
        )
    elif (target / "runner-state.json").is_file():
        suite_root = target
        index = json.loads((target / "run-index.json").read_text())
        run_dirs = sorted(
            {
                (
                    Path(entry["run_dir"])
                    if Path(entry["run_dir"]).is_absolute()
                    else target / entry["run_dir"]
                ).resolve()
                for entry in index
                if isinstance(entry.get("run_dir"), str)
            }
        )
    else:
        raise SchemaError("grade expects a run directory or suite run directory")
    if suite_root is not None and any(
        (suite_root / "publication").glob("*/bundle-manifest.json")
    ):
        raise SchemaError(
            "this suite already has a hashed WSB bundle; bundles are never overwritten, so "
            "remove the publication bundle first, grade, then rebuild it with "
            "`sew bakeoff bundle <suite-run-dir>`"
        )
    if not args.dry_run and os.environ.get(LIVE_ENV) != "1":
        raise SchemaError(f"grading spawns a live judge; set {LIVE_ENV}=1")
    judges = []
    roles = ("judge", "second-judge")
    classes = getattr(args, "worker_classes", {})
    selected_auth = (
        broker_auth.auth_source(args.harness_auth)
        if any(
            getattr(args, role.replace("-", "_") + "_harness")
            for role in roles
            if role not in classes
        )
        else None
    )
    if selected_auth:
        print(
            f"harness auth source: {selected_auth} "
            f"({'explicit' if args.harness_auth else 'auto-selected'})",
            file=sys.stderr,
        )
    for role in roles:
        key = role.replace("-", "_")
        harness, model = getattr(args, key + "_harness"), getattr(args, key + "_model")
        options = dict(
            timeout_seconds=args.judge_timeout_seconds,
            max_total_tokens=args.judge_max_tokens,
        )
        transport = (
            _single_worker_transport(args, role, model, **options)
            if not args.dry_run
            else None
        )
        if transport is not None:
            judges.append(
                Judge(
                    f"{transport.harness_id}:{transport.model_id}:{len(judges) + 1}:{transport.worker_class}",
                    transport,
                )
            )
        elif harness:
            transport = HarnessJudgeTransport(
                harness, model, harness_auth=selected_auth, **options
            )
            judges.append(
                Judge(f"{harness}:{model or 'default'}:{len(judges) + 1}", transport)
            )
    unreadable = 0
    for run_dir in run_dirs:
        try:
            row = grade_run(
                run_dir,
                judges=judges,
                regrade=args.regrade,
                dry_run=args.dry_run,
                wheelhouse=getattr(args, "wheelhouse", None),
            )
        except (OSError, SchemaError, ValueError, KeyError, TypeError) as exc:
            # A damaged cell cannot carry a valid evaluation record (it may have no
            # run id), so report it and keep grading the rest of the batch.
            unreadable += 1
            print(
                f"{run_dir} - unreadable {type(exc).__name__}: {exc}", file=sys.stderr
            )
            continue
        print("{run_id} {task_id} {grader} {outcome}".format(**row))
    return 1 if unreadable else 0


def _bakeoff_bundle(args: argparse.Namespace) -> int:
    artifacts = assemble_bundle(
        Path(args.run_root),
        output_dir=Path(args.output_dir) if args.output_dir else None,
        include_raw_transcripts=args.include_raw_transcripts,
        price_table_path=Path(args.price_table) if args.price_table else None,
        archive=not args.no_archive,
    )
    print(
        json.dumps(
            {
                "bundle_dir": str(artifacts.bundle_dir),
                "archive": str(artifacts.archive_path)
                if artifacts.archive_path
                else None,
                "published_report": str(artifacts.published_report),
                "redaction_report": str(artifacts.redaction_report),
                "json_report": str(artifacts.report_json),
                "markdown_report": str(artifacts.report_markdown),
                "redacted_fields": artifacts.redacted_fields,
                "raw_transcripts_included": artifacts.raw_transcripts_included,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _bakeoff_verify(args: argparse.Namespace) -> int:
    result = verify_bundle(Path(args.bundle_dir))
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


def _bakeoff_explain(args: argparse.Namespace) -> int:
    explain = explain_task(
        resolve_run(args.run),
        args.task,
        price_table_path=Path(args.price_table) if args.price_table else None,
    )
    print(render_task_explain(explain), end="")
    return 0


def _domain_report(args: argparse.Namespace) -> int:
    json_path, markdown_path = generate_domain_report(
        Path(args.run), Path(args.output_dir) if args.output_dir else None
    )
    print(
        json.dumps(
            {"json_report": str(json_path), "markdown_report": str(markdown_path)}
        )
    )
    return 0


def _domain_explain(args: argparse.Namespace) -> int:
    report_path = Path(args.report)
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DomainReportError(
            f"cannot read domain report {report_path}: {exc}"
        ) from exc
    print(explain_hypothesis(report, args.hypothesis), end="")
    return 0


def _retrieval(args: argparse.Namespace) -> int:
    output_root = (
        Path(args.output_root)
        if args.output_root
        else default_state_root() / "retrieval"
    )
    report = run_lane(
        output_root,
        config=args.config,
        repetitions=args.repetitions,
        providers=tuple(args.provider) if args.provider else RETRIEVAL_PROVIDERS,
        query_ids=args.query or None,
        timeout_seconds=args.timeout_seconds,
        max_cells=args.max_cells,
        progress=not args.quiet,
        pace_seconds=args.pace_seconds,
    )
    print(
        json.dumps(
            {
                k: report[k]
                for k in (
                    "run_id",
                    "run_dir",
                    "total_cells",
                    "suspect_ground_truth",
                    "by_provider",
                )
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _agent(args: argparse.Namespace) -> int:
    output_root = (
        Path(args.output_root) if args.output_root else default_state_root() / "agent"
    )
    report = run_agent_lane(
        output_root,
        tier=args.tier,
        repetitions=args.repetitions,
        arms=tuple(args.arm) if args.arm else AGENT_ARMS + (CONTROL_ARM,),
        task_ids=args.task or None,
        timeout_seconds=args.timeout_seconds,
        max_cells=args.max_cells,
        progress=not args.quiet,
    )
    print(
        json.dumps(
            {
                k: report[k]
                for k in (
                    "run_id",
                    "run_dir",
                    "total_cells",
                    "suspect_ground_truth",
                    "by_arm",
                )
            },
            indent=2,
            sort_keys=True,
            default=str,
        )
    )
    return 0


def _add_worker_class_flags(parser, *roles, swaps=False):
    parser.set_defaults(worker_class_roles=roles)
    for role in roles:
        parser.add_argument(
            f"--{role}-worker-class",
            metavar="A[,B,...]",
            help=f"ordered worker classes (or SEW_{role.upper().replace('-', '_')}_WORKER_CLASS)",
        )
    if swaps:
        parser.add_argument(
            "--allow-model-change", action="append", choices=roles, default=[]
        )
        parser.add_argument("--model-change-reason", metavar="TEXT")


def _default_local_grading_harnesses(args, roles):
    for role in roles:
        if getattr(args, f"{role}_harness") is None:
            setattr(args, f"{role}_harness", CLAUDE_CODE_SPEC.id)


def _worker_class_options(args):
    from .worker_classes import worker_class_sdk

    if (
        getattr(args, "insight_command", None) in {"grade", "regrade"}
        and args.kernel == "local"
    ):
        _default_local_grading_harnesses(args, args.worker_class_roles)

    classes = {}
    for role in getattr(args, "worker_class_roles", ()):
        attr = role.replace("-", "_") + "_worker_class"
        value = getattr(args, attr)
        if (
            getattr(args, "insight_command", None) == "run"
            and args.kernel == "local"
            and role in {CLAUDE_CODE_SPEC.id, CODEX_SPEC.id, GROK_SPEC.id}
        ):
            if value is not None:
                raise SchemaError(
                    f"--{role}-worker-class requires a Host or Command kernel"
                )
            continue
        source = None
        if value is None:
            source = "SEW_" + attr.upper()
            value = os.environ.get(source)
        if value is None:
            continue
        candidates = tuple(part.strip() for part in value.split(","))
        if not all(candidates):
            raise SchemaError(f"--{role}-worker-class requires non-empty class names")
        classes[role] = candidates
        if source:
            print(
                f"{role} worker classes from {source}: {', '.join(candidates)}",
                file=sys.stderr,
            )
    if classes and getattr(args, "kernel", "local") == "local":
        worker_class_sdk()
        legacy = getattr(args, "worker_class_roles", ())
        remaining = {
            getattr(args, role.replace("-", "_") + "_harness", None)
            for role in legacy
            if role not in classes
        }
        if "agreement" in legacy and "agreement" not in classes:
            remaining.add(
                args.agreement_judge
                or (
                    CODEX_SPEC.id
                    if args.judge_harness == CLAUDE_CODE_SPEC.id
                    else CLAUDE_CODE_SPEC.id
                )
            )
        for flag, harness in (
            ("claude_broker_provider", CLAUDE_CODE_SPEC.id),
            ("claude_token_pool", CLAUDE_CODE_SPEC.id),
            ("codex_broker_provider", CODEX_SPEC.id),
        ):
            if getattr(args, flag, None) and harness not in remaining:
                role_flags = ", ".join(f"--{role}-worker-class" for role in classes)
                raise SchemaError(
                    f"{role_flags} cannot be combined with --{flag.replace('_', '-')} for the same role"
                )
    allowed = set(getattr(args, "allow_model_change", ()))
    reason = getattr(args, "model_change_reason", None)
    if allowed - classes.keys():
        raise SchemaError(
            "--allow-model-change requires a worker class for each named role"
        )
    if (
        bool(allowed) != bool(reason and reason.strip())
        or reason is not None
        and not allowed
    ):
        raise SchemaError(
            "--allow-model-change and a non-empty --model-change-reason must be used together"
        )
    return classes


def _worker_role(args, role, model, *, required_harness=None, **options):
    from .worker_classes import WorkerClassRole

    candidates = getattr(args, "worker_classes", {}).get(role)
    if candidates is None:
        return None
    allowed = role in getattr(args, "allow_model_change", ())
    return WorkerClassRole(
        candidates,
        model,
        args.model_change_reason.strip() if allowed else None,
        options,
        required_harness=required_harness,
    )


def _single_worker_transport(args, role, model, *, preview=False, **options):
    import threading

    from .worker_classes import WorkerClassRouter

    config = _worker_role(args, role, model, **options)
    if config is None:
        return None
    consumer = "sew-" + args.func.__name__.strip("_").replace("_", "-")
    router = WorkerClassRouter(
        {role: config}, consumer, threading.RLock(), {}, lambda: None
    )
    if preview:
        return router.preview(role)
    binding = router.bind(role)
    name = binding["worker_class"]
    print(
        f"{role} worker class {name} ({binding['harness']}, {binding['model']})",
        file=sys.stderr,
    )

    def create():
        return router.transport(
            role, binding, HarnessJudgeTransport, stop_on_limit=True
        )

    transport = create()
    transport.new_worker_transport = create
    return transport


def _role_model(args, role):
    model = getattr(args, role.replace("-", "_") + "_model", None)
    if model and model.strip():
        return model.strip()
    if role in getattr(args, "worker_classes", {}):
        return None
    raise SchemaError(f"pin --{role}-model to a non-empty model id")


def _claude_provider_auth(args, harnesses):
    # The insight run's API-key choice applies to retrieval, not grading or writing.
    selected = broker_auth.auth_source(
        None if args.harness_auth == "api-key" else args.harness_auth
    )
    if args.claude_broker_provider and (
        selected != "broker" or CLAUDE_CODE_SPEC.id not in harnesses
    ):
        raise SchemaError("--claude-broker-provider requires broker auth and a claude-code harness")
    return selected


def _add_load_flags(parser):
    parser.add_argument(
        "--max-load",
        type=float,
        metavar="L",
        help="wait while the 1-minute load average is above L before each capture, "
        "judge call or arm (default: no limit)",
    )
    parser.add_argument(
        "--load-wait-seconds",
        type=float,
        default=load_gate.DEFAULT_WAIT_SECONDS,
        metavar="S",
        help="longest one wait for --max-load, then go ahead (default: %(default)g)",
    )


def _gated(handler):
    """Run a command with the optional host-load limit installed."""

    @functools.wraps(handler)
    def run(args):
        try:
            load_gate.validate(args.max_load, args.load_wait_seconds)
        except ValueError as exc:
            raise SchemaError(str(exc)) from None
        with load_gate.installed(args.max_load, args.load_wait_seconds):
            return handler(args)

    return run


def _persona_set_validate(args):
    from .persona.catalog import load_set

    study = load_set(args.set)
    print(
        f"Set {study.set_id} is valid "
        f"({len(study.personas)} personas, {len(study.panel)} panel creators, "
        f"{len(study.target_orgs)} target orgs, {study.opted_out_count} opted out)"
    )
    return 0


def _persona_init(args):
    from .persona.research import init_persona

    init_persona(args.path)
    print(f"Wrote {args.path}")
    return 0


def _persona_research(args):
    from .persona.research import DEFAULT_MODEL, research
    from .persona.run import load_tools

    result = research(
        args.persona,
        args.out,
        max_usd=args.max_usd,
        recipe_path=args.recipe,
        extractor_model=args.extractor_model or DEFAULT_MODEL,
        tools=load_tools(args.firecrawl_tools),
        optout_path=args.optout,
    )
    print(
        f"Wrote {result['directory']} (${result['committed_usd']} committed of ${result['cap_usd']})"
    )
    return 0


def _persona_remeasure(args):
    from .persona.remeasure import remeasure
    from .persona.research import DEFAULT_MODEL

    result = remeasure(
        args.pack,
        baseline_path=args.baseline,
        baseline_posts_path=args.baseline_posts,
        max_usd=args.max_usd,
        extractor_model=args.extractor_model or DEFAULT_MODEL,
        tools_path=args.firecrawl_tools,
        optout_path=args.optout,
    )
    print(
        f"Wrote {result['directory']} "
        f"({result['observed']} voices with current metrics, {result['missing']} missing metrics)"
    )
    return 0


def _persona_truth_capture(args):
    from .persona.capture import capture_truth
    from .persona.catalog import load_set

    study = load_set(args.set)
    run_dir = (
        Path(args.run_dir)
        if args.run_dir
        else default_state_root() / "persona" / "runs" / study.set_id
    )
    result = capture_truth(
        study, run_dir, max_usd=args.max_usd, x_request_max_usd=args.x_request_max_usd
    )
    print(f"Wrote {result.path} ({result.first_party} first_party, {result.public_page} public_page)")
    if result.skipped_billable:
        print(f"Skipped {result.skipped_billable} billable attempts without a fitting cost bound")
    return 0


def _persona_run(args):
    from .persona.catalog import load_set
    from .persona.run import load_tools, plan_run, read_json, run, study_dir

    if not args.dry_run:
        if args.questions:
            raise SchemaError("--questions is for dry-run inspection")
        if os.environ.get(LIVE_ENV) != "1":
            raise SchemaError(
                f"a persona run makes paid calls; set {LIVE_ENV}=1 (or use --dry-run)"
            )
    study = load_set(args.set)
    model_id = _role_model(args, "extractor")
    worker = _single_worker_transport(
        args,
        "extractor",
        model_id,
        preview=args.dry_run,
        required_harness=CLAUDE_CODE_SPEC.id,
        contract="json",
        timeout_seconds=args.judge_timeout_seconds,
        retry_non_json=False,
        subscription_only=True,
    )
    worker_class = None
    if worker and args.dry_run:
        args.extractor_harness = worker["harness"]
        args.extractor_model = worker["model"]
        worker_class = worker["worker_class"]
    elif worker:
        args.extractor_harness = worker.harness_id
        args.extractor_model = worker.model_id
        worker_class = worker.worker_class
    if not args.extractor_harness and (
        args.harness_auth or args.claude_broker_provider
    ):
        raise SchemaError(
            "--harness-auth and --claude-broker-provider need --extractor-harness"
        )
    auth = None
    if args.extractor_harness:
        if (
            not math.isfinite(args.judge_timeout_seconds)
            or args.judge_timeout_seconds <= 0
        ):
            raise SchemaError(
                "--judge-timeout-seconds must be finite and strictly positive"
            )
        auth = (
            "broker"
            if worker
            else _claude_provider_auth(args, [args.extractor_harness])
        )
    plan = plan_run(
        study,
        study_dir(study, args.run_dir),
        recipe_path=args.recipe,
        extractor_model=args.extractor_model,
        extractor_harness=args.extractor_harness,
        harness_auth=auth,
        claude_broker_provider=args.claude_broker_provider,
        worker_class=worker_class,
        max_usd=args.max_usd,
        arm_max_usd=args.arm_max_usd,
        x_request_max_usd=args.x_request_max_usd,
        firecrawl_tools=load_tools(args.firecrawl_tools),
        questions=args.questions.split(",") if args.questions else None,
        workers=args.workers,
    )
    if args.dry_run:
        print(
            json.dumps(
                {**plan.view, "effect": "No calls made. Nothing written."}, indent=2
            )
        )
        return 0
    approved = None
    if args.approved_plan:
        document = read_json(args.approved_plan)
        if not isinstance(document, dict) or not isinstance(
            document.get("approval"), dict
        ):
            raise SchemaError("invalid persona approval file")
        approved = document["approval"]
    factory = None
    if args.extractor_harness:

        def factory(harness, model):
            return worker or HarnessJudgeTransport(
                harness_id=harness,
                model_id=model,
                contract="json",
                harness_auth=auth,
                claude_broker_provider=args.claude_broker_provider,
                timeout_seconds=args.judge_timeout_seconds,
                retry_non_json=False,
                subscription_only=True,
            )

    print(
        json.dumps(
            run(plan, approved=approved, harness_transport=factory), indent=2
        )
    )
    return 0


def _persona_grade(args):
    from .persona.catalog import load_set
    from .persona.grade import grade_run
    from .persona.run import study_dir

    if os.environ.get(LIVE_ENV) != "1":
        raise SchemaError(f"persona grading can make paid calls; set {LIVE_ENV}=1")
    if not math.isfinite(args.judge_timeout_seconds) or args.judge_timeout_seconds <= 0:
        raise SchemaError("--judge-timeout-seconds must be finite and strictly positive")
    study = load_set(args.set)
    directory = study_dir(study, args.run_dir)
    workers = {
        role: worker
        for role in ("extractor", "judge")
        if (
            worker := _single_worker_transport(
                args,
                role,
                getattr(args, role + "_model"),
                contract="json",
                timeout_seconds=args.judge_timeout_seconds,
                retry_non_json=False,
                subscription_only=True,
            )
        )
    }
    legacy_harnesses = [
        getattr(args, role + "_harness")
        for role in ("extractor", "judge")
        if role not in workers
    ]
    for role, worker in workers.items():
        setattr(args, role + "_harness", worker.harness_id)
        setattr(args, role + "_model", worker.model_id)
    harnesses = [h for h in legacy_harnesses if h]
    if not (harnesses or workers) and (
        args.harness_auth or args.claude_broker_provider or args.extractor_model
    ):
        raise SchemaError(
            "--harness-auth, --claude-broker-provider and --extractor-model "
            "need --extractor-harness or --judge-harness"
        )
    factory = None
    if harnesses:
        # The provider targets Claude alone, even when the other role uses Codex.
        auth = _claude_provider_auth(
            args, [CLAUDE_CODE_SPEC.id] if CLAUDE_CODE_SPEC.id in harnesses else harnesses
        )

        def factory(harness, model):
            return HarnessJudgeTransport(
                harness_id=harness,
                model_id=model,
                contract="json",
                harness_auth=auth,
                claude_broker_provider=(
                    args.claude_broker_provider if harness == CLAUDE_CODE_SPEC.id else None
                ),
                timeout_seconds=args.judge_timeout_seconds,
                retry_non_json=False,
                subscription_only=True,
            )

    capture = {}
    result = grade_run(
        study,
        directory,
        max_usd=args.max_usd,
        seed=args.seed,
        judge_model=args.judge_model,
        judge_harness=args.judge_harness,
        extractor_harness=args.extractor_harness,
        extractor_model=args.extractor_model,
        harness_transport=factory,
        **({"role_transports": workers} if workers else {}),
        capture_report=capture,
    )
    ungraded = sum(cell["status"] == "ungraded" for cell in result["cells"])
    print(f"Wrote {directory / 'grading' / 'grading.json'} ({ungraded} ungraded cells)")
    print("Capture summary: " + json.dumps(capture, sort_keys=True))
    return 0


def _persona_report(args):
    from .persona.report import write_report

    print(write_report(args.run_dir, optout_path=args.optout))
    return 0


def _persona_publish(args):
    from .persona.publish import publish

    print(publish(args.run_dir, args.to, optout_path=args.optout, replace=args.replace))
    return 0


def _persona_import(args):
    from .persona.catalog import load_set
    from .persona.importer import import_arm
    from .persona.run import study_dir

    study = load_set(args.set)
    result = import_arm(
        study,
        study_dir(study, args.run_dir),
        arm_name=args.arm,
        records_path=args.records,
    )
    print(json.dumps(result, indent=2))
    return 0


def _topic_init(args):
    from .topic.template import init_topic

    print(f"Wrote {init_topic(args.topic)}")
    return 0


def _topic_validate(args):
    from .topic.catalog import load_topic
    from .topic.guards import private_path

    if load_topic(args.topic).visibility == "private":
        private_path(args.topic)
    print("Topic file is valid")
    return 0


def _topic_expand(args):
    from .topic.expansion import expand_topic

    model_id = _role_model(args, "extractor")
    model = _single_worker_transport(args, "extractor", model_id, contract="json")
    if model is None:
        model = HarnessJudgeTransport(
            harness_id=args.extractor_harness, model_id=model_id, contract="json"
        )
    model_id = model.model_id
    output = expand_topic(args.topic, model=model, model_id=model_id, out=args.out)
    print(f"Wrote {output}")
    return 0


def _topic_freeze(args):
    from .topic.freeze import freeze_topic

    print(f"Wrote {freeze_topic(args.topic, reviewed=args.reviewed)}")
    return 0


def _topic_run(args):
    from .topic.run import plan_topic_run, release_topic_hold, topic_dry_run

    def ids(value):
        return (
            None
            if value is None
            else [part.strip() for part in value.split(",") if part.strip()]
        )

    model_id = _role_model(args, "extractor")
    preview = args.dry_run or args.release_confirmed_hold is not None
    if not preview and os.environ.get(LIVE_ENV) != "1":
        raise SchemaError(
            f"a topic run makes paid provider calls. Set {LIVE_ENV}=1 or use --dry-run"
        )
    worker = _single_worker_transport(
        args, "extractor", model_id,
        preview=preview, contract="json", retry_non_json=False,
    )
    if worker:
        model_id = worker["model"] if preview else worker.model_id
    plan = plan_topic_run(
        args.topic,
        extractor_model=model_id,
        run_id=args.run,
        clusters=ids(args.clusters),
        questions=ids(args.questions),
        max_usd=args.max_usd,
        max_model_calls=args.max_model_calls,
        state_root=args.state_root,
        expect_topic_digest=args.expect_topic_digest,
        expect_set_digest=args.expect_set_digest,
        overlay_digest=args.overlay_digest,
    )
    if args.release_confirmed_hold is not None:
        if not args.run or args.dry_run:
            raise SchemaError("--release-confirmed-hold requires --run without --dry-run")
        print(json.dumps(release_topic_hold(plan, args.release_confirmed_hold), indent=2))
        return 0
    if args.dry_run:
        print(json.dumps(topic_dry_run(plan), indent=2, sort_keys=True))
        return 0
    return _execute_topic_plan(args, plan, worker)


def _execute_topic_plan(args, plan, worker=None):
    from .topic.run import execute_topic_run

    if os.environ.get(LIVE_ENV) != "1":
        raise SchemaError(
            f"a topic run makes paid provider calls. Set {LIVE_ENV}=1 or use --dry-run"
        )

    worker = worker or _single_worker_transport(
        args,
        "extractor",
        plan["extractor_model"],
        contract="json",
        retry_non_json=False,
    )

    def writer():
        return worker or HarnessJudgeTransport(
            harness_id=args.extractor_harness,
            model_id=plan["extractor_model"],
            contract="json",
            harness_auth=_claude_provider_auth(args, [args.extractor_harness]),
            claude_broker_provider=args.claude_broker_provider,
            retry_non_json=False,  # The topic runner counts and limits every attempt.
        )

    print(json.dumps(execute_topic_run(plan, writer=writer), indent=2, sort_keys=True))
    return 0


def _topic_refresh(args):
    from .topic.grade import resolve_topic_run
    from .topic.refresh import plan_topic_refresh
    from .topic.run import topic_dry_run

    plan = plan_topic_refresh(
        resolve_topic_run(args.run, args.state_root),
        all_questions=args.all,
        overlay_digest=args.overlay_digest,
        topic_path=args.topic,
        state_root=args.state_root,
    )
    if plan is None:
        print("No questions past freshness. Use --all to refresh the full frozen set.")
        return 0
    if args.dry_run:
        preview = topic_dry_run(plan)
        preview["run_id_provisional"] = True
        print(json.dumps(preview, indent=2, sort_keys=True))
        return 0
    return _execute_topic_plan(args, plan)


def _topic_diff(args):
    from .topic.catalog import TopicError
    from .topic.diff import diff_topic_runs
    from .topic.grade import resolve_topic_run

    if len(args.run) != 2:
        raise TopicError("diff requires exactly two --run arguments")
    first, second = (resolve_topic_run(run, args.state_root) for run in args.run)
    _, paths = diff_topic_runs(first, second)
    print(f"Wrote {paths[0]} and {paths[1]}")
    return 0


def _topic_export(args):
    from .topic.kb_export import export_kb

    paths = export_kb(
        args.run,
        args.out,
        schema=args.schema,
        merge=args.merge,
        state_root=args.state_root,
    )
    print(f"Exported {len(paths)} knowledge-base pages")
    return 0


def _topic_workers(args, extractor_model, judge_model):
    return {
        role: worker
        for role, model in (("extractor", extractor_model), ("judge", judge_model))
        if (
            worker := _single_worker_transport(
                args,
                role,
                model,
                contract="json",
                timeout_seconds=args.judge_timeout_seconds,
                retry_non_json=False,
            )
        )
    }


def _topic_model_factories(args, extractor_model, judge_model, workers=None):
    workers = workers or {}
    legacy = [
        getattr(args, role + "_harness")
        for role in ("extractor", "judge")
        if role not in workers
    ]
    auth = _claude_provider_auth(args, legacy) if legacy else None

    def transport(harness, model):
        return lambda: HarnessJudgeTransport(
            harness_id=harness,
            model_id=model,
            contract="json",
            harness_auth=auth,
            claude_broker_provider=(
                args.claude_broker_provider if harness == CLAUDE_CODE_SPEC.id else None
            ),
            timeout_seconds=args.judge_timeout_seconds,
            retry_non_json=False,
        )

    return (
        workers["extractor"].new_worker_transport
        if "extractor" in workers
        else transport(args.extractor_harness, extractor_model),
        workers["judge"].new_worker_transport
        if "judge" in workers
        else transport(args.judge_harness, judge_model),
    )


def _topic_grade(args):
    from .insight.run import read_json
    from .topic.grade import grade_topic_run, resolve_topic_run

    extractor_model = _role_model(args, "extractor")
    judge_model = _role_model(args, "judge")
    run_dir = resolve_topic_run(args.run, args.state_root)
    if os.environ.get(LIVE_ENV) != "1":
        raise SchemaError(
            f"topic grading spawns live extractor and judge models. Set {LIVE_ENV}=1"
        )
    if extractor_model is None:
        extractor_model = read_json(run_dir / "manifest.json")["extractor_model"]
    workers = _topic_workers(args, extractor_model, judge_model)
    if "extractor" in workers:
        extractor_model = workers["extractor"].model_id
    extractor, judge = _topic_model_factories(
        args, extractor_model, judge_model, workers
    )
    summary = grade_topic_run(
        run_dir,
        extractor=extractor,
        judge=judge,
        extractor_model=extractor_model,
        seed=args.seed,
        workers=args.workers,
        max_model_calls=args.max_model_calls,
        state_root=args.state_root,
    )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 1 if summary["errors"] else 0


def _topic_brief(args):
    from .insight.run import read_json
    from .topic.brief import brief_model_ids, brief_topic_run
    from .topic.grade import resolve_topic_run

    extractor_model, judge_model = (
        _role_model(args, "extractor"),
        _role_model(args, "judge"),
    )
    run_dir = resolve_topic_run(args.run, args.state_root)
    if extractor_model is None:
        extractor_model = read_json(run_dir / "manifest.json")["extractor_model"]
    live = os.environ.get(LIVE_ENV) == "1"
    workers = _topic_workers(args, extractor_model, judge_model) if live else {}
    if not live:
        if identity := _single_worker_transport(
            args, "extractor", extractor_model, preview=True
        ):
            extractor_model = identity["model"]
        if identity := _single_worker_transport(
            args, "judge", judge_model, preview=True
        ):
            judge_model = identity["model"]
    extractor_model, judge_model = brief_model_ids(
        workers["extractor"].model_id if "extractor" in workers else extractor_model,
        workers["judge"].model_id if "judge" in workers else judge_model,
    )

    def model(role):
        if not live:
            raise SchemaError(f"topic briefing spawns live models. Set {LIVE_ENV}=1")
        return _topic_model_factories(args, extractor_model, judge_model, workers)[
            role
        ]()

    brief = brief_topic_run(
        run_dir,
        extractor=lambda: model(0),
        judge=lambda: model(1),
        extractor_model=extractor_model,
        judge_model=judge_model,
        max_model_calls=args.max_model_calls,
        out=args.out,
        style=args.style,
        attempts=args.attempts,
        keep_rejected=args.keep_rejected,
        questions=(
            [part.strip() for part in args.questions.split(",") if part.strip()]
            if args.questions is not None
            else None
        ),
    )
    unanswered = sum(q["strength"] == "unanswered" for q in brief["questions"])
    print(
        f"Wrote brief for {len(brief['questions'])} questions ({unanswered} unanswered)"
    )
    if args.style == "playbook":
        print("Wrote PLAYBOOK.md, playbook.html and playbook.json beside the brief")
    return 0


def _add_insight_lock_flag(parser):
    from .insight.run import DEFAULT_LOCK_WAIT_SECONDS

    parser.add_argument(
        "--lock-wait-seconds",
        type=float,
        default=DEFAULT_LOCK_WAIT_SECONDS,
        help="wait for busy run or set locks for up to this many seconds "
        "(default: %(default)s, 0 fails immediately)",
    )


def _insight_run(args):
    from .insight.catalog import load_set
    from .insight.collection_units import CollectionKernel
    from .insight.run import (
        default_run_id,
        dry_run_view,
        plan_run,
        run_locks,
        runs_root,
        read_json,
    )
    from .kernel import CommandKernel, HostKernel, KernelError

    if args.kernel != "command" and args.kernel_command is not None:
        raise SchemaError("--kernel-command requires --kernel command")
    if args.kernel == "command" and not args.kernel_command:
        raise SchemaError("--kernel command requires --kernel-command")

    iset = load_set(args.set)
    arms = [a for value in args.arm or [] for a in value.split(",") if a]
    questions = [q for q in (args.questions or "").split(",") if q]
    state_root = Path(args.state_root) if args.state_root else None
    run_id = args.run or default_run_id(iset.set_id, datetime.now(UTC).date())

    worker = None
    run_dir = runs_root(state_root) / run_id
    extractor_model = args.extractor_model

    def plan():
        return plan_run(
            iset,
            arms=arms or None,
            question_ids=questions or None,
            max_usd=args.max_usd,
            arm_max_usd=args.arm_max_usd,
            arm_cap_multiplier=args.arm_cap_multiplier,
            max_model_calls=args.max_model_calls,
            run_id=run_id,
            state_root=state_root,
            extractor_model=extractor_model,
            profile_dir=args.profile_dir,
            baseline_profile_dir=args.baseline_profile_dir,
            harness_auth=args.harness_auth,
        )

    if args.dry_run:
        print(json.dumps(dry_run_view(plan()), indent=2, sort_keys=True))
        return 0
    if os.environ.get(LIVE_ENV) != "1":
        raise SchemaError(
            f"an insight run makes paid provider calls; set {LIVE_ENV}=1 (or --dry-run)"
        )
    with run_locks(run_dir, iset.set_id, wait_seconds=args.lock_wait_seconds):
        if args.kernel == "local" and "extractor" in getattr(
            args, "worker_classes", {}
        ):
            manifest_path = run_dir / "manifest.json"
            saved_model = (
                read_json(manifest_path).get("extractor_model")
                if manifest_path.is_file()
                else None
            )
            worker = _single_worker_transport(
                args,
                "extractor",
                extractor_model or saved_model,
                contract="json",
                retry_non_json=False,
            )
            if worker is not None:
                extractor_model = worker.model_id
        try:
            collection_kernel = None
            if args.kernel != "local":
                kernel = (
                    HostKernel()
                    if args.kernel == "host"
                    else CommandKernel(args.kernel_command)
                )
                collection_kernel = CollectionKernel(
                    kernel, args.worker_classes, args.extractor_harness
                )
            result = _insight_run_locked(args, plan(), worker, collection_kernel)
        except KernelError as exc:
            raise SchemaError(
                f"Collection kernel request failed ({exc.code})"
            ) from None
    print(json.dumps(result, indent=2, sort_keys=True))
    return int("stopped" in result)


def _insight_run_locked(args, plan, worker=None, collection_kernel=None):
    from .insight.run import _execute_plan

    model_id = plan.get("extractor_model", args.extractor_model)
    if collection_kernel is not None and plan.get("followup_cells") and model_id:
        worker = _single_worker_transport(
            args, "extractor", model_id, contract="json", retry_non_json=False
        )
    needs_writer = (
        collection_kernel is None and plan["query_writer_questions"]
    ) or plan.get("followup_cells")
    selected_auth = (
        broker_auth.auth_source(
            None if args.harness_auth == "api-key" else args.harness_auth
        )
        if needs_writer and model_id and worker is None
        else None
    )
    claude_writer = (
        selected_auth == "broker" and args.extractor_harness == CLAUDE_CODE_SPEC.id
    )
    # A fully cached writer needs no auth discovery. Validate the flag against
    # the writer's harness, requested auth, and the profiles that could use it.
    cached_claude_writer = (
        not needs_writer
        and model_id
        and args.claude_broker_provider
        and args.extractor_harness == CLAUDE_CODE_SPEC.id
        and args.harness_auth in (None, "api-key", "broker")
        and any(
            profile.needs_writer or profile.followup
            for arm, profile in plan["profiles"].items()
            if arm not in plan.get("baseline", {})
        )
    )
    claude_arms = collection_kernel is None and any(
        mode == "broker" and plan["profiles"][arm].harness == CLAUDE_CODE_SPEC.id
        for arm, mode in plan["auth_modes"].items()
    )
    if args.claude_broker_provider and not (
        claude_writer or cached_claude_writer or claude_arms
    ):
        raise SchemaError(
            "--claude-broker-provider requires broker auth "
            "and at least one claude-code harness"
        )
    writer_provider = (
        broker_auth.require_claude_provider(args.claude_broker_provider)
        if claude_writer and needs_writer
        else None
    )

    def writer():
        return worker or HarnessJudgeTransport(
            harness_id=args.extractor_harness,
            model_id=model_id,
            contract="json",
            harness_auth=selected_auth,
            claude_broker_provider=writer_provider,
            retry_non_json=False,
        )

    return _execute_plan(
        plan,
        writer=writer if model_id else None,
        claude_broker_provider=args.claude_broker_provider,
        **({"collection_kernel": collection_kernel} if collection_kernel else {}),
    )


def _insight_reconcile(args):
    from .insight.run import reconcile_submission, resolve_run

    run_dir = resolve_run(args.run, Path(args.state_root) if args.state_root else None)
    receipt = reconcile_submission(run_dir, args.cell, args.actual_usd)
    print(json.dumps(receipt, indent=2, sort_keys=True))
    return 0


def _insight_grade(args):
    from .insight.grade import GradeAuthAbort, GradeUsageLimit
    from .insight.run import resolve_run, run_locks

    run_dir = resolve_run(
        args.run,
        Path(args.state_root) if args.state_root else None,
        allow_initializing=True,
    )
    if os.environ.get(LIVE_ENV) != "1":
        raise SchemaError(f"grading spawns live extractor and judge models; set {LIVE_ENV}=1")
    with run_locks(run_dir, None, wait_seconds=args.lock_wait_seconds) as deadline:
        try:
            summary = _insight_grade_locked(args, run_dir, deadline)
        except GradeAuthAbort as exc:
            message = str(exc)
            if args.insight_command == "regrade" and not args.resume:
                message += " Run the same command with --resume."
            print(f"sew: error: {message}", file=sys.stderr)
            return 3
        except GradeUsageLimit as exc:
            if args.insight_command == "regrade" and not args.resume and not exc.during_preflight:
                raise SchemaError(
                    f"{exc.stop_message} "
                    "Run the same command with --resume to resume the grade."
                ) from None
            raise
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 1 if summary["errors"] else 0


def _insight_grade_locked(args, run_dir, deadline):
    from .insight.grade import grade_run, grading_tree, regrade_run
    from .insight.run import read_json

    regrade = args.insight_command == "regrade"
    manifest = read_json(run_dir / "manifest.json")
    if regrade and manifest.get("topic"):
        raise SchemaError("topic runs use sew topic grade")
    pinned = manifest.get("extractor_model")
    if pinned and args.extractor_model not in (None, pinned):
        raise SchemaError(f"this run pinned extractor {pinned}; grade with the same model")
    args.extractor_model = args.extractor_model or pinned
    roles = {
        role: _worker_role(
            args,
            role,
            getattr(args, f"{role}_model"),
            contract="json",
            timeout_seconds=args.judge_timeout_seconds,
        )
        for role in ("extractor", "judge")
    }
    classes = {role: config for role, config in roles.items() if config is not None}
    action = regrade_run if regrade else grade_run
    if args.unit_size < 1:
        raise SchemaError("--unit-size must be positive")
    if args.kernel != "command" and args.kernel_command is not None:
        raise SchemaError("--kernel-command requires --kernel command")
    if args.kernel != "local":
        from .insight.grade_units import GradeKernel
        from .kernel import CommandKernel, HostKernel, KernelError

        if any(
            getattr(args, name)
            for name in (
                "harness_auth",
                "claude_broker_provider",
                "codex_broker_provider",
                "claude_token_pool",
                "account_switch_reason",
            )
        ):
            raise SchemaError("Kernel grading uses worker-class lists for model access")
        name = (args.out or f"grading-{args.extraction}") if regrade else "grading"
        method = grading_tree(run_dir, name, for_write=True) / "grading.json"
        saved_method = read_json(method) if method.is_file() else {}
        harnesses = {}
        for role, config in classes.items():
            request = saved_method.get("requests", {}).get(role, {})
            saved_role = saved_method.get("worker_class_roles", {}).get(role, {})
            saved_model = saved_role.get("model") or request.get("model")
            if saved_model == "harness default":
                saved_model = None
            model = config.model or saved_model
            harness = getattr(args, f"{role}_harness")
            if harness is None and model == saved_model:
                harness = request.get("harness")
            if args.kernel == "host" and (model is None or harness is None):
                preview = _single_worker_transport(args, role, model, preview=True)
                model = preview["model"]
                harness = harness or preview["harness"]
            if model is None:
                raise SchemaError(f"--kernel command requires --{role}-model")
            harnesses[role] = harness or CLAUDE_CODE_SPEC.id
            setattr(args, f"{role}_model", model)
            classes[role] = _worker_role(args, role, model)
        descriptors = {
            role: {
                "harness": harnesses[role],
                "model": getattr(args, f"{role}_model"),
                "kind": "HarnessJudgeTransport",
                "auth_source": None,
                "broker_provider": None,
            }
            for role in classes
        }
        try:
            kernel = (
                HostKernel()
                if args.kernel == "host"
                else CommandKernel(args.kernel_command or "")
            )
            return action(
                run_dir,
                extractor=None,
                judge=None,
                seed=args.seed,
                workers=args.workers,
                progress=lambda line: print(line, file=sys.stderr),
                extraction_version=args.extraction,
                extract_mode=args.extract_mode,
                max_model_calls=args.max_model_calls,
                lock_deadline=deadline,
                grade_kernel=GradeKernel(
                    kernel,
                    classes,
                    args.unit_size,
                    args.kernel == "host",
                    descriptors=(descriptors, descriptors),
                    call_timeout=args.judge_timeout_seconds,
                ),
                **({"out": args.out, "resume": args.resume} if regrade else {}),
            )
        except KernelError as exc:
            raise SchemaError(str(exc)) from None
    _default_local_grading_harnesses(args, roles)
    legacy = set(roles) - classes.keys()
    selected_auth, claude_provider, codex_provider, pool = (
        _insight_grading_auth(
            args, {getattr(args, f"{role}_harness") for role in legacy}
        )
        if legacy
        else (None, None, None, None)
    )
    if selected_auth == "broker" and any(
        not getattr(args, f"{role}_model") for role in legacy
    ):
        raise SchemaError(
            "broker grading requires pinned --extractor-model and --judge-model"
        )

    def transport(harness, model):
        return lambda: HarnessJudgeTransport(
            harness_id=harness,
            model_id=model,
            contract="json",
            harness_auth=selected_auth,
            claude_broker_provider=claude_provider
            if harness == CLAUDE_CODE_SPEC.id
            else None,
            codex_broker_provider=codex_provider if harness == CODEX_SPEC.id else None,
            timeout_seconds=args.judge_timeout_seconds,
        )

    return action(
        run_dir,
        extractor=transport(args.extractor_harness, args.extractor_model),
        judge=transport(args.judge_harness, args.judge_model),
        seed=args.seed,
        workers=args.workers,
        progress=None,
        extraction_version=args.extraction,
        extract_mode=args.extract_mode,
        max_model_calls=args.max_model_calls,
        auth_failure_threshold=args.auth_failure_threshold,
        claude_token_pool=pool,
        max_account_switches=args.max_account_switches,
        account_switch_reason=args.account_switch_reason,
        lock_deadline=deadline,
        **(
            {"worker_classes": classes, "worker_transport": HarnessJudgeTransport}
            if classes
            else {}
        ),
        **({"out": args.out, "resume": args.resume} if regrade else {}),
    )


def _insight_import(args):
    from .insight.importer import import_arm
    from .insight.run import resolve_run

    run_dir = resolve_run(args.run, Path(args.state_root) if args.state_root else None)
    out = import_arm(run_dir, arm_id=args.arm, claims_path=Path(args.claims), label=args.label,
                     usd=args.usd, note=args.note)
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


def _insight_rubric(args):
    from .insight.rubric import DEFAULT_MODELS, DEFAULT_WRITER_MODEL, grade_reports
    from .insight.rubric_units import ROLES, RubricKernel
    from .insight.run import resolve_run
    from .kernel import CommandKernel, HostKernel, KernelError

    run_dir = resolve_run(args.run, Path(args.state_root) if args.state_root else None)
    agreement = args.agreement_judge or (
        CODEX_SPEC.id
        if args.judge_harness == CLAUDE_CODE_SPEC.id
        else CLAUDE_CODE_SPEC.id
    )
    settings = {
        "writer": (
            args.writer_harness,
            args.writer_model
            or (
                DEFAULT_WRITER_MODEL
                if args.writer_harness == CLAUDE_CODE_SPEC.id
                else DEFAULT_MODELS[args.writer_harness]
            ),
        ),
        "primary": (
            args.judge_harness,
            args.judge_model or DEFAULT_MODELS[args.judge_harness],
        ),
        "agreement": (agreement, args.agreement_model or DEFAULT_MODELS[agreement]),
    }
    classes = {
        public_role: config
        for role, public_role in ROLES.items()
        if (
            config := _worker_role(
                args,
                public_role,
                settings[role][1]
                if args.kernel != "local" and not args.calibration_import
                else getattr(args, f"{public_role}_model"),
                contract="json",
                timeout_seconds=args.judge_timeout_seconds,
            )
        )
    }
    if (
        not args.calibration_import
        and not classes.keys() & {"judge", "agreement"}
        and args.judge_harness == agreement
    ):
        raise SchemaError("the report judges must use different model families")
    models = {}
    pool = None
    rubric_kernel = None
    live = not (args.dry_run or args.calibration_import)
    if live and os.environ.get(LIVE_ENV) != "1":
        raise SchemaError(
            f"report grading spawns live models; set {LIVE_ENV}=1 (or --dry-run)"
        )
    if args.kernel != "command" and args.kernel_command is not None:
        raise SchemaError("--kernel-command requires --kernel command")
    if args.kernel != "local" and not args.calibration_import:
        if classes.keys() != set(ROLES.values()):
            raise SchemaError(
                "Kernel rubric requires worker-class lists for all three roles"
            )
        if any(
            getattr(args, name)
            for name in (
                "harness_auth",
                "claude_broker_provider",
                "codex_broker_provider",
                "claude_token_pool",
            )
        ):
            raise SchemaError("Kernel rubric uses worker-class lists for model access")
        harnesses = {}
        for role, public_role in ROLES.items():
            harness, _ = settings[role]
            model = classes[public_role].model
            if args.kernel == "host" and live:
                preview = _single_worker_transport(
                    args, public_role, model, preview=True
                )
                model, harness = preview["model"], preview["harness"]
            if live:
                classes[public_role] = _worker_role(args, public_role, model)
            harnesses[public_role] = harness
        if (
            (live or args.kernel == "command")
            and harnesses["judge"] == harnesses["agreement"]
        ):
            raise SchemaError("the report judges must use different model families")
        try:
            kernel = None
            if args.kernel == "command":
                kernel = CommandKernel(args.kernel_command or "")
            elif live:
                kernel = HostKernel()
            if live:
                rubric_kernel = RubricKernel(
                    kernel, harnesses, args.judge_timeout_seconds
                )
        except KernelError as exc:
            raise SchemaError(str(exc)) from None
    legacy = {
        role: pin
        for role, pin in settings.items()
        if ("judge" if role == "primary" else role) not in classes
    }
    if rubric_kernel is None and ((live and legacy) or args.codex_broker_provider):
        harnesses = {harness for harness, _ in legacy.values()}
        auth, claude_provider, codex_provider, pool = _insight_grading_auth(
            args, harnesses, check_claude=live
        )
    if live:

        def transport(harness, model):
            return HarnessJudgeTransport(
                harness_id=harness,
                model_id=model,
                contract="json",
                harness_auth=auth,
                claude_broker_provider=claude_provider
                if harness == CLAUDE_CODE_SPEC.id
                else None,
                codex_broker_provider=codex_provider
                if harness == CODEX_SPEC.id
                else None,
                timeout_seconds=args.judge_timeout_seconds,
            )

        models = {role: transport(*pin) for role, pin in legacy.items()}

    def ids(value):
        return (
            [part.strip() for part in value.split(",") if part.strip()]
            if value
            else None
        )

    try:
        result = grade_reports(
            run_dir,
            **models,
            questions=ids(args.questions),
            arms=ids(args.arms),
            opponents=args.opponents,
            seed=args.seed,
            dry_run=args.dry_run,
            calibration_export=args.calibration_export,
            calibration_import=Path(args.calibration_import)
            if args.calibration_import
            else None,
            set_file=args.set_file,
            claude_token_pool=pool,
            max_account_switches=args.max_account_switches,
            auth_failure_threshold=args.auth_failure_threshold,
            lock_wait_seconds=args.lock_wait_seconds,
            rubric_kernel=rubric_kernel,
            **(
                {"worker_classes": classes, "worker_transport": HarnessJudgeTransport}
                if classes
                else {}
            ),
        )
    except KernelError as exc:
        raise SchemaError(str(exc)) from None
    if args.dry_run:
        result["models"] = {
            role: {"harness": harness, "model": model}
            for role, (harness, model) in legacy.items()
        }
        result["models"].update(
            {
                "primary" if role == "judge" else role: {
                    "worker_classes": config.candidates,
                    "model": config.model,
                }
                for role, config in classes.items()
            }
        )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def _insight_pool_role(args):
    role = args.claude_token_pool
    if role is None and args.claude_broker_provider:
        return None
    if role is None:
        role = os.environ.get("SEW_CLAUDE_TOKEN_POOL", "").strip() or None
    elif not (role := role.strip()):
        raise SchemaError("--claude-token-pool requires a non-empty role")
    if role and (
        args.claude_broker_provider
        or (
            args.claude_token_pool is None
            and os.environ.get("SEW_CLAUDE_BROKER_PROVIDER", "").strip()
        )
    ):
        raise SchemaError(
            "--claude-token-pool and --claude-broker-provider are mutually exclusive"
        )
    if role and args.harness_auth == "account":
        raise SchemaError(
            "--claude-token-pool requires broker auth and a claude-code harness"
        )
    return role


def _insight_codex_provider(args):
    provider = (
        args.codex_broker_provider
        or os.environ.get("SEW_CODEX_BROKER_PROVIDER", "").strip()
    )
    if provider and provider not in broker_auth.CODEX_BROKER_PROVIDERS:
        raise SchemaError("SEW_CODEX_BROKER_PROVIDER must be codex or codex-corp")
    return provider or None


def _insight_grading_auth(args, harnesses, *, check_claude=True):
    from .host import get_host

    pool = _insight_pool_role(args) if check_claude else None
    if pool:
        host = get_host()
        if host.mode == "standalone":
            raise HostUnavailable(host.unavailable_message("broker auth"))
    codex_pin = args.codex_broker_provider
    uses_codex = CODEX_SPEC.id in harnesses
    codex_requirement = (
        "--codex-broker-provider requires broker auth and at least one codex harness"
    )
    if codex_pin and not uses_codex:
        raise SchemaError(codex_requirement)
    try:
        auth = broker_auth.auth_source(args.harness_auth)
    except broker_auth.BrokerAuthError as exc:
        if codex_pin:
            raise SchemaError(f"{codex_requirement}. {exc}") from None
        raise
    if codex_pin and auth != "broker":
        raise SchemaError(codex_requirement)
    codex_provider = (
        _insight_codex_provider(args) if auth == "broker" and uses_codex else None
    )
    uses_claude = CLAUDE_CODE_SPEC.id in harnesses
    if check_claude and args.claude_broker_provider and (auth != "broker" or not uses_claude):
        harness = "a" if args.insight_command == "rubric" else "at least one"
        raise SchemaError(
            f"--claude-broker-provider requires broker auth and {harness} claude-code harness"
        )
    if pool and (auth != "broker" or not uses_claude):
        raise SchemaError(
            "--claude-token-pool requires broker auth and a claude-code harness"
        )
    provider = (
        broker_auth.require_claude_provider(args.claude_broker_provider)
        if check_claude and auth == "broker" and uses_claude and not pool
        else None
    )
    return auth, provider, codex_provider, pool


def _add_insight_account_flags(parser):
    from .insight.accounts import DEFAULT_MAX_ACCOUNT_SWITCHES
    from .insight.grade import DEFAULT_AUTH_FAILURE_THRESHOLD

    account = parser.add_mutually_exclusive_group()
    account.add_argument(
        "--claude-broker-provider",
        choices=("claude-code", "claude-code-corp"),
        help="pin a Claude Code broker provider (or set SEW_CLAUDE_BROKER_PROVIDER)",
    )
    account.add_argument(
        "--claude-token-pool",
        metavar="ROLE",
        help="bind Claude Code broker auth from a token pool (or set SEW_CLAUDE_TOKEN_POOL)",
    )
    parser.add_argument(
        "--codex-broker-provider",
        choices=broker_auth.CODEX_BROKER_PROVIDERS,
        help="pin a Codex broker provider (or set SEW_CODEX_BROKER_PROVIDER)",
    )
    parser.add_argument(
        "--max-account-switches",
        type=int,
        default=DEFAULT_MAX_ACCOUNT_SWITCHES,
        help="cap account changes per invocation (default: %(default)s)",
    )
    parser.add_argument(
        "--auth-failure-threshold",
        type=int,
        default=DEFAULT_AUTH_FAILURE_THRESHOLD,
        help="consecutive harness_auth_failed replies before switching accounts or stopping "
        "a grade (default: %(default)s)",
    )


def _insight_publish(args):
    from .insight.publish import publish
    from .insight.run import resolve_run

    run_dir = resolve_run(args.run, Path(args.state_root) if args.state_root else None)
    print(json.dumps(publish(run_dir, Path(args.to)), indent=2, sort_keys=True))
    return 0


def _insight_report(args):
    from .insight.report import write_report
    from .insight.run import resolve_run

    run_dir = resolve_run(args.run, Path(args.state_root) if args.state_root else None)
    print(
        json.dumps(
            write_report(run_dir, grading=args.grading), indent=2, sort_keys=True
        )
    )
    return 0


def _insight_reprice(args):
    from .insight.run import reprice, resolve_run

    run_dir = resolve_run(args.run, Path(args.state_root) if args.state_root else None)
    print(json.dumps(reprice(run_dir), indent=2, sort_keys=True))
    return 0


def _insight_cost_receipt(args):
    import yaml

    from .cost_model import PriceTableError
    from .insight.cost_receipt import cost_receipt
    from .insight.run import resolve_run

    run_dir = resolve_run(args.run, args.state_root)
    try:
        markdown = cost_receipt(
            run_dir,
            reference_model=args.reference_model,
            price_table=args.price_table,
            plan_prices=args.plan_prices,
            include_collection=args.include_collection,
        )
    except (OSError, PriceTableError, yaml.YAMLError) as exc:
        detail = str(exc) if isinstance(exc, PriceTableError) else type(exc).__name__
        raise SchemaError(f"Could not build the cost receipt ({detail})") from None
    print(markdown, end="")
    return 0


def _insight_spot_check(args):
    from .insight.run import resolve_run
    from .insight.spot_check import spot_check
    from .kernel import KernelError

    if os.environ.get(LIVE_ENV) != "1":
        raise SchemaError(f"spot checks call live models; set {LIVE_ENV}=1")
    run_dir = resolve_run(args.run, args.state_root)
    try:
        markdown = spot_check(
            run_dir,
            reference_model=args.reference_model,
            sample=args.sample,
            role=args.role,
            seed=args.seed,
            kernel_kind=args.kernel,
            kernel_command=args.kernel_command,
            reference_worker_class=args.reference_worker_class,
            noise_reruns=args.noise_reruns,
            production_worker_class=args.production_worker_class,
            set_root=args.set_root,
        )
    except KernelError as exc:
        raise SchemaError(str(exc)) from None
    print(markdown, end="")
    return 0


def _gap_worker_roles(args):
    if not getattr(args, "worker_classes", {}):
        return {}
    return {
        "judge_role_transport": lambda role, model: _single_worker_transport(
            args,
            role,
            model,
            required_harness=(
                CODEX_SPEC.id if role == "second-judge" else CLAUDE_CODE_SPEC.id
            ),
        )
    }


def _gap_run(args):
    from .gap.runner import run
    from .cost_model import load_price_table

    record, path = run(
        harness=args.harness,
        model=args.model,
        arms=args.arm,
        reps=args.reps,
        task_ids=args.task,
        state_root=args.state_root,
        run_root=args.run_root,
        resume=args.resume,
        rerun_unavailable=args.rerun_unavailable,
        prewarm_providers=args.prewarm_providers,
        dry_run=args.dry_run,
        wheelhouse=args.wheelhouse,
        harness_auth=args.harness_auth,
        judge_model=args.judge_model,
        second_judge_model=args.second_judge_model,
        allow_unverified_judges=args.allow_unverified_judges,
        **_gap_worker_roles(args),
        provider_exposures=load_provider_exposures(args.provider_mcp_config)
        if args.provider_mcp_config and not args.dry_run
        else None,
        price_table=load_price_table(args.price_table) if args.price_table else None,
    )
    if args.dry_run:
        print(json.dumps(record, indent=2))
    else:
        print(f"GAP run: {path}; stopped: {record['stopped_reason'] or 'complete'}")
    return 0


def _gap_calibrate(args):
    from .gap.calibrate import calibrate, render_calibration

    record, path = calibrate(
        harness=args.harness,
        model=args.model,
        reps=args.reps,
        max_floor=args.max_floor,
        min_ceiling=args.min_ceiling,
        task_ids=args.task,
        wheelhouse=args.wheelhouse,
        resume=args.resume,
        export=args.export,
        harness_auth=args.harness_auth,
        judge_model=args.judge_model,
        second_judge_model=args.second_judge_model,
        **_gap_worker_roles(args),
    )
    print(render_calibration(record))
    print(f"  -> {path}")
    return 0


def _gap_calibrate_backfill(args):
    from .gap.backfill import backfill, render_backfill

    print(
        render_backfill(
            backfill(
                args.run_id,
                harness=args.harness,
                model=args.model,
                catalog_hash=args.catalog_hash,
                dry_run=args.dry_run,
            )
        )
    )
    return 0


def _gap_recalibrate(args):
    from .gap.calibrate import recalibrate, render_calibration

    record, path = recalibrate(
        harness=args.harness,
        model=args.model,
        previous_model=args.previous_model,
        reps=args.reps,
        state_root=args.state_root,
        wheelhouse=args.wheelhouse,
        export=args.export,
        harness_auth=args.harness_auth,
        **_gap_worker_roles(args),
        **(
            {
                key: value
                for key in ("judge_model", "second_judge_model")
                if (value := getattr(args, key, None)) is not None
            }
        ),
    )
    print(render_calibration(record))
    print(f"  -> {path}")
    return 0


def _gap_refresh(args):
    from .gap.refresh import refresh
    from .gap.mine import DEFAULT_PACKAGES

    record, path = refresh(
        since=args.since,
        packages=args.package or DEFAULT_PACKAGES,
        state_root=args.state_root,
    )
    print(json.dumps({"tickets": len(record["tickets"]), "path": str(path)}, indent=2))
    return 0


def _gap_mine(args):
    from .gap.mine import DEFAULT_PACKAGES, mine

    record = mine(args.package or DEFAULT_PACKAGES, since=args.since)
    target = (
        (Path(args.state_root) if args.state_root else default_state_root())
        / "gap/candidates"
        / (args.since + ".json")
    )
    _write_gap_record(target, record)
    print(
        json.dumps(
            {"candidates": len(record["candidates"]), "path": str(target)}, indent=2
        )
    )
    return 0


def _write_gap_record(target, record):
    import tempfile

    if target.resolve().is_relative_to(module_root().resolve()):
        raise SchemaError("GAP state must live outside the tracked SEW module")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", dir=target.parent, delete=False
    ) as stream:
        staging = Path(stream.name)
        try:
            json.dump(record, stream, indent=2)
            stream.write("\n")
            stream.close()
            staging.replace(target)
        finally:
            staging.unlink(missing_ok=True)


def _gap_validate_task(args):
    from .gap.catalog import load_gap_tasks
    from .gap.validate import validate_task

    root = Path(args.module_root) if args.module_root else module_root()
    tasks = load_gap_tasks(root)
    if args.task not in tasks:
        raise SchemaError(f"unknown GAP task: {args.task}")
    record = validate_task(tasks[args.task], root=root, wheelhouse=args.wheelhouse)
    target = (
        (Path(args.state_root) if args.state_root else default_state_root())
        / "gap/validation"
        / (args.task + ".json")
    )
    _write_gap_record(target, record)
    print(
        json.dumps(
            {
                "accepted": record["accepted"],
                "reason": record["reason"],
                "path": str(target),
            },
            indent=2,
        )
    )
    return 0 if record["accepted"] else 1


def _gap_report(args):
    from .gap.report import generate_gap_report
    from .cost_model import load_price_table

    artifacts = generate_gap_report(
        Path(args.run_root),
        output_dir=args.output_dir,
        calibration=args.calibration,
        seed=args.seed,
        price_table=load_price_table(Path(args.price_table))
        if args.price_table
        else None,
    )
    print(artifacts.markdown_path.read_text())
    print(f"  -> {artifacts.json_path}")
    return 0


def _gap_explain(args):
    from .gap.report import build_gap_report, explain_gap

    record, markdown = explain_gap(
        build_gap_report(Path(args.run_root), calibration=args.calibration),
        task=args.task,
        arm=args.arm,
    )
    print(json.dumps(record, indent=2) if args.format == "json" else markdown)
    return 0


def _gap_agree(args):
    from .gap.agree import add_agreement
    from .judge import Judge
    from .judge_transport import HarnessJudgeTransport

    worker = _single_worker_transport(
        args, "agreement", args.agreement_model, required_harness=CODEX_SPEC.id
    )
    result = add_agreement(
        Path(args.run_root),
        catalog_root=Path(args.catalog_root),
        judge=(
            Judge(worker.harness_id, worker)
            if worker
            else Judge(
                "codex",
                HarnessJudgeTransport(
                    "codex",
                    model_id=args.agreement_model,
                    harness_auth=args.harness_auth,
                ),
            )
        ),
        limit=args.limit,
        progress=lambda line: print(line, file=sys.stderr, flush=True),
    )
    print(json.dumps(result, indent=2))
    return 1 if result["judge_failed"] else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sew")
    sub = parser.add_subparsers(dest="command", required=True)
    from .doctor import command as doctor_command

    doctor_parser = sub.add_parser(
        "doctor", help="inspect host mode and local capabilities"
    )
    doctor_parser.add_argument(
        "--codex-broker-auth",
        action="store_true",
        help="mint and validate broker auth without a model turn",
    )
    doctor_parser.set_defaults(func=doctor_command)
    validate = sub.add_parser(
        "validate-fixtures",
        help="validate redacted fixture runs without network access",
    )
    validate.add_argument("--fixture-root", help="override fixture run root")
    validate.set_defaults(func=_validate_fixtures)
    validate_domains = sub.add_parser(
        "validate-domain-catalog",
        help="validate DSB domain task and claim catalogs without network access",
    )
    validate_domains.set_defaults(func=_validate_domain_catalog)
    validate_entities = sub.add_parser(
        "validate-entity-resolution-suite",
        help="validate the DSB-05 entity resolution run instances without network access",
    )
    validate_entities.set_defaults(func=_validate_entity_resolution_suite)
    validate_production = sub.add_parser(
        "validate-production-catalog",
        help="validate the WSB production task catalog and rubrics without network access",
    )
    validate_production.set_defaults(func=_validate_production_catalog)
    validate_suite = sub.add_parser(
        "validate-domain-suite",
        help="validate DSB runnable domain suites and their surface matrix offline",
    )
    validate_suite.add_argument("--domain", help="restrict to one domain suite")
    validate_suite.add_argument(
        "--surfaces",
        action="store_true",
        help="print the per-instance, per-vendor surface matrix",
    )
    validate_suite.set_defaults(func=_validate_domain_suite)
    verify_ground = sub.add_parser(
        "verify-domain-ground-truth",
        help="re-resolve a domain suite's ground truth against the live GitHub API",
    )
    verify_ground.add_argument("--domain", default="code_and_pr")
    verify_ground.add_argument("--timeout-seconds", type=float, default=30.0)
    verify_ground.set_defaults(func=_verify_domain_ground_truth)
    harnesses = sub.add_parser(
        "run-fixture-harnesses",
        help="write Codex/Claude Code native and external-provider fixture bundles",
    )
    harnesses.add_argument(
        "--output-root", help="override output root for generated run bundles"
    )
    harnesses.add_argument("--task-id", default="current-fact-lookup-v1")
    harnesses.add_argument(
        "--external-provider",
        default="exa",
        choices=("exa", "parallel-web", "firecrawl", "brave", "tavily", "perplexity"),
    )
    harnesses.set_defaults(func=_run_fixture_harnesses)
    live_harness = sub.add_parser(
        "run-live-harness",
        help=f"spawn one real Codex/Claude Code cell (operator-gated: {LIVE_ENV}=1)",
    )
    live_harness.add_argument(
        "--harness",
        required=True,
        choices=tuple(
            dict.fromkeys(
                (*harness_registry.ids(live=True), "hermes", "pi", "opencode")
            )
        ),
    )
    live_harness.add_argument(
        "--output-root", help="override output root for the run bundle"
    )
    live_harness.add_argument("--task-id", default="current-fact-lookup-v1")
    live_harness.add_argument(
        "--prompt-text", help="send this prompt instead of the task's"
    )
    live_harness.add_argument(
        "--model-id", "--model", dest="model_id", help="pass --model to the harness"
    )
    live_harness.add_argument(
        "--claude-broker-provider", choices=("claude-code", "claude-code-corp")
    )
    live_harness.add_argument("--timeout-seconds", type=float)
    live_harness.add_argument("--boot-timeout-seconds", type=float)
    live_harness.add_argument("--max-total-tokens", type=int)
    live_harness.add_argument(
        "--harness-auth", choices=("broker", "account", "litellm")
    )
    live_harness.add_argument(
        "--dry-run",
        action="store_true",
        help="print cell plan without spawns or key reads",
    )
    live_harness.add_argument(
        "--arm",
        default="native",
        choices=(
            "native",
            "no-search",
            "exa",
            "parallel-web",
            "firecrawl",
            "brave",
            "tavily",
            "perplexity",
        ),
    )
    live_harness.add_argument(
        "--provider-mcp-config", help="path to the arm's MCP server JSON"
    )
    live_harness.set_defaults(func=_run_live_harness)
    evaluate = sub.add_parser(
        "evaluate-fixture",
        help="evaluate one fixture run without live network or judge calls",
    )
    evaluate.add_argument("run_dir", help="fixture run directory")
    evaluate.add_argument("--task-id", required=True, help="task manifest id")
    evaluate.set_defaults(func=_evaluate_fixture)
    pi_fixture = sub.add_parser(
        "pi-fixture", help="materialize Pi lighthouse fixture run bundles"
    )
    pi_fixture.add_argument(
        "--output-root", required=True, help="directory for generated runs"
    )
    pi_fixture.add_argument(
        "--profile",
        action="append",
        help="Pi profile id to run; may be repeated; defaults to suite Pi profiles",
    )
    pi_fixture.add_argument(
        "--provider",
        default="fixture",
        help="provider id to expose in generated fixture runs",
    )
    pi_fixture.set_defaults(func=_pi_fixture)
    pi_live = sub.add_parser("pi-live-smoke", help="skip-safe Pi live smoke probe")
    pi_live.add_argument(
        "--output-root", required=True, help="directory for generated smoke record"
    )
    pi_live.add_argument("--profile", default="oss-small", help="Pi profile id")
    pi_live.add_argument("--provider", default="exa", help="provider id")
    pi_live.add_argument("--task", default="current-fact-lookup-v1", help="task id")
    pi_live.set_defaults(func=_pi_live_smoke)
    run = sub.add_parser("run", help="expand and execute a manifest-defined suite")
    run.add_argument("--suite", default="lighthouse", help="suite id under catalogs/")
    run.add_argument("--mode", choices=("fixture", "live"), default="fixture")
    run.add_argument(
        "--dry-run", action="store_true", help="print seeded matrix without running"
    )
    run.add_argument("--repetitions", type=int, help="override suite repetitions")
    run.add_argument("--seed", type=int, help="override suite randomization seed")
    run.add_argument("--run-id", help="resume state id under the SEW state root")
    run.add_argument("--state-root", help="override SEW state root")
    run.add_argument(
        "--no-resume", action="store_true", help="start a fresh state file"
    )
    run.add_argument(
        "--max-cells", type=int, help="execute at most N new cells this invocation"
    )
    run.add_argument("--max-provider-calls", type=int)
    run.add_argument("--max-provider-result-chars", type=int)
    run.add_argument("--max-total-tokens", type=int)
    run.add_argument("--max-wall-clock-seconds", type=int)
    run.add_argument(
        "--provider-mcp-config",
        help="live mode: YAML/JSON map of provider id to the MCP server its arm exposes",
    )
    run.add_argument("--harness-auth", choices=("broker", "account", "litellm"))
    run.set_defaults(func=_run_suite)
    retrieval = sub.add_parser(
        "retrieval", help="run the live provider-vs-provider retrieval comparison"
    )
    retrieval.add_argument("--output-root", help="directory for run artifacts")
    retrieval.add_argument(
        "--config", default="matched", choices=("matched", "exa-text-view", "default")
    )
    retrieval.add_argument("--repetitions", type=int, default=3)
    retrieval.add_argument(
        "--provider",
        action="append",
        choices=RETRIEVAL_PROVIDERS,
        help="restrict to one provider; may be repeated",
    )
    retrieval.add_argument(
        "--query", action="append", help="restrict to query ids; repeatable"
    )
    retrieval.add_argument("--timeout-seconds", type=float, default=90.0)
    retrieval.add_argument("--max-cells", type=int, help="cap cells for a smoke run")
    retrieval.add_argument(
        "--quiet", action="store_true", help="suppress per-cell progress"
    )
    retrieval.add_argument(
        "--pace-seconds",
        type=float,
        default=0.0,
        help="sleep between cells to stay under provider rate limits",
    )
    retrieval.set_defaults(func=_retrieval)
    agent = sub.add_parser(
        "agent", help="run the live vendor-agent comparison against a DIY control"
    )
    agent.add_argument("--output-root", help="directory for run artifacts")
    agent.add_argument("--tier", default="mid", choices=sorted(TIERS))
    agent.add_argument("--repetitions", type=int, default=2)
    agent.add_argument(
        "--arm",
        action="append",
        choices=AGENT_ARMS + (CONTROL_ARM,),
        help="restrict to one arm; may be repeated",
    )
    agent.add_argument(
        "--task", action="append", help="restrict to task ids; repeatable"
    )
    agent.add_argument("--timeout-seconds", type=float, default=600.0)
    agent.add_argument("--max-cells", type=int, help="cap cells for a smoke run")
    agent.add_argument(
        "--quiet", action="store_true", help="suppress per-cell progress"
    )
    agent.set_defaults(func=_agent)
    report = sub.add_parser(
        "report", help="generate Markdown and JSON reports for a suite run"
    )
    report.add_argument("run_root", help="suite run root containing runner-state.json")
    report.set_defaults(func=_report)
    gap = sub.add_parser("gap", help="Search Gap Bench knowledge-gap calibration")
    gap_sub = gap.add_subparsers(dest="gap_command", required=True)
    gap_run = gap_sub.add_parser(
        "run", help="run admitted GAP tasks or project calibration spend"
    )
    gap_run.add_argument(
        "--harness", required=True, choices=harness_registry.ids(live=True)
    )
    gap_run.add_argument("--model", required=True)
    gap_run.add_argument(
        "--arm", action="append", required=True, help="arm ID; repeatable"
    )
    gap_run.add_argument("--task", action="append", help="admitted task ID; repeatable")
    gap_run.add_argument("--reps", type=int, default=3)
    gap_run.add_argument("--state-root", type=Path)
    gap_run.add_argument(
        "--run-root",
        type=Path,
        help="persistent suite directory outside the repository",
    )
    gap_run.add_argument("--resume", action="store_true")
    gap_run.add_argument(
        "--rerun-unavailable",
        action="store_true",
        help="with --resume, rerun only unavailable cells with fresh bundles",
    )
    gap_run.add_argument(
        "--prewarm-providers",
        action="store_true",
        help="resolve exact pinned npx packages before the battery",
    )
    gap_run.add_argument(
        "--dry-run",
        action="store_true",
        help="project cells, tokens and model USD; no spawns or key reads",
    )
    gap_run.add_argument("--wheelhouse", type=Path)
    gap_run.add_argument("--provider-mcp-config", type=Path)
    _add_worker_class_flags(gap_run, "judge", "second-judge")
    gap_run.add_argument("--harness-auth", choices=("broker", "account", "litellm"))
    gap_run.add_argument("--price-table", type=Path)
    gap_run.add_argument(
        "--judge-model",
        help="pin the primary (claude-code) brief judge's model; recorded in the manifest",
    )
    gap_run.add_argument(
        "--second-judge-model",
        help="pin the second (codex) brief judge's model; recorded in the manifest",
    )
    gap_run.add_argument(
        "--allow-unverified-judges",
        action="store_true",
        help="allow a fresh battery with unverifiable calibration judge compatibility and record a warning",
    )
    gap_run.set_defaults(func=_gap_run)
    calibration = gap_sub.add_parser(
        "calibrate", help="run floor and ceiling admission references"
    )
    calibration.add_argument(
        "--harness", required=True, choices=harness_registry.ids(live=True)
    )
    calibration.add_argument(
        "--model", required=True, help="explicit model ID for per-model admission"
    )
    calibration.add_argument("--reps", type=int, default=5)
    calibration.add_argument(
        "--max-floor", type=float, default=0.2, help="maximum gap floor pass rate"
    )
    calibration.add_argument(
        "--min-ceiling",
        type=float,
        default=0.8,
        help="minimum ceiling and control floor pass rate",
    )
    calibration.add_argument(
        "--task", action="append", help="restrict to task IDs; repeatable"
    )
    calibration.add_argument("--wheelhouse", type=Path)
    calibration.add_argument(
        "--resume", metavar="RUN_ID", help="reuse a previous calibration run"
    )
    calibration.add_argument(
        "--export", type=Path, help="explicit reviewed-record export path"
    )
    _add_worker_class_flags(calibration, "judge", "second-judge")
    calibration.add_argument("--harness-auth", choices=("broker", "account"))
    calibration.add_argument(
        "--judge-model",
        help="pin the primary (claude-code) brief judge's model; recorded in the manifest",
    )
    calibration.add_argument(
        "--second-judge-model",
        help="pin the second (codex) brief judge's model; recorded in the manifest",
    )
    calibration.set_defaults(func=_gap_calibrate)
    backfill = gap_sub.add_parser(
        "calibrate-backfill",
        help="recover checkpoints from a pre-checkpoint calibration run",
    )
    backfill.add_argument("run_id", metavar="RUN_ID")
    backfill.add_argument(
        "--harness", required=True, choices=harness_registry.ids(live=True)
    )
    backfill.add_argument("--model", required=True)
    backfill.add_argument(
        "--catalog-hash",
        required=True,
        help="attest the run used today's catalog SHA256",
    )
    backfill.add_argument("--dry-run", action="store_true")
    backfill.set_defaults(func=_gap_calibrate_backfill)
    mine = gap_sub.add_parser(
        "mine", help="rank post-cutoff PyPI releases with source receipts"
    )
    mine.add_argument("--ecosystem", required=True, choices=("pypi",))
    mine.add_argument("--since", required=True, help="ISO cutoff date (exclusive)")
    mine.add_argument(
        "--package",
        action="append",
        help="PyPI project; repeatable (default: requests, urllib3, httpx, pydantic, pandas)",
    )
    mine.add_argument("--state-root", help="override SEW state root")
    mine.set_defaults(func=_gap_mine)
    refresh = gap_sub.add_parser(
        "refresh", help="mine candidates and emit authoring tickets"
    )
    refresh.add_argument("--ecosystem", required=True, choices=("pypi",))
    refresh.add_argument("--since", required=True)
    refresh.add_argument("--package", action="append")
    refresh.add_argument("--state-root", type=Path)
    refresh.set_defaults(func=_gap_refresh)
    recalibration = gap_sub.add_parser(
        "recalibrate", help="check admitted floors after a model change"
    )
    recalibration.add_argument(
        "--harness", required=True, choices=harness_registry.ids(live=True)
    )
    recalibration.add_argument("--model", required=True)
    recalibration.add_argument("--previous-model", required=True)
    recalibration.add_argument("--reps", type=int, default=5)
    recalibration.add_argument("--state-root", type=Path)
    recalibration.add_argument("--wheelhouse", type=Path)
    recalibration.add_argument("--export", type=Path)
    _add_worker_class_flags(recalibration, "judge", "second-judge")
    recalibration.add_argument("--judge-model")
    recalibration.add_argument("--second-judge-model")
    recalibration.add_argument("--harness-auth", choices=("broker", "account"))
    recalibration.set_defaults(func=_gap_recalibrate)
    validity = gap_sub.add_parser(
        "validate-task", help="repeat offline kind-specific validity checks three times"
    )
    validity.add_argument("task", help="GAP catalog task id")
    validity.add_argument(
        "--wheelhouse", type=Path, help="offline cache of catalog-pinned wheels"
    )
    validity.add_argument(
        "--module-root", help="SEW module root containing catalogs/gap/tasks.yaml"
    )
    validity.add_argument("--state-root", help="override SEW state root")
    validity.set_defaults(func=_gap_validate_task)
    gap_report = gap_sub.add_parser(
        "report", help="write paired GAP JSON and markdown reports"
    )
    gap_report.add_argument("run_root")
    gap_report.add_argument("--calibration", type=Path)
    gap_report.add_argument("--output-dir", type=Path)
    gap_report.add_argument("--price-table", type=Path)
    gap_report.add_argument("--seed", type=int, default=0)
    gap_report.set_defaults(func=_gap_report)
    gap_agree = gap_sub.add_parser(
        "agree", help="add codex judge agreement to briefs graded by the primary alone"
    )
    gap_agree.add_argument("run_root")
    gap_agree.add_argument(
        "--catalog-root",
        required=True,
        help="SEW module root whose catalogs/gap graded the run",
    )
    gap_agree.add_argument("--harness-auth", choices=("broker", "account"))
    gap_agree.add_argument("--limit", type=int, help="measure at most this many cells")
    _add_worker_class_flags(gap_agree, "agreement")
    gap_agree.add_argument("--agreement-model")
    gap_agree.set_defaults(func=_gap_agree)
    gap_explain = gap_sub.add_parser(
        "explain", help="explain GAP cell outcomes and usage"
    )
    gap_explain.add_argument("run_root")
    gap_explain.add_argument("--calibration", type=Path)
    gap_explain.add_argument("--task", required=True)
    gap_explain.add_argument("--arm", required=True)
    gap_explain.add_argument(
        "--format", choices=("markdown", "json"), default="markdown"
    )
    gap_explain.set_defaults(func=_gap_explain)
    insight = sub.add_parser(
        "insight", help="INS: unique-insight bake-off of search and research APIs"
    )
    insight_sub = insight.add_subparsers(dest="insight_command", required=True)
    from .insight.unit_cli import add_unit_parser

    add_unit_parser(insight_sub)
    insight_run = insight_sub.add_parser(
        "run", help="pose a question set to every arm (resumable; --dry-run prints the plan)"
    )
    insight_run.add_argument("--set", required=True, help="catalogs/insight/<set>.json id")
    insight_run.add_argument(
        "--arms", dest="arm", action="append",
        help="arm ids (exa.search) or vendors (exa), comma-separated or repeated",
    )
    insight_run.add_argument(
        "--questions", help="comma-separated question ids, e.g. Q01,Q02"
    )
    insight_run.add_argument(
        "--profile-dir",
        type=Path,
        help="load profiles and _shared.json from this directory",
    )
    insight_run.add_argument(
        "--baseline-profile-dir",
        type=Path,
        help="add the matching published November search requests as .nov26 arms",
    )
    insight_run.add_argument(
        "--max-usd",
        type=float,
        help="run spend cap checked before submission (default: saved cap or $25)",
    )
    insight_run.add_argument(
        "--arm-max-usd", type=float, help="arm spend cap checked before submission"
    )
    insight_run.add_argument(
        "--arm-cap-multiplier",
        type=float,
        help="cap each arm at this multiple of its full estimate",
    )
    insight_run.add_argument(
        "--max-model-calls",
        type=int,
        help="run-wide cap for query writing and follow-up planning",
    )
    insight_run.add_argument("--run", help="run id to create or resume (default <set>-<UTC date>)")
    insight_run.add_argument("--state-root", help="state root (default: the host's)")
    insight_run.add_argument("--dry-run", action="store_true", help="print cells and estimates only")
    insight_run.add_argument("--extractor-harness", default="claude-code", choices=("claude-code", "codex"))
    insight_run.add_argument(
        "--extractor-model", help="the fixed extractor model: writes shared queries, fills client_model"
    )
    insight_run.add_argument("--harness-auth", choices=("broker", "account", "api-key"))
    insight_run.add_argument(
        "--claude-broker-provider",
        choices=("claude-code", "claude-code-corp"),
        help="Claude Code broker provider (required, or set SEW_CLAUDE_BROKER_PROVIDER)",
    )
    _add_insight_lock_flag(insight_run)
    _add_load_flags(insight_run)
    _add_worker_class_flags(
        insight_run, "extractor", "claude-code", "codex", GROK_SPEC.id
    )
    insight_run.add_argument(
        "--kernel",
        choices=("local", "host", "command"),
        default="local",
        help="kernel for query writing and eligible native CLI arms (default local)",
    )
    insight_run.add_argument(
        "--kernel-command", help="command prefix for --kernel command"
    )
    insight_run.set_defaults(func=_gated(_insight_run))
    insight_reconcile = insight_sub.add_parser(
        "reconcile",
        help="record verified spend for an ambiguous cell without replaying it",
    )
    insight_reconcile.add_argument("--run", required=True)
    insight_reconcile.add_argument("--state-root")
    insight_reconcile.add_argument(
        "--cell", required=True, help="question/arm from the stopped run"
    )
    insight_reconcile.add_argument("--actual-usd", required=True, type=float)
    insight_reconcile.set_defaults(func=_insight_reconcile)
    insight_grade = insight_sub.add_parser(
        "grade", help="extract, cluster, verify and value claims (resumable; live models)"
    )
    insight_regrade = insight_sub.add_parser(
        "regrade",
        help="grade stored cells in a new tree without repeating retrieval (live models)",
    )
    from .insight.grade import (
        EXTRACT_MODES,
        EXTRACT_V2,
        EXTRACT_VERSIONS,
    )

    for command in (insight_grade, insight_regrade):
        command.add_argument("--run", required=True, help="run id or run directory")
        command.add_argument("--state-root")
        command.add_argument(
            "--kernel",
            choices=("local", "host", "command"),
            default="local",
            help="run grading locally or through a work-unit kernel (default local)",
        )
        command.add_argument(
            "--kernel-command", help="command prefix for --kernel command"
        )
        command.add_argument(
            "--unit-size",
            type=int,
            default=4,
            help="maximum cells or cited pages in a kernel unit (default 4)",
        )
        command.add_argument(
            "--extractor-harness",
            choices=("claude-code", "codex"),
        )
        command.add_argument(
            "--extractor-model", help="pin the extractor model (recorded)"
        )
        command.add_argument(
            "--judge-harness", choices=("claude-code", "codex")
        )
        command.add_argument("--judge-model", help="pin the judge model (recorded)")
        command.add_argument("--harness-auth", choices=("broker", "account"))
        _add_worker_class_flags(command, "extractor", "judge", swaps=True)
        _add_insight_account_flags(command)
        command.add_argument(
            "--account-switch-reason",
            metavar="TEXT",
            help="record the reason for resuming on a different pinned broker provider",
        )
        command.add_argument(
            "--judge-timeout-seconds", type=float, default=DEFAULT_JUDGE_TIMEOUT_SECONDS
        )
        command.add_argument(
            "--seed", type=int, help="blinding shuffle seed (recorded)"
        )
        command.add_argument("--workers", type=int, default=4)
        command.add_argument(
            "--max-model-calls",
            type=int,
            help="cap extractor and judge calls for this invocation",
        )
        command.add_argument(
            "--extract-mode",
            choices=EXTRACT_MODES,
            help="new extract-v2 trees default to per-result",
        )
        _add_insight_lock_flag(command)
        _add_load_flags(command)
        command.set_defaults(func=_gated(_insight_grade))
    insight_grade.add_argument(
        "--extraction",
        choices=EXTRACT_VERSIONS,
        help="reuse the tree's version or start with extract-v2",
    )
    insight_regrade.add_argument("--extraction", required=True, choices=(EXTRACT_V2,))
    insight_regrade.add_argument(
        "--out", help="grading directory name (default grading-extract-v2)"
    )
    insight_regrade.add_argument(
        "--resume", action="store_true", help="continue an existing regrade"
    )
    insight_rubric = insight_sub.add_parser(
        "rubric", help="grade research reports on separate quality dimensions"
    )
    insight_rubric.add_argument("--run", required=True, help="run id or run directory")
    insight_rubric.add_argument("--state-root")
    insight_rubric.add_argument(
        "--set-file", help="pinned question set file for an out-of-catalog run"
    )
    insight_rubric.add_argument("--questions", help="comma-separated question ids")
    insight_rubric.add_argument("--arms", help="comma-separated setup ids")
    insight_rubric.add_argument("--opponents", type=int, default=6)
    insight_rubric.add_argument(
        "--seed", type=int, help="default: the insight grade seed"
    )
    insight_rubric.add_argument(
        "--writer-harness", choices=("claude-code", "codex"), default="claude-code"
    )
    insight_rubric.add_argument("--writer-model")
    insight_rubric.add_argument(
        "--judge-harness", choices=("claude-code", "codex"), default="claude-code"
    )
    insight_rubric.add_argument("--judge-model")
    insight_rubric.add_argument(
        "--agreement-judge",
        choices=("claude-code", "codex"),
        help="default: the other harness",
    )
    insight_rubric.add_argument("--agreement-model")
    insight_rubric.add_argument("--harness-auth", choices=("broker", "account"))
    insight_rubric.add_argument(
        "--kernel",
        choices=("local", "host", "command"),
        default="local",
        help="model work kernel (default local)",
    )
    insight_rubric.add_argument(
        "--kernel-command", help="external command prefix for the Command kernel"
    )
    _add_worker_class_flags(insight_rubric, "writer", "judge", "agreement", swaps=True)
    _add_insight_account_flags(insight_rubric)
    insight_rubric.add_argument(
        "--judge-timeout-seconds", type=float, default=DEFAULT_JUDGE_TIMEOUT_SECONDS
    )
    insight_rubric.add_argument(
        "--dry-run",
        action="store_true",
        help="print the model call schedule without calling models",
    )
    calibration = insight_rubric.add_mutually_exclusive_group()
    calibration.add_argument(
        "--calibration-export",
        type=int,
        metavar="N",
        help="export a seeded sample of blinded pairs",
    )
    calibration.add_argument(
        "--calibration-import",
        metavar="LABELS",
        help="read a filled calibration sheet offline",
    )
    _add_insight_lock_flag(insight_rubric)
    _add_load_flags(insight_rubric)
    insight_rubric.set_defaults(func=_gated(_insight_rubric))
    insight_import = insight_sub.add_parser(
        "import", help="join an externally produced arm's claims to a run as a graded arm"
    )
    insight_import.add_argument("--run", required=True, help="run id or run directory")
    insight_import.add_argument("--arm", required=True, help="new arm id <vendor>.<operation>")
    insight_import.add_argument("--claims", required=True, help="JSONL: {qid, claim, source_url, ...} per line")
    insight_import.add_argument("--label", required=True, help="what the arm is, shown in the report")
    insight_import.add_argument("--usd", type=float, help="reported total spend (omit if unknown)")
    insight_import.add_argument("--note", help="caveat shown beside the arm in the report")
    insight_import.add_argument("--state-root")
    insight_import.set_defaults(func=_insight_import)
    insight_publish = insight_sub.add_parser(
        "publish", help="package a graded run as a sanitized study under reports/<yyyy-mm-dd>-<slug>/"
    )
    insight_publish.add_argument("--run", required=True, help="run id or run directory")
    insight_publish.add_argument("--to", required=True, help="reports/<yyyy-mm-dd>-<slug>/")
    insight_publish.add_argument("--state-root")
    insight_publish.set_defaults(func=_insight_publish)
    insight_report = insight_sub.add_parser(
        "report", help="score a graded run into <run>/report/: summary.json, REPORT.md, dashboard.html"
    )
    insight_report.add_argument("--run", required=True, help="run id or run directory")
    insight_report.add_argument("--state-root")
    insight_report.add_argument(
        "--grading", default="grading", help="grading directory name within the run"
    )
    insight_report.set_defaults(func=_insight_report)
    insight_reprice = insight_sub.add_parser(
        "reprice", help="recompute a stored insight run's spend offline"
    )
    insight_reprice.add_argument("--run", required=True, help="run id or run directory")
    insight_reprice.add_argument("--state-root")
    insight_reprice.set_defaults(func=_insight_reprice)
    from .insight.cost_receipt import REFERENCE_MODEL

    receipt = insight_sub.add_parser(
        "cost-receipt", help="compare grading and rubric spend"
    )
    receipt.add_argument("--run", required=True, help="run id or run directory")
    receipt.add_argument("--state-root", type=Path)
    receipt.add_argument("--reference-model", default=REFERENCE_MODEL)
    receipt.add_argument("--price-table", type=Path)
    receipt.add_argument("--plan-prices", type=Path)
    receipt.add_argument(
        "--include-collection",
        action="store_true",
        help="show collection and cost per finished report",
    )
    receipt.set_defaults(func=_insight_cost_receipt)
    spot = insight_sub.add_parser(
        "spot-check", help="measure reference-model agreement"
    )
    spot.add_argument("--run", required=True, help="run id or run directory")
    spot.add_argument("--state-root", type=Path)
    spot.add_argument("--set-root", type=Path)
    spot.add_argument("--reference-model", required=True)
    spot.add_argument("--reference-worker-class")
    spot.add_argument("--sample", required=True, type=int)
    spot.add_argument("--role", choices=("judge", "extractor"), default="judge")
    spot.add_argument("--seed", type=int, default=0)
    spot.add_argument("--kernel", choices=("local", "host", "command"), default="local")
    spot.add_argument("--kernel-command")
    spot.add_argument("--noise-reruns", type=int, default=1)
    spot.add_argument("--production-worker-class")
    spot.set_defaults(func=_insight_spot_check)
    from .rod.cli import register as register_rod

    register_rod(sub)
    topic = sub.add_parser("topic", help="prepare and run a research topic")
    topic_sub = topic.add_subparsers(dest="topic_command", required=True)
    topic_init = topic_sub.add_parser("init", help="write a commented topic template")
    topic_init.add_argument("--topic", required=True, help="new topic file path")
    topic_init.set_defaults(func=_topic_init)
    topic_validate = topic_sub.add_parser("validate", help="check a topic file")
    topic_validate.add_argument("--topic", required=True, help="topic file path")
    topic_validate.set_defaults(func=_topic_validate)
    topic_expand = topic_sub.add_parser(
        "expand", help="propose questions for review using a fixed model"
    )
    topic_expand.add_argument("--topic", required=True, help="topic file path")
    topic_expand.add_argument("--extractor-model", help="fixed extractor model id")
    topic_expand.add_argument(
        "--extractor-harness", default="claude-code", choices=("claude-code", "codex")
    )
    topic_expand.add_argument(
        "--out", help="editable YAML path (default: <topic>.expanded.yaml)"
    )
    _add_worker_class_flags(topic_expand, "extractor")
    topic_expand.set_defaults(func=_topic_expand)
    topic_freeze = topic_sub.add_parser(
        "freeze", help="freeze approved questions into an INS set"
    )
    topic_freeze.add_argument("--topic", required=True, help="original topic file path")
    topic_freeze.add_argument(
        "--reviewed", help="edited expansion YAML (default: <topic>.expanded.yaml)"
    )
    topic_freeze.set_defaults(func=_topic_freeze)
    topic_run = topic_sub.add_parser(
        "run", help="research frozen questions with a spend cap"
    )
    topic_run.add_argument("--topic", required=True, help="original topic file path")
    topic_run.add_argument("--extractor-model", help="fixed extractor model id")
    topic_refresh = topic_sub.add_parser(
        "refresh", help="start a new run for questions with stale verified sources"
    )
    for command in (topic_run, topic_refresh):
        _add_worker_class_flags(command, "extractor")
        command.add_argument(
            "--extractor-harness",
            default="claude-code",
            choices=("claude-code", "codex"),
        )
        command.add_argument("--harness-auth", choices=("broker", "account"))
        command.add_argument(
            "--claude-broker-provider", choices=("claude-code", "claude-code-corp")
        )
        command.add_argument(
            "--dry-run",
            action="store_true",
            help="print the plan without calls or writes",
        )
    topic_run.add_argument("--clusters", help="comma-separated cluster IDs")
    topic_run.add_argument("--questions", help="comma-separated question IDs")
    topic_run.add_argument("--run", help="existing topic run ID to resume")
    topic_run.add_argument(
        "--overlay-digest",
        help="overlay digest from the research desk plan (defaults to the saved digest on resume)",
    )
    topic_run.add_argument(
        "--release-confirmed-hold", metavar="ARM=USD",
        help="release a hold confirmed unbilled by the provider, without making calls",
    )
    topic_run.add_argument(
        "--max-usd", type=float, help="spend cap (default: topic cap or $25)"
    )
    topic_run.add_argument(
        "--max-model-calls",
        type=int,
        help="cumulative limit (default: two per question plus one per cell for query writing)",
    )
    topic_run.add_argument("--state-root", help="state root (default: the host's)")
    topic_run.add_argument(
        "--expect-topic-digest", help="approved topic file SHA-256 digest"
    )
    topic_run.add_argument(
        "--expect-set-digest", help="approved frozen file SHA-256 digest"
    )
    topic_run.set_defaults(func=_topic_run)
    topic_refresh.add_argument(
        "--run", required=True, help="previous topic run id or directory"
    )
    topic_refresh.add_argument(
        "--all", action="store_true", help="refresh every frozen question"
    )
    topic_refresh.add_argument(
        "--topic", help="original topic file path for a moved or legacy topic"
    )
    topic_refresh.add_argument(
        "--state-root", help="state root (default: the previous run's or the host's)"
    )
    topic_refresh.add_argument(
        "--overlay-digest", help="overlay digest from the refreshed research desk plan"
    )
    topic_refresh.set_defaults(func=_topic_refresh)
    topic_diff = topic_sub.add_parser("diff", help="compare two completed topic briefs")
    topic_diff.add_argument(
        "--run",
        action="append",
        required=True,
        help="topic run id or directory, given twice",
    )
    topic_diff.add_argument("--state-root", help="state root (default: the host's)")
    topic_diff.set_defaults(func=_topic_diff)
    topic_export = topic_sub.add_parser(
        "export", help="export a verified brief offline"
    )
    topic_export.add_argument("--run", required=True, help="topic run id or directory")
    topic_export.add_argument("--format", required=True, choices=("kb",))
    topic_export.add_argument(
        "--out", required=True, type=Path, help="output directory"
    )
    topic_export.add_argument(
        "--schema", type=Path, help="override the KB export schema"
    )
    topic_export.add_argument(
        "--merge",
        action="store_true",
        help="preserve marked hand-added sections and text outside the export markers",
    )
    topic_export.add_argument("--state-root", help="state root (default: the host's)")
    topic_export.set_defaults(func=_topic_export)
    topic_grade = topic_sub.add_parser(
        "grade", help="verify claims and grade sources and agreement"
    )
    topic_brief = topic_sub.add_parser(
        "brief", help="write an answer brief from verified topic claims"
    )
    for command in (topic_grade, topic_brief):
        _add_worker_class_flags(command, "extractor", "judge")
        command.add_argument("--run", required=True, help="topic run id or directory")
        command.add_argument("--state-root", help="state root (default: the host's)")
        for role in ("extractor", "judge"):
            command.add_argument(f"--{role}-model", help="fixed model id")
            command.add_argument(
                f"--{role}-harness",
                default="claude-code",
                choices=("claude-code", "codex"),
            )
        command.add_argument("--harness-auth", choices=("broker", "account"))
        command.add_argument(
            "--claude-broker-provider", choices=("claude-code", "claude-code-corp")
        )
        command.add_argument(
            "--judge-timeout-seconds", type=float, default=DEFAULT_JUDGE_TIMEOUT_SECONDS
        )
        command.add_argument(
            "--max-model-calls",
            type=int,
            help="cumulative model-call limit for this pass (default: the run's limit)",
        )
    topic_grade.add_argument(
        "--seed", type=int, help="blinding shuffle seed (recorded)"
    )
    topic_grade.add_argument("--workers", type=int, default=4)
    _add_load_flags(topic_grade)
    topic_grade.set_defaults(func=_gated(_topic_grade))
    topic_brief.add_argument("--out", help="output directory (default: <run>/brief)")
    topic_brief.add_argument(
        "--attempts",
        type=int,
        choices=range(1, 5),
        default=2,
        help="writer attempts per answer (default: 2)",
    )
    topic_brief.add_argument(
        "--keep-rejected",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="save rejected answer writer replies in a local JSONL sidecar (default: on)",
    )
    topic_brief.add_argument(
        "--questions",
        help="comma-separated question IDs to rerun in an existing answer brief",
    )
    topic_brief.add_argument(
        "--style",
        choices=("answers", "playbook"),
        default="answers",
        help="answers (default) or also write a playbook for a practice topic",
    )
    topic_brief.set_defaults(func=_topic_brief)
    persona = sub.add_parser("persona", help="PRB: persona research bench")
    persona_sub = persona.add_subparsers(dest="persona_command", required=True)
    persona_init = persona_sub.add_parser("init", help="write a persona spec template")
    persona_init.add_argument(
        "path", type=Path, nargs="?", default=Path("persona.yaml")
    )
    persona_init.set_defaults(func=_persona_init)
    persona_research = persona_sub.add_parser(
        "research", help="build a public professional research pack"
    )
    persona_research.add_argument(
        "--persona", type=Path, required=True, help="persona spec YAML"
    )
    persona_research.add_argument(
        "--recipe",
        type=Path,
        help="recipe YAML (defaults to the newest published study)",
    )
    persona_research.add_argument(
        "--max-usd", required=True, help="maximum total spend, including extraction"
    )
    persona_research.add_argument(
        "--out", type=Path, default=Path("persona-pack"), help="new pack directory"
    )
    persona_research.add_argument(
        "--optout",
        type=Path,
        help="additional local opt-out list, including your own handles",
    )
    persona_research.add_argument(
        "--extractor-model", help="bounded extractor model ID"
    )
    persona_research.add_argument(
        "--firecrawl-tools", type=Path, help="reviewed Firecrawl tool contracts JSON"
    )
    persona_research.set_defaults(func=_persona_research)
    persona_remeasure = persona_sub.add_parser(
        "remeasure",
        help="refresh a research pack's public accounts and compare metrics",
    )
    persona_remeasure.add_argument(
        "--pack", type=Path, required=True, help="existing research pack directory"
    )
    persona_remeasure.add_argument(
        "--baseline",
        type=Path,
        help="local CSV with followers, posts_per_week and/or engagement_rate",
    )
    persona_remeasure.add_argument(
        "--baseline-posts",
        type=Path,
        help="local post analytics CSV with published and impressions",
    )
    persona_remeasure.add_argument(
        "--max-usd", help="maximum spend for the refresh (defaults to the pack's cap)"
    )
    persona_remeasure.add_argument(
        "--optout", type=Path, help="additional local opt-out list"
    )
    persona_remeasure.add_argument(
        "--extractor-model", help="bounded extractor model ID"
    )
    persona_remeasure.add_argument(
        "--firecrawl-tools", type=Path, help="reviewed Firecrawl tool contracts JSON"
    )
    persona_remeasure.set_defaults(func=_persona_remeasure)
    persona_set = persona_sub.add_parser("set", help="work with frozen study sets")
    persona_set_sub = persona_set.add_subparsers(dest="persona_set_command", required=True)
    persona_validate = persona_set_sub.add_parser("validate", help="check a study set and its panel")
    persona_validate.add_argument("--set", required=True, help="catalogs/persona/<set>.yaml id")
    persona_validate.set_defaults(func=_persona_set_validate)
    persona_truth = persona_sub.add_parser("truth", help="capture same-day reference values")
    persona_truth_sub = persona_truth.add_subparsers(dest="persona_truth_command", required=True)
    truth_capture = persona_truth_sub.add_parser("capture", help="write the UTC day's truth.jsonl")
    truth_capture.add_argument("--set", required=True, help="catalogs/persona/<set>.yaml id")
    truth_capture.add_argument("--run-dir", help="study directory shared with later stages")
    truth_capture.add_argument("--max-usd", required=True, help="approved shared study spend cap")
    truth_capture.add_argument("--x-request-max-usd", help="billing upper bound for each X API attempt")
    truth_capture.set_defaults(func=_persona_truth_capture)
    persona_run = persona_sub.add_parser(
        "run", help="plan or execute the persona benchmark"
    )
    persona_run.add_argument(
        "--set", required=True, help="catalogs/persona/<set>.yaml id"
    )
    persona_run.add_argument(
        "--run-dir", help="study directory shared with later stages"
    )
    persona_run.add_argument(
        "--max-usd", required=True, help="approved shared study spend cap"
    )
    persona_run.add_argument(
        "--arm-max-usd", help="maximum spend for each individual arm"
    )
    persona_run.add_argument(
        "--x-request-max-usd", help="billing upper bound used by truth capture"
    )
    persona_run.add_argument(
        "--extractor-model",
        help="pinned model for writing and extracting: the bounded API model, "
        "or the Claude model with --extractor-harness",
    )
    persona_run.add_argument(
        "--extractor-harness",
        choices=("claude-code",),
        help="write queries and extract on the Claude subscription harness "
        "instead of the paid OpenAI API",
    )
    persona_run.add_argument("--harness-auth", choices=("broker", "account"))
    persona_run.add_argument(
        "--claude-broker-provider", choices=("claude-code", "claude-code-corp")
    )
    persona_run.add_argument(
        "--judge-timeout-seconds",
        type=float,
        default=DEFAULT_JUDGE_TIMEOUT_SECONDS,
        help="per-call time limit for a harness writer or extractor",
    )
    persona_run.add_argument(
        "--recipe",
        type=Path,
        help="recipe YAML (explicit seed required for the first study)",
    )
    persona_run.add_argument(
        "--firecrawl-tools",
        type=Path,
        help="reviewed Alexandria tool contracts as JSON",
    )
    persona_run.add_argument(
        "--dry-run",
        action="store_true",
        help="print the full study plan without calls or writes",
    )
    persona_run.add_argument(
        "--workers", type=int, default=4, help="concurrent task workers (default: 4)"
    )
    persona_run.add_argument(
        "--questions", help="comma-separated cell IDs to inspect in the dry run"
    )
    persona_run.add_argument(
        "--approved-plan", type=Path, help="reviewed JSON output from --dry-run"
    )
    _add_load_flags(persona_run)
    _add_worker_class_flags(persona_run, "extractor")
    persona_run.set_defaults(func=_gated(_persona_run))
    persona_grade = persona_sub.add_parser(
        "grade", help="score a completed persona run"
    )
    persona_grade.add_argument("--set", required=True, help="the frozen study set ID")
    persona_grade.add_argument("--run-dir", help="existing study directory")
    persona_grade.add_argument(
        "--max-usd", required=True, help="approved shared study spend cap"
    )
    persona_grade.add_argument(
        "--seed", type=int, help="recorded seed for blind ordering and intervals"
    )
    persona_grade.add_argument(
        "--judge-model",
        help="judge model ID: the bounded API model (defaults to the run's extractor), "
        "or the harness model with --judge-harness",
    )
    for role in ("extractor", "judge"):
        persona_grade.add_argument(
            f"--{role}-harness",
            choices=("claude-code", "codex"),
            help=f"run grading {'extraction' if role == 'extractor' else 'judging'} on "
            "this subscription harness instead of the paid API",
        )
    persona_grade.add_argument(
        "--extractor-model",
        help="grade-time extraction model ID, with --extractor-harness",
    )
    persona_grade.add_argument("--harness-auth", choices=("broker", "account"))
    persona_grade.add_argument(
        "--claude-broker-provider", choices=("claude-code", "claude-code-corp")
    )
    persona_grade.add_argument(
        "--judge-timeout-seconds", type=float, default=DEFAULT_JUDGE_TIMEOUT_SECONDS
    )
    _add_load_flags(persona_grade)
    _add_worker_class_flags(persona_grade, "extractor", "judge")
    persona_grade.set_defaults(func=_gated(_persona_grade))
    persona_report = persona_sub.add_parser(
        "report", help="render a graded persona study offline"
    )
    persona_publish = persona_sub.add_parser(
        "publish", help="publish a graded persona study offline"
    )
    for command in (persona_report, persona_publish):
        command.add_argument(
            "--run-dir", "--run", required=True, type=Path, help="graded study directory"
        )
        command.add_argument(
            "--optout", type=Path, help="additional optout.txt to apply at publication"
        )
    persona_report.set_defaults(func=_persona_report)
    persona_publish.add_argument(
        "--to", required=True, type=Path, help="reports/<yyyy-mm-dd>-<slug>/"
    )
    persona_publish.add_argument(
        "--replace", action="store_true", help="refresh the same published study bundle"
    )
    persona_publish.set_defaults(func=_persona_publish)
    persona_import = persona_sub.add_parser(
        "import", help="add native-harness evidence to a study"
    )
    persona_import.add_argument(
        "--set", required=True, help="catalogs/persona/<set>.yaml id"
    )
    persona_import.add_argument("--run-dir", help="existing study directory")
    persona_import.add_argument("--arm", required=True, help="native arm name")
    persona_import.add_argument(
        "--records", required=True, type=Path, help="common evidence records in JSONL"
    )
    persona_import.set_defaults(func=_persona_import)
    bakeoff = sub.add_parser(
        "bakeoff", help="WSB web search bakeoff reports, bundles, and explain"
    )
    bakeoff_sub = bakeoff.add_subparsers(dest="bakeoff_command", required=True)
    bakeoff_report = bakeoff_sub.add_parser(
        "report",
        help="write the comparative Markdown and JSON bakeoff report for a suite run",
    )
    bakeoff_report.add_argument(
        "run_root", help="suite run root containing runner-state.json"
    )
    bakeoff_report.add_argument(
        "--output-dir", help="report directory (default <run_root>/reports)"
    )
    bakeoff_report.add_argument(
        "--price-table", help="override config/price-table.yaml"
    )
    bakeoff_report.set_defaults(func=_bakeoff_report)
    bakeoff_grade = bakeoff_sub.add_parser(
        "grade", help="grade captured live bakeoff cells"
    )
    bakeoff_grade.add_argument("run_dir", help="run directory or suite run directory")
    bakeoff_grade.add_argument(
        "--judge-harness", choices=("claude-code", "codex"), default="claude-code"
    )
    bakeoff_grade.add_argument("--judge-model")
    bakeoff_grade.add_argument(
        "--second-judge-harness", "--second-judge", choices=("claude-code", "codex")
    )
    bakeoff_grade.add_argument("--second-judge-model")
    bakeoff_grade.add_argument(
        "--judge-max-tokens",
        type=int,
        default=DEFAULT_JUDGE_MAX_TOTAL_TOKENS,
        help="per-judge-call token budget, boot context and cache reads included",
    )
    bakeoff_grade.add_argument(
        "--judge-timeout-seconds", type=float, default=DEFAULT_JUDGE_TIMEOUT_SECONDS
    )
    bakeoff_grade.add_argument(
        "--wheelhouse",
        type=Path,
        help="verified offline wheel cache for GAP execution grading",
    )
    bakeoff_grade.add_argument("--regrade", action="store_true")
    bakeoff_grade.add_argument("--dry-run", action="store_true")
    bakeoff_grade.add_argument("--harness-auth", choices=("broker", "account"))
    _add_worker_class_flags(bakeoff_grade, "judge", "second-judge")
    bakeoff_grade.set_defaults(func=_bakeoff_grade)
    bakeoff_bundle = bakeoff_sub.add_parser(
        "bundle",
        help="assemble the reproducibility bundle and published headline report for a suite run",
    )
    bakeoff_bundle.add_argument(
        "run_root", help="suite run root containing runner-state.json"
    )
    bakeoff_bundle.add_argument(
        "--output-dir", help="publication directory (default <run_root>/publication)"
    )
    bakeoff_bundle.add_argument(
        "--include-raw-transcripts",
        action="store_true",
        help="operator opt-in: keep transcript text and harness stderr (credentials still stripped)",
    )
    bakeoff_bundle.add_argument(
        "--price-table", help="override config/price-table.yaml"
    )
    bakeoff_bundle.add_argument(
        "--no-archive", action="store_true", help="skip the shareable .tar.gz"
    )
    bakeoff_bundle.set_defaults(func=_bakeoff_bundle)
    bakeoff_verify = bakeoff_sub.add_parser(
        "verify",
        help="re-derive a bundle's aggregates from its own records and check its files",
    )
    bakeoff_verify.add_argument("bundle_dir", help="reproducibility bundle directory")
    bakeoff_verify.set_defaults(func=_bakeoff_verify)
    bakeoff_explain = bakeoff_sub.add_parser(
        "explain", help="show which dimension each arm failed on one task"
    )
    bakeoff_explain.add_argument(
        "run", help="suite run root, reproducibility bundle, or suite run id"
    )
    bakeoff_explain.add_argument("--task", required=True, help="task id")
    bakeoff_explain.add_argument("--price-table", help="override the run's price table")
    bakeoff_explain.set_defaults(func=_bakeoff_explain)
    domains = sub.add_parser("domains", help="DSB scorecard and hypothesis explanation")
    domain_sub = domains.add_subparsers(dest="domain_command", required=True)
    domain_report = domain_sub.add_parser(
        "report", help="score a normalized domain run"
    )
    domain_report.add_argument("run", help="JSON file with run_id and scored outcomes")
    domain_report.add_argument("--output-dir")
    domain_report.set_defaults(func=_domain_report)
    explain = domain_sub.add_parser(
        "explain", help="render one hypothesis from a scorecard"
    )
    explain.add_argument("report", help="generated report.json")
    explain.add_argument("--hypothesis", required=True)
    explain.set_defaults(func=_domain_explain)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.worker_classes = _worker_class_options(args)
        return int(args.func(args))
    except (
        HostUnavailable,
        SchemaError,
        RunnerError,
        ReportError,
        DomainReportError,
        RetrievalLaneError,
        AgentLaneError,
    ) as exc:
        print(f"sew: error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
