# -*- coding: utf-8 -*-
"""Tests for hot-switch dual-mode state, browser least-privilege guard, stale-RPC fallback, and waiting_for_peer."""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
MCP_DIR = ROOT / "mcp"
sys.path.insert(0, str(MCP_DIR))

import mode_state  # noqa: E402
import supervisor_mcp as sup  # noqa: E402


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        state_file = Path(tmp) / "supervisor-mode.json"

        # 1. Default state is direct with empty boundTabs
        st = mode_state.load_mode_state(state_file)
        assert st["mode"] == "direct", st
        assert st["boundTabs"] == {"directorTabId": None, "workerTabId": None}, st

        # 2. Save & reload via update_mode_state and CLI
        st = mode_state.update_mode_state(
            mode="direct",
            director_tab_id=101,
            worker_tab_id=202,
            handoff_path="D:/proj/HANDOFF.md",
            path=state_file,
        )
        assert st["mode"] == "direct"
        assert st["boundTabs"] == {"directorTabId": 101, "workerTabId": 202}
        assert st["handoffPath"] == "D:/proj/HANDOFF.md"

        cli = subprocess.run(
            [sys.executable, str(MCP_DIR / "mode_state.py"), "--state-file", str(state_file), "get"],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert cli.returncode == 0, cli.stderr
        parsed_cli = json.loads(cli.stdout)
        assert parsed_cli["boundTabs"]["workerTabId"] == 202

        # 3. Direct mode browser least-privilege allowlist
        ok_list = mode_state.check_caller_permission("web_list_workers", {}, caller="browser", state=st)
        assert ok_list["allowed"] is True
        ok_disp = mode_state.check_caller_permission(
            "web_dispatch_task", {"tab_id": 202, "prompt": "hi", "wait_mode": "async"}, caller="browser", state=st
        )
        assert ok_disp["allowed"] is True
        ok_sel = mode_state.check_caller_permission(
            "web_intervene", {"tab_id": 202, "action": "select_model", "model": "carbon"}, caller="browser", state=st
        )
        assert ok_sel["allowed"] is True
        ok_new_sess = mode_state.check_caller_permission(
            "web_intervene", {"tab_id": 202, "action": "new_session"}, caller="browser", state=st
        )
        assert ok_new_sess["allowed"] is True

        # 4. Direct mode browser hard-blocks high-risk tools, actions, local attachments, and unbound tabs
        for forbidden_tool in ("web_open_worker", "web_close_worker", "web_download_media", "web_build_instructions"):
            res = mode_state.check_caller_permission(forbidden_tool, {"tab_id": 202}, caller="browser", state=st)
            assert res["allowed"] is False and res["error"] == "tool_forbidden_for_browser_caller", (forbidden_tool, res)

        for forbidden_act in ("new_app", "reload_extension", "focus", "set_mode"):
            res = mode_state.check_caller_permission(
                "web_intervene", {"tab_id": 202, "action": forbidden_act}, caller="browser", state=st
            )
            assert res["allowed"] is False and res["error"] == "intervene_action_forbidden_for_browser_caller", (forbidden_act, res)

        att_res = mode_state.check_caller_permission(
            "web_dispatch_task", {"tab_id": 202, "prompt": "read", "file_paths": ["C:/secret.txt"]}, caller="browser", state=st
        )
        assert att_res["allowed"] is False and att_res["error"] == "local_attachments_forbidden_for_browser_caller", att_res

        unbound_res = mode_state.check_caller_permission(
            "web_dispatch_task", {"tab_id": 999, "prompt": "touch private tab"}, caller="browser", state=st
        )
        assert unbound_res["allowed"] is False and unbound_res["error"] == "tab_not_bound_for_browser_caller", unbound_res
        assert unbound_res["allowedTabIds"] == [101, 202]

        # 5. Host mode hard-blocks ALL browser calls immediately (zero restart)
        st_host = mode_state.update_mode_state(mode="host", path=state_file)
        for tool in ("web_list_workers", "web_dispatch_task", "web_supervise_worker", "web_intervene"):
            res = mode_state.check_caller_permission(tool, {"tab_id": 202, "action": "get_mode"}, caller="browser", state=st_host)
            assert res["allowed"] is False and res["error"] == "direct_channel_disabled_in_host_mode", (tool, res)
        # Host caller remains fully allowed
        assert mode_state.check_caller_permission("web_intervene", {"action": "set_mode", "mode": "direct"}, caller="host", state=st_host)["allowed"] is True

        # 6. 16:00 daily reset helper
        tz8 = datetime.timezone(datetime.timedelta(hours=8))
        ex_morning = datetime.datetime(2026, 12, 16, 10, 30, tzinfo=tz8).isoformat()
        assert mode_state.has_passed_next_daily_reset(ex_morning, datetime.datetime(2026, 12, 16, 15, 59, tzinfo=tz8)) is False
        assert mode_state.has_passed_next_daily_reset(ex_morning, datetime.datetime(2026, 12, 16, 16, 0, tzinfo=tz8)) is True
        ex_evening = datetime.datetime(2026, 12, 16, 17, 30, tzinfo=tz8).isoformat()
        assert mode_state.has_passed_next_daily_reset(ex_evening, datetime.datetime(2026, 12, 16, 23, 59, tzinfo=tz8)) is False
        assert mode_state.has_passed_next_daily_reset(ex_evening, datetime.datetime(2026, 12, 17, 16, 0, tzinfo=tz8)) is True

        # 7. MCP tool integration: set_mode/get_mode, browser async coercion, list filtering, waiting_for_peer
        with mock.patch.dict(os.environ, {"WEB_SUPERVISOR_MODE_FILE": str(state_file), "WEB_SUPERVISOR_CALLER": "host"}):
            set_res = sup._handle_tool_call(
                "web_intervene",
                {"action": "set_mode", "mode": "direct", "director_tab_id": 101, "worker_tab_id": 202, "handoff_path": "D:/p/HANDOFF.md"},
            )
            assert set_res["ok"] is True and set_res["mode"] == "direct", set_res

            fake_workers = {
                "ok": True,
                "workers": [
                    {
                        "tabId": 101,
                        "responsive": True,
                        "ok": True,
                        "channelMode": "gemini",
                        "state": "stalled",
                        "busy": False,
                        "mcpConnected": True,
                        "pendingExecCards": 0,
                        "pendingInsertButtons": 0,
                        "contextTextChars": 0,
                        "contextTextHash": "",
                    },
                    {
                        "tabId": 202,
                        "responsive": True,
                        "ok": True,
                        "channelMode": "aistudio_build_app",
                        "state": "tool_running",
                        "busy": True,
                        "mcpConnected": True,
                        "contextTextChars": 0,
                        "contextTextHash": "",
                    },
                    {
                        "tabId": 999,
                        "responsive": True,
                        "ok": True,
                        "channelMode": "gemini",
                        "title": "Private Personal Tab",
                        "state": "idle",
                        "busy": False,
                        "mcpConnected": True,
                        "contextTextChars": 0,
                        "contextTextHash": "",
                    },
                ],
            }
            with mock.patch.object(sup, "_rpc", return_value=fake_workers):
                host_list = sup._handle_tool_call("web_list_workers", {})
                assert host_list["ok"] is True and host_list["workerCount"] == 3
                g_item = [w for w in host_list["workers"] if w["tabId"] == 101][0]
                assert g_item["diagnosis"] == "waiting_for_peer", g_item

        # Browser caller sees only bound tabs (999 filtered out) and wait_mode coerced to async
        with mock.patch.dict(os.environ, {"WEB_SUPERVISOR_MODE_FILE": str(state_file), "WEB_SUPERVISOR_CALLER": "browser"}):
            with mock.patch.object(sup, "_rpc", return_value=fake_workers):
                br_list = sup._handle_tool_call("web_list_workers", {})
                assert br_list["ok"] is True and br_list["workerCount"] == 2
                assert sorted(w["tabId"] for w in br_list["workers"]) == [101, 202]

            def _fake_disp_rpc(action, tab_id=None, payload=None, timeout_sec=15.0):
                if action == "inspect":
                    return {"ok": True, "channelMode": "gemini"}
                return {"ok": True, "submitted": True}

            with mock.patch.object(sup, "_rpc", side_effect=_fake_disp_rpc):
                disp_res = sup._handle_tool_call(
                    "web_dispatch_task", {"tab_id": 101, "prompt": "done", "wait_mode": "sync"}
                )
                assert disp_res["ok"] is True and disp_res["mode"] == "async" and disp_res.get("waitModeCoercedToAsync") is True, disp_res

        # 8. Stale RPC fallback & uiSelectedModel reconciliation (regression for 317k chars stuck at 23,137 / hydrogen)
        sup._CONTEXT_TOKEN_CACHE.clear()
        big_text = "RAG retrieval benchmark log line with Chinese 检索评测指标和代码 diff 输出. " * 4500  # ~225k chars
        stale_snap = {
            "ok": True,
            "url": "https://aistudio.google.com/apps/demo",
            "channelMode": "aistudio_build_app",
            "contextTokens": 23137,
            "contextTokenSource": "aistudio_server_rpc",
            "contextModel": "models/gemini-4-hydrogen",
            "contextTokenTs": 1000,
            "uiSelectedModel": "models/gemini-4-carbon",
            "uiSelectedModelTs": 2000,
            "contextTextChars": len(big_text),
            "contextTextHash": "test-stale-hash",
            "contextText": big_text,
        }
        enriched = sup._enrich_context_tokens(202, dict(stale_snap), fetch_if_missing=True)
        assert enriched["contextRpcStale"] is True, enriched
        assert enriched["contextTokens"] > 60000, enriched
        assert enriched["contextRpcRawTokens"] == 23137, enriched
        assert enriched["contextTokenSource"].endswith("_rpc_stale_fallback"), enriched
        assert enriched["contextModel"] == "models/gemini-4-carbon", enriched
        assert enriched["contextModelSource"] == "ui_selected_model", enriched

        # 9. Fail-closed on corrupted state file & fail-closed on unbound browser tabs (P0-1)
        bad_file = Path(tmp) / "corrupted-mode.json"
        bad_file.write_text("{not valid json", encoding="utf-8")
        corrupted = mode_state.load_mode_state(bad_file)
        assert corrupted["mode"] == "host" and corrupted.get("corrupted") is True, corrupted
        assert mode_state.check_caller_permission("web_list_workers", {}, caller="browser", state=corrupted)["allowed"] is False

        unbound_file = Path(tmp) / "unbound-mode.json"
        mode_state.update_mode_state(mode="direct", clear_bound_tabs=True, path=unbound_file)
        with mock.patch.dict(os.environ, {"WEB_SUPERVISOR_MODE_FILE": str(unbound_file), "WEB_SUPERVISOR_CALLER": "browser"}):
            unb_disp = sup._handle_tool_call("web_dispatch_task", {"tab_id": 101, "prompt": "hi"})
            assert unb_disp["ok"] is False and unb_disp["error"] == "bound_tabs_not_configured", unb_disp
            unb_list = sup._handle_tool_call("web_list_workers", {})
            assert unb_list["ok"] is True and unb_list["workerCount"] == 0 and unb_list.get("boundTabsMissing") is True, unb_list

        # 10. Browser caller forbidden from calling blocking web_wait_until_settled (P0-2)
        wait_perm = mode_state.check_caller_permission("web_wait_until_settled", {"tab_id": 202}, caller="browser", state=st)
        assert wait_perm["allowed"] is False and wait_perm["error"] == "tool_forbidden_for_browser_caller", wait_perm

        # 11. error_loop suppression for waiting director + 0.0s age handling (P0-4)
        telem_0s = {"consecutiveTailErrors": 4, "lastToolCallAgeSec": 0.0}
        diag_dir, _ = sup._classify_health(
            {"ok": True, "mcpConnected": True, "state": "idle", "channelMode": "gemini"},
            telem_0s,
            peer_active_in_direct=True,
        )
        assert diag_dir == "waiting_for_peer", diag_dir
        diag_err, _ = sup._classify_health(
            {"ok": True, "mcpConnected": True, "state": "idle", "channelMode": "aistudio_build_app"},
            telem_0s,
            peer_active_in_direct=False,
        )
        assert diag_err == "error_loop", diag_err

        # 12. Schema & contract consistency: supervise orchestrationMode dict, clear_project ok=False, invalid tab_id (P1-2/6/7)
        with mock.patch.dict(os.environ, {"WEB_SUPERVISOR_MODE_FILE": str(state_file), "WEB_SUPERVISOR_CALLER": "host"}):
            bad_tid = sup._handle_tool_call("web_close_worker", {"tab_id": 0})
            assert bad_tid["ok"] is False and bad_tid["error"] == "invalid_tab_id", bad_tid
            bool_tid = sup._handle_tool_call("web_close_worker", {"tab_id": True})
            assert bool_tid["ok"] is False and bool_tid["error"] == "invalid_tab_id", bool_tid
            with mock.patch.object(sup, "_rpc", return_value={"ok": False, "error": "dialog_not_found"}):
                clr = sup._handle_tool_call("web_build_instructions", {"tab_id": 202, "action": "clear_project"})
                assert clr["ok"] is False and clr["activeProjectCleared"] is False, clr
            with mock.patch.object(sup, "_rpc", return_value={"ok": True, "channelMode": "aistudio_build_app", "state": "idle", "mcpConnected": True}):
                sup_res = sup._handle_tool_call("web_supervise_worker", {"tab_id": 202})
                assert isinstance(sup_res["orchestrationMode"], dict) and sup_res["orchestrationMode"]["mode"] == "direct", sup_res

        # 13. Governance missionId binding & browser least-privilege guard (no tab_id required for web_governance)
        gov_state_file = Path(tmp) / "gov-mode.json"
        st_no_mid = mode_state.update_mode_state(mode="direct", director_tab_id=101, worker_tab_id=202, path=gov_state_file)
        no_mid_perm = mode_state.check_caller_permission("web_governance", {"action": "get_status"}, caller="browser", state=st_no_mid)
        assert no_mid_perm["allowed"] is False and no_mid_perm["error"] == "mission_not_bound_for_browser_caller", no_mid_perm

        st_with_mid = mode_state.update_mode_state(mission_id="m-alpha", path=gov_state_file)
        assert st_with_mid["missionId"] == "m-alpha"
        for ok_act in ("get_status", "claim_done", "submit_cr", "rebut_alert"):
            p_ok = mode_state.check_caller_permission("web_governance", {"action": ok_act}, caller="browser", state=st_with_mid)
            assert p_ok["allowed"] is True, (ok_act, p_ok)
        for bad_act in ("init_mission", "run_verifier", "run_check", "approve_cr", "render_status"):
            p_bad = mode_state.check_caller_permission("web_governance", {"action": bad_act}, caller="browser", state=st_with_mid)
            assert p_bad["allowed"] is False and p_bad["error"] == "governance_action_forbidden_for_browser_caller", (bad_act, p_bad)
        p_wrong_mid = mode_state.check_caller_permission(
            "web_governance", {"action": "get_status", "mission_id": "other-mission"}, caller="browser", state=st_with_mid
        )
        assert p_wrong_mid["allowed"] is False and p_wrong_mid["error"] == "mission_mismatch_for_browser_caller", p_wrong_mid
        # Host caller can run host-only governance actions
        assert mode_state.check_caller_permission("web_governance", {"action": "approve_cr"}, caller="host", state=st_with_mid)["allowed"] is True

    print("ALL MODE STATE & GUARD TESTS PASSED (13/13)!")
    return 0


def test_mode_state_suite():
    import importlib.util, pathlib, subprocess
    py315 = pathlib.Path(r"C:\Python315\python.exe")
    if importlib.util.find_spec("tiktoken") is None and py315.is_file():
        r = subprocess.run([str(py315), str(pathlib.Path(__file__).resolve())], capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert r.returncode == 0, r.stdout + r.stderr
    else:
        assert main() == 0


if __name__ == "__main__":
    raise SystemExit(main())
