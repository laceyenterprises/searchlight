"""Compile final questions into TRP artifacts and an offline research plan."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace

from ..topic.artifacts import sha256
from ..topic.catalog import Question, Topic, TopicError
from ..topic.freeze import frozen_document
from ..topic.guards import OutboundGuard
from .budget import BudgetContext
from .deployment import Deployment
from .drafts import Draft, encode_topic
from .estimate import steps
from .options import evaluate
from .request import Request, RodError


def plan(
    request: Request,
    deployment: Deployment,
    budget_context: BudgetContext | None = None,
    *,
    get_draft: Callable[[str], Draft | None] | None = None,
) -> dict:
    """Plan without credentials, model calls, network or file writes."""
    draft = None
    if request.topic_draft is not None:
        draft = get_draft(request.topic_draft) if get_draft is not None else None
        if (
            draft is None
            or draft.id != request.topic_draft
            or draft.state != "frozen"
            or draft.frozen_set is None
            or draft.reviewed is None
        ):
            raise RodError("Plan requires a frozen topic draft.")
        draft.require_current()
        if draft.retention != request.retention or draft.keys != request.keys:
            raise RodError(
                "The request must use the topic draft's retention and key mode."
            )
    count = len(draft.frozen_set["questions"]) if draft else len(request.questions)
    if not 1 <= count <= 10 or (draft and request.questions):
        raise RodError(
            "Plan requires one to ten explicit questions or a frozen topic draft."
        )
    compatibility = evaluate(request, deployment, budget_context, question_count=count)
    if not compatibility["available"]:
        raise RodError(compatibility["reason"])

    fields = request.kit_fields
    kit = deployment.kits[request.kit]
    jurisdiction = fields.get("jurisdiction") if request.kit == "legal" else None
    context = f"Research desk request using the {request.kit} kit."
    if request.kit == "legal":
        context += f" Jurisdiction: {jurisdiction}. As of {fields['as_of']}."
    elif fields:
        context += " " + " ".join(f"{name}: {fields[name]}." for name in sorted(fields))
    for rule in kit.sources.get("primary_source_rules", ()):
        context += f" {rule}"
    if draft:
        frozen = draft.frozen_set
        topic = replace(
            draft.reviewed,
            keywords=(),
            expansion_digest=None,
            context=f"{draft.topic.context}\n{context}",
            jurisdiction=jurisdiction or draft.topic.jurisdiction,
        )
        topic = replace(
            topic,
            never_send=tuple(dict.fromkeys((*topic.never_send, *request.never_send))),
        )
    else:
        topic = Topic(
            "research-request",
            "Research desk request",
            context,
            jurisdiction=jurisdiction,
            never_send=request.never_send,
            questions=tuple(Question(text) for text in request.questions),
        )
    avoid = tuple(dict.fromkeys((*topic.sources.avoid, *kit.sources.get("avoid", ()))))
    prefer = dict.fromkeys((*topic.sources.prefer, *kit.sources.get("prefer", ())))
    topic = replace(
        topic,
        sources=replace(
            topic.sources,
            prefer=tuple(domain for domain in prefer if domain not in avoid),
            avoid=avoid,
        ),
        visibility="private",
        arms=request.setups,
        max_usd=request.budget.max_usd,
    )
    yaml_text = encode_topic(topic)
    digest = sha256(yaml_text.encode("utf-8"))
    if draft:
        frozen = {
            **frozen,
            "topic_digest": digest,
            "visibility": topic.visibility,
            "context_for_judges": topic.context,
        }
    else:
        frozen = frozen_document(topic, topic_digest=digest, set_id=topic.topic)
    if "source_freshness_days" in kit.document:
        frozen = {
            **frozen,
            "questions": [
                {**question, "freshness_days": kit.document["source_freshness_days"]}
                for question in frozen["questions"]
            ],
        }
    try:
        OutboundGuard(topic.never_send).check(
            [
                topic.title,
                topic.context,
                fields,
                [q["text"] for q in frozen["questions"]],
            ]
        )
    except TopicError as exc:
        raise RodError(str(exc)) from None

    pipeline = steps(request, deployment, count)
    calls = compatibility["planned_model_calls"]
    requested_cap = request.budget.max_model_calls
    agent_retry_calls = sum(
        deployment.setups[key].route == "agent" for key in request.setups
    ) * len(frozen["questions"])
    return {
        "schema": "rod-plan/v1",
        "topic_yaml": yaml_text,
        "frozen_set": frozen,
        "cells": [
            {
                "question_id": question["id"],
                "arm_id": arm,
                "profile_digest": deployment.setups[arm].profile.sha256,
            }
            for question in frozen["questions"]
            for arm in request.setups
        ],
        "steps": [step.to_dict() for step in pipeline],
        "estimate": compatibility["estimate"],
        "caps": {
            "max_usd": request.budget.max_usd,
            "max_model_calls": requested_cap
            if requested_cap is not None
            else calls + agent_retry_calls,
            "deadline_minutes": request.budget.deadline_minutes,
        },
        "planned_model_calls": calls,
        "kit": request.kit,
        "kit_fields": fields,
        "report_template": deepcopy(kit.report_template),
        "manifest_fields": (
            {"overlay_digest": deployment.overlay.digest}
            if deployment.overlay.digest
            else {}
        ),
        "diligence": request.diligence,
        "publication_grade": request.publication_grade,
        "retention": request.retention,
        "keys": request.keys,
        "sharing": request.sharing,
        "compatibility": compatibility,
    }
