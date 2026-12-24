"""Plan a fresh topic run from the verified evidence in earlier runs."""

import logging
import os
from contextlib import contextmanager
from datetime import UTC, date, datetime
from fcntl import LOCK_NB, LOCK_SH, flock
from pathlib import Path

from ..insight.run import read_json
from .artifacts import sha256, topic_bytes
from .brief import _evidence
from .catalog import TopicError
from .freeze import frozen_set_path, read_frozen_topic
from .grade import incomplete_questions
from .guards import private_path
from .history import brief_path, is_private, read_brief, read_manifest, read_previous_run
from .run import _plan_frozen_run

log = logging.getLogger(__name__)


def _topic_path(manifest, override):
    if override is not None:
        return Path(override).expanduser().absolute()
    if manifest.get("topic_path"):
        return Path(manifest["topic_path"])

    # Early topic manifests only recorded the sibling <name>.set.json.
    frozen = Path(manifest["set_path"])
    candidates = [
        frozen.with_name(frozen.name.removesuffix(".set.json") + extension)
        for extension in (".yaml", ".yml")
    ]
    existing = [path for path in candidates if path.is_file()]
    if len(existing) == 1:
        return existing[0]
    matches = [
        path
        for path in existing
        if sha256(topic_bytes(path)) == manifest["topic"]["digest"]
    ]
    if len(matches) == 1:
        return matches[0]
    raise TopicError("cannot locate the original topic file; pass --topic")


def _verified_sources(run_dir, manifest, ids):
    local = run_dir / "brief/brief.json"
    preferred = brief_path(run_dir, manifest)
    paths = (local,) if preferred == local else (preferred, local)
    for path in paths:
        if not path.is_file():
            continue
        try:
            brief = read_brief(path, manifest)
        except TopicError:
            # A cached brief may be damaged or a shared output may contain another run.
            continue
        by_question = {q["id"]: q["sources"] for q in brief["questions"]}
        if ids <= by_question.keys():
            return brief["sources"], {qid: by_question[qid] for qid in ids}
    try:
        sources, evidence = _evidence(run_dir, sorted(ids))
        return sources, {
            qid: {claim["url"] for claims in clusters.values() for claim in claims}
            for qid, (clusters, _) in evidence.items()
        }
    except (OSError, KeyError, ValueError):
        raise TopicError(
            f"refresh requires verified evidence for {manifest['run_id']}; "
            "run sew topic grade or use --all"
        ) from None


def _missing_captures(run_dir):
    try:
        inventory = read_json(run_dir / "grading/sources.json")
    except (OSError, ValueError):
        # Older runs may have only a brief, which can still supply dated evidence.
        return ()
    if not isinstance(inventory, dict):
        return ()
    ids = inventory.get("questions_with_missing_captures")
    if not isinstance(ids, list) or any(not isinstance(qid, str) for qid in ids):
        return ()
    return ids


@contextmanager
def _lock_evidence(run_dir, run_id):
    fd = os.open(run_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            flock(fd, LOCK_SH | LOCK_NB)
        except BlockingIOError:
            raise TopicError(f"{run_id} is in use; retry refresh after it finishes") from None
        yield
    finally:
        os.close(fd)


def _stale_questions(run_dir, manifest, frozen, freshness_days, today):
    # A null publication window still uses the topic default for capture age.
    remaining = {
        q["id"]: q.get("freshness_days") or freshness_days for q in frozen.questions
    }
    stale = []
    seen = set()
    while remaining:
        run_id = manifest["run_id"]
        if run_id in seen:
            raise TopicError("cycle in topic refresh history")
        seen.add(run_id)
        ids = remaining.keys() & set(manifest["questions"])
        if ids:
            with _lock_evidence(run_dir, run_id):
                ungraded = incomplete_questions(run_dir, ids, invalid_as_incomplete=True)
                incomplete = ids.intersection(_missing_captures(run_dir)) | ungraded
                if ids - incomplete:
                    sources, by_question = _verified_sources(
                        run_dir, manifest, ids - incomplete
                    )
                else:
                    by_question = {}
            if ungraded:
                log.warning(
                    "Refresh selected %s from %s because grading is incomplete. "
                    "Rerun sew topic grade on that run first to reuse its search results.",
                    ", ".join(sorted(ungraded)),
                    run_id,
                )
            stale.extend(sorted(incomplete))
            for qid in incomplete:
                del remaining[qid]
            for qid, urls in by_question.items():
                captures = [sources[url]["capture_date"] for url in urls]
                try:
                    oldest = min(
                        (date.fromisoformat(d) for d in captures if d), default=None
                    )
                except (TypeError, ValueError):
                    raise TopicError(
                        "invalid capture date in verified topic evidence"
                    ) from None
                if oldest is not None and (today - oldest).days > remaining[qid]:
                    stale.append(qid)
                del remaining[qid]
        # A partial refresh omits fresh questions. Use their latest evidence in
        # this lineage so they can become stale on a subsequent refresh.
        if not manifest.get("previous_run") or not remaining:
            break
        run_dir, manifest = read_previous_run(run_dir, manifest)
    return stale


def plan_topic_refresh(
    run_dir,
    *,
    all_questions=False,
    topic_path=None,
    state_root=None,
    profile_dir=None,
    today=None,
    overlay_digest=None,
):
    """Return a run plan, or None when the topic has no stale questions."""
    run_dir = Path(run_dir).resolve()
    manifest = read_manifest(run_dir)
    path = _topic_path(manifest, topic_path)
    if is_private(manifest):
        private_path(path)
        private_path(frozen_set_path(path))
    topic, frozen, set_digest = read_frozen_topic(path)
    if (
        topic.topic != manifest["topic"]["id"]
        or frozen.raw.get("topic_id") != topic.topic
    ):
        raise TopicError("refresh requires the same topic id as the previous run")
    if is_private(manifest) and topic.visibility != "private":
        raise TopicError("refresh of a private run requires a private topic")

    today = today or datetime.now(UTC).date()
    questions = None
    if not all_questions:
        questions = _stale_questions(
            run_dir, manifest, frozen, topic.defaults.freshness_days, today
        )
        if not questions:
            return None
    if state_root is None and run_dir.parent.parts[-2:] == ("topic", "runs"):
        state_root = run_dir.parents[2]
    cap = manifest["max_usd"]
    if topic.max_usd is not None:
        cap = min(cap, topic.max_usd)
    same_topic = frozen.raw["topic_digest"] == manifest["topic"]["digest"]
    if overlay_digest is None and same_topic:
        overlay_digest = manifest.get("overlay_digest")
    return _plan_frozen_run(
        path,
        topic,
        frozen,
        set_digest,
        extractor_model=manifest["extractor_model"],
        questions=questions,
        max_usd=cap,
        max_model_calls=manifest["max_model_calls"],
        arms=manifest["arms"] if same_topic else None,
        state_root=state_root,
        profile_dir=profile_dir,
        lineage={
            "previous_run": manifest["run_id"],
            "previous_run_dir": str(run_dir),
        },
        today=today,
        overlay_digest=overlay_digest,
    )
