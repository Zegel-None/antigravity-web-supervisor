# -*- coding: utf-8 -*-
"""Unit tests for watch_worker.py zero-token watcher state machine."""

from __future__ import annotations

import datetime

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "mcp"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import watch_worker as ww  # noqa: E402


def _eval(snap, telem=None, **kw):
    defaults = dict(
        now=1000.0,
        elapsed_sec=60.0,
        idle_since=None,
        settle_grace_sec=25.0,
        last_progress_at=980.0,
        frozen_generating_sec=480.0,
        unresponsive_streak=0,
    )
    defaults.update(kw)
    return ww.evaluate_snapshot(snap, telem or {}, **defaults)


def main() -> int:
    # 1. Active generating with recent progress -> stay silent
    ev, code, diag, _ = _eval({"ok": True, "mcpConnected": True, "state": "generating", "oomRisk": "low"})
    assert ev is None and code is None and diag == "working", (ev, code, diag)

    # 2. DONE sentinel -> exit 0 immediately
    ev, code, diag, _ = _eval({"ok": True, "mcpConnected": True, "state": "idle", "sentinel": "DONE", "oomRisk": "low"})
    assert ev == "done_sentinel" and code == 0, (ev, code, diag)

    # 3. stalled_after_submit -> exit 2 immediately
    ev, code, diag, _ = _eval({
        "ok": True,
        "mcpConnected": True,
        "state": "idle",
        "recentTurns": [{"role": "assistant", "text": "call"}, {"role": "user", "text": ""}],
        "watchdog": {"idleMs": 45000, "lastEvent": "submit"},
    })
    assert ev == "stalled_after_submit" and code == 2, (ev, code, diag)

    # 4. env_var_required -> exit 2 immediately
    ev, code, diag, _ = _eval({
        "ok": True,
        "mcpConnected": True,
        "state": "env_var_required",
        "envVarRequired": True,
        "envVarNames": ["API_KEY"],
    })
    assert ev == "env_var_required" and code == 2, (ev, code, diag)

    # 5. needs_rescue -> exit 2 immediately
    ev, code, diag, _ = _eval({
        "ok": True,
        "mcpConnected": True,
        "state": "waiting_insert",
        "watchdog": {"idleMs": 25000},
    })
    assert ev == "needs_rescue" and code == 2, (ev, code, diag)

    # 6. Frozen generating for >480s with no tool activity -> exit 2
    ev, code, diag, _ = _eval(
        {"ok": True, "mcpConnected": True, "state": "generating", "oomRisk": "low"},
        {"lastToolCallAgeSec": 600.0},
        now=2000.0,
        last_progress_at=1400.0,
        frozen_generating_sec=480.0,
    )
    assert ev == "frozen_generating_no_progress" and code == 2, (ev, code, diag)

    # 7. Healthy idle below settle grace -> stay silent; above settle grace -> exit 0
    ev1, code1, _, _ = _eval(
        {"ok": True, "mcpConnected": True, "state": "idle", "lastTurnRole": "assistant"},
        now=1010.0,
        idle_since=1000.0,
        settle_grace_sec=25.0,
    )
    assert ev1 is None and code1 is None, (ev1, code1)
    ev2, code2, _, _ = _eval(
        {"ok": True, "mcpConnected": True, "state": "idle", "lastTurnRole": "assistant"},
        now=1030.0,
        idle_since=1000.0,
        settle_grace_sec=25.0,
    )
    assert ev2 == "settled_idle" and code2 == 0, (ev2, code2)

    # 8. Unresponsive tab: 1st miss tolerates, 2nd consecutive miss exits 2
    ev3, code3, _, _ = _eval({"ok": False, "error": "timeout"}, unresponsive_streak=1)
    assert ev3 is None and code3 is None, (ev3, code3)
    ev4, code4, _, _ = _eval({"ok": False, "error": "timeout"}, unresponsive_streak=2)
    assert ev4 == "tab_or_bridge_offline" and code4 == 2, (ev4, code4)

    # 9. Idle >= 400K contextTokens -> exit 2 (context_limit_200k)
    ev5, code5, diag5, rec5 = _eval({
        "ok": True,
        "mcpConnected": True,
        "state": "idle",
        "contextTokens": 405000,
        "contextTokenSource": "aistudio_server_rpc",
        "contextHighRisk": True,
        "oomRisk": "low",
    })
    assert ev5 == "context_limit_200k" and code5 == 2 and "HANDOFF.md" in rec5, (ev5, code5, diag5, rec5)

    # 10. DONE sentinel + >= 400K contextTokens -> exit 0 (done_context_200k_warning)
    ev6, code6, diag6, rec6 = _eval({
        "ok": True,
        "mcpConnected": True,
        "state": "idle",
        "sentinel": "DONE",
        "contextTokens": 410000,
        "contextTokenSource": "local_tiktoken_o200k",
        "contextHighRisk": True,
        "oomRisk": "low",
    })
    assert ev6 == "done_context_200k_warning" and code6 == 0 and "HANDOFF.md" in rec6, (ev6, code6, diag6, rec6)

    # 11. Local tiktoken o200k_base counter works cleanly with caching
    tok, src = ww.sup._count_tokens_text("Hello world! 中文 RAG 检索测试 " * 20)
    assert isinstance(tok, int) and tok > 50 and src in ("gemini_count_tokens_api", "local_tiktoken_o200k"), (tok, src)

    # 12. Direct-pair: Gemini 'stalled' while Build is actively tool_running -> NO alarm (waiting_for_peer)
    ev12, code12, d12, w12, _, _ = ww.evaluate_direct_pair(
        {"ok": True, "mcpConnected": True, "channelMode": "gemini", "state": "stalled", "busy": False},
        {"ok": True, "mcpConnected": True, "channelMode": "aistudio_build_app", "state": "tool_running", "busy": True},
        {"consecutiveTailErrors": 0, "lastToolCallAgeSec": 10},
        now=1000.0,
        both_idle_since=None,
        both_idle_sec=180.0,
        worker_last_progress_at=990.0,
        director_last_progress_at=700.0,
        frozen_generating_sec=480.0,
        worker_unresponsive_streak=0,
        director_unresponsive_streak=0,
    )
    assert ev12 is None and code12 is None and d12 == "waiting_for_peer" and w12 == "working", (ev12, code12, d12, w12)

    # 12b. Direct-pair: fresh 0-turn Build tab after new-chat showing 'stalled' while Director researches -> NO worker_stalled hot-loop!
    ev12b, code12b, d12b, w12b, _, _ = ww.evaluate_direct_pair(
        {"ok": True, "mcpConnected": True, "channelMode": "gemini", "state": "tool_running", "busy": True, "turnCount": 19},
        {"ok": True, "mcpConnected": True, "channelMode": "aistudio_build_app", "state": "stalled", "busy": False, "turnCount": 0, "watchdog": {"lastEvent": "new-chat", "idleNotified": True}},
        {"consecutiveTailErrors": 0, "lastToolCallAgeSec": 10},
        now=1000.0,
        both_idle_since=None,
        both_idle_sec=180.0,
        worker_last_progress_at=300.0,
        director_last_progress_at=995.0,
        frozen_generating_sec=480.0,
        worker_unresponsive_streak=0,
        director_unresponsive_streak=0,
    )
    assert ev12b is None and code12b is None and w12b in ("healthy_idle", "waiting_for_peer"), (ev12b, code12b, d12b, w12b)

    # 13. Direct-pair: Build hits 400K idle -> wake host immediately (exit 2)
    ev13, code13, _, w13, _, rec13 = ww.evaluate_direct_pair(
        {"ok": True, "mcpConnected": True, "channelMode": "gemini", "state": "idle", "busy": False},
        {"ok": True, "mcpConnected": True, "channelMode": "aistudio_build_app", "state": "idle", "busy": False, "contextTokens": 404000, "contextHighRisk": True, "contextTokenSource": "aistudio_server_rpc"},
        {"consecutiveTailErrors": 0},
        now=1000.0,
        both_idle_since=990.0,
        both_idle_sec=180.0,
        worker_last_progress_at=990.0,
        director_last_progress_at=990.0,
        frozen_generating_sec=480.0,
        worker_unresponsive_streak=0,
        director_unresponsive_streak=0,
    )
    assert ev13 == "worker_context_limit_200k" and code13 == 2 and "HANDOFF.md" in rec13, (ev13, code13, w13, rec13)

    # 14. Direct-pair: Both idle past both_idle_sec without DONE -> wake host (direct_pair_both_idle)
    ev14, code14, _, _, _, _ = ww.evaluate_direct_pair(
        {"ok": True, "mcpConnected": True, "channelMode": "gemini", "state": "idle", "busy": False},
        {"ok": True, "mcpConnected": True, "channelMode": "aistudio_build_app", "state": "idle", "busy": False},
        {"consecutiveTailErrors": 0},
        now=1200.0,
        both_idle_since=1000.0,
        both_idle_sec=180.0,
        worker_last_progress_at=990.0,
        director_last_progress_at=990.0,
        frozen_generating_sec=480.0,
        worker_unresponsive_streak=0,
        director_unresponsive_streak=0,
    )
    assert ev14 == "direct_pair_both_idle" and code14 == 2, (ev14, code14)

    # 15. Direct-pair: Gemini outputs [[SUPERVISOR_DONE]] while Build is idle -> exit 0
    ev15, code15, _, _, _, _ = ww.evaluate_direct_pair(
        {"ok": True, "mcpConnected": True, "channelMode": "gemini", "state": "idle", "busy": False, "sentinel": "DONE"},
        {"ok": True, "mcpConnected": True, "channelMode": "aistudio_build_app", "state": "idle", "busy": False},
        {"consecutiveTailErrors": 0},
        now=1000.0,
        both_idle_since=995.0,
        both_idle_sec=180.0,
        worker_last_progress_at=990.0,
        director_last_progress_at=995.0,
        frozen_generating_sec=480.0,
        worker_unresponsive_streak=0,
        director_unresponsive_streak=0,
    )
    assert ev15 == "direct_mission_done" and code15 == 0, (ev15, code15)

    # 16. Direct-pair: Gemini outputs [[SUPERVISOR_BLOCKED]] -> exit 2
    ev16, code16, _, _, _, _ = ww.evaluate_direct_pair(
        {"ok": True, "mcpConnected": True, "channelMode": "gemini", "state": "idle", "busy": False, "sentinel": "BLOCKED", "sentinelReason": "need decision"},
        {"ok": True, "mcpConnected": True, "channelMode": "aistudio_build_app", "state": "idle", "busy": False},
        {"consecutiveTailErrors": 0},
        now=1000.0,
        both_idle_since=995.0,
        both_idle_sec=180.0,
        worker_last_progress_at=990.0,
        director_last_progress_at=995.0,
        frozen_generating_sec=480.0,
        worker_unresponsive_streak=0,
        director_unresponsive_streak=0,
    )
    assert ev16 == "director_blocked_sentinel" and code16 == 2, (ev16, code16)

    # 17. Direct-pair: Build daily quota reset crossed local 16:00 while Build is idle -> exit 2 (build_quota_reset_ready)
    ev17, code17, _, _, _, _ = ww.evaluate_direct_pair(
        {"ok": True, "mcpConnected": True, "channelMode": "gemini", "state": "generating", "busy": True},
        {"ok": True, "mcpConnected": True, "channelMode": "aistudio_build_app", "state": "idle", "busy": False},
        {"consecutiveTailErrors": 0},
        now=1000.0,
        both_idle_since=None,
        both_idle_sec=180.0,
        worker_last_progress_at=990.0,
        director_last_progress_at=995.0,
        frozen_generating_sec=480.0,
        worker_unresponsive_streak=0,
        director_unresponsive_streak=0,
        build_quota_exhausted_at="2025-01-01T00:00:00Z",
    )
    assert ev17 == "build_quota_reset_ready" and code17 == 2, (ev17, code17)

    # 18. Direct-pair: Build already resumed working after reset -> NO infinite build_quota_reset_ready loop (P0-3)
    ev18, code18, _, w18, _, _ = ww.evaluate_direct_pair(
        {"ok": True, "mcpConnected": True, "channelMode": "gemini", "state": "idle", "busy": False},
        {"ok": True, "mcpConnected": True, "channelMode": "aistudio_build_app", "state": "tool_running", "busy": True},
        {"consecutiveTailErrors": 0, "lastToolCallAgeSec": 5.0},
        now=1000.0,
        both_idle_since=None,
        both_idle_sec=180.0,
        worker_last_progress_at=995.0,
        director_last_progress_at=900.0,
        frozen_generating_sec=480.0,
        worker_unresponsive_streak=0,
        director_unresponsive_streak=0,
        build_quota_exhausted_at="2025-01-01T00:00:00Z",
    )
    assert ev18 is None and code18 is None and w18 == "working", (ev18, code18, w18)

    # 19. Direct-pair: Build actively running with 4 recent telemetry errors (age 0.0s) -> Gemini waits calmly, NO director_error_loop (P0-4)
    ev19, code19, d19, w19, _, _ = ww.evaluate_direct_pair(
        {"ok": True, "mcpConnected": True, "channelMode": "gemini", "state": "idle", "busy": False},
        {"ok": True, "mcpConnected": True, "channelMode": "aistudio_build_app", "state": "tool_running", "busy": True},
        {"consecutiveTailErrors": 4, "lastToolCallAgeSec": 0.0},
        now=1000.0,
        both_idle_since=None,
        both_idle_sec=180.0,
        worker_last_progress_at=995.0,
        director_last_progress_at=900.0,
        frozen_generating_sec=480.0,
        worker_unresponsive_streak=0,
        director_unresponsive_streak=0,
    )
    assert ev19 is None and code19 is None and d19 == "waiting_for_peer" and w19 == "working", (ev19, code19, d19, w19)

    # 20-23. GovernanceMonitor: DONE gate intercept (fail -> exit 2, pass -> exit 0), critical tamper wake, shadow & single-worker non-blocking
    import os
    import tempfile
    from unittest import mock

    import governance_store as gs

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        gov_root = tmp_path / "gov_store"
        wt = tmp_path / "wt_non_git"
        (wt / "src").mkdir(parents=True)
        (wt / "src" / "flag.txt").write_text("bad\n", encoding="utf-8")
        (wt / "protected.txt").write_text("orig\n", encoding="utf-8")
        contract = {
            "schemaVersion": 1,
            "missionId": "ww-gov-test",
            "contractRevision": 1,
            "title": "Watch Worker Gov Test",
            "workspaceRepoKey": "worktree",
            "requireCleanForGate": False,
            "repos": {"worktree": {"path": str(wt), "vcs": "none"}},
            "protectedAssets": [
                {"id": "PA-1", "repoKey": "worktree", "paths": ["protected.txt"], "policy": "read_only_strict"},
            ],
            "hardRedLines": [],
            "items": [
                {
                    "id": "M-1",
                    "title": "Set flag good",
                    "priority": "P0",
                    "expectedPaths": ["src/flag.txt"],
                    "acceptanceChecks": [
                        {
                            "id": "CHK-FLAG",
                            "type": "cmd",
                            "mode": "exec_fresh",
                            "repoKey": "worktree",
                            "cmd": [sys.executable, "-c", "from pathlib import Path; assert Path('src/flag.txt').read_text().strip() == 'good'"],
                        }
                    ],
                }
            ],
        }
        with mock.patch.dict(os.environ, {"WEB_SUPERVISOR_GOVERNANCE_ROOT": str(gov_root), "MCP_SUPERASSISTANT_DIR": str(tmp_path)}):
            gs.init_mission(contract_data=contract)
            mon = ww.GovernanceMonitor(mission_id="ww-gov-test", probe_every_polls=1, shadow=False, enforce_done_gate=True)

            # 20. Director DONE with failing check -> intercepted (exitCode=2, done_gate_failed)
            res20 = mon.intercept_mission_done()
            assert res20 is not None and res20[0] == "done_gate_failed" and res20[1] == 2, res20

            # 21. Single-worker mode (enforce_done_gate=False) does NOT intercept sub-task DONE
            mon_single = ww.GovernanceMonitor(mission_id="ww-gov-test", probe_every_polls=1, shadow=False, enforce_done_gate=False)
            assert mon_single.intercept_mission_done() is None

            # 22. Protected file tampered -> maybe_probe returns governance_critical (exitCode=2); shadow suppresses
            (wt / "protected.txt").write_text("tampered\n", encoding="utf-8")
            mon_shadow = ww.GovernanceMonitor(mission_id="ww-gov-test", probe_every_polls=1, shadow=True, enforce_done_gate=True)
            assert mon_shadow.maybe_probe(1) is None
            res22 = mon.maybe_probe(1)
            assert res22 is not None and res22[0] == "governance_critical" and res22[1] == 2, res22

            # 23. Restore protected file + fix flag -> DONE gate passes (exitCode=0, direct_mission_done_verified)
            (wt / "protected.txt").write_text("orig\n", encoding="utf-8")
            (wt / "src" / "flag.txt").write_text("good\n", encoding="utf-8")
            res23 = mon.intercept_mission_done()
            assert res23 is not None and res23[0] == "direct_mission_done_verified" and res23[1] == 0, res23

    # 24. Region blocked -> immediate anomaly in evaluate_snapshot
    ev24, code24, diag24, _ = _eval({"ok": True, "mcpConnected": True, "state": "region_blocked", "regionBlocked": True, "regionMessage": "您所在的地区目前不支持"})
    assert ev24 == "region_blocked" and code24 == 2 and diag24 == "region_blocked"

    # 25. _collect_new_wake_errors suppresses transient tool error already self-healed by later ok call
    seen0, errs0 = ww._collect_new_wake_errors({"recentCalls": []}, None)
    seen1, errs1 = ww._collect_new_wake_errors(
        {
            "recentCalls": [
                {"ts": "2026-12-17T10:00:00Z", "tool": "observe_jobs", "status": "rpc_error", "error": "invalid arguments for tool"},
                {"ts": "2026-12-17T10:00:35Z", "tool": "observe_jobs", "status": "ok", "error": ""},
            ]
        },
        seen0,
    )
    assert errs0 == [] and errs1 == [], f"Self-healed error should not wake host: {errs1}"
    _, errs2 = ww._collect_new_wake_errors(
        {
            "recentCalls": [
                {"ts": "2026-12-17T10:01:00Z", "tool": "run_shell", "status": "rpc_error", "error": "invalid arguments for tool"},
            ]
        },
        seen1,
    )
    assert len(errs2) == 1 and errs2[0]["tool"] == "run_shell"

    # 25b. watcher_start_ts suppresses historical errors prior to watcher start even on later polls
    hist_start = datetime.datetime(2026, 12, 17, 17, 28, 0, tzinfo=datetime.timezone.utc).timestamp()
    seen_h0, errs_h0 = ww._collect_new_wake_errors(
        {
            "recentCalls": [
                {"ts": "2026-12-17T17:17:57Z", "tool": "observe_jobs", "status": "rpc_error", "error": "items[0].tail_lines: unknown field"},
            ]
        },
        None,
        watcher_start_ts=hist_start,
    )
    assert errs_h0 == []
    _, errs_h1 = ww._collect_new_wake_errors(
        {
            "recentCalls": [
                {"ts": "2026-12-17T17:17:57Z", "tool": "observe_jobs", "status": "rpc_error", "error": "items[0].tail_lines: unknown field"},
                {"ts": "2026-12-17T17:29:10Z", "tool": "run_shell", "status": "rpc_error", "error": "project: missing required field"},
            ]
        },
        seen_h0,
        watcher_start_ts=hist_start,
    )
    assert len(errs_h1) == 1 and errs_h1[0]["tool"] == "run_shell"

    # 26. oom_high_risk transient idle flicker (<15s) is debounced; settled idle (>=15s) wakes
    ev_o1, code_o1, _, _ = _eval(
        {"ok": True, "mcpConnected": True, "state": "idle", "oomRisk": "high", "turnCount": 97},
        now=1005.0,
        idle_since=1000.0,
        settle_grace_sec=25.0,
    )
    assert ev_o1 is None and code_o1 is None, (ev_o1, code_o1)
    ev_o2, code_o2, _, _ = _eval(
        {"ok": True, "mcpConnected": True, "state": "idle", "oomRisk": "high", "turnCount": 97},
        now=1020.0,
        idle_since=1000.0,
        settle_grace_sec=25.0,
    )
    assert ev_o2 == "oom_high_risk" and code_o2 == 2, (ev_o2, code_o2)

    # 27. Regression v1.4.5: state='generating' + stopVisible=True + idleMs=0 + stale network.phase='completed'
    #     MUST NOT false-wake oom_high_risk in either single-worker or direct-pair mode!
    snap_gen_2359 = {
        "ok": True,
        "responsive": True,
        "mcpConnected": True,
        "channelMode": "aistudio_build_app",
        "state": "generating",
        "busy": True,
        "stopVisible": True,
        "turnCount": 166,
        "oomRisk": "high",
        "contextTokens": 211791,
        "contextLimitTokens": 400000,
        "watchdog": {"idleMs": 0, "lastEvent": "submit"},
        "network": {
            "source": "main_tap",
            "rpcMethod": "StreamRunAgentTask",
            "phase": "completed",
            "httpStatus": 200,
            "streamCompletedAt": 1000.0,
            "lastChunkAt": 1000.0,
        },
    }
    ev_g1, code_g1, diag_g1, _ = _eval(snap_gen_2359, now=1035.0, idle_since=1015.0, settle_grace_sec=25.0)
    assert ev_g1 is None and code_g1 is None and diag_g1 == "working_oom_warning", (ev_g1, code_g1, diag_g1)

    d_idle = {"ok": True, "mcpConnected": True, "state": "idle", "turnCount": 23, "oomRisk": "low", "contextTokens": 81000, "contextLimitTokens": 400000}
    ev_dp1, code_dp1, _, w_diag_dp1, _, _ = ww.evaluate_direct_pair(
        d_idle,
        snap_gen_2359,
        {"consecutiveTailErrors": 0},
        now=1035.0,
        both_idle_since=None,
        both_idle_sec=180.0,
        worker_last_progress_at=1035.0,
        director_last_progress_at=1000.0,
        frozen_generating_sec=480.0,
        worker_unresponsive_streak=0,
        director_unresponsive_streak=0,
        worker_idle_since=None,
    )
    assert ev_dp1 is None and code_dp1 is None and w_diag_dp1 == "working_oom_warning", (ev_dp1, w_diag_dp1)

    # Direct-pair 1-poll idle reload flicker (<15s) debounces worker_oom_high_risk; >=15s wakes cleanly
    w_idle_oom = {"ok": True, "mcpConnected": True, "state": "idle", "turnCount": 135, "oomRisk": "high"}
    ev_dp_f1, _, _, _, _, _ = ww.evaluate_direct_pair(
        d_idle, w_idle_oom, {"consecutiveTailErrors": 0},
        now=1005.0, both_idle_since=1000.0, both_idle_sec=180.0,
        worker_last_progress_at=1000.0, director_last_progress_at=1000.0,
        frozen_generating_sec=480.0, worker_unresponsive_streak=0, director_unresponsive_streak=0,
        worker_idle_since=1000.0,
    )
    assert ev_dp_f1 is None, ev_dp_f1
    ev_dp_f2, code_dp_f2, _, _, _, _ = ww.evaluate_direct_pair(
        d_idle, w_idle_oom, {"consecutiveTailErrors": 0},
        now=1016.0, both_idle_since=1000.0, both_idle_sec=180.0,
        worker_last_progress_at=1000.0, director_last_progress_at=1000.0,
        frozen_generating_sec=480.0, worker_unresponsive_streak=0, director_unresponsive_streak=0,
        worker_idle_since=1000.0,
    )
    assert ev_dp_f2 == "worker_oom_high_risk" and code_dp_f2 == 2, (ev_dp_f2, code_dp_f2)

    # 28. Regression v1.4.7: Compaction MCP tool-declaration-loss detection & guarded auto-reinject
    snap_0701_build = {
        "ok": True,
        "mcpConnected": True,
        "channelMode": "aistudio_build_app",
        "state": "stalled",
        "turnCount": 50,
        "sentinel": "BLOCKED",
        "sentinelReason": "AI Studio auto-compaction resume stripped webcodex MCP tool declarations; send a continuation prompt via Web-MCP to re-inject webcodex tools and resume Exp-B2-Data from exp_b2_corpus_ws compilation",
    }
    snap_0045_brain = {
        "ok": True,
        "mcpConnected": True,
        "channelMode": "gemini",
        "state": "idle",
        "turnCount": 44,
        "sentinel": "BLOCKED",
        "sentinelReason": "webcodex and web-supervisor tools are not available in this execution environment",
    }
    snap_gate_blocked = {
        "ok": True,
        "mcpConnected": True,
        "channelMode": "aistudio_build_app",
        "state": "idle",
        "turnCount": 342,
        "sentinel": "BLOCKED",
        "sentinelReason": "G-HOLDOUT neg_fpr=0.30 exceeds 0.05 floor; awaiting human decision",
    }
    snap_proxy_down = {**snap_0701_build, "mcpConnected": False}
    assert ww.sup.is_tool_declaration_loss_block(snap_0701_build) is True
    assert ww.sup.is_tool_declaration_loss_block(snap_0045_brain) is True
    assert ww.sup.is_tool_declaration_loss_block(snap_gate_blocked) is False
    assert ww.sup.is_tool_declaration_loss_block(snap_proxy_down) is False
    assert ww.sup.has_server_compaction_drift(
        {"turnCount": 50, "contextRpcStale": True, "contextRpcRawTokens": 30702, "contextTextChars": 935238}
    ) is True
    assert ww.sup.has_server_compaction_drift(
        {"turnCount": 5, "contextRpcStale": True, "contextRpcRawTokens": 30702, "contextTextChars": 935238}
    ) is False

    dispatched_calls = []
    orig_rpc = ww.sup._rpc
    try:
        def _fake_rpc(action, tab_id=None, payload=None, timeout_sec=15.0):
            dispatched_calls.append((action, tab_id, payload))
            return {"ok": True, "inserted": True, "submitted": True, "instructionsInjected": True}

        ww.sup._rpc = _fake_rpc
        cr_state = {}
        ok_gate, _ = ww._attempt_compaction_tool_reinject(1069054338, snap_gate_blocked, cr_state, role="worker", now_ts=2000.0)
        assert ok_gate is False and len(dispatched_calls) == 0
        ok_cr1, msg_cr1 = ww._attempt_compaction_tool_reinject(1069054338, snap_0701_build, cr_state, role="worker", now_ts=2000.0)
        assert ok_cr1 is True and "compaction-reinject" in msg_cr1
        assert len(dispatched_calls) == 1 and dispatched_calls[0][2]["injectInstructions"] == "always"
        ok_cool, _ = ww._attempt_compaction_tool_reinject(1069054338, snap_0701_build, cr_state, role="worker", now_ts=2015.0)
        assert ok_cool is True and len(dispatched_calls) == 1
        ok_same_turn_esc, msg_esc1 = ww._attempt_compaction_tool_reinject(1069054338, snap_0701_build, cr_state, role="worker", now_ts=2060.0)
        assert ok_same_turn_esc is False and "without turn progress" in msg_esc1
        ok_cr2, _ = ww._attempt_compaction_tool_reinject(1069054338, {**snap_0701_build, "turnCount": 92}, cr_state, role="worker", now_ts=2400.0)
        assert ok_cr2 is True and len(dispatched_calls) == 2
        ok_cr3, msg_esc3 = ww._attempt_compaction_tool_reinject(1069054338, {**snap_0701_build, "turnCount": 130}, cr_state, role="worker", now_ts=2700.0)
        assert ok_cr3 is False and "rate-limit reached" in msg_esc3 and len(dispatched_calls) == 2
    finally:
        ww.sup._rpc = orig_rpc

    # 29. Regression v1.4.8: DBG-01 (Worker->Director auto-relay), DBG-02 (serverCompacted fresh RPC & soft_context_guard), DBG-06 (Gemini stale stop residual), DBG-14 (self-debug-loop skill), DBG-15 (Auto->Carbon restore)
    # 29a. DBG-02: Fresh LoadCodeAssistantInteractionHistory right after StreamRunAgentTask is serverCompacted (not 469K false alarm)
    comp_snap = {
        "ok": True,
        "url": "https://aistudio.google.com/apps/demo",
        "channelMode": "aistudio_build_app",
        "turnCount": 223,
        "contextTokens": 38971,
        "contextTokenSource": "aistudio_server_rpc",
        "contextTokenTs": 1797525909674,
        "contextTextChars": 935238,
        "contextTextHash": "comp-hash",
        "network": {"source": "main_tap", "phase": "streaming", "lastChunkAt": 1797525910.224, "streamCompletedAt": 0.0},
    }
    enr_comp = ww.sup._enrich_context_tokens(1069054338, dict(comp_snap), fetch_if_missing=False)
    assert enr_comp["serverCompacted"] is True and enr_comp["contextTokens"] == 38971 and enr_comp["contextHighRisk"] is False, enr_comp
    assert enr_comp["contextTokenSource"] == "aistudio_server_rpc_compacted"
    assert ww.sup.has_server_compaction_drift(enr_comp) is True

    # 29b. DBG-02: soft_context_guard=True keeps direct watcher alive when Build local tiktoken > 400K
    w_high_dom = {"ok": True, "mcpConnected": True, "state": "idle", "turnCount": 153, "oomRisk": "high", "contextTokens": 445444, "contextLimitTokens": 400000, "contextHighRisk": True}
    ev_soft, code_soft, _, _, pdiag_soft, _ = ww.evaluate_direct_pair(
        d_idle, w_high_dom, {"consecutiveTailErrors": 0},
        now=3020.0, both_idle_since=3000.0, both_idle_sec=180.0,
        worker_last_progress_at=3000.0, director_last_progress_at=3000.0,
        frozen_generating_sec=480.0, worker_unresponsive_streak=0, director_unresponsive_streak=0,
        worker_idle_since=3000.0, soft_context_guard=True,
    )
    assert ev_soft is None and code_soft is None and pdiag_soft == "direct_pair_working", (ev_soft, pdiag_soft)

    # 29c. DBG-01 & DBG-15: Auto-relay Build DONE -> idle Gemini Director (plus auto-restoring Director from '自动' -> 'carbon')
    w_done_snap = {
        "ok": True, "mcpConnected": True, "channelMode": "aistudio_build_app", "state": "idle",
        "turnCount": 160, "sentinel": "DONE", "contextTokens": 445444, "contextHighRisk": True, "oomRisk": "high",
        "lastAssistantReply": "Exp-B2 Round 1-5 completed.\n[[SUPERVISOR_DONE]]",
    }
    d_auto_snap = {
        "ok": True, "mcpConnected": True, "channelMode": "gemini", "site": "Gemini", "state": "stalled",
        "turnCount": 44, "liveDomModelLabel": "Gemini 自动", "contextModel": "Gemini 自动", "composerDraftLen": 0,
    }
    assert ww.sup.is_auto_or_weak_gemini_model(d_auto_snap) is True
    assert ww.sup.is_auto_or_weak_gemini_model({**d_auto_snap, "liveDomModelLabel": "Carbon"}) is False
    relay_rpcs = []
    orig_rpc2 = ww.sup._rpc
    try:
        def _fake_rpc2(action, tab_id=None, payload=None, timeout_sec=15.0):
            relay_rpcs.append((action, tab_id, payload))
            if action == "intervene":
                return {"ok": True, "before": "Gemini 自动", "after": "Carbon"}
            return {"ok": True, "inserted": True, "submitted": True}
        ww.sup._rpc = _fake_rpc2
        r_tracker = {}
        ok_rel1, rel_msg1 = ww._attempt_worker_to_director_relay(
            1069054338, 1069053698, w_done_snap, d_auto_snap, "done_context_200k_warning", "waiting_for_peer", r_tracker, now_ts=4000.0, persist=False
        )
        assert ok_rel1 is True and "auto-relay" in rel_msg1
        # First RPC restored model to carbon, second RPC dispatched [AUTO-RELAY FROM BUILD WORKER] to Director!
        assert relay_rpcs[0][0] == "intervene" and relay_rpcs[0][2]["model"] == "carbon"
        assert relay_rpcs[1][0] == "dispatch" and relay_rpcs[1][1] == 1069053698 and "[AUTO-RELAY FROM BUILD WORKER" in relay_rpcs[1][2]["prompt"]
        # Duplicate poll on same worker turn 160 DONE is deduplicated
        ok_rel_dup, _ = ww._attempt_worker_to_director_relay(
            1069054338, 1069053698, w_done_snap, d_auto_snap, "done_context_200k_warning", "waiting_for_peer", r_tracker, now_ts=4015.0, persist=False
        )
        assert ok_rel_dup is False and len(relay_rpcs) == 2
    finally:
        ww.sup._rpc = orig_rpc2

    # 29d. DBG-06: Gemini stale stopVisible=True after >=90s idle unsticks _is_effective_active -> False
    gem_stuck_stop = {
        "ok": True, "responsive": True, "mcpConnected": True, "channelMode": "gemini",
        "state": "generating", "busy": True, "stopVisible": True,
        "runningExecCards": 0, "pendingExecCards": 0, "lastReplyLen": 2307,
        "sentinel": "DONE", "watchdog": {"idleMs": 120000},
    }
    assert ww.sup._is_effective_active(gem_stuck_stop, now_ts=5000.0) is False
    diag_unstuck, _ = ww.sup._classify_health(gem_stuck_stop, {"consecutiveTailErrors": 0}, now_ts=5000.0)
    assert diag_unstuck == "done_sentinel", diag_unstuck

    # 29e. DBG-14: get_gemini_skills includes self-debug-loop
    sk_res = ww.sup._handle_tool_call("web_intervene", {"action": "get_gemini_skills"})
    sk_names = [s["name"] for s in sk_res.get("skills", [])]
    assert "self-debug-loop" in sk_names, sk_names

    # 29f. DBG-01 & DBG-03 resident MCP fallback (works even when watch_worker.py is not running!)
    import tempfile
    with tempfile.TemporaryDirectory() as tmp_ar:
        ar_file = Path(tmp_ar) / "auto-relay-state.json"
        ms_direct = {"mode": "direct", "boundTabs": {"directorTabId": 101, "workerTabId": 202}}
        res_calls = []
        orig_rpc3 = ww.sup._rpc
        try:
            def _fake_rpc3(action, tab_id=None, payload=None, timeout_sec=15.0):
                res_calls.append((action, tab_id, payload))
                return {"ok": True, "submitted": True}
            ww.sup._rpc = _fake_rpc3
            # Compaction BLOCKED on Worker 202 heals directly via resident hook
            acts1 = ww.sup.maybe_resident_auto_heal_and_relay(
                [
                    {"tabId": 101, "ok": True, "channelMode": "gemini", "state": "idle", "turnCount": 10},
                    {"tabId": 202, "ok": True, "mcpConnected": True, "channelMode": "aistudio_build_app", "state": "stalled", "turnCount": 50, "sentinel": "BLOCKED", "sentinelReason": "AI Studio auto-compaction resume stripped webcodex MCP tool declarations"},
                ],
                ms_direct, now_ts=6000.0, state_path=ar_file,
            )
            assert len(acts1) == 1 and acts1[0]["kind"] == "resident_compaction_reinject" and res_calls[-1][1] == 202
            # Worker 202 DONE relays directly to idle Director 101 via resident hook (and deduplicates on repeat)
            acts2 = ww.sup.maybe_resident_auto_heal_and_relay(
                [
                    {"tabId": 101, "ok": True, "channelMode": "gemini", "state": "idle", "turnCount": 10},
                    {"tabId": 202, "ok": True, "mcpConnected": True, "channelMode": "aistudio_build_app", "state": "idle", "turnCount": 55, "sentinel": "DONE", "lastAssistantReply": "All done.\n[[SUPERVISOR_DONE]]"},
                ],
                ms_direct, now_ts=6100.0, state_path=ar_file,
            )
            assert len(acts2) == 1 and acts2[0]["kind"] == "resident_worker_to_director_relay" and res_calls[-1][1] == 101
            acts2_dup = ww.sup.maybe_resident_auto_heal_and_relay(
                [
                    {"tabId": 101, "ok": True, "channelMode": "gemini", "state": "idle", "turnCount": 10},
                    {"tabId": 202, "ok": True, "mcpConnected": True, "channelMode": "aistudio_build_app", "state": "idle", "turnCount": 55, "sentinel": "DONE", "lastAssistantReply": "All done.\n[[SUPERVISOR_DONE]]"},
                ],
                ms_direct, now_ts=6110.0, state_path=ar_file,
            )
            assert acts2_dup == []
        finally:
            ww.sup._rpc = orig_rpc3

    print("ALL WATCH WORKER TESTS PASSED (30/30)!")
    return 0


