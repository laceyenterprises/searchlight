"""Dated profile sets: ``profiles@2026-11`` is frozen, ``profiles`` is the 2026-12 head."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

import pytest

from sew.insight.catalog import PROFILE_DIR, load_profiles, load_set, load_shared, placeholders
from sew.cli import main
from sew.insight.report import score
from sew.insight.run import plan_run, request_body, run

ROOT = Path(__file__).resolve().parents[1]
HEAD = ROOT / PROFILE_DIR
FROZEN = ROOT / "config/insight/profiles@2026-11"
REPORT = ROOT / "reports/2026-11-11-software-factory-insight-bakeoff"

# sha256 of each file as it stood before the 2026-12 update. Editing the frozen
# set would change the comparable key of the 2026-11-11 report.
FROZEN_SHA256 = {
    "_shared.json": "85f80f865417c6a6752a168d4dfaf4c18c53f95b22f4d36e9050678e1fd72cf2",
    "brave.research.json": "5985bc8440d91aaee69b2060a08f6707dfa83f54cd8007d6b08ba8f3e55bc233",
    "brave.search.json": "cac9cc4f17516affb4c7f8d487fadb47a575ce1bdec0f0558eea6eb64dee82c0",
    "claude-native.research.json": "ad46154c78d474c05d06b8fa9c5ae05f3788e009ed9fc379ac1d4563cf3e5a27",
    "claude-native.search.json": "32c920e41adf2eca710da53cde6a3929a79f4ea4d9176aeb4dd80a5cbed75278",
    "codex-native.search.json": "4bc534afbe9d20fa0c8fd32dcea12854d924e26192706a9f8bc2d7506bee4f25",
    "exa.research.json": "c696ca3d331f144dacd6b434e3c0b3f621674b85f6dbb22084d7c3e2e6afcaaa",
    "exa.research.xhigh.json": "fa6ad31f3cce65b1115853c25cbc6df060f3374e17418ec790603c2780e782c4",
    "exa.search.json": "9717d22c3ef3dbf625f58e9ec7090f53c116733069c474b35cfb11ad4f1163bb",
    "exa.search.std.json": "38e20758a3289032b80b0595d6a708fdf26ec523d585f4d7c9f18264ed3d6d96",
    "firecrawl.research.json": "76cd789aeaad8228015db05236ff7507b8a7af0b514ea48d76e67adb31294eb4",
    "firecrawl.search.json": "93e5ee7157e55c8949611ca821026b20e1046536637195e16800d825f20f6e8e",
    "gemini-grounding.research.json": "5ea05c51cbe17fe45831ff17266d9335e470f76e5f3495b547b7d3dd906c09c1",
    "parallel.research.json": "3a71ad7e0d426f1928acb1a034e4e0c47b0917ef17f9bb137a851dc0380f6a89",
    "parallel.research.pro.json": "b322cf9570c945ca83792179f5d27c68c3db98ee155f5034532ba14476d4d037",
    "parallel.search.json": "2df81d9c19c1be3960ab40b1cae69cd5774d5df49271c564ac2232e0558c0292",
    "perplexity.research.json": "d1db03d0acd4c8f4e4892bfd3ac9ea43d3956220ab1584a100799a60bf0816f2",
    "perplexity.search.json": "82c8adcbf81c5a1beea58c8baf776f67d696550b095408c0f9734ddbf8187a19",
    "tavily.research.json": "062617ba6d6a816ce846b97bc275204a8fabd1913fa461a841d494fb34c90612",
    "tavily.research.mini.json": "901c7eadc5002a08d32506d5911b4fa6b8ecbb56b394d0ac227182042bdab2dd",
    "tavily.search.json": "7a56bc22d7307d23d4d7d4cc68f33da84bad13aa7d9246bda5f552a9f9f15609",
    "xai-grok.research.json": "c3f1893320500e08e233e142bb62910a18eec1c7db912c29cd898cd0ce0b3055",
}


def test_2026_11_profiles_are_byte_identical_to_the_frozen_originals():
    on_disk = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in FROZEN.glob("*.json")}
    assert on_disk == FROZEN_SHA256


def test_frozen_profiles_still_resolve_the_2026_11_11_comparable_key(tmp_path):
    data_dir = REPORT / "data"
    manifest = json.loads((data_dir / "manifest.json").read_text(encoding="utf-8"))
    published = json.loads((REPORT / "summary.json").read_text(encoding="utf-8"))
    # The published import has no frozen profile. Use its recorded hash.
    assert manifest["profiles"]["claude-native.agent"]["imported"] is True
    arms = sorted(manifest["profiles"].keys() - {"claude-native.agent"})
    frozen = load_profiles(arms, directory=FROZEN)
    assert set(frozen) == set(arms)
    for arm_id, profile in frozen.items():
        assert profile.sha256 == manifest["profiles"][arm_id]["sha256"], arm_id
        manifest["profiles"][arm_id]["sha256"] = profile.sha256
    assert load_shared(FROZEN).sha256 == manifest["shared_sha256"]

    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    for name in ("grading", "cells", "ledger.json"):
        (tmp_path / name).symlink_to(data_dir / name)
    assert score(tmp_path)["run"]["comparable_key"] == published["run"]["comparable_key"]


def test_cli_profile_directory_is_used_and_never_recorded(
    tmp_path, capsys, monkeypatch
):
    from sew.providers import CredentialUnavailable

    folder = tmp_path / "operator-profiles"
    folder.mkdir()
    (folder / "_shared.json").write_bytes((HEAD / "_shared.json").read_bytes())
    profile = json.loads((HEAD / "brave.search.json").read_text())
    profile["est_cost_usd_per_question"] = 0.0123
    (folder / "brave.search.json").write_text(json.dumps(profile))
    flags = [
        "insight",
        "run",
        "--set",
        "software-factories-2026-11",
        "--profile-dir",
        str(folder),
        "--questions",
        "Q01",
        "--state-root",
        str(tmp_path),
        "--run",
        "test-profiles",
    ]
    assert main([*flags, "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["est_usd_by_arm"] == {
        "brave.search": 0.0123
    }

    def unavailable(*_):
        raise CredentialUnavailable("synthetic missing key")

    monkeypatch.setattr("sew.insight.run.CredentialResolver.resolve", unavailable)
    monkeypatch.setenv("SEW_HARNESS_LIVE", "1")
    assert main(flags) == 0
    manifest = (tmp_path / "insight/runs/test-profiles/manifest.json").read_text()
    assert str(folder) not in manifest
    assert json.loads(manifest)["profiles"]["brave.search"]["profile"] == profile


def test_same_run_replays_frozen_requests_and_keeps_distinct_arm_ids(tmp_path):
    from sew.providers import CredentialUnavailable

    class MissingKey:
        def resolve(self, _):
            raise CredentialUnavailable("synthetic missing key")

    arms = ["brave.search", "parallel.search"]
    plan = plan_run(
        "software-factories-2026-11",
        arms=arms,
        question_ids=["Q01", "Q24"],
        profile_dir=HEAD,
        baseline_profile_dir=FROZEN,
        state_root=tmp_path,
        extractor_model="claude-sonnet-5-5",
        today=date(2026, 12, 12),
    )
    assert set(plan["profiles"]) == {
        *arms,
        "brave.search.nov26",
        "parallel.search.nov26",
    }
    # Preload only the live cache. The baseline must still read the archived transform.
    live_cache = Path(plan["run_dir"]) / "query-writer"
    live_cache.mkdir(parents=True)
    for qid in ("Q01", "Q24"):
        (live_cache / f"{qid}.json").write_text(
            json.dumps(
                {
                    "objective": "Current objective.",
                    "keyword_queries": ["current keyword query"],
                }
            )
        )
    plan["query_writer_questions"] = []
    run(plan, resolver=MissingKey(), sleep=lambda _: None, progress=None)
    run_dir = Path(plan["run_dir"])
    for arm in arms:
        for qid in ("Q01", "Q24"):
            alias = arm + ".nov26"
            archived = json.loads(
                (REPORT / "data/cells" / qid / f"{arm}.json").read_text()
            )
            replay = json.loads((run_dir / "cells" / qid / f"{alias}.json").read_text())
            assert replay["arm_id"] == alias
            assert replay["request"] == archived["request"]
            assert replay["profile_sha256"] == archived["profile_sha256"]
    manifest = (run_dir / "manifest.json").read_text()
    assert str(FROZEN) not in manifest
    assert json.loads(manifest)["baseline"]["parallel.search.nov26"]["questions"] == [
        "Q01",
        "Q24",
    ]


NEW = (
    "exa.search.lite", "brave.answers", "parallel.research.responses",
    "claude-native.research.sonnet", "openai-responses.research", "gemini.research",
    "gemini.research.max", "gemini.research.grounding", "gemini.search",
    "firecrawl.research.alexandria", "firecrawl.search.ultra",
)


def _head_profiles():
    return load_profiles(sorted(p.stem for p in HEAD.glob("*.json") if not p.name.startswith("_")),
                         directory=HEAD)


def test_2026_12_profiles_validate_and_render_every_request():
    iset, shared = load_set("software-factories-2026-11"), load_shared(HEAD)
    profiles = _head_profiles()
    assert set(NEW) <= set(profiles)
    for profile in (p for p in profiles.values() if p.runnable or p.terms_pending):
        for question in (iset.questions[0], iset.questions[-1]):
            values = placeholders(question, profile, shared, date(2026, 12, 6),
                                  writer={"objective": "o", "keyword_queries": ["a", "b"]},
                                  extractor_model="m")
            request_body(profile, question, values)  # raises on any unresolved slot


def test_new_profiles_are_opt_in_so_default_runs_keep_their_arm_set():
    assert not set(NEW) & set(load_profiles(directory=HEAD))
    assert set(load_profiles(directory=HEAD)) == set(
        load_profiles(directory=FROZEN)
    ) - {"claude-native.agent", "claude-native.research"}


def test_firecrawl_alexandria_and_ultra_profile_hashes():
    hashes = {
        "firecrawl.research.alexandria": (
            "f1688d2c9a847b0a061543b43719096050070d64b1ec8029669384ee10918034"
        ),
        "firecrawl.search.ultra": (
            "89686185c450859957ccbd05f69988da86f38d398665422c423d3864f94639fa"
        ),
    }
    profiles = load_profiles(list(hashes), directory=HEAD)
    assert {arm: profile.sha256 for arm, profile in profiles.items()} == hashes


@pytest.mark.parametrize(
    ("variant", "baseline", "addition"),
    [
        (
            "firecrawl.research.alexandria",
            "firecrawl.research.structured",
            {"exchange": {"enabled": True, "maxCalls": 16}},
        ),
        ("firecrawl.search.ultra", "firecrawl.search.highlights", {"lane": "ultra"}),
    ],
)
@pytest.mark.parametrize("freshness_days", [None, 7])
def test_firecrawl_variants_add_one_request_field(
    variant, baseline, addition, freshness_days
):
    profiles = load_profiles([variant, baseline], directory=HEAD)
    question = {"id": "Q1", "text": "How is ceramic bearing load measured?"}
    if freshness_days is not None:
        question["freshness_days"] = freshness_days
    shared = load_shared(HEAD)
    requests = {
        arm: request_body(
            profile, question, placeholders(question, profile, shared, date(2026, 1, 1))
        )
        for arm, profile in profiles.items()
    }
    for field in ("method", "endpoint", "headers", "poll"):
        assert getattr(profiles[variant], field) == getattr(profiles[baseline], field)
    assert not addition.keys() & requests[baseline].keys()
    assert requests[variant] == {**requests[baseline], **addition}


def test_exa_lite_differs_from_the_std_variant_only_in_the_search_type():
    profiles = _head_profiles()
    lite, std = profiles["exa.search.lite"], profiles["exa.search.std"]
    assert lite.params["type"] == "lite" and std.params["type"] == "auto"
    assert {**lite.params, "type": "auto"} == std.params
    assert "maxAgeHours" not in json.dumps(lite.params) and lite.raw["variant_of"] == "exa.search"


def test_brave_answers_enables_citations_and_research_omits_the_flag():
    profiles = _head_profiles()
    answers, research = profiles["brave.answers"].params, profiles["brave.research"].params
    assert answers["enable_citations"] is True and answers["stream"] is True
    assert answers["enable_research"] is False
    assert research["enable_research"] is True and "enable_citations" not in research
    assert profiles["brave.answers"].credential == profiles["brave.research"].credential


def test_parallel_responses_arm_sits_beside_the_task_api_arm():
    profiles = _head_profiles()
    task, resp = profiles["parallel.research"], profiles["parallel.research.responses"]
    assert (task.method, task.endpoint) == ("POST", "https://api.parallel.ai/v1/tasks/runs")
    assert (resp.method, resp.endpoint) == ("POST", "https://api.parallel.ai/v1/responses")
    assert resp.params["model"] == "parallel" and resp.poll is None  # synchronous only
    assert task.sha256 == load_profiles(["parallel.research"], directory=FROZEN)["parallel.research"].sha256


def test_gemini_grounding_records_the_carbon_price_and_perplexity_keeps_high():
    profiles = _head_profiles()
    gemini = profiles["gemini.research.grounding"]
    assert gemini.raw["params"]["model"] == "gemini-4-carbon"
    assert gemini.raw["model_price_usd_per_1m_tokens"]["input"] == 4.0
    assert gemini.raw["model_price_usd_per_1m_tokens"]["output"] == 20.0
    perplexity = profiles["perplexity.research"]
    assert perplexity.params["effort"] == "high" and "gpt-6.1-terra" in perplexity.raw["cost_model"]
    assert "gpt-6.2-sol" in perplexity.raw["rationale"]["effort"]
