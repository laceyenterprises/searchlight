"""REDACTSKSLUG-01: citation URL slugs that start with the generic key prefix.

Every fixture is built at runtime. The repository's history secret scan reads
every ref, so no committed blob may hold a key-shaped literal.
"""

from __future__ import annotations

import string
import uuid

import pytest

from sew.provider_errors import CITATION_SLUG, scrub_provider_error_text

SK = "s" + "k"
KEY = "FakeKey123aB" * 4  # synthetic, mixed case like a real provider key
UUID = str(uuid.UUID(int=0x2B8BE9AF613F4A8DBF16BA6F017ED476))  # lowercase hex, like a UUID-bodied key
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
        "https://example.com/" + SK + "-" + UUID + "/v1",
        "https://example.com/" + SK + "-bf-" + UUID + "/v1",
        "https://example.com/" + SK + "-word-word-" + UUID,
        "https://example.com/" + SK + "-" + UUID.replace("-", ""),
        "https://example.com/" + SK + "-battery-" + "1a2b-" * 4,
    ],
)
def test_key_shaped_path_tokens_still_redact(text: str) -> None:
    scrubbed = scrub_provider_error_text(text)
    assert REDACTED in scrubbed
    assert KEY not in scrubbed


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


@pytest.mark.parametrize(
    "words",
    ["-telecom-ai", "-hynix-q3-up", "-hynix-2026", "-innovation", "-square-ai-deal-"],
)
def test_short_slugs_led_by_a_word_are_preserved(words: str) -> None:
    # A company name of four or more letters first, the whole token at most 24 characters.
    text = "https://news.example.com/" + SK + words + "/"
    assert scrub_provider_error_text(text) == text


def test_short_slug_led_by_a_short_name_redacts() -> None:
    # Known limit: a short slug whose first word has under four letters (a two-letter
    # company name) redacts; long slugs with two words still pass.
    assert REDACTED in scrub_provider_error_text("https://news.example.com/" + SK + "-on-ev-battery/")
    long_slug = "https://news.example.com/" + SK + "-on-ev-battery-plant-expansion/"
    assert scrub_provider_error_text(long_slug) == long_slug


def test_slug_after_a_slash_inside_a_query_value_is_preserved() -> None:
    # The rule is the character before the token, wherever it is: a path inside a
    # query value counts; the same token straight after "=" redacts.
    slug = SK + "-hynix-posts-record-quarterly-profit"
    kept = "https://example.com/cb?next=/" + slug
    assert scrub_provider_error_text(kept) == kept
    assert REDACTED in scrub_provider_error_text("https://example.com/cb?next=" + slug)


def test_citation_slug_matches_the_token_only() -> None:
    assert CITATION_SLUG.match(SK + "-hynix-posts-record-quarterly-profit")
    assert not CITATION_SLUG.match(SK + "-" + UUID)
    assert not CITATION_SLUG.match(SK + "-" + KEY)
