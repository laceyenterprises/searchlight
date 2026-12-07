"""A phone-first static dashboard with inline 95% interval plots."""

from html import escape

from .report import TASK_LABELS, TRAPS, metric_label, ranking_text, score_text

STYLE = """
.persona-dashboard { max-width: 74rem; margin-inline: auto; padding: 1rem; }
.persona-dashboard h1, .persona-dashboard h2 { line-height: 1.1; }
.persona-dashboard nav { display: flex; flex-wrap: wrap; gap: .5rem 1rem; margin-block: 1rem 1.5rem; }
.persona-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 25rem), 1fr)); gap: 1rem; }
.persona-card { border: 1px solid currentColor; padding: 1rem; min-width: 0; border-radius: .5rem; }
.persona-card h2 { margin: 0 0 .75rem; }
.persona-card ul { list-style: none; padding: 0; }
.persona-card li + li { margin-block-start: .75rem; }
.persona-score { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline; gap: .125rem 1rem; }
.persona-score strong { overflow-wrap: anywhere; }
.persona-track { display: block; position: relative; margin: .4rem .3rem; height: .5rem;
  background: color-mix(in srgb, currentColor 18%, transparent); border-radius: .5rem; }
.persona-range { position: absolute; left: var(--lo); width: max(2px, calc(var(--hi) - var(--lo)));
  height: 100%; background: currentColor; }
.persona-point { position: absolute; left: var(--point); top: 50%; width: .7rem; height: .7rem;
  background: Canvas; border: 2px solid currentColor; border-radius: 50%; transform: translate(-50%, -50%); }
.persona-traps { display: block; margin-block-start: .4rem; }
.persona-card details { margin-top: 1rem; }
"""


def _plot(score, scale):
    if score["value"] is None:
        return ""
    lo, hi = (x * 100 / scale for x in score["ci95"])
    point = score["value"] * 100 / scale
    return (
        f'<span class="persona-track" aria-hidden="true" style="--lo:{lo:.3f}%;--hi:{hi:.3f}%;--point:{point:.3f}%">'
        '<span class="persona-range"></span><span class="persona-point"></span></span>'
    )


def _rows(arms, order, metric, *, traps=False):
    empty = {"value": None}
    scores = {arm: arms[arm]["scores"].get(metric, empty) for arm in order}
    scale = max(
        [
            1.0,
            *(
                max(score["value"], *score["ci95"])
                for score in scores.values()
                if score["value"] is not None
            ),
        ]
    )
    rows = []
    for arm, score in scores.items():
        hints = ", ".join(
            f"{TRAPS[key]} ({n})" for key, n in sorted(arms[arm]["traps"].items())
        )
        rows.append(
            f'<li><div class="persona-score"><strong>{escape(arm)}</strong><span>{score_text(metric, score)}</span></div>'
            + _plot(score, scale)
            + (
                f'<small class="persona-traps">Traps · {escape(hints)}</small>'
                if traps and hints
                else ""
            )
            + "</li>"
        )
    return "<ul>" + "".join(rows) + "</ul>" if rows else ""


def dashboard_body(summary, *, base="", heading=True):
    cards = []
    for task, label in TASK_LABELS.items():
        data = summary["tasks"][task]
        ranked = [arm for group in data["ranked"] for arm in group]
        arms = data["arms"]
        order = ranked + sorted(arms.keys() - set(ranked))
        metric = data["metric"]
        secondary = sorted(
            {name for arm in arms.values() for name in arm["scores"]} - {metric}
        )
        details = "".join(
            f"<details><summary>{escape(metric_label(name))}</summary>"
            + _rows(arms, [arm for arm in order if name in arms[arm]["scores"]], name)
            + "</details>"
            for name in secondary
        )
        cards.append(
            f'<section class="persona-card" aria-labelledby="{task}"><h2 id="{task}">{label}</h2>'
            f"<p><strong>{escape(metric_label(metric))}</strong><br>{escape(ranking_text(data))}</p>"
            + _rows(arms, order, metric, traps=True)
            + details
            + "</section>"
        )
    title = f"<h1>{escape(summary['set']['title'])}</h1>" if heading else ""
    links = "".join(
        f'<a href="{escape(base + file)}">{label}</a>'
        for file, label in (
            ("REPORT.md", "Report"),
            ("summary.json", "Summary data"),
            ("recipe.yaml", "Selected recipe"),
            ("methodology.md", "Methodology"),
            ("reproduce.md", "Reproduce"),
        )
    )
    return (
        f"{title}<p>Observed {summary['observation_date']} UTC · Scores with 95% ranges</p>"
        f'<nav aria-label="Study files">{links}</nav><div class="persona-grid">{"".join(cards)}</div>'
    )


def render_dashboard(summary):
    return (
        '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{escape(summary['set']['title'])}</title><style>"
        "html { color-scheme: light dark; } body { margin: 0; font: 1rem/1.5 system-ui, sans-serif; }"
        f'{STYLE}</style></head><body><main class="persona-dashboard">'
        f"{dashboard_body(summary)}</main></body></html>\n"
    )
