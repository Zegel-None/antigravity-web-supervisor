# -*- coding: utf-8 -*-
"""Unified zero-dependency Token Consumption Counter & JSONL Ledger.

Tracks every model turn (uncached input, cached input, thoughts/thinking, visible output,
tool-call prompt tokens, estimated USD cost) and every MCP tool call (argument output tokens,
response input tokens, dedup saved tokens) into `<MCP_SUPERASSISTANT_DIR>/token-ledger.jsonl`.

Pure Python standard library, 0 GPU VRAM, thread-safe, fail-safe.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# Official per-1M-token USD pricing table (verified from Gemini API / AIStudio2API pricing.go).
# Output price includes thinking/reasoning tokens.
# Tuple format: (input, cached_input, output, long_input, long_cached, long_output)
# When long_* is 0.0, the same base rates apply (or model uses flat tiering).
LONG_CONTEXT_THRESHOLD = 200_000

MODEL_PRICING_PER_M: dict[str, tuple[float, float, float, float, float, float]] = {
    "gemini-4-carbon": (4.0, 0.20, 20.0, 0.0, 0.0, 0.0),
    "gemini-4-argon": (4.0, 0.20, 20.0, 0.0, 0.0, 0.0),
    "gemini-4-neon": (3.0, 0.15, 15.0, 0.0, 0.0, 0.0),
    "gemini-4-hydrogen": (1.50, 0.075, 7.50, 0.0, 0.0, 0.0),
    "gemini-3.8-flash": (0.75, 0.075, 3.75, 0.0, 0.0, 0.0),
    "gemini-3.7-flash": (0.75, 0.075, 3.75, 0.0, 0.0, 0.0),
    "gemini-3.6-flash": (0.75, 0.075, 3.75, 0.0, 0.0, 0.0),
    "gemini-3.5-flash": (1.50, 0.15, 9.0, 0.0, 0.0, 0.0),
    "gemini-3.5-flash-lite": (0.30, 0.03, 2.50, 0.0, 0.0, 0.0),
    "gemini-3.1-pro-preview": (2.0, 0.20, 12.0, 4.0, 0.40, 18.0),
    "gemini-3.1-pro-preview-customtools": (2.0, 0.20, 12.0, 4.0, 0.40, 18.0),
    "gemini-3.1-flash-lite": (0.25, 0.025, 1.50, 0.0, 0.0, 0.0),
    "gemini-3-flash-preview": (0.50, 0.05, 3.0, 0.0, 0.0, 0.0),
    "gemini-2.5-pro": (1.25, 0.125, 10.0, 2.50, 0.25, 15.0),
    "gemini-2.5-flash": (0.30, 0.03, 2.50, 0.0, 0.0, 0.0),
    "gemini-2.5-flash-lite": (0.10, 0.01, 0.40, 0.0, 0.0, 0.0),
}

_LEDGER_LOCK = threading.Lock()
_UID_SEQ = 0
TOKEN_LEDGER_MAX_BYTES = int(os.environ.get("TOKEN_LEDGER_MAX_BYTES", str(10 * 1024 * 1024)) or str(10 * 1024 * 1024))
MAX_SINCE_MIN = 3650 * 24 * 60  # 10 years cap prevents timedelta OverflowError on inf / 1e20
# Deduplicate / correlate `(tab_id, stream_id)` and `(tab_id, last_exact_sig)` in memory so
# a `completed` event followed later by `refreshHistoryReadOnly` `usage_update` (or a lagging
# replay of the previous turn's history tuple) never double-counts.
_LAST_TURN_BY_TAB: dict[int, dict[str, Any]] = {}


def _next_uid_seq() -> int:
    global _UID_SEQ
    _UID_SEQ += 1
    return _UID_SEQ


def _parse_iso_utc(raw: str) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        if s.endswith(("Z", "z")):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def get_ledger_path() -> Path:
    base_raw = (os.environ.get("MCP_SUPERASSISTANT_DIR") or "").strip()
    base = Path(base_raw).expanduser() if base_raw else (Path.home() / "mcp-superassistant")
    return base / "token-ledger.jsonl"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_model_id(model: str) -> str:
    m = str(model or "").strip().lower()
    if m.startswith("models/"):
        m = m[7:]
    if "/" in m:
        m = m.rsplit("/", 1)[-1]
    return m


def _lookup_pricing(model: str) -> tuple[float, float, float, float, float, float] | None:
    norm = _normalize_model_id(model)
    if not norm:
        return None
    if norm in MODEL_PRICING_PER_M:
        return MODEL_PRICING_PER_M[norm]
    # Prefix match (e.g. "gemini-4-carbon-001" -> "gemini-4-carbon")
    for key in sorted(MODEL_PRICING_PER_M.keys(), key=len, reverse=True):
        if norm.startswith(key):
            return MODEL_PRICING_PER_M[key]
    return None


def estimate_tokens_from_bytes(byte_count: int, image_count: int = 0) -> int:
    """Fast deterministic token estimator for mixed code/English/CJK UTF-8 text (~3.5 bytes/token + 258/image)."""
    b = max(0, int(byte_count or 0))
    imgs = max(0, int(image_count or 0))
    text_toks = int(math.ceil(b / 3.5)) if b > 0 else 0
    return text_toks + imgs * 258


def estimate_cost_usd(
    model: str,
    uncached_input_tokens: int,
    cached_input_tokens: int,
    output_tokens: int,
    prompt_tokens: int | None = None,
) -> float | None:
    """Estimate USD cost for one turn using official per-1M pricing (output includes thinking tokens)."""
    rates = _lookup_pricing(model)
    if rates is None:
        return None
    in_r, cached_r, out_r, long_in, long_cached, long_out = rates
    u_in = max(0, int(uncached_input_tokens or 0))
    c_in = max(0, int(cached_input_tokens or 0))
    out = max(0, int(output_tokens or 0))
    tot_prompt = int(prompt_tokens) if prompt_tokens is not None else (u_in + c_in)
    if tot_prompt > LONG_CONTEXT_THRESHOLD and long_in > 0.0:
        in_r = long_in
        cached_r = long_cached if long_cached > 0.0 else cached_r
        out_r = long_out if long_out > 0.0 else out_r
    usd = (u_in * in_r + c_in * cached_r + out * out_r) / 1_000_000.0
    return round(usd, 6)


def compute_cost_tier(prompt_tokens: int) -> str:
    pt = max(0, int(prompt_tokens or 0))
    if pt >= 350_000:
        return "rotate_now(>=350K)"
    if pt >= LONG_CONTEXT_THRESHOLD:
        return "long_context_2x(200K-350K)"
    return "optimal(<200K)"


def _append_row(row: dict[str, Any], ledger_path: Path | None = None) -> None:
    target = ledger_path or get_ledger_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
        try:
            import mode_state as _ms  # local optional advisory cross-process lock
            lock_cm = _ms.advisory_file_lock(target.with_suffix(".lock"), timeout_sec=1.5)
        except Exception:
            lock_cm = None
        if lock_cm is not None:
            with lock_cm:
                if target.exists() and target.stat().st_size > TOKEN_LEDGER_MAX_BYTES:
                    bak = target.with_suffix(".jsonl.1")
                    if bak.exists():
                        bak.unlink()
                    target.rename(bak)
                with target.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(line)
        else:
            if target.exists() and target.stat().st_size > TOKEN_LEDGER_MAX_BYTES:
                bak = target.with_suffix(".jsonl.1")
                if bak.exists():
                    bak.unlink()
                target.rename(bak)
            with target.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
    except Exception:
        pass


def _to_nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        if isinstance(val, float) and not math.isfinite(val):
            return 0
        v = int(val)
        return v if v > 0 else 0
    except Exception:
        return 0


def record_model_turn(
    *,
    tab_id: int = 0,
    site: str = "",
    applet_id: str = "",
    rpc_method: str = "",
    model: str = "",
    usage: dict[str, Any] | None = None,
    phase: str = "completed",
    request_bytes: int = 0,
    response_bytes: int = 0,
    thought_chars: int = 0,
    reply_chars: int = 0,
    duration_ms: int = 0,
    stream_id: int = 0,
    ledger_path: Path | None = None,
) -> dict[str, Any] | None:
    """Record one model generation turn (AI Studio Build / Gemini Web) with dedup against delayed usage_update."""
    u = usage if isinstance(usage, dict) else {}
    u_model = str(u.get("model") or model or "").strip()
    u_applet = str(u.get("appletId") or applet_id or "").strip()
    u_rpc = str(u.get("rpc") or rpc_method or "").strip()

    prompt_toks = _to_nonneg_int(u.get("promptTokens"))
    uncached_in = _to_nonneg_int(u.get("uncachedInputTokens"))
    cached_in = _to_nonneg_int(u.get("cachedInputTokens"))
    output_toks = _to_nonneg_int(u.get("outputTokens"))
    exact_thoughts = _to_nonneg_int(u.get("thoughtsTokens"))
    tool_use_toks = _to_nonneg_int(u.get("toolUsePromptTokens"))
    t_chars = max(_to_nonneg_int(thought_chars), _to_nonneg_int(u.get("thoughtChars")))
    r_chars = max(_to_nonneg_int(reply_chars), _to_nonneg_int(u.get("replyChars")))
    dur_ms = max(_to_nonneg_int(duration_ms), _to_nonneg_int(u.get("durationMs")))

    if prompt_toks == 0 and (uncached_in > 0 or cached_in > 0):
        prompt_toks = uncached_in + cached_in
    elif prompt_toks > 0 and uncached_in == 0 and cached_in == 0:
        uncached_in = prompt_toks

    has_exact = prompt_toks > 0 or output_toks > 0
    if has_exact:
        exact = True
        usage_source = str(u.get("source") or ("aistudio_history_rpc" if phase == "usage_update" else "aistudio_stream_rpc"))
    else:
        # Gemini Web or stream without server token tuple: estimate from wire bytes/chars (never fake exact!)
        if phase == "usage_update":
            return None
        est_in = estimate_tokens_from_bytes(request_bytes)
        raw_resp_b = _to_nonneg_int(response_bytes)
        if (t_chars + r_chars) > 0:
            est_out = estimate_tokens_from_bytes(t_chars + r_chars)
            usage_source = "estimated_stream"
        elif u_rpc == "StreamRunAgentTask" and raw_resp_b > 65536:
            # Multi-MB StreamRunAgentTask wire bytes hold workspace/app snapshots, not LLM reply tokens (v1.4.10).
            est_out = 0
            usage_source = "estimated_stream_envelope_omitted"
        else:
            est_out = estimate_tokens_from_bytes(raw_resp_b)
            usage_source = "estimated_stream"
        if est_in == 0 and est_out == 0:
            return None
        exact = False
        prompt_toks = est_in
        uncached_in = est_in
        cached_in = 0
        output_toks = est_out

    cache_hit_rate = round(cached_in / prompt_toks, 4) if prompt_toks > 0 else 0.0
    est_usd = estimate_cost_usd(u_model, uncached_in, cached_in, output_toks, prompt_tokens=prompt_toks)
    rates = _lookup_pricing(u_model)
    pricing_tier = (
        "long_context"
        if (rates is not None and prompt_toks > LONG_CONTEXT_THRESHOLD and rates[3] > 0.0)
        else ("flat_tier" if rates is not None else "unknown")
    )
    usage_sig = (u_model, prompt_toks, uncached_in, cached_in, output_toks, exact_thoughts)

    now_mono = time.monotonic()
    with _LEDGER_LOCK:
        prev = _LAST_TURN_BY_TAB.get(tab_id)
        last_exact_sig = prev.get("last_exact_sig") if isinstance(prev, dict) else None
        if prev is not None:
            age = now_mono - float(prev.get("mono", 0.0))
            # R2-H2: Suppress lagging/duplicate usage_update that matches the last exact server tuple
            # already recorded for this tab — even when >15s elapsed after a new estimated turn!
            if phase == "usage_update" and exact and last_exact_sig is not None and usage_sig == last_exact_sig:
                return None
            # Also suppress identical exact completed/usage_update back-to-back within 15s
            if exact and prev.get("exact") and prev.get("usage_sig") == usage_sig and age < 15.0:
                return None
            # If completed emitted an estimate and usage_update arrives within 30s with a NEW exact server tuple,
            # backfill duration & thought/reply chars BEFORE splitting thoughts vs reply (R2-H1 fix)!
            replaces_est = bool(phase == "usage_update" and exact and not prev.get("exact") and age < 30.0)
            replaces_seq = str(prev.get("turn_uid") or "") if replaces_est else ""
            if replaces_est and dur_ms == 0:
                dur_ms = _to_nonneg_int(prev.get("duration_ms"))
            if replaces_est and t_chars == 0:
                t_chars = _to_nonneg_int(prev.get("thought_chars"))
            if replaces_est and r_chars == 0:
                r_chars = _to_nonneg_int(prev.get("reply_chars"))
        else:
            replaces_est = False
            replaces_seq = ""

        # Split thoughts vs visible reply tokens AFTER backfilling thought_chars/reply_chars from prev (R2-H1):
        # 1) Exact API thoughtsTokenCount when present
        # 2) Proportional split of billed output_tokens when both thought_chars > 0 and reply_chars >= 0 (with real char ratio)
        # 3) Otherwise mark as bundled_in_output (never fabricate fake numbers!)
        if exact_thoughts > 0:
            thoughts_toks = exact_thoughts
            thoughts_source = "exact_api"
            reply_toks = max(0, output_toks - thoughts_toks) if output_toks >= thoughts_toks else output_toks
            if output_toks < thoughts_toks:
                output_toks = thoughts_toks + reply_toks
        elif output_toks > 0 and t_chars > 0 and r_chars > 0:
            denom = t_chars + r_chars
            thoughts_toks = int(round(output_toks * (t_chars / denom)))
            reply_toks = max(0, output_toks - thoughts_toks)
            thoughts_source = "char_ratio_split"
        else:
            thoughts_toks = 0
            reply_toks = output_toks
            thoughts_source = "bundled_in_output"

        turn_uid = f"t{tab_id}_{int(time.time() * 1000)}_{stream_id}_{_next_uid_seq()}"
        row: dict[str, Any] = {
            "ts": _utc_now_iso(),
            "kind": "model_turn",
            "turn_uid": turn_uid,
            "tab_id": int(tab_id or 0),
            "site": str(site or ""),
            "applet_id": u_applet,
            "rpc_method": u_rpc,
            "phase": str(phase or "completed"),
            "model": u_model,
            "exact": exact,
            "usage_source": usage_source,
            "prompt_tokens": prompt_toks,
            "uncached_input_tokens": uncached_in,
            "cached_input_tokens": cached_in,
            "cache_hit_rate": cache_hit_rate,
            "output_tokens": output_toks,
            "thoughts_tokens": thoughts_toks,
            "thoughts_source": thoughts_source,
            "reply_tokens": reply_toks,
            "tool_use_prompt_tokens": tool_use_toks,
            "total_tokens": prompt_toks + output_toks,
            "thought_chars": t_chars,
            "reply_chars": r_chars,
            "request_bytes": _to_nonneg_int(request_bytes),
            "response_bytes": _to_nonneg_int(response_bytes),
            "duration_ms": dur_ms,
            "cost_tier": compute_cost_tier(prompt_toks),
            "pricing_tier": pricing_tier,
            "estimated_usd": est_usd,
        }
        if replaces_seq:
            row["replaces_turn_uid"] = replaces_seq

        _LAST_TURN_BY_TAB[tab_id] = {
            "mono": now_mono,
            "exact": exact,
            "usage_sig": usage_sig,
            "last_exact_sig": usage_sig if exact else last_exact_sig,
            "turn_uid": turn_uid,
            "duration_ms": dur_ms,
            "thought_chars": t_chars,
            "reply_chars": r_chars,
        }
        _append_row(row, ledger_path=ledger_path)
    return row


def record_gemini_turn_delta(
    *,
    tab_id: int,
    turn_delta: int,
    model: str = "",
    context_tokens: int = 0,
    context_text_chars: int = 0,
    last_reply_chars: int = 0,
    usage_source: str = "gemini_heartbeat_delta",
    rpc_method: str = "",
    ledger_path: Path | None = None,
) -> dict[str, Any] | None:
    """Record estimated Gemini Web turn consumption from StreamGenerate net_events or inspect/heartbeat deltas (DBG-10)."""
    delta = _to_nonneg_int(turn_delta)
    if delta <= 0:
        return None
    norm_m = str(model or "").strip()
    ml = norm_m.lower()
    if "carbon" in ml:
        norm_m = "gemini-4-carbon"
    elif "neon" in ml:
        norm_m = "gemini-4-neon"
    elif "hydrogen" in ml:
        norm_m = "gemini-4-hydrogen"
    pt_one = _to_nonneg_int(context_tokens)
    if pt_one == 0 and _to_nonneg_int(context_text_chars) > 0:
        pt_one = estimate_tokens_from_bytes(_to_nonneg_int(context_text_chars))
    pt_total = pt_one * delta
    out_est = estimate_tokens_from_bytes(_to_nonneg_int(last_reply_chars)) if _to_nonneg_int(last_reply_chars) > 0 else 0
    est_usd = estimate_cost_usd(norm_m, pt_total, 0, out_est, prompt_tokens=pt_one if pt_one > 0 else pt_total)
    eff_rpc = str(rpc_method or "").strip() or f"gemini_heartbeat_x{delta}"
    eff_src = str(usage_source or "").strip() or "gemini_heartbeat_delta"
    with _LEDGER_LOCK:
        row: dict[str, Any] = {
            "ts": _utc_now_iso(),
            "kind": "model_turn",
            "turn_uid": f"gem_{int(tab_id or 0)}_{int(time.time() * 1000)}_{_next_uid_seq()}",
            "tab_id": int(tab_id or 0),
            "site": "Gemini",
            "applet_id": "",
            "rpc_method": eff_rpc,
            "phase": "completed",
            "model": norm_m,
            "exact": False,
            "usage_source": eff_src,
            "prompt_tokens": pt_total,
            "uncached_input_tokens": pt_total,
            "cached_input_tokens": 0,
            "cache_hit_rate": 0.0,
            "output_tokens": out_est,
            "thoughts_tokens": 0,
            "thoughts_source": "bundled_in_output",
            "reply_tokens": out_est,
            "tool_use_prompt_tokens": 0,
            "total_tokens": pt_total + out_est,
            "thought_chars": 0,
            "reply_chars": _to_nonneg_int(last_reply_chars),
            "request_bytes": 0,
            "response_bytes": 0,
            "duration_ms": 0,
            "cost_tier": compute_cost_tier(pt_one),
            "estimated_usd": est_usd,
        }
        _append_row(row, ledger_path=ledger_path)
    return row


def record_api_turn(
    *,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    cached_input_tokens: int = 0,
    thoughts_tokens: int = 0,
    duration_ms: int = 0,
    channel_id: str = "openai_compat",
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    """Record one direct OpenAI-compatible API turn into the unified token ledger."""
    pt = _to_nonneg_int(prompt_tokens)
    c_in = min(pt, _to_nonneg_int(cached_input_tokens))
    u_in = max(0, pt - c_in)
    out = _to_nonneg_int(completion_tokens)
    th = _to_nonneg_int(thoughts_tokens)
    reply_toks = max(0, out - th) if out >= th else out
    if out < th:
        out = th + reply_toks
    with _LEDGER_LOCK:
        row: dict[str, Any] = {
            "ts": _utc_now_iso(),
            "kind": "model_turn",
            "turn_uid": f"api_{int(time.time() * 1000)}_{_next_uid_seq()}",
            "tab_id": 0,
            "site": channel_id,
            "applet_id": "",
            "rpc_method": "chat.completions",
            "phase": "completed",
            "model": str(model or ""),
            "exact": True,
            "usage_source": "openai_compat_api",
            "prompt_tokens": pt,
            "uncached_input_tokens": u_in,
            "cached_input_tokens": c_in,
            "cache_hit_rate": round(c_in / pt, 4) if pt > 0 else 0.0,
            "output_tokens": out,
            "thoughts_tokens": th,
            "thoughts_source": "exact_api" if th > 0 else "bundled_in_output",
            "reply_tokens": reply_toks,
            "tool_use_prompt_tokens": 0,
            "total_tokens": pt + out,
            "thought_chars": 0,
            "reply_chars": 0,
            "request_bytes": 0,
            "response_bytes": 0,
            "duration_ms": _to_nonneg_int(duration_ms),
            "cost_tier": compute_cost_tier(pt),
            "estimated_usd": estimate_cost_usd(model, u_in, c_in, out, prompt_tokens=pt),
        }
        _append_row(row, ledger_path=ledger_path)
    return row


def record_tool_call(
    *,
    tool: str,
    status: str,
    duration_ms: int,
    arg_bytes: int,
    resp_text_bytes: int,
    resp_image_count: int = 0,
    dedup_hit: bool = False,
    dedup_saved_bytes: int = 0,
    target_paths: list[str] | None = None,
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    """Record one MCP tool call's estimated output (args) & input (response) token footprint."""
    arg_toks = estimate_tokens_from_bytes(arg_bytes)
    resp_toks = estimate_tokens_from_bytes(resp_text_bytes, image_count=resp_image_count)
    saved_toks = estimate_tokens_from_bytes(dedup_saved_bytes) if dedup_hit else 0
    row: dict[str, Any] = {
        "ts": _utc_now_iso(),
        "kind": "tool_call",
        "tool": str(tool or ""),
        "status": str(status or "ok"),
        "duration_ms": _to_nonneg_int(duration_ms),
        "arg_bytes": _to_nonneg_int(arg_bytes),
        "arg_tokens_est": arg_toks,
        "resp_text_bytes": _to_nonneg_int(resp_text_bytes),
        "resp_image_count": _to_nonneg_int(resp_image_count),
        "resp_tokens_est": resp_toks,
        "dedup_hit": bool(dedup_hit),
        "dedup_saved_bytes": _to_nonneg_int(dedup_saved_bytes) if dedup_hit else 0,
        "dedup_saved_tokens_est": saved_toks,
    }
    if target_paths:
        row["target_paths"] = list(target_paths[:8])
    with _LEDGER_LOCK:
        _append_row(row, ledger_path=ledger_path)
    return row


