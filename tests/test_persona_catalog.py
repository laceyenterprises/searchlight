import csv
import json
import shutil
import unicodedata
from copy import deepcopy
from datetime import date
from pathlib import Path

import pytest
import yaml

from conftest import Transport
from sew.cli import main
from sew.insight.grade import EXTRACT
from sew.persona import catalog
from sew.persona.catalog import TASK_FAMILIES, load_persona, load_set, load_study_set
from sew.persona.policy import (
    Creator,
    PersonaError,
    PublicAccount,
    load_optouts,
    public_discovery_rows,
)

FIXTURE = Path(__file__).parent / "fixtures" / "persona"


@pytest.fixture
def study_files(tmp_path):
    directory = tmp_path / catalog.SET_DIR
    shutil.copytree(FIXTURE, directory)
    return directory / "synthetic-study.yaml"


def test_valid_set_at_eligibility_boundaries_and_cli(study_files, monkeypatch, capsys):
    root = study_files.parents[2]
    study = load_set(study_files.stem, root)
    assert study.version == 1
    assert study.frozen_on == date(2026, 12, 6)
    assert study.task_families == TASK_FAMILIES
    assert [creator.id for creator in study.panel] == ["creator-a"]
    assert study.panel[0].accounts[0].followers == 10_000
    assert (study.frozen_on - study.panel[0].accounts[1].last_public_post).days == 90
    assert study.personas[0].target_orgs == ("example-org",)
    assert study.target_orgs[0].job_boards[0].provider == "greenhouse"
    monkeypatch.setattr(catalog, "module_root", lambda: root)
    assert main(["persona", "set", "validate", "--set", study.set_id]) == 0
    assert "1 panel creators" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        (("version",), True, "version must be 1"),
        (("frozen_on",), "2026-11-31", "valid YYYY-MM-DD"),
        (("task_families", 4), "discovery", "list each family once"),
        (("personas", 0, "target_orgs"), ["unknown-org"], "reference ids"),
        (
            ("target_orgs", 0, "job_boards", "greenhouse"),
            "https://board.example",
            "job-board id",
        ),
        (("panel", 0, "contact"), {}, "unsupported fields"),
        (("panel", 0, "public_professional"), False, "public professional creator"),
        (
            ("panel", 0, "accounts", "youtube", "followers"),
            True,
            "non-negative integer",
        ),
        (
            ("panel", 0, "accounts", "youtube", "followers"),
            9_999,
            "10,000 followers on one platform",
        ),
        (
            ("panel", 0, "accounts", "bluesky", "last_public_post"),
            "2026-09-06",
            "within 90 days",
        ),
        (
            ("panel", 0, "accounts", "bluesky", "last_public_post"),
            "2026-12-07",
            "after the freeze date",
        ),
    ],
)
def test_invalid_set_diagnostics(
    study_files, monkeypatch, capsys, path, value, message
):
    document = yaml.safe_load(study_files.read_text())
    field = document
    for key in path[:-1]:
        field = field[key]
    field[path[-1]] = value
    study_files.write_text(yaml.safe_dump(document))
    monkeypatch.setattr(catalog, "module_root", lambda: study_files.parents[2])
    assert main(["persona", "set", "validate", "--set", study_files.stem]) == 2
    captured = capsys.readouterr()
    assert message in captured.err
    assert "withdrawn" not in (captured.out + captured.err).casefold()


def test_duplicate_creator_and_duplicate_yaml_fields_are_refused(study_files):
    document = yaml.safe_load(study_files.read_text())
    duplicate = deepcopy(document["panel"][0])
    duplicate["id"] = "creator-duplicate"
    duplicate["accounts"]["youtube"]["handle"] = "EXAMPLE-VOICE"
    document["panel"].append(duplicate)
    study_files.write_text(yaml.safe_dump(document))
    with pytest.raises(PersonaError, match="shares a platform handle"):
        load_study_set(study_files)
    with study_files.open("a") as handle:
        handle.write("version: 1\n")
    with pytest.raises(PersonaError, match="could not parse YAML on line"):
        load_study_set(study_files)


