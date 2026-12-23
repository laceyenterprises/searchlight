"""Freeze reviewed questions for INS and validate them before planning a topic run."""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

from ..insight.catalog import InsightSet, load_set_file
from .artifacts import (
    checked_path,
    decode_topic,
    json_bytes,
    read_topic,
    sha256,
    sibling,
    topic_bytes,
    write_artifact,
)
from .catalog import Topic, TopicError
from .guards import OutboundGuard


def frozen_set_path(path: str | Path) -> Path:
    return sibling(Path(path).expanduser(), "set.json")


def _check_digest(name: str, expected: object, actual: str) -> None:
    if expected != actual:
        raise TopicError(
            f"{name} differs (current {actual}); expand or freeze the topic again as needed"
        )


def _review_digest(path: Path, review: Topic, topic_digest: str) -> str:
    try:
        data = path.read_bytes()
        audit = json.loads(data)
    except (OSError, ValueError):
        raise TopicError(
            "cannot read expansion audit; expand the topic again"
        ) from None
    if not isinstance(audit, dict):
        raise TopicError("invalid expansion audit; expand the topic again")
    _check_digest(
        "topic_digest in the expansion audit", audit.get("topic_digest"), topic_digest
    )
    expansion_digest = sha256(data)
    _check_digest(
        "expansion_digest in the reviewed topic",
        review.expansion_digest,
        expansion_digest,
    )
    return expansion_digest


def _frozen_questions(topic: Topic, reviewed: Topic) -> list[dict]:
    items = [(None, question) for question in reviewed.questions]
    items += [
        (cluster.id, question)
        for cluster in reviewed.clusters
        for question in cluster.questions
    ]
    used_ids = {question.id for _, question in items if question.id is not None}
    serial = 0
    questions = []
    for cluster, question in items:
        qid = question.id
        if qid is None:
            while qid is None or qid in used_ids:
                serial += 1
                qid = f"explicit_{serial:02}"
        questions.append(
            {
                "id": qid,
                "text": question.text,
                "cluster": cluster,
                "generated": question.generated,
                "priority": question.priority,
                "freshness_days": topic.defaults.freshness_days,
            }
        )
    return questions


def freeze_topic(path: str | Path, *, reviewed: str | Path | None = None) -> Path:
    """Freeze the reviewed YAML beside the original, or freeze explicit questions directly."""
    path = Path(path).expanduser()
    topic, topic_digest = read_topic(path)
    source = checked_path(path, topic)
    set_path = frozen_set_path(path)
    destination = checked_path(set_path, topic)
    audit_path = checked_path(sibling(path, "expansion.json"), topic)
    review_path = checked_path(
        Path(reviewed).expanduser()
        if reviewed is not None
        else sibling(path, "expanded.yaml"),
        topic,
    )
    if len({source, destination, audit_path, review_path}) != 4:
        raise TopicError(
            "topic, review, expansion audit and frozen set require separate paths"
        )
    if destination.name != set_path.name:
        raise TopicError("frozen set destination must retain its .set.json filename")

    selected = topic
    expansion_digest = None
    if reviewed is not None or review_path.exists() or audit_path.exists():
        if not review_path.is_file():
            raise TopicError(
                f"reviewed expansion file is missing at {review_path}. "
                "Run expand again or pass an existing review via --reviewed"
            )
        selected, _ = read_topic(review_path)
        if selected.topic != topic.topic:
            raise TopicError("reviewed topic id differs from the source topic")
        expansion_digest = _review_digest(audit_path, selected, topic_digest)
    elif topic.expansion_digest is not None:
        raise TopicError(
            "freeze with the original topic file and pass the editable copy via --reviewed"
        )

    document = frozen_document(
        topic,
        topic_digest=topic_digest,
        set_id=path.stem,
        reviewed=selected,
        expansion_digest=expansion_digest,
    )
    write_artifact(destination, json_bytes(document))
    return destination


def frozen_document(
    topic: Topic,
    *,
    topic_digest: str,
    set_id: str,
    reviewed: Topic | None = None,
    expansion_digest: str | None = None,
) -> dict:
    """Build the TRP frozen-set document without reading or writing artifacts."""
    selected = reviewed if reviewed is not None else topic
    questions = _frozen_questions(topic, selected)
    guard = OutboundGuard(topic.never_send)
    guard.check([topic.context, selected.context, *(q["text"] for q in questions)])
    if not questions:
        raise TopicError("cannot freeze a topic without questions")
    return {
        "set_id": set_id,
        "topic_id": topic.topic,
        "title": topic.title,
        "context_for_judges": topic.context,
        "visibility": topic.visibility,
        "frozen_on": date.today().isoformat(),
        "topic_digest": topic_digest,
        "expansion_digest": expansion_digest,
        "questions": questions,
    }


def load_frozen_topic(path: str | Path) -> tuple[Topic, InsightSet]:
    """Require a frozen set for the exact source bytes, with no model or vendor calls."""
    topic, frozen, _ = read_frozen_topic(path)
    return topic, frozen


def _approved_digest(name: str, expected: str | None, actual: str) -> None:
    if expected is None:
        return
    if not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", expected):
        raise TopicError(f"--expect-{name}-digest must be sha256:<64 hex digits>")
    if expected.lower() != actual:
        raise TopicError(
            f"{name} digest differs from approved bytes (current {actual})"
        )


def read_frozen_topic(
    path: str | Path,
    *,
    expect_topic_digest: str | None = None,
    expect_set_digest: str | None = None,
) -> tuple[Topic, InsightSet, str]:
    """Check and parse the same bytes, returning the frozen set's byte digest."""
    path = Path(path).expanduser()
    set_path = frozen_set_path(path)
    if not set_path.is_file():
        raise TopicError("topic is unfrozen; run sew topic freeze")
    data = topic_bytes(path)
    topic_digest = sha256(data)
    _approved_digest("topic", expect_topic_digest, topic_digest)
    try:
        set_data = set_path.read_bytes()
    except OSError:
        raise TopicError("cannot read frozen set") from None
    set_digest = sha256(set_data)
    _approved_digest("set", expect_set_digest, set_digest)
    try:
        frozen = load_set_file(set_path, data=set_data)
    except UnicodeError:
        raise TopicError("cannot read frozen set as UTF-8") from None
    _check_digest(
        "topic_digest in the frozen set", frozen.raw.get("topic_digest"), topic_digest
    )
    topic = decode_topic(data)
    checked_path(path, topic)
    checked_path(set_path, topic)
    OutboundGuard(topic.never_send).check(
        [topic.context, frozen.context, *(q["text"] for q in frozen.questions)]
    )
    return topic, frozen, set_digest
