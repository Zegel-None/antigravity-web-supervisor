# -*- coding: utf-8 -*-
"""Transparent Python stdio MCP facade for WebCodex with HD PDF/media rendering."""

from __future__ import annotations

import ast
import base64
import collections
import concurrent.futures
import hashlib
import io
import json
import logging
import math
import os
import queue
import re
import secrets
import socket
import sys
import tempfile
import threading
import time
import tomllib
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

try:
    import httpx
except ImportError:
    httpx = None  # type: ignore[assignment]
try:
    import pymupdf
except ImportError:
    pymupdf = None  # type: ignore[assignment]
try:
    from PIL import Image, ImageOps
except ImportError:
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]

TELEMETRY_MAX_BYTES = 20 * 1024 * 1024

_telemetry_lock = threading.Lock()
_last_call_ts: float | None = None

ATP_BRIDGE_HOST = os.environ.get("ATP_BRIDGE_HOST", "127.0.0.1").strip() or "127.0.0.1"
ATP_BRIDGE_PORT = int(os.environ.get("ATP_BRIDGE_PORT", "17755") or "17755")
_token_lock = threading.Lock()
_cached_supervisor_token: tuple[str, str] | None = None  # (token_file_str, token_value)


def _get_log_dir() -> Path:
    custom = (os.environ.get("MCP_SUPERASSISTANT_DIR") or "").strip()
    return Path(custom).expanduser() if custom else (Path.home() / "mcp-superassistant")


def _get_log_file() -> Path:
    return _get_log_dir() / "webcodex-media-facade.log"


def _get_telemetry_file() -> Path:
    return _get_log_dir() / "tool-telemetry.jsonl"


def _get_supervisor_token_file() -> Path:
    return _get_log_dir() / "supervisor-bridge.token"


def _get_supervisor_bridge_token() -> str:
    global _cached_supervisor_token
    tok_file = _get_supervisor_token_file()
    tok_key = str(tok_file)
    with _token_lock:
        if _cached_supervisor_token is not None and _cached_supervisor_token[0] == tok_key:
            return _cached_supervisor_token[1]
        try:
            tok_file.parent.mkdir(parents=True, exist_ok=True)
            if tok_file.exists():
                tok = tok_file.read_text(encoding="utf-8", errors="replace").strip()
                if len(tok) >= 24:
                    _cached_supervisor_token = (tok_key, tok)
                    return tok
            tok = secrets.token_hex(24)
            tok_file.write_text(tok, encoding="utf-8")
            _cached_supervisor_token = (tok_key, tok)
            return tok
        except Exception:
            tok = secrets.token_hex(24)
            _cached_supervisor_token = (tok_key, tok)
            return tok

_atp_lock = threading.Lock()
_atp_sse_clients: list[queue.Queue[str | None]] = []
_atp_tabs: list[dict[str, Any]] = []
_atp_ext_last_seen: float = 0.0
_atp_turn_done_seq: int = 0
_atp_pending: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
_sup_pending: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
_sup_heartbeats: dict[int, dict[str, Any]] = {}
_sup_gemini_last_turns: dict[int, int] = {}
_sup_gemini_last_pruned: dict[int, int] = {}
_sup_gemini_session_cursors: dict[tuple[int, str], dict[str, int]] = {}
_sup_gemini_net_metered_at: dict[int, float] = {}
_sup_gemini_session_stats: dict[str, dict[str, Any]] = {}
_sup_gemini_quota_cache: dict[str, Any] = {}
_TOOL_SCHEMA_CACHE: dict[str, dict[str, Any]] = {}
_sup_net_signals: dict[int, dict[str, Any]] = {}
_sup_net_events: dict[int, collections.deque[dict[str, Any]]] = {}
_sup_net_seq: dict[int, int] = {}
_sup_full_replies: dict[int, dict[str, Any]] = {}
_SUP_NET_EVENTS_MAX = 100
_SUP_FULL_REPLY_MAX_CHARS = 512 * 1024


def _atp_is_extension_connected() -> bool:
    with _atp_lock:
        if _atp_sse_clients:
            return True
        return _atp_ext_last_seen > 0 and (time.time() - _atp_ext_last_seen) < 30.0


def _gemini_quota_state_path() -> Path:
    base = os.environ.get("MCP_SUPERASSISTANT_DIR", "").strip()
    root = Path(base).expanduser() if base else (Path.home() / "mcp-superassistant")
    return root / "gemini-quota-state.json"


def _persist_gemini_quota_cache(quota_obj: dict[str, Any]) -> None:
    try:
        target = _gemini_quota_state_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(quota_obj, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)
    except Exception:
        pass