def test_optout_removes_ineligible_creator_and_carries_aliases(study_files):
    study_files.with_name("optout.txt").write_text(
        "youtube:eXample-withdrawn # synthetic handle\n"
    )
    study = load_study_set(study_files)
    assert study.opted_out_count == 1
    assert [creator.id for creator in study.panel] == ["creator-a"]
    assert study.optouts.matches_handle("bluesky", "@example-withdrawn-alt.example")
    assert not study.optouts.matches_handle("bluesky", "@example-withdrawn")
    study_files.with_name("optout.txt").write_text("")
    with pytest.raises(PersonaError, match="10,000 followers"):
        load_study_set(study_files)


def test_optional_account_fields_accept_null(study_files):
    document = yaml.safe_load(study_files.read_text())
    accounts = document["panel"][0]["accounts"]
    accounts["youtube"]["last_public_post"] = None
    accounts["bluesky"]["followers"] = None
    study_files.write_text(yaml.safe_dump(document))

    study = load_study_set(study_files)
    loaded = {account.platform: account for account in study.panel[0].accounts}
    assert loaded["youtube"].last_public_post is None
    assert loaded["bluesky"].followers is None


def test_duplicate_creator_id_is_refused_before_optouts(study_files):
    document = yaml.safe_load(study_files.read_text())
    document["panel"][1]["id"] = document["panel"][0]["id"]
    study_files.write_text(yaml.safe_dump(document))

    with pytest.raises(PersonaError, match="^panel creator ids must be unique$"):
        load_study_set(study_files)


def test_optouts_can_empty_the_panel(study_files):
    with study_files.with_name("optout.txt").open("a") as handle:
        handle.write("\nyoutube:example-voice\n")
    study = load_study_set(study_files)
    assert study.panel == ()
    assert study.opted_out_count == 2


def test_discovery_normalizes_platforms_for_optouts_and_aliases(tmp_path):
    path = tmp_path / "optout.txt"
    path.write_text("youtube:example-withdrawn\n")
    policy = load_optouts(path)
    assert policy.matches_handle(" YouTube ", "@Example-Withdrawn")
    assert not policy.matches_handle(" Bluesky ", "@Example-Withdrawn")

    creators = (
        Creator(
            "creator-alias",
            "Example Alias Voice",
            True,
            (PublicAccount("bluesky", "example-alias", 12_000),),
        ),
        Creator(
            "creator-withdrawn",
            "Example Withdrawn Voice",
            True,
            (
                PublicAccount(" YouTube ", "@Example-Withdrawn", 15_000),
                PublicAccount(" BlueSky ", "@Example-Alias"),
            ),
        ),
    )
    visible, expanded = policy.exclude(creators)
    assert visible == ()
    assert expanded.matches_handle("bluesky", "example-alias")
    assert public_discovery_rows(creators, policy) == []


@pytest.mark.parametrize(
    ("entry", "name", "handle"),
    [
        ("name:José Example", unicodedata.normalize("NFD", "José Example"), "example"),
        ("name:José Example", "Jose\u200b\u0301 Example", "example"),
        ("youtube:example", "Example Voice", "＠ｅｘａｍｐｌｅ"),
        ("example", "Example Voice", "exam\u200bple"),
        ("youtube:Ｉ", "Example Voice", "i"),
        ("youtube:İ", "Example Voice", "İ"),
        ("youtube:¼", "Example Voice", "¼"),
        ("youtube:¼", "Example Voice", "¼\ufe0f"),
    ],
)
def test_discovery_normalizes_unicode_optouts(tmp_path, entry, name, handle):
    path = tmp_path / "optout.txt"
    path.write_text(f"{entry}\n", encoding="utf-8")
    creator = Creator(
        "creator-unicode",
        name,
        True,
        (PublicAccount("youtube", handle, 15_000),),
    )

    assert public_discovery_rows((creator,), load_optouts(path)) == []


@pytest.mark.parametrize(
    "ignorable",
    [
        "\u034f",
        "\u115f",
        "\u1160",
        "\u17b4",
        "\u180b",
        "\u180f",
        "\u3164",
        "\ufe0f",
        "\uffa0",
        "\U000e0100",
    ],
)
def test_discovery_ignores_unicode_name_formatting(tmp_path, ignorable):
    path = tmp_path / "optout.txt"
    path.write_text("name:José Example\n", encoding="utf-8")
    creator = Creator(
        "creator-unicode",
        f"Jose{ignorable}\u0301 Example",
        True,
        (PublicAccount("youtube", "example", 15_000),),
    )

    assert public_discovery_rows((creator,), load_optouts(path)) == []


