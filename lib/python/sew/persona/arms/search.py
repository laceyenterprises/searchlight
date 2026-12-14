"""Profile-backed search arms. The caller supplies the run's metered I/O."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from ...catalog import module_root
from ...insight import catalog as profiles
from ...insight import run as insight
from ...providers import (
    CredentialResolver,
    CredentialUnavailable,
    HttpTransport,
    classify_http_status,
)
from ..catalog import PersonaSpec, TargetOrg
from ..billing import ModelReplyInvalid
from ..policy import Creator, OptOuts, PersonaError
from . import sources
from .evidence import (
    Evidence,
    InvalidExtractorClaims,
    evidence_url,
    extract_records,
    opted_out,
    reply_shape,
)

PROFILE_DIR = Path("config/persona/profiles")

# Each field is an atomic observation. Its source URL identifies the account,
# post, community or listing when a cell contains several of them.
FIELDS = {
    "discovery": "creator_name handle platform followers last_public_post",
    "metrics": "followers posts_per_week median_reactions median_comments engagement_rate",
    "content": "theme format above_median_post",
    "communities": "community_name community_size price conversation hashtag",
    "org_signals": "role_title pay_min pay_max pay_currency pay_period experience_years recurring_ask",
}
_QUERY = {
    "discovery": "Find public professional creator profiles, follower counts and dates of recent original posts.",
    "metrics": "Find dated follower counts, posts per week, median reactions and comments, and engagement rate for exact accounts. Exclude reposts.",
    "content": "Find themes, formats and original posts that outperform the creator's own median engagement. Exclude reposts.",
    "communities": "Find relevant public professional communities, dated sizes and prices, recurring conversations and hashtags.",
    "org_signals": "Find matching open roles on official job boards, pay ranges, experience requirements and recurring asks.",
}
# Fit the tightest limits (Firecrawl and Brave) without truncating a target handle.
_QUERY_WORDS = 75
_QUERY_CHARS = 500


def load_search_profiles(arms: list[str] | None = None) -> dict[str, profiles.Profile]:
    return profiles.load_profiles(arms, directory=module_root() / PROFILE_DIR)


@dataclass(frozen=True)
class SearchTask:
    task: str
    subject: str
    query: str
    accounts: tuple[tuple[str, str], ...] = ()
    freshness_days: int | None = None

    @property
    def question(self) -> dict[str, Any]:
        return {
            "id": f"{self.task}-{self.subject}",
            "text": self.query,
            "freshness_days": self.freshness_days,
        }


def _fits(query: str) -> bool:
    return len(query) <= _QUERY_CHARS and len(query.split()) <= _QUERY_WORDS


def search_task(
    task: str,
    persona: PersonaSpec,
    *,
    creator: Creator | None = None,
    org: TargetOrg | None = None,
    freshness_days: int | None = None,
    optouts: OptOuts = OptOuts(),
) -> SearchTask:
    """Write the common retrieval question from the catalog's professional fields."""
    if task not in FIELDS:
        raise PersonaError("unknown persona search task")
    subject = persona.id
    query = _QUERY[task]
    accounts: tuple[tuple[str, str], ...] = ()
    if task in {"metrics", "content"}:
        if (
            creator is None
            or not creator.public_professional
            or not optouts.exclude((creator,))[0]
        ):
            raise PersonaError(
                "persona search task requires an eligible public creator"
            )
        subject, accounts = creator.id, tuple(sorted(creator.handles))
        if not accounts:
            raise PersonaError("persona search task requires exact creator accounts")
        query += f" Creator: {creator.name}."
        for platform, handle in accounts:
            target = f" {platform} @{handle}."
            if not _fits(query + target):
                raise PersonaError(
                    "persona search target exceeds the shared query limit"
                )
            query += target
    if task == "org_signals":
        if org is None:
            raise PersonaError("persona search task requires a target organization")
        subject = org.id
        query += f" Organization: {org.name}."
        for board in org.job_boards:
            target = f" {board.provider} board {board.id}."
            if _fits(query + target):
                query += target
    query += " Public professional information only."
    if not _fits(query):
        raise PersonaError("persona search target exceeds the shared query limit")
    for label, context in (
        ("Audience", ", ".join(persona.audiences)),
        ("Topics", ", ".join(persona.themes)),
        ("Skills", ", ".join(persona.skills)),
        ("Platforms", ", ".join(persona.platforms)),
        ("Exclude", ", ".join(persona.exclusions)),
        ("Persona", persona.description),
    ):
        clause = f" {label}: {context}."
        if context and _fits(query + clause):
            query += clause
    return SearchTask(task, subject, query, accounts, freshness_days)


WRITER_INVALID_REPLY = "query_writer_invalid_reply"
WRITER_ERROR = "query_writer_error"
_CLASS_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}", re.ASCII)


