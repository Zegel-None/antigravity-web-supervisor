# -*- coding: utf-8 -*-
"""Wait for a quota-exhausted Gemini Web director and wake the host when usable.

This is the paused-workflow companion to watch_worker.py. When Gemini Web hits a
usage limit while AI Studio Build is allowed to finish its current work, the
host starts this script as a background job. The script probes the bound
director tab at a low frequency (default every 15 minutes) and exits 0 once
Gemini can answer again. The host is notified by the background-job completion
and can then restore Gemini as the director without guessing a reset time.

Exit codes:
  0  Gemini answered a minimal probe again (quota appears recovered)
  2  Bad arguments / mode changed away from direct / unreadable mode state
  3  Timed out before quota recovered (re-arm or escalate to the user)
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import mode_state  # noqa: E402
import supervisor_mcp as sup  # noqa: E402
from transport import parse_network_signal  # noqa: E402

ACTIVE_STATES = sup.ACTIVE_WORKER_STATES
PROBE_PROMPT = "【额度探针】请只回复 OK，不要调用任何工具，不要执行任何任务。"
QUOTA_MARKERS = (
    "达到用量限额",
    "用量限额",
    "usage limit",
    "daily limit",
    "limit reached",
    "quota exceeded",
    "rate limit",
    "too many requests",
    "resource exhausted",
)


def _looks_like_quota_text(text: Any) -> bool:
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in QUOTA_MARKERS)


def _quota_blocking(snap: dict[str, Any]) -> bool:
    """Return True only for explicit current-page or protocol-level quota signals, not an old chat reply."""
    if not snap.get("ok"):
        return False
    net = parse_network_signal(snap.get("network"))
    if net.http_status == 429 or bool(net.quota_kind):
        return True
    if str(snap.get("state") or "") == "quota_exhausted":
        return True
    if bool(snap.get("quotaExhausted")):
        return True
    return _looks_like_quota_text(snap.get("quotaMessage"))


def _inspect(tab_id: int) -> dict[str, Any]:
    snap = sup._rpc("inspect", tab_id=tab_id, payload={"recentTurns": 1}, timeout_sec=15.0)
    if snap.get("ok"):
        snap = sup._enrich_network_signals(tab_id, snap)
    return snap


def _probe_once(
    tab_id: int,
    probe_timeout_sec: float,
    poll_sec: float,
    *,
    allow_heavy_probe: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Return (outcome, detail) where outcome is available/blocked/busy/unavailable/unknown."""
    before = _inspect(tab_id)
    if not before.get("ok"):
        return "unavailable", {"reason": "director_inspect_failed", "inspect": before}
    if _quota_blocking(before):
        return "blocked", {"reason": "quota_page_visible", "inspect": before}
    if sup._is_effective_active(before):
        return "busy", {"reason": "director_is_active", "inspect": before}
    if int(before.get("composerDraftLen") or 0) > 0:
        return "busy", {"reason": "human_draft_present", "inspect": before}

    # v1.4.11: Zero-compute recovery check via cached Gemini usage-page percentage before spending a prompt
    q_state = sup.load_gemini_quota_state()
    if q_state.get("fresh") and isinstance(q_state.get("fiveHourPct"), int):
        if int(q_state["fiveHourPct"]) >= sup.GEMINI_QUOTA_HARD_BRAKE_PCT:
            return "blocked", {"reason": "usage_page_quota_high", "quota": q_state, "inspect": before}
        if int(q_state["fiveHourPct"]) < 50:
            return "available", {"reason": "usage_page_quota_recovered", "quota": q_state, "inspect": before}

    # Avoid burning ~3-4% of a fresh 5h compute window by sending PROBE_PROMPT inside a heavy 120K+ session
    gem_weight = sup.evaluate_gemini_session_weight(before)
    if not allow_heavy_probe and gem_weight.get("geminiRotationRecommended"):
        return "blocked", {
            "reason": "heavy_session_probe_skipped",
            "sessionWeight": gem_weight,
            "hint": "Rotate heavy Gemini session (new_session) or open gemini.google.com/usage for 0-cost reset detection, or pass --allow-heavy-probe.",
            "inspect": before,
        }

    disp = sup._rpc(
        "dispatch",
        tab_id=tab_id,
        payload={
            "prompt": PROBE_PROMPT,
            "injectInstructions": "never",
            "files": [],
            "geminiTool": "none",
            "thinkingLevel": "auto",
            "autoSubmit": True,
            "forceOverwriteDraft": False,
        },
        timeout_sec=28.0,
    )
    if not disp.get("ok") or not disp.get("submitted"):
        return "unknown", {"reason": "probe_dispatch_not_submitted", "dispatch": disp}

    before_turn = int(disp.get("beforeTurnCount") or before.get("turnCount") or 0)
    before_len = int(disp.get("beforeReplyLen") or before.get("lastReplyLen") or 0)
    before_reply = str(before.get("lastAssistantReply") or before.get("lastReplyTail") or "").strip()
    deadline = time.time() + probe_timeout_sec
    last: dict[str, Any] = {}
    while time.time() < deadline:
        time.sleep(max(2.0, min(poll_sec, 4.0)))
        last = _inspect(tab_id)
        if not last.get("ok"):
            continue
        if _quota_blocking(last):
            return "blocked", {"reason": "quota_after_probe", "inspect": last}
        if sup._is_effective_active(last):
            continue
        turn_now = int(last.get("turnCount") or 0)
        len_now = int(last.get("lastReplyLen") or 0)
        last_role = str(last.get("lastTurnRole") or "").strip().lower()
        reply = str(last.get("lastAssistantReply") or last.get("lastReplyTail") or "")
        # Never treat an unanswered user turn or whitespace jitter on an old reply as quota recovery (H15b)
        if last_role == "user":
            continue
        reply_changed = bool(reply.strip()) and (reply.strip() != before_reply)
        if turn_now > before_turn or (len_now != before_len and reply_changed):
            if _looks_like_quota_text(reply):
                return "blocked", {"reason": "quota_reply_to_probe", "inspect": last}
            if reply.strip():
                return "available", {"reason": "probe_reply_received", "inspect": last}
    return "unknown", {"reason": "probe_timeout", "lastInspect": last}


