"""Resolve the recipe schema shared by the benchmark and published recipes."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import yaml

from .catalog import TASK_FAMILIES, _CatalogLoader
from .policy import PersonaError, identifier


@dataclass(frozen=True)
class Recipe:
    name: str
    from_study: str | None
    digest: str
    tasks: dict[str, tuple[str, ...]]

    def pin(self) -> dict:
        return {
            "recipe": self.name,
            "from_study": self.from_study,
            "sha256": self.digest,
            "tasks": {task: list(steps) for task, steps in self.tasks.items()},
        }


def load_recipe(path: Path, executors: dict[str, set[str]]) -> Recipe:
    try:
        contents = path.read_bytes()
        data = yaml.load(contents, Loader=_CatalogLoader)
    except (OSError, yaml.YAMLError, PersonaError):
        raise PersonaError("could not read a valid persona recipe") from None
    if not isinstance(data, dict) or set(data) != {"recipe", "from_study", "tasks"}:
        raise PersonaError("persona recipe requires recipe, from_study and tasks")
    name = identifier(data["recipe"], "recipe name")
    study = data["from_study"]
    if study is None:
        if name != "persona-seed-v1":
            raise PersonaError(
                "a recipe without a source study must be persona-seed-v1"
            )
    else:
        identifier(study, "recipe source study")
    tasks = data["tasks"]
    if not isinstance(tasks, dict) or set(tasks) != set(TASK_FAMILIES):
        raise PersonaError("persona recipe must specify all five task families")
    resolved = {}
    for task, steps in tasks.items():
        if (
            not isinstance(steps, list)
            or not steps
            or any(
                not isinstance(step, str) or task not in executors.get(step, ())
                for step in steps
            )
        ):
            raise PersonaError("persona recipe has an unresolved task step")
        resolved[task] = tuple(dict.fromkeys(steps))
    return Recipe(name, study, sha256(contents).hexdigest(), resolved)
