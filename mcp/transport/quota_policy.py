# -*- coding: utf-8 -*-
"""Protocol-grade 429 & quota cooldown classifier.

Ported and refined from AIStudio2API's `internal/aistudio/quota.go`:
  - Classifies daily quota (resetting at America/Los_Angeles 00:00), minute quota,
    plan usage limits (`resets in X hours, Y minutes`), zero-limit (`limit: 0`),
    explicit `Retry-After` / `retryDelay`, and escalating short-limit backoff.
  - Supports request-size-aware rejection (`rejectedSizeBytes`) so a 200K request
    rejected by plan/daily limits does not unnecessarily block tiny probes/turns.
  - Pure Python standard library with safe Windows fallback when `tzdata` is absent.
"""

from __future__ import annotations

import datetime
import re
from dataclasses import dataclass
from typing import Any

from .base import _opt_int

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]
    ZoneInfoNotFoundError = Exception  # type: ignore[assignment,misc]

PLAN_LIMIT_BACKOFF_SEC = (60, 300, 900, 1800, 3600)
REJECTED_SIZE_BACKOFF_SEC = (300, 900, 1800, 3600)

_QUOTA_LIMIT_RE = re.compile(r"limit:\s*(\d+)", re.I)
_USAGE_LIMIT_RESET_RE = re.compile(
    r"resets?\s+in\s+(?:(\d+)\s*hours?)?(?:\s*,?\s*(?:and\s+)?)?(?:(\d+)\s*minutes?)?",
    re.I,
)
_RETRY_DELAY_RE = re.compile(r"retry(?:_delay|delay|[\s-]*after)[\s:=]+\"?(\d+(?:\.\d+)?)\s*s?\"?", re.I)

_DAILY_EVIDENCE_TOKENS = (
    "/day/",
    "perday",
    "per_day",
    "per day",
    "daily limit",
    "daily quota",
    "reached your daily",
    "try again tomorrow",
    "每日限额",
    "每日配额",
)

_MINUTE_EVIDENCE_TOKENS = (
    "/min/",
    "perminute",
    "per_min",
    "per minute",
    "rpm",
    "tpm",
    "每分钟",
)


def _utc_iso(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_iso(raw: str | None) -> datetime.datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except ValueError:
        return None


def _us_pacific_offset(utc_dt: datetime.datetime) -> datetime.timezone:
    """Compute US Pacific (PST UTC-8 / PDT UTC-7) offset without external tzdata.

    DST starts 2nd Sunday of March at 02:00 PST (10:00 UTC) and ends 1st Sunday of
    November at 02:00 PDT (09:00 UTC).
    """
    year = utc_dt.year
    # 2nd Sunday in March
    mar1 = datetime.datetime(year, 3, 1, tzinfo=datetime.timezone.utc)
    first_sun_mar = 1 + ((6 - mar1.weekday()) % 7)
    dst_start = datetime.datetime(year, 3, first_sun_mar + 7, 10, 0, tzinfo=datetime.timezone.utc)
    # 1st Sunday in November
    nov1 = datetime.datetime(year, 11, 1, tzinfo=datetime.timezone.utc)
    first_sun_nov = 1 + ((6 - nov1.weekday()) % 7)
    dst_end = datetime.datetime(year, 11, first_sun_nov, 9, 0, tzinfo=datetime.timezone.utc)
    if dst_start <= utc_dt < dst_end:
        return datetime.timezone(datetime.timedelta(hours=-7), name="PDT")
    return datetime.timezone(datetime.timedelta(hours=-8), name="PST")


def next_pacific_midnight_utc(now_utc: datetime.datetime | None = None) -> datetime.datetime:
    """Return the UTC timestamp of the next 00:00 America/Los_Angeles quota reset."""
    cur = (now_utc or datetime.datetime.now(datetime.timezone.utc)).astimezone(datetime.timezone.utc)
    if ZoneInfo is not None:
        try:
            la = ZoneInfo("America/Los_Angeles")
            local = cur.astimezone(la)
            next_day = local.date() + datetime.timedelta(days=1)
            next_midnight = datetime.datetime(next_day.year, next_day.month, next_day.day, 0, 0, 0, tzinfo=la)
            return next_midnight.astimezone(datetime.timezone.utc)
        except ZoneInfoNotFoundError:
            pass
    tz = _us_pacific_offset(cur)
    local = cur.astimezone(tz)
    next_day = local.date() + datetime.timedelta(days=1)
    # Re-evaluate DST offset at the target midnight date
    approx_utc = datetime.datetime(next_day.year, next_day.month, next_day.day, 8, 0, 0, tzinfo=datetime.timezone.utc)
    target_tz = _us_pacific_offset(approx_utc)
    next_midnight = datetime.datetime(next_day.year, next_day.month, next_day.day, 0, 0, 0, tzinfo=target_tz)
    return next_midnight.astimezone(datetime.timezone.utc)


def _has_daily_evidence(text: str) -> bool:
    low = text.lower()
    return any(tok in low for tok in _DAILY_EVIDENCE_TOKENS)


def _has_minute_evidence(text: str) -> bool:
    low = text.lower()
    return any(tok in low for tok in _MINUTE_EVIDENCE_TOKENS)


def _is_zero_quota_limit(message: str) -> bool:
    matches = _QUOTA_LIMIT_RE.findall(message or "")
    return bool(matches) and all(m == "0" for m in matches)


def _parse_usage_limit_reset(message: str) -> float | None:
    m = _USAGE_LIMIT_RESET_RE.search(message or "")
    if not m:
        return None
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2) or 0)
    if hours == 0 and minutes == 0:
        return None
    return float(hours * 3600 + minutes * 60)


