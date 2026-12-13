"""Keep every paid response: an oversized body goes to a gzip sidecar, never a cut string.

A cell stores its final response inline while it is at most ``RAW_CHARS`` serialized
characters. A larger one is written, uncut, to ``<cell>.response.json.gz`` beside the
cell and the cell keeps a small parseable stub::

    {"_full_response": "<sidecar file name>", "sha256": "<hex>", "chars": <int>}

``load_response`` is the one way to read a cell's response back. Old cells keep loading:
an inline response is returned as it is, and a legacy ``{"_truncated": ...}`` stub is
returned unchanged so callers can disclose it with ``is_truncated_receipt``.

An oversized cell is written in two steps so that no stop can lose the body. The body and
the whole receipt are first staged beside the cell under the reservation ID; the sidecar
is then published and the cell committed. A run that stops in between is finished by
``finalize_staged`` when it resumes the same reservation, and a sidecar is deleted only
after a committed small cell has replaced the oversized one.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import tempfile
import zlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import uuid4

from .catalog import InsightError

FULL_KEY = "_full_response"
SUFFIX = ".response.json.gz"
# Carries the body from ``execute_cell`` to the cell writer. ``save_cell`` removes it.
PENDING_KEY = "_response_body"
# A cell without a reservation (a topic cell) stages under one fixed name per cell, so a
# resume can find what a stopped run left. Insight cells stage under their reservation ID.
UNRESERVED = "unreserved"
# The error class of a cell rebuilt around a staged body that had lost its receipt.
RECOVERED_BODY_ERROR = "recovered_staged_response"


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


def full_response(record: Mapping[str, Any]) -> Any:
    """The whole response of a record ``execute_cell`` just returned, before it is saved."""
    body = record.get(PENDING_KEY)
    return json.loads(body) if body is not None else record.get("response")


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


def _staged(path: Path, reservation_id: str) -> tuple[Path, Path]:
    """The receipt and body paths used by the previous staging format."""
    stem = f"{path.stem}.{reservation_id}"
    return path.with_name(f"{stem}.cell.staged"), path.with_name(f"{stem}.body.staged")


def _stage_dir(path: Path, reservation_id: str) -> Path:
    return path.with_name(f".{path.stem}.{reservation_id}.staged")


def _publish(
    path: Path, record: dict[str, Any], staged: tuple[Path, Path], save_json
) -> None:
    receipt, body = staged
    sidecar = sidecar_path(path)
    if body.is_file():
        body.replace(sidecar)
    elif not sidecar.is_file():
        raise ReceiptError(f"{path.name}: staged response body is missing")
    save_json(path, record)
    receipt.unlink(missing_ok=True)


def save_cell(
    path: Path, record: dict[str, Any], save_json, *, private: bool = False
) -> None:
    """Write a cell; stage and then publish its response sidecar when it has a body."""
    record = dict(record)
    body = record.pop(PENDING_KEY, None)
    sidecar = sidecar_path(path)
    if body is not None:
        if record.get("response") != stub_for(sidecar.name, body):
            raise ReceiptError(
                f"{path.name}: response stub does not match its sidecar body"
            )
        reservation_id = str(record.get("reservation_id") or UNRESERVED)
        stage = _stage_dir(path, reservation_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent, prefix=".cell-") as tmp:
            staging = Path(tmp)
            _write_atomic(
                staging / "receipt", json.dumps(record, default=str).encode("utf-8"),
                private=private,
            )
            _write_atomic(
                staging / "body", gzip.compress(body.encode("utf-8"), mtime=0),
                private=private,
            )
            # The first visible stage contains both files.
            staging.replace(stage)
        finalize_staged(path, reservation_id, save_json, private=private)
        return
    save_json(path, record)
    response = record.get("response")
    if not (is_stub(response) and response[FULL_KEY] == sidecar.name):
        sidecar.unlink(missing_ok=True)  # A rerun replaced an oversized cell.


def _recovered_from_body(
    path: Path, staged: tuple[Path, Path], fallback: Mapping[str, Any], *, private: bool
) -> dict[str, Any]:
    """Stage a receipt for a body that reached disk without one.

    Only the response survived, so the recovered cell keeps what the reservation knew
    (its identity and estimated cost), marks the submission uncertain so spend is
    reconciled, and points at the body. The receipt is staged before anything is
    published, so a stop during recovery is itself recoverable.
    """
    receipt, body = staged
    try:
        text = gzip.decompress(body.read_bytes()).decode("utf-8")
    except (OSError, EOFError, zlib.error, ValueError) as exc:
        raise ReceiptError(
            f"{path.name}: staged response body {body.name} cannot be read: {exc}"
        ) from exc
    record = {key: value for key, value in fallback.items() if key not in {"submitted"}}
    record.update(
        status="error",
        error_class=RECOVERED_BODY_ERROR,
        uncertain_submission=True,
        response=stub_for(sidecar_name(path.stem), text),
    )
    _write_atomic(
        receipt,
        json.dumps(record, default=str, sort_keys=True).encode("utf-8"),
        private=private,
    )
    return record


def finalize_staged(
    path: Path,
    reservation_id: str,
    save_json,
    *,
    fallback: Mapping[str, Any] | None = None,
    private: bool = False,
) -> dict[str, Any] | None:
    """Finish a write that stopped after staging began; None if nothing was staged.

    A staged body without its receipt is never dropped: it is published beside a cell
    built from ``fallback``. Without a fallback the body cannot be attached, so the
    stop is reported rather than hidden.
    """
    stage = _stage_dir(path, reservation_id)
    staged = (
        (stage / "receipt", stage / "body") if stage.is_dir()
        else _staged(path, reservation_id)
    )
    if staged[0].is_file():
        record = json.loads(staged[0].read_text(encoding="utf-8"))
    elif staged[1].is_file():
        if fallback is None:
            raise ReceiptError(
                f"{path.name}: staged response body {staged[1].name} has no receipt"
            )
        record = _recovered_from_body(path, staged, fallback, private=private)
    else:
        return None
    _publish(path, record, staged, save_json)
    if stage.is_dir():
        stage.rmdir()
    return record


def discard_staged(path: Path, reservation_id: str) -> None:
    """Drop what a committed cell left behind for its reservation."""
    stage = _stage_dir(path, reservation_id)
    if stage.is_dir():
        shutil.rmtree(stage)
    for leftover in _staged(path, reservation_id):
        leftover.unlink(missing_ok=True)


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
    except (OSError, EOFError, zlib.error) as exc:  # Damage can sit past the header.
        raise ReceiptError(f"response file {name} cannot be read: {exc}") from exc
    if _text_sha(data) != response["sha256"]:
        raise ReceiptError(f"response file {name} does not match the cell's sha256")
    try:
        return json.loads(data.decode("utf-8"))
    except ValueError as exc:
        raise ReceiptError(f"response file {name} is not valid JSON: {exc}") from exc
