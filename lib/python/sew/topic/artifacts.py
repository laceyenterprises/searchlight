"""Paths and byte digests for local topic artifacts."""

import hashlib
import json
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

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


def artifact_destinations(path, names, *, private, kind="topic"):
    directory = private_path(path) if private else path.expanduser().resolve()
    if directory.exists() and not directory.is_dir():
        raise TopicError(f"{kind} output path must be a directory: {directory}")
    files = [directory / name for name in names]
    for target in files:
        if private:
            private_path(target)
        if target.is_symlink() or target.is_dir():
            raise TopicError(f"{kind} output must be a regular file at {target}")
    return files


def write_artifacts(destinations, contents, *, private):
    """Stage all representations before replacing them in the supplied order."""
    directory = destinations[0].parent
    names = [path.name for path in destinations]
    if private:
        private_path(directory)
    directory.mkdir(mode=0o700 if private else 0o777, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory, prefix=".topic-") as staging:
        staged = [Path(staging) / name for name in names]
        for path, content in zip(staged, contents, strict=True):
            write_artifact(path, content)
        if artifact_destinations(directory, names, private=private) != destinations:
            raise TopicError("topic output directory changed during the write")
        for path, target in zip(staged, destinations, strict=True):
            path.replace(target)
