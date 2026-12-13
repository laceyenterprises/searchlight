"""The merge probe on synthetic claims (insight-cluster-v6)."""

import random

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
            out[p["p"]] = int(
                self.rule(*sorted(pair)) if self.rule else pair in self.same
            )
        return {"same": out}


def _claims(*texts):
    return [{"id": f"c{i}", "text": text} for i, text in enumerate(texts)]


def _fixed_candidates(monkeypatch, pairs):
    monkeypatch.setattr(
        grade,
        "candidate_pairs",
        lambda _: [(i, j, 1.0 - n / 1000) for n, (i, j) in enumerate(pairs)],
    )


def _run(judge, claims, *, workers=1, **options):
    return grade.cluster_claims(
        judge, claims, rng=random.Random(9), arm_ids=[], workers=workers, **options
    )


def _start(*clusters):
    """A checkpoint that starts from the given clusters; each lists its members, the representative first."""
    return {
        "pairs_judged": 0,
        "clusters": [
            {"members": sorted(members), "representative": members[0]}
            for members in clusters
        ],
    }


def _checkpoint(stats):
    doc = dict(stats)
    groups, reps = doc.pop("groups"), doc.pop("representatives")
    doc["clusters"] = [
        {"members": g, "representative": r} for g, r in zip(groups, reps)
    ]
    return doc


def _texts(claims, pairs):
    return {frozenset((claims[i]["text"], claims[j]["text"])) for i, j in pairs}


def test_version_is_v6_and_probe_size_is_two():
    assert grade.CLUSTER_VERSION == "insight-cluster-v6"
    assert grade.PROBE_MEMBERS == 2


def test_two_level_chain_is_not_merged(monkeypatch):
    # X = {xray, whisky} (representative xray), Y = {yankee, mike}. yankee ~ xray and
    # mike ~ yankee, but mike !~ xray: mike joined Y through yankee alone.
    claims = _claims("xray", "whisky", "yankee", "mike")
    _fixed_candidates(monkeypatch, [(0, 2)])
    start = _start(["c0", "c1"], ["c2", "c3"])
    edges = [("xray", "yankee"), ("yankee", "mike")]

    stats = []
    judge = Stub(edges)
    groups, judged = _run(judge, claims, checkpoint=start, record_progress=stats.append)
    assert groups == [["c0", "c1"], ["c2", "c3"]]
    final = stats[-1]
    assert final["merges_blocked_by_probe"] == 1 and judged == 2
    assert final["rep_pairs_judged"] == 1 and final["probe_pairs_judged"] == 1
    assert final["blocked_merges"] == [["c0", "c2", ["c3"]]]
    assert _texts(claims, [(0, 2), (0, 3)]) == {frozenset(p) for p in judge.pairs}

    # Without the probe (v5) the same replies merge the two clusters.
    monkeypatch.setattr(grade, "PROBE_MEMBERS", 0)
    groups, _ = _run(Stub(edges), claims, checkpoint=start)
    assert groups == [["c0", "c1", "c2", "c3"]]


def test_a_singleton_absorbed_cluster_needs_no_probe(monkeypatch):
    # The larger cluster Y = {yankee, mike} keeps its representative, so X = {xray} is the
    # absorbed singleton. Nothing but the representative pair is asked.
    claims = _claims("xray", "yankee", "mike")
    _fixed_candidates(monkeypatch, [(0, 1)])
    stats = []
    judge = Stub([("xray", "yankee")])
    groups, judged = _run(
        judge,
        claims,
        checkpoint=_start(["c0"], ["c1", "c2"]),
        record_progress=stats.append,
    )
    assert groups == [["c0", "c1", "c2"]] and judged == 1
    assert (
        stats[-1]["representatives"] == ["c1"] and stats[-1]["probe_pairs_judged"] == 0
    )


