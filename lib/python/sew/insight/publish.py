"""Package a graded insight run as a shareable study under ``reports/<yyyy-mm-dd>-<slug>/``.

The bundle follows the 2026-09 head-to-head precedent: the report (summary.json,
REPORT.md, dashboard.html), the question set, the frozen profiles, generated
methodology and reproduction notes, and sanitized data.

Sanitizing keeps claims, URLs, verdicts, values, digests and clipping metadata.
It drops result text, full page text and full vendor answer
bodies: captured pages are never copied, a cell's raw response becomes a
``local_only`` stub, and every link to a dropped file reads ``local-only:``.
Credentials were never written in the first place; headers keep their slots.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Mapping
from fcntl import LOCK_EX, flock
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from ..catalog import module_root
from ..harnesses import claude_code, codex
from .accounts import REASONS, account_method_lines
from .catalog import SET_DIR, InsightError, Profile, load_set, parse_profile
from .grade import EXTRACT_V1, RAW_REPLIES, claim_urls, extract_matches_cell, load_claims
from .receipts import is_stub, is_truncated_receipt, load_response, read_cell
from .report import LOCAL_ONLY, _method_versions_line, score, write_bundle
from .run import (
    RUN_VERSION,
    _exchange_receipt,
    _normalized,
    _text,
    read_json,
    write_json,
)

SLUG = re.compile(r"\d{4}-\d{2}-\d{2}-[a-z0-9][a-z0-9-]{1,60}")
COPIED = ("manifest.json", "ledger.json", "query-writer", "grading/grading.json", "grading/extract",
          "grading/clusters", "grading/verify", "grading/judge", "cells")
LOCAL_ONLY_GRADING = frozenset({"pages", RAW_REPLIES})


def _text_sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sanitize_cell(
    cell: Mapping[str, Any], profile: Profile | None = None
) -> dict[str, Any]:
    out = dict(cell)
    if isinstance(exchange := out.pop("exchange", None), Mapping):
        out["exchange"] = _exchange_receipt(exchange)
    if out.get("error_class") == "writer_invalid":
        out.pop("error", None)
    if out.get("error_class") in {"harness_failed", "harness_timeout"}:
        out.pop("detail", None)
    if "harness_events" in out:
        out["harness_event_count"] = len(out.pop("harness_events"))
    items = cell.get("items") or []
    delivered = {}
    stored = cell.get("response")
    raw = stored
    if profile is not None and any(
        (i.get("chars_delivered") or 0) > len(i.get("text") or "") for i in items
    ):
        # The run stores a clipped item and, when available, its full raw
        # response. Replay the same normalization and longest-duplicate rule.
        raw = load_response(cell)
        if raw is not None and not (isinstance(raw, Mapping) and "_truncated" in raw):
            for row in _normalized(profile, raw):
                url = str(row.get("url") or row.get("link") or "")
                text = _text(row)
                if len(text) > len(delivered.get(url, "")):
                    delivered[url] = text
    if "response" in out:
        # Responses stay local, and so do their sidecars; only the size is published.
        out["response"] = {
            "local_only": True,
            "chars": stored["chars"]
            if is_stub(stored)
            else len(stored if isinstance(stored, str) else json.dumps(stored, default=str)),
            # Replay must keep rejecting a legacy answer whose receipt was cut.
            **({"truncated_receipt": True} if is_truncated_receipt(stored) else {}),
        }
    out["items"] = []
    for item in items:
        text = item.get("text") or ""
        count = item.get("chars_delivered")
        if count is None:
            count = len(text)
        clip = count > len(text)
        full = delivered.get(item.get("url")) if clip else text
        view = {
            k: item[k] for k in ("url", "title", "published", "post_step") if k in item
        }
        view.update(
            sha256=_text_sha(full)
            if full is not None and len(full) == count and full.startswith(text)
            else None,
            sha256_kept=_text_sha(text),
            chars_delivered=count,
            chars_kept=len(text),
            clip=clip,
        )
        if page := item.get("page_text"):
            page_chars = item.get("page_chars_delivered", len(page))
            view.update(
                page_sha256_kept=_text_sha(page),
                page_chars_delivered=page_chars,
                page_chars_kept=len(page),
                page_clip=page_chars > len(page),
            )
        out["items"].append(view)
    return out


def _local_only(path: Path) -> bool:
    parts = path.parts
    if parts[:2] == ("grading", "extract"):
        return parts[3:4] == (RAW_REPLIES,)
    return len(parts) > 1 and parts[0] == "grading" and parts[1] in LOCAL_ONLY_GRADING


def _public_resolved_url(url: str | None) -> str | None:
    if not url:
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme in ("http", "https") and parts.hostname and "@" not in parts.netloc:
            return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except ValueError:
        pass
    return None


def _public_evidence(record: Mapping[str, Any]) -> dict[str, Any]:
    public = dict(record)
    if "resolved_url" in public:
        public["resolved_url"] = _public_resolved_url(public["resolved_url"])
    return public


def relink(value: Any) -> Any:
    """Report links (``../X``) become bundle links (``data/X``), or ``local-only:X``."""
    if isinstance(value, str) and value.startswith("../"):
        target = value[3:]
        kept = any(target == c or target.startswith(c + "/") for c in COPIED)
        return (
            f"data/{target}"
            if kept and not _local_only(Path(target))
            else f"{LOCAL_ONLY}{target}"
        )
    if isinstance(value, Mapping):
        return {
            k: v if k in ("text", "quote", "resolved_url") else relink(v)
            for k, v in _public_evidence(value).items()
            if k != "resolved_url" or v
        }
    if isinstance(value, list):
        return [relink(v) for v in value]
    return value


class _PublicAccounts:
    def __init__(self, method):
        self.labels = {}
        for entry in method.get("request_identity_history", ()):
            self._history_entry(entry)
        self.redact(method.get("requests"))

    def _label(self, provider):
        return self.labels.setdefault(provider, f"account-{len(self.labels) + 1}")

    def _history_entry(self, entry):
        before = self.redact(entry.get("requests"))
        after = entry.get("replaced_by")
        return {
            **entry,
            "pool": "POOL_ROLE" if entry.get("pool") else entry.get("pool"),
            "requests": before,
            "replaced_by": self._label(after)
            if isinstance(after, str)
            else self.redact(after),
            "reason": REASONS.get(
                entry.get("trigger"), "A broker account change was recorded."
            ),
            "operator_decision": None,
        }

    def redact(self, doc):
        if isinstance(doc, list):
            return [self.redact(row) for row in doc]
        if not isinstance(doc, Mapping):
            return doc
        public = {}
        for key, value in doc.items():
            if key in ("broker_provider", "claude_broker_provider") and isinstance(
                value, str
            ):
                public[key] = self._label(value)
            elif key == "pool" and isinstance(value, str) and value:
                public[key] = "POOL_ROLE"
            elif (
                key == "provider"
                and isinstance(value, str)
                and (doc.get("source") == "broker" or {"role", "account"} <= doc.keys())
            ):
                public[key] = self._label(value)
            elif key == "claude_calls_by_provider" and isinstance(value, Mapping):
                public[key] = {
                    self._label(provider): count for provider, count in value.items()
                }
            elif key == "request_identity_history":
                public[key] = [self._history_entry(entry) for entry in value]
            else:
                public[key] = self.redact(value)
        return public


def _methodology(
    summary: Mapping[str, Any], manifest: Mapping[str, Any], method: Mapping[str, Any]
) -> str:
    run, s = summary["run"], summary["set"]
    lines = [
        f"# Methodology: {s['title']} ({run['run_date']})",
        "",
        "This study ran the Searchlight insight bench (INS). Every question in the set went to every arm "
        "on the same day, with each vendor's request frozen in a profile taken from that vendor's own "
        "documentation. One fixed extractor model turned each arm's returned content into atomic claims; "
        "claims were pooled and clustered per question; each claim was checked on the page it cites; and "
        "a blind judge valued the verified clusters 0-3 against the reader context. The bench's README "
        "and provider best-practices page are `docs/insight-bench/` in the Searchlight repository.",
        "",
        "## Scoring",
        "",
        "- **Strict credit.** An arm earns a cluster only when one of its own claims there is supported by "
        "the page that claim cites.",
        "- **Insight** is an earned cluster valued 1-3 (3 decision-changing, 2 new design detail, "
        "1 corroborating); **unique** means exactly one arm earned it.",
        "- **Headroom.** Each question reports the union of distinct verified insights and each arm's "
        "share of that union.",
        "- **Citation outcomes.** Uncited is a share of all claims. Unsupported is a share of claims "
        "judged on their cited pages. Unverifiable is the share of cited claims whose captures failed. "
        "Answer cells explicitly marked as having no citations are counted separately.",
        "- **Intervals.** Counts carry 95% question-bootstrap intervals and the citation rates carry Wilson "
        "intervals. The leader is compared with each arm by an exact sign test with Holm adjustment.",
        "",
        "## Grading",
        "",
        f"- Extractor: {run['extractor']}; judge: {run['judge']}; blinding seed {run['seed']}.",
        f"- {_method_versions_line(summary['method_versions'])}",
        f"- Extraction mode: `{method.get('extract_mode', 'per-cell')}`.",
        *account_method_lines(run.get("grading_accounts")),
        "- PDF capture uses the optional `pdf` extra. Block, consent, login and near-empty pages "
        "(fewer than 500 characters of main text) are recorded as capture failures.",
        "- Google grounding links are captured during grading. The grading record warns after seven "
        "days and keeps the final URL when available.",
        "- Claim-pair candidates use lexical overlap, rare terms and shared numbers. Candidate and "
        "judged counts record any truncation at the grading call limit.",
        "- Grading spend uses reported extractor and judge tokens and the configured model prices. "
        "Missing receipts or prices leave the total unknown.",
        "- Judging payloads carried no arm labels, the value judge saw clusters in a seeded shuffle "
        "without URLs, and tested vendors' brand names were redacted from findings.",
        "",
        "## Arms",
        "",
        "| Arm | Kind | Profile sha256 | Unverified fields |",
        "| --- | --- | --- | ---: |",
    ]
    for arm in summary["arms"]:
        kind = "imported" if arm["imported"] else arm["kind"]
        lines.append(f"| {arm['arm_id']} | {kind} | `{arm['profile_sha256'][:16]}` | {len(arm['unverified'])} |")
    lines += ["", "Profiles are in [profiles/](profiles/_shared.json) and the question set in "
              f"[set/](set/{s['set_id']}.json).", "", "## Caveats", ""] + [f"- {c}" for c in summary["caveats"]]
    lines += [
        "",
        "## Published data",
        "",
        "`data/` holds the run manifest, the spend ledger, the shared query-writer output, every cell's "
        "request and metadata, and grading files for claims, clusters, verdicts and values. "
        "Items record delivered and kept character counts, clipping and text hashes where available. "
        "Claims record source indices, short quotes and quote matches when available, verdicts and "
        "capture statuses. Raw vendor responses, raw extractor replies, result text "
        "and captured pages stay local. Links to them read *local only*.",
    ]
    return "\n".join(lines) + "\n"


def _reproduce(
    summary: Mapping[str, Any],
    manifest: Mapping[str, Any],
    *,
    method: Mapping[str, Any] | None = None,
) -> str:
    run, s = summary["run"], summary["set"]
    own = [a["arm_id"] for a in summary["arms"] if not a["imported"]]
    run_flags = ""
    if frozen := manifest.get("baseline"):
        own = [arm for arm in own if arm not in frozen]
        run_flags = " --baseline-profile-dir config/insight/profiles@2026-11"
    native_auth = {
        entry.get("harness_auth")
        for entry in manifest["profiles"].values()
        if entry.get("profile", {}).get("harness") in (claude_code.SPEC.id, codex.SPEC.id)
    }
    if len(native_auth) == 1 and (mode := next(iter(native_auth))):
        run_flags += f" --harness-auth {mode}"
    retrieval_model = manifest.get("extractor_model") or "MODEL_ID"
    model = retrieval_model
    judge = (run.get("judge") or {}).get("model") or "MODEL_ID"
    method = method or {}
    requests = method.get("requests", {})
    identities = list(requests.values()) or [run.get("judge") or {}]
    claude = next(
        (
            identity
            for identity in identities
            if identity.get("broker_provider")
            and identity.get("harness") != codex.SPEC.id
        ),
        {},
    )
    codex_provider = next(
        (
            identity["broker_provider"]
            for identity in identities
            if identity.get("broker_provider")
            and identity.get("harness") == codex.SPEC.id
        ),
        None,
    )
    descriptor = claude or run.get("judge") or {}
    auth_flags = ""
    claude_provider = descriptor.get("broker_provider")
    if descriptor.get("auth_source") in ("account", "broker"):
        auth_flags += f" --harness-auth {descriptor['auth_source']}"
    if descriptor.get("pool"):
        auth_flags += " --claude-token-pool POOL_ROLE"
    elif (
        descriptor.get("auth_source") == "broker"
        and descriptor.get("broker_provider")
        and (descriptor.get("harness") != codex.SPEC.id)
    ):
        auth_flags += (
            " --claude-broker-provider "
            + (
                "BROKER_PROVIDER"
                if re.fullmatch(r"account-\d+", claude_provider)
                else shlex.quote(claude_provider)
            )
        )
    if codex_provider:
        codex_flag = (
            "CODEX_PROVIDER"
            if re.fullmatch(r"account-\d+", codex_provider)
            else shlex.quote(codex_provider)
        )
        auth_flags += f" --codex-broker-provider {codex_flag}"
    harness_flags = "".join(
        f" --{role}-harness codex"
        for role in ("extractor", "judge")
        if (requests.get(role) or run.get(role) or {}).get("harness") == codex.SPEC.id
    )
    if descriptor.get("pool") or codex_provider:
        model = (requests.get("extractor") or {}).get("model") or model
        judge = (requests.get("judge") or {}).get("model") or judge
    method_flags = (
        f" --extraction {shlex.quote(method.get('extraction_version', EXTRACT_V1))}"
        f" --extract-mode {shlex.quote(method.get('extract_mode', 'per-cell'))}"
    )
    lines = [f"# Reproduce: {s['title']}", "",
             "A new live run evaluates the method again: the web, the vendors' indexes and the models change, "
             "so its numbers will differ. These are the inputs and commands this run used.", "",
             "| Input | sha256 |", "| --- | --- |", f"| question set `{s['set_id']}` | `{run['set_sha256']}` |",
             f"| shared templates `_shared.json` | `{run.get('shared_sha256')}` |"]
    lines += [f"| profile `{a['arm_id']}` | `{a['profile_sha256']}` |" for a in summary["arms"]]
    lines += [
        "",
        "```sh",
        f"sew insight run --set {s['set_id']} --arms {','.join(own)} --extractor-model {retrieval_model}{run_flags} \\",
        f"  --max-usd {summary['spend'].get('max_usd') or 'N'} --dry-run   # then again with SEW_HARNESS_LIVE=1",
    ]
    for i in summary["imported"]:
        lines.append(f"sew insight import --run RUN --arm {i['arm_id']} --claims CLAIMS.jsonl "
                     f"--label {json.dumps(i['label'])} --note {json.dumps(i['note'] or '')}")
    lines += [
        f"SEW_HARNESS_LIVE=1 sew insight grade --run RUN --extractor-model {shlex.quote(model)}"
        f" --judge-model {shlex.quote(judge)}{harness_flags}{auth_flags}{method_flags}",
        "sew insight report --run RUN",
        "sew insight publish --run RUN --to reports/YYYY-MM-DD-SLUG/",
        "```",
        "",
        "Keys come from `SEW_*_API_KEY` variables or `*_API_KEY_REF` references; none are stored here.",
    ]
    if descriptor.get("pool"):
        lines.append(
            "Replace `POOL_ROLE` with a broker token pool role available on your host."
        )
    if re.fullmatch(r"account-\d+", codex_provider or "") or (
        not descriptor.get("pool")
        and re.fullmatch(r"account-\d+", descriptor.get("broker_provider") or "")
    ):
        lines.append(
            "Replace `BROKER_PROVIDER` or `CODEX_PROVIDER`, as applicable, with a broker provider available on your host."
        )
    return "\n".join(lines) + "\n"


INDEX_ENTRY = re.compile(r"- (?:<picture>.*?</picture> )?\[")  # an index line, with or without its glyph


def _index_glyph(index: Path, glyph: str) -> str:
    """The glyph that starts an index line, when this repository has the README art (docs/readme/), else nothing."""
    if not (index.parent.parent / "docs" / "readme" / f"glyph-{glyph}-light.svg").is_file():
        return ""
    return (f'<picture><source media="(prefers-color-scheme: dark)" srcset="../docs/readme/glyph-{glyph}-dark.svg">'
            f'<img src="../docs/readme/glyph-{glyph}-light.svg" width="20" height="20" alt=""></picture> ')


def _link_from_index(index: Path, to: Path, summary: Mapping[str, Any]) -> None:
    if not index.is_file():
        return
    text = index.read_text(encoding="utf-8")
    if f"({to.name}/REPORT.md)" in text:
        return
    line = (f"- {_index_glyph(index, 'study')}[{summary['set']['title']}]({to.name}/REPORT.md): an INS insight bake-off, "
            f"{len(summary['arms'])} arms x {summary['set']['questions']} questions on {summary['run']['run_date']}, "
            f"graded blind and verified on each claim's own page; [interactive dashboard]({to.name}/dashboard.html).")
    rows = text.split("\n")
    last = max((i for i, r in enumerate(rows) if INDEX_ENTRY.match(r)), default=len(rows) - 1)
    rows.insert(last + 1, line)
    index.write_text("\n".join(rows), encoding="utf-8")


def publish(run_dir: Path, to: Path, *, set_root: Path | None = None) -> dict[str, Any]:
    if not SLUG.fullmatch(to.name) or to.parent.name != "reports":
        raise InsightError(f"publish to reports/<yyyy-mm-dd>-<slug>/, not {to}")
    manifest = read_json(run_dir / "manifest.json")
    if "private" in (
        manifest.get("visibility"),
        (manifest.get("topic") or {}).get("visibility"),
    ):
        raise InsightError("private topic runs cannot be published")
    to.parent.mkdir(parents=True, exist_ok=True)
    lock = os.open(to.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        flock(lock, LOCK_EX)
        if to.is_symlink() or (to.exists() and not to.is_dir()):
            raise InsightError(f"{to} exists and is not an insight bundle; refusing to overwrite it")
        if to.exists() and any(to.iterdir()):
            previous = to / "summary.json"
            if not (previous.is_file() and read_json(previous).get("schema") == "sew-insight-summary"):
                raise InsightError(f"{to} exists and is not an insight bundle; refusing to overwrite it")
        with TemporaryDirectory(prefix=f".{to.name}-stage-", dir=to.parent) as temp:
            stage = Path(temp) / to.name
            paths, summary = _stage_bundle(run_dir, stage, manifest, set_root)
            backup_dir = Path(mkdtemp(prefix=f".{to.name}-backup-", dir=to.parent)) if to.exists() else None
            backup = backup_dir / to.name if backup_dir else None
            installed = False
            try:
                if backup is not None:
                    to.rename(backup)
                stage.rename(to)
                installed = True
                site = rebuild_site(to.parent.parent)
                _link_from_index(to.parent / "README.md", to, summary)
            except BaseException:
                if installed:
                    to.rename(stage)
                if backup is not None and backup.exists():
                    backup.rename(to)
                if backup_dir is not None:
                    backup_dir.rmdir()
                raise
            if backup_dir is not None:
                shutil.rmtree(backup_dir)
        return {
            **{name: str(to / Path(path).name) for name, path in paths.items()},
            "bundle": str(to),
            "files": sum(1 for path in to.rglob("*") if path.is_file()),
            "site": site,
        }
    finally:
        os.close(lock)


def _stage_bundle(
    run_dir: Path, to: Path, manifest: Mapping[str, Any], set_root: Path | None,
) -> tuple[dict[str, str], dict[str, Any]]:
    iset = load_set(manifest["set_id"], set_root)
    if iset.sha256 != manifest["set_sha256"]:
        raise InsightError(f"set {iset.set_id} changed since the run; publish from the run's version")
    method = read_json(run_dir / "grading" / "grading.json")
    accounts = _PublicAccounts(method)
    method = accounts.redact(method)
    summary = relink(accounts.redact(score(run_dir, set_root=set_root)))
    profiles = {
        arm: parse_profile(entry["profile"], arm)
        for arm, entry in manifest["profiles"].items()
        if entry.get("profile") and not entry.get("imported")
    }
    claim_metadata = {
        (q["id"], claim["id"]): {
            k: claim[k]
            for k in ("source_index", "verdict", "capture_status", "resolved_url")
            if k in claim
        }
        for q in summary["questions"]
        for cluster in q["clusters"]
        for claim in cluster["claims"]
    }
    audited = manifest.get("version") == RUN_VERSION and not manifest.get("topic")
    local_cells = {
        (doc["question_id"], doc["arm_id"]): doc
        for doc in (read_cell(path) for path in sorted((run_dir / "cells").glob("*/*.json")))
    }
    urls = claim_urls(load_claims(run_dir, current_cells=local_cells if audited else None))
    data = to / "data"
    for name in COPIED:
        source = run_dir / name
        files = [source] if source.is_file() else sorted(source.rglob("*.json")) if source.is_dir() else []
        for path in files:
            relative = path.relative_to(run_dir)
            if _local_only(relative):
                continue
            if name == "grading/extract" and len(relative.parts) != 4:
                continue  # Nested raw extractor replies stay local.
            doc = read_cell(path) if name == "cells" else read_json(path)
            if name == "query-writer" and "dropped" in doc:
                doc["dropped"] = [
                    {key: drop[key] for key in ("field", "index", "reason")}
                    for drop in doc["dropped"]
                ]
            if name == "cells":
                doc = sanitize_cell(doc, profiles.get(doc["arm_id"]))
            if name == "grading/verify" and doc.get("url") not in urls:
                continue
            if name == "grading/extract":
                qid, arm = doc["question_id"], doc["arm_id"]
                if audited and not extract_matches_cell(doc, local_cells.get((qid, arm), {})):
                    continue  # The report rejects it, so the bundle must not restore it.
                doc["claims"] = [
                    _public_evidence({**claim, **claim_metadata.get((qid, f"{arm}#{n}"), {})})
                    for n, claim in enumerate(doc["claims"], 1)
                ]
            write_json(
                data / relative,
                accounts.redact(
                    _public_evidence(doc) if name == "grading/verify" else doc
                ),
            )
    (to / "set").mkdir(parents=True)
    shutil.copy((set_root or module_root()) / SET_DIR / f"{iset.set_id}.json", to / "set")
    for arm, entry in manifest["profiles"].items():
        doc = {k: v for k, v in entry.items() if k not in ("profile",)} if entry.get("imported") else entry["profile"]
        write_json(to / "profiles" / f"{arm}.json", accounts.redact(doc))
    if manifest.get("shared"):
        write_json(
            to / "profiles" / "_shared.json", accounts.redact(manifest["shared"])
        )
    paths = write_bundle(to, summary)
    (to / "methodology.md").write_text(
        _methodology(summary, manifest, method), encoding="utf-8"
    )
    (to / "reproduce.md").write_text(
        _reproduce(summary, manifest, method=method), encoding="utf-8"
    )
    return paths, summary


def rebuild_site(repo: Path) -> str:
    """Regenerate the repository's site/ so the study lands on the site in the same commit as its bundle.

    The site generator discovers every study under reports/ by its summary schema; nothing is edited by hand. A
    checkout without the generator (a bundle published elsewhere) is left alone."""
    builder = repo / "scripts" / "build_site.py"
    if not builder.is_file():
        return "skipped: no scripts/build_site.py"
    done = subprocess.run([sys.executable, str(builder)], cwd=repo, capture_output=True, text=True, check=False)
    if done.returncode:
        raise InsightError(f"site build failed after publishing: {(done.stderr or done.stdout).strip()[-400:]}")
    return "rebuilt site/"
