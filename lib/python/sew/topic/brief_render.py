"""Render checked briefs and playbooks for reading from a terminal or a phone."""

import re
from html import escape
from urllib.parse import quote, urlsplit

from .citations import MARKER


def _linkable(url):
    try:
        parsed = urlsplit(url)
        return parsed.scheme in {"https", "http"} and bool(parsed.netloc)
    except ValueError:
        return False


def _marked(sentence, text, cite):
    start, parts = 0, []
    for match in MARKER.finditer(sentence):
        parts += [text(sentence[start : match.start()]), cite(match[1])]
        start = match.end()
    return "".join(parts) + text(sentence[start:])


def _status(question, sources):
    count = len(question["sources"])
    official = sum(sources[url]["tier"] == "official" for url in question["sources"])
    conflict = "verified conflict" if question["conflicts"] else "no verified conflict"
    label = question["strength"].replace("_", " ").upper()
    return f"{label} · {count} verified {'source' if count == 1 else 'sources'} ({official} official) · {conflict}"


def _evidence_mix(mix):
    kinds = ", ".join(f"{n} {kind}" for kind, n in sorted(mix["by_claim_kind"].items()))
    tiers = ", ".join(f"{n} {tier}" for tier, n in sorted(mix["by_tier"].items()))
    if not kinds:
        return "Evidence mix · No verified clusters"
    return f"Evidence mix · {kinds} · {tiers}"


def _source_details(source):
    captured = source["capture_date"] or "date unknown"
    return f"{source['tier']}, captured {captured}"


def _md(text):
    return re.sub(r"([\\`*_{}\[\]<>#|])", r"\\\1", " ".join(text.splitlines()))


def _md_link(label, url):
    return (
        f"[{label}](<{quote(url, safe=':/?#@!$&()*+,;=%~')}>)"
        if _linkable(url)
        else label
    )


def _drop_note(question):
    if question["answer"] and question["attempts"]:
        count = len(question["attempts"][-1].get("dropped_items", []))
        if count:
            noun = "sentence" if count == 1 else "sentences"
            return f"{count} {noun} dropped by the checks"
    return None


def render_markdown(brief):
    lines = [f"# {_md(brief['title'])}", "", brief["limits"]]
    sources = brief["sources"]
    citations = {
        key: urls for q in brief["questions"] for key, urls in q["citations"].items()
    }

    for summary in brief["clusters"]:
        if summary["answer"]:

            def cite(key):
                return " ".join(
                    _md_link(_md(sources[url]["domain"] or url), url)
                    for url in citations[key]
                )

            lines += ["", f"## {_md(summary['id'])} summary", ""]
            lines += [_marked(s, _md, cite) for s in summary["answer"]]

    experts = []
    for q in brief["questions"]:
        generated = " · Generated question" if q["generated"] else ""
        lines += [
            "",
            f"## {_md(q['id'])} · {_md(q['question'])}",
            "",
            f"{_status(q, sources)}{generated}",
            "",
        ]
        if "evidence_mix" in q:
            lines += [_evidence_mix(q["evidence_mix"]), ""]
        numbers = {url: index for index, url in enumerate(q["sources"], 1)}

        def cite(key):
            return "".join(
                _md_link(str(numbers[url]), url) for url in q["citations"][key]
            )

        if q["unanswered_reason"]:
            lines.append(_md(q["unanswered_reason"]))
        lines += [_marked(s, _md, cite) for s in q["answer"]]
        if note := _drop_note(q):
            lines += ["", note]
        if q["conflicts"]:
            lines += ["", "### Verified conflicts", ""]
            lines += [
                f"- {cite(p['a'])} and {cite(p['b'])} · {_md(p['reason'])}"
                for p in q["conflicts"]
            ]
        for title, items in (
            ("Gaps", q["gaps"]),
            ("For an expert", q["for_an_expert"]),
        ):
            if items:
                lines += ["", f"### {title}", "", *(f"- {_md(item)}" for item in items)]
        if numbers:
            lines += ["", "### Sources", ""]
            for url, index in numbers.items():
                label = _md(sources[url]["domain"] or url)
                lines.append(
                    f"{index}. {_md_link(label, url)} ({_source_details(sources[url])})"
                )
        experts.extend(f"- {_md(q['id'])} · {_md(item)}" for item in q["for_an_expert"])
    lines += ["", "## For an expert", "", *(experts or ["No questions listed."])]
    return "\n".join(lines) + "\n"