def exception_class(exc: BaseException) -> str:
    """The exception's class name, the only part of it a saved step may keep."""
    name = type(exc).__name__
    return name if _CLASS_NAME.fullmatch(name) else "Exception"


class QueryWriterError(PersonaError):
    """The query writer produced nothing usable.

    ``reason`` is ``query_writer_invalid_reply`` (the reply broke the writer's JSON
    contract; ``reply_shapes`` says how, without content) or ``query_writer_error``
    (the call or setup raised; ``error_class`` names the exception class only).
    """

    def __init__(self, reason, *, error_class=None, reply_shapes=()):
        super().__init__(reason)
        self.reason = reason
        self.error_class = error_class
        self.reply_shapes = tuple(reply_shapes)


def write_search_queries(
    task: SearchTask,
    arms: Sequence[profiles.Profile],
    *,
    writer: insight.Model,
    optouts: OptOuts = OptOuts(),
    safe: Callable[[str], bool] | None = None,
) -> dict[str, Any] | None:
    """Prepare once for a task and share the result across arms and retries.

    A failure raises ``QueryWriterError`` with a fixed reason. An exception that is
    not a ``ValueError`` (the caller's run controls) passes through untouched.
    """
    if not any(arm.needs_writer for arm in arms):
        return None
    # ("reply", shape) is a reply that came back and was not accepted,
    # ("error", class) is a call that raised. The last one explains the failure.
    events: list[tuple[str, Any]] = []

    def watched(payload: Mapping[str, Any]) -> Mapping[str, Any]:
        try:
            reply = writer(payload)
        except ModelReplyInvalid as exc:
            events.append(("reply", dict(exc.shape)))
            raise
        except Exception as exc:
            events.append(("error", exception_class(exc)))
            raise
        events.append(
            (
                "reply",
                reply_shape(
                    reply, optouts=optouts, secret="", source_text_allowed=safe,
                    allowed_keys=payload["response_contract"],
                ),
            )
        )
        return reply

    try:
        shared = profiles.load_shared(module_root() / PROFILE_DIR)
        return insight.write_queries(watched, shared, task.question)
    except (PersonaError, CredentialUnavailable, ValueError, OSError) as exc:
        if isinstance(exc, QueryWriterError):
            raise
        if events and events[-1][0] == "reply":
            raise QueryWriterError(
                WRITER_INVALID_REPLY,
                reply_shapes=[shape for kind, shape in events if kind == "reply"][-2:],
            ) from None
        name = events[-1][1] if events else exception_class(exc)
        raise QueryWriterError(WRITER_ERROR, error_class=name) from None


@dataclass(frozen=True)
class SearchResult:
    status: str
    error: str | None
    evidence: Evidence
    cost: Mapping[str, Any]
    latency_ms: float
    # Shape (type and keys, no content) of each rejected extractor reply.
    reply_shapes: tuple[Mapping[str, Any], ...] = ()
    # Content-free detail of a failure: the exception class (a fixed marker when
    # the provider answered with an error status), the stage, and the limit that
    # elapsed for a timeout.
    error_class: str | None = None
    stage: str | None = None
    timeout_seconds: float | None = None


@contextmanager
def _staged(stage: str):
    """Mark an exception with the stage it was raised in, then let it propagate."""
    try:
        yield
    except Exception as exc:
        if getattr(exc, "persona_stage", None) is None:
            try:
                exc.persona_stage = stage  # type: ignore[attr-defined]
            except AttributeError:
                pass
        raise


def _failure(stage: str, *, limit: float, timed_out: bool, transport: bool = False) -> dict[str, Any]:
    """Content-free detail for a provider or transport failure."""
    return {
        "error_class": "TransportError" if transport else "ProviderError",
        "stage": "timeout" if timed_out else stage,
        **({"timeout_seconds": limit} if timed_out else {}),
    }


