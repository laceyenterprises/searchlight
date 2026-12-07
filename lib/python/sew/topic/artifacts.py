"""Paths and byte digests for local topic artifacts."""

import hashlib
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from .catalog import Topic, TopicError, parse_topic
from .guards import private_path


def sibling(path: Path, suffix: str) -> Path:
    return path.with_name(f"{path.stem}.{suffix}")


def sha256(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def topic_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        raise TopicError("cannot read topic file") from None


def decode_topic(data: bytes) -> Topic:
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        raise TopicError("cannot read topic file as UTF-8") from None
    return parse_topic(text)


def read_topic(path: Path) -> tuple[Topic, str]:
    data = topic_bytes(path)
    return decode_topic(data), sha256(data)


def checked_path(path: Path, topic: Topic) -> Path:
    return private_path(path) if topic.visibility == "private" else path.resolve()


def json_bytes(document: dict) -> bytes:
    return (json.dumps(document, indent=2, ensure_ascii=True) + "\n").encode("utf-8")


def write_artifact(path: Path, data: bytes) -> None:
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(data)
        temporary.replace(path)
    except OSError:
        raise TopicError(f"cannot write topic artifact at {path}") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