def test_all_members_equivalent_merges_within_two_probe_pairs(monkeypatch):
    claims = _claims(
        "xray", "whisky", "victor", "uniform", "yankee", "mike", "tango", "romeo"
    )
    _fixed_candidates(monkeypatch, [(0, 4)])
    stats = []
    groups, judged = _run(
        Stub(rule=lambda a, b: 1),
        claims,
        checkpoint=_start(["c0", "c1", "c2", "c3"], ["c4", "c5", "c6", "c7"]),
        record_progress=stats.append,
    )
    assert groups == [[c["id"] for c in claims]]
    final = stats[-1]
    assert final["representatives"] == ["c0"] and final["merges_blocked_by_probe"] == 0
    assert final["probe_pairs_judged"] == grade.PROBE_MEMBERS == 2
    assert judged == final["pairs_judged"] == 3


def test_probes_are_the_members_least_similar_to_the_survivor(monkeypatch):
    claims = _claims(
        "alpha bravo charlie delta",  # c0, the surviving representative
        "echo foxtrot golf hotel",  # c1, X's second member
        "india juliet kilo lima",  # c2, the absorbed representative
        "alpha bravo charlie november",  # c3, shares three words with c0
        "alpha bravo oscar papa",  # c4, shares two
        "alpha quebec romeo sierra",  # c5, shares one
        "tango uniform victor whisky",  # c6, shares none
        "xray yankee zulu apple",  # c7-c9 fill out X so that X keeps its representative
        "banana cherry damson elder",
        "fig grape hazel iris",
    )
    _fixed_candidates(monkeypatch, [(0, 2)])
    start = _start(["c0", "c1", "c7", "c8", "c9"], ["c2", "c3", "c4", "c5", "c6"])
    # Member order in the checkpoint must not matter.
    scrambled = _start(["c0", "c1", "c7", "c8", "c9"], ["c2", "c6", "c4", "c3", "c5"])
    runs = []
    for checkpoint in (start, scrambled):
        judge = Stub(rule=lambda a, b: 1)
        _run(judge, claims, checkpoint=checkpoint)
        runs.append(judge.pairs)
    asked = {frozenset(p) for p in runs[0]}
    assert asked == _texts(claims, [(0, 2), (0, 6), (0, 5)])
    assert runs[0] == runs[1]


def test_probe_ties_go_to_the_lower_claim_index(monkeypatch):
    claims = _claims(
        "alpha bravo",  # c0
        "charlie delta",  # c1
        "echo foxtrot",  # c2, absorbed representative
        "golf hotel",  # c3
        "india juliet",  # c4
        "kilo lima",  # c5
        "mike november",  # c6, c7: fill out X
        "oscar papa",
    )
    _fixed_candidates(monkeypatch, [(0, 2)])
    judge = Stub(rule=lambda a, b: 1)
    _run(
        judge,
        claims,
        checkpoint=_start(["c0", "c1", "c6", "c7"], ["c2", "c5", "c3", "c4"]),
    )
    # No member shares a word with c0, so every similarity is 0 and the two lowest indexes win.
    assert {frozenset(p) for p in judge.pairs} == _texts(
        claims, [(0, 2), (0, 3), (0, 4)]
    )


def test_exact_duplicate_members_are_not_probed(monkeypatch):
    claims = _claims("xray", "whisky", "yankee", "yankee.", "mike", "victor")
    _fixed_candidates(monkeypatch, [(0, 2)])  # indices among the distinct claims
    judge = Stub(rule=lambda a, b: 1)
    groups, judged = _run(
        judge, claims, checkpoint=_start(["c0", "c1", "c5"], ["c2", "c3", "c4"])
    )
    assert groups == [["c0", "c1", "c2", "c3", "c4", "c5"]]
    # The duplicate of yankee carries its text, so only the other member is probed.
    assert len(judge.pairs) == 2 == judged


def _chain_scene(monkeypatch, *, absorbed=6, size=5):
    """One survivor X and several absorbed clusters, each holding ``size`` members."""
    texts = ["xray", "whisky", "victor", "uniform", "tango", "sierra", "romeo"]
    members, starts = [], [["c0", "c1", "c2", "c3", "c4", "c5", "c6"]]
    for k in range(absorbed):
        ids = []
        for m in range(size):
            ids.append(f"c{len(texts)}")
            texts.append(f"cluster{k}member{m}")
        starts.append(ids)
        members.append(ids)
    claims = _claims(*texts)
    reps = [ids[0] for ids in members]
    _fixed_candidates(monkeypatch, [(0, int(r[1:])) for r in reps])
    return claims, starts