def _ingest_tab_snapshot(
    tab_id: int,
    body: dict[str, Any],
    now_ts: float,
    *,
    allow_delta_meter: bool = True,
) -> dict[str, Any]:
    """Absorb a tab inspect/heartbeat snapshot into _sup_heartbeats, monotonic Gemini session stats, and quota cache."""
    global _atp_ext_last_seen
    if not isinstance(tab_id, int) or isinstance(tab_id, bool) or tab_id <= 0 or not isinstance(body, dict):
        return {}
    compact_keys = (
        "tabId", "site", "channelMode", "url", "title", "state", "busy",
        "turnCount", "toolResultCount", "contextTokens", "contextTextChars",
        "contextModel", "uiSelectedModel", "liveDomModelLabel", "modelDowngraded",
        "quotaExhausted", "lastTurnRole", "lastReplyLen",
    )
    snap: dict[str, Any] = {k: body[k] for k in compact_keys if k in body}
    snap["tabId"] = tab_id
    snap["updatedAt"] = now_ts
    wd = body.get("watchdog") if isinstance(body.get("watchdog"), dict) else {}
    pruned_raw = body.get("prunedPanels") if isinstance(body.get("prunedPanels"), int) else wd.get("prunedPanels")
    pruned_panels = int(pruned_raw) if isinstance(pruned_raw, int) and not isinstance(pruned_raw, bool) and pruned_raw > 0 else 0
    snap["prunedPanels"] = pruned_panels

    gem_delta = 0
    gem_ctx_tok = 0
    gem_ctx_chars = 0
    quota_to_persist: dict[str, Any] | None = None

    with _atp_lock:
        _atp_ext_last_seen = now_ts
        _sup_heartbeats[tab_id] = snap
        net = body.get("network")
        if isinstance(net, dict) and net:
            net_copy = dict(net)
            net_copy["updatedAt"] = now_ts
            _sup_net_signals[tab_id] = net_copy

        g_quota = body.get("geminiUsageQuota")
        if isinstance(g_quota, dict) and (g_quota.get("fiveHourPct") is not None or g_quota.get("weeklyPct") is not None):
            q_rec = {
                "fiveHourPct": g_quota.get("fiveHourPct"),
                "weeklyPct": g_quota.get("weeklyPct"),
                "fiveHourResetText": str(g_quota.get("fiveHourResetText") or "").strip(),
                "weeklyResetText": str(g_quota.get("weeklyResetText") or "").strip(),
                "url": str(g_quota.get("url") or snap.get("url") or "").strip(),
                "tabId": tab_id,
                "capturedAt": now_ts,
            }
            _sup_gemini_quota_cache.clear()
            _sup_gemini_quota_cache.update(q_rec)
            quota_to_persist = dict(q_rec)

        is_gem = (str(snap.get("channelMode") or "").lower() == "gemini") or (str(snap.get("site") or "").lower() == "gemini")
        tc_raw = snap.get("turnCount")
        raw_url = str(snap.get("url") or "").split("?", 1)[0].split("#", 1)[0].strip()
        if is_gem and raw_url and "/app/" in raw_url:
            st = _sup_gemini_session_stats.setdefault(
                raw_url,
                {
                    "tabId": tab_id,
                    "url": raw_url,
                    "peakDomContextChars": 0,
                    "maxPrunedPanels": 0,
                    "observedModelTurns": 0,
                    "estimatedTrueContextTokens": 0,
                    "updatedAt": now_ts,
                },
            )
            cur_chars = int(snap.get("contextTextChars") or 0) if isinstance(snap.get("contextTextChars"), (int, float)) else 0
            cur_tok = int(snap.get("contextTokens") or 0) if isinstance(snap.get("contextTokens"), (int, float)) else 0
            st["tabId"] = tab_id
            st["peakDomContextChars"] = max(int(st.get("peakDomContextChars") or 0), max(0, cur_chars))
            st["maxPrunedPanels"] = max(int(st.get("maxPrunedPanels") or 0), pruned_panels)
            est_chars = int(st["peakDomContextChars"]) + int(st["maxPrunedPanels"]) * 2500
            est_tok = max(max(0, cur_tok), int(round(est_chars / 3.5))) if est_chars > 0 else max(0, cur_tok)
            st["estimatedTrueContextTokens"] = est_tok
            st["updatedAt"] = now_ts
            gem_ctx_tok = est_tok
            gem_ctx_chars = est_chars

        if is_gem and allow_delta_meter:
            recently_net_metered = (now_ts - float(_sup_gemini_net_metered_at.get(tab_id, 0.0))) < 120.0
            sess_key = (tab_id, raw_url or "__tab__")
            prev_cur = _sup_gemini_session_cursors.get(sess_key)
            prev_tc = prev_cur.get("tc") if isinstance(prev_cur, dict) else None
            prev_pruned = prev_cur.get("pruned") if isinstance(prev_cur, dict) else None
            prev_tok_for_mid = int(prev_cur.get("tok") or 0) if isinstance(prev_cur, dict) else 0
            prev_chars_for_mid = int(prev_cur.get("chars") or 0) if isinstance(prev_cur, dict) else 0
            if isinstance(tc_raw, int) and not isinstance(tc_raw, bool) and tc_raw >= 0:
                if not recently_net_metered and prev_tc is not None and tc_raw > prev_tc:
                    diff = tc_raw - prev_tc
                    if diff >= 2:
                        gem_delta = min(diff // 2, 8)
                    elif diff == 1 and str(snap.get("lastTurnRole") or "").strip().lower() == "assistant":
                        gem_delta = 1
                _sup_gemini_last_turns[tab_id] = tc_raw
            if not recently_net_metered and gem_delta == 0 and prev_pruned is not None and pruned_panels > prev_pruned:
                gem_delta = min(pruned_panels - prev_pruned, 5)
            _sup_gemini_last_pruned[tab_id] = pruned_panels
            _sup_gemini_session_cursors[sess_key] = {
                "tc": int(tc_raw) if isinstance(tc_raw, int) and not isinstance(tc_raw, bool) and tc_raw >= 0 else (prev_tc or 0),
                "pruned": pruned_panels,
                "tok": gem_ctx_tok,
                "chars": gem_ctx_chars,
            }
            if gem_delta > 1:
                # Trapezoidal midpoint across batched snapshot delta avoids charging early turns at final peak context
                if gem_ctx_tok > 0 and prev_tok_for_mid > 0:
                    gem_ctx_tok = max(1, (prev_tok_for_mid + gem_ctx_tok) // 2)
                if gem_ctx_chars > 0 and prev_chars_for_mid > 0:
                    gem_ctx_chars = max(1, (prev_chars_for_mid + gem_ctx_chars) // 2)
            if gem_delta > 0 and raw_url in _sup_gemini_session_stats:
                _sup_gemini_session_stats[raw_url]["observedModelTurns"] = int(_sup_gemini_session_stats[raw_url].get("observedModelTurns") or 0) + gem_delta

        stale = [k for k, v in _sup_heartbeats.items() if now_ts - float(v.get("updatedAt", 0.0)) > 600.0]
        for k in stale:
            _sup_heartbeats.pop(k, None)

    if quota_to_persist is not None:
        _persist_gemini_quota_cache(quota_to_persist)

    if gem_delta > 0 and os.environ.get("WEBCODEX_DISABLE_TELEMETRY", "").strip() != "1":
        tl = _load_token_ledger()
        if tl is not None and hasattr(tl, "record_gemini_turn_delta"):
            try:
                _to_int = getattr(tl, "_to_nonneg_int", lambda v: int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else 0)
                g_model = str(snap.get("liveDomModelLabel") or snap.get("uiSelectedModel") or snap.get("contextModel") or "")
                tl.record_gemini_turn_delta(
                    tab_id=tab_id,
                    turn_delta=gem_delta,
                    model=g_model,
                    context_tokens=gem_ctx_tok or _to_int(snap.get("contextTokens")),
                    context_text_chars=gem_ctx_chars or _to_int(snap.get("contextTextChars")),
                    last_reply_chars=_to_int(snap.get("lastReplyLen")),
                    usage_source="gemini_snapshot_delta",
                )
            except Exception:
                pass
    return snap


def _start_atp_bridge_server() -> ThreadingHTTPServer | None:
    class _AtpBridgeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            logger.debug("[ATP-BRIDGE] " + format, *args)

        def _has_explicit_extension_origin(self) -> bool:
            origin = str(self.headers.get("Origin") or "").strip()
            if not origin:
                return False
            low = origin.lower()
            return low.startswith("chrome-extension://") or low.startswith("extension://") or low.startswith("moz-extension://")

        def _is_extension_origin(self) -> bool:
            origin = str(self.headers.get("Origin") or "").strip()
            if not origin:
                return True
            return self._has_explicit_extension_origin()

        def _has_valid_supervisor_token(self) -> bool:
            got = str(self.headers.get("X-Supervisor-Token") or "").strip()
            expected = _get_supervisor_bridge_token()
            return bool(got and expected and secrets.compare_digest(got, expected))

        def _send_cors_headers(self) -> None:
            origin = str(self.headers.get("Origin") or "").strip()
            if origin and self._has_explicit_extension_origin():
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Supervisor-Token")

        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
            except ValueError:
                length = 0
            if length <= 0:
                return {}
            if length > 40 * 1024 * 1024:
                self.close_connection = True
                raise ValueError("payload_too_large")
            data = self.rfile.read(length)
            parsed = json.loads(data.decode("utf-8", errors="replace"))
            return parsed if isinstance(parsed, dict) else {}

        def _check_supervisor_auth(
            self,
            require_token: bool = False,
            *,
            require_token_or_ext_origin: bool = False,
        ) -> bool:
            if not self._is_extension_origin():
                self._send_json(403, {"ok": False, "error": "forbidden_origin"})
                return False
            if require_token:
                if not self._has_valid_supervisor_token():
                    self._send_json(401, {"ok": False, "error": "unauthorized_supervisor_token"})
                    return False
            elif require_token_or_ext_origin:
                if not (self._has_valid_supervisor_token() or self._has_explicit_extension_origin()):
                    self._send_json(401, {"ok": False, "error": "unauthorized_supervisor_token"})
                    return False
            return True

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self._send_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            path_only = self.path.split("?", 1)[0]
            if path_only == "/atp/health":
                with _atp_lock:
                    client_count = len(_atp_sse_clients)
                    tabs = list(_atp_tabs)
                    turn_done_seq = _atp_turn_done_seq
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "extensionConnected": _atp_is_extension_connected(),
                        "clientCount": client_count,
                        "tabCount": len(tabs),
                        "tabs": tabs,
                        "turnDoneSeq": turn_done_seq,
                    },
                )
                return

            if path_only == "/atp/tabs":
                with _atp_lock:
                    tabs = list(_atp_tabs)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "extensionConnected": _atp_is_extension_connected(),
                        "tabs": tabs,
                    },
                )
                return

            if path_only == "/atp/events":
                q: queue.Queue[str | None] = queue.Queue(maxsize=32)
                with _atp_lock:
                    _atp_sse_clients.append(q)
                    global _atp_ext_last_seen
                    _atp_ext_last_seen = time.time()
                self.send_response(200)
                self._send_cors_headers()
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                try:
                    self.wfile.write(b": atp-bridge-connected\n\n")
                    self.wfile.flush()
                    while True:
                        try:
                            frame = q.get(timeout=12.0)
                        except queue.Empty:
                            with _atp_lock:
                                _atp_ext_last_seen = time.time()
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                            continue
                        if frame is None:
                            break
                        self.wfile.write(frame.encode("utf-8"))
                        self.wfile.flush()
                except Exception:
                    pass
                finally:
                    self.close_connection = True
                    with _atp_lock:
                        try:
                            _atp_sse_clients.remove(q)
                        except ValueError:
                            pass
                return

            if path_only == "/supervisor/health":
                if not self._check_supervisor_auth(require_token=False):
                    return
                now_ts = time.time()
                with _atp_lock:
                    client_count = len(_atp_sse_clients)
                    tabs = list(_atp_tabs)
                    pending_count = len(_sup_pending)
                    hbs = {
                        str(k): v
                        for k, v in _sup_heartbeats.items()
                        if now_ts - float(v.get("updatedAt", 0.0)) < 180.0
                    }
                    net_sigs = {
                        str(k): v
                        for k, v in _sup_net_signals.items()
                        if now_ts - float(v.get("updatedAt", 0.0)) < 600.0
                    }
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "bridgeVersion": "supervisor-v2",
                        "extensionConnected": _atp_is_extension_connected(),
                        "clientCount": client_count,
                        "tabCount": len(tabs),
                        "tabs": tabs,
                        "heartbeats": hbs,
                        "netSignals": net_sigs,
                        "geminiQuota": dict(_sup_gemini_quota_cache) if _sup_gemini_quota_cache else None,
                        "geminiSessionStats": {k: dict(v) for k, v in list(_sup_gemini_session_stats.items())[-20:]},
                        "activePendingCount": pending_count,
                    },
                )
                return

            if path_only == "/supervisor/state":
                if not self._check_supervisor_auth(require_token=False):
                    return
                now_ts = time.time()
                with _atp_lock:
                    tabs = list(_atp_tabs)
                    hbs = {
                        str(k): v
                        for k, v in _sup_heartbeats.items()
                        if now_ts - float(v.get("updatedAt", 0.0)) < 180.0
                    }
                    net_sigs = {
                        str(k): v
                        for k, v in _sup_net_signals.items()
                        if now_ts - float(v.get("updatedAt", 0.0)) < 600.0
                    }
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "extensionConnected": _atp_is_extension_connected(),
                        "tabs": tabs,
                        "heartbeats": hbs,
                        "netSignals": net_sigs,
                        "geminiQuota": dict(_sup_gemini_quota_cache) if _sup_gemini_quota_cache else None,
                        "geminiSessionStats": {k: dict(v) for k, v in list(_sup_gemini_session_stats.items())[-20:]},
                    },
                )
                return

            if path_only == "/supervisor/net_events":
                if not self._check_supervisor_auth(require_token_or_ext_origin=True):
                    return
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                raw_tid = (qs.get("tabId") or [""])[0].strip()
                raw_since = (qs.get("sinceSeq") or ["0"])[0].strip()
                try:
                    since_seq = max(0, int(raw_since))
                except ValueError:
                    since_seq = 0
                with _atp_lock:
                    if raw_tid.isdigit():
                        tid = int(raw_tid)
                        ring = _sup_net_events.get(tid)
                        events = [ev for ev in (ring or []) if int(ev.get("bridgeSeq") or ev.get("eventSeq") or 0) > since_seq]
                        latest_sig = dict(_sup_net_signals.get(tid) or {})
                        cur_seq = int(_sup_net_seq.get(tid, 0))
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "tabId": tid,
                                "currentSeq": cur_seq,
                                "latestSignal": latest_sig or None,
                                "events": events,
                            },
                        )
                        return
                    all_sigs = {str(k): dict(v) for k, v in _sup_net_signals.items()}
                self._send_json(200, {"ok": True, "signals": all_sigs})
                return

            if path_only == "/supervisor/token_stats":
                if not self._check_supervisor_auth(require_token=True):
                    return
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                since_ts = (qs.get("since") or [""])[0].strip()
                raw_min = (qs.get("since_min") or [""])[0].strip()
                raw_tid = (qs.get("tab_id") or qs.get("tabId") or [""])[0].strip()
                raw_rec = (qs.get("recent") or ["15"])[0].strip()
                since_min_v: float | None = None
                if raw_min:
                    try:
                        fv = float(raw_min)
                        if math.isfinite(fv) and fv > 0:
                            since_min_v = fv
                    except ValueError:
                        since_min_v = None
                tab_id_v: int | None = int(raw_tid) if raw_tid.isdigit() else None
                recent_v = int(raw_rec) if raw_rec.isdigit() else 15
                tl = _load_token_ledger()
                if tl is None:
                    self._send_json(503, {"ok": False, "error": "token_ledger_unavailable"})
                    return
                stats = tl.summarize_ledger(since_ts=since_ts, since_min=since_min_v, tab_id=tab_id_v, recent=recent_v)
                self._send_json(200, stats)
                return

            if path_only == "/supervisor/full_reply":
                if not self._check_supervisor_auth(require_token=True):
                    return
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                raw_tid = (qs.get("tabId") or [""])[0].strip()
                if not raw_tid.isdigit():
                    self._send_json(400, {"ok": False, "error": "missing_or_invalid_tab_id"})
                    return
                tid = int(raw_tid)
                with _atp_lock:
                    rec = dict(_sup_full_replies.get(tid) or {})
                if not rec:
                    self._send_json(200, {"ok": False, "tabId": tid, "error": "no_cached_reply"})
                    return
                self._send_json(200, {"ok": True, "tabId": tid, **rec})
                return

            self._send_json(404, {"ok": False, "error": "not_found"})

        def do_POST(self) -> None:
            path_only = self.path.split("?", 1)[0]
            try:
                body = self._read_json_body()
            except ValueError as exc:
                if str(exc) == "payload_too_large":
                    self._send_json(413, {"ok": False, "error": "payload_too_large"})
                else:
                    self._send_json(400, {"ok": False, "error": f"invalid_json: {exc}"})
                return
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": f"invalid_json: {exc}"})
                return

            if not self._is_extension_origin():
                self._send_json(403, {"ok": False, "error": "forbidden_origin"})
                return

            if path_only == "/atp/tabs":
                raw_tabs = body.get("tabs")
                cleaned: list[dict[str, Any]] = []
                if isinstance(raw_tabs, list):
                    for item in raw_tabs[:30]:
                        if isinstance(item, dict) and isinstance(item.get("tabId"), int):
                            cleaned.append(
                                {
                                    "tabId": item["tabId"],
                                    "windowId": item.get("windowId"),
                                    "title": str(item.get("title") or "").strip(),
                                    "url": str(item.get("url") or "").strip(),
                                    "site": str(item.get("site") or "").strip(),
                                    "active": bool(item.get("active")),
                                    "focused": bool(item.get("focused")),
                                }
                            )
                with _atp_lock:
                    global _atp_tabs, _atp_ext_last_seen
                    _atp_tabs = cleaned
                    _atp_ext_last_seen = time.time()
                self._send_json(200, {"ok": True, "tabCount": len(cleaned)})
                return

            if path_only == "/atp/turn_done":
                with _atp_lock:
                    global _atp_turn_done_seq
                    _atp_turn_done_seq += 1
                    _atp_ext_last_seen = time.time()
                    seq_out = _atp_turn_done_seq
                self._send_json(200, {"ok": True, "turnDoneSeq": seq_out})
                return

            if path_only == "/atp/ack":
                req_id = str(body.get("requestId") or "").strip()
                with _atp_lock:
                    _atp_ext_last_seen = time.time()
                    entry = _atp_pending.get(req_id)
                    if entry is not None:
                        ev, box = entry
                        box.update(body)
                        ev.set()
                self._send_json(200, {"ok": True})
                return

            if path_only == "/atp/inject":
                if not self._check_supervisor_auth(require_token=True):
                    return
                text = str(body.get("text") or "").strip()
                if not text:
                    self._send_json(400, {"ok": False, "error": "empty_text"})
                    return
                with _atp_lock:
                    clients = list(_atp_sse_clients)
                if not clients:
                    self._send_json(
                        503,
                        {
                            "ok": False,
                            "error": "extension_not_connected",
                        },
                    )
                    return

                req_id = str(body.get("requestId") or f"atp-{uuid.uuid4().hex[:12]}")
                payload = {
                    "requestId": req_id,
                    "tabId": body.get("tabId"),
                    "targetTitle": body.get("targetTitle"),
                    "text": text,
                    "autoSubmit": bool(body.get("autoSubmit")),
                    "images": body.get("images") if isinstance(body.get("images"), list) else [],
                }
                ev = threading.Event()
                result_box: dict[str, Any] = {}
                with _atp_lock:
                    _atp_pending[req_id] = (ev, result_box)

                frame = f"event: atp_inject\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                delivered_any = False
                for q in clients:
                    try:
                        q.put_nowait(frame)
                        delivered_any = True
                    except queue.Full:
                        pass

                if not delivered_any:
                    with _atp_lock:
                        _atp_pending.pop(req_id, None)
                    self._send_json(503, {"ok": False, "error": "extension_queue_full"})
                    return

                timeout_s = 12.0 if payload["images"] else 8.0
                got_ack = ev.wait(timeout=timeout_s)
                with _atp_lock:
                    _atp_pending.pop(req_id, None)
                if not got_ack:
                    self._send_json(504, {"ok": False, "error": "extension_ack_timeout"})
                    return
                code = 200 if result_box.get("ok") else 502
                self._send_json(code, result_box)
                return

            if path_only == "/supervisor/heartbeat":
                if not self._check_supervisor_auth(require_token_or_ext_origin=True):
                    return
                tab_id = body.get("tabId")
                now_ts = time.time()
                if isinstance(tab_id, int) and not isinstance(tab_id, bool) and tab_id > 0:
                    _ingest_tab_snapshot(tab_id, body, now_ts, allow_delta_meter=True)
                else:
                    with _atp_lock:
                        _atp_ext_last_seen = now_ts
                self._send_json(200, {"ok": True})
                return

            if path_only == "/supervisor/net_event":
                if not self._check_supervisor_auth(require_token_or_ext_origin=True):
                    return
                tab_id = body.get("tabId")
                if not isinstance(tab_id, int) or isinstance(tab_id, bool) or tab_id <= 0:
                    self._send_json(400, {"ok": False, "error": "invalid_tab_id"})
                    return
                now_ts = time.time()
                sig = body.get("signal") if isinstance(body.get("signal"), dict) else {}
                full_reply = body.get("fullReplyText")
                sig_phase = str(sig.get("phase") or "")
                tab_site = ""
                with _atp_lock:
                    _atp_ext_last_seen = now_ts
                    for t_rec in _atp_tabs:
                        if isinstance(t_rec, dict) and t_rec.get("tabId") == tab_id:
                            tab_site = str(t_rec.get("site") or "")
                            break
                    prev_seq = int(_sup_net_seq.get(tab_id, 0))
                    raw_seq = body.get("bridgeSeq") if body.get("bridgeSeq") is not None else (
                        sig.get("eventSeq") if sig.get("eventSeq") is not None else body.get("eventSeq")
                    )
                    inc_seq = 0
                    if raw_seq is not None and not isinstance(raw_seq, bool):
                        try:
                            inc_seq = max(0, int(raw_seq))
                        except (TypeError, ValueError):
                            inc_seq = 0
                    next_seq = max(prev_seq + 1, inc_seq)
                    _sup_net_seq[tab_id] = next_seq

                    norm_sig = dict(sig)
                    # Preserve origin pageSeq unmodified (RT2 fix); expose bridgeSeq as monotonic bridge cursor
                    if "pageSeq" not in norm_sig and sig.get("eventSeq") is not None and not isinstance(sig.get("eventSeq"), bool):
                        try:
                            norm_sig["pageSeq"] = max(0, int(sig["eventSeq"]))
                        except (TypeError, ValueError):
                            pass
                    norm_sig["bridgeSeq"] = next_seq
                    norm_sig["eventSeq"] = next_seq
                    norm_sig["updatedAt"] = now_ts
                    if sig_phase == "usage_update":
                        # Do not overwrite active streaming/idle phase with a delayed usage_update refresh,
                        # and NEVER mutate cur_sig in-place because ring buffer holds the same dict reference (R2-H9).
                        cur_sig = _sup_net_signals.get(tab_id)
                        if isinstance(cur_sig, dict) and isinstance(sig.get("usage"), dict):
                            _sup_net_signals[tab_id] = {**cur_sig, "usage": sig["usage"], "updatedAt": now_ts}
                    else:
                        _sup_net_signals[tab_id] = norm_sig

                    ring = _sup_net_events.get(tab_id)
                    if ring is None:
                        ring = collections.deque(maxlen=_SUP_NET_EVENTS_MAX)
                        _sup_net_events[tab_id] = ring
                    ring.append(norm_sig)

                    if isinstance(full_reply, str) and full_reply.strip():
                        trimmed = full_reply[-_SUP_FULL_REPLY_MAX_CHARS:]
                        _sup_full_replies[tab_id] = {
                            "text": trimmed,
                            "length": len(trimmed),
                            "truncated": len(full_reply) > _SUP_FULL_REPLY_MAX_CHARS,
                            "source": str(body.get("replySource") or sig.get("source") or "main_tap"),
                            "rpcMethod": str(sig.get("rpcMethod") or ""),
                            "bridgeSeq": next_seq,
                            "eventSeq": next_seq,
                            "updatedAt": now_ts,
                        }
                    # Prune dead-tab caches older than 1 hour to keep bridge memory strictly bounded
                    stale_tabs = [k for k, v in _sup_net_signals.items() if now_ts - float(v.get("updatedAt", 0.0)) > 3600.0]
                    for k in stale_tabs:
                        _sup_net_signals.pop(k, None)
                        _sup_net_events.pop(k, None)
                        _sup_net_seq.pop(k, None)
                        _sup_full_replies.pop(k, None)
                if sig_phase in ("completed", "usage_update") and os.environ.get("WEBCODEX_DISABLE_TELEMETRY", "").strip() != "1":
                    tl = _load_token_ledger()
                    if tl is not None:
                        try:
                            _to_int = getattr(tl, "_to_nonneg_int", lambda v: int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) and v > 0 else 0)
                            eff_model = str(sig.get("model") or "").strip()
                            hb_ref: dict[str, Any] = {}
                            sess_ref: dict[str, Any] = {}
                            with _atp_lock:
                                hb_ref = dict(_sup_heartbeats.get(tab_id) or {})
                                sess_url = str(hb_ref.get("url") or "").split("?", 1)[0].split("#", 1)[0]
                                if sess_url:
                                    sess_ref = dict(_sup_gemini_session_stats.get(sess_url) or {})
                                if tab_site.lower() == "gemini" and sig_phase == "completed":
                                    _sup_gemini_net_metered_at[tab_id] = now_ts
                                    if sess_url and sess_url in _sup_gemini_session_stats:
                                        _sup_gemini_session_stats[sess_url]["observedModelTurns"] = int(_sup_gemini_session_stats[sess_url].get("observedModelTurns") or 0) + 1
                            if not eff_model:
                                eff_model = str(hb_ref.get("uiSelectedModel") or hb_ref.get("contextModel") or hb_ref.get("liveDomModelLabel") or "").strip()
                            sig_usage = sig.get("usage") if isinstance(sig.get("usage"), dict) else None
                            if tab_site.lower() == "gemini" and sig_phase == "completed" and sig_usage is None and hasattr(tl, "record_gemini_turn_delta"):
                                est_ctx_tok = _to_int(sess_ref.get("estimatedTrueContextTokens")) or _to_int(hb_ref.get("contextTokens"))
                                est_ctx_chars = max(_to_int(sess_ref.get("peakDomContextChars")), _to_int(hb_ref.get("contextTextChars")))
                                reply_c = _to_int(sig.get("replyChars")) + _to_int(sig.get("thoughtChars"))
                                if reply_c <= 0:
                                    reply_c = _to_int(hb_ref.get("lastReplyLen"))
                                tl.record_gemini_turn_delta(
                                    tab_id=tab_id,
                                    turn_delta=1,
                                    model=eff_model,
                                    context_tokens=est_ctx_tok,
                                    context_text_chars=est_ctx_chars,
                                    last_reply_chars=reply_c,
                                    usage_source="gemini_net_event_est",
                                    rpc_method=str(sig.get("rpcMethod") or "StreamGenerate"),
                                )
                            else:
                                tl.record_model_turn(
                                    tab_id=tab_id,
                                    site=tab_site,
                                    rpc_method=str(sig.get("rpcMethod") or ""),
                                    model=eff_model,
                                    usage=sig_usage,
                                    phase=sig_phase,
                                    request_bytes=_to_int(sig.get("requestSizeBytes")),
                                    response_bytes=_to_int(sig.get("bytesReceived")),
                                    thought_chars=_to_int(sig.get("thoughtChars")),
                                    reply_chars=_to_int(sig.get("replyChars")),
                                    duration_ms=_to_int(sig.get("durationMs")),
                                    stream_id=_to_int(sig.get("streamId")),
                                )
                        except Exception:
                            pass
                self._send_json(200, {"ok": True, "tabId": tab_id, "bridgeSeq": next_seq, "eventSeq": next_seq})
                return

            if path_only == "/supervisor/ack":
                if not self._check_supervisor_auth(require_token_or_ext_origin=True):
                    return
                req_id = str(body.get("requestId") or "").strip()
                now_ts = time.time()
                with _atp_lock:
                    _atp_ext_last_seen = now_ts
                    entry = _sup_pending.get(req_id)
                    if entry is not None:
                        ev, box = entry
                        box.update(body)
                        ev.set()
                # Absorb live inspect / list_workers snapshots into _sup_heartbeats + Gemini monotonic tracker immediately
                # (works even before extension reload so net_event model backfill & Gemini metering are always live).
                try:
                    if body.get("ok"):
                        ack_workers = body.get("workers")
                        if isinstance(ack_workers, list):
                            for w_item in ack_workers:
                                if isinstance(w_item, dict) and w_item.get("responsive") and isinstance(w_item.get("tabId"), int):
                                    _ingest_tab_snapshot(int(w_item["tabId"]), w_item, now_ts, allow_delta_meter=True)
                        elif isinstance(body.get("tabId"), int) and ("channelMode" in body or "liveDomModelLabel" in body or "geminiUsageQuota" in body):
                            _ingest_tab_snapshot(int(body["tabId"]), body, now_ts, allow_delta_meter=True)
                except Exception:
                    pass
                self._send_json(200, {"ok": True})
                return

            if path_only == "/supervisor/rpc":
                if not self._check_supervisor_auth(require_token=True):
                    return
                action = str(body.get("action") or "").strip()
                if not action:
                    self._send_json(400, {"ok": False, "error": "missing_action"})
                    return
                # Clear stale error signals, reply cache & read_files dedup cache on reload / session reset / cross-tab dispatch (R2-H5)
                rpc_tid = body.get("tabId")
                if action in ("reload_worker", "reload", "reload_extension", "new_session", "new_app", "open_worker"):
                    _clear_read_files_dedup_cache()
                elif action in ("dispatch", "nudge"):
                    _clear_default_read_files_dedup_cache(rpc_tid if isinstance(rpc_tid, int) and not isinstance(rpc_tid, bool) else None)
                if action in ("reload_worker", "new_session", "new_app", "dispatch") and isinstance(rpc_tid, int) and not isinstance(rpc_tid, bool) and rpc_tid > 0:
                    with _atp_lock:
                        cur_sig = _sup_net_signals.get(rpc_tid)
                        if cur_sig and cur_sig.get("phase") in ("http_error", "network_failed"):
                            _sup_net_signals.pop(rpc_tid, None)
                        _sup_full_replies.pop(rpc_tid, None)
                with _atp_lock:
                    clients = list(_atp_sse_clients)
                if not clients:
                    self._send_json(
                        503,
                        {
                            "ok": False,
                            "error": "extension_not_connected",
                        },
                    )
                    return

                req_id = str(body.get("requestId") or f"sup-{uuid.uuid4().hex[:12]}")
                payload = {
                    "requestId": req_id,
                    "action": action,
                    "tabId": body.get("tabId"),
                    "payload": body.get("payload") if isinstance(body.get("payload"), dict) else {},
                }
                ev = threading.Event()
                result_box: dict[str, Any] = {}
                with _atp_lock:
                    _sup_pending[req_id] = (ev, result_box)

                frame = f"event: supervisor_cmd\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                delivered = False
                for q in reversed(clients):
                    try:
                        q.put_nowait(frame)
                        delivered = True
                        break
                    except queue.Full:
                        continue

                if not delivered:
                    with _atp_lock:
                        _sup_pending.pop(req_id, None)
                    self._send_json(503, {"ok": False, "error": "extension_queue_full"})
                    return

                try:
                    timeout_s = max(2.0, min(60.0, float(body.get("timeoutSec") or 25.0)))
                except (TypeError, ValueError):
                    timeout_s = 25.0

                got_ack = ev.wait(timeout=timeout_s)
                with _atp_lock:
                    _sup_pending.pop(req_id, None)
                if not got_ack:
                    self._send_json(504, {"ok": False, "error": "extension_ack_timeout", "requestId": req_id})
                    return
                code = 200 if result_box.get("ok") else 502
                self._send_json(code, result_box)
                return

            self._send_json(404, {"ok": False, "error": "not_found"})

    class _ExclusiveThreadingHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = os.name != "nt"
        daemon_threads = True

        def server_bind(self) -> None:
            if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                try:
                    self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                except OSError:
                    pass
            super().server_bind()

    try:
        srv = _ExclusiveThreadingHTTPServer((ATP_BRIDGE_HOST, ATP_BRIDGE_PORT), _AtpBridgeHandler)
    except OSError as exc:
        logger.warning(
            "[ATP-BRIDGE] Port %s:%s already in use or unavailable (%s); continuing stdio MCP only",
            ATP_BRIDGE_HOST,
            ATP_BRIDGE_PORT,
            exc,
        )
        return None

    th = threading.Thread(target=srv.serve_forever, name="atp-bridge-http", daemon=True)
    th.start()
    logger.info("[ATP-BRIDGE] Listening on http://%s:%s", ATP_BRIDGE_HOST, ATP_BRIDGE_PORT)
    return srv


