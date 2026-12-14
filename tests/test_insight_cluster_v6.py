"""The merge probe on synthetic claims (insight-cluster-v6)."""

import random
from pathlib import Path

import pytest
from conftest import PAGES, FakeModel
from conftest import _run as run_fixture

from sew.insight import grade
from sew.insight.run import read_json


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
    # Round 1 accepts both representative pairs. c3 joins c2 first, which grows the
    # absorbed cluster {c2} that (0, 2) planned its probes against, so (0, 2) is
    # re-queued. Round 2 plans it again against {c2, c3} and probes c3.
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
    final = stats[-1]
    assert final["requeued"] == 1
    assert final["rep_pairs_judged"] == 2 and final["probe_pairs_judged"] == 1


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


X_WORDS = "alpha bravo charlie delta"


def _growing_scene(monkeypatch, *, negative):
    """X (5 claims, survivor x) vs Y = {y, m1}; Y then gains n1 and n2, both less similar to x.

    The judge says every pair is equivalent except the ``negative`` ones. Candidates,
    one per round: (x, y), (y, n1), (y, n2), then (x, y) again.
    """
    claims = _claims(
        X_WORDS,  # c0 x, the surviving representative
        "echo foxtrot golf hotel",
        "india juliet kilo lima",
        "mike november oscar papa",
        "quebec romeo sierra tango",
        "uniform victor whisky yankee",  # c5 y, the absorbed representative
        "alpha bravo charlie zulu",  # c6 m1, close to x
        "apple banana cherry damson",  # c7 n1
        "elder fig grape hazel",  # c8 n2
    )
    monkeypatch.setattr(grade, "BATCH", 1)
    monkeypatch.setattr(grade, "ROUND_BATCHES", 1)
    _fixed_candidates(monkeypatch, [(0, 5), (5, 7), (5, 8), (0, 5)])
    differ = {frozenset((claims[0]["text"], claims[m]["text"])) for m in negative}
    start = _start(["c0", "c1", "c2", "c3", "c4"], ["c5", "c6"], ["c7"], ["c8"])

    def judge():
        return Stub(rule=lambda a, b: frozenset((a, b)) not in differ)

    return claims, start, judge


def _no_pair_with_x(claims, judge, members):
    asked = {frozenset(p) for p in judge.pairs}
    return all(
        frozenset((claims[0]["text"], claims[m]["text"])) not in asked for m in members
    )


def test_a_blocked_merge_stays_blocked_when_the_absorbed_cluster_gains_members(
    monkeypatch,
):
    # Scenario (a): x differs from m1. Y then gains n1 and n2, which both match x, so
    # the re-planned probes would pass. The cached x != m1 still blocks the merge.
    claims, start, make = _growing_scene(monkeypatch, negative=[6])
    stats, judge = [], make()
    groups, judged = _run(judge, claims, checkpoint=start, record_progress=stats.append)
    assert groups == [["c0", "c1", "c2", "c3", "c4"], ["c5", "c6", "c7", "c8"]]
    final = stats[-1]
    assert final["blocked_merges"] == [["c0", "c5", ["c6"]]]
    # (x, y), the probe x-m1, then (y, n1) and (y, n2): nothing is judged for x-n1 or x-n2.
    assert judged == 4 == len(judge.pairs)
    assert _no_pair_with_x(claims, judge, [7, 8])


def test_the_known_negative_survives_a_checkpoint_resume(monkeypatch):
    claims, start, make = _growing_scene(monkeypatch, negative=[6])
    stats = []
    _run(make(), claims, checkpoint=start, record_progress=stats.append)
    blocked_at = next(s for s in stats if s["blocked_merges"])
    assert blocked_at["groups"][1] == ["c5", "c6"]  # taken right after the block
    judge = make()
    resumed = []
    groups, _ = _run(
        judge,
        claims,
        checkpoint=_checkpoint(blocked_at),
        record_progress=resumed.append,
    )
    assert groups == [["c0", "c1", "c2", "c3", "c4"], ["c5", "c6", "c7", "c8"]]
    assert resumed[-1]["blocked_merges"] == [["c0", "c5", ["c6"]]]
    assert _no_pair_with_x(claims, judge, [7, 8])


