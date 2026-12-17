# -*- coding: utf-8 -*-
"""Tier-2 Optional Read-Only CDP Observer (pure Python stdlib, zero Node/Puppeteer).

Design synthesized from:
  - chrome-devtools-mcp (`BrowserManager.ts`, `PageCollector.ts`, `NetworkFormatter.ts`):
    DevToolsActivePort / browserUrl discovery, SPA-safe bounded Network & Console rings,
    transient retry, URL/header redaction, and safe dispose().
  - nanobrowser (`host/connection.ts`, `host/cdp-session.ts`):
    `Emulation.setFocusEmulationEnabled(true)` to eliminate background-tab throttling,
    bounded command timeouts, and clean detach recovery.

Graceful degradation invariant:
  If Edge/Chrome remote debugging is not enabled (or `WEB_SUPERVISOR_CDP_ENABLED=0`),
  this module silently reports `cdpAvailable=False` with zero errors and near-zero overhead
  (negative probe cached for 60s).
"""

from __future__ import annotations

import base64
import collections
import hashlib
import json
import os
import re
import socket
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .base import NetworkSignal

MAX_REQUESTS_PER_NAVIGATION = 500
MAX_CONSOLE_ERRORS = 120
MAX_WS_FRAME_BYTES = 16 * 1024 * 1024
DEFAULT_CDP_CONNECT_TIMEOUT_SEC = 2.0
DEFAULT_NEGATIVE_PROBE_TTL_SEC = 60.0

# Track ONLY generation/creation RPCs (exclude read-only history refreshes and generic UI batchexecute)
_AI_RPC_URL_RE = re.compile(
    r"(?:alkalimakersuite.*(?:StreamRunAgentTask|CodeAssistantOffline|CreateApplet|GenerateContent)"
    r"|BardFrontendService/StreamGenerate)",
    re.I,
)
_RPC_NAME_RE = re.compile(r"/([A-Za-z0-9_]+)(?:\?|$)")
_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def redact_url(url: str) -> str:
    """Strip userinfo, query string, and fragment from a URL before logging/telemetry."""
    try:
        parsed = urllib.parse.urlsplit(str(url or ""))
        if parsed.scheme not in ("http", "https", "ws", "wss"):
            return f"{parsed.scheme}:" if parsed.scheme else ""
        host = parsed.hostname or ""
        port = f":{parsed.port}" if parsed.port else ""
        q = "?..." if parsed.query else ""
        return f"{parsed.scheme}://{host}{port}{parsed.path}{q}"
    except Exception:
        return "(unreadable-url)"


