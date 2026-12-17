# -*- coding: utf-8 -*-
"""Regression tests for Gemini/Build zero-intelligence-loss quota optimizations (P0-1..P1-3)."""

from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

# Isolate MCP_SUPERASSISTANT_DIR BEFORE importing bridge/server.py or supervisor_mcp.py
# so unit tests NEVER write fake telemetry/logs into live ~/mcp-superassistant/ (RT1).
_TEST_ISOLATED_HOME = Path(tempfile.mkdtemp(prefix="test_quota_opt_home_"))
os.environ["MCP_SUPERASSISTANT_DIR"] = str(_TEST_ISOLATED_HOME)
atexit.register(lambda: shutil.rmtree(_TEST_ISOLATED_HOME, ignore_errors=True))

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "mcp"))
sys.path.insert(0, str(_ROOT / "bridge"))

import mode_state  # noqa: E402
import supervisor_mcp as sup  # noqa: E402
import server as bridge_srv  # noqa: E402


class _FakeUpstreamClient:
    """Minimal mock UpstreamClient for testing bridge/server.py quota guards."""

    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.next_responses: list[dict[str, Any]] = []

    def list_projects(self, force_refresh: bool = False) -> list[dict[str, str]]:
        return [
            {
                "ref": "~p1",
                "full_id": "proj:rag",
                "name": "RAG-Retrieval",
                "path": str(self.project_root),
                "status": "ready",
            }
        ]

    def resolve_project_root(self, project_ref: str) -> Path:
        if project_ref in ("~p1", "proj:rag", "RAG-Retrieval"):
            return self.project_root
        raise ValueError(f"Unknown project: {project_ref}")

    def request(self, method: str, params: dict[str, Any], req_id: Any = None) -> dict[str, Any]:
        self.calls.append((method, json.loads(json.dumps(params))))
        if self.next_responses:
            return self.next_responses.pop(0)
        return {"result": {"content": [{"type": "text", "text": "ok"}], "isError": False}}


def test_p0_1_browser_supervise_long_poll_and_compact_circuit_breaker() -> None:
    prev_rpc = sup._rpc
    prev_step = sup._SUPERVISE_LONG_POLL_STEP_SEC
    prev_caller = os.environ.get("WEB_SUPERVISOR_CALLER")
    prev_mode = os.environ.get("WEB_SUPERVISOR_MODE_FILE")

    with tempfile.TemporaryDirectory() as tmp:
        sf = Path(tmp) / "supervisor-mode.json"
        os.environ["WEB_SUPERVISOR_MODE_FILE"] = str(sf)
        mode_state.update_mode_state(mode="direct", director_tab_id=101, worker_tab_id=202, path=sf)
        os.environ["WEB_SUPERVISOR_CALLER"] = "browser"
        sup._BROWSER_SUPERVISE_BUSY_STREAK.clear()
        sup._SUPERVISE_LONG_POLL_STEP_SEC = 0.05

        try:
            # Case A: Worker finishes DURING the 0-token long-poll -> returns full completed reply in 1 turn!
            poll_count = {"n": 0}

            def _finish_soon_rpc(action: str, tab_id: int | None = None, payload: Any = None, timeout_sec: float = 25.0) -> dict[str, Any]:
                poll_count["n"] += 1
                if poll_count["n"] <= 2:
                    return {
                        "ok": True,
                        "state": "generating",
                        "turnCount": 5,
                        "lastReplyLen": 100,
                        "contextTokens": 120000,
                        "contextTokenSource": "aistudio_server_rpc",
                        "contextModel": "gemini-4-neon",
                        "channelMode": "aistudio_build_app",
                    }
                return {
                    "ok": True,
                    "state": "idle",
                    "turnCount": 6,
                    "lastReplyLen": 600,
                    "lastReplyTail": "All tests passed.\n[[SUPERVISOR_DONE]]",
                    "sentinel": "DONE",
                    "contextTokens": 125000,
                    "contextTokenSource": "aistudio_server_rpc",
                    "contextModel": "gemini-4-neon",
                    "channelMode": "aistudio_build_app",
                }

            sup._rpc = _finish_soon_rpc  # type: ignore[assignment]
            res_done = sup._handle_tool_call("web_supervise_worker", {"tab_id": 202, "max_wait_sec": 1})
            assert res_done["ok"] is True
            assert res_done.get("compactBusyMode") is not True
            assert res_done["diagnosis"] == "done_sentinel", res_done
            assert poll_count["n"] >= 3

            # Case B: Worker stays working -> Poll #1 waits & returns compact still_busy; Poll #2 trips circuit breaker!
            def _always_busy_rpc(action: str, tab_id: int | None = None, payload: Any = None, timeout_sec: float = 25.0) -> dict[str, Any]:
                return {
                    "ok": True,
                    "state": "generating",
                    "turnCount": 7,
                    "lastReplyLen": 200,
                    "lastReplyTail": "X" * 3000,
                    "recentTurns": [{"role": "model", "text": "Y" * 3000}],
                    "contextTokens": 230000,
                    "contextTokenSource": "aistudio_server_rpc",
                    "contextModel": "gemini-4-carbon",
                    "channelMode": "aistudio_build_app",
                }

            sup._rpc = _always_busy_rpc  # type: ignore[assignment]
            r1 = sup._handle_tool_call("web_supervise_worker", {"tab_id": 202, "max_wait_sec": 0})
            assert r1["ok"] is True and r1["compactBusyMode"] is True
            assert r1["status"] == "still_busy" and r1["consecutiveBusyPolls"] == 1
            assert "recentTurns" not in r1["worker"]
            assert len(json.dumps(r1, ensure_ascii=False)) < 800
            assert r1["worker"]["costTier"] == "long_context_2x(200K-350K)"

            r2 = sup._handle_tool_call("web_supervise_worker", {"tab_id": 202, "max_wait_sec": 0})
            assert r2["ok"] is True and r2["status"] == "still_busy_stop_polling"
            assert r2["consecutiveBusyPolls"] == 2
            assert "STOP POLLING" in r2["nextAction"]
        finally:
            sup._rpc = prev_rpc
            sup._SUPERVISE_LONG_POLL_STEP_SEC = prev_step
            sup._BROWSER_SUPERVISE_BUSY_STREAK.clear()
            if prev_caller is None:
                os.environ.pop("WEB_SUPERVISOR_CALLER", None)
            else:
                os.environ["WEB_SUPERVISOR_CALLER"] = prev_caller
            if prev_mode is None:
                os.environ.pop("WEB_SUPERVISOR_MODE_FILE", None)
            else:
                os.environ["WEB_SUPERVISOR_MODE_FILE"] = prev_mode


