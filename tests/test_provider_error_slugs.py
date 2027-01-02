"""REDACTSKSLUG-01: citation URL slugs that start with the generic key prefix.

Every fixture is built at runtime. The repository's history secret scan reads
every ref, so no committed blob may hold a key-shaped literal.
"""

from __future__ import annotations

import string

import pytest

from sew.provider_errors import scrub_provider_error_text

SK = "s" + "k"
KEY = "FakeKey123aB" * 4  # synthetic, mixed case like a real provider key
REDACTED = "<redacted:" + SK + "->"

# Shapes of real news-URL slugs that an earlier guard still redacted:
# a = letter, 9 = digit. The first segment is the prefix itself.
SLUG_SHAPES = (
    "aa-aaaaa-aaaaaaaaa-aaaaa-aaaa-aaaa-aaaa-aaaa-aaaaaa-aa-aaaaaaaaa-9999-",
    "aa-aaaaa-aaaaaaaa-aaaa-9-9-aaaaaaaa-a99-aaa",
    "aa-aaaaa-aaaaaa-aaa9a-aaaa-aaaaaaaaaa-aaaaaa-aaaaa-aa-aaaaaaaa-aaaaaaa",
    "aa-aaaaa-aaaaa-aa-aaaaaaaaa-999999999.aaaa",
    "aa-aaaaaa-aaaaa-aaaaaaaa-aaaa-9-9-aaa-aa-aaaaaaa-aaaaaaaaa-aa-aaa-a-a-",
)


def _slug(shape: str) -> str:
    letters = iter(string.ascii_lowercase * 10)
    digits = iter("1234567890" * 10)
    body = "".join(
        next(letters) if char == "a" else next(digits) if char == "9" else char
        for char in shape[2:]
    )
    return SK + body


@pytest.mark.parametrize("shape", SLUG_SHAPES)
@pytest.mark.parametrize("tail", ["", "/", "?page=2", "#top", " and more", '"'])
def test_citation_slug_shapes_are_preserved(shape: str, tail: str) -> None:
    text = "https://news.example.com/" + _slug(shape) + tail
    assert scrub_provider_error_text(text) == text


def test_trailing_hyphen_slug_is_preserved() -> None:
    text = "https://news.example.com/" + SK + "-word-another-word-/"
    assert scrub_provider_error_text(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "https://example.com/" + SK + "-" + KEY,
        "https://example.com/" + SK + "-word-word-" + KEY,
        "https://example.com/" + SK + "-word-word-fake" + KEY,
        "https://example.com/" + SK + "-word-word-under_score",
        "https://example.com/" + SK + "-ab-cd-efghijklmnop",
        "https://example.com/" + SK + "-" + "a" * 25 + "-word-word",
        "https://example.com/" + SK + "-de485aa0-3dc8-4abd-81a9-81a5bfa26a3b/v1",
        "https://example.com/" + SK + "-bf-de485aa0-3dc8-4abd-81a9-81a5bfa26a3b/v1",
    ],
)
def test_key_shaped_path_tokens_still_redact(text: str) -> None:
    scrubbed = scrub_provider_error_text(text)
    assert REDACTED in scrubbed
    assert KEY not in scrubbed


@pytest.mark.parametrize(("prefix", "suffix"), [("", "-v1"), ("bf-", "-v1-prod-")])
def test_uuid_path_token_with_suffix_is_fully_redacted(prefix: str, suffix: str) -> None:
    token = f"{SK}-{prefix}de485aa0-3dc8-4abd-81a9-81a5bfa26a3b{suffix}"
    assert scrub_provider_error_text(f"https://example.com/{token}/details") == (
        f"https://example.com/{REDACTED}/details"
    )


@pytest.mark.parametrize(
    "text",
    [
        "token=" + SK + "-live-secret-token-value",
        '{"token": "' + SK + '-prod-mysecretvalue-here"}',
        "https://example.com/path?key=" + SK + "-lowercase-secret-value-here",
        SK + "-word-another-word-here at the start of a line",
        "a bare " + SK + "-" + KEY + " in prose",
    ],
)
def test_lowercase_or_bare_values_off_a_path_still_redact(text: str) -> None:
    assert REDACTED in scrub_provider_error_text(text)


@pytest.mark.parametrize("body", [
    "telecom-ai", "on-ev-battery", "hynix-q3-up", "hynix-2026", "innovation",
])
def test_short_citation_slugs_still_redact(body: str) -> None:
    text = f"https://example.com/{SK}-{body}/"
    assert scrub_provider_error_text(text) == f"https://example.com/{REDACTED}/"


def test_slug_shaped_query_value_after_slash_is_preserved() -> None:
    text = "https://example.com/callback?next=/" + SK + "-word-another-word"
    assert scrub_provider_error_text(text) == text
