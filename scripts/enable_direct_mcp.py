#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Expose the existing web-supervisor MCP server to the browser MCP proxy.

The browser extension connects to a single MCP SuperAssistant proxy (SSE port
3006 in the reference setup). That proxy already aggregates multiple MCP
servers and prefixes every tool with its server name. This script adds (or
removes) the repository's existing `mcp/supervisor_mcp.py` as one of those
servers, so Gemini Web and AI Studio Build can call `web-supervisor.web_*`
tools directly instead of having a host agent relay messages between them.

Only the proxy configuration file is edited. The running proxy reads the file
at startup and must be restarted separately; this script never starts or stops
processes and never changes the extension.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SERVER_NAME = "web-supervisor"
DEFAULT_SUPERVISOR = REPO_ROOT / "mcp" / "supervisor_mcp.py"


def default_proxy_config() -> Path:
    """Return the usual MCP SuperAssistant proxy config path for this OS."""
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            return Path(local) / "mcp-superassistant-webcodex.json"
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        if xdg:
            return Path(xdg) / "mcp-superassistant-webcodex.json"
        return Path.home() / ".config" / "mcp-superassistant-webcodex.json"
    return Path.home() / ".mcp-superassistant-webcodex.json"


def build_entry(python: str, supervisor_script: Path, context_limit: str = "200000") -> dict[str, Any]:
    """Build the stdio MCP server entry consumed by the proxy."""
    return {
        "type": "stdio",
        "command": python,
        "args": [str(supervisor_script)],
        "env": {
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "WEB_SUPERVISOR_CALLER": "browser",
            "WEB_SUPERVISOR_CONTEXT_LIMIT": str(context_limit),
            "NO_PROXY": "localhost,127.0.0.1,::1",
            "no_proxy": "localhost,127.0.0.1,::1",
        },
    }


def load_config(path: Path) -> dict[str, Any]:
    """Read a proxy config or return an empty skeleton when it is missing."""
    if not path.exists():
        return {"mcpServers": {}}
    with path.open("r", encoding="utf-8-sig") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise SystemExit(f"invalid config (top level is not an object): {path}")
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise SystemExit(f"invalid config (mcpServers is not an object): {path}")
    return data


def backup_path_for(path: Path) -> Path:
    """Return a unique timestamped backup path next to the config file."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = path.with_name(f"{path.name}.bak-{stamp}")
    index = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.bak-{stamp}-{index}")
        index += 1
    return candidate


def write_config(path: Path, data: dict[str, Any]) -> Path | None:
    """Atomically write the config and return the backup path, if one was made."""
    path.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if path.exists():
        backup = backup_path_for(path)
        shutil.copy2(path, backup)
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        newline="\n",
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
        delete=False,
    ) as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        temp_path = Path(handle.name)
    os.replace(temp_path, path)
    return backup


def find_by_script(servers: dict[str, Any], script: Path) -> list[str]:
    """Return server names whose args reference the supervisor script."""
    target = str(script).replace("\\", "/").lower()
    hits: list[str] = []
    for name, entry in servers.items():
        if not isinstance(entry, dict):
            continue
        args = entry.get("args")
        if not isinstance(args, list):
            continue
        if any(str(arg).replace("\\", "/").lower() == target for arg in args):
            hits.append(str(name))
    return hits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        type=Path,
        default=default_proxy_config(),
        help="MCP SuperAssistant proxy config path (default: %(default)s)",
    )
    parser.add_argument("--server-name", default=DEFAULT_SERVER_NAME)
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--supervisor-script", type=Path, default=DEFAULT_SUPERVISOR)
    parser.add_argument(
        "--context-limit",
        default=(os.environ.get("WEB_SUPERVISOR_CONTEXT_LIMIT") or "200000").strip() or "200000",
        help="Context token cap passed to WEB_SUPERVISOR_CONTEXT_LIMIT (default: %(default)s)",
    )
    parser.add_argument("--remove", action="store_true", help="remove the web-supervisor entry")
    parser.add_argument("--check", action="store_true", help="only verify the entry; exit 1 when missing")
    parser.add_argument("--dry-run", action="store_true", help="print the result without writing")
    args = parser.parse_args(argv)

    config_path = args.config.expanduser().resolve()
    supervisor_script = args.supervisor_script.expanduser().resolve()
    if not supervisor_script.is_file():
        print(f"ERROR: supervisor script not found: {supervisor_script}", file=sys.stderr)
        return 2

    try:
        data = load_config(config_path)
    except (OSError, ValueError) as exc:
        print(f"ERROR: cannot read {config_path}: {exc}", file=sys.stderr)
        return 2
    servers = data.setdefault("mcpServers", {})

    if args.check:
        present = args.server_name in find_by_script(servers, supervisor_script)
        if present:
            env_map = servers.get(args.server_name, {}).get("env")
            caller_val = str(env_map.get("WEB_SUPERVISOR_CALLER", "")).strip().lower() if isinstance(env_map, dict) else ""
            if caller_val != "browser":
                print(
                    f"STALE_CALLER: {config_path} has mcpServers.{args.server_name}, "
                    f"but env.WEB_SUPERVISOR_CALLER is {caller_val!r} instead of 'browser'",
                    file=sys.stderr,
                )
                return 1
            print(f"OK: {config_path} has mcpServers.{args.server_name} running {supervisor_script} (caller=browser)")
            return 0
        if args.server_name in servers:
            print(
                f"STALE: {config_path} has mcpServers.{args.server_name}, "
                f"but it does not run {supervisor_script}",
                file=sys.stderr,
            )
        else:
            print(
                f"MISSING: {config_path} has no mcpServers.{args.server_name}",
                file=sys.stderr,
            )
        return 1

    if args.remove:
        removed = False
        if args.server_name in servers:
            servers.pop(args.server_name, None)
            removed = True
        for name in find_by_script(servers, supervisor_script):
            servers.pop(name, None)
            removed = True
        if not removed:
            print(f"unchanged: {config_path} has no supervisor server entry")
            return 0
        if args.dry_run:
            print(f"dry-run: would remove web-supervisor from {config_path}")
            return 0
        backup = write_config(config_path, data)
        print(f"removed web-supervisor from {config_path} (backup: {backup})")
        return 0

    entry = build_entry(args.python, supervisor_script, context_limit=args.context_limit)
    previous = servers.get(args.server_name)
    changed = previous != entry
    servers[args.server_name] = entry
    if args.dry_run:
        print(json.dumps({"config": str(config_path), "server": args.server_name, "entry": entry}, ensure_ascii=False, indent=2))
        return 0
    if not changed:
        print(f"unchanged: {config_path} already has the expected {args.server_name} entry")
        return 0
    backup = write_config(config_path, data)
    print(f"updated {config_path}: added/updated mcpServers.{args.server_name} (backup: {backup})")
    print("restart the MCP SuperAssistant proxy so it loads the new server; the extension will reconnect.")
    print(f"browser pages will see the tools as {args.server_name}.web_*")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
