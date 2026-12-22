"""Include the unchanged evaluation assets in installed wheels."""

import json
from pathlib import Path
from shutil import copy2, copytree

from setuptools import setup
from setuptools.command.build_py import build_py


class BuildWithAssets(build_py):
    def run(self):
        super().run()
        root = Path(__file__).resolve().parent
        assets = Path(self.build_lib) / "sew" / "_data"
        for name in ("catalogs", "fixtures", "config", "tasks"):
            copytree(
                root / name,
                assets / name,
                dirs_exist_ok=True,
                ignore=lambda _, names: [
                    name for name in names if name in {"__pycache__", ".pytest_cache"}
                ],
            )
        for name in ("schemas/work-unit/v1", "tests/fixtures/work-unit/v1"):
            copytree(
                root / name,
                assets / name,
                dirs_exist_ok=True,
                ignore=lambda _, names: [
                    name for name in names if name == "__pycache__"
                ],
            )
        for recipe in (root / "reports").glob("*/recipe.yaml"):
            summary = recipe.with_name("summary.json")
            try:
                report = json.loads(summary.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (
                isinstance(report, dict)
                and report.get("schema") == "sew-persona-summary"
            ):
                destination = assets / "reports" / recipe.parent.name
                destination.mkdir(parents=True, exist_ok=True)
                copy2(recipe, destination)
                (destination / summary.name).write_text(
                    '{"schema":"sew-persona-summary"}\n', encoding="utf-8"
                )


setup(cmdclass={"build_py": BuildWithAssets})
