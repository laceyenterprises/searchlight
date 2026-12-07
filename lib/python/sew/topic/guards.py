"""Path and request checks for private topic data."""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Iterable, Mapping
from pathlib import Path
from urllib.parse import unquote

from .catalog import TopicError


def private_path(path: str | Path) -> Path:
    """Return a resolved destination, or refuse a path in any git work tree."""
    try:
        resolved = Path(path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        raise TopicError(
            "cannot verify that the private topic path is outside git"
        ) from None
    for ancestor in (resolved, *resolved.parents):
        try:
            (ancestor / ".git").lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            raise TopicError(
                "cannot verify that the private topic path is outside git"
            ) from None
        raise TopicError(
            f"private topic path is inside the git work tree at {ancestor}"
        )
    return resolved


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", text).casefold())


def _word_character(char: str) -> bool:
    return char.isalnum() or char == "_" or unicodedata.category(char).startswith("M")


def _contains_word(text: str, term: str) -> bool:
    start = text.find(term)
    while start != -1:
        end = start + len(term)
        if (start == 0 or not _word_character(text[start - 1])) and (
            end == len(text) or not _word_character(text[end])
        ):
            return True
        start = text.find(term, start + 1)
    return False


def _body_text(body: object) -> Iterable[str]:
    if isinstance(body, Mapping):
        for key, value in body.items():
            yield from _body_text(key)
            yield from _body_text(value)
    elif isinstance(body, (list, tuple)):
        for item in body:
            yield from _body_text(item)
    elif isinstance(body, bytes):
        yield from _body_text(body.decode("utf-8", errors="replace"))
    elif isinstance(body, str):
        yield body
        if body.lstrip().startswith(("{", "[", '"')):
            try:
                # Preserve all fields, even if a serialized object repeats a key.
                decoded = json.loads(body, object_pairs_hook=list)
            except json.JSONDecodeError:
                pass
            else:
                yield from _body_text(decoded)
    elif body is None or isinstance(body, (int, float)):
        yield json.dumps(body)


def _search_text(text: str) -> Iterable[str]:
    text = unicodedata.normalize("NFKC", text)
    # Decode percent escapes in URLs, including URLs inside encoded parameters.
    while True:
        yield _fold(text)
        if "+" in text:
            yield _fold(text.replace("+", " "))
        decoded = unquote(text)
        if decoded == text:
            break
        text = decoded
        yield _fold(text)


class OutboundGuard:
    """Match whole terms in text, JSON fields and URL-encoded text."""

    def __init__(self, terms: Iterable[str]) -> None:
        self._terms = tuple(_fold(term) for term in terms)
        if any(not term.strip() for term in self._terms):
            raise TopicError("never_send terms must be non-empty")

    def match(self, body: object) -> int | None:
        """Return the lowest matching zero-based term index, or None."""
        if not self._terms:
            return None
        first = len(self._terms)
        for text in _body_text(body):
            for candidate in _search_text(text):
                for index in range(first):
                    if _contains_word(candidate, self._terms[index]):
                        if index == 0:
                            return index
                        first = index
                        break
        return first if first < len(self._terms) else None

    def check(self, body: object) -> None:
        index = self.match(body)
        if index is not None:
            raise TopicError(f"request blocked by never_send term at index {index}")
