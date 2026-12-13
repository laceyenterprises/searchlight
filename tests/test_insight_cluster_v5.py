"""Representative-based clustering on synthetic claims (insight-cluster-v5)."""

import random
from itertools import combinations

import pytest

from sew.insight import grade


class Stub:
    """A judge that answers from a symmetric set of equivalent claim-text pairs."""

    def __init__(self, same=None, *, rule=None):
        self.same = {frozenset(pair) for pair in (same or ())}
        self.rule = rule
        self.pairs = []

    def __call__(self, payload):
        out = {}
        for p in payload["pairs"]:
            self.pairs.append((p["a"], p["b"]))
            pair = frozenset((p["a"], p["b"]))
            out[p["p"]] = int(self.rule(*sorted(pair)) if self.rule else pair in self.same)
        return {"same": out}


def _claims(*texts):
    return [{"id": f"c{i}", "text": text} for i, text in enumerate(texts)]


def _fixed_candidates(monkeypatch, pairs):
    """Candidates in the given (already descending) order, by claim index."""
    monkeypatch.setattr(
        grade,
        "candidate_pairs",
        lambda _: [(i, j, 1.0 - n / 1000) for n, (i, j) in enumerate(pairs)],
    )


def _run(judge, claims, *, workers=1, **options):
    return grade.cluster_claims(
        judge, claims, rng=random.Random(9), arm_ids=[], workers=workers, **options
    )


def _union_find(judge, claims, pairs):
    """The v4 rule: the transitive closure of every confirmed candidate edge."""
    parent = list(range(len(claims)))

    def find(i):
        while parent[i] != i:
            i = parent[i]
        return i

    for i, j in pairs:
        reply = judge(
            {"pairs": [{"p": "p1", "a": claims[i]["text"], "b": claims[j]["text"]}]}
        )
        if reply["same"]["p1"]:
            parent[find(j)] = find(i)
    out = {}
    for i, c in enumerate(claims):
        out.setdefault(find(i), []).append(c["id"])
    return sorted(sorted(g) for g in out.values())


def _checkpoint(stats):
    """The checkpoint document grade_run writes from a progress record."""
    doc = dict(stats)
    groups, reps = doc.pop("groups"), doc.pop("representatives")
    doc["clusters"] = [
        {"members": g, "representative": r} for g, r in zip(groups, reps)
    ]
    return doc


def test_version_is_v6():
    # The representative rule below is unchanged in v6; test_insight_cluster_v6.py covers the probe.
    assert grade.CLUSTER_VERSION == "insight-cluster-v6"


def test_chain_does_not_join_its_ends(monkeypatch):
    claims = _claims("A", "B", "C", "D")
    edges = [("A", "B"), ("B", "C"), ("C", "D")]
    order = [(0, 1), (1, 2), (2, 3), (0, 2), (0, 3), (1, 3)]
    _fixed_candidates(monkeypatch, order)
    # Union-find over the same replies chains every claim together.
    assert _union_find(Stub(edges), claims, order) == [["c0", "c1", "c2", "c3"]]

    stats = []
    groups, judged = _run(Stub(edges), claims, record_progress=stats.append)
    assert not any({"c0", "c3"} <= set(g) for g in groups)
    assert groups == [["c0", "c1"], ["c2", "c3"]]
    # The merges are (A,B) and (C,D). (B,C) was judged against stale representatives
    # and re-queued once; its new representative pair, (A,C), was already in the cache.
    assert stats[-1]["requeued"] == 1 and judged == stats[-1]["rep_pairs_judged"] == 6
    assert {(a, b): v for a, b, v in stats[-1]["verdicts"]}[("c0", "c2")] == 0
    assert stats[-1]["representatives"] == ["c0", "c2"]


def test_star_is_one_cluster(monkeypatch):
    monkeypatch.setattr(grade, "BATCH", 1)
    monkeypatch.setattr(grade, "ROUND_BATCHES", 4)
    claims = _claims("R", "a", "b", "c", "d")
    edges = [("R", x) for x in "abcd"]
    order = [(0, 1), (0, 2), (0, 3), (0, 4), (1, 2), (1, 3), (1, 4), (2, 3), (2, 4), (3, 4)]
    _fixed_candidates(monkeypatch, order)
    groups, judged = _run(Stub(edges), claims)
    assert groups == [["c0", "c1", "c2", "c3", "c4"]]
    assert judged == 4  # later rounds find the other pairs inside one cluster


