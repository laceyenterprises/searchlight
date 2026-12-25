"""Run-scoped credentials and sanitized provider checks."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from threading import RLock

from ..governed_credentials import SOURCE as GOVERNED_SOURCE
from ..providers import CredentialResolver, UrllibTransport
from .request import RodError

ALIASES = {"parallel-web": "parallel", "brave-answers": "brave"}
# Exact API origins. Profile data can never redirect a credential to a different
# service, and the default transport does not follow redirects.
HOSTS = {
    "anthropic": {"api.anthropic.com"},
    "openai": {"api.openai.com"},
    "xai": {"api.x.ai"},
    "gemini": {"generativelanguage.googleapis.com"},
    "parallel": {"api.parallel.ai", "eu.parallel.ai"},
    "exa": {"api.exa.ai"},
    "tavily": {"api.tavily.com"},
    "brave": {"api.search.brave.com"},
    "perplexity": {"api.perplexity.ai"},
    "firecrawl": {"api.firecrawl.dev"},
}
CHECKS = {
    "anthropic": ("GET", "https://api.anthropic.com/v1/models?limit=1", None),
    "openai": ("GET", "https://api.openai.com/v1/models", None),
    "xai": ("GET", "https://api.x.ai/v1/models", None),
    "gemini": (
        "GET",
        "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1",
        None,
    ),
    "parallel": (
        "POST",
        "https://api.parallel.ai/v1/search",
        {"search_queries": ["example.com"], "mode": "fast", "max_results": 1},
    ),
    "exa": (
        "POST",
        "https://api.exa.ai/search",
        {"query": "example.com", "numResults": 1},
    ),
    "tavily": (
        "POST",
        "https://api.tavily.com/search",
        {"query": "example.com", "max_results": 1, "search_depth": "basic"},
    ),
    "brave": (
        "GET",
        "https://api.search.brave.com/res/v1/web/search?q=example.com&count=1",
        None,
    ),
    "perplexity": (
        "POST",
        "https://api.perplexity.ai/search",
        {"query": "example.com", "max_results": 1},
    ),
    "firecrawl": ("GET", "https://api.firecrawl.dev/v2/team/credit-usage", None),
}


def direct_transport():
    return UrllibTransport(follow_redirects=False, return_http_errors=True)


def auth_headers(provider: str, key: str) -> dict[str, str]:
    if provider == "anthropic":
        return {"x-api-key": key, "anthropic-version": "2023-06-01"}
    if provider in {"exa", "parallel"}:
        return {"x-api-key": key}
    if provider == "brave":
        return {"X-Subscription-Token": key}
    if provider == "gemini":
        return {"x-goog-api-key": key}
    return {"Authorization": f"Bearer {key}"}


_active: Counter[str] = Counter()
_private = ContextVar("rod_private_logging", default=False)
_log_lock = RLock()
_original_handle = logging.Handler.handle


class _RedactionFilter(logging.Filter):
    def filter(self, record):
        if _private.get():
            return False
        with _log_lock:
            keys = tuple(_active)
        if not keys:
            return True
        try:
            values = repr(vars(record))
            formatted = logging.Formatter().format(record)
            return not any(key in values or key in formatted for key in keys)
        except Exception:
            return False


_filter = _RedactionFilter()


def _handle(handler, record):
    if _filter.filter(record):
        return _original_handle(handler, record)
    return False


@contextmanager
def redact(keys=(), *, private=False):
    """Filter before handler formatting, including handlers added mid-run."""
    keys = tuple(keys)
    with _log_lock:
        logging.Handler.handle = _handle
        _active.update(keys)
    token = _private.set(_private.get() or private)
    try:
        yield
    finally:
        _private.reset(token)
        with _log_lock:
            _active.subtract(keys)
            for key in keys:
                if not _active[key]:
                    del _active[key]


def _valid_key(value):
    return (
        isinstance(value, str)
        and 0 < len(value) <= 8192
        and all("!" <= char <= "~" for char in value)
    )


class DirectKeyUnavailable(RodError):
    """A provider route could not obtain a direct credential."""


class RunKeys:
    """Resolve once per route credential, with no BYOK fallback to host keys."""

    def __init__(self, mode, byok=None, *, resolver=None):
        if mode not in {"host", "byok"} or (mode == "host" and byok):
            raise RodError("Keys must match the request's key mode.")
        if byok is not None and (
            not isinstance(byok, Mapping)
            or any(
                provider not in HOSTS or not _valid_key(key)
                for provider, key in byok.items()
            )
        ):
            raise RodError("Invalid API key input.")
        self._mode = mode
        self._byok = dict(byok or {})
        self._resolved = {}
        self._host_redactions = None
        self._resolver = resolver
        self._closed = False

    @property
    def mode(self):
        return self._mode

    def resolve(self, credential):
        if self._closed:
            raise RodError("This key scope has ended.")
        if credential not in self._resolved:
            key = None
            try:
                if self._mode == "byok":
                    key = self._byok.get(ALIASES.get(credential, credential))
                else:
                    resolver = self._resolver or CredentialResolver()
                    key, source = resolver.resolve(credential)
                    if source == GOVERNED_SOURCE:
                        key = None
            except Exception:
                pass
            if not _valid_key(key):
                raise DirectKeyUnavailable(
                    "A direct API key is required for this provider route."
                )
            with _log_lock:
                registered = self._host_redactions
                if registered is not None and key not in registered:
                    _active[key] += 1
                    registered.add(key)
                self._resolved[credential] = key
        return self._resolved[credential], "run"

    def contains(self, value):
        keys = {*self._byok.values(), *self._resolved.values()}

        def contains(item):
            if isinstance(item, str):
                return any(key in item for key in keys)
            if isinstance(item, (bytes, bytearray, memoryview)):
                return any(key.encode() in bytes(item) for key in keys)
            if isinstance(item, Mapping):
                return any(
                    contains(key) or contains(value) for key, value in item.items()
                )
            if isinstance(item, (list, tuple)):
                return any(contains(value) for value in item)
            return False

        return bool(keys) and contains(value)

    @contextmanager
    def scope(self, *, private=False):
        try:
            with redact(self._byok.values(), private=private):
                if self._mode == "host":
                    self._host_redactions = set()
                yield self
        finally:
            self._closed = True
            with _log_lock:
                for key in self._host_redactions or ():
                    _active[key] -= 1
                    if not _active[key]:
                        del _active[key]
                self._host_redactions = None
            self._resolved.clear()
            self._byok.clear()


def check_key(provider: str, key: str, *, transport=None) -> dict:
    if provider not in CHECKS or not _valid_key(key):
        return {"ok": False, "reason": "invalid_key_input"}
    method, url, body = CHECKS[provider]
    reason = "key_check_unavailable"
    with redact((key,), private=True):
        try:
            response = (transport or direct_transport()).request(
                method,
                url,
                headers=auth_headers(provider, key),
                json_body=body,
                timeout_seconds=15,
            )
            if 200 <= response.status_code < 300 and not (
                isinstance(response.body, Mapping)
                and response.body.get("success") is False
            ):
                return {"ok": True, "reason": "accepted"}
            if response.status_code in {401, 403}:
                reason = "key_rejected"
        except Exception:
            pass
    return {"ok": False, "reason": reason}
