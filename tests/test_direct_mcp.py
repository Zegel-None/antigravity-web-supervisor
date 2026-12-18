# -*- coding: utf-8 -*-
"""Tests for the direct browser MCP channel configuration helper."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "enable_direct_mcp.py"


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "proxy.json"
        original = {
            "mcpServers": {
                "webcodex": {
                    "type": "stdio",
                    "command": "python",
                    "args": ["-u", "bridge/server.py"],
                }
            },
            "unrelated": {"keep": True},
        }
        cfg.write_text(json.dumps(original, indent=2), encoding="utf-8")

        # dry-run does not alter the file
        res = _run(["--config", str(cfg), "--dry-run"])
        assert res.returncode == 0, res.stderr
        assert json.loads(cfg.read_text(encoding="utf-8")) == original

        # add the supervisor entry, preserving the webcodex entry and backup
        res = _run(["--config", str(cfg), "--python", "python"])
        assert res.returncode == 0, res.stderr
        data = json.loads(cfg.read_text(encoding="utf-8"))
        servers = data["mcpServers"]
        assert "web-supervisor" in servers, servers
        assert servers["web-supervisor"]["args"] == [str(ROOT / "mcp" / "supervisor_mcp.py")]
        assert servers["web-supervisor"]["env"]["WEB_SUPERVISOR_CALLER"] == "browser"
        assert servers["webcodex"] == original["mcpServers"]["webcodex"]
        assert data["unrelated"] == {"keep": True}
        assert list(Path(tmp).glob("proxy.json.bak-*")), "missing config backup"

        # check succeeds when the entry exists
        res = _run(["--config", str(cfg), "--check"])
        assert res.returncode == 0, res.stdout + res.stderr

        # idempotent re-run does not create another entry or change the file
        before = cfg.read_text(encoding="utf-8")
        res = _run(["--config", str(cfg), "--python", "python"])
        assert res.returncode == 0, res.stderr
        assert cfg.read_text(encoding="utf-8") == before

        # check fails when the named entry exists but points at the wrong script
        stale = json.loads(cfg.read_text(encoding="utf-8"))
        stale["mcpServers"]["web-supervisor"]["args"] = ["D:/old-copy/mcp/supervisor_mcp.py"]
        cfg.write_text(json.dumps(stale, indent=2), encoding="utf-8")
        res = _run(["--config", str(cfg), "--check"])
        assert res.returncode == 1, res.stdout + res.stderr
        res = _run(["--config", str(cfg), "--python", "python"])
        assert res.returncode == 0, res.stderr
        res = _run(["--config", str(cfg), "--check"])
        assert res.returncode == 0, res.stdout + res.stderr

        # remove restores the original server set and check fails
        res = _run(["--config", str(cfg), "--remove"])
        assert res.returncode == 0, res.stderr
        data = json.loads(cfg.read_text(encoding="utf-8"))
        assert data["mcpServers"] == original["mcpServers"]
        assert data["unrelated"] == {"keep": True}
        res = _run(["--config", str(cfg), "--check"])
        assert res.returncode == 1, res.stdout + res.stderr

    print("DIRECT_MCP_TESTS_OK")
    return 0


def test_direct_mcp_suite():
    import importlib.util, pathlib, subprocess
    py315 = pathlib.Path(r"C:\Python315\python.exe")
    if importlib.util.find_spec("tiktoken") is None and py315.is_file():
        r = subprocess.run([str(py315), str(pathlib.Path(__file__).resolve())], capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert r.returncode == 0, r.stdout + r.stderr
    else:
        assert main() == 0


if __name__ == "__main__":
    raise SystemExit(main())
