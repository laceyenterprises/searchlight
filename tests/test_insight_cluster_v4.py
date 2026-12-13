"""Bounded, deterministic, resumable clustering on synthetic claims (insight-cluster-v4)."""

import random
import re
import time
from itertools import combinations

import pytest

from sew.insight import grade

TOPIC = ["pipeline", "deploy", "review", "factory", "agent", "release"]
SYLLABLES = [c + v for c in "bdfgklmnprstvz" for v in "aeiou"]


def _word(rng):
    return "".join(rng.choice(SYLLABLES) for _ in range(4))


def _claim_set(n=1500, seed=3):
    """Claims that share topic words, plus planted paraphrases."""
    rng = random.Random(seed)
    vocab = sorted({_word(rng) for _ in range(6000)})
    texts = [
        " ".join(rng.sample(TOPIC, 4) + rng.sample(vocab, 3)) for _ in range(n - 6)
    ]
    # Pairs that share a rare term, and pairs that share only a number.
    texts += [
        f"{TOPIC[0]} {TOPIC[1]} qorvaxel {rng.choice(vocab)} {rng.choice(vocab)}",
        f"{TOPIC[2]} {TOPIC[3]} qorvaxel {rng.choice(vocab)} {rng.choice(vocab)}",
        f"{TOPIC[0]} {TOPIC[4]} {rng.choice(vocab)} {rng.choice(vocab)} limit 4417",
        f"{TOPIC[1]} {TOPIC[5]} {rng.choice(vocab)} {rng.choice(vocab)} ceiling 4,417",
        f"{TOPIC[2]} {TOPIC[4]} zelmorith {rng.choice(vocab)} {rng.choice(vocab)}",
        f"{TOPIC[3]} {TOPIC[5]} zelmorith {rng.choice(vocab)} {rng.choice(vocab)}",
    ]
    order = list(range(n))
    rng.shuffle(order)
    claims = [{"id": f"c{k}", "text": texts[i]} for k, i in enumerate(order)]
    planted = [
        (order.index(n - 6), order.index(n - 5)),
        (order.index(n - 4), order.index(n - 3)),
        (order.index(n - 2), order.index(n - 1)),
    ]
    return claims, [tuple(sorted(p)) for p in planted]


def test_candidates_stay_bounded_and_keep_planted_pairs():
    claims, planted = _claim_set()
    started = time.monotonic()
    pairs = grade.candidate_pairs(claims)
    assert time.monotonic() - started < 30
    anchors = 1  # one planted number pair; random claims carry no digits
    assert len(pairs) <= len(claims) * grade.K_NEIGHBORS + anchors * 15
    keys = {(i, j) for i, j, _ in pairs}
    assert all(i < j for i, j in keys) and len(keys) == len(pairs)
    for pair in planted:
        assert pair in keys
    assert pairs == grade.candidate_pairs(claims)
    scores = [score for _, _, score in pairs]
    assert scores == sorted(scores, reverse=True)


def test_topic_words_alone_make_no_candidates():
    claims = [{"text": " ".join(TOPIC) + f" item{chr(97 + i)}x"} for i in range(20)]
    assert grade.candidate_pairs(claims) == []


@pytest.mark.parametrize("size", [2, 5])
def test_consensus_claims_keep_lexical_candidates(size):
    claims = [{"text": "The pipeline validates releases" + "!" * i} for i in range(size)]
    pairs = grade.candidate_pairs(claims)
    assert [(i, j) for i, j, _ in pairs] == list(combinations(range(size), 2))
    assert [score for _, _, score in pairs] == pytest.approx([1.0] * len(pairs))


def test_each_claim_keeps_at_most_k_neighbours():
    # Every claim resembles every other, yet each keeps only its nearest K.
    pool = "alpha bravo charlie delta echo foxtrot golf hotel".split()
    claims = [{"text": " ".join(words)} for words in list(combinations(pool, 4))[:60]]
    pairs = grade.candidate_pairs(claims)
    assert pairs and len(pairs) <= len(claims) * grade.K_NEIGHBORS
    assert len(pairs) > len(claims)


