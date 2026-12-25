"""Render the desk's report contract using the ordered sections from a kit."""

import re
from html import escape

from ..topic.brief_render import _linkable, _marked, _md, _md_link

HTML_POLICY = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'"

_SECTION_TITLES = {
    "summary": "Summary",
    "market_context": "Market context",
    "findings": "Findings",
    "primary_authorities": "Primary authorities",
    "analysis": "Analysis",
    "observed_practices": "Observed practices",
    "evidence": "Supporting evidence",
    "technical_findings": "Technical findings",
    "applicability": "Applicability",
    "limitations": "Limitations",
    "sources": "Sources",
}

_STYLE = """
:root { font: 100%/1.5 system-ui, sans-serif; color: #182232; background: white; }
body { margin: 0 auto; max-width: 54rem; padding: 1.5rem; overflow-wrap: anywhere; }
h1, h2, h3, h4 { line-height: 1.2; break-after: avoid; }
h2 { border-bottom: 1px solid #bac4ce; padding-bottom: .25rem; }
p { white-space: pre-wrap; }
table { width: 100%; border-collapse: collapse; }
th, td { text-align: left; vertical-align: top; padding: 0; }
th p { margin-top: 0; }
@page { margin: 16mm; }
@media print {
  body { max-width: none; padding: 0; font-size: 10pt; }
  thead { display: table-header-group; break-inside: avoid; }
  a { color: inherit; }
  p { orphans: 3; widows: 3; }
}
"""


_HEADING = re.compile(r" {0,3}#{1,6}[ \t]+")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_MAX_INLINE_CHARS = 4096
_ITEM = re.compile(r"([ \t]*)([-*+]|[0-9]{1,9}[.)])[ \t]+(.*)")
_EMPHASIS = re.compile(
    r"\*\*(?=\S)(.+?)(?<=\S)\*\*|(?<![*\w])\*(?=[^\s*])([^*]+?)(?<=[^\s*])\*(?![*\w])"
)
_BULLETS = {"-", "*", "+"}
_SNIPPET_CHARS = 300


class _Markdown:
    @staticmethod
    def text(value):
        # Keep multiline answers while escaping Markdown and embedded HTML.
        return "\n".join(_md(line.strip()) for line in str(value).split("\n"))

    @staticmethod
    def inline(value):
        return _md(value)

    @staticmethod
    def emphasis(text, strong):
        return f"**{text}**" if strong else f"*{text}*"

    @staticmethod
    def item(indent, marker, text):
        return f"{indent}{'-' if marker in _BULLETS else marker} {text}"

    @classmethod
    def link(cls, url, label=None):
        label = cls.text(label or url)
        return _md_link(label, url) if _linkable(url) else cls.text(url)

    @staticmethod
    def block(text, level=0):
        return f"{'#' * level} {text}" if level else text

    @classmethod
    def document(cls, title, notice, repeat, sections):
        blocks = [cls.block(cls.text(title), 1), *(cls.text(line) for line in notice)]
        return (
            "\n\n".join(blocks + [block for section in sections for block in section])
            + "\n"
        )


class _HTML:
    @staticmethod
    def text(value):
        return escape(str(value), quote=True)

    inline = text

    @staticmethod
    def emphasis(text, strong):
        tag = "strong" if strong else "em"
        return f"<{tag}>{text}</{tag}>"

    @staticmethod
    def item(indent, marker, text):
        return f"{indent}{'•' if marker in _BULLETS else marker} {text}"

    @classmethod
    def link(cls, url, label=None):
        if not _linkable(url):
            return cls.text(url)
        return f'<a href="{cls.text(url)}" rel="noopener noreferrer">{cls.text(label or url)}</a>'

    @staticmethod
    def block(text, level=0):
        tag = f"h{level}" if level else "p"
        return f"<{tag}>{text}</{tag}>"

    @classmethod
    def document(cls, title, notice, repeat, sections):
        title = cls.text(title)
        notice = "".join(cls.block(cls.text(line)) for line in notice)
        rows = [f"<tr><td>{''.join(section)}</td></tr>" for section in sections]
        if repeat:
            # The print table repeats its header even when a section spans pages.
            layout = f"<table><thead><tr><th>{notice}</th></tr></thead><tbody>{''.join(rows)}</tbody></table>"
        else:
            layout = notice + "".join(
                f"<section>{''.join(section)}</section>" for section in sections
            )
        return (
            '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<meta http-equiv="Content-Security-Policy" content="{cls.text(HTML_POLICY)}">'
            f"<title>{title}</title><style>{_STYLE}</style></head>"
            f"<body><main><h1>{title}</h1>{layout}</main></body></html>\n"
        )


