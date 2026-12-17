# -*- coding: utf-8 -*-
"""Unit & integration tests for mcp/token_ledger.py and bridge/MCP token counter wiring."""

from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

_ISO_HOME = Path(tempfile.mkdtemp(prefix="test_token_ledger_home_"))
os.environ["MCP_SUPERASSISTANT_DIR"] = str(_ISO_HOME)
atexit.register(lambda: shutil.rmtree(_ISO_HOME, ignore_errors=True))

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "mcp"))
sys.path.insert(0, str(_ROOT / "bridge"))

import server as bridge_srv  # noqa: E402
import supervisor_mcp as sup  # noqa: E402
import token_ledger as tl  # noqa: E402


def test_pricing_and_cost_tiers() -> None:
    # gemini-4-carbon: $4/M uncached, $0.20/M cached, $20/M output+thoughts
    usd = tl.estimate_cost_usd("models/gemini-4-carbon", 100_000, 500_000, 10_000)
    assert usd is not None
    expected = round((100_000 * 4.0 + 500_000 * 0.20 + 10_000 * 20.0) / 1_000_000.0, 6)
    assert abs(usd - expected) < 1e-6, (usd, expected)

    # gemini-3.1-pro-preview switches to long-context tier > 200K
    usd_short = tl.estimate_cost_usd("gemini-3.1-pro-preview", 100_000, 0, 10_000, prompt_tokens=100_000)
    usd_long = tl.estimate_cost_usd("gemini-3.1-pro-preview", 100_000, 150_000, 10_000, prompt_tokens=250_000)
    assert usd_short is not None and usd_long is not None and usd_long > usd_short
    assert tl.compute_cost_tier(150_000) == "optimal(<200K)"
    assert tl.compute_cost_tier(250_000) == "long_context_2x(200K-350K)"
    assert tl.compute_cost_tier(360_000) == "rotate_now(>=350K)"


def test_model_turn_dedup_upgrade_and_thought_split() -> None:
    tl.reset_in_memory_state()
    with tempfile.TemporaryDirectory() as tmp:
        lp = Path(tmp) / "token-ledger.jsonl"

        # Case 1: Stream completed WITHOUT usage -> records estimate; 800ms later usage_update arrives -> upgrades without double-counting!
        r_est = tl.record_model_turn(
            tab_id=101,
            site="AI Studio",
            rpc_method="StreamRunAgentTask",
            model="models/gemini-4-carbon",
            usage=None,
            phase="completed",
            request_bytes=14_000,
            response_bytes=7_000,
            thought_chars=4_000,
            reply_chars=1_000,
            duration_ms=12_345,
            stream_id=1,
            ledger_path=lp,
        )
        assert r_est is not None and r_est["exact"] is False

        r_exact = tl.record_model_turn(
            tab_id=101,
            site="AI Studio",
            rpc_method="LoadCodeAssistantInteractionHistory",
            model="models/gemini-4-carbon",
            usage={
                "model": "models/gemini-4-carbon",
                "promptTokens": 151_028,
                "uncachedInputTokens": 21_617,
                "cachedInputTokens": 129_411,
                "outputTokens": 5_000,
            },
            phase="usage_update",
            thought_chars=4_000,
            reply_chars=1_000,
            ledger_path=lp,
        )
        assert r_exact is not None and r_exact["exact"] is True
        assert r_exact["replaces_turn_uid"] == r_est["turn_uid"]
        assert r_exact["thoughts_source"] == "char_ratio_split"
        assert r_exact["thoughts_tokens"] == 4_000 and r_exact["reply_tokens"] == 1_000
        assert r_exact["duration_ms"] == 12_345

        # Case 2: Duplicate identical usage_update right after -> suppressed (returns None)
        r_dup = tl.record_model_turn(
            tab_id=101,
            site="AI Studio",
            rpc_method="LoadCodeAssistantInteractionHistory",
            model="models/gemini-4-carbon",
            usage={
                "model": "models/gemini-4-carbon",
                "promptTokens": 151_028,
                "uncachedInputTokens": 21_617,
                "cachedInputTokens": 129_411,
                "outputTokens": 5_000,
            },
            phase="usage_update",
            ledger_path=lp,
        )
        assert r_dup is None

        # Case 3: Exact JSON thoughtsTokenCount
        r_json = tl.record_model_turn(
            tab_id=202,
            site="AI Studio",
            rpc_method="GenerateContent",
            model="models/gemini-4-neon",
            usage={
                "model": "models/gemini-4-neon",
                "promptTokens": 50_000,
                "uncachedInputTokens": 10_000,
                "cachedInputTokens": 40_000,
                "outputTokens": 3_000,
                "thoughtsTokens": 2_200,
            },
            phase="completed",
            ledger_path=lp,
        )
        assert r_json is not None and r_json["thoughts_source"] == "exact_api"
        assert r_json["thoughts_tokens"] == 2_200 and r_json["reply_tokens"] == 800

        # Case 4: Tool calls including a dedup hit
        tl.record_tool_call(
            tool="read_files",
            status="ok",
            duration_ms=10,
            arg_bytes=175,
            resp_text_bytes=350,
            dedup_hit=True,
            dedup_saved_bytes=35_000,
            target_paths=["src/a.py"],
            ledger_path=lp,
        )
        tl.record_tool_call(
            tool="run_shell",
            status="tool_error",
            duration_ms=500,
            arg_bytes=3_500,
            resp_text_bytes=1_400,
            ledger_path=lp,
        )

        # Verify summary: replaced estimate MUST NOT be double-counted (only 2 model turns total!)
        summary = tl.summarize_ledger(ledger_path=lp, recent=10)
        tot = summary["totals"]
        assert tot["model_turns"] == 2, summary
        assert tot["exact_turns"] == 2 and tot["estimated_turns"] == 0
        assert tot["uncached_input_tokens"] == 21_617 + 10_000
        assert tot["cached_input_tokens"] == 129_411 + 40_000
        assert tot["output_tokens"] == 5_000 + 3_000
        assert tot["thoughts_tokens"] == 4_000 + 2_200
        assert tot["tool_calls"] == 2 and tot["tool_errors"] == 1
        assert tot["dedup_hits"] == 1 and tot["dedup_saved_tokens_est"] == 10_000
        assert "101" in summary["byTab"] and "202" in summary["byTab"]

        # Filter by tab_id=202
        s202 = tl.summarize_ledger(ledger_path=lp, tab_id=202)
        assert s202["totals"]["model_turns"] == 1 and s202["totals"]["thoughts_tokens"] == 2_200