def test_number_anchor_posting_cap_is_absolute():
    words = ("rune", "salt", "tern", "umber", "vole", "wren", "xenon")
    at_cap = [{"text": f"{w} reached 12"} for w in words[: grade.NUMBER_POSTING_CAP]]
    assert len(grade.candidate_pairs(at_cap)) == 15
    over = [{"text": f"{w} reached 12"} for w in words[: grade.NUMBER_POSTING_CAP + 1]]
    assert grade.candidate_pairs(over) == []


def _groups_and_claims(groups=60, size=4):
    """Claims in equivalence groups; members of a group share two rare tokens."""
    rng = random.Random(11)
    claims, truth = [], {}
    for g in range(groups):
        tokens = f"{_word(rng)}{_word(rng)} {_word(rng)}{_word(rng)}"
        for m in range(size):
            text = f"{TOPIC[m % 6]} {tokens} {_word(rng)} note"
            claims.append({"id": f"g{g}-m{m}", "text": text})
            truth[text] = g
    rng.shuffle(claims)
    return claims, truth


class Judge:
    """Answers from ground truth; optionally sleeps at random to scramble thread timing."""

    def __init__(self, truth, *, jitter=False):
        self.truth = truth
        self.jitter = random.Random(5) if jitter else None
        self.pairs = []

    def __call__(self, payload):
        if self.jitter is not None:
            time.sleep(self.jitter.random() / 200)
        self.pairs.extend((p["a"], p["b"]) for p in payload["pairs"])
        return {
            "same": {
                p["p"]: int(self.truth[p["a"]] == self.truth[p["b"]])
                for p in payload["pairs"]
            }
        }


def _cluster(claims, judge, workers, **options):
    return grade.cluster_claims(
        judge, claims, rng=random.Random(9), arm_ids=[], workers=workers, **options
    )


@pytest.fixture
def small_batches(monkeypatch):
    monkeypatch.setattr(grade, "BATCH", 4)


def test_workers_do_not_change_clusters(small_batches):
    claims, truth = _groups_and_claims()
    serial = _cluster(claims, Judge(truth), 1)[0]
    assert len(serial) == 60
    for _ in range(3):
        assert _cluster(claims, Judge(truth, jitter=True), 4)[0] == serial


def test_identical_replies_give_identical_clusters_for_any_timing(small_batches):
    claims, truth = _groups_and_claims()

    class Noisy(Judge):
        def __call__(self, payload):
            reply = super().__call__(payload)
            # A fixed function of the pair, not of arrival order.
            reply["same"] = {
                p["p"]: int(
                    reply["same"][p["p"]] or sum(map(ord, p["a"] + p["b"])) % 11 == 0
                )
                for p in payload["pairs"]
            }
            return reply

    runs = [_cluster(claims, Noisy(truth, jitter=True), 4) for _ in range(3)]
    assert runs[0] == runs[1] == runs[2]


def test_rounds_filter_against_the_state_at_round_start(monkeypatch):
    monkeypatch.setattr(grade, "BATCH", 1)
    monkeypatch.setattr(
        grade, "candidate_pairs", lambda _: [(0, 1, 1), (1, 2, 1), (0, 2, 1)]
    )

    class Ordered:
        def shuffle(self, _):
            pass

    claims = [{"id": f"x{i}", "text": f"item {i}"} for i in range(3)]
    judged = []

    def judge(payload):
        judged.append([(p["a"], p["b"]) for p in payload["pairs"]])
        return {"same": dict.fromkeys((p["p"] for p in payload["pairs"]), 1)}

    groups, _ = grade.cluster_claims(
        judge, claims, rng=Ordered(), arm_ids=[], workers=2
    )
    # Round one judges (0,1) and (1,2) together; round two skips the merged (0,2).
    assert len(judged) == 2
    assert groups == [["x0", "x1", "x2"]]


class Stop(Exception):
    pass


