# -*- coding: utf-8 -*-
"""Tests for mcp/transport/quota_policy.py (protocol-grade 429 & cooldown policy)."""

from __future__ import annotations

import datetime
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MCP_DIR = ROOT / "mcp"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

from transport.quota_policy import (  # noqa: E402
    CooldownState,
    _us_pacific_offset,
    classify_quota_cooldown,
    next_pacific_midnight_utc,
)


def test_pacific_midnight_pst_and_pdt() -> None:
    # Winter (PST = UTC-8): 2026-01-15 10:00Z -> 2026-01-15 02:00 PST -> next midnight 2026-01-16 08:00Z
    winter = datetime.datetime(2026, 1, 15, 10, 0, 0, tzinfo=datetime.timezone.utc)
    reset_w = next_pacific_midnight_utc(winter)
    assert reset_w == datetime.datetime(2026, 1, 16, 8, 0, 0, tzinfo=datetime.timezone.utc), reset_w
    assert _us_pacific_offset(winter).utcoffset(winter) == datetime.timedelta(hours=-8)

    # Summer (PDT = UTC-7): 2026-07-15 10:00Z -> 2026-07-15 03:00 PDT -> next midnight 2026-07-16 07:00Z
    summer = datetime.datetime(2026, 7, 15, 10, 0, 0, tzinfo=datetime.timezone.utc)
    reset_s = next_pacific_midnight_utc(summer)
    assert reset_s == datetime.datetime(2026, 7, 16, 7, 0, 0, tzinfo=datetime.timezone.utc), reset_s
    assert _us_pacific_offset(summer).utcoffset(summer) == datetime.timedelta(hours=-7)


def test_daily_quota_and_global_scope() -> None:
    now = datetime.datetime(2026, 1, 15, 12, 0, 0, tzinfo=datetime.timezone.utc)
    cd = classify_quota_cooldown(
        http_status=429,
        message="You have reached your daily limit. Try again tomorrow.",
        metadata={"quota_metric": "generativelanguage_global_requests", "quota_unit": "1/day/{project}"},
        now_utc=now,
    )
    assert cd is not None
    assert cd.kind == "daily"
    assert cd.global_scope is True
    assert cd.until == "2026-01-16T08:00:00Z"
    assert cd.active(now) is True
    assert cd.active(datetime.datetime(2026, 1, 16, 8, 0, 1, tzinfo=datetime.timezone.utc)) is False

    # Per-model daily limit must NOT set global_scope=True
    cd_model = classify_quota_cooldown(
        http_status=429,
        message="Quota exceeded per day",
        metadata={"quota_metric": "generativelanguage_per_model_global"},
        now_utc=now,
    )
    assert cd_model is not None and cd_model.global_scope is False


def test_plan_reset_and_retry_after() -> None:
    now = datetime.datetime(2026, 5, 1, 10, 0, 0, tzinfo=datetime.timezone.utc)
    cd_plan = classify_quota_cooldown(
        http_status=429,
        message="You have reached your usage limit, resets in 2 hours, 30 minutes.",
        now_utc=now,
    )
    assert cd_plan is not None
    assert cd_plan.kind == "plan"
    assert cd_plan.until == "2026-05-01T12:30:00Z"

    cd_ra = classify_quota_cooldown(
        http_status=429,
        message="Rate limit exceeded",
        retry_after_sec=45.0,
        now_utc=now,
    )
    assert cd_ra is not None
    assert cd_ra.until == "2026-05-01T10:00:45Z"


