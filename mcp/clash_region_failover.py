# -*- coding: utf-8 -*-
"""Zero-dependency Clash / Mihomo controller & AI Studio region-block auto-failover.

Supports BOTH Windows Named Pipe controllers (Clash Verge Rev 2.x default:
`\\\\.\\pipe\\verge-mihomo-...`) and standard TCP HTTP controllers
(`http://127.0.0.1:9097` / `9090`), using pure Python standard library only.

When AI Studio Build or Gemini Web reports a region restriction
("您所在的地区目前不支持 AI Studio 小程序" / "not currently supported in your region"),
this module:
  1. Auto-discovers the active Clash/Mihomo controller & secret from local config/env.
  2. Identifies the active Selector group routing Google / AI Studio traffic.
  3. Filters out blocked regions (HK/CN/MO/RU/etc.) and info/MITM entries, ranks
     AI-Studio-safe regions (US -> SG -> TW -> JP -> UK/DE/CA/AU), and concurrently
     tests node connectivity via Clash's native `/proxies/<name>/delay` endpoint.
  4. Switches the Selector group to the fastest reachable candidate, closes stale
     Google/AI Studio connections in Clash so the browser immediately uses the new
     egress IP, and verifies `https://aistudio.google.com/` via the local proxy port
     does not redirect to `/docs/available-regions`.
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

# Nodes matching these patterns are non-proxy metadata lines or unsafe/MITM relays
_EXCLUDE_NODE_RE = re.compile(
    r"(?:^(?:direct|reject|autoselection|fallback|global|match)$"
    r"|官网|剩余|到期|套餐|流量|重置|公告|客服|群组|通知|expire|traffic|reset|mitm|自动选择|故障转移|负载均衡)",
    re.IGNORECASE,
)

# Regions where Google AI Studio / Gemini Web is blocked or frequently restricted
_BLOCKED_REGION_RE = re.compile(
    r"(?:hong\s*kong|香港|\bhk\b|macau|macao|澳门|\bmo\b|china|中国|\bcn\b"
    r"|russia|俄罗斯|\bru\b|belarus|白俄罗斯|iran|伊朗|cuba|古巴|north\s*korea|朝鲜|syria|叙利亚)",
    re.IGNORECASE,
)

# Tiered region preference for Google AI Studio Build stability (lower tier = higher priority)
_REGION_TIERS: list[tuple[int, str, re.Pattern[str]]] = [
    (0, "US", re.compile(r"(?:united\s*states|america|美国|美西|美东|洛杉矶|硅谷|圣何塞|西雅图|达拉斯|芝加哥|纽约|\busa?\b|🇺🇸)", re.IGNORECASE)),
    (1, "SG", re.compile(r"(?:singapore|新加坡|狮城|\bsg\b|🇸🇬)", re.IGNORECASE)),
    (2, "TW", re.compile(r"(?:taiwan|台湾|台北|新北|\btw\b|🇹🇼)", re.IGNORECASE)),
    (3, "JP", re.compile(r"(?:japan|日本|东京|大阪|\bjp\b|🇯🇵)", re.IGNORECASE)),
    (4, "OTHER_SAFE", re.compile(r"(?:united\s*kingdom|britain|英国|伦敦|\buk\b|germany|德国|法兰克福|\bde\b|canada|加拿大|\bca\b|australia|澳大利亚|\bau\b|korea|韩国|首尔|\bkr\b|netherlands|荷兰|\bnl\b)", re.IGNORECASE)),
]

_GOOGLE_CONN_HOST_RE = re.compile(
    r"(?:aistudio\.google\.com|alkalimakersuite|generativelanguage\.googleapis\.com|gemini\.google\.com|makersuite\.google\.com|clients6\.google\.com)",
    re.IGNORECASE,
)

_BLACKLIST_LOCK = threading.Lock()
_BLACKLISTED_NODES: dict[str, float] = {}  # node_name -> expires_at_mono
_BLACKLIST_TTL_SEC = 1800.0  # 30 minutes


def blacklist_node(node: str, ttl_sec: float = _BLACKLIST_TTL_SEC) -> None:
    name = str(node or "").strip()
    if not name:
        return
    with _BLACKLIST_LOCK:
        _BLACKLISTED_NODES[name] = time.monotonic() + max(60.0, float(ttl_sec))


def get_active_blacklist() -> set[str]:
    now = time.monotonic()
    with _BLACKLIST_LOCK:
        expired = [k for k, exp in _BLACKLISTED_NODES.items() if exp <= now]
        for k in expired:
            _BLACKLISTED_NODES.pop(k, None)
        return set(_BLACKLISTED_NODES.keys())


def clear_blacklist() -> None:
    with _BLACKLIST_LOCK:
        _BLACKLISTED_NODES.clear()


def _parse_yaml_scalar(text: str, key: str) -> str:
    m = re.search(rf"^\s*{re.escape(key)}\s*:\s*(.*)$", text, re.MULTILINE)
    if not m:
        return ""
    val = m.group(1).strip()
    if val.startswith(("'", '"')) and len(val) >= 2 and val[-1] == val[0]:
        val = val[1:-1]
    else:
        # Strip inline comment unless inside quotes
        val = re.split(r"\s+#", val, maxsplit=1)[0].strip()
    return val


def discover_clash_config(config_paths: list[Path] | None = None) -> dict[str, Any]:
    """Discover Clash/Mihomo controller endpoint (Named Pipe or TCP URL), secret, and local proxy port."""
    env_pipe = (os.environ.get("CLASH_CONTROLLER_PIPE") or "").strip()
    env_url = (os.environ.get("CLASH_CONTROLLER_URL") or "").strip()
    env_secret = (os.environ.get("CLASH_CONTROLLER_SECRET") or "").strip()
    env_proxy = (os.environ.get("CLASH_PROXY_URL") or "").strip()

    pipe = env_pipe
    ctl_url = env_url
    secret = env_secret
    mixed_port = 0
    source = "env" if (env_pipe or env_url) else ""

    if config_paths is None:
        appdata = Path(os.environ.get("APPDATA", "") or "")
        home = Path.home()
        config_paths = [
            appdata / "io.github.clash-verge-rev.clash-verge-rev" / "clash-verge.yaml",
            appdata / "io.github.clash-verge-rev.clash-verge-rev" / "config.yaml",
            appdata / "clash-verge" / "clash-verge.yaml",
            home / ".config" / "clash" / "config.yaml",
            home / ".config" / "mihomo" / "config.yaml",
            appdata / "clash_win" / "config.yaml",
        ]

    for p in config_paths:
        if not p.is_file():
            continue
        try:
            txt = p.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        if not pipe:
            cand_pipe = _parse_yaml_scalar(txt, "external-controller-pipe")
            if cand_pipe:
                pipe = cand_pipe
                source = source or str(p)
        if not ctl_url:
            cand_ctl = _parse_yaml_scalar(txt, "external-controller")
            if cand_ctl:
                if not cand_ctl.startswith(("http://", "https://")):
                    if cand_ctl.startswith(":"):
                        cand_ctl = "127.0.0.1" + cand_ctl
                    cand_ctl = "http://" + cand_ctl
                ctl_url = cand_ctl.rstrip("/")
                source = source or str(p)
        if not secret:
            cand_sec = _parse_yaml_scalar(txt, "secret")
            if cand_sec:
                secret = cand_sec
        if mixed_port <= 0:
            for pk in ("mixed-port", "port", "socks-port"):
                raw_p = _parse_yaml_scalar(txt, pk)
                if raw_p.isdigit() and int(raw_p) > 0:
                    mixed_port = int(raw_p)
                    break

    proxy_url = env_proxy or (f"http://127.0.0.1:{mixed_port}" if mixed_port > 0 else "")
    return {
        "pipe": pipe,
        "controllerUrl": ctl_url,
        "secret": secret,
        "mixedPort": mixed_port,
        "proxyUrl": proxy_url,
        "source": source,
    }


def _decode_chunked_body(body_b: bytes) -> bytes:
    out = bytearray()
    pos = 0
    n = len(body_b)
    while pos < n:
        nl = body_b.find(b"\r\n", pos)
        if nl < 0:
            break
        size_hex = body_b[pos:nl].split(b";", 1)[0].strip()
        try:
            sz = int(size_hex, 16)
        except ValueError:
            break
        if sz == 0:
            break
        pos = nl + 2
        out.extend(body_b[pos : pos + sz])
        pos += sz + 2
    return bytes(out)


class ClashControllerClient:
    """Zero-dependency HTTP client talking to Clash/Mihomo over Windows Named Pipe or TCP HTTP."""

    def __init__(
        self,
        *,
        pipe: str = "",
        controller_url: str = "",
        secret: str = "",
        proxy_url: str = "",
        timeout_sec: float = 6.0,
    ) -> None:
        self.pipe = str(pipe or "").strip()
        self.controller_url = str(controller_url or "").strip().rstrip("/")
        self.secret = str(secret or "")
        self.proxy_url = str(proxy_url or "").strip()
        self.timeout_sec = max(1.0, float(timeout_sec))

    @classmethod
    def from_auto_discover(cls, timeout_sec: float = 6.0) -> "ClashControllerClient":
        cfg = discover_clash_config()
        return cls(
            pipe=cfg["pipe"],
            controller_url=cfg["controllerUrl"],
            secret=cfg["secret"],
            proxy_url=cfg["proxyUrl"],
            timeout_sec=timeout_sec,
        )

    def _request_named_pipe(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, str]:
        if not self.pipe:
            raise RuntimeError("named_pipe_not_configured")
        hdrs = [f"{method} {path} HTTP/1.1", "Host: localhost", "Connection: close"]
        if self.secret:
            hdrs.append(f"Authorization: Bearer {self.secret}")
        payload = b""
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs.append("Content-Type: application/json")
            hdrs.append(f"Content-Length: {len(payload)}")
        raw_req = ("\r\n".join(hdrs) + "\r\n\r\n").encode("utf-8") + payload

        k32 = getattr(ctypes, "windll", None)
        wait_pipe = getattr(k32.kernel32, "WaitNamedPipeW", None) if k32 is not None else None
        if wait_pipe is not None:
            wait_pipe.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
            wait_pipe.restype = ctypes.c_int

        last_err: Exception | None = None
        for _ in range(12):
            try:
                if wait_pipe is not None:
                    wait_pipe(self.pipe, int(min(self.timeout_sec, 3.0) * 1000))
                with open(self.pipe, "r+b", buffering=0) as fh:
                    fh.write(raw_req)
                    chunks: list[bytes] = []
                    while True:
                        try:
                            b = fh.read(65536)
                            if not b:
                                break
                            chunks.append(b)
                        except OSError:
                            break
                raw = b"".join(chunks)
                head, _, body_b = raw.partition(b"\r\n\r\n")
                status_line = head.split(b"\r\n", 1)[0].decode("latin1", errors="ignore")
                parts = status_line.split()
                code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 500
                if b"transfer-encoding: chunked" in head.lower():
                    body_b = _decode_chunked_body(body_b)
                return code, body_b.decode("utf-8", errors="replace")
            except OSError as exc:
                last_err = exc
                time.sleep(0.06)
        raise RuntimeError(f"named_pipe_failed:{last_err}")

    def _request_tcp(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, str]:
        if not self.controller_url:
            raise RuntimeError("tcp_controller_not_configured")
        url = f"{self.controller_url}{path}"
        headers: dict[str, str] = {}
        if self.secret:
            headers["Authorization"] = f"Bearer {self.secret}"
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        # Never route localhost Clash controller requests through the system proxy!
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=self.timeout_sec) as resp:
                return int(resp.status), resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as he:
            try:
                err_txt = he.read().decode("utf-8", errors="replace")
            except Exception:
                err_txt = str(he)
            return int(he.code), err_txt

    def request_json(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
        errors: list[str] = []
        # Prefer TCP if configured and reachable, otherwise Named Pipe (Clash Verge Rev 2.x default)
        order = []
        if os.name == "nt" and self.pipe:
            order.append("pipe")
        if self.controller_url:
            order.append("tcp")
        if not order:
            raise RuntimeError("no_clash_controller_discovered")

        for mode in order:
            try:
                code, text = (
                    self._request_named_pipe(method, path, body)
                    if mode == "pipe"
                    else self._request_tcp(method, path, body)
                )
                if not text.strip():
                    return code, {}
                try:
                    return code, json.loads(text)
                except Exception:
                    return code, {"raw": text}
            except Exception as exc:
                errors.append(f"{mode}:{exc}")
        raise RuntimeError("; ".join(errors))

    def get_version(self) -> dict[str, Any]:
        code, data = self.request_json("GET", "/version")
        return {"ok": code == 200, "status": code, "data": data}

    def get_configs(self) -> dict[str, Any]:
        code, data = self.request_json("GET", "/configs")
        return data if code == 200 and isinstance(data, dict) else {}

    def get_proxies(self) -> dict[str, Any]:
        code, data = self.request_json("GET", "/proxies")
        if code == 200 and isinstance(data, dict) and isinstance(data.get("proxies"), dict):
            return data["proxies"]
        return {}

    def get_rules(self) -> list[dict[str, Any]]:
        code, data = self.request_json("GET", "/rules")
        if code == 200 and isinstance(data, dict) and isinstance(data.get("rules"), list):
            return [r for r in data["rules"] if isinstance(r, dict)]
        return []

    def test_delay(
        self,
        node: str,
        *,
        test_url: str = "https://aistudio.google.com/generate_204",
        timeout_ms: int = 4000,
    ) -> int | None:
        enc_node = urllib.parse.quote(node, safe="")
        enc_url = urllib.parse.quote(test_url, safe="")
        path = f"/proxies/{enc_node}/delay?timeout={int(timeout_ms)}&url={enc_url}"
        try:
            code, data = self.request_json("GET", path)
            if code == 200 and isinstance(data, dict) and isinstance(data.get("delay"), (int, float)):
                d = int(data["delay"])
                return d if d > 0 else None
        except Exception:
            pass
        return None

    def select_proxy(self, group: str, node: str) -> bool:
        enc_group = urllib.parse.quote(group, safe="")
        code, _ = self.request_json("PUT", f"/proxies/{enc_group}", {"name": node})
        return code in (200, 204)

    def close_google_connections(self) -> int:
        """Close ONLY active Google/AI Studio connections in Clash so new requests immediately use the new node."""
        try:
            code, data = self.request_json("GET", "/connections")
            if code != 200 or not isinstance(data, dict):
                return 0
            conns = data.get("connections") or []
            closed = 0
            for c in conns:
                if not isinstance(c, dict):
                    continue
                cid = str(c.get("id") or "").strip()
                meta = c.get("metadata") if isinstance(c.get("metadata"), dict) else {}
                host = str(meta.get("host") or meta.get("sniffHost") or "").strip()
                if cid and host and _GOOGLE_CONN_HOST_RE.search(host):
                    dc, _ = self.request_json("DELETE", f"/connections/{urllib.parse.quote(cid, safe='')}")
                    if dc in (200, 204):
                        closed += 1
            return closed
        except Exception:
            return 0


def find_target_selector_group(
    configs: dict[str, Any],
    proxies: dict[str, Any],
    rules: list[dict[str, Any]],
) -> str:
    """Resolve the exact Clash Selector group that routes aistudio.google.com / google traffic."""
    mode = str(configs.get("mode") or "rule").strip().lower()
    if mode == "global" and "GLOBAL" in proxies:
        return "GLOBAL"

    # Match rules in priority order: exact aistudio/makersuite/gemini -> google -> MATCH
    rule_targets: list[str] = []
    for kw_group in (
        ("aistudio.google.com", "alkalimakersuite", "makersuite", "generativelanguage", "gemini.google.com"),
        ("google",),
    ):
        for r in rules:
            pl = str(r.get("payload") or "").lower()
            prx = str(r.get("proxy") or "").strip()
            if prx and any(k in pl for k in kw_group):
                rule_targets.append(prx)
                break
        if rule_targets:
            break
    for r in rules:
        if str(r.get("type") or "").upper() == "MATCH":
            prx = str(r.get("proxy") or "").strip()
            if prx:
                rule_targets.append(prx)
            break

    # Resolve target to an editable Selector group
    for cand in rule_targets:
        info = proxies.get(cand)
        if isinstance(info, dict) and info.get("type") == "Selector":
            return cand

    # Fallback: largest non-GLOBAL Selector group
    selectors = [
        (len(info.get("all") or []), name)
        for name, info in proxies.items()
        if isinstance(info, dict) and info.get("type") == "Selector" and name != "GLOBAL"
    ]
    if selectors:
        selectors.sort(reverse=True)
        return selectors[0][1]
    return "GLOBAL" if "GLOBAL" in proxies else ""


def classify_node_region_tier(node_name: str, prefer_regions: list[str] | None = None) -> tuple[int, str]:
    """Return (priority_tier, region_tag). Lower tier = higher priority; -1 means excluded."""
    name = str(node_name or "").strip()
    if not name or _EXCLUDE_NODE_RE.search(name):
        return (-1, "excluded")
    if _BLOCKED_REGION_RE.search(name):
        return (-1, "blocked_region")

    pref_order = [str(x).strip().upper() for x in (prefer_regions or []) if str(x).strip()]
    for base_tier, tag, pat in _REGION_TIERS:
        if pat.search(name):
            if pref_order and tag in pref_order:
                return (pref_order.index(tag), tag)
            return (base_tier + len(pref_order), tag)
    return (50 + len(pref_order), "OTHER")


def rank_candidate_nodes(
    group_all: list[str],
    proxies: dict[str, Any],
    *,
    current_node: str = "",
    blacklisted: set[str] | None = None,
    prefer_regions: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Filter and rank candidate nodes in a Clash Selector group for AI Studio compatibility."""
    bl = blacklisted or set()
    cur = str(current_node or "").strip()
    ranked: list[dict[str, Any]] = []
    for name in group_all:
        if not isinstance(name, str) or not name.strip():
            continue
        if name == cur or name in bl:
            continue
        info = proxies.get(name) if isinstance(proxies, dict) else None
        if isinstance(info, dict) and info.get("type") in ("Selector", "URLTest", "Fallback", "LoadBalance", "Direct", "Reject", "Compatible", "Pass"):
            continue
        tier, tag = classify_node_region_tier(name, prefer_regions=prefer_regions)
        if tier < 0:
            continue
        hist = info.get("history") if isinstance(info, dict) and isinstance(info.get("history"), list) else []
        last_delay = int(hist[-1].get("delay") or 0) if hist and isinstance(hist[-1], dict) else 0
        alive = bool(info.get("alive", True)) if isinstance(info, dict) else True
        ranked.append(
            {
                "name": name,
                "tier": tier,
                "region": tag,
                "alive": alive,
                "lastDelayMs": last_delay,
            }
        )
    # Sort by: (region tier, not alive, known positive delay or 9999, name)
    ranked.sort(key=lambda x: (x["tier"], 0 if x["alive"] else 1, x["lastDelayMs"] if x["lastDelayMs"] > 0 else 9999, x["name"]))
    return ranked


