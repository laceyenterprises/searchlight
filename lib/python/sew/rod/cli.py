"""Command-line adapters for offline planning and single-user topic drafts."""

from __future__ import annotations

import getpass
import json
import os
import re
import sys
import warnings
from contextlib import closing, nullcontext
from dataclasses import asdict
from fcntl import LOCK_EX, flock
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from tempfile import TemporaryFile

import yaml

from ..host import StandaloneHost
from ..providers import UrllibTransport
from ..topic.artifacts import json_bytes, write_artifact
from ..topic.catalog import TopicError, load_topic, parse_topic
from ..topic.expansion import topic_document
from ..topic.guards import private_path
from .credentials import ALIASES, RunKeys
from .deployment import RETENTION_MODES, load_deployment
from .drafts import (
    Draft,
    ExpansionCall,
    ExpansionFailure,
    ExpansionNotSent,
    ExpansionRefused,
    ExpansionReply,
    expand,
    freeze,
)
from .jobs import cli_audit, prepare_state_root
from .options import ExpansionOptions, catalog, kit_catalog
from .planner import plan
from .request import RodError, decode_json, load_request, read_json
from .transport import CallAdmissionRefused, RequestBlocked, RequestNotSent, RunTransport, TransportError, model_target


def _state_dir(kind: str) -> Path:
    return private_path(StandaloneHost().state_root() / "rod" / kind)


def _draft_path(draft_id: str) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,47}", draft_id):
        raise RodError("Invalid topic draft ID.")
    return private_path(_state_dir("drafts") / f"{draft_id}.json")


def _persist(draft: Draft) -> None:
    if draft.retention != "standard":
        raise RodError("No capture and ZDR drafts stay in memory.")
    path = _draft_path(draft.id)
    prepare_state_root(StandaloneHost().state_root() / "rod")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_artifact(
        path,
        json_bytes(
            {
                "id": draft.id,
                "state": draft.state,
                "topic": topic_document(draft.topic),
                "reviewed": topic_document(draft.reviewed) if draft.reviewed else None,
                "keys": draft.keys,
                "receipt": draft.receipt,
                "frozen_set": draft.frozen_set,
            }
        ),
    )