_STYLE = """
:root { color-scheme: light dark; font: 100%/1.55 system-ui, sans-serif; }
body { margin: 0; overflow-wrap: anywhere; }
main { max-inline-size: 48rem; margin-inline: auto; padding: 1rem; }
h1, h2, h3 { line-height: 1.25; margin-block: 0 .6rem; }
h1 { font-size: clamp(1.55rem, 5vw, 2.25rem); }
h2 { font-size: 1.2rem; }
h3 { font-size: 1rem; }
p, ol, ul { margin-block: 0 .9rem; }
ol, ul { padding-inline-start: 1.5rem; }
article, section { border: 1px solid GrayText; border-radius: .65rem; padding: 1rem; margin-block: 1rem; }
.meta, .limits { font-size: .9rem; }
.cite { padding-inline: .12em; }
"""


def _html_list(items):
    return "<ul>" + "".join(f"<li>{item}</li>" for item in items) + "</ul>"


def _html_page(title, limits, body):
    return (
        '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{title}</title><style>{_STYLE}</style></head><body><main>"
        f'<h1>{title}</h1><p class="limits">{escape(limits)}</p>'
        f"{body}</main></body></html>\n"
    )


def render_html(brief):
    title, sources = escape(brief["title"]), brief["sources"]
    cards, experts, citations = [], [], {}
    for q in brief["questions"]:
        qid = "q-" + escape(q["id"])
        numbers = {url: index for index, url in enumerate(q["sources"], 1)}
        for key, urls in q["citations"].items():
            citations[key] = "".join(
                f'<a class="cite" href="#{qid}-source-{numbers[url]}" '
                f'aria-label="Source {numbers[url]} for {escape(q["id"])}">[{numbers[url]}]</a>'
                for url in urls
            )
        body = " ".join(_marked(s, escape, citations.__getitem__) for s in q["answer"])
        generated = " · Generated question" if q["generated"] else ""
        card = [
            f'<article id="{qid}"><h2>{escape(q["id"])} · {escape(q["question"])}</h2>',
            f'<p class="meta">{_status(q, sources)}{generated}</p>',
        ]
        if "evidence_mix" in q:
            card.append(
                f'<p class="meta">{escape(_evidence_mix(q["evidence_mix"]))}</p>'
            )
        card.append(f"<p>{body or escape(q['unanswered_reason'] or '')}</p>")
        if note := _drop_note(q):
            card.append(f'<p class="meta">{escape(note)}</p>')
        if q["conflicts"]:
            card += [
                "<h3>Verified conflicts</h3>",
                _html_list(
                    f"{citations[p['a']]} and {citations[p['b']]} · {escape(p['reason'])}"
                    for p in q["conflicts"]
                ),
            ]
        for heading, items in (
            ("Gaps", q["gaps"]),
            ("For an expert", q["for_an_expert"]),
        ):
            if items:
                card += [f"<h3>{heading}</h3>", _html_list(map(escape, items))]
        if numbers:
            card.append("<h3>Sources</h3><ol>")
            for url, index in numbers.items():
                label = escape(sources[url]["domain"] or url)
                link = (
                    f'<a href="{escape(url)}">{label}</a>' if _linkable(url) else label
                )
                card.append(
                    f'<li id="{qid}-source-{index}">{link} ({escape(_source_details(sources[url]))})</li>'
                )
            card.append("</ol>")
        cards.append("".join(card) + "</article>")
        experts.extend(
            f'<a href="#{qid}">{escape(q["id"])}</a> · {escape(item)}'
            for item in q["for_an_expert"]
        )
    summaries = []
    for summary in brief["clusters"]:
        if summary["answer"]:
            paragraphs = "".join(
                f"<p>{_marked(s, escape, citations.__getitem__)}</p>"
                for s in summary["answer"]
            )
            summaries.append(
                f"<section><h2>{escape(summary['id'])} summary</h2>{paragraphs}</section>"
            )
    expert_list = _html_list(experts) if experts else "<p>No questions listed.</p>"
    body = "\n".join(summaries + cards)
    return _html_page(
        title,
        brief["limits"],
        body + f"<section><h2>For an expert</h2>{expert_list}</section>",
    )


