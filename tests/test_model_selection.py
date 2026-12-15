# -*- coding: utf-8 -*-
"""Unit tests for the web_intervene(select_model) MCP handler."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "mcp"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import supervisor_mcp as sup  # noqa: E402


def _handle(args: dict):
    calls: list[tuple[str, dict]] = []

    def fake_rpc(action: str, **kwargs):
        calls.append((action, kwargs))
        return {"ok": True}

    original = sup._rpc
    sup._rpc = fake_rpc
    try:
        result = sup._handle_tool_call("web_intervene", args)
    finally:
        sup._rpc = original
    return result, calls


def main() -> int:
    tools = {tool["name"]: tool for tool in sup.TOOLS}
    schema = tools["web_intervene"]["inputSchema"]
    assert "select_model" in schema["properties"]["action"]["enum"]
    assert schema["properties"]["model"]["enum"] == ["neon", "carbon", "hydrogen"]

    for model in ("neon", "carbon", "hydrogen"):
        result, calls = _handle({"tab_id": 123, "action": "select_model", "model": model})
        assert result == {"ok": True}, result
        assert calls == [
            (
                "intervene",
                {
                    "tab_id": 123,
                    "payload": {"interveneAction": "select_model", "model": model},
                    "timeout_sec": 45.0,
                },
            )
        ], calls

    result, calls = _handle({"tab_id": 123, "action": "select_model", "model": "oxygen"})
    assert result["ok"] is False and result["error"] == "invalid_model", result
    assert calls == []

    result, calls = _handle({"tab_id": 123, "action": "select_model"})
    assert result["ok"] is False and result["error"] == "invalid_model", result
    assert calls == []

    print("MODEL_SELECTION_TESTS_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
