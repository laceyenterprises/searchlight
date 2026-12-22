#!/usr/bin/env python3
"""Offline command-kernel fixture sharing state across CLI invocations."""

import json
import sys
import time
from pathlib import Path
from uuid import uuid4

if __name__ == "__main__":
    mailbox, operation = sys.argv[1:]
    request = Path(mailbox) / uuid4().hex
    staged = request.with_suffix(".tmp")
    staged.write_text(json.dumps([operation, json.load(sys.stdin)]), encoding="utf-8")
    staged.replace(request.with_suffix(".request"))
    response = request.with_suffix(".response")
    deadline = time.monotonic() + 5
    while not response.exists():
        if time.monotonic() >= deadline:
            raise SystemExit("fake kernel timed out")
        time.sleep(0.005)
    code, value = json.loads(response.read_text(encoding="utf-8"))
    response.unlink()
    json.dump(value, sys.stdout)
    raise SystemExit(code)
