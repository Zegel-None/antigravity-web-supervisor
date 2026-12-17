# -*- coding: utf-8 -*-
"""Tests for mcp/transport/cdp_observer.py (pure stdlib RFC6455 WS CDP sidecar)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MCP_DIR = ROOT / "mcp"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

from transport.cdp_observer import (  # noqa: E402
    CdpObserverManager,
    CdpTabObserver,
    MinimalWSClient,
    read_devtools_active_port,
    redact_url,
)

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_server_send_text(conn: socket.socket, text: str) -> None:
    payload = text.encode("utf-8")
    header = bytearray([0x81])
    n = len(payload)
    if n < 126:
        header.append(n)
    elif n < 65536:
        header.append(126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", n))
    conn.sendall(bytes(header) + payload)


def _ws_server_recv_frame(conn: socket.socket) -> tuple[int, bytes]:
    def _exact(k: int) -> bytes:
        buf = bytearray()
        while len(buf) < k:
            ch = conn.recv(k - len(buf))
            if not ch:
                raise EOFError("closed")
            buf.extend(ch)
        return bytes(buf)

    b0, b1 = _exact(2)
    opcode = b0 & 0x0F
    masked = (b1 & 0x80) != 0
    length = b1 & 0x7F
    if length == 126:
        length = struct.unpack("!H", _exact(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _exact(8))[0]
    mask = _exact(4) if masked else b""
    payload = _exact(length) if length > 0 else b""
    if masked:
        payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return opcode, payload


def _start_mock_cdp_ws_server(events_to_push: list[dict[str, Any]]) -> tuple[socket.socket, int, list[dict[str, Any]], threading.Event]:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)
    port = srv.getsockname()[1]
    received_cmds: list[dict[str, Any]] = []
    pushed_done = threading.Event()

    def _serve() -> None:
        try:
            conn, _ = srv.accept()
            conn.settimeout(5.0)
            req = b""
            while b"\r\n\r\n" not in req:
                req += conn.recv(4096)
            key = ""
            for ln in req.decode("iso-8859-1").split("\r\n"):
                if ln.lower().startswith("sec-websocket-key:"):
                    key = ln.split(":", 1)[1].strip()
            accept = base64.b64encode(hashlib.sha1((key + _GUID).encode("ascii")).digest()).decode("ascii")
            conn.sendall(
                f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode("ascii")
            )
            # Read the 4 startup commands (Network.enable, Runtime.enable, Page.enable, Emulation.setFocusEmulationEnabled)
            for _ in range(4):
                op, data = _ws_server_recv_frame(conn)
                if op == 1:
                    cmd = json.loads(data.decode("utf-8"))
                    received_cmds.append(cmd)
                    _ws_server_send_text(conn, json.dumps({"id": cmd["id"], "result": {}}))
            # Push test CDP events
            for ev in events_to_push:
                _ws_server_send_text(conn, json.dumps(ev))
                time.sleep(0.02)
            pushed_done.set()
            time.sleep(0.6)
            conn.close()
        except Exception:
            pushed_done.set()
        finally:
            try:
                srv.close()
            except Exception:
                pass

    threading.Thread(target=_serve, daemon=True).start()
    return srv, port, received_cmds, pushed_done


def test_devtools_active_port_and_redaction() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "DevToolsActivePort"
        p.write_text("9222\n/devtools/browser/abc-123\n", encoding="utf-8")
        res = read_devtools_active_port(tmp)
        assert res == (9222, "/devtools/browser/abc-123")

    assert redact_url("https://user:pass@aistudio.google.com/apps/123?key=SECRET#frag") == "https://aistudio.google.com/apps/123?..."

    # Hard security check: non-loopback ws:// must be rejected
    bad_ws = MinimalWSClient("ws://192.168.1.50:9222/devtools/page/1")
    try:
        bad_ws.connect()
        raise AssertionError("Non-loopback WS should be rejected")
    except ValueError:
        pass


def test_cdp_tab_observer_429_and_crash_events() -> None:
    events = [
        {
            "method": "Network.requestWillBeSent",
            "params": {
                "requestId": "req-1",
                "request": {
                    "url": "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.AppletGenerationService/StreamRunAgentTask?key=SECRET",
                    "postData": "payload-data-123",
                },
            },
        },
        {
            "method": "Network.responseReceived",
            "params": {
                "requestId": "req-1",
                "response": {"status": 429, "headers": {"Retry-After": "90"}},
            },
        },
        {
            "method": "Runtime.exceptionThrown",
            "params": {
                "exceptionDetails": {"text": "Uncaught TypeError", "exception": {"description": "TypeError: boom"}},
            },
        },
        {
            "method": "Network.loadingFinished",
            "params": {"requestId": "req-1", "encodedDataLength": 512},
        },
    ]
    _srv, port, cmds, done = _start_mock_cdp_ws_server(events)
    obs = CdpTabObserver("tgt-1", f"ws://127.0.0.1:{port}/devtools/page/tgt-1", url="https://aistudio.google.com/apps/abc")
    assert obs.start() is True
    try:
        assert done.wait(timeout=3.0)
        time.sleep(0.15)
        methods = [c["method"] for c in cmds]
        assert "Network.enable" in methods
        assert "Emulation.setFocusEmulationEnabled" in methods

        sig = obs.get_signal()
        assert sig.source == "cdp"
        assert sig.http_status == 429
        assert sig.retry_after_sec == 90.0
        assert sig.phase == "http_error"
        assert sig.rpc_method == "StreamRunAgentTask"
        assert sig.request_size_bytes == len("payload-data-123")

        snap = obs.snapshot()
        assert len(snap["recentConsoleErrors"]) == 1
        assert "TypeError: boom" in snap["recentConsoleErrors"][0]["text"]
    finally:
        obs.dispose()


def test_cdp_tab_observer_crash_and_spa_navigation() -> None:
    events = [
        {
            "method": "Network.requestWillBeSent",
            "params": {
                "requestId": "req-2",
                "request": {"url": "https://gemini.google.com/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate"},
            },
        },
        {
            "method": "Network.dataReceived",
            "params": {"requestId": "req-2", "dataLength": 4096},
        },
        # SPA navigation (navigatedWithinDocument) must NOT wipe inflight/signal
        {
            "method": "Page.navigatedWithinDocument",
            "params": {"frameId": "main", "url": "https://gemini.google.com/app/chat-2"},
        },
        {"method": "Inspector.targetCrashed", "params": {}},
    ]
    _srv, port, _cmds, done = _start_mock_cdp_ws_server(events)
    obs = CdpTabObserver("tgt-2", f"ws://127.0.0.1:{port}/devtools/page/tgt-2", url="https://gemini.google.com/app")
    assert obs.start() is True
    try:
        assert done.wait(timeout=3.0)
        time.sleep(0.15)
        sig = obs.get_signal()
        assert sig.crashed is True
        assert obs.snapshot()["crashed"] is True
    finally:
        obs.dispose()


def test_cdp_manager_silent_degradation_when_disabled_or_unreachable() -> None:
    prev = os.environ.get("WEB_SUPERVISOR_CDP_ENABLED")
    try:
        os.environ["WEB_SUPERVISOR_CDP_ENABLED"] = "0"
        mgr = CdpObserverManager(browser_url="http://127.0.0.1:19999")
        sig, meta = mgr.get_signal_for_url("https://gemini.google.com/app")
        assert sig.source == "none"
        assert meta["cdpAttached"] is False
        assert mgr.status()["enabled"] is False

        os.environ["WEB_SUPERVISOR_CDP_ENABLED"] = "auto"
        mgr2 = CdpObserverManager(browser_url="http://127.0.0.1:19999")
        sig2, meta2 = mgr2.get_signal_for_url("https://gemini.google.com/app")
        assert sig2.source == "none"
        assert meta2["cdpAvailable"] is False
    finally:
        if prev is None:
            os.environ.pop("WEB_SUPERVISOR_CDP_ENABLED", None)
        else:
            os.environ["WEB_SUPERVISOR_CDP_ENABLED"] = prev


def test_ws_atomic_frame_parsing_against_partial_reads() -> None:
    ws = MinimalWSClient("ws://127.0.0.1:9222/devtools/page/1")
    payload = b'{"hello":"world-partial"}'
    frame = bytes([0x81, len(payload)]) + payload
    # Feed byte by byte: _try_pop_frame must return None until the entire frame arrives, never corrupting buffer!
    for i in range(len(frame) - 1):
        ws._recv_buf.append(frame[i])
        assert ws._try_pop_frame() is None
        assert len(ws._recv_buf) == i + 1
    ws._recv_buf.append(frame[-1])
    popped = ws._try_pop_frame()
    assert popped == (True, 0x1, payload)
    assert len(ws._recv_buf) == 0

    # Regression Audit-B4: oversized frame (>16MiB) must raise ConnectionError immediately
    ws2 = MinimalWSClient("ws://127.0.0.1:9222/devtools/page/1")
    ws2._recv_buf.extend(bytes([0x81, 127]) + struct.pack("!Q", 64 * 1024 * 1024))
    try:
        ws2._try_pop_frame()
        raise AssertionError("Oversized frame must be rejected")
    except ConnectionError:
        pass

    # Regression Audit-B1: LoadCodeAssistantInteractionHistory / batchexecute must NOT clobber streaming state
    obs = CdpTabObserver("t-bg", "ws://127.0.0.1:9222/devtools/page/1")
    obs._handle_cdp_event(
        "Network.requestWillBeSent",
        {"requestId": "gen-1", "request": {"url": "https://alkalimakersuite-pa.clients6.google.com/$rpc/StreamRunAgentTask"}},
    )
    obs._handle_cdp_event("Network.dataReceived", {"requestId": "gen-1", "dataLength": 1024})
    assert obs.get_signal().phase == "streaming"
    # Background history read & batchexecute are ignored completely
    obs._handle_cdp_event(
        "Network.requestWillBeSent",
        {"requestId": "hist-1", "request": {"url": "https://alkalimakersuite-pa.clients6.google.com/$rpc/LoadCodeAssistantInteractionHistory"}},
    )
    obs._handle_cdp_event("Network.loadingFinished", {"requestId": "hist-1", "encodedDataLength": 500})
    obs._handle_cdp_event(
        "Network.requestWillBeSent",
        {"requestId": "ui-1", "request": {"url": "https://gemini.google.com/_/BardChatUi/data/batchexecute"}},
    )
    obs._handle_cdp_event("Network.loadingFinished", {"requestId": "ui-1", "encodedDataLength": 200})
    assert obs.get_signal().phase == "streaming" and obs.get_signal().rpc_method == "StreamRunAgentTask"


if __name__ == "__main__":
    tests = [
        test_devtools_active_port_and_redaction,
        test_cdp_tab_observer_429_and_crash_events,
        test_cdp_tab_observer_crash_and_spa_navigation,
        test_cdp_manager_silent_degradation_when_disabled_or_unreachable,
        test_ws_atomic_frame_parsing_against_partial_reads,
    ]
    for fn in tests:
        fn()
    print(f"ALL CDP OBSERVER TESTS PASSED ({len(tests)}/{len(tests)})!")
