# -*- coding: utf-8 -*-
"""Unit & integration tests for mcp/clash_region_failover.py and region/downgrade/0-turn guards."""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

_ISO_HOME = Path(tempfile.mkdtemp(prefix="test_clash_failover_home_"))
os.environ["MCP_SUPERASSISTANT_DIR"] = str(_ISO_HOME)
atexit.register(lambda: shutil.rmtree(_ISO_HOME, ignore_errors=True))

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "mcp"))

import clash_region_failover as crf  # noqa: E402
import supervisor_mcp as sup  # noqa: E402


def test_discover_config_and_group_ranking() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        y = Path(tmp) / "clash-verge.yaml"
        y.write_text(
            "mixed-port: 7897\n"
            "external-controller: ''\n"
            "external-controller-pipe: \\\\.\\pipe\\verge-mihomo-test\n"
            "secret: 'my-secret-123'\n",
            encoding="utf-8",
        )
        prev_env = {k: os.environ.pop(k, None) for k in ("CLASH_CONTROLLER_PIPE", "CLASH_CONTROLLER_URL", "CLASH_CONTROLLER_SECRET", "CLASH_PROXY_URL")}
        try:
            cfg = crf.discover_clash_config([y])
            assert cfg["pipe"] == r"\\.\pipe\verge-mihomo-test"
            assert cfg["secret"] == "my-secret-123"
            assert cfg["mixedPort"] == 7897
            assert cfg["proxyUrl"] == "http://127.0.0.1:7897"
        finally:
            for k, v in prev_env.items():
                if v is not None:
                    os.environ[k] = v

    proxies = {
        "YKKCLOUD": {
            "type": "Selector",
            "now": "🇯🇵 Japan 05",
            "all": [
                "AutoSelection",
                "Fallback",
                "🌐︎ 官网: cloud.ykkk.tech",
                "🇭🇰 HongKong 01",
                "🇨🇳 China Direct",
                "🇸🇬 Singapore 05 | MITM",
                "🇯🇵 Japan 05",
                "🇯🇵 Japan 01",
                "🇸🇬 Singapore 02",
                "🇺🇸 UnitedStates 02",
                "🇨🇳 Taiwan 01",
            ],
        },
        "GLOBAL": {"type": "Selector", "now": "YKKCLOUD", "all": ["DIRECT", "YKKCLOUD"]},
        "AutoSelection": {"type": "URLTest", "now": "🇺🇸 UnitedStates 02"},
        "Fallback": {"type": "Fallback", "now": "DIRECT"},
        "🇯🇵 Japan 05": {"type": "Vless", "alive": True, "history": [{"delay": 77}]},
        "🇯🇵 Japan 01": {"type": "Vless", "alive": True, "history": [{"delay": 150}]},
        "🇸🇬 Singapore 02": {"type": "Vless", "alive": True, "history": [{"delay": 84}]},
        "🇸🇬 Singapore 05 | MITM": {"type": "Vless", "alive": True, "history": [{"delay": 79}]},
        "🇺🇸 UnitedStates 02": {"type": "Vless", "alive": True, "history": [{"delay": 188}]},
        "🇨🇳 Taiwan 01": {"type": "Vless", "alive": True, "history": [{"delay": 170}]},
    }
    rules = [
        {"type": "DomainKeyword", "payload": "google", "proxy": "YKKCLOUD"},
        {"type": "MATCH", "payload": "", "proxy": "YKKCLOUD"},
    ]
    assert crf.find_target_selector_group({"mode": "rule"}, proxies, rules) == "YKKCLOUD"
    assert crf.find_target_selector_group({"mode": "global"}, proxies, rules) == "GLOBAL"

    ranked = crf.rank_candidate_nodes(proxies["YKKCLOUD"]["all"], proxies, current_node="🇯🇵 Japan 05")
    names = [c["name"] for c in ranked]
    assert "🇭🇰 HongKong 01" not in names
    assert "🌐︎ 官网: cloud.ykkk.tech" not in names
    assert "🇸🇬 Singapore 05 | MITM" not in names
    assert "AutoSelection" not in names
    assert "🇯🇵 Japan 05" not in names
    # US must be ranked #1, SG #2, TW #3, JP #4
    assert names[0] == "🇺🇸 UnitedStates 02", names
    assert names[1] == "🇸🇬 Singapore 02", names
    assert names[2] == "🇨🇳 Taiwan 01", names
    assert names[3] == "🇯🇵 Japan 01", names