def test_equivalent_claims_in_any_order_form_one_cluster(monkeypatch):
    claims = _claims(*"abcdef")
    every = list(combinations(range(6), 2))
    random.Random(2).shuffle(every)
    _fixed_candidates(monkeypatch, every)
    groups, _ = _run(Stub(rule=lambda a, b: 1), claims)
    assert groups == [[c["id"] for c in claims]]


def test_larger_cluster_keeps_its_representative_and_ties_go_to_the_lower_index(monkeypatch):
    # {c1,c2} (rep c1, folded by an exact duplicate) meets the singleton c0: the
    # larger cluster wins even though c0 has the lower index.
    claims = _claims("alpha", "beta", "beta", "gamma")
    _fixed_candidates(monkeypatch, [(0, 1), (1, 2)])  # indices among the distinct claims
    stats = []
    groups, _ = _run(
        Stub([("alpha", "beta"), ("beta", "gamma")]), claims, record_progress=stats.append
    )
    assert groups == [["c0", "c1", "c2", "c3"]]
    assert stats[-1]["representatives"] == ["c1"]
    # Singletons tie, so the lower index keeps the role.
    claims = _claims("x", "y")
    _fixed_candidates(monkeypatch, [(0, 1)])
    stats = []
    _run(Stub([("x", "y")]), claims, record_progress=stats.append)
    assert stats[-1]["representatives"] == ["c0"]


def test_exact_duplicates_still_fold_without_a_call(monkeypatch):
    claims = _claims("Same text.", "Same text", "other")
    _fixed_candidates(monkeypatch, [(0, 1)])  # distinct-claim indices
    judge = Stub()
    groups, judged = _run(judge, claims)
    assert groups == [["c0", "c1"], ["c2"]] and judged == 1


def test_rounds_map_candidates_to_current_representatives(monkeypatch):
    monkeypatch.setattr(grade, "BATCH", 1)
    monkeypatch.setattr(grade, "ROUND_BATCHES", 2)
    claims = _claims("a", "b", "c", "d")
    # Round one merges a-b; its second candidate (b-c) is then stale and goes back.
    # Round two maps b-c to the representatives a and c.
    _fixed_candidates(monkeypatch, [(0, 1), (1, 2), (2, 3)])
    judge = Stub([("a", "b"), ("b", "c"), ("c", "d")])
    stats = []
    groups, judged = _run(judge, claims, record_progress=stats.append)
    assert judge.pairs[:2] == [("a", "b"), ("b", "c")]
    assert ("a", "c") in [tuple(sorted(p)) for p in judge.pairs]
    assert groups == [["c0", "c1"], ["c2", "c3"]]
    assert stats[-1]["requeued"] == 1 and not stats[-1]["truncated"]


def test_verdict_cache_spares_repeated_representative_pairs(monkeypatch):
    monkeypatch.setattr(grade, "BATCH", 1)
    monkeypatch.setattr(grade, "ROUND_BATCHES", 1)
    claims = _claims("x", "y", "z")
    # After x-y merge, y-z and x-z both map to the representatives x and z.
    _fixed_candidates(monkeypatch, [(0, 1), (0, 2), (1, 2)])
    judge = Stub([("x", "y")])
    groups, judged = _run(judge, claims)
    assert judged == 2 and len(judge.pairs) == 2
    assert groups == [["c0", "c1"], ["c2"]]


def _planted_chain_set(planted=30, chain=1470, seed=5):
    """A planted group of equivalent claims plus a dense chain of neighbouring paraphrases.

    Chain claim ``k`` shares three of its four rare words with ``k + 1``, so the real
    candidate generator proposes neighbours, and the judge calls claims equivalent when
    their positions differ by at most one.
    """
    rng = random.Random(seed)
    syllables = [c + v for c in "bdfgklmnprstvz" for v in "aeiou"]
    words = sorted({"".join(rng.choice(syllables) for _ in range(4)) for _ in range(chain * 2)})
    rng.shuffle(words)
    position, texts = {}, []
    for k in range(chain):
        text = " ".join(words[k : k + 4])
        position[text] = ("chain", k)
        texts.append(text)
    core = " ".join(words[-4:])
    for m in range(planted):
        text = f"{core} {words[chain + m]}x{m}"
        position[text] = ("planted", 0)
        texts.append(text)
    rng.shuffle(texts)

    def same(a, b):
        (ga, pa), (gb, pb) = position[a], position[b]
        return int(ga == gb and abs(pa - pb) <= 1)

    claims = [{"id": f"c{n}", "text": t} for n, t in enumerate(texts)]
    return claims, same


