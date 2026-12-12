"""Dated profile sets: ``profiles@2026-11`` is frozen, ``profiles`` is the 2026-12 head."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

from sew.insight.catalog import PROFILE_DIR, load_profiles, load_set, load_shared, placeholders
from sew.insight.report import score
from sew.insight.run import request_body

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


NEW = (
    "exa.search.lite", "brave.answers", "parallel.research.responses",
    "claude-native.research.sonnet", "openai-responses.research", "gemini.research",
    "gemini.research.max", "gemini.research.grounding", "gemini.search",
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
    assert set(load_profiles(directory=HEAD)) == set(load_profiles(directory=FROZEN)) - {
        "claude-native.agent"}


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