def test_bridge_write_telemetry_and_mcp_token_stats() -> None:
    tl.reset_in_memory_state()
    ledger_p = tl.get_ledger_path()
    if ledger_p.exists():
        ledger_p.unlink()

    # Bridge _write_telemetry writes both tool-telemetry.jsonl (with token fields) and token-ledger.jsonl!
    stub_resp = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "content": [{"type": "text", "text": json.dumps({"dedup_unchanged": True, "saved_bytes": 28000})}],
            "isError": False,
        },
    }
    bridge_srv._write_telemetry("read_files", {"project": "p1", "items": [{"path": "x.py"}]}, stub_resp, 4)

    telem_lines = bridge_srv._get_telemetry_file().read_text(encoding="utf-8").splitlines()
    last_telem = json.loads(telem_lines[-1])
    assert last_telem["dedup_hit"] is True
    assert last_telem["dedup_saved_tokens_est"] == 8000
    assert last_telem["arg_tokens_est"] > 0

    # Host web_intervene(action="token_stats") returns live summary cleanly (and browser schema stays slim!)
    prev_caller = os.environ.get("WEB_SUPERVISOR_CALLER")
    try:
        os.environ["WEB_SUPERVISOR_CALLER"] = "host"
        stats = sup._handle_tool_call("web_intervene", {"action": "token_stats"})
        assert stats["ok"] is True
        assert stats["totals"]["tool_calls"] >= 1
        assert stats["totals"]["dedup_hits"] >= 1

        # Regression v1.4.5: numeric & non-finite since_min exercises math.isfinite in supervisor_mcp.py
        stats_30 = sup._handle_tool_call("web_intervene", {"action": "token_stats", "since_min": 30})
        assert stats_30["ok"] is True and stats_30["totals"]["tool_calls"] >= 1
        for edge_sm in (float("inf"), float("nan"), -5, 0, True, "30"):
            stats_edge = sup._handle_tool_call("web_intervene", {"action": "token_stats", "since_min": edge_sm})
            assert stats_edge["ok"] is True, (edge_sm, stats_edge)

        # Verify browser schema did NOT bloat (token_stats & since_min are host-only)
        btools = {t["name"]: t for t in sup._tools_for_caller(caller="browser", mode="direct")}
        wi_props = btools["web_intervene"]["inputSchema"]["properties"]
        assert "since_min" not in wi_props
        assert "token_stats" not in wi_props["action"]["enum"]
    finally:
        if prev_caller is None:
            os.environ.pop("WEB_SUPERVISOR_CALLER", None)
        else:
            os.environ["WEB_SUPERVISOR_CALLER"] = prev_caller