def _parse_retry_delay(message: str) -> float | None:
    m = _RETRY_DELAY_RE.search(message or "")
    if not m:
        return None
    try:
        val = float(m.group(1))
        return val if val > 0 else None
    except ValueError:
        return None


@dataclass
class CooldownState:
    """Serializable slot or account cooldown state."""

    until: str
    kind: str
    reason: str = ""
    level: int = 0
    global_scope: bool = False
    rejected_size_bytes: int = 0
    rejected_until: str = ""
    rejected_level: int = 0

    def is_request_quota_kind(self) -> bool:
        return self.kind in ("plan", "daily")

    def active(self, now_utc: datetime.datetime | None = None) -> bool:
        cur = (now_utc or datetime.datetime.now(datetime.timezone.utc)).astimezone(datetime.timezone.utc)
        until_dt = _parse_iso(self.until)
        return until_dt is not None and cur < until_dt

    def rejects_request(self, request_size_bytes: int, now_utc: datetime.datetime | None = None) -> bool:
        """Return True if this cooldown blocks a request of `request_size_bytes`.

        For `plan`/`daily` limits with an active `rejected_size_bytes` window (`rejected_until`),
        requests strictly smaller than `rejected_size_bytes` are allowed to probe through
        (matching AIStudio2API's `RequestQuotaCooldown` fallback semantics), while unknown size (`<= 0`)
        or expired size-rejection windows fail safe to blocking until `until`.
        """
        cur = (now_utc or datetime.datetime.now(datetime.timezone.utc)).astimezone(datetime.timezone.utc)
        if not self.active(cur):
            return False
        if self.is_request_quota_kind() and self.rejected_size_bytes > 0 and request_size_bytes > 0:
            rej_until = _parse_iso(self.rejected_until)
            if rej_until is None or cur < rej_until:
                return request_size_bytes >= self.rejected_size_bytes
        return True

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "until": self.until,
            "kind": self.kind,
            "reason": self.reason,
            "level": self.level,
            "globalScope": self.global_scope,
        }
        if self.rejected_size_bytes > 0:
            out["rejectedSizeBytes"] = self.rejected_size_bytes
        if self.rejected_until:
            out["rejectedUntil"] = self.rejected_until
        if self.rejected_level > 0:
            out["rejectedLevel"] = self.rejected_level
        return out

    @classmethod
    def from_dict(cls, raw: Any) -> "CooldownState | None":
        if not isinstance(raw, dict):
            return None
        until = str(raw.get("until") or "").strip()
        kind = str(raw.get("kind") or "").strip().lower()
        if not until or not kind:
            return None
        return cls(
            until=until,
            kind=kind,
            reason=str(raw.get("reason") or "").strip(),
            level=max(0, _opt_int(raw.get("level")) or 0),
            global_scope=bool(raw.get("globalScope", raw.get("global_scope", False))),
            rejected_size_bytes=max(0, _opt_int(raw.get("rejectedSizeBytes", raw.get("rejected_size_bytes", 0))) or 0),
            rejected_until=str(raw.get("rejectedUntil", raw.get("rejected_until", "")) or "").strip(),
            rejected_level=max(0, _opt_int(raw.get("rejectedLevel", raw.get("rejected_level", 0))) or 0),
        )


