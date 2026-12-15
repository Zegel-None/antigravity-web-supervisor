# -*- coding: utf-8 -*-
"""Hot-reloaded global orchestration mode state & browser-caller permission guard.

Supports a single codebase / single proxy setup with two instant, zero-restart states:
  - "direct" (default): Gemini Web acts as technical director, AI Studio Build acts as worker,
    local host (DSH / Antigravity / Codex) acts as 0-token channel keeper & human interface.
    Browser callers are restricted to least-privilege actions on the bound tab pair.
  - "host": Local host (e.g. Antigravity) acts as technical director; both web tabs are workers.
    ALL browser-side web-supervisor.* calls are hard-blocked server-side with zero proxy restart.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

VALID_MODES = ("direct", "host")
VALID_CALLERS = ("host", "browser")
DEFAULT_MODE = "direct"

BROWSER_ALLOWED_TOOLS = frozenset(
    {
        "web_list_workers",
        "web_dispatch_task",
        "web_supervise_worker",
        "web_wait_until_settled",
        "web_intervene",
    }
)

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


def get_caller_role() -> str:
    raw = os.environ.get("WEB_SUPERVISOR_CALLER", "host").strip().lower()
    return "browser" if raw == "browser" else "host"


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_opt_tab_id(val: Any) -> int | None:
    if val is None or isinstance(val, bool) or val == "":
        return None
    try:
        tid = int(val)
        return tid if tid > 0 else None
    except (TypeError, ValueError):
        return None


def _default_state() -> dict[str, Any]:
    return {
        "mode": DEFAULT_MODE,
        "boundTabs": {
            "directorTabId": None,
            "workerTabId": None,
        },
        "handoffPath": "",
        "buildQuotaExhaustedAt": "",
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
        "directorTabId": _parse_opt_tab_id(bt.get("directorTabId")),
        "workerTabId": _parse_opt_tab_id(bt.get("workerTabId")),
    }
    state["handoffPath"] = str(raw.get("handoffPath") or "").strip()
    state["buildQuotaExhaustedAt"] = str(raw.get("buildQuotaExhaustedAt") or "").strip()
    state["updatedAt"] = str(raw.get("updatedAt") or "").strip()
    state["updatedBy"] = str(raw.get("updatedBy") or "default").strip()
    return state


def load_mode_state(path: Path | None = None) -> dict[str, Any]:
    target = path or get_mode_state_path()
    if not target.exists():
        return _default_state()
    try:
        raw = json.loads(target.read_text(encoding="utf-8-sig"))
        return normalize_state(raw)
    except Exception:
        return _default_state()


def save_mode_state(state: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    target = path or get_mode_state_path()
    normalized = normalize_state(state)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        newline="\n",
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
        delete=False,
    ) as handle:
        json.dump(normalized, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        tmp_path = Path(handle.name)
    os.replace(tmp_path, target)
    return normalized


def update_mode_state(
    *,
    mode: str | None = None,
    director_tab_id: Any = ...,
    worker_tab_id: Any = ...,
    handoff_path: str | None = None,
    build_quota_exhausted_at: str | None = None,
    clear_bound_tabs: bool = False,
    updated_by: str = "host",
    path: Path | None = None,
) -> dict[str, Any]:
    state = load_mode_state(path)
    if mode is not None:
        m = str(mode).strip().lower()
        if m not in VALID_MODES:
            raise ValueError(f"invalid mode: {mode!r} (allowed: {VALID_MODES})")
        state["mode"] = m
    if clear_bound_tabs:
        state["boundTabs"] = {"directorTabId": None, "workerTabId": None}
    if director_tab_id is not ...:
        state["boundTabs"]["directorTabId"] = _parse_opt_tab_id(director_tab_id)
    if worker_tab_id is not ...:
        state["boundTabs"]["workerTabId"] = _parse_opt_tab_id(worker_tab_id)
    if handoff_path is not None:
        state["handoffPath"] = str(handoff_path).strip()
    if build_quota_exhausted_at is not None:
        state["buildQuotaExhaustedAt"] = str(build_quota_exhausted_at).strip()
    state["updatedAt"] = _utc_now_iso()
    state["updatedBy"] = updated_by
    return save_mode_state(state, path)


def get_bound_tab_ids(state: dict[str, Any]) -> set[int]:
    bt = state.get("boundTabs") if isinstance(state.get("boundTabs"), dict) else {}
    ids: set[int] = set()
    for key in ("directorTabId", "workerTabId"):
        tid = _parse_opt_tab_id(bt.get(key))
        if tid is not None:
            ids.add(tid)
    return ids


def has_passed_next_daily_reset(
    exhausted_iso: str,
    now_local: datetime.datetime | None = None,
    reset_hour_local: int = 16,
) -> bool:
    """Return True if now_local has crossed the first local reset_hour_local (default 16:00)
    occurring strictly after exhausted_iso."""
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
        exhausted_local = parsed.replace(tzinfo=cur.tzinfo)
    else:
        exhausted_local = parsed.astimezone(cur.tzinfo)

    reset_same_day = exhausted_local.replace(hour=reset_hour_local, minute=0, second=0, microsecond=0)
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

    # Browser caller in host-led mode: hard-block everything immediately (zero restart).
    if mode != "direct":
        return {
            "allowed": False,
            "error": "direct_channel_disabled_in_host_mode",
            "caller": "browser",
            "mode": mode,
            "hint": "当前为宿主主导模式（host），网页端禁止调用 web-supervisor 工具；请等待本地宿主（产品经理/技术主脑）调度。",
        }

    # Browser caller in direct mode: enforce tool allowlist.
    if tool_name not in BROWSER_ALLOWED_TOOLS:
        return {
            "allowed": False,
            "error": "tool_forbidden_for_browser_caller",
            "tool": tool_name,
            "caller": "browser",
            "mode": mode,
            "allowedTools": sorted(BROWSER_ALLOWED_TOOLS),
            "hint": f"直连模式下网页端无权调用 {tool_name}，该高危或系统级操作仅归本地宿主执行。",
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
        if action == "get_mode":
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

    # Bound-tab whitelist enforcement for any tab-targeted browser call.
    if tool_name != "web_list_workers":
        bound_ids = get_bound_tab_ids(eff_state)
        if bound_ids:
            req_tid = _parse_opt_tab_id(args.get("tab_id"))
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
