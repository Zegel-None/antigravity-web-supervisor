# -*- coding: utf-8 -*-
"""Pluggable Adapter Registry & Multi-Slot Channel Pool with Quota-Aware Failover.

Synthesized from:
  - WebAI2API (`registry.js`, `PoolManager.js`, `Worker.js`, `strategies/failover.js`):
    declarative adapter manifests, instance/account vs. worker-slot boundary,
    retryable vs. non-retryable failover executor.
  - AIStudio2API (`quota.go`):
    per-slot and per-account global cooldown tracking with request-size awareness.

Backward-compatible with existing single-Edge dual-slot `boundTabs` setups:
when `pool.slots` is empty, `ChannelPool` synthesizes the default director/worker
slots transparently from `mode_state.boundTabs`.
"""

from __future__ import annotations

import datetime
import threading
from typing import Any, Callable

import mode_state
from transport.base import (
    NetworkSignal,
    WorkerTransportAdapter,
    classify_error_retryable,
)
from transport.quota_policy import CooldownState, classify_quota_cooldown


class AdapterRegistry:
    """Declarative transport adapter registry (inspired by WebAI2API/src/backend/registry.js)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._adapters: dict[str, WorkerTransportAdapter] = {}
        self._manifests: dict[str, dict[str, Any]] = {}

    @staticmethod
    def validate_manifest(manifest: Any) -> list[str]:
        errors: list[str] = []
        if not isinstance(manifest, dict):
            return ["manifest must be a dict"]
        if not str(manifest.get("id") or "").strip():
            errors.append("missing manifest.id")
        if manifest.get("kind") not in ("browser_ext", "openai_compat_api"):
            errors.append(f"invalid manifest.kind: {manifest.get('kind')!r}")
        if not isinstance(manifest.get("supportsChannels"), list) or not manifest["supportsChannels"]:
            errors.append("missing non-empty manifest.supportsChannels")
        return errors

    def register(self, adapter: WorkerTransportAdapter) -> dict[str, Any]:
        manifest = adapter.manifest()
        errs = self.validate_manifest(manifest)
        if errs:
            raise ValueError(f"invalid adapter manifest: {'; '.join(errs)}")
        aid = str(manifest["id"]).strip()
        with self._lock:
            self._adapters[aid] = adapter
            self._manifests[aid] = dict(manifest)
        return dict(manifest)

    def get(self, adapter_id: str) -> WorkerTransportAdapter | None:
        with self._lock:
            return self._adapters.get(str(adapter_id or "").strip())

    def has(self, adapter_id: str) -> bool:
        return self.get(adapter_id) is not None

    def list_manifests(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(m) for m in self._manifests.values()]


class ChannelPool:
    """Stateful multi-slot scheduler, cooldown ledger, and failover executor."""

    def __init__(
        self,
        registry: AdapterRegistry,
        *,
        state_path: Any = None,
    ) -> None:
        self.registry = registry
        self.state_path = state_path
        self._lock = threading.Lock()
        self._rr_counters: dict[str, int] = {}
        self._busy_counts: dict[str, int] = {}

    def _load_state(self) -> dict[str, Any]:
        return mode_state.load_mode_state(path=self.state_path)

    def _effective_pool(self, state: dict[str, Any] | None = None) -> dict[str, Any]:
        st = state if state is not None else self._load_state()
        return mode_state.get_effective_pool(st)

    def is_slot_cooled_down(
        self,
        slot_id: str,
        *,
        pool: dict[str, Any] | None = None,
        request_size_bytes: int = 0,
        now_utc: datetime.datetime | None = None,
    ) -> tuple[bool, CooldownState | None]:
        eff_pool = pool if pool is not None else self._effective_pool()
        slots = eff_pool.get("slots") or {}
        cooldowns = eff_pool.get("cooldowns") or {}
        slot_cfg = slots.get(slot_id) or {}
        account_key = str(slot_cfg.get("accountKey") or "").strip()

        # Check slot-level cooldown first (and tab:<id> alias as defense-in-depth)
        raw_slot_cd = cooldowns.get(slot_id)
        if raw_slot_cd is None and slot_cfg.get("tabId"):
            raw_slot_cd = cooldowns.get(f"tab:{slot_cfg['tabId']}")
        slot_cd = CooldownState.from_dict(raw_slot_cd)
        if slot_cd and slot_cd.rejects_request(request_size_bytes, now_utc=now_utc):
            return True, slot_cd

        # Check account-wide global cooldown (e.g., account:<key>)
        if account_key:
            acct_cd = CooldownState.from_dict(cooldowns.get(f"account:{account_key}"))
            if acct_cd and acct_cd.global_scope and acct_cd.rejects_request(request_size_bytes, now_utc=now_utc):
                return True, acct_cd

        return False, None

    def candidate_slots(
        self,
        role: str,
        *,
        state: dict[str, Any] | None = None,
        request_size_bytes: int = 0,
        caller: str = "host",
        now_utc: datetime.datetime | None = None,
    ) -> list[dict[str, Any]]:
        eff_pool = self._effective_pool(state)
        roles = eff_pool.get("roles") or {}
        slots = eff_pool.get("slots") or {}
        strategy = str(eff_pool.get("strategy") or "priority_least_busy").strip().lower()

        role_ids = roles.get(role) if isinstance(roles.get(role), list) else []
        candidates: list[dict[str, Any]] = []
        for sid in role_ids:
            cfg = slots.get(sid)
            if not isinstance(cfg, dict):
                continue
            if not cfg.get("enabled", True):
                continue
            if caller == "browser" and not cfg.get("allowBrowserCaller", False):
                continue
            adapter_id = str(cfg.get("adapter") or "browser_ext")
            if self.registry.list_manifests() and not self.registry.has(adapter_id):
                continue
            cooled, _cd = self.is_slot_cooled_down(
                sid, pool=eff_pool, request_size_bytes=request_size_bytes, now_utc=now_utc
            )
            if cooled:
                continue
            item = dict(cfg)
            item["slotId"] = sid
            item["busyCount"] = self._busy_counts.get(sid, 0)
            candidates.append(item)

        if len(candidates) <= 1:
            return candidates

        if strategy == "round_robin":
            with self._lock:
                idx = self._rr_counters.get(role, 0) % len(candidates)
                self._rr_counters[role] = idx + 1
            return candidates[idx:] + candidates[:idx]
        if strategy == "priority":
            return sorted(candidates, key=lambda c: (int(c.get("priority", 100)), c["slotId"]))
        # Default: priority_least_busy (primary slots first, then least busy)
        return sorted(candidates, key=lambda c: (int(c.get("priority", 100)), int(c.get("busyCount", 0)), c["slotId"]))

    def select_slot(
        self,
        role: str,
        *,
        state: dict[str, Any] | None = None,
        request_size_bytes: int = 0,
        preferred_slot_id: str | None = None,
        caller: str = "host",
        now_utc: datetime.datetime | None = None,
    ) -> dict[str, Any] | None:
        cands = self.candidate_slots(
            role, state=state, request_size_bytes=request_size_bytes, caller=caller, now_utc=now_utc
        )
        if not cands:
            return None
        if preferred_slot_id:
            for c in cands:
                if c["slotId"] == preferred_slot_id:
                    return c
        return cands[0]

    def _persist_cooldown(
        self,
        slot_id: str,
        cooldown: CooldownState,
        *,
        slot_cfg: dict[str, Any] | None = None,
        updated_by: str = "pool",
    ) -> str:
        """Persist a cooldown under slot or account:<accountKey> (when global_scope=True)."""
        cfg = slot_cfg if slot_cfg is not None else ((self._effective_pool().get("slots") or {}).get(slot_id) or {})
        target_key = slot_id
        account_key = str(cfg.get("accountKey") or "").strip()
        if cooldown.global_scope and account_key:
            target_key = f"account:{account_key}"
        mode_state.set_slot_cooldown(target_key, cooldown.to_dict(), updated_by=updated_by, path=self.state_path)
        return target_key

    def record_network_signal(
        self,
        slot_id: str,
        signal: NetworkSignal,
        *,
        now_utc: datetime.datetime | None = None,
        updated_by: str = "pool",
    ) -> CooldownState | None:
        """Analyze a protocol-level NetworkSignal and persist any derived cooldown."""
        eff_pool = self._effective_pool()
        slots = eff_pool.get("slots") or {}
        cooldowns = eff_pool.get("cooldowns") or {}
        slot_cfg = slots.get(slot_id) or {}
        account_key = str(slot_cfg.get("accountKey") or "").strip()
        prev_cd = CooldownState.from_dict(cooldowns.get(slot_id)) or (
            CooldownState.from_dict(cooldowns.get(f"account:{account_key}")) if account_key else None
        )

        cd = classify_quota_cooldown(
            http_status=signal.http_status,
            message=signal.quota_detail or signal.error_message,
            quota_kind_hint=signal.quota_kind,
            retry_after_sec=signal.retry_after_sec,
            request_size_bytes=signal.request_size_bytes,
            previous=prev_cd,
            now_utc=now_utc,
        )
        if cd is None:
            return None

        self._persist_cooldown(slot_id, cd, slot_cfg=slot_cfg, updated_by=updated_by)
        return cd

    def execute_with_failover(
        self,
        role: str,
        fn: Callable[[dict[str, Any], WorkerTransportAdapter], dict[str, Any]],
        *,
        max_retries: int = 2,
        request_size_bytes: int = 0,
        caller: str = "host",
        now_utc: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        """Execute an operation across candidate slots with retryable-only failover."""
        cands = self.candidate_slots(role, request_size_bytes=request_size_bytes, caller=caller, now_utc=now_utc)
        if not cands:
            return {
                "ok": False,
                "error": f"no_healthy_slot_for_role:{role}",
                "code": "POOL_EXHAUSTED",
                "retryable": False,
            }

        max_attempts = len(cands) if max_retries <= 0 else min(max_retries + 1, len(cands))
        attempts: list[dict[str, Any]] = []
        last_res: dict[str, Any] = {}

        for idx in range(max_attempts):
            slot = cands[idx]
            sid = slot["slotId"]
            adapter = self.registry.get(str(slot.get("adapter") or "browser_ext"))
            if adapter is None:
                attempts.append({"slotId": sid, "error": "adapter_not_registered"})
                continue
            if adapter.adapter_kind == "openai_compat_api" and hasattr(adapter, "configure_slot"):
                cur_cfg = getattr(adapter, "_get_slot_cfg", lambda _s: None)(sid)
                if cur_cfg != slot:
                    adapter.configure_slot(sid, slot)  # type: ignore[attr-defined]

            with self._lock:
                self._busy_counts[sid] = self._busy_counts.get(sid, 0) + 1
            try:
                res = fn(slot, adapter)
            except Exception as exc:
                res = {"ok": False, "error": str(exc)}
            finally:
                with self._lock:
                    self._busy_counts[sid] = max(0, self._busy_counts.get(sid, 1) - 1)

            if isinstance(res, dict) and res.get("ok"):
                res.setdefault("slotId", sid)
                res.setdefault("adapterKind", adapter.adapter_kind)
                if attempts:
                    res["failoverHistory"] = attempts
                return res

            last_res = res if isinstance(res, dict) else {"ok": False, "error": str(res)}
            err_text = str(last_res.get("error") or last_res.get("detail") or "unknown_error")
            http_status = last_res.get("httpStatus")
            explicit_retryable = last_res.get("retryable")
            if isinstance(explicit_retryable, bool):
                retryable = explicit_retryable
                code = "EXPLICIT_RETRYABLE" if retryable else "NOT_RETRYABLE"
            else:
                retryable, code = classify_error_retryable(err_text, http_status=http_status)

            # Persist cooldown when the failed attempt returned structured network/cooldown info
            if isinstance(last_res.get("cooldown"), dict):
                cd_obj = CooldownState.from_dict(last_res["cooldown"])
                if cd_obj is not None:
                    self._persist_cooldown(sid, cd_obj, slot_cfg=slot, updated_by="pool:failover")
            elif isinstance(last_res.get("network"), dict):
                from transport.base import parse_network_signal

                self.record_network_signal(sid, parse_network_signal(last_res["network"]), now_utc=now_utc, updated_by="pool:failover")

            attempts.append({"slotId": sid, "error": err_text, "code": code, "retryable": retryable})
            if not retryable:
                return {
                    "ok": False,
                    "error": err_text,
                    "code": code,
                    "retryable": False,
                    "slotId": sid,
                    "failoverHistory": attempts,
                }

        return {
            "ok": False,
            "error": str(last_res.get("error") or "failover_exhausted"),
            "code": "FAILOVER_EXHAUSTED",
            "retryable": False,
            "failoverHistory": attempts,
        }

    def status_summary(
        self,
        *,
        state: dict[str, Any] | None = None,
        now_utc: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        eff_pool = self._effective_pool(state)
        slots_out: dict[str, Any] = {}
        for sid, cfg in (eff_pool.get("slots") or {}).items():
            cooled, cd = self.is_slot_cooled_down(sid, pool=eff_pool, now_utc=now_utc)
            slots_out[sid] = {
                "adapter": cfg.get("adapter"),
                "accountKey": cfg.get("accountKey"),
                "channelMode": cfg.get("channelMode"),
                "tabId": cfg.get("tabId"),
                "priority": cfg.get("priority"),
                "enabled": bool(cfg.get("enabled", True)),
                "allowBrowserCaller": bool(cfg.get("allowBrowserCaller", False)),
                "busyCount": self._busy_counts.get(sid, 0),
                "cooledDown": cooled,
                "cooldown": cd.to_dict() if cd else None,
            }
        return {
            "strategy": eff_pool.get("strategy", "priority_least_busy"),
            "synthesizedFromBoundTabs": bool(eff_pool.get("synthesizedFromBoundTabs", False)),
            "roles": eff_pool.get("roles") or {},
            "slotCount": len(slots_out),
            "slots": slots_out,
            "registeredAdapters": self.registry.list_manifests(),
        }
