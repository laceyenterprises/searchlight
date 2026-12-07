"""Typed YAML catalogs for persona descriptions and frozen study sets."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
from typing import TypeVar

import yaml

from ..catalog import module_root
from .policy import (
    ACTIVE_DAYS,
    FOLLOWER_FLOOR,
    Creator,
    OptOuts,
    PersonaError,
    PublicAccount,
    identifier,
    load_optouts,
    normalize_handle,
    public_reference_url,
)

SET_DIR = Path("catalogs/persona")
TASK_FAMILIES = ("discovery", "metrics", "content", "communities", "org_signals")
_BOARD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_ITEM = TypeVar("_ITEM")


@dataclass(frozen=True)
class PersonaSpec:
    id: str
    description: str
    skills: tuple[str, ...]
    themes: tuple[str, ...]
    audiences: tuple[str, ...]
    platforms: tuple[str, ...]
    exclusions: tuple[str, ...]
    target_orgs: tuple[str, ...] = ()

    def to_yaml(self) -> str:
        return yaml.safe_dump(asdict(self), sort_keys=False, allow_unicode=True)


@dataclass(frozen=True)
class JobBoard:
    provider: str
    id: str


@dataclass(frozen=True)
class TargetOrg:
    id: str
    name: str
    job_boards: tuple[JobBoard, ...]


@dataclass(frozen=True)
class StudySet:
    set_id: str
    version: int
    frozen_on: date
    personas: tuple[PersonaSpec, ...]
    panel: tuple[Creator, ...]
    target_orgs: tuple[TargetOrg, ...]
    task_families: tuple[str, ...]
    optouts: OptOuts = field(repr=False)
    opted_out_count: int


def study_digest(study: StudySet) -> str:
    data = asdict(study)
    data["optouts"] = {key: sorted(value) for key, value in data["optouts"].items()}
    return sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


class _CatalogLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise yaml.constructor.ConstructorError(
                problem="duplicate mapping key", problem_mark=node.start_mark
            )
        return mapping


def _read_yaml(path: Path) -> object:
    try:
        return yaml.load(path.read_text(encoding="utf-8"), Loader=_CatalogLoader)
    except yaml.MarkedYAMLError as exc:
        # The default YAML exception renders source lines, which may contain an opt-out.
        line = exc.problem_mark.line + 1 if exc.problem_mark else 1
        raise PersonaError(f"could not parse YAML on line {line}") from None
    except (yaml.YAMLError, ValueError, RecursionError):
        raise PersonaError("could not parse YAML") from None
    except (OSError, UnicodeError):
        raise PersonaError("could not read the YAML file") from None


def _mapping(value: object, where: str, *, allowed: str) -> dict:
    if not isinstance(value, dict):
        raise PersonaError(f"{where} must be a mapping")
    if set(value) - set(allowed.split()):
        raise PersonaError(
            f"{where} has unsupported fields (allowed: {', '.join(allowed.split())})"
        )
    return value


def _text(value: object, where: str) -> str:
    if isinstance(value, str):
        text = value.strip()
        if text and text.isprintable():
            return text
    raise PersonaError(f"{where} must be non-empty text on one line")


def _items(
    value: object, where: str, parse: Callable[[object, str], _ITEM]
) -> tuple[_ITEM, ...]:
    if not isinstance(value, list):
        raise PersonaError(f"{where} must be a list")
    return tuple(
        parse(item, f"{where}[{index}]") for index, item in enumerate(value, 1)
    )


def _unique(values: Iterable[str], where: str) -> None:
    seen: set[str] = set()
    for value in values:
        if value in seen:
            raise PersonaError(f"{where} must be unique")
        seen.add(value)


def _date(value: object, where: str) -> date:
    if type(value) is date:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise PersonaError(f"{where} must be a valid YYYY-MM-DD date")


def _persona(value: object, where: str) -> PersonaSpec:
    raw = _mapping(
        value,
        where,
        allowed="id description skills themes audiences platforms exclusions target_orgs",
    )
    target_orgs = _items(raw.get("target_orgs", []), f"{where}.target_orgs", identifier)
    platforms = _items(raw.get("platforms"), f"{where}.platforms", identifier)
    if not platforms:
        raise PersonaError(f"{where}.platforms must contain at least one platform")
    _unique(target_orgs, f"{where}.target_orgs")
    _unique(platforms, f"{where}.platforms")
    return PersonaSpec(
        id=identifier(raw.get("id"), f"{where}.id"),
        description=_text(raw.get("description"), f"{where}.description"),
        skills=_items(raw.get("skills"), f"{where}.skills", _text),
        themes=_items(raw.get("themes"), f"{where}.themes", _text),
        audiences=_items(raw.get("audiences"), f"{where}.audiences", _text),
        platforms=platforms,
        exclusions=_items(raw.get("exclusions"), f"{where}.exclusions", _text),
        target_orgs=target_orgs,
    )


def load_persona(path: Path) -> PersonaSpec:
    """Load a standalone persona spec with the same shape as an inline persona."""
    return _persona(_read_yaml(path), "persona")


def _board_id(value: object, where: str) -> str:
    if not isinstance(value, str) or not _BOARD_ID.fullmatch(value):
        raise PersonaError(f"{where} must be a public job-board id")
    return value


def _org(value: object, where: str) -> TargetOrg:
    raw = _mapping(value, where, allowed="id name job_boards")
    boards = raw.get("job_boards")
    if not isinstance(boards, dict) or not boards:
        raise PersonaError(f"{where}.job_boards must map providers to public board ids")
    return TargetOrg(
        id=identifier(raw.get("id"), f"{where}.id"),
        name=_text(raw.get("name"), f"{where}.name"),
        job_boards=tuple(
            JobBoard(
                identifier(provider, f"{where}.job_boards provider"),
                _board_id(board, f"{where}.job_boards id"),
            )
            for provider, board in boards.items()
        ),
    )


def _account(platform: object, value: object, where: str) -> PublicAccount:
    raw = _mapping(value, where, allowed="handle followers last_public_post public_url")
    handle = _text(raw.get("handle"), f"{where}.handle")
    normalize_handle(handle, f"{where}.handle")
    followers = raw.get("followers")
    if followers is not None and (type(followers) is not int or followers < 0):
        raise PersonaError(f"{where}.followers must be a non-negative integer")
    posted = raw.get("last_public_post")
    if posted is not None:
        posted = _date(posted, f"{where}.last_public_post")
    url = raw.get("public_url")
    if url is not None and not public_reference_url(url):
        raise PersonaError(f"{where}.public_url must be a plain public HTTPS URL")
    return PublicAccount(
        identifier(platform, f"{where} platform"), handle, followers, posted, url
    )


def _creator(value: object, where: str) -> Creator:
    raw = _mapping(value, where, allowed="id name public_professional accounts")
    professional = raw.get("public_professional")
    if not isinstance(professional, bool):
        raise PersonaError(f"{where}.public_professional must be true or false")
    accounts = raw.get("accounts")
    if not isinstance(accounts, dict) or not accounts:
        raise PersonaError(f"{where}.accounts must map platforms to public accounts")
    return Creator(
        id=identifier(raw.get("id"), f"{where}.id"),
        name=_text(raw.get("name"), f"{where}.name"),
        public_professional=professional,
        accounts=tuple(
            _account(platform, account, f"{where}.accounts[{index}]")
            for index, (platform, account) in enumerate(accounts.items(), 1)
        ),
    )


def _validate_panel(panel: tuple[Creator, ...], frozen_on: date) -> None:
    handles: set[tuple[str, str]] = set()
    urls: set[str] = set()
    for index, creator in enumerate(panel, 1):
        where = f"retained panel row {index}"
        if handles & creator.handles:
            raise PersonaError(f"{where} shares a platform handle with another creator")
        handles.update(creator.handles)
        creator_urls = {
            account.public_url.casefold().rstrip("/")
            for account in creator.accounts
            if account.public_url
        }
        if urls & creator_urls:
            raise PersonaError(f"{where} shares a public URL with another creator")
        urls.update(creator_urls)
        if not creator.public_professional:
            raise PersonaError(f"{where} must be a public professional creator")
        if not creator.meets_follower_floor:
            raise PersonaError(
                f"{where} needs at least {FOLLOWER_FLOOR:,} followers on one platform"
            )
        post_ages = [
            (frozen_on - account.last_public_post).days
            for account in creator.accounts
            if account.last_public_post is not None
        ]
        if any(age < 0 for age in post_ages):
            raise PersonaError(f"{where} has a public post date after the freeze date")
        if not any(age <= ACTIVE_DAYS for age in post_ages):
            raise PersonaError(
                f"{where} needs a public post within {ACTIVE_DAYS} days of the freeze date"
            )


def load_study_set(path: Path) -> StudySet:
    """Load a version 1 set and apply the adjacent optout.txt before using its panel."""
    optouts = load_optouts(path.with_name("optout.txt"))
    raw = _mapping(
        _read_yaml(path),
        "study set",
        allowed="set_id version frozen_on personas panel target_orgs task_families",
    )
    set_id = identifier(raw.get("set_id"), "set_id")
    if set_id != path.stem:
        raise PersonaError("set_id must match the file name")
    if type(raw.get("version")) is not int or raw["version"] != 1:
        raise PersonaError("study set version must be 1")
    frozen_on = _date(raw.get("frozen_on"), "frozen_on")
    personas = _items(raw.get("personas"), "personas", _persona)
    if not personas:
        raise PersonaError("personas must contain at least one persona")
    _unique((spec.id for spec in personas), "persona ids")
    orgs = _items(raw.get("target_orgs"), "target_orgs", _org)
    _unique((org.id for org in orgs), "target org ids")
    org_ids = {org.id for org in orgs}
    for index, spec in enumerate(personas, 1):
        if set(spec.target_orgs) - org_ids:
            raise PersonaError(
                f"personas[{index}].target_orgs must reference ids in study target_orgs"
            )
    families = _items(raw.get("task_families"), "task_families", _text)
    if len(families) != len(TASK_FAMILIES) or set(families) != set(TASK_FAMILIES):
        raise PersonaError(
            f"task_families must list each family once ({', '.join(TASK_FAMILIES)})"
        )
    creators = _items(raw.get("panel"), "panel", _creator)
    _unique((creator.id for creator in creators), "panel creator ids")
    panel, optouts = optouts.exclude(creators)
    _validate_panel(panel, frozen_on)
    return StudySet(
        set_id,
        1,
        frozen_on,
        personas,
        panel,
        orgs,
        families,
        optouts,
        len(creators) - len(panel),
    )


def load_set(set_id: str, root: Path | None = None) -> StudySet:
    """Resolve a set id under catalogs/persona without accepting paths as ids."""
    identifier(set_id, "set id")
    return load_study_set((root or module_root()) / SET_DIR / f"{set_id}.yaml")
