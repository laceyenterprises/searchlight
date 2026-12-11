"""Verify topic claims, inventory their sources, and compare their stances."""

from __future__ import annotations

import hashlib
import os
import random
import re
import threading
from collections.abc import Collection
from fcntl import LOCK_EX, flock
from pathlib import Path
from urllib.parse import unquote, urlsplit

from ..insight import grade as ins
from ..insight.catalog import load_set_file
from ..insight.run import read_json, write_json
from ..state import default_state_root
from .artifacts import sha256
from .catalog import TopicError
from .guards import private_path
from .run import ModelCallLimit, _check_run_path

STANCE = (
    "Compare each pair of verified claim texts. Use conflict when they make "
    "incompatible assertions about the same subject under the same conditions, "
    "agree when they support the same assertion, and unrelated otherwise. "
    "Use only the claim texts and give one line explaining each label. "
    "Different numbered subject markers identify distinct subjects."
)
MAX_STANCE_PAIRS = 40
_LABELS = ("agree", "conflict", "unrelated")
_OFFICIAL_HOST = re.compile(
    r"(?:^|\.)(?:gov|mil|gov\.(?:au|br|gr|hk|ie|il|in|it|pl|sg|uk|za)"
    r"|state\.[a-z]{2}\.us|gouv\.fr|gc\.ca"
    r"|go\.jp|govt\.nz|europa\.eu|parliament\.uk|parliament\.scot|senedd\.wales"
    r"|parl\.ca|scc-csc\.ca)$"
)
_POLICY_PATH = re.compile(
    r"^/(?:legal/)?(?:terms(?:[-_]?(?:of[-_]?(?:use|service)|and[-_]?conditions))?"
    r"|tos|polic(?:y|ies)|privacy(?:[-_]?policy)?"
    r"|(?:cookie|content|data|refund|return|security)[-_]policy)(?:\.html?)?(?:/|$)",
    re.IGNORECASE,
)
_PUBLISHER_SUBDOMAINS = {
    "www",
    "legal",
    "policy",
    "policies",
    "privacy",
    "help",
    "support",
    "docs",
    "trust",
}
_NATIVE_VENDOR_ALIASES = {
    "Anthropic",
    "Claude",
    "Codex",
    "Gemini",
    "Google",
    "Grok",
    "OpenAI",
    "xAI",
}
_LINK = re.compile(
    r"(?:[a-z][a-z0-9+.-]*://|(?<!:)//)[^\s<>\"']+"
    r"|(?<![\w.-])(?:[\w-]+\.)+[a-z]{2,}(?::\d+)?(?:[/?#][^\s<>\"']*)?",
    re.IGNORECASE,
)


def resolve_topic_run(run: str, state_root: str | Path | None = None) -> Path:
    path = Path(run).expanduser()
    if not (path / "manifest.json").is_file() and path.name == run:
        root = Path(state_root or default_state_root()).expanduser().resolve()
        path = root / "topic" / "runs" / run
    if not (path / "manifest.json").is_file():
        raise TopicError(f"no topic run {run!r} at {path}")
    return path.absolute()


def _legacy_question_incomplete(run_dir: Path, qid: str) -> bool:
    grading = run_dir / "grading"
    try:
        for path in (run_dir / "cells" / qid).glob("*.json"):
            cell = read_json(path)
            if not isinstance(cell, dict):
                return True
            if cell.get("status") != "ok":
                continue
            extract = read_json(grading / "extract" / qid / path.name)
            if (
                not isinstance(extract, dict)
                or extract.get("question_id") != qid
                or extract.get("cell_sha") != ins._sha(cell)
            ):
                return True
        claims = ins.load_claims(run_dir, question_id=qid)
        if qid in claims:
            cluster = read_json(grading / "clusters" / f"{qid}.json")
            return (
                not isinstance(cluster, dict)
                or not isinstance(cluster.get("clusters"), list)
                or cluster.get("digest") != ins._cluster_digest(claims[qid])
            )
    except (OSError, ValueError, KeyError, TypeError):
        return True
    return False


