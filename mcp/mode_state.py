# -*- coding: utf-8 -*-
"""Hot-reloaded global orchestration mode state & browser-caller permission guard.

Supports a single codebase / single proxy setup with two instant, zero-restart states:
  - "direct" (default): Gemini Web acts as technical director, AI Studio Build acts as worker,
    local host (DSH / Antigravity / Codex) acts as 0-token channel keeper & human interface.
    Browser callers are restricted to least-privilege non-blocking actions on the bound tab pair.
  - "host": Local host (e.g. Antigravity) acts as technical director; both web tabs are workers.
    ALL browser-side web-supervisor.* calls are hard-blocked server-side with zero proxy restart.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator

VALID_MODES = ("direct", "host")
VALID_MODELS = ("neon", "carbon", "hydrogen")
VALID_POOL_STRATEGIES = ("priority_least_busy", "round_robin", "priority")
VALID_SLOT_ADAPTERS = ("browser_ext", "openai_compat_api")
DEFAULT_MODE = "direct"
SCHEMA_VERSION = 2

# Note: web_wait_until_settled is intentionally excluded from browser callers to prevent
# two web tabs from deadlocking each other in 140s blocking waits.
BROWSER_ALLOWED_TOOLS = frozenset(
    {
        "web_list_workers",
        "web_dispatch_task",
        "web_supervise_worker",
        "web_intervene",
        "web_governance",
        "web_subagent",
    }
)

BROWSER_ALLOWED_SUBAGENT_ACTIONS = frozenset({"spawn", "list", "collect", "close"})
MAX_ACTIVE_SUBAGENTS = 2

BROWSER_ALLOWED_INTERVENE_ACTIONS = frozenset(
    {
        "nudge",
        "rescue",
        "stop",
        "reload",
        "new_session",
        "select_model",
        "start_research",
        "dismiss_alert",
        "get_mode",
        "get_gemini_skills",
    }
)

BROWSER_ALLOWED_GOVERNANCE_ACTIONS = frozenset(
    {
        "get_status",
        "claim_done",
        "submit_cr",
        "rebut_alert",
    }
)


def get_base_dir() -> Path:
    custom = os.environ.get("MCP_SUPERASSISTANT_DIR", "").strip()
    if custom:
        return Path(custom).expanduser()
    return Path(os.path.expanduser("~")) / "mcp-superassistant"


def get_mode_state_path() -> Path:
    override = os.environ.get("WEB_SUPERVISOR_MODE_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    return get_base_dir() / "supervisor-mode.json"


_SAFE_MISSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")


def sanitize_mission_id(mission_id: str) -> str:
    raw = str(mission_id or "").strip()
    if not raw or not _SAFE_MISSION_ID_RE.match(raw) or ".." in raw:
        raise ValueError(f"invalid missionId: {mission_id!r} (allowed: [A-Za-z0-9._-], no '..')")
    return raw


def get_governance_dir(mission_id: str) -> Path:
    safe_id = sanitize_mission_id(mission_id)
    override_root = os.environ.get("WEB_SUPERVISOR_GOVERNANCE_ROOT", "").strip()
    if override_root:
        return Path(override_root).expanduser() / safe_id
    return get_base_dir() / "governance" / safe_id


def get_caller_role() -> str:
    raw = os.environ.get("WEB_SUPERVISOR_CALLER", "host").strip().lower()
    return "browser" if raw == "browser" else "host"


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_opt_tab_id(val: Any) -> int | None:
    if val is None or isinstance(val, bool) or val == "":
        return None
    try:
        tid = int(val)
        return tid if tid > 0 else None
    except (TypeError, ValueError):
        return None


def _safe_nonneg_int(val: Any) -> int:
    if val is None or isinstance(val, bool) or val == "":
        return 0
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return 0


def _default_pool() -> dict[str, Any]:
    return {
        "strategy": "priority_least_busy",
        "roles": {
            "director": [],
            "worker": [],
        },
        "slots": {},
        "cooldowns": {},
    }


def _normalize_pool(raw: Any) -> dict[str, Any]:
    pool = _default_pool()
    if not isinstance(raw, dict):
        return pool
    strat = str(raw.get("strategy") or "priority_least_busy").strip().lower()
    pool["strategy"] = strat if strat in VALID_POOL_STRATEGIES else "priority_least_busy"

    raw_roles = raw.get("roles") if isinstance(raw.get("roles"), dict) else {}
    roles: dict[str, list[str]] = {"director": [], "worker": []}
    for rname, rlist in raw_roles.items():
        rk = str(rname or "").strip().lower()
        if not rk or not isinstance(rlist, list):
            continue
        cleaned: list[str] = []
        for item in rlist:
            sid = str(item or "").strip()
            if sid and sid not in cleaned:
                cleaned.append(sid)
        roles[rk] = cleaned
    pool["roles"] = roles

    raw_slots = raw.get("slots") if isinstance(raw.get("slots"), dict) else {}
    slots: dict[str, dict[str, Any]] = {}
    for sid_raw, cfg in raw_slots.items():
        sid = str(sid_raw or "").strip()
        if not sid or not isinstance(cfg, dict):
            continue
        adapter = str(cfg.get("adapter") or "browser_ext").strip().lower()
        if adapter not in VALID_SLOT_ADAPTERS:
            continue
        entry: dict[str, Any] = {
            "adapter": adapter,
            "accountKey": str(cfg.get("accountKey") or "edge-default").strip() or "edge-default",
            "channelMode": str(cfg.get("channelMode") or "").strip(),
            "tabId": parse_opt_tab_id(cfg.get("tabId")),
            "priority": int(cfg.get("priority")) if isinstance(cfg.get("priority"), (int, float)) and not isinstance(cfg.get("priority"), bool) else 10,
            "allowBrowserCaller": bool(cfg.get("allowBrowserCaller", adapter == "browser_ext")),
            "enabled": bool(cfg.get("enabled", True)),
        }
        # Optional API slot fields (never contain raw secrets if apiKeyEnv is used)
        if adapter == "openai_compat_api":
            entry["baseUrl"] = str(cfg.get("baseUrl") or "").strip()
            entry["model"] = str(cfg.get("model") or "").strip()
            entry["apiKeyEnv"] = str(cfg.get("apiKeyEnv") or "").strip()
            entry["allowBrowserCaller"] = False  # Hard safety invariant: API slots are host-only
        slots[sid] = entry
    pool["slots"] = slots

    raw_cds = raw.get("cooldowns") if isinstance(raw.get("cooldowns"), dict) else {}
    cooldowns: dict[str, dict[str, Any]] = {}
    for key_raw, cd in raw_cds.items():
        ck = str(key_raw or "").strip()
        if not ck or not isinstance(cd, dict):
            continue
        until = str(cd.get("until") or "").strip()
        kind = str(cd.get("kind") or "").strip().lower()
        if not until or not kind:
            continue
        cd_clean: dict[str, Any] = {
            "until": until,
            "kind": kind,
            "reason": str(cd.get("reason") or "").strip()[:240],
            "level": _safe_nonneg_int(cd.get("level")),
            "globalScope": bool(cd.get("globalScope", False)),
        }
        rej_sz = _safe_nonneg_int(cd.get("rejectedSizeBytes"))
        if rej_sz > 0:
            cd_clean["rejectedSizeBytes"] = rej_sz
        rej_until = str(cd.get("rejectedUntil") or "").strip()
        if rej_until:
            cd_clean["rejectedUntil"] = rej_until
        rej_lvl = _safe_nonneg_int(cd.get("rejectedLevel"))
        if rej_lvl > 0:
            cd_clean["rejectedLevel"] = rej_lvl
        cooldowns[ck] = cd_clean
    pool["cooldowns"] = cooldowns
    return pool


def _normalize_subagents(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for k, v in raw.items():
        tid = parse_opt_tab_id(k)
        if tid is None or not isinstance(v, dict):
            continue
        model = str(v.get("model") or "inherit").strip().lower()
        out[str(tid)] = {
            "tabId": tid,
            "role": str(v.get("role") or "scout").strip().lower()[:32],
            "model": model if model in (*VALID_MODELS, "inherit") else "inherit",
            "purpose": str(v.get("purpose") or "").strip()[:240],
            "parentTabId": parse_opt_tab_id(v.get("parentTabId")),
            "createdAt": str(v.get("createdAt") or "").strip(),
            "createdBy": str(v.get("createdBy") or "host").strip(),
        }
    return out


def _default_state(mode: str = DEFAULT_MODE) -> dict[str, Any]:
    return {
        "schemaVersion": SCHEMA_VERSION,
        "mode": mode,
        "boundTabs": {
            "directorTabId": None,
            "workerTabId": None,
        },
        "desiredModels": {
            "director": "carbon",
            "worker": "carbon",
        },
        "handoffPath": "",
        "missionId": "",
        "buildQuotaExhaustedAt": "",
        "pool": _default_pool(),
        "subagents": {},
        "updatedAt": "",
        "updatedBy": "default",
    }


def normalize_state(raw: Any) -> dict[str, Any]:
    state = _default_state()
    if not isinstance(raw, dict):
        return state
    mode = str(raw.get("mode") or DEFAULT_MODE).strip().lower()
    state["mode"] = mode if mode in VALID_MODES else DEFAULT_MODE
    bt = raw.get("boundTabs") if isinstance(raw.get("boundTabs"), dict) else {}
    state["boundTabs"] = {
        "directorTabId": parse_opt_tab_id(bt.get("directorTabId")),
        "workerTabId": parse_opt_tab_id(bt.get("workerTabId")),
    }
    dm_raw = raw.get("desiredModels") if isinstance(raw.get("desiredModels"), dict) else {}
    dm_dir = str(dm_raw.get("director") or "carbon").strip().lower()
    dm_wrk = str(dm_raw.get("worker") or "carbon").strip().lower()
    dm_clean: dict[str, str] = {
        "director": dm_dir if dm_dir in VALID_MODELS else "carbon",
        "worker": dm_wrk if dm_wrk in VALID_MODELS else "carbon",
    }
    for k, v in dm_raw.items():
        ks = str(k).strip()
        vs = str(v or "").strip().lower()
        if ks.isdigit() and vs in VALID_MODELS:
            dm_clean[ks] = vs
    state["desiredModels"] = dm_clean
    state["handoffPath"] = str(raw.get("handoffPath") or "").strip()
    raw_mid = str(raw.get("missionId") or "").strip()
    if raw_mid and _SAFE_MISSION_ID_RE.match(raw_mid) and ".." not in raw_mid:
        state["missionId"] = raw_mid
    else:
        state["missionId"] = ""
    state["buildQuotaExhaustedAt"] = str(raw.get("buildQuotaExhaustedAt") or "").strip()
    state["pool"] = _normalize_pool(raw.get("pool"))
    state["subagents"] = _normalize_subagents(raw.get("subagents"))
    state["updatedAt"] = str(raw.get("updatedAt") or "").strip()
    state["updatedBy"] = str(raw.get("updatedBy") or "default").strip()
    return state


@contextlib.contextmanager
def advisory_file_lock(
    target: Path,
    timeout_sec: float = 2.0,
    stale_sec: float = 15.0,
    *,
    fail_on_timeout: bool = False,
) -> Iterator[None]:
    """Cross-process lightweight advisory lockfile for read-modify-write safety on Windows/POSIX."""
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(f".{target.name}.lock")
    owner_token = f"{os.getpid()}:{time.time():.6f}:{os.urandom(4).hex()}".encode("ascii", errors="ignore")
    open_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    deadline = time.monotonic() + timeout_sec
    acquired = False
    while time.monotonic() < deadline:
        try:
            fd = os.open(str(lock_path), open_flags)
            try:
                os.write(fd, owner_token)
            finally:
                os.close(fd)
            acquired = True
            break
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > stale_sec:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            time.sleep(0.02)
        except PermissionError:
            # Transient Windows AV/unlink race; retry until deadline instead of breaking unlocked
            time.sleep(0.02)
        except OSError:
            break
    if not acquired and fail_on_timeout:
        raise TimeoutError(f"lock_acquisition_timeout:{lock_path}")
    try:
        yield
    finally:
        if acquired:
            try:
                # Only unlink if we still own the lockfile (prevents deleting a newer holder's lock after stale steal)
                if lock_path.exists() and lock_path.read_bytes().strip() == owner_token:
                    lock_path.unlink(missing_ok=True)
            except OSError:
                pass


_state_file_lock = advisory_file_lock


def atomic_write_text(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            newline="\n",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            handle.write(text)
            tmp_path = Path(handle.name)
        for attempt in range(5):
            try:
                os.replace(tmp_path, target)
                tmp_path = None
                break
            except PermissionError:
                if attempt >= 4:
                    raise
                time.sleep(0.025 * (attempt + 1))
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def atomic_write_json(target: Path, data: Any, *, sort_keys: bool = False) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=sort_keys) + "\n"
    atomic_write_text(target, text)


def load_mode_state(path: Path | None = None) -> dict[str, Any]:
    """Load mode state. Fails CLOSED to mode='host' if the state file exists but is unreadable/corrupted."""
    target = path or get_mode_state_path()
    if not target.exists():
        return _default_state(DEFAULT_MODE)
    last_err = ""
    for attempt in range(3):
        try:
            raw = json.loads(target.read_text(encoding="utf-8-sig"))
            if not isinstance(raw, dict):
                raise ValueError("top-level JSON is not an object")
            return normalize_state(raw)
        except Exception as exc:
            last_err = str(exc)
            if attempt < 2:
                time.sleep(0.02 * (2 ** attempt))
    # Fail closed: never escalate a browser caller to 'direct' when state file is corrupted/locked.
    closed = _default_state(mode="host")
    closed["corrupted"] = True
    closed["loadError"] = last_err
    closed["updatedBy"] = "fail_closed_fallback"
    return closed


def save_mode_state(state: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    target = path or get_mode_state_path()
    normalized = normalize_state(state)
    atomic_write_json(target, normalized)
    return normalized


def update_mode_state(
    *,
    mode: str | None = None,
    director_tab_id: Any = ...,
    worker_tab_id: Any = ...,
    handoff_path: str | None = None,
    mission_id: str | None = None,
    build_quota_exhausted_at: str | None = None,
    desired_director_model: str | None = None,
    desired_worker_model: str | None = None,
    clear_bound_tabs: bool = False,
    updated_by: str = "host",
    path: Path | None = None,
) -> dict[str, Any]:
    target = path or get_mode_state_path()
    with _state_file_lock(target):
        state = load_mode_state(target)
        # Drop transient fail-closed flags on an intentional host update
        state.pop("corrupted", None)
        state.pop("loadError", None)
        if mode is not None:
            m = str(mode).strip().lower()
            if m not in VALID_MODES:
                raise ValueError(f"invalid mode: {mode!r} (allowed: {VALID_MODES})")
            state["mode"] = m
        if clear_bound_tabs:
            state["boundTabs"] = {"directorTabId": None, "workerTabId": None}
        if director_tab_id is not ...:
            state["boundTabs"]["directorTabId"] = parse_opt_tab_id(director_tab_id)
        if worker_tab_id is not ...:
            state["boundTabs"]["workerTabId"] = parse_opt_tab_id(worker_tab_id)
        if handoff_path is not None:
            state["handoffPath"] = str(handoff_path).strip()
        if mission_id is not None:
            raw_mid = str(mission_id).strip()
            state["missionId"] = sanitize_mission_id(raw_mid) if raw_mid else ""
        if build_quota_exhausted_at is not None:
            state["buildQuotaExhaustedAt"] = str(build_quota_exhausted_at).strip()
        if desired_director_model is not None:
            dm_d = str(desired_director_model).strip().lower()
            if dm_d not in VALID_MODELS:
                raise ValueError(f"invalid desired_director_model: {desired_director_model!r}")
            state.setdefault("desiredModels", {"director": "carbon", "worker": "carbon"})["director"] = dm_d
        if desired_worker_model is not None:
            dm_w = str(desired_worker_model).strip().lower()
            if dm_w not in VALID_MODELS:
                raise ValueError(f"invalid desired_worker_model: {desired_worker_model!r}")
            state.setdefault("desiredModels", {"director": "carbon", "worker": "carbon"})["worker"] = dm_w
        state["updatedAt"] = _utc_now_iso()
        state["updatedBy"] = updated_by
        return save_mode_state(state, target)


def get_effective_pool(state: dict[str, Any]) -> dict[str, Any]:
    """Return pool config, synthesizing default director/worker slots from boundTabs when empty."""
    norm = normalize_state(state)
    pool = _normalize_pool(norm.get("pool"))
    if pool["slots"]:
        pool["synthesizedFromBoundTabs"] = False
        return pool

    bt = norm.get("boundTabs") or {}
    d_tid = parse_opt_tab_id(bt.get("directorTabId"))
    w_tid = parse_opt_tab_id(bt.get("workerTabId"))
    synth_slots: dict[str, dict[str, Any]] = {}
    roles: dict[str, list[str]] = {"director": [], "worker": []}

    if d_tid is not None:
        sid = f"slot-director-tab-{d_tid}"
        synth_slots[sid] = {
            "adapter": "browser_ext",
            "accountKey": "edge-default",
            "channelMode": "gemini",
            "tabId": d_tid,
            "priority": 10,
            "allowBrowserCaller": True,
            "enabled": True,
        }
        roles["director"].append(sid)

    if w_tid is not None:
        sid = f"slot-worker-tab-{w_tid}"
        synth_slots[sid] = {
            "adapter": "browser_ext",
            "accountKey": "edge-default",
            "channelMode": "aistudio_build",
            "tabId": w_tid,
            "priority": 10,
            "allowBrowserCaller": True,
            "enabled": True,
        }
        roles["worker"].append(sid)

    pool["slots"] = synth_slots
    pool["roles"] = roles
    pool["synthesizedFromBoundTabs"] = True
    return pool


def register_pool_slot(
    slot_id: str,
    slot_cfg: dict[str, Any],
    *,
    roles: list[str] | None = None,
    updated_by: str = "host",
    path: Path | None = None,
) -> dict[str, Any]:
    sid = str(slot_id or "").strip()
    if not sid or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$", sid):
        raise ValueError(f"invalid slot_id: {slot_id!r}")
    adapter = str(slot_cfg.get("adapter") or "browser_ext").strip().lower()
    if adapter not in VALID_SLOT_ADAPTERS:
        raise ValueError(f"invalid adapter: {adapter!r} (allowed: {VALID_SLOT_ADAPTERS})")
    if adapter == "openai_compat_api":
        burl = str(slot_cfg.get("baseUrl") or "").strip()
        if not burl.startswith(("http://", "https://")):
            raise ValueError(f"openai_compat_api slot requires http(s):// baseUrl, got: {burl!r}")

    target = path or get_mode_state_path()
    with _state_file_lock(target):
        state = load_mode_state(target)
        state.pop("corrupted", None)
        state.pop("loadError", None)
        pool = _normalize_pool(state.get("pool"))
        pool["slots"][sid] = dict(slot_cfg, adapter=adapter)
        if roles is not None:
            norm_roles = [str(r or "").strip().lower() for r in roles if str(r or "").strip()]
            norm_role_set = set(norm_roles)
            for rname, rlist in list(pool["roles"].items()):
                if sid in rlist and rname not in norm_role_set:
                    rlist.remove(sid)
            for rk in norm_roles:
                pool["roles"].setdefault(rk, [])
                if sid not in pool["roles"][rk]:
                    pool["roles"][rk].append(sid)
        state["pool"] = _normalize_pool(pool)
        state["updatedAt"] = _utc_now_iso()
        state["updatedBy"] = updated_by
        return save_mode_state(state, target)


def remove_pool_slot(
    slot_id: str,
    *,
    updated_by: str = "host",
    path: Path | None = None,
) -> dict[str, Any]:
    sid = str(slot_id or "").strip()
    target = path or get_mode_state_path()
    with _state_file_lock(target):
        state = load_mode_state(target)
        state.pop("corrupted", None)
        state.pop("loadError", None)
        pool = _normalize_pool(state.get("pool"))
        pool["slots"].pop(sid, None)
        pool["cooldowns"].pop(sid, None)
        for rlist in pool["roles"].values():
            while sid in rlist:
                rlist.remove(sid)
        state["pool"] = pool
        state["updatedAt"] = _utc_now_iso()
        state["updatedBy"] = updated_by
        return save_mode_state(state, target)


def set_slot_cooldown(
    target_key: str,
    cooldown: dict[str, Any],
    *,
    updated_by: str = "pool",
    path: Path | None = None,
) -> dict[str, Any]:
    ck = str(target_key or "").strip()
    if not ck:
        raise ValueError("missing cooldown target_key")
    target = path or get_mode_state_path()
    with _state_file_lock(target):
        state = load_mode_state(target)
        # Fail-closed invariant: never let background cooldown updates overwrite a corrupted state file
        if state.get("corrupted"):
            return state
        pool = _normalize_pool(state.get("pool"))
        pool["cooldowns"][ck] = dict(cooldown)
        state["pool"] = _normalize_pool(pool)
        state["updatedAt"] = _utc_now_iso()
        state["updatedBy"] = updated_by
        return save_mode_state(state, target)


def clear_slot_cooldown(
    target_key: str | None = None,
    *,
    updated_by: str = "host",
    path: Path | None = None,
) -> dict[str, Any]:
    target = path or get_mode_state_path()
    with _state_file_lock(target):
        state = load_mode_state(target)
        if state.get("corrupted"):
            return state
        pool = _normalize_pool(state.get("pool"))
        if target_key:
            pool["cooldowns"].pop(str(target_key).strip(), None)
        else:
            pool["cooldowns"] = {}
        state["pool"] = pool
        state["updatedAt"] = _utc_now_iso()
        state["updatedBy"] = updated_by
        return save_mode_state(state, target)


def resolve_slot_id_for_tab(state: dict[str, Any], tab_id: int | None) -> str:
    """Resolve the canonical pool slotId owning `tab_id`, falling back to `tab:<id>`."""
    tid = parse_opt_tab_id(tab_id)
    if tid is None:
        return ""
    eff = get_effective_pool(state)
    for sid, cfg in (eff.get("slots") or {}).items():
        if isinstance(cfg, dict) and parse_opt_tab_id(cfg.get("tabId")) == tid:
            return sid
    return f"tab:{tid}"


def get_subagent_tab_ids(state: dict[str, Any]) -> set[int]:
    subs = state.get("subagents") if isinstance(state.get("subagents"), dict) else {}
    ids: set[int] = set()
    for k, v in subs.items():
        tid = parse_opt_tab_id(v.get("tabId") if isinstance(v, dict) else k)
        if tid is not None:
            ids.add(tid)
    return ids


def register_subagent(
    tab_id: int,
    *,
    role: str = "scout",
    model: str = "inherit",
    purpose: str = "",
    parent_tab_id: int | None = None,
    created_by: str = "host",
    max_active: int | None = MAX_ACTIVE_SUBAGENTS,
    path: Path | None = None,
) -> dict[str, Any]:
    tid = parse_opt_tab_id(tab_id)
    if tid is None:
        raise ValueError(f"invalid subagent tab_id: {tab_id!r}")
    target = path or get_mode_state_path()
    with _state_file_lock(target):
        state = load_mode_state(target)
        if state.get("corrupted"):
            raise ValueError("mode_state_corrupted")
        subs = _normalize_subagents(state.get("subagents"))
        if max_active is not None and str(tid) not in subs and len(subs) >= int(max_active):
            raise ValueError(f"max_active_subagents_reached:{max_active}")
        subs[str(tid)] = {
            "tabId": tid,
            "role": str(role or "scout").strip().lower()[:32],
            "model": str(model or "inherit").strip().lower(),
            "purpose": str(purpose or "").strip()[:240],
            "parentTabId": parse_opt_tab_id(parent_tab_id),
            "createdAt": _utc_now_iso(),
            "createdBy": str(created_by or "host").strip(),
        }
        state["subagents"] = subs
        state["updatedAt"] = _utc_now_iso()
        state["updatedBy"] = f"subagent:{created_by}"
        return save_mode_state(state, target)


def unregister_subagent(
    tab_id: int,
    *,
    updated_by: str = "host",
    path: Path | None = None,
) -> dict[str, Any]:
    tid = parse_opt_tab_id(tab_id)
    target = path or get_mode_state_path()
    with _state_file_lock(target):
        state = load_mode_state(target)
        if state.get("corrupted"):
            return state
        subs = _normalize_subagents(state.get("subagents"))
        if tid is not None:
            subs.pop(str(tid), None)
        state["subagents"] = subs
        state["updatedAt"] = _utc_now_iso()
        state["updatedBy"] = updated_by
        return save_mode_state(state, target)


def get_bound_tab_ids(state: dict[str, Any]) -> set[int]:
    bt = state.get("boundTabs") if isinstance(state.get("boundTabs"), dict) else {}
    ids: set[int] = set()
    for key in ("directorTabId", "workerTabId"):
        tid = parse_opt_tab_id(bt.get(key))
        if tid is not None:
            ids.add(tid)
    ids.update(get_subagent_tab_ids(state))
    pool = state.get("pool") if isinstance(state.get("pool"), dict) else {}
    slots = pool.get("slots") if isinstance(pool.get("slots"), dict) else {}
    for cfg in slots.values():
        if not isinstance(cfg, dict):
            continue
        if (
            cfg.get("adapter") == "browser_ext"
            and cfg.get("enabled", True)
            and cfg.get("allowBrowserCaller", False)
        ):
            tid = parse_opt_tab_id(cfg.get("tabId"))
            if tid is not None:
                ids.add(tid)
    return ids


def is_half_bound(state: dict[str, Any]) -> bool:
    bt = state.get("boundTabs") if isinstance(state.get("boundTabs"), dict) else {}
    d = parse_opt_tab_id(bt.get("directorTabId"))
    w = parse_opt_tab_id(bt.get("workerTabId"))
    return (d is None) != (w is None)


def has_passed_next_daily_reset(
    exhausted_iso: str,
    now_local: datetime.datetime | None = None,
    reset_hour_local: int | None = None,
) -> bool:
    """Return True if now_local has crossed the first AI Studio daily quota reset (00:00 America/Los_Angeles,
    or configured WEB_SUPERVISOR_RESET_HOUR_LOCAL / reset_hour_local) occurring strictly after exhausted_iso."""
    raw = str(exhausted_iso or "").strip()
    if not raw:
        return False
    try:
        parsed = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return False

    cur = now_local or datetime.datetime.now().astimezone()
    if cur.tzinfo is None:
        cur = cur.astimezone()
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=cur.tzinfo)

    # Explicit reset hour override (argument or env var)
    env_hour_raw = os.environ.get("WEB_SUPERVISOR_RESET_HOUR_LOCAL", "").strip()
    eff_hour: int | None = reset_hour_local
    if eff_hour is None and env_hour_raw:
        try:
            h = int(env_hour_raw)
            if 0 <= h <= 23:
                eff_hour = h
        except ValueError:
            pass

    if eff_hour is None:
        try:
            from transport.quota_policy import next_pacific_midnight_utc

            next_reset_utc = next_pacific_midnight_utc(parsed.astimezone(datetime.timezone.utc))
            return cur.astimezone(datetime.timezone.utc) >= next_reset_utc
        except Exception:
            eff_hour = 16

    exhausted_local = parsed.astimezone(cur.tzinfo)
    reset_same_day = exhausted_local.replace(hour=eff_hour, minute=0, second=0, microsecond=0)
    next_reset = reset_same_day if exhausted_local < reset_same_day else (reset_same_day + datetime.timedelta(days=1))
    return cur >= next_reset


def check_caller_permission(
    tool_name: str,
    args: dict[str, Any],
    *,
    caller: str | None = None,
    state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate server-side least-privilege policy for a tool invocation.

    Returns {"allowed": True, ...} or {"allowed": False, "error": ..., "hint": ...}.
    """
    eff_caller = (caller or get_caller_role()).strip().lower()
    eff_state = normalize_state(state) if state is not None else load_mode_state()
    mode = eff_state["mode"]

    if eff_caller != "browser":
        return {"allowed": True, "caller": "host", "mode": mode}

    # Browser caller in host-led mode (or fail-closed corrupted state): hard-block immediately.
    if mode != "direct":
        return {
            "allowed": False,
            "error": "direct_channel_disabled_in_host_mode",
            "caller": "browser",
            "mode": mode,
            "hint": "当前为宿主主导模式（host），网页端禁止调用 web-supervisor 工具；请等待本地宿主（产品经理/技术主脑）调度。",
        }

    # Browser caller in direct mode: enforce tool allowlist (non-blocking least privilege).
    if tool_name not in BROWSER_ALLOWED_TOOLS:
        return {
            "allowed": False,
            "error": "tool_forbidden_for_browser_caller",
            "tool": tool_name,
            "caller": "browser",
            "mode": mode,
            "allowedTools": sorted(BROWSER_ALLOWED_TOOLS),
            "hint": (
                "直连模式下网页端禁止调用 web_wait_until_settled（防双向阻塞死锁）；请改用非阻塞的 web_supervise_worker 或异步派发后结束本轮。"
                if tool_name == "web_wait_until_settled"
                else f"直连模式下网页端无权调用 {tool_name}，该高危或系统级操作仅归本地宿主执行。"
            ),
        }

    if tool_name == "web_intervene":
        action = str(args.get("action") or "").strip().lower()
        if action not in BROWSER_ALLOWED_INTERVENE_ACTIONS:
            return {
                "allowed": False,
                "error": "intervene_action_forbidden_for_browser_caller",
                "action": action,
                "caller": "browser",
                "mode": mode,
                "allowedActions": sorted(BROWSER_ALLOWED_INTERVENE_ACTIONS),
                "hint": f"直连模式下网页端禁止执行干预动作 '{action}'（如 new_app / reload_extension / focus / set_mode 仅归本地宿主）。",
            }
        if action in ("get_mode", "get_gemini_skills"):
            return {"allowed": True, "caller": "browser", "mode": mode}

    if tool_name == "web_governance":
        action = str(args.get("action") or "").strip().lower()
        if action not in BROWSER_ALLOWED_GOVERNANCE_ACTIONS:
            return {
                "allowed": False,
                "error": "governance_action_forbidden_for_browser_caller",
                "action": action,
                "caller": "browser",
                "mode": mode,
                "allowedActions": sorted(BROWSER_ALLOWED_GOVERNANCE_ACTIONS),
                "hint": f"直连模式下网页端无权执行治理动作 '{action}'（初始化锁、独立验收与 CR 审批仅归本地宿主）。",
            }
        bound_ids = get_bound_tab_ids(eff_state)
        if not bound_ids:
            return {
                "allowed": False,
                "error": "bound_tabs_not_configured",
                "caller": "browser",
                "mode": mode,
                "hint": "尚未绑定直连工作标签页白名单，网页端暂时无法调用治理接口。",
            }
        bound_mission = str(eff_state.get("missionId") or "").strip()
        if not bound_mission:
            return {
                "allowed": False,
                "error": "mission_not_bound_for_browser_caller",
                "caller": "browser",
                "mode": mode,
                "hint": "尚未绑定当前任务契约 missionId；请由本地宿主先执行 init_mission 并通过 set_mode 绑定 mission_id。",
            }
        req_mid = str(args.get("mission_id") or "").strip()
        if req_mid and req_mid != bound_mission:
            return {
                "allowed": False,
                "error": "mission_mismatch_for_browser_caller",
                "requestedMissionId": req_mid,
                "boundMissionId": bound_mission,
                "caller": "browser",
                "mode": mode,
                "hint": f"网页端仅可操作当前已绑定的任务契约 '{bound_mission}'。",
            }
        return {"allowed": True, "caller": "browser", "mode": mode}

    if tool_name == "web_subagent":
        action = str(args.get("action") or "").strip().lower()
        if action not in BROWSER_ALLOWED_SUBAGENT_ACTIONS:
            return {
                "allowed": False,
                "error": "subagent_action_forbidden_for_browser_caller",
                "action": action,
                "caller": "browser",
                "mode": mode,
                "allowedActions": sorted(BROWSER_ALLOWED_SUBAGENT_ACTIONS),
            }
        bt = eff_state.get("boundTabs") if isinstance(eff_state.get("boundTabs"), dict) else {}
        if not (parse_opt_tab_id(bt.get("directorTabId")) or parse_opt_tab_id(bt.get("workerTabId"))):
            return {
                "allowed": False,
                "error": "bound_tabs_not_configured",
                "caller": "browser",
                "mode": mode,
                "hint": "尚未绑定直连工作标签页白名单，网页端暂时无法派生或管理子代理。",
            }
        if action in ("collect", "close"):
            req_tid = parse_opt_tab_id(args.get("tab_id"))
            sub_ids = get_subagent_tab_ids(eff_state)
            if req_tid is None or req_tid not in sub_ids:
                return {
                    "allowed": False,
                    "error": "tab_not_managed_subagent",
                    "requestedTabId": req_tid,
                    "allowedSubagentTabIds": sorted(sub_ids),
                    "caller": "browser",
                    "mode": mode,
                    "hint": "web_subagent 的 collect/close 只能操作由 web_subagent(action='spawn') 派生的受控子代理标签页，严禁触碰主脑、主工人或私人标签页。",
                }
        return {"allowed": True, "caller": "browser", "mode": mode}

    if tool_name == "web_dispatch_task":
        image_paths = args.get("image_paths") if isinstance(args.get("image_paths"), list) else []
        file_paths = args.get("file_paths") if isinstance(args.get("file_paths"), list) else []
        if image_paths or file_paths:
            return {
                "allowed": False,
                "error": "local_attachments_forbidden_for_browser_caller",
                "caller": "browser",
                "mode": mode,
                "hint": "网页端禁止通过 supervisor 附件参数读取宿主机本地路径；项目文件请使用 WebCodex 工具读写。",
            }

    # Bound-tab whitelist enforcement (fail-closed: browser caller cannot target tabs until bound).
    if tool_name != "web_list_workers":
        bound_ids = get_bound_tab_ids(eff_state)
        if not bound_ids:
            return {
                "allowed": False,
                "error": "bound_tabs_not_configured",
                "caller": "browser",
                "mode": mode,
                "hint": "尚未绑定直连工作标签页白名单，网页端暂时无法操作任何标签页；请让本地宿主先执行 web_intervene(action='set_mode', mode='direct', director_tab_id=..., worker_tab_id=...)。",
            }
        req_tid = parse_opt_tab_id(args.get("tab_id"))
        if req_tid is None or req_tid not in bound_ids:
            return {
                "allowed": False,
                "error": "tab_not_bound_for_browser_caller",
                "requestedTabId": req_tid,
                "allowedTabIds": sorted(bound_ids),
                "caller": "browser",
                "mode": mode,
                "hint": "网页端只能操作当前项目已绑定的那一对 Gemini/Build 工作标签页，禁止触碰其他标签页。",
            }

    return {"allowed": True, "caller": "browser", "mode": mode}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect or switch web-supervisor orchestration mode (zero-restart).")
    parser.add_argument("--state-file", type=Path, default=None, help="Override supervisor-mode.json path.")
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("get", help="Print current mode state JSON.")

    p_set = sub.add_parser("set", help="Update mode and/or bound tabs.")
    p_set.add_argument("mode", nargs="?", choices=VALID_MODES, help="Target mode: direct or host.")
    p_set.add_argument("--director-tab", type=int, default=None, help="Bind Gemini director tabId.")
    p_set.add_argument("--worker-tab", type=int, default=None, help="Bind AI Studio Build worker tabId.")
    p_set.add_argument("--clear-tabs", action="store_true", help="Clear bound tab whitelist.")
    p_set.add_argument("--handoff", type=str, default=None, help="Project HANDOFF.md path.")
    p_set.add_argument("--mission-id", type=str, default=None, help="Bind active governance missionId (or '' to clear).")
    p_set.add_argument("--build-exhausted-at", type=str, default=None, help="ISO timestamp when Build quota exhausted (or '' to clear).")

    args = parser.parse_args(argv)
    if args.cmd in (None, "get"):
        st = load_mode_state(args.state_file)
        st["stateFile"] = str(args.state_file or get_mode_state_path())
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "set":
        st = update_mode_state(
            mode=args.mode,
            director_tab_id=args.director_tab if args.director_tab is not None else ...,
            worker_tab_id=args.worker_tab if args.worker_tab is not None else ...,
            handoff_path=args.handoff,
            mission_id=args.mission_id,
            build_quota_exhausted_at=args.build_exhausted_at,
            clear_bound_tabs=args.clear_tabs,
            updated_by="cli",
            path=args.state_file,
        )
        st["stateFile"] = str(args.state_file or get_mode_state_path())
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
