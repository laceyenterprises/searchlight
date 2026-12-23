"""Group loose keywords and propose questions using a fixed extractor."""

from __future__ import annotations

import copy
import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import asdict, replace
from pathlib import Path

import yaml

from ..catalog import module_root
from ..insight.catalog import digest
from ..insight.grade import Model, content_tokens
from .artifacts import (
    checked_path,
    json_bytes,
    read_topic,
    sha256,
    sibling,
    write_artifact,
)
from .catalog import PRACTICE_TIERS, Cluster, Question, Topic, TopicError
from .guards import OutboundGuard

DUPLICATE_THRESHOLD = 0.6


def _ask(model, payload, step, validate, guard):
    step["prompt"] = payload
    step["input_digest"] = f"sha256:{digest(payload)}"
    attempts = step["attempts"] = []
    for _ in range(2):
        attempt = {}
        attempts.append(attempt)
        try:
            reply = model(copy.deepcopy(payload))
            guard.check(reply)
            attempt["raw_output"] = reply
            return validate(reply)
        except (KeyError, TypeError, ValueError) as exc:
            attempt["error"] = (
                str(exc) if isinstance(exc, TopicError) else "unusable model reply"
            )
    raise TopicError(f"{step['step']} failed: {attempt['error']}")


def _term_key(term: str) -> str:
    return unicodedata.normalize("NFKC", term).strip().casefold()


def _grouped(
    reply, clusters: tuple[Cluster, ...], loose: dict[str, str]
) -> tuple[Cluster, ...]:
    assignments = reply["assignments"]
    if not isinstance(assignments, list):
        raise TopicError("expected an assignments list")
    grouped = {cluster.id: cluster for cluster in clusters}
    seen_ids = set()
    seen_terms = set()
    for entry in assignments:
        if not isinstance(entry, Mapping):
            raise TopicError("expected a cluster assignment object")
        cluster_id, terms = entry["id"], entry["terms"]
        if not isinstance(cluster_id, str) or not re.fullmatch(
            r"[a-z0-9]{1,12}", cluster_id
        ):
            raise TopicError("expected a valid cluster id")
        if cluster_id in seen_ids or not isinstance(terms, list) or not terms:
            raise TopicError("expected one non-empty assignment per cluster")
        seen_ids.add(cluster_id)
        for term in terms:
            if (
                not isinstance(term, str)
                or term not in loose.values()
                or term in seen_terms
            ):
                raise TopicError("assign each loose keyword verbatim and exactly once")
            seen_terms.add(term)
        if cluster_id in grouped:
            cluster = grouped[cluster_id]
            grouped[cluster_id] = replace(cluster, terms=cluster.terms + tuple(terms))
        else:
            label, description = entry["label"], entry["description"]
            if not all(
                isinstance(text, str) and text.strip() for text in (label, description)
            ):
                raise TopicError("new clusters require a label and description")
            grouped[cluster_id] = Cluster(
                cluster_id, label, description, tuple(terms), ()
            )
    if seen_terms != set(loose.values()):
        raise TopicError("assign each loose keyword verbatim and exactly once")
    return tuple(grouped.values())


def _proposals(reply, limit: int, jurisdiction: str | None) -> list[str]:
    questions = reply["questions"]
    if not isinstance(questions, list) or len(questions) > limit:
        raise TopicError("expected a questions list within questions_per_cluster")
    for text in questions:
        if (
            not isinstance(text, str)
            or not text.strip().endswith("?")
            or text.count("?") != 1
            or not text.strip()[:-1].strip()
        ):
            raise TopicError("each proposal must be a single question")
        if jurisdiction and jurisdiction.casefold() not in text.casefold():
            raise TopicError("each proposal must name the topic jurisdiction")
    return [text.strip() for text in questions]


