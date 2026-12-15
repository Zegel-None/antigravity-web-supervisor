# -*- coding: utf-8 -*-
"""Unit tests for watch_worker.py zero-token watcher state machine."""

from __future__ import annotations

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

    # 9. Idle >= 200K contextTokens -> exit 2 (context_limit_200k)
    ev5, code5, diag5, rec5 = _eval({
        "ok": True,
        "mcpConnected": True,
        "state": "idle",
        "contextTokens": 205000,
        "contextTokenSource": "aistudio_server_rpc",
        "contextHighRisk": True,
        "oomRisk": "low",
    })
    assert ev5 == "context_limit_200k" and code5 == 2 and "HANDOFF.md" in rec5, (ev5, code5, diag5, rec5)

    # 10. DONE sentinel + >= 200K contextTokens -> exit 0 (done_context_200k_warning)
    ev6, code6, diag6, rec6 = _eval({
        "ok": True,
        "mcpConnected": True,
        "state": "idle",
        "sentinel": "DONE",
        "contextTokens": 210000,
        "contextTokenSource": "local_tiktoken_o200k",
        "contextHighRisk": True,
        "oomRisk": "low",
    })
    assert ev6 == "done_context_200k_warning" and code6 == 0 and "HANDOFF.md" in rec6, (ev6, code6, diag6, rec6)

    # 11. Local tiktoken o200k_base counter works cleanly with caching
    tok, src = ww.sup._count_tokens_text("Hello world! 中文 RAG 检索测试 " * 20)
    assert isinstance(tok, int) and tok > 50 and src in ("gemini_count_tokens_api", "local_tiktoken_o200k"), (tok, src)

    print("ALL WATCH WORKER TESTS PASSED (11/11)!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