def verify_aistudio_region_via_proxy(proxy_url: str, timeout_sec: float = 6.0) -> dict[str, Any]:
    """Probe https://aistudio.google.com/ through the local Clash proxy to confirm it is NOT region-blocked."""
    if not proxy_url:
        return {"checked": False, "supported": True, "reason": "no_proxy_url"}

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
            return None

    ctx = ssl.create_default_context()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}),
        urllib.request.HTTPSHandler(context=ctx),
        _NoRedirect(),
    )
    req = urllib.request.Request(
        "https://aistudio.google.com/",
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"},
        method="GET",
    )
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            status = int(resp.status)
            loc = str(resp.headers.get("Location") or "")
            body_head = resp.read(4096).decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as he:
        status = int(he.code)
        loc = str(he.headers.get("Location") or "") if he.headers else ""
        try:
            body_head = he.read(4096).decode("utf-8", errors="ignore")
        except Exception:
            body_head = ""
    except Exception as exc:
        return {"checked": True, "supported": False, "status": 0, "reason": f"probe_error:{exc}"}

    low_loc = loc.lower()
    low_body = body_head.lower()
    if "available-regions" in low_loc or "available-regions" in low_body or "not supported in your region" in low_body or "您所在的地区目前不支持" in body_head:
        return {"checked": True, "supported": False, "status": status, "location": loc, "reason": "region_redirect_or_blocked"}
    if status in (200, 301, 302, 303, 307, 308):
        return {"checked": True, "supported": True, "status": status, "location": loc, "reason": "ok"}
    return {"checked": True, "supported": False, "status": status, "location": loc, "reason": f"http_{status}"}