def incomplete_questions(
    run_dir: Path,
    question_ids: Collection[str],
    *,
    invalid_as_incomplete: bool = False,
) -> set[str]:
    """Find questions whose grading cannot supply complete evidence."""
    grading = run_dir / "grading"
    try:
        completion = read_json(grading / "completion.json")
    except FileNotFoundError:
        if not (grading / "sources.json").is_file():
            return set()
        return {
            qid for qid in question_ids if _legacy_question_incomplete(run_dir, qid)
        }
    except (OSError, ValueError):
        completion = None
    ids = (
        completion.get("incomplete_questions") if isinstance(completion, dict) else None
    )
    if not isinstance(ids, list) or any(not isinstance(qid, str) for qid in ids):
        if invalid_as_incomplete:
            return set(question_ids)
        raise TopicError("invalid topic grading completion record; run sew topic grade")
    return set(ids).intersection(question_ids)


def _source_location(url: str) -> tuple[str, str]:
    try:
        parsed = urlsplit(url)
        return (parsed.hostname or "").rstrip("."), unquote(parsed.path)
    except ValueError:
        return "", ""


def source_tier(
    domain: str, path: str, questions: list[str], preferred: list[str]
) -> str:
    """Classify by hostname and, for first-party policies, the citing question."""
    if any(
        domain == d or domain.endswith(f".{d}")
        for d in (name.lower().rstrip(".") for name in preferred)
    ):
        return "preferred"
    if "." in domain and _OFFICIAL_HOST.search(domain):
        return "official"
    if not domain or not _POLICY_PATH.search(path):
        return "other"

    labels = domain.split(".")
    suffix_length = (
        2
        if len(labels) >= 3
        and len(labels[-1]) == 2
        and labels[-2] in {"co", "com", "org", "net"}
        else 1
    )
    publisher_index = len(labels) - suffix_length - 1
    if (
        publisher_index < 0
        or not set(labels[:publisher_index]) <= _PUBLISHER_SUBDOMAINS
    ):
        return "other"
    publisher = labels[publisher_index]
    # A question can name the publisher as a domain, a brand, or a spaced brand.
    brand = r"[\s-]+".join(map(re.escape, publisher.split("-")))
    parent = re.escape(".".join(labels[publisher_index:]))
    names = rf"(?<![\w.-])(?:{re.escape(domain)}|{parent}|{brand})(?![\w-]|\.\w)"
    return (
        "official"
        if any(re.search(names, q, re.IGNORECASE) for q in questions)
        else "other"
    )


def _source_inventory(gdir, claims, iset, preferred):
    citations = {}
    for qid, qclaims in claims.items():
        for claim in qclaims:
            if url := claim.get("url"):
                arms, qids = citations.setdefault(url, (set(), set()))
                arms.add(claim["arm_id"])
                qids.add(qid)

    sources = {}
    skipped = set()
    for url, (arms, qids) in citations.items():
        key = hashlib.sha256(url.encode()).hexdigest()[:20]
        page_path = gdir / "pages" / f"{key}.json"
        if not page_path.is_file():
            skipped.update(qids)
            continue
        page = read_json(page_path)
        domain, path = _source_location(url)
        sources[url] = {
            "domain": domain,
            "capture_status": page["status"],
            "capture_date": page.get("capture_date"),
            "arms": sorted(arms),
            "tier": source_tier(
                domain, path, [iset.question(qid)["text"] for qid in qids], preferred
            ),
        }
    return {"sources": sources, "questions_with_missing_captures": sorted(skipped)}