def _emit(event: str, exit_code: int, **extra: Any) -> None:
    obj: dict[str, Any] = {
        "timer": "quota_reset_timer_v1",
        "event": event,
        "exitCode": exit_code,
    }
    obj.update(extra)
    print(json.dumps(obj, ensure_ascii=False, indent=2), flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Poll a quota-exhausted Gemini director until it can answer a minimal probe again."
    )
    parser.add_argument("--director-tab", type=int, default=None, help="Gemini director tabId (defaults to boundTabs.directorTabId).")
    parser.add_argument("--poll-sec", type=float, default=900.0, help="Seconds between quota probes (default 900 = 15 min).")
    parser.add_argument("--probe-timeout-sec", type=float, default=60.0, help="Seconds to wait for the probe reply (default 60).")
    parser.add_argument("--max-hours", type=float, default=24.0, help="Maximum time to wait before a timeout exit (default 24).")
    parser.add_argument(
        "--start-at",
        default=None,
        help="ISO-8601 local datetime for the first probe, e.g. 2026-12-17T03:00:00+08:00 (default: now + --poll-sec).",
    )
    parser.add_argument("--check-now", action="store_true", help="Run the first probe immediately instead of after --poll-sec.")
    parser.add_argument("--target-model", default=None, help="Desired Gemini model to auto-select upon quota recovery (defaults to supervisor-mode desiredModels.director or carbon).")
    parser.add_argument("--no-auto-select-model", action="store_true", help="Disable automatic select_model failback upon quota recovery.")
    parser.add_argument("--allow-heavy-probe", action="store_true", help="Allow sending PROBE_PROMPT even when the Gemini session is heavy (>=120K est tokens or >=20 pruned panels).")
    args = parser.parse_args()

    poll_sec = max(60.0, float(args.poll_sec))
    probe_timeout_sec = max(10.0, float(args.probe_timeout_sec))
    max_sec = max(300.0, float(args.max_hours) * 3600.0)
    t0 = time.time()

    mstate = mode_state.load_mode_state()
    bt = mstate.get("boundTabs") if isinstance(mstate.get("boundTabs"), dict) else {}
    tab_id = args.director_tab or mode_state.parse_opt_tab_id(bt.get("directorTabId"))
    if not tab_id or tab_id <= 0:
        _emit("missing_director_tab", 2, hint="Pass --director-tab <G> or bind direct mode first.")
        return 2
    handoff_path = str(mstate.get("handoffPath") or "")

    next_check = t0 if args.check_now else t0 + poll_sec
    if args.start_at and not args.check_now:
        try:
            start_dt = datetime.fromisoformat(args.start_at)
        except ValueError:
            _emit(
                "invalid_start_at",
                2,
                startAt=args.start_at,
                hint="Use an ISO-8601 datetime such as 2026-12-17T03:00:00+08:00.",
            )
            return 2
        if start_dt.tzinfo is None:
            start_dt = start_dt.astimezone()
        # Honor explicit --start-at even when it falls within poll_sec (H15a)
        next_check = max(t0, start_dt.timestamp())
    polls = 0
    while True:
        now = time.time()
        if now - t0 >= max_sec:
            _emit(
                "quota_reset_timer_timeout",
                3,
                directorTabId=tab_id,
                handoffPath=handoff_path,
                elapsedSec=round(now - t0, 1),
                polls=polls,
                recommendedAction=(
                    "Gemini director still did not answer a probe before the timer expired. "
                    "Check the Gemini account limit page, re-arm this timer with a larger --max-hours, "
                    "or ask the user to restore quota. Build work must not be killed just because the director is paused."
                ),
            )
            return 3
        if now < next_check:
            time.sleep(min(next_check - now, 60.0, max(1.0, max_sec - (now - t0))))
            continue

        mstate = mode_state.load_mode_state()
        if str(mstate.get("mode") or "") != "direct":
            _emit(
                "mode_changed_away_from_direct",
                2,
                directorTabId=tab_id,
                elapsedSec=round(time.time() - t0, 1),
                polls=polls,
                mode=mstate.get("mode"),
                recommendedAction="Orchestration mode changed; this quota timer stopped to avoid touching an unbound tab.",
            )
            return 2

        polls += 1
        outcome, detail = _probe_once(
            tab_id, probe_timeout_sec, min(poll_sec, 15.0), allow_heavy_probe=bool(args.allow_heavy_probe)
        )
        _emit(
            "quota_reset_timer_poll",
            0,
            directorTabId=tab_id,
            polls=polls,
            elapsedSec=round(time.time() - t0, 1),
            outcome=outcome,
            detail={k: v for k, v in detail.items() if k != "inspect"},
        )
        if outcome == "available":
            snap = detail.get("inspect") if isinstance(detail.get("inspect"), dict) else {}
            dm_cfg = ((mstate.get("desiredModels") or {}).get("director")) if isinstance(mstate.get("desiredModels"), dict) else None
            wanted_model = str(args.target_model or dm_cfg or "carbon").strip().lower()
            model_restore: dict[str, Any] = {"attempted": False, "restored": False, "targetModel": wanted_model}
            if not args.no_auto_select_model:
                model_restore = sup.attempt_auto_restore_gemini_model(
                    tab_id, snap, target_model=wanted_model, persist=True
                )
                if model_restore.get("restored"):
                    refreshed = _inspect(tab_id)
                    if refreshed.get("ok"):
                        snap = refreshed
            _emit(
                "gemini_quota_reset_detected",
                0,
                directorTabId=tab_id,
                handoffPath=handoff_path,
                elapsedSec=round(time.time() - t0, 1),
                polls=polls,
                state=snap.get("state"),
                model=snap.get("liveDomModelLabel") or snap.get("uiSelectedModel") or snap.get("contextModel") or "",
                modelRestore=model_restore,
                recommendedAction=(
                    f"Gemini quota recovered and auto-restore to '{wanted_model}' returned restored={model_restore.get('restored')}. "
                    "Send a concise resume message with inject_instructions='always' pointing to HANDOFF.md, "
                    "confirm Build worker progress, and re-arm watch_worker.py."
                ),
            )
            return 0
        next_check = time.time() + poll_sec


if __name__ == "__main__":
    raise SystemExit(main())
