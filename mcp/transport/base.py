# -*- coding: utf-8 -*-
"""Unified transport adapter contracts and protocol-level network signal models.

Zero third-party runtime dependencies (Python standard library only).
Shared across BrowserExtAdapter (Route A), CdpObserver (Tier 2 read-only sidecar),
OpenAICompatApiAdapter (Route B / official API), ChannelPool, supervisor_mcp,
and watch_worker.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

AdapterKind = Literal["browser_ext", "openai_compat_api"]
StreamPhase = Literal[
    "idle",
    "request_sent",
    "streaming",
    "completed",
    "http_error",
    "network_failed",
    "unknown",
]

VALID_STREAM_PHASES = frozenset(
    {"idle", "request_sent", "streaming", "completed", "http_error", "network_failed", "unknown"}
)


def _opt_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool) or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _opt_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool) or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _opt_float_or_none(val: Any) -> float | None:
    if val is None or isinstance(val, bool) or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class NetworkSignal:
    """Protocol-level observation from Tier 1 (MAIN-world tap) or Tier 2 (CDP observer)."""

    source: Literal["main_tap", "cdp", "api", "none"] = "none"
    rpc_method: str = ""
    phase: StreamPhase = "unknown"
    http_status: int | None = None
    retry_after_sec: float | None = None
    quota_kind: str = ""
    quota_detail: str = ""
    bytes_received: int = 0
    last_chunk_at: float = 0.0
    stream_completed_at: float = 0.0
    full_reply_len: int = 0
    event_seq: int = 0
    page_seq: int = 0
    bridge_seq: int = 0
    request_size_bytes: int = 0
    error_message: str = ""
    crashed: bool = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "source": self.source,
            "rpcMethod": self.rpc_method,
            "phase": self.phase,
            "httpStatus": self.http_status,
            "retryAfterSec": self.retry_after_sec,
            "quotaKind": self.quota_kind,
            "quotaDetail": self.quota_detail,
            "bytesReceived": self.bytes_received,
            "lastChunkAt": self.last_chunk_at,
            "streamCompletedAt": self.stream_completed_at,
            "fullReplyLen": self.full_reply_len,
            "eventSeq": self.event_seq,
            "requestSizeBytes": self.request_size_bytes,
            "errorMessage": self.error_message,
            "crashed": self.crashed,
        }
        if self.page_seq > 0:
            out["pageSeq"] = self.page_seq
        if self.bridge_seq > 0:
            out["bridgeSeq"] = self.bridge_seq
        return out


def _opt_epoch_sec(val: Any) -> float:
    """Normalize an epoch timestamp (seconds or milliseconds) to float seconds."""
    ts = _opt_float(val, 0.0)
    if ts > 1e11:  # Milliseconds since epoch -> convert to seconds
        ts /= 1000.0
    return max(0.0, ts)


def parse_network_signal(raw: Any) -> NetworkSignal:
    """Normalize a camelCase or snake_case dict into a NetworkSignal."""
    if isinstance(raw, NetworkSignal):
        return raw
    if not isinstance(raw, dict) or not raw:
        return NetworkSignal()

    src_raw = str(raw.get("source") or "none").strip().lower()
    source: Literal["main_tap", "cdp", "api", "none"]
    if src_raw in ("main_tap", "cdp", "api", "none"):
        source = src_raw  # type: ignore[assignment]
    else:
        source = "none"

    phase_raw = str(raw.get("phase") or "unknown").strip().lower()
    phase: StreamPhase = phase_raw if phase_raw in VALID_STREAM_PHASES else "unknown"  # type: ignore[assignment]

    def _pick(*keys: str) -> Any:
        for k in keys:
            if k in raw and raw[k] is not None:
                return raw[k]
        return None

    return NetworkSignal(
        source=source,
        rpc_method=str(_pick("rpcMethod", "rpc_method") or "").strip(),
        phase=phase,
        http_status=_opt_int(_pick("httpStatus", "http_status")),
        retry_after_sec=_opt_float_or_none(_pick("retryAfterSec", "retry_after_sec")),
        quota_kind=str(_pick("quotaKind", "quota_kind") or "").strip().lower(),
        quota_detail=str(_pick("quotaDetail", "quota_detail") or "").strip()[:320],
        bytes_received=max(0, int(_opt_float(_pick("bytesReceived", "bytes_received"), 0.0))),
        last_chunk_at=_opt_epoch_sec(_pick("lastChunkAt", "last_chunk_at")),
        stream_completed_at=_opt_epoch_sec(_pick("streamCompletedAt", "stream_completed_at")),
        full_reply_len=max(0, int(_opt_float(_pick("fullReplyLen", "full_reply_len"), 0.0))),
        event_seq=max(0, int(_opt_float(_pick("eventSeq", "event_seq"), 0.0))),
        page_seq=max(0, int(_opt_float(_pick("pageSeq", "page_seq"), 0.0))),
        bridge_seq=max(0, int(_opt_float(_pick("bridgeSeq", "bridge_seq"), 0.0))),
        request_size_bytes=max(0, int(_opt_float(_pick("requestSizeBytes", "request_size_bytes"), 0.0))),
        error_message=str(_pick("errorMessage", "error_message") or "").strip()[:320],
        crashed=bool(_pick("crashed") or False),
    )


def merge_network_signals(primary: NetworkSignal, secondary: NetworkSignal) -> NetworkSignal:
    """Merge Tier 1 (main_tap) and Tier 2 (cdp) signals, preferring crash/429/fresher evidence."""
    if primary.source == "none":
        return secondary
    if secondary.source == "none":
        return primary

    # Crash or explicit 429/503 from either source takes immediate precedence.
    crashed = primary.crashed or secondary.crashed
    http_status = primary.http_status
    retry_after = primary.retry_after_sec
    quota_kind = primary.quota_kind
    quota_detail = primary.quota_detail
    error_message = primary.error_message

    if secondary.http_status in (429, 503, 403) and http_status not in (429, 503):
        http_status = secondary.http_status
        retry_after = secondary.retry_after_sec if secondary.retry_after_sec is not None else retry_after
        quota_kind = secondary.quota_kind or quota_kind
        quota_detail = secondary.quota_detail or quota_detail
        error_message = secondary.error_message or error_message
    elif http_status is None and secondary.http_status is not None:
        http_status = secondary.http_status

    # Pick fresher stream timing/phase.
    p_ts = max(primary.last_chunk_at, primary.stream_completed_at)
    s_ts = max(secondary.last_chunk_at, secondary.stream_completed_at)
    fresher = secondary if (s_ts > p_ts and secondary.phase != "unknown") else primary

    return NetworkSignal(
        source=fresher.source if fresher.source != "none" else primary.source,
        rpc_method=primary.rpc_method or secondary.rpc_method,
        phase="network_failed" if crashed else (fresher.phase if fresher.phase != "unknown" else primary.phase),
        http_status=http_status,
        retry_after_sec=retry_after if retry_after is not None else secondary.retry_after_sec,
        quota_kind=quota_kind or secondary.quota_kind,
        quota_detail=quota_detail or secondary.quota_detail,
        bytes_received=max(primary.bytes_received, secondary.bytes_received),
        last_chunk_at=max(primary.last_chunk_at, secondary.last_chunk_at),
        stream_completed_at=max(primary.stream_completed_at, secondary.stream_completed_at),
        full_reply_len=max(primary.full_reply_len, secondary.full_reply_len),
        event_seq=max(primary.event_seq, secondary.event_seq),
        page_seq=max(primary.page_seq, secondary.page_seq),
        bridge_seq=max(primary.bridge_seq, secondary.bridge_seq),
        request_size_bytes=max(primary.request_size_bytes, secondary.request_size_bytes),
        error_message=error_message or secondary.error_message,
        crashed=crashed,
    )


@dataclass
class TransportSnapshot:
    """Unified worker slot snapshot compatible with supervisor_mcp & watch_worker."""

    ok: bool
    slot_id: str
    adapter_kind: AdapterKind
    channel_mode: str
    tab_id: int | None = None
    state: str = "idle"
    network: NetworkSignal = field(default_factory=NetworkSignal)
    context_tokens: int | None = None
    context_token_source: str = ""
    last_reply_tail: str = ""
    full_reply_available: bool = False
    sentinel: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def to_inspect_dict(self) -> dict[str, Any]:
        """Project back into the exact inspect dict schema expected by legacy callers."""
        out = dict(self.raw)
        out["ok"] = self.ok
        out["slotId"] = self.slot_id
        out["adapterKind"] = self.adapter_kind
        if self.channel_mode and not out.get("channelMode"):
            out["channelMode"] = self.channel_mode
        if self.tab_id is not None:
            out["tabId"] = self.tab_id
        if self.state and not out.get("state"):
            out["state"] = self.state
        if self.network.source != "none":
            out["network"] = self.network.to_dict()
        if self.context_tokens is not None and out.get("contextTokens") is None:
            out["contextTokens"] = self.context_tokens
        if self.context_token_source and not out.get("contextTokenSource"):
            out["contextTokenSource"] = self.context_token_source
        if self.last_reply_tail and not out.get("lastReplyTail"):
            out["lastReplyTail"] = self.last_reply_tail
        out["fullReplyAvailable"] = bool(
            self.full_reply_available
            or out.get("fullReplyAvailable")
            or bool(out.get("lastAssistantReply"))
            or self.network.full_reply_len > 0
        )
        if self.sentinel is not None and out.get("sentinel") is None:
            out["sentinel"] = self.sentinel
        return out

    @classmethod
    def from_raw_inspect(
        cls,
        raw: dict[str, Any],
        *,
        slot_id: str,
        adapter_kind: AdapterKind,
        tab_id: int | None = None,
        network: NetworkSignal | None = None,
    ) -> "TransportSnapshot":
        net = network if network is not None else parse_network_signal(raw.get("network"))
        return cls(
            ok=bool(raw.get("ok")),
            slot_id=slot_id,
            adapter_kind=adapter_kind,
            channel_mode=str(raw.get("channelMode") or ""),
            tab_id=tab_id if tab_id is not None else _opt_int(raw.get("tabId")),
            state=str(raw.get("state") or ("idle" if raw.get("ok") else "offline_or_crashed")),
            network=net,
            context_tokens=_opt_int(raw.get("contextTokens")),
            context_token_source=str(raw.get("contextTokenSource") or ""),
            last_reply_tail=str(raw.get("lastReplyTail") or ""),
            full_reply_available=bool(raw.get("fullReplyAvailable") or raw.get("lastAssistantReply") or net.full_reply_len > 0),
            sentinel=raw.get("sentinel"),
            raw=dict(raw),
        )


class WorkerTransportAdapter(Protocol):
    """Pluggable worker transport interface (BrowserExtAdapter, OpenAICompatApiAdapter, etc.)."""

    adapter_id: str
    adapter_kind: AdapterKind

    def manifest(self) -> dict[str, Any]: ...

    def list_slots(self) -> list[dict[str, Any]]: ...

    def inspect(
        self,
        slot_ref: str | int,
        *,
        recent_turns: int = 3,
        summary_only: bool = False,
        include_full_reply: bool = False,
        timeout_sec: float = 15.0,
    ) -> TransportSnapshot: ...

    def dispatch(
        self,
        slot_ref: str | int,
        prompt: str,
        *,
        options: dict[str, Any] | None = None,
        timeout_sec: float = 28.0,
    ) -> dict[str, Any]: ...

    def intervene(
        self,
        slot_ref: str | int,
        action: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout_sec: float = 20.0,
    ) -> dict[str, Any]: ...

    def read_full_reply(self, slot_ref: str | int, *, timeout_sec: float = 12.0) -> dict[str, Any]: ...


_NON_RETRYABLE_PATTERNS = (
    re.compile(r"content_blocked|safety|policy\s+violation|prohibited|harmful", re.I),
    re.compile(r"governance_blocked|protected_asset|forbid_git_push|forbidden_branch", re.I),
    re.compile(r"invalid_api_key|invalid_argument|invalid_tab_id|empty_prompt", re.I),
    re.compile(r"env_var_required|composer_has_user_draft|disallowed_worker_url", re.I),
    re.compile(r"proxy_generation_disabled", re.I),
)

_RETRYABLE_PATTERNS = (
    re.compile(r"429|too many requests|rate limit|quota|resource_exhausted", re.I),
    re.compile(r"\b5\d{2}\b|bad gateway|service unavailable|internal server error", re.I),
    re.compile(r"timeout|timed out|econnreset|econnrefused|network|connection refused", re.I),
    re.compile(r"crashed|page_closed|page_crashed|offline_or_crashed|extension_ack_timeout|extension_not_connected", re.I),
)


def classify_error_retryable(error_text: str, *, http_status: int | None = None) -> tuple[bool, str]:
    """Classify an error into (retryable, code) inspired by WebAI2API/utils/error.js."""
    text = str(error_text or "").strip()
    if http_status == 429:
        return True, "HTTP_429_QUOTA"
    if http_status is not None and 500 <= http_status < 600:
        return True, f"HTTP_{http_status}"
    if http_status in (400, 401, 422):
        return False, f"HTTP_{http_status}"
    if http_status == 403:
        # 403 on a single account/slot can be retried on another slot unless explicitly non-retryable.
        for pat in _NON_RETRYABLE_PATTERNS:
            if pat.search(text):
                return False, "NON_RETRYABLE_403"
        return True, "HTTP_403_SLOT_REJECTED"

    for pat in _NON_RETRYABLE_PATTERNS:
        if pat.search(text):
            return False, "NON_RETRYABLE"
    for pat in _RETRYABLE_PATTERNS:
        if pat.search(text):
            return True, "RETRYABLE_TRANSIENT"
    return False, "UNKNOWN_ERROR"
