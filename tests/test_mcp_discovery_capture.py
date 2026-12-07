import asyncio
import os
import runpy
import signal
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "bin/capture-mcp-tool-lists"


@pytest.fixture
def capture():
    return runpy.run_path(str(SCRIPT))["capture"]


def test_capture_reads_paginated_discovery_through_stdout_noise(capture, tmp_path, capsys):
    vendor = tmp_path / "vendor.py"
    vendor.write_text(
        """\
import json
import sys

print("server banner", flush=True)
print("[]", flush=True)
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    if request["method"] == "initialize":
        result = {}
    elif not request["params"]:
        result = {"tools": [{"name": "beta"}], "nextCursor": "next"}
    else:
        assert request["params"] == {"cursor": "next"}
        result = {"tools": [{"name": "alpha"}]}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
""",
        encoding="utf-8",
    )
    arm = {"command": sys.executable, "args": [str(vendor)]}
    assert asyncio.run(capture(arm, "VENDOR_KEY", str(tmp_path))) == {
        **arm, "tools": ["alpha", "beta"],
    }
    captured = capsys.readouterr()
    assert not captured.out
    assert "ignored a non-JSON line on server stdout" in captured.err
    assert "ignored a non-object JSON value on server stdout" in captured.err


def test_capture_cleanup_returns_with_stdout_held_open(capture, tmp_path):
    vendor = tmp_path / "vendor.py"
    vendor.write_text(
        """\
import json
import subprocess
import sys
from pathlib import Path

child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(30)"],
    start_new_session=True,
    stdin=subprocess.DEVNULL,
)
Path("child.pid").write_text(str(child.pid), encoding="utf-8")
for line in sys.stdin:
    request = json.loads(line)
    if "id" in request:
        result = {"tools": [{"name": "alpha"}]} if request["method"] == "tools/list" else {}
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
""",
        encoding="utf-8",
    )
    arm = {"command": sys.executable, "args": [str(vendor)]}
    try:
        result = asyncio.run(
            asyncio.wait_for(capture(arm, "VENDOR_KEY", str(tmp_path)), timeout=5)
        )
        assert result["tools"] == ["alpha"]
    finally:
        pid_path = tmp_path / "child.pid"
        if pid_path.exists():
            try:
                os.kill(int(pid_path.read_text(encoding="utf-8")), signal.SIGKILL)
            except ProcessLookupError:
                pass
