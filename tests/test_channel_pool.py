# -*- coding: utf-8 -*-
"""Tests for ChannelPool, mode_state v2 compatibility, protocol-level health signals,
bridge /supervisor/net_event + /supervisor/full_reply, and watch_worker sentinel un-truncation."""

from __future__ import annotations

import datetime
import json
import os
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MCP_DIR = ROOT / "mcp"
BRIDGE_DIR = ROOT / "bridge"
for p in (str(ROOT), str(MCP_DIR), str(BRIDGE_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import channel_pool  # noqa: E402
import mode_state  # noqa: E402
import supervisor_mcp as sup  # noqa: E402
import watch_worker as ww  # noqa: E402
from transport.base import NetworkSignal, TransportSnapshot  # noqa: E402


class _FakeAdapter:
    def __init__(self, adapter_id: str, kind: str) -> None:
        self.adapter_id = adapter_id
        self.adapter_kind = kind

    def manifest(self) -> dict[str, Any]:
        return {
            "id": self.adapter_id,
            "kind": self.adapter_kind,
            "supportsChannels": ["aistudio_build", "gemini", "api_playground"],
        }

    def list_slots(self) -> list[dict[str, Any]]:
        return []

    def inspect(self, slot_ref: str | int, **kwargs: Any) -> TransportSnapshot:
        return TransportSnapshot(ok=True, slot_id=str(slot_ref), adapter_kind=self.adapter_kind, channel_mode="gemini")  # type: ignore[arg-type]

    def dispatch(self, slot_ref: str | int, prompt: str, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True}

    def intervene(self, slot_ref: str | int, action: str, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True}

    def read_full_reply(self, slot_ref: str | int, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "text": ""}


def test_v1_state_synthesizes_default_pool() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        sf = Path(tmp) / "supervisor-mode.json"
        # Write a pure v1 state file without schemaVersion or pool
        v1 = {
            "mode": "direct",
            "boundTabs": {"directorTabId": 101, "workerTabId": 202},
            "handoffPath": "D:/proj/HANDOFF.md",
            "missionId": "m-v1",
            "buildQuotaExhaustedAt": "",
        }
        sf.write_text(json.dumps(v1), encoding="utf-8")
        loaded = mode_state.load_mode_state(sf)
        assert loaded["schemaVersion"] == 2
        assert loaded["boundTabs"]["directorTabId"] == 101
        assert loaded["boundTabs"]["workerTabId"] == 202
        eff = mode_state.get_effective_pool(loaded)
        assert eff["synthesizedFromBoundTabs"] is True
        assert eff["roles"]["director"] == ["slot-director-tab-101"]
        assert eff["roles"]["worker"] == ["slot-worker-tab-202"]
        assert mode_state.get_bound_tab_ids(loaded) == {101, 202}


def test_pool_failover_and_cooldown_isolation() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        sf = Path(tmp) / "supervisor-mode.json"
        mode_state.update_mode_state(mode="host", path=sf)
        mode_state.register_pool_slot(
            "slot-build-1",
            {"adapter": "browser_ext", "accountKey": "acct-a", "channelMode": "aistudio_build", "tabId": 201, "priority": 10},
            roles=["worker"],
            path=sf,
        )
        mode_state.register_pool_slot(
            "slot-gemini-2",
            {"adapter": "browser_ext", "accountKey": "acct-a", "channelMode": "gemini", "tabId": 202, "priority": 20},
            roles=["worker"],
            path=sf,
        )
        mode_state.register_pool_slot(
            "slot-api-3",
            {
                "adapter": "openai_compat_api",
                "accountKey": "acct-b",
                "channelMode": "api_playground",
                "baseUrl": "http://127.0.0.1:9999/v1",
                "model": "gemini-4-neon",
                "priority": 30,
                "enabled": True,
            },
            roles=["worker"],
            path=sf,
        )

        reg = channel_pool.AdapterRegistry()
        reg.register(_FakeAdapter("browser_ext", "browser_ext"))
        reg.register(_FakeAdapter("openai_compat_api", "openai_compat_api"))
        pool = channel_pool.ChannelPool(reg, state_path=sf)

        now = datetime.datetime(2026, 6, 1, 10, 0, 0, tzinfo=datetime.timezone.utc)
        first = pool.select_slot("worker", now_utc=now)
        assert first is not None and first["slotId"] == "slot-build-1"

        # Simulate retryable 429 on slot-build-1 -> fails over cleanly to slot-gemini-2!
        calls: list[str] = []

        def _exec(slot: dict[str, Any], _adapter: Any) -> dict[str, Any]:
            calls.append(slot["slotId"])
            if slot["slotId"] == "slot-build-1":
                return {
                    "ok": False,
                    "httpStatus": 429,
                    "error": "daily quota exceeded",
                    "network": NetworkSignal(
                        source="main_tap",
                        phase="http_error",
                        http_status=429,
                        quota_kind="daily",
                        quota_detail="reached your daily limit",
                        request_size_bytes=150_000,
                    ).to_dict(),
                }
            return {"ok": True, "used": slot["slotId"]}

        res = pool.execute_with_failover("worker", _exec, max_retries=2, request_size_bytes=150_000, now_utc=now)
        assert res["ok"] is True
        assert res["slotId"] == "slot-gemini-2"
        assert calls == ["slot-build-1", "slot-gemini-2"]

        # Slot-build-1 is now cooled down for large requests (150KB), but NOT blocking slot-gemini-2 (same account, non-global)
        next_large = pool.select_slot("worker", request_size_bytes=160_000, now_utc=now)
        assert next_large is not None and next_large["slotId"] == "slot-gemini-2"

        # Small 2KB probe can still pass through slot-build-1 thanks to RejectedSize!
        next_small = pool.select_slot("worker", request_size_bytes=2_000, now_utc=now)
        assert next_small is not None and next_small["slotId"] == "slot-build-1"

        # Non-retryable error (e.g. governance_blocked) must NOT retry other slots!
        calls.clear()

        def _exec_non_retryable(slot: dict[str, Any], _adapter: Any) -> dict[str, Any]:
            calls.append(slot["slotId"])
            return {"ok": False, "error": "governance_blocked: protected_asset"}

        res_nr = pool.execute_with_failover("worker", _exec_non_retryable, max_retries=2, request_size_bytes=200_000, now_utc=now)
        assert res_nr["ok"] is False
        assert res_nr["retryable"] is False
        assert len(calls) == 1


def test_browser_caller_least_privilege_for_v2_pool() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        sf = Path(tmp) / "supervisor-mode.json"
        mode_state.update_mode_state(mode="direct", director_tab_id=101, worker_tab_id=202, path=sf)
        mode_state.register_pool_slot(
            "slot-api-secret",
            {
                "adapter": "openai_compat_api",
                "accountKey": "iso",
                "baseUrl": "http://127.0.0.1:2048/v1",
                "model": "gemini-4-neon",
                "allowBrowserCaller": True,  # Must be force-stripped to False!
                "enabled": True,
            },
            roles=["worker"],
            path=sf,
        )
        st = mode_state.load_mode_state(sf)
        assert st["pool"]["slots"]["slot-api-secret"]["allowBrowserCaller"] is False

        # Browser caller must be denied all host-only pool/cdp/full-reply actions
        for forbidden_act in ("pool_status", "register_slot", "remove_slot", "clear_cooldown", "cdp_status", "read_full_reply"):
            perm = mode_state.check_caller_permission(
                "web_intervene", {"action": forbidden_act, "tab_id": 202}, caller="browser", state=st
            )
            assert perm["allowed"] is False, f"{forbidden_act} must be blocked for browser caller"

        # Browser tools/list projection must strip host-only pool/cdp props & actions
        btools = sup._tools_for_caller(caller="browser", mode="direct")
        intervene_schema = next(t for t in btools if t["name"] == "web_intervene")
        props = intervene_schema["inputSchema"]["properties"]
        for host_prop in ("slot_id", "slot_config", "roles", "probe_cdp"):
            assert host_prop not in props, f"{host_prop} leaked to browser schema"
        enum_vals = props["action"]["enum"]
        assert "register_slot" not in enum_vals
        assert "pool_status" not in enum_vals


def test_classify_health_protocol_signals() -> None:
    now = time.time()
    telem = {"consecutiveTailErrors": 0}

    # 1. Protocol HTTP 429 triggers quota_exhausted even when DOM state says idle!
    snap_429 = {
        "ok": True,
        "state": "idle",
        "channelMode": "aistudio_build",
        "network": NetworkSignal(
            source="main_tap",
            rpc_method="StreamRunAgentTask",
            phase="http_error",
            http_status=429,
            quota_kind="daily",
            quota_detail="reached your daily limit",
        ).to_dict(),
    }
    diag, rec = sup._classify_health(snap_429, telem)
    assert diag == "quota_exhausted", (diag, rec)
    assert "HTTP 429" in rec

    # 2. CDP targetCrashed immediately reports offline_or_crashed
    snap_crash = {
        "ok": True,
        "state": "generating",
        "channelMode": "aistudio_build",
        "cdp": {"cdpAttached": True, "crashed": True},
    }
    diag_c, _ = sup._classify_health(snap_crash, telem)
    assert diag_c == "offline_or_crashed"

    # 3. Active network streaming rescues false DOM 'stalled'
    snap_stream = {
        "ok": True,
        "state": "stalled",
        "channelMode": "aistudio_build",
        "network": NetworkSignal(
            source="main_tap",
            phase="streaming",
            http_status=200,
            bytes_received=12345,
            last_chunk_at=now - 3.0,
        ).to_dict(),
    }
    diag_s, _ = sup._classify_health(snap_stream, telem)
    assert diag_s == "working", diag_s

    # 4. Network stream completed >15s ago while DOM stuck in 'generating' -> resolves DONE sentinel cleanly!
    snap_lag = {
        "ok": True,
        "state": "generating",
        "channelMode": "aistudio_build",
        "sentinel": "DONE",
        "network": NetworkSignal(
            source="main_tap",
            phase="completed",
            http_status=200,
            bytes_received=55000,
            stream_completed_at=now - 20.0,
        ).to_dict(),
    }
    diag_l, _ = sup._classify_health(snap_lag, telem)
    assert diag_l == "done_sentinel", diag_l

    # 5. Active Deep-Think generation (stopVisible=True, fresh watchdog idleMs=0, no DONE sentinel)
    #    with stale/quiescent prior stream_completed_at >=15s MUST stay working_oom_warning (NOT oom_high_risk)!
    snap_thinking_oom = {
        "ok": True,
        "responsive": True,
        "state": "generating",
        "stopVisible": True,
        "busy": True,
        "channelMode": "aistudio_build_app",
        "turnCount": 166,
        "oomRisk": "high",
        "contextTokens": 211791,
        "contextLimitTokens": 400000,
        "watchdog": {"idleMs": 0, "lastEvent": "submit", "lastActivityAt": (now - 8.0) * 1000.0},
        "network": NetworkSignal(
            source="main_tap",
            rpc_method="StreamRunAgentTask",
            phase="completed",
            http_status=200,
            bytes_received=7461,
            stream_completed_at=now - 22.0,
        ).to_dict(),
    }
    assert sup._is_effective_active(snap_thinking_oom, now_ts=now) is True
    diag_to, _ = sup._classify_health(snap_thinking_oom, telem, now_ts=now)
    assert diag_to == "working_oom_warning", diag_to


def test_bridge_net_event_and_full_reply_endpoints() -> None:
    import importlib.util
    import urllib.error

    with tempfile.TemporaryDirectory(prefix="test_bridge_isolated_") as tmp:
        prev_dir = os.environ.get("MCP_SUPERASSISTANT_DIR")
        os.environ["MCP_SUPERASSISTANT_DIR"] = tmp
        try:
            spec = importlib.util.spec_from_file_location("bridge_server_under_test", BRIDGE_DIR / "server.py")
            assert spec and spec.loader
            bsrv = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(bsrv)

            orig_port = bsrv.ATP_BRIDGE_PORT
            bsrv.ATP_BRIDGE_PORT = 0  # Ephemeral OS-assigned loopback port
            srv = bsrv._start_atp_bridge_server()
            assert srv is not None
            port = srv.server_address[1]
            base = f"http://127.0.0.1:{port}"
            tok = bsrv._get_supervisor_bridge_token()
            auth_hdr = {"X-Supervisor-Token": tok}
            ext_hdr = {"Content-Type": "application/json", "Origin": "chrome-extension://test-ext-id"}
            try:
                # H2: Unauthenticated local requests without token/ext-origin must be rejected (401)
                for method, ep, data in (
                    ("POST", "/atp/inject", json.dumps({"text": "unauth"}).encode("utf-8")),
                    ("POST", "/supervisor/net_event", json.dumps({"tabId": 777, "signal": {"phase": "http_error", "httpStatus": 429}}).encode("utf-8")),
                    ("GET", "/supervisor/full_reply?tabId=777", None),
                ):
                    unauth_req = urllib.request.Request(f"{base}{ep}", data=data, method=method, headers={"Content-Type": "application/json"} if data else {})
                    try:
                        urllib.request.urlopen(unauth_req, timeout=3.0)
                        raise AssertionError(f"Expected 401 for unauthenticated {method} {ep}")
                    except urllib.error.HTTPError as he:
                        assert he.code == 401, (ep, he.code)

                # Push net_event with fullReplyText > 500 chars (from extension origin, preserving pageSeq=2 vs bridgeSeq=5)
                long_reply = "A" * 400 + "\n[[GOV_CLAIM_DONE: M-1]]\n" + "B" * 350
                req_body = json.dumps(
                    {
                        "tabId": 777,
                        "bridgeSeq": 5,
                        "eventSeq": 5,
                        "signal": {
                            "source": "main_tap",
                            "rpcMethod": "StreamGenerate",
                            "phase": "completed",
                            "httpStatus": 200,
                            "pageSeq": 2,
                            "bytesReceived": len(long_reply),
                        },
                        "fullReplyText": long_reply,
                    }
                ).encode("utf-8")
                req = urllib.request.Request(
                    f"{base}/supervisor/net_event",
                    data=req_body,
                    method="POST",
                    headers=ext_hdr,
                )
                with urllib.request.urlopen(req, timeout=5.0) as resp:
                    r1 = json.loads(resp.read().decode("utf-8"))
                assert r1["ok"] is True and r1["eventSeq"] == 5 and r1["bridgeSeq"] == 5

                # Query incremental events with sinceSeq=0 and sinceSeq=5 (authenticated)
                req_ev0 = urllib.request.Request(f"{base}/supervisor/net_events?tabId=777&sinceSeq=0", headers=auth_hdr)
                with urllib.request.urlopen(req_ev0, timeout=5.0) as resp:
                    r2 = json.loads(resp.read().decode("utf-8"))
                assert r2["ok"] is True and r2["currentSeq"] == 5
                assert len(r2["events"]) == 1
                assert r2["latestSignal"]["phase"] == "completed"
                assert r2["latestSignal"]["pageSeq"] == 2 and r2["latestSignal"]["bridgeSeq"] == 5

                req_ev5 = urllib.request.Request(f"{base}/supervisor/net_events?tabId=777&sinceSeq=5", headers=auth_hdr)
                with urllib.request.urlopen(req_ev5, timeout=5.0) as resp:
                    r3 = json.loads(resp.read().decode("utf-8"))
                assert r3["events"] == []

                # Query full_reply (authenticated)
                req_fr = urllib.request.Request(f"{base}/supervisor/full_reply?tabId=777", headers=auth_hdr)
                with urllib.request.urlopen(req_fr, timeout=5.0) as resp:
                    r4 = json.loads(resp.read().decode("utf-8"))
                assert r4["ok"] is True
                assert "[[GOV_CLAIM_DONE: M-1]]" in r4["text"]
                assert r4["length"] == len(long_reply)
            finally:
                srv.shutdown()
                srv.server_close()
                bsrv.ATP_BRIDGE_PORT = orig_port
        finally:
            if prev_dir is None:
                os.environ.pop("MCP_SUPERASSISTANT_DIR", None)
            else:
                os.environ["MCP_SUPERASSISTANT_DIR"] = prev_dir


def test_watch_worker_progress_sig_and_full_reply_extraction() -> None:
    s1 = {"turnCount": 1, "domNodes": 500, "lastReplyLen": 100, "network": {"bytesReceived": 1000, "eventSeq": 1, "phase": "streaming"}}
    s2 = {"turnCount": 1, "domNodes": 500, "lastReplyLen": 100, "network": {"bytesReceived": 2500, "eventSeq": 2, "phase": "streaming"}}
    # Even when DOM counts didn't move, network bytes advancement changes progress signature!
    assert ww._progress_sig(s1) != ww._progress_sig(s2)

    # Full reply extraction prefers inline lastAssistantReply over 300-char lastReplyTail
    long_text = "prefix [[GOV_CLAIM_DONE: M-C1]] " + ("x" * 400)
    d_snap = {
        "ok": True,
        "lastReplyLen": len(long_text),
        "lastReplyTail": long_text[-300:],
        "lastAssistantReply": long_text,
    }
    extracted = ww._extract_full_director_reply(101, d_snap)
    assert "[[GOV_CLAIM_DONE: M-C1]]" in extracted
    assert "[[GOV_CLAIM_DONE: M-C1]]" not in d_snap["lastReplyTail"]


def test_bug_regressions_ui_lag_stale_429_and_secret_strip() -> None:
    now = time.time()
    telem = {"consecutiveTailErrors": 0}

    # Regression Bug #3: DOM stuck in 'generating', network stream completed 20s ago -> evaluate_snapshot settles to exit 0!
    snap_lag = {
        "ok": True,
        "state": "generating",
        "busy": True,
        "channelMode": "aistudio_build",
        "network": NetworkSignal(
            source="main_tap",
            phase="completed",
            http_status=200,
            bytes_received=20000,
            stream_completed_at=now - 20.0,
        ).to_dict(),
    }
    assert sup._is_effective_active(snap_lag, now_ts=now) is False
    ev, code, diag, _rec = ww.evaluate_snapshot(
        snap_lag,
        telem,
        now=now,
        elapsed_sec=40.0,
        idle_since=now - 30.0,
        settle_grace_sec=25.0,
        last_progress_at=now - 20.0,
        frozen_generating_sec=480.0,
        unresponsive_streak=0,
    )
    assert ev == "settled_idle" and code == 0 and diag == "healthy_idle", (ev, code, diag)

    # Regression Audit-C1 & C5: deterministic now_ts in evaluate_direct_pair avoids false worker_frozen_generating when net stream completed
    fake_now = 100_000.0
    d_idle = {"ok": True, "state": "idle", "channelMode": "gemini", "sentinel": "DONE"}
    w_ui_lag = {
        "ok": True,
        "state": "generating",
        "busy": True,
        "channelMode": "aistudio_build",
        "network": NetworkSignal(
            source="main_tap",
            phase="completed",
            http_status=200,
            bytes_received=9000,
            stream_completed_at=fake_now - 25.0,
        ).to_dict(),
    }
    ev_dp, code_dp, _dd, _wd, _pd, _rec = ww.evaluate_direct_pair(
        d_idle,
        w_ui_lag,
        telem,
        now=fake_now,
        both_idle_since=fake_now - 10.0,
        both_idle_sec=180.0,
        worker_last_progress_at=fake_now - 600.0,  # > frozen_generating_sec!
        director_last_progress_at=fake_now - 10.0,
        frozen_generating_sec=480.0,
        worker_unresponsive_streak=0,
        director_unresponsive_streak=0,
    )
    # Because worker completed on network >15s ago (w_active=False), mission DONE resolves cleanly (exit 0), NOT worker_frozen_generating!
    assert ev_dp == "direct_mission_done" and code_dp == 0, (ev_dp, code_dp)

    # Regression Audit-C6: _is_effective_active supports list_workers dicts with responsive=True (no ok key)
    assert sup._is_effective_active({"responsive": True, "state": "generating"}) is True

    # Regression Bug #1: BrowserExtAdapter ignores stale (>120s) cached http_error from bridge
    from transport.browser_ext_adapter import BrowserExtAdapter

    stale_bridge = BrowserExtAdapter(
        rpc_fn=lambda *a, **k: {"ok": True},
        http_json_fn=lambda *a, **k: {
            "ok": True,
            "latestSignal": {"source": "main_tap", "phase": "http_error", "httpStatus": 429, "updatedAt": now - 200.0},
        },
    )
    assert stale_bridge.fetch_bridge_net_signal(101).source == "none"

    # Regression Bug #4: raw apiKey is NEVER persisted to supervisor-mode.json
    with tempfile.TemporaryDirectory() as tmp:
        sf = Path(tmp) / "supervisor-mode.json"
        mode_state.register_pool_slot(
            "slot-api-nosecret",
            {
                "adapter": "openai_compat_api",
                "baseUrl": "http://127.0.0.1:2048/v1",
                "model": "gemini-4-neon",
                "apiKey": "sk-SUPER-SECRET-SHOULD-NOT-BE-SAVED",
                "apiKeyEnv": "MY_API_KEY",
            },
            roles=["worker"],
            path=sf,
        )
        raw_disk = sf.read_text(encoding="utf-8")
        assert "sk-SUPER-SECRET" not in raw_disk
        assert "MY_API_KEY" in raw_disk

    # Regression Audit-A4 & A7: epoch-ms auto-normalization + API baseUrl validation
    from transport.base import parse_network_signal

    sig_ms = parse_network_signal({"source": "main_tap", "phase": "streaming", "lastChunkAt": 1765980000000})
    assert abs(sig_ms.last_chunk_at - 1765980000.0) < 1e-3

    with tempfile.TemporaryDirectory() as tmp:
        sf = Path(tmp) / "supervisor-mode.json"
        try:
            mode_state.register_pool_slot(
                "slot-api-badurl",
                {"adapter": "openai_compat_api", "baseUrl": "ftp://evil", "model": "m"},
                roles=["worker"],
                path=sf,
            )
            raise AssertionError("Non-http(s) API baseUrl must be rejected")
        except ValueError:
            pass

    # Regression Bug #9: _sync_build_quota_marker resolves canonical slot ID so ChannelPool immediately cools down
    with tempfile.TemporaryDirectory() as tmp:
        sf = Path(tmp) / "supervisor-mode.json"
        prev_env = os.environ.get("WEB_SUPERVISOR_MODE_FILE")
        os.environ["WEB_SUPERVISOR_MODE_FILE"] = str(sf)
        try:
            st = mode_state.update_mode_state(mode="direct", director_tab_id=101, worker_tab_id=202, path=sf)
            assert mode_state.resolve_slot_id_for_tab(st, 202) == "slot-worker-tab-202"
            item_429 = {
                "tabId": 202,
                "channelMode": "aistudio_build",
                "quotaMessage": "You have reached your daily limit",
                "network": NetworkSignal(source="main_tap", phase="http_error", http_status=429, quota_kind="daily").to_dict(),
            }
            st2 = sup._sync_build_quota_marker(item_429, "quota_exhausted", st)
            assert "slot-worker-tab-202" in st2["pool"]["cooldowns"]
            reg = channel_pool.AdapterRegistry()
            reg.register(_FakeAdapter("browser_ext", "browser_ext"))
            pool = channel_pool.ChannelPool(reg, state_path=sf)
            cooled, cd = pool.is_slot_cooled_down("slot-worker-tab-202")
            assert cooled is True and cd is not None and cd.kind == "daily"

            # Regression Audit-D2 & D3: malformed cooldown metadata degrades to 0 (never corrupts state), and mixed-case roles normalize cleanly
            sf.write_text(
                json.dumps(
                    {
                        "schemaVersion": 2,
                        "mode": "direct",
                        "boundTabs": {"directorTabId": 101, "workerTabId": 202},
                        "pool": {
                            "cooldowns": {
                                "slot-worker-tab-202": {
                                    "until": "2099-01-01T00:00:00Z",
                                    "kind": "daily",
                                    "level": "not-a-number",
                                    "rejectedSizeBytes": "NaN",
                                }
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            st_mal = mode_state.load_mode_state(sf)
            assert not st_mal.get("corrupted") and st_mal["mode"] == "direct"
            assert st_mal["pool"]["cooldowns"]["slot-worker-tab-202"]["level"] == 0
            st_role = mode_state.register_pool_slot(
                "slot-w-case",
                {"adapter": "browser_ext", "tabId": 202},
                roles=["Worker", " WORKER "],
                path=sf,
            )
            assert st_role["pool"]["roles"]["worker"] == ["slot-w-case"]

            # Regression Audit-B8: set_slot_cooldown must NOT overwrite a corrupted supervisor-mode.json
            sf.write_text("{corrupted-json", encoding="utf-8")
            st_corrupt = mode_state.set_slot_cooldown("slot-worker-tab-202", cd.to_dict(), path=sf)
            assert st_corrupt.get("corrupted") is True
            assert sf.read_text(encoding="utf-8") == "{corrupted-json"
        finally:
            if prev_env is None:
                os.environ.pop("WEB_SUPERVISOR_MODE_FILE", None)
            else:
                os.environ["WEB_SUPERVISOR_MODE_FILE"] = prev_env


def test_stale_bound_tab_rebind_hint_and_reload_extension_verify() -> None:
    orig_rpc = sup._rpc
    orig_http = sup._http_json
    orig_env = os.environ.get("WEB_SUPERVISOR_MODE_FILE")
    orig_caller = os.environ.get("WEB_SUPERVISOR_CALLER")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            sf = Path(tmp) / "supervisor-mode.json"
            os.environ["WEB_SUPERVISOR_MODE_FILE"] = str(sf)
            os.environ["WEB_SUPERVISOR_CALLER"] = "host"
            mode_state.update_mode_state(mode="direct", director_tab_id=101, worker_tab_id=999, path=sf)

            live_workers = [
                {"tabId": 101, "site": "Gemini", "channelMode": "gemini", "responsive": True, "ok": True, "state": "idle"},
                {"tabId": 202, "site": "AI Studio", "channelMode": "aistudio_build", "responsive": True, "ok": True, "state": "idle"},
            ]

            def _mock_rpc(action: str, tab_id: int | None = None, payload: Any = None, timeout_sec: float = 25.0) -> dict[str, Any]:
                if action == "list_workers":
                    return {"ok": True, "workers": live_workers}
                if action == "inspect" and tab_id == 999:
                    return {"ok": False, "error": "tab_not_allowed_ai_worker"}
                if action == "reload_extension":
                    return {"ok": True, "reloading": True}
                return {"ok": True}

            def _mock_http(method: str, path: str, body: Any = None, timeout: float = 30.0) -> dict[str, Any]:
                if path == "/supervisor/health":
                    return {"ok": True, "bridgeVersion": "supervisor-v1", "extensionConnected": True, "tabCount": 2}
                return {"ok": False}

            sup._rpc = _mock_rpc  # type: ignore[assignment]
            sup._http_json = _mock_http  # type: ignore[assignment]

            # 1. web_list_workers flags staleBoundTabs + actionable rebindHint
            lw = sup._handle_tool_call("web_list_workers", {})
            assert lw["ok"] is True
            assert lw["orchestrationMode"]["staleBoundTabs"] == {"workerTabId": 999}
            assert "202" in lw["orchestrationMode"]["rebindHint"]

            # 2. web_supervise_worker on stale tab 999 returns availableTabs + rebindHint
            sw = sup._handle_tool_call("web_supervise_worker", {"tab_id": 999})
            assert sw["ok"] is False
            assert len(sw["availableTabs"]) == 2
            assert "set_mode" in sw["rebindHint"]

            # 3. reload_extension verifies reconnect & warns when bridge is still supervisor-v1
            rel = sup._handle_tool_call("web_intervene", {"action": "reload_extension"})
            assert rel["ok"] is True and rel["reconnected"] is True
            assert rel["bridgeVersion"] == "supervisor-v1"
            assert rel["serverVersion"] == sup.SERVER_VERSION
            assert "supervisor-v2" in rel["bridgeVersionWarning"]
    finally:
        sup._rpc = orig_rpc  # type: ignore[assignment]
        sup._http_json = orig_http  # type: ignore[assignment]
        if orig_env is None:
            os.environ.pop("WEB_SUPERVISOR_MODE_FILE", None)
        else:
            os.environ["WEB_SUPERVISOR_MODE_FILE"] = orig_env
        if orig_caller is None:
            os.environ.pop("WEB_SUPERVISOR_CALLER", None)
        else:
            os.environ["WEB_SUPERVISOR_CALLER"] = orig_caller


def test_web_subagent_lifecycle_model_policy_and_build_prompt_hygiene() -> None:
    orig_rpc = sup._rpc
    orig_http = sup._http_json
    orig_env = os.environ.get("WEB_SUPERVISOR_MODE_FILE")
    orig_caller = os.environ.get("WEB_SUPERVISOR_CALLER")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            sf = Path(tmp) / "supervisor-mode.json"
            os.environ["WEB_SUPERVISOR_MODE_FILE"] = str(sf)
            os.environ["WEB_SUPERVISOR_CALLER"] = "host"
            st = mode_state.update_mode_state(mode="direct", director_tab_id=101, worker_tab_id=202, path=sf)

            # 1. Switching Build worker triggers buildInstructionsActionRequired hint; long build instructions triggers lengthWarning
            calls: list[tuple[str, Any, Any]] = []
            next_sub_tid = {"n": 500}

            def _mock_rpc(action: str, tab_id: int | None = None, payload: Any = None, timeout_sec: float = 25.0) -> dict[str, Any]:
                calls.append((action, tab_id, payload))
                if action == "list_workers":
                    workers = [
                        {"tabId": 101, "site": "Gemini", "channelMode": "gemini", "contextModel": "models/gemini-4-carbon", "responsive": True, "ok": True, "state": "idle"},
                        {"tabId": 202, "site": "AI Studio", "channelMode": "aistudio_build", "responsive": True, "ok": True, "state": "idle"},
                    ]
                    for sid in mode_state.get_subagent_tab_ids(mode_state.load_mode_state(sf)):
                        workers.append({"tabId": sid, "site": "Gemini", "channelMode": "gemini", "responsive": True, "ok": True, "state": "idle", "sentinel": "DONE", "lastAssistantReply": "Audit clean.\n[[SUPERVISOR_DONE]]"})
                    return {"ok": True, "workers": workers}
                if action == "open_worker":
                    next_sub_tid["n"] += 1
                    return {"ok": True, "tabId": next_sub_tid["n"]}
                if action == "inspect":
                    return {"ok": True, "state": "idle", "busy": False, "sentinel": "DONE", "lastAssistantReply": "Audit clean.\n[[SUPERVISOR_DONE]]"}
                if action == "read_full_reply":
                    return {"ok": True, "text": "Audit clean.\n[[SUPERVISOR_DONE]]"}
                if action == "intervene":
                    return {"ok": True, "before": "neon", "after": (payload or {}).get("model")}
                if action in ("dispatch", "close_worker", "custom_instructions"):
                    return {"ok": True}
                return {"ok": True}

            sup._rpc = _mock_rpc  # type: ignore[assignment]
            sup._http_json = lambda *a, **k: {"ok": False}  # type: ignore[assignment]

            sw_mode = sup._handle_tool_call("web_intervene", {"action": "set_mode", "worker_tab_id": 203})
            assert sw_mode["ok"] is True and sw_mode.get("buildInstructionsActionRequired") is True
            mode_state.update_mode_state(worker_tab_id=202, path=sf)

            bi_long = sup._handle_tool_call(
                "web_build_instructions",
                {"tab_id": 202, "action": "set_project", "project_name": "p", "project_instructions": "x" * 1600},
            )
            assert bi_long["ok"] is True and "lengthWarning" in bi_long

            # 2. Browser Director spawns auditor (auto -> carbon) & scout (inherit -> carbon from Director 101)
            os.environ["WEB_SUPERVISOR_CALLER"] = "browser"
            sp1 = sup._handle_tool_call(
                "web_subagent",
                {"action": "spawn", "role": "auditor", "model": "auto", "purpose": "review diff", "prompt": "Audit S1 diff"},
            )
            assert sp1["ok"] is True and sp1["tabId"] == 501 and sp1["appliedModel"] == "carbon"

            sp2 = sup._handle_tool_call(
                "web_subagent",
                {"action": "spawn", "role": "scout", "model": "inherit", "purpose": "read logs", "prompt": "Summarize logs"},
            )
            assert sp2["ok"] is True and sp2["tabId"] == 502 and sp2["appliedModel"] == "carbon"

            # 3. 3rd concurrent sub-agent is hard-capped (max 2)
            sp3 = sup._handle_tool_call("web_subagent", {"action": "spawn", "role": "mechanic", "prompt": "too many"})
            assert sp3["ok"] is False and sp3["error"] == "max_active_subagents_reached"

            # 4. Browser caller CANNOT close Director (101), Build (202), or unbound personal tab (999) via web_subagent!
            for forbidden_tid in (101, 202, 999):
                blk = sup._handle_tool_call("web_subagent", {"action": "close", "tab_id": forbidden_tid})
                assert blk["ok"] is False and blk["error"] == "tab_not_managed_subagent"

            # 5. Collect with close_after_collect=True reads full reply and reclaims subagent 501
            col = sup._handle_tool_call("web_subagent", {"action": "collect", "tab_id": 501, "close_after_collect": True})
            assert col["ok"] is True and col["closed"] is True and "Audit clean." in col["reply"]
            assert 501 not in mode_state.get_subagent_tab_ids(mode_state.load_mode_state(sf))
            assert 502 in mode_state.get_subagent_tab_ids(mode_state.load_mode_state(sf))

            # 6. Regression Audit-F1: transient list_workers failure must NEVER prune registered subagent 502!
            prev_rpc = sup._rpc
            sup._rpc = lambda action, **kw: {"ok": False, "error": "extension_ack_timeout"} if action == "list_workers" else prev_rpc(action, **kw)  # type: ignore[assignment]
            ls_fail = sup._handle_tool_call("web_subagent", {"action": "list"})
            assert ls_fail["ok"] is False
            assert 502 in mode_state.get_subagent_tab_ids(mode_state.load_mode_state(sf))

            # 7. Regression Audit-F3: close_after_collect=True must NOT close a 0-turn empty subagent OR non-subagent Director tab (101)
            sup._rpc = lambda action, **kw: ({"ok": True, "state": "idle", "busy": False, "turnCount": 0, "lastAssistantReply": ""} if action == "inspect" else ({"ok": True, "text": ""} if action == "read_full_reply" else prev_rpc(action, **kw)))  # type: ignore[assignment]
            col_empty = sup._handle_tool_call("web_subagent", {"action": "collect", "tab_id": 502, "close_after_collect": True})
            assert col_empty["ok"] is True and col_empty["closed"] is False
            assert 502 in mode_state.get_subagent_tab_ids(mode_state.load_mode_state(sf))

            os.environ["WEB_SUPERVISOR_CALLER"] = "host"
            sup._rpc = prev_rpc
            col_dir = sup._handle_tool_call("web_subagent", {"action": "collect", "tab_id": 101, "close_after_collect": True})
            assert col_dir["ok"] is True and col_dir["closed"] is False

            # 8. get_gemini_skills works for browser in direct mode (no tab_id needed), blocked in host mode, and fresh Gemini dispatch auto-injects preflight!
            os.environ["WEB_SUPERVISOR_CALLER"] = "browser"
            sk = sup._handle_tool_call("web_intervene", {"action": "get_gemini_skills"})
            assert sk["ok"] is True and len(sk["skills"]) == 3 and "self-debug-loop" in {s["name"] for s in sk["skills"]}
            snames = {s["name"] for s in sk["skills"]}
            assert snames == {"web-supervisor-director", "web-supervisor-governance", "self-debug-loop"}

            mode_state.update_mode_state(mode="host", path=sf)
            sk_blk = sup._handle_tool_call("web_intervene", {"action": "get_gemini_skills"})
            assert sk_blk["ok"] is False and sk_blk["error"] == "direct_channel_disabled_in_host_mode"

            # Verify fresh Gemini dispatch in direct mode auto-injects [DIRECTOR_FIRST_TURN_PREFLIGHT]
            mode_state.update_mode_state(mode="direct", director_tab_id=101, worker_tab_id=202, path=sf)
            os.environ["WEB_SUPERVISOR_CALLER"] = "host"
            dispatched_prompts: list[str] = []

            def _preflight_rpc(action: str, tab_id: int | None = None, payload: Any = None, timeout_sec: float = 25.0) -> dict[str, Any]:
                if action == "inspect":
                    return {"ok": True, "channelMode": "gemini", "turnCount": 0, "state": "idle"}
                if action == "dispatch":
                    dispatched_prompts.append(str((payload or {}).get("prompt") or ""))
                    return {"ok": True, "submitted": True}
                return {"ok": True}

            sup._rpc = _preflight_rpc  # type: ignore[assignment]
            d_fresh = sup._handle_tool_call("web_dispatch_task", {"tab_id": 101, "prompt": "Start S1", "wait_mode": "async"})
            assert d_fresh["ok"] is True and len(dispatched_prompts) == 1
            assert "[DIRECTOR_FIRST_TURN_PREFLIGHT" in dispatched_prompts[0]
            assert 'get_gemini_skills' in dispatched_prompts[0]
    finally:
        sup._rpc = orig_rpc  # type: ignore[assignment]
        sup._http_json = orig_http  # type: ignore[assignment]
        if orig_env is None:
            os.environ.pop("WEB_SUPERVISOR_MODE_FILE", None)
        else:
            os.environ["WEB_SUPERVISOR_MODE_FILE"] = orig_env
        if orig_caller is None:
            os.environ.pop("WEB_SUPERVISOR_CALLER", None)
        else:
            os.environ["WEB_SUPERVISOR_CALLER"] = orig_caller


if __name__ == "__main__":
    tests = [
        test_v1_state_synthesizes_default_pool,
        test_pool_failover_and_cooldown_isolation,
        test_browser_caller_least_privilege_for_v2_pool,
        test_classify_health_protocol_signals,
        test_bridge_net_event_and_full_reply_endpoints,
        test_watch_worker_progress_sig_and_full_reply_extraction,
        test_bug_regressions_ui_lag_stale_429_and_secret_strip,
        test_stale_bound_tab_rebind_hint_and_reload_extension_verify,
        test_web_subagent_lifecycle_model_policy_and_build_prompt_hygiene,
    ]
    for fn in tests:
        fn()
    print(f"ALL CHANNEL POOL & PROTOCOL SIGNAL TESTS PASSED ({len(tests)}/{len(tests)})!")
