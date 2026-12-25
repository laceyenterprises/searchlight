"""The Insight work-unit CLI entry points."""

import argparse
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
    from ..kernel.fixture import absolute_control_dir

    try:
        with ExitStack() as stack:
            if args.kernel != "command" and args.kernel_command is not None:
                raise KernelError(
                    "invalid_request", "--kernel-command requires --kernel command."
                )
            control_dir = args.fixture_controls or os.environ.get(
                "WORK_UNIT_FIXTURE_CONTROL_DIR"
            )
            if not control_dir:
                if args.kernel != "local":
                    raise KernelError(
                        "invalid_request",
                        "Pass --fixture-controls or set WORK_UNIT_FIXTURE_CONTROL_DIR "
                        "to the fixture's shared control directory.",
                    )
                control_dir = stack.enter_context(
                    tempfile.TemporaryDirectory(prefix="sew-unit-controls-")
                )
            try:
                controls = absolute_control_dir(control_dir).resolve()
            except argparse.ArgumentTypeError as exc:
                raise KernelError("invalid_request", str(exc)) from None
            if args.kernel == "local":
                kernel = stack.enter_context(LocalKernel(fixture_controls=controls))
            elif args.kernel == "command":
                kernel = CommandKernel(args.kernel_command or "")
            else:
                kernel = HostKernel()
            return conformance(kernel, controls, wait_seconds=args.wait_seconds)
    except (KernelError, HostUnavailable) as exc:
        print(str(exc), file=sys.stderr)
        for note in getattr(exc, "__notes__", ()):
            print(note, file=sys.stderr)
        return 1


def _wait_seconds(value):
    try:
        seconds = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer from 1 to 900") from exc
    if not 1 <= seconds <= 900:
        raise argparse.ArgumentTypeError("must be an integer from 1 to 900")
    return seconds


def _replay_grade(args):
    from ..kernel import KernelError
    from .catalog import InsightError
    from .grade_replay import replay_grade

    try:
        replay_grade(
            args.host_state_root,
            args.checkpoint,
            args.replay_state_root,
            args.run,
            args.grading,
            progress=None,
        )
    except (InsightError, KernelError, OSError, KeyError, TypeError, ValueError) as exc:
        message = (
            str(exc)
            if isinstance(exc, InsightError)
            else "Could not read or replay the private grading inputs"
        )
        print(f"sew: error: {message}", file=sys.stderr)
        return 1
    print("Grade replay matched the host grading tree.")
    return 0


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
    from ..kernel.fixture import absolute_control_dir

    check.add_argument(
        "--fixture-controls",
        type=absolute_control_dir,
        help="shared control directory (fallback: WORK_UNIT_FIXTURE_CONTROL_DIR)",
    )
    check.add_argument(
        "--wait-seconds",
        type=_wait_seconds,
        metavar="N",
        help=(
            "seconds per state or signal wait and per vector settlement (1 to 900, "
            "default 20 for local and 180 for host or command)"
        ),
    )
    check.set_defaults(func=_conformance)
    replay = commands.add_parser(
        "replay-grade",
        help="privately verify a host grade using saved replies and captures",
    )
    replay.add_argument("--run", required=True, help="host run ID")
    replay.add_argument(
        "--grading", default="grading", help="host grading directory name"
    )
    replay.add_argument("--host-state-root", type=Path, required=True)
    replay.add_argument(
        "--checkpoint",
        type=Path,
        required=True,
        help="directory of saved unit checkpoints",
    )
    replay.add_argument("--replay-state-root", type=Path, required=True)
    replay.set_defaults(func=_replay_grade)
