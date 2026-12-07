"""Resolve the recipe schema shared by the benchmark and published recipes."""

from dataclasses import dataclass, field
from datetime import date
from hashlib import sha256
from pathlib import Path
import re

import yaml

from .catalog import TASK_FAMILIES, _CatalogLoader
from .policy import PersonaError, identifier

RECIPE_ARM = "recipe.default"
_REQUIRED = {"recipe", "from_study", "tasks"}
_OPTIONAL = {"observation_date", "sources"}


@dataclass(frozen=True)
class Recipe:
    name: str
    from_study: str | None
    digest: str
    tasks: dict[str, tuple[str, ...]]
    observation_date: str | None = None
    sources: dict[str, dict[str, list[dict]]] = field(default_factory=dict)

    def pin(self) -> dict:
        return {**self.document(), "sha256": self.digest}

    def identity(self) -> dict:
        return {
            "recipe": self.name,
            "from_study": self.from_study,
            "sha256": self.digest,
        }

    def document(self) -> dict:
        data = {
            "recipe": self.name,
            "from_study": self.from_study,
            "tasks": {task: list(steps) for task, steps in self.tasks.items()},
        }
        if self.observation_date is not None:
            data["observation_date"] = self.observation_date
        if self.sources:
            data["sources"] = self.sources
        return data


def load_recipe(path: Path, executors: dict[str, set[str]]) -> Recipe:
    try:
        contents = path.read_bytes()
        data = yaml.load(contents, Loader=_CatalogLoader)
    except (OSError, yaml.YAMLError, PersonaError, RecursionError):
        raise PersonaError("could not read a valid persona recipe") from None
    return resolve_recipe(data, sha256(contents).hexdigest(), executors)


def _sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)


def _source_study(name, study):
    if study is None:
        if name != "persona-seed-v1":
            raise PersonaError(
                "a recipe without a source study must be persona-seed-v1"
            )
    else:
        identifier(study, "recipe source study")


def resolve_recipe(data, digest, executors):
    if (
        not isinstance(data, dict)
        or not _REQUIRED <= data.keys()
        or data.keys() - _REQUIRED - _OPTIONAL
        or not _sha(digest)
    ):
        raise PersonaError("persona recipe requires recipe, from_study and tasks")
    name = identifier(data["recipe"], "recipe name")
    study = data["from_study"]
    _source_study(name, study)
    observation_date = data.get("observation_date")
    if observation_date is not None:
        try:
            if date.fromisoformat(observation_date).isoformat() != observation_date:
                raise ValueError
        except (TypeError, ValueError):
            raise PersonaError("invalid recipe observation date") from None
    tasks = data["tasks"]
    if not isinstance(tasks, dict) or set(tasks) != set(TASK_FAMILIES):
        raise PersonaError("persona recipe must specify all five task families")
    resolved = {}
    for task in TASK_FAMILIES:
        steps = tasks[task]
        if isinstance(steps, list) and RECIPE_ARM in steps:
            raise PersonaError("cyclic recipe step references the benchmark recipe arm")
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

    sources = data.get("sources", {})
    if not isinstance(sources, dict) or sources.keys() - resolved.keys():
        raise PersonaError("invalid recipe source provenance")
    for task, steps in sources.items():
        if not isinstance(steps, dict) or steps.keys() - set(resolved[task]):
            raise PersonaError("invalid recipe source provenance")
        for identities in steps.values():
            if not isinstance(identities, list) or not identities:
                raise PersonaError("invalid recipe source provenance")
            seen = {digest}
            for source in identities:
                if (
                    not isinstance(source, dict)
                    or source.keys() != {"recipe", "from_study", "sha256"}
                    or not _sha(source["sha256"])
                ):
                    raise PersonaError("invalid recipe source identity")
                if source["sha256"] in seen:
                    raise PersonaError("cyclic recipe source identity")
                seen.add(source["sha256"])
                source_name = identifier(source["recipe"], "source recipe name")
                _source_study(source_name, source["from_study"])
    return Recipe(name, study, digest, resolved, observation_date, sources)


def recipe_from_pin(pin, executors):
    if not isinstance(pin, dict):
        raise PersonaError("missing pinned persona recipe")
    data = {key: value for key, value in pin.items() if key != "sha256"}
    recipe = resolve_recipe(data, pin.get("sha256"), executors)
    if recipe.pin() != pin:
        raise PersonaError("pinned persona recipe differs from its resolved steps")
    return recipe