def test_round2_audit_regressions() -> None:
    """Regressions for R2-H1, R2-H2, R2-H8 (OverflowError / byTab unknown / TZ / turn_uid / bridge NaN), R2-H13."""
    import time

    tl.reset_in_memory_state()
    with tempfile.TemporaryDirectory() as tmp:
        lp = Path(tmp) / "r2_ledger.jsonl"

        # R2-H1: Real 2-step completed(thought_chars=4000, reply_chars=1000) -> usage_update(thought_chars=0, reply_chars=0)
        # MUST recompute thoughts_tokens AFTER backfilling thought_chars/reply_chars!
        r_est = tl.record_model_turn(
            tab_id=301,
            site="AI Studio",
            rpc_method="StreamRunAgentTask",
            model="models/gemini-4-carbon",
            usage=None,
            phase="completed",
            request_bytes=12_000,
            response_bytes=5_000,
            thought_chars=4_000,
            reply_chars=1_000,
            duration_ms=9_500,
            stream_id=1,
            ledger_path=lp,
        )
        assert r_est is not None and r_est["exact"] is False
        r_upg = tl.record_model_turn(
            tab_id=301,
            site="AI Studio",
            rpc_method="LoadCodeAssistantInteractionHistory",
            model="models/gemini-4-carbon",
            usage={"model": "models/gemini-4-carbon", "promptTokens": 241_499, "uncachedInputTokens": 2_351, "cachedInputTokens": 239_148, "outputTokens": 1_000},
            phase="usage_update",
            thought_chars=0,
            reply_chars=0,
            duration_ms=0,
            ledger_path=lp,
        )
        assert r_upg is not None
        assert r_upg["replaces_turn_uid"] == r_est["turn_uid"]
        assert r_upg["thought_chars"] == 4_000 and r_upg["reply_chars"] == 1_000
        assert r_upg["thoughts_source"] == "char_ratio_split", r_upg
        assert r_upg["thoughts_tokens"] == 800 and r_upg["reply_tokens"] == 200, r_upg
        assert r_upg["duration_ms"] == 9_500
        assert r_upg["pricing_tier"] == "flat_tier"

        # R2-H2: Lagging history replay (>15s later) matching last exact tuple MUST be suppressed, NOT double-billed!
        tl._LAST_TURN_BY_TAB[301]["mono"] -= 25.0
        r_t2_est = tl.record_model_turn(
            tab_id=301,
            site="AI Studio",
            rpc_method="StreamRunAgentTask",
            model="models/gemini-4-carbon",
            usage=None,
            phase="completed",
            request_bytes=7_000,
            response_bytes=3_500,
            stream_id=2,
            ledger_path=lp,
        )
        assert r_t2_est is not None
        r_stale = tl.record_model_turn(
            tab_id=301,
            site="AI Studio",
            rpc_method="LoadCodeAssistantInteractionHistory",
            model="models/gemini-4-carbon",
            usage={"model": "models/gemini-4-carbon", "promptTokens": 241_499, "uncachedInputTokens": 2_351, "cachedInputTokens": 239_148, "outputTokens": 1_000},
            phase="usage_update",
            ledger_path=lp,
        )
        assert r_stale is None, "Lagging history replay of previous turn's exact tuple must be suppressed"

        # R2-H8a: since_min=inf / 1e20 / NaN must NEVER raise OverflowError
        for bad_sm in (float("inf"), float("nan"), 1e20, -5.0):
            s_bad = tl.summarize_ledger(ledger_path=lp, since_min=bad_sm)
            assert s_bad["ok"] is True

        # R2-H8b: Empty model on a subsequent turn must NEVER overwrite byTab[tab]["model"] to "unknown"
        tl.record_model_turn(
            tab_id=301,
            model="",
            usage=None,
            phase="completed",
            request_bytes=3_500,
            response_bytes=3_500,
            stream_id=3,
            ledger_path=lp,
        )
        s_tab = tl.summarize_ledger(ledger_path=lp)
        assert s_tab["byTab"]["301"]["model"] == "models/gemini-4-carbon", s_tab["byTab"]["301"]

        # R2-H8c: since_ts with non-Z timezone (+08:00) compares true UTC instants
        lp_tz = Path(tmp) / "tz.jsonl"
        lp_tz.write_text(
            json.dumps({
                "ts": "2026-12-17T14:00:00Z", "kind": "model_turn", "turn_uid": "tz1",
                "tab_id": 1, "model": "gemini-4-carbon", "exact": True,
                "prompt_tokens": 100, "uncached_input_tokens": 100, "cached_input_tokens": 0,
                "output_tokens": 10, "thoughts_tokens": 0, "reply_tokens": 10,
            }) + "\n",
            encoding="utf-8",
        )
        assert tl.summarize_ledger(ledger_path=lp_tz, since_ts="2026-12-17T21:00:00+08:00")["totals"]["model_turns"] == 1
        assert tl.summarize_ledger(ledger_path=lp_tz, since_ts="2026-12-17T23:00:00+08:00")["totals"]["model_turns"] == 0

        # R2-H8d: Rapid consecutive record_api_turn calls produce strictly unique turn_uid
        u1 = tl.record_api_turn(model="gemini-4-carbon", prompt_tokens=100, completion_tokens=10, duration_ms=42, ledger_path=lp)["turn_uid"]
        u2 = tl.record_api_turn(model="gemini-4-carbon", prompt_tokens=100, completion_tokens=10, duration_ms=43, ledger_path=lp)["turn_uid"]
        assert u1 != u2, (u1, u2)


def main() -> int:
    test_pricing_and_cost_tiers()
    test_model_turn_dedup_upgrade_and_thought_split()
    test_bridge_write_telemetry_and_mcp_token_stats()
    test_round2_audit_regressions()
    print("ALL TOKEN LEDGER TESTS PASSED (4/4)!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
