"""The Insight work-unit CLI entry points."""

import os
import signal
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from threading import Event

from ..host import HostUnavailable


def _run(args):
    from ..kernel.model import environment_model
    from ..kernel.runner import run_bundle

    try:
        attempt_raw = os.environ.get("WORK_UNIT_ATTEMPT", "1")
        if (
            not attempt_raw.isascii()
            or not attempt_raw.isdecimal()
            or int(attempt_raw) < 1
        ):
            raise ValueError
        attempt = int(attempt_raw)
    except ValueError:
        print("Invalid WORK_UNIT_ATTEMPT.", file=sys.stderr)
        return 1
    cancelled = Event()

    def cancel(_signum, _frame):
        cancelled.set()

    try:
        with ExitStack() as stack:
            for signum in (signal.SIGTERM, signal.SIGINT):
                previous = signal.signal(signum, cancel)
                stack.callback(signal.signal, signum, previous)
            return run_bundle(
                args.bundle.absolute(),
                args.out.absolute(),
                attempt,
                factory=lambda unit: environment_model(unit, cancelled),
                cancelled=cancelled,
            )
    except (OSError, ValueError):
        print("Could not write unit runner files.", file=sys.stderr)
        return 1


def _conformance(args):
    from ..kernel import CommandKernel, HostKernel, KernelError, LocalKernel
    from ..kernel.conformance import conformance

    try:
        with ExitStack() as stack:
            controls = os.environ.get("WORK_UNIT_FIXTURE_CONTROL_DIR")
            if args.kernel != "command" and args.kernel_command is not None:
                raise KernelError(
                    "invalid_request", "--kernel-command requires --kernel command."
                )
            if args.kernel == "local":
                controls = controls or stack.enter_context(
                    tempfile.TemporaryDirectory(prefix="sew-unit-controls-")
                )
                kernel = stack.enter_context(LocalKernel(fixture_controls=controls))
            elif args.kernel == "command":
                kernel = CommandKernel(args.kernel_command or "")
            else:
                kernel = HostKernel()
            if not controls:
                raise KernelError(
                    "invalid_request",
                    "Set WORK_UNIT_FIXTURE_CONTROL_DIR to the fixture's shared control directory.",
                )
            return conformance(kernel, Path(controls).resolve())
    except (KernelError, HostUnavailable) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def add_unit_parser(insight_sub):
    unit = insight_sub.add_parser("unit", help="run or test a work-unit/v1 kernel")
    commands = unit.add_subparsers(dest="unit_command", required=True)
    run = commands.add_parser(
        "run", help="run one pinned bundle using kernel-provided model access"
    )
    run.add_argument(
        "--bundle", type=Path, required=True, help="input bundle directory"
    )
    run.add_argument("--out", type=Path, required=True, help="runner output directory")
    run.set_defaults(func=_run)
    check = commands.add_parser(
        "conformance", help="run the offline work-unit/v1 conformance vectors"
    )
    check.add_argument(
        "--kernel",
        choices=("local", "host", "command"),
        default="local",
        help="kernel to test (default local)",
    )
    check.add_argument(
        "--kernel-command", help="external command prefix for the Command kernel"
    )
    check.set_defaults(func=_conformance)
