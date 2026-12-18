# -*- coding: utf-8 -*-
"""Conversation-scoped Antigravity Lifecycle Hook for Pure Web-Orchestrator Mode.

Prevents context-compaction amnesia and DIY coding drift without polluting ordinary
conversations:
  - Per-conversation state stored in <artifactDirectoryPath>/scratch/orchestrator_mode.json
  - PreInvocation: toggles mode via user phrase & re-injects compact role + bound tabIds
    anchor on turn start, post-compaction step drop, or every 8 invocations.
  - PreToolUse: physically blocks local source edits (write_file/edit_file & shell write
    workarounds) while allowing plans, handoffs, artifacts, read-only inspection, and tests.
  - PostToolUse: records bound web-supervisor tabIds automatically so compaction never loses them.
  - Stop: if the model got blocked from editing locally and tried to give up without delegating,
    nudges it once to dispatch the task to AI Studio Build / Gemini Web instead.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

ACTIVATE_PATTERNS = (
    "/web-orch",
    "/web-orchestrator",
    "开启网页编排模式",
    "进入网页编排模式",
    "启用网页编排模式",
    "开启纯编排模式",
    "进入纯编排模式",
    "开启纯编排",
    "[web-orchestrator]",
    "[vibe-orchestrator]",
    "web orchestrator mode on",
    "enable web orchestrator",
)

OLD_CHAT_HANDOFF_INTENT_RE = re.compile(
    r"(?:写(?:一个|个|份)?\s*handoff|生成(?:一个|个|份)?\s*handoff|做(?:一个|个|份)?\s*handoff|"
    r"交接(?:文件|文档|给新对话)|写交接|生成交接|导出交接|准备(?:换|开)新对话|生成(?:启动)?提示词)",
    re.IGNORECASE,
)

LEADING_SLASH_PREFIX_RE = re.compile(r"^(?:/(?:goal|boost|plan|teamwork)\s+)+", re.IGNORECASE)

DEACTIVATE_PATTERNS = (
    "关闭网页编排模式",
    "退出网页编排模式",
    "解除网页编排模式",
    "关闭纯编排模式",
    "退出纯编排模式",
    "关闭纯编排",
    "退出纯编排",
    "[web-orchestrator:off]",
    "web orchestrator mode off",
    "disable web orchestrator",
)

BYPASS_ONCE_PATTERNS = (
    "临时放行本地修改",
    "本次允许你直接改",
    "本次允许本地修改",
    "[allow-local-edit-once]",
)

PLAN_BASENAME_RE = re.compile(
    r"^(?:plan|handoff|spec|todo|task|gemini_task|debug|review|walkthrough|notes|design|adr|prd|rfc|architecture|orchestrator|mission)[\w\-.\u4e00-\u9fff]*\.md$",
    re.IGNORECASE,
)

PLAN_DIR_PARTS = {"docs", "doc", "plans", "plan", "specs", "openspec", "scratch", ".agents"}

SHELL_WRITE_RE = re.compile(
    r"(?:\b(?:Set-Content|Add-Content|Out-File|sc|ac)\b|\[(?:System\.)?IO\.File\]::Write|\bsed\s+-i\b|\bgit\s+apply\b|\bpatch\s+-p|"
    r"open\([^)]*['\"][wa+t]+['\"]|write_text\(|write_bytes\(|fs\.writeFile|>>?\s*[^\s&|;]+\.(?:py|ts|tsx|js|jsx|mjs|cjs|go|rs|java|c|cpp|h|hpp|cs|css|scss|html|vue|svelte|json|toml|ya?ml|sql)\b)",
    re.IGNORECASE,
)

READONLY_CMD_HEAD_RE = re.compile(
    r"^\s*(?:rg|grep|git\s+(?:status|diff|log|show|branch)|pytest|python(?:\.exe)?\s+(?:-m\s+(?:pytest|py_compile)|[^\s]*watch_worker\.py)|"
    r"node(?:\.exe)?\s+--check|agnix|nvidia-smi|Get-Content|Select-String)\b",
    re.IGNORECASE,
)

SHELL_REDIR_SRC_RE = re.compile(
    r">>?[ \t]*['\"]?[^\s&|;'\"`]+\.(?:py|ts|tsx|js|jsx|mjs|cjs|go|rs|java|c|cpp|h|hpp|cs|css|scss|html|vue|svelte|json|toml|ya?ml|sql)\b",
    re.IGNORECASE,
)

NEGATION_PREFIX_RE = re.compile(r"(?:不要|别|勿|无需|不用|未|don't\s+|do\s+not\s+|never\s+|not\s+)$", re.IGNORECASE)

FILE_WRITE_TOOLS = {
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
}

MCP_CODE_WRITE_TOOLS = {
    "replace_content",
    "replace_in_files",
    "replace_symbol_body",
    "insert_after_symbol",
    "insert_before_symbol",
    "rename_symbol",
    "safe_delete_symbol",
    "patch_file",
    "edit_project_files",
    "write_file",
    "create_file",
    "delete_file",
}


def _emit(obj: dict[str, Any]) -> None:
    out_txt = json.dumps(obj, ensure_ascii=False)
    try:
        if hasattr(sys.stdout, "buffer") and sys.stdout.buffer is not None:
            sys.stdout.buffer.write(out_txt.encode("utf-8"))
            sys.stdout.buffer.flush()
            return
    except Exception:
        pass
    sys.stdout.write(out_txt)
    sys.stdout.flush()


def _state_path(payload: dict[str, Any]) -> Path | None:
    art_dir = str(payload.get("artifactDirectoryPath") or "").strip()
    conv_id = str(payload.get("conversationId") or "").strip()
    if art_dir:
        return Path(art_dir) / "scratch" / "orchestrator_mode.json"
    if conv_id:
        return Path(os.path.expanduser("~")) / ".gemini" / "antigravity" / "brain" / conv_id / "scratch" / "orchestrator_mode.json"
    return None


def _load_state(path: Path | None) -> dict[str, Any]:
    if path is None or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(path: Path | None, state: dict[str, Any]) -> None:
    if path is None:
        return
    text = json.dumps(state, ensure_ascii=False, indent=2)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(text, encoding="utf-8")
        for attempt in range(4):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt < 3:
                    time.sleep(0.02 * (attempt + 1))
                else:
                    try:
                        tmp.unlink(missing_ok=True)
                    except Exception:
                        pass
                    path.write_text(text, encoding="utf-8")
    except Exception:
        try:
            path.write_text(text, encoding="utf-8")
        except Exception:
            pass


def _is_intentional_activate(text: str) -> bool:
    """Only activate when a trigger starts a line (optionally after /goal etc.), avoiding casual mid-sentence mentions."""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # Strip optional leading slash prefixes like `/goal /web-orch` or `/goal 开启网页编排模式`
        cleaned = LEADING_SLASH_PREFIX_RE.sub("", line).strip()
        low = cleaned.lower()
        for p in ACTIVATE_PATTERNS:
            pl = p.lower()
            if low.startswith(pl):
                # Ensure clean boundary after slash commands (e.g. /web-orch followed by space/punctuation/EOL)
                rest = cleaned[len(p):]
                if p.startswith("/") and rest and not re.match(r"^[\s,，。：:！!？?（(]", rest):
                    continue
                # If user invoked /web-orch strictly to generate a handoff in an old chat, do NOT lock the old chat
                if p.startswith("/") and OLD_CHAT_HANDOFF_INTENT_RE.search(rest):
                    return False
                return True
    return False


def _contains_any(text: str, phrases: tuple[str, ...]) -> bool:
    low = text.lower()
    for p in phrases:
        pl = p.lower()
        start = 0
        while True:
            idx = low.find(pl, start)
            if idx == -1:
                break
            prefix = low[max(0, idx - 12):idx].rstrip()
            if not NEGATION_PREFIX_RE.search(prefix):
                return True
            start = idx + len(pl)
    return False


def _norm_path(p: str) -> str:
    return os.path.normcase(os.path.normpath(p.strip().strip('"').strip("'")))


def _is_allowed_doc_path(target_path: str, payload: dict[str, Any]) -> bool:
    if not target_path:
        return False
    norm = _norm_path(target_path)
    art_dir = str(payload.get("artifactDirectoryPath") or "").strip()
    if art_dir:
        art_norm = _norm_path(art_dir)
        if norm == art_norm or norm.startswith(art_norm + os.sep):
            return True

    # Normalize before inspecting basename/parts to prevent path traversal like docs/../../src.py
    p = Path(os.path.normpath(target_path.strip().strip('"').strip("'")))
    name = p.name
    if PLAN_BASENAME_RE.match(name):
        return True
    if name.lower() == "sre_escalation.json":
        parts = {part.lower() for part in p.parts[:-1]}
        if parts & {"mcp-superassistant", "scratch"}:
            return True
    if p.suffix.lower() == ".md":
        parts = {part.lower() for part in p.parts[:-1]}
        if parts & PLAN_DIR_PARTS:
            return True
    return False


def _extract_target_path(args: dict[str, Any]) -> str:
    for key in ("Path", "TargetFile", "path", "file_path", "AbsolutePath"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _build_anchor_message(state: dict[str, Any], just_toggled: str = "") -> str:
    workers = state.get("boundWorkers") if isinstance(state.get("boundWorkers"), dict) else {}
    worker_str = ""
    if workers:
        items = [f"tab_id={tid}({info.get('profile') or info.get('channel') or 'web'})" for tid, info in list(workers.items())[-4:]]
        worker_str = " | 已绑定网页工位: " + ", ".join(items)
    goal = str(state.get("goal") or "").strip()
    goal_str = f" | 本轮总目标: {goal[:180]}" if goal else ""
    prefix = ""
    if just_toggled == "on":
        prefix = "[系统已锁定] 已为当前对话开启【网页纯编排监工模式】。请先向用户确认已进入纯编排模式。\n"
    return (
        f"{prefix}"
        "[对话级强约束 · 网页纯编排监工模式生效中] "
        "你的唯一职责是：对接人类、前期调研、编写详尽计划、通过 web-supervisor MCP 派活并监督网页端执行、审阅 diff/测试结果并输出集中 Debug 单。"
        "严禁亲自修改项目业务源码（write_file/edit_file 改源码已被 PreToolUse 物理拦截；仅允许写计划/交接/Artifact 文档与运行只读/测试命令）。"
        "通道优先级（重要）：AI Studio Build 额度每日 16:00（本地时间 / UTC+8）刷新清零，默认绝对优先消耗 Build 当日额度——所有重活、长活以及成批零碎轻活（打包成清单）均优先派给 AI Studio Build（profile='aistudio_autonomous'）；"
        "仅在需要 Gemini 独占能力（Deep Research/Canvas/联网/生图视频音乐）、单次极轻秒回检查、或 Build 当日额度打空接力时，才使用 Gemini 网页端（profile='gemini_iterative'）。"
        "若当日 Build 耗尽已转 Gemini 接力，在跨过下一个 16:00 重置点且当前 Gemini 里程碑收口后，应主动切回 AI Studio Build 承接后续重活。"
        "AI Studio Build 遵循「一项目一 App」且两端（Build/Gemini）上下文上限均为 200K tokens：当 contextTokens>=200K 或 oomRisk=='high' 需轮换清上下文时，必须先写好最新 HANDOFF.md，再调用 web_intervene(action='new_session')（Build 内自动点应用内 '+' 开同应用空线程，严禁反复回 /apps 建新应用触发 CreateApplet 429；仅启动全新项目时用 action='new_app'）。"
        "若两者独立额度池均耗尽，必须立即停机落盘总账本并向人类汇报，绝不允许自己代写源码。"
        "严禁静默跳过任何工具报错/告警（包括 web_build_instructions 写入失败、Max 档位切换失败、扩展断连、密钥弹窗等）：遇到故障或被迫绕行必须明确报给人类。"
        "长程等网页端干活时优先在后台挂 0-Token 哨兵（单工位 `python mcp/watch_worker.py --tab-id <id> --max-minutes 60` 或直连双工位 `python mcp/watch_worker.py --mode direct --max-minutes 60`）等待完成/异常唤醒；普通长任务用 60，夜间或已有外层定时检查时可拉长到 90–120。避免主对话每几分钟自巡和过密心跳唤醒浪费上下文与 Token；不要为每次心跳单独 Compact。"
        "如项目内存在 ORCHESTRATOR_MISSION.md，压缩后请优先读取它恢复进度与红线。"
        f"{worker_str}{goal_str}"
    )


def _handle_pre_invocation(payload: dict[str, Any], spath: Path | None) -> dict[str, Any]:
    state = _load_state(spath)
    inv_num = int(payload.get("invocationNum") or 0)
    num_steps = int(payload.get("initialNumSteps") or 0)
    user_input = str(payload.get("lastUserInput") or "").strip()
    just_toggled = ""

    if inv_num == 0:
        # New user turn ALWAYS clears previous turn's one-shot bypass and deny flag (even on image-only turns)
        changed = False
        if state.get("bypassOnce"):
            state["bypassOnce"] = False
            changed = True
        if state.get("deniedThisTurn"):
            state["deniedThisTurn"] = False
            changed = True

        if user_input:
            if _contains_any(user_input, DEACTIVATE_PATTERNS):
                if state.get("enabled"):
                    state["enabled"] = False
                    state["deactivatedAt"] = time.time()
                    _save_state(spath, state)
                    return {
                        "injectSteps": [
                            {
                                "systemMessage": {
                                    "systemMessage": "[系统已解锁] 已关闭当前对话的【网页纯编排监工模式】，Antigravity 已恢复正常本地读写权限。请简短告知用户模式已关闭。"
                                }
                            }
                        ]
                    }
                return {}

            if _is_intentional_activate(user_input):
                state["enabled"] = True
                state["activatedAt"] = time.time()
                state.setdefault("boundWorkers", {})
                state["goal"] = user_input[:300]
                just_toggled = "on"
                changed = True
            elif state.get("enabled") and _contains_any(user_input, BYPASS_ONCE_PATTERNS):
                state["bypassOnce"] = True
                changed = True

        if changed:
            _save_state(spath, state)

    if not state.get("enabled"):
        return {}

    prev_steps = int(state.get("lastObservedSteps") or 0)
    compacted = prev_steps > 0 and num_steps < prev_steps
    should_inject = (inv_num == 0) or compacted or (inv_num > 0 and inv_num % 8 == 0)

    state["lastObservedSteps"] = num_steps
    _save_state(spath, state)

    if not should_inject:
        return {}

    if state.get("bypassOnce") and inv_num == 0:
        msg = (
            "[网页纯编排模式 · 本回合临时放行本地修改] 用户已显式授权仅本回合允许本地修改代码；"
            "下一轮用户消息起将自动恢复源码只读锁定。"
        )
    else:
        msg = _build_anchor_message(state, just_toggled=just_toggled)
        if compacted:
            msg = "[检测到上下文已压缩 · 自动重新锚定角色]\n" + msg

    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": msg
                }
            }
        ]
    }


def _load_governance_guard() -> Any:
    try:
        mcp_dir = str(Path(__file__).resolve().parent.parent / "mcp")
        if mcp_dir not in sys.path:
            sys.path.insert(0, mcp_dir)
        import governance_guard as gguard  # noqa: E402

        return gguard
    except Exception:
        return None


def _extract_mcp_write_targets(sub_args: dict[str, Any]) -> list[str]:
    targets: list[str] = []
    for key in ("relative_path", "path", "file_path", "target_path", "AbsolutePath"):
        val = sub_args.get(key)
        if isinstance(val, str) and val.strip():
            targets.append(val.strip())
    for list_key in ("changes", "items"):
        raw_list = sub_args.get(list_key)
        if isinstance(raw_list, list):
            for it in raw_list:
                if isinstance(it, dict):
                    p = str(it.get("path") or it.get("relative_path") or "").strip()
                    if p:
                        targets.append(p)
    return targets


def _check_gov_write_target(gguard: Any, target: str) -> dict[str, Any]:
    """Check both raw path and contract-workspace-relative path so relative MCP args cannot bypass 0ms locks."""
    chk = gguard.check_write_allowed(target)
    if not chk.get("allowed", True):
        return chk
    try:
        p = Path(target).expanduser()
        if not p.is_absolute():
            active = gguard._resolve_active_mission()
            if active is not None and active[1] is not None:
                mid, contract = active
                ws_root = gguard.gs.get_repo_path(contract, contract["workspaceRepoKey"])
                chk_ws = gguard.check_write_allowed(ws_root / target, mission_id=mid)
                if not chk_ws.get("allowed", True):
                    return chk_ws
    except Exception:
        pass
    return chk


def _handle_pre_tool_use(payload: dict[str, Any], spath: Path | None) -> dict[str, Any]:
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_name = str(tool_call.get("name") or "").strip().lower()
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}

    # 0ms governance pre-write & git-push guard (applies whenever a mission contract is bound)
    gguard = _load_governance_guard()
    if gguard is not None:
        if tool_name in FILE_WRITE_TOOLS:
            target = _extract_target_path(args)
            if target:
                chk = _check_gov_write_target(gguard, target)
                if not chk.get("allowed", True):
                    return {"decision": "deny", "reason": f"[治理契约 0ms 拦截] {chk.get('hint') or chk.get('error')}"}
        elif tool_name == "call_mcp_tool":
            sub_tool = str(args.get("ToolName") or "").strip().lower()
            bare_sub = sub_tool.split(".")[-1] if "." in sub_tool else sub_tool
            sub_args = args.get("Arguments") if isinstance(args.get("Arguments"), dict) else {}
            if bare_sub in MCP_CODE_WRITE_TOOLS:
                for target in _extract_mcp_write_targets(sub_args):
                    chk = _check_gov_write_target(gguard, target)
                    if not chk.get("allowed", True):
                        return {"decision": "deny", "reason": f"[治理契约 0ms 拦截] {chk.get('hint') or chk.get('error')}"}
        elif tool_name == "run_command":
            cmd_pre = str(args.get("CommandLine") or args.get("command") or "")
            chk_cmd = gguard.check_shell_command_allowed(cmd_pre)
            if not chk_cmd.get("allowed", True):
                return {"decision": "deny", "reason": f"[治理契约 0ms 拦截] {chk_cmd.get('hint') or chk_cmd.get('error')}"}

    state = _load_state(spath)
    if not state.get("enabled") or state.get("bypassOnce"):
        return {"decision": "allow"}

    if tool_name in FILE_WRITE_TOOLS:
        target = _extract_target_path(args)
        if _is_allowed_doc_path(target, payload):
            return {"decision": "allow"}
        state["deniedThisTurn"] = True
        state["lastDeniedFile"] = Path(target).name if target else "(unknown)"
        _save_state(spath, state)
        return {
            "decision": "deny",
            "reason": (
                f"[纯编排锁拦截] 当前对话处于【网页纯编排监工模式】，严禁 Antigravity 直接修改源码文件 ({Path(target).name if target else target})！"
                "请将修改需求写入计划或直接调用 web-supervisor MCP（web_dispatch_task）派给 Edge 中的 AI Studio Build（重规划 0->100%）"
                "或 Gemini 网页端（增量小步）执行。如需临时破例，请向用户说明并让用户回复「临时放行本地修改」或「关闭网页编排模式」。"
            ),
        }

    if tool_name == "call_mcp_tool":
        sub_tool = str(args.get("ToolName") or "").strip().lower()
        bare_sub = sub_tool.split(".")[-1] if "." in sub_tool else sub_tool
        sub_args = args.get("Arguments") if isinstance(args.get("Arguments"), dict) else {}
        if bare_sub in MCP_CODE_WRITE_TOOLS:
            targets = _extract_mcp_write_targets(sub_args)
            if targets and all(_is_allowed_doc_path(t, payload) for t in targets):
                return {"decision": "allow"}
            first_t = targets[0] if targets else ""
            state["deniedThisTurn"] = True
            state["lastDeniedFile"] = Path(first_t).name if first_t else bare_sub
            _save_state(spath, state)
            return {
                "decision": "deny",
                "reason": (
                    f"[纯编排锁拦截] 禁止通过 MCP 写工具 ({bare_sub}) 在本地直接修改源码！"
                    "请通过 web-supervisor MCP（web_dispatch_task）派发给 AI Studio Build 或 Gemini 网页端执行。"
                ),
            }
        return {"decision": "allow"}

    if tool_name == "run_command":
        cmd = str(args.get("CommandLine") or args.get("command") or "")
        # Only shortcut READONLY_CMD_HEAD_RE when there is NO command chaining (;, &&, ||, |, backtick, $())
        cmd_no_stderr = re.sub(r"2>&1", "", cmd)
        has_chain = bool(re.search(r"[;&|`]|(?:\$\()", cmd_no_stderr))
        if READONLY_CMD_HEAD_RE.match(cmd) and not has_chain and not SHELL_REDIR_SRC_RE.search(cmd):
            return {"decision": "allow"}
        if SHELL_WRITE_RE.search(cmd):
            # Allow explicit Set-Content/Out-File only when targeting an allowed plan/handoff markdown file and no chained commands
            m_md = re.match(
                r"^\s*(?:Set-Content|Add-Content|Out-File)\s+(?:-(?:Path|FilePath)\s+)?['\"]?([^\s'\";&|]+\.md)['\"]?\b",
                cmd,
                re.IGNORECASE,
            )
            if m_md and not has_chain and _is_allowed_doc_path(m_md.group(1), payload):
                return {"decision": "allow"}
            state["deniedThisTurn"] = True
            state["lastDeniedFile"] = "shell-write"
            _save_state(spath, state)
            return {
                "decision": "deny",
                "reason": (
                    "[纯编排锁拦截] 当前对话处于【网页纯编排监工模式】，禁止通过终端命令间接改写项目源码！"
                    "终端仅用于只读调研、git diff/status 查看与运行构建/测试验收；源码修改请通过 web_dispatch_task 派给网页端执行。"
                ),
            }
        return {"decision": "allow"}

    return {"decision": "allow"}


def _handle_post_tool_use(payload: dict[str, Any], spath: Path | None) -> dict[str, Any]:
    state = _load_state(spath)
    if not state.get("enabled"):
        return {}

    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_name = str(tool_call.get("name") or "").strip().lower()
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}

    # Support both direct MCP tool names and lazy call_mcp_tool wrapper
    effective_name = tool_name
    effective_args = args
    if tool_name == "call_mcp_tool":
        srv = str(args.get("ServerName") or "").strip().lower()
        tname = str(args.get("ToolName") or "").strip().lower()
        if srv == "web-supervisor" or tname.startswith("web_"):
            effective_name = tname
            if isinstance(args.get("Arguments"), dict):
                effective_args = args["Arguments"]

    if any(k in effective_name for k in ("web_dispatch_task", "web_supervise_worker", "web_wait_until_settled", "web_intervene")):
        tab_id = effective_args.get("tab_id")
        if tab_id is not None:
            workers = state.setdefault("boundWorkers", {})
            key = str(tab_id)
            prev = workers.get(key) if isinstance(workers.get(key), dict) else {}
            prev["profile"] = str(effective_args.get("profile") or prev.get("profile") or "auto")
            prev["lastTool"] = effective_name
            prev["updatedAt"] = time.time()
            workers[key] = prev
            if "web_dispatch_task" in effective_name:
                state["deniedThisTurn"] = False
            _save_state(spath, state)
    return {}


def _handle_stop(payload: dict[str, Any], spath: Path | None) -> dict[str, Any]:
    state = _load_state(spath)
    if not state.get("enabled"):
        return {"decision": "allow"}
    if payload.get("continuationActive"):
        return {"decision": "allow"}
    if str(payload.get("terminationReason") or "") != "NO_TOOL_CALL":
        return {"decision": "allow"}
    if state.get("deniedThisTurn"):
        denied_target = str(state.get("lastDeniedFile") or "源码文件")
        state["deniedThisTurn"] = False
        _save_state(spath, state)
        return {
            "decision": "continue",
            "reason": (
                f"[纯编排守卫] 刚才修改 {denied_target} 的本地操作已被拦截。请不要直接中止任务："
                "如果你已有明确修改方案，请立即调用 web_list_workers / web_dispatch_task 将任务派发给 AI Studio Build 或 Gemini 网页端执行；"
                "若确实需要人类拍板，请清晰向用户汇报卡点。"
            ),
        }
    return {"decision": "allow"}


def main() -> None:
    try:
        if hasattr(sys.stdin, "buffer") and sys.stdin.buffer is not None:
            raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        else:
            raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            _emit({})
            return
    except Exception:
        _emit({})
        return

    event = str(payload.get("hookEventName") or "").strip()
    spath = _state_path(payload)
    default_allow = {"decision": "allow"} if event in ("PreToolUse", "Stop") else {}

    try:
        if event == "PreInvocation":
            _emit(_handle_pre_invocation(payload, spath))
        elif event == "PreToolUse":
            _emit(_handle_pre_tool_use(payload, spath))
        elif event == "PostToolUse":
            _emit(_handle_post_tool_use(payload, spath))
        elif event == "Stop":
            _emit(_handle_stop(payload, spath))
        else:
            _emit(default_allow)
    except Exception:
        _emit(default_allow)


if __name__ == "__main__":
    main()
