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

_CUSTOM_BASE_DIR = (os.environ.get("MCP_SUPERASSISTANT_DIR") or "").strip()
LOG_DIR = Path(_CUSTOM_BASE_DIR).expanduser() if _CUSTOM_BASE_DIR else (Path.home() / "mcp-superassistant")
LOG_FILE = LOG_DIR / "webcodex-media-facade.log"
TELEMETRY_FILE = LOG_DIR / "tool-telemetry.jsonl"
TELEMETRY_MAX_BYTES = 20 * 1024 * 1024

_telemetry_lock = threading.Lock()
_last_call_ts: float | None = None

ATP_BRIDGE_HOST = os.environ.get("ATP_BRIDGE_HOST", "127.0.0.1").strip() or "127.0.0.1"
ATP_BRIDGE_PORT = int(os.environ.get("ATP_BRIDGE_PORT", "17755") or "17755")
SUPERVISOR_TOKEN_FILE = LOG_DIR / "supervisor-bridge.token"


def _load_or_create_supervisor_token() -> str:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        if SUPERVISOR_TOKEN_FILE.exists():
            tok = SUPERVISOR_TOKEN_FILE.read_text(encoding="utf-8", errors="replace").strip()
            if len(tok) >= 24:
                return tok
        tok = secrets.token_hex(24)
        SUPERVISOR_TOKEN_FILE.write_text(tok, encoding="utf-8")
        return tok
    except Exception:
        return secrets.token_hex(24)


SUPERVISOR_BRIDGE_TOKEN = _load_or_create_supervisor_token()

_atp_lock = threading.Lock()
_atp_sse_clients: list[queue.Queue[str | None]] = []
_atp_tabs: list[dict[str, Any]] = []
_atp_ext_last_seen: float = 0.0
_atp_turn_done_seq: int = 0
_atp_pending: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
_sup_pending: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
_sup_heartbeats: dict[int, dict[str, Any]] = {}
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


