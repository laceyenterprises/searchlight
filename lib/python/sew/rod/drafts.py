"""One-call topic expansion and in-memory TRP freeze. The caller owns storage."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import uuid4

import yaml

from ..cost_model import model_cost
from ..topic.artifacts import json_bytes, sha256
from ..topic.catalog import Question, Topic
from ..topic.expansion import single_expansion, topic_document
from ..topic.freeze import frozen_document
from ..topic.guards import OutboundGuard
from .budget import NO_BUDGET, BudgetContext, BudgetHooks, Cost
from .credentials import RunKeys, redact
from .deployment import Deployment, ModelRoute
from .options import ExpansionOptions, evaluate
from .request import Keys, Retention, RodError, finite_amount, request_validator

MAX_EXPANSION_OUTPUT = 2_048
MAX_EXPANSION_PROMPT_BYTES = 24_000


@dataclass(frozen=True, repr=False)
class ExpansionCall:
    target: ModelRoute
    payload: dict
    max_output_tokens: int
    keys: Keys
    zdr: dict | None
    guard: OutboundGuard
    options: ExpansionOptions
    deployment: Deployment
    key_scope: RunKeys | None


@dataclass(frozen=True, repr=False)
class ExpansionReply:
    document: dict | None
    usage: Mapping[str, object] | None = None
    error: str | None = None


class ExpansionFailure(RodError):
    """A content-free error reported by the expansion adapter."""


class ExpansionNotSent(ExpansionFailure):
    """The direct adapter refused the call before contacting the provider."""


class ExpansionRefused(ExpansionFailure):
    """The provider refused the call with HTTP 401, 403 or 429 and billed nothing.

    Runs record these statuses as zero spend, so expansions do too.
    """


@dataclass(frozen=True, repr=False)
class Draft:
    id: str
    state: Literal["expanding", "awaiting_review", "frozen"]
    topic: Topic
    retention: Retention
    keys: Keys
    expires_at: datetime | None
    reviewed: Topic | None = None
    receipt: dict | None = None
    frozen_set: dict | None = None

    def require_current(self) -> None:
        if self.expires_at is not None and datetime.now(UTC) >= self.expires_at:
            raise RodError("Topic draft has expired.")


def require_acknowledgements(
    retention: Retention,
    *,
    acknowledged_no_retention: bool,
    acknowledged_non_reproducible: bool,
) -> None:
    if retention != "standard" and (
        acknowledged_no_retention is not True
        or acknowledged_non_reproducible is not True
    ):
        raise RodError("Both acknowledgements are required for no capture or ZDR.")


def _upper_cost(payload: dict, model: str, deployment: Deployment) -> float | None:
    # Bound tokens by UTF-8 bytes of the serialized user message plus envelope
    # overhead. The default transport sends one user message and supplies no tools.
    usage = {
        "accounting_source": "estimate",
        "input": len(json.dumps(payload).encode("utf-8")) + 256,
        "output": MAX_EXPANSION_OUTPUT,
        "cache_write": 0,
    }
    if usage["input"] > MAX_EXPANSION_PROMPT_BYTES:
        raise RodError("The topic exceeds the one-call expansion input limit.")
    return model_cost(model, usage, deployment.prices)["amount_usd"]


def expand(
    topic: Topic,
    deployment: Deployment,
    *,
    model: Callable[[ExpansionCall], ExpansionReply],
    options: ExpansionOptions = ExpansionOptions(),
    hooks: BudgetHooks = NO_BUDGET,
    budget_context: BudgetContext | None = None,
    acknowledged_no_retention: bool = False,
    acknowledged_non_reproducible: bool = False,
    record_receipt: Callable[[dict], None] | None = None,
    byok: Mapping[str, str] | None = None,
    draft_id: str | None = None,
) -> Draft:
    """Admit and meter a single call. The caller settles the operation."""
    keys = RunKeys(options.keys, byok) if byok is not None else None
    private = options.retention != "standard"
    scope = keys.scope(private=private) if keys is not None else redact(private=private)
    with scope:
        return _expand(
            topic,
            deployment,
            model,
            options,
            hooks,
            budget_context,
            acknowledged_no_retention,
            acknowledged_non_reproducible,
            record_receipt,
            keys,
            draft_id,
        )


def _expand(
    topic,
    deployment,
    model,
    options,
    hooks,
    budget_context,
    acknowledged_no_retention,
    acknowledged_non_reproducible,
    record_receipt,
    keys,
    draft_id,
):
    decision = evaluate(options, deployment, budget_context)
    if not decision["available"]:
        raise RodError(decision["reason"])
    require_acknowledgements(
        options.retention,
        acknowledged_no_retention=acknowledged_no_retention,
        acknowledged_non_reproducible=acknowledged_non_reproducible,
    )
    target = deployment.expansion
    payload, accept = single_expansion(topic, target.model, max_questions=10)
    if keys is not None and keys.contains(payload):
        raise RodError("An API key appears in the topic.")
    upper_cost = _upper_cost(payload, target.model, deployment)
    if upper_cost is None:
        raise RodError(
            "The expansion model is unpriced. A capped call requires a list price."
        )
    decision = evaluate(
        options, deployment, budget_context, expansion_estimate=upper_cost
    )
    if not decision["available"]:
        raise RodError(decision["reason"])
    if not hooks.admit(options.max_usd):
        raise RodError("The budget did not admit the expansion cap.")

    draft = Draft(
        draft_id or uuid4().hex,
        "expanding",
        topic,
        options.retention,
        options.keys,
        None,
    )
    basis = decision["expansion"].get("zdr")
    call = ExpansionCall(
        target,
        payload,
        MAX_EXPANSION_OUTPUT,
        options.keys,
        basis,
        OutboundGuard(topic.never_send),
        options,
        deployment,
        keys,
    )
    cost: Cost = "unknown"
    counts = {}
    call_id = uuid4().hex
    started_at = datetime.now(UTC)
    hooks.call_started(call_id)
    try:
        reply = model(call)
        if reply.usage is not None:
            counts = {
                key: reply.usage[key]
                for key in ("input", "output", "cached_input", "cache_write")
                if type(reply.usage.get(key)) is int and reply.usage[key] >= 0
            }
            if "input" in counts and "output" in counts:
                price = model_cost(
                    target.model,
                    {**counts, "accounting_source": "provider"},
                    deployment.prices,
                )["amount_usd"]
                if finite_amount(price):
                    cost = price
    except (ExpansionNotSent, ExpansionRefused):
        cost = 0.0
        raise
    except ExpansionFailure:
        raise
    except Exception:
        raise RodError("The expansion model call failed.") from None
    finally:
        hooks.call_finished(call_id, cost)
        finished_at = datetime.now(UTC)
        receipt = {
            "draft_id": draft.id,
            "call_id": call_id,
            "provider": target.provider,
            "model": target.model,
            "started_at": started_at.isoformat(),
            "finished_at": finished_at.isoformat(),
            "tokens": counts,
            "cost_usd": cost,
            "max_usd": options.max_usd,
        }
        if basis is not None:
            receipt["zdr_basis"] = basis["label"]
        if record_receipt is not None:
            record_receipt(receipt)
    if cost != "unknown" and cost > options.max_usd:
        raise RodError("The provider reported expansion spend above the cap.")
    if reply.error:
        raise RodError(reply.error)
    if keys is not None and keys.contains(reply.document):
        raise RodError("Unusable expansion response.")
    try:
        reviewed = accept(reply.document)
    except Exception:
        reviewed = None
    if reviewed is None:
        raise RodError("Unusable expansion reply.")
    expires = (
        finished_at + timedelta(hours=1) if options.retention != "standard" else None
    )
    return replace(
        draft,
        state="awaiting_review",
        reviewed=reviewed,
        receipt=receipt,
        expires_at=expires,
    )


def encode_topic(topic: Topic) -> str:
    return yaml.safe_dump(topic_document(topic), sort_keys=False, allow_unicode=True)


def freeze(draft: Draft, *, questions: list[str] | None = None) -> Draft:
    """Freeze reviewed questions with the same document contract as TRP."""
    draft.require_current()
    if draft.reviewed is None or (
        draft.state != "awaiting_review"
        and not (draft.state == "frozen" and questions is not None)
    ):
        raise RodError("Only a topic draft awaiting review can be frozen.")
    reviewed = draft.reviewed
    if questions is not None:
        if (
            not request_validator()
            .evolve(schema={"$ref": "#/$defs/questions"})
            .is_valid(questions)
        ):
            raise RodError("Provide one to ten non-empty reviewed questions.")
        reviewed = replace(
            reviewed, questions=tuple(Question(text) for text in questions), clusters=()
        )
    document = frozen_document(
        draft.topic,
        reviewed=reviewed,
        set_id=draft.id,
        topic_digest=sha256(encode_topic(draft.topic).encode("utf-8")),
        expansion_digest=(
            draft.frozen_set["expansion_digest"]
            if draft.frozen_set is not None
            else sha256(json_bytes(topic_document(draft.reviewed)))
        ),
    )
    return replace(draft, state="frozen", reviewed=reviewed, frozen_set=document)