def reset_in_memory_state() -> None:
    with _LEDGER_LOCK:
        _LAST_TURN_BY_TAB.clear()


def summarize_ledger(
    *,
    ledger_path: Path | None = None,
    since_ts: str = "",
    since_min: float | None = None,
    tab_id: int | None = None,
    recent: int = 15,
) -> dict[str, Any]:
    """Aggregate token-ledger.jsonl with per-model, per-tab, per-tool, and recent-turn views."""
    target = ledger_path or get_ledger_path()
    cutoff = str(since_ts or "").strip()
    cutoff_dt = _parse_iso_utc(cutoff) if cutoff else None
    if not cutoff and since_min is not None and not isinstance(since_min, bool):
        try:
            sm = float(since_min)
        except Exception:
            sm = 0.0
        if math.isfinite(sm) and sm > 0:
            sm = min(sm, float(MAX_SINCE_MIN))
            cutoff_dt = datetime.now(timezone.utc) - timedelta(minutes=sm)
            cutoff = cutoff_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    raw_turns: list[dict[str, Any]] = []
    tools: list[dict[str, Any]] = []
    replaced_uids: set[str] = set()

    if target.is_file():
        try:
            for line in target.read_text(encoding="utf-8", errors="ignore").splitlines():
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if not isinstance(row, dict):
                    continue
                if cutoff_dt is not None:
                    row_dt = _parse_iso_utc(str(row.get("ts") or ""))
                    if row_dt is not None:
                        if row_dt < cutoff_dt:
                            continue
                    elif cutoff and str(row.get("ts") or "") < cutoff:
                        continue
                elif cutoff and str(row.get("ts") or "") < cutoff:
                    continue
                kind = row.get("kind")
                if kind == "model_turn":
                    if tab_id is not None and int(row.get("tab_id") or 0) != int(tab_id):
                        continue
                    rep = str(row.get("replaces_turn_uid") or "").strip()
                    if rep:
                        replaced_uids.add(rep)
                    raw_turns.append(row)
                elif kind == "tool_call":
                    tools.append(row)
        except Exception:
            pass

    turns = [t for t in raw_turns if str(t.get("turn_uid") or "") not in replaced_uids]

    tot_uncached = sum(_to_nonneg_int(t.get("uncached_input_tokens")) for t in turns)
    tot_cached = sum(_to_nonneg_int(t.get("cached_input_tokens")) for t in turns)
    tot_prompt = sum(_to_nonneg_int(t.get("prompt_tokens")) for t in turns)
    tot_output = sum(_to_nonneg_int(t.get("output_tokens")) for t in turns)
    tot_thoughts = sum(_to_nonneg_int(t.get("thoughts_tokens")) for t in turns)
    tot_reply = sum(_to_nonneg_int(t.get("reply_tokens")) for t in turns)
    exact_turns = sum(1 for t in turns if t.get("exact"))
    usd_vals = [float(t["estimated_usd"]) for t in turns if isinstance(t.get("estimated_usd"), (int, float))]
    tot_usd = round(sum(usd_vals), 6)

    tot_tool_arg = sum(_to_nonneg_int(x.get("arg_tokens_est")) for x in tools)
    tot_tool_resp = sum(_to_nonneg_int(x.get("resp_tokens_est")) for x in tools)
    tot_dedup_hits = sum(1 for x in tools if x.get("dedup_hit"))
    tot_dedup_saved = sum(_to_nonneg_int(x.get("dedup_saved_tokens_est")) for x in tools)
    tot_tool_errs = sum(1 for x in tools if x.get("status") != "ok")

    by_model: dict[str, dict[str, Any]] = {}
    by_tab: dict[str, dict[str, Any]] = {}
    for t in turns:
        raw_model = str(t.get("model") or "").strip()
        mk = raw_model or "unknown"
        m_acc = by_model.setdefault(
            mk,
            {"turns": 0, "uncached_input": 0, "cached_input": 0, "output": 0, "thoughts": 0, "reply": 0, "estimated_usd": 0.0},
        )
        m_acc["turns"] += 1
        m_acc["uncached_input"] += _to_nonneg_int(t.get("uncached_input_tokens"))
        m_acc["cached_input"] += _to_nonneg_int(t.get("cached_input_tokens"))
        m_acc["output"] += _to_nonneg_int(t.get("output_tokens"))
        m_acc["thoughts"] += _to_nonneg_int(t.get("thoughts_tokens"))
        m_acc["reply"] += _to_nonneg_int(t.get("reply_tokens"))
        if isinstance(t.get("estimated_usd"), (int, float)):
            m_acc["estimated_usd"] = round(m_acc["estimated_usd"] + float(t["estimated_usd"]), 6)

        tk = str(t.get("tab_id") or 0)
        t_acc = by_tab.setdefault(
            tk,
            {
                "site": str(t.get("site") or ""),
                "model": mk,
                "turns": 0,
                "latest_prompt_tokens": 0,
                "uncached_input": 0,
                "cached_input": 0,
                "output": 0,
                "thoughts": 0,
                "reply": 0,
                "estimated_usd": 0.0,
            },
        )
        t_acc["turns"] += 1
        if raw_model:
            t_acc["model"] = raw_model
        t_acc["latest_prompt_tokens"] = _to_nonneg_int(t.get("prompt_tokens"))
        t_acc["uncached_input"] += _to_nonneg_int(t.get("uncached_input_tokens"))
        t_acc["cached_input"] += _to_nonneg_int(t.get("cached_input_tokens"))
        t_acc["output"] += _to_nonneg_int(t.get("output_tokens"))
        t_acc["thoughts"] += _to_nonneg_int(t.get("thoughts_tokens"))
        t_acc["reply"] += _to_nonneg_int(t.get("reply_tokens"))
        if isinstance(t.get("estimated_usd"), (int, float)):
            t_acc["estimated_usd"] = round(t_acc["estimated_usd"] + float(t["estimated_usd"]), 6)

    by_tool: dict[str, dict[str, Any]] = {}
    for x in tools:
        tn = str(x.get("tool") or "unknown")
        acc = by_tool.setdefault(
            tn,
            {"calls": 0, "errors": 0, "arg_tokens_est": 0, "resp_tokens_est": 0, "dedup_hits": 0, "dedup_saved_tokens_est": 0},
        )
        acc["calls"] += 1
        if x.get("status") != "ok":
            acc["errors"] += 1
        acc["arg_tokens_est"] += _to_nonneg_int(x.get("arg_tokens_est"))
        acc["resp_tokens_est"] += _to_nonneg_int(x.get("resp_tokens_est"))
        if x.get("dedup_hit"):
            acc["dedup_hits"] += 1
            acc["dedup_saved_tokens_est"] += _to_nonneg_int(x.get("dedup_saved_tokens_est"))

    recent_n = max(0, min(int(recent or 0), 100))
    recent_turns = [
        {
            "ts": t.get("ts"),
            "tab_id": t.get("tab_id"),
            "model": t.get("model"),
            "exact": t.get("exact"),
            "prompt": t.get("prompt_tokens"),
            "uncached_in": t.get("uncached_input_tokens"),
            "cached_in": t.get("cached_input_tokens"),
            "cache_hit": t.get("cache_hit_rate"),
            "output": t.get("output_tokens"),
            "thoughts": t.get("thoughts_tokens"),
            "thoughts_source": t.get("thoughts_source"),
            "reply": t.get("reply_tokens"),
            "duration_ms": t.get("duration_ms"),
            "cost_tier": t.get("cost_tier"),
            "usd": t.get("estimated_usd"),
        }
        for t in turns[-recent_n:]
    ] if recent_n else []

    return {
        "ok": True,
        "ledgerPath": str(target),
        "since": cutoff or None,
        "totals": {
            "model_turns": len(turns),
            "exact_turns": exact_turns,
            "estimated_turns": len(turns) - exact_turns,
            "uncached_input_tokens": tot_uncached,
            "cached_input_tokens": tot_cached,
            "total_prompt_tokens": tot_prompt,
            "cache_hit_rate": round(tot_cached / tot_prompt, 4) if tot_prompt > 0 else 0.0,
            "output_tokens": tot_output,
            "thoughts_tokens": tot_thoughts,
            "reply_tokens": tot_reply,
            "estimated_usd": tot_usd,
            "tool_calls": len(tools),
            "tool_errors": tot_tool_errs,
            "tool_arg_tokens_est": tot_tool_arg,
            "tool_resp_tokens_est": tot_tool_resp,
            "dedup_hits": tot_dedup_hits,
            "dedup_saved_tokens_est": tot_dedup_saved,
        },
        "byModel": by_model,
        "byTab": by_tab,
        "byTool": dict(sorted(by_tool.items(), key=lambda kv: -(kv[1]["arg_tokens_est"] + kv[1]["resp_tokens_est"]))),
        "recentTurns": recent_turns,
    }