def test_dense_chain_of_1500_claims_does_not_percolate():
    planted = 30
    claims, same = _planted_chain_set(planted=planted)
    assert len(claims) == 1500
    judge = Stub(rule=same)
    stats = []
    groups, judged = _run(judge, claims, workers=4, record_progress=stats.append)
    sizes = sorted((len(g) for g in groups), reverse=True)
    assert planted <= sizes[0] <= planted + planted // 2
    assert sizes[1] <= 3  # the chain splits into short runs

    # Transitive closure over the same candidates would have joined the chain.
    candidates = [(i, j) for i, j, _ in grade.candidate_pairs(claims)]
    closure = _union_find(Stub(rule=same), claims, candidates)
    assert max(map(len, closure)) > 1000

    final = stats[-1]
    assert not final["truncated"] and final["pairs_considered"] == len(candidates)
    # The call bound: one representative-pair judgment per candidate, plus the re-queues.
    asked = [frozenset(p) for p in judge.pairs]
    assert len(asked) == len(set(asked)) == judged == final["rep_pairs_judged"]
    assert judged <= final["pairs_considered"] + final["requeued"]
    merges = len(claims) - len(groups)
    assert final["requeued"] <= merges * grade.BATCH * grade.ROUND_BATCHES
    assert final["cluster_sizes"]["largest"] == sizes[:5]
    assert final["cluster_sizes"]["singletons"] == sizes.count(1)


@pytest.fixture
def small_rounds(monkeypatch):
    monkeypatch.setattr(grade, "BATCH", 4)
    monkeypatch.setattr(grade, "ROUND_BATCHES", 3)


def _truth_set(groups=40, size=4, seed=11):
    rng = random.Random(seed)
    syllables = [c + v for c in "bdfgklmnprstvz" for v in "aeiou"]
    claims, truth = [], {}
    for g in range(groups):
        core = " ".join("".join(rng.choice(syllables) for _ in range(5)) for _ in range(2))
        for m in range(size):
            text = f"{core} {''.join(rng.choice(syllables) for _ in range(4))} note"
            claims.append({"id": f"g{g}-m{m}", "text": text})
            truth[text] = g
    rng.shuffle(claims)
    return claims, truth


def _noisy(truth):
    """True equivalence plus a fixed pseudo-random false positive per pair."""

    def rule(a, b):
        return truth[a] == truth[b] or sum(map(ord, a + b)) % 13 == 0

    return rule


def test_worker_count_does_not_change_clusters_or_calls(small_rounds):
    claims, truth = _truth_set()
    results = []
    for workers in (1, 4):
        judge = Stub(rule=_noisy(truth))
        stats = []
        groups, judged = _run(judge, claims, workers=workers, record_progress=stats.append)
        results.append(
            (groups, judged, sorted(map(sorted, judge.pairs)), stats[-1]["verdicts"],
             stats[-1]["requeued"], stats[-1]["representatives"])
        )
    assert results[0] == results[1]
    assert len(results[0][0]) > 1


def test_equal_replies_give_equal_clusters_for_any_timing(small_rounds):
    import time

    claims, truth = _truth_set()
    jitter = random.Random(4)

    class Slow(Stub):
        def __call__(self, payload):
            time.sleep(jitter.random() / 300)
            return super().__call__(payload)

    runs = [_run(Slow(rule=_noisy(truth)), claims, workers=4) for _ in range(3)]
    assert runs[0] == runs[1] == runs[2]


class Stop(Exception):
    pass


@pytest.mark.parametrize("workers", [1, 3])
def test_resume_reuses_the_verdict_cache(small_rounds, workers):
    claims, truth = _truth_set()
    expected, expected_judged = _run(Stub(rule=_noisy(truth)), claims, workers=workers)

    first, saved = Stub(rule=_noisy(truth)), []

    def stop_after_a_few_rounds(stats):
        saved.append(stats)
        if len(saved) == 4:
            raise Stop

    with pytest.raises(Stop):
        _run(first, claims, workers=workers, record_progress=stop_after_a_few_rounds)
    stats = saved[-1]
    assert stats["truncated"] and stats["verdicts"] and 0 < stats["pairs_scanned"]
    resumed, lines = Stub(rule=_noisy(truth)), []
    groups, judged = _run(
        resumed, claims, workers=workers, checkpoint=_checkpoint(stats), announce=lines.append
    )
    assert groups == expected and judged == expected_judged
    both = [frozenset(p) for p in first.pairs + resumed.pairs]
    assert len(both) == len(set(both)) == judged
    assert "resuming after" in lines[0]