def _read_draft(draft_id: str) -> Draft | None:
    path = _draft_path(draft_id)
    if not path.is_file():
        return None
    row = read_json(path)
    try:
        if row["id"] != draft_id or row["keys"] not in {"host", "byok"}:
            raise ValueError
        # YAML decodes JSON's escaped surrogate pairs as separate code points.
        return Draft(
            row["id"],
            row["state"],
            parse_topic(yaml.safe_dump(row["topic"], allow_unicode=True)),
            "standard",
            row["keys"],
            None,
            reviewed=parse_topic(yaml.safe_dump(row["reviewed"], allow_unicode=True))
            if row["reviewed"]
            else None,
            receipt=row["receipt"],
            frozen_set=row["frozen_set"],
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        raise RodError("Invalid stored topic draft.") from None


def _record_receipt(receipt: dict) -> None:
    prepare_state_root(StandaloneHost().state_root() / "rod")
    root = _state_dir("receipts")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_artifact(
        private_path(root / f"{receipt['draft_id']}.json"), json_bytes(receipt)
    )


def _direct_expansion(
    call: ExpansionCall, *, current_deployment=None, admission_lock=None
) -> ExpansionReply:
    """Send one direct OpenAI request with no tools, redirects or retries."""
    if call.target.provider != "openai" or call.target.execution != "api":
        raise ExpansionNotSent(
            "The standalone expansion adapter requires a direct OpenAI API model."
        )
    body = {
        "model": call.target.model,
        "store": False,
        "max_completion_tokens": call.max_output_tokens,
        "messages": [{"role": "user", "content": json.dumps(call.payload)}],
        "response_format": {"type": "json_object"},
    }
    key_scope = call.key_scope
    if key_scope is None and call.keys == "byok":
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                key_scope = RunKeys(
                    "byok", {"openai": getpass.getpass("OpenAI API key: ")}
                )
        except (RodError, getpass.GetPassWarning, EOFError, OSError):
            raise ExpansionNotSent("A local OpenAI API key is required.") from None
    owns_scope = call.key_scope is None
    key_scope = key_scope or RunKeys(call.keys)
    target = model_target(call.target)
    with key_scope.scope() if owns_scope else nullcontext(key_scope):
        try:
            transport = RunTransport(
                call.options,
                call.deployment,
                key_scope,
                [target],
                guard=call.guard,
                cap=call.options.max_usd,
                current_deployment=current_deployment,
                admission_lock=admission_lock,
                transport=UrllibTransport(
                    follow_redirects=False, return_http_errors=True
                ),
            )
        except RodError as exc:
            raise ExpansionNotSent(str(exc)) from None
        try:
            try:
                transport.preflight()
            except RodError as exc:
                raise ExpansionNotSent(str(exc)) from None
            try:
                response = transport.request(
                    "POST", target.url, headers={}, json_body=body, timeout_seconds=60
                )
            except CallAdmissionRefused as exc:
                raise ExpansionNotSent(str(exc)) from None
            except (RequestNotSent, RequestBlocked):
                raise ExpansionNotSent("The expansion request was not sent.") from None
            except TransportError as exc:
                raise ExpansionFailure(str(exc)) from None
            if response.status_code == 429:
                raise ExpansionRefused(
                    "The expansion provider rate limited the request."
                )
            if response.status_code in {401, 403}:
                raise ExpansionRefused(
                    "The expansion provider rejected the API credential."
                )
            if response.status_code != 200:
                raise ExpansionFailure(
                    f"The expansion provider returned HTTP {response.status_code}."
                )
            # Keep the scope active through decoding and credential echo checks.
            reply = _expansion_reply(response.body)
            if key_scope.contains(reply.document):
                return ExpansionReply(None, reply.usage, "Unusable expansion response.")
            return reply
        finally:
            transport.close()


def _expansion_reply(data) -> ExpansionReply:
    if not isinstance(data, dict):
        return ExpansionReply(None, error="Unusable expansion response.")
    raw_usage = data.get("usage")
    raw_usage = raw_usage if isinstance(raw_usage, dict) else {}
    prompt_tokens = raw_usage.get("prompt_tokens")
    completion_tokens = raw_usage.get("completion_tokens")
    details = raw_usage.get("prompt_tokens_details")
    cached_tokens = details.get("cached_tokens", 0) if isinstance(details, dict) else 0
    usage = None
    if (
        type(prompt_tokens) is int
        and type(completion_tokens) is int
        and type(cached_tokens) is int
        and 0 <= cached_tokens <= prompt_tokens
        and completion_tokens >= 0
    ):
        usage = {
            "input": prompt_tokens - cached_tokens,
            "output": completion_tokens,
            "cached_input": cached_tokens,
            "cache_write": 0,
        }
    try:
        choice = data["choices"][0]
        if choice["finish_reason"] != "stop":
            return ExpansionReply(None, usage, "Incomplete expansion response.")
        document = json.loads(choice["message"]["content"])
    except (IndexError, KeyError, TypeError, ValueError):
        return ExpansionReply(None, usage, "Unusable expansion response.")
    return ExpansionReply(document, usage)


def _catalog(_args) -> int:
    print(json.dumps(catalog(load_deployment()), indent=2))
    return 0


def _kits(args) -> int:
    kits = kit_catalog(load_deployment())
    if args.json:
        print(json.dumps(kits, indent=2))
    else:
        for key, kit in kits.items():
            print(f"{key}  {kit['label']}")
    return 0


def _plan(args) -> int:
    document = plan(
        load_request(args.request), load_deployment(), get_draft=_read_draft
    )
    if args.json:
        print(json.dumps(document, indent=2, allow_nan=False))
        return 0
    estimate = document["estimate"]
    caps = document["caps"]
    print(
        f"{document['kit']} · {document['diligence']} · {document['retention']} · {document['keys']}"
    )
    print(
        f"{len(document['frozen_set']['questions'])} questions · {len(document['cells'])} cells"
    )
    print("Steps " + ", ".join(step["id"] for step in document["steps"]))
    if estimate["high_usd"] is not None:
        print(
            f"Estimate ${estimate['low_usd']:.4f}–${estimate['high_usd']:.4f} at list price"
        )
    if estimate["unpriced_setups"] or estimate["unpriced_steps"]:
        print(
            "Unpriced "
            + ", ".join([*estimate["unpriced_setups"], *estimate["unpriced_steps"]])
        )
    if estimate["high_is_modeled_upper_bound"]:
        print("The high estimate is an upper bound for the modeled workload.")
    minimum = document["compatibility"]["budget"].get("minimum_usd")
    if minimum is not None:
        print(f"Minimum cap with reservations ${minimum:.4f}")
    print(f"Caps ${caps['max_usd']:.2f} and {caps['max_model_calls']} model calls")
    if caps["deadline_minutes"] is not None:
        print(f"Deadline {caps['deadline_minutes']:g} minutes")
    print("No calls made. Nothing written.")
    return 0


def _expand(args) -> int:
    deployment = load_deployment()
    topic = load_topic(args.topic)
    options = ExpansionOptions(
        retention=args.retention,
        keys=args.keys,
        zdr_self_attested=tuple(args.zdr_self_attested),
        max_usd=args.max_usd,
    )
    for kind in (
        ("receipts", "drafts") if args.retention == "standard" else ("receipts",)
    ):
        path = _state_dir(kind)
        try:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            with TemporaryFile(dir=path):
                pass
        except OSError:
            raise RodError(
                f"Cannot write expansion {kind} in the state directory."
            ) from None

    failed_writes = []
    unsaved_cost = None

    def save_receipt(receipt):
        nonlocal unsaved_cost
        try:
            _record_receipt(receipt)
        except (OSError, TopicError):
            failed_writes.append("receipt")
            unsaved_cost = receipt["cost_usd"]

    try:
        draft = expand(
            topic,
            deployment,
            model=_direct_expansion,
            options=options,
            acknowledged_no_retention=args.ack_no_retention,
            acknowledged_non_reproducible=args.ack_non_reproducible,
            record_receipt=save_receipt,
        )
    except RodError as exc:
        if unsaved_cost is None:
            raise
        cost = "unknown" if unsaved_cost == "unknown" else f"${unsaved_cost:.6g}"
        raise RodError(
            f"{exc} Could not save expansion receipt (cost {cost})."
        ) from exc
    if draft.retention == "standard":
        try:
            _persist(draft)
        except (OSError, TopicError):
            failed_writes.append("draft")
    review = draft.reviewed
    questions = [
        *review.questions,
        *(question for cluster in review.clusters for question in cluster.questions),
    ]
    print(
        json.dumps(
            {
                "id": draft.id,
                "state": draft.state,
                "questions": [asdict(q) for q in questions],
                "receipt": draft.receipt,
            },
            indent=2,
        )
    )
    if failed_writes:
        raise RodError(f"Could not save expansion {' and '.join(failed_writes)}.")
    return 0


def _freeze(args) -> int:
    path = _draft_path(args.draft)
    if not path.is_file():
        raise RodError("Topic draft was not found.")
    questions = read_json(args.questions) if args.questions else None
    if args.questions and not isinstance(questions, list):
        raise RodError("Provide a JSON array of reviewed questions.")
    # Lock the directory rather than the atomically replaced draft file.
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        flock(fd, LOCK_EX)
        draft = _read_draft(args.draft)
        if draft is None:
            raise RodError("Topic draft was not found.")
        frozen = freeze(draft, questions=questions)
        _persist(frozen)
    finally:
        os.close(fd)
    print(json.dumps(frozen.frozen_set, indent=2))
    return 0


def _serve(args) -> int:
    from .config import load_config
    from .service import serve

    serve(load_config(profile=args.profile))
    return 0


def _change_user(args) -> int:
    from .accounts import Accounts
    from .config import load_enrollment_config

    host, defaults = load_enrollment_config()
    root = prepare_state_root(host.state_root("sew") / "rod")
    caps = {
        field: getattr(args, field)
        for field in ("monthly_usd", "per_run_usd")
        if getattr(args, field) is not None
    }
    accounts = Accounts(root, defaults)
    command = args.rod_users_command
    changes = caps | ({"role": args.role} if args.role else {})
    if command == "set" and not changes:
        raise RodError("Supply a role or budget cap to change.")
    with cli_audit(root, f"admin.users.{command}", args.login):
        if command == "add":
            accounts.add(args.login, args.role, caps)
        else:
            accounts.update(args.login, changes, actor=None)
    print("User enrolled." if command == "add" else "User updated.")
    return 0


def _run(args) -> int:
    from .config import load_config
    from .drafts import require_acknowledgements
    from .pipeline import _targets

    config = load_config()
    if config.auth_mode != "single-user":
        raise RodError("Use the authenticated HTTP API for a proxied desk.")
    try:
        supplied = (
            decode_json(sys.stdin.buffer.read())
            if args.plan == "-"
            else read_json(args.plan)
        )
        document = supplied.get("plan", supplied)
        if document["schema"] != "rod-plan/v1":
            raise ValueError
        retention, mode = document["retention"], document["keys"]
        if retention not in RETENTION_MODES or mode not in ("host", "byok"):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError):
        raise RodError("Provide the JSON plan issued by the desk.") from None
    require_acknowledgements(
        retention,
        acknowledged_no_retention=args.ack_no_retention,
        acknowledged_non_reproducible=args.ack_non_reproducible,
    )
    byok = {}
    if mode == "byok":
        try:
            targets = _targets(document, config.deployment)
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                for provider in sorted(
                    {ALIASES.get(t.credential, t.credential) for t in targets}
                ):
                    byok[provider] = getpass.getpass(f"{provider} API key: ")
        except (KeyError, TypeError, ValueError, EOFError, getpass.GetPassWarning):
            raise RodError("Could not read the plan's API keys securely.") from None
    body = {
        "plan": document,
        "confirm_token": args.confirm,
        "byok": byok,
        "acknowledged_no_retention": args.ack_no_retention,
        "acknowledged_non_reproducible": args.ack_non_reproducible,
    }
    headers = {"Content-Type": "application/json"}
    if config.origins:
        headers["Origin"] = config.origins[0]
    else:
        raise RodError("Configure an allowed origin for the CLI client.")
    connection = HTTPConnection("127.0.0.1", config.port, timeout=15)
    try:
        with closing(connection):
            connection.request("POST", "/v1/runs", json.dumps(body), headers)
            response = connection.getresponse()
            result = decode_json(response.read())
    except (OSError, HTTPException, ValueError):
        raise RodError("Could not reach the research desk.") from None
    if response.status != 202:
        raise RodError(result.get("error", "The desk refused the launch."))
    print(json.dumps(result, indent=2))
    return 0