def _inline(fmt, text):
    if len(text) > _MAX_INLINE_CHARS:
        return fmt.inline(text)
    parts, end = [], 0
    for match in _EMPHASIS.finditer(text):
        strong, em = match.groups()
        parts.append(fmt.inline(text[end : match.start()]))
        parts.append(fmt.emphasis(fmt.inline(strong or em), strong is not None))
        end = match.end()
    return "".join(parts) + fmt.inline(text[end:])


def _answer(fmt, text):
    """Render headings, list items and emphasis from escaped model Markdown.

    Other syntax, tables included, stays visible as escaped source text.
    """
    lines = []
    fence = None
    for line in str(text).splitlines():
        marker = _FENCE.fullmatch(line)
        if fence is not None:
            lines.append(fmt.inline(line))
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = None
            continue
        if marker and (marker[1][0] == "~" or "`" not in marker[2]):
            fence = marker[1]
            lines.append(fmt.inline(line))
            continue
        if heading := _HEADING.match(line):
            if lines:
                yield fmt.block("\n".join(lines))
                lines = []
            title = line[heading.end() :].rstrip()
            without_hashes = title.rstrip("#")
            if without_hashes.endswith((" ", "\t")):
                title = without_hashes.rstrip()
            yield fmt.block(_inline(fmt, title), 4)
        elif item := _ITEM.fullmatch(line):
            indent, marker, body = item.groups()
            lines.append(fmt.item(indent, marker, _inline(fmt, body)))
        else:
            lines.append(_inline(fmt, line))
    if lines:
        yield fmt.block("\n".join(lines))


def _snippet(text):
    # The JSON keeps the full collected text; print an excerpt.
    text = " ".join(str(text).split())
    if len(text) <= _SNIPPET_CHARS:
        return text
    return text[:_SNIPPET_CHARS].rsplit(" ", 1)[0] + "…"


def _money(amount):
    return f"${amount:,.12f}".rstrip("0").rstrip(".")


def _amount(label, entry):
    if entry["usd"] is not None:
        return f"{label} {_money(entry['usd'])}"
    known = entry["known_usd"]
    return f"{label} unknown" + (
        f" ({_money(known)} known)" if known is not None else ""
    )