def _redact_stance_text(arm_ids, *, question=""):
    names = set(arm_ids) | set(ins.BRANDS) | _NATIVE_VENDOR_ALIASES
    names.update(a.split(".")[0] for a in arm_ids)
    names.update(brand for aliases in ins.BRANDS.values() for brand in aliases)
    alternatives = "|".join(map(re.escape, sorted(names, key=lambda n: (-len(n), n))))
    vendors = re.compile(rf"(?<![\w])(?:{alternatives})(?![\w])", re.IGNORECASE)

    # Keep distinct subjects named by the question while hiding vendor names.
    subjects = {
        name: f" [subject {index}] "
        for index, name in enumerate(
            dict.fromkeys(match.group().casefold() for match in vendors.finditer(question)), 1
        )
    }
    question_terms = {match.group().casefold() for match in _LINK.finditer(question)}

    def redact_link(match):
        term = match.group()
        if term.casefold() in question_terms and not any(char in term for char in "/:?#"):
            return term
        return " […] "

    def redact(text):
        return vendors.sub(
            lambda match: subjects.get(match.group().casefold(), " […] "),
            _LINK.sub(redact_link, text),
        )

    return redact


def _verified_texts(path, qid, claims, support, redact):
    if not path.is_file():
        return []
    verified = {c["id"]: c["text"] for c in claims if support.get((qid, c["id"])) == 1}
    findings = []
    for cluster in read_json(path)["clusters"]:
        texts = [verified[cid] for cid in cluster["members"] if cid in verified]
        if texts:
            representative = min(texts, key=lambda t: (-len(t), t))
            findings.append({"id": cluster["id"], "text": redact(representative)})
    return findings


def _stance(gdir, qid, findings, arm_ids, seed, judge, *, private):
    out = gdir / "stance" / f"{qid}.json"
    digest = ins._sha([STANCE, MAX_STANCE_PAIRS, seed, findings])
    if out.is_file() and read_json(out).get("digest") == digest:
        return
    pairs = ins.candidate_pairs(findings)[:MAX_STANCE_PAIRS]
    random.Random(f"{seed}:{qid}:stance").shuffle(pairs)
    labels = [f"p{n + 1}" for n in range(len(pairs))]
    payload = {
        "instructions": STANCE,
        "pairs": [
            {"p": label, "a": findings[i]["text"], "b": findings[j]["text"]}
            for label, (i, j, _) in zip(labels, pairs)
        ],
        "response_contract": {
            "stance": {
                label: {
                    "label": "<agree, conflict or unrelated>",
                    "reason": "<one line>",
                }
                for label in labels
            }
        },
    }

    def check(reply):
        findings_by_pair = []
        for key, (i, j, _) in zip(labels, pairs):
            verdict = reply["stance"][key]
            reason = verdict["reason"]
            if (
                verdict["label"] not in _LABELS
                or not isinstance(reason, str)
                or not reason.strip()
            ):
                raise ins.InsightError("stance requires a valid label and a non-empty reason")
            findings_by_pair.append(
                {
                    "a": findings[i]["id"],
                    "b": findings[j]["id"],
                    "label": verdict["label"],
                    "reason": " ".join(reason.split())[:400],
                }
            )
        return findings_by_pair

    results = []
    if pairs:
        ins.assert_blind(payload, arm_ids)
        results = ins._ask(judge, payload, check)
    write_json(
        out,
        {"question_id": qid, "seed": seed, "digest": digest, "pairs": results},
        private=private,
    )