def test_p0_2_observe_jobs_and_run_shell_wait_floors() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        client = _FakeUpstreamClient(Path(tmp))
        # observe_jobs with omitted wait_secs -> upgraded to 55s Stage 1 + Stage 2 continuation!
        client.next_responses = [
            {"result": {"content": [{"type": "text", "text": json.dumps({"jobs": [{"job_id": "j1", "status": "running", "resume_token": "tok2"}]})}], "isError": False}},
            {"result": {"content": [{"type": "text", "text": json.dumps({"jobs": [{"job_id": "j1", "status": "completed"}]})}], "isError": False}},
        ]
        out = bridge_srv.handle_rpc_request(
            client,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "webcodex.observe_jobs", "arguments": {"project": "RAG-Retrieval", "job_ids": ["j1"]}}},
        )
        assert out["result"]["isError"] is False
        assert len(client.calls) == 2
        assert client.calls[0][1]["arguments"]["wait_secs"] == 55
        assert client.calls[1][1]["arguments"]["wait_secs"] >= 45

        # run_shell sync_wait_secs=10 -> floor raised to 55; sync_wait_secs=0 untouched!
        client.calls.clear()
        bridge_srv.handle_rpc_request(
            client,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "webcodex.run_shell", "arguments": {"project": "RAG-Retrieval", "command": "echo hi", "sync_wait_secs": 10}}},
        )
        assert client.calls[0][1]["arguments"]["sync_wait_secs"] == 55
        client.calls.clear()
        bridge_srv.handle_rpc_request(
            client,
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "webcodex.run_shell", "arguments": {"project": "RAG-Retrieval", "command": "echo bg", "sync_wait_secs": 0}}},
        )
        assert client.calls[0][1]["arguments"]["sync_wait_secs"] == 0


def test_p0_3_read_files_safe_session_dedup_and_p1_2_unknown_project_hint() -> None:
    bridge_srv._clear_read_files_dedup_cache()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        big_file = root / "big_module.py"
        big_text = ("def foo():\n    return 42\n" * 3000)  # ~72 KB
        big_file.write_text(big_text, encoding="utf-8")

        client = _FakeUpstreamClient(root)
        # 1. First read (>=60KB, no line range): full text returned + non-truncating quota tip
        client.next_responses = [{"result": {"content": [{"type": "text", "text": big_text}], "isError": False}}]
        r1 = bridge_srv.handle_rpc_request(
            client,
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "webcodex.read_files",
                    "arguments": {"project": "RAG-Retrieval", "session_id": "sess-A", "items": [{"path": "big_module.py"}]},
                },
            },
        )
        assert len(client.calls) == 1
        assert r1["result"]["content"][0]["text"] == big_text
        assert "[quota_tip]" in r1["result"]["content"][-1]["text"]

        # 2. Exact same file/range/session_id while unchanged on disk -> DEDUP HIT (0 upstream call, tiny stub!)
        r2 = bridge_srv.handle_rpc_request(
            client,
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "webcodex.read_files",
                    "arguments": {"project": "RAG-Retrieval", "session_id": "sess-A", "items": [{"path": "big_module.py"}]},
                },
            },
        )
        assert len(client.calls) == 1  # NO upstream call!
        stub = json.loads(r2["result"]["content"][0]["text"])
        assert stub["dedup_unchanged"] is True and stub["saved_bytes"] >= 60000

        # 3. Different session_id (e.g., after new_session) -> MISS (never serves stale stub across rotations!)
        client.next_responses = [{"result": {"content": [{"type": "text", "text": big_text}], "isError": False}}]
        r3 = bridge_srv.handle_rpc_request(
            client,
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "webcodex.read_files",
                    "arguments": {"project": "RAG-Retrieval", "session_id": "sess-B", "items": [{"path": "big_module.py"}]},
                },
            },
        )
        assert len(client.calls) == 2 and r3["result"]["content"][0]["text"] == big_text

        # 4. File modified on disk -> MISS in sess-A!
        time.sleep(0.02)
        big_file.write_text(big_text + "\n# edited\n", encoding="utf-8")
        client.next_responses = [{"result": {"content": [{"type": "text", "text": big_text + "\n# edited\n"}], "isError": False}}]
        r4 = bridge_srv.handle_rpc_request(
            client,
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {
                    "name": "webcodex.read_files",
                    "arguments": {"project": "RAG-Retrieval", "session_id": "sess-A", "items": [{"path": "big_module.py"}]},
                },
            },
        )
        assert len(client.calls) == 3

        # 5. force_reread=True bypasses dedup and is stripped before forwarding to upstream!
        client.next_responses = [{"result": {"content": [{"type": "text", "text": big_text}], "isError": False}}]
        bridge_srv.handle_rpc_request(
            client,
            {
                "jsonrpc": "2.0",
                "id": 14,
                "method": "tools/call",
                "params": {
                    "name": "webcodex.read_files",
                    "arguments": {"project": "RAG-Retrieval", "session_id": "sess-A", "force_reread": True, "items": [{"path": "big_module.py"}]},
                },
            },
        )
        assert len(client.calls) == 4
        assert "force_reread" not in client.calls[-1][1]["arguments"]

        # 6. P1-2: unknown_project error auto-enriched with registered available_projects!
        client.next_responses = [{"result": {"content": [{"type": "text", "text": '{"success":false,"output":{"error_kind":"unknown_project"}}'}], "isError": True}}]
        r_err = bridge_srv.handle_rpc_request(
            client,
            {
                "jsonrpc": "2.0",
                "id": 15,
                "method": "tools/call",
                "params": {"name": "webcodex.read_files", "arguments": {"project": "D:/wrong/raw/path", "items": [{"path": "a.py"}]}},
            },
        )
        err_txt = r_err["result"]["content"][0]["text"]
        assert "available_projects" in err_txt and "RAG-Retrieval" in err_txt


