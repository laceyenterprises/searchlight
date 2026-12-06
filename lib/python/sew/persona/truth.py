"""Tiered observations and grade-time consensus for persona fields."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from statistics import median
from typing import Any, Literal

CapturedTier = Literal["first_party", "public_page"]


@dataclass(frozen=True)
class TruthValue:
    subject: str
    field: str
    value: Any
    as_of: str
    source_url: str
    tier: CapturedTier
    content_sha256: str | None = None


@dataclass(frozen=True)
class FieldAnswer:
    subject: str
    field: str
    value: Any
    arm: str
    source_arms: tuple[str, ...] | None = None

    @property
    def is_recipe(self) -> bool:
        return self.arm.startswith("recipe.")

    @property
    def underlying_arms(self) -> tuple[str, ...]:
        if self.source_arms is not None:
            return self.source_arms
        return () if self.is_recipe else (self.arm,)

    @classmethod
    def recipe(
        cls, subject: str, field: str, value: Any, evidence: Iterable[FieldAnswer]
    ) -> FieldAnswer:
        """Keep the underlying arms of every step that supplied this field's evidence."""
        sources = set()
        for answer in evidence:
            if not answer.underlying_arms:
                return cls(subject, field, value, "recipe.default")
            sources.update(answer.underlying_arms)
        return cls(subject, field, value, "recipe.default", tuple(sorted(sources)))


@dataclass(frozen=True)
class ConsensusTruth:
    subject: str
    field: str
    value: int | float
    as_of: str
    source_arms: tuple[str, ...]
    tier: Literal["consensus"] = "consensus"


def _agreeing_group(votes: list[tuple[Decimal, str]]) -> list[tuple[Decimal, str]]:
    """Find the largest cluster within 3% of its median, refusing ambiguous ties."""
    votes.sort()
    for size in range(len(votes), 2, -1):
        winner = []
        for start in range(len(votes) - size + 1):
            end = start + size
            group = votes[start:end]
            center = median([value for value, _ in group])
            tolerance = abs(center) * Decimal("0.03")
            if center - group[0][0] <= tolerance and group[-1][0] - center <= tolerance:
                # Swapping equal boundary votes preserves the median but changes its provenance.
                if (
                    winner
                    or (start > 0 and votes[start - 1][0] == group[0][0])
                    or (end < len(votes) and votes[end][0] == group[-1][0])
                ):
                    return []
                winner = group
        if winner:
            return winner
    return []


def consensus_truth(
    answer: FieldAnswer, votes: Iterable[FieldAnswer], *, as_of: date
) -> ConsensusTruth | None:
    """Leave out the scored arm and all of its underlying source arms."""
    sources = answer.underlying_arms
    if not sources or any(not arm or arm.startswith("recipe.") for arm in sources):
        return None
    excluded = {answer.arm, *sources}
    by_source: dict[str, set[Decimal]] = defaultdict(set)
    for vote in votes:
        if vote.is_recipe or vote.arm in excluded or len(vote.underlying_arms) != 1:
            continue
        source = vote.underlying_arms[0]
        if not source or source in excluded or source.startswith("recipe."):
            continue
        if (vote.subject, vote.field) != (answer.subject, answer.field):
            continue
        if type(vote.value) not in (int, float):
            continue
        value = Decimal(str(vote.value))
        if value.is_finite():
            by_source[source].add(value)
    group = _agreeing_group(
        [
            (next(iter(values)), arm)
            for arm, values in by_source.items()
            if len(values) == 1
        ]
    )
    if not group:
        return None
    center = median([value for value, _ in group])
    return ConsensusTruth(
        answer.subject,
        answer.field,
        int(center) if center == center.to_integral_value() else float(center),
        as_of.isoformat(),
        tuple(sorted(arm for _, arm in group)),
    )


def truth_by_tier(
    answer: FieldAnswer,
    captured: Iterable[TruthValue],
    votes: Iterable[FieldAnswer],
    *,
    as_of: date,
) -> dict[str, list[TruthValue | ConsensusTruth]]:
    """Keep tiers separate. An empty result makes the field coverage-only."""
    tiers: dict[str, list[TruthValue | ConsensusTruth]] = {}
    for item in captured:
        if (item.subject, item.field) == (
            answer.subject,
            answer.field,
        ) and item.as_of == as_of.isoformat():
            tiers.setdefault(item.tier, []).append(item)
    consensus = consensus_truth(answer, votes, as_of=as_of)
    if consensus is not None:
        tiers[consensus.tier] = [consensus]
    return tiers
