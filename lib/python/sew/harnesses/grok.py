"""Grok Build CLI 1.0.70: live native-search cells and the fleet smoke.

The native arm runs Grok's own web search, web fetch and X search. Provider
(MCP), no-search and GAP code arms stay unavailable until their tool
isolation is qualified.

A native cell runs on an account login home. ``hq grok bench-home`` builds one
and runs the command with ``GROK_HOME`` set to it; the cell gets its own empty
``HOME`` so the CLI's sessions and leader socket stay in the cell's scratch.
"""

import errno
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

from .registry import HarnessSpec

QUALIFIED_VERSION = "1.0.70"
UNAVAILABLE = "unavailable: Grok 1.0.70 search-arm tool isolation is not qualified"

# The tools a native cell's init event may offer. X search runs inside the
# search backend: the CLI reports it as an "X search:" step, never as a tool.
NATIVE_TOOLS = frozenset({"web_search", "web_fetch"})
# Every other 1.0.70 built-in, removed by name. `--tools web_search,web_fetch`
# would also drop the backend's X search, so the arm denies instead of allows.
# GrokProtocol checks the reported tool surface after the process exits.
# The launch-time denylist covers the built-ins known to 1.0.70.
DENIED_TOOLS = (
    "run_terminal_command", "read_file", "search_replace", "list_dir", "grep", "write",
    "kill_command_or_subagent", "get_command_or_subagent_output", "monitor", "todo_write",
    "workflow", "enter_plan_mode", "exit_plan_mode", "ask_user_question", "send_feedback",
    "image_gen", "image_edit", "image_to_video", "reference_to_video",
    "search_tool", "use_tool",
)
# Arguments the arm owns. Native cells refuse every caller argument; this set
# also guards the shared tool-override check.
FORBIDDEN_FLAGS = frozenset(
    {
        "--tools", "--disallowed-tools", "--allow", "--allowed-tools", "--allowedTools",
        "--deny", "--disallowedTools", "--disable-web-search", "--permission-mode",
        "--always-approve", "--agent", "--agents", "--system-prompt-override",
        "--system-prompt", "--rules", "--sandbox", "--add-dir", "--cwd", "-m", "--model",
        "--prompt-file", "--prompt-json", "-p", "--single", "--output-format",
        "-r", "--resume", "-c", "--continue", "-s", "--session-id", "-w", "--worktree",
        "--oauth", "--leader-socket",
    }
)


VERSION_PROBE_TIMEOUT = 5
VERSION_PROBE_ATTEMPTS = 3
# OS errors a busy host can raise for a moment; anything else is final.
TRANSIENT_ERRNOS = frozenset(
    {errno.EAGAIN, errno.EINTR, errno.EIO, errno.ETXTBSY, errno.ENOMEM, errno.EMFILE, errno.ENFILE}
)
_sleep = time.sleep


def _probe_version(binary, env):
    with tempfile.TemporaryDirectory(prefix="sew-grok-version-") as home:
        return subprocess.run(
            [binary, "--version"],
            cwd=home,
            env={"PATH": env.get("PATH", os.defpath), "HOME": home, "TMPDIR": home},
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=VERSION_PROBE_TIMEOUT,
            check=True,
        )


def version_refusal(binary, env):
    """Probe the resolved executable without the account home or task environment.

    A probe that times out or meets a transient OS error is retried against the
    same executable, with a short backoff. A probe that ran and exited nonzero,
    or reported another version, is final.
    """
    requirement = f"Grok Build {QUALIFIED_VERSION} required; set SEW_GROK_BIN to its executable"
    for attempt in range(VERSION_PROBE_ATTEMPTS):
        try:
            result = _probe_version(binary, env)
            break
        except subprocess.TimeoutExpired:
            pass
        except OSError as error:
            if error.errno not in TRANSIENT_ERRNOS:
                return f"version check failed; {requirement}"
        except subprocess.SubprocessError:
            return f"version check failed; {requirement}"
        if attempt + 1 < VERSION_PROBE_ATTEMPTS:
            _sleep(0.5 * 2**attempt)
    else:
        return f"version check failed after {VERSION_PROBE_ATTEMPTS} attempts; {requirement}"
    lines = result.stdout.strip().splitlines()
    match = re.fullmatch(r"(?:grok )?(\S+)(?: \([^)]+\))?", lines[-1]) if lines else None
    if not match or match[1] != QUALIFIED_VERSION:
        return f"unsupported or unverified version; {requirement}"
    return None


def request_usage(usage):
    """Normalize one Messages usage record. Input excludes cache reads/writes."""
    if any(
        type(usage.get(key)) is not int or usage[key] < 0
        for key in (
            "input_tokens",
            "output_tokens",
        )
    ):
        return None
    cached = usage.get("cache_read_input_tokens", 0)
    writes = usage.get("cache_creation_input_tokens", 0)
    if any(type(value) is not int or value < 0 for value in (cached, writes)):
        return None
    prompt = usage["input_tokens"] + cached + writes
    row = {
        "tokens_in": prompt,
        "tokens_cached": cached,
        "tokens_cache_write": writes,
        "tokens_out": usage["output_tokens"],
        "prompt_tokens": prompt,
    }
    details = usage.get("output_tokens_details")
    reasoning = usage.get("reasoning_tokens")
    if reasoning is None and isinstance(details, dict):
        reasoning = details.get("reasoning_tokens", details.get("thinking_tokens"))
    if type(reasoning) is int and reasoning >= 0:
        row["reasoning_tokens"] = reasoning
    return row