def grade_topic_run(
    run_dir: Path,
    *,
    extractor,
    judge,
    extractor_model: str,
    capture=None,
    seed=None,
    workers=4,
    max_model_calls=None,
    state_root=None,
):
    """Grade a frozen topic run using its cumulative model-call counter."""
    root = Path(state_root or default_state_root()).expanduser().resolve()
    runs_root = root / "topic" / "runs"
    run_dir = run_dir.expanduser()
    if run_dir.name in {"", ".", ".."}:
        raise TopicError("topic grading requires a run under the configured state root")
    # Resolve aliases in the parent while keeping the run itself subject to NOFOLLOW.
    run_dir = run_dir.parent.resolve() / run_dir.name
    if not run_dir.is_relative_to(runs_root):
        raise TopicError(
            "topic grading requires a run under the configured state root; "
            "pass --state-root with the root used to create the run"
        )
    _check_run_path(run_dir, runs_root, "public")
    fd = os.open(run_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        flock(fd, LOCK_EX)
        manifest = read_json(run_dir / "manifest.json")
        topic = manifest.get("topic")
        if not topic:
            raise TopicError("grading requires a topic run")
        private = topic["visibility"] == "private"
        if private:
            _check_run_path(run_dir, runs_root, topic["visibility"])
        if extractor_model != manifest["extractor_model"]:
            raise TopicError("grade with the extractor model pinned by the topic run")
        path = Path(manifest["set_path"])
        if private:
            private_path(path)
        try:
            data = path.read_bytes()
        except OSError:
            raise TopicError("cannot read the topic run's frozen set") from None
        if sha256(data) != manifest["set_digest"]:
            raise TopicError("frozen set digest changed since the topic run")
        iset = load_set_file(path, data=data)
        for qid in manifest["questions"]:
            iset.question(qid)
        limit = (
            manifest["max_model_calls"] if max_model_calls is None else max_model_calls
        )
        if limit < 0:
            raise TopicError("--max-model-calls must be non-negative")
        count_path = run_dir / "model-calls.json"
        calls = read_json(count_path)["calls"] if count_path.is_file() else 0
        lock = threading.Lock()

        def count_call():
            nonlocal calls
            with lock:
                if calls >= limit:
                    raise ModelCallLimit(
                        f"topic grading reached --max-model-calls ({calls} used, limit {limit})"
                    )
                write_json(count_path, {"calls": calls + 1}, private=private)
                calls += 1

        started = calls
        gdir = run_dir / "grading"
        completion = gdir / "completion.json"

        def mark_in_progress():
            # Until the pass finishes, old grading artifacts may describe earlier inputs.
            write_json(
                completion,
                {"incomplete_questions": manifest["questions"]},
                private=private,
            )

        summary = ins.grade_run(
            run_dir,
            extractor=extractor,
            judge=judge,
            capture=capture,
            seed=seed,
            workers=workers,
            insight_set=iset,
            value_arms=False,
            before_grading=mark_in_progress,
            before_model_call=count_call,
            progress=None,
        )
        incomplete = set(summary["incomplete_questions"])
        claims = ins.load_claims(run_dir)
        sources = _source_inventory(gdir, claims, iset, manifest["sources"]["prefer"])
        write_json(gdir / "sources.json", sources, private=private)
        support = ins.supported_claims(run_dir, claims)
        arm_ids = sorted(manifest["profiles"])
        stance_model = None

        def judge_stance(payload):
            nonlocal stance_model
            if stance_model is None:
                stance_model = judge()
            count_call()
            return stance_model(payload)

        for qid in manifest["questions"]:
            if qid in incomplete:
                continue
            findings = _verified_texts(
                gdir / "clusters" / f"{qid}.json",
                qid,
                claims.get(qid, []),
                support,
                _redact_stance_text(arm_ids, question=iset.question(qid)["text"]),
            )
            try:
                _stance(
                    gdir, qid, findings, arm_ids, summary["seed"], judge_stance,
                    private=private,
                )
            except (ins.InsightError, ins.BlindingError) as exc:
                summary["errors"].append(f"stance/{qid}: {exc}")
                incomplete.add(qid)
        summary["incomplete_questions"] = sorted(incomplete)
        write_json(
            completion,
            {"incomplete_questions": summary["incomplete_questions"]},
            private=private,
        )
        return {
            **summary,
            "model_calls": calls - started,
            "model_calls_used": calls,
            "max_model_calls": limit,
        }
    except ModelCallLimit as exc:
        raise TopicError(str(exc)) from None
    finally:
        os.close(fd)