def _grade_card(report):
    card = report["grade_card"]
    evidence = card["evidence"]
    receipt = report["cost_receipt"]
    yield f"Kit · {report['kit_label']}"
    yield f"Diligence · {card['diligence_reached']} reached, {card['diligence_requested']} requested"
    yield "Setups · " + ", ".join(
        f"{row['id']} ({row['status']})" for row in card["setups"]
    )
    yield "Claims · " + ", ".join(
        f"{n} {label.replace('_', ' ')}" for label, n in card["claims"].items()
    )
    yield f"Conflicting pairs of findings · {card['contested_pairs']}"
    if rubric := card["rubric"]:
        routes = dict.fromkeys(
            f"{row['role']} judge {row['vendor'] or 'unknown vendor'} ({row['model']})"
            for row in rubric.get("verdict_routes", ())
        )
        yield f"Publication grade · {rubric['version']} · " + ", ".join(
            routes
            or (f"{role} judge {vendor}" for role, vendor in rubric["judges"].items())
        )
        if same_vendor := rubric.get("same_vendor"):
            yield f"Same-vendor comparisons excluded from cross-vendor agreement · {len(same_vendor)}"
        for name, stats in rubric["binary_agreement"].items():
            agreement = stats["exact_agreement"]
            yield f"{name.title()} judge agreement · " + (
                f"{agreement:.1%}" if agreement is not None else "unavailable"
            )
        for dimension, stats in rubric["pairwise"]["all"].items():
            if stats["pairs"]:
                agreement = stats["agreement"]
                exact = agreement["exact_agreement"]
                label = (
                    "judge agreement unavailable"
                    if exact is None
                    else f"{exact:.1%} judge agreement across {agreement['label_pairs']} comparisons"
                )
                yield f"{dimension.replace('_', ' ').title()} · {stats['pairs']} pairwise comparisons · {label}"
        for row in rubric["rows"]:
            for role, result in row["judges"].items():
                scores = " · ".join(
                    f"{dimension.title()} {result[dimension]['score']:.1%}"
                    if result[dimension]["score"] is not None
                    else f"{dimension.title()} unavailable"
                    for dimension in ("coverage", "faithfulness")
                )
                independent = result.get("independent_of_evidence_provider")
                if independent is not None:
                    relation = "different from" if independent else "same as"
                    scores += f" · Judge vendor {relation} evidence provider"
                yield f"{row['question']} · {row['arm']} · {role} · {scores}"
    for provider, routes in card["zdr_basis"].items():
        for route, basis in routes.items():
            yield f"Provider ZDR · {provider} / {route} · {basis}"
    if evidence["reproducible"]:
        # `reproducible` reflects retention. Only captured pages earn the label.
        yield (
            f"Evidence · Reproducible · {evidence['captured_pages']} pages captured · "
            f"Manifest SHA-256 {evidence['manifest_digest']}"
            if evidence["captured_pages"]
            else "Evidence · No pages captured · Manifest retained by the research desk, "
            f"SHA-256 {evidence['manifest_digest']}"
        )
        if evidence["pack_available"]:
            yield "Evidence pack available from the research desk."
    else:
        retention = "no capture" if evidence["reason"] == "no_capture" else "ZDR"
        yield f"Evidence · Not reproducible because retention was {retention}."
    yield " · ".join(
        _amount(label, receipt[key])
        for label, key in (
            ("Collection list price", "collection_list"),
            ("Model list price", "model_list"),
            ("Total list price", "total_list"),
            ("As billed", "total_billed"),
        )
    )
    estimate = report["estimate"]
    if estimate.get("low_usd") is not None and estimate.get("high_usd") is not None:
        yield f"Plan estimate · {_money(estimate['low_usd'])} – {_money(estimate['high_usd'])}"
    if receipt["pool_cost"]:
        yield _amount("Host pool spend", receipt["pool_spend"])
    if receipt["tokens"]:
        token_labels = {"cache_write": "cache write (included in input)"}
        yield "Tokens · " + ", ".join(
            f"{token_labels.get(kind, kind.replace('_', ' '))} {n:,}"
            for kind, n in receipt["tokens"].items()
        )
    for missing in receipt["unpriced_calls"]:
        index = missing["call"]
        call = receipt["calls"][index]
        components = ", ".join(
            kind.removesuffix("_list_usd") for kind in missing["components"]
        )
        subject = (
            call.get("model")
            or call.get("setup")
            or call["provider"]
            or "usage unavailable"
        )
        detail = (
            f"Unpriced call {index + 1} · {call['role']} · {subject} · {components}"
        )
        if (estimate := call.get("model_list_estimate_usd")) is not None:
            detail += f" · Model cost estimate {_money(estimate)}"
        yield detail


def _source(fmt, url, row):
    link = fmt.link(url, row.get("title"))
    # Show a supplied title even when its URL is unsafe to link.
    if row.get("title") and not _linkable(url):
        link = fmt.text(row["title"]) + " · " + link
    details = [row["tier"], row.get("capture_status", "").replace("_", " ")]
    return fmt.block(link + " · " + fmt.text(", ".join(filter(None, details))))