def test_p1_1_and_p1_3_slim_browser_schemas_cost_tier_and_thinking_default() -> None:
    # P1-1: Browser tool schemas slimmed dramatically (< 7.5 KB vs 16.6 KB previously!)
    btools = sup._tools_for_caller(caller="browser", mode="direct")
    bjson = json.dumps(btools, ensure_ascii=False)
    assert len(bjson) < 7500, f"Browser schema still too large: {len(bjson)} chars"
    assert {t["name"] for t in btools} == set(mode_state.BROWSER_ALLOWED_TOOLS)

    # P1-3: costTier 200K / 350K thresholds
    d1 = {"ok": True, "contextTokens": 150000, "contextTokenSource": "aistudio_server_rpc"}
    sup._enrich_context_tokens(1, d1, fetch_if_missing=False)
    assert d1["costTier"] == "optimal(<200K)" and "costAdvisory" not in d1

    d2 = {"ok": True, "contextTokens": 240000, "contextTokenSource": "aistudio_server_rpc"}
    sup._enrich_context_tokens(1, d2, fetch_if_missing=False)
    assert d2["costTier"] == "long_context_2x(200K-350K)" and "200K" in d2["costAdvisory"]

    d3 = {"ok": True, "contextTokens": 360000, "contextTokenSource": "aistudio_server_rpc"}
    sup._enrich_context_tokens(1, d3, fetch_if_missing=False)
    assert d3["costTier"] == "rotate_now(>=350K)" and "HANDOFF.md" in d3["costAdvisory"]

    # P1-3: Build landing dispatch preserves thinking_level="auto" instead of blindly forcing "max"
    prev_rpc = sup._rpc
    captured: list[dict[str, Any]] = []
    try:
        def _cap_rpc(action: str, tab_id: int | None = None, payload: Any = None, timeout_sec: float = 25.0) -> dict[str, Any]:
            if action == "inspect":
                return {"ok": True, "channelMode": "aistudio_build_landing", "turnCount": 0, "state": "idle"}
            if action == "dispatch":
                captured.append(dict(payload or {}))
                return {"ok": True, "submitted": True}
            return {"ok": True}

        sup._rpc = _cap_rpc  # type: ignore[assignment]
        sup._handle_tool_call("web_dispatch_task", {"tab_id": 202, "prompt": "Fix typo", "wait_mode": "async"})
        assert captured and captured[0]["thinkingLevel"] == "auto"
    finally:
        sup._rpc = prev_rpc


def test_v2_1_tools_list_slim_and_hide_zero_call_tools() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        client = _FakeUpstreamClient(Path(tmp))
        fake_upstream_tools = [
            {
                "name": "project_validate",
                "description": "Long unused tool " * 40,
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "project_build",
                "description": "Long unused build " * 40,
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "read_files",
                "description": "Read files from disk. " + ("Very verbose prose explanation. " * 20),
                "_meta": {"noise": "drop"},
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project": {"type": "string", "description": "Project handle. " + ("Extra prose " * 20)},
                        "mode": {"type": "string", "enum": ["a", "b"], "description": "Mode."},
                    },
                    "required": ["project"],
                },
            },
        ]
        client.next_responses = [{"result": {"tools": fake_upstream_tools}}]
        res = bridge_srv.handle_rpc_request(client, {"jsonrpc": "2.0", "id": 20, "method": "tools/list", "params": {}})
        tools = res["result"]["tools"]
        names = {t["name"] for t in tools}
        assert "project_validate" not in names and "project_build" not in names
        assert {"read_files", "read_code_outline", "patch_file", "read_media", "render_pdf_pages"}.issubset(names)
        rf = next(t for t in tools if t["name"] == "read_files")
        assert "_meta" not in rf
        assert len(rf["description"]) <= 150
        assert rf["inputSchema"]["required"] == ["project"]
        assert rf["inputSchema"]["properties"]["mode"]["enum"] == ["a", "b"]


def test_v2_2_read_code_outline_and_patch_file_with_governance_guard() -> None:
    import governance_store as gs

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        py_file = root / "sample_mod.py"
        py_src = (
            "import os\nimport sys\n\n"
            "class Engine:\n"
            '    """Core ranking engine."""\n'
            "    def run(self, x: int) -> int:\n"
            "        return x + 1\n\n"
            "def helper(a, b=2):\n"
            '    """Compute sum."""\n'
            "    return a + b\n"
        )
        py_file.write_text(py_src, encoding="utf-8")
        ts_file = root / "ui.ts"
        ts_file.write_text("export interface Config { id: string }\nexport async function boot(x: number) { return x; }\n", encoding="utf-8")

        client = _FakeUpstreamClient(root)
        # 1. read_code_outline extracts exact Python AST & TS symbols + line ranges
        out = bridge_srv.handle_rpc_request(
            client,
            {
                "jsonrpc": "2.0",
                "id": 21,
                "method": "tools/call",
                "params": {"name": "webcodex.read_code_outline", "arguments": {"project": "RAG-Retrieval", "paths": ["sample_mod.py", "ui.ts"]}},
            },
        )
        assert out["result"]["isError"] is False
        txt = out["result"]["content"][0]["text"]
        assert "class Engine" in txt and "def run(self, x)" in txt and "def helper(a, b)" in txt
        assert "export interface Config" in txt and "export async function boot" in txt

        # 2. patch_file rejects broken Python syntax BEFORE touching disk!
        bad = bridge_srv.handle_rpc_request(
            client,
            {
                "jsonrpc": "2.0",
                "id": 22,
                "method": "tools/call",
                "params": {
                    "name": "webcodex.patch_file",
                    "arguments": {
                        "project": "RAG-Retrieval",
                        "path": "sample_mod.py",
                        "old_text": "return x + 1",
                        "new_text": "return (x +",
                    },
                },
            },
        )
        assert bad["result"]["isError"] is True and "syntax validation failed" in bad["result"]["content"][0]["text"].lower()
        assert "return x + 1" in py_file.read_text(encoding="utf-8")

        # 3. patch_file applies clean atomic edit & preserves LF!
        ok_p = bridge_srv.handle_rpc_request(
            client,
            {
                "jsonrpc": "2.0",
                "id": 23,
                "method": "tools/call",
                "params": {
                    "name": "webcodex.patch_file",
                    "arguments": {
                        "project": "RAG-Retrieval",
                        "path": "sample_mod.py",
                        "edits": [
                            {"old_text": "return x + 1", "new_text": "return x + 2"},
                            {"old_text": "return a + b", "new_text": "return a * b"},
                        ],
                    },
                },
            },
        )
        assert ok_p["result"]["isError"] is False
        p_json = json.loads(ok_p["result"]["content"][0]["text"])
        assert p_json["ok"] is True and p_json["edits_applied"] == 2 and p_json["syntax_checked"] is True
        new_txt = py_file.read_text(encoding="utf-8")
        assert "return x + 2" in new_txt and "return a * b" in new_txt

        # 4. patch_file enforces 0ms governance_guard protectedAssets lock!
        locked = root / "locked_eval.py"
        locked.write_text("SCORE = 1\n", encoding="utf-8")
        gov_root = root / "_gov_store"
        mode_file = root / "_mode.json"
        contract_file = root / "_contract.json"
        contract_file.write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "missionId": "m-patch-guard",
                    "repos": {"wt": {"path": str(root), "vcs": "none"}},
                    "workspaceRepoKey": "wt",
                    "protectedAssets": [
                        {"id": "PA-1", "repoKey": "wt", "paths": ["locked_eval.py"], "policy": "read_only_strict"}
                    ],
                    "items": [{"id": "I-1", "title": "x", "expectedPaths": ["sample_mod.py"]}],
                }
            ),
            encoding="utf-8",
        )
        prev_mf = os.environ.get("WEB_SUPERVISOR_MODE_FILE")
        prev_base = os.environ.get("MCP_SUPERASSISTANT_DIR")
        os.environ["WEB_SUPERVISOR_MODE_FILE"] = str(mode_file)
        os.environ["MCP_SUPERASSISTANT_DIR"] = str(gov_root)
        try:
            gs.init_mission(str(contract_file), overwrite=True)
            mode_state.update_mode_state(mode="direct", mission_id="m-patch-guard", path=mode_file)
            blk = bridge_srv.handle_rpc_request(
                client,
                {
                    "jsonrpc": "2.0",
                    "id": 24,
                    "method": "tools/call",
                    "params": {
                        "name": "webcodex.patch_file",
                        "arguments": {"project": "RAG-Retrieval", "path": "locked_eval.py", "old_text": "SCORE = 1", "new_text": "SCORE = 999"},
                    },
                },
            )
            assert blk["result"]["isError"] is True and "GOVERNANCE_GUARD_BLOCKED" in blk["result"]["content"][0]["text"]
            assert locked.read_text(encoding="utf-8") == "SCORE = 1\n"
        finally:
            if prev_mf is None:
                os.environ.pop("WEB_SUPERVISOR_MODE_FILE", None)
            else:
                os.environ["WEB_SUPERVISOR_MODE_FILE"] = prev_mf
            if prev_base is None:
                os.environ.pop("MCP_SUPERASSISTANT_DIR", None)
            else:
                os.environ["MCP_SUPERASSISTANT_DIR"] = prev_base


