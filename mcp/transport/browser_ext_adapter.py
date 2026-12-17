# -*- coding: utf-8 -*-
"""Route-A Browser Extension Transport Adapter (real-login Edge + NetworkStreamTap + optional CDP).

Wraps the loopback bridge (`127.0.0.1:17755`) without changing any wire protocol used by
existing MCP clients, while enriching snapshots with Tier-1 (`NetworkStreamTap`) and
optional Tier-2 (`CdpObserverManager`) protocol-level signals.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from .base import (
    NetworkSignal,
    TransportSnapshot,
    _opt_float,
    merge_network_signals,
    parse_network_signal,
)
from .cdp_observer import CdpObserverManager, get_default_cdp_manager


class BrowserExtAdapter:
    """WorkerTransportAdapter backed by real-login Edge extension + loopback bridge."""

    adapter_id = "browser_ext"
    adapter_kind = "browser_ext"

    def __init__(
        self,
        *,
        rpc_fn: Callable[..., dict[str, Any]],
        http_json_fn: Callable[..., dict[str, Any]] | None = None,
        bridge_base: str = "http://127.0.0.1:17755",
        cdp_manager: CdpObserverManager | None = None,
    ) -> None:
        self._rpc = rpc_fn
        self._http_json = http_json_fn
        self._bridge_base = bridge_base.rstrip("/")
        self._cdp = cdp_manager if cdp_manager is not None else get_default_cdp_manager()

    def manifest(self) -> dict[str, Any]:
        return {
            "id": self.adapter_id,
            "kind": self.adapter_kind,
            "displayName": "Real-Login Edge Extension + NetworkStreamTap",
            "supportsChannels": ["gemini", "aistudio_build", "aistudio_build_landing"],
            "supportsStreaming": True,
            "supportsFullReply": True,
            "nativeToolCalling": False,
        }

    def _get_bridge_json(self, path: str, *, timeout: float = 5.0) -> dict[str, Any]:
        if self._http_json is not None:
            return self._http_json("GET", path, None, timeout)
        headers = {"Accept": "application/json"}
        try:
            import mode_state

            tok_file = mode_state.get_base_dir() / "supervisor-bridge.token"
            if tok_file.exists():
                tok = tok_file.read_text(encoding="utf-8", errors="replace").strip()
                if tok:
                    headers["X-Supervisor-Token"] = tok
        except Exception:
            pass
        req = urllib.request.Request(f"{self._bridge_base}{path}", headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw)
                return parsed if isinstance(parsed, dict) else {"ok": False, "error": "invalid_json"}
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}

    def fetch_bridge_net_signal(self, tab_id: int) -> NetworkSignal:
        res = self._get_bridge_json(f"/supervisor/net_events?tabId={int(tab_id)}&sinceSeq=0", timeout=3.0)
        if not res.get("ok"):
            return NetworkSignal()
        latest = res.get("latestSignal")
        if not isinstance(latest, dict):
            return NetworkSignal()
        # Expire stale cached http_error/network_failed signals older than 120s so reloaded tabs aren't stuck
        updated_at = _opt_float(latest.get("updatedAt"), 0.0)
        if latest.get("phase") in ("http_error", "network_failed") and updated_at > 0:
            if (time.time() - updated_at) > 120.0:
                return NetworkSignal()
        return parse_network_signal(latest)

    def enrich_with_network_signals(self, tab_id: int, raw: dict[str, Any]) -> dict[str, Any]:
        """Merge Tier-1 extension NetworkStreamTap, bridge cache, and Tier-2 optional CDP."""
        if not isinstance(raw, dict):
            return raw
        out = dict(raw)
        inline_sig = parse_network_signal(out.get("network"))
        # Live inline DOM dataset signal is always >= bridge async cache freshness; query bridge only when absent
        bridge_sig = self.fetch_bridge_net_signal(tab_id) if inline_sig.source == "none" else NetworkSignal()
        tier1 = merge_network_signals(inline_sig, bridge_sig)

        tab_url = str(out.get("url") or "").strip()
        cdp_sig, cdp_meta = self._cdp.get_signal_for_url(tab_url) if tab_url else (NetworkSignal(), {"cdpAttached": False, "cdpAvailable": False})
        merged = merge_network_signals(tier1, cdp_sig)

        if merged.source != "none":
            out["network"] = merged.to_dict()
        if cdp_meta.get("cdpAttached") or cdp_meta.get("crashed"):
            out["cdp"] = cdp_meta
        return out

    def list_slots(self) -> list[dict[str, Any]]:
        res = self._rpc("list_workers", timeout_sec=15.0)
        if not res.get("ok"):
            return []
        workers = res.get("workers")
        if not isinstance(workers, list):
            return []
        out: list[dict[str, Any]] = []
        for w in workers:
            if not isinstance(w, dict):
                continue
            item = dict(w)
            tid = item.get("tabId")
            if isinstance(tid, int) and tid > 0:
                item = self.enrich_with_network_signals(tid, item)
            out.append(item)
        return out

    def inspect(
        self,
        slot_ref: str | int,
        *,
        recent_turns: int = 3,
        summary_only: bool = False,
        include_full_reply: bool = False,
        timeout_sec: float = 15.0,
    ) -> TransportSnapshot:
        tab_id = int(slot_ref)
        payload: dict[str, Any] = {"summaryOnly": True} if summary_only else {"recentTurns": int(recent_turns)}
        if include_full_reply:
            payload["includeFullReply"] = True
        raw = self._rpc("inspect", tab_id=tab_id, payload=payload, timeout_sec=timeout_sec)
        enriched = self.enrich_with_network_signals(tab_id, raw)
        return TransportSnapshot.from_raw_inspect(
            enriched,
            slot_id=f"tab:{tab_id}",
            adapter_kind="browser_ext",
            tab_id=tab_id,
        )

    def dispatch(
        self,
        slot_ref: str | int,
        prompt: str,
        *,
        options: dict[str, Any] | None = None,
        timeout_sec: float = 28.0,
    ) -> dict[str, Any]:
        tab_id = int(slot_ref)
        payload = dict(options or {})
        payload["prompt"] = prompt
        return self._rpc("dispatch", tab_id=tab_id, payload=payload, timeout_sec=timeout_sec)

    def intervene(
        self,
        slot_ref: str | int,
        action: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout_sec: float = 20.0,
    ) -> dict[str, Any]:
        tab_id = int(slot_ref)
        return self._rpc(action, tab_id=tab_id, payload=payload or {}, timeout_sec=timeout_sec)

    def read_full_reply(self, slot_ref: str | int, *, timeout_sec: float = 12.0) -> dict[str, Any]:
        """Fetch un-truncated assistant reply: live extension RPC first, bridge cache fallback."""
        tab_id = int(slot_ref)
        rpc_res = self._rpc("read_full_reply", tab_id=tab_id, payload={}, timeout_sec=timeout_sec)
        if rpc_res.get("ok"):
            txt = str(rpc_res.get("text") or rpc_res.get("lastAssistantReply") or "")
            if txt:
                return {
                    "ok": True,
                    "tabId": tab_id,
                    "source": str(rpc_res.get("source") or "extension_rpc"),
                    "text": txt,
                    "length": len(txt),
                }
        cached = self._get_bridge_json(f"/supervisor/full_reply?tabId={tab_id}", timeout=3.0)
        if cached.get("ok") and cached.get("text"):
            return {
                "ok": True,
                "tabId": tab_id,
                "source": str(cached.get("source") or "bridge_cache"),
                "text": str(cached.get("text") or ""),
                "length": len(str(cached.get("text") or "")),
                "updatedAt": cached.get("updatedAt"),
            }
        # Last-resort fallback to full inspect
        insp = self._rpc("inspect", tab_id=tab_id, payload={"recentTurns": 1}, timeout_sec=timeout_sec)
        if insp.get("ok"):
            txt = str(insp.get("lastAssistantReply") or insp.get("lastReplyTail") or "")
            return {
                "ok": True,
                "tabId": tab_id,
                "source": "inspect_fallback",
                "text": txt,
                "length": len(txt),
            }
        return {"ok": False, "tabId": tab_id, "error": str(rpc_res.get("error") or "read_full_reply_failed")}
