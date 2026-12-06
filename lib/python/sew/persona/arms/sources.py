"""Separate vendor-generated answers from passages attributed to returned URLs."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from itertools import islice
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from ...insight import run as insight
from ...insight.catalog import Profile


@dataclass(frozen=True)
class Page:
    url: str
    text: str


def public_url(value: object) -> str | None:
    """Project a returned URL to public evidence, dropping tracking parameters."""
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
        query = parse_qsl(parts.query, keep_blank_values=True)
    except ValueError:
        return None
    if (
        parts.scheme not in {"http", "https"}
        or not host
        or parts.username is not None
        or parts.password is not None
        or any(char.isspace() for char in unquote(parts.netloc + parts.path))
    ):
        return None
    # Keep the small set of parameters that identify professional evidence pages.
    identity_keys = {"v", "gh_jid", "jobId", "currentJobId"}
    kept = [
        (key, item)
        for key, item in query
        if key in identity_keys
        and item
        and all(char.isascii() and (char.isalnum() or char in "-_") for char in item)
    ]
    if any(key in identity_keys and (key, item) not in kept for key, item in query):
        return None
    if any(
        key not in identity_keys
        and not key.startswith("utm_")
        and key not in {"ref", "source", "fbclid", "gclid"}
        for key, _ in query
    ):
        return None
    netloc = f"[{host}]" if parts.netloc.startswith("[") else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    return urlunsplit(parts._replace(netloc=netloc, query=urlencode(kept), fragment=""))


def _objects(value: Any) -> Iterable[Mapping[str, Any]]:
    return (
        (entry for entry in value if isinstance(entry, Mapping))
        if isinstance(value, list)
        else ()
    )


def _brave(body: Mapping[str, Any]) -> Iterable[Mapping[str, Any]]:
    grounding = body.get("grounding")
    if isinstance(grounding, Mapping):
        yield from _objects(grounding.get("generic"))


def _exa(body: Mapping[str, Any]) -> tuple[str, list[object]]:
    output = body.get("output")
    if not isinstance(output, Mapping):
        return "", []
    answer = output.get("text")
    citations = []
    for entry in _objects(output.get("grounding")):
        citations.extend(
            c.get("url")
            for c in (entry, *_objects(entry.get("citations")))
            if c.get("url")
        )
    return answer if isinstance(answer, str) else "", citations


def _perplexity(
    body: Mapping[str, Any],
) -> tuple[str, list[object], list[Mapping[str, Any]]]:
    answer, citations, pages = [], [], []
    for item in _objects(body.get("output")):
        if item.get("type") in {"search_results", "fetch_url_results"}:
            pages.extend(_objects(item.get("results")))
        if item.get("type") == "message":
            for part in _objects(item.get("content")):
                if part.get("type") != "output_text":
                    continue
                if isinstance(part.get("text"), str):
                    answer.append(part["text"])
                citations.extend(
                    note.get("url")
                    for note in _objects(part.get("annotations"))
                    if note.get("type") == "url_citation"
                )
    return "\n".join(answer), citations, pages


def material(
    profile: Profile,
    body: Any,
    project_url: Callable[[object], str | None] = public_url,
) -> tuple[str, dict[str, Page]]:
    if not isinstance(body, Mapping):
        return "", {}
    if profile.arm_id == "exa.research":
        answer, urls = _exa(body)
        # Grounding is a citation map. Only the Contents call can supply page text.
        return answer, _cited_pages(urls, profile.top_k, project_url)
    if profile.arm_id == "perplexity.sonar":
        answer, urls, results = _perplexity(body)
        pages = _cited_pages(urls, profile.top_k, project_url)
        merge_pages(profile, pages, pages, {"results": results}, project_url)
        return answer, pages
    if profile.arm_id == "brave.search":
        body = {"results": list(_brave(body))}
    if profile.arm_id == "firecrawl.search":
        channels = body.get("data")
        # Firecrawl recommends against answering from its SERP descriptions.
        web = _objects(channels.get("web")) if isinstance(channels, Mapping) else ()
        body = {
            "results": [
                item
                for item in web
                if isinstance(item.get("markdown"), str) and item["markdown"].strip()
            ]
        }
    # Only explicit result rows can carry evidence. Do not walk debug metadata
    # and errors looking for URL-shaped objects.
    passages: dict[str, str] = {}
    for item in _result_rows(profile, body):
        url = project_url(item.get("url") or item.get("link"))
        if url:
            text = insight._text(item)
            if url not in passages or len(text) > len(passages[url]):
                passages[url] = text
    return "", {
        url: Page(url, text[: insight.ITEM_CHARS])
        for url, text in islice(passages.items(), profile.top_k)
    }


def _result_rows(
    profile: Profile, body: Mapping[str, Any]
) -> Iterable[Mapping[str, Any]]:
    return insight._normalized(
        profile, {"results": list(_objects(body.get("results")))}
    )


def _cited_pages(
    urls: Iterable[object], limit: int, project_url: Callable[[object], str | None]
) -> dict[str, Page]:
    unique = dict.fromkeys(url for raw in urls if (url := project_url(raw)))
    return {url: Page(url, "") for url in islice(unique, limit)}


def merge_pages(
    profile: Profile,
    pages: dict[str, Page],
    targets: Iterable[str],
    body: Any,
    project_url: Callable[[object], str | None] = public_url,
) -> None:
    """Add only text carried by a response item with a requested public URL."""
    if not isinstance(body, Mapping):
        return
    requested = set(targets)
    for item in _result_rows(profile, body):
        url = project_url(item.get("url"))
        if url is None or url not in requested:
            continue
        original = pages[url]
        if len(original.text) >= insight.PAGE_CHARS:
            continue
        text = insight._text(item, insight._PAGE_KEYS)[: insight.PAGE_CHARS]
        if text in original.text:
            continue
        if original.text not in text:
            text = f"{original.text}\n\n{text}"
        pages[url] = replace(original, text=text[: insight.PAGE_CHARS])