def test_probes_cost_at_most_two_pairs_per_accepted_representative_pair(monkeypatch):
    claims, starts = _chain_scene(monkeypatch)
    stats = []
    groups, judged = _run(
        Stub(rule=lambda a, b: 1),
        claims,
        checkpoint=_start(*starts),
        record_progress=stats.append,
    )
    final = stats[-1]
    assert len(groups) == 1 and final["merges_blocked_by_probe"] == 0
    accepted = final["rep_pairs_judged"]
    assert accepted == 6
    assert final["probe_pairs_judged"] == grade.PROBE_MEMBERS * accepted
    assert judged == final["pairs_judged"] == 18


def test_a_rejected_representative_pair_is_never_probed(monkeypatch):
    claims, starts = _chain_scene(monkeypatch, absorbed=3)
    stats = []
    _run(Stub(), claims, checkpoint=_start(*starts), record_progress=stats.append)
    assert stats[-1]["rep_pairs_judged"] == 3 and stats[-1]["probe_pairs_judged"] == 0


def test_a_blocked_pair_is_not_judged_again(monkeypatch):
    # Two candidates map to the same representative pair; the block is judged and counted once.
    claims = _claims("xray", "whisky", "yankee", "mike")
    _fixed_candidates(monkeypatch, [(0, 2), (1, 2), (0, 3)])
    stats = []
    judge = Stub([("xray", "yankee")])
    groups, judged = _run(
        judge,
        claims,
        checkpoint=_start(["c0", "c1"], ["c2", "c3"]),
        record_progress=stats.append,
    )
    assert groups == [["c0", "c1"], ["c2", "c3"]]
    assert stats[-1]["merges_blocked_by_probe"] == 1
    assert len(judge.pairs) == len({frozenset(p) for p in judge.pairs}) == judged


def test_a_merge_waits_when_the_absorbed_cluster_changed(monkeypatch):
    # Round 1 merges c2 into c0's cluster and c3 into c2's. c3's probes were chosen
    # against {c3} alone, so its merge is re-queued after c2's merge grows it.
    monkeypatch.setattr(grade, "BATCH", 2)
    monkeypatch.setattr(grade, "ROUND_BATCHES", 1)
    claims = _claims("alpha", "bravo", "charlie", "delta")
    _fixed_candidates(monkeypatch, [(2, 3), (0, 2)])
    stats = []
    groups, _ = _run(
        Stub(rule=lambda a, b: 1),
        claims,
        checkpoint=_start(["c0", "c1"], ["c2"], ["c3"]),
        record_progress=stats.append,
    )
    assert groups == [["c0", "c1", "c2", "c3"]]
    assert stats[-1]["requeued"] >= 1


def _truth_set(groups=30, size=5, seed=11):
    rng = random.Random(seed)
    syllables = [c + v for c in "bdfgklmnprstvz" for v in "aeiou"]
    claims, truth = [], {}
    families = {}
    for g in range(groups):
        # Three groups share a family core, so claims of different facts are candidates too.
        family = families.setdefault(
            g // 3,
            " ".join(
                "".join(rng.choice(syllables) for _ in range(5)) for _ in range(2)
            ),
        )
        core = f"{family} {''.join(rng.choice(syllables) for _ in range(5))}"
        for m in range(size):
            text = f"{core} {''.join(rng.choice(syllables) for _ in range(4))} note"
            claims.append({"id": f"g{g}-m{m}", "text": text})
            truth[text] = g
    rng.shuffle(claims)
    return claims, truth


def _noisy(truth):
    def rule(a, b):
        return truth[a] == truth[b] or sum(map(ord, a + b)) % 4 == 0

    return rule


@pytest.fixture
def small_rounds(monkeypatch):
    monkeypatch.setattr(grade, "BATCH", 4)
    monkeypatch.setattr(grade, "ROUND_BATCHES", 3)