def _start_atp_bridge_server() -> ThreadingHTTPServer | None:
    class _AtpBridgeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            logger.debug("[ATP-BRIDGE] " + format, *args)

        def _is_extension_origin(self) -> bool:
            origin = str(self.headers.get("Origin") or "").strip()
            if not origin:
                return True
            low = origin.lower()
            return low.startswith("chrome-extension://") or low.startswith("extension://") or low.startswith("moz-extension://")

        def _send_cors_headers(self) -> None:
            origin = str(self.headers.get("Origin") or "").strip()
            if origin and self._is_extension_origin():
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

        def _check_supervisor_auth(self, require_token: bool = False) -> bool:
            if not self._is_extension_origin():
                self._send_json(403, {"ok": False, "error": "forbidden_origin"})
                return False
            if require_token:
                got = str(self.headers.get("X-Supervisor-Token") or "").strip()
                if not got or not secrets.compare_digest(got, SUPERVISOR_BRIDGE_TOKEN):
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
                    },
                )
                return

            if path_only == "/supervisor/net_events":
                if not self._check_supervisor_auth(require_token=False):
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
                        events = [ev for ev in (ring or []) if int(ev.get("eventSeq") or 0) > since_seq]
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

            if path_only == "/supervisor/full_reply":
                if not self._check_supervisor_auth(require_token=False):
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
                if not self._check_supervisor_auth(require_token=False):
                    return
                tab_id = body.get("tabId")
                now_ts = time.time()
                with _atp_lock:
                    _atp_ext_last_seen = now_ts
                    if isinstance(tab_id, int) and not isinstance(tab_id, bool):
                        snap = dict(body)
                        snap["updatedAt"] = now_ts
                        _sup_heartbeats[tab_id] = snap
                        net = body.get("network")
                        if isinstance(net, dict) and net:
                            net_copy = dict(net)
                            net_copy["updatedAt"] = now_ts
                            _sup_net_signals[tab_id] = net_copy
                    stale = [k for k, v in _sup_heartbeats.items() if now_ts - float(v.get("updatedAt", 0.0)) > 300.0]
                    for k in stale:
                        _sup_heartbeats.pop(k, None)
                self._send_json(200, {"ok": True})
                return

            if path_only == "/supervisor/net_event":
                if not self._check_supervisor_auth(require_token=False):
                    return
                tab_id = body.get("tabId")
                if not isinstance(tab_id, int) or isinstance(tab_id, bool) or tab_id <= 0:
                    self._send_json(400, {"ok": False, "error": "invalid_tab_id"})
                    return
                now_ts = time.time()
                sig = body.get("signal") if isinstance(body.get("signal"), dict) else {}
                full_reply = body.get("fullReplyText")
                with _atp_lock:
                    _atp_ext_last_seen = now_ts
                    prev_seq = int(_sup_net_seq.get(tab_id, 0))
                    raw_seq = sig.get("eventSeq") if sig.get("eventSeq") is not None else body.get("eventSeq")
                    inc_seq = 0
                    if raw_seq is not None and not isinstance(raw_seq, bool):
                        try:
                            inc_seq = max(0, int(raw_seq))
                        except (TypeError, ValueError):
                            inc_seq = 0
                    next_seq = max(prev_seq + 1, inc_seq)
                    _sup_net_seq[tab_id] = next_seq

                    norm_sig = dict(sig)
                    norm_sig["eventSeq"] = next_seq
                    norm_sig["updatedAt"] = now_ts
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
                self._send_json(200, {"ok": True, "tabId": tab_id, "eventSeq": next_seq})
                return

            if path_only == "/supervisor/ack":
                if not self._check_supervisor_auth(require_token=False):
                    return
                req_id = str(body.get("requestId") or "").strip()
                with _atp_lock:
                    _atp_ext_last_seen = time.time()
                    entry = _sup_pending.get(req_id)
                    if entry is not None:
                        ev, box = entry
                        box.update(body)
                        ev.set()
                self._send_json(200, {"ok": True})
                return

            if path_only == "/supervisor/rpc":
                if not self._check_supervisor_auth(require_token=True):
                    return
                action = str(body.get("action") or "").strip()
                if not action:
                    self._send_json(400, {"ok": False, "error": "missing_action"})
                    return
                # Clear stale error signals, reply cache & read_files dedup cache on reload / session reset
                rpc_tid = body.get("tabId")
                if action in ("reload_worker", "new_session", "new_app") and isinstance(rpc_tid, int) and not isinstance(rpc_tid, bool) and rpc_tid > 0:
                    _clear_read_files_dedup_cache()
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
                    elif itype == "image" and isinstance(item.get("data"), str):
                        resp_image_count += 1
                        meta = item.get("_meta") if isinstance(item.get("_meta"), dict) else {}
                        resp_image_bytes += int(meta.get("byte_size") or (len(item["data"]) * 3 // 4))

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
            **_summarize_tool_call(tool_name, arguments),
        }
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            if TELEMETRY_FILE.exists() and TELEMETRY_FILE.stat().st_size > TELEMETRY_MAX_BYTES:
                bak = TELEMETRY_FILE.with_suffix(".jsonl.1")
                if bak.exists():
                    bak.unlink()
                TELEMETRY_FILE.rename(bak)
            with TELEMETRY_FILE.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception as exc:
            logger.debug("Telemetry write skipped: %s", exc)

logger = logging.getLogger("webcodex-media-facade")
logger.setLevel(logging.INFO)
_stderr_handler = logging.StreamHandler(sys.stderr)
_stderr_handler.setFormatter(logging.Formatter("[facade %(asctime)s] %(levelname)s: %(message)s"))
logger.addHandler(_stderr_handler)
try:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    _file_handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
    _file_handler.setFormatter(logging.Formatter("[facade %(asctime)s] %(levelname)s: %(message)s"))
    logger.addHandler(_file_handler)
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
        "Apply exact unique text replacement(s) to a local project file (atomic write, UTF-8/EOL preserved, "
        "Python syntax check, 0ms governance lock enforcement). Prefer over run_script for source edits."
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


def _is_observe_still_running(rpc_resp: dict[str, Any]) -> bool:
    if "error" in rpc_resp:
        return False
    res = rpc_resp.get("result")
    if not isinstance(res, dict) or res.get("isError"):
        return False
    texts = [
        item.get("text", "")
        for item in (res.get("content") or [])
        if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)
    ]
    joined = "\n".join(texts).lower()
    if not joined.strip():
        return False
    # If any terminal indicator appears, stop immediately and return to the model.
    if re.search(r"\b(completed|succeeded|failed|cancelled|canceled|timed_out|timeout|exited)\b", joined):
        return False
    if '"terminal": true' in joined or "terminal: true" in joined:
        return False
    # Continue only when explicitly still running / queued / pending.
    return bool(re.search(r"\b(running|in_progress|queued|pending)\b", joined))


