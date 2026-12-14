"""Capture a UTC day's persona reference observations and publish truth.jsonl."""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..providers import CredentialResolver, HttpTransport, UrllibTransport
from ..runner import atomic_write_json
from .catalog import StudySet, study_digest
from .artifacts import StudyCredentials, unsafe_text
from .first_party import ReferenceClient
from .policy import PersonaError
from .. import load_gate, page_capture
from .public_page import (
    PageFailure,
    PageSnapshot,
    capture_page,
    eligible_page,
    read_with_retries,
)
from .spend import USD, StudyLedger, _reservation_units
from .truth import TruthValue


@dataclass(frozen=True)
class CaptureResult:
    path: Path
    first_party: int
    public_page: int
    skipped_billable: int


def _utc_day() -> str:
    return datetime.now(UTC).date().isoformat()


def _write_truth(path: Path, rows: list[TruthValue]) -> None:
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as file:
        temporary = Path(file.name)
        try:
            for row in rows:
                payload = {
                    key: value
                    for key, value in asdict(row).items()
                    if value is not None
                }
                file.write(json.dumps(payload, allow_nan=False) + "\n")
            file.flush()
            os.fsync(file.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def _public_values(
    study: StudySet,
    run_dir: Path,
    day: str,
    read_page: Callable[[str], PageSnapshot | PageFailure | None],
    credentials: StudyCredentials,
) -> list[TruthValue]:
    targets = [
        (creator.id, account.platform, account.public_url)
        for creator in study.panel
        for account in creator.accounts
        if account.platform != "linkedin"
        and account.public_url
        and eligible_page(account.public_url)
        and not unsafe_text(account.public_url, credentials, study.optouts)
    ]
    manifest = run_dir / "public-pages.json"
    state = (
        json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {}
    )
    if state and state["set_id"] != study.set_id:
        raise PersonaError("the reference directory belongs to another study set")
    saved = state["pages"] if state.get("as_of") == day else {}
    urls = {url for _, _, url in targets}
    pages = {url: snapshot for url, snapshot in saved.items() if url in urls}
    # Why a page has no value today: the typed reason of the last failed read.
    failures = {
        url: reason
        for url, reason in (state.get("failures") or {}).items()
        if url in urls and state.get("as_of") == day
    }
    retryable = {
        url
        for url, failure in failures.items()
        if url in pages
        and pages[url] is None
        and page_capture.is_transient(failure.get("reason"))
    }
    state = {"set_id": study.set_id, "as_of": day, "pages": pages, "failures": failures}
    atomic_write_json(manifest, state)
    rows = []
    for subject, platform, url in targets:
        if url not in pages or url in retryable:
            if _utc_day() != day:
                continue
            # Checkpoint the attempt before reading. A restart keeps an interrupted
            # read unavailable for this day instead of fetching the page twice.
            retryable.discard(url)
            failures.pop(url, None)
            pages[url] = None
            atomic_write_json(manifest, state)
            # A transient failure is tried again while the observation day lasts.
            snapshot = read_with_retries(
                read_page, url, keep_going=lambda: _utc_day() == day
            )
            if isinstance(snapshot, PageFailure):
                failures[url] = snapshot.record()
                atomic_write_json(manifest, state)
                snapshot = None
            if snapshot is not None:
                pages[url] = asdict(snapshot)
                atomic_write_json(manifest, state)
        if page := pages[url]:
            if platform in {"youtube", "newsletter"}:
                primary, fallback = "subscribers", "followers"
            else:
                primary, fallback = "followers", "subscribers"
            count = page[primary] if page[primary] is not None else page[fallback]
            if count is not None:
                rows.append(
                    TruthValue(
                        subject,
                        f"{platform}.followers",
                        count,
                        day,
                        url,
                        "public_page",
                        page["content_sha256"],
                    )
                )
    return rows


def capture_truth(
    study: StudySet,
    run_dir: Path,
    *,
    max_usd: USD,
    x_request_max_usd: USD | None = None,
    transport: HttpTransport | None = None,
    resolver: CredentialResolver | None = None,
    read_page: Callable[[str], PageSnapshot | PageFailure | None] = capture_page,
) -> CaptureResult:
    x_bound = (
        _reservation_units(x_request_max_usd) if x_request_max_usd is not None else 0
    )
    ledger = StudyLedger(run_dir, max_usd=max_usd)
    day = _utc_day()
    ledger.bind("set_sha256", study_digest(study))
    ledger.bind("observation_date", day)
    ledger.bind("x_request_bound_units", str(x_bound))
    credentials = StudyCredentials(
        resolver if resolver is not None else CredentialResolver(),
        {"youtube", "github", "x"},
    )
    client = ReferenceClient(
        transport if transport is not None else UrllibTransport(follow_redirects=False),
        credentials,
        ledger,
        x_request_max_usd=x_request_max_usd,
        request_allowed=lambda: _utc_day() == day,
    )
    path = run_dir / "truth.jsonl"
    with (run_dir / ".truth.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Waits for host load end with the observation day.
        with load_gate.stop_when(lambda: _utc_day() != day):
            pages = _public_values(study, run_dir, day, read_page, credentials)
        first_party = []
        for org in study.target_orgs:
            for board in org.job_boards:
                if captured := client.job_board(board):
                    url, jobs = captured
                    first_party.append(
                        TruthValue(
                            org.id,
                            f"{board.provider}.jobs",
                            jobs,
                            day,
                            url,
                            "first_party",
                        )
                    )
        for creator in study.panel:
            for account in creator.accounts:
                if captured := client.followers(account):
                    url, count = captured
                    first_party.append(
                        TruthValue(
                            creator.id,
                            f"{account.platform}.followers",
                            count,
                            day,
                            url,
                            "first_party",
                        )
                    )
        # Publish observations from work started on this UTC day, including
        # requests already in flight at midnight.
        allowed = [
            row
            for row in first_party + pages
            if not credentials.contains_secret(asdict(row))
        ]
        _write_truth(path, allowed)
    return CaptureResult(path, len(first_party), len(pages), client.skipped_billable)