def test_failover_switches_and_skips_dirty_region_ip() -> None:
    crf.clear_blacklist()

    class _FakeClash(crf.ClashControllerClient):
        def __init__(self) -> None:
            super().__init__(pipe="fake", proxy_url="http://127.0.0.1:7897")
            self.selected = "🇯🇵 Japan 05"
            self.closed_google = 0
            self.switch_history: list[str] = []

        def get_version(self) -> dict[str, Any]:
            return {"ok": True, "status": 200, "data": {"version": "v1.19.35"}}

        def get_configs(self) -> dict[str, Any]:
            return {"mode": "rule", "mixed-port": 7897}

        def get_proxies(self) -> dict[str, Any]:
            return {
                "YKKCLOUD": {
                    "type": "Selector",
                    "now": self.selected,
                    "all": ["🇭🇰 HongKong 01", "🇯🇵 Japan 05", "🇺🇸 UnitedStates 01", "🇺🇸 UnitedStates 02", "🇸🇬 Singapore 01"],
                },
                "🇺🇸 UnitedStates 01": {"type": "Vless", "alive": True},
                "🇺🇸 UnitedStates 02": {"type": "Vless", "alive": True},
                "🇸🇬 Singapore 01": {"type": "Vless", "alive": True},
            }

        def get_rules(self) -> list[dict[str, Any]]:
            return [{"type": "DomainKeyword", "payload": "google", "proxy": "YKKCLOUD"}]

        def test_delay(self, node: str, **kw: Any) -> int | None:
            return {"🇺🇸 UnitedStates 01": 160, "🇺🇸 UnitedStates 02": 190, "🇸🇬 Singapore 01": 85}.get(node)

        def select_proxy(self, group: str, node: str) -> bool:
            self.selected = node
            self.switch_history.append(node)
            return True

        def close_google_connections(self) -> int:
            self.closed_google += 2
            return 2

    fc = _FakeClash()
    orig_verify = crf.verify_aistudio_region_via_proxy
    try:
        # Simulate US 01 having a dirty GeoIP (region-blocked), US 02 clean!
        def _fake_verify(proxy_url: str, timeout_sec: float = 6.0) -> dict[str, Any]:
            if fc.selected == "🇺🇸 UnitedStates 01":
                return {"checked": True, "supported": False, "status": 302, "reason": "region_redirect_or_blocked"}
            return {"checked": True, "supported": True, "status": 200, "reason": "ok"}

        crf.verify_aistudio_region_via_proxy = _fake_verify  # type: ignore[assignment]
        res = crf.failover_for_aistudio(client=fc, verify_region=True)
        assert res["ok"] is True and res["switched"] is True, res
        assert res["previousNode"] == "🇯🇵 Japan 05"
        assert res["selectedNode"] == "🇺🇸 UnitedStates 02", res
        assert fc.switch_history == ["🇺🇸 UnitedStates 01", "🇺🇸 UnitedStates 02"]
        assert "🇯🇵 Japan 05" in crf.get_active_blacklist()
        assert "🇺🇸 UnitedStates 01" in crf.get_active_blacklist()
    finally:
        crf.verify_aistudio_region_via_proxy = orig_verify  # type: ignore[assignment]
        crf.clear_blacklist()


def test_supervisor_health_region_downgrade_and_zero_turn_guards() -> None:
    # 1. Region block classified as region_blocked (NOT stalled_after_submit)
    diag_r, rec_r = sup._classify_health(
        {"ok": True, "mcpConnected": True, "state": "region_blocked", "regionBlocked": True, "regionMessage": "您所在的地区目前不支持 AI Studio 小程序。"},
        {},
    )
    assert diag_r == "region_blocked" and "switch_clash_node" in rec_r

    # 2. Gemini silent downgrade to Auto/Fast classified as quota_exhausted
    diag_d, rec_d = sup._classify_health(
        {"ok": True, "mcpConnected": True, "channelMode": "gemini", "state": "idle", "modelDowngraded": True, "liveDomModelLabel": "Gemini 自动"},
        {},
    )
    assert diag_d == "quota_exhausted" and "Gemini 自动" in rec_d

    # 3. Fresh 0-turn tab must NOT be misdiagnosed as error_loop from peer's shared telemetry errors
    diag_z, _ = sup._classify_health(
        {"ok": True, "mcpConnected": True, "state": "idle", "turnCount": 0, "oomRisk": "low"},
        {"consecutiveTailErrors": 4, "lastToolCallAgeSec": 10.0},
    )
    assert diag_z == "healthy_idle", diag_z

    # 4. Browser schema hides switch_clash_node and its host-only params
    btools = {t["name"]: t for t in sup._tools_for_caller(caller="browser", mode="direct")}
    wi = btools["web_intervene"]["inputSchema"]["properties"]
    assert "switch_clash_node" not in wi["action"]["enum"]
    for p in ("clash_group", "clash_node", "prefer_regions", "dry_run"):
        assert p not in wi


def main() -> int:
    test_discover_config_and_group_ranking()
    test_failover_switches_and_skips_dirty_region_ip()
    test_supervisor_health_region_downgrade_and_zero_turn_guards()
    print("ALL CLASH REGION FAILOVER & GUARD TESTS PASSED (3/3)!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
