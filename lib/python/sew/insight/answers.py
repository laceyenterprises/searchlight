"""Render the final answer and its citations from a stored insight cell."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urlsplit

from . import structured
from .receipts import is_truncated_receipt, load_response
from .run import _skip

VERSION = "render-v7"
ANSWER_CHARS = 60_000
TRUNCATED_RECEIPT_ANSWER = "answer unavailable: receipt truncated"
_LEGACY_CHARS = 40_000

_URL = re.compile(r"https?://[^\s\"'<>\]\)}]+")
_LINK = re.compile(r"\[([^\[\]\n]+)\]\((https?://[^\s<>]+?)\)")
_NUMBERED = re.compile(r"(?<!\[)\[(?:web:)?([0-9]{1,10})\](?!\()")
_SOURCE_HEADING = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]*)?(?:\*\*|__)?(?:sources|references)[ \t]*:?[ \t]*(?:\*\*|__)?[ \t]*:?[ \t]*\r?$",
    re.I | re.M,
)
_SOURCE_ENTRY = re.compile(
    r"^[ \t]*(?:[-*+][ \t]+)?\[([0-9]{1,10})\]:?[ \t]*"
    r"(?:\[[^\[\]\n]*\]\((?P<link>https?://[^\s<>)]+)\)|<?(?P<plain>https?://[^\s<>]+))",
    re.M,
)
_ASSET = re.compile(
    r"\.(?:ico|svg|png|jpe?g|webp|gif|avif)$|"
    r"^(?:favicons?|apple-touch-icon|logos?|tracking[-_]?pixels?|pixels?|beacon)$",
    re.I,
)
_TRACE = re.compile(r"<(queries|analyzing|thinking|progress)>.*?</\1>", re.S)
_BRAVE_TRACE = re.compile(r"<(blindspots|usage|entities)>.*?</\1>", re.S)
_BRAVE_ANSWER = re.compile(r"<answer>(.*?)</answer>", re.S)
_BRAVE_CITATION = re.compile(r"<citation>(.*?)</citation>", re.S)
_PARALLEL_MARKER = re.compile(r"\[([^\[\]\n]+)\[([0-9]{1,10})\]\](?:[ \t]*\[[0-9]+\])?")
_XAI_MARKER = re.compile(
    r"\[\[[0-9]+\]\]\((https?://[^\s<>]+?)\)|\[([0-9]{1,10})\](?!\()"
)
_ROW_SOURCE = re.compile(
    r"(?:url|source(?:_url|Url)?|evidence(?:_url|Url)|additional_source|citation(?:_\d+)?|\w+_citation)\Z"
)
_ROW_PROSE = ("statement", "claim", "finding", "text", "answer")
_SOURCE_ENGINES = (
    "bing.com",
    "search.brave.com",
    "duckduckgo.com",
    "search.yahoo.com",
    "search.aol.com",
)


@dataclass(frozen=True)
class RenderedAnswer:
    answer_text: str
    sources: list[dict[str, str]]
    render: dict[str, Any]


def _object(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _objects(value: Any) -> Iterable[Mapping[str, Any]]:
    return (item for item in _list(value) if isinstance(item, Mapping))


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _index(value: Any) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}", value):
        return int(value)
    return None


def _source_url(value: Any, domains: Iterable[str]) -> str | None:
    url = _text(value).strip()
    if not url or re.search(r"[\s{}]", url):
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return None
    if (
        parts.scheme not in {"http", "https"}
        or not host
        or _ASSET.search(parts.path.rstrip("/").rsplit("/", 1)[-1])
    ):
        return None
    is_google = re.fullmatch(
        r"(?:www\.)?google\.(?:com|[a-z]{2}|co\.[a-z]{2}|com\.[a-z]{2})", host
    )
    if (is_google or _skip(url, _SOURCE_ENGINES)) and (
        parts.path.rstrip("/") in {"/search", "/images", "/html", "/lite"}
        or (not parts.path.rstrip("/") and re.search(r"(?:^|&)q=", parts.query))
    ):
        return None
    return None if _skip(url, domains) else url


class _Citations:
    """Assign stable source numbers and count citation markers separately."""

    def __init__(self, domains: Iterable[str]):
        self.domains = domains
        self.sources: list[dict[str, str]] = []
        self.by_url: dict[str, int] = {}
        self.mapped = 0
        self.unmapped = 0
        # Set once a renderer maps markers through the report's own source list.
        self.from_list: int | None = None

    def add(self, source: Any) -> int | None:
        if isinstance(source, str):
            source = {"url": source}
        source = _object(source)
        url = _source_url(source.get("url") or source.get("uri"), self.domains)
        if url is None:
            return None
        title = _text(source.get("title"))
        published = next(
            (
                _text(source[key])
                for key in (
                    "published",
                    "date",
                    "published_date",
                    "published_at",
                    "publishedDate",
                )
                if _text(source.get(key))
            ),
            "",
        )
        number = self.by_url.get(url)
        if number is None:
            number = self.by_url[url] = len(self.sources) + 1
            self.sources.append({"url": url, "title": title})
        entry = self.sources[number - 1]
        if title and not entry["title"]:
            entry["title"] = title
        if published:
            entry.setdefault("published", published)
        return number

    def marker(self, number: int | None) -> str:
        if number is None:
            self.unmapped += 1
            return ""
        self.mapped += 1
        return f"[{number}]"

    def suffix(self, numbers: Iterable[int | None]) -> str:
        markers = (self.marker(number) for number in numbers)
        return "".join(f" {marker}" for marker in dict.fromkeys(markers) if marker)


def _numbered(
    text: str, numbers: Mapping[int, int | None], citations: _Citations
) -> str:
    return _NUMBERED.sub(
        lambda match: citations.marker(numbers.get(int(match[1]))), text
    )


def _sequence(items: Any, citations: _Citations) -> dict[int, int | None]:
    return {i: citations.add(item) for i, item in enumerate(_list(items), 1)}


def _links(
    text: str, citations: _Citations, *, add: bool = False, used: set[int] | None = None
) -> str:
    def replace(match: re.Match[str]) -> str:
        number = (
            citations.add({"url": match[2], "title": match[1]})
            if add
            else citations.by_url.get(match[2])
        )
        if number is None and not add:
            return match[0]
        if number is not None and used is not None:
            used.add(number)
        if match[1].isdecimal():
            return citations.marker(number)
        return match[1] + citations.suffix([number])

    return _LINK.sub(replace, text)


def _structured(value: Any, citations: _Citations, prose: Callable[[str], str]) -> str:
    """Format vendor-supplied rows and their explicit source fields as text."""
    if isinstance(value, list):
        return "\n".join(
            " ".join(_structured(row, citations, prose).splitlines())
            if isinstance(row, Mapping)
            else _structured(row, citations, prose)
            for row in value
        )
    if not isinstance(value, Mapping):
        return (
            prose(value)
            if isinstance(value, str)
            else (json.dumps(value) if value is not None else "")
        )

    sources = {}
    for key, item in value.items():
        if _ROW_SOURCE.fullmatch(key) and (
            _text(item).startswith(("https://", "http://")) or _object(item).get("url")
        ):
            source = (
                _object(item)
                if isinstance(item, Mapping)
                else {
                    "url": item,
                    "title": value.get("source_title", value.get("title")),
                    "published": value.get(
                        "published", value.get("published_date", value.get("date"))
                    ),
                }
            )
            sources[key] = citations.add(source)
    main = next((key for key in _ROW_PROSE if key in value), None)
    if not sources and main is None:
        fields = []
        for key, item in value.items():
            separator = "\n" if isinstance(item, list) else " "
            fields.append(f"{key}:{separator}{_structured(item, citations, prose)}")
        return "\n\n".join(fields)

    whole_row = [
        n
        for key, n in sources.items()
        if not key.endswith("_citation") or key.removesuffix("_citation") not in value
    ]
    parts = []
    for key in ([main] if main else []) + [
        k for k in value if k != main and k not in sources and k != "source_title"
    ]:
        text = " ".join(_structured(value[key], citations, prose).splitlines())
        local = [sources[f"{key}_citation"]] if f"{key}_citation" in sources else []
        text += citations.suffix(local + (whole_row if key == main else []))
        parts.append(text if key == main else f"{key}: {text}")
    return " · ".join(parts) + (citations.suffix(whole_row) if main is None else "")


def _chat_text(response: Any) -> str | None:
    """Read a chat-completions body or reassemble content split across SSE frames."""
    if not isinstance(response, str):
        chunks = [
            _object(choice.get("message"))
            for choice in _objects(_object(response).get("choices"))
        ]
    else:
        chunks = []
        for line in response.splitlines():
            if not line.startswith("data:"):
                continue
            chunk = _json_object(line[5:])
            for choice in _objects(chunk.get("choices")):
                chunks.append(_object(choice.get("delta") or choice.get("message")))
    return "".join(_text(chunk.get("content")) for chunk in chunks) if chunks else None


def _json_object(text: str) -> Mapping[str, Any]:
    try:
        return _object(json.loads(text))
    except ValueError:
        return {}


def _final_brave(response: Any, citations: _Citations) -> str | None:
    text = _chat_text(response)
    if text is None:
        text = (
            response if isinstance(response, str) else _object(response).get("answer")
        )
    if not isinstance(text, str):
        return None
    text = _BRAVE_TRACE.sub("", _TRACE.sub("", text))

    def replace(match: re.Match[str]) -> str:
        return citations.marker(citations.add(_json_object(match[1])))

    if not (answers := list(_BRAVE_ANSWER.finditer(text))):
        return _BRAVE_CITATION.sub(replace, text)

    bodies = []
    for match in answers:
        value = _json_object(match[1]).get("answer")
        bodies.append(
            _BRAVE_CITATION.sub(replace, value if isinstance(value, str) else match[1])
        )
    answer = "\n\n".join(bodies)
    markers = defaultdict(list)
    for match in _BRAVE_CITATION.finditer(_BRAVE_ANSWER.sub("", text)):
        citation = _json_object(match[1])
        end = _end_offset(
            answer,
            citation.get("start_index", 0),
            citation.get("end_index"),
            byte_offsets=False,
        )
        number = citations.add(citation)
        if marker := citations.marker(number if end is not None else None):
            markers[end].append(marker)
    return _insert(answer, markers)


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _source_list(text: str) -> dict[int, str]:
    """Read the numbered list a research report ends with, keyed by its numbers.

    The inline ``[n]`` markers refer to this list, whose order can differ from
    the response's ``sources`` array.
    """
    found: dict[int, str] = {}
    for heading in _SOURCE_HEADING.finditer(text):
        entries: dict[int, str] = {}
        for line in text[heading.end() :].lstrip("\n").splitlines():
            if not line.strip():
                continue
            match = _SOURCE_ENTRY.match(line)
            if match is None:
                break
            url = match["link"] or match["plain"].rstrip(".,;")
            entries.setdefault(int(match[1]), url)
        if entries:
            found = entries
    return found


def _tavily(response: Mapping[str, Any], citations: _Citations) -> str | None:
    content = response.get("content")
    if not isinstance(content, (str, list, Mapping)):
        return None
    numbers = _sequence(response.get("sources"), citations)
    listed: dict[int, int | None] = {}
    for text in _strings(content):
        for number, url in _source_list(text).items():
            if number not in listed:
                listed[number] = citations.add(url)
    numbers = {**numbers, **listed}  # The report's list wins where both name a number.
    if listed:
        citations.from_list = 0

    def numbered(text: str) -> str:
        def replace(match: re.Match[str]) -> str:
            number = int(match[1])
            line_start = text.rfind("\n", 0, match.start()) + 1
            entry = _SOURCE_ENTRY.match(text, line_start)
            if (
                listed.get(number) is not None
                and not (entry and entry.start(1) == match.start(1))
            ):
                citations.from_list += 1
            return citations.marker(numbers.get(number))

        return _NUMBERED.sub(replace, text)

    return _structured(
        content,
        citations,
        lambda text: _links(numbered(text), citations, add=True),
    )


def _perplexity(response: Mapping[str, Any], citations: _Citations) -> str | None:
    output = response.get("output")
    if not isinstance(output, list):
        return None
    numbers = {}
    search_lists = [
        item.get("results")
        for item in _objects(output)
        if item.get("type") == "search_results"
    ]
    direct = response.get("search_results")
    if isinstance(direct, list):
        search_lists.append(direct)
    for items in search_lists:
        for result in _objects(items):
            if (source_id := _index(result.get("id"))) is not None:
                number = citations.add(result)
                if source_id not in numbers or numbers[source_id] is None:
                    numbers[source_id] = number
    if not numbers:
        declared = _list(response.get("citations"))
        if declared:
            numbers = _sequence(declared, citations)
        else:
            nonempty = [items for items in search_lists if items]
            if len(nonempty) == 1:
                numbers = _sequence(nonempty[0], citations)
    blocks = _response_blocks(response, last_message=True)
    return "\n\n".join(
        _links(_numbered(block["text"], numbers, citations), citations, add=True)
        for block in blocks
    )


def _exa(response: Mapping[str, Any], citations: _Citations) -> str | None:
    output = response.get("output", response.get("answer"))
    data = _object(output)
    if data:
        output = data.get("structured")
        if output is None:
            output = data.get("text", data.get("answer"))
    if not isinstance(output, (str, Mapping, list)):
        return None
    declared = data.get("citations", response.get("citations"))
    if not isinstance(declared, list):
        declared = [
            source
            for item in _objects(data.get("grounding"))
            for source in _list(item.get("citations"))
        ]
    numbers = _sequence(declared, citations)
    return _structured(
        output,
        citations,
        lambda text: _links(_numbered(text, numbers, citations), citations, add=True),
    )


def _firecrawl(response: Mapping[str, Any], citations: _Citations) -> str | None:
    content = response.get("data", response.get("output"))
    if not isinstance(content, (str, list, Mapping)):
        return None
    numbers = _sequence(response.get("sources"), citations)
    return _structured(
        content,
        citations,
        lambda text: _links(_numbered(text, numbers, citations), citations, add=True),
    )


def _parallel_task(response: Mapping[str, Any], citations: _Citations) -> str | None:
    output = _object(response.get("output"))
    content = output.get("content")
    if not isinstance(content, (str, Mapping, list)):
        return None
    # Older content-only envelopes lack the Task output type and citation basis.
    if "type" not in output and "basis" not in output:
        return None
    fields = defaultdict(list)
    for basis in _objects(output.get("basis")):
        field = _text(basis.get("field")) or "output"
        for item in _objects(basis.get("citations")):
            excerpt = next(
                (part for part in _list(item.get("excerpts")) if _text(part).strip()),
                "",
            )
            fields[field].append((citations.add(item), excerpt))

    def format_field(value: Any, field: str, excerpts: bool) -> str:
        used = set()

        def field_marker(match: re.Match[str]) -> str:
            values = fields.get(match[1], [])
            index = int(match[2])
            number = values[index][0] if index < len(values) else None
            used.add(number)
            return citations.marker(number)

        if isinstance(value, Mapping):
            sections = []
            for name, child in value.items():
                child_field = name if field == "output" else f"{field}.{name}"
                sections.append(f"{name}: {format_field(child, child_field, excerpts)}")
            text = "\n\n".join(sections)
        elif isinstance(value, list):
            text = "\n".join(
                format_field(child, f"{field}.{i}", excerpts)
                for i, child in enumerate(value)
            )
        else:
            text = (
                _links(
                    _PARALLEL_MARKER.sub(field_marker, value), citations, add=True, used=used
                )
                if isinstance(value, str)
                else json.dumps(value)
            )
        basis = fields.get(field, [])
        text += citations.suffix(number for number, _ in basis if number not in used)
        if excerpts:
            for number, excerpt in basis:
                if number is not None and excerpt:
                    quote = " ".join(excerpt.split())
                    if len(quote) > 300:
                        quote = quote[:300].rsplit(" ", 1)[0] + "…"
                    text += f"\nEvidence [{number}]: {quote}"
        return text

    # Excerpts provide context for the citation, with the report taking priority at the budget.
    text = format_field(content, "output", excerpts=True)
    if len(text) > ANSWER_CHARS:
        citations.mapped = citations.unmapped = 0
        text = format_field(content, "output", excerpts=False)
    return text


def _response_blocks(
    response: Mapping[str, Any], *, last_message: bool = False
) -> list[Mapping[str, Any]]:
    messages = [
        item
        for item in _objects(response.get("output"))
        if item.get("type") == "message"
        and item.get("role", "assistant") == "assistant"
    ]
    if last_message:
        messages = messages[-1:]
    blocks = [
        block
        for message in messages
        for block in _objects(message.get("content"))
        if block.get("type") == "output_text" and isinstance(block.get("text"), str)
    ]
    if not blocks and isinstance(response.get("output_text"), str):
        return [
            {
                "text": response["output_text"],
                "annotations": response.get("annotations"),
            }
        ]
    return blocks


def _end_offset(text: str, start: Any, end: Any, *, byte_offsets: bool) -> int | None:
    start, end = _index(start), _index(end)
    if start is None or end is None or not 0 <= start <= end:
        return None
    if not byte_offsets:
        return end if end <= len(text) else None
    encoded = text.encode("utf-8")
    if end > len(encoded):
        return None
    try:
        # Both offsets must be on character boundaries.
        encoded[start:end].decode("utf-8")
        return len(encoded[:end].decode("utf-8"))
    except UnicodeDecodeError:
        return None


def _insert(text: str, markers: Mapping[int, list[str]]) -> str:
    chunks, start = [], 0
    for end in sorted(markers):
        chunks.extend((text[start:end], " " + " ".join(dict.fromkeys(markers[end]))))
        start = end
    chunks.append(text[start:])
    return "".join(chunks)


def _url_annotations(block: Mapping[str, Any]) -> Iterable[Mapping[str, Any]]:
    for annotation in _objects(block.get("annotations")):
        if annotation.get("type") == "url_citation":
            yield _object(annotation.get("url_citation")) or annotation


def _annotated(
    block: Mapping[str, Any],
    citations: _Citations,
    *,
    byte_offsets: bool = False,
    links: bool = True,
) -> str:
    """Insert annotation markers; map inline links when the block has no annotations."""
    text = _text(block.get("text"))
    markers = defaultdict(list)
    annotations = list(_url_annotations(block))
    for annotation in annotations:
        end = _end_offset(
            text,
            annotation.get("start_index", 0),
            annotation.get("end_index"),
            byte_offsets=byte_offsets,
        )
        number = citations.add(annotation)
        marker = citations.marker(number if end is not None else None)
        if marker:
            markers[end].append(marker)
    text = _insert(text, markers)
    return text if annotations or not links else _links(text, citations, add=True)


def _responses(response: Mapping[str, Any], citations: _Citations) -> str | None:
    if not isinstance(response.get("output"), list) and not isinstance(
        response.get("output_text"), str
    ):
        return None
    return "\n\n".join(
        _annotated(block, citations) for block in _response_blocks(response)
    )


def _xai(response: Mapping[str, Any], citations: _Citations) -> str | None:
    if not isinstance(response.get("output"), list) and not isinstance(
        response.get("output_text"), str
    ):
        return None
    blocks = _response_blocks(response)
    declared = _list(response.get("citations"))
    numbers = _sequence(
        declared or [source for block in blocks for source in _url_annotations(block)],
        citations,
    )
    for block in blocks:
        for source in _url_annotations(block):
            citations.add(source)

    def marker(match: re.Match[str]) -> str:
        return citations.marker(
            citations.add(match[1]) if match[1] else numbers.get(int(match[2]))
        )

    return "\n\n".join(
        _links(_XAI_MARKER.sub(marker, block["text"]), citations, add=True)
        for block in blocks
    )


def _anthropic(response: Mapping[str, Any], citations: _Citations) -> str | None:
    content = response.get("content")
    if not isinstance(content, list):
        return None
    blocks = list(_objects(content))
    fetched = []
    tools = {"server_tool_use", "web_fetch_tool_result", "web_search_tool_result"}
    # Select the final answer span before its citations can change source numbering.
    start = after_tool = 0
    for index, block in enumerate(blocks):
        kind = block.get("type")
        if kind in tools:
            after_tool = index + 1
        if kind == "text" and _text(block.get("text")).strip():
            start = after_tool
        if kind == "web_fetch_tool_result":
            result = _object(block.get("content"))
            if result.get("type") == "web_fetch_result":
                fetched.append(
                    {
                        "url": result.get("url"),
                        "title": _object(result.get("content")).get("title"),
                    }
                )
    parts = []
    for block in blocks[start:]:
        if block.get("type") in tools:
            break
        if block.get("type") != "text":
            continue
        numbers = []
        for citation in _objects(block.get("citations")):
            if citation.get("type") not in {
                "web_search_result_location",
                "char_location",
            }:
                continue
            source = citation
            index = _index(citation.get("document_index"))
            if citation.get("type") == "char_location" and not citation.get("url"):
                result = (
                    fetched[index]
                    if index is not None and 0 <= index < len(fetched)
                    else {}
                )
                source = {
                    "url": result.get("url"),
                    "title": citation.get("document_title") or result.get("title"),
                }
            numbers.append(citations.add(source))
        raw = _text(block.get("text"))
        trimmed = raw.rstrip()
        if not numbers:
            raw = _links(raw, citations, add=True)
            trimmed = raw.rstrip()
        part = trimmed + citations.suffix(numbers) + raw[len(trimmed) :]
        if part:
            previous = parts[-1][-1] if parts else ""
            if raw and raw[0].isalnum() and (
                previous.isalnum()
                or previous in (".", "!", "?", ":", ";", ",", "]", ")", "}", "%")
            ):
                parts.append(" ")
            parts.append(part)
    return "".join(parts)


def _gemini_content(response: Mapping[str, Any], citations: _Citations) -> str | None:
    candidates = _list(response.get("candidates"))
    if not candidates:
        return "" if isinstance(response.get("candidates"), list) else None
    candidate = _object(candidates[0])
    parts = _list(_object(candidate.get("content")).get("parts"))
    texts = {
        i: part["text"]
        for i, part in enumerate(map(_object, parts))
        if isinstance(part.get("text"), str) and not part.get("thought")
    }
    grounding = _object(candidate.get("groundingMetadata"))
    numbers = [
        citations.add(_object(chunk).get("web"))
        for chunk in _list(grounding.get("groundingChunks"))
    ]
    markers = defaultdict(lambda: defaultdict(list))
    for support in _objects(grounding.get("groundingSupports")):
        segment = _object(support.get("segment"))
        part = _index(segment.get("partIndex", 0))
        end = (
            _end_offset(
                texts[part],
                segment.get("startIndex", 0),
                segment.get("endIndex"),
                byte_offsets=True,
            )
            if part in texts
            else None
        )
        for chunk in _list(support.get("groundingChunkIndices")):
            number = (
                numbers[chunk]
                if end is not None and type(chunk) is int and 0 <= chunk < len(numbers)
                else None
            )
            if marker := citations.marker(number):
                markers[part][end].append(marker)
    if not _list(grounding.get("groundingSupports")):
        return "".join(_links(text, citations, add=True) for text in texts.values())
    return "".join(_insert(text, markers[i]) for i, text in texts.items())


def _gemini_interaction(
    response: Mapping[str, Any], citations: _Citations
) -> str | None:
    steps = response.get("steps")
    outputs = response.get("outputs")
    if outputs is None and isinstance(steps, list):
        outputs = [
            item
            for step in _objects(steps)
            if step.get("type") == "model_output"
            for item in _list(step.get("content", step.get("outputs")))
        ]
    if not isinstance(outputs, list):
        return None
    numbers = _sequence(response.get("citations"), citations)
    parts = []
    for block in _objects(outputs):
        if block.get("type") != "text" or block.get("thought"):
            continue
        text = _annotated(block, citations, byte_offsets=True, links=False)
        if not any(_url_annotations(block)):
            if numbers and not block.get("annotations"):
                text = _numbered(text, numbers, citations)
            text = _links(text, citations, add=True)
        parts.append(text)
    return "\n\n".join(parts)


def _drop_warnings(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _drop_warnings(v) for k, v in value.items() if k != "warnings"}
    if isinstance(value, list):
        return [_drop_warnings(v) for v in value]
    return value


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _generic(response: Any, citations: _Citations) -> str:
    """Keep the legacy answer view for unrecognized records."""
    response = _drop_warnings(response)
    if isinstance(response, str):
        sse = _chat_text(response)
        text = response if sse is None else sse
        body = text if sse is None else _TRACE.sub("", text)
    else:
        body = json.dumps(response, ensure_ascii=False, default=str)
        text = "\n".join(_strings(response))
    for match in _URL.finditer(text):
        citations.add(match[0].rstrip(".,;:"))
        if len(citations.sources) == 80:
            break
    return body


def _cli_answer(response: Any, citations: _Citations) -> str:
    text = (
        response
        if isinstance(response, str)
        else _text(_object(response).get("result"))
    )
    linked = _links(
        _XAI_MARKER.sub(
            lambda match: (
                citations.marker(citations.add(match[1])) if match[1] else match[0]
            ),
            text,
        ),
        citations,
        add=True,
    )

    def cite_url(match):
        raw = match[0]
        url = raw.rstrip(".,;:")
        return citations.marker(citations.add(url)) + raw[len(url):]

    return _URL.sub(cite_url, linked)


# Records store their arm and the request URL, including for polled jobs.
_ENDPOINTS = {
    "api.search.brave.com": "brave",
    "api.anthropic.com": "claude-native",
    "api.exa.ai": "exa",
    "api.firecrawl.dev": "firecrawl",
    "api.openai.com": "openai",
    "api.parallel.ai": "parallel",
    "api.perplexity.ai": "perplexity",
    "api.tavily.com": "tavily",
    "api.x.ai": "xai-grok",
    "generativelanguage.googleapis.com": "gemini-grounding",
    "aiplatform.googleapis.com": "gemini-grounding",
}
_RENDERERS = {
    ("brave", "/res/v1/chat/completions"): ("brave-answers", _final_brave),
    ("claude-native", "/v1/messages"): ("anthropic-messages", _anthropic),
    ("exa", "/agent/runs"): ("exa-agent", _exa),
    ("firecrawl", "/v2/agent"): ("firecrawl-agent", _firecrawl),
    ("gemini-grounding", "generateContent"): ("gemini-grounding", _gemini_content),
    ("gemini-grounding", "interactions"): ("gemini-interaction", _gemini_interaction),
    ("openai", "/v1/responses"): ("openai-responses", _responses),
    ("parallel", "/v1/tasks/runs"): ("parallel-task", _parallel_task),
    ("parallel", "/v1/responses"): ("parallel-responses", _responses),
    ("perplexity", "/v1/agent"): ("perplexity-agent", _perplexity),
    ("tavily", "/research"): ("tavily-research", _tavily),
    ("xai-grok", "/v1/responses"): ("xai-responses", _xai),
}
_LEGACY_ENDPOINT = {
    "brave": "/res/v1/chat/completions",
    "claude-native": "/v1/messages",
    "exa": "/agent/runs",
    "firecrawl": "/v2/agent",
    "openai": "/v1/responses",
    "parallel": "/v1/tasks/runs",
    "perplexity": "/v1/agent",
    "tavily": "/research",
    "xai-grok": "/v1/responses",
}


def _cut(text: str) -> str:
    if len(text) <= ANSWER_CHARS:
        return text
    # Prefer Markdown section breaks, then complete paragraphs, lines or sentences.
    prefix = text[: ANSWER_CHARS + 1]
    latest = 0
    for pattern in (r"\n(?=#{1,6}[ \t])", r"\n[ \t]*\n", r"\n", r"(?<=[.!?])[ \t]+"):
        end = max((match.start() for match in re.finditer(pattern, prefix)), default=0)
        if end >= ANSWER_CHARS * 3 // 5:
            return prefix[:end].rstrip()
        latest = max(latest, end)
    return prefix[:latest].rstrip()


def render(
    record: Mapping[str, Any], *, structured_answer: bool = False
) -> RenderedAnswer:
    """Return the rendered answer, positional source list and grading metadata."""
    response = load_response(record)
    if is_truncated_receipt(response):
        # A legacy cell kept a cut string, not the answer. Do not read tool traces as one.
        return RenderedAnswer(
            TRUNCATED_RECEIPT_ANSWER,
            [],
            {
                "renderer": "truncated-receipt",
                "chars_in": 0,
                "chars_out": 0,
                "citations_mapped": 0,
                "citations_unmapped": 0,
                "truncated_receipt": True,
            },
        )
    url = _text(_object(record.get("request")).get("url"))
    try:
        endpoint = urlsplit(url)
    except ValueError:
        endpoint = urlsplit("")
    arm, _, operation_and_variant = _text(record.get("arm_id")).partition(".")
    operation, _, variant = operation_and_variant.partition(".")
    vendor = _ENDPOINTS.get(endpoint.hostname, arm)
    if re.fullmatch(r"[a-z0-9-]+-aiplatform\.googleapis\.com", endpoint.hostname or ""):
        vendor = "gemini-grounding"
    path = endpoint.path.rstrip("/")
    if vendor == "gemini-grounding":
        path = (
            "interactions"
            if re.search(r"/interactions/[^/]+$", path)
            else path.rsplit(":", 1)[-1].rsplit("/", 1)[-1]
        )
        if not url:
            path = (
                "generateContent"
                if "candidates" in _object(response)
                else "interactions"
            )
    elif not url and operation in {"research", "answers", "agent"}:
        path = _LEGACY_ENDPOINT.get(vendor, "")
        if vendor == "parallel" and variant == "responses":
            path = "/v1/responses"
    citations = _Citations(record.get("avoid_domains") or ())
    structured_result = record.get("structured_output")
    structured_receipt = None
    if (
        structured_answer
        or _object(structured_result).get("version") == structured.VERSION
    ):
        response, reason = structured.normalize(vendor, response)
        structured_receipt = {
            "version": structured.VERSION,
            "format": "text" if reason else "structured",
            **({"reason": reason} if reason else {}),
        }
    name, renderer = _RENDERERS.get((vendor, path), ("generic", None))
    if record.get("auth") and _object(record.get("request")).get("method") == "CLI":
        name, text = "native-cli", _cli_answer(response, citations)
    elif arm == "claude-native" and _object(response).get("type") == "result":
        name, text = "claude-code", _generic(_text(response.get("result")), citations)
    else:
        text = (
            renderer(response if vendor == "brave" else _object(response), citations)
            if renderer
            else None
        )
    if text is None:
        name = "generic"
        citations = _Citations(citations.domains)
        text = _generic(response, citations)
    answer = text[:_LEGACY_CHARS] if name == "generic" else _cut(text)
    stats = {
        "renderer": name,
        "chars_in": len(text),
        "chars_out": len(answer),
        "citations_mapped": citations.mapped,
        "citations_unmapped": citations.unmapped,
    }
    if citations.from_list is not None:
        stats["citations_from_list"] = citations.from_list
    if structured_receipt is not None:
        stats["structured_output"] = structured_receipt
    if len(answer) != len(text):
        stats["chars_dropped"] = len(text) - len(answer)
    if not citations.sources and (
        name != "generic"
        or record.get("kind") == "answer"
        or operation in {"research", "answers", "agent"}
    ):
        stats["uncitable"] = True
    return RenderedAnswer(answer, citations.sources, stats)