def test_worker_count_does_not_change_clusters_calls_or_probes(small_rounds):
    claims, truth = _truth_set()
    results = []
    for workers in (1, 4):
        judge = Stub(rule=_noisy(truth))
        stats = []
        groups, judged = _run(
            judge, claims, workers=workers, record_progress=stats.append
        )
        final = stats[-1]
        results.append(
            (
                groups,
                judged,
                sorted(map(sorted, judge.pairs)),
                final["verdicts"],
                final["requeued"],
                final["representatives"],
                final["blocked_merges"],
                final["probe_pairs_judged"],
            )
        )
    assert results[0] == results[1]
    assert results[0][7] > 0 and results[0][6]  # the probe ran and blocked something
    asked = [frozenset(p) for p in results[0][2]]
    assert len(asked) == len(set(asked)) == results[0][1]


def test_probe_pairs_never_exceed_two_per_representative_pair(small_rounds):
    claims, truth = _truth_set()
    stats = []
    _run(Stub(rule=_noisy(truth)), claims, record_progress=stats.append)
    final = stats[-1]
    assert (
        final["probe_pairs_judged"] <= grade.PROBE_MEMBERS * final["rep_pairs_judged"]
    )
    assert (
        final["pairs_judged"] == final["rep_pairs_judged"] + final["probe_pairs_judged"]
    )


class Fail(Exception):
    pass


@pytest.mark.parametrize("workers", [1, 3])
def test_a_probe_failure_resumes_without_rejudging_cached_pairs(monkeypatch, workers):
    monkeypatch.setattr(grade, "BATCH", 1)
    monkeypatch.setattr(grade, "ROUND_BATCHES", 2)
    claims = _claims("xray", "whisky", "victor", "uniform", "yankee", "mike", "tango")
    _fixed_candidates(monkeypatch, [(0, 4)])
    start = _start(["c0", "c1", "c2", "c3"], ["c4", "c5", "c6"])
    expected, expected_judged = _run(
        Stub(rule=lambda a, b: 1), claims, workers=workers, checkpoint=start
    )

    asked, saved = [], []

    def flaky(payload):
        pair = (payload["pairs"][0]["a"], payload["pairs"][0]["b"])
        asked.append(frozenset(pair))
        if "tango" in pair:  # the second probe
            raise grade.InsightError("fixture failure")
        return {"same": {payload["pairs"][0]["p"]: 1}}

    with pytest.raises(grade.InsightError, match="fixture failure"):
        _run(
            flaky,
            claims,
            workers=workers,
            checkpoint=start,
            record_progress=saved.append,
        )
    stats = saved[-1]
    # The representative pair and the first probe are saved; nothing merged yet.
    assert stats["rep_pairs_judged"] == 1 and stats["probe_pairs_judged"] == 1
    assert len(stats["verdicts"]) == 2 and stats["truncated"]
    assert stats["groups"] == [["c0", "c1", "c2", "c3"], ["c4", "c5", "c6"]]

    resumed = Stub(rule=lambda a, b: 1)
    groups, judged = _run(
        resumed,
        claims,
        workers=workers,
        checkpoint=_checkpoint(stats),
        record_progress=saved.append,
    )
    assert groups == expected and judged == expected_judged == 3
    assert [frozenset(p) for p in resumed.pairs] == [frozenset(("xray", "tango"))]
    assert saved[-1]["probe_pairs_judged"] == 2 and not saved[-1]["truncated"]


def test_blocked_merges_survive_a_checkpoint_round_trip(small_rounds):
    claims, truth = _truth_set(groups=12)
    saved = []
    _run(Stub(rule=_noisy(truth)), claims, record_progress=saved.append)
    first_blocked = next(s for s in saved if s["blocked_merges"])
    resumed = []
    _run(
        Stub(rule=_noisy(truth)),
        claims,
        checkpoint=_checkpoint(first_blocked),
        record_progress=resumed.append,
    )
    assert resumed[0]["blocked_merges"] == first_blocked["blocked_merges"]
    assert (
        resumed[-1]["merges_blocked_by_probe"]
        >= first_blocked["merges_blocked_by_probe"]
    )
