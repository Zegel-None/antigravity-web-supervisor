# -*- coding: utf-8 -*-
"""Transport adapter package for antigravity-web-supervisor (pure Python stdlib)."""

from .base import (
    AdapterKind,
    NetworkSignal,
    StreamPhase,
    TransportSnapshot,
    WorkerTransportAdapter,
    classify_error_retryable,
    merge_network_signals,
    parse_network_signal,
)
from .browser_ext_adapter import BrowserExtAdapter
from .cdp_observer import (
    CdpObserverManager,
    CdpTabObserver,
    MinimalWSClient,
    discover_cdp_targets,
    get_default_cdp_manager,
    read_devtools_active_port,
    redact_url,
)
from .openai_compat_adapter import OpenAICompatApiAdapter
from .quota_policy import (
    CooldownState,
    apply_rejected_size,
    classify_quota_cooldown,
    next_pacific_midnight_utc,
)

__all__ = [
    "AdapterKind",
    "BrowserExtAdapter",
    "CdpObserverManager",
    "CdpTabObserver",
    "CooldownState",
    "MinimalWSClient",
    "NetworkSignal",
    "OpenAICompatApiAdapter",
    "StreamPhase",
    "TransportSnapshot",
    "WorkerTransportAdapter",
    "apply_rejected_size",
    "classify_error_retryable",
    "classify_quota_cooldown",
    "discover_cdp_targets",
    "get_default_cdp_manager",
    "merge_network_signals",
    "next_pacific_midnight_utc",
    "parse_network_signal",
    "read_devtools_active_port",
    "redact_url",
]
