"""Keep every paid response: an oversized body goes to a gzip sidecar, never a cut string.

A cell stores its final response inline while it is at most ``RAW_CHARS`` serialized
characters. A larger one is written, uncut, to ``<cell>.response.json.gz`` beside the
cell and the cell keeps a small parseable stub::

    {"_full_response": "<sidecar file name>", "sha256": "<hex>", "chars": <int>}

``load_response`` is the one way to read a cell's response back. Old cells keep loading:
an inline response is returned as it is, and a legacy ``{"_truncated": ...}`` stub is
returned unchanged so callers can disclose it with ``is_truncated_receipt``.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import uuid4

from .catalog import InsightError

FULL_KEY = "_full_response"
SUFFIX = ".response.json.gz"
# Carries the body from ``execute_cell`` to the cell writer. ``save_cell`` removes it.
PENDING_KEY = "_response_body"


class ReceiptError(InsightError):
    """A stored response cannot be recovered, so the cell must not be used as if it could."""


class Cell(dict):
    """A cell read from disk. It remembers its path so its sidecar can be found."""

    source_path: Path | None = None


def read_cell(path: Path) -> Cell:
    cell = Cell(json.loads(Path(path).read_text(encoding="utf-8")))
    cell.source_path = Path(path)
    return cell


def sidecar_name(arm_id: str) -> str:
    return f"{arm_id}{SUFFIX}"


def sidecar_path(cell_path: Path) -> Path:
    return cell_path.with_name(sidecar_name(cell_path.stem))


def is_stub(response: Any) -> bool:
    return (
        isinstance(response, Mapping)
        and isinstance(response.get(FULL_KEY), str)
        and "sha256" in response
        and "chars" in response
    )


def is_truncated_receipt(response: Any) -> bool:
    """True for a legacy cell whose response was cut mid-JSON and cannot be recovered."""
    return isinstance(response, Mapping) and isinstance(response.get("_truncated"), str)


def _text_sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def stub_for(name: str, text: str) -> dict[str, Any]:
    return {
        FULL_KEY: name,
        "sha256": _text_sha(text.encode("utf-8")),
        "chars": len(text),
    }


def _write_atomic(path: Path, data: bytes, *, private: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{uuid4().hex}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600 if private else 0o666)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def save_cell(
    path: Path, record: dict[str, Any], save_json, *, private: bool = False
) -> None:
    """Write a cell, and its response sidecar first when ``execute_cell`` left a body."""
    record = dict(record)
    body = record.pop(PENDING_KEY, None)
    sidecar = sidecar_path(path)
    if body is not None:
        name = sidecar.name
        # The mtime is fixed so the same body always gives the same file.
        _write_atomic(
            sidecar,
            gzip.compress(body.encode("utf-8"), mtime=0),
            private=private,
        )
        if record.get("response") != stub_for(name, body):
            raise ReceiptError(
                f"{path.name}: response stub does not match its sidecar body"
            )
    save_json(path, record)
    if body is None:
        sidecar.unlink(missing_ok=True)  # A rerun replaced an oversized cell.


def load_response(cell: Mapping[str, Any], path: Path | None = None) -> Any:
    """Return the cell's full response: the inline one, or the verified sidecar body."""
    response = cell.get("response")
    if not is_stub(response):
        return response
    base = path or getattr(cell, "source_path", None)
    name = response[FULL_KEY]
    if base is None:
        raise ReceiptError(
            f"cell stores its response in {name!r} but its location is unknown"
        )
    if Path(name).name != name or not name.endswith(SUFFIX):
        raise ReceiptError(f"cell names an unusable response file {name!r}")
    sidecar = Path(base).parent / name
    try:
        data = gzip.decompress(sidecar.read_bytes())
    except FileNotFoundError:
        raise ReceiptError(
            f"response file {name} is missing next to the cell"
        ) from None
    except (OSError, EOFError) as exc:
        raise ReceiptError(f"response file {name} cannot be read: {exc}") from exc
    if _text_sha(data) != response["sha256"]:
        raise ReceiptError(f"response file {name} does not match the cell's sha256")
    try:
        return json.loads(data.decode("utf-8"))
    except ValueError as exc:
        raise ReceiptError(f"response file {name} is not valid JSON: {exc}") from exc