def test_v2_3_terminal_ansi_progress_cleaner_and_compact_json() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        client = _FakeUpstreamClient(Path(tmp))
        noisy_stdout = "\x1b[32mPASS\x1b[0m\n10%|#  |\r50%|#####|\r100%|##########| done\n\n\n\n\nAssertionError: x != 2"
        client.next_responses = [
            {
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"success": False, "output": {"stdout_tail": noisy_stdout}})}],
                    "isError": False,
                }
            }
        ]
        res = bridge_srv.handle_rpc_request(
            client,
            {"jsonrpc": "2.0", "id": 30, "method": "tools/call", "params": {"name": "webcodex.run_shell", "arguments": {"project": "RAG-Retrieval", "command": "pytest"}}},
        )
        cleaned_txt = res["result"]["content"][0]["text"]
        assert "\x1b[" not in cleaned_txt
        assert "10%|#  |" not in cleaned_txt and "50%|#####|" not in cleaned_txt
        assert "100%|##########| done" in cleaned_txt
        assert "AssertionError: x != 2" in cleaned_txt


def test_v2_4_patch_file_adversarial_invariants() -> None:
    """Permanent regressions from Adversarial Debugger differential audit of handle_patch_file."""
    import governance_guard as gg

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        client = _FakeUpstreamClient(root)

        # INV-1a: Non-UTF-8 binary file returns structured error (no UnicodeDecodeError crash)
        (root / "bin.dat").write_bytes(b"\x80")
        r_bin = bridge_srv.handle_patch_file(client, {"project": "RAG-Retrieval", "path": "bin.dat", "old_text": "a", "new_text": "b"})
        assert r_bin["isError"] is True and "not valid UTF-8" in r_bin["content"][0]["text"]
        assert (root / "bin.dat").read_bytes() == b"\x80"

        # INV-1b: Lone surrogate in new_text returns structured error BEFORE ast.parse() crashes
        (root / "sur.py").write_bytes(b"a")
        r_sur = bridge_srv.handle_patch_file(client, {"project": "RAG-Retrieval", "path": "sur.py", "old_text": "a", "new_text": "\ud800"})
        assert r_sur["isError"] is True and "invalid UTF-8" in r_sur["content"][0]["text"]
        assert (root / "sur.py").read_bytes() == b"a"

        # PRE-1: Passing BOTH edits and old_text/new_text is rejected (no silent drop!)
        (root / "amb.py").write_bytes(b"x=1\ny=2\n")
        r_amb = bridge_srv.handle_patch_file(
            client,
            {"project": "RAG-Retrieval", "path": "amb.py", "old_text": "x=1", "new_text": "x=9", "edits": [{"old_text": "y=2", "new_text": "y=8"}]},
        )
        assert r_amb["isError"] is True and "not both" in r_amb["content"][0]["text"]
        assert (root / "amb.py").read_bytes() == b"x=1\ny=2\n"

        # PRE-2: Non-boolean validate_syntax (e.g. string "false") is rejected (no truthy coercion!)
        (root / "vs.py").write_bytes(b"x = 1\n")
        r_vs = bridge_srv.handle_patch_file(
            client,
            {"project": "RAG-Retrieval", "path": "vs.py", "old_text": "x = 1", "new_text": "x = 2", "validate_syntax": "false"},
        )
        assert r_vs["isError"] is True and "boolean" in r_vs["content"][0]["text"]
        assert (root / "vs.py").read_bytes() == b"x = 1\n"

        # INV-2: Overlapping spans ("aa" in "aaa") are rejected as ambiguous
        (root / "ov.txt").write_bytes(b"aaa\n")
        r_ov = bridge_srv.handle_patch_file(client, {"project": "RAG-Retrieval", "path": "ov.txt", "old_text": "aa", "new_text": "bb"})
        assert r_ov["isError"] is True and "overlapping" in r_ov["content"][0]["text"]
        assert (root / "ov.txt").read_bytes() == b"aaa\n"

        # INV-3: Mixed CRLF/LF file preserves untouched lines' exact line endings byte-for-byte
        (root / "mix.py").write_bytes(b"a = 1\r\nb = 2\nc = 3\n")
        r_mix = bridge_srv.handle_patch_file(client, {"project": "RAG-Retrieval", "path": "mix.py", "old_text": "b = 2", "new_text": "b = 20"})
        assert r_mix["isError"] is False
        assert json.loads(r_mix["content"][0]["text"])["eol"] == "MIXED"
        assert (root / "mix.py").read_bytes() == b"a = 1\r\nb = 20\nc = 3\n"

        # INV-4: Fail-closed governance check when an active mission exists and guard raises
        (root / "fc.py").write_bytes(b"x = 1\n")
        mf = root / "mode_fc.json"
        mf.write_text(json.dumps({"missionId": "m-live"}), encoding="utf-8")
        orig_check = gg.check_write_allowed
        prev_mf = os.environ.get("WEB_SUPERVISOR_MODE_FILE")
        os.environ["WEB_SUPERVISOR_MODE_FILE"] = str(mf)
        try:
            def _boom(_p: Any) -> dict[str, Any]:
                raise RuntimeError("guard_io_error")

            gg.check_write_allowed = _boom  # type: ignore[assignment]
            r_fc = bridge_srv.handle_patch_file(client, {"project": "RAG-Retrieval", "path": "fc.py", "old_text": "x = 1", "new_text": "x = 2"})
            assert r_fc["isError"] is True and "governance_guard_unavailable" in r_fc["content"][0]["text"]
            assert (root / "fc.py").read_bytes() == b"x = 1\n"
        finally:
            gg.check_write_allowed = orig_check
            if prev_mf is None:
                os.environ.pop("WEB_SUPERVISOR_MODE_FILE", None)
            else:
                os.environ["WEB_SUPERVISOR_MODE_FILE"] = prev_mf