@pytest.mark.parametrize("handle", ["\u3164", "@\u3164"])
def test_handle_requires_visible_text_after_normalization(tmp_path, handle):
    path = tmp_path / "optout.txt"
    path.write_text(f"{handle}\n", encoding="utf-8")

    with pytest.raises(PersonaError, match="line 1 must be a handle"):
        load_optouts(path)


def test_name_optouts_keep_hashes_and_handle_comments(tmp_path):
    path = tmp_path / "optout.txt"
    path.write_text(
        "  # comment\n"
        "name:C# Weekly\n"
        "name:#100DaysOfCode Host\n"
        "exclude-all # comment: all platforms\n"
        "youtube:exclude-youtube # comment\n",
        encoding="utf-8",
    )
    creators = tuple(
        Creator(
            f"creator-{index}", name, True, (PublicAccount(platform, handle, 15_000),)
        )
        for index, (name, platform, handle) in enumerate(
            (
                ("C# Weekly", "youtube", "cweekly"),
                ("#100DaysOfCode Host", "youtube", "codehost"),
                ("C", "youtube", "c"),
                ("Excluded Everywhere", "bluesky", "exclude-all"),
                ("Excluded on YouTube", "youtube", "exclude-youtube"),
                ("Kept on Bluesky", "bluesky", "exclude-youtube"),
            )
        )
    )

    assert public_discovery_rows(creators, load_optouts(path)) == [
        {"voice": "C", "followers": 15_000},
        {"voice": "Kept on Bluesky", "followers": 15_000},
    ]


@pytest.mark.parametrize(
    ("name", "marker"),
    [
        ("Jane Doe", " #"),
        ("DJ #1 Fan", " #"),
        ("Jane Doe", " ＃"),
        ("Jane Doe", " ﹟"),
        ("Jane Doe", "\u3164#"),
        ("Jane Doe", " \u200b#"),
    ],
)
def test_name_optouts_match_inline_comment_prefix_and_full_name(
    tmp_path, name, marker
):
    path = tmp_path / "optout.txt"
    full_name = f"{name}{marker} requested removal"
    path.write_text(f"name:{full_name}\n", encoding="utf-8")
    creators = (
        Creator(
            "creator-prefix",
            name,
            True,
            (PublicAccount("youtube", "jane", 15_000),),
        ),
        Creator(
            "creator-full",
            full_name,
            True,
            (PublicAccount("youtube", "jane-full", 15_000),),
        ),
        Creator(
            "creator-other",
            f"{name} Jr.",
            True,
            (PublicAccount("youtube", "jane-jr", 15_000),),
        ),
    )

    assert public_discovery_rows(creators, load_optouts(path)) == [
        {"voice": f"{name} Jr.", "followers": 15_000},
    ]


def test_exact_name_optout_avoids_legacy_prefixes(tmp_path, caplog):
    path = tmp_path / "optout.txt"
    path.write_text("# comment\nname:Example Team #1\n", encoding="utf-8")

    assert load_optouts(path).matches_name("Example Team")
    assert "optout.txt line 2" in caplog.text
    assert "name=" in caplog.text
    assert "Example Team" not in caplog.text
    caplog.clear()

    path.write_text("name=Example Team #1\n", encoding="utf-8")
    policy = load_optouts(path)
    assert policy.matches_name("Example Team #1")
    assert not policy.matches_name("Example Team")
    assert not caplog.records


@pytest.mark.parametrize("handle", ["\u115f", "\u1160", "\u3164", "@\uffa0"])
def test_discovery_refuses_batch_with_filler_only_account_handle(study_files, handle):
    study = load_study_set(study_files)
    creator = Creator(
        "creator-invalid",
        "Example Invalid Voice",
        True,
        (PublicAccount("youtube", handle, 15_000),),
    )

    with pytest.raises(PersonaError, match="^account handle must be a handle"):
        public_discovery_rows((*study.panel, creator), study.optouts)


