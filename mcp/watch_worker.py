# -*- coding: utf-8 -*-
"""Zero-token deterministic background watcher for Gemini Web & AI Studio Build workers.

Run as an Antigravity background command (`WaitMsBeforeAsync=500`) after dispatching a
long task to AI Studio Build or Gemini Web. Consumes 0 LLM tokens while polling the
local loopback bridge (127.0.0.1:17755) + tool-telemetry.jsonl every 15s, and exits
immediately with a compact JSON summary when the worker finishes, stalls, errors, or
hits the periodic sanity-heartbeat interval.

Exit codes:
  0  Worker finished ([[SUPERVISOR_DONE]] or continuous healthy_idle)
  2  Anomaly / blocker requiring orchestrator intervention
  3  Periodic sanity heartbeat (worker still actively running cleanly; check progress & re-arm)
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

# Reuse supervisor_mcp's loopback RPC, telemetry reader, and unified health classifier (DRY)
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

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
    """Pure decision helper (unit-testable).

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
    active = state in ("generating", "tool_running", "waiting_insert", "plan_b_recovering")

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
            if state in ("generating", "tool_running", "waiting_insert", "plan_b_recovering"):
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


def main() -> int:
    parser = argparse.ArgumentParser(description="Zero-token deterministic background watcher for web-supervisor workers.")
    parser.add_argument("--tab-id", type=int, required=True, help="Target Edge worker tabId.")
    parser.add_argument("--poll-sec", type=float, default=15.0, help="Polling interval in seconds (default: 15).")
    parser.add_argument("--max-minutes", type=float, default=25.0, help="Max watch duration before heartbeat exit (default: 25).")
    parser.add_argument("--settle-grace-sec", type=float, default=25.0, help="Continuous healthy_idle seconds before exit (default: 25).")
    parser.add_argument("--frozen-generating-sec", type=float, default=480.0, help="Seconds of zero progress in generating state before anomaly exit (default: 480).")
    parser.add_argument("--once", action="store_true", help="Run a single inspection snapshot and exit immediately.")
    args = parser.parse_args()
    return run_watcher(
        tab_id=args.tab_id,
        poll_sec=args.poll_sec,
        max_minutes=args.max_minutes,
        settle_grace_sec=args.settle_grace_sec,
        frozen_generating_sec=args.frozen_generating_sec,
        once=args.once,
    )


if __name__ == "__main__":
    raise SystemExit(main())
