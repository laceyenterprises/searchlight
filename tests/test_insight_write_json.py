import json
import os
from pathlib import Path

import pytest

from sew.insight.run import read_json, write_json


def test_write_json_replaces_unpaired_surrogates_in_values_and_keys(tmp_path):
    path = tmp_path / "page.json"
    data = json.loads(
        r'{"nested": [{"high": "a\ud83db", "low": "\udfff", "key\ud800": 1}]}'
    )

    write_json(path, data)

    assert read_json(path) == {
        "nested": [{"high": "a\ufffdb", "low": "\ufffd", "key\ufffd": 1}]
    }


def test_write_json_preserves_values_and_key_order_after_replacement(tmp_path):
    path = tmp_path / "page.json"
    data = {
        "k\ud800": "first surrogate key",
        "k\ud801": "second surrogate key",
        "k\ufe00": "sorts before replacement character",
        "k\ufffd": "existing replacement character",
        "k\ufffd (2)": "existing suffix",
        "other\ud800": 1,
        "other\ud801": 2,
    }

    write_json(path, {"nested": [data]})

    expected_pairs = [
        ("k\ufe00", "sorts before replacement character"),
        ("k\ufffd", "existing replacement character"),
        ("k\ufffd (2)", "existing suffix"),
        ("k\ufffd (3)", "first surrogate key"),
        ("k\ufffd (4)", "second surrogate key"),
        ("other\ufffd", 1),
        ("other\ufffd (2)", 2),
    ]
    assert json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=list) == [
        ("nested", [expected_pairs]),
    ]


def test_write_json_replaces_surrogates_in_default_str_output(tmp_path):
    path = tmp_path / "page.json"
    write_json(path, {"path": Path("page\udcff")})
    assert read_json(path) == {"path": "page\ufffd"}


def test_write_json_preserves_valid_unicode_bytes(tmp_path):
    path = tmp_path / "page.json"
    data = {"中文": ["café", "😃", "漢字", r"\ud800"], "a": True}

    write_json(path, data)

    assert read_json(path) == data
    assert path.read_bytes() == json.dumps(
        data, indent=1, sort_keys=True, ensure_ascii=False
    ).encode("utf-8")


def test_write_json_removes_temp_file_when_sync_fails(tmp_path, monkeypatch):
    path = tmp_path / "page.json"
    write_json(path, {"text": "original"})

    def fail_sync(_fd):
        raise OSError("forced write failure")

    monkeypatch.setattr(os, "fsync", fail_sync)

    with pytest.raises(OSError, match="forced write failure"):
        write_json(path, {"text": "replacement"}, durable=True)

    assert list(tmp_path.iterdir()) == [path]
    assert read_json(path) == {"text": "original"}
