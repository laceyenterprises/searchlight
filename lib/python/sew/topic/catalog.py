"""Read and validate topic YAML without echoing its contents in errors."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

import yaml

from ..schema import SchemaError

Visibility = Literal["private", "public"]
Priority = Literal["high", "normal", "low"]
TopicKind = Literal["reference", "practice"]
PRACTICE_TIERS = ("research", "practitioner", "vendor", "aggregator")
_TOPIC_ID = re.compile(r"[a-z0-9-]{1,48}")
_CLUSTER_ID = re.compile(r"[a-z0-9]{1,12}")
_QUESTION_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
_DOMAIN_LABEL = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
_DOMAIN = re.compile(rf"{_DOMAIN_LABEL}(?:\.{_DOMAIN_LABEL})*\.?")


class TopicError(SchemaError):
    """A topic file or operation cannot be used as given."""


@dataclass(frozen=True)
class Question:
    text: str
    priority: Priority = "normal"
    id: str | None = None
    generated: bool = False


@dataclass(frozen=True)
class Cluster:
    id: str
    label: str
    description: str
    terms: tuple[str, ...]
    questions: tuple[Question, ...]


@dataclass(frozen=True)
class TopicDefaults:
    freshness_days: int = 365
    questions_per_cluster: int = 3


@dataclass(frozen=True)
class Sources:
    prefer: tuple[str, ...] = ()
    avoid: tuple[str, ...] = ()
    research: tuple[str, ...] = ()
    practitioner: tuple[str, ...] = ()
    vendor: tuple[str, ...] = ()
    aggregator: tuple[str, ...] = ()


@dataclass(frozen=True)
class Topic:
    topic: str
    title: str
    context: str
    visibility: Visibility = "private"
    jurisdiction: str | None = None
    defaults: TopicDefaults = TopicDefaults()
    sources: Sources = Sources()
    never_send: tuple[str, ...] = ()
    arms: tuple[str, ...] = ()
    max_usd: float | None = None
    keywords: tuple[str, ...] = ()
    clusters: tuple[Cluster, ...] = ()
    questions: tuple[Question, ...] = ()
    expansion_digest: str | None = None
    kind: TopicKind = "reference"


class _TopicLoader(yaml.SafeLoader):
    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.problems: list[str] = []

    def construct_mapping(self, node, deep=False):
        # Check explicit keys before SafeLoader expands YAML merges.
        seen = set()
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                self.problems.append(
                    f"line {key_node.start_mark.line + 1}: keys must be strings"
                )
                continue
            if key in seen:
                self.problems.append(
                    f"line {key_node.start_mark.line + 1}: duplicate key"
                )
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


class _Validator:
    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        self.question_ids: set[str] = set()

    def mapping(self, value, field: str, keys: str) -> dict:
        if not isinstance(value, dict):
            self.problems.append(f"{field}: expected a mapping")
            return {}
        allowed = set(keys.split())
        for position, key in enumerate(value, 1):
            if key not in allowed:
                self.problems.append(
                    f"{field}: unrecognized key at position {position}"
                )
        return value

    def text(self, value, field: str, pattern: re.Pattern | None = None) -> str:
        if not isinstance(value, str) or not value.strip():
            self.problems.append(f"{field}: expected a non-empty string")
            return ""
        if pattern is not None and not pattern.fullmatch(value):
            self.problems.append(f"{field}: must match {pattern.pattern}")
            return ""
        return value

    def items(self, value, field: str) -> list:
        if isinstance(value, list):
            return value
        self.problems.append(f"{field}: expected a list")
        return []

    def strings(self, value, field: str, *, domains: bool = False) -> tuple[str, ...]:
        strings = []
        for index, item in enumerate(self.items(value, field)):
            where = f"{field}[{index}]"
            text = self.text(item, where)
            if (
                domains
                and text
                and (len(text.rstrip(".")) > 253 or not _DOMAIN.fullmatch(text))
            ):
                self.problems.append(f"{where}: expected a domain name")
            strings.append(text)
        return tuple(strings)

    def integer(self, value, field: str, minimum: int) -> int:
        if type(value) is int and value >= minimum:
            return value
        self.problems.append(f"{field}: expected an integer of at least {minimum}")
        return minimum

    def choice(self, value, field: str, choices: tuple[str, ...]) -> str:
        if not isinstance(value, str) or value not in choices:
            self.problems.append(f"{field}: expected one of {', '.join(choices)}")
            return choices[0]
        return value

    def questions(self, value, field: str) -> tuple[Question, ...]:
        questions = []
        for index, item in enumerate(self.items(value, field)):
            where = f"{field}[{index}]"
            if isinstance(item, str):
                questions.append(Question(self.text(item, where)))
                continue
            doc = self.mapping(item, where, "text priority id generated")
            text = self.text(doc.get("text"), f"{where}.text")
            priority = self.choice(
                doc.get("priority", "normal"),
                f"{where}.priority",
                (
                    "normal",
                    "high",
                    "low",
                ),
            )
            qid = (
                self.text(doc["id"], f"{where}.id", _QUESTION_ID)
                if "id" in doc
                else None
            )
            if qid in self.question_ids:
                self.problems.append(f"{where}.id: duplicate question id")
            if qid:
                self.question_ids.add(qid)
            generated = doc.get("generated", False)
            if not isinstance(generated, bool):
                self.problems.append(f"{where}.generated: expected a boolean")
            elif generated and not qid:
                self.problems.append(f"{where}.id: required for generated questions")
            questions.append(
                Question(text, cast(Priority, priority), qid, generated is True)
            )
        return tuple(questions)

    def clusters(self, value) -> tuple[Cluster, ...]:
        clusters = []
        seen = set()
        for index, item in enumerate(self.items(value, "clusters")):
            where = f"clusters[{index}]"
            doc = self.mapping(item, where, "id label description terms questions")
            cluster_id = self.text(doc.get("id"), f"{where}.id", _CLUSTER_ID)
            if cluster_id and cluster_id in seen:
                self.problems.append(f"{where}.id: duplicate cluster id")
            seen.add(cluster_id)
            clusters.append(
                Cluster(
                    id=cluster_id,
                    label=self.text(doc.get("label"), f"{where}.label"),
                    description=self.text(
                        doc.get("description"), f"{where}.description"
                    ),
                    terms=self.strings(doc.get("terms", []), f"{where}.terms"),
                    questions=self.questions(
                        doc.get("questions", []), f"{where}.questions"
                    ),
                )
            )
        return tuple(clusters)

    def budget(self, value) -> float | None:
        if type(value) in (int, float):
            try:
                amount = float(value)
            except OverflowError:
                amount = math.inf
            if math.isfinite(amount) and amount >= 0:
                return amount
        self.problems.append("max_usd: expected a finite non-negative number")
        return None

    def topic(self, value) -> Topic:
        doc = self.mapping(
            value,
            "topic file",
            "topic title context visibility jurisdiction defaults sources never_send "
            "arms max_usd keywords clusters questions expansion_digest kind",
        )
        defaults = self.mapping(
            doc.get("defaults", {}), "defaults", "freshness_days questions_per_cluster"
        )
        source_keys = ("prefer", "avoid", *PRACTICE_TIERS)
        sources = self.mapping(doc.get("sources", {}), "sources", " ".join(source_keys))
        kind = self.choice(
            doc.get("kind", "reference"), "kind", ("reference", "practice")
        )
        domains = {
            key: self.strings(sources.get(key, []), f"sources.{key}", domains=True)
            for key in source_keys
        }
        if kind == "reference":
            for tier in PRACTICE_TIERS:
                if domains[tier]:
                    self.problems.append(f"sources.{tier}: requires kind: practice")
        return Topic(
            topic=self.text(doc.get("topic"), "topic", _TOPIC_ID),
            title=self.text(doc.get("title"), "title"),
            context=self.text(doc.get("context"), "context"),
            visibility=cast(
                Visibility,
                self.choice(
                    doc.get("visibility", "private"),
                    "visibility",
                    ("private", "public"),
                ),
            ),
            jurisdiction=self.text(doc["jurisdiction"], "jurisdiction")
            if "jurisdiction" in doc
            else None,
            defaults=TopicDefaults(
                freshness_days=self.integer(
                    defaults.get("freshness_days", 365), "defaults.freshness_days", 1
                ),
                questions_per_cluster=self.integer(
                    defaults.get("questions_per_cluster", 3),
                    "defaults.questions_per_cluster",
                    0,
                ),
            ),
            sources=Sources(**domains),
            never_send=self.strings(doc.get("never_send", []), "never_send"),
            arms=self.strings(doc.get("arms", []), "arms"),
            max_usd=self.budget(doc["max_usd"]) if "max_usd" in doc else None,
            keywords=self.strings(doc.get("keywords", []), "keywords"),
            clusters=self.clusters(doc.get("clusters", [])),
            questions=self.questions(doc.get("questions", []), "questions"),
            expansion_digest=self.text(
                doc["expansion_digest"], "expansion_digest", _SHA256
            )
            if "expansion_digest" in doc
            else None,
            kind=cast(TopicKind, kind),
        )


def load_topic(path: str | Path) -> Topic:
    """Load a topic or raise one error with all independently detectable problems."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise TopicError("cannot read topic file as UTF-8") from None
    return parse_topic(text)


def parse_topic(text: str) -> Topic:
    try:
        loader = _TopicLoader(text)
        try:
            value = loader.get_single_data()
        finally:
            loader.dispose()
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise TopicError(f"invalid topic YAML{location}") from None
    topic = _Validator(loader.problems).topic(value)
    if loader.problems:
        raise TopicError("\n".join(loader.problems))
    return topic