def _sections(report, fmt, fields):
    snippets_shown = set()

    def block(value, level=0):
        return fmt.block(fmt.text(value), level)

    def briefs():
        if not report["briefs"]:
            yield block("See the individual setup answers below.")
        for row in report["briefs"]:
            yield block(row["question"], 3)
            yield block(row["strength"].replace("_", " ").capitalize())

            def cite(key):
                links = row["citations"][key]
                return " ".join(
                    fmt.link(url, f"[{row['sources'].index(url) + 1}]") for url in links
                )

            for sentence in row["answer"]:
                yield fmt.block(_marked(sentence, fmt.text, cite))
            if row["unanswered_reason"]:
                yield block(row["unanswered_reason"])
            for pair in row["conflicts"]:
                yield fmt.block(
                    fmt.text(f"Verified conflict · {pair['reason']} ")
                    + cite(pair["a"])
                    + " "
                    + cite(pair["b"])
                )

    def answers():
        for row in report["questions"]:
            yield block(f"{row['question']} · {row['setup']}", 3)
            if row["answer"]:
                yield from _answer(fmt, row["answer"])
            if row["sources"]:
                yield fmt.block(
                    " · ".join(
                        fmt.link(url, f"[{index}]")
                        for index, url in enumerate(row["sources"], 1)
                    )
                )
            if "collection_status" in row:
                status = row["collection_status"].replace("_", " ")
                yield block(f"Collection skipped: {status}.")

    def sources(*, primary=False, captured=False):
        matching = [
            (url, row)
            for url, row in report["sources"].items()
            if (not primary or row["tier"] in {"official", "preferred"})
            and (not captured or row.get("capture_status") == "captured")
        ]
        if not matching:
            yield block("No sources in this section.")
        for url, row in matching:
            yield _source(fmt, url, row)
            # A source listed in two sections prints its excerpt once.
            if row.get("snippet") and url not in snippets_shown:
                snippets_shown.add(url)
                yield block(_snippet(row["snippet"]))

    def limitations():
        yield block(
            "Review source coverage and verification status before relying on a finding."
        )
        for row in report["briefs"]:
            for gap in row["gaps"]:
                yield block(f"Open question · {gap}")
            for question in row["for_an_expert"]:
                yield block(f"For an expert · {question}")

    sections = {
        "summary": briefs,
        "market_context": lambda: map(block, fields or ["No market context provided."]),
        "findings": answers,
        "primary_authorities": lambda: sources(primary=True),
        "analysis": answers,
        "observed_practices": answers,
        "evidence": lambda: sources(captured=True),
        "technical_findings": answers,
        "applicability": lambda: map(
            block, fields or ["No target environment specified."]
        ),
        "limitations": limitations,
        "sources": sources,
    }
    yield [block("Grade card", 2), *(block(line) for line in _grade_card(report))]
    for key in report["template"]["sections"]:
        if key in sections:
            yield [block(_SECTION_TITLES[key], 2), *sections[key]()]


def render_bundle(report):
    template = report["template"]
    fields = {
        key: f"{report['field_labels'].get(key, key)} · {value}"
        for key, value in report["kit_fields"].items()
    }
    required = template["required_fields"]
    notice = [*(fields[key] for key in required), *template["disclaimers"]]
    context = [value for key, value in fields.items() if key not in required]
    if report["retention"] != "standard":
        notice.append(
            "This run cannot be reproduced or re-graded. The report expires after one hour."
        )
    if report["kit"] not in {"gtm", "technical"}:
        notice.extend(context)
    return {
        kind: fmt.document(
            report["title"],
            notice,
            template["every_page"],
            list(_sections(report, fmt, context)),
        )
        for kind, fmt in (("md", _Markdown), ("html", _HTML))
    } | {"json": report}