def read_devtools_active_port(user_data_dir: str | Path) -> tuple[int, str] | None:
    """Parse Chromium's DevToolsActivePort file (port on line 1, ws path on line 2)."""
    try:
        port_file = Path(user_data_dir).expanduser() / "DevToolsActivePort"
        if not port_file.exists():
            return None
        lines = [ln.strip() for ln in port_file.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        if len(lines) < 2:
            return None
        port = int(lines[0])
        ws_path = lines[1]
        if port <= 0 or port > 65535 or not ws_path.startswith("/"):
            return None
        return port, ws_path
    except Exception:
        return None


def discover_cdp_targets(
    *,
    browser_url: str | None = None,
    user_data_dir: str | Path | None = None,
    timeout_sec: float = DEFAULT_CDP_CONNECT_TIMEOUT_SEC,
) -> list[dict[str, Any]]:
    """Discover inspectable page targets from a running local Edge/Chrome instance."""
    base_url = (browser_url or os.environ.get("WEB_SUPERVISOR_CDP_URL", "")).strip()
    if not base_url:
        udd = user_data_dir or os.environ.get("WEB_SUPERVISOR_CDP_USER_DATA_DIR", "").strip()
        if udd:
            parsed = read_devtools_active_port(udd)
            if parsed:
                base_url = f"http://127.0.0.1:{parsed[0]}"
        if not base_url:
            # Check standard local Edge/Chrome debugging port only if explicitly configured
            port_env = os.environ.get("WEB_SUPERVISOR_CDP_PORT", "").strip()
            if port_env.isdigit() and 1 <= int(port_env) <= 65535:
                base_url = f"http://127.0.0.1:{int(port_env)}"
            else:
                return []

    parsed_url = urllib.parse.urlsplit(base_url)
    if parsed_url.scheme not in ("http", "https") or parsed_url.hostname not in ("127.0.0.1", "localhost", "::1"):
        # Hard security invariant: only loopback CDP endpoints are permitted.
        return []

    endpoint = f"{parsed_url.scheme}://{parsed_url.netloc}/json/list"
    req = urllib.request.Request(endpoint, method="GET", headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            if not isinstance(data, list):
                return []
            out: list[dict[str, Any]] = []
            for item in data:
                if not isinstance(item, dict):
                    continue
                if item.get("type") != "page":
                    continue
                ws = str(item.get("webSocketDebuggerUrl") or "").strip()
                if not ws.startswith(("ws://127.0.0.1:", "ws://localhost:")):
                    continue
                out.append(
                    {
                        "id": str(item.get("id") or ""),
                        "title": str(item.get("title") or ""),
                        "url": str(item.get("url") or ""),
                        "wsUrl": ws,
                    }
                )
            return out
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return []


class MinimalWSClient:
    """Zero-dependency RFC 6455 loopback WebSocket client for CDP JSON-RPC."""

    def __init__(self, ws_url: str, *, timeout_sec: float = 5.0) -> None:
        self.ws_url = ws_url
        self.timeout_sec = timeout_sec
        self._sock: socket.socket | None = None
        self._send_lock = threading.Lock()
        self._recv_buf = bytearray()
        self._pending_fragments: list[bytes] = []
        self._closed = False

    def connect(self) -> None:
        parsed = urllib.parse.urlsplit(self.ws_url)
        if parsed.scheme != "ws":
            raise ValueError(f"Only loopback ws:// is supported, got: {parsed.scheme}")
        host = parsed.hostname or "127.0.0.1"
        if host not in ("127.0.0.1", "localhost"):
            raise ValueError(f"Refusing non-loopback CDP WebSocket host: {host}")
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        sock = socket.create_connection((host, port), timeout=self.timeout_sec)
        sock.settimeout(self.timeout_sec)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        sock.sendall(handshake)

        header_buf = bytearray()
        while b"\r\n\r\n" not in header_buf:
            chunk = sock.recv(4096)
            if not chunk:
                sock.close()
                raise ConnectionError("CDP WebSocket handshake closed early")
            header_buf.extend(chunk)
            if len(header_buf) > 32768:
                sock.close()
                raise ConnectionError("CDP WebSocket handshake header too large")

        sep = header_buf.index(b"\r\n\r\n")
        head_bytes = bytes(header_buf[:sep])
        leftover = header_buf[sep + 4 :]
        lines = head_bytes.decode("iso-8859-1", errors="replace").split("\r\n")
        if not lines or "101" not in lines[0]:
            sock.close()
            raise ConnectionError(f"CDP WebSocket upgrade failed: {lines[0] if lines else 'empty'}")

        expected_accept = base64.b64encode(hashlib.sha1((key + _GUID).encode("ascii")).digest()).decode("ascii")
        headers = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        if headers.get("sec-websocket-accept") != expected_accept:
            sock.close()
            raise ConnectionError("CDP WebSocket Sec-WebSocket-Accept mismatch")

        self._sock = sock
        self._recv_buf = bytearray(leftover)
        self._closed = False

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._closed or self._sock is None:
            raise ConnectionError("WebSocket is closed")
        mask = os.urandom(4)
        header = bytearray([0x80 | (opcode & 0x0F)])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", n))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        with self._send_lock:
            self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def send_ping(self, payload: bytes = b"ping") -> None:
        self._send_frame(0x9, payload)

    def _try_pop_frame(self) -> tuple[bool, int, bytes] | None:
        """Atomically parse one complete RFC 6455 frame from `_recv_buf` without partial consumption."""
        buf = self._recv_buf
        if len(buf) < 2:
            return None
        b0, b1 = buf[0], buf[1]
        fin = (b0 & 0x80) != 0
        opcode = b0 & 0x0F
        masked = (b1 & 0x80) != 0
        length = b1 & 0x7F
        offset = 2
        if length == 126:
            if len(buf) < 4:
                return None
            length = struct.unpack("!H", buf[2:4])[0]
            offset = 4
        elif length == 127:
            if len(buf) < 10:
                return None
            length = struct.unpack("!Q", buf[2:10])[0]
            offset = 10
        if length > MAX_WS_FRAME_BYTES:
            raise ConnectionError(f"WebSocket frame length {length} exceeds limit {MAX_WS_FRAME_BYTES}")
        mask_len = 4 if masked else 0
        total_needed = offset + mask_len + length
        if len(buf) < total_needed:
            if len(buf) > MAX_WS_FRAME_BYTES + 16:
                raise ConnectionError("WebSocket receive buffer exceeded limit")
            return None
        mask_key = bytes(buf[offset : offset + mask_len]) if masked else b""
        payload = bytes(buf[offset + mask_len : total_needed])
        del buf[:total_needed]
        if masked and mask_key:
            payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        return fin, opcode, payload

    def recv_text(self, *, timeout_sec: float = 1.0) -> str | None:
        """Read next complete text message safely (atomic frame parsing immune to mid-frame timeout)."""
        if self._closed or self._sock is None:
            raise ConnectionError("WebSocket is closed")
        self._sock.settimeout(timeout_sec)
        try:
            while True:
                frame = self._try_pop_frame()
                if frame is None:
                    chunk = self._sock.recv(8192)
                    if not chunk:
                        raise ConnectionError("WebSocket EOF")
                    self._recv_buf.extend(chunk)
                    continue
                fin, opcode, payload = frame
                if opcode == 0x8:  # Close
                    self.close()
                    raise ConnectionError("WebSocket closed by peer")
                if opcode == 0x9:  # Ping -> reply Pong
                    try:
                        self._send_frame(0xA, payload)
                    except Exception:
                        pass
                    continue
                if opcode == 0xA:  # Pong
                    continue
                if opcode in (0x1, 0x0):  # Text or Continuation
                    self._pending_fragments.append(payload)
                    if fin:
                        msg = b"".join(self._pending_fragments).decode("utf-8", errors="replace")
                        self._pending_fragments.clear()
                        return msg
        except socket.timeout:
            return None

    def close(self) -> None:
        self._closed = True
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


class CdpTabObserver:
    """Read-only CDP event collector attached to a single Edge/Chrome page target."""

    def __init__(
        self,
        target_id: str,
        ws_url: str,
        *,
        url: str = "",
        enable_focus_emulation: bool = True,
    ) -> None:
        self.target_id = target_id
        self.ws_url = ws_url
        self.url = url
        self.enable_focus_emulation = enable_focus_emulation

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._ws: MinimalWSClient | None = None
        self._thread: threading.Thread | None = None
        self._cmd_id = 0
        self._connected = False
        self._last_error = ""
        self._event_seq = 0

        # Bounded SPA-safe buffers (inspired by chrome-devtools-mcp PageCollector)
        self._inflight: dict[str, dict[str, Any]] = {}
        self._requests: collections.deque[dict[str, Any]] = collections.deque(maxlen=MAX_REQUESTS_PER_NAVIGATION)
        self._console_errors: collections.deque[dict[str, Any]] = collections.deque(maxlen=MAX_CONSOLE_ERRORS)
        self._crashed = False
        self._latest_signal = NetworkSignal()

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._connected

    def start(self) -> bool:
        try:
            ws = MinimalWSClient(self.ws_url, timeout_sec=3.0)
            ws.connect()
            self._ws = ws
            self._send_cmd("Network.enable", {"maxTotalBufferSize": 8 * 1024 * 1024, "maxResourceBufferSize": 2 * 1024 * 1024})
            self._send_cmd("Runtime.enable", {})
            self._send_cmd("Page.enable", {})
            if self.enable_focus_emulation:
                self._send_cmd("Emulation.setFocusEmulationEnabled", {"enabled": True})
            with self._lock:
                self._connected = True
                self._last_error = ""
            self._thread = threading.Thread(target=self._loop, name=f"cdp-obs-{self.target_id[:8]}", daemon=True)
            self._thread.start()
            return True
        except Exception as exc:
            with self._lock:
                self._connected = False
                self._last_error = str(exc)
            self.dispose()
            return False

    def _send_cmd(self, method: str, params: dict[str, Any]) -> int:
        if self._ws is None:
            return 0
        with self._lock:
            self._cmd_id += 1
            cid = self._cmd_id
        self._ws.send_text(json.dumps({"id": cid, "method": method, "params": params}))
        return cid

    def _loop(self) -> None:
        last_ping = time.monotonic()
        while not self._stop.is_set():
            ws = self._ws
            if ws is None:
                break
            try:
                msg_raw = ws.recv_text(timeout_sec=0.5)
                if msg_raw is None:
                    if time.monotonic() - last_ping >= 15.0:
                        ws.send_ping()
                        last_ping = time.monotonic()
                    continue
                msg = json.loads(msg_raw)
                if isinstance(msg, dict) and "method" in msg:
                    self._handle_cdp_event(str(msg["method"]), msg.get("params") or {})
            except Exception as exc:
                with self._lock:
                    self._connected = False
                    self._last_error = str(exc)
                break
        self.dispose()

    def _handle_cdp_event(self, method: str, params: dict[str, Any]) -> None:
        now = time.time()
        with self._lock:
            if method == "Inspector.targetCrashed":
                self._crashed = True
                self._event_seq += 1
                self._latest_signal = NetworkSignal(
                    source="cdp",
                    phase="network_failed",
                    error_message="CDP Inspector.targetCrashed",
                    event_seq=self._event_seq,
                    crashed=True,
                )
                return

            if method == "Page.frameNavigated":
                frame = params.get("frame") if isinstance(params.get("frame"), dict) else {}
                # Only rotate buffers on main-frame new-document navigation (ignore SPA same-doc routes)
                if not frame.get("parentId"):
                    self.url = str(frame.get("url") or self.url)
                    self._inflight.clear()
                    self._requests.clear()
                    self._crashed = False
                return

            if method == "Page.navigatedWithinDocument":
                # Keep observer URL synchronized across SPA pushState routes (e.g. /app -> /app/<id>) without clearing rings
                new_url = str(params.get("url") or "").strip()
                if new_url:
                    self.url = new_url
                return

            if method == "Runtime.exceptionThrown":
                details = params.get("exceptionDetails") if isinstance(params.get("exceptionDetails"), dict) else {}
                exc_obj = details.get("exception") if isinstance(details.get("exception"), dict) else {}
                text = str(exc_obj.get("description") or details.get("text") or "Runtime.exceptionThrown")[:260]
                self._console_errors.append({"ts": now, "text": text})
                return

            if method == "Network.requestWillBeSent":
                req_id = str(params.get("requestId") or "")
                req = params.get("request") if isinstance(params.get("request"), dict) else {}
                url = str(req.get("url") or "")
                if not req_id or not _AI_RPC_URL_RE.search(url):
                    return
                rpc_m = _RPC_NAME_RE.search(url)
                rpc_name = rpc_m.group(1) if rpc_m else "ai_rpc"
                post_data = req.get("postData")
                req_size = len(post_data.encode("utf-8", errors="ignore")) if isinstance(post_data, str) else 0
                rec = {
                    "requestId": req_id,
                    "url": redact_url(url),
                    "rpcMethod": rpc_name,
                    "startedAt": now,
                    "lastChunkAt": now,
                    "bytes": 0,
                    "status": None,
                    "retryAfterSec": None,
                    "requestSizeBytes": req_size,
                    "phase": "request_sent",
                }
                self._inflight[req_id] = rec
                self._requests.append(rec)
                self._event_seq += 1
                self._latest_signal = NetworkSignal(
                    source="cdp",
                    rpc_method=rpc_name,
                    phase="request_sent",
                    last_chunk_at=now,
                    event_seq=self._event_seq,
                    request_size_bytes=req_size,
                )
                return

            if method == "Network.responseReceived":
                req_id = str(params.get("requestId") or "")
                rec = self._inflight.get(req_id)
                if rec is None:
                    return
                resp = params.get("response") if isinstance(params.get("response"), dict) else {}
                status = int(resp.get("status") or 0) or None
                headers = resp.get("headers") if isinstance(resp.get("headers"), dict) else {}
                retry_after = None
                for hk, hv in headers.items():
                    if str(hk).lower() == "retry-after":
                        try:
                            retry_after = float(str(hv).strip())
                        except ValueError:
                            retry_after = None
                rec["status"] = status
                rec["retryAfterSec"] = retry_after
                rec["lastChunkAt"] = now
                phase = "http_error" if (status is not None and status >= 400) else "streaming"
                rec["phase"] = phase
                self._event_seq += 1
                self._latest_signal = NetworkSignal(
                    source="cdp",
                    rpc_method=rec["rpcMethod"],
                    phase=phase,  # type: ignore[arg-type]
                    http_status=status,
                    retry_after_sec=retry_after,
                    quota_kind="short" if status == 429 else "",
                    quota_detail=f"CDP HTTP {status} on {rec['rpcMethod']}" if (status and status >= 400) else "",
                    bytes_received=rec["bytes"],
                    last_chunk_at=now,
                    event_seq=self._event_seq,
                    request_size_bytes=rec["requestSizeBytes"],
                )
                return

            if method == "Network.dataReceived":
                req_id = str(params.get("requestId") or "")
                rec = self._inflight.get(req_id)
                if rec is None:
                    return
                delta = int(params.get("dataLength") or params.get("encodedDataLength") or 0)
                rec["bytes"] += max(0, delta)
                rec["lastChunkAt"] = now
                if rec.get("status") is None or int(rec["status"]) < 400:
                    rec["phase"] = "streaming"
                    self._event_seq += 1
                    self._latest_signal = NetworkSignal(
                        source="cdp",
                        rpc_method=rec["rpcMethod"],
                        phase="streaming",
                        http_status=rec.get("status"),
                        bytes_received=rec["bytes"],
                        last_chunk_at=now,
                        event_seq=self._event_seq,
                        request_size_bytes=rec["requestSizeBytes"],
                    )
                return

            if method == "Network.loadingFinished":
                req_id = str(params.get("requestId") or "")
                rec = self._inflight.pop(req_id, None)
                if rec is None:
                    return
                enc_len = int(params.get("encodedDataLength") or 0)
                rec["bytes"] = max(rec["bytes"], enc_len)
                status = rec.get("status")
                phase = "http_error" if (status is not None and status >= 400) else "completed"
                rec["phase"] = phase
                # If another generation RPC is still actively streaming, do not overwrite with a completed signal
                if phase == "completed" and any(
                    r.get("phase") in ("request_sent", "streaming") for r in self._inflight.values()
                ):
                    return
                self._event_seq += 1
                self._latest_signal = NetworkSignal(
                    source="cdp",
                    rpc_method=rec["rpcMethod"],
                    phase=phase,  # type: ignore[arg-type]
                    http_status=status,
                    retry_after_sec=rec.get("retryAfterSec"),
                    quota_kind="short" if status == 429 else "",
                    quota_detail=f"CDP HTTP {status} on {rec['rpcMethod']}" if (status and status >= 400) else "",
                    bytes_received=rec["bytes"],
                    last_chunk_at=now,
                    stream_completed_at=now,
                    event_seq=self._event_seq,
                    request_size_bytes=rec["requestSizeBytes"],
                )
                return

            if method == "Network.loadingFailed":
                req_id = str(params.get("requestId") or "")
                rec = self._inflight.pop(req_id, None)
                if rec is None:
                    return
                err_txt = str(params.get("errorText") or "Network.loadingFailed")
                rec["phase"] = "network_failed"
                self._event_seq += 1
                self._latest_signal = NetworkSignal(
                    source="cdp",
                    rpc_method=rec["rpcMethod"],
                    phase="network_failed",
                    http_status=rec.get("status"),
                    bytes_received=rec["bytes"],
                    last_chunk_at=now,
                    event_seq=self._event_seq,
                    request_size_bytes=rec["requestSizeBytes"],
                    error_message=err_txt,
                )
                return

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "targetId": self.target_id,
                "url": redact_url(self.url),
                "connected": self._connected,
                "crashed": self._crashed,
                "lastError": self._last_error,
                "inflightRpcCount": len(self._inflight),
                "recentConsoleErrors": list(self._console_errors)[-5:],
                "network": self._latest_signal.to_dict(),
            }

    def get_signal(self) -> NetworkSignal:
        with self._lock:
            return self._latest_signal

    def dispose(self) -> None:
        self._stop.set()
        ws = self._ws
        self._ws = None
        if ws is not None:
            ws.close()
        with self._lock:
            self._connected = False


class CdpObserverManager:
    """Lazy, zero-overhead manager attaching read-only CdpTabObservers to matched Edge tabs."""

    def __init__(
        self,
        *,
        browser_url: str | None = None,
        user_data_dir: str | Path | None = None,
        negative_probe_ttl_sec: float = DEFAULT_NEGATIVE_PROBE_TTL_SEC,
    ) -> None:
        self.browser_url = browser_url
        self.user_data_dir = user_data_dir
        self.negative_probe_ttl_sec = negative_probe_ttl_sec
        self._lock = threading.Lock()
        self._observers: dict[str, CdpTabObserver] = {}  # target_id -> observer
        self._last_negative_probe_at: float = 0.0
        self._available: bool = False

    def is_enabled(self) -> bool:
        flag = os.environ.get("WEB_SUPERVISOR_CDP_ENABLED", "auto").strip().lower()
        return flag not in ("0", "false", "no", "off")

    def _discover_if_needed(self, *, force: bool = False) -> list[dict[str, Any]]:
        if not self.is_enabled():
            return []
        now = time.monotonic()
        with self._lock:
            if not force and not self._available and (now - self._last_negative_probe_at) < self.negative_probe_ttl_sec:
                return []
        targets = discover_cdp_targets(browser_url=self.browser_url, user_data_dir=self.user_data_dir)
        with self._lock:
            if targets:
                self._available = True
            else:
                self._available = False
                self._last_negative_probe_at = now
        return targets

    def get_signal_for_url(self, tab_url: str) -> tuple[NetworkSignal, dict[str, Any]]:
        """Attach lazily to a matching CDP page target by URL and return (NetworkSignal, meta)."""
        if not tab_url or not self.is_enabled():
            return NetworkSignal(), {"cdpAttached": False, "cdpAvailable": False}

        norm_target = tab_url.split("#", 1)[0].rstrip("/")
        path_target = norm_target.split("?", 1)[0].rstrip("/")

        def _url_matches(candidate_url: str, *, allow_path_fallback: bool) -> bool:
            c_norm = candidate_url.split("#", 1)[0].rstrip("/")
            if c_norm == norm_target:
                return True
            if allow_path_fallback:
                c_path = c_norm.split("?", 1)[0].rstrip("/")
                return bool(c_path) and c_path == path_target
            return False

        with self._lock:
            for k, obs in list(self._observers.items()):
                if not obs.connected:
                    self._observers.pop(k, None)
                    continue
                if _url_matches(obs.url, allow_path_fallback=True):
                    snap = obs.snapshot()
                    return obs.get_signal(), {
                        "cdpAttached": True,
                        "cdpAvailable": True,
                        "crashed": snap["crashed"],
                        "inflightRpcCount": snap["inflightRpcCount"],
                        "recentConsoleErrors": snap["recentConsoleErrors"],
                    }

        targets = self._discover_if_needed()
        if not targets:
            return NetworkSignal(), {"cdpAttached": False, "cdpAvailable": False}

        matched = None
        for allow_fb in (False, True):
            for t in targets:
                if _url_matches(t["url"], allow_path_fallback=allow_fb):
                    matched = t
                    break
            if matched is not None:
                break
        if matched is None:
            return NetworkSignal(), {"cdpAttached": False, "cdpAvailable": True}

        tid = matched["id"]
        with self._lock:
            existing = self._observers.get(tid)
            if existing and existing.connected:
                snap = existing.snapshot()
                return existing.get_signal(), {
                    "cdpAttached": True,
                    "cdpAvailable": True,
                    "crashed": snap["crashed"],
                    "inflightRpcCount": snap["inflightRpcCount"],
                    "recentConsoleErrors": snap["recentConsoleErrors"],
                }

        obs = CdpTabObserver(tid, matched["wsUrl"], url=matched["url"])
        if not obs.start():
            return NetworkSignal(), {"cdpAttached": False, "cdpAvailable": True}
        with self._lock:
            old = self._observers.pop(tid, None)
            if old:
                old.dispose()
            self._observers[tid] = obs
        snap = obs.snapshot()
        return obs.get_signal(), {
            "cdpAttached": True,
            "cdpAvailable": True,
            "crashed": snap["crashed"],
            "inflightRpcCount": snap["inflightRpcCount"],
            "recentConsoleErrors": snap["recentConsoleErrors"],
        }

    def status(self, *, probe: bool = False) -> dict[str, Any]:
        if probe:
            self._discover_if_needed(force=True)
        with self._lock:
            attached = [obs.snapshot() for obs in self._observers.values() if obs.connected]
            return {
                "enabled": self.is_enabled(),
                "cdpAvailable": self._available,
                "attachedCount": len(attached),
                "attached": attached,
            }

    def dispose_all(self) -> None:
        with self._lock:
            obs_list = list(self._observers.values())
            self._observers.clear()
            self._available = False
        for obs in obs_list:
            obs.dispose()


_DEFAULT_CDP_MANAGER = CdpObserverManager()


def get_default_cdp_manager() -> CdpObserverManager:
    return _DEFAULT_CDP_MANAGER