def _w_scene(monkeypatch):
    """Scenario (b): Y = {y, m1} is blocked by x != m1, then absorbed by W; x meets W next."""
    claims = _claims(
        X_WORDS,  # c0 x
        "echo foxtrot golf hotel",
        "india juliet kilo lima",
        "mike november oscar papa",
        "quebec romeo sierra tango",
        "uniform victor whisky yankee",  # c5, the sixth member of X
        "apple banana cherry damson",  # c6 y
        "alpha bravo charlie zulu",  # c7 m1, close to x
        "elder fig grape hazel",  # c8 w
        "ivory jade kiwi lemon",
        "maple nutmeg olive peach",
    )
    monkeypatch.setattr(grade, "BATCH", 1)
    monkeypatch.setattr(grade, "ROUND_BATCHES", 1)
    _fixed_candidates(monkeypatch, [(0, 6), (6, 8), (0, 8)])
    start = _start(
        ["c0", "c1", "c2", "c3", "c4", "c5"], ["c6", "c7"], ["c8", "c9", "c10"]
    )
    differ = frozenset((X_WORDS, claims[7]["text"]))
    return claims, start, Stub(rule=lambda a, b: frozenset((a, b)) != differ)


def test_a_merge_with_the_cluster_that_absorbed_the_blocked_one_stays_blocked(
    monkeypatch,
):
    # Scenario (b): Y joins W, so (x, w) now probes W's two least similar members. m1 is
    # not among them, but the cached x != m1 still blocks the merge.
    claims, start, judge = _w_scene(monkeypatch)
    stats = []
    groups, _ = _run(judge, claims, checkpoint=start, record_progress=stats.append)
    assert groups == [
        ["c0", "c1", "c2", "c3", "c4", "c5"],
        ["c10", "c6", "c7", "c8", "c9"],
    ]
    final = stats[-1]
    assert final["representatives"] == ["c0", "c8"]
    assert final["blocked_merges"] == [["c0", "c6", ["c7"]], ["c0", "c8", ["c7"]]]
    # Judged: (x, y), x-m1, (y, w), w-m1 and (x, w). No probe for the second block.
    assert len(judge.pairs) == 5 == final["pairs_judged"]
    assert final["probe_pairs_judged"] == 2


def _merges(snapshots):
    """(survivor, absorbed) of each merge, read off consecutive snapshots of one-candidate rounds."""
    out = []
    for before, after in zip(snapshots, snapshots[1:]):
        for dropped in set(before["representatives"]) - set(after["representatives"]):
            survivor = next(
                rep
                for group, rep in zip(after["groups"], after["representatives"])
                if dropped in group
            )
            out.append((survivor, dropped))
    return out


def _assert_blocked_records_are_sound(snapshots):
    final = snapshots[-1]
    blocked = [tuple(b[:2]) for b in final["blocked_merges"]]
    assert len(blocked) == len(set(blocked)) == final["merges_blocked_by_probe"]
    merged = _merges(snapshots)
    assert merged
    for earlier, later in zip(snapshots, snapshots[1:]):
        # A pair recorded in one round never merges in a later one.
        recorded = {tuple(b[:2]) for b in earlier["blocked_merges"]}
        assert not recorded & set(_merges([earlier, later]))
    assert not set(blocked) & set(merged)


def test_blocked_merges_are_recorded_once_and_never_merge_later(monkeypatch):
    # Both m1 and n2 differ from x, so the later (x, y) candidate is blocked a second
    # time on a different member. The pair is still recorded once.
    claims, start, make = _growing_scene(monkeypatch, negative=[6, 8])
    stats, judge = [], make()
    groups, _ = _run(judge, claims, checkpoint=start, record_progress=stats.append)
    assert groups == [["c0", "c1", "c2", "c3", "c4"], ["c5", "c6", "c7", "c8"]]
    assert stats[-1]["blocked_merges"] == [["c0", "c5", ["c6"]]]
    assert _no_pair_with_x(claims, judge, [7, 8])
    _assert_blocked_records_are_sound(stats)


def test_noisy_judge_records_are_unique_and_never_merge_later(monkeypatch):
    monkeypatch.setattr(grade, "BATCH", 1)
    monkeypatch.setattr(grade, "ROUND_BATCHES", 1)
    claims, truth = _truth_set(groups=12)
    stats = []
    _run(Stub(rule=_noisy(truth)), claims, record_progress=stats.append)
    assert stats[-1]["blocked_merges"]
    _assert_blocked_records_are_sound(stats)


