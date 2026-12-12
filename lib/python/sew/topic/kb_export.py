"""Export a verified topic brief as local, provenance-tagged Markdown pages."""

import json
import os
from collections import Counter
from contextlib import contextmanager
from fcntl import LOCK_EX, LOCK_SH, flock
from pathlib import Path
from stat import S_IMODE, S_ISREG

from ..insight.run import read_json
from ..state import default_state_root
from .artifacts import artifact_destinations, write_artifacts
from .brief_render import _md, _md_link
from .catalog import _CLUSTER_ID, _TOPIC_ID, TopicError
from .citations import MARKER, CitationError, split_cited_sentence
from .diff import compare_briefs
from .grade import incomplete_questions
from .guards import private_path
from .history import load_brief
from .kb_merge import merge_page
from .kb_schema import frontmatter_fields, load_kb_schema

_BRIEF = Path("brief/brief.json")
_VERSION = 1
_QUESTION_FIELDS = set(
    "id question cluster generated strength answer gaps for_an_expert "
    "unanswered_reason attempts citations sources conflicts".split()
)


def _no_symlinks(path):
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise TopicError(f"private KB export refuses symbolic links at {path}")


@contextmanager
def _lock(directory, mode):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        flock(fd, mode)
        yield
    finally:
        os.close(fd)


def _read_run(run_dir):
    brief, digest = load_brief(run_dir / _BRIEF)
    grading = run_dir / "grading"
    if brief["visibility"] == "private":
        private_path(run_dir)
        for path in (
            run_dir / _BRIEF,
            grading / "sources.json",
            grading / "completion.json",
        ):
            _no_symlinks(path)
    if incomplete := incomplete_questions(
        run_dir, [q["id"] for q in brief["questions"]]
    ):
        raise TopicError(
            f"topic grading is incomplete for {', '.join(sorted(incomplete))}. Run sew topic grade"
        )
    try:
        inventory = read_json(grading / "sources.json")["sources"]
        if not isinstance(inventory, dict) or any(
            not isinstance(inventory[url], dict)
            or any(inventory[url][key] != value for key, value in source.items())
            for url, source in brief["sources"].items()
        ):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise TopicError(
            "topic source inventory is missing or inconsistent with the brief"
        ) from None
    if "arms_count" not in brief:
        arms = {
            arm
            for source in inventory.values()
            if isinstance(source, dict) and isinstance(source.get("arms"), list)
            for arm in source["arms"]
            if isinstance(arm, str)
        }
        count = len(arms)
        suffix = " recorded in the source inventory"
    else:
        count, suffix = brief["arms_count"], ""
    return brief, digest, f"{count} {'arm' if count == 1 else 'arms'}{suffix}"


def _tags(urls, sources, template):
    tags = set()
    for url in urls:
        source = sources[url]
        tags.add(
            template.format(
                domain=_md(source["domain"] or "unknown domain"),
                captured_on=_md(source["capture_date"] or "date unknown"),
                tier=source["tier"],
                url=_md(url),
            )
        )
    return " ".join(sorted(tags))


def _text(value):
    return _md(MARKER.sub("", value))


def _question(question, sources, template):
    citations = question["citations"]
    available = set(question["sources"])
    if any(not urls or not set(urls) <= available for urls in citations.values()):
        raise TopicError("invalid citation sources in topic brief")
    lines = [
        f"### {_text(question['question'])}",
        "",
        f"**Strength** {_md(question['strength'])}",
    ]
    if question["strength"] == "unanswered":
        lines += ["", _text(question["unanswered_reason"] or "No reason recorded.")]
    else:
        for sentence in question["answer"]:
            try:
                text, ids, punctuation = split_cited_sentence(sentence)
            except CitationError as exc:
                raise TopicError(
                    f"invalid answer sentence in topic brief. {exc}"
                ) from None
            if not set(ids) <= citations.keys():
                raise TopicError(
                    "answer sentence has unresolved citations in topic brief"
                )
            tags = _tags(
                (url for key in ids for url in citations[key]), sources, template
            )
            lines += ["", f"{_md(text + punctuation)} {tags}"]
    for label, items in (
        ("Gaps", question["gaps"]),
        ("For an expert", question["for_an_expert"]),
    ):
        lines += [
            "",
            f"**{label}**",
            "",
            *([f"- {_text(item)}" for item in items] or ["None recorded."]),
        ]
    if question["conflicts"]:
        lines += ["", "**Conflicts**", ""]
        for pair in question["conflicts"]:
            sides = [
                _tags(citations[pair[key]], sources, template) for key in ("a", "b")
            ]
            lines.append(f"- {' ↔ '.join(sides)} · {_text(pair['reason'])}")
    for key in sorted(question.keys() - _QUESTION_FIELDS):
        value = question[key]
        if not isinstance(value, str):
            value = json.dumps(value, sort_keys=True, ensure_ascii=False)
        label = _md(key.replace("_", " ").capitalize())
        lines += ["", f"**{label}** {_text(value)}"]
    return "\n".join(lines)