def test_watch_worker_full_29_suite():
    import importlib.util, subprocess
    py315 = Path(r"C:\Python315\python.exe")
    if importlib.util.find_spec("tiktoken") is None and py315.is_file():
        r = subprocess.run([str(py315), str(Path(__file__).resolve())], capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert r.returncode == 0, r.stdout + r.stderr
    else:
        assert main() == 0


def test_v146_v147_datetime_and_compaction_reinject():
    # Works in any Python/pytest venv (even without optional tiktoken)
    t_start = datetime.datetime(2026, 12, 17, 17, 28, 0, tzinfo=datetime.timezone.utc).timestamp()
    seen0, errs0 = ww._collect_new_wake_errors(
        {"recentCalls": [{"ts": "2026-12-17T17:17:57Z", "tool": "observe_jobs", "status": "rpc_error", "error": "unknown field"}]},
        None,
        watcher_start_ts=t_start,
    )
    assert errs0 == []
    _, errs1 = ww._collect_new_wake_errors(
        {"recentCalls": [{"ts": "2026-12-17T17:29:10Z", "tool": "run_shell", "status": "rpc_error", "error": "missing required field"}]},
        seen0,
        watcher_start_ts=t_start,
    )
    assert len(errs1) == 1
    snap_blk = {
        "ok": True,
        "mcpConnected": True,
        "channelMode": "aistudio_build_app",
        "turnCount": 50,
        "sentinel": "BLOCKED",
        "sentinelReason": "AI Studio auto-compaction resume stripped webcodex MCP tool declarations",
    }
    assert ww.sup.is_tool_declaration_loss_block(snap_blk) is True
    assert ww.sup.is_tool_declaration_loss_block({**snap_blk, "sentinelReason": "G-HOLDOUT neg_fpr=0.30 > 0.05"}) is False


def test_v1411_hydrogen_downgrade_quota_brake_and_rotation():
    import os
    import tempfile
    import time
    import quota_reset_timer as qrt

    # 1. Hydrogen / Auto / Fast / Flash / 轻量 MUST all be recognized as weak Gemini models (fixes \x08 & Hydrogen bug)
    for lbl in ("Hydrogen", "4 Hydrogen", "gemini-4-hydrogen", "Auto", "Gemini Auto", "Fast", "Flash", "自动", "日常帮助", "快速 4 Hydrogen"):
        assert ww.sup.is_auto_or_weak_gemini_model({"channelMode": "gemini", "liveDomModelLabel": lbl}) is True, lbl
    for lbl in ("Carbon", "代码和复杂工作 4 Carbon", "Neon", "Pro", "Thinking"):
        assert ww.sup.is_auto_or_weak_gemini_model({"channelMode": "gemini", "liveDomModelLabel": lbl}) is False, lbl

    # 2. Monotonic Gemini session weight flags virtualized/pruned heavy sessions for rotation
    w_heavy = ww.sup.evaluate_gemini_session_weight(
        {"channelMode": "gemini", "contextTextChars": 89000, "watchdog": {"prunedPanels": 147}}
    )
    assert w_heavy["geminiRotationRecommended"] is True
    assert w_heavy["estimatedTrueContextTokens"] >= 130000
    w_light = ww.sup.evaluate_gemini_session_weight(
        {"channelMode": "gemini", "contextTextChars": 12000, "watchdog": {"prunedPanels": 2}}
    )
    assert w_light["geminiRotationRecommended"] is False

    # 3. 80% soft brake blocks auto-relay & 90% hard brake blocks web_dispatch_task; fail-closed weak model restore
    orig_dir = os.environ.get("MCP_SUPERASSISTANT_DIR")
    orig_rpc = ww.sup._rpc
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["MCP_SUPERASSISTANT_DIR"] = tmp
        try:
            q_soft = ww.sup.save_gemini_quota_state({"fiveHourPct": 85, "weeklyPct": 31, "capturedAt": 2000.0})
            assert q_soft["brakeState"] == "soft_80"
            relayed, msg = ww._attempt_worker_to_director_relay(
                202, 101,
                {"ok": True, "channelMode": "aistudio_build_app", "state": "idle", "turnCount": 10, "sentinel": "DONE"},
                {"ok": True, "channelMode": "gemini", "state": "idle", "turnCount": 5, "liveDomModelLabel": "Carbon"},
                "done_sentinel", "idle", {}, now_ts=2010.0,
            )
            assert relayed is False and "quota brake" in msg.lower(), msg

            # Clear quota to ok (30%), test fail-closed weak-model restore in auto-relay when select_model fails
            ww.sup.save_gemini_quota_state({"fiveHourPct": 30, "weeklyPct": 20, "capturedAt": 2000.0})
            rpc_calls = []
            def _fake_fail_select(action, tab_id=None, payload=None, timeout_sec=15.0):
                rpc_calls.append((action, tab_id, payload))
                if action == "intervene" and (payload or {}).get("interveneAction") == "select_model":
                    return {"ok": False, "error": "model_option_not_found"}
                return {"ok": True, "submitted": True}
            ww.sup._rpc = _fake_fail_select
            relayed2, msg2 = ww._attempt_worker_to_director_relay(
                202, 101,
                {"ok": True, "channelMode": "aistudio_build_app", "state": "idle", "turnCount": 11, "sentinel": "DONE"},
                {"ok": True, "channelMode": "gemini", "state": "idle", "turnCount": 5, "liveDomModelLabel": "Hydrogen"},
                "done_sentinel", "idle", {}, now_ts=2020.0,
            )
            assert relayed2 is False and "auto-restore" in msg2.lower(), msg2
            assert all(c[0] != "dispatch" for c in rpc_calls), rpc_calls

            # 90% hard brake blocks web_dispatch_task to Gemini unless force_ignore_quota_brake=True
            ww.sup.save_gemini_quota_state({"fiveHourPct": 95, "weeklyPct": 31, "capturedAt": time.time()})
            def _fake_inspect_gem(action, tab_id=None, payload=None, timeout_sec=15.0):
                if action == "inspect":
                    return {"ok": True, "site": "Gemini", "channelMode": "gemini", "state": "idle", "turnCount": 4, "liveDomModelLabel": "Carbon"}
                return {"ok": True, "submitted": True}
            ww.sup._rpc = _fake_inspect_gem
            d_blk = ww.sup._handle_tool_call("web_dispatch_task", {"tab_id": 101, "prompt": "hi", "wait_mode": "async"})
            assert d_blk["ok"] is False and d_blk["error"] == "gemini_quota_brake_active", d_blk
            d_force = ww.sup._handle_tool_call("web_dispatch_task", {"tab_id": 101, "prompt": "hi", "wait_mode": "async", "force_ignore_quota_brake": True})
            assert d_force["ok"] is True, d_force

            # 4. quota_reset_timer._probe_once uses 0-cost usage page recovery & skips heavy-session PROBE_PROMPT
            ww.sup.save_gemini_quota_state({"fiveHourPct": 12, "weeklyPct": 31, "capturedAt": time.time()})
            probe_dispatches = []
            def _fake_qrt_rpc(action, tab_id=None, payload=None, timeout_sec=15.0):
                if action == "dispatch":
                    probe_dispatches.append(payload)
                return {"ok": True, "site": "Gemini", "channelMode": "gemini", "state": "idle", "turnCount": 20, "contextTextChars": 450000, "watchdog": {"prunedPanels": 60}}
            ww.sup._rpc = _fake_qrt_rpc
            outcome, detail = qrt._probe_once(101, 30.0, 5.0)
            assert outcome == "available" and detail["reason"] == "usage_page_quota_recovered", (outcome, detail)
            assert probe_dispatches == []

            # Without usage-page data, heavy session refuses to waste PROBE_PROMPT unless allow_heavy_probe=True
            (Path(tmp) / "gemini-quota-state.json").unlink(missing_ok=True)
            outcome2, detail2 = qrt._probe_once(101, 30.0, 5.0)
            assert outcome2 == "blocked" and detail2["reason"] == "heavy_session_probe_skipped", (outcome2, detail2)
            assert probe_dispatches == []
        finally:
            ww.sup._rpc = orig_rpc
            if orig_dir is None:
                os.environ.pop("MCP_SUPERASSISTANT_DIR", None)
            else:
                os.environ["MCP_SUPERASSISTANT_DIR"] = orig_dir


if __name__ == "__main__":
    raise SystemExit(main())
