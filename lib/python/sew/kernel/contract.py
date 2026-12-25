"""Wire validation and bundle handling for work-unit/v1."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from ..catalog import module_root
from ..insight.run import write_json

CONTRACT = "work-unit/v1"
MATERIALIZATION_FAILED = "Unable to materialize outputs under out_dir."
TERMINAL = frozenset({"succeeded", "failed", "cancelled"})
EXIT_CODES = {"succeeded": 0, "failed": 1, "held": 2, "cancelled": 3}
ERROR_CODES = frozenset(
    {
        "invalid_request",
        "unknown_unit",
        "result_unavailable",
        "at_capacity",
        "internal_error",
    }
)
IDENTITY_KEYS = (
    "allow_model_change",
    "bundle",
    "code_ref",
    "command",
    "job",
    "model",
    "model_change_reason",
    "role",
    "stage",
)
DIGEST = re.compile(r"[0-9a-f]{64}")
MAX_BUNDLE_BYTES = 64 * 1024 * 1024
RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
FORMATS = FormatChecker()


def parse_timestamp(value: str) -> datetime:
    if not RFC3339.fullmatch(value):
        raise ValueError("invalid RFC 3339 timestamp")
    # Python's datetime uses POSIX time, which has no leap-second value.
    if value[17:19] == "60":
        value = value[:17] + "59" + value[19:]
    return datetime.fromisoformat(value.upper())


@FORMATS.checks("date-time", raises=ValueError)
def valid_timestamp(value):
    return not isinstance(value, str) or bool(parse_timestamp(value))


class KernelError(RuntimeError):
    def __init__(
        self, code: str, message: str, *, retry_after_seconds: int | None = None
    ):
        super().__init__(message)
        self.code = code
        self.retry_after_seconds = retry_after_seconds


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON member")
    return result


def _reject_constant(_value):
    raise ValueError("invalid JSON number")


def decode_json(data: bytes) -> Any:
    result = json.loads(
        data.decode("utf-8"), object_pairs_hook=_object, parse_constant=_reject_constant
    )
    # Reject unpaired surrogates and nonfinite values (including exponent overflow).
    json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return result


def read_json(path: Path) -> Any:
    return decode_json(path.read_bytes())


@lru_cache(maxsize=None)
def validator(name: str) -> Draft202012Validator:
    schema = module_root() / "schemas" / "work-unit" / "v1" / f"{name}.schema.json"
    return Draft202012Validator(read_json(schema), format_checker=FORMATS)


def validate(name: str, value: Any) -> None:
    if not validator(name).is_valid(value):
        raise ValueError(f"invalid {name} document")
    if name in {"runner-result", "result"}:
        for path in value["outputs"]:
            relative_parts(path)
        validate_checkpoint(value["checkpoint"], value["usage"])


def validate_checkpoint(checkpoint: Any, usage: Any) -> None:
    if not validator("runner-result").is_valid(
        {
            "status": "succeeded",
            "attempt": 1,
            "outputs": [],
            "checkpoint": checkpoint,
            "usage": usage,
        }
    ):
        raise ValueError("invalid checkpoint or usage")
    if (
        len(usage) != len(checkpoint)
        or {row["call_digest"] for row in usage} != checkpoint.keys()
    ):
        raise ValueError("checkpoint and usage must match by call digest")
    if any(
        row["tokens_cached"] + (row["tokens_cache_write"] or 0) > row["tokens_in"]
        for row in usage
    ):
        raise ValueError("cache tokens exceed input tokens")


def unit_id(unit: dict) -> str:
    """RFC 8785 on the identity's fixed ASCII keys and string/bool/null values."""
    identity = {key: unit[key] for key in IDENTITY_KEYS}
    files = sorted(unit["bundle"]["files"], key=lambda row: row["path"].encode("utf-8"))
    identity["bundle"] = {"files": files}
    encoded = json.dumps(
        identity, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def relative_parts(name: str) -> list[str]:
    parts = name.split("/")
    if (
        re.match(r"[A-Za-z]:", name)
        or "\\" in name
        or "\0" in name
        or "\r" in name
        or "\n" in name
        or any(part in {"", ".", ".."} for part in parts)
    ):
        raise ValueError("unsafe file path")
    return parts


def directory(path: Path) -> None:
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise ValueError("expected a real directory")


def regular_file(root: Path, name: str) -> Path:
    directory(root)
    *parents, filename = relative_parts(name)
    for part in parents:
        root = root / part
        directory(root)
    path = root / filename
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("expected a regular file")
    return path


def read_file(root: Path, name: str, cap: int = MAX_BUNDLE_BYTES) -> bytes:
    path = regular_file(root, name)
    # Resolve each component relative to an open directory. Renaming a checked
    # directory or swapping a file with a symlink cannot redirect the read.
    parts = relative_parts(name)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
            )
            os.close(fd)
            fd = child
        with os.fdopen(
            os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd),
            "rb",
        ) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("expected a regular file")
            if info.st_size > cap:
                raise ValueError("file size cap exceeded")
            data = stream.read(info.st_size + 1)
            if len(data) > cap:
                raise ValueError("file size cap exceeded")
            return data
    finally:
        os.close(fd)


def bundle_snapshot(
    unit: dict, root: Path, cap: int = MAX_BUNDLE_BYTES
) -> tuple[dict, list, dict[str, bytes]]:
    validate("unit", unit)
    if unit["unit_id"] != unit_id(unit):
        raise ValueError("unit ID does not match identity")
    if not root.is_absolute():
        raise ValueError("bundle_dir must be absolute")
    raw = read_file(root, "unit.json")
    if decode_json(raw) != unit:
        raise ValueError("unit.json does not match the request")
    checkpoint, usage = {}, []
    if any(os.path.lexists(root / name) for name in ("checkpoint.json", "usage.json")):
        raw = read_file(root, "checkpoint.json")
        checkpoint = decode_json(raw)
        raw = read_file(root, "usage.json")
        usage = decode_json(raw)
        validate_checkpoint(checkpoint, usage)
    source = root / "files"
    directory(source)
    files = {}
    for row in unit["bundle"]["files"]:
        name = row["path"]
        if name in files:
            raise ValueError("duplicate bundle path")
        data = read_file(source, name, cap)
        cap -= len(data)
        if hashlib.sha256(data).hexdigest() != row["sha256"]:
            raise ValueError("bundle file digest mismatch")
        files[name] = data
    actual = {
        path.relative_to(source).as_posix()
        for path in source.rglob("*")
        if not stat.S_ISDIR(path.lstat().st_mode)
    }
    if actual != files.keys():
        raise ValueError("files/ must match the bundle manifest")
    return checkpoint, usage, files


def output_path(root: Path, name: str) -> Path:
    *parents, filename = relative_parts(name)
    root.mkdir(parents=True, exist_ok=True)
    directory(root)
    for part in parents:
        root = root / part
        root.mkdir(exist_ok=True)
        directory(root)
    path = root / filename
    if os.path.lexists(path):
        regular_file(root, filename)
    return path


def write_bundle(
    root: Path, unit: dict, files: dict[str, bytes], checkpoint=None, usage=None
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "files").mkdir(exist_ok=True)
    for name, data in files.items():
        output_path(root / "files", name).write_bytes(data)
    write_json(root / "unit.json", unit, private=True)
    if checkpoint is not None:
        write_json(root / "checkpoint.json", checkpoint, private=True)
        write_json(root / "usage.json", usage, private=True)