def render_playbook(playbook):
    title = f"{playbook['title']} · Playbook"
    limits = playbook["limits"]
    markdown = [f"# {_md(title)}", "", limits]
    cards, vendor_md, vendor_html = [], [], []
    numbers = {url: index for index, url in enumerate(playbook["sources"], 1)}

    for cluster in playbook["clusters"]:
        heading = cluster["id"] or "Other questions"
        md_refs, html_refs = {}, {}
        for key, urls in cluster["citations"].items():
            md_refs[key] = "".join(f"[{numbers[url]}]" for url in urls)
            html_refs[key] = "".join(
                f'<a class="cite" href="#source-{numbers[url]}">[{numbers[url]}]</a>'
                for url in urls
            )
        md_items, html_items, vendor_md_items, vendor_html_items = [], [], [], []
        for item in cluster["items"]:
            action = item["action"].capitalize()
            note = f"{item['strength'].replace('_', ' ')} · {item['evidence_note']}"
            md_item = f"**{action}** · {_marked(item['text'], _md, md_refs.__getitem__)} · {_md(note)}"
            html_item = (
                f"<strong>{action}</strong> · {_marked(item['text'], escape, html_refs.__getitem__)}"
                f'<br><span class="meta">{escape(note)}</span>'
            )
            for pair in item["conflicts"]:
                a, b, reason = pair["a"], pair["b"], pair["reason"]
                md_item += f"\n  Verified conflict · {md_refs[a]} and {md_refs[b]} · {_md(reason)}"
                html_item += (
                    f'<br><span class="meta">Verified conflict · {html_refs[a]} and '
                    f"{html_refs[b]} · {escape(reason)}</span>"
                )
            if item["strength"] == "vendor_only":
                vendor_md_items.append(f"- {md_item}")
                vendor_html_items.append(html_item)
            else:
                md_items.append(f"- {md_item}")
                html_items.append(html_item)
        if md_items or not vendor_md_items:
            markdown += [
                "",
                f"## {_md(heading)}",
                "",
                *(md_items or ["No checked items."]),
            ]
            content = (
                _html_list(html_items) if html_items else "<p>No checked items.</p>"
            )
            cards.append(f"<section><h2>{escape(heading)}</h2>{content}</section>")
        if vendor_md_items:
            vendor_md += ["", f"### {_md(heading)}", "", *vendor_md_items]
            vendor_html.append(
                f"<h3>{escape(heading)}</h3>{_html_list(vendor_html_items)}"
            )
    if vendor_md:
        heading = "Vendor claims not confirmed by independent sources"
        markdown += ["", f"## {heading}", *vendor_md]
        cards.append(f"<section><h2>{heading}</h2>{''.join(vendor_html)}</section>")
    if numbers:
        markdown += ["", "## Sources", ""]
        links = []
        for url, source in playbook["sources"].items():
            index = numbers[url]
            label = source["domain"] or url
            details = _source_details(source)
            markdown.append(f"{index}. {_md_link(_md(label), url)} ({_md(details)})")
            link = (
                f'<a href="{escape(url)}">{escape(label)}</a>'
                if _linkable(url)
                else escape(label)
            )
            links.append(f'<li id="source-{index}">{link} ({escape(details)})</li>')
        cards.append(f"<section><h2>Sources</h2><ol>{''.join(links)}</ol></section>")
    return "\n".join(markdown) + "\n", _html_page(
        escape(title), limits, "\n".join(cards)
    )