def test_minute_quota_and_zero_limit() -> None:
    now = datetime.datetime(2026, 5, 1, 10, 0, 20, tzinfo=datetime.timezone.utc)
    ws = str(int(datetime.datetime(2026, 5, 1, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp()))
    cd_min = classify_quota_cooldown(
        http_status=429,
        message="Requests per minute exceeded",
        metadata={"quota_unit": "1/min/{project}", "window_start_time": ws},
        now_utc=now,
    )
    assert cd_min is not None
    assert cd_min.kind == "minute"
    assert cd_min.until == "2026-05-01T10:01:00Z"

    cd_zero = classify_quota_cooldown(
        http_status=429,
        message="Quota exceeded for metric X, limit: 0, metric Y, limit: 0",
        now_utc=now,
    )
    assert cd_zero is not None
    assert cd_zero.kind == "zero_limit"


def test_escalating_short_backoff() -> None:
    t0 = datetime.datetime(2026, 5, 1, 10, 0, 0, tzinfo=datetime.timezone.utc)
    cd1 = classify_quota_cooldown(http_status=429, message="Too many requests", now_utc=t0)
    assert cd1 is not None and cd1.kind == "short" and cd1.level == 1
    assert cd1.until == "2026-05-01T10:01:00Z"

    # While still active, returns same window
    cd1_dup = classify_quota_cooldown(
        http_status=429,
        message="Too many requests",
        previous=cd1,
        now_utc=t0 + datetime.timedelta(seconds=20),
    )
    assert cd1_dup is not None and cd1_dup.level == 1 and cd1_dup.until == cd1.until

    # After expiry, escalates to level 2 (5 min)
    t1 = t0 + datetime.timedelta(seconds=70)
    cd2 = classify_quota_cooldown(http_status=429, message="Too many requests", previous=cd1, now_utc=t1)
    assert cd2 is not None and cd2.level == 2
    assert cd2.until == "2026-05-01T10:06:10Z"


def test_rejected_size_aware_filtering_and_roundtrip() -> None:
    now = datetime.datetime(2026, 5, 1, 10, 0, 0, tzinfo=datetime.timezone.utc)
    cd = classify_quota_cooldown(
        http_status=429,
        message="Daily quota reached",
        request_size_bytes=200_000,
        now_utc=now,
    )
    assert cd is not None
    assert cd.rejected_size_bytes == 200_000
    assert cd.rejects_request(250_000, now_utc=now) is True
    assert cd.rejects_request(200_000, now_utc=now) is True
    # Smaller 4KB probe is allowed through despite 200KB rejection!
    assert cd.rejects_request(4_000, now_utc=now) is False
    # Unknown size (0) fails safe (blocked)
    assert cd.rejects_request(0, now_utc=now) is True

    # Roundtrip serialization
    restored = CooldownState.from_dict(cd.to_dict())
    assert restored is not None
    assert restored.rejected_size_bytes == 200_000
    assert restored.kind == "daily"


def test_403_and_503_classification() -> None:
    now = datetime.datetime(2026, 5, 1, 10, 0, 0, tzinfo=datetime.timezone.utc)
    cd403 = classify_quota_cooldown(http_status=403, message="Permission denied", now_utc=now)
    assert cd403 is not None and cd403.kind == "permission_denied" and cd403.level == 1

    cd503 = classify_quota_cooldown(http_status=503, message="Backend overloaded", retry_after_sec=12.0, now_utc=now)
    assert cd503 is not None and cd503.kind == "transient_503"
    assert cd503.until == "2026-05-01T10:00:12Z"

    assert classify_quota_cooldown(http_status=200, message="OK", now_utc=now) is None


def test_quota_kind_hint_and_daily_never_shortened_by_retry_after() -> None:
    now = datetime.datetime(2026, 1, 15, 12, 0, 0, tzinfo=datetime.timezone.utc)
    # Hint alone (with empty message) must still classify as daily -> PT midnight
    cd_hint = classify_quota_cooldown(http_status=429, message="", quota_kind_hint="daily", now_utc=now)
    assert cd_hint is not None and cd_hint.kind == "daily" and cd_hint.until == "2026-01-16T08:00:00Z"

    # Short proxy Retry-After (120s) must NOT shorten a genuine daily PT-midnight reset
    cd_daily_ra = classify_quota_cooldown(
        http_status=429,
        message="You have reached your daily limit",
        retry_after_sec=120.0,
        now_utc=now,
    )
    assert cd_daily_ra is not None and cd_daily_ra.kind == "daily"
    assert cd_daily_ra.until == "2026-01-16T08:00:00Z"


if __name__ == "__main__":
    tests = [
        test_pacific_midnight_pst_and_pdt,
        test_daily_quota_and_global_scope,
        test_plan_reset_and_retry_after,
        test_minute_quota_and_zero_limit,
        test_escalating_short_backoff,
        test_rejected_size_aware_filtering_and_roundtrip,
        test_403_and_503_classification,
        test_quota_kind_hint_and_daily_never_shortened_by_retry_after,
    ]
    for fn in tests:
        fn()
    print(f"ALL QUOTA POLICY TESTS PASSED ({len(tests)}/{len(tests)})!")