def failover_for_aistudio(
    *,
    client: ClashControllerClient | None = None,
    group: str = "",
    target_node: str = "",
    prefer_regions: list[str] | None = None,
    verify_region: bool = True,
    max_candidates_to_test: int = 12,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Test Clash nodes for connectivity + AI Studio region availability and switch to the best working node."""
    ctl = client or ClashControllerClient.from_auto_discover()
    try:
        ver = ctl.get_version()
        if not ver.get("ok"):
            return {"ok": False, "error": "clash_controller_unreachable", "detail": ver}
        configs = ctl.get_configs()
        proxies = ctl.get_proxies()
        rules = ctl.get_rules()
    except Exception as exc:
        return {"ok": False, "error": f"clash_controller_error:{exc}"}

    if not ctl.proxy_url and isinstance(configs.get("mixed-port"), int) and configs["mixed-port"] > 0:
        ctl.proxy_url = f"http://127.0.0.1:{configs['mixed-port']}"

    sel_group = str(group or "").strip() or find_target_selector_group(configs, proxies, rules)
    if not sel_group or sel_group not in proxies:
        return {"ok": False, "error": "no_selector_group_found", "group": sel_group}

    grp_info = proxies.get(sel_group) if isinstance(proxies.get(sel_group), dict) else {}
    prev_node = str(grp_info.get("now") or "").strip()
    group_all = [str(x) for x in (grp_info.get("all") or []) if isinstance(x, str)]

    # Direct explicit node switch requested by user/host
    if target_node:
        if target_node not in group_all:
            return {"ok": False, "error": "target_node_not_in_group", "group": sel_group, "targetNode": target_node}
        delay = ctl.test_delay(target_node)
        if dry_run:
            return {"ok": True, "dryRun": True, "group": sel_group, "previousNode": prev_node, "selectedNode": target_node, "delayMs": delay}
        switched = ctl.select_proxy(sel_group, target_node)
        closed = ctl.close_google_connections() if switched else 0
        region_check = verify_aistudio_region_via_proxy(ctl.proxy_url) if (switched and verify_region) else {"checked": False, "supported": True}
        return {
            "ok": bool(switched),
            "switched": bool(switched),
            "group": sel_group,
            "previousNode": prev_node,
            "selectedNode": target_node,
            "delayMs": delay,
            "closedConnections": closed,
            "regionCheck": region_check,
        }

    # Auto-failover: blacklist the currently failing node first so we never re-pick it
    if prev_node:
        blacklist_node(prev_node)

    bl = get_active_blacklist()
    candidates = rank_candidate_nodes(
        group_all,
        proxies,
        current_node=prev_node,
        blacklisted=bl,
        prefer_regions=prefer_regions,
    )
    if not candidates:
        # All candidates blacklisted -> clear blacklist except current node and retry once
        clear_blacklist()
        if prev_node:
            blacklist_node(prev_node)
        candidates = rank_candidate_nodes(
            group_all,
            proxies,
            current_node=prev_node,
            blacklisted=get_active_blacklist(),
            prefer_regions=prefer_regions,
        )

    if not candidates:
        return {"ok": False, "error": "no_eligible_clash_nodes", "group": sel_group, "previousNode": prev_node}

    # Test up to max_candidates_to_test candidates concurrently via Clash's native delay endpoint
    probe_slice = candidates[: max(1, int(max_candidates_to_test))]
    tested: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(probe_slice))) as pool:
        fut_map = {pool.submit(ctl.test_delay, c["name"]): c for c in probe_slice}
        for fut in concurrent.futures.as_completed(fut_map):
            c = fut_map[fut]
            try:
                d_ms = fut.result()
            except Exception:
                d_ms = None
            if d_ms is not None and d_ms > 0:
                tested.append({**c, "delayMs": d_ms})

    # Order reachable nodes by: (region priority tier, live latency ms)
    tested.sort(key=lambda x: (x["tier"], x["delayMs"]))
    if not tested:
        return {
            "ok": False,
            "error": "all_candidate_nodes_unreachable",
            "group": sel_group,
            "previousNode": prev_node,
            "testedCount": len(probe_slice),
        }

    if dry_run:
        best = tested[0]
        return {
            "ok": True,
            "dryRun": True,
            "group": sel_group,
            "previousNode": prev_node,
            "recommendedNode": best["name"],
            "delayMs": best["delayMs"],
            "region": best["region"],
            "reachableCount": len(tested),
            "topCandidates": [{"name": x["name"], "region": x["region"], "delayMs": x["delayMs"]} for x in tested[:5]],
        }

    attempts: list[dict[str, Any]] = []
    for cand in tested[:6]:
        node_name = cand["name"]
        if not ctl.select_proxy(sel_group, node_name):
            attempts.append({"node": node_name, "switched": False})
            continue
        closed = ctl.close_google_connections()
        if not verify_region:
            return {
                "ok": True,
                "switched": True,
                "group": sel_group,
                "previousNode": prev_node,
                "selectedNode": node_name,
                "region": cand["region"],
                "delayMs": cand["delayMs"],
                "closedConnections": closed,
                "regionCheck": {"checked": False, "supported": True},
                "testedCount": len(probe_slice),
                "reachableCount": len(tested),
            }
        # Brief settle so Mihomo routes new connections cleanly
        time.sleep(0.35)
        rc = verify_aistudio_region_via_proxy(ctl.proxy_url)
        attempts.append({"node": node_name, "delayMs": cand["delayMs"], "regionCheck": rc})
        if rc.get("supported"):
            return {
                "ok": True,
                "switched": True,
                "group": sel_group,
                "previousNode": prev_node,
                "selectedNode": node_name,
                "region": cand["region"],
                "delayMs": cand["delayMs"],
                "closedConnections": closed,
                "regionCheck": rc,
                "testedCount": len(probe_slice),
                "reachableCount": len(tested),
                "attempts": attempts,
            }
        # Still region-blocked on this node -> blacklist and try the next candidate!
        blacklist_node(node_name)

    return {
        "ok": False,
        "error": "all_tested_nodes_region_blocked",
        "group": sel_group,
        "previousNode": prev_node,
        "testedCount": len(probe_slice),
        "attempts": attempts,
    }