def usage_row(usage):
    """Disjoint live-bundle buckets from a Messages usage record.

    Grok's input_tokens excludes cache reads and writes, as Claude's does.
    """
    if not isinstance(usage, dict) or type(usage.get("output_tokens")) is not int:
        return None

    def count(value):
        return value if type(value) is int and value >= 0 else 0

    details = usage.get("output_tokens_details")
    reasoning = usage.get("reasoning_tokens")
    if reasoning is None and isinstance(details, dict):
        reasoning = details.get("reasoning_tokens", details.get("thinking_tokens"))
    output = count(usage["output_tokens"])
    reasoning = min(count(reasoning), output)
    cache_write = count(usage.get("cache_creation_input_tokens"))
    row = {
        "input": count(usage.get("input_tokens")) + cache_write,
        "cached_input": count(usage.get("cache_read_input_tokens")),
        "output": output - reasoning,
        "reasoning": reasoning,
    }
    row["total_billable"] = sum(row.values())
    row["cache_write"] = cache_write
    return row


def spawn_refusal(arm, *, harness_auth="account", model_id=None, harness_args=(), workspace_profile=None):
    """Why a Grok cell cannot launch, from its arguments alone (no files, no subprocess).

    The live adapter and ``run-live-harness --dry-run`` share these checks, so a
    plan never shows a cell the launch would refuse.
    """
    if arm != "native" or workspace_profile:
        return UNAVAILABLE
    if harness_auth != "account":
        return (
            "unavailable: Grok cells run on an account login home; run the cell under "
            "`hq grok bench-home` with --harness-auth account"
        )
    if harness_args:
        return "Grok native cells do not accept caller harness arguments"
    if not model_id:
        return "Grok native cells need an explicit --model"
    return None


def login_home_refusal(env):
    """Why ``env`` names no usable account login home; the launch and the dry-run plan share it."""
    login_home = Path((env or {}).get("GROK_HOME") or "")
    try:
        if login_home.is_absolute() and login_home.is_dir():
            return None
    except OSError as exc:
        return (
            f"unavailable: cannot check the GROK_HOME account login home ({exc.strerror or type(exc).__name__}); "
            "check directory access or use `hq grok bench-home`"
        )
    return (
        "unavailable: GROK_HOME must name an account login home; "
        "`hq grok bench-home` builds one and sets it"
    )


# The Grok process gets runtime settings and its own homes, nothing else. Its
# account login home (GROK_HOME) is its only credential, so any key, inherited or
# caller-supplied, stays out.
TASK_ENV = frozenset(
    {
        "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "TERM", "TZ",
        "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
        "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
        "GROK_HOME",
    }
)
TASK_ENV_PREFIXES = ("LC_",)


def task_environment(env):
    """The Grok task's environment: only the :data:`TASK_ENV` settings of ``env``."""
    return {
        name: value
        for name, value in env.items()
        if name in TASK_ENV or name.startswith(TASK_ENV_PREFIXES)
    }


def arm_spawn(config=None, contract=None, server_config=None, scratch=None, source_env=None,
              *, harness_auth="account"):
    """The native arm's surface: Grok's own search tools, an empty HOME, the login home."""
    from sew.schema import SchemaError

    refusal = spawn_refusal(
        contract.kind if contract is not None else None,
        harness_auth=harness_auth,
        model_id=config.model_id if config is not None else None,
        harness_args=config.harness_args if config is not None else (),
        workspace_profile=contract.workspace_profile if contract is not None else None,
    )
    if refusal:
        raise SchemaError(refusal)
    if refusal := login_home_refusal(source_env):
        raise SchemaError(refusal)
    login_home = source_env["GROK_HOME"]
    from sew.arms import SpawnSurface

    home = Path(scratch) / "grok-user"
    home.mkdir(mode=0o700)
    policy = Path(scratch) / "grok-arm.json"
    policy.write_text(
        json.dumps(
            {
                "arm": "native",
                "tools": sorted(NATIVE_TOOLS),
                "backend_search": ["web", "x"],
                "disallowed_tools": list(DENIED_TOOLS),
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    policy.chmod(0o600)
    args = (
        "--always-approve",
        "--no-auto-update",
        "--no-subagents",
        "--no-memory",
        "--disallowed-tools",
        ",".join(DENIED_TOOLS),
    )
    env = {"HOME": str(home), "TMPDIR": str(home), "GROK_HOME": login_home}
    return SpawnSurface(contract, args, env, policy)


def fleet_cells(*, opt_in=False, timeout=240):
    """Delegate fleet cells, raising SchemaError if the optional adapter cannot load."""
    try:
        from cwp_dispatch.grok_smoke import KINDS, ROLES, run_cell
    except ImportError as exc:
        from sew.schema import SchemaError

        raise SchemaError(
            "unavailable: Grok fleet smoke requires the Agent OS fleet adapter "
            "(cwp_dispatch.grok_smoke); use an entitled fleet host with the "
            "adapter and its dependencies installed and importable"
        ) from exc

    return [
        run_cell(role, kind, opt_in=opt_in, timeout=timeout) for role in ROLES for kind in KINDS
    ]


SPEC = HarnessSpec(
    id="grok",
    label="Grok Build (native arm; search arms unavailable)",
    live=True,
    bin_env="SEW_GROK_BIN",
    default_bin="grok",
    protocol="sew.harnesses.grok_protocol:GrokProtocol",
    arm_spawn="sew.harnesses.grok:arm_spawn",
    forbidden_flags=FORBIDDEN_FLAGS,
    native_search=True,
    usage_parser="sew.harnesses.grok:usage_row",
    pricing_key="price-table",
)
