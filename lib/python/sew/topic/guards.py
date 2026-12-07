"""Path and request checks for private topic data."""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterable, Mapping
from pathlib import Path
from urllib.parse import unquote

from .catalog import TopicError


def private_path(path: str | Path) -> Path:
    """Refuse destinations whose resolved path has a .git entry on an ancestor.

    Git can also use a work tree configured externally, such as a bare
    dotfiles repository with an explicit --work-tree. This check cannot see it.
    """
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


def _fold(text: str, *, format_separator: str = "") -> str:
    visible = "".join(
        format_separator if unicodedata.category(char) == "Cf" else char for char in text
    )
    folded = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", visible).casefold())
    return "".join("-" if unicodedata.category(char) == "Pd" else char for char in folded)


_INTERNAL_SEPARATORS = re.compile(r"(?<=[^\s_-])[\s_-]+(?=[^\s_-])")


def _word_character(char: str) -> bool:
    return char.isalnum() or char == "_" or unicodedata.category(char).startswith("M")


def _contains_word(text: str, term: re.Pattern[str]) -> bool:
    match = term.search(text)
    while match is not None:
        start, end = match.span()
        if (start == 0 or not _word_character(text[start - 1])) and (
            end == len(text) or not _word_character(text[end])
        ):
            return True
        match = term.search(text, start + 1)
    return False


def _body_text(body: object) -> Iterable[str]:
    if isinstance(body, Mapping):
        for key, value in body.items():
            yield from _body_text(key)
            yield from _body_text(value)
    elif isinstance(body, (list, tuple, set, frozenset)):
        for item in body:
            yield from _body_text(item)
    elif isinstance(body, (bytes, bytearray, memoryview)):
        yield from _body_text(bytes(body).decode("utf-8", errors="replace"))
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
    else:
        raise TopicError("cannot inspect request body type")


def _search_text(text: str) -> Iterable[str]:
    text = unicodedata.normalize("NFKC", text)
    # Decode percent escapes in URLs, including URLs inside encoded parameters.
    while True:
        variants = (text, text.replace("+", " ")) if "+" in text else (text,)
        for variant in variants:
            # A marker preserves boundaries at either edge of a match. The
            # pattern can also ignore markers between its literal characters.
            marked = _fold(variant, format_separator="\0")
            yield marked
            if "\0" in marked:
                # Removing marks before normalization can compose a grapheme.
                yield _fold(variant)
        decoded = unquote(text)
        if decoded == text:
            break
        text = decoded


class OutboundGuard:
    """Match whole terms in text, JSON fields and URL-encoded text."""

    def __init__(self, terms: Iterable[str]) -> None:
        folded = tuple(_fold(term) for term in terms)
        if any(not term.strip() for term in folded):
            raise TopicError("never_send terms must be non-empty")
        # Allow separator variants within a phrase. The boundary check still
        # uses the candidate's original underscores to distinguish identifiers.
        self._terms = tuple(
            re.compile(
                r"[\s_\x00-]++".join(
                    r"\x00*".join(map(re.escape, part))
                    for part in _INTERNAL_SEPARATORS.split(term)
                )
            )
            for term in folded
        )

    def match(self, body: object) -> int | None:
        """Return the lowest matching zero-based term index, or None."""
        if not self._terms:
            return None
        first = len(self._terms)
        try:
            for text in _body_text(body):
                for candidate in _search_text(text):
                    for index in range(first):
                        if _contains_word(candidate, self._terms[index]):
                            if index == 0:
                                return index
                            first = index
                            break
        except RecursionError:
            raise TopicError("request body is nested too deeply to inspect") from None
        return first if first < len(self._terms) else None

    def check(self, body: object) -> None:
        index = self.match(body)
        if index is not None:
            raise TopicError(f"request blocked by never_send term at index {index}")