def test_failed_batch_is_rejudged_on_resume_and_earlier_verdicts_are_kept(monkeypatch):
    monkeypatch.setattr(grade, "BATCH", 1)
    monkeypatch.setattr(grade, "ROUND_BATCHES", 3)
    claims = _claims(*"abcdef")
    _fixed_candidates(monkeypatch, [(0, 1), (2, 3), (4, 5)])
    edges = [("a", "b"), ("c", "d"), ("e", "f")]
    calls, saved = [], []

    def flaky(payload):
        text = payload["pairs"][0]["a"]
        calls.append(text)
        if text == "c":
            raise grade.InsightError("fixture failure")
        return Stub(edges)(payload)

    with pytest.raises(grade.InsightError, match="fixture failure"):
        _run(flaky, claims, workers=3, record_progress=saved.append)
    assert sorted(calls) == ["a", "c", "e"]
    stats = saved[-1]
    # All candidates stay in the current round until its verdicts are available.
    assert stats["truncated"] and stats["pairs_scanned"] == 0 and stats["requeue"] == []
    assert stats["groups"] == [[c["id"]] for c in claims]
    assert stats["rep_pairs_judged"] == 2 and len(stats["verdicts"]) == 2
    calls.clear()
    groups, judged = _run(
        lambda payload: (calls.append(payload["pairs"][0]["a"]), Stub(edges)(payload))[1],
        claims,
        workers=3,
        checkpoint=_checkpoint(stats),
    )
    assert groups == [["c0", "c1"], ["c2", "c3"], ["c4", "c5"]] and judged == 3
    assert calls == ["c"]  # e-f was judged before the failure and is not asked again


@pytest.mark.parametrize(
    ("batch_size", "candidates", "edges", "failed_pair", "expected_groups"),
    [
        (
            2, [(0, 1), (1, 2), (3, 4)], ["ab", "bc", "ac", "de"], ("d", "e"),
            [["c0", "c1", "c2"], ["c3", "c4"]],
        ),
        (
            1, [(0, 1), (2, 3), (3, 4)], ["ab", "cd", "de"], ("c", "d"),
            [["c0", "c1"], ["c2", "c3"], ["c4"]],
        ),
    ],
    ids=["requeued-candidate", "next-round-candidate"],
)
@pytest.mark.parametrize("workers", [1, 2])
def test_mid_round_resume_preserves_clusters_and_judgments(
    monkeypatch, batch_size, candidates, edges, failed_pair, expected_groups, workers
):
    monkeypatch.setattr(grade, "BATCH", batch_size)
    monkeypatch.setattr(grade, "ROUND_BATCHES", 2)
    _fixed_candidates(monkeypatch, candidates)
    claims = _claims(*"abcde")
    uninterrupted = Stub(edges)
    expected_stats, expected_calls = [], []

    def record_call(judge, calls, payload):
        calls.append(tuple((p["a"], p["b"]) for p in payload["pairs"]))
        return judge(payload)

    expected = _run(
        lambda payload: record_call(uninterrupted, expected_calls, payload),
        claims, workers=workers, record_progress=expected_stats.append,
    )
    assert expected[0] == expected_groups

    judge, saved, successful_calls = Stub(edges), [], []

    def resume(payload):
        return record_call(judge, successful_calls, payload)

    def interrupted(payload):
        if (payload["pairs"][0]["a"], payload["pairs"][0]["b"]) == failed_pair:
            raise grade.InsightError("fixture failure")
        return resume(payload)

    with pytest.raises(grade.InsightError, match="fixture failure"):
        _run(interrupted, claims, workers=workers, record_progress=saved.append)
    assert len(successful_calls) == 1 and saved[-1]["truncated"]

    actual = _run(
        resume, claims, workers=workers, checkpoint=_checkpoint(saved[-1]),
        record_progress=saved.append,
    )
    assert actual == expected
    assert sorted(successful_calls) == sorted(expected_calls)
    assert saved[-1]["requeued"] == expected_stats[-1]["requeued"]


def test_progress_line_reports_the_counts_and_size_distribution(monkeypatch):
    claims = _claims(*"abcde")
    _fixed_candidates(monkeypatch, [(0, 1), (1, 2)])
    lines = []
    _run(Stub([("a", "b"), ("b", "c")]), claims, announce=lines.append)
    assert len(lines) == 2
    assert lines[0] == (
        "5 distinct claims, 2 candidate pairs, unfiltered batch count before re-queuing is 1"
    )
    assert lines[1] == (
        "2 candidate pairs, 3 representative pairs judged, 1 requeued; "
        "largest clusters [2, 1, 1, 1], 3 singletons; "
        "0 probe pairs judged, 0 merges blocked by probe"
    )