def classify_quota_cooldown(
    *,
    http_status: int | None = None,
    message: str = "",
    quota_kind_hint: str = "",
    retry_after_sec: float | None = None,
    metadata: dict[str, Any] | None = None,
    request_size_bytes: int = 0,
    previous: CooldownState | None = None,
    now_utc: datetime.datetime | None = None,
) -> CooldownState | None:
    """Classify an upstream 429/403/503 or quota message into a structured CooldownState."""
    cur = (now_utc or datetime.datetime.now(datetime.timezone.utc)).astimezone(datetime.timezone.utc)
    meta = metadata if isinstance(metadata, dict) else {}
    msg = str(message or "").strip()
    low_msg = msg.lower()
    hint = str(quota_kind_hint or "").strip().lower()

    is_quota = (
        http_status == 429
        or hint in ("daily", "minute", "plan", "short", "zero_limit")
        or _has_daily_evidence(low_msg)
        or _has_minute_evidence(low_msg)
        or "reached your usage limit" in low_msg
        or "quota exceeded" in low_msg
        or "rate limit" in low_msg
        or "额度已用完" in msg
        or "配额已用完" in msg
    )
    if not is_quota:
        if http_status == 403:
            prev_level = previous.level if (previous and previous.kind == "permission_denied") else 0
            level = min(prev_level + 1, len(PLAN_LIMIT_BACKOFF_SEC))
            until = cur + datetime.timedelta(seconds=PLAN_LIMIT_BACKOFF_SEC[level - 1])
            return CooldownState(
                until=_utc_iso(until),
                kind="permission_denied",
                reason=f"HTTP 403 permission denied: {msg[:180]}",
                level=level,
                global_scope=False,
            )
        if http_status == 503:
            delay = retry_after_sec if (retry_after_sec and retry_after_sec > 0) else 30.0
            return CooldownState(
                until=_utc_iso(cur + datetime.timedelta(seconds=delay)),
                kind="transient_503",
                reason=f"HTTP 503 transient overload: {msg[:180]}",
                level=1,
                global_scope=False,
            )
        return None

    meta_text = " ".join(
        str(meta.get(k) or "") for k in ("quota_metric", "quota_limit", "quota_unit")
    ).lower()
    global_scope = (
        ("_global" in meta_text or "perprojectperuser" in meta_text)
        and "per_model" not in meta_text
        and "permodel" not in meta_text
        and "{model}" not in meta_text
    )

    kind = "short"
    until_dt = cur + datetime.timedelta(seconds=60)
    escalate = False

    evidences = [
        str(meta.get("quota_unit") or ""),
        str(meta.get("quota_limit") or ""),
        str(meta.get("quota_metric") or ""),
        msg,
    ]
    for ev in evidences:
        if _has_daily_evidence(ev):
            kind = "daily"
            until_dt = next_pacific_midnight_utc(cur)
            break
        if _has_minute_evidence(ev):
            kind = "minute"
            win_start = str(meta.get("window_start_time") or "").strip()
            if win_start.isdigit():
                try:
                    ws_dt = datetime.datetime.fromtimestamp(int(win_start), tz=datetime.timezone.utc) + datetime.timedelta(seconds=60)
                    if cur < ws_dt <= cur + datetime.timedelta(seconds=60):
                        until_dt = ws_dt
                    else:
                        until_dt = cur + datetime.timedelta(seconds=60)
                except (OverflowError, OSError, ValueError):
                    until_dt = cur + datetime.timedelta(seconds=60)
            else:
                until_dt = cur + datetime.timedelta(seconds=60)
            break

    if _is_zero_quota_limit(msg) or hint == "zero_limit":
        kind = "zero_limit"
    elif kind == "short" and hint in ("daily", "minute", "plan"):
        kind = hint
        if kind == "daily":
            until_dt = next_pacific_midnight_utc(cur)

    eff_retry = retry_after_sec if (retry_after_sec is not None and retry_after_sec > 0) else _parse_retry_delay(msg)
    plan_reset = _parse_usage_limit_reset(msg)

    if eff_retry is not None and eff_retry > 0:
        retry_until = cur + datetime.timedelta(seconds=eff_retry)
        # Never shorten a genuine Pacific-midnight daily reset via a short proxy Retry-After header
        until_dt = max(until_dt, retry_until) if kind == "daily" else retry_until
    elif plan_reset is not None and plan_reset > 0:
        kind = "plan"
        until_dt = cur + datetime.timedelta(seconds=plan_reset)
    elif kind == "short" or (kind == "plan" and plan_reset is None):
        escalate = True
        if "reached your usage limit" in low_msg or bool(meta.get("per_user_quota")):
            kind = "plan"

    level = 0
    if escalate:
        if previous and previous.kind == kind and previous.level > 0:
            if previous.active(cur):
                until_prev = _parse_iso(previous.until)
                if until_prev is not None:
                    until_dt = until_prev
                    level = previous.level
                else:
                    level = min(previous.level + 1, len(PLAN_LIMIT_BACKOFF_SEC))
                    until_dt = cur + datetime.timedelta(seconds=PLAN_LIMIT_BACKOFF_SEC[level - 1])
            else:
                level = min(previous.level + 1, len(PLAN_LIMIT_BACKOFF_SEC))
                until_dt = cur + datetime.timedelta(seconds=PLAN_LIMIT_BACKOFF_SEC[level - 1])
        else:
            level = 1
            until_dt = cur + datetime.timedelta(seconds=PLAN_LIMIT_BACKOFF_SEC[0])

    cd = CooldownState(
        until=_utc_iso(until_dt),
        kind=kind,
        reason=f"{kind}: {msg[:200]}" if msg else f"{kind}: HTTP {http_status or 429}",
        level=level,
        global_scope=global_scope,
    )
    if cd.is_request_quota_kind() and request_size_bytes > 0:
        cd = apply_rejected_size(cd, previous=previous, request_size_bytes=request_size_bytes, now_utc=cur)
    return cd