def _update_observe_tokens(arguments: dict[str, Any], rpc_resp: dict[str, Any]) -> dict[str, Any]:
    res = rpc_resp.get("result")
    if not isinstance(res, dict):
        return arguments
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
    items = arguments.get("items")
    if isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict):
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

    def _headers(self, session_id: str | None = None) -> dict[str, str]:
        hdrs = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        surface = os.environ.get("WEBCODEX_MCP_SURFACE", "").strip()
        if surface:
            hdrs["X-WebCodex-MCP-Surface"] = surface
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

    def request(self, method: str, params: dict[str, Any] | None = None, req_id: Any = 1) -> dict[str, Any]:
        sid = self._ensure_session()
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params

        for attempt in range(2):
            resp = self._http.post(UPSTREAM_URL, headers=self._headers(sid), json=payload)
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

    def list_projects(self, force_refresh: bool = False) -> list[dict[str, str]]:
        now = time.monotonic()
        with self._lock:
            if not force_refresh and self._projects_cache and (now - self._projects_cached_at) < 30.0:
                return list(self._projects_cache)

        entries: list[dict[str, str]] = []
        try:
            res = self.request(
                "tools/call",
                {"name": "list_projects", "arguments": {"summary_only": False, "limit": 100}},
                req_id="facade_list_projects",
            )
            result = res.get("result") or {}
            if not result.get("isError"):
                for item in result.get("content") or []:
                    if item.get("type") == "text" and isinstance(item.get("text"), str):
                        for line in item["text"].splitlines():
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
        for force in (False, True):
            projects = self.list_projects(force_refresh=force)
            for entry in projects:
                full_id = entry["full_id"]
                short_id = full_id.split(":")[-1]
                if needle in (entry["ref"], full_id, short_id, entry["name"]):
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