def register(sub) -> None:
    from .accounts import USER_ROLES

    rod = sub.add_parser(
        "rod", help="plan research desk requests and review topic drafts"
    )
    commands = rod.add_subparsers(dest="rod_command", required=True)
    listing = commands.add_parser(
        "catalog", help="list the offline research desk catalog"
    )
    listing.add_argument(
        "--json", action="store_true", help="emit the catalog as JSON (default)"
    )
    listing.set_defaults(func=_catalog)
    kits = commands.add_parser("kits", help="list research desk kits")
    kits.add_argument(
        "--json", action="store_true", help="emit kit definitions as JSON"
    )
    kits.set_defaults(func=_kits)
    planning = commands.add_parser("plan", help="compile a research request offline")
    planning.add_argument("--request", required=True, help="rod-request/v1 JSON file")
    planning.add_argument(
        "--json", action="store_true", help="emit the topic, set and plan as JSON"
    )
    planning.set_defaults(func=_plan)
    expansion = commands.add_parser(
        "expand", help="make one capped call to propose questions"
    )
    expansion.add_argument("--topic", required=True, help="TRP topic YAML file")
    expansion.add_argument(
        "--max-usd", type=float, default=0.25, help="expansion spend cap (default 0.25)"
    )
    expansion.add_argument("--retention", choices=RETENTION_MODES, default="standard")
    expansion.add_argument("--keys", choices=("host", "byok"), default="host")
    expansion.add_argument(
        "--zdr-self-attested", action="append", default=[], metavar="PROVIDER"
    )
    expansion.add_argument("--ack-no-retention", action="store_true")
    expansion.add_argument("--ack-non-reproducible", action="store_true")
    expansion.set_defaults(func=_expand)
    freezing = commands.add_parser("freeze", help="freeze a reviewed topic draft")
    freezing.add_argument("--draft", required=True, help="topic draft ID")
    freezing.add_argument(
        "--questions", help="JSON array of replacement questions after review"
    )
    freezing.set_defaults(func=_freeze)
    serving = commands.add_parser("serve", help="start the research desk HTTP service")
    serving.add_argument(
        "--profile", choices=("team", "public"), help="override rod.profile"
    )
    serving.set_defaults(func=_serve)
    running = commands.add_parser(
        "run", help="launch a confirmed plan on the local desk"
    )
    running.add_argument(
        "--plan", required=True, help="JSON plan issued by the desk, or - for stdin"
    )
    running.add_argument(
        "--confirm",
        required=True,
        help="single-use confirmation token issued by the desk",
    )
    running.add_argument("--ack-no-retention", action="store_true")
    running.add_argument("--ack-non-reproducible", action="store_true")
    running.set_defaults(func=_run)
    users = commands.add_parser("users", help="manage desk enrollment offline")
    user_commands = users.add_subparsers(dest="rod_users_command", required=True)
    adding = user_commands.add_parser(
        "add", help="enroll a login in the private users file"
    )
    adding.add_argument("--login", required=True)
    adding.add_argument("--role", choices=USER_ROLES, required=True)
    adding.add_argument("--monthly-usd", type=float)
    adding.add_argument("--per-run-usd", type=float)
    adding.set_defaults(func=_change_user)
    setting = user_commands.add_parser(
        "set", help="change an enrolled login's role or budget caps"
    )
    setting.add_argument("--login", required=True)
    setting.add_argument("--role", choices=USER_ROLES)
    setting.add_argument("--monthly-usd", type=float)
    setting.add_argument("--per-run-usd", type=float)
    setting.set_defaults(func=_change_user)