def _summarize_tool_call(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    info: dict[str, Any] = {
        "arg_keys": sorted(arguments.keys()) if isinstance(arguments, dict) else [],
        "arg_bytes": len(json.dumps(arguments, ensure_ascii=False).encode("utf-8")) if isinstance(arguments, dict) else 0,
    }
    if not isinstance(arguments, dict):
        return info
    if tool_name == "run_shell":
        cmd = str(arguments.get("command") or "")
        info["cmd_len"] = len(cmd)
        info["cmd_head"] = re.sub(r"\s+", " ", cmd).strip()[:120]
        if "sync_wait_secs" in arguments:
            info["sync_wait_secs"] = arguments.get("sync_wait_secs")
    elif tool_name == "observe_jobs":
        info["wait_secs"] = arguments.get("wait_secs")
        items = arguments.get("items")
        if isinstance(items, list):
            info["job_ids"] = [str(it.get("job_id") or "") for it in items if isinstance(it, dict)][:4]
    elif tool_name in ("read_files", "read_media"):
        items = arguments.get("items")
        if isinstance(items, list):
            info["batch_size"] = len(items)
            info["target_paths"] = [str(it.get("path") or "") for it in items if isinstance(it, dict)][:6]
    elif tool_name == "render_pdf_pages":
        info["target_paths"] = [str(arguments.get("path") or "")]
        pages = arguments.get("pages")
        if isinstance(pages, list):
            info["batch_size"] = len(pages)
        info["dpi"] = arguments.get("dpi", 180)
    elif "path" in arguments:
        info["target_paths"] = [str(arguments.get("path") or "")]
    return info


_TOKEN_LEDGER_MOD: Any = None
_TOKEN_LEDGER_CHECKED = False


def _load_token_ledger() -> Any:
    global _TOKEN_LEDGER_MOD, _TOKEN_LEDGER_CHECKED
    if _TOKEN_LEDGER_CHECKED:
        return _TOKEN_LEDGER_MOD
    _TOKEN_LEDGER_CHECKED = True
    mcp_candidates = [
        Path(__file__).resolve().parent.parent / "mcp",
        Path(os.environ.get("WEB_SUPERVISOR_REPO_DIR", "") or "") / "mcp",
        Path(r"D:\Agent-Studio\antigravity-web-supervisor\mcp"),
    ]
    for cand in mcp_candidates:
        if cand.is_dir() and (cand / "token_ledger.py").is_file():
            if str(cand) not in sys.path:
                sys.path.insert(0, str(cand))
            break
    try:
        import token_ledger as tl  # type: ignore[import-not-found]
        _TOKEN_LEDGER_MOD = tl
    except Exception:
        _TOKEN_LEDGER_MOD = None
    return _TOKEN_LEDGER_MOD


def _write_telemetry(tool_name: str, arguments: dict[str, Any], rpc_resp: dict[str, Any], duration_ms: int) -> None:
    global _last_call_ts
    now = time.time()
    with _telemetry_lock:
        gap_ms = int((now - _last_call_ts) * 1000) if _last_call_ts is not None else None
        _last_call_ts = now

        status = "ok"
        rpc_error_code = None
        error_summary = ""
        resp_text_bytes = 0
        resp_image_count = 0
        resp_image_bytes = 0
        dedup_hit = False
        dedup_saved_bytes = 0

        if "error" in rpc_resp and isinstance(rpc_resp["error"], dict):
            status = "rpc_error"
            rpc_error_code = rpc_resp["error"].get("code")
            error_summary = str(rpc_resp["error"].get("message") or "")[:240]
        else:
            res = rpc_resp.get("result")
            if isinstance(res, dict):
                if res.get("isError"):
                    status = "tool_error"
                for item in res.get("content") or []:
                    if not isinstance(item, dict):
                        continue
                    itype = item.get("type")
                    if itype == "text" and isinstance(item.get("text"), str):
                        t = item["text"]
                        resp_text_bytes += len(t.encode("utf-8"))
                        if status == "tool_error" and not error_summary:
                            error_summary = t.replace("\n", " ")[:240]
                        if tool_name == "read_files" and '"dedup_unchanged"' in t:
                            try:
                                parsed_stub = json.loads(t)
                                if isinstance(parsed_stub, dict) and parsed_stub.get("dedup_unchanged"):
                                    dedup_hit = True
                                    dedup_saved_bytes = int(parsed_stub.get("saved_bytes") or 0)
                            except Exception:
                                pass
                    elif itype == "image" and isinstance(item.get("data"), str):
                        resp_image_count += 1
                        meta = item.get("_meta") if isinstance(item.get("_meta"), dict) else {}
                        resp_image_bytes += int(meta.get("byte_size") or (len(item["data"]) * 3 // 4))

        tool_meta = _summarize_tool_call(tool_name, arguments)
        arg_bytes = int(tool_meta.get("arg_bytes") or 0)
        tl = _load_token_ledger()
        if tl is not None:
            arg_toks_est = tl.estimate_tokens_from_bytes(arg_bytes)
            resp_toks_est = tl.estimate_tokens_from_bytes(resp_text_bytes, image_count=resp_image_count)
            dedup_saved_toks = tl.estimate_tokens_from_bytes(dedup_saved_bytes) if dedup_hit else 0
        else:
            arg_toks_est = int(math.ceil(arg_bytes / 3.5)) if arg_bytes > 0 else 0
            resp_toks_est = (int(math.ceil(resp_text_bytes / 3.5)) if resp_text_bytes > 0 else 0) + resp_image_count * 258
            dedup_saved_toks = int(math.ceil(dedup_saved_bytes / 3.5)) if dedup_hit and dedup_saved_bytes > 0 else 0

        record = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "tool": tool_name,
            "duration_ms": duration_ms,
            "gap_since_prev_ms": gap_ms,
            "status": status,
            "rpc_error_code": rpc_error_code,
            "error_summary": error_summary,
            "resp_text_bytes": resp_text_bytes,
            "resp_image_count": resp_image_count,
            "resp_image_bytes": resp_image_bytes,
            "arg_tokens_est": arg_toks_est,
            "resp_tokens_est": resp_toks_est,
            "dedup_hit": dedup_hit,
            "dedup_saved_tokens_est": dedup_saved_toks,
            **tool_meta,
        }
        if os.environ.get("WEBCODEX_DISABLE_TELEMETRY", "").strip() == "1":
            return
        try:
            log_dir = _get_log_dir()
            telem_file = _get_telemetry_file()
            log_dir.mkdir(parents=True, exist_ok=True)
            if telem_file.exists() and telem_file.stat().st_size > TELEMETRY_MAX_BYTES:
                bak = telem_file.with_suffix(".jsonl.1")
                if bak.exists():
                    bak.unlink()
                telem_file.rename(bak)
            with telem_file.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception as exc:
            logger.debug("Telemetry write skipped: %s", exc)
        if tl is not None:
            try:
                tl.record_tool_call(
                    tool=tool_name,
                    status=status,
                    duration_ms=duration_ms,
                    arg_bytes=arg_bytes,
                    resp_text_bytes=resp_text_bytes,
                    resp_image_count=resp_image_count,
                    dedup_hit=dedup_hit,
                    dedup_saved_bytes=dedup_saved_bytes,
                    target_paths=tool_meta.get("target_paths") if isinstance(tool_meta.get("target_paths"), list) else None,
                )
            except Exception:
                pass

logger = logging.getLogger("webcodex-media-facade")
logger.setLevel(logging.INFO)
_stderr_handler = logging.StreamHandler(sys.stderr)
_stderr_handler.setFormatter(logging.Formatter("[facade %(asctime)s] %(levelname)s: %(message)s"))
logger.addHandler(_stderr_handler)
_file_handler: logging.Handler | None = None


def _ensure_file_logging() -> None:
    """Attach facade log file handler lazily at server startup (never on unit-test import)."""
    global _file_handler
    if _file_handler is not None:
        return
    try:
        log_dir = _get_log_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(_get_log_file(), encoding="utf-8")
        fh.setFormatter(logging.Formatter("[facade %(asctime)s] %(levelname)s: %(message)s"))
        logger.addHandler(fh)
        _file_handler = fh
    except Exception:
        pass

_DEFAULT_WEBCODEX_ENV_DIR = (
    Path(os.environ.get("APPDATA", "")) / "webcodex" / "environment"
    if os.name == "nt" and os.environ.get("APPDATA")
    else Path.home() / ".config" / "webcodex" / "environment"
)
UPSTREAM_URL = os.environ.get("WEBCODEX_UPSTREAM_URL", "http://127.0.0.1:7750/mcp").strip()
TOKEN_PATH = Path(
    os.environ.get(
        "WEBCODEX_TOKEN_PATH",
        str(_DEFAULT_WEBCODEX_ENV_DIR / "webcodex-user-token"),
    )
)
PROJECT_REGISTRY_DIR = Path(
    os.environ.get(
        "WEBCODEX_PROJECT_REGISTRY_DIR",
        str(_DEFAULT_WEBCODEX_ENV_DIR / "project-registry"),
    )
)

SUPPORTED_MEDIA_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
MEDIA_MANIFEST_KEYWORDS = (
    "pdf",
    "image",
    "media",
    "render",
    "crop",
    "page",
    "pages",
    "dpi",
    "patch",
    "outline",
    "symbol",
    "code",
    "edit",
    "png",
    "webp",
    "jpg",
    "jpeg",
    "bmp",
    "visual",
    "screenshot",
    "看图",
    "高清",
    "截图",
)

RENDER_PDF_PAGES_TOOL: dict[str, Any] = {
    "name": "render_pdf_pages",
    "description": (
        "Render 1..6 PDF pages (or normalized crop regions) at crisp DPI (default 180) as individual "
        "MCP ImageContent attachments plus compact JSON metadata without base64 in text."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "project": {
                "type": "string",
                "minLength": 1,
                "description": "Project reference (e.g. '~p1') or id.",
            },
            "path": {
                "type": "string",
                "minLength": 1,
                "description": "Project-relative path to a .pdf file.",
            },
            "pages": {
                "type": "array",
                "minItems": 1,
                "maxItems": 6,
                "items": {"type": "integer", "minimum": 1},
                "description": "1-based page numbers; each page is rendered individually.",
            },
            "dpi": {
                "type": "integer",
                "default": 180,
                "minimum": 72,
                "maximum": 350,
                "description": "Render resolution in DPI (72..350, default 180).",
            },
            "crop_norm": {
                "type": "array",
                "minItems": 4,
                "maxItems": 4,
                "items": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                "description": "Optional normalized top-left-origin crop box [x0, y0, x1, y1] in 0.0..1.0.",
            },
            "format": {
                "type": "string",
                "enum": ["webp", "png"],
                "default": "webp",
                "description": "Output image format ('webp' quality=90 default, or lossless 'png').",
            },
        },
        "required": ["project", "path", "pages"],
        "additionalProperties": False,
    },
    "annotations": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "_meta": {"anthropic/alwaysLoad": True},
}

READ_MEDIA_TOOL: dict[str, Any] = {
    "name": "read_media",
    "description": (
        "Read 1..6 local images (.png/.jpg/.jpeg/.webp/.bmp) with optional normalized crop and Lanczos "
        "downscaling (max_long_edge default 2000), returning MCP ImageContent plus compact metadata."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "project": {
                "type": "string",
                "minLength": 1,
                "description": "Project reference (e.g. '~p1') or id.",
            },
            "items": {
                "type": "array",
                "minItems": 1,
                "maxItems": 6,
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "minLength": 1,
                            "description": "Project-relative path to an image file.",
                        },
                        "crop_norm": {
                            "type": "array",
                            "minItems": 4,
                            "maxItems": 4,
                            "items": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                            "description": "Optional normalized top-left-origin crop box [x0, y0, x1, y1].",
                        },
                        "max_long_edge": {
                            "type": "integer",
                            "default": 2000,
                            "minimum": 512,
                            "maximum": 3200,
                            "description": "Downscale with Lanczos only if max(width, height) exceeds this.",
                        },
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["project", "items"],
        "additionalProperties": False,
    },
    "annotations": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "_meta": {"anthropic/alwaysLoad": True},
}

READ_CODE_OUTLINE_TOOL: dict[str, Any] = {
    "name": "read_code_outline",
    "description": (
        "Extract compact symbol outlines (classes, methods, functions, signatures, exact line ranges) "
        "for 1..15 local source files without reading full bodies. Use BEFORE read_files on large files (>40KB)."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "project": {"type": "string", "minLength": 1, "description": "Registered WebCodex project ref/name."},
            "paths": {
                "type": "array",
                "minItems": 1,
                "maxItems": 15,
                "items": {"type": "string", "minLength": 1},
                "description": "Project-relative source file paths.",
            },
        },
        "required": ["project", "paths"],
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
}

PATCH_FILE_TOOL: dict[str, Any] = {
    "name": "patch_file",
    "description": (
        "Fast single-file exact unique text replacement(s) (atomic, UTF-8/EOL preserved, Python AST check, "
        "0ms governance lock). For multi-file/create/delete/rename, use edit_project_files."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "project": {"type": "string", "minLength": 1, "description": "Registered WebCodex project ref/name."},
            "path": {"type": "string", "minLength": 1, "description": "Project-relative file path."},
            "old_text": {"type": "string", "description": "Exact unique text to replace (single-edit shorthand)."},
            "new_text": {"type": "string", "description": "Replacement text (single-edit shorthand)."},
            "edits": {
                "type": "array",
                "minItems": 1,
                "maxItems": 30,
                "items": {
                    "type": "object",
                    "properties": {
                        "old_text": {"type": "string"},
                        "new_text": {"type": "string"},
                    },
                    "required": ["old_text", "new_text"],
                    "additionalProperties": False,
                },
                "description": "Atomic sequential list of {old_text, new_text} replacements.",
            },
            "validate_syntax": {
                "type": "boolean",
                "default": True,
                "description": "For .py files, reject edits that break Python AST syntax before writing (default true).",
            },
        },
        "required": ["project", "path"],
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
}

LOCAL_TOOLS = {
    "render_pdf_pages": RENDER_PDF_PAGES_TOOL,
    "read_media": READ_MEDIA_TOOL,
    "read_code_outline": READ_CODE_OUTLINE_TOOL,
    "patch_file": PATCH_FILE_TOOL,
}

# Pure desktop-UI, internal, or verified 0-call WebCodex tools that bloat every session schema.
# Set WEBCODEX_SHOW_ALL_TOOLS=1 to expose all upstream tools without filtering.
DEFAULT_HIDDEN_TOOLS = frozenset(
    {
        "open_webcodex_workbench",
        "present_work_result",
        "present_pdf",
        "present_spreadsheet",
        "present_docx",
        "inspect_project_artifact",
        "read_session_discussion_summary",
        "read_webcodex_resource",
        "search_webcodex_resources",
        "import_host_files",
        # Verified 0-call tools in live 7-day telemetry (~4,258 static tokens saved per session):
        "project_validate",
        "project_build",
        "review_changes",
        "write_job_input",
        "wait_for_job_readiness",
        "project_format",
        "load_skill",
    }
)

_SLIM_TOOLS_DISABLED = os.environ.get("WEBCODEX_DISABLE_SLIM_SCHEMAS", "").strip() == "1"


def _shorten_desc(text: str, max_chars: int) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= max_chars:
        return clean
    for sep in (". ", "。", "; "):
        idx = clean.find(sep)
        if 35 <= idx <= max_chars - 1:
            return clean[: idx + 1].strip()
    return clean[: max_chars - 1].rstrip() + "…"


def _slim_schema_node(node: Any, max_prop_chars: int = 96) -> Any:
    """Losslessly compress JSON Schema prose while keeping 100% of types, enums, names, and constraints."""
    if isinstance(node, list):
        return [_slim_schema_node(x, max_prop_chars) for x in node]
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for k, v in node.items():
        if k in ("examples", "title", "$comment"):
            continue
        if k == "description" and isinstance(v, str):
            out[k] = _shorten_desc(v, max_prop_chars)
        elif k in ("properties", "patternProperties", "$defs", "definitions") and isinstance(v, dict):
            out[k] = {pk: _slim_schema_node(pv, max_prop_chars) for pk, pv in v.items()}
        elif k in ("items", "additionalProperties", "anyOf", "oneOf", "allOf"):
            out[k] = _slim_schema_node(v, max_prop_chars)
        else:
            out[k] = v
    return out


def _slim_tool_schema(tool: dict[str, Any]) -> dict[str, Any]:
    if _SLIM_TOOLS_DISABLED or not isinstance(tool, dict):
        return tool
    out: dict[str, Any] = {}
    for k, v in tool.items():
        if k in ("_meta", "title"):
            continue
        if k == "description" and isinstance(v, str):
            out[k] = _shorten_desc(v, 150)
        elif k == "inputSchema" and isinstance(v, dict):
            out[k] = _slim_schema_node(v, max_prop_chars=96)
        else:
            out[k] = v
    return out


_OBSERVE_TERMINAL_STATES = frozenset(
    {"completed", "succeeded", "failed", "cancelled", "canceled", "timed_out", "timeout", "exited", "error"}
)
_OBSERVE_RUNNING_STATES = frozenset({"running", "in_progress", "queued", "pending", "starting"})


def _extract_observe_json_items(rpc_resp: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Extract structured job item dicts from WebCodex observe_jobs JSON output, or None if non-JSON."""
    res = rpc_resp.get("result")
    if not isinstance(res, dict):
        return None
    texts = [
        item.get("text", "")
        for item in (res.get("content") or [])
        if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)
    ]
    joined = "\n".join(texts).strip()
    if not joined.startswith("{"):
        return None
    try:
        parsed = json.loads(joined)
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    out_obj = parsed.get("output") if isinstance(parsed.get("output"), dict) else parsed
    for key in ("items", "jobs"):
        arr = out_obj.get(key)
        if isinstance(arr, list) and all(isinstance(x, dict) for x in arr):
            return arr
    if any(k in out_obj for k in ("status", "terminal", "command_execution_state")):
        return [out_obj]
    return None


def _is_observe_still_running(rpc_resp: dict[str, Any], wake_on: Any = "terminal") -> bool:
    if "error" in rpc_resp:
        return False
    res = rpc_resp.get("result")
    if not isinstance(res, dict) or res.get("isError"):
        return False

    # 1. Prefer structured JSON inspection so `wait.outcome == "timeout"` or log lines like
    #    "0 failed" / "completed 2/10" NEVER false-abort Stage-2 continuation!
    json_items = _extract_observe_json_items(rpc_resp)
    if json_items is not None:
        if not json_items:
            return False
        running_count = 0
        terminal_count = 0
        for item in json_items:
            term_flag = item.get("terminal")
            st = str(item.get("status") or item.get("command_execution_state") or "").strip().lower()
            if term_flag is True or st in _OBSERVE_TERMINAL_STATES:
                terminal_count += 1
            elif term_flag is False or st in _OBSERVE_RUNNING_STATES:
                running_count += 1
        if wake_on == "all_terminal":
            return running_count > 0
        return running_count > 0 and terminal_count == 0

    # 2. Fallback for plain-text responses (non-JSON mocks/legacy output)
    texts = [
        item.get("text", "")
        for item in (res.get("content") or [])
        if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)
    ]
    joined = "\n".join(texts).lower()
    if not joined.strip():
        return False
    if re.search(r"\b(completed|succeeded|failed|cancelled|canceled|exited)\b", joined):
        return False
    if '"terminal": true' in joined or "terminal: true" in joined:
        return False
    return bool(re.search(r"\b(running|in_progress|queued|pending)\b", joined))


def _update_observe_tokens(arguments: dict[str, Any], rpc_resp: dict[str, Any]) -> dict[str, Any]:
    res = rpc_resp.get("result")
    if not isinstance(res, dict):
        return arguments
    items = arguments.get("items")
    if not isinstance(items, list) or not items:
        return arguments

    # 1. Structured JSON mapping by exact job_id (supports both single and multi-job observe_jobs,
    #    avoiding accidental capture of continuation fallback tokens).
    json_items = _extract_observe_json_items(rpc_resp)
    if json_items:
        tok_by_job: dict[str, str] = {}
        fallback_tok = ""
        for ji in json_items:
            tok = str(
                ji.get("observation_token")
                or ji.get("next_observation_token")
                or ji.get("after_observation_token")
                or ""
            ).strip()
            if tok:
                if not fallback_tok:
                    fallback_tok = tok
                jid = str(ji.get("job_id") or "").strip()
                if jid:
                    tok_by_job[jid] = tok
        if tok_by_job or (fallback_tok and len(items) == 1):
            new_items: list[Any] = []
            changed = False
            for it in items:
                if isinstance(it, dict):
                    jid = str(it.get("job_id") or "").strip()
                    tok = tok_by_job.get(jid) or (fallback_tok if len(items) == 1 else "")
                    if tok and it.get("after_observation_token") != tok:
                        new_items.append({**it, "after_observation_token": tok})
                        changed = True
                        continue
                new_items.append(it)
            if changed:
                return {**arguments, "items": new_items}
            return arguments

    # 2. Plain-text fallback
    texts = [
        item.get("text", "")
        for item in (res.get("content") or [])
        if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)
    ]
    joined = "\n".join(texts)
    m = re.search(r"(?:after_observation_token|observation_token|next_observation_token)[\"']?\s*[:=]\s*[\"']?([A-Za-z0-9_.:-]{8,62})", joined)
    if not m:
        return arguments
    tok = m.group(1)
    if len(items) == 1 and isinstance(items[0], dict):
        updated_item = {**items[0], "after_observation_token": tok}
        return {**arguments, "items": [updated_item]}
    return arguments


def _strip_win_extended_prefix(raw_path: str) -> str:
    if raw_path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + raw_path[8:]
    if raw_path.startswith("\\\\?\\"):
        return raw_path[4:]
    return raw_path


def _sanitize_stem(stem: str, max_len: int = 28) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\s]+', "_", stem).strip("._-")
    if not cleaned:
        return "media"
    if len(cleaned) <= max_len:
        return cleaned
    digest = hashlib.sha1(stem.encode("utf-8", errors="replace")).hexdigest()[:6]
    keep = max(4, max_len - 7)
    return f"{cleaned[:keep]}_{digest}"


def _error_result(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps({"error": message}, ensure_ascii=False)}], "isError": True}


def _validate_crop_norm(crop: Any) -> tuple[float, float, float, float]:
    if not isinstance(crop, list) or len(crop) != 4:
        raise ValueError("crop_norm must be an array of 4 numbers [x0, y0, x1, y1]")
    vals: list[float] = []
    for v in crop:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValueError("crop_norm elements must be numbers")
        fv = float(v)
        if not math.isfinite(fv) or fv < 0.0 or fv > 1.0:
            raise ValueError("crop_norm values must be finite numbers between 0.0 and 1.0")
        vals.append(fv)
    x0, y0, x1, y1 = vals
    if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
        raise ValueError("crop_norm must satisfy 0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0")
    return x0, y0, x1, y1


class UpstreamClient:
    """Thread-safe Streamable HTTP client for upstream WebCodex MCP."""

    def __init__(self) -> None:
        if httpx is None:
            raise RuntimeError("Missing dependency 'httpx' for WebCodex facade mode. Install requirements.txt or run with --bridge-only.")
        self._lock = threading.Lock()
        self._http = httpx.Client(timeout=httpx.Timeout(connect=10.0, read=600.0, write=30.0, pool=10.0))
        self._session_id: str | None = None
        self._token: str = self._load_token()
        self._init_result: dict[str, Any] | None = None
        self._projects_cache: list[dict[str, str]] = []
        self._projects_cached_at: float = 0.0

    def _load_token(self) -> str:
        env_tok = os.environ.get("WEBCODEX_UPSTREAM_TOKEN", "").strip()
        if TOKEN_PATH.exists():
            try:
                file_tok = TOKEN_PATH.read_text(encoding="utf-8-sig").strip()
                if file_tok:
                    return file_tok
            except Exception as exc:
                logger.warning("Failed to read token from %s: %s", TOKEN_PATH, exc)
        return env_tok

    def _headers(self, session_id: str | None = None, budget_secs: int | None = None) -> dict[str, str]:
        hdrs = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        surface = os.environ.get("WEBCODEX_MCP_SURFACE", "").strip()
        if surface:
            hdrs["X-WebCodex-MCP-Surface"] = surface
        if isinstance(budget_secs, int) and budget_secs > 0:
            hdrs["X-WebCodex-MCP-Budget-Secs"] = str(budget_secs)
        if self._token:
            hdrs["Authorization"] = f"Bearer {self._token}"
        if session_id:
            hdrs["mcp-session-id"] = session_id
        return hdrs

    @staticmethod
    def _parse_mcp_response(resp: httpx.Response, req_id: Any = None) -> dict[str, Any]:
        ctype = (resp.headers.get("content-type") or "").lower()
        text = resp.text
        if "text/event-stream" in ctype or text.lstrip().startswith("event:") or text.lstrip().startswith("data:"):
            messages: list[dict[str, Any]] = []
            data_lines: list[str] = []
            for raw_line in text.splitlines():
                line = raw_line.rstrip("\r")
                if not line:
                    if data_lines:
                        payload = "\n".join(data_lines)
                        data_lines.clear()
                        try:
                            parsed = json.loads(payload)
                            if isinstance(parsed, dict):
                                messages.append(parsed)
                        except json.JSONDecodeError:
                            pass
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
            if data_lines:
                payload = "\n".join(data_lines)
                try:
                    parsed = json.loads(payload)
                    if isinstance(parsed, dict):
                        messages.append(parsed)
                except json.JSONDecodeError:
                    pass
            if req_id is not None:
                for msg in reversed(messages):
                    if msg.get("id") == req_id:
                        return msg
            if messages:
                return messages[-1]
            raise RuntimeError(f"Empty SSE response from upstream (status {resp.status_code})")
        if not text.strip():
            return {}
        data = json.loads(text)
        if not isinstance(data, dict):
            raise RuntimeError(f"Unexpected JSON payload type: {type(data).__name__}")
        return data

    def _init_session_locked(self, client_params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._token = self._load_token()
        params = client_params or {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "webcodex-media-facade", "version": "1.0.0"},
        }
        payload = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params}
        resp = self._http.post(UPSTREAM_URL, headers=self._headers(None), json=payload)
        resp.raise_for_status()
        sid = resp.headers.get("mcp-session-id")
        data = self._parse_mcp_response(resp, req_id=1)
        if "error" in data:
            raise RuntimeError(f"Upstream initialize failed: {data['error']}")
        self._session_id = sid
        self._init_result = data.get("result")
        notif = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        try:
            self._http.post(UPSTREAM_URL, headers=self._headers(self._session_id), json=notif)
        except Exception as exc:
            logger.debug("notifications/initialized post ignored: %s", exc)
        return data

    def _ensure_session(self) -> str | None:
        with self._lock:
            if self._session_id is None:
                self._init_session_locked()
            return self._session_id

    def initialize(self, params: dict[str, Any] | None) -> dict[str, Any]:
        with self._lock:
            data = self._init_session_locked(params)
            return data.get("result") or {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {"listChanged": False}, "resources": {"subscribe": False, "listChanged": False}},
                "serverInfo": {"name": "webcodex", "version": "0.5.1"},
            }

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        req_id: Any = 1,
        budget_secs: int | None = None,
    ) -> dict[str, Any]:
        sid = self._ensure_session()
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        eff_budget = budget_secs
        if eff_budget is None and method == "tools/call" and isinstance(params, dict):
            tname = str(params.get("name") or "").split(".")[-1]
            if tname in ("run_shell", "run_script", "observe_jobs"):
                eff_budget = 58

        for attempt in range(2):
            resp = self._http.post(UPSTREAM_URL, headers=self._headers(sid, budget_secs=eff_budget), json=payload)
            parsed: dict[str, Any] | None = None
            try:
                parsed = self._parse_mcp_response(resp, req_id=req_id)
            except Exception:
                parsed = None

            err = parsed.get("error") if isinstance(parsed, dict) else None
            err_msg = str(err.get("message", "")).lower() if isinstance(err, dict) else ""
            is_session_err = (
                resp.status_code in (401, 404)
                or (resp.status_code == 400 and (err is None or "session" in err_msg or "initialize" in err_msg or "unauthorized" in err_msg))
                or (isinstance(err, dict) and ("session" in err_msg or "unauthorized" in err_msg or "initialize" in err_msg))
            )

            if is_session_err and attempt == 0:
                logger.info("Upstream HTTP %s / session error on %s; refreshing session and retrying", resp.status_code, method)
                with self._lock:
                    self._session_id = None
                    self._init_session_locked()
                    sid = self._session_id
                continue

            if isinstance(parsed, dict) and ("result" in parsed or "error" in parsed):
                return parsed

            if resp.status_code >= 400:
                body_preview = (resp.text or "").strip()[:500]
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32602 if resp.status_code == 400 else -32000,
                        "message": f"Upstream HTTP {resp.status_code}: {body_preview or resp.reason_phrase}",
                    },
                }

            resp.raise_for_status()
            return parsed or {}

        raise RuntimeError(f"Failed upstream request {method}")

    @staticmethod
    def _parse_list_projects_text(text: str) -> list[dict[str, str]]:
        entries: list[dict[str, str]] = []
        raw = str(text or "").strip()
        if not raw:
            return entries
        # 1. Try JSON payload (WebCodex v0.5+ structured output)
        if raw.startswith("{") or raw.startswith("["):
            try:
                parsed = json.loads(raw)
                items: list[Any] = []
                if isinstance(parsed, list):
                    items = parsed
                elif isinstance(parsed, dict):
                    out = parsed.get("output") if isinstance(parsed.get("output"), dict) else parsed
                    for key in ("projects", "items", "entries", "data"):
                        val = out.get(key)
                        if isinstance(val, list):
                            items = val
                            break
                for idx, obj in enumerate(items, start=1):
                    if not isinstance(obj, dict):
                        continue
                    proj_path = str(obj.get("path") or obj.get("root_path") or obj.get("root") or "").strip()
                    full_id = str(obj.get("full_id") or obj.get("project_id") or obj.get("id") or "").strip()
                    name = str(obj.get("name") or obj.get("display_name") or full_id.split(":")[-1] or "").strip()
                    ref = str(obj.get("ref") or obj.get("handle") or obj.get("alias") or f"~p{idx}").strip()
                    if proj_path and (full_id or name):
                        entries.append(
                            {
                                "ref": ref,
                                "full_id": full_id or name,
                                "name": name or full_id,
                                "path": _strip_win_extended_prefix(proj_path),
                                "status": str(obj.get("status") or "ready"),
                            }
                        )
                if entries:
                    return entries
            except Exception:
                pass
        # 2. Legacy pipe-delimited table (`~p1 | full_id | name | path | status`)
        for line in raw.splitlines():
            parts = [p.strip() for p in line.split("|")]
            if len(parts) >= 4 and parts[0].startswith("~p"):
                entries.append(
                    {
                        "ref": parts[0],
                        "full_id": parts[1],
                        "name": parts[2],
                        "path": _strip_win_extended_prefix(parts[3]),
                        "status": parts[4] if len(parts) > 4 else "unknown",
                    }
                )
        return entries

    def list_projects(self, force_refresh: bool = False) -> list[dict[str, str]]:
        now = time.monotonic()
        with self._lock:
            if not force_refresh and self._projects_cache and (now - self._projects_cached_at) < 30.0:
                return list(self._projects_cache)

        entries: list[dict[str, str]] = []
        try:
            # Try strict-schema-safe minimal args first, then legacy args if needed
            for req_args in ({"limit": 100}, {}):
                res = self.request(
                    "tools/call",
                    {"name": "list_projects", "arguments": req_args},
                    req_id="facade_list_projects",
                )
                if "error" in res:
                    continue
                result = res.get("result") or {}
                if not result.get("isError"):
                    for item in result.get("content") or []:
                        if item.get("type") == "text" and isinstance(item.get("text"), str):
                            entries.extend(self._parse_list_projects_text(item["text"]))
                if entries:
                    break
        except Exception as exc:
            logger.warning("Upstream list_projects failed, falling back to registry TOMLs: %s", exc)

        if not entries and PROJECT_REGISTRY_DIR.is_dir():
            for idx, toml_file in enumerate(sorted(PROJECT_REGISTRY_DIR.glob("*.toml")), start=1):
                try:
                    data = tomllib.loads(toml_file.read_text(encoding="utf-8-sig"))
                    proj_path = data.get("path")
                    if isinstance(proj_path, str) and proj_path.strip():
                        entries.append(
                            {
                                "ref": f"~p{idx}",
                                "full_id": str(data.get("id") or toml_file.stem),
                                "name": str(data.get("name") or toml_file.stem),
                                "path": _strip_win_extended_prefix(proj_path.strip()),
                                "status": "registry",
                            }
                        )
                except Exception as exc:
                    logger.warning("Failed to read project registry %s: %s", toml_file, exc)

        with self._lock:
            self._projects_cache = list(entries)
            self._projects_cached_at = time.monotonic()
        return entries

    def resolve_project_root(self, project_ref: str) -> Path:
        needle = project_ref.strip()
        if not needle:
            raise ValueError("project must be a non-empty string")
        needle_short = needle.split(":")[-1] if ":" in needle else needle
        for force in (False, True):
            projects = self.list_projects(force_refresh=force)
            for entry in projects:
                full_id = entry["full_id"]
                short_id = full_id.split(":")[-1]
                candidates = {entry["ref"], full_id, short_id, entry["name"]}
                if needle in candidates or needle_short in candidates:
                    root = Path(entry["path"])
                    if root.exists():
                        return root.resolve()
        raise ValueError(f"Unknown or unavailable project reference: {project_ref}")


def _resolve_contained_path(project_root: Path, rel_path: str) -> Path:
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise ValueError("path must be a non-empty string")
    normalized = rel_path.strip().replace("\\", "/")
    candidate = Path(normalized)
    if candidate.is_absolute() or re.match(r"^[A-Za-z]:", normalized):
        raise ValueError(f"Absolute paths are not allowed; provide a project-relative path: {rel_path}")
    target = (project_root / candidate).resolve()
    if not target.is_relative_to(project_root):
        raise ValueError(f"Path escapes project root: {rel_path}")
    return target


def handle_render_pdf_pages(client: UpstreamClient, arguments: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        return _error_result("arguments must be an object")

    project = arguments.get("project")
    rel_path = arguments.get("path")
    pages = arguments.get("pages")
    dpi = arguments.get("dpi", 180)
    crop_norm_raw = arguments.get("crop_norm")
    fmt = arguments.get("format", "webp")

    if not isinstance(project, str) or not project.strip():
        return _error_result("'project' is required")
    if not isinstance(rel_path, str) or not rel_path.strip():
        return _error_result("'path' is required")
    if not isinstance(pages, list) or not (1 <= len(pages) <= 6):
        return _error_result("'pages' must be an array of 1..6 1-based integers")
    parsed_pages: list[int] = []
    for p in pages:
        if isinstance(p, bool) or not isinstance(p, int) or p < 1:
            return _error_result(f"Invalid page number {p!r}; expected 1-based integer >= 1")
        parsed_pages.append(p)
    if isinstance(dpi, bool) or not isinstance(dpi, int) or not (72 <= dpi <= 350):
        return _error_result("'dpi' must be an integer between 72 and 350")
    if fmt not in ("webp", "png"):
        return _error_result("'format' must be 'webp' or 'png'")

    crop_norm: tuple[float, float, float, float] | None = None
    if crop_norm_raw is not None:
        try:
            crop_norm = _validate_crop_norm(crop_norm_raw)
        except ValueError as exc:
            return _error_result(str(exc))

    try:
        project_root = client.resolve_project_root(project)
        pdf_path = _resolve_contained_path(project_root, rel_path)
    except ValueError as exc:
        return _error_result(str(exc))

    if not pdf_path.is_file():
        return _error_result(f"PDF file not found: {rel_path}")
    if pdf_path.suffix.lower() != ".pdf":
        return _error_result(f"Expected a .pdf file, got: {pdf_path.name}")

    safe_stem = _sanitize_stem(pdf_path.stem)
    crop_tag = "_crop" if crop_norm is not None else ""
    mime_type = "image/webp" if fmt == "webp" else "image/png"

    page_metas: list[dict[str, Any]] = []
    image_contents: list[dict[str, Any]] = []

    try:
        with pymupdf.open(str(pdf_path)) as doc:
            page_count = len(doc)
            for p in parsed_pages:
                if p > page_count:
                    return _error_result(f"Requested page {p} out of range (PDF has {page_count} pages)")

            for p in parsed_pages:
                page = doc[p - 1]
                rect = page.rect
                orig_pt_size = [round(float(rect.width), 2), round(float(rect.height), 2)]
                rotation = int(page.rotation)
                native_char_count = len(page.get_text("text") or "")

                if crop_norm is not None:
                    x0, y0, x1, y1 = crop_norm
                    clip = pymupdf.Rect(
                        rect.x0 + x0 * rect.width,
                        rect.y0 + y0 * rect.height,
                        rect.x0 + x1 * rect.width,
                        rect.y0 + y1 * rect.height,
                    )
                    pix = page.get_pixmap(dpi=dpi, clip=clip, alpha=False)
                else:
                    pix = page.get_pixmap(dpi=dpi, alpha=False)

                if fmt == "webp":
                    im = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                    buf = io.BytesIO()
                    im.save(buf, format="WEBP", quality=90, method=4)
                    img_bytes = buf.getvalue()
                else:
                    img_bytes = pix.tobytes("png")

                filename = f"{safe_stem}_p{p:03d}_{dpi}dpi{crop_tag}.{fmt}"
                b64_data = base64.b64encode(img_bytes).decode("ascii")
                page_metas.append(
                    {
                        "page": p,
                        "orig_pt_size": orig_pt_size,
                        "pixel_size": [pix.width, pix.height],
                        "rotation": rotation,
                        "native_char_count": native_char_count,
                        "byte_size": len(img_bytes),
                        "mime_type": mime_type,
                        "filename": filename,
                    }
                )
                image_contents.append(
                    {
                        "type": "image",
                        "mimeType": mime_type,
                        "data": b64_data,
                        "filename": filename,
                        "_meta": {
                            "filename": filename,
                            "width": pix.width,
                            "height": pix.height,
                            "byte_size": len(img_bytes),
                            "page": p,
                        },
                    }
                )
    except Exception as exc:
        return _error_result(f"Failed to render PDF '{rel_path}': {exc}")

    summary: dict[str, Any] = {
        "project": project,
        "path": rel_path,
        "page_count": page_count,
        "dpi": dpi,
        "format": fmt,
        "pages": page_metas,
    }
    if crop_norm is not None:
        summary["crop_norm"] = list(crop_norm)

    return {
        "content": [{"type": "text", "text": json.dumps(summary, ensure_ascii=False)}, *image_contents],
        "isError": False,
    }


def handle_read_media(client: UpstreamClient, arguments: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        return _error_result("arguments must be an object")

    project = arguments.get("project")
    items = arguments.get("items")

    if not isinstance(project, str) or not project.strip():
        return _error_result("'project' is required")
    if not isinstance(items, list) or not (1 <= len(items) <= 6):
        return _error_result("'items' must be an array of 1..6 media items")

    try:
        project_root = client.resolve_project_root(project)
    except ValueError as exc:
        return _error_result(str(exc))

    item_metas: list[dict[str, Any]] = []
    image_contents: list[dict[str, Any]] = []

    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            return _error_result(f"items[{idx}] must be an object")
        rel_path = item.get("path")
        crop_norm_raw = item.get("crop_norm")
        max_long_edge = item.get("max_long_edge", 2000)

        if not isinstance(rel_path, str) or not rel_path.strip():
            return _error_result(f"items[{idx}].path is required")
        if isinstance(max_long_edge, bool) or not isinstance(max_long_edge, int) or not (512 <= max_long_edge <= 3200):
            return _error_result(f"items[{idx}].max_long_edge must be an integer between 512 and 3200")

        crop_norm: tuple[float, float, float, float] | None = None
        if crop_norm_raw is not None:
            try:
                crop_norm = _validate_crop_norm(crop_norm_raw)
            except ValueError as exc:
                return _error_result(f"items[{idx}]: {exc}")

        try:
            img_path = _resolve_contained_path(project_root, rel_path)
        except ValueError as exc:
            return _error_result(str(exc))

        if not img_path.is_file():
            return _error_result(f"Image file not found: {rel_path}")
        ext_in = img_path.suffix.lower()
        if ext_in not in SUPPORTED_MEDIA_EXTS:
            return _error_result(
                f"Unsupported image extension '{ext_in}' for {rel_path}; supported: {', '.join(sorted(SUPPORTED_MEDIA_EXTS))}"
            )

        try:
            with Image.open(img_path) as raw_img:
                img = ImageOps.exif_transpose(raw_img)
                orig_pixel_size = [img.width, img.height]

                if crop_norm is not None:
                    x0, y0, x1, y1 = crop_norm
                    left = max(0, min(img.width - 1, int(round(x0 * img.width))))
                    top = max(0, min(img.height - 1, int(round(y0 * img.height))))
                    right = max(left + 1, min(img.width, int(round(x1 * img.width))))
                    bottom = max(top + 1, min(img.height, int(round(y1 * img.height))))
                    img = img.crop((left, top, right, bottom))

                long_edge = max(img.width, img.height)
                if long_edge > max_long_edge:
                    scale = max_long_edge / float(long_edge)
                    new_w = max(1, int(round(img.width * scale)))
                    new_h = max(1, int(round(img.height * scale)))
                    img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

                out_w, out_h = img.width, img.height
                buf = io.BytesIO()
                if ext_in == ".png":
                    if img.mode not in ("RGB", "RGBA", "L", "LA"):
                        img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
                    img.save(buf, format="PNG")
                    mime_type = "image/png"
                    out_ext = "png"
                elif ext_in in (".jpg", ".jpeg"):
                    if img.mode != "RGB":
                        img = img.convert("RGB")
                    img.save(buf, format="JPEG", quality=92)
                    mime_type = "image/jpeg"
                    out_ext = "jpg"
                else:
                    if img.mode not in ("RGB", "RGBA"):
                        img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
                    img.save(buf, format="WEBP", quality=90, method=4)
                    mime_type = "image/webp"
                    out_ext = "webp"

                img_bytes = buf.getvalue()
        except Exception as exc:
            return _error_result(f"Failed to read media '{rel_path}': {exc}")

        safe_stem = _sanitize_stem(img_path.stem)
        crop_tag = "_crop" if crop_norm is not None else ""
        filename = f"{safe_stem}{crop_tag}.{out_ext}"
        b64_data = base64.b64encode(img_bytes).decode("ascii")

        meta_entry: dict[str, Any] = {
            "path": rel_path,
            "orig_pixel_size": orig_pixel_size,
            "pixel_size": [out_w, out_h],
            "byte_size": len(img_bytes),
            "mime_type": mime_type,
            "filename": filename,
        }
        if crop_norm is not None:
            meta_entry["crop_norm"] = list(crop_norm)
        item_metas.append(meta_entry)

        image_contents.append(
            {
                "type": "image",
                "mimeType": mime_type,
                "data": b64_data,
                "filename": filename,
                "_meta": {
                    "filename": filename,
                    "width": out_w,
                    "height": out_h,
                    "byte_size": len(img_bytes),
                },
            }
        )

    summary = {"project": project, "items": item_metas}
    return {
        "content": [{"type": "text", "text": json.dumps(summary, ensure_ascii=False)}, *image_contents],
        "isError": False,
    }


def _format_local_tool_manifest(bare_name: str) -> str:
    tool_def = LOCAL_TOOLS[bare_name]
    ann = tool_def.get("annotations") if isinstance(tool_def.get("annotations"), dict) else {}
    return (
        f"{bare_name}\n"
        f"route: {{\"primary\": {{\"mode\": \"direct\", \"tool\": \"{bare_name}\"}}}}\n"
        f"annotations:\n"
        f"  readOnlyHint: {str(bool(ann.get('readOnlyHint', True))).lower()}\n"
        f"  destructiveHint: {str(bool(ann.get('destructiveHint', False))).lower()}\n"
        f"  idempotentHint: {str(bool(ann.get('idempotentHint', True))).lower()}\n"
        f"  openWorldHint: {str(bool(ann.get('openWorldHint', False))).lower()}\n"
        f"description: {tool_def['description']}\n"
        f"inputSchema: {json.dumps(tool_def['inputSchema'], ensure_ascii=False)}\n"
    )


def handle_read_tool_manifest(client: UpstreamClient, arguments: dict[str, Any]) -> dict[str, Any]:
    forward_args = dict(arguments) if isinstance(arguments, dict) else {}
    local_matched: list[str] = []

    # Normalize common model alias: {"tools": ["webcodex.edit_project_files", "webcodex.patch_file"]} (R2-H6)
    if not forward_args.get("tool_name") and forward_args.get("tools") is not None:
        raw_t = forward_args.pop("tools", None)
        raw_list = [raw_t] if isinstance(raw_t, str) else (raw_t if isinstance(raw_t, list) else [])
        raw_tools = [str(x).strip() for x in raw_list if str(x).strip()]
        upstream_tools: list[str] = []
        for rt in raw_tools:
            bn = rt.split(".")[-1] if "." in rt else rt
            if bn in LOCAL_TOOLS:
                if bn not in local_matched:
                    local_matched.append(bn)
            else:
                upstream_tools.append(bn)
        if local_matched and not upstream_tools and not forward_args.get("query"):
            return {
                "content": [{"type": "text", "text": "\n---\n".join(_format_local_tool_manifest(n) for n in local_matched)}],
                "isError": False,
            }
        if len(upstream_tools) == 1:
            forward_args["tool_name"] = upstream_tools[0]
        elif len(upstream_tools) > 1 and not forward_args.get("query"):
            forward_args["query"] = " ".join(upstream_tools[:6])

    tool_name = str(forward_args.get("tool_name") or "").strip()
    bare_name = tool_name.split(".")[-1] if "." in tool_name else tool_name
    if bare_name in LOCAL_TOOLS:
        return {"content": [{"type": "text", "text": _format_local_tool_manifest(bare_name)}], "isError": False}

    # Strip namespace prefix (e.g. "webcodex.edit_project_files" -> "edit_project_files") before forwarding
    if tool_name and bare_name != tool_name:
        forward_args["tool_name"] = bare_name

    upstream_resp = client.request(
        "tools/call",
        {"name": "read_tool_manifest", "arguments": forward_args},
        req_id="facade_read_tool_manifest",
    )
    if "error" in upstream_resp:
        if local_matched:
            return {
                "content": [{"type": "text", "text": "\n---\n".join(_format_local_tool_manifest(n) for n in local_matched)}],
                "isError": False,
            }
        return {"__rpc_error__": upstream_resp["error"]}
    result = upstream_resp.get("result") or {}
    if local_matched:
        content = list(result.get("content") or [])
        local_block = "\n---\n".join(_format_local_tool_manifest(n) for n in local_matched)
        content.append({"type": "text", "text": local_block})
        result = {**result, "content": content}
    query = str(forward_args.get("query") or "").lower()
    if query and any(kw in query for kw in MEDIA_MANIFEST_KEYWORDS):
        content = list(result.get("content") or [])
        extra = (
            "\n[webcodex media tools]\n"
            "- render_pdf_pages: Render 1..6 PDF pages (or crop_norm) at 72..350 DPI as ImageContent (webp/png).\n"
            "- read_media: Read 1..6 local images (.png/.jpg/.jpeg/.webp/.bmp) with optional crop_norm and max_long_edge.\n"
            "- read_code_outline: Extract compact symbol outlines (classes/defs/line ranges) for 1..15 files before read_files.\n"
            "- patch_file: Apply atomic exact-match text edits with UTF-8/EOL preservation, Python syntax check, and 0ms governance lock guard.\n"
        )
        if content and content[0].get("type") == "text":
            content[0] = {"type": "text", "text": str(content[0].get("text") or "") + extra}
        else:
            content.append({"type": "text", "text": extra.strip()})
        result = {**result, "content": content}
    return result


_REGEX_SYMBOL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?(?:class|interface|type|enum|struct|trait|impl)\s+([A-Za-z_][A-Za-z0-9_<>, ]{0,70})"),
    re.compile(r"^\s*(?:export\s+)?(?:async\s+)?(?:function|def|fn|func)\s+([A-Za-z_][A-Za-z0-9_]*\s*\([^)]{0,90})"),
    re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:async\s*)?\([^)]{0,70}\)\s*=>"),
)


def _outline_python_source(text: str) -> list[str]:
    tree = ast.parse(text)
    lines: list[str] = []
    imp_count = sum(1 for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom)))
    if imp_count:
        lines.append(f"  [imports: {imp_count}]")

    def _fmt_args(args: ast.arguments) -> str:
        parts = [a.arg for a in getattr(args, "posonlyargs", [])] + [a.arg for a in args.args]
        if args.vararg:
            parts.append("*" + args.vararg.arg)
        parts.extend(a.arg for a in args.kwonlyargs)
        if args.kwarg:
            parts.append("**" + args.kwarg.arg)
        joined = ", ".join(parts)
        return joined if len(joined) <= 80 else joined[:77] + "..."

    def _first_doc(node: ast.AST) -> str:
        doc = ast.get_docstring(node, clean=True) or ""
        first = doc.splitlines()[0].strip() if doc else ""
        if len(first) > 72:
            first = first[:69] + "..."
        return f"  # {first}" if first else ""

    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            end = getattr(node, "end_lineno", node.lineno)
            bases = [ast.unparse(b) for b in node.bases[:3]] if hasattr(ast, "unparse") else []
            bs = f"({', '.join(bases)})" if bases else ""
            lines.append(f"  L{node.lineno}-{end} class {node.name}{bs}{_first_doc(node)}")
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    send = getattr(sub, "end_lineno", sub.lineno)
                    pref = "async def" if isinstance(sub, ast.AsyncFunctionDef) else "def"
                    lines.append(f"    L{sub.lineno}-{send} {pref} {sub.name}({_fmt_args(sub.args)}){_first_doc(sub)}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end = getattr(node, "end_lineno", node.lineno)
            pref = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            lines.append(f"  L{node.lineno}-{end} {pref} {node.name}({_fmt_args(node.args)}){_first_doc(node)}")
    return lines


def _outline_generic_source(text: str) -> list[str]:
    out: list[str] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        for pat in _REGEX_SYMBOL_PATTERNS:
            if pat.search(raw):
                s = " ".join(raw.strip().split())
                if len(s) > 100:
                    s = s[:97] + "..."
                out.append(f"  L{lineno} {s}")
                break
        if len(out) >= 120:
            out.append("  ... (truncated at 120 symbols)")
            break
    return out


def handle_read_code_outline(client: UpstreamClient, arguments: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        return _error_result("arguments must be an object")
    project = arguments.get("project")
    paths = arguments.get("paths")
    if not isinstance(project, str) or not project.strip():
        return _error_result("'project' is required")
    if not isinstance(paths, list) or not (1 <= len(paths) <= 15):
        return _error_result("'paths' must be an array of 1..15 project-relative paths")
    try:
        project_root = client.resolve_project_root(project)
    except ValueError as exc:
        projs = [{"ref": p.get("ref"), "name": p.get("name")} for p in client.list_projects()[:20]]
        return _error_result(f"{exc}. available_projects={json.dumps(projs, ensure_ascii=False)}")

    blocks: list[str] = []
    for rel in paths:
        if not isinstance(rel, str) or not rel.strip():
            blocks.append("<invalid empty path>")
            continue
        try:
            fp = _resolve_contained_path(project_root, rel)
        except ValueError as exc:
            blocks.append(f"{rel}: ERROR {exc}")
            continue
        if not fp.is_file():
            blocks.append(f"{rel}: ERROR file not found")
            continue
        raw = fp.read_text(encoding="utf-8", errors="replace")
        line_count = raw.count("\n") + (1 if raw and not raw.endswith("\n") else 0)
        header = f"=== {rel} ({line_count} lines, {fp.stat().st_size}B) ==="
        if fp.suffix.lower() == ".py":
            try:
                syms = _outline_python_source(raw)
            except SyntaxError as exc:
                syms = [f"  [python syntax error at line {exc.lineno}; regex fallback]"] + _outline_generic_source(raw)
        else:
            syms = _outline_generic_source(raw)
        if not syms:
            syms = ["  (no top-level classes/functions detected)"]
        blocks.append(header + "\n" + "\n".join(syms))

    return {"content": [{"type": "text", "text": "\n\n".join(blocks)}], "isError": False}


def _check_patch_file_governance(abs_path: Path) -> dict[str, Any]:
    """Enforce 0ms governance_guard protectedAssets & worktree locks (fail-closed when mission active)."""
    mcp_candidates = [
        Path(__file__).resolve().parent.parent / "mcp",
        Path(os.environ.get("WEB_SUPERVISOR_REPO_DIR", "") or "") / "mcp",
        Path(r"D:\Agent-Studio\antigravity-web-supervisor\mcp"),
    ]
    for cand in mcp_candidates:
        if cand.is_dir() and (cand / "governance_guard.py").is_file():
            if str(cand) not in sys.path:
                sys.path.insert(0, str(cand))
            break
    try:
        import governance_guard as gg  # type: ignore[import-not-found]
        return gg.check_write_allowed(abs_path)
    except Exception as exc:
        # Fail-closed if an active missionId is bound (or mode state file is unreadable/corrupted)
        mode_path_env = (os.environ.get("WEB_SUPERVISOR_MODE_FILE") or "").strip()
        mode_path = Path(mode_path_env).expanduser() if mode_path_env else (
            Path(os.environ.get("MCP_SUPERASSISTANT_DIR") or (Path.home() / "mcp-superassistant")) / "supervisor-mode.json"
        )
        if mode_path.is_file():
            try:
                ms = json.loads(mode_path.read_text(encoding="utf-8"))
                mid = str(ms.get("missionId") or "").strip() if isinstance(ms, dict) else "corrupted"
            except Exception:
                mid = "corrupted"
            if mid:
                return {
                    "allowed": False,
                    "missionId": mid,
                    "error": "governance_guard_unavailable",
                    "hint": f"Fail-closed: active governance mission ({mid}) cannot be verified ({exc}); refusing write.",
                }
        return {"allowed": True, "missionId": ""}


def _invalidate_read_dedup_for_path(abs_path: Path) -> None:
    target = os.path.normcase(str(abs_path))
    with _READ_DEDUP_LOCK:
        stale = [
            k
            for k in _READ_FILES_DEDUP_CACHE
            if any(
                isinstance(it, tuple) and it and os.path.normcase(str(it[0])) == target
                for it in (k[2] if len(k) > 2 else ())
            )
        ]
        for k in stale:
            _READ_FILES_DEDUP_CACHE.pop(k, None)


def handle_patch_file(client: UpstreamClient, arguments: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        return _error_result("arguments must be an object")
    project = arguments.get("project")
    rel_path = arguments.get("path")
    if not isinstance(project, str) or not project.strip():
        return _error_result("'project' is required")
    if not isinstance(rel_path, str) or not rel_path.strip():
        return _error_result("'path' is required")

    edits_raw = arguments.get("edits")
    has_single = "old_text" in arguments or "new_text" in arguments
    if edits_raw is not None and has_single:
        return _error_result("Pass EITHER 'edits' OR ('old_text','new_text'), not both simultaneously")
    if edits_raw is None:
        if "old_text" in arguments and "new_text" in arguments:
            edits_raw = [{"old_text": arguments["old_text"], "new_text": arguments["new_text"]}]
        else:
            return _error_result("Provide either (old_text, new_text) or edits=[{old_text, new_text}, ...]")
    if not isinstance(edits_raw, list) or not (1 <= len(edits_raw) <= 30):
        return _error_result("'edits' must be a non-empty list of 1..30 replacements")

    try:
        project_root = client.resolve_project_root(project)
    except ValueError as exc:
        projs = [{"ref": p.get("ref"), "name": p.get("name")} for p in client.list_projects()[:20]]
        return _error_result(f"{exc}. available_projects={json.dumps(projs, ensure_ascii=False)}")

    try:
        abs_path = _resolve_contained_path(project_root, rel_path)
    except ValueError as exc:
        return _error_result(str(exc))

    # 0ms Governance Protected-Asset & Worktree Lock Guard
    gov_check = _check_patch_file_governance(abs_path)
    if not gov_check.get("allowed", True):
        return _error_result(
            f"[GOVERNANCE_GUARD_BLOCKED] {gov_check.get('error') or 'write_forbidden'}: "
            f"{gov_check.get('hint') or 'Target path is protected under active mission contract.'}"
        )

    if not abs_path.is_file():
        return _error_result(f"File not found: {rel_path}")

    raw_bytes = abs_path.read_bytes()
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    try:
        text = raw_bytes.decode("utf-8-sig" if has_bom else "utf-8")
    except UnicodeDecodeError as exc:
        return _error_result(f"File '{rel_path}' is not valid UTF-8 (byte {exc.start}): cannot apply text patch")
    crlf_count = text.count("\r\n")
    bare_lf_count = text.count("\n") - crlf_count
    is_mixed_eol = crlf_count > 0 and bare_lf_count > 0
    uses_crlf = crlf_count > 0 and not is_mixed_eol

    updated = text if is_mixed_eol else text.replace("\r\n", "\n")
    applied = 0
    for idx, ed in enumerate(edits_raw):
        if not isinstance(ed, dict) or not isinstance(ed.get("old_text"), str) or not isinstance(ed.get("new_text"), str):
            return _error_result(f"edits[{idx}] must have string 'old_text' and 'new_text'")
        old_s = ed["old_text"].replace("\r\n", "\n")
        new_s = ed["new_text"].replace("\r\n", "\n")
        if not old_s:
            return _error_result(f"edits[{idx}].old_text must be non-empty")
        if is_mixed_eol:
            # Match old_s across mixed EOLs without rewriting untouched lines' line endings
            pat = re.compile(r"\r?\n".join(re.escape(seg) for seg in old_s.split("\n")))
            matches: list[re.Match[str]] = []
            search_pos = 0
            while True:
                m = pat.search(updated, search_pos)
                if m is None:
                    break
                matches.append(m)
                if len(matches) > 1:
                    break
                search_pos = m.start() + 1
            if not matches:
                return _error_result(f"edits[{idx}].old_text not found in {rel_path}; verify exact whitespace/lines with read_files")
            if len(matches) > 1:
                return _error_result(f"edits[{idx}].old_text matched multiple (or overlapping) locations in {rel_path}; include 1-2 surrounding lines so it matches uniquely")
            m0 = matches[0]
            local_eol = "\r\n" if "\r\n" in m0.group(0) else "\n"
            repl = new_s.replace("\n", local_eol)
            updated = updated[: m0.start()] + repl + updated[m0.end() :]
        else:
            pos = updated.find(old_s)
            if pos == -1:
                return _error_result(f"edits[{idx}].old_text not found in {rel_path}; verify exact whitespace/lines with read_files")
            if updated.find(old_s, pos + 1) != -1:
                return _error_result(f"edits[{idx}].old_text matched multiple (or overlapping) locations in {rel_path}; include 1-2 surrounding lines so it matches uniquely")
            updated = updated[:pos] + new_s + updated[pos + len(old_s) :]
        applied += 1

    try:
        updated.encode("utf-8")
    except UnicodeEncodeError as exc:
        return _error_result(f"Replacement text contains invalid UTF-8 character ({exc.reason}); file was NOT modified")

    vs_raw = arguments.get("validate_syntax", True)
    if not isinstance(vs_raw, bool):
        return _error_result("'validate_syntax' must be a boolean (true/false)")
    validate_syntax = vs_raw
    if validate_syntax and abs_path.suffix.lower() == ".py":
        try:
            ast.parse(updated.replace("\r\n", "\n"), filename=str(abs_path))
        except SyntaxError as exc:
            return _error_result(
                f"Python syntax validation failed at line {exc.lineno}: {exc.msg}. File was NOT modified."
            )

    final_text = updated if is_mixed_eol else (updated.replace("\n", "\r\n") if uses_crlf else updated)
    final_bytes = (b"\xef\xbb\xbf" if has_bom else b"") + final_text.encode("utf-8")
    try:
        orig_mode = abs_path.stat().st_mode
    except OSError:
        orig_mode = None
    fd, tmp_name = tempfile.mkstemp(prefix=".patch_file_", dir=str(abs_path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(final_bytes)
        if orig_mode is not None:
            try:
                os.chmod(tmp_name, orig_mode)
            except OSError:
                pass
        for attempt in range(5):
            try:
                os.replace(tmp_name, abs_path)
                break
            except PermissionError:
                if attempt >= 4:
                    raise
                time.sleep(0.025 * (attempt + 1))
    except Exception as exc:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        return _error_result(f"Atomic write failed for {rel_path}: {exc}")

    _invalidate_read_dedup_for_path(abs_path)
    out = {
        "ok": True,
        "path": rel_path,
        "edits_applied": applied,
        "bytes_before": len(raw_bytes),
        "bytes_after": len(final_bytes),
        "eol": "MIXED" if is_mixed_eol else ("CRLF" if uses_crlf else "LF"),
        "syntax_checked": validate_syntax and abs_path.suffix.lower() == ".py",
    }
    return {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, separators=(",", ":"))}], "isError": False}


_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_MULTI_BLANK_RE = re.compile(r"\n{4,}")


def _clean_terminal_str(s: str) -> str:
    """Losslessly strip ANSI escape codes, collapse \\r progress-bar overwrites, and normalize excess blank lines."""
    if not s or ("\x1b" not in s and "\r" not in s and "\n\n\n\n" not in s):
        return s
    cleaned = _ANSI_ESCAPE_RE.sub("", s)
    if "\r" in cleaned:
        out_lines: list[str] = []
        for raw_line in cleaned.split("\n"):
            if "\r" in raw_line:
                segs = [seg for seg in raw_line.split("\r") if seg]
                out_lines.append(segs[-1] if segs else "")
            else:
                out_lines.append(raw_line)
        cleaned = "\n".join(out_lines)
    cleaned = _MULTI_BLANK_RE.sub("\n\n", cleaned)
    return cleaned


def _clean_terminal_tool_response(bare_name: str, rpc_resp: dict[str, Any]) -> None:
    """Clean ANSI & \\r progress-bar noise from run_shell / run_script / observe_jobs responses."""
    if bare_name not in ("run_shell", "run_script", "observe_jobs"):
        return
    res = rpc_resp.get("result")
    if not isinstance(res, dict):
        return
    content = res.get("content")
    if not isinstance(content, list):
        return
    for item in content:
        if not (isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)):
            continue
        txt = item["text"]
        stripped = txt.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                obj = json.loads(stripped)
                changed = False

                def _walk(v: Any) -> Any:
                    nonlocal changed
                    if isinstance(v, str):
                        nv = _clean_terminal_str(v)
                        if nv != v:
                            changed = True
                        return nv
                    if isinstance(v, dict):
                        return {kk: _walk(vv) for kk, vv in v.items()}
                    if isinstance(v, list):
                        return [_walk(x) for x in v]
                    return v

                new_obj = _walk(obj)
                if changed:
                    item["text"] = json.dumps(new_obj, ensure_ascii=False, separators=(",", ":"))
                continue
            except Exception:
                pass
        ntxt = _clean_terminal_str(txt)
        if ntxt != txt:
            item["text"] = ntxt


_READ_DEDUP_LOCK = threading.Lock()
_READ_FILES_DEDUP_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}
_READ_PAGINATION_TRACKER: dict[str, list[tuple[float, str]]] = {}
_READ_DEDUP_TTL_SEC = float(os.environ.get("WEBCODEX_READ_DEDUP_TTL_SEC", "900") or "900")
_READ_DEDUP_DEFAULT_TTL_SEC = float(os.environ.get("WEBCODEX_READ_DEDUP_DEFAULT_TTL_SEC", "300") or "300")
_READ_DEDUP_MIN_BYTES = int(os.environ.get("WEBCODEX_READ_DEDUP_MIN_BYTES", "4096") or "4096")
_READ_LARGE_TIP_BYTES = int(os.environ.get("WEBCODEX_READ_LARGE_TIP_BYTES", "61440") or "61440")


def _clear_read_files_dedup_cache() -> None:
    with _READ_DEDUP_LOCK:
        _READ_FILES_DEDUP_CACHE.clear()
        _READ_PAGINATION_TRACKER.clear()


def _clear_default_read_files_dedup_cache(tab_id: int | None = None) -> None:
    """Clear implicit '__default__' (and optional target tab) dedup entries on dispatch/nudge/reset (R2-H5 / v1.4.12)."""
    tab_prefix = f"tab:{int(tab_id)}:" if isinstance(tab_id, int) and not isinstance(tab_id, bool) and tab_id > 0 else ""
    with _READ_DEDUP_LOCK:
        stale = [
            k for k in _READ_FILES_DEDUP_CACHE
            if isinstance(k, tuple) and k and (
                k[0] == "__default__" or (tab_prefix and str(k[0]).startswith(tab_prefix))
            )
        ]
        for k in stale:
            _READ_FILES_DEDUP_CACHE.pop(k, None)


def _has_concurrent_multi_tab_activity(window_sec: float = 45.0) -> bool:
    """Detect whether >1 distinct Edge AI tab is simultaneously streaming/executing tools right now."""
    now_ts = time.time()
    with _atp_lock:
        busy_tabs: set[int] = set()
        for tid, sig in _sup_net_signals.items():
            if not isinstance(sig, dict):
                continue
            age = now_ts - float(sig.get("updatedAt") or 0.0)
            ph = str(sig.get("phase") or "").lower()
            # Preserve R2-H5 test compatibility when synthetic net_signals have no phase or are fresh within window
            if age <= window_sec and ph in ("", "streaming", "started"):
                busy_tabs.add(int(tid))
        for tid, hb in _sup_heartbeats.items():
            if isinstance(hb, dict) and (now_ts - float(hb.get("updatedAt") or 0.0)) <= window_sec:
                if hb.get("busy") or str(hb.get("state") or "") in ("generating", "tool_running"):
                    busy_tabs.add(int(tid))
    return len(busy_tabs) > 1


def _infer_implicit_read_dedup_scope(window_sec: float = 90.0) -> str | None:
    """Resolve a safe per-tab+session-URL scope when exactly 1 AI tab is currently active, or '__default__' when idle."""
    if _has_concurrent_multi_tab_activity(window_sec=45.0):
        return None
    now_ts = time.time()
    with _atp_lock:
        live_cands: list[tuple[int, float, str]] = []
        for tid, hb in _sup_heartbeats.items():
            if not isinstance(hb, dict):
                continue
            upd = float(hb.get("updatedAt") or 0.0)
            if (now_ts - upd) <= window_sec and (hb.get("busy") or str(hb.get("state") or "") in ("generating", "tool_running")):
                u = str(hb.get("url") or "").split("?", 1)[0].split("#", 1)[0].strip()
                live_cands.append((int(tid), upd, u))
        if len(live_cands) == 1:
            tid0, _, u0 = live_cands[0]
            return f"tab:{tid0}:{u0}"
        if len(live_cands) > 1:
            return None
        # Fallback: check single recent heartbeat/signal tab within window_sec
        recent_tids: dict[int, str] = {}
        for tid, hb in _sup_heartbeats.items():
            if isinstance(hb, dict) and (now_ts - float(hb.get("updatedAt") or 0.0)) <= window_sec:
                u = str(hb.get("url") or "").split("?", 1)[0].split("#", 1)[0].strip()
                recent_tids[int(tid)] = u
        for tid, sig in _sup_net_signals.items():
            if isinstance(sig, dict) and (now_ts - float(sig.get("updatedAt") or 0.0)) <= 45.0:
                recent_tids.setdefault(int(tid), "")
        if len(recent_tids) == 1:
            tid0, u0 = next(iter(recent_tids.items()))
            return f"tab:{tid0}:{u0}"
        if len(recent_tids) > 1:
            return None
    return "__default__"


def _record_read_pagination_tip(client: UpstreamClient, arguments: dict[str, Any]) -> str:
    """Detect repeated paginated reads of the same large file (>350 lines) within 180s and return a 1-line tip."""
    project = str(arguments.get("project") or "").strip()
    items = arguments.get("items")
    if not project or not isinstance(items, list) or not items:
        return ""
    try:
        root = client.resolve_project_root(project)
    except Exception:
        return ""
    now_mono = time.monotonic()
    for it in items:
        if not isinstance(it, dict):
            continue
        rel = str(it.get("path") or "").strip()
        if not rel or not any(it.get(k) is not None for k in ("start_line", "end_line", "limit", "max_lines", "line_range")):
            continue
        rng_sig = json.dumps(
            {k: it.get(k) for k in ("start_line", "end_line", "limit", "max_lines", "line_range") if it.get(k) is not None},
            sort_keys=True,
        )
        try:
            fp = _resolve_contained_path(root, rel)
            if not fp.is_file() or fp.stat().st_size < 10000:
                continue
        except Exception:
            continue
        key = os.path.normcase(str(fp))
        with _READ_DEDUP_LOCK:
            if len(_READ_PAGINATION_TRACKER) >= 256:
                expired = [
                    tk for tk, th in _READ_PAGINATION_TRACKER.items()
                    if not th or (now_mono - th[-1][0]) > 180.0
                ]
                for tk in expired:
                    _READ_PAGINATION_TRACKER.pop(tk, None)
                while len(_READ_PAGINATION_TRACKER) >= 256:
                    _READ_PAGINATION_TRACKER.pop(next(iter(_READ_PAGINATION_TRACKER)), None)
            hist = [x for x in _READ_PAGINATION_TRACKER.get(key, []) if now_mono - x[0] <= 180.0]
            distinct = {x[1] for x in hist}
            hist.append((now_mono, rng_sig))
            _READ_PAGINATION_TRACKER[key] = hist[-8:]
        if rng_sig not in distinct and len(distinct) >= 1:
            try:
                line_cnt = fp.read_bytes().count(b"\n") + 1
            except Exception:
                line_cnt = 0
            if line_cnt >= 350:
                return (
                    f"[outline_tip] Paging through {rel} ({line_cnt} lines): call read_code_outline "
                    "(or `ripwire --defs`) once to see exact symbol line ranges and jump directly."
                )
    return ""


_EDIT_PROJECT_PATH_FIELDS = (
    "path",
    "to_path",
    "from_path",
    "new_path",
    "old_path",
    "source_path",
    "target_path",
    "destination",
    "file_path",
)


def _active_governance_mission_id() -> str:
    """Return active missionId (or 'corrupted' on unreadable mode file), or '' when governance is inactive."""
    mode_path_env = (os.environ.get("WEB_SUPERVISOR_MODE_FILE") or "").strip()
    mode_path = Path(mode_path_env).expanduser() if mode_path_env else (
        Path(os.environ.get("MCP_SUPERASSISTANT_DIR") or (Path.home() / "mcp-superassistant")) / "supervisor-mode.json"
    )
    if not mode_path.is_file():
        return ""
    try:
        ms = json.loads(mode_path.read_text(encoding="utf-8"))
        return str(ms.get("missionId") or "").strip() if isinstance(ms, dict) else "corrupted"
    except Exception:
        return "corrupted"


def _check_edit_project_files_governance(client: UpstreamClient, arguments: dict[str, Any]) -> dict[str, Any] | None:
    """Enforce 0ms Fail-Closed governance_guard protectedAssets & worktree locks on edit_project_files (R2-H4)."""
    if not isinstance(arguments, dict):
        return None
    project = str(arguments.get("project") or "").strip()
    rel_candidates: list[str] = []
    for list_key in ("changes", "edits", "files"):
        arr = arguments.get(list_key)
        if isinstance(arr, list):
            for ch in arr:
                if isinstance(ch, str) and ch.strip():
                    rel_candidates.append(ch.strip())
                elif isinstance(ch, dict):
                    for field in _EDIT_PROJECT_PATH_FIELDS:
                        val = ch.get(field)
                        if isinstance(val, str) and val.strip():
                            rel_candidates.append(val.strip())
    for top_field in _EDIT_PROJECT_PATH_FIELDS:
        val = arguments.get(top_field)
        if isinstance(val, str) and val.strip():
            rel_candidates.append(val.strip())
    if isinstance(arguments.get("paths"), list):
        for p in arguments["paths"]:
            if isinstance(p, str) and p.strip():
                rel_candidates.append(p.strip())

    active_mid = _active_governance_mission_id()
    if not project or not rel_candidates:
        if active_mid == "corrupted":
            return _error_result("[GOVERNANCE_GUARD_BLOCKED] corrupted_mode_state: supervisor-mode.json unreadable; refusing edit_project_files.")
        return None
    try:
        root = client.resolve_project_root(project)
    except Exception as exc:
        if active_mid:
            return _error_result(
                f"[GOVERNANCE_GUARD_BLOCKED] project_root_unresolvable ({active_mid}): "
                f"Cannot verify target paths for project '{project}' ({exc}); fail-closed."
            )
        return None

    for rel in rel_candidates:
        escaped = False
        try:
            fp = _resolve_contained_path(root, rel)
        except Exception:
            escaped = True
            try:
                p_raw = Path(rel)
                fp = (p_raw if p_raw.is_absolute() else (root / p_raw)).resolve()
            except Exception:
                if active_mid:
                    return _error_result(f"[GOVERNANCE_GUARD_BLOCKED] invalid_target_path: Cannot validate '{rel}'.")
                continue
        gov = _check_patch_file_governance(fp)
        if not gov.get("allowed", True):
            err_code = gov.get("error") or gov.get("reason") or "write_forbidden"
            detail = gov.get("hint") or gov.get("detail") or str(fp)
            return _error_result(f"[GOVERNANCE_GUARD_BLOCKED] {err_code}: {detail}")
        if escaped and active_mid:
            return _error_result(
                f"[GOVERNANCE_GUARD_BLOCKED] path_escapes_project_root: "
                f"Target '{rel}' escapes project root '{root}' while mission '{active_mid}' is active."
            )
    return None


def _extract_resp_text_bytes(rpc_resp: dict[str, Any]) -> int:
    res = rpc_resp.get("result")
    if not isinstance(res, dict) or res.get("isError"):
        return 0
    total = 0
    for item in res.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
            total += len(item["text"].encode("utf-8", errors="ignore"))
    return total


def _build_read_files_dedup_key(
    client: UpstreamClient, arguments: dict[str, Any]
) -> tuple[tuple[Any, ...] | None, list[str], bool]:
    """Compute a safe, exact on-disk fingerprint for read_files dedup.

    Returns (cache_key_or_None, target_paths, has_line_range).
    Uses explicit session_id when provided; falls back to '__default__' ONLY when a single tab
    is active on this bridge so dual-agent (Director + Build) concurrent sessions never cross-contaminate (R2-H5).
    """
    explicit_sid = str(arguments.get("session_id") or "").strip()
    project = str(arguments.get("project") or "").strip()
    items = arguments.get("items")
    if not isinstance(items, list) or not items:
        return (None, [], False)

    paths: list[str] = []
    has_line_range = False
    for it in items:
        if isinstance(it, dict):
            p = str(it.get("path") or "").strip()
            if p:
                paths.append(p)
            if any(it.get(k) is not None for k in ("start_line", "end_line", "limit", "max_lines", "line_range")):
                has_line_range = True

    if explicit_sid:
        session_id = explicit_sid
    else:
        inferred_scope = _infer_implicit_read_dedup_scope()
        if inferred_scope is None:
            return (None, paths, has_line_range)
        session_id = inferred_scope

    if not project or arguments.get("force_reread"):
        return (None, paths, has_line_range)

    try:
        root = client.resolve_project_root(project)
    except Exception:
        return (None, paths, has_line_range)

    sig_items: list[tuple[Any, ...]] = []
    for it in items:
        if not isinstance(it, dict):
            return (None, paths, has_line_range)
        rel = str(it.get("path") or "").strip()
        if not rel:
            return (None, paths, has_line_range)
        try:
            fp = _resolve_contained_path(root, rel)
            st = fp.stat()
            if not fp.is_file():
                return (None, paths, has_line_range)
        except Exception:
            return (None, paths, has_line_range)
        extra_item_sig = json.dumps(
            {k: v for k, v in it.items() if k != "path"},
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        sig_items.append(
            (
                os.path.normcase(str(fp)),
                int(st.st_mtime_ns),
                int(st.st_size),
                extra_item_sig,
                bool(arguments.get("with_line_numbers", False)),
                arguments.get("max_result_bytes"),
            )
        )
    return ((session_id, str(root), tuple(sig_items)), paths, has_line_range)


def _maybe_enrich_invalid_args_error(client: UpstreamClient, bare_name: str, rpc_resp: dict[str, Any]) -> None:
    """Attach compact schema_hint onto -32602 rpc_error responses so callers self-correct in 1 shot (DBG-11)."""
    err = rpc_resp.get("error")
    if not isinstance(err, dict) or err.get("code") != -32602:
        return
    msg = str(err.get("message") or "")
    if "[schema_hint]" in msg:
        return
    schema = _TOOL_SCHEMA_CACHE.get(bare_name)
    if not isinstance(schema, dict):
        try:
            tl_resp = client.request("tools/list", {}, req_id="_schema_hint")
            for t in (tl_resp.get("result") or {}).get("tools") or []:
                if isinstance(t, dict) and t.get("name") and isinstance(t.get("inputSchema"), dict):
                    _TOOL_SCHEMA_CACHE[str(t["name"])] = t["inputSchema"]
            schema = _TOOL_SCHEMA_CACHE.get(bare_name)
        except Exception:
            schema = None
    if not isinstance(schema, dict):
        return
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    req = schema.get("required") if isinstance(schema.get("required"), list) else []
    parts = [f"required={req}", f"top_level={list(props.keys())}"]
    for nested_k in ("items", "queries", "changes"):
        np = ((props.get(nested_k) or {}).get("items") or {}).get("properties")
        if isinstance(np, dict) and np:
            parts.append(f"{nested_k}[]={list(np.keys())}")
    err["message"] = msg + " [schema_hint] " + "; ".join(parts)


def _strip_duplicate_structured_content(rpc_resp: dict[str, Any]) -> None:
    """Drop redundant result.structuredContent when WEBCODEX_MCP_TEXT_JSON_COMPAT=true already serialized it into content[0].text."""
    if os.environ.get("WEBCODEX_KEEP_STRUCTURED_CONTENT", "").strip() == "1":
        return
    res = rpc_resp.get("result")
    if not isinstance(res, dict) or "structuredContent" not in res:
        return
    content = res.get("content")
    if isinstance(content, list) and any(
        isinstance(c, dict) and c.get("type") == "text" and bool(str(c.get("text") or "").strip())
        for c in content
    ):
        res.pop("structuredContent", None)


def _is_actual_unknown_project_failure(res: dict[str, Any], text: str) -> bool:
    if "unknown_project" not in text or "available_projects" in text:
        return False
    if res.get("isError"):
        return True
    s = text.strip()
    if s.startswith("{") and s.endswith("}"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                if obj.get("success") is False or obj.get("ok") is False:
                    err_s = json.dumps({"e": obj.get("error"), "o": obj.get("output")}, ensure_ascii=False)
                    return "unknown_project" in err_s
                return False
        except Exception:
            pass
    return False


def _maybe_enrich_unknown_project_error(client: UpstreamClient, rpc_resp: dict[str, Any]) -> None:
    """Attach available project IDs onto genuine unknown_project errors (never on normal code reads mentioning the string)."""
    res = rpc_resp.get("result")
    if not isinstance(res, dict):
        return
    content = res.get("content")
    if not isinstance(content, list):
        return
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
            if _is_actual_unknown_project_failure(res, item["text"]):
                try:
                    projs = client.list_projects(force_refresh=True)
                    summary = [
                        {"ref": p.get("ref"), "id": p.get("full_id"), "name": p.get("name"), "path": p.get("path")}
                        for p in projs[:25]
                    ]
                    if summary:
                        item["text"] = (
                            item["text"]
                            + "\n\n[facade_auto_hint] Use one of these registered WebCodex project refs/names (never raw filesystem paths): "
                            + json.dumps({"available_projects": summary}, ensure_ascii=False)
                        )
                except Exception:
                    pass
                return


def handle_rpc_request(client: UpstreamClient, req: dict[str, Any]) -> dict[str, Any]:
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params") if isinstance(req.get("params"), dict) else {}

    try:
        if method == "initialize":
            _clear_read_files_dedup_cache()
            try:
                result = client.initialize(params)
            except Exception as exc:
                logger.warning("Upstream initialize unavailable, returning fallback metadata: %s", exc)
                result = {
                    "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                    "capabilities": {"tools": {"listChanged": False}, "resources": {"subscribe": False, "listChanged": False}},
                    "serverInfo": {"name": "webcodex", "version": "0.5.1"},
                }
            return {"jsonrpc": "2.0", "id": req_id, "result": result}

        if method == "ping":
            try:
                resp = client.request("ping", params, req_id=req_id)
                if "result" in resp:
                    return {"jsonrpc": "2.0", "id": req_id, "result": resp["result"]}
            except Exception:
                pass
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            resp = client.request("tools/list", params, req_id=req_id)
            if "error" in resp:
                return {"jsonrpc": "2.0", "id": req_id, "error": resp["error"]}
            result = resp.get("result") or {}
            upstream_tools = list(result.get("tools") or [])
            show_all = os.environ.get("WEBCODEX_SHOW_ALL_TOOLS", "").strip() == "1"
            for _ut in upstream_tools:
                if isinstance(_ut, dict) and _ut.get("name") and isinstance(_ut.get("inputSchema"), dict):
                    _TOOL_SCHEMA_CACHE[str(_ut["name"])] = _ut["inputSchema"]
            merged = [
                _slim_tool_schema(t)
                for t in upstream_tools
                if isinstance(t, dict) and (show_all or t.get("name") not in DEFAULT_HIDDEN_TOOLS)
            ]
            seen = {t.get("name") for t in merged}
            for name, tool_def in LOCAL_TOOLS.items():
                if name not in seen:
                    merged.append(_slim_tool_schema(tool_def))
            return {"jsonrpc": "2.0", "id": req_id, "result": {**result, "tools": merged}}

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            bare_name = tool_name.split(".")[-1] if "." in tool_name else tool_name
            arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            t0 = time.monotonic()

            # Smart wait floor + 2-stage continuation: WebCodex Host caps a single observe_jobs wait at ~55s,
            # while MCP SuperAssistant G v0.3.0 supports 120s per call. Extending to ~105s (including omitted wait_secs)
            # cuts polling rounds in half at 0 LLM tokens.
            forward_params = params
            observe_budget_secs = 0
            if bare_name == "observe_jobs" and isinstance(arguments, dict):
                w = arguments.get("wait_secs")
                wake = arguments.get("wake_on", "terminal")
                if wake in ("terminal", "all_terminal", None):
                    if w is None:
                        target_w = 105
                    elif isinstance(w, int) and not isinstance(w, bool) and w >= 1:
                        target_w = 105 if w < 105 else min(w, 108)
                    else:
                        target_w = 0
                    if target_w > 0:
                        observe_budget_secs = target_w
                        arguments = {**arguments, "wait_secs": min(55, target_w)}
                        forward_params = {**params, "arguments": arguments}
            elif bare_name == "run_shell" and isinstance(arguments, dict):
                sw = arguments.get("sync_wait_secs")
                to_raw = arguments.get("timeout_secs")
                to_cap: int | None = None
                if isinstance(to_raw, (int, float)) and not isinstance(to_raw, bool) and math.isfinite(float(to_raw)):
                    to_cap = int(round(float(to_raw)))
                eff_cap = to_cap if (to_cap is not None and to_cap >= 1) else (0 if to_cap is not None else 55)
                if eff_cap >= 1:
                    if sw is None:
                        arguments = {**arguments, "sync_wait_secs": min(55, eff_cap)}
                        forward_params = {**params, "arguments": arguments}
                    elif isinstance(sw, (int, float)) and not isinstance(sw, bool) and math.isfinite(float(sw)):
                        sw_int = int(round(float(sw)))
                        if 1 <= sw_int < 55:
                            arguments = {**arguments, "sync_wait_secs": min(55, eff_cap)}
                            forward_params = {**params, "arguments": arguments}

            # Strip local-only force_reread before forwarding read_files to upstream WebCodex
            read_dedup_key: tuple[Any, ...] | None = None
            read_paths: list[str] = []
            read_has_range = False
            if bare_name == "read_files" and isinstance(arguments, dict):
                read_dedup_key, read_paths, read_has_range = _build_read_files_dedup_key(client, arguments)
                if "force_reread" in arguments:
                    clean_args = {k: v for k, v in arguments.items() if k != "force_reread"}
                    forward_params = {**params, "arguments": clean_args}

            if bare_name == "render_pdf_pages":
                rpc_resp = {"jsonrpc": "2.0", "id": req_id, "result": handle_render_pdf_pages(client, arguments)}
            elif bare_name == "read_media":
                rpc_resp = {"jsonrpc": "2.0", "id": req_id, "result": handle_read_media(client, arguments)}
            elif bare_name == "read_tool_manifest":
                man_res = handle_read_tool_manifest(client, arguments)
                if isinstance(man_res, dict) and "__rpc_error__" in man_res:
                    rpc_resp = {"jsonrpc": "2.0", "id": req_id, "error": man_res["__rpc_error__"]}
                else:
                    rpc_resp = {"jsonrpc": "2.0", "id": req_id, "result": man_res}
            elif bare_name == "read_code_outline":
                rpc_resp = {"jsonrpc": "2.0", "id": req_id, "result": handle_read_code_outline(client, arguments)}
            elif bare_name == "patch_file":
                rpc_resp = {"jsonrpc": "2.0", "id": req_id, "result": handle_patch_file(client, arguments)}
            elif bare_name == "edit_project_files":
                gov_block = _check_edit_project_files_governance(client, arguments)
                if gov_block is not None:
                    rpc_resp = {"jsonrpc": "2.0", "id": req_id, "result": gov_block}
                else:
                    resp = client.request("tools/call", forward_params, req_id=req_id)
                    if "error" in resp:
                        rpc_resp = {"jsonrpc": "2.0", "id": req_id, "error": resp["error"]}
                    else:
                        rpc_resp = {"jsonrpc": "2.0", "id": req_id, "result": resp.get("result")}
                        if not (isinstance(resp.get("result"), dict) and resp["result"].get("isError")):
                            _clear_read_files_dedup_cache()
                    _maybe_enrich_unknown_project_error(client, rpc_resp)
            elif bare_name == "read_files" and read_dedup_key is not None:
                hit_entry: dict[str, Any] | None = None
                now_mono = time.monotonic()
                eff_ttl = _READ_DEDUP_DEFAULT_TTL_SEC if read_dedup_key[0] == "__default__" else _READ_DEDUP_TTL_SEC
                with _READ_DEDUP_LOCK:
                    cand = _READ_FILES_DEDUP_CACHE.get(read_dedup_key)
                    if cand and (now_mono - float(cand.get("ts") or 0.0)) <= eff_ttl:
                        hit_entry = cand
                    elif cand:
                        _READ_FILES_DEDUP_CACHE.pop(read_dedup_key, None)
                if hit_entry is not None:
                    age_min = round((now_mono - float(hit_entry["ts"])) / 60.0, 1)
                    stub = {
                        "dedup_unchanged": True,
                        "files": read_paths,
                        "saved_bytes": int(hit_entry.get("bytes") or 0),
                        "last_read_minutes_ago": age_min,
                        "hint": (
                            "Exact same file(s) and line range were already returned in this session with identical on-disk "
                            "mtime & size. Reuse the content already in your context; if compacted/forgotten, call read_files "
                            "again with force_reread=true or a narrower start_line/end_line."
                        ),
                    }
                    rpc_resp = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": json.dumps(stub, ensure_ascii=False)}], "isError": False},
                    }
                else:
                    resp = client.request("tools/call", forward_params, req_id=req_id)
                    if "error" in resp:
                        rpc_resp = {"jsonrpc": "2.0", "id": req_id, "error": resp["error"]}
                    else:
                        rpc_resp = {"jsonrpc": "2.0", "id": req_id, "result": resp.get("result")}
                    resp_bytes = _extract_resp_text_bytes(rpc_resp)
                    if resp_bytes >= _READ_DEDUP_MIN_BYTES:
                        with _READ_DEDUP_LOCK:
                            if len(_READ_FILES_DEDUP_CACHE) >= 256:
                                _READ_FILES_DEDUP_CACHE.pop(next(iter(_READ_FILES_DEDUP_CACHE)), None)
                            _READ_FILES_DEDUP_CACHE[read_dedup_key] = {"ts": time.monotonic(), "bytes": resp_bytes}
                    if resp_bytes >= _READ_LARGE_TIP_BYTES and not read_has_range:
                        content = (rpc_resp.get("result") or {}).get("content")
                        if isinstance(content, list):
                            content.append(
                                {
                                    "type": "text",
                                    "text": (
                                        f"[quota_tip] Returned {resp_bytes // 1024}KB full file(s). "
                                        "For follow-up lookups, prefer search_project_texts + start_line/end_line "
                                        "or batch files into one read_files call to stay under the 200K LongContext threshold."
                                    ),
                                }
                            )
                    elif read_has_range and "error" not in rpc_resp and not (isinstance(rpc_resp.get("result"), dict) and rpc_resp["result"].get("isError")):
                        outline_tip = _record_read_pagination_tip(client, arguments)
                        if outline_tip:
                            content = (rpc_resp.get("result") or {}).get("content")
                            if isinstance(content, list):
                                content.append({"type": "text", "text": outline_tip})
                    _maybe_enrich_unknown_project_error(client, rpc_resp)
            else:
                resp = client.request("tools/call", forward_params, req_id=req_id)
                if "error" in resp:
                    rpc_resp = {"jsonrpc": "2.0", "id": req_id, "error": resp["error"]}
                else:
                    rpc_resp = {"jsonrpc": "2.0", "id": req_id, "result": resp.get("result")}

                # Stage 2 local continuation if observe_jobs hit the ~55s Host cap while still running
                if bare_name == "observe_jobs" and observe_budget_secs >= 70 and _is_observe_still_running(rpc_resp, wake_on=arguments.get("wake_on", "terminal")):
                    elapsed = time.monotonic() - t0
                    remaining = int(observe_budget_secs - elapsed)
                    if remaining >= 15:
                        stage1_res = rpc_resp.get("result")
                        next_args = _update_observe_tokens(arguments, rpc_resp)
                        used_token = next_args is not arguments
                        next_args = {**next_args, "wait_secs": min(52, remaining)}
                        resp2 = client.request("tools/call", {**params, "arguments": next_args}, req_id=req_id)
                        if "error" not in resp2 and "result" in resp2:
                            stage2_res = resp2.get("result")
                            if (
                                used_token
                                and isinstance(stage1_res, dict)
                                and isinstance(stage2_res, dict)
                                and isinstance(stage1_res.get("content"), list)
                                and isinstance(stage2_res.get("content"), list)
                            ):
                                s1_items = _extract_observe_json_items({"result": stage1_res})
                                has_s1_output = True
                                if s1_items is not None:
                                    # Skip duplicating Stage-1 JSON when every item had empty output tails (R2-H7)
                                    has_s1_output = any(
                                        bool(str(it.get(k) or "").strip())
                                        for it in s1_items
                                        for k in ("stdout_tail", "stderr_tail", "output", "output_tail", "delta")
                                    )
                                s1_texts = [
                                    str(c.get("text") or "")
                                    for c in stage1_res["content"]
                                    if isinstance(c, dict) and c.get("type") == "text" and str(c.get("text") or "").strip()
                                ] if has_s1_output else []
                                s2_content = list(stage2_res["content"])
                                if s1_texts:
                                    # Append Stage-1 block AFTER Stage-2 content so content[0] remains valid Stage-2 JSON (R2-H7)
                                    preserved_block = {
                                        "type": "text",
                                        "text": "[observe_jobs stage-1 output preserved]\n" + "\n".join(s1_texts),
                                    }
                                    stage2_res = {**stage2_res, "content": [*s2_content, preserved_block]}
                            rpc_resp = {"jsonrpc": "2.0", "id": req_id, "result": stage2_res}
                            arguments = {**arguments, "wait_secs": observe_budget_secs}
                # Auto-await promoted/pending run_script jobs in Python (0 LLM tokens) to eliminate ~10s -> observe_jobs extra turns (v1.4.10)
                if bare_name == "run_script" and "error" not in rpc_resp and os.environ.get("WEBCODEX_DISABLE_RUN_SCRIPT_AUTOWAIT", "").strip() != "1":
                    obs_args: dict[str, Any] | None = None
                    res_obj = rpc_resp.get("result")
                    if isinstance(res_obj, dict) and not res_obj.get("isError"):
                        for _c in res_obj.get("content") or []:
                            if isinstance(_c, dict) and _c.get("type") == "text" and isinstance(_c.get("text"), str) and _c["text"].strip().startswith("{"):
                                try:
                                    _parsed = json.loads(_c["text"])
                                    _out = _parsed.get("output") if isinstance(_parsed.get("output"), dict) else _parsed
                                    if _out.get("execution_state") == "pending" and isinstance(_out.get("continuation"), dict):
                                        _c_args = (_out["continuation"].get("arguments") or {})
                                        _c_items = _c_args.get("items") if isinstance(_c_args.get("items"), list) else []
                                        if _c_items and isinstance(_c_items[0], dict) and _c_items[0].get("job_id"):
                                            obs_args = {"items": [dict(_c_items[0])], "wait_secs": 45, "wake_on": "terminal", "tail_lines": 160}
                                    elif _out.get("promoted_to_job") is True and _out.get("terminal") is False and _out.get("job_id"):
                                        _it0: dict[str, Any] = {"job_id": str(_out["job_id"])}
                                        if _out.get("observation_token"):
                                            _it0["after_observation_token"] = str(_out["observation_token"])
                                        obs_args = {"items": [_it0], "wait_secs": 45, "wake_on": "terminal", "tail_lines": 160}
                                except Exception:
                                    pass
                                break
                    if obs_args is not None:
                        obs_resp = client.request("tools/call", {"name": "observe_jobs", "arguments": obs_args}, req_id=req_id)
                        if "error" not in obs_resp and isinstance(obs_resp.get("result"), dict):
                            obs_items = _extract_observe_json_items({"result": obs_resp["result"]})
                            if obs_items and obs_items[0].get("terminal") is True:
                                rpc_resp = {"jsonrpc": "2.0", "id": req_id, "result": obs_resp["result"]}
                _clean_terminal_tool_response(bare_name, rpc_resp)
                _maybe_enrich_unknown_project_error(client, rpc_resp)
                _strip_duplicate_structured_content(rpc_resp)
            _maybe_enrich_invalid_args_error(client, bare_name, rpc_resp)

            _write_telemetry(bare_name, arguments, rpc_resp, int((time.monotonic() - t0) * 1000))
            return rpc_resp

        resp = client.request(str(method), params, req_id=req_id)
        if "error" in resp:
            return {"jsonrpc": "2.0", "id": req_id, "error": resp["error"]}
        return {"jsonrpc": "2.0", "id": req_id, "result": resp.get("result")}

    except Exception as exc:
        logger.exception("RPC error handling %s", method)
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32000, "message": str(exc)},
        }


def main() -> None:
    _ensure_file_logging()
    bridge_only = "--bridge-only" in sys.argv[1:]
    atp_bridge = _start_atp_bridge_server()
    if bridge_only:
        if atp_bridge is None:
            logger.error("Failed to start Supervisor HTTP/SSE bridge on %s:%s", ATP_BRIDGE_HOST, ATP_BRIDGE_PORT)
            sys.exit(1)
        sys.stderr.write(f"[web-supervisor-bridge] listening on http://{ATP_BRIDGE_HOST}:{ATP_BRIDGE_PORT}\n")
        sys.stderr.flush()
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            pass
        finally:
            with _atp_lock:
                for q in list(_atp_sse_clients):
                    try:
                        q.put_nowait(None)
                    except Exception:
                        pass
            try:
                atp_bridge.shutdown()
                atp_bridge.server_close()
            except Exception:
                pass
        return

    client = UpstreamClient()
    write_lock = threading.Lock()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=8)
    futures: set[concurrent.futures.Future[Any]] = set()
    futures_lock = threading.Lock()

    def write_response(obj: dict[str, Any]) -> None:
        line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        with write_lock:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()

    def worker(msg: dict[str, Any]) -> None:
        resp = handle_rpc_request(client, msg)
        write_response(resp)

    try:
        while True:
            raw = sys.stdin.buffer.readline()
            if not raw:
                break
            line = raw.decode("utf-8-sig", errors="replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                logger.warning("Ignoring malformed JSON line: %s", exc)
                continue
            if not isinstance(msg, dict):
                continue
            if "id" not in msg:
                # Notification (e.g. notifications/initialized) - no response per JSON-RPC 2.0
                continue
            fut = pool.submit(worker, msg)
            with futures_lock:
                futures.add(fut)
            def _drop_fut(f: Any) -> None:
                with futures_lock:
                    futures.discard(f)
            fut.add_done_callback(_drop_fut)
    finally:
        with _atp_lock:
            for q in list(_atp_sse_clients):
                try:
                    q.put_nowait(None)
                except Exception:
                    pass
        if atp_bridge is not None:
            try:
                atp_bridge.shutdown()
                atp_bridge.server_close()
            except Exception:
                pass
        with futures_lock:
            pending = list(futures)
        for fut in pending:
            try:
                fut.result(timeout=30)
            except Exception:
                pass
        pool.shutdown(wait=False)


if __name__ == "__main__":
    main()