def handle_read_tool_manifest(client: UpstreamClient, arguments: dict[str, Any]) -> dict[str, Any]:
    tool_name = str(arguments.get("tool_name") or "").strip() if isinstance(arguments, dict) else ""
    bare_name = tool_name.split(".")[-1] if "." in tool_name else tool_name
    if bare_name in LOCAL_TOOLS:
        tool_def = LOCAL_TOOLS[bare_name]
        manifest_text = (
            f"{bare_name}\n"
            f"route: {{\"primary\": {{\"mode\": \"direct\", \"tool\": \"{bare_name}\"}}}}\n"
            f"annotations:\n"
            f"  readOnlyHint: true\n"
            f"  destructiveHint: false\n"
            f"  idempotentHint: true\n"
            f"  openWorldHint: false\n"
            f"description: {tool_def['description']}\n"
            f"inputSchema: {json.dumps(tool_def['inputSchema'], ensure_ascii=False)}\n"
        )
        return {"content": [{"type": "text", "text": manifest_text}], "isError": False}

    upstream_resp = client.request(
        "tools/call",
        {"name": "read_tool_manifest", "arguments": arguments},
        req_id="facade_read_tool_manifest",
    )
    if "error" in upstream_resp:
        raise RuntimeError(str(upstream_resp["error"]))
    result = upstream_resp.get("result") or {}
    query = str(arguments.get("query") or "").lower() if isinstance(arguments, dict) else ""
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
    target = str(abs_path)
    with _READ_DEDUP_LOCK:
        stale = [k for k in _READ_FILES_DEDUP_CACHE if any(isinstance(it, tuple) and it and it[0] == target for it in (k[2] if len(k) > 2 else ()))]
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
    fd, tmp_name = tempfile.mkstemp(prefix=".patch_file_", dir=str(abs_path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(final_bytes)
        os.replace(tmp_name, abs_path)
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
_READ_DEDUP_TTL_SEC = float(os.environ.get("WEBCODEX_READ_DEDUP_TTL_SEC", "900") or "900")
_READ_DEDUP_MIN_BYTES = int(os.environ.get("WEBCODEX_READ_DEDUP_MIN_BYTES", "12288") or "12288")
_READ_LARGE_TIP_BYTES = int(os.environ.get("WEBCODEX_READ_LARGE_TIP_BYTES", "61440") or "61440")


def _clear_read_files_dedup_cache() -> None:
    with _READ_DEDUP_LOCK:
        _READ_FILES_DEDUP_CACHE.clear()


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
    Only returns a key when session_id is non-empty AND every requested file exists on disk
    with readable (mtime_ns, size), guaranteeing zero stale stubs across edits or session rotations.
    """
    session_id = str(arguments.get("session_id") or "").strip()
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
            if any(it.get(k) is not None for k in ("start_line", "end_line", "max_lines", "line_range")):
                has_line_range = True

    if not session_id or not project or arguments.get("force_reread"):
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
        sig_items.append(
            (
                str(fp),
                int(st.st_mtime_ns),
                int(st.st_size),
                it.get("start_line"),
                it.get("end_line"),
                it.get("max_lines"),
                bool(arguments.get("with_line_numbers", False)),
                arguments.get("max_result_bytes"),
            )
        )
    return ((session_id, str(root), tuple(sig_items)), paths, has_line_range)


def _maybe_enrich_unknown_project_error(client: UpstreamClient, rpc_resp: dict[str, Any]) -> None:
    """Attach available project IDs onto unknown_project errors so models never waste retries guessing."""
    res = rpc_resp.get("result")
    if not isinstance(res, dict):
        return
    content = res.get("content")
    if not isinstance(content, list):
        return
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
            if "unknown_project" in item["text"] and "available_projects" not in item["text"]:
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
                if isinstance(sw, int) and not isinstance(sw, bool) and 1 <= sw < 55:
                    arguments = {**arguments, "sync_wait_secs": 55}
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
                rpc_resp = {"jsonrpc": "2.0", "id": req_id, "result": handle_read_tool_manifest(client, arguments)}
            elif bare_name == "read_code_outline":
                rpc_resp = {"jsonrpc": "2.0", "id": req_id, "result": handle_read_code_outline(client, arguments)}
            elif bare_name == "patch_file":
                rpc_resp = {"jsonrpc": "2.0", "id": req_id, "result": handle_patch_file(client, arguments)}
            elif bare_name == "read_files" and read_dedup_key is not None:
                hit_entry: dict[str, Any] | None = None
                now_mono = time.monotonic()
                with _READ_DEDUP_LOCK:
                    cand = _READ_FILES_DEDUP_CACHE.get(read_dedup_key)
                    if cand and (now_mono - float(cand.get("ts") or 0.0)) <= _READ_DEDUP_TTL_SEC:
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
                    _maybe_enrich_unknown_project_error(client, rpc_resp)
            else:
                resp = client.request("tools/call", forward_params, req_id=req_id)
                if "error" in resp:
                    rpc_resp = {"jsonrpc": "2.0", "id": req_id, "error": resp["error"]}
                else:
                    rpc_resp = {"jsonrpc": "2.0", "id": req_id, "result": resp.get("result")}

                # Stage 2 local continuation if observe_jobs hit the ~55s Host cap while still running
                if bare_name == "observe_jobs" and observe_budget_secs >= 70 and _is_observe_still_running(rpc_resp):
                    elapsed = time.monotonic() - t0
                    remaining = int(observe_budget_secs - elapsed)
                    if remaining >= 15:
                        next_args = _update_observe_tokens(arguments, rpc_resp)
                        next_args = {**next_args, "wait_secs": min(52, remaining)}
                        resp2 = client.request("tools/call", {**params, "arguments": next_args}, req_id=req_id)
                        if "error" not in resp2 and "result" in resp2:
                            rpc_resp = {"jsonrpc": "2.0", "id": req_id, "result": resp2.get("result")}
                            arguments = {**arguments, "wait_secs": observe_budget_secs}
                _clean_terminal_tool_response(bare_name, rpc_resp)
                _maybe_enrich_unknown_project_error(client, rpc_resp)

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