def test_v2_5_red_team_audit_regressions() -> None:
    """Regressions for H8, H11, H12, Live Evidence #1 (agent:node:slug), #2 (read_tool_manifest), #3 (stale RPC tokens)."""
    bridge_srv._clear_read_files_dedup_cache()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        big_file = root / "big_range.py"
        big_file.write_text("\n".join(f"line_{i:04d} = '{'A' * 60}'" for i in range(1, 1001)) + "\n", encoding="utf-8")

        client = _FakeUpstreamClient(root)

        # H11: read_files dedup must distinguish `limit` and `line_range`
        lines_300 = "\n".join(big_file.read_text(encoding="utf-8").splitlines()[:300])
        lines_900 = "\n".join(big_file.read_text(encoding="utf-8").splitlines()[:900])
        client.next_responses = [
            {"result": {"content": [{"type": "text", "text": lines_300}], "isError": False}},
            {"result": {"content": [{"type": "text", "text": lines_900}], "isError": False}},
        ]
        r_l1 = bridge_srv.handle_rpc_request(
            client,
            {"jsonrpc": "2.0", "id": 101, "method": "tools/call",
             "params": {"name": "read_files", "arguments": {"session_id": "s-lim", "project": "RAG-Retrieval", "items": [{"path": "big_range.py", "start_line": 1, "limit": 300}]}}},
        )
        r_l2 = bridge_srv.handle_rpc_request(
            client,
            {"jsonrpc": "2.0", "id": 102, "method": "tools/call",
             "params": {"name": "read_files", "arguments": {"session_id": "s-lim", "project": "RAG-Retrieval", "items": [{"path": "big_range.py", "start_line": 1, "limit": 900}]}}},
        )
        assert len(client.calls) == 2, "Changing `limit` must NEVER hit read_files dedup cache"
        assert "line_0900" in r_l2["result"]["content"][0]["text"]
        assert "dedup_unchanged" not in r_l1["result"]["content"][0]["text"]

        # H12: observe_jobs Stage-2 with observation token must preserve Stage-1 output
        client.calls.clear()
        client.next_responses = [
            {"result": {"content": [{"type": "text", "text": json.dumps({"status": "running", "next_observation_token": "tok_stage1_abc", "output": "STAGE1_TRACEBACK"})}], "isError": False}},
            {"result": {"content": [{"type": "text", "text": json.dumps({"status": "completed", "output": "STAGE2_TAIL"})}], "isError": False}},
        ]
        r_obs = bridge_srv.handle_rpc_request(
            client,
            {"jsonrpc": "2.0", "id": 103, "method": "tools/call",
             "params": {"name": "observe_jobs", "arguments": {"items": [{"job_id": "j1"}], "wait_secs": 80}}},
        )
        joined_obs = "\n".join(c.get("text", "") for c in r_obs["result"]["content"])
        assert "STAGE1_TRACEBACK" in joined_obs and "STAGE2_TAIL" in joined_obs, joined_obs

        # Live Evidence #1: resolve_project_root accepts agent:<node>:<slug> against bare TOML id, and parses JSON list_projects
        parsed_json = bridge_srv.UpstreamClient._parse_list_projects_text(
            json.dumps({"success": True, "output": {"projects": [{"project_id": "agent:Zegel-1:norm-v3-2-full-7bc4dce6", "name": "norm-v3", "path": str(root)}]}})
        )
        assert len(parsed_json) == 1 and parsed_json[0]["full_id"] == "agent:Zegel-1:norm-v3-2-full-7bc4dce6"

        class _BareTomlClient(bridge_srv.UpstreamClient):
            def __init__(self) -> None:
                pass
            def list_projects(self, force_refresh: bool = False) -> list[dict[str, str]]:
                return [{"ref": "~p1", "full_id": "norm-v3-2-full-7bc4dce6", "name": "norm-v3", "path": str(root), "status": "registry"}]

        bc = _BareTomlClient()
        assert bc.resolve_project_root("agent:Zegel-e00deaec00f04191:norm-v3-2-full-7bc4dce6") == root.resolve()

        # Live Evidence #2: read_tool_manifest strips webcodex. prefix & forwards JSON-RPC -32602 cleanly without RuntimeError
        client.calls.clear()
        client.next_responses = [{"error": {"code": -32602, "message": "invalid arguments"}}]
        r_man = bridge_srv.handle_rpc_request(
            client,
            {"jsonrpc": "2.0", "id": 104, "method": "tools/call",
             "params": {"name": "read_tool_manifest", "arguments": {"tool_name": "webcodex.edit_project_files"}}},
        )
        assert "error" in r_man and r_man["error"]["code"] == -32602, r_man
        assert client.calls[0][1]["arguments"]["tool_name"] == "edit_project_files"

        # H8: Browser tool descriptions must not advertise invalid enum values
        btools = {t["name"]: t for t in sup._tools_for_caller(caller="browser", mode="direct")}
        dprops = btools["web_dispatch_task"]["inputSchema"]["properties"]
        assert "'thinking'" not in dprops["gemini_tool"]["description"]
        assert "'low'" not in dprops["thinking_level"]["description"]
        assert "'high'" not in dprops["thinking_level"]["description"]

        # Live Evidence #3: _enrich_context_tokens flags stale RPC when streamCompletedAt > contextTokenTs + 15s
        snap_frozen = {
            "ok": True,
            "url": "https://aistudio.google.com/apps/demo",
            "contextTokens": 150695,
            "contextTokenSource": "aistudio_server_rpc",
            "contextTokenTs": 1700000000000,  # ms
            "contextTextChars": 60000,
            "contextTextHash": "h-frozen",
            "contextText": "hello world " * 5000,
            "network": {"source": "main_tap", "phase": "completed", "streamCompletedAt": 1700000120.0},
        }
        enriched = sup._enrich_context_tokens(999, snap_frozen, fetch_if_missing=False)
        assert enriched.get("contextRpcStale") is True, enriched