def run_search_arm(
    profile: profiles.Profile,
    task: SearchTask,
    *,
    run_date: date,
    current_day: Callable[[], date] | None = None,
    extractor_model: str,
    extractor: insight.Model,
    transport: HttpTransport,
    resolver: CredentialResolver,
    written_queries: Mapping[str, Any] | None = None,
    optouts: OptOuts = OptOuts(),
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    source_allowed: Callable[[str], bool] | None = None,
    source_text_allowed: Callable[[str], bool] | None = None,
    on_withdrawn: Callable[[str, str | None], None] | None = None,
) -> SearchResult:
    """Run a single arm and return projected records, fixed drop reasons and cost."""
    if (
        not extractor_model
        or getattr(extractor, "model_id", extractor_model) != extractor_model
    ):
        raise PersonaError("persona extractor must match the run's pinned model")
    if opted_out(task.query, optouts) or any(
        optouts.matches_handle(platform, handle) for platform, handle in task.accounts
    ):
        raise PersonaError("persona search task targets an opted-out creator")
    if not profile.runnable or not _fits(task.query) or task.task not in FIELDS:
        raise PersonaError("invalid persona search arm or task")
    shared = profiles.load_shared(module_root() / PROFILE_DIR)
    values = profiles.placeholders(
        task.question,
        profile,
        shared,
        run_date,
        writer=written_queries,
        extractor_model=extractor_model,
    )
    request = profiles.request_body(profile, task.question, values)
    if profile.needs_writer and any(
        opted_out(str(text), optouts)
        for text in (values["OBJECTIVE"], *values["KEYWORD_QUERIES"])
    ):
        raise PersonaError("persona written queries target an opted-out creator")
    no_cost = {"usd": 0.0, "basis": "none", "credits": 0.0}
    empty = Evidence((), ())
    started = clock()
    try:
        secret, _ = resolver.resolve(profile.credential)
    except CredentialUnavailable:
        return SearchResult("unavailable", "missing_credential", empty, no_cost, 0.0)
    headers = insight._headers(profile, secret)
    request_limit = 180.0 if profile.poll else float(profile.timeout_seconds)
    with _staged("search"):
        response, error = insight.send_http_request(
            transport,
            profile.method,
            profile.endpoint,
            headers,
            request,
            timeout=request_limit,
            sleep=sleep,
            retries=0,
        )
    status = (
        classify_http_status(response.status_code) if response is not None else error
    )
    if status != "ok":
        uncertain = response is None or response.status_code >= 500
        cost = insight._cost(profile, [], 1) if uncertain else no_cost
        return SearchResult(
            status or "failed",
            f"http_{response.status_code}" if response is not None else error,
            empty,
            cost,
            (clock() - started) * 1000,
            **_failure(
                "search",
                limit=request_limit,
                timed_out=response is None and status == "timeout",
                transport=response is None,
            ),
        )
    detail: dict[str, Any] = {}
    if profile.poll:
        with _staged("poll"):
            polled, error, _ = insight._poll(
                profile,
                response,
                transport,
                headers,
                started + profile.timeout_seconds,
                sleep,
                clock,
            )
        if polled is None:
            error = error or "poll_response_missing"
        else:
            response = polled
        if error:
            detail = _failure(
                "poll",
                limit=float(profile.timeout_seconds),
                timed_out=error == "poll_timeout",
            )
    bodies = [response.body]
    billed = 1
    evidence = empty
    reply_shapes: tuple[Mapping[str, Any], ...] = ()
    if error:
        status = "failed"
    else:

        def project_url(raw_url: object) -> str | None:
            url = evidence_url(raw_url, optouts, secret)
            return (
                url if url and (source_allowed is None or source_allowed(url)) else None
            )

        with _staged("extract"):
            answer, pages = sources.material(profile, response.body, project_url)
        for step in profile.post_steps:
            targets = list(pages)[: step.get("top_k", 3)]
            if not targets:
                continue
            method, endpoint = step["endpoint"].split(maxsplit=1)
            body = profiles.render(step["params"], {**values, "TOP_K_URLS": targets})
            with _staged("post_step"):
                fetched, fetch_error = insight.send_http_request(
                    transport,
                    method,
                    endpoint,
                    headers,
                    body,
                    timeout=120.0,
                    sleep=sleep,
                    retries=0,
                )
            if fetched is None:
                billed += 1
                status = fetch_error or "failed"
                error = f"post_step_{status}"
                detail = _failure(
                    "post_step", limit=120.0, timed_out=status == "timeout", transport=True
                )
                break
            status = classify_http_status(fetched.status_code)
            if status != "ok":
                billed += fetched.status_code >= 500
                error = f"post_step_http_{fetched.status_code}"
                detail = _failure("post_step", limit=120.0, timed_out=False)
                break
            billed += 1
            bodies.append(fetched.body)
            with _staged("post_step"):
                sources.merge_pages(profile, pages, targets, fetched.body, project_url)
        if not error:
            try:
                with _staged("extract"):
                    evidence = extract_records(
                        extractor,
                        task,
                        FIELDS[task.task].split(),
                        profile.arm_id,
                        run_date,
                        answer,
                        pages,
                        optouts=optouts,
                        secret=secret,
                        source_text_allowed=source_text_allowed,
                        on_withdrawn=on_withdrawn,
                        current_day=current_day,
                    )
            except InvalidExtractorClaims as exc:
                status = "failed"
                error = "extractor_invalid_claims"
                reply_shapes = exc.reply_shapes
                detail = {"error_class": exception_class(exc), "stage": "extract"}
            else:
                reply_shapes = evidence.reply_shapes
    return SearchResult(
        status,
        error,
        evidence,
        insight._cost(profile, bodies, billed),
        (clock() - started) * 1000,
        reply_shapes,
        **detail,
    )