def _duplicate(
    text: str, tokens: set[str], existing: list[tuple[str, set[str]]]
) -> dict | None:
    normalized = _term_key(text).split()
    near_match = None
    for prior, prior_tokens in existing:
        exact = _term_key(prior).split() == normalized
        if not exact and near_match is not None:
            continue
        union = tokens | prior_tokens
        score = len(tokens & prior_tokens) / len(union) if union else 0.0
        if exact or score >= DUPLICATE_THRESHOLD:
            match = {
                "reason": "exact_duplicate" if exact else "near_duplicate",
                "matched_question": prior,
                "jaccard": score,
            }
            if exact:
                return match
            near_match = match
    return near_match


def _without_none(value):
    if isinstance(value, dict):
        return {
            key: _without_none(item) for key, item in value.items() if item is not None
        }
    if isinstance(value, (list, tuple)):
        return [_without_none(item) for item in value]
    return value


def _prompt_config():
    return json.loads(
        (module_root() / "config/topic/prompts.json").read_text(encoding="utf-8")
    )


def _header(topic: Topic) -> dict:
    return {
        "title": topic.title,
        "context": topic.context,
        "jurisdiction": topic.jurisdiction,
    }


def _settings(config: dict, model_id: str) -> dict:
    return {
        "model": config["model"].replace("{{EXTRACTOR_MODEL}}", model_id),
        "temperature": config["temperature"],
    }


def _payload(spec: dict, settings: dict, header: dict, inputs: dict) -> dict:
    return {
        **settings,
        "instructions": spec["prompt"],
        "response_contract": spec["response_contract"],
        **header,
        **inputs,
    }


def _expand_inputs(cluster: Cluster, limit: int, existing) -> dict:
    return {
        "cluster": _without_none(asdict(cluster)),
        "questions_per_cluster": limit,
        "existing_questions": [prior for prior, _ in existing],
    }


def _append_proposals(cluster, proposals, existing, used_ids, drops):
    questions = list(cluster.questions)
    number = 0
    for text in proposals:
        tokens = content_tokens(text)
        drop = _duplicate(text, tokens, existing)
        if drop is not None:
            drops.append({"cluster": cluster.id, "text": text, **drop})
            continue
        while True:
            number += 1
            qid = f"{cluster.id}-{number:02}"
            if qid not in used_ids:
                break
        used_ids.add(qid)
        existing.append((text, tokens))
        questions.append(Question(text, id=qid, generated=True))
    return replace(cluster, questions=tuple(questions))


def topic_document(topic: Topic) -> dict:
    """Return the YAML-compatible topic representation used for editable reviews."""
    document = asdict(topic)
    if topic.kind == "reference":
        del document["kind"]
        for tier in PRACTICE_TIERS:
            del document["sources"][tier]
    return _without_none(document)


def single_expansion(topic: Topic, model_id: str, *, max_questions: int):
    """Prepare one TRP proposal prompt and its reply parser, without calling a model."""
    config = _prompt_config()
    all_questions = [
        *topic.questions,
        *(q for c in topic.clusters for q in c.questions),
    ]
    existing = [(q.text, content_tokens(q.text)) for q in all_questions]
    used_ids = {q.id for q in all_questions if q.id is not None}
    limit = min(
        topic.defaults.questions_per_cluster, max_questions - len(all_questions)
    )
    if limit <= 0:
        raise TopicError("Single-call expansion requires room for new questions.")
    cluster_ids = {cluster.id for cluster in topic.clusters}
    cluster_id = next(
        f"draft{n}"
        for n in range(len(cluster_ids) + 1)
        if f"draft{n}" not in cluster_ids
    )
    cluster = Cluster(
        cluster_id,
        topic.title,
        "\n".join(
            [topic.context, *(f"{c.label}: {c.description}" for c in topic.clusters)]
        ),
        (*topic.keywords, *(term for c in topic.clusters for term in c.terms)),
        (),
    )
    payload = _payload(
        config["expand"],
        _settings(config, model_id),
        _header(topic),
        _expand_inputs(cluster, limit, existing),
    )
    guard = OutboundGuard(topic.never_send)
    guard.check(payload)

    def accept(reply) -> Topic:
        guard.check(reply)
        try:
            proposals = _proposals(reply, limit, topic.jurisdiction)
        except (TypeError, KeyError):
            raise TopicError("Unusable expansion reply.") from None
        expanded = _append_proposals(
            cluster, proposals, existing.copy(), used_ids.copy(), []
        )
        return replace(topic, clusters=(*topic.clusters, expanded))

    return payload, accept