def apply_rejected_size(
    cooldown: CooldownState,
    *,
    previous: CooldownState | None,
    request_size_bytes: int,
    now_utc: datetime.datetime | None = None,
) -> CooldownState:
    """Attach byte-size-aware rejection threshold (ported from `CooldownState.withRejection`)."""
    cur = (now_utc or datetime.datetime.now(datetime.timezone.utc)).astimezone(datetime.timezone.utc)
    prev_size = previous.rejected_size_bytes if previous else 0
    prev_until_raw = previous.rejected_until if previous else ""
    prev_until = _parse_iso(prev_until_raw)
    prev_level = previous.rejected_level if previous else 0

    if request_size_bytes <= 0:
        cooldown.rejected_size_bytes = prev_size
        cooldown.rejected_until = prev_until_raw
        cooldown.rejected_level = prev_level
        return cooldown

    if prev_until is not None and cur < prev_until and prev_size > 0:
        cooldown.rejected_size_bytes = min(request_size_bytes, prev_size)
        cooldown.rejected_until = prev_until_raw
        cooldown.rejected_level = max(1, prev_level)
    else:
        next_level = min(prev_level + 1, len(REJECTED_SIZE_BACKOFF_SEC))
        cooldown.rejected_level = next_level
        cooldown.rejected_size_bytes = request_size_bytes
        cooldown.rejected_until = _utc_iso(cur + datetime.timedelta(seconds=REJECTED_SIZE_BACKOFF_SEC[next_level - 1]))
    return cooldown
