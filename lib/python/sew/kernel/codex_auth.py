"""Resolve Codex credentials supplied to a work unit."""

import json
import os
from dataclasses import dataclass
from pathlib import Path

from ..arms import prepare_arm_spawn
from .contract import decode_json
from .runner import RunnerStop


@dataclass(frozen=True, repr=False)
class CodexUnitAuth:
    api_key: str | None = None
    home: str | None = None
    login: str | None = None
    secrets: tuple[str, ...] = ()

    def prepare_spawn(self, config, scratch):
        surface = prepare_arm_spawn(
            config,
            scratch,
            {"CODEX_HOME": self.home} if self.home else {},
            harness_auth="account" if self.home else "api-key",
        )
        if self.login is not None or self.home is not None:
            with surface.mcp_config_path.open("r+", encoding="utf-8") as config_file:
                original = config_file.read()
                config_file.seek(0)
                config_file.write('cli_auth_credentials_store = "file"\n' + original)
        if self.login is not None:
            path = Path(surface.env["CODEX_HOME"]) / "auth.json"
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(self.login)
        return surface


def resolve_codex_unit_auth(source):
    if key := source.get("OPENAI_API_KEY"):
        return CodexUnitAuth(api_key=key, secrets=(key,))

    login = source.get("WORK_UNIT_CODEX_AUTH_JSON")
    home = source.get("CODEX_HOME") if login is None else None
    try:
        if login is not None:
            document = decode_json(login.encode("utf-8"))
        elif home:
            document = decode_json((Path(home) / "auth.json").read_bytes())
        else:
            raise ValueError
    except (OSError, ValueError, RecursionError):
        raise RunnerStop("held", "sign_in_required") from None

    if not isinstance(document, dict):
        raise RunnerStop("held", "sign_in_required")
    tokens = document.get("tokens")
    access = tokens.get("access_token") if isinstance(tokens, dict) else None
    key = document.get("OPENAI_API_KEY")
    if isinstance(access, str) and access:
        secrets = tuple(
            token for token in (*tokens.values(), key) if isinstance(token, str) and token
        )
    elif home and isinstance(key, str) and key:
        return CodexUnitAuth(api_key=key, secrets=(key,))
    else:
        raise RunnerStop("held", "sign_in_required")
    if login is not None:
        secrets = tuple(
            dict.fromkeys(
                literal
                for value in (login, *secrets)
                for literal in (value, json.dumps(value)[1:-1])
            )
        )
    return CodexUnitAuth(home=home, login=login, secrets=secrets)