def test_v2_6_live_forensic_fixes() -> None:
    """Regressions for live forensic findings: observe_jobs wait-timeout false abort, omitted session_id dedup,
    pagination outline tip, edit_project_files governance guard, read_tool_manifest tools alias, run_shell None floor."""
    import governance_store as gs

    bridge_srv._clear_read_files_dedup_cache()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        client = _FakeUpstreamClient(root)

        # 1. observe_jobs Stage-2 MUST continue when WebCodex returns wait.outcome=="timeout" AND stdout contains "0 failed / completed"
        stage1_real_payload = {
            "success": True,
            "output": {
                "items": [
                    {
                        "job_id": "wc_job_1",
                        "status": "running",
                        "terminal": False,
                        "observation_token": "wj3_live_tok_stage1.1.0",
                        "command_execution_state": "running",
                        "continuation": {
                            "arguments": {"items": [{"job_id": "wc_job_1", "after_observation_token": "wj3_fallback_wrong_tok"}]}
                        },
                        "stdout_tail": "Suite A completed 2/10, 0 failed so far...",
                    }
                ],
                "wait": {"outcome": "timeout"},
            },
            "error": None,
        }
        stage2_real_payload = {
            "success": True,
            "output": {
                "items": [
                    {
                        "job_id": "wc_job_1",
                        "status": "completed",
                        "terminal": True,
                        "observation_token": "wj3_live_tok_stage2.2.0",
                        "stdout_tail": "ALL DONE",
                    }
                ],
                "wait": {"outcome": "terminal"},
            },
            "error": None,
        }
        client.next_responses = [
            {"result": {"content": [{"type": "text", "text": json.dumps(stage1_real_payload)}], "isError": False}},
            {"result": {"content": [{"type": "text", "text": json.dumps(stage2_real_payload)}], "isError": False}},
        ]
        r_obs = bridge_srv.handle_rpc_request(
            client,
            {
                "jsonrpc": "2.0",
                "id": 201,
                "method": "tools/call",
                "params": {
                    "name": "webcodex.observe_jobs",
                    "arguments": {"items": [{"job_id": "wc_job_1"}], "wait_secs": 55, "wake_on": "terminal"},
                },
            },
        )
        assert len(client.calls) == 2, f"Expected Stage-2 continuation despite wait.outcome=timeout, got {len(client.calls)}"
        assert client.calls[1][1]["arguments"]["items"][0]["after_observation_token"] == "wj3_live_tok_stage1.1.0"
        assert "ALL DONE" in "\n".join(c.get("text", "") for c in r_obs["result"]["content"])

        # 2. read_files dedup works WITHOUT session_id + initialize clears it + pagination triggers [outline_tip]
        big_py = root / "big_paged.py"
        big_py.write_text("\n".join(f"def fn_{i}():\n    return '{'x' * 40}'\n" for i in range(250)), encoding="utf-8")
        chunk1 = big_py.read_text(encoding="utf-8")[:15000]
        chunk2 = big_py.read_text(encoding="utf-8")[15000:30000]
        client.calls.clear()
        client.next_responses = [
            {"result": {"content": [{"type": "text", "text": chunk1}], "isError": False}},
            {"result": {"content": [{"type": "text", "text": chunk2}], "isError": False}},
            {"result": {"content": [{"type": "text", "text": chunk1}], "isError": False}},
        ]
        r_d1 = bridge_srv.handle_rpc_request(
            client,
            {"jsonrpc": "2.0", "id": 202, "method": "tools/call",
             "params": {"name": "read_files", "arguments": {"project": "RAG-Retrieval", "items": [{"path": "big_paged.py", "start_line": 1, "limit": 150}]}}},
        )
        r_d2 = bridge_srv.handle_rpc_request(
            client,
            {"jsonrpc": "2.0", "id": 203, "method": "tools/call",
             "params": {"name": "read_files", "arguments": {"project": "RAG-Retrieval", "items": [{"path": "big_paged.py", "start_line": 1, "limit": 150}]}}},
        )
        assert len(client.calls) == 1, "Exact repeat read_files without session_id must hit dedup cache"
        assert json.loads(r_d2["result"]["content"][0]["text"])["dedup_unchanged"] is True

        # Second distinct page of the same >350-line file appends non-truncating [outline_tip]
        r_p2 = bridge_srv.handle_rpc_request(
            client,
            {"jsonrpc": "2.0", "id": 204, "method": "tools/call",
             "params": {"name": "read_files", "arguments": {"project": "RAG-Retrieval", "items": [{"path": "big_paged.py", "start_line": 151, "limit": 150}]}}},
        )
        assert len(client.calls) == 2
        assert r_p2["result"]["content"][0]["text"] == chunk2
        assert any("[outline_tip]" in c.get("text", "") for c in r_p2["result"]["content"])

        # initialize clears implicit dedup cache so fresh session never gets stale stub
        bridge_srv._clear_read_files_dedup_cache()
        r_after_init = bridge_srv.handle_rpc_request(
            client,
            {"jsonrpc": "2.0", "id": 205, "method": "tools/call",
             "params": {"name": "read_files", "arguments": {"project": "RAG-Retrieval", "items": [{"path": "big_paged.py", "start_line": 1, "limit": 150}]}}},
        )
        assert len(client.calls) == 3 and r_after_init["result"]["content"][0]["text"] == chunk1

        # 3. edit_project_files enforces 0ms governance guard BEFORE hitting upstream
        locked_fp = root / "locked_eval_epf.py"
        locked_fp.write_text("assert True\n", encoding="utf-8")
        prev_mode = os.environ.get("WEB_SUPERVISOR_MODE_FILE")
        prev_base = os.environ.get("MCP_SUPERASSISTANT_DIR")
        mode_file = root / "mode_epf.json"
        gov_root = root / "gov_epf_home"
        gov_root.mkdir(exist_ok=True)
        contract_file = root / "epf_contract.json"
        contract_file.write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "missionId": "m_epf_guard",
                    "repos": {"wt": {"path": str(root), "vcs": "none"}},
                    "workspaceRepoKey": "wt",
                    "protectedAssets": [
                        {"id": "PA-1", "repoKey": "wt", "paths": ["locked_eval_epf.py"], "policy": "read_only_strict"}
                    ],
                    "items": [{"id": "I-1", "title": "t1", "expectedPaths": ["big_paged.py"]}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        os.environ["WEB_SUPERVISOR_MODE_FILE"] = str(mode_file)
        os.environ["MCP_SUPERASSISTANT_DIR"] = str(gov_root)
        try:
            gs.init_mission(str(contract_file), overwrite=True)
            mode_state.update_mode_state(mode="direct", mission_id="m_epf_guard", path=mode_file)
            client.calls.clear()
            r_epf = bridge_srv.handle_rpc_request(
                client,
                {
                    "jsonrpc": "2.0",
                    "id": 206,
                    "method": "tools/call",
                    "params": {
                        "name": "webcodex.edit_project_files",
                        "arguments": {
                            "project": "RAG-Retrieval",
                            "changes": [{"kind": "edit", "path": "locked_eval_epf.py", "edits": [{"old_text": "True", "new_text": "False"}]}],
                        },
                    },
                },
            )
            assert r_epf["result"]["isError"] is True
            assert "GOVERNANCE_GUARD_BLOCKED" in r_epf["result"]["content"][0]["text"]
            assert len(client.calls) == 0, "Blocked edit_project_files must NOT be forwarded upstream"
        finally:
            if prev_mode is None:
                os.environ.pop("WEB_SUPERVISOR_MODE_FILE", None)
            else:
                os.environ["WEB_SUPERVISOR_MODE_FILE"] = prev_mode
            if prev_base is None:
                os.environ.pop("MCP_SUPERASSISTANT_DIR", None)
            else:
                os.environ["MCP_SUPERASSISTANT_DIR"] = prev_base

        # 4. handle_read_tool_manifest normalizes tools:["webcodex.edit_project_files"] -> tool_name:"edit_project_files"
        client.calls.clear()
        client.next_responses = [{"result": {"content": [{"type": "text", "text": "manifest ok"}], "isError": False}}]
        r_alias = bridge_srv.handle_rpc_request(
            client,
            {"jsonrpc": "2.0", "id": 207, "method": "tools/call",
             "params": {"name": "webcodex.read_tool_manifest", "arguments": {"tools": ["webcodex.edit_project_files"]}}},
        )
        assert r_alias["result"]["isError"] is False
        sent_args = client.calls[0][1]["arguments"]
        assert sent_args.get("tool_name") == "edit_project_files" and "tools" not in sent_args

        # 5. run_shell omitted sync_wait_secs floored to min(55, timeout_secs); explicit 0 preserved
        client.calls.clear()
        bridge_srv.handle_rpc_request(
            client,
            {"jsonrpc": "2.0", "id": 208, "method": "tools/call",
             "params": {"name": "webcodex.run_shell", "arguments": {"project": "RAG-Retrieval", "command": "echo a"}}},
        )
        assert client.calls[0][1]["arguments"]["sync_wait_secs"] == 55
        client.calls.clear()
        bridge_srv.handle_rpc_request(
            client,
            {"jsonrpc": "2.0", "id": 209, "method": "tools/call",
             "params": {"name": "webcodex.run_shell", "arguments": {"project": "RAG-Retrieval", "command": "echo b", "timeout_secs": 20}}},
        )
        assert client.calls[0][1]["arguments"]["sync_wait_secs"] == 20

        # 6. Universal Build rules remain ultra-short (< 800 chars)
        assert len(sup.DEFAULT_UNIVERSAL_BUILD_RULES) < 800


def test_v2_7_round2_red_team_regressions() -> None:
    """Regressions for Round-2 audit: R2-H4 (edit_project_files fail-closed), R2-H5 (dual-tab read_files dedup),
    R2-H6 (multi-local read_tool_manifest), R2-H7 (observe_jobs Stage-2 JSON), R2-H10 (outline_tip error + float wait)."""
    import governance_store as gs
    import time

    bridge_srv._clear_read_files_dedup_cache()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "wt"
        root.mkdir()
        other_root = Path(tmp) / "other_repo"
        other_root.mkdir()
        (root / "locked.py").write_text("x = 1\n", encoding="utf-8")
        (other_root / "other_locked.py").write_text("y = 1\n", encoding="utf-8")
        big_py = root / "big.py"
        big_py.write_text("\n".join(f"def fn_{i}():\n    return '{'a'*45}'\n" for i in range(250)), encoding="utf-8")
        big_txt = big_py.read_text(encoding="utf-8")

        class _StrictClient(_FakeUpstreamClient):
            def resolve_project_root(self, project: str) -> Path:
                if project == "bad_alias":
                    raise ValueError("unknown project")
                return super().resolve_project_root(project)

        client = _StrictClient(root)

        # R2-H4: edit_project_files governance blocks from_path, ../other_repo escape, and unresolvable project when mission active
        prev_mode = os.environ.get("WEB_SUPERVISOR_MODE_FILE")
        prev_base = os.environ.get("MCP_SUPERASSISTANT_DIR")
        mode_file = Path(tmp) / "r2_mode.json"
        gov_root = Path(tmp) / "r2_gov"
        gov_root.mkdir()
        contract_file = Path(tmp) / "r2_contract.json"
        contract_file.write_text(
            json.dumps({
                "schemaVersion": 1, "missionId": "m_r2_h4",
                "repos": {"wt": {"path": str(root), "vcs": "none"}, "other": {"path": str(other_root), "vcs": "none"}},
                "workspaceRepoKey": "wt",
                "protectedAssets": [
                    {"id": "PA-1", "repoKey": "wt", "paths": ["locked.py"], "policy": "read_only_strict"},
                    {"id": "PA-2", "repoKey": "other", "paths": ["other_locked.py"], "policy": "read_only_strict"},
                ],
                "items": [{"id": "I-1", "title": "t1", "expectedPaths": ["big.py"]}],
            }),
            encoding="utf-8",
        )
        os.environ["WEB_SUPERVISOR_MODE_FILE"] = str(mode_file)
        os.environ["MCP_SUPERASSISTANT_DIR"] = str(gov_root)
        try:
            gs.init_mission(str(contract_file), overwrite=True)
            mode_state.update_mode_state(mode="direct", mission_id="m_r2_h4", path=mode_file)
            assert bridge_srv._check_edit_project_files_governance(
                client, {"project": "wt", "changes": [{"kind": "rename", "from_path": "locked.py", "new_path": "x.py"}]}
            ) is not None
            assert bridge_srv._check_edit_project_files_governance(
                client, {"project": "wt", "changes": [{"kind": "edit", "path": "../other_repo/other_locked.py"}]}
            ) is not None
            assert bridge_srv._check_edit_project_files_governance(
                client, {"project": "bad_alias", "changes": [{"kind": "edit", "path": "locked.py"}]}
            ) is not None
        finally:
            if prev_mode is None:
                os.environ.pop("WEB_SUPERVISOR_MODE_FILE", None)
            else:
                os.environ["WEB_SUPERVISOR_MODE_FILE"] = prev_mode
            if prev_base is None:
                os.environ.pop("MCP_SUPERASSISTANT_DIR", None)
            else:
                os.environ["MCP_SUPERASSISTANT_DIR"] = prev_base

        # R2-H5: Concurrent multi-tab activity disables implicit __default__ read_files dedup (no Director->Build cross-contamination)
        bridge_srv._clear_read_files_dedup_cache()
        client.calls.clear()
        client.next_responses = [
            {"result": {"content": [{"type": "text", "text": big_txt}], "isError": False}},
            {"result": {"content": [{"type": "text", "text": big_txt}], "isError": False}},
        ]
        now_ts = time.time()
        with bridge_srv._atp_lock:
            prev_sigs = dict(bridge_srv._sup_net_signals)
            bridge_srv._sup_net_signals[1001] = {"phase": "streaming", "updatedAt": now_ts}
            bridge_srv._sup_net_signals[1002] = {"phase": "streaming", "updatedAt": now_ts}
        try:
            r1 = bridge_srv.handle_rpc_request(
                client, {"jsonrpc": "2.0", "id": 301, "method": "tools/call",
                         "params": {"name": "read_files", "arguments": {"project": "wt", "items": [{"path": "big.py"}]}}}
            )
            r2 = bridge_srv.handle_rpc_request(
                client, {"jsonrpc": "2.0", "id": 302, "method": "tools/call",
                         "params": {"name": "read_files", "arguments": {"project": "wt", "items": [{"path": "big.py"}]}}}
            )
            assert len(client.calls) == 2 and "dedup_unchanged" not in r2["result"]["content"][0]["text"]
            assert r1["result"]["content"][0]["text"] == big_txt
        finally:
            with bridge_srv._atp_lock:
                bridge_srv._sup_net_signals.clear()
                bridge_srv._sup_net_signals.update(prev_sigs)

        # R2-H6: handle_read_tool_manifest with tools=[2 local tools] returns BOTH manifests without hitting upstream
        client.calls.clear()
        r_loc = bridge_srv.handle_read_tool_manifest(client, {"tools": ["webcodex.patch_file", "webcodex.read_code_outline"]})
        assert len(client.calls) == 0
        txt_loc = r_loc["content"][0]["text"]
        assert "patch_file" in txt_loc and "read_code_outline" in txt_loc

        # R2-H7: observe_jobs Stage-2 keeps content[0] valid JSON & skips duplicating empty Stage-1 tails
        client.calls.clear()
        s1_empty = {"success": True, "output": {"items": [{"job_id": "j1", "status": "running", "terminal": False, "observation_token": "tok1", "stdout_tail": ""}], "wait": {"outcome": "timeout"}}}
        s2_done = {"success": True, "output": {"items": [{"job_id": "j1", "status": "completed", "terminal": True, "observation_token": "tok2", "stdout_tail": "OK"}], "wait": {"outcome": "terminal"}}}
        client.next_responses = [
            {"result": {"content": [{"type": "text", "text": json.dumps(s1_empty)}], "isError": False}},
            {"result": {"content": [{"type": "text", "text": json.dumps(s2_done)}], "isError": False}},
        ]
        r_obs = bridge_srv.handle_rpc_request(
            client, {"jsonrpc": "2.0", "id": 303, "method": "tools/call",
                     "params": {"name": "observe_jobs", "arguments": {"items": [{"job_id": "j1"}], "wait_secs": 80}}}
        )
        assert len(r_obs["result"]["content"]) == 1
        assert json.loads(r_obs["result"]["content"][0]["text"])["output"]["items"][0]["stdout_tail"] == "OK"

        # R2-H10: read_files error must NOT append [outline_tip], and float sync_wait_secs=10.0 is floored to 55
        bridge_srv._clear_read_files_dedup_cache()
        client.calls.clear()
        client.next_responses = [
            {"result": {"content": [{"type": "text", "text": "err1"}], "isError": True}},
            {"result": {"content": [{"type": "text", "text": "err2"}], "isError": True}},
        ]
        bridge_srv.handle_rpc_request(
            client, {"jsonrpc": "2.0", "id": 304, "method": "tools/call",
                     "params": {"name": "read_files", "arguments": {"project": "wt", "items": [{"path": "big.py", "start_line": 1, "limit": 50}]}}}
        )
        r_err2 = bridge_srv.handle_rpc_request(
            client, {"jsonrpc": "2.0", "id": 305, "method": "tools/call",
                     "params": {"name": "read_files", "arguments": {"project": "wt", "items": [{"path": "big.py", "start_line": 51, "limit": 50}]}}}
        )
        assert not any("[outline_tip]" in c.get("text", "") for c in r_err2["result"]["content"])

        client.calls.clear()
        bridge_srv.handle_rpc_request(
            client, {"jsonrpc": "2.0", "id": 306, "method": "tools/call",
                     "params": {"name": "run_shell", "arguments": {"project": "wt", "command": "echo hi", "sync_wait_secs": 10.0}}}
        )
        assert client.calls[0][1]["arguments"]["sync_wait_secs"] == 55


def main() -> int:
    test_p0_1_browser_supervise_long_poll_and_compact_circuit_breaker()
    test_p0_2_observe_jobs_and_run_shell_wait_floors()
    test_p0_3_read_files_safe_session_dedup_and_p1_2_unknown_project_hint()
    test_p1_1_and_p1_3_slim_browser_schemas_cost_tier_and_thinking_default()
    test_v2_1_tools_list_slim_and_hide_zero_call_tools()
    test_v2_2_read_code_outline_and_patch_file_with_governance_guard()
    test_v2_3_terminal_ansi_progress_cleaner_and_compact_json()
    test_v2_4_patch_file_adversarial_invariants()
    test_v2_5_red_team_audit_regressions()
    test_v2_6_live_forensic_fixes()
    test_v2_7_round2_red_team_regressions()
    print("ALL QUOTA OPTIMIZATION TESTS PASSED (11/11)!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