def expand_topic(
    path: str | Path, *, model: Model, model_id: str, out: str | Path | None = None
) -> Path:
    """Write the editable expansion and an audit of allowed extractor content."""
    path = Path(path).expanduser()
    topic, topic_digest = read_topic(path)
    source = checked_path(path, topic)
    audit_path = checked_path(sibling(path, "expansion.json"), topic)
    review_path = checked_path(
        Path(out).expanduser() if out is not None else sibling(path, "expanded.yaml"),
        topic,
    )
    set_path = checked_path(sibling(path, "set.json"), topic)
    if len({source, review_path, audit_path, set_path}) != 4:
        raise TopicError(
            "topic, review, expansion audit and frozen set require separate paths"
        )

    guard = OutboundGuard(topic.never_send)
    header = _header(topic)
    guard.check(
        [
            *header.values(),
            topic.keywords,
            [asdict(cluster) for cluster in topic.clusters],
            [q.text for q in topic.questions],
        ]
    )

    config = _prompt_config()
    settings = _settings(config, model_id)
    audit = {"topic_digest": topic_digest, "steps": [], "drops": []}
    all_questions = [
        *topic.questions,
        *(q for cluster in topic.clusters for q in cluster.questions),
    ]
    used_ids = {q.id for q in all_questions if q.id is not None}
    existing = [(q.text, content_tokens(q.text)) for q in all_questions]

    def ask(stage, inputs, validate, *, cluster=None):
        payload = _payload(config[stage], settings, header, inputs)
        guard.check(payload)
        step = {"step": stage, **settings}
        if cluster is not None:
            step["cluster"] = cluster
        audit["steps"].append(step)
        return _ask(model, payload, step, validate, guard)

    covered = {_term_key(term) for cluster in topic.clusters for term in cluster.terms}
    loose = {}
    for keyword in topic.keywords:
        if _term_key(keyword) not in covered:
            loose.setdefault(_term_key(keyword), keyword)

    limit = topic.defaults.questions_per_cluster
    try:
        clusters = topic.clusters
        if loose:
            ask_inputs = {
                "loose_keywords": list(loose.values()),
                "clusters": [
                    {
                        "id": c.id,
                        "label": c.label,
                        "description": c.description,
                        "terms": list(c.terms),
                    }
                    for c in clusters
                ],
            }
            clusters = ask(
                "group", ask_inputs, lambda reply: _grouped(reply, clusters, loose)
            )
        else:
            audit["steps"].append({"step": "group", "skipped": "no loose keywords"})

        expanded = []
        for cluster in clusters:
            if not limit:
                break
            proposals = ask(
                "expand",
                _expand_inputs(cluster, limit, existing),
                lambda reply: _proposals(reply, limit, topic.jurisdiction),
                cluster=cluster.id,
            )
            expanded.append(
                _append_proposals(
                    cluster, proposals, existing, used_ids, audit["drops"]
                )
            )
        if not expanded:
            audit["steps"].append(
                {
                    "step": "expand",
                    "skipped": "zero questions per cluster"
                    if not limit
                    else "no clusters",
                }
            )
    except TopicError:
        write_artifact(audit_path, json_bytes(audit))
        raise

    audit_data = json_bytes(audit)
    review = replace(
        topic,
        clusters=tuple(expanded) if limit else clusters,
        expansion_digest=sha256(audit_data),
    )
    write_artifact(audit_path, audit_data)
    write_artifact(
        review_path,
        yaml.safe_dump(
            topic_document(review), sort_keys=False, allow_unicode=True
        ).encode("utf-8"),
    )
    return review_path
