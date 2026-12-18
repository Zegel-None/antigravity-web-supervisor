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
       - New MCP protocol/schema/tool errors observed after the watcher is armed
         (for example rpc_error: invalid arguments / unknown field)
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
import datetime
import json
import sys
import time
from pathlib import Path
from typing import Any

# Reuse supervisor_mcp's loopback RPC, telemetry reader, mode_state, and unified health classifier (DRY)
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import clash_region_failover  # noqa: E402
import governance_probe as gprobe  # noqa: E402
import governance_store as gs  # noqa: E402
import governance_verifier as gver  # noqa: E402
import mode_state  # noqa: E402
import supervisor_mcp as sup  # noqa: E402

IMMEDIATE_ANOMALIES = {
    "region_blocked",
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

_WAKE_ERROR_PATTERNS = (
    "mcp error",
    "invalid arguments for tool",
    "unknown field",
    "unknown tool",
    "tool not found",
    "input_schema",
)


def _is_wakeworthy_tool_error(call: dict[str, Any]) -> bool:
    """Return True for MCP/schema/tool invocation failures that need host attention."""
    status = str(call.get("status") or "").strip().lower()
    if status == "ok":
        return False
    if status == "rpc_error":
        return True
    error_text = str(call.get("error") or "").lower()
    return any(token in error_text for token in _WAKE_ERROR_PATTERNS)


def _error_fingerprint(call: dict[str, Any]) -> str:
    return "|".join(str(call.get(k) or "") for k in ("ts", "tool", "status", "error"))


def _parse_call_ts_epoch(ts_val: Any) -> float | None:
    if ts_val is None or ts_val == "":
        return None
    if isinstance(ts_val, (int, float)):
        v = float(ts_val)
        return v / 1000.0 if v > 1e12 else v
    s = str(ts_val).strip()
    if not s:
        return None
    try:
        v = float(s)
        return v / 1000.0 if v > 1e12 else v
    except ValueError:
        pass
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _collect_new_wake_errors(
    telem: dict[str, Any],
    seen: set[str] | None,
    watcher_start_ts: float | None = None,
) -> tuple[set[str], list[dict[str, Any]]]:
    """Initialize seen errors on the first poll; afterwards return only newly observed unhealed errors.

    Any error whose timestamp precedes `watcher_start_ts` is recorded into `seen` only and never
    returned as a new wake error after watcher restarts. If a subsequent call to the same tool in
    `recentCalls` already succeeded (`status == 'ok'`), treat the earlier error as self-healed and
    suppress noisy host wakes.
    """
    recent = telem.get("recentCalls")
    calls = [c for c in recent if isinstance(c, dict)] if isinstance(recent, list) else []
    errors = [c for c in calls if _is_wakeworthy_tool_error(c)]
    fingerprints = {_error_fingerprint(c) for c in errors}
    if seen is None:
        return fingerprints, []

    last_ok_idx_by_tool: dict[str, int] = {}
    for idx, c in enumerate(calls):
        if str(c.get("status") or "").strip().lower() == "ok":
            tname = str(c.get("tool") or "").strip()
            if tname:
                last_ok_idx_by_tool[tname] = idx

    new_errors: list[dict[str, Any]] = []
    for idx, c in enumerate(calls):
        if not _is_wakeworthy_tool_error(c):
            continue
        fp = _error_fingerprint(c)
        if fp in seen:
            continue
        if watcher_start_ts is not None:
            call_ts = _parse_call_ts_epoch(c.get("ts"))
            if call_ts is not None and call_ts < watcher_start_ts:
                continue
        tname = str(c.get("tool") or "").strip()
        if tname and last_ok_idx_by_tool.get(tname, -1) > idx:
            continue
        new_errors.append(c)
    return seen | fingerprints, new_errors


def _attempt_region_failover(
    tab_id: int,
    snap: dict[str, Any],
    failover_state: dict[str, Any],
) -> tuple[bool, str]:
    """Autonomous Clash node failover + inline Retry/Reload when AI Studio/Gemini hits a region block."""
    now = time.time()
    recent_ts = [t for t in failover_state.get("timestamps", []) if now - t < 600.0]
    failover_state["timestamps"] = recent_ts
    if len(recent_ts) >= 3:
        return False, "Clash region failover rate-limit reached (3 switches in 10m); manual node selection needed."
    if recent_ts and (now - recent_ts[-1]) < 15.0:
        return True, "Clash region failover cooldown (waiting for new route to settle)."

    res = clash_region_failover.failover_for_aistudio()
    recent_ts.append(now)
    failover_state["timestamps"] = recent_ts
    if not res.get("ok") or not res.get("switched"):
        err = res.get("error") or res
        return False, f"Clash region failover failed ({err}); switch node manually."

    prev_n = res.get("previousNode") or "?"
    new_n = res.get("selectedNode") or "?"
    d_ms = res.get("delayMs")
    time.sleep(2.0)

    url_s = str(snap.get("url") or "")
    need_reload = "/docs/available-regions" in url_s.lower()
    retry_detail = ""
    if not need_reload:
        try:
            rr = sup._rpc(
                "intervene",
                tab_id=tab_id,
                payload={"interveneAction": "retry_error"},
                timeout_sec=15.0,
            )
            if rr.get("ok") and rr.get("clicked"):
                retry_detail = "clicked Retry button"
            else:
                need_reload = True
        except Exception:
            need_reload = True

    if need_reload:
        try:
            sup._rpc("reload_worker", tab_id=tab_id, payload={}, timeout_sec=20.0)
            retry_detail = "reloaded worker tab"
        except Exception as exc:
            retry_detail = f"reload_failed:{exc}"

    msg = f"[clash-failover] tab={tab_id} switched {prev_n} -> {new_n} ({d_ms}ms) and {retry_detail}"
    print(msg, file=sys.stderr, flush=True)
    return True, msg


def _attempt_compaction_tool_reinject(
    tab_id: int,
    snap: dict[str, Any],
    reinject_state: dict[str, Any],
    *,
    role: str = "worker",
    now_ts: float | None = None,
) -> tuple[bool, str]:
    """Autonomous MCP tool re-injection when server-side context compaction strips tool declarations.

    Guarded by:
      - Strict tool-declaration-loss classifier (ignores genuine gate/credential/code BLOCKED sentinels)
      - Same-turn progress guard (45s cooldown; escalates if turnCount never advances)
      - Per-tab sliding rate limit (max 2 auto-reinjections per 15 minutes)
    """
    if not sup.is_tool_declaration_loss_block(snap):
        return False, ""
    now = time.time() if now_ts is None else float(now_ts)
    tabs_map = reinject_state.setdefault("tabs", {})
    tentry = tabs_map.setdefault(int(tab_id), {"timestamps": [], "last_turn": None, "last_ts": 0.0})
    turn_count = int(snap.get("turnCount") or 0)

    if tentry.get("last_turn") == turn_count:
        since_last = now - float(tentry.get("last_ts") or 0.0)
        if since_last < 45.0:
            return True, f"Compaction tool re-inject cooldown on turn {turn_count} (waiting for generation)."
        return (
            False,
            f"Compaction tool re-inject already attempted on turn {turn_count} without turn progress; escalating to host.",
        )

    recent_ts = [float(t) for t in tentry.get("timestamps", []) if (now - float(t)) < 900.0]
    tentry["timestamps"] = recent_ts
    if len(recent_ts) >= 2:
        return (
            False,
            "Compaction tool re-inject rate-limit reached (2 re-injections in 15m); escalating to host.",
        )

    ch_mode = str(snap.get("channelMode") or "").lower()
    if role == "director" or ch_mode == "gemini":
        prompt = (
            "MCP tool declarations (webcodex.* / web-supervisor.*) have been automatically re-injected after "
            "context compaction. Inspect live worker/repo state and continue orchestrating from the latest verified checkpoint."
        )
    else:
        prompt = (
            "MCP tool declarations (webcodex.*) have been automatically re-injected after server-side context compaction. "
            "Verify your latest disk checkpoint and resume autonomously from where you paused without redoing completed steps."
            + sup.SENTINEL_INSTRUCTION
        )

    try:
        disp = sup._rpc(
            "dispatch",
            tab_id=tab_id,
            payload={
                "prompt": prompt,
                "injectInstructions": "always",
                "autoSubmit": True,
                "forceOverwriteDraft": False,
            },
            timeout_sec=28.0,
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"Compaction tool re-inject RPC exception ({exc}); host intervention needed."

    if not (isinstance(disp, dict) and disp.get("ok") and disp.get("submitted")):
        err = disp.get("error") if isinstance(disp, dict) else disp
        return False, f"Compaction tool re-inject dispatch failed ({err}); host intervention needed."

    recent_ts.append(now)
    tentry["timestamps"] = recent_ts
    tentry["last_turn"] = turn_count
    tentry["last_ts"] = now
    msg = (
        f"[compaction-reinject] tab={tab_id} role={role} turn={turn_count} "
        f"instructionsInjected={disp.get('instructionsInjected')}"
    )
    print(msg, file=sys.stderr, flush=True)
    return True, msg


def _attempt_worker_to_director_relay(
    worker_tab_id: int,
    director_tab_id: int,
    w_snap: dict[str, Any],
    d_snap: dict[str, Any],
    w_diag: str,
    d_diag: str,
    relay_state: dict[str, Any],
    *,
    now_ts: float | None = None,
    persist: bool = False,
) -> tuple[bool, str]:
    """DBG-01 (BUG-relay-01): Automatically relay Build Worker DONE / genuine BLOCKED to idle Gemini Director.

    Eliminates 30-60m idle waits when Build finishes or blocks without calling web-supervisor directly.
    Deduplicated per (worker_tab_id, worker_turnCount, worker_sentinel) and rate-limited (max 4 in 15m).
    """
    if not isinstance(w_snap, dict) or not isinstance(d_snap, dict):
        return False, ""
    if not w_snap.get("ok") or not d_snap.get("ok"):
        return False, ""
    now = time.time() if now_ts is None else float(now_ts)
    if sup._is_effective_active(w_snap, now_ts=now) or sup._is_effective_active(d_snap, now_ts=now):
        return False, ""
    if w_diag not in DONE_DIAGNOSES and w_diag != "blocked_sentinel":
        return False, ""
    # Tool-declaration-loss BLOCKED is handled by _attempt_compaction_tool_reinject directly on Worker
    if w_diag == "blocked_sentinel" and sup.is_tool_declaration_loss_block(w_snap):
        return False, ""
    if d_diag in DONE_DIAGNOSES or sup.is_quota_currently_blocking(d_snap) or bool(d_snap.get("modelDowngraded")):
        return False, ""
    if int(d_snap.get("composerDraftLen") or 0) > 0:
        return False, ""

    w_turn = int(w_snap.get("turnCount") or 0)
    w_sent = str(w_snap.get("sentinel") or ("DONE" if w_diag in DONE_DIAGNOSES else "BLOCKED"))
    sig = f"{int(worker_tab_id)}:{w_turn}:{w_sent}"

    relays_map = relay_state.setdefault("relays", {})
    pair_key = f"{int(worker_tab_id)}->{int(director_tab_id)}"
    entry = relays_map.setdefault(pair_key, {"lastSig": "", "timestamps": []})
    if entry.get("lastSig") == sig:
        return False, ""
    recent_ts = [float(t) for t in entry.get("timestamps", []) if (now - float(t)) < 900.0]
    entry["timestamps"] = recent_ts
    if len(recent_ts) >= 4:
        return False, "Worker->Director auto-relay rate-limit reached (4 in 15m); escalating to host."

    # v1.4.11: Respect Gemini 5h quota 80% soft / 90% hard brake before auto-waking Director
    q_state = sup.load_gemini_quota_state(now_ts=now)
    if q_state.get("brakeState") in ("soft_80", "hard_90"):
        return False, (
            f"Gemini 5h quota brake active ({q_state.get('fiveHourPct')}% >= {sup.GEMINI_QUOTA_SOFT_BRAKE_PCT}%); "
            "skipping auto-relay to Director to preserve remaining quota."
        )

    # DBG-15 / v1.4.11: If Director is sitting on Auto/Hydrogen and quota is open, restore desired model before relaying;
    # refuse to silently relay on a weak model if restore fails!
    if sup.is_auto_or_weak_gemini_model(d_snap):
        mstate_cur = mode_state.load_mode_state()
        dm_map = mstate_cur.get("desiredModels") if isinstance(mstate_cur.get("desiredModels"), dict) else {}
        dm = str(dm_map.get(str(int(director_tab_id))) or dm_map.get("director") or "carbon")
        restore_res = sup.attempt_auto_restore_gemini_model(
            director_tab_id, d_snap, target_model=dm, tracker=relay_state, now_ts=now, persist=persist
        )
        if not restore_res.get("restored"):
            cur_lbl = str(d_snap.get("liveDomModelLabel") or d_snap.get("contextModel") or "weak").strip()
            return False, (
                f"Director on weak model '{cur_lbl}' and auto-restore to '{dm}' failed "
                f"({restore_res.get('error') or restore_res.get('reason')}); skipping auto-relay."
            )

    inj = "always" if (int(d_snap.get("turnCount") or 0) == 0 or sup.is_tool_declaration_loss_block(d_snap) or sup.has_server_compaction_drift(d_snap)) else "never"
    relay_prompt = sup.build_worker_to_director_relay_prompt(worker_tab_id, w_snap)
    try:
        disp = sup._rpc(
            "dispatch",
            tab_id=director_tab_id,
            payload={
                "prompt": relay_prompt,
                "injectInstructions": inj,
                "autoSubmit": True,
                "forceOverwriteDraft": False,
            },
            timeout_sec=28.0,
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"Auto-relay RPC exception ({exc}); host intervention needed."

    if not (isinstance(disp, dict) and disp.get("ok") and disp.get("submitted")):
        err = disp.get("error") if isinstance(disp, dict) else disp
        return False, f"Auto-relay dispatch failed ({err}); host intervention needed."

    recent_ts.append(now)
    entry["timestamps"] = recent_ts
    entry["lastSig"] = sig
    if persist:
        with mode_state.advisory_file_lock(sup._get_auto_relay_state_path()):
            disk_st = sup.load_shared_automation_state()
            disk_st.setdefault("relays", {})[pair_key] = entry
            sup.save_shared_automation_state(disk_st)
    msg = f"[auto-relay] worker={worker_tab_id} (turn={w_turn}, sentinel={w_sent}) -> director={director_tab_id} inj={inj}"
    print(msg, file=sys.stderr, flush=True)
    return True, msg


def _format_new_error_action(new_errors: list[dict[str, Any]]) -> str:
    items: list[str] = []
    for call in new_errors[:3]:
        tool = str(call.get("tool") or "unknown-tool")
        status = str(call.get("status") or "error")
        error = str(call.get("error") or "")[:160]
        items.append(f"{tool} [{status}]: {error}")
    return (
        "New MCP/tool error observed: "
        + " | ".join(items)
        + ". Inspect it; if it is a schema/argument mismatch, tell the caller the accepted input "
        "schema (do not assume self-heal); if it is a real tool bug, fix the tool. Then re-arm watcher."
    )


def _safe_to_auto_rescue(snap: dict[str, Any], *, allow_draft: bool = False) -> bool:
    """Auto-rescue pending tool work, optionally allowing generated composer content.

    allow_draft is for an unattended bound worker whose composer already contains
    generated tool results. It deliberately bypasses the zero-draft safety check,
    so interactive tabs must not use it.
    """
    if not snap.get("ok"):
        return False
    if not allow_draft and int(snap.get("composerDraftLen") or 0) != 0:
        return False
    return bool(snap.get("composerHasResult")) or any(
        int(snap.get(key) or 0) > 0
        for key in ("pendingInsertButtons", "pendingExecCards", "runningExecCards")
    )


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
    diag, rec = sup._classify_health(snap, telem, now_ts=now)

    if not snap.get("ok"):
        if unresponsive_streak >= 2:
            return ("tab_or_bridge_offline", 2, diag, rec)
        return (None, None, diag, rec)

    if diag in DONE_DIAGNOSES:
        return (diag, 0, diag, rec)

    if diag in IMMEDIATE_ANOMALIES:
        return (diag, 2, diag, rec)

    state = str(snap.get("state") or "idle")
    active = sup._is_effective_active(snap, now_ts=now)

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
    if diag == "context_limit_200k":
        return (diag, 2, diag, rec)
    if diag == "oom_high_risk":
        # Debounce transient 1-2s idle flicker during passive tab reloads / tool gaps before waking host
        if idle_since is not None and (now - idle_since) < min(15.0, settle_grace_sec):
            return (None, None, diag, rec)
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
    worker_idle_since: float | None = None,
    director_idle_since: float | None = None,
    oom_debounce_sec: float = 15.0,
    soft_context_guard: bool = False,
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
    w_active = sup._is_effective_active(worker_snap, now_ts=now)
    d_active = sup._is_effective_active(director_snap, now_ts=now)

    w_peer_active = d_active and int(worker_snap.get("turnCount") or 0) == 0
    w_diag, w_rec = sup._classify_health(worker_snap, telem, peer_active_in_direct=w_peer_active, now_ts=now)
    # Director waiting calmly while Build worker is active is normal (not 'stalled').
    d_diag, d_rec = sup._classify_health(director_snap, telem, peer_active_in_direct=w_active, now_ts=now)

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

    # 4. Proactive 200K context / high OOM governance
    # DBG-01/DBG-02: When soft_context_guard=True (live direct watcher default), do NOT immediately exit
    # and abandon the pair on uncompacted DOM tiktoken estimates or heavy turn counts — keep watching
    # and auto-relay DONE/BLOCKED (with rotation advisory) directly to Gemini Director!
    if not soft_context_guard and w_diag in ("context_limit_200k", "oom_high_risk", "done_context_200k_warning", "done_oom_warning"):
        if not (
            w_diag == "oom_high_risk"
            and worker_idle_since is not None
            and (now - worker_idle_since) < oom_debounce_sec
        ):
            return (
                f"worker_{w_diag}",
                2,
                d_diag,
                w_diag,
                w_diag,
                f"[Build Worker] {w_rec} Instruct Gemini director to ensure HANDOFF.md is written and rotate Build via new_session.",
            )
    if d_diag in ("context_limit_200k", "oom_high_risk"):
        if not (
            d_diag == "oom_high_risk"
            and director_idle_since is not None
            and (now - director_idle_since) < oom_debounce_sec
        ):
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
    if w_active and w_state == "generating" and (now - worker_last_progress_at) >= frozen_generating_sec and tool_stale:
        return (
            "worker_frozen_generating",
            2,
            d_diag,
            "frozen_generating_no_progress",
            "worker_frozen_generating",
            f"Build worker stayed in 'generating' with zero progress for {int(now - worker_last_progress_at)}s; inspect or stop/nudge.",
        )
    if d_active and d_state == "generating" and (now - director_last_progress_at) >= frozen_generating_sec and tool_stale:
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


def _compact_network_summary(snap: dict[str, Any]) -> dict[str, Any] | None:
    net = snap.get("network") if isinstance(snap.get("network"), dict) else {}
    if not net or str(net.get("source") or "none") == "none":
        return None
    return {
        "source": net.get("source"),
        "phase": net.get("phase"),
        "httpStatus": net.get("httpStatus"),
        "rpcMethod": net.get("rpcMethod"),
        "bytesReceived": net.get("bytesReceived"),
        "eventSeq": net.get("eventSeq"),
    }


def _compact_tab_summary(tab_id: int, diag: str, snap: dict[str, Any]) -> dict[str, Any]:
    wd = snap.get("watchdog") if isinstance(snap.get("watchdog"), dict) else {}
    out: dict[str, Any] = {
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
    net_sum = _compact_network_summary(snap)
    if net_sum is not None:
        out["network"] = net_sum
    return out


def _extract_full_director_reply(director_tab_id: int, d_snap: dict[str, Any]) -> str:
    """Return un-truncated Director reply text for reliable [[GOV_*]] sentinel parsing."""
    full_inline = str(d_snap.get("lastAssistantReply") or "")
    tail = str(d_snap.get("lastReplyTail") or "")
    expected_len = int(d_snap.get("lastReplyLen") or 0)
    if full_inline and len(full_inline) >= max(len(tail), min(expected_len, 300)):
        return full_inline
    if expected_len > len(tail) and d_snap.get("fullReplyAvailable"):
        try:
            res = sup._get_browser_adapter().read_full_reply(director_tab_id, timeout_sec=6.0)
            if res.get("ok") and res.get("text"):
                return str(res["text"])
        except Exception:
            pass
    return full_inline or tail


def _progress_sig(snap: dict[str, Any], *, include_pending: bool = False) -> tuple[Any, ...]:
    net = snap.get("network") if isinstance(snap.get("network"), dict) else {}
    base = [
        snap.get("turnCount"),
        snap.get("toolResultCount"),
        snap.get("domNodes"),
        snap.get("lastReplyLen"),
        snap.get("runningExecCards"),
        net.get("bytesReceived"),
        net.get("eventSeq"),
        net.get("phase"),
    ]
    if include_pending:
        base.append(snap.get("pendingExecCards"))
    return tuple(base)


class GovernanceMonitor:
    """Reusable 0-token governance probe, sentinel parser, cost tracker & DONE gate interceptor."""

    def __init__(
        self,
        mission_id: str | None = None,
        *,
        probe_every_polls: int = 4,
        shadow: bool = False,
        enforce_done_gate: bool = True,
        auto_nudge: bool = False,
    ) -> None:
        self.mission_id = str(mission_id or "").strip()
        self.probe_every_polls = max(1, int(probe_every_polls or 4))
        self.shadow = bool(shadow)
        self.enforce_done_gate = bool(enforce_done_gate)
        self.auto_nudge = bool(auto_nudge)
        self.auto_nudge_reply_timeout_sec = 90.0
        self.last_summary: dict[str, Any] | None = None
        self._last_auto_nudged_done_sig: tuple[Any, ...] | None = None
        self._last_auto_nudged_at: float | None = None

    def _active_mission_id(self) -> str:
        if self.mission_id:
            return self.mission_id
        try:
            mstate = mode_state.load_mode_state()
            return str(mstate.get("missionId") or "").strip()
        except Exception:
            return ""

    def _is_initialized(self, mid: str) -> bool:
        if not mid:
            return False
        try:
            return gs._paths(mid)["contract"].exists()
        except Exception:
            return False

    def ingest_director_sentinels(self, reply_text: str) -> list[dict[str, Any]]:
        """Parse browser-friendly [[GOV_*]] shorthand directives at 0 LLM token cost."""
        mid = self._active_mission_id()
        if not reply_text or not self._is_initialized(mid):
            return []
        try:
            return gprobe.apply_reply_sentinels(mid, reply_text)
        except Exception:
            return []

    def record_wake_cost(self, event: str) -> None:
        """Attribute 200K rotation or quota exhaustion events to mission & active items."""
        mid = self._active_mission_id()
        if not event or not self._is_initialized(mid):
            return
        low = event.lower()
        tab_role = "director" if low.startswith("director_") else ("worker" if low.startswith("worker_") else "")
        try:
            if "context_limit_200k" in low or "oom_high_risk" in low:
                gs.record_cost_event(mid, event_type="session_rotation", tab_role=tab_role, detail=event)
            elif "quota_exhausted" in low:
                gs.record_cost_event(mid, event_type="quota_exhausted", tab_role=tab_role, detail=event)
        except Exception:
            pass

    @staticmethod
    def format_gate_rejection_nudge(mid: str, vres: dict[str, Any]) -> str:
        """Build a concise, redaction-safe Gate Rejection Nudge for Director."""
        rev = (vres.get("auditPacket") or {}).get("rev", "?")
        fails = vres.get("failures") or []
        bullet_lines: list[str] = []
        for f in fails[:6]:
            ev_tag = f" receipt={f['evidenceId']}" if f.get("evidenceId") else ""
            bullet_lines.append(f"- {f['ownerId']} / {f['checkId']}: {f['reason']}{ev_tag}")
        dag_runnable = (vres.get("auditPacket") or {}).get("runnableItems") or []
        runnable_hint = f"\n当前可并行推进项：{', '.join(dag_runnable)}" if dag_runnable else ""
        return (
            f"[GOV-GATE REJECTED | mission={mid} | rev={rev}]\n"
            "你的 [[SUPERVISOR_DONE]] 声明已被确定性门禁自动拦截（未上报甲方）。以下检查未通过独立验证：\n"
            + "\n".join(bullet_lines)
            + runnable_hint
            + "\n请修复上述项（确保 worktree 洁净提交且重型 wrapped_runner 已在当前指纹下验真）后重新输出 [[SUPERVISOR_DONE]]。"
        )

    def maybe_probe(
        self,
        polls: int,
        *,
        busy_running_tools: bool = False,
        director_active: bool | None = None,
        worker_active: bool | None = None,
    ) -> tuple[str, int, str, str] | None:
        mid = self._active_mission_id()
        if not self._is_initialized(mid):
            return None
        if polls != 1 and (polls % self.probe_every_polls) != 0:
            return None
        try:
            res = gprobe.run_probe(
                mid,
                shadow=self.shadow,
                director_active=director_active,
                worker_active=worker_active,
                defer_warn_notify=busy_running_tools,
            )
            self.last_summary = res.get("auditPacket")
        except Exception as exc:
            self.last_summary = {"missionId": mid, "probeError": str(exc)[:200]}
            return None

        if not res.get("wakeHost"):
            return None
        sev = str(res.get("severity") or "ok")
        if sev == "critical":
            reasons = "; ".join(res.get("criticalReasons") or [])
            return (
                "governance_critical",
                2,
                "governance_critical",
                f"[GOV-CRITICAL] {reasons}. Inspect governanceSummary and block/remediate before continuing.",
            )
        if sev == "warn":
            reasons = "; ".join(res.get("warnReasons") or [])
            return (
                "governance_drift_warn",
                2,
                "governance_drift_warn",
                f"[GOV-WARN] driftScore={res.get('driftScore')}: {reasons}. Review Audit Packet and send structured 3-option nudge if needed.",
            )
        return None

    def intercept_mission_done(
        self,
        *,
        director_tab_id: int | None = None,
        done_sig: tuple[Any, ...] | None = None,
        now_epoch: float | None = None,
    ) -> tuple[str, int | None, str, str] | None:
        """Intercept direct-mode Director [[SUPERVISOR_DONE]] with independent E3 verification.

        When auto_nudge=True and failure is first-strike mechanical (not circuitBroken / env / tamper),
        sends the Gate Rejection Nudge directly at 0 Host tokens and returns exit_code=None to continue watching.
        Suppresses duplicate re-interception on the exact same unchanged DONE turn while Director responds,
        and wakes Host if Director fails to reply within auto_nudge_reply_timeout_sec.
        """
        if not self.enforce_done_gate or self.shadow:
            return None
        now = float(now_epoch if now_epoch is not None else time.time())
        if done_sig is not None and self._last_auto_nudged_done_sig == done_sig:
            waited = now - float(self._last_auto_nudged_at or now)
            if waited >= self.auto_nudge_reply_timeout_sec:
                return (
                    "done_gate_auto_nudge_no_reply",
                    2,
                    "done_gate_auto_nudge_no_reply",
                    f"Director did not start a new turn within {int(waited)}s after 0-token Gate Rejection Nudge; inspect Director tab and nudge/rescue.",
                )
            return (
                "done_gate_awaiting_nudge_reply",
                None,
                "done_gate_awaiting_nudge_reply",
                "Waiting for Director to produce a new turn after 0-token Gate Rejection Nudge.",
            )
        mid = self._active_mission_id()
        if not self._is_initialized(mid):
            return None
        try:
            vres = gver.verify_mission(mid, enforce_full_gate=True)
            self.last_summary = {
                **(vres.get("auditPacket") or {}),
                "failures": vres.get("failures") or [],
                "consecutiveGateRejections": vres.get("consecutiveGateRejections", 0),
                "envPreconditionFailed": bool(vres.get("envPreconditionFailed", False)),
            }
        except Exception as exc:
            self.last_summary = {"missionId": mid, "verifierError": str(exc)[:240]}
            return (
                "done_gate_failed",
                2,
                "done_gate_failed",
                f"Governance verifier raised error during DONE gate check: {exc}",
            )

        if vres.get("passed"):
            self._last_auto_nudged_done_sig = None
            self._last_auto_nudged_at = None
            self.last_summary["kpiReport"] = gs.build_kpi_report(mid)
            return (
                "direct_mission_done_verified",
                0,
                "done_gate_passed",
                "Director reported [[SUPERVISOR_DONE]] and all independent E3 gates PASSED; ready to deliver final report to user.",
            )

        fails = vres.get("failures") or []
        fail_lines = ", ".join(f"{f['ownerId']}/{f['checkId']}({f['reason']})" for f in fails[:4])

        # 0-Token self-healing reconciliation loop (first-strike mechanical failure only)
        if (
            self.auto_nudge
            and director_tab_id is not None
            and not vres.get("circuitBroken")
            and not vres.get("envPreconditionFailed")
            and vres.get("missionGateStatus") != "BLOCKED_TAMPER"
        ):
            nudge_msg = self.format_gate_rejection_nudge(mid, vres)
            try:
                disp = sup._rpc(
                    "dispatch",
                    tab_id=director_tab_id,
                    payload={
                        "prompt": nudge_msg,
                        "injectInstructions": "never",
                        "autoSubmit": True,
                        "forceOverwriteDraft": False,
                    },
                    timeout_sec=28.0,
                )
            except Exception as exc:
                disp = {"ok": False, "error": str(exc)}
            if disp.get("ok"):
                if done_sig is not None:
                    self._last_auto_nudged_done_sig = done_sig
                    self._last_auto_nudged_at = now
                gs.record_cost_event(mid, event_type="auto_nudge", tab_role="director", detail=fail_lines)
                return (
                    "done_gate_auto_nudged",
                    None,
                    "done_gate_auto_nudged",
                    f"Auto-nudged Director at 0 Host tokens for first-strike gate failure: {fail_lines}",
                )

        if vres.get("circuitBroken"):
            return (
                "done_gate_failed",
                2,
                "done_gate_circuit_broken",
                f"DONE gate rejected (CIRCUIT BROKEN, consecutive={vres.get('consecutiveGateRejections')}, envFail={vres.get('envPreconditionFailed')}): {fail_lines}. Stop auto-reject loop and inspect/escalate.",
            )
        return (
            "done_gate_failed",
            2,
            "done_gate_failed",
            f"DONE gate intercepted (do NOT notify user yet): {fail_lines}. Send structured Gate Rejection Nudge to Director and re-arm watcher.",
        )

    def current_summary(self) -> dict[str, Any] | None:
        if self.last_summary is not None:
            return self.last_summary
        mid = self._active_mission_id()
        if not self._is_initialized(mid):
            return None
        try:
            self.last_summary = gs.build_audit_packet(mid)
            return self.last_summary
        except Exception:
            return None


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
    new_errors: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    wd = snap.get("watchdog") if isinstance(snap.get("watchdog"), dict) else {}
    out: dict[str, Any] = {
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
        "newErrorCalls": new_errors or [],
        "lastReplyTail": str(snap.get("lastReplyTail") or "")[-300:],
    }
    net_sum = _compact_network_summary(snap)
    if net_sum is not None:
        out["network"] = net_sum
    return out


def run_watcher(
    tab_id: int,
    poll_sec: float = 15.0,
    max_minutes: float = 60.0,
    settle_grace_sec: float = 25.0,
    frozen_generating_sec: float = 480.0,
    once: bool = False,
    auto_rescue: bool = False,
    auto_rescue_drafts: bool = False,
    mission_id: str | None = None,
    governance_probe_polls: int = 4,
    governance_shadow: bool = False,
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
    seen_error_keys: set[str] | None = None
    new_error_calls: list[dict[str, Any]] = []
    last_auto_rescue_at = 0.0
    auto_rescue_attempts = 0
    region_failover_state: dict[str, Any] = {"timestamps": []}
    compaction_reinject_state: dict[str, Any] = {}
    # Single-worker mode runs tamper/drift probes only; sub-task DONE does NOT trigger full mission gate
    gov_mon = GovernanceMonitor(
        mission_id=mission_id,
        probe_every_polls=governance_probe_polls,
        shadow=governance_shadow,
        enforce_done_gate=False,
    )

    while True:
        polls += 1
        now = time.time()
        elapsed = now - t0

        snap = sup._rpc("inspect", tab_id=tab_id, payload={"recentTurns": 3}, timeout_sec=15.0)
        snap = sup._enrich_network_signals(tab_id, snap)
        snap = sup._enrich_context_tokens(tab_id, snap, fetch_if_missing=True)
        telem = sup._read_telemetry_summary(10)
        seen_error_keys, new_error_calls = _collect_new_wake_errors(telem, seen_error_keys, t0)

        if not snap.get("ok"):
            unresponsive_streak += 1
        else:
            unresponsive_streak = 0
            sig = _progress_sig(snap, include_pending=True)
            if last_sig is None or sig != last_sig:
                last_sig = sig
                last_progress_at = now

            if sup._is_effective_active(snap, now_ts=now):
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

        if snap.get("ok") and diag in ("quota_exhausted", "working", "done_sentinel", "done_oom_warning", "done_context_200k_warning"):
            try:
                sup._sync_build_quota_marker(snap, diag, mode_state.load_mode_state())
            except Exception:
                pass

        if event is None and new_error_calls:
            event, code, diag = "mcp_tool_error", 2, "mcp_tool_error"
            rec = _format_new_error_action(new_error_calls)

        if event is None:
            busy_tools = int(snap.get("runningExecCards") or 0) > 0
            gov_hit = gov_mon.maybe_probe(polls, busy_running_tools=busy_tools)
            if gov_hit is not None:
                event, code, diag, rec = gov_hit

        if event == "region_blocked":
            ok_rf, rf_msg = _attempt_region_failover(tab_id, snap, region_failover_state)
            if ok_rf:
                event, code = None, None
                idle_since = None
                last_progress_at = time.time()
            else:
                rec = f"{rec} {rf_msg}"

        if event == "blocked_sentinel" and auto_rescue:
            ok_cr, cr_msg = _attempt_compaction_tool_reinject(
                tab_id, snap, compaction_reinject_state, role="worker", now_ts=now
            )
            if ok_cr:
                event, code = None, None
                idle_since = None
                last_progress_at = time.time()
            elif cr_msg:
                rec = f"{rec} {cr_msg}"

        if event != "needs_rescue":
            auto_rescue_attempts = 0

        if (
            event == "needs_rescue"
            and auto_rescue
            and _safe_to_auto_rescue(snap, allow_draft=auto_rescue_drafts)
        ):
            if time.time() - last_auto_rescue_at >= 15.0:
                try:
                    rr = sup._rpc(
                        "intervene",
                        tab_id=tab_id,
                        payload={"interveneAction": "rescue"},
                        timeout_sec=26.0,
                    )
                except Exception as exc:  # noqa: BLE001
                    rr = {"ok": False, "error": str(exc)}
                last_auto_rescue_at = time.time()
                rescue_act = str(rr.get("rescueAction") or "").strip().lower()
                if rr.get("ok") and rescue_act and rescue_act != "noop":
                    auto_rescue_attempts += 1
                    if auto_rescue_attempts < 3:
                        event, code = None, None
                        print(
                            f"[auto-rescue #{auto_rescue_attempts}] tab={tab_id} action={rr.get('rescueAction')}",
                            file=sys.stderr,
                            flush=True,
                        )
                    else:
                        rec = (
                            f"{rec} Auto-rescue repeated {auto_rescue_attempts} times without progress; "
                            "host intervention needed."
                        )
                else:
                    auto_rescue_attempts += 1
                    err = rr.get("error") or rr.get("detail") or rr
                    if auto_rescue_attempts < 3:
                        event, code = None, None
                        print(
                            f"[auto-rescue retry {auto_rescue_attempts}] tab={tab_id} error={err}",
                            file=sys.stderr,
                            flush=True,
                        )
                    else:
                        rec = (
                            f"{rec} Auto-rescue failed {auto_rescue_attempts} times: {err}; "
                            "host intervention needed."
                        )
            else:
                event, code = None, None

        if event is not None and code is not None:
            gov_mon.record_wake_cost(event)
            out = _compact_payload(
                event, code, tab_id, elapsed, polls, diag, rec, snap, telem, new_errors=new_error_calls
            )
            gsym = gov_mon.current_summary()
            if gsym is not None:
                out["governanceSummary"] = gsym
            print(json.dumps(out, ensure_ascii=False, indent=2), flush=True)
            return code

        if once:
            out = _compact_payload("single_check_working", 0, tab_id, elapsed, polls, diag, rec, snap, telem)
            gsym = gov_mon.current_summary()
            if gsym is not None:
                out["governanceSummary"] = gsym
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
            gsym = gov_mon.current_summary()
            if gsym is not None:
                out["governanceSummary"] = gsym
            print(json.dumps(out, ensure_ascii=False, indent=2), flush=True)
            return 3

        sleep_for = min(poll_sec, max(1.0, max_sec - elapsed))
        time.sleep(sleep_for)


def run_direct_pair_watcher(
    director_tab_id: int,
    worker_tab_id: int,
    poll_sec: float = 15.0,
    max_minutes: float = 60.0,
    both_idle_sec: float = 180.0,
    frozen_generating_sec: float = 480.0,
    once: bool = False,
    mission_id: str | None = None,
    governance_probe_polls: int = 4,
    governance_shadow: bool = False,
    governance_auto_nudge: bool = False,
    strict_context_exit: bool = False,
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
    w_idle_since: float | None = None
    d_idle_since: float | None = None
    w_unresponsive = 0
    d_unresponsive = 0
    polls = 0
    seen_error_keys: set[str] | None = None
    new_error_calls: list[dict[str, Any]] = []
    region_failover_state: dict[str, Any] = {"timestamps": []}
    compaction_reinject_state: dict[str, Any] = {}
    gov_mon = GovernanceMonitor(
        mission_id=mission_id,
        probe_every_polls=governance_probe_polls,
        shadow=governance_shadow,
        enforce_done_gate=True,
        auto_nudge=governance_auto_nudge,
    )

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
        d_snap = sup._enrich_network_signals(director_tab_id, d_snap)
        d_snap = sup._enrich_context_tokens(director_tab_id, d_snap, fetch_if_missing=True)
        w_snap = sup._rpc("inspect", tab_id=worker_tab_id, payload={"recentTurns": 3}, timeout_sec=15.0)
        w_snap = sup._enrich_network_signals(worker_tab_id, w_snap)
        w_snap = sup._enrich_context_tokens(worker_tab_id, w_snap, fetch_if_missing=True)
        telem = sup._read_telemetry_summary(10)
        seen_error_keys, new_error_calls = _collect_new_wake_errors(telem, seen_error_keys, t0)

        if not d_snap.get("ok"):
            d_unresponsive += 1
        else:
            d_unresponsive = 0
            sig = _progress_sig(d_snap)
            if d_last_sig is None or sig != d_last_sig:
                d_last_sig = sig
                d_last_progress_at = now

        if not w_snap.get("ok"):
            w_unresponsive += 1
        else:
            w_unresponsive = 0
            sig = _progress_sig(w_snap)
            if w_last_sig is None or sig != w_last_sig:
                w_last_sig = sig
                w_last_progress_at = now

        if d_snap.get("ok") and w_snap.get("ok"):
            w_active = sup._is_effective_active(w_snap, now_ts=now)
            d_active = sup._is_effective_active(d_snap, now_ts=now)
            w_idle_since = None if w_active else (now if w_idle_since is None else w_idle_since)
            d_idle_since = None if d_active else (now if d_idle_since is None else d_idle_since)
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
            worker_idle_since=w_idle_since,
            director_idle_since=d_idle_since,
            soft_context_guard=not strict_context_exit,
        )

        # DBG-15: Auto-restore Gemini Director from '自动/Auto' back to desired model (Carbon) when idle & quota open
        if d_snap.get("ok") and sup.is_auto_or_weak_gemini_model(d_snap) and not sup.is_quota_currently_blocking(d_snap):
            dm_dir = ((mstate.get("desiredModels") or {}).get("director")) or "carbon"
            mr_res = sup.attempt_auto_restore_gemini_model(director_tab_id, d_snap, target_model=dm_dir, tracker=compaction_reinject_state, now_ts=now, persist=True)
            if mr_res.get("attempted") and mr_res.get("restored"):
                print(f"[model-auto-restore] tab={director_tab_id} restored to {dm_dir} ({mr_res.get('after')})", file=sys.stderr, flush=True)

        if event in ("worker_region_blocked", "director_region_blocked"):
            rb_tid = worker_tab_id if event == "worker_region_blocked" else director_tab_id
            rb_snap = w_snap if event == "worker_region_blocked" else d_snap
            ok_rf, rf_msg = _attempt_region_failover(rb_tid, rb_snap, region_failover_state)
            if ok_rf:
                event, code = None, None
                both_idle_since = None
            else:
                rec = f"{rec} {rf_msg}"

        if event in ("worker_blocked_sentinel", "director_blocked_sentinel"):
            cr_is_worker = event == "worker_blocked_sentinel"
            cr_tid = worker_tab_id if cr_is_worker else director_tab_id
            cr_snap = w_snap if cr_is_worker else d_snap
            cr_role = "worker" if cr_is_worker else "director"
            ok_cr, cr_msg = _attempt_compaction_tool_reinject(
                cr_tid, cr_snap, compaction_reinject_state, role=cr_role, now_ts=now
            )
            if ok_cr:
                event, code = None, None
                both_idle_since = None
                if cr_is_worker:
                    w_idle_since = None
                    w_last_progress_at = time.time()
                else:
                    d_idle_since = None
                    d_last_progress_at = time.time()
            elif cr_msg:
                rec = f"{rec} {cr_msg}"

        # DBG-01: Auto-relay Build Worker DONE / genuine BLOCKED directly to idle Gemini Director
        if (event is None or event == "direct_pair_both_idle") and w_snap.get("ok") and d_snap.get("ok"):
            ok_rel, rel_msg = _attempt_worker_to_director_relay(
                worker_tab_id,
                director_tab_id,
                w_snap,
                d_snap,
                w_diag,
                d_diag,
                compaction_reinject_state,
                now_ts=now,
                persist=True,
            )
            if ok_rel:
                event, code = None, None
                both_idle_since = None
                d_idle_since = None
                d_last_progress_at = time.time()
            elif rel_msg and event is not None:
                rec = f"{rec} {rel_msg}"

        if event is None and code is None and new_error_calls:
            event, code, primary_diag = "mcp_tool_error", 2, "mcp_tool_error"
            rec = _format_new_error_action(new_error_calls)

        # Parse browser-friendly [[GOV_*]] shorthand sentinels only when Director is NOT mid-streaming
        # Use protocol-reconciled active state + un-truncated reply text so sentinels are never dropped
        d_effectively_active = sup._is_effective_active(d_snap, now_ts=now) if d_snap.get("ok") else False
        w_effectively_active = sup._is_effective_active(w_snap, now_ts=now) if w_snap.get("ok") else False
        if d_snap.get("ok") and not d_effectively_active:
            full_director_reply = _extract_full_director_reply(director_tab_id, d_snap)
            if full_director_reply:
                gov_mon.ingest_director_sentinels(full_director_reply)

        # Direct-mode governance: intercept Director [[SUPERVISOR_DONE]] with independent E3 gate,
        # or run periodic 0-token tamper & drift probe while healthy.
        cur_done_sig = (d_snap.get("turnCount"), d_snap.get("lastReplyLen")) if d_snap.get("ok") else None
        if gov_mon._last_auto_nudged_done_sig is not None and cur_done_sig != gov_mon._last_auto_nudged_done_sig:
            gov_mon._last_auto_nudged_done_sig = None
            gov_mon._last_auto_nudged_at = None

        if event == "direct_mission_done" and code == 0:
            gate_hit = gov_mon.intercept_mission_done(director_tab_id=director_tab_id, done_sig=cur_done_sig, now_epoch=now)
            if gate_hit is not None:
                g_ev, g_code, g_diag, g_rec = gate_hit
                if g_code is None:
                    # 0-Token auto-nudge dispatched (or awaiting reply on same turn); keep watching silently!
                    if g_ev == "done_gate_auto_nudged":
                        print(f"[gov-auto-nudge] {g_rec}", file=sys.stderr, flush=True)
                        both_idle_since = None
                    event, code = None, None
                else:
                    event, code, primary_diag, rec = g_ev, g_code, g_diag, g_rec
        elif event is None and code is None:
            busy_tools = (
                int(d_snap.get("runningExecCards") or 0) > 0
                or int(w_snap.get("runningExecCards") or 0) > 0
            )
            gov_hit = gov_mon.maybe_probe(
                polls,
                busy_running_tools=busy_tools,
                director_active=d_effectively_active if d_snap.get("ok") else None,
                worker_active=w_effectively_active if w_snap.get("ok") else None,
            )
            if gov_hit is not None:
                event, code, primary_diag, rec = gov_hit

        if event is not None and code is not None:
            gov_mon.record_wake_cost(event)

        # Keep Build quota exhaustion timestamp synchronized automatically and refresh local mstate
        mstate = sup._sync_build_quota_marker(w_snap, w_diag, mstate)

        def _build_pair_out(ev: str, ec: int, diag_label: str, action_text: str) -> dict[str, Any]:
            payload: dict[str, Any] = {
                "watcher": "watch_worker_v2_direct",
                "mode": mstate.get("mode", "direct"),
                "event": ev,
                "exitCode": ec,
                "elapsedSec": round(elapsed, 1),
                "polls": polls,
                "diagnosis": diag_label,
                "recommendedAction": action_text,
                "handoffPath": mstate.get("handoffPath") or "",
                "missionId": mstate.get("missionId") or gov_mon._active_mission_id(),
                "buildQuotaExhaustedAt": mstate.get("buildQuotaExhaustedAt") or "",
                "director": _compact_tab_summary(director_tab_id, d_diag, d_snap),
                "worker": _compact_tab_summary(worker_tab_id, w_diag, w_snap),
                "lastToolCallAgeSec": telem.get("lastToolCallAgeSec"),
                "consecutiveTailErrors": telem.get("consecutiveTailErrors"),
                "newErrorCalls": new_error_calls,
            }
            gsym = gov_mon.current_summary()
            if gsym is not None:
                payload["governanceSummary"] = gsym
            return payload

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
    parser.add_argument("--max-minutes", type=float, default=60.0, help="Max watch duration before heartbeat exit (default: 60; use 90-120 for overnight/outer-checked watches).")
    parser.add_argument("--settle-grace-sec", type=float, default=25.0, help="Single mode: continuous healthy_idle seconds before exit (default: 25).")
    parser.add_argument("--both-idle-sec", type=float, default=180.0, help="Direct mode: seconds both tabs may sit idle without DONE before waking host (default: 180).")
    parser.add_argument("--frozen-generating-sec", type=float, default=480.0, help="Seconds of zero progress in generating state before anomaly exit (default: 480).")
    parser.add_argument("--auto-rescue", action="store_true", help="Single mode: automatically call web_intervene(action='rescue') for stuck result inserts when no human draft is present (max 3 consecutive attempts).")
    parser.add_argument("--auto-rescue-drafts", action="store_true", help="Unattended single workers: allow --auto-rescue when the composer already holds generated results (skips the zero-draft human-draft guard; never use for interactive tabs).")
    parser.add_argument("--mission-id", type=str, default=None, help="Optional governance missionId override (defaults to missionId in supervisor-mode.json).")
    parser.add_argument("--governance-probe-polls", type=int, default=4, help="Run 0-token governance probe every N polls (default 4 = ~60s).")
    parser.add_argument("--governance-shadow", action="store_true", help="Shadow mode: record governance probes without waking host or blocking DONE.")
    parser.add_argument("--strict-context-exit", action="store_true", help="Exit immediately on 400K/OOM warning in direct mode instead of soft guarding & relaying.")
    parser.add_argument("--governance-auto-nudge", action="store_true", help="Direct mode: auto-send 0-token Gate Rejection Nudge on first-strike done_gate_failed without waking host.")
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
            mission_id=args.mission_id,
            governance_probe_polls=args.governance_probe_polls,
            governance_shadow=args.governance_shadow,
            governance_auto_nudge=args.governance_auto_nudge,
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
        auto_rescue=args.auto_rescue,
        auto_rescue_drafts=args.auto_rescue_drafts,
        mission_id=args.mission_id,
        governance_probe_polls=args.governance_probe_polls,
        governance_shadow=args.governance_shadow,
    )


if __name__ == "__main__":
    raise SystemExit(main())