@pytest.mark.parametrize("workers", [1, 3])
def test_stopped_run_resumes_to_the_uninterrupted_clusters(small_batches, workers):
    claims, truth = _groups_and_claims()
    expected, _ = _cluster(claims, Judge(truth), workers)

    first, saved = Judge(truth), []

    def stop_after_three_rounds(stats):
        saved.append(dict(stats))
        if len(saved) == 5:  # the opening record plus four finished rounds
            raise Stop

    with pytest.raises(Stop):
        _cluster(claims, first, workers, record_progress=stop_after_three_rounds)
    stats = saved[-1]
    assert stats["truncated"] and 0 < stats["pairs_scanned"] < stats["pairs_considered"]
    checkpoint = {**stats, "clusters": [{"members": g} for g in stats["groups"]]}
    resumed = Judge(truth)
    lines = []
    groups, judged = _cluster(
        claims, resumed, workers, checkpoint=checkpoint, announce=lines.append
    )
    assert groups == expected
    assert not set(first.pairs) & set(resumed.pairs)
    assert len(set(first.pairs + resumed.pairs)) == len(first.pairs + resumed.pairs)
    assert judged == len(first.pairs) + len(resumed.pairs)
    assert "resuming after" in lines[0]


def test_failed_batch_stops_the_round_and_is_rejudged_on_resume(small_batches):
    claims, truth = _groups_and_claims()
    expected, _ = _cluster(claims, Judge(truth), 3)
    calls, saved = [], []

    def flaky(payload):
        calls.append(payload)
        if len(calls) == 7:
            raise grade.InsightError("fixture failure")
        return Judge(truth)(payload)

    with pytest.raises(grade.InsightError, match="fixture failure"):
        _cluster(claims, flaky, 1, record_progress=saved.append)
    stats = saved[-1]
    assert stats["truncated"] and stats["pairs_scanned"] == 6 * 4
    checkpoint = {**stats, "clusters": [{"members": g} for g in stats["groups"]]}
    assert _cluster(claims, Judge(truth), 3, checkpoint=checkpoint)[0] == expected


def test_concurrent_round_checkpoints_only_the_prefix_before_failure(monkeypatch):
    claims = [{"id": str(i), "text": f"Claim {i}."} for i in range(6)]
    monkeypatch.setattr(grade, "BATCH", 1)
    monkeypatch.setattr(grade, "candidate_pairs", lambda _: [(0, 1, 1), (2, 3, 1), (4, 5, 1)])
    monkeypatch.setattr(random.Random, "shuffle", lambda self, pairs: None)
    calls, saved = [], []

    def flaky(payload):
        text = payload["pairs"][0]["a"]
        calls.append(text)
        if text == "Claim 2.":
            raise grade.InsightError("fixture failure")
        return {"same": {"p1": 1}}

    with pytest.raises(grade.InsightError, match="fixture failure"):
        _cluster(claims, flaky, 3, record_progress=saved.append)
    assert sorted(calls) == ["Claim 0.", "Claim 2.", "Claim 4."]
    stats = saved[-1]
    assert stats["truncated"] and stats["pairs_scanned"] == stats["pairs_judged"] == 1
    checkpoint = {**stats, "clusters": [{"members": group} for group in stats["groups"]]}
    calls.clear()

    def recovered(payload):
        calls.append(payload["pairs"][0]["a"])
        return {"same": {"p1": 1}}

    assert _cluster(claims, recovered, 3, checkpoint=checkpoint) == (
        [["0", "1"], ["2", "3"], ["4", "5"]], 3
    )
    assert sorted(calls) == ["Claim 2.", "Claim 4."]


def test_scale_line_precedes_the_first_judge_call(small_batches):
    claims, truth = _groups_and_claims()
    events = []
    judge = Judge(truth)
    original = judge.__call__

    def judged(payload):
        events.append("judge")
        return original(payload)

    _cluster(claims, judged, 2, announce=lambda line: events.append(line))
    line = events[0]
    assert line != "judge" and events.count(line) == 1
    match = re.fullmatch(
        r"(\d+) distinct claims, (\d+) candidate pairs, up to (\d+) judge calls", line
    )
    assert match and int(match[1]) == len(claims)
    assert int(match[3]) == -(-int(match[2]) // grade.BATCH)
