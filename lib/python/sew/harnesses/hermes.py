"""Hermes Agent 0.16.0: isolated configuration and SQLite session events."""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from collections.abc import Sequence

import yaml

from .registry import HarnessSpec

QUALIFIED_VERSION = "0.16.0"


def version_refusal(command, env, *, scratch=None):
    """Keep launches on the qualified in-process one-shot implementation."""
    if not isinstance(command, Sequence) or isinstance(command, (str, bytes, os.PathLike)):
        raise TypeError("Hermes version probe command must be an argv sequence")
    if not command:
        raise ValueError("Hermes version probe command cannot be empty")

    requirement = f"Hermes Agent {QUALIFIED_VERSION} required; set SEW_HERMES_BIN to its executable"
    try:
        with tempfile.TemporaryDirectory(prefix="sew-hermes-version-", dir=scratch) as home:
            try:
                result = subprocess.run(
                    [*command, "--version"], cwd=home,
                    env={"PATH": env.get("PATH", os.defpath), "HOME": home,
                         "HERMES_HOME": home, "TMPDIR": home},
                    capture_output=True, encoding="utf-8", errors="replace", timeout=5, check=True,
                )
            except subprocess.TimeoutExpired:
                return f"version check failed (timed out); {requirement}"
            except subprocess.CalledProcessError as exc:
                return f"version check failed (exit code {exc.returncode}); {requirement}"
            except OSError:
                return f"version check failed (could not start probe); {requirement}"
    except OSError:
        return f"version check failed (could not set up or clean up probe home); {requirement}"
    match = re.search(r"^Hermes Agent v(\S+)(?:[ \t]|$)", result.stdout, re.MULTILINE)
    if match is None or not re.fullmatch(r"[0-9][0-9A-Za-z.!+_-]{0,79}", match[1]):
        return f"version unverified; {requirement}"
    if match[1] != QUALIFIED_VERSION:
        return f"unsupported version {match[1]}; {requirement}"
    return None


def arm_spawn(config, contract, server_config, scratch, source_env, *, harness_auth="account"):
    from sew.schema import SchemaError
    from sew.arms import SpawnSurface
    from sew.oss import require_enabled

    if config.harness_args:
        raise SchemaError("Hermes search cells do not accept caller harness arguments")
    settings = require_enabled("hermes", config.model_id, source_env)
    if not config.model_id or not config.model_id.startswith("litellm/"):
        raise SchemaError("Hermes requires an explicit litellm/<route> model")
    if contract.kind == "native":
        raise SchemaError("Hermes supports provider, no-search and GAP code cells only")
    home = scratch / "hermes-home"
    home.mkdir(mode=0o700)
    path = home / "config.yaml"
    route = config.model_id.removeprefix("litellm/")
    toolsets = [f"mcp-{contract.mcp_server_name}"] if contract.kind == "provider" else []
    disabled = (
        "web search x_search vision video image_gen video_gen computer_use "
        "terminal moa skills browser cronjob messaging file tts todo memory "
        "context_engine session_search clarify code_execution delegation "
        "homeassistant kanban discord discord_admin yuanbao feishu_doc "
        "feishu_drive spotify debugging"
    ).split()
    base_url = settings.base_url
    if contract.workspace_profile:
        # A GAP code cell gets the shell and file tools; the bench's portable
        # sandbox confines the whole tree. Hermes expands ${VAR} in its config,
        # so the Linux egress bridge can rewrite a loopback endpoint per launch.
        toolsets = ["terminal", "file", *toolsets]
        disabled = [name for name in disabled if name not in {"terminal", "file"}]
        base_url = "${SEW_LITELLM_BASE_URL}"
    document = {
        "model": {"provider": "custom:searchlight", "default": route},
        "custom_providers": [{"name": "searchlight", "base_url": base_url + "/v1",
                              "key_env": "SEW_LITELLM_API_KEY", "api_mode": "chat_completions"}],
        "mcp_servers": {contract.mcp_server_name: server_config} if contract.kind == "provider" else {},
        "platform_toolsets": {"cli": toolsets},
        "fallback_providers": [],
        # 0.16.0's platform resolver can recover non-configurable built-ins;
        # suppress them explicitly, including every native web path and, for
        # search cells, the shell.
        "agent": {"disabled_toolsets": disabled},
        "memory": {"memory_enabled": False, "user_profile_enabled": False},
    }
    path.write_text(yaml.safe_dump(document, sort_keys=True))
    path.chmod(0o600)
    if contract.workspace_profile:
        selected = ["terminal", "file"] + ([contract.mcp_server_name] if contract.kind == "provider" else [])
        args = ("--ignore-rules", "-t", ",".join(selected))
    elif toolsets:
        args = ("--ignore-rules", "-t", contract.mcp_server_name)
    else:
        args = ("--ignore-rules",)
    return SpawnSurface(contract, args, {"HERMES_HOME": str(home), "HERMES_IGNORE_RULES": "1"}, path)


def usage_parser(row):
    return {"input": int(row.get("input_tokens") or 0),
            "output": int(row.get("output_tokens") or 0),
            "cached_input": int(row.get("cache_read_tokens") or 0),
            "reasoning": int(row.get("reasoning_tokens") or 0)}


SPEC = HarnessSpec(
    id="hermes", label="Hermes Agent", live=True, bin_env="SEW_HERMES_BIN", default_bin="hermes",
    protocol="sew.harnesses.hermes_protocol:HermesProtocol", arm_spawn="sew.harnesses.hermes:arm_spawn",
    forbidden_flags=frozenset({"-z", "--oneshot", "-m", "--model", "--provider", "-t", "--toolsets",
                               "--ignore-user-config", "--resume", "-r", "--continue", "-c", "--skills", "-s",
                               "--accept-hooks", "--yolo", "--worktree", "-w", "--tui", "--cli", "--dev"}),
    native_search=False, oss=True, usage_parser="sew.harnesses.hermes:usage_parser", pricing_key="oss-catalog",
    code_cell_sandbox="portable",
)
