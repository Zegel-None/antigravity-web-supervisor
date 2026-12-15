# -*- coding: utf-8 -*-
"""Zero-token deterministic background watcher for Gemini Web & AI Studio Build workers.

Supports two supervision modes:
  1. Single-worker mode (`--tab-id <id>`, host-led orchestration):
     Polls one worker tab + tool-telemetry.jsonl every 15s at 0 LLM token cost.
  2. Direct-pair mode (`--mode direct --director-tab <G> --worker-tab <B>`):
     Watches BOTH Gemini (director) and AI Studio Build (worker) simultaneously at 0 LLM token cost.
     Suppresses false 'stalled' alarms on Gemini while Build is actively working, and wakes the host
     immediately on:
       - Gemini [[SUPERVISOR_DONE]] / [[SUPERVISOR_BLOCKED]]
       - Either tab offline / MCP disconnected / needs_rescue / error_loop / quota_exhausted
       - Either tab hitting 200K context limit (so host drives HANDOFF.md + new_session rotation)
       - Build daily quota reset crossing local 16:00 (UTC+8 / 00:00 PT)
       - Both tabs idle simultaneously past --both-idle-sec without DONE (missed peer callback)

Exit codes:
  0  Mission/worker finished cleanly ([[SUPERVISOR_DONE]] or continuous healthy_idle)
  2  Anomaly / rotation / quota reset / blocker requiring host intervention
  3  Periodic sanity heartbeat (still actively running cleanly; spot-check & re-arm)
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

# Reuse supervisor_mcp's loopback RPC, telemetry reader, mode_state, and unified health classifier (DRY)
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import mode_state  # noqa: E402
import supervisor_mcp as sup  # noqa: E402

IMMEDIATE_ANOMALIES = {
    "stalled_after_submit",
    "needs_rescue",
    "stalled",
    "circuit_breaker_tripped",
    "env_var_required",
    "quota_exhausted",
    "blocked_sentinel",
    "mcp_proxy_disconnected",
    "error_loop",
}

DONE_DIAGNOSES = {
    "done_sentinel",
    "done_oom_warning",
    "done_context_200k_warning",
}

ACTIVE_STATES = sup.ACTIVE_WORKER_STATES


def evaluate_snapshot(
    snap: dict[str, Any],
    telem: dict[str, Any],
    *,
    now: float,
    elapsed_sec: float,
    idle_since: float | None,
    settle_grace_sec: float,
    last_progress_at: float,
    frozen_generating_sec: float,
    unresponsive_streak: int,
) -> tuple[str | None, int | None, str, str]:
    """Pure single-worker decision helper (unit-testable).

    Returns (wake_event, exit_code, diagnosis, recommended_action).
    If wake_event is None, keep watching.
    """
    diag, rec = sup._classify_health(snap, telem)

    if not snap.get("ok"):
        if unresponsive_streak >= 2:
            return ("tab_or_bridge_offline", 2, diag, rec)
        return (None, None, diag, rec)

    if diag in DONE_DIAGNOSES:
        return (diag, 0, diag, rec)

    if diag in IMMEDIATE_ANOMALIES:
        return (diag, 2, diag, rec)

    state = str(snap.get("state") or "idle")
    active = state in ACTIVE_STATES

    if active:
        stale_for = now - last_progress_at
        last_tool_age = telem.get("lastToolCallAgeSec")
        tool_stale = (last_tool_age is None) or (float(last_tool_age) >= frozen_generating_sec)
        if state == "generating" and stale_for >= frozen_generating_sec and tool_stale:
            return (
                "frozen_generating_no_progress",
                2,
                "frozen_generating_no_progress",
                f"Worker stayed in 'generating' with zero turn/DOM/tool progress for {int(stale_for)}s; inspect tab or stop/nudge.",
            )
        return (None, None, diag, rec)

    # Idle (healthy_idle, context_limit_200k, or oom_high_risk without DONE sentinel)
    if diag in ("context_limit_200k", "oom_high_risk"):
        return (diag, 2, diag, rec)

    if idle_since is not None:
        idle_dur = now - idle_since
        if elapsed_sec >= min(20.0, settle_grace_sec) and idle_dur >= settle_grace_sec:
            return ("settled_idle", 0, diag, rec)

    return (None, None, diag, rec)


def evaluate_direct_pair(
    director_snap: dict[str, Any],
    worker_snap: dict[str, Any],
    telem: dict[str, Any],
    *,
    now: float,
    both_idle_since: float | None,
    both_idle_sec: float,
    worker_last_progress_at: float,
    director_last_progress_at: float,
    frozen_generating_sec: float,
    worker_unresponsive_streak: int,
    director_unresponsive_streak: int,
    build_quota_exhausted_at: str = "",
) -> tuple[str | None, int | None, str, str, str, str]:
    """Pure dual-tab direct-mode decision helper (unit-testable).

    Returns (wake_event, exit_code, director_diag, worker_diag, primary_diag, recommended_action).
    If wake_event is None, keep watching silently at 0 token cost.
    """
    worker_ok = bool(worker_snap.get("ok"))
    director_ok = bool(director_snap.get("ok"))
    if not worker_ok and worker_unresponsive_streak >= 2:
        return (
            "worker_tab_or_bridge_offline",
            2,
            "unknown",
            "offline_or_crashed",
            "worker_offline",
            "Build worker tab/bridge unresponsive for 2+ polls; check 3006/17755/extension and reload.",
        )
    if not director_ok and director_unresponsive_streak >= 2:
        return (
            "director_tab_or_bridge_offline",
            2,
            "offline_or_crashed",
            "unknown",
            "director_offline",
            "Gemini director tab/bridge unresponsive for 2+ polls; check 3006/17755/extension and reload.",
        )
    if not worker_ok or not director_ok:
        return (None, None, "transient_probe_miss", "transient_probe_miss", "probing", "Transient probe miss; retrying.")

    w_state = str(worker_snap.get("state") or "idle")
    d_state = str(director_snap.get("state") or "idle")
    w_active = w_state in ACTIVE_STATES or bool(worker_snap.get("busy"))
    d_active = d_state in ACTIVE_STATES or bool(director_snap.get("busy"))

    w_diag, w_rec = sup._classify_health(worker_snap, telem, peer_active_in_direct=False)
    # Director waiting calmly while Build worker is active is normal (not 'stalled').
    d_diag, d_rec = sup._classify_health(director_snap, telem, peer_active_in_direct=w_active)

    # 0. Daily quota reset failback (only wake if Build hasn't already resumed working/done on its own)
    if (
        build_quota_exhausted_at
        and mode_state.has_passed_next_daily_reset(build_quota_exhausted_at)
        and w_diag not in ("working", "working_oom_warning", "working_context_200k_warning", "working_plan_b_pending", *DONE_DIAGNOSES)
    ):
        return (
            "build_quota_reset_ready",
            2,
            d_diag,
            w_diag,
            "build_quota_reset_ready",
            "AI Studio Build daily quota crossed 00:00 PT (16:00 UTC+8) reset; reload/rotate Build tab and fail back from Gemini to Build.",
        )

    # 1. Mission completion / human escalation from Gemini director
    if d_diag in DONE_DIAGNOSES and not w_active:
        return ("direct_mission_done", 0, d_diag, w_diag, d_diag, d_rec)
    if d_diag == "blocked_sentinel":
        return ("director_blocked_sentinel", 2, d_diag, w_diag, d_diag, d_rec)

    # 2. Immediate anomalies on worker (Build)
    if w_diag in IMMEDIATE_ANOMALIES:
        return (f"worker_{w_diag}", 2, d_diag, w_diag, w_diag, f"[Build Worker] {w_rec}")

    # 3. Immediate anomalies on director (Gemini) — 'waiting_for_peer' is excluded by design
    if d_diag in IMMEDIATE_ANOMALIES:
        return (f"director_{d_diag}", 2, d_diag, w_diag, d_diag, f"[Gemini Director] {d_rec}")

    # 4. Proactive 200K context / high OOM governance (host drives HANDOFF + new_session)
    if w_diag in ("context_limit_200k", "oom_high_risk", "done_context_200k_warning", "done_oom_warning"):
        return (
            f"worker_{w_diag}",
            2,
            d_diag,
            w_diag,
            w_diag,
            f"[Build Worker] {w_rec} Instruct Gemini director to ensure HANDOFF.md is written and rotate Build via new_session.",
        )
    if d_diag in ("context_limit_200k", "oom_high_risk"):
        return (
            f"director_{d_diag}",
            2,
            d_diag,
            w_diag,
            d_diag,
            f"[Gemini Director] {d_rec} Rotate Gemini director after updating HANDOFF.md.",
        )

    # 5. Frozen 'generating' detection on active side
    last_tool_age = telem.get("lastToolCallAgeSec")
    tool_stale = (last_tool_age is None) or (float(last_tool_age) >= frozen_generating_sec)
    if w_state == "generating" and (now - worker_last_progress_at) >= frozen_generating_sec and tool_stale:
        return (
            "worker_frozen_generating",
            2,
            d_diag,
            "frozen_generating_no_progress",
            "worker_frozen_generating",
            f"Build worker stayed in 'generating' with zero progress for {int(now - worker_last_progress_at)}s; inspect or stop/nudge.",
        )
    if d_state == "generating" and (now - director_last_progress_at) >= frozen_generating_sec and tool_stale:
        return (
            "director_frozen_generating",
            2,
            "frozen_generating_no_progress",
            w_diag,
            "director_frozen_generating",
            f"Gemini director stayed in 'generating' with zero progress for {int(now - director_last_progress_at)}s; inspect or stop/nudge.",
        )

    # 6. Both tabs idle simultaneously without mission DONE (missed peer callback / stalled handoff)
    if not w_active and not d_active and both_idle_since is not None:
        if (now - both_idle_since) >= both_idle_sec:
            return (
                "direct_pair_both_idle",
                2,
                d_diag,
                w_diag,
                "direct_pair_both_idle",
                f"Both Gemini director and Build worker have been idle for {int(now - both_idle_since)}s without [[SUPERVISOR_DONE]]; inspect who forgot to send the peer callback and nudge.",
            )

    return (None, None, d_diag, w_diag, "direct_pair_working", "Direct pair healthy and progressing.")


def _compact_tab_summary(tab_id: int, diag: str, snap: dict[str, Any]) -> dict[str, Any]:
    wd = snap.get("watchdog") if isinstance(snap.get("watchdog"), dict) else {}
    return {
        "tabId": tab_id,
        "diagnosis": diag,
        "state": snap.get("state"),
        "channelMode": snap.get("channelMode"),
        "turnCount": snap.get("turnCount"),
        "toolResultCount": snap.get("toolResultCount"),
        "domNodes": snap.get("domNodes"),
        "oomRisk": snap.get("oomRisk"),
        "contextTokens": snap.get("contextTokens"),
        "contextTokenSource": snap.get("contextTokenSource"),
        "contextModel": snap.get("contextModel"),
        "contextLimitTokens": snap.get("contextLimitTokens"),
        "contextHighRisk": bool(snap.get("contextHighRisk")),
        "sentinel": snap.get("sentinel"),
        "sentinelReason": snap.get("sentinelReason") or "",
        "envVarRequired": bool(snap.get("envVarRequired")),
        "envVarNames": snap.get("envVarNames") or [],
        "lastTurnRole": snap.get("lastTurnRole"),
        "watchdogIdleSec": round(float(wd.get("idleMs") or 0) / 1000.0, 1),
        "watchdogLastEvent": wd.get("lastEvent"),
        "rescuedCards": wd.get("rescuedCards"),
        "lastReplyTail": str(snap.get("lastReplyTail") or "")[-240:],
    }


def _compact_payload(
    event: str,
    exit_code: int,
    tab_id: int,
    elapsed_sec: float,
    polls: int,
    diag: str,
    rec: str,
    snap: dict[str, Any],
    telem: dict[str, Any],
) -> dict[str, Any]:
    wd = snap.get("watchdog") if isinstance(snap.get("watchdog"), dict) else {}
    return {
        "watcher": "watch_worker_v1",
        "event": event,
        "exitCode": exit_code,
        "tabId": tab_id,
        "elapsedSec": round(elapsed_sec, 1),
        "polls": polls,
        "diagnosis": diag,
        "recommendedAction": rec,
        "state": snap.get("state"),
        "channelMode": snap.get("channelMode"),
        "turnCount": snap.get("turnCount"),
        "toolResultCount": snap.get("toolResultCount"),
        "domNodes": snap.get("domNodes"),
        "oomRisk": snap.get("oomRisk"),
        "contextTokens": snap.get("contextTokens"),
        "contextTokenSource": snap.get("contextTokenSource"),
        "contextModel": snap.get("contextModel"),
        "contextLimitTokens": snap.get("contextLimitTokens"),
        "contextHighRisk": bool(snap.get("contextHighRisk")),
        "sentinel": snap.get("sentinel"),
        "sentinelReason": snap.get("sentinelReason") or "",
        "envVarRequired": bool(snap.get("envVarRequired")),
        "envVarNames": snap.get("envVarNames") or [],
        "lastTurnRole": snap.get("lastTurnRole"),
        "watchdogIdleSec": round(float(wd.get("idleMs") or 0) / 1000.0, 1),
        "watchdogLastEvent": wd.get("lastEvent"),
        "rescuedCards": wd.get("rescuedCards"),
        "lastToolCallAgeSec": telem.get("lastToolCallAgeSec"),
        "consecutiveTailErrors": telem.get("consecutiveTailErrors"),
        "lastReplyTail": str(snap.get("lastReplyTail") or "")[-300:],
    }


def run_watcher(
    tab_id: int,
    poll_sec: float = 15.0,
    max_minutes: float = 25.0,
    settle_grace_sec: float = 25.0,
    frozen_generating_sec: float = 480.0,
    once: bool = False,
) -> int:
    poll_sec = max(5.0, float(poll_sec))
    max_sec = max(60.0, float(max_minutes) * 60.0)
    settle_grace_sec = max(5.0, float(settle_grace_sec))
    frozen_generating_sec = max(120.0, float(frozen_generating_sec))

    t0 = time.time()
    last_progress_at = t0
    last_sig: tuple[Any, ...] | None = None
    idle_since: float | None = None
    unresponsive_streak = 0
    polls = 0

    while True:
        polls += 1
        now = time.time()
        elapsed = now - t0

        snap = sup._rpc("inspect", tab_id=tab_id, payload={"recentTurns": 3}, timeout_sec=15.0)
        snap = sup._enrich_context_tokens(tab_id, snap, fetch_if_missing=True)
        telem = sup._read_telemetry_summary(10)

        if not snap.get("ok"):
            unresponsive_streak += 1
        else:
            unresponsive_streak = 0
            sig = (
                snap.get("turnCount"),
                snap.get("toolResultCount"),
                snap.get("domNodes"),
                snap.get("lastReplyLen"),
                snap.get("runningExecCards"),
                snap.get("pendingExecCards"),
            )
            if last_sig is None or sig != last_sig:
                last_sig = sig
                last_progress_at = now

            state = str(snap.get("state") or "idle")
            if state in ACTIVE_STATES:
                idle_since = None
            elif idle_since is None:
                idle_since = now

        event, code, diag, rec = evaluate_snapshot(
            snap,
            telem,
            now=now,
            elapsed_sec=elapsed,
            idle_since=idle_since,
            settle_grace_sec=settle_grace_sec,
            last_progress_at=last_progress_at,
            frozen_generating_sec=frozen_generating_sec,
            unresponsive_streak=unresponsive_streak,
        )

        if event is not None and code is not None:
            out = _compact_payload(event, code, tab_id, elapsed, polls, diag, rec, snap, telem)
            print(json.dumps(out, ensure_ascii=False, indent=2), flush=True)
            return code

        if once:
            out = _compact_payload("single_check_working", 0, tab_id, elapsed, polls, diag, rec, snap, telem)
            print(json.dumps(out, ensure_ascii=False, indent=2), flush=True)
            return 0

        if elapsed >= max_sec:
            out = _compact_payload(
                "heartbeat_still_working",
                3,
                tab_id,
                elapsed,
                polls,
                diag,
                f"Worker still actively running after {round(elapsed/60.0,1)}m; spot-check repo diff/progress and re-arm watch_worker.py.",
                snap,
                telem,
            )
            print(json.dumps(out, ensure_ascii=False, indent=2), flush=True)
            return 3

        sleep_for = min(poll_sec, max(1.0, max_sec - elapsed))
        time.sleep(sleep_for)


def run_direct_pair_watcher(
    director_tab_id: int,
    worker_tab_id: int,
    poll_sec: float = 15.0,
    max_minutes: float = 25.0,
    both_idle_sec: float = 180.0,
    frozen_generating_sec: float = 480.0,
    once: bool = False,
) -> int:
    poll_sec = max(5.0, float(poll_sec))
    max_sec = max(60.0, float(max_minutes) * 60.0)
    both_idle_sec = max(20.0, float(both_idle_sec))
    frozen_generating_sec = max(120.0, float(frozen_generating_sec))

    t0 = time.time()
    w_last_progress_at = t0
    d_last_progress_at = t0
    w_last_sig: tuple[Any, ...] | None = None
    d_last_sig: tuple[Any, ...] | None = None
    both_idle_since: float | None = None
    w_unresponsive = 0
    d_unresponsive = 0
    polls = 0

    while True:
        polls += 1
        now = time.time()
        elapsed = now - t0

        mstate = mode_state.load_mode_state()
        if mstate.get("mode") != "direct":
            out_switched = {
                "watcher": "watch_worker_v2_direct",
                "mode": mstate.get("mode"),
                "event": "mode_switched_to_host",
                "exitCode": 0,
                "elapsedSec": round(elapsed, 1),
                "polls": polls,
                "diagnosis": "mode_switched_to_host",
                "recommendedAction": "Global orchestration mode switched away from 'direct'; stopping direct-pair watcher cleanly.",
                "handoffPath": mstate.get("handoffPath") or "",
            }
            print(json.dumps(out_switched, ensure_ascii=False, indent=2), flush=True)
            return 0

        d_snap = sup._rpc("inspect", tab_id=director_tab_id, payload={"recentTurns": 3}, timeout_sec=15.0)
        d_snap = sup._enrich_context_tokens(director_tab_id, d_snap, fetch_if_missing=True)
        w_snap = sup._rpc("inspect", tab_id=worker_tab_id, payload={"recentTurns": 3}, timeout_sec=15.0)
        w_snap = sup._enrich_context_tokens(worker_tab_id, w_snap, fetch_if_missing=True)
        telem = sup._read_telemetry_summary(10)

        if not d_snap.get("ok"):
            d_unresponsive += 1
        else:
            d_unresponsive = 0
            sig = (d_snap.get("turnCount"), d_snap.get("toolResultCount"), d_snap.get("domNodes"), d_snap.get("lastReplyLen"))
            if d_last_sig is None or sig != d_last_sig:
                d_last_sig = sig
                d_last_progress_at = now

        if not w_snap.get("ok"):
            w_unresponsive += 1
        else:
            w_unresponsive = 0
            sig = (w_snap.get("turnCount"), w_snap.get("toolResultCount"), w_snap.get("domNodes"), w_snap.get("lastReplyLen"), w_snap.get("runningExecCards"))
            if w_last_sig is None or sig != w_last_sig:
                w_last_sig = sig
                w_last_progress_at = now

        if d_snap.get("ok") and w_snap.get("ok"):
            w_active = str(w_snap.get("state") or "idle") in ACTIVE_STATES or bool(w_snap.get("busy"))
            d_active = str(d_snap.get("state") or "idle") in ACTIVE_STATES or bool(d_snap.get("busy"))
            if w_active or d_active:
                both_idle_since = None
            elif both_idle_since is None:
                both_idle_since = now

        event, code, d_diag, w_diag, primary_diag, rec = evaluate_direct_pair(
            d_snap,
            w_snap,
            telem,
            now=now,
            both_idle_since=both_idle_since,
            both_idle_sec=both_idle_sec,
            worker_last_progress_at=w_last_progress_at,
            director_last_progress_at=d_last_progress_at,
            frozen_generating_sec=frozen_generating_sec,
            worker_unresponsive_streak=w_unresponsive,
            director_unresponsive_streak=d_unresponsive,
            build_quota_exhausted_at=str(mstate.get("buildQuotaExhaustedAt") or ""),
        )

        # Keep Build quota exhaustion timestamp synchronized automatically and refresh local mstate
        mstate = sup._sync_build_quota_marker(w_snap, w_diag, mstate)

        def _build_pair_out(ev: str, ec: int, diag_label: str, action_text: str) -> dict[str, Any]:
            return {
                "watcher": "watch_worker_v2_direct",
                "mode": mstate.get("mode", "direct"),
                "event": ev,
                "exitCode": ec,
                "elapsedSec": round(elapsed, 1),
                "polls": polls,
                "diagnosis": diag_label,
                "recommendedAction": action_text,
                "handoffPath": mstate.get("handoffPath") or "",
                "buildQuotaExhaustedAt": mstate.get("buildQuotaExhaustedAt") or "",
                "director": _compact_tab_summary(director_tab_id, d_diag, d_snap),
                "worker": _compact_tab_summary(worker_tab_id, w_diag, w_snap),
                "lastToolCallAgeSec": telem.get("lastToolCallAgeSec"),
                "consecutiveTailErrors": telem.get("consecutiveTailErrors"),
            }

        if event is not None and code is not None:
            print(json.dumps(_build_pair_out(event, code, primary_diag, rec), ensure_ascii=False, indent=2), flush=True)
            return code

        if once:
            print(json.dumps(_build_pair_out("single_check_direct_pair", 0, primary_diag, rec), ensure_ascii=False, indent=2), flush=True)
            return 0

        if elapsed >= max_sec:
            print(
                json.dumps(
                    _build_pair_out(
                        "heartbeat_still_working",
                        3,
                        primary_diag,
                        f"Direct pair still running cleanly after {round(elapsed/60.0,1)}m; spot-check and re-arm watch_worker.py.",
                    ),
                    ensure_ascii=False,
                    indent=2,
                ),
                flush=True,
            )
            return 3

        sleep_for = min(poll_sec, max(1.0, max_sec - elapsed))
        time.sleep(sleep_for)


def main() -> int:
    parser = argparse.ArgumentParser(description="Zero-token deterministic background watcher for web-supervisor workers.")
    parser.add_argument("--mode", choices=["single", "direct"], default="single", help="Watch a single worker (--tab-id) or a direct Gemini+Build pair (--mode direct).")
    parser.add_argument("--tab-id", type=int, default=None, help="Target Edge worker tabId (required in single mode).")
    parser.add_argument("--director-tab", type=int, default=None, help="Gemini director tabId for --mode direct (defaults to supervisor-mode.json boundTabs.directorTabId).")
    parser.add_argument("--worker-tab", type=int, default=None, help="AI Studio Build worker tabId for --mode direct (defaults to supervisor-mode.json boundTabs.workerTabId).")
    parser.add_argument("--poll-sec", type=float, default=15.0, help="Polling interval in seconds (default: 15).")
    parser.add_argument("--max-minutes", type=float, default=25.0, help="Max watch duration before heartbeat exit (default: 25).")
    parser.add_argument("--settle-grace-sec", type=float, default=25.0, help="Single mode: continuous healthy_idle seconds before exit (default: 25).")
    parser.add_argument("--both-idle-sec", type=float, default=180.0, help="Direct mode: seconds both tabs may sit idle without DONE before waking host (default: 180).")
    parser.add_argument("--frozen-generating-sec", type=float, default=480.0, help="Seconds of zero progress in generating state before anomaly exit (default: 480).")
    parser.add_argument("--once", action="store_true", help="Run a single inspection snapshot and exit immediately.")
    args = parser.parse_args()

    if args.mode == "direct":
        mstate = mode_state.load_mode_state()
        bt = mstate.get("boundTabs") if isinstance(mstate.get("boundTabs"), dict) else {}
        dir_id = mode_state.parse_opt_tab_id(args.director_tab) or mode_state.parse_opt_tab_id(bt.get("directorTabId"))
        wrk_id = mode_state.parse_opt_tab_id(args.worker_tab) or mode_state.parse_opt_tab_id(bt.get("workerTabId"))
        if not dir_id or not wrk_id:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "missing_or_invalid_direct_pair_tab_ids",
                        "hint": "Pass positive --director-tab <G> --worker-tab <B> or bind them via web_intervene(action='set_mode', mode='direct', director_tab_id=..., worker_tab_id=...).",
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2
        return run_direct_pair_watcher(
            director_tab_id=dir_id,
            worker_tab_id=wrk_id,
            poll_sec=args.poll_sec,
            max_minutes=args.max_minutes,
            both_idle_sec=args.both_idle_sec,
            frozen_generating_sec=args.frozen_generating_sec,
            once=args.once,
        )

    tab_id = mode_state.parse_opt_tab_id(args.tab_id)
    if tab_id is None:
        parser.error("a positive --tab-id is required when --mode single")

    return run_watcher(
        tab_id=tab_id,
        poll_sec=args.poll_sec,
        max_minutes=args.max_minutes,
        settle_grace_sec=args.settle_grace_sec,
        frozen_generating_sec=args.frozen_generating_sec,
        once=args.once,
    )


if __name__ == "__main__":
    raise SystemExit(main())
