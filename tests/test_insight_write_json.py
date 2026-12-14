import json
import os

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