def test_cluster_artifact_persists_probe_counts_and_resumes_after_a_probe_failure(
    tmp_path, monkeypatch
):
    # Three candidates over the first four claims: (0, 1) and (2, 3) merge, then (0, 2) joins two
    # clusters of two, which needs one probe. Every judge call carries one pair.
    monkeypatch.setattr(grade, "BATCH", 1)
    monkeypatch.setattr(grade, "ROUND_BATCHES", 1)
    _fixed_candidates(monkeypatch, [(0, 1), (2, 3), (0, 2)])
    calls, fail_on, asked = [], [None], []

    class Judge(FakeModel):
        def __call__(self, payload):
            if payload["instructions"] != grade.EQUIVALENT:
                return super().__call__(payload)
            calls.append(None)
            if len(calls) == fail_on[0]:
                raise grade.InsightError("fixture failure")
            asked.extend(frozenset((p["a"], p["b"])) for p in payload["pairs"])
            return {"same": dict.fromkeys((p["p"] for p in payload["pairs"]), 1)}

    plan, _ = run_fixture(tmp_path)
    run = Path(plan["run_dir"])
    options = {
        "extractor": lambda: Judge([]),
        "judge": lambda: Judge([]),
        "capture": PAGES.__getitem__,
        "set_root": tmp_path,
        "progress": None,
        "workers": 1,
    }
    path = run / "grading/clusters/Q1.json"

    done = grade.grade_run(run, seed=7, **options)
    assert not done["errors"]
    expected = read_json(path)
    for key in ("probe_pairs_judged", "merges_blocked_by_probe", "blocked_merges"):
        assert key in expected
    assert expected["probe_pairs_judged"] == 1 and expected["blocked_merges"] == []
    assert expected["rep_pairs_judged"] == 3 and not expected["truncated"]

    # Interrupt the probe: the fourth judge call.
    path.unlink()
    calls.clear()
    asked.clear()
    fail_on[0] = 4
    failed = grade.grade_run(run, seed=7, **options)
    assert failed["errors"] == ["Q1: fixture failure"]
    partial = read_json(path)
    assert partial["truncated"] and partial["probe_pairs_judged"] == 0
    assert len(partial["verdicts"]) == 3
    cached = set(asked)
    assert len(cached) == 3

    # Resume: only the failed probe is judged, and the clusters match the clean run.
    calls.clear()
    asked.clear()
    fail_on[0] = None
    resumed = grade.grade_run(run, seed=7, **options)
    assert not resumed["errors"]
    final = read_json(path)
    assert not final["truncated"]
    assert final["clusters"] == expected["clusters"]
    assert final["verdicts"] == expected["verdicts"]
    assert final["probe_pairs_judged"] == 1 and final["pairs_judged"] == 4
    assert len(asked) == 1 and not set(asked) & cached


def test_resume_keeps_probe_batch_labels_after_a_negative(monkeypatch):
    monkeypatch.setattr(grade, "BATCH", 2)
    claims = _claims(*(f"claim {index}" for index in range(14)))
    _fixed_candidates(monkeypatch, [(0, 2), (4, 7), (10, 12)])
    start = _start(["c0", "c1"], ["c2", "c3"], ["c4", "c5", "c6"],
                   ["c7", "c8", "c9"], ["c10", "c11"], ["c12", "c13"])
    stats, seen = [], []
    fail = True

    def judge(payload):
        answers = {}
        for pair in payload["pairs"]:
            left, right = int(pair["a"].split()[-1]), int(pair["b"].split()[-1])
            if (left, right) == (10, 13) and fail:
                raise grade.InsightError("fixture probe failure")
            seen.append((pair["p"], left, right))
            answers[pair["p"]] = int((left, right) != (4, 8) and not (
                (left, right) == (10, 13) and pair["p"] == "p2"
            ))
        return {"same": answers}

    with pytest.raises(grade.InsightError, match="fixture probe failure"):
        _run(judge, claims, checkpoint=start, record_progress=stats.append)
    checkpoint = _checkpoint(stats[-1])
    assert checkpoint["probe_pairs_judged"] == 2
    fail = False
    seen.clear()
    resumed = _run(judge, claims, checkpoint=checkpoint)
    assert seen == [("p1", 4, 9), ("p2", 10, 13)]
    assert resumed == _run(judge, claims, checkpoint=start)