def _sources_table(urls, sources):
    lines = [
        "",
        "",
        "## Sources",
        "",
        "| Domain | Tier | Capture date | URL |",
        "| --- | --- | --- | --- |",
    ]
    for url in sorted(urls):
        source = sources[url]
        values = [
            _md(source["domain"] or "unknown domain"),
            source["tier"],
            _md(source["capture_date"] or "date unknown"),
            _md_link(_md(url), url),
        ]
        lines.append("| " + " | ".join(values) + " |")
    return "\n".join(lines)


def _index(brief, arms, links):
    counts = Counter(q["strength"] for q in brief["questions"])
    strength = ", ".join(f"{_md(label)} {counts[label]}" for label in sorted(counts))
    method = (
        f"Method · {arms}, extractor {_md(brief['extractor_model'])}, "
        f"judge {_md(brief['judge_model'])}. Every sentence cites a claim verified on its page."
    )
    return "\n\n".join(
        [
            f"# {_md(brief['title'])}",
            f"Run `{_md(brief['run_id'])}` · {brief['run_date']}",
            f"**Strength counts** {strength or 'No questions'}",
            method,
            _text(brief["limits"]),
            "## Clusters\n\n" + "\n".join(links),
        ]
    )


def _changes(older, brief, cluster, index):
    heading = "\n\n## Changed since the last export\n\n"
    if older is None:
        return heading + "Previous run is unavailable."
    questions = {
        q["id"]: q
        for doc in (older, brief)
        for q in doc["questions"]
        if index or q["cluster"] == cluster
    }
    lines = []
    for change in compare_briefs(older, brief):
        before, after = (change["strength"][key] for key in ("before", "after"))
        new, lost = change["new_sources"], change["lost_sources"]
        answer = change["answer_changed"]
        if change["id"] not in questions or (
            before == after and not (new or lost or answer)
        ):
            continue
        if answer is None:
            question = questions[change["id"]]
            new, lost = (
                (question["sources"], [])
                if before is None
                else ([], question["sources"])
            )
            answer = bool(question["answer"])
        added = ", ".join(map(_md, new)) or "none"
        removed = ", ".join(map(_md, lost)) or "none"
        lines.append(
            f"- {_text(change['question'])} · strength {_md(before or 'absent')} → {_md(after or 'absent')}"
            f" · new sources {added} · lost sources {removed} · answer {'changed' if answer else 'unchanged'}."
        )
    return heading + ("\n".join(lines) or "No strength, source or answer changes.")


def _previous(record, roots, brief):
    run = record.get("run_id")
    if not isinstance(run, str) or Path(run).name != run or run in {"", ".", ".."}:
        return None
    for root in dict.fromkeys(roots):
        path = root / run / _BRIEF
        try:
            if brief["visibility"] == "private":
                _no_symlinks(path)
            older, digest = load_brief(path)
        except TopicError:
            continue
        if (
            older["run_id"] == run
            and older["topic_id"] == brief["topic_id"]
            and digest == record.get("brief_digest")
            and (brief["visibility"] == "private" or older["visibility"] == "public")
        ):
            return older
    return None


