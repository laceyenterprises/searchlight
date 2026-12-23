"""Command-line adapters for offline planning and single-user topic drafts."""

from __future__ import annotations

import getpass
import json
import os
import re
import warnings
from contextlib import nullcontext
from dataclasses import asdict
from fcntl import LOCK_EX, flock
from pathlib import Path

import yaml

from ..host import StandaloneHost
from ..providers import UrllibTransport
from ..topic.artifacts import json_bytes, write_artifact
from ..topic.catalog import load_topic, parse_topic
from ..topic.expansion import topic_document
from ..topic.guards import private_path
from .credentials import RunKeys
from .deployment import RETENTION_MODES, load_deployment
from .drafts import Draft, ExpansionCall, ExpansionReply, expand, freeze
from .options import ExpansionOptions, catalog, kit_catalog
from .planner import plan
from .request import RodError, load_request, read_json
from .transport import RunTransport, model_target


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
    root = _state_dir("receipts")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_artifact(
        private_path(root / f"{receipt['draft_id']}.json"), json_bytes(receipt)
    )


def _direct_expansion(call: ExpansionCall) -> ExpansionReply:
    """Send one direct OpenAI request with no tools, redirects or retries."""
    if call.target.provider != "openai" or call.target.execution != "api":
        raise RodError(
            "The standalone expansion adapter requires a direct OpenAI API model."
        )
    body = {
        "model": call.target.model,
        "max_completion_tokens": call.max_output_tokens,
        "messages": [{"role": "user", "content": json.dumps(call.payload)}],
        "response_format": {"type": "json_object"},
    }
    key_scope = call.key_scope
    if key_scope is None and call.keys == "byok":
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            key_scope = RunKeys("byok", {"openai": getpass.getpass("OpenAI API key: ")})
    owns_scope = call.key_scope is None
    key_scope = key_scope or RunKeys(call.keys)
    target = model_target(call.target)
    with key_scope.scope() if owns_scope else nullcontext(key_scope):
        transport = RunTransport(
            call.options,
            call.deployment,
            key_scope,
            [target],
            guard=call.guard,
            cap=call.options.max_usd,
            transport=UrllibTransport(follow_redirects=False),
        )
        try:
            transport.preflight()
            response = transport.request(
                "POST", target.url, headers={}, json_body=body, timeout_seconds=60
            )
            if response.status_code != 200:
                raise RodError("Unusable expansion response.")
            # Keep the scope active through decoding and credential echo checks.
            reply = _expansion_reply(response.body)
            if key_scope.contains(reply.document):
                raise RodError("Unusable expansion response.")
            return reply
        finally:
            transport.close()


def _expansion_reply(data) -> ExpansionReply:
    choice = data["choices"][0]
    if choice["finish_reason"] != "stop":
        raise RodError("Incomplete expansion response.")
    raw_usage = data.get("usage") or {}
    prompt_tokens = raw_usage.get("prompt_tokens")
    completion_tokens = raw_usage.get("completion_tokens")
    cached_tokens = (raw_usage.get("prompt_tokens_details") or {}).get(
        "cached_tokens", 0
    )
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
    document = json.loads(choice["message"]["content"])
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
    # Check the receipt destination before authorizing a call.
    _state_dir("receipts")
    if args.retention == "standard":
        _state_dir("drafts")
    draft = expand(
        topic,
        deployment,
        model=_direct_expansion,
        options=options,
        acknowledged_no_retention=args.ack_no_retention,
        acknowledged_non_reproducible=args.ack_non_reproducible,
        record_receipt=_record_receipt,
    )
    if draft.retention == "standard":
        _persist(draft)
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


def register(sub) -> None:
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
