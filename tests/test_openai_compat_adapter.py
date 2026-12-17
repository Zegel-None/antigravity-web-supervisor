# -*- coding: utf-8 -*-
"""Tests for mcp/transport/openai_compat_adapter.py (native Tool Calling + Governance Guard + Telemetry + Circuit Breaker)."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MCP_DIR = ROOT / "mcp"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

import channel_pool  # noqa: E402
import mode_state  # noqa: E402
from transport.openai_compat_adapter import OpenAICompatApiAdapter  # noqa: E402


def _start_mock_openai_server(responder: Any) -> tuple[ThreadingHTTPServer, str]:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            n = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            status, extra_headers, resp_obj = responder(body)
            raw = json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            for k, v in extra_headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{port}/v1"


def test_native_tool_calling_with_governance_guard_and_telemetry() -> None:
    round_num = {"n": 0}

    def _responder(body: dict[str, Any]) -> tuple[int, dict[str, str], dict[str, Any]]:
        round_num["n"] += 1
        if round_num["n"] == 1:
            return (
                200,
                {},
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "webcodex.edit_project_files",
                                            "arguments": json.dumps({"project": "demo", "changes": [{"path": "protected/locked.py"}]}),
                                        },
                                    },
                                    {
                                        "id": "call_2",
                                        "type": "function",
                                        "function": {
                                            "name": "webcodex.run_shell",
                                            "arguments": json.dumps({"project": "demo", "command": "git push origin main"}),
                                        },
                                    },
                                    {
                                        "id": "call_3",
                                        "type": "function",
                                        "function": {
                                            "name": "webcodex.read_files",
                                            "arguments": json.dumps({"project": "demo", "path": "src/app.py"}),
                                        },
                                    },
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 1200},
                },
            )
        return (
            200,
            {},
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Completed safely.\n[[SUPERVISOR_DONE]]",
                        }
                    }
                ],
                "usage": {"prompt_tokens": 1850},
            },
        )

    srv, base_url = _start_mock_openai_server(_responder)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            telem_file = Path(tmp) / "tool-telemetry.jsonl"
            executed_allowed: list[str] = []

            def _guard_write(path: str) -> dict[str, Any]:
                if "protected/" in path:
                    return {"allowed": False, "error": "protected_asset_write_forbidden"}
                return {"allowed": True}

            def _guard_shell(cmd: str) -> dict[str, Any]:
                if "git push" in cmd:
                    return {"allowed": False, "error": "git_push_forbidden_by_contract"}
                return {"allowed": True}

            def _tool_exec(name: str, args: dict[str, Any]) -> dict[str, Any]:
                executed_allowed.append(name)
                return {"ok": True, "echo": args}

            adapter = OpenAICompatApiAdapter(
                slot_configs={
                    "api-1": {
                        "adapter": "openai_compat_api",
                        "baseUrl": base_url,
                        "model": "gemini-4-neon",
                        "enabled": True,
                    }
                },
                telemetry_path=telem_file,
                guard_write_fn=_guard_write,
                guard_shell_fn=_guard_shell,
            )

            res = adapter.dispatch(
                "api-1",
                "Run safe inspection",
                options={"tools": [{"type": "function", "function": {"name": "webcodex.read_files"}}], "toolExecutor": _tool_exec},
            )
            assert res["ok"] is True
            assert "[[SUPERVISOR_DONE]]" in res["reply"]
            # Protected write and git push were blocked BEFORE reaching _tool_exec!
            assert executed_allowed == ["webcodex.read_files"]
            assert res["promptTokens"] == 1850

            # Telemetry JSONL recorded all 3 calls matching bridge/server.py & governance_probe.py exact schema
            lines = [json.loads(ln) for ln in telem_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            assert len(lines) == 3
            assert lines[0]["status"] == "governance_blocked"
            assert lines[0]["target_paths"] == ["protected/locked.py"]
            assert "duration_ms" in lines[0] and "error_summary" in lines[0]
            assert lines[1]["status"] == "governance_blocked"
            assert "git push" in lines[1].get("cmd_head", "")
            assert lines[2]["status"] == "ok"
            assert lines[2]["target_paths"] == ["src/app.py"]
            # RT1: Canonical bridge-compatible numeric fields must be present (never missing/None)
            for req_k in ("arg_bytes", "resp_text_bytes", "resp_image_count", "resp_image_bytes"):
                assert isinstance(lines[2].get(req_k), int), (req_k, lines[2])
            # Verify governance_probe reads these telemetry rows identically to bridge/server.py
            import governance_probe as gprobe

            rows, cursor = gprobe._read_incremental_telemetry(telem_file, {})
            assert len(rows) == 3 and cursor.get("fingerprint")

            snap = adapter.inspect("api-1")
            assert snap.ok is True
            assert snap.sentinel == "DONE"
            assert snap.context_tokens == 1850
            full = adapter.read_full_reply("api-1")
            assert full["ok"] is True and "Completed safely." in full["text"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_429_and_two_strike_403_circuit_breaker_failover() -> None:
    mode_box = {"status": 429}

    def _responder(_body: dict[str, Any]) -> tuple[int, dict[str, str], dict[str, Any]]:
        if mode_box["status"] == 429:
            return 429, {"Retry-After": "120"}, {"error": "Reached your daily limit"}
        return 403, {}, {"error": "Account access denied"}

    srv, base_url = _start_mock_openai_server(_responder)
    try:
        adapter = OpenAICompatApiAdapter(
            slot_configs={
                "api-iso": {
                    "adapter": "openai_compat_api",
                    "baseUrl": base_url,
                    "model": "gemini-4-neon",
                    "enabled": True,
                }
            }
        )

        r429 = adapter.dispatch("api-iso", "hello")
        assert r429["ok"] is False
        assert r429["httpStatus"] == 429
        assert r429["retryable"] is True
        assert r429["cooldown"]["kind"] == "daily"

        # 2 consecutive HTTP 403s trip circuit breaker -> ChannelPool fails over to browser_ext!
        mode_box["status"] = 403
        r1 = adapter.dispatch("api-iso", "try 1")
        assert r1["ok"] is False and r1["circuitBroken"] is False
        r2 = adapter.dispatch("api-iso", "try 2")
        assert r2["ok"] is False and r2["circuitBroken"] is True

        # Subsequent call fails fast with circuitBroken=True and retryable=True
        r3 = adapter.dispatch("api-iso", "try 3")
        assert r3["ok"] is False and r3["circuitBroken"] is True and r3["retryable"] is True

        # Reset circuit via intervene
        rst = adapter.intervene("api-iso", "clear_circuit")
        assert rst["ok"] is True and rst["reset"] is True

        # Disabled slot must be refused
        adapter.configure_slot("api-off", {"adapter": "openai_compat_api", "baseUrl": base_url, "model": "m", "enabled": False})
        r_off = adapter.dispatch("api-off", "nope")
        assert r_off["ok"] is False and "disabled" in r_off["error"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_pool_failover_from_broken_api_slot_back_to_browser_ext() -> None:
    def _responder(_body: dict[str, Any]) -> tuple[int, dict[str, str], dict[str, Any]]:
        return 403, {}, {"error": "WAA rejected"}

    srv, base_url = _start_mock_openai_server(_responder)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            sf = Path(tmp) / "supervisor-mode.json"
            mode_state.update_mode_state(mode="host", path=sf)
            mode_state.register_pool_slot(
                "slot-api-primary",
                {"adapter": "openai_compat_api", "accountKey": "iso", "baseUrl": base_url, "model": "m", "priority": 5, "enabled": True},
                roles=["worker"],
                path=sf,
            )
            mode_state.register_pool_slot(
                "slot-browser-fallback",
                {"adapter": "browser_ext", "accountKey": "edge-default", "channelMode": "aistudio_build", "tabId": 555, "priority": 20, "enabled": True},
                roles=["worker"],
                path=sf,
            )

            api_ad = OpenAICompatApiAdapter(
                slot_configs={
                    "slot-api-primary": {"adapter": "openai_compat_api", "baseUrl": base_url, "model": "m", "enabled": True}
                }
            )

            class _BrowserStub:
                adapter_id = "browser_ext"
                adapter_kind = "browser_ext"

                def manifest(self) -> dict[str, Any]:
                    return {"id": "browser_ext", "kind": "browser_ext", "supportsChannels": ["aistudio_build"]}

                def dispatch(self, slot_ref: Any, prompt: str, **kwargs: Any) -> dict[str, Any]:
                    return {"ok": True, "handledBy": "real-edge-browser", "tabId": slot_ref}

            reg = channel_pool.AdapterRegistry()
            reg.register(api_ad)
            reg.register(_BrowserStub())  # type: ignore[arg-type]
            pool = channel_pool.ChannelPool(reg, state_path=sf)

            def _run(slot: dict[str, Any], ad: Any) -> dict[str, Any]:
                ref = slot["tabId"] if slot["adapter"] == "browser_ext" else slot["slotId"]
                return ad.dispatch(ref, "do work")

            out = pool.execute_with_failover("worker", _run, max_retries=2)
            assert out["ok"] is True
            assert out["handledBy"] == "real-edge-browser"
            assert out["slotId"] == "slot-browser-fallback"
            assert len(out["failoverHistory"]) == 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_pending_tool_calls_returned_when_no_executor() -> None:
    def _responder(_body: dict[str, Any]) -> tuple[int, dict[str, str], dict[str, Any]]:
        return (
            200,
            {},
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {"id": "tc-9", "type": "function", "function": {"name": "read_files", "arguments": "{}"}}
                            ],
                        }
                    }
                ]
            },
        )

    srv, base_url = _start_mock_openai_server(_responder)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            telem_file = Path(tmp) / "tool-telemetry.jsonl"
            ad = OpenAICompatApiAdapter(
                slot_configs={"api-noexec": {"adapter": "openai_compat_api", "baseUrl": base_url, "model": "m", "enabled": True}},
                telemetry_path=telem_file,
            )
            res = ad.dispatch("api-noexec", "inspect")
            assert res["ok"] is True
            assert len(res.get("pendingToolCalls") or []) == 1
            assert res["pendingToolCalls"][0]["id"] == "tc-9"

            # Regression Audit-B5: exhausting max_tool_rounds returns ok=False (max_tool_rounds_exceeded), not ok=True with empty reply
            res_max = ad.dispatch(
                "api-noexec",
                "loop forever",
                options={"maxToolRounds": 2, "toolExecutor": lambda _n, _a: {"ok": True}},
            )
            assert res_max["ok"] is False and "max_tool_rounds_exceeded" in res_max["error"]
            assert telem_file.exists(), "Isolated telemetry file must capture tool calls without touching user home"
    finally:
        srv.shutdown()
        srv.server_close()


def test_session_trim_never_orphans_tool_message() -> None:
    """Regression H18: MAX_SESSION_MESSAGES trimming never leaves role='tool' immediately after system."""
    def _responder(_body: dict[str, Any]) -> tuple[int, dict[str, str], dict[str, Any]]:
        return 200, {}, {"choices": [{"message": {"role": "assistant", "content": "done"}}]}

    srv, base_url = _start_mock_openai_server(_responder)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            ad = OpenAICompatApiAdapter(
                slot_configs={"api-trim": {"adapter": "openai_compat_api", "baseUrl": base_url, "model": "m", "enabled": True}},
                telemetry_path=Path(tmp) / "t.jsonl",
            )
            # Pre-seed 180 messages so after adding user+assistant (182), naive slice -(119:) lands on role='tool'
            msgs: list[dict[str, Any]] = [{"role": "system", "content": "sys"}]
            for i in range(60):
                msgs.append({"role": "user", "content": f"u{i}"})
                msgs.append({"role": "assistant", "content": "", "tool_calls": [{"id": f"c{i}", "type": "function", "function": {"name": "f", "arguments": "{}"}}]})
                msgs.append({"role": "tool", "tool_call_id": f"c{i}", "name": "f", "content": "ok"})
            ad._sessions["api-trim"]["messages"] = msgs
            res = ad.dispatch("api-trim", "final_q")
            assert res["ok"] is True
            kept = ad._sessions["api-trim"]["messages"]
            assert kept[0]["role"] == "system"
            assert kept[1]["role"] != "tool", f"Orphaned tool message after system: {kept[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


if __name__ == "__main__":
    tests = [
        test_native_tool_calling_with_governance_guard_and_telemetry,
        test_429_and_two_strike_403_circuit_breaker_failover,
        test_pool_failover_from_broken_api_slot_back_to_browser_ext,
        test_pending_tool_calls_returned_when_no_executor,
        test_session_trim_never_orphans_tool_message,
    ]
    for fn in tests:
        fn()
    print(f"ALL OPENAI COMPAT ADAPTER TESTS PASSED ({len(tests)}/{len(tests)})!")