def _pages(brief, arms, schema):
    topic = brief["topic_id"]
    groups = {cluster["id"]: [] for cluster in brief["clusters"]}
    for question in brief["questions"]:
        groups.setdefault(question["cluster"], []).append(question)
    if not _TOPIC_ID.fullmatch(topic) or any(
        cid is not None and not _CLUSTER_ID.fullmatch(cid) for cid in groups
    ):
        raise TopicError("invalid topic or cluster ID in brief")
    links, pages = [], {}
    for cid, questions in groups.items():
        name = f"{topic}.{cid or '_ungrouped'}.md"
        label = cid or "Ungrouped"
        title = f"{brief['title']} — {label}"
        links.append(f"- [{label}]({name})")
        urls = {url for q in questions for url in q["sources"]}
        body = [f"# {_md(title)}", "## Questions"]
        body.extend(
            _question(q, brief["sources"], schema["provenance_template"])
            for q in questions
        )
        pages[name] = (
            cid,
            title,
            urls,
            "\n\n".join(body),
            _sources_table(urls, brief["sources"]),
        )
    pages[f"{topic}.md"] = (
        None,
        brief["title"],
        brief["sources"],
        _index(brief, arms, sorted(links)),
        "",
    )
    return pages


def export_kb(run, out, *, schema=None, merge=False, state_root=None):
    """Render and stage all pages before replacing any destination files."""
    config, schema_digest = load_kb_schema(schema)
    runs = (
        Path(state_root or default_state_root()).expanduser().absolute() / "topic/runs"
    )
    run_dir = Path(run).expanduser()
    if run_dir.name == run and not (run_dir / _BRIEF).is_file():
        run_dir = runs / run
    run_dir = run_dir.absolute()
    out = out.expanduser().absolute()
    try:
        with _lock(run_dir, LOCK_SH):
            brief, brief_digest, arms = _read_run(run_dir)
        private = brief["visibility"] == "private"
        if private:
            private_path(out)
            _no_symlinks(out)
        pages = _pages(brief, arms, config)
        destinations = artifact_destinations(
            out, pages, private=private, kind="KB export"
        )
        directory = destinations[0].parent
        directory.mkdir(mode=0o700 if private else 0o777, parents=True, exist_ok=True)
        record = {
            "run_id": brief["run_id"],
            "brief_digest": brief_digest,
            "schema_digest": schema_digest,
            "exporter_version": _VERSION,
            "visibility": brief["visibility"],
            "hand_added_marker": config["hand_added_marker"],
        }
        previous_runs, updates = {}, {}
        with _lock(directory, LOCK_EX):
            if private and S_IMODE(directory.stat().st_mode) != 0o700:
                _no_symlinks(out)
                directory.chmod(0o700)
            for path in destinations:
                cid, title, urls, body, closing = pages[path.name]
                if path.is_symlink() or (
                    path.exists() and not S_ISREG(path.stat().st_mode)
                ):
                    raise TopicError(
                        f"KB export output must be a regular file at {path}"
                    )
                old = path.read_bytes() if path.exists() else None
                domains = {brief["sources"][url]["domain"] for url in urls} - {""}
                days = brief.get("freshness_days")
                fields = frontmatter_fields(
                    config,
                    {
                        **brief,
                        "title": title,
                        "cluster_id": cid,
                        "freshness_days": f"{days}d" if days is not None else None,
                        "provenance_summary": f"{len(urls)} verified sources across {len(domains)} domains",
                    },
                )

                def changes(prior):
                    key = (str(prior.get("run_id")), str(prior.get("brief_digest")))
                    if key not in previous_runs:
                        previous_runs[key] = _previous(
                            prior, (run_dir.parent, runs), brief
                        )
                    return _changes(previous_runs[key], brief, cid, not closing)

                existing = old.decode() if merge and old is not None else None
                page = merge_page(
                    existing, body, closing, fields, record, changes
                ).encode()
                if old != page or (private and S_IMODE(path.stat().st_mode) != 0o600):
                    updates[path] = page
            if updates:
                if private:
                    _no_symlinks(out)
                write_artifacts(list(updates), updates.values(), private=private)
    except (OSError, UnicodeError) as exc:
        raise TopicError(f"cannot export topic KB pages: {exc}") from None
    return destinations
