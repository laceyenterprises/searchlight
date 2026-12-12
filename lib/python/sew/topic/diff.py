"""Compare two topic briefs and write their changes beside the newer brief."""

from .artifacts import artifact_destinations, json_bytes, write_artifacts
from .brief_render import _md
from .catalog import TopicError
from .citations import MARKER
from .guards import private_path
from .history import brief_path, is_private, read_brief, read_manifest, read_previous_run


def _answer(question):
    return [
        " ".join(MARKER.sub("", sentence).split()) for sentence in question["answer"]
    ]


def _conflicts(question, *, fingerprints):
    for pair in question["conflicts"]:
        sides = sorted(
            tuple(sorted(question["citations"][pair[key]])) for key in ("a", "b")
        )
        key = (
            tuple(sorted(pair["claim_fingerprints"]))
            if fingerprints
            else (tuple(sides), " ".join(pair["reason"].split()).casefold())
        )
        yield key, {**pair, "sources": sides}


def compare_briefs(older, newer):
    before = {q["id"]: q for q in older["questions"]}
    after = {q["id"]: q for q in newer["questions"]}
    changes = []
    for qid in sorted(before.keys() | after.keys()):
        old, new = before.get(qid), after.get(qid)
        change = {
            "id": qid,
            "question": (new or old)["question"],
            "strength": {
                "before": old["strength"] if old else None,
                "after": new["strength"] if new else None,
            },
            "new_sources": [],
            "lost_sources": [],
            "new_conflicts": [],
            "resolved_conflicts": [],
            "answer_changed": None,
        }
        if old and new:
            old_urls, new_urls = set(old["sources"]), set(new["sources"])
            fingerprints = all(
                "claim_fingerprints" in pair
                for pair in old["conflicts"] + new["conflicts"]
            )
            old_pairs = dict(_conflicts(old, fingerprints=fingerprints))
            new_pairs = dict(_conflicts(new, fingerprints=fingerprints))
            change.update(
                new_sources=sorted(new_urls - old_urls),
                lost_sources=sorted(old_urls - new_urls),
                new_conflicts=[
                    new_pairs[key]
                    for key in sorted(new_pairs.keys() - old_pairs.keys())
                ],
                resolved_conflicts=[
                    old_pairs[key]
                    for key in sorted(old_pairs.keys() - new_pairs.keys())
                ],
                answer_changed=_answer(old) != _answer(new),
            )
        changes.append(change)
    return changes


def _markdown(diff):
    lines = [
        "# Topic brief diff",
        "",
        f"`{_md(diff['older_run'])}` → `{_md(diff['newer_run'])}`",
    ]
    for change in diff["questions"]:
        lines += ["", f"## {_md(change['id'])} · {_md(change['question'])}", ""]
        before, after = change["strength"]["before"], change["strength"]["after"]
        lines.append(f"Strength **{before or 'absent'} → {after or 'absent'}**")
        if change["answer_changed"] is None:
            lines.append(
                "Evidence and answer comparison requires the question in both briefs."
            )
            continue
        lines.append(
            "Answer changed." if change["answer_changed"] else "Answer unchanged."
        )
        for field, label in (
            ("new_sources", "New source"),
            ("lost_sources", "Lost source"),
        ):
            lines.extend(f"- **{label}** {_md(url)}" for url in change[field])
        for field, label in (
            ("new_conflicts", "New conflict"),
            ("resolved_conflicts", "Resolved conflict"),
        ):
            for conflict in change[field]:
                sides = " ↔ ".join(
                    ", ".join(_md(url) for url in side) for side in conflict["sources"]
                )
                lines.append(f"- **{label}** {_md(conflict['reason'])} ({sides})")
    return "\n".join(lines) + "\n"


def _check_private_destination(path, *, private, newer_private):
    if private:
        # A Git work tree takes precedence in the diagnostic if both rules apply.
        private_path(path.parent)
        private_path(path)
        if not newer_private:
            raise TopicError("cannot write a private diff beside a public run's brief")


def _follows(run, earlier):
    directory, manifest = run
    seen = {manifest["run_id"]}
    while manifest.get("previous_run"):
        previous = read_previous_run(directory, manifest, missing_ok=True)
        if previous is None:
            return False
        directory, manifest = previous
        run_id = manifest["run_id"]
        if run_id in seen:
            raise TopicError("cycle in topic diff history")
        if run_id == earlier["run_id"]:
            return True
        seen.add(run_id)
    return False


def _ordered_runs(first, second):
    _, left = first
    _, right = second
    if left["run_date"] != right["run_date"]:
        return sorted((first, second), key=lambda run: run[1]["run_date"])
    left_at, right_at = left.get("created_at"), right.get("created_at")
    if left_at and right_at and left_at != right_at:
        return (first, second) if left_at < right_at else (second, first)
    left_follows_right = _follows(first, right)
    right_follows_left = _follows(second, left)
    if left_follows_right != right_follows_left:
        return (second, first) if left_follows_right else (first, second)
    raise TopicError(
        "cannot order same-day topic runs without distinct timestamps or lineage"
    )


def diff_topic_runs(first, second):
    runs = [(directory, read_manifest(directory)) for directory in (first, second)]
    if runs[0][1]["topic"]["id"] != runs[1][1]["topic"]["id"]:
        raise TopicError("diff requires two runs of the same topic")
    if first.resolve() == second.resolve():
        raise TopicError("diff requires two different topic runs")
    runs = _ordered_runs(*runs)
    paths = [brief_path(directory, manifest) for directory, manifest in runs]
    private_runs = [is_private(manifest) for _, manifest in runs]
    _check_private_destination(
        paths[1], private=any(private_runs), newer_private=private_runs[1]
    )

    older, newer = [
        read_brief(path, manifest)
        for path, (_, manifest) in zip(paths, runs, strict=True)
    ]
    private = any(private_runs) or "private" in (
        older["visibility"],
        newer["visibility"],
    )
    _check_private_destination(
        paths[1],
        private=private,
        newer_private=private_runs[1] and newer["visibility"] == "private",
    )
    if private and not private_runs[0] and older["visibility"] == "public":
        output = paths[1].parent.resolve()
        if output in {paths[0].parent.resolve(), paths[0].resolve().parent}:
            raise TopicError("cannot write a private diff beside a public run's brief")
    destinations = artifact_destinations(
        paths[1].parent, ("DIFF.md", "diff.json"), private=private
    )
    diff = {
        "schema": "sew-topic-diff",
        "version": 1,
        "topic_id": newer["topic_id"],
        "older_run": older["run_id"],
        "newer_run": newer["run_id"],
        "visibility": "private" if private else "public",
        "questions": compare_briefs(older, newer),
    }
    try:
        write_artifacts(
            destinations, (_markdown(diff).encode(), json_bytes(diff)), private=private
        )
    except OSError as exc:
        raise TopicError(f"cannot write topic diff artifacts: {exc}") from None
    return diff, destinations
