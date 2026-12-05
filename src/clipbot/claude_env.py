"""Environment hygiene for the claude_code judge backend.

The Agent SDK spawns the Claude Code CLI with this process's environment. To make
sure judge calls use the machine's Claude Code login (subscription) and never
per-token API billing or a parent desktop-app session's proxy, we strip:
  * ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN  (would switch billing to the API)
  * when launched from inside a Claude Code host session: ANTHROPIC_BASE_URL and
    CLAUDE_CODE_* / CLAUDECODE (host-scoped proxy + session plumbing)
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from .media import CREATE_NO_WINDOW

_BILLING_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def inside_claude_host() -> bool:
    return bool(os.environ.get("CLAUDE_CODE_HOST_SESSION_ID") or os.environ.get("CLAUDECODE"))


def sanitize_env_for_claude_code() -> list[str]:
    """Mutates os.environ; returns the names removed (never values)."""
    removed: list[str] = []
    host = inside_claude_host()
    for k in list(os.environ):
        drop = k in _BILLING_VARS
        if host and (k == "ANTHROPIC_BASE_URL" or k == "CLAUDECODE" or k.startswith("CLAUDE_CODE_")
                     or k.startswith("CLAUDE_AGENT_SDK")):
            drop = True
        if drop:
            del os.environ[k]
            removed.append(k)
    return removed


def bundled_cli() -> Path | None:
    try:
        import claude_agent_sdk

        p = Path(claude_agent_sdk.__file__).parent / "_bundled" / ("claude.exe" if os.name == "nt" else "claude")
        return p if p.exists() else None
    except Exception:
        return None


def auth_status() -> dict:
    """`claude auth status` (JSON) from the SDK's bundled CLI, with a sanitized env."""
    cli = bundled_cli()
    if cli is None:
        return {"loggedIn": False, "error": "bundled claude CLI not found in claude_agent_sdk"}
    env = dict(os.environ)
    for k in list(env):
        if k in _BILLING_VARS or k == "ANTHROPIC_BASE_URL" or k == "CLAUDECODE" or k.startswith("CLAUDE_CODE_"):
            env.pop(k)
    cp = subprocess.run([str(cli), "auth", "status"], capture_output=True, timeout=60, env=env,
                        creationflags=CREATE_NO_WINDOW)
    try:
        return json.loads(cp.stdout.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return {"loggedIn": False, "error": (cp.stdout + cp.stderr).decode("utf-8", "replace")[-500:]}