def test_malformed_discovery_name_is_refused(study_files):
    policy = load_study_set(study_files).optouts
    creator = Creator(
        "creator-invalid",
        None,
        True,
        (PublicAccount("youtube", "example-handle", 15_000),),
    )

    with pytest.raises(PersonaError, match="^creator name must be text$"):
        public_discovery_rows((creator,), policy)


@pytest.mark.parametrize("platform", [None, "   ", "like a platform"])
def test_malformed_platform_is_refused(study_files, platform):
    policy = load_study_set(study_files).optouts
    creator = Creator(
        "creator-invalid",
        "Example Invalid Voice",
        True,
        (PublicAccount(platform, "example-handle", 15_000),),
    )

    with pytest.raises(PersonaError, match="account platform"):
        policy.matches_handle(platform, "example-handle")
    with pytest.raises(PersonaError, match="account platform"):
        public_discovery_rows((creator,), policy)


def test_missing_optout_file_is_refused(study_files):
    study_files.with_name("optout.txt").unlink()
    with pytest.raises(PersonaError, match="cannot read optout.txt"):
        load_study_set(study_files)


def test_persona_round_trip(tmp_path):
    spec = load_persona(
        catalog.module_root() / catalog.SET_DIR / "persona.template.yaml"
    )
    path = tmp_path / "persona.yaml"
    path.write_text(spec.to_yaml())
    assert load_persona(path) == spec
    raw = yaml.safe_load(path.read_text())
    del raw["target_orgs"]
    path.write_text(yaml.safe_dump(raw))
    assert load_persona(path) == spec


def test_fixture_pipeline_removes_optouts_and_anonymizes_discovery(
    study_files, insight_helpers, tmp_path
):
    study = load_study_set(study_files)
    blocked_alias = Creator(
        "creator-alias",
        "Example Alternate Label",
        True,
        (
            PublicAccount("bluesky", "@example-withdrawn-alt.example", 18_000),
            PublicAccount("youtube", "@example-new-alias", 18_000),
        ),
    )
    discovery = (
        Creator(
            "creator-new",
            "Example New Label",
            True,
            (PublicAccount("youtube", "example-new-alias", 12_000),),
        ),
        blocked_alias,
        Creator(
            "creator-name",
            "EXAMPLE WITHDRAWN VOICE",
            True,
            (PublicAccount("youtube", "example-unlisted", 20_000),),
        ),
        Creator(
            "creator-small",
            "Example Small Voice",
            True,
            (PublicAccount("youtube", "example-small", 9_999),),
        ),
        Creator(
            "creator-unverified",
            "Example Unknown Reach",
            True,
            (PublicAccount("youtube", "example-unverified"),),
        ),
    )
    eligible, _ = study.optouts.exclude(discovery)
    assert [creator.id for creator in eligible] == [
        "creator-small",
        "creator-unverified",
    ]

    rows = public_discovery_rows((*discovery, *study.panel), study.optouts)
    assert rows == [
        {"voice": "voice-01", "followers": 9999},
        {"voice": "voice-02", "followers": None},
        {"voice": "Example Voice A", "followers": 10000},
    ]
    # Stand-ins for later consumers use the filtered data. They never make live calls.
    transport = Transport()
    transport.request(
        "POST",
        "https://api.exa.ai/search",
        headers={},
        json_body={"panel": [creator.name for creator in study.panel]},
        timeout_seconds=1,
    )
    model_inputs = []
    model_output = insight_helpers.model(model_inputs)(
        {
            "instructions": EXTRACT,
            "answer": None,
            "sources": [
                {"n": index, "text": row["voice"]} for index, row in enumerate(rows, 1)
            ],
        }
    )
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    (output_dir / "voices.json").write_text(json.dumps(rows))
    with (output_dir / "voices.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["voice", "followers"])
        writer.writeheader()
        writer.writerows(rows)
    output = json.dumps([transport.calls, model_inputs, model_output]) + "\n".join(
        path.read_text() for path in output_dir.iterdir()
    )
    for hidden in (
        "example-withdrawn",
        "example withdrawn voice",
        "example alternate label",
        "example new label",
        "example-new-alias",
        "example small voice",
        "example-small",
        "example unknown reach",
        "example-unverified",
        "creator-small",
        "creator-unverified",
    ):
        assert hidden not in output.casefold()
