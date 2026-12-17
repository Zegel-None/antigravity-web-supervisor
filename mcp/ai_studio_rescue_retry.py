# -*- coding: utf-8 -*-
"""Retry a pending AI Studio Build submit after transient HTTP 502 responses.

Used when an unsent prompt/tool result is already sitting in the AI Studio Build
composer, every rescue/dispatch attempt is rejected with HTTP 502, and the host
must avoid hammering the page. This script only calls the existing rescue action
at a slow cadence and stops as soon as the worker resumes; it never reloads the
tab, rotates the chat, or edits files.

Exit codes:
  0  Worker resumed generating/busy (or was already busy)
  2  No pending work and worker is idle
  3  Retry window exhausted; host should inspect the page/service again
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import supervisor_mcp as sup  # noqa: E402

# waiting_insert / plan_b_recovering are still pending states, not resumed work.
RESUMED_STATES = frozenset({"generating", "tool_running"})


def _inspect(tab_id: int) -> dict[str, Any]:
    return sup._rpc("inspect", tab_id=tab_id, payload={"recentTurns": 1}, timeout_sec=15.0)


def _emit(event: str, exit_code: int, **extra: Any) -> None:
    payload: dict[str, Any] = {
        "retry": "ai_studio_rescue_retry_v1",
        "event": event,
        "exitCode": exit_code,
    }
    payload.update(extra)
    print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)


def _brief(snap: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": snap.get("ok"),
        "state": snap.get("state"),
        "busy": snap.get("busy"),
        "turnCount": snap.get("turnCount"),
        "composerHasResult": snap.get("composerHasResult"),
        "composerDraftLen": snap.get("composerDraftLen"),
        "pendingExecCards": snap.get("pendingExecCards"),
        "pendingInsertButtons": snap.get("pendingInsertButtons"),
        "contextTokens": snap.get("contextTokens"),
        "lastReplyTail": str(snap.get("lastReplyTail") or "")[-160:],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Slowly retry rescue for a pending AI Studio Build submit.")
    parser.add_argument("--worker-tab", type=int, required=True)
    parser.add_argument("--attempts", type=int, default=6)
    parser.add_argument("--first-delay-sec", type=float, default=120.0)
    parser.add_argument("--interval-sec", type=float, default=120.0)
    parser.add_argument("--settle-sec", type=float, default=8.0)
    args = parser.parse_args()

    attempts = max(1, int(args.attempts))
    first_delay = max(0.0, float(args.first_delay_sec))
    interval = max(10.0, float(args.interval_sec))
    settle = max(1.0, float(args.settle_sec))
    tab_id = int(args.worker_tab)

    initial = _inspect(tab_id)
    baseline_turn = int(initial.get("turnCount") or 0)
    if not initial.get("ok"):
        _emit("inspect_failed", 2, workerTabId=tab_id, inspect=_brief(initial))
        return 2
    if str(initial.get("state") or "") in RESUMED_STATES or bool(initial.get("busy")):
        _emit("worker_already_running", 0, workerTabId=tab_id, inspect=_brief(initial))
        return 0

    if first_delay:
        time.sleep(first_delay)

    last_rescue: dict[str, Any] = {}
    for attempt in range(1, attempts + 1):
        try:
            last_rescue = sup._rpc(
                "intervene",
                tab_id=tab_id,
                payload={"interveneAction": "rescue"},
                timeout_sec=26.0,
            )
        except Exception as exc:  # noqa: BLE001
            last_rescue = {"ok": False, "error": str(exc)}
        time.sleep(settle)
        snap = _inspect(tab_id)
        resumed = bool(snap.get("ok")) and (
            str(snap.get("state") or "") in RESUMED_STATES
            or bool(snap.get("busy"))
            or int(snap.get("turnCount") or 0) > baseline_turn
        )
        _emit(
            "ai_studio_rescue_retry_poll",
            0 if resumed else 2,
            workerTabId=tab_id,
            attempt=attempt,
            attempts=attempts,
            rescue=last_rescue,
            inspect=_brief(snap),
            resumed=resumed,
        )
        if resumed:
            _emit(
                "ai_studio_submit_recovered",
                0,
                workerTabId=tab_id,
                attempt=attempt,
                inspect=_brief(snap),
                recommendedAction=(
                    "Build resumed. Notify the Gemini director which prompt/request was pending "
                    "and re-arm the direct watcher; if Director is unavailable, keep a single-worker "
                    "Build watcher with --auto-rescue."
                ),
            )
            return 0
        if attempt < attempts:
            time.sleep(interval)

    _emit(
        "ai_studio_rescue_retry_exhausted",
        3,
        workerTabId=tab_id,
        attempts=attempts,
        lastRescue=last_rescue,
        recommendedAction=(
            "Still no successful submit after the retry window. Inspect the AI Studio tab/service "
            "(do not hammer with immediate retries); if needed, reload/rotate and re-dispatch the "
            "task from HANDOFF.md."
        ),
    )
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
