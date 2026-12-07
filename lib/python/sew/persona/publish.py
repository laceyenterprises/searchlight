"""Publish a graded persona study as a bundle of explicitly projected data."""

from pathlib import Path
from tempfile import TemporaryDirectory

from ..insight.publish import rebuild_site, SLUG
from .policy import PersonaError
from .report import SCHEMA, summarize, write_bundle
from .run import read_json, run_lock


def publish(run_dir: Path, to: Path, *, optout_path=None, replace=False):
    if not SLUG.fullmatch(to.name):
        raise PersonaError(
            "publish to a dated directory such as 2026-12-07-persona-research-bakeoff"
        )
    if not run_dir.is_dir():
        raise PersonaError("persona run directory does not exist")
    with run_lock(run_dir):
        summary = summarize(run_dir, to.name, optout_path=optout_path, publishing=True)
        if not to.name.startswith(summary["observation_date"] + "-"):
            raise PersonaError(
                "publication directory must use the UTC observation date"
            )
        to.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=to.parent, prefix=".persona-") as work:
            bundle = write_bundle(Path(work) / to.name, summary)
            if to.exists():
                if not replace or to.is_symlink():
                    raise PersonaError("publication directory already exists")
                previous = read_json(to / "summary.json")
                if (
                    previous.get("schema") != SCHEMA
                    or previous.get("study") != summary["study"]
                    or previous.get("set", {}).get("sha256") != summary["set"]["sha256"]
                    or {path.name for path in to.iterdir()}
                    - {path.name for path in bundle.iterdir()}
                ):
                    raise PersonaError(
                        "replacement requires the same persona study bundle"
                    )
                for path in bundle.iterdir():
                    path.replace(to / path.name)
            else:
                bundle.rename(to)
    if to.parent.name != "reports":
        return to
    index = to.parent / "README.md"
    if index.is_file():
        link = f"{to.name}/REPORT.md"
        text = index.read_text(encoding="utf-8")
        if f"]({link})" not in text:
            title = summary["set"]["title"]
            entry = f"- [{title}]({link}) · [Dashboard]({to.name}/dashboard.html)\n"
            header = "\n## How the reports are built and checked"
            if header in text:
                text = text.replace(header, entry + header, 1)
            else:
                text = text.rstrip() + "\n\n" + entry
            index.write_text(text, encoding="utf-8")
    rebuild_site(to.parent.parent)
    return to
