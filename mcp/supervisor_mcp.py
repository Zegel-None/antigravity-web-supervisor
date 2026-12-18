# -*- coding: utf-8 -*-
"""Stateless stdio MCP Server for supervising Gemini Web & AI Studio Build workers.

Talks to the existing local loopback bridge (127.0.0.1:17755), reads tool telemetry from
~/mcp-superassistant/tool-telemetry.jsonl, and enforces zero-restart dual-mode orchestration
(direct vs host) via ~/mcp-superassistant/supervisor-mode.json.
Zero third-party dependencies; multi-session safe across Antigravity, DSH, Codex, and browser proxy.
"""

from __future__ import annotations

import base64
import concurrent.futures
import datetime
import json
import math
import mimetypes
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import channel_pool  # noqa: E402
import clash_region_failover  # noqa: E402
import governance_guard as gguard  # noqa: E402
import governance_probe as gprobe  # noqa: E402
import governance_store as gs  # noqa: E402
import governance_verifier as gver  # noqa: E402
import mode_state  # noqa: E402
import token_ledger  # noqa: E402
from transport import (  # noqa: E402
    BrowserExtAdapter,
    OpenAICompatApiAdapter,
    classify_quota_cooldown,
    get_default_cdp_manager,
    parse_network_signal,
)

SERVER_VERSION = "1.4.12"
BRIDGE_BASE = os.environ.get("WEB_SUPERVISOR_BRIDGE_URL", "http://127.0.0.1:17755").rstrip("/")
LOG_DIR = mode_state.get_base_dir()
TELEMETRY_FILE = LOG_DIR / "tool-telemetry.jsonl"
SUPERVISOR_LOG = LOG_DIR / "web-supervisor-mcp.log"
SUPERVISOR_TOKEN_FILE = LOG_DIR / "supervisor-bridge.token"
MAX_SLICE_TIMEOUT_SEC = 140
_stdout_lock = threading.Lock()

SENTINEL_INSTRUCTION = (
    "\n\n---\n"
    "[监工完成约定] 请按计划端到端自主完成并自测验证；全部完成后，在最终总结最后一行直接输出纯文本 [[SUPERVISOR_DONE]]（不要加反引号或代码块）。"
    "若遇到必须由人类拍板或无法自行解决的阻塞，请立即说明原因并在最后一行直接输出纯文本 [[SUPERVISOR_BLOCKED: 简短原因]]。"
)

DIRECTOR_FIRST_TURN_PREFLIGHT = (
    "\n\n---\n"
    "[DIRECTOR_FIRST_TURN_PREFLIGHT — RUN ONCE BEFORE FIRST WORKER DISPATCH]\n"
    "1. Skills: Check if `web-supervisor-director` (+ `web-supervisor-governance` when mission/governance is active) are already internalized; "
    "if missing, call `web-supervisor.web_intervene(action=\"get_gemini_skills\")` to load & adopt them (or create/update your native Gemini Skills) first.\n"
    "2. Channel & Models: Call `web-supervisor.web_list_workers` — confirm `mode=direct`, live `directorTabId`/`workerTabId` (no stale tabs), "
    "`mcpConnected=true`, expected `contextModel` (`neon`/`carbon`/`hydrogen`), and `<400K` context headroom (rotate stale Build via `new_session`).\n"
    "3. Workspace & Spec: Call `webcodex.get_runtime_status` (or `webcodex.work_on_project`) to confirm exact project ID (never pass raw filesystem paths), then verify active worktree/branch & frozen spec/HANDOFF.md.\n"
    "4. Governance & Build Rules: If a mission contract is active, verify the active governance anchor & protected read-only assets (never edit locked tests or `git push`); "
    "confirm Build's global Custom Instructions are clean/project-aligned (host-managed)."
)

DEFAULT_UNIVERSAL_BUILD_RULES = """[BUILD WORKER RULES — LOCAL WEBCODEX]
1. Local-Only Tools: Read/edit/test ONLY via WebCodex MCP tools. NEVER call AI Studio's built-in remote workspace tools (write_to_file/run_command/compile_applet).
2. Lean & Surgical: Batch parallel read/search calls in ONE turn. On >350-line files, call read_code_outline (or `ripwire --defs`) before read_files(start_line, limit). Edit with patch_file (single file) or edit_project_files (multi-file/create/rename); use run_script (not giant PowerShell inline-Python run_shell) for multi-line Python probes. Use `rtk pytest`/`rtk git status` only for noisy logs (never `rtk git show`).
3. Autonomous, YAGNI & Verified: Minimal clean code, crisp prose, real test outputs. End final summary with plain [[SUPERVISOR_DONE]] (or [[SUPERVISOR_BLOCKED: reason]])."""

CLOUD_PUBLISH_APP_RULES = """[BUILD WORKER RULES — CLOUD PUBLISH APP]
1. Native App Workspace: Build and verify the web app directly in AI Studio Build's native workspace for one-click Publish.
2. Clean & Autonomous: Execute end-to-end; never hardcode secrets; confirm zero preview/console errors.
3. Sentinel: End final summary with plain [[SUPERVISOR_DONE]] (or [[SUPERVISOR_BLOCKED: reason]])."""

BUILD_INSTRUCTIONS_RECOMMENDED_MAX_CHARS = 1500

SUBAGENT_ROLE_PREAMBLES: dict[str, str] = {
    "auditor": (
        "[SUBAGENT: INDEPENDENT AUDITOR — READ-ONLY]\n"
        "You are a fresh, zero-bias independent reviewer spawned by the Director. "
        "Inspect real diffs/files/test outputs via WebCodex read-only tools; DO NOT modify source files or run git push. "
        "Report ONLY concrete bugs, hidden invariants, regressions, or missing tests concisely, then end with [[SUPERVISOR_DONE]]."
    ),
    "scout": (
        "[SUBAGENT: CODEBASE/LOG SCOUT — READ-ONLY]\n"
        "You are an independent scout spawned to save the Director's main context window. "
        "Read the requested files/logs via WebCodex read-only tools (DO NOT edit source files), distill exact file paths, line numbers, symbols, and a <=25-line structured summary, then end with [[SUPERVISOR_DONE]]."
    ),
    "mechanic": (
        "[SUBAGENT: MECHANICAL CHECKER — READ-ONLY]\n"
        "Run the requested mechanical/formatting/inventory check via read-only tools (DO NOT edit files unless explicitly instructed), output a compact checklist of findings, then end with [[SUPERVISOR_DONE]]."
    ),
    "researcher": (
        "[SUBAGENT: INDEPENDENT RESEARCHER]\n"
        "Perform focused external/technical research on the topic below and return a concise, citation-backed synthesis so the Director stays lean, then end with [[SUPERVISOR_DONE]]."
    ),
}

SUBAGENT_DEFAULT_MODEL_BY_ROLE: dict[str, str] = {
    "auditor": "carbon",
    "scout": "neon",
    "mechanic": "hydrogen",
    "researcher": "neon",
}


def _infer_model_tier_from_name(raw_model: str) -> str | None:
    low = str(raw_model or "").strip().lower()
    for m in mode_state.VALID_MODELS:
        if m in low:
            return m
    return None


TOOLS: list[dict[str, Any]] = [
    {
        "name": "web_list_workers",
        "description": (
            "List all open Gemini Web (gemini.google.com) and Google AI Studio Build/Prompts "
            "(aistudio.google.com) tabs in Edge, along with each tab's live channelMode, "
            "state (idle/generating/tool_running/waiting_insert/plan_b_recovering/circuit_breaker/stalled/offline_or_crashed), "
            "mcpConnected status, turnCount, oomRisk, and Plan B v3 watchdog counters."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "web_dispatch_task",
        "description": (
            "Send a prompt (and optional local images or document files such as .md/.pdf/.txt/.csv/.json) "
            "to a Gemini Web or AI Studio Build worker tab using MCP SuperAssistant G's native adapter "
            "(insertText + attachMediaFiles + submitForm + Plan B v3). "
            "Supports two channel-optimized profiles: "
            "'gemini_iterative' (default for Gemini: step-by-step sync wait, 5s settle grace) and "
            "'aistudio_autonomous' (default for AI Studio Build: front-loaded 0->100% autonomous run, "
            "default async return with completion sentinel, 18s settle grace so Plan B v3 never gets cut off). "
            "Refuses to overwrite an unsent human draft unless force_overwrite_draft=true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tab_id": {
                    "type": "integer",
                    "description": "Target Edge tabId from web_list_workers or web_open_worker.",
                },
                "prompt": {
                    "type": "string",
                    "description": "The prompt / task specification to send to the web worker.",
                },
                "profile": {
                    "type": "string",
                    "enum": ["auto", "gemini_iterative", "aistudio_autonomous"],
                    "default": "auto",
                    "description": "Execution profile. 'auto' picks gemini_iterative for Gemini Web and aistudio_autonomous for AI Studio Build.",
                },
                "inject_instructions": {
                    "type": "string",
                    "enum": ["auto", "always", "never"],
                    "default": "auto",
                    "description": "Whether to inject native MCP SuperAssistant instructions via yw() before the prompt ('auto' injects on fresh empty sessions).",
                },
                "wait_mode": {
                    "type": "string",
                    "enum": ["auto", "sync", "async"],
                    "default": "auto",
                    "description": "'auto' uses sync for gemini_iterative and async for aistudio_autonomous. Use sync to wait for completion in one call.",
                },
                "image_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of local image file paths (max 6 combined with file_paths) to attach natively.",
                },
                "file_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of local file paths (.md, .pdf, .txt, .json, .csv, or images; max 6 combined with image_paths) to upload natively as web attachments.",
                },
                "gemini_tool": {
                    "type": "string",
                    "enum": ["none", "deep_research", "canvas", "image", "video", "music", "search"],
                    "default": "none",
                    "description": "Optional native Gemini Web tool to toggle via the '+' menu before sending (only applies to Gemini tabs: deep_research, canvas, image, video, music, search).",
                },
                "thinking_level": {
                    "type": "string",
                    "enum": ["auto", "default", "plan", "max", "deep_think", "thinking", "pro", "flash", "fast", "neon"],
                    "default": "auto",
                    "description": "Optional generation/reasoning mode to switch before sending. On a brand-new AI Studio Build landing page (/apps), 'auto' automatically enables 'max' mode so new apps start at full power (pass 'default' or 'plan' explicitly to override). On Gemini Web supports 'deep_think'/'thinking'/'pro'/'flash'/'fast'/'neon'.",
                },
                "append_sentinel": {
                    "type": "boolean",
                    "description": "Optional override for appending [[SUPERVISOR_DONE]] / [[SUPERVISOR_BLOCKED]] completion convention (default: true for aistudio_autonomous, false for gemini_iterative).",
                },
                "timeout_sec": {
                    "type": "integer",
                    "minimum": 15,
                    "maximum": 140,
                    "description": "Max wait seconds per slice when wait_mode resolves to sync (default 120, capped at 140s to stay below Antigravity's 180s MCP hard timeout).",
                },
                "force_overwrite_draft": {
                    "type": "boolean",
                    "default": False,
                    "description": "If false (default), refuses to send if the composer already has an unsent human draft.",
                },
                "force_ignore_quota_brake": {
                    "type": "boolean",
                    "default": False,
                    "description": "If false (default), blocks dispatching to Gemini Web when cached 5h usage >= 90% hard brake.",
                },
                "allow_weak_model": {
                    "type": "boolean",
                    "default": False,
                    "description": "If false (default), refuses to dispatch to a Gemini Web tab stuck on Auto/Hydrogen when automatic restore to desired model fails.",
                },
            },
            "required": ["tab_id", "prompt"],
            "additionalProperties": False,
        },
    },
    {
        "name": "web_supervise_worker",
        "description": (
            "Inspect a web worker tab in depth: combines live DOM state (generating/tool_running/waiting_insert/stalled/idle), "
            "Plan B v3 watchdog stats, OOM risk (turnCount & domNodes), recent conversation turns + latest assistant reply, "
            "and correlated WebCodex tool calls from tool-telemetry.jsonl, plus an automated health diagnosis."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tab_id": {
                    "type": "integer",
                    "description": "Target Edge tabId.",
                },
                "recent_turns": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 12,
                    "default": 3,
                    "description": "How many recent turns to return (default 3).",
                },
                "telemetry_minutes": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 120,
                    "default": 10,
                    "description": "Time window in minutes for correlating tool-telemetry.jsonl calls (default 10).",
                },
            },
            "required": ["tab_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "web_wait_until_settled",
        "description": (
            "Actively supervise a worker tab until its full turn / multi-tool autonomous loop settles, "
            "or return early immediately on anomalies (tab offline/OOM, Plan B circuit breaker, "
            "consecutive WebCodex tool error loop, stall alert, or [[SUPERVISOR_BLOCKED]] sentinel). "
            "Respects channel settle grace (5s for Gemini, 18s for AI Studio Build so Plan B v3 never gets cut short)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tab_id": {
                    "type": "integer",
                    "description": "Target Edge tabId.",
                },
                "profile": {
                    "type": "string",
                    "enum": ["auto", "gemini_iterative", "aistudio_autonomous"],
                    "default": "auto",
                },
                "timeout_sec": {
                    "type": "integer",
                    "minimum": 15,
                    "maximum": 140,
                    "description": "Max seconds to wait in this supervision slice (default 120, max 140s to avoid Antigravity 180s MCP timeout; if still running, returns slice_timeout_still_running so you can call again).",
                },
                "poll_sec": {
                    "type": "number",
                    "minimum": 2,
                    "maximum": 30,
                    "default": 5,
                    "description": "Polling interval in seconds (default 5).",
                },
                "settle_grace_sec": {
                    "type": "number",
                    "minimum": 3,
                    "maximum": 60,
                    "description": "Continuous idle seconds required before declaring settled (default 5 for Gemini, 18 for AI Studio Build).",
                },
            },
            "required": ["tab_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "web_intervene",
        "description": (
            "Perform a supervisor intervention on a web worker tab: "
            "'nudge' (send a corrective/follow-up message), "
            "'rescue' (immediately execute stalled tool cards / submit stuck composer / batch-insert un-inserted results), "
            "'stop' (click native Stop generating button), "
            "'reload' (reload an unresponsive/frozen tab), "
            "'reload_extension' (host-only: reload the browser extension service worker; confirm tabs are idle first), "
            "'new_session' (RECOMMENDED for same-project context reset/OOM rotation: on an AI Studio Build project app /apps/<id>, clicks the in-app '+' New chat button to start a clean 0-context chat thread INSIDE the same project app without calling CreateApplet 429; on Gemini Web, navigates in-place to /app. ALWAYS write/update HANDOFF.md BEFORE calling!), "
            "'new_app' (navigate AI Studio Build tab in-place to /apps to create ONE brand-new dedicated App; use ONLY when starting a brand-new project, NOT for context rotation inside an existing project), "
            "'start_research' (on Gemini Deep Research: click the '开始研究 / Start research' button after reviewing the proposed research plan), "
            "'select_model' (choose Gemini 4 Neon/Carbon/Hydrogen for an AI Studio Build tab through the Build settings dialog or the Gemini mode menu), "
            "'set_mode' (host-only, zero-restart: switch global orchestration mode between 'direct' and 'host', bind director_tab_id/worker_tab_id whitelist, and record handoff_path), "
            "'get_mode' (inspect current orchestration mode, caller role, bound tabs, and handoff_path), "
            "'get_gemini_skills' (read canonical Gemini Web native SKILL.md bundles so a fresh Director session can self-load/create missing skills via MCP), "
            "'pool_status' (host-only: inspect ChannelPool slots, active cooldowns, and registered transport adapters), "
            "'register_slot' / 'remove_slot' / 'clear_cooldown' (host-only: manage ChannelPool slots & 429 cooldowns), "
            "'read_full_reply' (host-only: fetch un-truncated latest reply from bridge/extension buffer), "
            "'cdp_status' (host-only: inspect optional Tier-2 read-only CDP observer status), "
            "'token_stats' (host-only: inspect live per-turn/per-tool token consumption & estimated USD ledger), "
            "'switch_clash_node' (host-only: test Clash/Mihomo nodes for AI Studio reachability and switch to the fastest supported node), "
            "'retry_error' (click the inline Retry button on an AI Studio error card), "
            "'dismiss_alert' (clear Plan B-4 idle banner), or "
            "'focus' (bring the Edge tab to foreground for human takeover)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tab_id": {
                    "type": "integer",
                    "description": "Target Edge tabId (optional for mode/pool/cdp actions or reload_extension).",
                },
                "action": {
                    "type": "string",
                    "enum": [
                        "nudge",
                        "rescue",
                        "stop",
                        "reload",
                        "reload_extension",
                        "new_session",
                        "new_app",
                        "start_research",
                        "select_model",
                        "set_mode",
                        "get_mode",
                        "get_gemini_skills",
                        "pool_status",
                        "register_slot",
                        "remove_slot",
                        "clear_cooldown",
                        "read_full_reply",
                        "cdp_status",
                        "token_stats",
                        "quota_status",
                        "switch_clash_node",
                        "retry_error",
                        "dismiss_alert",
                        "focus",
                    ],
                    "description": "Intervention action to perform.",
                },
                "slot_id": {
                    "type": "string",
                    "description": "Host-only for pool actions ('register_slot', 'remove_slot', 'clear_cooldown').",
                },
                "slot_config": {
                    "type": "object",
                    "description": "Host-only for action='register_slot': slot configuration dict (adapter, accountKey, channelMode, tabId/baseUrl/model/apiKeyEnv, priority, enabled).",
                },
                "roles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Host-only for action='register_slot': pool roles to bind (e.g. ['worker'], ['director']).",
                },
                "probe_cdp": {
                    "type": "boolean",
                    "default": False,
                    "description": "Host-only for action='cdp_status': force an immediate loopback CDP target discovery probe.",
                },
                "since_min": {
                    "type": "number",
                    "description": "Host-only for action='token_stats': rolling window in minutes (e.g. 60).",
                },
                "clash_group": {
                    "type": "string",
                    "description": "Host-only for action='switch_clash_node': override Clash Selector group name (auto-detected if omitted).",
                },
                "clash_node": {
                    "type": "string",
                    "description": "Host-only for action='switch_clash_node': switch directly to a specific Clash node name.",
                },
                "prefer_regions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Host-only for action='switch_clash_node': preferred region tags in order (e.g. ['US', 'SG', 'TW', 'JP']).",
                },
                "dry_run": {
                    "type": "boolean",
                    "default": False,
                    "description": "Host-only for action='switch_clash_node': test node latency without switching.",
                },
                "model": {
                    "type": "string",
                    "enum": list(mode_state.VALID_MODELS),
                    "description": "Required when action='select_model': underlying Gemini model to select. Use neon for normal work, hydrogen only for repetitive mechanical work, and carbon for complex code, complex logic, or long-horizon reasoning.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["direct", "host"],
                    "description": "For action='set_mode': global orchestration mode ('direct' = Gemini director + Build worker + host keeper; 'host' = local host director, browser web-supervisor calls hard-blocked).",
                },
                "director_tab_id": {
                    "type": "integer",
                    "description": "Optional for action='set_mode': bind Gemini director tabId into the browser-caller whitelist.",
                },
                "worker_tab_id": {
                    "type": "integer",
                    "description": "Optional for action='set_mode': bind AI Studio Build worker tabId into the browser-caller whitelist.",
                },
                "clear_bound_tabs": {
                    "type": "boolean",
                    "default": False,
                    "description": "Optional for action='set_mode': clear existing bound tab whitelist before applying new IDs.",
                },
                "handoff_path": {
                    "type": "string",
                    "description": "Optional for action='set_mode': project HANDOFF.md path shared across host/direct mode switches.",
                },
                "mission_id": {
                    "type": "string",
                    "description": "Optional for action='set_mode': bind active governance missionId (or '' to clear).",
                },
                "build_quota_exhausted_at": {
                    "type": "string",
                    "description": "Optional for action='set_mode': ISO timestamp when Build quota exhausted (pass '' to clear after 16:00 reset).",
                },
                "message": {
                    "type": "string",
                    "description": "Required when action='nudge': the corrective/follow-up message to inject and send.",
                },
                "force_overwrite_draft": {
                    "type": "boolean",
                    "default": False,
                    "description": "Optional for action='nudge': whether to overwrite an existing unsent draft.",
                },
                "inject_instructions": {
                    "type": "string",
                    "enum": ["auto", "always", "never"],
                    "default": "auto",
                    "description": "Optional for action='nudge': re-inject MCP tool instructions ('auto' re-injects on 0-turn tabs, tool-declaration-loss BLOCKED tabs, or server-compacted sessions).",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "web_open_worker",
        "description": (
            "Open a fresh Gemini Web (https://gemini.google.com/app) or AI Studio Build "
            "(https://aistudio.google.com/apps) tab in Edge (background by default so desktop focus is never stolen). "
            "Useful for parallel multi-channel work or rotating to a clean Build session before OOM."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {
                    "type": "string",
                    "enum": ["aistudio_build", "gemini"],
                    "description": "Which web channel to open.",
                },
                "url": {
                    "type": "string",
                    "description": "Optional explicit URL override (e.g. an existing /apps/<id> or /app/<id> URL).",
                },
                "background": {
                    "type": "boolean",
                    "default": True,
                    "description": "Open in background tab without stealing focus (default true).",
                },
            },
            "required": ["channel"],
            "additionalProperties": False,
        },
    },
    {
        "name": "web_close_worker",
        "description": (
            "Close an Edge worker tab by tab_id. Under the semi-auto safety guardrail, "
            "confirm with the user before closing active/unreviewed tabs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tab_id": {
                    "type": "integer",
                    "description": "Target Edge tabId to close.",
                },
            },
            "required": ["tab_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "web_build_instructions",
        "description": (
            "Read or update Google AI Studio Build's GLOBAL 'System Instructions / Custom instructions' "
            "(Settings gear -> Chat settings -> Custom instructions). "
            "WARNING: This setting is GLOBAL across all AI Studio Build chats and the Settings dialog only exists inside an /apps/<id> page (not on the /apps landing page). "
            "Always use 'set_project' before (or right after entering /apps/<id> on) a new project's heavy Build run "
            "(maintains two clean sections: UNIVERSAL_ENGINEERING_RULES + ACTIVE_PROJECT), and call 'clear_project' "
            "when finishing or switching projects so Project A's rules never leak into Project B."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tab_id": {
                    "type": "integer",
                    "description": "Target AI Studio Build Edge tabId.",
                },
                "action": {
                    "type": "string",
                    "enum": ["get", "set_project", "clear_project", "set_raw", "reset"],
                    "description": (
                        "'get': read current Custom instructions; "
                        "'set_project': write Universal Build Rules + ACTIVE_PROJECT slot and click Save changes; "
                        "'clear_project': remove ACTIVE_PROJECT slot leaving only Universal Build Rules; "
                        "'set_raw': write exact 'instructions' text verbatim; "
                        "'reset': click Reset to empty Custom instructions."
                    ),
                },
                "project_name": {
                    "type": "string",
                    "description": "Required for action='set_project': short name of the active project.",
                },
                "project_instructions": {
                    "type": "string",
                    "description": "Required for action='set_project': project root path, hard red lines, test commands, and active constraints.",
                },
                "mode_preset": {
                    "type": "string",
                    "enum": ["local_webcodex", "cloud_publish_app"],
                    "default": "local_webcodex",
                    "description": "Preset for UNIVERSAL_ENGINEERING_RULES: 'local_webcodex' (default, local repository development via WebCodex) or 'cloud_publish_app' (hosted web app built for one-click Publish & Google Workspace Integrations).",
                },
                "universal_rules": {
                    "type": "string",
                    "description": "Optional explicit override for the UNIVERSAL_ENGINEERING_RULES section (takes precedence over mode_preset).",
                },
                "instructions": {
                    "type": "string",
                    "description": "Required for action='set_raw': full verbatim text to write.",
                },
            },
            "required": ["tab_id", "action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "web_download_media",
        "description": (
            "Extract generated images, videos, audio tracks, or open Canvas code/text from the latest assistant turn "
            "on a Gemini Web or AI Studio tab and save them directly to a local directory."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tab_id": {
                    "type": "integer",
                    "description": "Target Edge tabId.",
                },
                "save_dir": {
                    "type": "string",
                    "description": "Absolute local directory path where extracted media/Canvas files will be saved.",
                },
                "include_canvas": {
                    "type": "boolean",
                    "default": True,
                    "description": "Include open Gemini Canvas panel content if visible (default true).",
                },
                "max_items": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 6,
                    "default": 4,
                    "description": "Maximum number of media/Canvas items to extract (1..6, default 4).",
                },
                "filename_prefix": {
                    "type": "string",
                    "description": "Optional safe filename prefix prepended to saved files.",
                },
            },
            "required": ["tab_id", "save_dir"],
            "additionalProperties": False,
        },
    },
    {
        "name": "web_governance",
        "description": (
            "Unified deterministic plan-contract governance tool. "
            "Browser callers (Director in direct mode) are limited to least-privilege actions: "
            "'get_status', 'claim_done', 'submit_cr', 'rebut_alert'. "
            "Host-only actions (hard-blocked for browser callers): "
            "'init_mission', 'run_probe', 'run_verifier', 'run_check', 'approve_cr', 'render_status', 'kpi_report'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "get_status",
                        "claim_done",
                        "submit_cr",
                        "rebut_alert",
                        "init_mission",
                        "validate_draft",
                        "install_hooks",
                        "governance_anchor",
                        "relock_protected",
                        "run_probe",
                        "run_verifier",
                        "run_check",
                        "approve_cr",
                        "render_status",
                        "kpi_report",
                    ],
                    "description": "Governance action to perform.",
                },
                "mission_id": {
                    "type": "string",
                    "description": "Optional missionId (defaults to bound missionId in supervisor-mode.json).",
                },
                "contract_path": {
                    "type": "string",
                    "description": "Host-only for action='init_mission': local path to mission contract JSON file.",
                },
                "allow_dirty_protected": {
                    "type": "boolean",
                    "default": False,
                    "description": "Host-only for action='init_mission': allow locking dirty git-tracked protected files (logged as exception).",
                },
                "overwrite": {
                    "type": "boolean",
                    "default": False,
                    "description": "Host-only for action='init_mission': overwrite an existing locked mission.",
                },
                "bind_mode_state": {
                    "type": "boolean",
                    "default": True,
                    "description": "Host-only for action='init_mission': bind missionId in supervisor-mode.json (default true).",
                },
                "item_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Item IDs for 'claim_done' or partial 'run_verifier'.",
                },
                "check_id": {
                    "type": "string",
                    "description": "Host-only for action='run_check': acceptanceCheck or hardRedLine ID.",
                },
                "enforce_full_gate": {
                    "type": "boolean",
                    "default": True,
                    "description": "Host-only for action='run_verifier': enforce full milestone gate & clean worktree check.",
                },
                "shadow": {
                    "type": "boolean",
                    "default": False,
                    "description": "Host-only for action='run_probe': record probe without wakeHost.",
                },
                "tier": {
                    "type": "integer",
                    "enum": [1, 2],
                    "description": "For action='submit_cr': 1 (autonomous logged) or 2 (protected/gate change).",
                },
                "target_id": {
                    "type": "string",
                    "description": "For action='submit_cr': item ID, protectedAsset ID, or hardRedLine ID.",
                },
                "change_type": {
                    "type": "string",
                    "description": "For action='submit_cr': e.g. add_expected_paths, add_item, supersede_item, update_budget, reorder_depends, add_acceptance_check, modify_protected_asset.",
                },
                "reason": {
                    "type": "string",
                    "description": "Rationale for 'submit_cr' or 'rebut_alert'.",
                },
                "patch": {
                    "type": "object",
                    "description": "Structured patch payload for 'submit_cr'.",
                },
                "gate_impact": {
                    "type": "string",
                    "enum": ["none", "strengthened", "relaxed"],
                    "default": "none",
                    "description": "For action='submit_cr': impact on acceptance gates.",
                },
                "cr_id": {
                    "type": "string",
                    "description": "Host-only for action='approve_cr': CR identifier (e.g. CR-001).",
                },
                "decision": {
                    "type": "string",
                    "enum": ["approve", "reject"],
                    "description": "Host-only for action='approve_cr': approve or reject.",
                },
                "approval_actor": {
                    "type": "string",
                    "enum": ["host", "user"],
                    "default": "host",
                    "description": "Host-only for action='approve_cr': 'user' is required when approving gate relaxations.",
                },
                "fingerprint": {
                    "type": "string",
                    "description": "For action='rebut_alert': alert fingerprint from reminder.",
                },
                "timebox_min": {
                    "type": "integer",
                    "minimum": 5,
                    "maximum": 45,
                    "default": 20,
                    "description": "For action='rebut_alert': bounded timebox in minutes (5..45).",
                },
                "exit_cond": {
                    "type": "string",
                    "description": "For action='rebut_alert': concrete verifiable exit condition for the timebox.",
                },
                "caller_role": {
                    "type": "string",
                    "enum": ["director", "host"],
                    "default": "director",
                    "description": "Declared logical role for browser governance submissions.",
                },
                "note": {
                    "type": "string",
                    "description": "Optional note for 'claim_done' or 'approve_cr'.",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "web_subagent",
        "description": (
            "Spawn, list, collect full replies from, and close bounded independent Gemini Web sub-agent tabs "
            "(max 2 active sub-agents). Ideal for read-only independent code audits, large codebase/log scouting "
            "to save the Director's main context window, or parallel research. "
            "Model policy: fresh Gemini tabs inherit the browser's last-selected tier, so action='spawn' explicitly "
            "switches the new tab to 'model' ('inherit' = match Director's current model, 'auto' = role default "
            "[auditor->carbon, scout/researcher->neon, mechanic->hydrogen], or explicit 'neon'|'carbon'|'hydrogen')."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["spawn", "list", "collect", "close"],
                    "description": (
                        "'spawn': open a background Gemini Web sub-agent tab, switch its model tier, register it, and dispatch 'prompt' asynchronously; "
                        "'list': inspect active managed sub-agents; "
                        "'collect': read un-truncated reply & status from a managed sub-agent (optionally closing it when settled); "
                        "'close': close a managed sub-agent tab and remove it from registry."
                    ),
                },
                "tab_id": {
                    "type": "integer",
                    "description": "Required for action='collect' or 'close': managed sub-agent tabId returned by 'spawn'.",
                },
                "role": {
                    "type": "string",
                    "enum": ["auditor", "scout", "mechanic", "researcher"],
                    "default": "scout",
                    "description": "For action='spawn': role framing & default model tier (auditor=carbon, scout/researcher=neon, mechanic=hydrogen).",
                },
                "model": {
                    "type": "string",
                    "enum": ["inherit", "auto", "neon", "carbon", "hydrogen"],
                    "default": "auto",
                    "description": "For action='spawn': 'auto' uses role default tier; 'inherit' matches Director's current model; or force 'neon'|'carbon'|'hydrogen'.",
                },
                "purpose": {
                    "type": "string",
                    "description": "Short label describing the sub-agent's job (for list/audit tracking).",
                },
                "prompt": {
                    "type": "string",
                    "description": "Required for action='spawn': concise, self-contained task prompt for the sub-agent.",
                },
                "gemini_tool": {
                    "type": "string",
                    "enum": ["none", "deep_research", "search", "canvas"],
                    "default": "none",
                    "description": "Optional for action='spawn': enable a native Gemini tool on the sub-agent tab.",
                },
                "close_after_collect": {
                    "type": "boolean",
                    "default": False,
                    "description": "For action='collect': if True and sub-agent is settled/idle, automatically close its tab after reading the full reply.",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
]


def _log(msg: str) -> None:
    try:
        base = mode_state.get_base_dir()
        base.mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with (base / "web-supervisor-mcp.log").open("a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def _read_bridge_token() -> str:
    try:
        tok_file = mode_state.get_base_dir() / "supervisor-bridge.token"
        if tok_file.exists():
            return tok_file.read_text(encoding="utf-8", errors="replace").strip()
    except Exception:
        pass
    return ""


def _http_json(method: str, path: str, body: dict[str, Any] | None = None, timeout: float = 30.0) -> dict[str, Any]:
    url = f"{BRIDGE_BASE}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json"}
    tok = _read_bridge_token()
    if tok:
        headers["X-Supervisor-Token"] = tok
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            return parsed if isinstance(parsed, dict) else {"ok": True, "data": parsed}
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                parsed.setdefault("ok", False)
                parsed.setdefault("httpStatus", exc.code)
                return parsed
        except Exception:
            pass
        return {"ok": False, "error": f"bridge_http_{exc.code}", "detail": raw[:400]}
    except urllib.error.URLError as exc:
        return {
            "ok": False,
            "error": "bridge_unreachable",
            "detail": f"Cannot reach {BRIDGE_BASE} ({exc.reason}). Is McpSuperAssistantProxy / server.py running?",
        }
    except Exception as exc:
        return {"ok": False, "error": "bridge_request_error", "detail": str(exc)}


def _rpc(action: str, tab_id: int | None = None, payload: dict[str, Any] | None = None, timeout_sec: float = 25.0) -> dict[str, Any]:
    req_body: dict[str, Any] = {
        "action": action,
        "payload": payload or {},
        "timeoutSec": timeout_sec,
    }
    if tab_id is not None:
        req_body["tabId"] = int(tab_id)
    return _http_json("POST", "/supervisor/rpc", req_body, timeout=timeout_sec + 5.0)


_pool_init_lock = threading.Lock()
_adapter_registry: channel_pool.AdapterRegistry | None = None
_browser_adapter: BrowserExtAdapter | None = None
_api_adapter: OpenAICompatApiAdapter | None = None
_channel_pool_inst: channel_pool.ChannelPool | None = None


def _ensure_transport_stack() -> tuple[BrowserExtAdapter, OpenAICompatApiAdapter, channel_pool.ChannelPool]:
    global _adapter_registry, _browser_adapter, _api_adapter, _channel_pool_inst
    with _pool_init_lock:
        if _browser_adapter is None or _api_adapter is None or _channel_pool_inst is None:
            _adapter_registry = channel_pool.AdapterRegistry()
            _browser_adapter = BrowserExtAdapter(
                rpc_fn=_rpc,
                http_json_fn=_http_json,
                bridge_base=BRIDGE_BASE,
                cdp_manager=get_default_cdp_manager(),
            )
            _api_adapter = OpenAICompatApiAdapter()
            try:
                persisted_slots = mode_state.load_mode_state().get("pool", {}).get("slots") or {}
                for sid, scfg in persisted_slots.items():
                    if isinstance(scfg, dict) and scfg.get("adapter") == "openai_compat_api":
                        _api_adapter.configure_slot(str(sid), scfg)
            except Exception:
                pass
            _adapter_registry.register(_browser_adapter)
            _adapter_registry.register(_api_adapter)
            _channel_pool_inst = channel_pool.ChannelPool(_adapter_registry)
        return _browser_adapter, _api_adapter, _channel_pool_inst


def _get_browser_adapter() -> BrowserExtAdapter:
    return _ensure_transport_stack()[0]


def _get_channel_pool() -> channel_pool.ChannelPool:
    return _ensure_transport_stack()[2]


def _enrich_network_signals(tab_id: int, inspect_data: dict[str, Any]) -> dict[str, Any]:
    """Attach Tier-1 (NetworkStreamTap/bridge) and optional Tier-2 (CDP) protocol signals."""
    if not isinstance(inspect_data, dict):
        return inspect_data
    try:
        return _get_browser_adapter().enrich_with_network_signals(tab_id, inspect_data)
    except Exception:
        return inspect_data


def _parse_iso_ts(raw_ts: Any) -> float | None:
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return None
    s = raw_ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def _read_telemetry_summary(minutes: int = 10) -> dict[str, Any]:
    telem_file = mode_state.get_base_dir() / "tool-telemetry.jsonl"
    if not telem_file.exists():
        return {
            "available": False,
            "windowMinutes": minutes,
            "totalCalls": 0,
            "okCalls": 0,
            "errorCalls": 0,
            "consecutiveTailErrors": 0,
            "recentCalls": [],
        }

    cutoff = time.time() - max(1, minutes) * 60.0
    rows: list[dict[str, Any]] = []
    try:
        size = telem_file.stat().st_size
        read_bytes = min(size, 512 * 1024)
        with telem_file.open("rb") as fh:
            if size > read_bytes:
                fh.seek(size - read_bytes)
            chunk = fh.read().decode("utf-8", errors="replace")
        lines = chunk.splitlines()
        if size > read_bytes and lines:
            lines = lines[1:]
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts_val = _parse_iso_ts(obj.get("ts"))
            if ts_val is not None and ts_val >= cutoff:
                obj["_ts_epoch"] = ts_val
                rows.append(obj)
    except Exception as exc:
        return {"available": False, "error": str(exc), "totalCalls": 0, "recentCalls": []}

    ok_calls = sum(1 for r in rows if r.get("status") == "ok")
    err_calls = len(rows) - ok_calls
    consec_err = 0
    for r in reversed(rows):
        if r.get("status") != "ok":
            consec_err += 1
        else:
            break

    last_age = None
    if rows and rows[-1].get("_ts_epoch"):
        last_age = round(max(0.0, time.time() - float(rows[-1]["_ts_epoch"])), 1)

    recent = []
    for r in rows[-6:]:
        item: dict[str, Any] = {
            "ts": r.get("ts"),
            "tool": r.get("tool"),
            "status": r.get("status"),
            "duration_ms": r.get("duration_ms"),
        }
        if r.get("status") != "ok":
            item["error"] = str(r.get("error_summary") or r.get("error") or r.get("err_msg") or "")[:240]
        if r.get("target_paths"):
            item["target_paths"] = r.get("target_paths")[:3]
        recent.append(item)

    return {
        "available": True,
        "windowMinutes": minutes,
        "totalCalls": len(rows),
        "okCalls": ok_calls,
        "errorCalls": err_calls,
        "consecutiveTailErrors": consec_err,
        "lastToolCallAgeSec": last_age,
        "recentCalls": recent,
    }


QUOTA_LIMIT_PHRASES = (
    "quota exceeded",
    "rate limit",
    "usage limit",
    "reached your limit",
    "limit reached",
    "daily limit",
    "too many requests",
    "resource exhausted",
    "每日限额",
    "关联 api 密钥",
    "配额已用完",
    "额度已用完",
    "额度不足",
    "达到使用上限",
    "已达上限",
    "超出配额",
    "请求过于频繁",
)


def _looks_like_quota_exhausted(inspect_data: dict[str, Any]) -> bool:
    sentinel = inspect_data.get("sentinel")
    if sentinel == "DONE":
        return False
    reason = str(inspect_data.get("sentinelReason") or "").lower()
    if sentinel == "BLOCKED" and any(p in reason for p in QUOTA_LIMIT_PHRASES):
        return True
    tail = str(inspect_data.get("lastReplyTail") or "").strip()
    total_len = int(inspect_data.get("lastReplyLen") or len(tail))
    # Only classify reply text as quota exhaustion when the reply is a short error notice (avoids false positives on code/docs discussing rate limits)
    if not tail or total_len > 360:
        return False
    low = tail.lower()
    return any(p in low for p in QUOTA_LIMIT_PHRASES)


CONTEXT_TOKEN_LIMIT = int((os.environ.get("WEB_SUPERVISOR_CONTEXT_LIMIT") or "400000").strip() or "400000")
LONG_CONTEXT_SOFT_THRESHOLD = 200_000
ROTATE_NOW_THRESHOLD = 350_000
_SUPERVISE_LONG_POLL_DEFAULT_SEC = 85
_SUPERVISE_LONG_POLL_MAX_SEC = 95
_SUPERVISE_LONG_POLL_STEP_SEC = 6.0
_busy_streak_lock = threading.Lock()
_BROWSER_SUPERVISE_BUSY_STREAK: dict[int, dict[str, Any]] = {}
_token_lock = threading.Lock()
_CONTEXT_TOKEN_CACHE: dict[tuple[int, str, str], tuple[int, str]] = {}
_TIKTOKEN_ENC: Any = None
_TIKTOKEN_CHECKED = False


def _attach_cost_tier(inspect_data: dict[str, Any]) -> None:
    """Annotate inspect snapshot with Gemini 4 LongContext cost tier (200K soft warn / 350K rotate)."""
    tok = int(inspect_data.get("contextTokens") or 0)
    if tok >= min(ROTATE_NOW_THRESHOLD, CONTEXT_TOKEN_LIMIT):
        inspect_data["costTier"] = "rotate_now(>=350K)"
        inspect_data["costAdvisory"] = (
            "Context is near the 400K hard cap (high OOM & cache-miss risk). "
            "Finish the current atomic step, update HANDOFF.md, and rotate via new_session."
        )
    elif tok >= LONG_CONTEXT_SOFT_THRESHOLD:
        inspect_data["costTier"] = "long_context_2x(200K-350K)"
        inspect_data["costAdvisory"] = (
            "Past 200K LongContext threshold (higher per-turn compute/cache-miss cost). "
            "Do NOT rotate mid-edit; finish the current milestone cleanly, then update HANDOFF.md + new_session at the milestone boundary."
        )
    else:
        inspect_data["costTier"] = "optimal(<200K)"
        inspect_data.pop("costAdvisory", None)


def _telemetry_age_lt(telemetry: dict[str, Any], max_age_sec: float) -> bool:
    """Safely check lastToolCallAgeSec < max_age_sec without treating 0.0 as falsy."""
    age = telemetry.get("lastToolCallAgeSec")
    if age is None or isinstance(age, bool):
        return False
    try:
        return float(age) < max_age_sec
    except (TypeError, ValueError):
        return False


def _require_positive_tab_id(args: dict[str, Any]) -> int | None:
    return mode_state.parse_opt_tab_id(args.get("tab_id"))


def _list_available_mission_contracts() -> list[str]:
    missions_dir = _THIS_DIR.parent / "config" / "missions"
    if not missions_dir.is_dir():
        return []
    out: list[str] = []
    for p in sorted(missions_dir.glob("*.contract.json")):
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
            mid = str(obj.get("missionId") or "").strip()
            if mid:
                out.append(mid)
        except Exception:
            continue
    return out


def _build_orchestration_summary(mstate: dict[str, Any], caller: str) -> dict[str, Any]:
    mid = str(mstate.get("missionId") or "").strip()
    summary: dict[str, Any] = {
        "mode": mstate["mode"],
        "caller": caller,
        "boundTabs": mstate["boundTabs"],
        "halfBound": mode_state.is_half_bound(mstate),
        "handoffPath": mstate["handoffPath"],
        "missionId": mid,
        "governanceActive": bool(mid),
        "buildQuotaExhaustedAt": mstate["buildQuotaExhaustedAt"],
        "buildDailyResetReady": mode_state.has_passed_next_daily_reset(mstate["buildQuotaExhaustedAt"]),
        "corrupted": bool(mstate.get("corrupted", False)),
    }
    if not mid:
        avail = _list_available_mission_contracts()
        if avail:
            summary["availableMissionContracts"] = avail
    return summary


def _count_tokens_text(text: str) -> tuple[int | None, str]:
    """Count exact tokens via free Google countTokens API (if GEMINI_API_KEY set) or local tiktoken o200k_base.

    Never falls back to rough character-division heuristics.
    """
    global _TIKTOKEN_ENC, _TIKTOKEN_CHECKED
    if not text:
        return (0, "empty")

    api_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    if api_key:
        model = (os.environ.get("WEB_SUPERVISOR_COUNT_MODEL") or "gemini-2.5-flash").strip()
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:countTokens"
        payload = json.dumps({"contents": [{"parts": [{"text": text}]}]}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": api_key,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            total = data.get("totalTokens")
            if isinstance(total, (int, float)) and int(total) >= 0:
                return (int(total), "gemini_count_tokens_api")
        except Exception:
            pass

    with _token_lock:
        if not _TIKTOKEN_CHECKED:
            try:
                import tiktoken  # type: ignore

                _TIKTOKEN_ENC = tiktoken.get_encoding("o200k_base")
            except Exception:
                _TIKTOKEN_ENC = None
            finally:
                _TIKTOKEN_CHECKED = True
        enc = _TIKTOKEN_ENC

    if enc is not None:
        try:
            return (len(enc.encode(text, disallowed_special=())), "local_tiktoken_o200k")
        except Exception:
            pass

    return (None, "tokenizer_unavailable")


def _reconcile_selected_model(inspect_data: dict[str, Any]) -> None:
    """Prefer a fresher UI-selected model when RPC history is stale or hasn't refreshed yet."""
    ui_model = str(inspect_data.get("uiSelectedModel") or "").strip()
    rpc_model = str(inspect_data.get("contextModel") or "").strip()
    ui_ts = int(inspect_data.get("uiSelectedModelTs") or 0)
    rpc_ts = int(inspect_data.get("contextTokenTs") or 0)
    rpc_stale = bool(inspect_data.get("contextRpcStale"))
    if ui_model and (not rpc_model or rpc_stale or (ui_ts > 0 and ui_ts >= rpc_ts)):
        if rpc_model and rpc_model != ui_model:
            inspect_data["contextRpcModelRaw"] = rpc_model
        inspect_data["contextModel"] = ui_model
        inspect_data["contextModelSource"] = "ui_selected_model"
    elif rpc_model:
        inspect_data.setdefault("contextModelSource", "aistudio_server_rpc")
    else:
        dom_lbl = str(inspect_data.get("liveDomModelLabel") or "").strip()
        if dom_lbl:
            inspect_data["contextModel"] = dom_lbl
            inspect_data["contextModelSource"] = "live_dom_label"


def _apply_counted_tokens(
    inspect_data: dict[str, Any],
    tok: int,
    src: str,
    rpc_val: int | None,
    rpc_stale: bool,
) -> None:
    """Single source of truth for merging local/API token counts with (possibly stale) RPC counts."""
    if rpc_val is not None:
        if rpc_stale or (tok > int(rpc_val * 1.35) and (tok - rpc_val) >= 12000):
            inspect_data["contextRpcStale"] = True
            inspect_data["contextRpcRawTokens"] = rpc_val
            inspect_data["contextTokens"] = max(tok, rpc_val)
            inspect_data["contextTokenSource"] = f"{src}_rpc_stale_fallback"
        else:
            inspect_data["contextTokens"] = rpc_val
            inspect_data["contextTokenSource"] = "aistudio_server_rpc"
    else:
        inspect_data["contextTokens"] = tok
        inspect_data["contextTokenSource"] = src
    inspect_data["contextHighRisk"] = int(inspect_data["contextTokens"]) >= CONTEXT_TOKEN_LIMIT


def _enrich_context_tokens(
    tab_id: int,
    inspect_data: dict[str, Any],
    *,
    fetch_if_missing: bool = True,
) -> dict[str, Any]:
    """Attach exact contextTokens/contextHighRisk onto an inspect snapshot with stale-RPC fallback."""
    if not isinstance(inspect_data, dict) or not inspect_data.get("ok"):
        return inspect_data

    inspect_data["contextLimitTokens"] = CONTEXT_TOKEN_LIMIT
    text_hash = str(inspect_data.get("contextTextHash") or "")
    text_chars = int(inspect_data.get("contextTextChars") or 0)
    url = str(inspect_data.get("url") or "")
    rpc_stale = bool(inspect_data.get("contextRpcStale"))

    rpc_val: int | None = None
    if inspect_data.get("contextTokenSource") == "aistudio_server_rpc":
        val = inspect_data.get("contextTokens")
        if isinstance(val, (int, float)) and int(val) > 0:
            rpc_val = int(val)
            rpc_ts_raw = inspect_data.get("contextTokenTs")
            rpc_ts_sec = float(rpc_ts_raw) / 1000.0 if isinstance(rpc_ts_raw, (int, float)) and rpc_ts_raw > 1e11 else float(rpc_ts_raw or 0.0)
            net_sig = parse_network_signal(inspect_data.get("network"))
            latest_stream_ts = max(net_sig.stream_completed_at, net_sig.last_chunk_at)
            turn_cnt = int(inspect_data.get("turnCount") or 0)
            # DBG-02: Distinguish confirmed server-side auto-compaction (fresh History RPC right after
            # live stream while DOM retains full uncompacted history) from genuinely stale RPC.
            fresh_server_compaction = (
                not rpc_stale
                and rpc_ts_sec > 1e9
                and latest_stream_ts > 1e9
                and rpc_ts_sec >= (latest_stream_ts - 15.0)
                and turn_cnt >= 12
                and text_chars >= max(48000, rpc_val * 8)
            )
            if fresh_server_compaction:
                inspect_data["serverCompacted"] = True
                inspect_data["contextRpcStale"] = False
                inspect_data["contextRpcRawTokens"] = rpc_val
                inspect_data["contextTokens"] = rpc_val
                inspect_data["contextTokenSource"] = "aistudio_server_rpc_compacted"
                inspect_data["contextHighRisk"] = rpc_val >= CONTEXT_TOKEN_LIMIT
                _attach_cost_tier(inspect_data)
                _reconcile_selected_model(inspect_data)
                inspect_data.pop("contextText", None)
                return inspect_data
            # Detect stale RPC token counts:
            # 1) DOM text grew well past cached RPC count (1 token ~= 3-4 chars, safe floor 4.2 chars/tok)
            if not rpc_stale and text_chars >= 48000 and rpc_val < int(text_chars / 4.2):
                rpc_stale = True
                inspect_data["contextRpcStale"] = True
            # 2) Live generation stream completed strictly AFTER contextTokenTs
            if not rpc_stale and rpc_ts_sec > 0 and latest_stream_ts > (rpc_ts_sec + 15.0):
                rpc_stale = True
                inspect_data["contextRpcStale"] = True
            if not rpc_stale:
                inspect_data["contextTokens"] = rpc_val
                inspect_data["contextHighRisk"] = rpc_val >= CONTEXT_TOKEN_LIMIT
                _attach_cost_tier(inspect_data)
                _reconcile_selected_model(inspect_data)
                inspect_data.pop("contextText", None)
                return inspect_data

    if text_chars <= 0 or not text_hash:
        if rpc_val is not None:
            inspect_data["contextTokens"] = rpc_val
            inspect_data["contextHighRisk"] = rpc_val >= CONTEXT_TOKEN_LIMIT
        else:
            inspect_data["contextTokens"] = 0
            inspect_data["contextTokenSource"] = "empty"
            inspect_data["contextHighRisk"] = False
        _attach_cost_tier(inspect_data)
        _reconcile_selected_model(inspect_data)
        inspect_data.pop("contextText", None)
        return inspect_data

    cache_key = (int(tab_id), url, text_hash)
    with _token_lock:
        cached = _CONTEXT_TOKEN_CACHE.get(cache_key)
    if cached is not None:
        tok, src = cached
        _apply_counted_tokens(inspect_data, tok, src, rpc_val, rpc_stale)
        _attach_cost_tier(inspect_data)
        _reconcile_selected_model(inspect_data)
        inspect_data.pop("contextText", None)
        return inspect_data

    if not fetch_if_missing:
        if rpc_val is not None:
            inspect_data["contextTokens"] = rpc_val
            inspect_data["contextHighRisk"] = rpc_val >= CONTEXT_TOKEN_LIMIT
        _attach_cost_tier(inspect_data)
        _reconcile_selected_model(inspect_data)
        inspect_data.pop("contextText", None)
        return inspect_data

    raw_text = inspect_data.get("contextText")
    if not isinstance(raw_text, str):
        full = _rpc("inspect", tab_id=tab_id, payload={"summaryOnly": True, "includeContextText": True}, timeout_sec=15.0)
        if isinstance(full, dict) and full.get("ok") and isinstance(full.get("contextText"), str):
            raw_text = full["contextText"]
        else:
            raw_text = ""

    if raw_text:
        tok, src = _count_tokens_text(raw_text)
        if tok is not None:
            with _token_lock:
                if len(_CONTEXT_TOKEN_CACHE) >= 64 and cache_key not in _CONTEXT_TOKEN_CACHE:
                    _CONTEXT_TOKEN_CACHE.pop(next(iter(_CONTEXT_TOKEN_CACHE)), None)
                _CONTEXT_TOKEN_CACHE[cache_key] = (tok, src)
            _apply_counted_tokens(inspect_data, tok, src, rpc_val, rpc_stale)
        else:
            if rpc_val is not None:
                inspect_data["contextTokens"] = rpc_val
                inspect_data["contextHighRisk"] = rpc_val >= CONTEXT_TOKEN_LIMIT
            else:
                inspect_data["contextTokenSource"] = src
                inspect_data["contextHighRisk"] = False
    elif rpc_val is not None:
        inspect_data["contextTokens"] = rpc_val
        inspect_data["contextHighRisk"] = rpc_val >= CONTEXT_TOKEN_LIMIT

    _attach_cost_tier(inspect_data)
    _reconcile_selected_model(inspect_data)
    inspect_data.pop("contextText", None)
    return inspect_data


def _evaluate_network_liveness(
    net: Any,
    state: str,
    now_ts: float,
    *,
    inspect_data: dict[str, Any] | None = None,
) -> tuple[bool, bool]:
    """Single source of truth for reconciling protocol stream liveness with DOM state.

    Returns (net_actively_streaming, net_completed_ui_lag).
    """
    sig = parse_network_signal(net)
    if sig.source == "none":
        if (
            state == "generating"
            and isinstance(inspect_data, dict)
            and str(inspect_data.get("channelMode") or "") == "gemini"
            and int(inspect_data.get("runningExecCards") or 0) == 0
            and int(inspect_data.get("pendingExecCards") or 0) == 0
            and int(inspect_data.get("lastReplyLen") or 0) > 0
        ):
            wd0 = inspect_data.get("watchdog") if isinstance(inspect_data.get("watchdog"), dict) else {}
            idle0 = int(wd0.get("idleMs") or 0) if wd0.get("idleMs") is not None else 0
            if idle0 >= 90000:
                return False, True
        return False, False
    net_actively_streaming = (
        sig.phase == "streaming"
        and sig.last_chunk_at > 0
        and (now_ts - sig.last_chunk_at) < 30.0
    )
    net_completed_ui_lag = (
        state == "generating"
        and sig.phase == "completed"
        and sig.stream_completed_at > 0
        and (now_ts - sig.stream_completed_at) >= 15.0
    )
    if net_completed_ui_lag and isinstance(inspect_data, dict):
        sentinel = inspect_data.get("sentinel")
        if sentinel not in ("DONE", "BLOCKED"):
            wd = inspect_data.get("watchdog") if isinstance(inspect_data.get("watchdog"), dict) else {}
            stop_vis = bool(inspect_data.get("stopVisible"))
            has_wd_idle = "idleMs" in wd and wd.get("idleMs") is not None
            idle_ms = int(wd.get("idleMs") or 0) if has_wd_idle else 999_999
            last_act_raw = wd.get("lastActivityAt")
            last_act_sec = (
                float(last_act_raw) / 1000.0
                if isinstance(last_act_raw, (int, float)) and last_act_raw > 1e11
                else float(last_act_raw or 0.0)
            )
            if (last_act_sec > 0 and last_act_sec > sig.stream_completed_at + 0.5) or (
                stop_vis and idle_ms < 15000
            ):
                net_completed_ui_lag = False
    return net_actively_streaming, net_completed_ui_lag


def _is_effective_active(inspect_data: dict[str, Any], *, now_ts: float | None = None) -> bool:
    """Reconcile DOM active state with protocol-level NetworkSignal (single source of truth)."""
    if not isinstance(inspect_data, dict) or not (inspect_data.get("ok") or inspect_data.get("responsive")):
        return False
    cur = now_ts if now_ts is not None else time.time()
    state = str(inspect_data.get("state") or "idle")
    net_streaming, net_ui_lag = _evaluate_network_liveness(
        inspect_data.get("network"), state, cur, inspect_data=inspect_data
    )
    if net_streaming:
        return True
    if net_ui_lag:
        return False
    return state in ACTIVE_WORKER_STATES or bool(inspect_data.get("busy"))


_TOOL_LOSS_SUBJECT_RE = re.compile(
    r"(?:webcodex|web-supervisor|mcp|superassistant|tool\s+declarations?|tools?|工具声明|工具)",
    re.IGNORECASE,
)
_TOOL_LOSS_PREDICATE_RE = re.compile(
    r"(?:auto-?compaction|compaction\s+resume|stripped|not\s+available|unavailable|missing|lost|re-?inject|unmounted|not\s+mounted|no\s+executable\s+tool|未挂载|未提供|没有注入|缺失|丢失|剥离|不可用)",
    re.IGNORECASE,
)
_GENUINE_BLOCKER_EXCLUSION_RE = re.compile(
    r"(?:g-holdout|neg_fpr|api[_-]?key|password|credential|permission\s+denied|merge\s+conflict|quota\s+exhausted|human\s+decision)",
    re.IGNORECASE,
)


def is_tool_declaration_loss_block(inspect_data: dict[str, Any]) -> bool:
    """Return True when a tab halted with BLOCKED specifically due to stripped/missing MCP tool declarations (e.g. post-compaction)."""
    if not isinstance(inspect_data, dict):
        return False
    if inspect_data.get("mcpConnected") is False:
        return False
    sentinel = str(inspect_data.get("sentinel") or "")
    reason = str(inspect_data.get("sentinelReason") or "")
    tail = str(inspect_data.get("lastReplyTail") or inspect_data.get("lastAssistantReply") or "")
    if sentinel != "BLOCKED" and "[[SUPERVISOR_BLOCKED" not in tail:
        return False
    combined = f"{reason} {tail}"
    if _GENUINE_BLOCKER_EXCLUSION_RE.search(combined):
        return False
    return bool(_TOOL_LOSS_SUBJECT_RE.search(combined) and _TOOL_LOSS_PREDICATE_RE.search(combined))


def has_server_compaction_drift(inspect_data: dict[str, Any]) -> bool:
    """Return True when server prompt tokens compressed far below retained DOM text (>=2x token gap after 12+ turns)."""
    if not isinstance(inspect_data, dict):
        return False
    if bool(inspect_data.get("serverCompacted")):
        return True
    turn_count = int(inspect_data.get("turnCount") or 0)
    if turn_count < 12 or not bool(inspect_data.get("contextRpcStale")):
        return False
    rpc_raw = int(inspect_data.get("contextRpcRawTokens") or 0)
    text_chars = int(inspect_data.get("contextTextChars") or 0)
    return rpc_raw > 0 and text_chars >= (rpc_raw * 8)


_STRONG_GEMINI_MODEL_RE = re.compile(r"(?:carbon|neon|pro|thinking|代码和复杂工作|更深入的分析)", re.IGNORECASE)
_AUTO_OR_WEAK_GEMINI_MODEL_RE = re.compile(
    r"(?:^|[^a-z])(?:auto|fast|flash|hydrogen|lite)(?:[^a-z]|$)|自动|日常帮助|快速|轻量",
    re.IGNORECASE,
)

GEMINI_QUOTA_SOFT_BRAKE_PCT = 80
GEMINI_QUOTA_HARD_BRAKE_PCT = 90
GEMINI_QUOTA_CACHE_TTL_SEC = 1200.0
GEMINI_CARBON_ROTATE_TOKENS = 120_000
GEMINI_CARBON_ROTATE_PRUNED_PANELS = 20


def _get_gemini_quota_state_path() -> Path:
    return mode_state.get_base_dir() / "gemini-quota-state.json"


def load_gemini_quota_state(
    path: Path | None = None,
    *,
    now_ts: float | None = None,
    ttl_sec: float = GEMINI_QUOTA_CACHE_TTL_SEC,
) -> dict[str, Any]:
    """Load latest parsed Gemini usage-page quota state and compute 80% soft / 90% hard brake status."""
    target = path or _get_gemini_quota_state_path()
    now = time.time() if now_ts is None else float(now_ts)
    base: dict[str, Any] = {
        "available": False,
        "fresh": False,
        "fiveHourPct": None,
        "weeklyPct": None,
        "fiveHourResetText": "",
        "weeklyResetText": "",
        "capturedAt": 0.0,
        "ageSec": None,
        "brakeState": "unknown",
        "softBrakePct": GEMINI_QUOTA_SOFT_BRAKE_PCT,
        "hardBrakePct": GEMINI_QUOTA_HARD_BRAKE_PCT,
    }
    if not target.is_file():
        return base
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return base
    except Exception:
        return base
    cap = float(raw.get("capturedAt") or 0.0)
    age = max(0.0, now - cap) if cap > 0 else None
    fresh = bool(age is not None and age <= float(ttl_sec))
    p5 = raw.get("fiveHourPct")
    pw = raw.get("weeklyPct")
    p5_val = int(p5) if isinstance(p5, (int, float)) and not isinstance(p5, bool) and 0 <= p5 <= 100 else None
    pw_val = int(pw) if isinstance(pw, (int, float)) and not isinstance(pw, bool) and 0 <= pw <= 100 else None
    brake = "unknown"
    if fresh and p5_val is not None:
        if p5_val >= GEMINI_QUOTA_HARD_BRAKE_PCT:
            brake = "hard_90"
        elif p5_val >= GEMINI_QUOTA_SOFT_BRAKE_PCT:
            brake = "soft_80"
        else:
            brake = "ok"
    elif fresh and pw_val is not None and pw_val >= 95:
        brake = "hard_90"
    base.update(
        {
            "available": p5_val is not None or pw_val is not None,
            "fresh": fresh,
            "fiveHourPct": p5_val,
            "weeklyPct": pw_val,
            "fiveHourResetText": str(raw.get("fiveHourResetText") or "").strip(),
            "weeklyResetText": str(raw.get("weeklyResetText") or "").strip(),
            "url": str(raw.get("url") or "").strip(),
            "capturedAt": cap,
            "ageSec": round(age, 1) if age is not None else None,
            "brakeState": brake,
        }
    )
    return base


def save_gemini_quota_state(quota_obj: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    target = path or _get_gemini_quota_state_path()
    rec = dict(quota_obj)
    if not rec.get("capturedAt"):
        rec["capturedAt"] = time.time()
    try:
        mode_state.atomic_write_text(target, json.dumps(rec, ensure_ascii=False, indent=2))
    except Exception:
        pass
    return load_gemini_quota_state(target, now_ts=float(rec["capturedAt"]))


def evaluate_gemini_session_weight(snap: dict[str, Any]) -> dict[str, Any]:
    """Estimate real Gemini Web context accounting for DOM virtualization & Watchdog panel pruning."""
    if not isinstance(snap, dict):
        return {}
    ch = str(snap.get("channelMode") or "").lower()
    site = str(snap.get("site") or "").lower()
    if ch != "gemini" and site != "gemini":
        return {}
    wd = snap.get("watchdog") if isinstance(snap.get("watchdog"), dict) else {}
    pruned_raw = snap.get("prunedPanels") if isinstance(snap.get("prunedPanels"), int) else wd.get("prunedPanels")
    pruned = int(pruned_raw) if isinstance(pruned_raw, int) and not isinstance(pruned_raw, bool) and pruned_raw > 0 else 0
    dom_chars = int(snap.get("contextTextChars") or 0) if isinstance(snap.get("contextTextChars"), (int, float)) else 0
    dom_tok = int(snap.get("contextTokens") or 0) if isinstance(snap.get("contextTokens"), (int, float)) else 0
    est_chars = dom_chars + pruned * 2500
    est_true_tok = max(dom_tok, int(round(est_chars / 3.5))) if est_chars > 0 else dom_tok
    reasons: list[str] = []
    if est_true_tok >= GEMINI_CARBON_ROTATE_TOKENS:
        reasons.append(f"est_true_context={est_true_tok}>={GEMINI_CARBON_ROTATE_TOKENS}")
    if pruned >= GEMINI_CARBON_ROTATE_PRUNED_PANELS:
        reasons.append(f"prunedPanels={pruned}>={GEMINI_CARBON_ROTATE_PRUNED_PANELS}(virtualized_history_risk)")
    return {
        "prunedPanels": pruned,
        "estimatedTrueContextTokens": est_true_tok,
        "geminiRotationRecommended": bool(reasons),
        "geminiRotationReason": "; ".join(reasons),
    }


def is_auto_or_weak_gemini_model(inspect_data: dict[str, Any]) -> bool:
    """Return True when a Gemini Web tab is currently sitting on Auto/Fast/自动 instead of Carbon/Neon/Pro."""
    if not isinstance(inspect_data, dict):
        return False
    ch = str(inspect_data.get("channelMode") or "").lower()
    site = str(inspect_data.get("site") or "").lower()
    if ch != "gemini" and site != "gemini":
        return False
    lbl = str(inspect_data.get("liveDomModelLabel") or inspect_data.get("contextModel") or "").strip()
    if not lbl:
        return False
    if _STRONG_GEMINI_MODEL_RE.search(lbl):
        return False
    return bool(_AUTO_OR_WEAK_GEMINI_MODEL_RE.search(lbl))


def is_quota_currently_blocking(inspect_data: dict[str, Any]) -> bool:
    """Return True only when an active HTTP 429 or quota banner is blocking the tab right now."""
    if not isinstance(inspect_data, dict):
        return False
    net = parse_network_signal(inspect_data.get("network"))
    if net.http_status == 429 or bool(net.quota_kind):
        return True
    if str(inspect_data.get("state") or "") == "quota_exhausted" or bool(inspect_data.get("quotaExhausted")):
        return True
    return False


def _get_auto_relay_state_path() -> Path:
    return mode_state.get_base_dir() / "auto-relay-state.json"


def load_shared_automation_state(path: Path | None = None) -> dict[str, Any]:
    target = path or _get_auto_relay_state_path()
    if not target.is_file():
        return {"tabs": {}, "relays": {}, "modelRestores": {}}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw.setdefault("tabs", {})
            raw.setdefault("relays", {})
            raw.setdefault("modelRestores", {})
            return raw
    except Exception:
        pass
    return {"tabs": {}, "relays": {}, "modelRestores": {}}


def save_shared_automation_state(state: dict[str, Any], path: Path | None = None) -> None:
    target = path or _get_auto_relay_state_path()
    try:
        mode_state.atomic_write_text(target, json.dumps(state, ensure_ascii=False, indent=2))
    except Exception:
        pass


def attempt_auto_restore_gemini_model(
    tab_id: int,
    snap: dict[str, Any],
    *,
    target_model: str = "carbon",
    tracker: dict[str, Any] | None = None,
    now_ts: float | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    """DBG-15: Automatically switch a Gemini tab off '自动/Auto' back to target_model (default 'carbon') once quota is available."""
    wanted = str(target_model or "carbon").strip().lower()
    if wanted not in mode_state.VALID_MODELS:
        wanted = "carbon"
    if not isinstance(snap, dict) or not snap.get("ok"):
        return {"attempted": False, "restored": False, "reason": "snap_not_ok"}
    if not is_auto_or_weak_gemini_model(snap):
        return {"attempted": False, "restored": True, "reason": "already_strong_model", "current": snap.get("liveDomModelLabel") or snap.get("contextModel")}
    if is_quota_currently_blocking(snap):
        return {"attempted": False, "restored": False, "reason": "quota_still_blocking"}
    now = time.time() if now_ts is None else float(now_ts)
    if _is_effective_active(snap, now_ts=now):
        return {"attempted": False, "restored": False, "reason": "tab_currently_active"}
    if int(snap.get("composerDraftLen") or 0) > 0:
        return {"attempted": False, "restored": False, "reason": "composer_has_draft"}

    state_obj = tracker if isinstance(tracker, dict) else load_shared_automation_state()
    m_map = state_obj.setdefault("modelRestores", {})
    entry = m_map.setdefault(str(int(tab_id)), {"timestamps": [], "lastFailTs": 0.0})
    if float(entry.get("lastFailTs") or 0.0) > 0 and (now - float(entry["lastFailTs"])) < 300.0:
        return {"attempted": False, "restored": False, "reason": "cooldown_after_recent_failure"}
    recent = [float(t) for t in entry.get("timestamps", []) if (now - float(t)) < 1800.0]
    entry["timestamps"] = recent
    if len(recent) >= 3:
        return {"attempted": False, "restored": False, "reason": "rate_limit_3_in_30m"}

    try:
        res = _rpc(
            "intervene",
            tab_id=int(tab_id),
            payload={"interveneAction": "select_model", "model": wanted},
            timeout_sec=45.0,
        )
    except Exception as exc:
        res = {"ok": False, "error": str(exc)}

    recent.append(now)
    entry["timestamps"] = recent
    ok = bool(isinstance(res, dict) and res.get("ok"))
    if not ok:
        entry["lastFailTs"] = now
    else:
        entry["lastFailTs"] = 0.0
    if persist and tracker is None:
        with mode_state.advisory_file_lock(_get_auto_relay_state_path()):
            disk_st = load_shared_automation_state()
            disk_st.setdefault("modelRestores", {})[str(int(tab_id))] = entry
            save_shared_automation_state(disk_st)
    return {
        "attempted": True,
        "restored": ok,
        "targetModel": wanted,
        "before": res.get("before") if isinstance(res, dict) else "",
        "after": res.get("after") if isinstance(res, dict) else "",
        "error": None if ok else (res.get("error") if isinstance(res, dict) else str(res)),
    }


def build_worker_to_director_relay_prompt(worker_tab_id: int, w_snap: dict[str, Any]) -> str:
    """Compose a compact, actionable callback prompt notifying Gemini Director of Build Worker DONE/BLOCKED."""
    w_turn = int(w_snap.get("turnCount") or 0)
    w_sent = str(w_snap.get("sentinel") or "DONE")
    w_reason = str(w_snap.get("sentinelReason") or "").strip()
    w_ctx = w_snap.get("contextTokens")
    w_src = str(w_snap.get("contextTokenSource") or "")
    w_oom = str(w_snap.get("oomRisk") or "low")
    tail = str(w_snap.get("lastAssistantReply") or w_snap.get("lastReplyTail") or "").strip()[-1200:]
    rot_note = ""
    if bool(w_snap.get("contextHighRisk")) or w_oom == "high":
        rot_note = (
            f"\n[ROTATION ADVISORY] Build session is heavy (turn={w_turn}, contextTokens={w_ctx} [{w_src}], oomRisk={w_oom}). "
            "After verifying disk outputs, ensure HANDOFF.md is updated and rotate Build via web_intervene(action='new_session') before dispatching the next heavy wave."
        )
    header = (
        f"[AUTO-RELAY FROM BUILD WORKER tab={worker_tab_id} turn={w_turn} sentinel={w_sent}]"
        + (f" reason={w_reason}" if w_reason else "")
    )
    return (
        f"{header}{rot_note}\n"
        f"Build Worker latest reply tail:\n{tail}\n\n"
        "Please verify the worker's outputs/checkpoints via webcodex.* / web_supervise_worker and continue orchestrating the next step."
    )



def maybe_resident_auto_heal_and_relay(
    enriched_workers: list[dict[str, Any]],
    mstate: dict[str, Any],
    *,
    now_ts: float | None = None,
    state_path: Path | None = None,
) -> list[dict[str, Any]]:
    """DBG-01 & DBG-03 Resident Fallback: Execute compaction tool re-injection & Worker->Director relay
    directly inside host web_list_workers / web_supervise_worker even when watch_worker.py is not running.

    Shares auto-relay-state.json with watch_worker.py so actions are strictly deduplicated across processes.
    Never touches Gemini UI when Worker has no new terminal DONE/BLOCKED sentinel.
    """
    actions: list[dict[str, Any]] = []
    if str(mstate.get("mode") or "") != "direct":
        return actions
    bt = mstate.get("boundTabs") if isinstance(mstate.get("boundTabs"), dict) else {}
    d_tid = mode_state.parse_opt_tab_id(bt.get("directorTabId"))
    w_tid = mode_state.parse_opt_tab_id(bt.get("workerTabId"))
    if not w_tid:
        return actions
    by_id = {int(w["tabId"]): w for w in enriched_workers if isinstance(w, dict) and isinstance(w.get("tabId"), int)}
    w_snap = by_id.get(int(w_tid))
    if not isinstance(w_snap, dict) or not w_snap.get("ok"):
        return actions
    now = time.time() if now_ts is None else float(now_ts)
    if _is_effective_active(w_snap, now_ts=now):
        return actions
    w_turn = int(w_snap.get("turnCount") or 0)
    w_sent = str(w_snap.get("sentinel") or "")
    if w_turn <= 0 or w_sent not in ("DONE", "BLOCKED"):
        return actions

    target_file = state_path or _get_auto_relay_state_path()

    # Path A (DBG-03): Worker hit post-compaction tool-declaration-loss BLOCKED -> auto-reinject webcodex.* tools
    if w_sent == "BLOCKED" and is_tool_declaration_loss_block(w_snap):
        with mode_state.advisory_file_lock(target_file):
            st = load_shared_automation_state(target_file)
            tentry = st.setdefault("tabs", {}).setdefault(str(int(w_tid)), {"timestamps": [], "last_turn": None, "last_ts": 0.0})
            recent = [float(t) for t in tentry.get("timestamps", []) if (now - float(t)) < 900.0]
            tentry["timestamps"] = recent
            if tentry.get("last_turn") == w_turn or len(recent) >= 2:
                return actions
            prompt = (
                "MCP tool declarations (webcodex.*) have been automatically re-injected after server-side context compaction. "
                "Verify your latest disk checkpoint and resume autonomously from where you paused without redoing completed steps."
                + SENTINEL_INSTRUCTION
            )
            try:
                disp = _rpc(
                    "dispatch",
                    tab_id=int(w_tid),
                    payload={"prompt": prompt, "injectInstructions": "always", "autoSubmit": True, "forceOverwriteDraft": False},
                    timeout_sec=28.0,
                )
            except Exception as exc:
                disp = {"ok": False, "error": str(exc)}
            if isinstance(disp, dict) and disp.get("ok") and disp.get("submitted"):
                recent.append(now)
                tentry["timestamps"] = recent
                tentry["last_turn"] = w_turn
                tentry["last_ts"] = now
                save_shared_automation_state(st, target_file)
                actions.append({"kind": "resident_compaction_reinject", "tabId": int(w_tid), "turnCount": w_turn, "ok": True})
        return actions

    # Path B (DBG-01): Worker finished DONE or hit genuine non-tool BLOCKED -> auto-relay to idle Director
    if not d_tid:
        return actions
    d_snap = by_id.get(int(d_tid))
    if not isinstance(d_snap, dict) or not d_snap.get("ok"):
        return actions
    if _is_effective_active(d_snap, now_ts=now):
        return actions
    if str(d_snap.get("sentinel") or "") == "DONE" or is_quota_currently_blocking(d_snap) or bool(d_snap.get("modelDowngraded")):
        return actions
    if int(d_snap.get("composerDraftLen") or 0) > 0:
        return actions
    q_state = load_gemini_quota_state(now_ts=now)
    if q_state.get("brakeState") in ("soft_80", "hard_90"):
        return actions
    if is_auto_or_weak_gemini_model(d_snap):
        dm_cfg = ((mstate.get("desiredModels") or {}).get(str(int(d_tid)))) or ((mstate.get("desiredModels") or {}).get("director")) or "carbon"
        rest_res = attempt_auto_restore_gemini_model(int(d_tid), d_snap, target_model=str(dm_cfg), now_ts=now, persist=True)
        if not rest_res.get("restored"):
            return actions

    pair_key = f"{int(w_tid)}->{int(d_tid)}"
    sig = f"{int(w_tid)}:{w_turn}:{w_sent}"
    with mode_state.advisory_file_lock(target_file):
        st = load_shared_automation_state(target_file)
        entry = st.setdefault("relays", {}).setdefault(pair_key, {"lastSig": "", "timestamps": []})
        recent_r = [float(t) for t in entry.get("timestamps", []) if (now - float(t)) < 900.0]
        entry["timestamps"] = recent_r
        if entry.get("lastSig") == sig or len(recent_r) >= 4:
            return actions
        inj = "always" if (int(d_snap.get("turnCount") or 0) == 0 or is_tool_declaration_loss_block(d_snap) or has_server_compaction_drift(d_snap)) else "never"
        relay_prompt = build_worker_to_director_relay_prompt(int(w_tid), w_snap)
        try:
            disp = _rpc(
                "dispatch",
                tab_id=int(d_tid),
                payload={"prompt": relay_prompt, "injectInstructions": inj, "autoSubmit": True, "forceOverwriteDraft": False},
                timeout_sec=28.0,
            )
        except Exception as exc:
            disp = {"ok": False, "error": str(exc)}
        if isinstance(disp, dict) and disp.get("ok") and disp.get("submitted"):
            recent_r.append(now)
            entry["timestamps"] = recent_r
            entry["lastSig"] = sig
            save_shared_automation_state(st, target_file)
            actions.append({"kind": "resident_worker_to_director_relay", "workerTabId": int(w_tid), "directorTabId": int(d_tid), "turnCount": w_turn, "sentinel": w_sent, "ok": True})
    return actions


def _classify_health(
    inspect_data: dict[str, Any],
    telemetry: dict[str, Any],
    *,
    peer_active_in_direct: bool = False,
    now_ts: float | None = None,
) -> tuple[str, str]:
    net = parse_network_signal(inspect_data.get("network"))
    cdp_info = inspect_data.get("cdp") if isinstance(inspect_data.get("cdp"), dict) else {}
    if net.crashed or cdp_info.get("crashed"):
        return ("offline_or_crashed", "CDP reported Inspector.targetCrashed; reload tab or open a fresh worker.")
    if not inspect_data.get("ok"):
        return ("offline_or_crashed", "Tab unresponsive or crashed; consider web_intervene(action='reload') or web_open_worker.")
    if inspect_data.get("mcpConnected") is False:
        return ("mcp_proxy_disconnected", "Extension lost connection to localhost:3006 MCP proxy; check McpSuperAssistantProxy.")

    state = str(inspect_data.get("state") or "idle")
    wd = inspect_data.get("watchdog") if isinstance(inspect_data.get("watchdog"), dict) else {}
    idle_ms = int(wd.get("idleMs") or 0)
    last_event = str(wd.get("lastEvent") or "")
    consec_fmt = int(wd.get("consecutiveFormatNudges") or 0)
    consec_err = int(telemetry.get("consecutiveTailErrors") or 0)
    oom_risk = str(inspect_data.get("oomRisk") or "low")
    ctx_tokens = inspect_data.get("contextTokens")
    ctx_limit = int(inspect_data.get("contextLimitTokens") or CONTEXT_TOKEN_LIMIT)
    ctx_src = str(inspect_data.get("contextTokenSource") or "")
    ctx_high = bool(inspect_data.get("contextHighRisk")) or (
        isinstance(ctx_tokens, (int, float)) and int(ctx_tokens) >= ctx_limit
    )
    sentinel = inspect_data.get("sentinel")
    last_turn_role = str(inspect_data.get("lastTurnRole") or "")
    if not last_turn_role:
        turns = inspect_data.get("recentTurns")
        if isinstance(turns, list) and turns and isinstance(turns[-1], dict):
            last_turn_role = str(turns[-1].get("role") or "")

    # Region-block restriction (e.g. "您所在的地区目前不支持 AI Studio 小程序" / /docs/available-regions)
    # Never override an actively generating/tool_running stream from a historical earlier-turn error card.
    if state == "region_blocked" or (
        inspect_data.get("regionBlocked")
        and not inspect_data.get("busy")
        and state not in ("generating", "tool_running")
    ):
        rmsg = str(inspect_data.get("regionMessage") or "").strip()
        suffix = f" ({rmsg})" if rmsg else ""
        return (
            "region_blocked",
            f"AI Studio / Gemini region restriction detected{suffix}. "
            "Switch Clash node via web_intervene(action='switch_clash_node') to a US/SG/TW/JP node, "
            "then call web_intervene(action='retry_error') or reload the tab.",
        )

    # Silent Gemini model downgrade detection (e.g. Carbon/Pro silently forced down to Gemini Auto/Fast when quota exhausted)
    if inspect_data.get("modelDowngraded") and str(inspect_data.get("channelMode") or "") == "gemini":
        dom_lbl = str(inspect_data.get("liveDomModelLabel") or "Auto").strip()
        return (
            "quota_exhausted",
            f"Gemini Web silently downgraded to weak tier '{dom_lbl}' (likely quota exhaustion). "
            "Do NOT trust degraded replies; pause Gemini decisions until quota resets and re-select Carbon/Pro.",
        )

    # Protocol-grade 429 / quota signal takes priority over delayed DOM cards.
    protocol_quota = net.http_status == 429 or bool(net.quota_kind)
    if inspect_data.get("quotaExhausted") or state == "quota_exhausted" or protocol_quota:
        mode = str(inspect_data.get("channelMode") or "")
        qmsg = str(inspect_data.get("quotaMessage") or net.quota_detail or net.error_message or "").strip()
        src_tag = f" [via {net.source} HTTP {net.http_status}]" if protocol_quota and net.http_status else ""
        suffix = f" ({qmsg}){src_tag}" if qmsg else src_tag
        if mode == "gemini":
            return (
                "quota_exhausted",
                f"Gemini Web quota/rate-limit detected{suffix}. If AI Studio Build is also exhausted, HARD STOP, save ORCHESTRATOR_MISSION.md, and report to human (NEVER code locally).",
            )
        return (
            "quota_exhausted",
            f"AI Studio Build daily quota exhausted{suffix}. Fail over remaining work to Gemini Web; if BOTH pools are exhausted, HARD STOP, save ORCHESTRATOR_MISSION.md, and report to human (NEVER code locally).",
        )
    if inspect_data.get("envVarRequired") or state == "env_var_required":
        env_vars = inspect_data.get("envVarNames") if isinstance(inspect_data.get("envVarNames"), list) else []
        var_desc = ", ".join(str(v) for v in env_vars) if env_vars else "unspecified variable"
        return (
            "env_var_required",
            f"AI Studio Build paused waiting for environment variable(s): {var_desc}. Ask the human user to fill the Secret value and click Apply in AI Studio.",
        )
    if state == "circuit_breaker" or consec_fmt >= 2:
        return ("circuit_breaker_tripped", "Plan B-5 format correction hit 2-nudge circuit breaker; use web_intervene(action='nudge') with clear JSONL guidance.")

    # Protocol-level stream liveness reconciles DOM render lag cleanly (shared single source of truth).
    cur_ts = now_ts if now_ts is not None else time.time()
    net_actively_streaming, net_completed_ui_lag = _evaluate_network_liveness(
        net, state, cur_ts, inspect_data=inspect_data
    )
    if (state in ("generating", "tool_running") and not net_completed_ui_lag) or net_actively_streaming:
        if ctx_high and isinstance(ctx_tokens, (int, float)):
            return (
                "working_context_200k_warning",
                f"Worker is active, but context reached {int(ctx_tokens):,} / {ctx_limit:,} tokens ({ctx_src}). After this turn finishes, write/update HANDOFF.md and call web_intervene(action='new_session') to rotate.",
            )
        if oom_risk == "high":
            return ("working_oom_warning", "Worker is active, but AI Studio Build turn/DOM count is high; plan a HANDOFF.md rotation after this run.")
        return ("working", "Worker is actively generating or executing a WebCodex tool.")
    if state in ("waiting_insert", "plan_b_recovering"):
        if idle_ms >= 20000:
            return ("needs_rescue", f"Worker has pending cards/results for {round(idle_ms/1000,1)}s; call web_intervene(action='rescue').")
        return ("working_plan_b_pending", "Tool cards/results pending auto-execution or Plan B v3 rescue.")
    if state == "stalled" and sentinel != "DONE":
        if peer_active_in_direct:
            return (
                "waiting_for_peer",
                "Direct-mode peer is waiting while the other bound tab is actively executing; no intervention needed.",
            )
        turn_count = int(inspect_data.get("turnCount") or 0)
        if turn_count == 0 and last_event in ("new-chat", "init", ""):
            return ("healthy_idle", "Fresh 0-turn worker is idle and ready for its first task (ignoring empty-session stall banner).")
        return ("stalled", "Plan B-4 5-minute idle alert triggered; inspect lastAssistantReply and nudge or stop.")
    if state == "idle" and last_turn_role == "user" and idle_ms >= 35000 and not sentinel:
        return (
            "stalled_after_submit",
            f"Last turn is an unanswered user/tool-result message and worker has been idle for {round(idle_ms/1000,1)}s "
            f"(lastEvent={last_event or 'unknown'}); page likely dropped generation silently. "
            "Call web_intervene(action='nudge', message='上一个工具结果已提交，请继续推进。') to resume.",
        )
    explicit_zero_turn = ("turnCount" in inspect_data and int(inspect_data.get("turnCount") or 0) == 0)
    if not peer_active_in_direct and not explicit_zero_turn and consec_err >= 3 and _telemetry_age_lt(telemetry, 300.0):
        return ("error_loop", f"{consec_err} consecutive WebCodex tool errors in recent telemetry; inspect errors and send a Debug nudge.")
    if sentinel == "BLOCKED":
        reason = inspect_data.get("sentinelReason") or "unspecified"
        if is_tool_declaration_loss_block(inspect_data):
            return (
                "blocked_sentinel",
                f"Worker reported MCP tool-declaration loss after context compaction ({reason}); "
                "re-inject MCP instructions via web_dispatch_task(..., inject_instructions='always') or let watch_worker auto-heal.",
            )
        return ("blocked_sentinel", f"Worker explicitly reported BLOCKED ({reason}); review and decide next action with user.")
    if _looks_like_quota_exhausted(inspect_data):
        mode = str(inspect_data.get("channelMode") or "")
        if mode == "gemini":
            return (
                "quota_exhausted",
                "Gemini Web quota/rate-limit detected. If AI Studio Build is also exhausted, HARD STOP, save ORCHESTRATOR_MISSION.md, and report to human (NEVER code locally).",
            )
        return (
            "quota_exhausted",
            "AI Studio Build quota/rate-limit detected. Fail over remaining work to Gemini Web; if BOTH pools are exhausted, HARD STOP, save ORCHESTRATOR_MISSION.md, and report to human (NEVER code locally).",
        )
    if sentinel == "DONE":
        if ctx_high and isinstance(ctx_tokens, (int, float)):
            return (
                "done_context_200k_warning",
                f"Worker reported [[SUPERVISOR_DONE]] and context reached {int(ctx_tokens):,} / {ctx_limit:,} tokens ({ctx_src}). Verify outputs, write/update HANDOFF.md, and call web_intervene(action='new_session') before the next wave.",
            )
        if oom_risk == "high":
            return ("done_oom_warning", "Worker reported [[SUPERVISOR_DONE]]. Verify outputs and write HANDOFF.md + call web_intervene(action='new_session') next.")
        return ("done_sentinel", "Worker reported [[SUPERVISOR_DONE]]; ready for Antigravity verification and Debug check.")
    if ctx_high and isinstance(ctx_tokens, (int, float)):
        return (
            "context_limit_200k",
            f"Context reached {int(ctx_tokens):,} / {ctx_limit:,} tokens ({ctx_src}) — rotate now to prevent long-context attention drift: write/update HANDOFF.md FIRST, then call web_intervene(action='new_session') (in-app '+' on AI Studio Build / fresh chat on Gemini Web).",
        )
    if oom_risk == "high":
        return ("oom_high_risk", "AI Studio Build session is heavy (turnCount>=85 or DOM>=45k); write HANDOFF.md and call web_intervene(action='new_session') to open a fresh in-app chat thread.")
    if peer_active_in_direct:
        return (
            "waiting_for_peer",
            "Direct-mode director is idle while the peer worker tab is actively executing; keep watching.",
        )
    return ("healthy_idle", "Worker is idle and ready for next prompt or review.")


def _resolve_profile(requested: str, channel_mode: str) -> str:
    if requested in ("gemini_iterative", "aistudio_autonomous"):
        return requested
    if channel_mode == "gemini":
        return "gemini_iterative"
    return "aistudio_autonomous"


EXT_MIME_MAP = {
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".log": "text/plain",
    ".json": "application/json",
    ".jsonl": "application/json",
    ".csv": "text/csv",
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".gif": "image/gif",
}


def _load_attachments(file_paths: list[str]) -> tuple[list[dict[str, str]], list[str]]:
    encoded: list[dict[str, str]] = []
    errors: list[str] = []
    seen: set[str] = set()
    total_raw_bytes = 0
    max_total_raw = 24 * 1024 * 1024
    for raw_path in file_paths:
        if len(encoded) >= 6:
            errors.append(f"max_6_attachments_reached_skipped: {raw_path}")
            continue
        p = Path(str(raw_path)).expanduser()
        key = str(p).lower()
        if key in seen:
            continue
        seen.add(key)
        if not p.is_file():
            errors.append(f"file_not_found: {raw_path}")
            continue
        try:
            data = p.read_bytes()
            if len(data) > 20 * 1024 * 1024:
                errors.append(f"file_too_large(>20MB): {raw_path}")
                continue
            if total_raw_bytes + len(data) > max_total_raw:
                errors.append(f"total_attachments_exceed_24MB_skipped: {raw_path}")
                continue
            total_raw_bytes += len(data)
            ext = p.suffix.lower()
            mime = EXT_MIME_MAP.get(ext) or mimetypes.guess_type(str(p))[0] or "application/octet-stream"
            encoded.append(
                {
                    "fileName": p.name,
                    "mimeType": mime,
                    "dataBase64": base64.b64encode(data).decode("ascii"),
                }
            )
        except Exception as exc:
            errors.append(f"read_error({raw_path}): {exc}")
    return encoded, errors


def _opt_int(d: dict[str, Any] | None, key: str) -> int:
    if not isinstance(d, dict):
        return -1
    val = d.get(key)
    if val is None or isinstance(val, bool):
        return -1
    try:
        return int(val)
    except (TypeError, ValueError):
        return -1


def _wait_loop(
    tab_id: int,
    profile: str,
    timeout_sec: int,
    poll_sec: float,
    settle_grace_sec: float,
    baseline: dict[str, Any] | None = None,
) -> dict[str, Any]:
    timeout_sec = max(15, min(MAX_SLICE_TIMEOUT_SEC, int(timeout_sec)))
    t0 = time.time()
    saw_activity = False
    idle_since: float | None = None
    unresponsive_streak = 0
    base_turns = _opt_int(baseline, "beforeTurnCount")
    base_results = _opt_int(baseline, "beforeResultCount")
    base_reply_len = _opt_int(baseline, "beforeReplyLen")
    last_snap: dict[str, Any] = {}
    polls = 0

    while True:
        polls += 1
        elapsed = time.time() - t0
        snap = _rpc("inspect", tab_id=tab_id, payload={"recentTurns": 3}, timeout_sec=15.0)
        if snap.get("ok"):
            snap = _enrich_network_signals(tab_id, snap)
        last_snap = snap

        if not snap.get("ok"):
            unresponsive_streak += 1
            if unresponsive_streak >= 2 or elapsed >= timeout_sec:
                telem = _read_telemetry_summary(10)
                diag, rec = _classify_health(snap, telem)
                return {
                    "ok": False,
                    "settled": False,
                    "reason": "tab_unresponsive_or_offline",
                    "elapsedSec": round(elapsed, 1),
                    "polls": polls,
                    "diagnosis": diag,
                    "recommendedAction": rec,
                    "inspect": snap,
                    "telemetry": telem,
                }
            time.sleep(min(poll_sec, max(1.0, timeout_sec - elapsed)))
            continue

        unresponsive_streak = 0
        state = str(snap.get("state") or "idle")
        cur_turns = int(snap.get("turnCount") or 0)
        cur_results = int(snap.get("toolResultCount") or 0)
        cur_reply_len = int(snap.get("lastReplyLen") or 0)

        active_now = _is_effective_active(snap)
        changed_from_base = (
            (base_turns >= 0 and cur_turns > base_turns)
            or (base_results >= 0 and cur_results > base_results)
            or (base_reply_len >= 0 and cur_reply_len != base_reply_len)
        )
        if active_now or changed_from_base:
            saw_activity = True

        # Check immediate anomaly exits via unified _classify_health (covers needs_rescue, quota_exhausted, mcp_proxy_disconnected, circuit_breaker, stalled, CDP crash)
        wd = snap.get("watchdog") if isinstance(snap.get("watchdog"), dict) else {}
        telem_live = _read_telemetry_summary(10)
        diag_live, rec_live = _classify_health(snap, telem_live)
        if diag_live == "quota_exhausted":
            try:
                _sync_build_quota_marker(snap, diag_live, mode_state.load_mode_state())
            except Exception:
                pass
        if diag_live in ("circuit_breaker_tripped", "stalled", "stalled_after_submit", "needs_rescue", "quota_exhausted", "mcp_proxy_disconnected", "env_var_required", "offline_or_crashed"):
            return {
                "ok": True,
                "settled": False,
                "anomaly": True,
                "reason": diag_live,
                "elapsedSec": round(elapsed, 1),
                "polls": polls,
                "profile": profile,
                "diagnosis": diag_live,
                "recommendedAction": rec_live,
                "inspect": snap,
                "telemetry": telem_live,
            }

        if active_now:
            idle_since = None
        else:
            if idle_since is None:
                idle_since = time.time()
            idle_dur = time.time() - idle_since
            sentinel = snap.get("sentinel")
            min_grace = min(settle_grace_sec, 4.0) if (saw_activity and sentinel in ("DONE", "BLOCKED")) else settle_grace_sec
            if (saw_activity or elapsed >= 15.0) and idle_dur >= min_grace:
                snap = _enrich_context_tokens(tab_id, snap, fetch_if_missing=True)
                telem = _read_telemetry_summary(15)
                diag, rec = _classify_health(snap, telem)
                return {
                    "ok": True,
                    "settled": True,
                    "anomaly": diag in ("blocked_sentinel", "error_loop", "mcp_proxy_disconnected", "quota_exhausted", "env_var_required", "stalled_after_submit"),
                    "reason": f"settled_{sentinel.lower()}" if sentinel else "settled_idle",
                    "elapsedSec": round(elapsed, 1),
                    "polls": polls,
                    "profile": profile,
                    "diagnosis": diag,
                    "recommendedAction": rec,
                    "sentinel": sentinel,
                    "sentinelReason": snap.get("sentinelReason") or "",
                    "lastAssistantReply": snap.get("lastAssistantReply") or "",
                    "turnCount": cur_turns,
                    "oomRisk": snap.get("oomRisk"),
                    "contextTokens": snap.get("contextTokens"),
                    "contextTokenSource": snap.get("contextTokenSource"),
                    "contextHighRisk": bool(snap.get("contextHighRisk")),
                    "watchdog": wd,
                    "telemetry": telem,
                }

        if polls % 3 == 0 and elapsed >= 25.0:
            if int(telem_live.get("consecutiveTailErrors") or 0) >= 4 and _telemetry_age_lt(telem_live, 120.0):
                return {
                    "ok": True,
                    "settled": False,
                    "anomaly": True,
                    "reason": "telemetry_error_loop",
                    "elapsedSec": round(elapsed, 1),
                    "polls": polls,
                    "profile": profile,
                    "diagnosis": diag_live,
                    "recommendedAction": rec_live,
                    "inspect": snap,
                    "telemetry": telem_live,
                }

        if elapsed >= timeout_sec:
            snap = _enrich_context_tokens(tab_id, snap, fetch_if_missing=True)
            telem = _read_telemetry_summary(15)
            diag, rec = _classify_health(snap, telem)
            return {
                "ok": True,
                "settled": False,
                "anomaly": False,
                "reason": "slice_timeout_still_running" if active_now else "slice_timeout",
                "continueHint": "Worker has not settled within this supervision slice. Call web_wait_until_settled again to continue monitoring.",
                "elapsedSec": round(elapsed, 1),
                "polls": polls,
                "profile": profile,
                "diagnosis": diag,
                "recommendedAction": rec,
                "inspect": last_snap,
                "telemetry": telem,
            }

        time.sleep(min(poll_sec, max(0.5, timeout_sec - (time.time() - t0))))


ACTIVE_WORKER_STATES = frozenset({"generating", "tool_running", "waiting_insert", "plan_b_recovering"})


def _is_director_waiting_for_active_peer(
    tab_id: int,
    item: dict[str, Any],
    peers: list[dict[str, Any]],
    mstate: dict[str, Any],
) -> bool:
    """Return True when in direct mode, this tab is the Gemini director (idle/stalled with no pending cards)
    and the peer AI Studio Build worker is actively executing."""
    if mstate.get("mode") != "direct":
        return False
    if int(item.get("pendingExecCards") or 0) > 0 or int(item.get("pendingInsertButtons") or 0) > 0:
        return False
    if item.get("busy"):
        return False
    bt = mstate.get("boundTabs") if isinstance(mstate.get("boundTabs"), dict) else {}
    dir_tid = bt.get("directorTabId")
    wrk_tid = bt.get("workerTabId")
    is_director = (dir_tid is not None and int(tab_id) == int(dir_tid)) or (
        dir_tid is None and str(item.get("channelMode") or "") == "gemini"
    )
    if not is_director:
        return False
    for p in peers:
        if not isinstance(p, dict) or not p.get("responsive", p.get("ok", False)):
            continue
        ptid = p.get("tabId")
        if ptid is not None and int(ptid) == int(tab_id):
            continue
        if wrk_tid is not None and ptid is not None and int(ptid) != int(wrk_tid):
            continue
        if wrk_tid is None and not str(p.get("channelMode") or "").startswith("aistudio"):
            continue
        if _is_effective_active(p):
            return True
    return False


def _sync_build_quota_marker(item: dict[str, Any], diag: str, mstate: dict[str, Any]) -> dict[str, Any]:
    """Automatically track Build quota exhaustion timestamp and protocol-grade pool cooldowns.
    Avoids redundant disk writes when an identical active cooldown is already persisted.
    Returns the (possibly updated) mode state dictionary."""
    from transport.quota_policy import CooldownState

    tab_id = mode_state.parse_opt_tab_id(item.get("tabId"))
    resolved_sid = mode_state.resolve_slot_id_for_tab(mstate, tab_id) if tab_id else ""
    slot_key = str(item.get("slotId") or resolved_sid or str(item.get("channelMode") or "unknown"))
    eff_slots = mode_state.get_effective_pool(mstate).get("slots") or {}
    acct_key = str((eff_slots.get(slot_key) or {}).get("accountKey") or "").strip()
    acct_cd_key = f"account:{acct_key}" if acct_key else ""
    if diag == "quota_exhausted":
        try:
            net = parse_network_signal(item.get("network"))
            existing_cds = (mstate.get("pool") or {}).get("cooldowns") or {}
            prev_cd = CooldownState.from_dict(existing_cds.get(slot_key)) or (
                CooldownState.from_dict(existing_cds.get(acct_cd_key)) if acct_cd_key else None
            )
            cd = classify_quota_cooldown(
                http_status=net.http_status or 429,
                message=str(item.get("quotaMessage") or net.quota_detail or net.error_message or "daily limit"),
                quota_kind_hint=net.quota_kind,
                retry_after_sec=net.retry_after_sec,
                request_size_bytes=net.request_size_bytes,
                previous=prev_cd,
            )
            if cd is not None:
                target_cd_key = acct_cd_key if (cd.global_scope and acct_cd_key) else slot_key
                prev_target_cd = CooldownState.from_dict(existing_cds.get(target_cd_key))
                unchanged = (
                    prev_target_cd is not None
                    and prev_target_cd.active()
                    and prev_target_cd.kind == cd.kind
                    and prev_target_cd.until == cd.until
                    and prev_target_cd.rejected_size_bytes == cd.rejected_size_bytes
                )
                if not unchanged:
                    mstate = mode_state.set_slot_cooldown(target_cd_key, cd.to_dict(), updated_by="auto_quota_detector")
        except Exception:
            pass
    elif diag in ("working", "done_sentinel", "done_oom_warning", "done_context_200k_warning"):
        try:
            existing_cds = (mstate.get("pool") or {}).get("cooldowns") or {}
            if slot_key in existing_cds:
                mstate = mode_state.clear_slot_cooldown(slot_key, updated_by="auto_quota_recovered")
            if acct_cd_key and acct_cd_key in existing_cds:
                mstate = mode_state.clear_slot_cooldown(acct_cd_key, updated_by="auto_quota_recovered")
        except Exception:
            pass

    ch = str(item.get("channelMode") or "")
    if not ch.startswith("aistudio"):
        return mstate
    try:
        cur_mark = str(mstate.get("buildQuotaExhaustedAt") or "").strip()
        if diag == "quota_exhausted" and not cur_mark:
            return mode_state.update_mode_state(
                build_quota_exhausted_at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                updated_by="auto_quota_detector",
            )
        if diag in ("working", "done_sentinel", "done_oom_warning", "done_context_200k_warning") and cur_mark:
            if mode_state.has_passed_next_daily_reset(cur_mark):
                return mode_state.update_mode_state(build_quota_exhausted_at="", updated_by="auto_quota_reset")
    except Exception:
        pass
    return mstate


def _handle_tool_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    caller = mode_state.get_caller_role()
    mstate = mode_state.load_mode_state()
    perm = mode_state.check_caller_permission(name, args, caller=caller, state=mstate)
    if not perm.get("allowed"):
        return {"ok": False, **perm}

    if name == "web_list_workers":
        bound_ids = mode_state.get_bound_tab_ids(mstate)
        if caller == "browser" and not bound_ids:
            return {
                "ok": True,
                "boundTabsMissing": True,
                "hint": "尚未绑定直连工作标签页白名单，网页端暂不可查看标签页列表；请让本地宿主先执行 set_mode 绑定工位。",
                "orchestrationMode": _build_orchestration_summary(mstate, caller),
                "workerCount": 0,
                "workers": [],
                "recentTelemetry": _read_telemetry_summary(10),
            }
        res = _rpc("list_workers", timeout_sec=15.0)
        if not res.get("ok"):
            return res
        telem = _read_telemetry_summary(10)
        workers = res.get("workers") if isinstance(res.get("workers"), list) else []
        visible_workers = [
            w for w in workers
            if isinstance(w, dict) and (caller != "browser" or w.get("tabId") in bound_ids)
        ]
        enriched = []
        for w in visible_workers:
            item = dict(w)
            if item.get("responsive") and isinstance(item.get("tabId"), int):
                item = _enrich_network_signals(item["tabId"], item)
                item = _enrich_context_tokens(item["tabId"], item, fetch_if_missing=True)
            peer_active = (
                _is_director_waiting_for_active_peer(int(item["tabId"]), item, visible_workers, mstate)
                if item.get("responsive") and isinstance(item.get("tabId"), int)
                else False
            )
            diag, rec = (
                _classify_health(item, telem, peer_active_in_direct=peer_active)
                if item.get("responsive")
                else ("offline_or_crashed", "Tab unresponsive; reload or open fresh tab.")
            )
            mstate = _sync_build_quota_marker(item, diag, mstate)
            ch_hint = str(item.get("channelMode") or ("gemini" if str(item.get("site") or "").lower() == "gemini" else ""))
            item["recommendedProfile"] = _resolve_profile("auto", ch_hint)
            item["diagnosis"] = diag
            item["recommendedAction"] = rec
            gem_weight = evaluate_gemini_session_weight(item)
            if gem_weight:
                item.update(gem_weight)
            enriched.append(item)
        out_list: dict[str, Any] = {
            "ok": True,
            "orchestrationMode": _build_orchestration_summary(mstate, caller),
            "workerCount": len(enriched),
            "workers": enriched,
            "recentTelemetry": telem,
        }
        g_quota = load_gemini_quota_state()
        if g_quota.get("available"):
            out_list["geminiQuota"] = g_quota
        if (
            caller == "host"
            and args.get("auto_heal", True) is not False
            and os.environ.get("WEB_SUPERVISOR_DISABLE_AUTO_HEAL", "") != "1"
        ):
            auto_acts = maybe_resident_auto_heal_and_relay(enriched, mstate)
            if auto_acts:
                out_list["autoActions"] = auto_acts
        # Detect stale boundTabs (closed/replaced tabs) so hosts get an immediate rebind hint (0 extra RPCs)
        live_ids = {int(w["tabId"]) for w in workers if isinstance(w, dict) and isinstance(w.get("tabId"), int)}
        bt = mstate.get("boundTabs") if isinstance(mstate.get("boundTabs"), dict) else {}
        stale_bound: dict[str, int] = {}
        for role_key in ("directorTabId", "workerTabId"):
            bid = mode_state.parse_opt_tab_id(bt.get(role_key))
            if bid is not None and bid not in live_ids:
                stale_bound[role_key] = bid
        if stale_bound:
            out_list["orchestrationMode"]["staleBoundTabs"] = stale_bound
            if caller != "browser":
                live_gemini = [int(w["tabId"]) for w in enriched if str(w.get("site") or "").lower() == "gemini" and isinstance(w.get("tabId"), int)]
                live_build = [int(w["tabId"]) for w in enriched if str(w.get("site") or "").lower() == "ai studio" and isinstance(w.get("tabId"), int)]
                out_list["orchestrationMode"]["rebindHint"] = (
                    f"Bound tab(s) {stale_bound} are no longer open. Live tabs: Gemini={live_gemini}, AI Studio={live_build}. "
                    "Call web_intervene(action='set_mode', director_tab_id=..., worker_tab_id=...) to rebind."
                )
        if caller != "browser":
            out_list["poolSummary"] = _get_channel_pool().status_summary(state=mstate)
            out_list["cdpStatus"] = get_default_cdp_manager().status(probe=False)
        return out_list

    if name == "web_open_worker":
        channel = str(args.get("channel") or "aistudio_build")
        payload = {
            "channel": channel,
            "url": str(args.get("url") or "").strip(),
            "background": args.get("background", True) is not False,
        }
        res = _rpc("open_worker", payload=payload, timeout_sec=20.0)
        if res.get("ok") and channel.startswith("aistudio"):
            res["buildInstructionsActionRequired"] = True
            res["buildInstructionsHint"] = (
                "AI Studio Build Custom Instructions are account-global. Before dispatching to this new Build worker, "
                "call web_build_instructions(tab_id=<id>, action='set_project', ...) with an ultra-short (<800 chars) "
                "project prompt, OR action='reset' to clear stale rules from any previous project."
            )
        return res

    if name == "web_close_worker":
        tab_id = _require_positive_tab_id(args)
        if tab_id is None:
            return {"ok": False, "error": "invalid_tab_id"}
        res = _rpc("close_worker", tab_id=tab_id, timeout_sec=10.0)
        if res.get("ok") and str(tab_id) in (mstate.get("subagents") or {}):
            try:
                mode_state.unregister_subagent(tab_id, updated_by=f"mcp:{caller}:close_worker")
            except Exception:
                pass
        return res

    if name == "web_build_instructions":
        tab_id = _require_positive_tab_id(args)
        if tab_id is None:
            return {"ok": False, "error": "invalid_tab_id"}
        act = str(args.get("action") or "get").strip().lower()
        mode_preset = str(args.get("mode_preset") or "local_webcodex").strip().lower()
        default_univ = CLOUD_PUBLISH_APP_RULES if mode_preset == "cloud_publish_app" else DEFAULT_UNIVERSAL_BUILD_RULES
        if act == "get":
            return _rpc("custom_instructions", tab_id=tab_id, payload={"mode": "get"}, timeout_sec=16.0)
        if act == "reset":
            return _rpc("custom_instructions", tab_id=tab_id, payload={"mode": "reset"}, timeout_sec=18.0)
        if act == "clear_project":
            univ = str(args.get("universal_rules") or default_univ).strip()
            res = _rpc("custom_instructions", tab_id=tab_id, payload={"mode": "set", "instructions": univ}, timeout_sec=18.0)
            res["activeProjectCleared"] = bool(res.get("ok"))
            res["modePreset"] = mode_preset
            return res
        if act == "set_project":
            pname = str(args.get("project_name") or "").strip()
            pinstr = str(args.get("project_instructions") or "").strip()
            if not pname or not pinstr:
                return {"ok": False, "error": "missing_project_name_or_project_instructions"}
            univ = str(args.get("universal_rules") or default_univ).strip()
            combined = f"{univ}\n\n=== ACTIVE_PROJECT: {pname} ===\n{pinstr}"
            mid = str(mstate.get("missionId") or "").strip()
            if mid and "[GOVERNANCE_ANCHOR" not in combined:
                try:
                    anchor = gs.build_governance_anchor(mid)
                    combined = f"{combined}\n\n{anchor}"
                except Exception:
                    pass
            res = _rpc("custom_instructions", tab_id=tab_id, payload={"mode": "set", "instructions": combined}, timeout_sec=18.0)
            res["projectName"] = pname
            res["modePreset"] = mode_preset
            res["instructionsChars"] = len(combined)
            if len(combined) > BUILD_INSTRUCTIONS_RECOMMENDED_MAX_CHARS:
                res["lengthWarning"] = (
                    f"Build Custom Instructions is {len(combined)} chars (recommended <= {BUILD_INSTRUCTIONS_RECOMMENDED_MAX_CHARS}). "
                    "It is sent on EVERY turn after Google's system prompt; trim prose and keep only root path, hard red lines, and verify command."
                )
            return res
        if act == "set_raw":
            raw_text = str(args.get("instructions") or "")
            res = _rpc("custom_instructions", tab_id=tab_id, payload={"mode": "set", "instructions": raw_text}, timeout_sec=18.0)
            res["instructionsChars"] = len(raw_text)
            if len(raw_text) > BUILD_INSTRUCTIONS_RECOMMENDED_MAX_CHARS:
                res["lengthWarning"] = (
                    f"Build Custom Instructions is {len(raw_text)} chars (recommended <= {BUILD_INSTRUCTIONS_RECOMMENDED_MAX_CHARS}); "
                    "keep it ultra-short to avoid per-turn attention overhead."
                )
            return res
        return {"ok": False, "error": f"unsupported_build_instructions_action:{act}"}

    if name == "web_supervise_worker":
        tab_id = _require_positive_tab_id(args)
        if tab_id is None:
            return {"ok": False, "error": "invalid_tab_id"}
        recent_turns = int(args.get("recent_turns") or 3)
        telemetry_minutes = int(args.get("telemetry_minutes") or 10)
        inspect_res = _rpc("inspect", tab_id=tab_id, payload={"recentTurns": recent_turns}, timeout_sec=15.0)
        inspect_res = _enrich_network_signals(tab_id, inspect_res)
        inspect_res = _enrich_context_tokens(tab_id, inspect_res, fetch_if_missing=True)
        telem = _read_telemetry_summary(telemetry_minutes)
        peer_active = False
        if mstate.get("mode") == "direct" and inspect_res.get("ok") and not _is_effective_active(inspect_res):
            bt = mstate.get("boundTabs") if isinstance(mstate.get("boundTabs"), dict) else {}
            wrk_tid = bt.get("workerTabId")
            if wrk_tid is not None and int(wrk_tid) != tab_id:
                peer_snap = _rpc("inspect", tab_id=int(wrk_tid), payload={"summaryOnly": True}, timeout_sec=8.0)
                if isinstance(peer_snap, dict) and peer_snap.get("ok"):
                    peer_snap["tabId"] = int(wrk_tid)
                    peer_snap["responsive"] = True
                    peer_snap = _enrich_network_signals(int(wrk_tid), peer_snap)
                    peer_active = _is_director_waiting_for_active_peer(tab_id, inspect_res, [peer_snap], mstate)
        diag, rec = _classify_health(inspect_res, telem, peer_active_in_direct=peer_active)
        mstate = _sync_build_quota_marker(inspect_res, diag, mstate)

        # Quota-Burn Guard (P0-1): When a browser Director polls an actively working worker,
        # hold in 0-LLM-token Python long-poll (up to 85s) on poll #1 and return a tiny compact
        # busy digest + hard stop-polling guard on still-busy / consecutive polls (eliminates 39x spin-loops).
        if caller == "browser" and inspect_res.get("ok") and diag.startswith("working") and _is_effective_active(inspect_res):
            now_mono = time.monotonic()
            sig_key = (int(inspect_res.get("turnCount") or 0), int(inspect_res.get("lastReplyLen") or 0))
            with _busy_streak_lock:
                prev = _BROWSER_SUPERVISE_BUSY_STREAK.get(tab_id)
            if prev and prev.get("sig") == sig_key and (now_mono - float(prev.get("ts") or 0.0)) < 600.0:
                streak = int(prev.get("count") or 1) + 1
            else:
                streak = 1

            wait_if_busy = args.get("wait_if_busy", True)
            req_wait = args.get("max_wait_sec")
            if req_wait is None:
                wait_budget = _SUPERVISE_LONG_POLL_DEFAULT_SEC
            else:
                try:
                    wait_budget = max(0, min(_SUPERVISE_LONG_POLL_MAX_SEC, int(req_wait)))
                except (TypeError, ValueError):
                    wait_budget = _SUPERVISE_LONG_POLL_DEFAULT_SEC

            waited_sec = 0.0
            finished_during_wait = False
            if streak == 1 and bool(wait_if_busy) and wait_budget > 0:
                t_start = time.monotonic()
                deadline = t_start + float(wait_budget)
                step = max(0.05, float(_SUPERVISE_LONG_POLL_STEP_SEC))
                while time.monotonic() < deadline:
                    sleep_for = min(step, max(0.0, deadline - time.monotonic()))
                    if sleep_for > 0:
                        time.sleep(sleep_for)
                    probe = _rpc("inspect", tab_id=tab_id, payload={"summaryOnly": True}, timeout_sec=10.0)
                    if not isinstance(probe, dict) or not probe.get("ok"):
                        finished_during_wait = True
                        break
                    probe = _enrich_network_signals(tab_id, probe)
                    new_sig = (int(probe.get("turnCount") or 0), int(probe.get("lastReplyLen") or 0))
                    if not _is_effective_active(probe) or new_sig[0] != sig_key[0]:
                        finished_during_wait = True
                        break
                waited_sec = round(time.monotonic() - t_start, 1)

            if finished_during_wait:
                with _busy_streak_lock:
                    _BROWSER_SUPERVISE_BUSY_STREAK.pop(tab_id, None)
                inspect_res = _rpc("inspect", tab_id=tab_id, payload={"recentTurns": recent_turns}, timeout_sec=15.0)
                inspect_res = _enrich_network_signals(tab_id, inspect_res)
                inspect_res = _enrich_context_tokens(tab_id, inspect_res, fetch_if_missing=True)
                telem = _read_telemetry_summary(telemetry_minutes)
                diag, rec = _classify_health(inspect_res, telem, peer_active_in_direct=False)
                mstate = _sync_build_quota_marker(inspect_res, diag, mstate)
            else:
                with _busy_streak_lock:
                    _BROWSER_SUPERVISE_BUSY_STREAK[tab_id] = {"sig": sig_key, "count": streak, "ts": time.monotonic()}
                net_obj = inspect_res.get("network") if isinstance(inspect_res.get("network"), dict) else {}
                compact_status = "still_busy_stop_polling" if streak >= 2 else "still_busy"
                return {
                    "ok": True,
                    "tabId": tab_id,
                    "diagnosis": diag,
                    "status": compact_status,
                    "compactBusyMode": True,
                    "consecutiveBusyPolls": streak,
                    "waitedSec": waited_sec,
                    "worker": {
                        "state": inspect_res.get("state"),
                        "turnCount": inspect_res.get("turnCount"),
                        "contextTokens": inspect_res.get("contextTokens"),
                        "contextLimitTokens": inspect_res.get("contextLimitTokens"),
                        "costTier": inspect_res.get("costTier"),
                        "contextModel": inspect_res.get("contextModel"),
                        "networkPhase": net_obj.get("phase"),
                    },
                    "nextAction": (
                        "STOP POLLING NOW. Worker is actively executing; end your turn immediately without calling "
                        "web_supervise_worker again. Host watch_worker.py monitors Build at 0 LLM tokens and will wake you on completion."
                    ),
                }
        else:
            with _busy_streak_lock:
                _BROWSER_SUPERVISE_BUSY_STREAK.pop(tab_id, None)

        out_telem = telem
        if caller == "browser" and isinstance(telem, dict) and int(telem.get("consecutiveTailErrors") or 0) == 0 and diag != "error_loop":
            # Trim verbose recentCalls array on healthy browser checks (keep full details when errors exist)
            out_telem = {k: v for k, v in telem.items() if k != "recentCalls"}
        gem_weight = evaluate_gemini_session_weight(inspect_res)
        if gem_weight and isinstance(inspect_res, dict):
            inspect_res.update(gem_weight)
        out_sup: dict[str, Any] = {
            "ok": bool(inspect_res.get("ok")),
            "tabId": tab_id,
            "orchestrationMode": _build_orchestration_summary(mstate, caller),
            "diagnosis": diag,
            "recommendedAction": rec,
            "recommendedProfile": _resolve_profile("auto", str(inspect_res.get("channelMode") or "")),
            "orchestratorHint": (
                "直连模式：Gemini 为技术主脑、Build 为程序员、宿主仅做通道运维与甲方接口。"
                if mstate["mode"] == "direct"
                else (
                    "Gemini 增量模式：审阅本步输出与改动后再派下一小步；源码修改请继续派给网页端。"
                    if str(inspect_res.get("channelMode") or "") == "gemini"
                    else "AI Studio Build 长闭环模式：验收 diff 与测试后若有缺陷，打包成一次集中 Debug 单派回 Build，勿自己改业务源码。"
                )
            ),
            "worker": inspect_res,
            "telemetry": out_telem,
        }
        g_quota = load_gemini_quota_state()
        if g_quota.get("available"):
            out_sup["geminiQuota"] = g_quota
        if not inspect_res.get("ok") and caller != "browser":
            # Surface live tabs & rebind hint when a stale/closed tabId was inspected
            live_probe = _rpc("list_workers", timeout_sec=6.0)
            if live_probe.get("ok") and isinstance(live_probe.get("workers"), list):
                avail = [
                    {"tabId": w.get("tabId"), "site": w.get("site"), "channelMode": w.get("channelMode"), "title": w.get("title")}
                    for w in live_probe["workers"]
                    if isinstance(w, dict) and isinstance(w.get("tabId"), int)
                ]
                out_sup["availableTabs"] = avail
                out_sup["rebindHint"] = (
                    f"Tab {tab_id} is offline/closed ({inspect_res.get('error') or 'unresponsive'}). "
                    f"Available live tabs: {[(a['tabId'], a['site']) for a in avail]}. "
                    "Use web_intervene(action='set_mode', ...) to rebind if this was a bound tab."
                )
        return out_sup

    if name == "web_dispatch_task":
        tab_id = _require_positive_tab_id(args)
        if tab_id is None:
            return {"ok": False, "error": "invalid_tab_id"}
        raw_prompt = str(args.get("prompt") or "").strip()
        if not raw_prompt:
            return {"ok": False, "error": "empty_prompt"}

        req_profile = str(args.get("profile") or "auto")
        channel_mode = ""
        probe: dict[str, Any] = {}
        if req_profile == "auto":
            probe = _rpc("inspect", tab_id=tab_id, payload={"summaryOnly": True}, timeout_sec=10.0)
            if not probe.get("ok"):
                return {"ok": False, "error": "worker_probe_failed", "detail": probe}
            channel_mode = str(probe.get("channelMode") or "")
        profile = _resolve_profile(req_profile, channel_mode)

        append_sentinel = args.get("append_sentinel")
        if append_sentinel is None:
            append_sentinel = profile == "aistudio_autonomous"
        final_prompt = raw_prompt
        # Auto-inject compact Governance Anchor on fresh/rotated web sessions so 200K rotations never lose contract context
        inject_mode = str(args.get("inject_instructions") or "auto").strip().lower()
        active_mid = str(mstate.get("missionId") or "").strip()
        if not probe and inject_mode == "auto":
            probe_res = _rpc("inspect", tab_id=tab_id, payload={"summaryOnly": True}, timeout_sec=10.0)
            if isinstance(probe_res, dict) and probe_res.get("ok"):
                probe = probe_res
        if probe.get("ok"):
            probe = _enrich_context_tokens(tab_id, dict(probe), fetch_if_missing=False)
        is_fresh_session = bool(probe.get("ok") and int(probe.get("turnCount") or 0) == 0)
        compaction_tool_reinject = bool(
            inject_mode == "auto"
            and not is_fresh_session
            and (is_tool_declaration_loss_block(probe) or has_server_compaction_drift(probe))
        )
        if active_mid and "[GOVERNANCE_ANCHOR" not in final_prompt and (inject_mode == "always" or is_fresh_session):
            try:
                anchor = gs.build_governance_anchor(active_mid)
                final_prompt = f"{final_prompt}\n\n---\n{anchor}"
            except Exception:
                pass
        # Auto-inject compact First-Turn Director Preflight (skill self-check + channel/model/workspace/governance check)
        # on fresh Gemini Director sessions in direct mode (host-dispatched only; once only, never on turns > 0 or Build tabs).
        if (
            caller != "browser"
            and mstate.get("mode") == "direct"
            and profile == "gemini_iterative"
            and (is_fresh_session or inject_mode == "always")
            and "[DIRECTOR_FIRST_TURN_PREFLIGHT" not in final_prompt
        ):
            final_prompt = final_prompt + DIRECTOR_FIRST_TURN_PREFLIGHT
        if append_sentinel and "[[SUPERVISOR_DONE]]" not in final_prompt:
            final_prompt = final_prompt + SENTINEL_INSTRUCTION

        image_paths = args.get("image_paths") if isinstance(args.get("image_paths"), list) else []
        file_paths = args.get("file_paths") if isinstance(args.get("file_paths"), list) else []
        all_paths = [*image_paths, *file_paths]
        encoded_files, file_errors = _load_attachments(all_paths)
        if all_paths and file_errors:
            return {"ok": False, "error": "attachment_load_failed", "details": file_errors}

        gemini_tool = str(args.get("gemini_tool") or "none").strip().lower()
        thinking_level = str(args.get("thinking_level") or "auto").strip().lower()
        effective_inject_instructions = (
            "always" if compaction_tool_reinject else str(args.get("inject_instructions") or "auto")
        )
        dispatch_payload = {
            "prompt": final_prompt,
            "injectInstructions": effective_inject_instructions,
            "files": encoded_files,
            "geminiTool": gemini_tool,
            "thinkingLevel": thinking_level,
            "autoSubmit": True,
            "forceOverwriteDraft": bool(args.get("force_overwrite_draft", False)),
        }
        model_restore_info: dict[str, Any] | None = None
        if profile == "gemini_iterative":
            q_state = load_gemini_quota_state()
            if q_state.get("brakeState") == "hard_90" and not bool(args.get("force_ignore_quota_brake", False)):
                return {
                    "ok": False,
                    "error": "gemini_quota_brake_active",
                    "tabId": tab_id,
                    "geminiQuota": q_state,
                    "hint": (
                        f"Gemini 5h quota is at {q_state.get('fiveHourPct')}% (>= {GEMINI_QUOTA_HARD_BRAKE_PCT}% hard brake). "
                        "Pause non-essential Gemini turns until reset, or pass force_ignore_quota_brake=true to override."
                    ),
                }
        if (
            profile == "gemini_iterative"
            and args.get("auto_restore_model", True) is not False
            and probe.get("ok")
            and is_auto_or_weak_gemini_model(probe)
            and not is_quota_currently_blocking(probe)
        ):
            dm_map = mstate.get("desiredModels") if isinstance(mstate.get("desiredModels"), dict) else {}
            wanted_dm = str(dm_map.get(str(int(tab_id))) or dm_map.get("director") or "carbon").strip().lower()
            model_restore_info = attempt_auto_restore_gemini_model(tab_id, probe, target_model=wanted_dm)
            if (
                model_restore_info.get("attempted")
                and not model_restore_info.get("restored")
                and not bool(args.get("allow_weak_model", False))
            ):
                return {
                    "ok": False,
                    "error": "gemini_weak_model_restore_failed",
                    "tabId": tab_id,
                    "currentModel": probe.get("liveDomModelLabel") or probe.get("contextModel") or "",
                    "modelAutoRestore": model_restore_info,
                    "hint": (
                        f"Gemini tab {tab_id} is on weak tier and failed to restore '{wanted_dm}'. "
                        "Reload extension / verify quota, or pass allow_weak_model=true to send anyway."
                    ),
                }
        disp = _rpc("dispatch", tab_id=tab_id, payload=dispatch_payload, timeout_sec=28.0)
        if model_restore_info is not None and model_restore_info.get("attempted") and isinstance(disp, dict):
            disp["modelAutoRestore"] = model_restore_info
        if compaction_tool_reinject and isinstance(disp, dict):
            disp["instructionsAutoUpgraded"] = "compaction_or_tool_loss"
        if not disp.get("ok"):
            return {"ok": False, "profile": profile, "dispatch": disp}

        req_wait = str(args.get("wait_mode") or "auto")
        wait_coerced = False
        if caller == "browser":
            # Prevent two web tabs from deadlocking in mutual synchronous wait_mode='sync'.
            if req_wait != "async":
                wait_coerced = True
            effective_wait = "async"
        else:
            effective_wait = req_wait if req_wait in ("sync", "async") else (
                "async" if (profile == "aistudio_autonomous" or gemini_tool in ("deep_research", "video")) else "sync"
            )
        if effective_wait == "async":
            out_async: dict[str, Any] = {
                "ok": True,
                "mode": "async",
                "profile": profile,
                "tabId": tab_id,
                "dispatch": disp,
                "orchestratorHint": (
                    "直连消息已异步送达对方标签页，请结束本轮等待对方完成后自动回报。"
                    if caller == "browser"
                    else "任务已异步派发。保持编排者职责：用 watch_worker.py 或 web_supervise_worker 监督进度，勿在本地重复动手改代码。"
                ),
                "nextHint": (
                    "End your turn and wait for the peer callback, or use web_supervise_worker(tab_id) for non-blocking checks."
                    if caller == "browser"
                    else "Use web_supervise_worker(tab_id) for status snapshots or watch_worker.py to monitor at 0 token cost."
                ),
            }
            if wait_coerced:
                out_async["waitModeCoercedToAsync"] = True
            return out_async

        default_timeout = 120
        default_grace = 5.0 if profile == "gemini_iterative" else 18.0
        timeout_sec = min(MAX_SLICE_TIMEOUT_SEC, int(args.get("timeout_sec") or default_timeout))
        time.sleep(1.5)
        wait_res = _wait_loop(
            tab_id=tab_id,
            profile=profile,
            timeout_sec=timeout_sec,
            poll_sec=4.0 if profile == "gemini_iterative" else 6.0,
            settle_grace_sec=default_grace,
            baseline=disp,
        )
        wait_res["mode"] = "sync"
        wait_res["dispatch"] = disp
        return wait_res

    if name == "web_wait_until_settled":
        tab_id = _require_positive_tab_id(args)
        if tab_id is None:
            return {"ok": False, "error": "invalid_tab_id"}
        req_profile = str(args.get("profile") or "auto")
        channel_mode = ""
        if req_profile == "auto":
            probe = _rpc("inspect", tab_id=tab_id, payload={"summaryOnly": True}, timeout_sec=10.0)
            if not probe.get("ok"):
                return {"ok": False, "error": "worker_probe_failed", "detail": probe}
            channel_mode = str(probe.get("channelMode") or "")
        profile = _resolve_profile(req_profile, channel_mode)
        default_timeout = 120
        default_grace = 5.0 if profile == "gemini_iterative" else 18.0
        timeout_sec = min(MAX_SLICE_TIMEOUT_SEC, int(args.get("timeout_sec") or default_timeout))
        poll_sec = float(args.get("poll_sec") or (4.0 if profile == "gemini_iterative" else 6.0))
        settle_grace_sec = float(args.get("settle_grace_sec") or default_grace)
        return _wait_loop(
            tab_id=tab_id,
            profile=profile,
            timeout_sec=timeout_sec,
            poll_sec=poll_sec,
            settle_grace_sec=settle_grace_sec,
        )

    if name == "web_intervene":
        action = str(args.get("action") or "").strip().lower()
        if action == "get_mode":
            cur = mode_state.load_mode_state()
            return {
                "ok": True,
                "caller": caller,
                "stateFile": str(mode_state.get_mode_state_path()),
                **cur,
                "halfBound": mode_state.is_half_bound(cur),
                "buildDailyResetReady": mode_state.has_passed_next_daily_reset(cur.get("buildQuotaExhaustedAt", "")),
            }
        if action == "get_gemini_skills":
            skills_root = _THIS_DIR.parent / "skills" / "gemini-web"
            cur_mid = str(mstate.get("missionId") or "").strip()
            wanted_names = ["web-supervisor-director", "web-supervisor-governance", "self-debug-loop"]
            loaded_skills: list[dict[str, Any]] = []
            missing_skills: list[str] = []
            for sname in wanted_names:
                sp = skills_root / sname / "SKILL.md"
                if sp.is_file():
                    content = sp.read_text(encoding="utf-8")
                    loaded_skills.append(
                        {
                            "name": sname,
                            "path": str(sp),
                            "requiredNow": (sname == "web-supervisor-director") or bool(cur_mid),
                            "chars": len(content),
                            "content": content,
                        }
                    )
                else:
                    missing_skills.append(sname)
            return {
                "ok": bool(loaded_skills),
                "serverVersion": SERVER_VERSION,
                "missionBound": bool(cur_mid),
                "missionId": cur_mid,
                "skills": loaded_skills,
                "missing": missing_skills,
                "hint": (
                    "Adopt these canonical Gemini Web skills immediately. If your Gemini Web account does not yet have them "
                    "saved via 'Create a Skill', save/internalize them so future Director sessions load them natively."
                ),
            }
        if action == "set_mode":
            prev_worker_tid = (mstate.get("boundTabs") or {}).get("workerTabId")
            req_mode = args.get("mode")
            try:
                updated = mode_state.update_mode_state(
                    mode=str(req_mode).strip().lower() if req_mode is not None else None,
                    director_tab_id=args["director_tab_id"] if "director_tab_id" in args else ...,
                    worker_tab_id=args["worker_tab_id"] if "worker_tab_id" in args else ...,
                    handoff_path=str(args["handoff_path"]) if "handoff_path" in args and args["handoff_path"] is not None else None,
                    mission_id=str(args["mission_id"]) if "mission_id" in args and args["mission_id"] is not None else None,
                    build_quota_exhausted_at=(
                        str(args["build_quota_exhausted_at"])
                        if "build_quota_exhausted_at" in args and args["build_quota_exhausted_at"] is not None
                        else None
                    ),
                    desired_director_model=(
                        str(args["desired_director_model"])
                        if "desired_director_model" in args and args["desired_director_model"] is not None
                        else None
                    ),
                    desired_worker_model=(
                        str(args["desired_worker_model"])
                        if "desired_worker_model" in args and args["desired_worker_model"] is not None
                        else None
                    ),
                    clear_bound_tabs=bool(args.get("clear_bound_tabs", False)),
                    updated_by=f"mcp:{caller}",
                )
            except ValueError as exc:
                return {"ok": False, "error": str(exc), "allowedModes": list(mode_state.VALID_MODES)}
            out_mode: dict[str, Any] = {
                "ok": True,
                "caller": caller,
                "stateFile": str(mode_state.get_mode_state_path()),
                **updated,
                "halfBound": mode_state.is_half_bound(updated),
                "note": (
                    "已即时切换为直连模式（零重启生效）：网页端仅可操作已绑定工位对且高危动作受程序硬拦截。"
                    if updated["mode"] == "direct"
                    else "已即时切换为宿主主导模式（零重启生效）：所有网页端 web-supervisor.* 调用已被服务端硬拦截。"
                ),
            }
            new_worker_tid = (updated.get("boundTabs") or {}).get("workerTabId")
            if new_worker_tid is not None and new_worker_tid != prev_worker_tid:
                out_mode["buildInstructionsActionRequired"] = True
                out_mode["buildInstructionsHint"] = (
                    f"Build worker switched ({prev_worker_tid} -> {new_worker_tid}). "
                    "Verify and reset or replace AI Studio Build's account-global Custom Instructions via "
                    f"web_build_instructions(tab_id={new_worker_tid}, action='set_project'|'reset') so stale project rules never leak."
                )
            return out_mode
        if action == "pool_status":
            cur = mode_state.load_mode_state()
            return {
                "ok": True,
                "caller": caller,
                "pool": _get_channel_pool().status_summary(state=cur),
            }
        if action == "token_stats":
            raw_sm = args.get("since_min")
            since_min_v = (
                float(raw_sm)
                if isinstance(raw_sm, (int, float))
                and not isinstance(raw_sm, bool)
                and math.isfinite(float(raw_sm))
                and raw_sm > 0
                else None
            )
            raw_tid = args.get("tab_id")
            tid_v = int(raw_tid) if isinstance(raw_tid, int) and not isinstance(raw_tid, bool) and raw_tid > 0 else None
            return token_ledger.summarize_ledger(since_min=since_min_v, tab_id=tid_v, recent=20)
        if action == "quota_status":
            health = _http_json("GET", "/supervisor/health", None, timeout=3.0)
            q_state = load_gemini_quota_state()
            if not q_state.get("fresh") and isinstance(health, dict):
                for t_row in health.get("tabs") or []:
                    t_url = str((t_row or {}).get("url") or "").lower()
                    t_id = (t_row or {}).get("tabId")
                    if isinstance(t_id, int) and "gemini.google.com/usage" in t_url:
                        _rpc("inspect", tab_id=t_id, payload={"summaryOnly": True}, timeout_sec=6.0)
                        health = _http_json("GET", "/supervisor/health", None, timeout=3.0)
                        q_state = load_gemini_quota_state()
                        break
            return {
                "ok": True,
                "geminiQuota": q_state,
                "bridgeGeminiQuota": health.get("geminiQuota") if isinstance(health, dict) else None,
                "geminiSessionStats": health.get("geminiSessionStats") if isinstance(health, dict) else {},
            }
        if action == "switch_clash_node":
            grp = str(args.get("clash_group") or "").strip()
            node = str(args.get("clash_node") or "").strip()
            prefs = args.get("prefer_regions") if isinstance(args.get("prefer_regions"), list) else None
            return clash_region_failover.failover_for_aistudio(
                group=grp,
                target_node=node,
                prefer_regions=prefs,
                dry_run=bool(args.get("dry_run", False)),
            )
        if action == "register_slot":
            sid = str(args.get("slot_id") or "").strip()
            scfg = args.get("slot_config") if isinstance(args.get("slot_config"), dict) else {}
            roles = args.get("roles") if isinstance(args.get("roles"), list) else None
            if not sid:
                return {"ok": False, "error": "missing_slot_id"}
            try:
                updated = mode_state.register_pool_slot(sid, scfg, roles=roles, updated_by=f"mcp:{caller}")
                if str(scfg.get("adapter") or "").strip().lower() == "openai_compat_api":
                    _ensure_transport_stack()[1].configure_slot(sid, updated["pool"]["slots"][sid])
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            return {"ok": True, "slotId": sid, "pool": _get_channel_pool().status_summary(state=updated)}
        if action == "remove_slot":
            sid = str(args.get("slot_id") or "").strip()
            if not sid:
                return {"ok": False, "error": "missing_slot_id"}
            updated = mode_state.remove_pool_slot(sid, updated_by=f"mcp:{caller}")
            return {"ok": True, "removedSlotId": sid, "pool": _get_channel_pool().status_summary(state=updated)}
        if action == "clear_cooldown":
            sid = str(args.get("slot_id") or "").strip() or None
            updated = mode_state.clear_slot_cooldown(sid, updated_by=f"mcp:{caller}")
            return {"ok": True, "cleared": sid or "all", "pool": _get_channel_pool().status_summary(state=updated)}
        if action == "cdp_status":
            return {"ok": True, **get_default_cdp_manager().status(probe=bool(args.get("probe_cdp", False)))}
        if action == "read_full_reply":
            tab_id = _require_positive_tab_id(args)
            if tab_id is None:
                return {"ok": False, "error": "missing_or_invalid_tab_id", "action": action}
            return _get_browser_adapter().read_full_reply(tab_id)
        if action == "reload_extension":
            res = _rpc("reload_extension", timeout_sec=10.0)
            if not res.get("ok"):
                return res
            # Poll bridge /supervisor/health to verify extension reconnect & surface live bridgeVersion
            wait_t0 = time.monotonic()
            reconnected = False
            health: dict[str, Any] = {}
            time.sleep(0.8)
            while (time.monotonic() - wait_t0) < 8.0:
                health = _http_json("GET", "/supervisor/health", None, timeout=3.0)
                if health.get("ok") and health.get("extensionConnected"):
                    reconnected = True
                    break
                time.sleep(0.5)
            out_rel: dict[str, Any] = {
                **res,
                "serverVersion": SERVER_VERSION,
                "reconnected": reconnected,
                "reconnectWaitSec": round(time.monotonic() - wait_t0, 2),
                "bridgeVersion": str(health.get("bridgeVersion") or "unknown"),
                "extensionConnected": bool(health.get("extensionConnected", False)),
                "tabCount": int(health.get("tabCount") or 0),
            }
            if out_rel["bridgeVersion"] and out_rel["bridgeVersion"] != "supervisor-v2":
                out_rel["bridgeVersionWarning"] = (
                    f"Bridge is running '{out_rel['bridgeVersion']}' instead of 'supervisor-v2'; "
                    "restart the bridge process (or 3006 proxy) using bridge/server.py to enable /supervisor/net_event & /supervisor/full_reply."
                )
            return out_rel
        tab_id = _require_positive_tab_id(args)
        if tab_id is None:
            return {"ok": False, "error": "missing_or_invalid_tab_id", "action": action}
        if action == "reload":
            return _rpc("reload_worker", tab_id=tab_id, timeout_sec=20.0)
        if action == "new_session":
            return _rpc("new_session", tab_id=tab_id, payload={}, timeout_sec=20.0)
        if action == "new_app":
            res = _rpc("new_app", tab_id=tab_id, payload={}, timeout_sec=20.0)
            if res.get("ok"):
                res["buildInstructionsActionRequired"] = True
                res["buildInstructionsHint"] = (
                    "Opened a fresh Build App. After entering /apps/<id>, reset or replace AI Studio Build's "
                    "account-global Custom Instructions via web_build_instructions(action='set_project'|'reset')."
                )
            return res
        if action == "focus":
            return _rpc("focus_worker", tab_id=tab_id, timeout_sec=10.0)
        if action == "select_model":
            model = str(args.get("model") or "").strip().lower()
            if model not in mode_state.VALID_MODELS:
                return {"ok": False, "error": "invalid_model", "allowed": list(mode_state.VALID_MODELS)}
            sres = _rpc(
                "intervene",
                tab_id=tab_id,
                payload={"interveneAction": "select_model", "model": model},
                timeout_sec=45.0,
            )
            if isinstance(sres, dict) and sres.get("ok"):
                bt_cur = mstate.get("boundTabs") if isinstance(mstate.get("boundTabs"), dict) else {}
                try:
                    if mode_state.parse_opt_tab_id(bt_cur.get("directorTabId")) == tab_id:
                        mode_state.update_mode_state(desired_director_model=model, updated_by=f"mcp:{caller}:select_model")
                    elif mode_state.parse_opt_tab_id(bt_cur.get("workerTabId")) == tab_id:
                        mode_state.update_mode_state(desired_worker_model=model, updated_by=f"mcp:{caller}:select_model")
                except Exception:
                    pass
            return sres
        if action == "nudge":
            msg = str(args.get("message") or "").strip()
            if not msg:
                return {"ok": False, "error": "missing_nudge_message"}
            req_nudge_inj = str(args.get("inject_instructions") or "auto").strip().lower()
            if req_nudge_inj not in ("auto", "always", "never"):
                req_nudge_inj = "auto"
            eff_nudge_inj = req_nudge_inj
            auto_upgraded = False
            if req_nudge_inj == "auto":
                eff_nudge_inj = "never"
                nprobe = _rpc("inspect", tab_id=tab_id, payload={"summaryOnly": True}, timeout_sec=10.0)
                if isinstance(nprobe, dict) and nprobe.get("ok"):
                    nprobe = _enrich_context_tokens(tab_id, dict(nprobe), fetch_if_missing=False)
                    if (
                        int(nprobe.get("turnCount") or 0) == 0
                        or is_tool_declaration_loss_block(nprobe)
                        or has_server_compaction_drift(nprobe)
                    ):
                        eff_nudge_inj = "always"
                        auto_upgraded = True
            nres = _rpc(
                "dispatch",
                tab_id=tab_id,
                payload={
                    "prompt": msg,
                    "injectInstructions": eff_nudge_inj,
                    "autoSubmit": True,
                    "forceOverwriteDraft": bool(args.get("force_overwrite_draft", False)),
                },
                timeout_sec=28.0,
            )
            if auto_upgraded and isinstance(nres, dict):
                nres["instructionsAutoUpgraded"] = "compaction_or_tool_loss"
            return nres
        if action in ("rescue", "retry_error", "stop", "dismiss_alert", "start_research"):
            return _rpc("intervene", tab_id=tab_id, payload={"interveneAction": action}, timeout_sec=26.0)
        return {"ok": False, "error": f"unsupported_action:{action}"}

    if name == "web_download_media":
        tab_id = _require_positive_tab_id(args)
        if tab_id is None:
            return {"ok": False, "error": "invalid_tab_id"}
        raw_dir = str(args.get("save_dir") or "").strip()
        if not raw_dir:
            return {"ok": False, "error": "missing_save_dir"}
        save_dir = Path(raw_dir).expanduser().resolve()
        save_dir.mkdir(parents=True, exist_ok=True)
        include_canvas = bool(args.get("include_canvas", True))
        max_items = max(1, min(6, int(args.get("max_items") or 4)))
        raw_prefix = re.sub(r"[^A-Za-z0-9._-]+", "_", str(args.get("filename_prefix") or "").strip()).strip("_")

        res = _rpc(
            "extract_media",
            tab_id=tab_id,
            payload={"includeCanvas": include_canvas, "maxItems": max_items},
            timeout_sec=45.0,
        )
        if not res.get("ok"):
            return res
        items = res.get("items") if isinstance(res.get("items"), list) else []
        saved: list[dict[str, Any]] = []
        warnings = list(res.get("warnings") or [])
        for idx, it in enumerate(items, 1):
            if not isinstance(it, dict):
                continue
            raw_name = Path(str(it.get("fileName") or f"media_{idx}.bin")).name
            safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name).lstrip(".") or f"media_{idx}.bin"
            if raw_prefix:
                safe_name = f"{raw_prefix}_{safe_name}"
            out_path = save_dir / safe_name
            try:
                if it.get("dataBase64"):
                    raw_bytes = base64.b64decode(str(it["dataBase64"]))
                    out_path.write_bytes(raw_bytes)
                    written = len(raw_bytes)
                elif "textContent" in it:
                    txt = str(it.get("textContent") or "")
                    out_path.write_text(txt, encoding="utf-8", newline="\n")
                    written = len(txt.encode("utf-8"))
                else:
                    warnings.append(f"empty_payload_skipped:{safe_name}")
                    continue
                saved.append(
                    {
                        "kind": it.get("kind") or "media",
                        "path": str(out_path),
                        "fileName": safe_name,
                        "mimeType": it.get("mimeType") or "",
                        "sizeBytes": written,
                    }
                )
            except Exception as exc:
                warnings.append(f"write_failed({safe_name}): {exc}")
        return {
            "ok": True,
            "tabId": tab_id,
            "saveDir": str(save_dir),
            "savedCount": len(saved),
            "saved": saved,
            "warnings": warnings,
        }

    if name == "web_governance":
        action = str(args.get("action") or "").strip().lower()
        cur_mstate = mode_state.load_mode_state()
        mid = str(args.get("mission_id") or cur_mstate.get("missionId") or "").strip()
        declared_role = str(args.get("caller_role") or ("director" if caller == "browser" else "host")).strip().lower()
        actor_label = f"{caller}:{declared_role}"

        try:
            if action == "init_mission":
                cpath = str(args.get("contract_path") or "").strip()
                if not cpath:
                    return {"ok": False, "error": "missing_contract_path"}
                res = gs.init_mission(
                    cpath,
                    allow_dirty_protected=bool(args.get("allow_dirty_protected", False)),
                    overwrite=bool(args.get("overwrite", False)),
                    actor=actor_label,
                )
                if bool(args.get("bind_mode_state", True)) and res.get("ok"):
                    mode_state.update_mode_state(mission_id=res["missionId"], updated_by=f"mcp:{caller}")
                    res["boundInModeState"] = True
                return res
            if action == "validate_draft":
                cpath = str(args.get("contract_path") or "").strip()
                if not cpath:
                    return {"ok": False, "error": "missing_contract_path"}
                return gs.lint_contract_draft(cpath)

            if not mid:
                return {"ok": False, "error": "missing_mission_id"}

            if action == "install_hooks":
                return gguard.install_git_guard_hooks(mid)
            if action == "governance_anchor":
                return {"ok": True, "missionId": mid, "anchor": gs.build_governance_anchor(mid)}
            if action == "relock_protected":
                aid = str(args.get("target_id") or "").strip()
                if not aid:
                    return {"ok": False, "error": "missing_target_id"}
                return gs.relock_protected_asset(mid, aid, actor=actor_label)

            if action == "get_status":
                return {"ok": True, "auditPacket": gs.build_audit_packet(mid)}
            if action == "claim_done":
                item_ids = [str(x).strip() for x in (args.get("item_ids") or []) if str(x).strip()]
                if not item_ids:
                    return {"ok": False, "error": "missing_item_ids"}
                return gs.claim_done(
                    mid,
                    item_ids,
                    note=str(args.get("note") or ""),
                    caller_role=declared_role,
                    actor=actor_label,
                )
            if action == "submit_cr":
                return gs.submit_cr(
                    mid,
                    tier=int(args.get("tier") or 1),
                    target_id=str(args.get("target_id") or "").strip(),
                    change_type=str(args.get("change_type") or "").strip(),
                    reason=str(args.get("reason") or "").strip(),
                    patch=args.get("patch") if isinstance(args.get("patch"), dict) else {},
                    gate_impact=str(args.get("gate_impact") or "none"),
                    caller_role=declared_role,
                    actor=actor_label,
                )
            if action == "rebut_alert":
                return gs.rebut_alert(
                    mid,
                    fingerprint=str(args.get("fingerprint") or "").strip(),
                    reason=str(args.get("reason") or "").strip(),
                    timebox_min=int(args.get("timebox_min") or 20),
                    exit_cond=str(args.get("exit_cond") or ""),
                    caller_role=declared_role,
                    actor=actor_label,
                )
            if action == "run_probe":
                return gprobe.run_probe(mid, shadow=bool(args.get("shadow", False)))
            if action == "run_verifier":
                raw_ids = args.get("item_ids")
                item_ids = [str(x).strip() for x in raw_ids if str(x).strip()] if isinstance(raw_ids, list) else None
                return gver.verify_mission(
                    mid,
                    item_ids=item_ids,
                    enforce_full_gate=bool(args.get("enforce_full_gate", True)),
                    actor=actor_label,
                )
            if action == "run_check":
                cid = str(args.get("check_id") or "").strip()
                if not cid:
                    return {"ok": False, "error": "missing_check_id"}
                return gver.run_check(mid, cid, actor=actor_label)
            if action == "approve_cr":
                cr_id = str(args.get("cr_id") or "").strip()
                if not cr_id:
                    return {"ok": False, "error": "missing_cr_id"}
                app_actor = str(args.get("approval_actor") or "host").strip().lower()
                if app_actor not in ("host", "user"):
                    app_actor = "host"
                return gs.approve_cr(
                    mid,
                    cr_id,
                    decision=str(args.get("decision") or ""),
                    actor=app_actor,
                    note=str(args.get("note") or ""),
                )
            if action == "render_status":
                p = gs.render_status_markdown(mid)
                return {"ok": True, "missionId": mid, "statusPath": str(p)}
            if action == "kpi_report":
                return gs.build_kpi_report(mid)
            return {"ok": False, "error": f"unsupported_governance_action:{action}"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    if name == "web_subagent":
        action = str(args.get("action") or "").strip().lower()
        subs_map = dict(mstate.get("subagents") or {})

        if action == "list":
            all_res = _rpc("list_workers", timeout_sec=12.0)
            if not all_res.get("ok"):
                # Never prune registered subagents when list_workers RPC transiently fails
                return {
                    "ok": False,
                    "error": str(all_res.get("error") or "list_workers_failed"),
                    "registeredSubagents": list(subs_map.values()),
                }
            live_by_id: dict[int, dict[str, Any]] = {}
            if isinstance(all_res.get("workers"), list):
                for w in all_res["workers"]:
                    if isinstance(w, dict) and isinstance(w.get("tabId"), int):
                        live_by_id[int(w["tabId"])] = w
            telem = _read_telemetry_summary(10)
            items_out: list[dict[str, Any]] = []
            for k, meta in list(subs_map.items()):
                tid = mode_state.parse_opt_tab_id(meta.get("tabId") if isinstance(meta, dict) else k)
                if tid is None:
                    continue
                live = live_by_id.get(tid)
                if live is None:
                    # Prune dead/closed subagent automatically
                    mode_state.unregister_subagent(tid, updated_by=f"mcp:{caller}:prune")
                    continue
                enriched = _enrich_network_signals(tid, _enrich_context_tokens(tid, dict(live), fetch_if_missing=False))
                diag, rec = _classify_health(enriched, telem)
                items_out.append(
                    {
                        **meta,
                        "alive": True,
                        "state": enriched.get("state"),
                        "diagnosis": diag,
                        "recommendedAction": rec,
                        "turnCount": enriched.get("turnCount"),
                        "contextTokens": enriched.get("contextTokens"),
                        "contextModel": enriched.get("contextModel"),
                        "sentinel": enriched.get("sentinel"),
                        "lastReplyTail": str(enriched.get("lastReplyTail") or "")[-240:],
                    }
                )
            return {
                "ok": True,
                "activeCount": len(items_out),
                "maxActive": mode_state.MAX_ACTIVE_SUBAGENTS,
                "subagents": items_out,
            }

        if action == "spawn":
            prompt = str(args.get("prompt") or "").strip()
            if not prompt:
                return {"ok": False, "error": "missing_subagent_prompt"}
            role = str(args.get("role") or "scout").strip().lower()
            if role not in SUBAGENT_ROLE_PREAMBLES:
                role = "scout"
            purpose = str(args.get("purpose") or f"{role}_subtask").strip()[:200]
            req_model = str(args.get("model") or "auto").strip().lower()
            gemini_tool = str(args.get("gemini_tool") or "none").strip().lower()

            # Prune any closed tabs from registry before enforcing MAX_ACTIVE_SUBAGENTS cap
            live_probe = _rpc("list_workers", timeout_sec=12.0)
            live_ok = bool(live_probe.get("ok"))
            live_by_id = {}
            if live_ok and isinstance(live_probe.get("workers"), list):
                for w in live_probe["workers"]:
                    if isinstance(w, dict) and isinstance(w.get("tabId"), int):
                        live_by_id[int(w["tabId"])] = w
            active_subs: list[int] = []
            for k, meta in list(subs_map.items()):
                tid = mode_state.parse_opt_tab_id(meta.get("tabId") if isinstance(meta, dict) else k)
                if tid is None:
                    continue
                if live_ok and tid not in live_by_id:
                    mode_state.unregister_subagent(tid, updated_by=f"mcp:{caller}:prune")
                else:
                    active_subs.append(tid)
            if len(active_subs) >= mode_state.MAX_ACTIVE_SUBAGENTS:
                return {
                    "ok": False,
                    "error": "max_active_subagents_reached",
                    "activeSubagentTabIds": active_subs,
                    "maxActive": mode_state.MAX_ACTIVE_SUBAGENTS,
                    "hint": "已达并发子代理上限（2 个）；请先调用 web_subagent(action='collect', tab_id=..., close_after_collect=true) 或 action='close' 回收已完成的子代理。",
                }

            # Resolve target model tier deterministically (explicit > inherit from Director > role default)
            bt = mstate.get("boundTabs") if isinstance(mstate.get("boundTabs"), dict) else {}
            dir_tid = mode_state.parse_opt_tab_id(bt.get("directorTabId"))
            target_model: str
            if req_model in mode_state.VALID_MODELS:
                target_model = req_model
            elif req_model == "inherit":
                inferred = None
                if dir_tid is not None and dir_tid in live_by_id:
                    dir_w = live_by_id[dir_tid]
                    inferred = _infer_model_tier_from_name(str(dir_w.get("contextModel") or dir_w.get("uiSelectedModel") or ""))
                target_model = inferred or SUBAGENT_DEFAULT_MODEL_BY_ROLE.get(role, "neon")
            else:  # "auto"
                target_model = SUBAGENT_DEFAULT_MODEL_BY_ROLE.get(role, "neon")

            # 1. Open fresh background Gemini Web tab
            opened = _rpc(
                "open_worker",
                payload={"channel": "gemini", "url": "https://gemini.google.com/app", "background": True},
                timeout_sec=20.0,
            )
            sub_tid = mode_state.parse_opt_tab_id(opened.get("tabId"))
            if not opened.get("ok") or sub_tid is None:
                return {"ok": False, "error": "subagent_open_failed", "detail": opened}

            # 2. Register atomically under file lock (re-checks MAX_ACTIVE_SUBAGENTS to prevent concurrent spawn races)
            try:
                mode_state.register_subagent(
                    sub_tid,
                    role=role,
                    model=target_model,
                    purpose=purpose,
                    parent_tab_id=dir_tid,
                    created_by=caller,
                    max_active=mode_state.MAX_ACTIVE_SUBAGENTS,
                )
            except ValueError as exc:
                _rpc("close_worker", tab_id=sub_tid, timeout_sec=8.0)
                return {"ok": False, "error": str(exc), "maxActive": mode_state.MAX_ACTIVE_SUBAGENTS}

            # 2b. Brief readiness wait so Gemini SPA & content script finish mounting before model switch
            for _attempt in range(5):
                ready_probe = _rpc("inspect", tab_id=sub_tid, payload={"summaryOnly": True}, timeout_sec=6.0)
                if ready_probe.get("ok"):
                    break
                time.sleep(0.8)

            # 3. Explicitly switch model tier so it does not silently stay on a random last-used tier
            model_res = _rpc(
                "intervene",
                tab_id=sub_tid,
                payload={"interveneAction": "select_model", "model": target_model},
                timeout_sec=40.0,
            )

            # 4. Compose compact role-framed prompt (+ governance anchor if mission is active)
            preamble = SUBAGENT_ROLE_PREAMBLES[role]
            full_prompt = f"{preamble}\n\n[TASK]\n{prompt}"
            active_mid = str(mstate.get("missionId") or "").strip()
            if active_mid and "[GOVERNANCE_ANCHOR" not in full_prompt:
                try:
                    anchor = gs.build_governance_anchor(active_mid)
                    full_prompt = f"{full_prompt}\n\n---\n{anchor}"
                except Exception:
                    pass
            if "[[SUPERVISOR_DONE]]" not in full_prompt:
                full_prompt += SENTINEL_INSTRUCTION

            disp = _rpc(
                "dispatch",
                tab_id=sub_tid,
                payload={
                    "prompt": full_prompt,
                    "injectInstructions": "always",
                    "files": [],
                    "geminiTool": gemini_tool,
                    "thinkingLevel": "auto",
                    "autoSubmit": True,
                    "forceOverwriteDraft": True,
                },
                timeout_sec=28.0,
            )
            return {
                "ok": bool(disp.get("ok")),
                "tabId": sub_tid,
                "role": role,
                "requestedModel": req_model,
                "appliedModel": target_model,
                "modelSwitch": {"ok": bool(model_res.get("ok")), "before": model_res.get("before"), "after": model_res.get("after")},
                "purpose": purpose,
                "mode": "async",
                "dispatch": disp,
                "nextHint": (
                    f"Independent {role} sub-agent spawned on tabId={sub_tid} (model={target_model}). "
                    f"Continue main work or check progress with web_subagent(action='collect', tab_id={sub_tid}, close_after_collect=true)."
                ),
            }

        if action == "collect":
            tab_id = _require_positive_tab_id(args)
            if tab_id is None:
                return {"ok": False, "error": "missing_or_invalid_tab_id"}
            if str(tab_id) not in subs_map and caller == "browser":
                return {"ok": False, "error": "tab_not_managed_subagent", "tabId": tab_id}
            insp = _rpc("inspect", tab_id=tab_id, payload={"recentTurns": 2}, timeout_sec=15.0)
            insp = _enrich_network_signals(tab_id, _enrich_context_tokens(tab_id, insp, fetch_if_missing=False))
            telem = _read_telemetry_summary(10)
            diag, rec = _classify_health(insp, telem)
            active_now = _is_effective_active(insp)
            full_res = _get_browser_adapter().read_full_reply(tab_id, timeout_sec=10.0) if insp.get("ok") else {"ok": False}
            reply_text = str(full_res.get("text") or insp.get("lastAssistantReply") or insp.get("lastReplyTail") or "")
            closed = False
            is_managed_sub = str(tab_id) in subs_map
            has_produced_reply = bool(reply_text.strip()) or int(insp.get("turnCount") or 0) > 0
            if bool(args.get("close_after_collect", False)) and is_managed_sub and insp.get("ok") and not active_now and has_produced_reply:
                cl = _rpc("close_worker", tab_id=tab_id, timeout_sec=10.0)
                if cl.get("ok"):
                    mode_state.unregister_subagent(tab_id, updated_by=f"mcp:{caller}:collect_close")
                    closed = True
            return {
                "ok": bool(insp.get("ok")),
                "tabId": tab_id,
                "meta": subs_map.get(str(tab_id)),
                "active": active_now,
                "settled": bool(insp.get("ok") and not active_now),
                "diagnosis": diag,
                "recommendedAction": rec,
                "sentinel": insp.get("sentinel"),
                "replyLength": len(reply_text),
                "reply": reply_text,
                "closed": closed,
            }

        if action == "close":
            tab_id = _require_positive_tab_id(args)
            if tab_id is None:
                return {"ok": False, "error": "missing_or_invalid_tab_id"}
            if str(tab_id) not in subs_map:
                return {
                    "ok": False,
                    "error": "tab_not_managed_subagent",
                    "tabId": tab_id,
                    "hint": "Refusing to close a tab not registered in mode_state.subagents.",
                }
            cl = _rpc("close_worker", tab_id=tab_id, timeout_sec=10.0)
            mode_state.unregister_subagent(tab_id, updated_by=f"mcp:{caller}:close")
            return {"ok": bool(cl.get("ok")), "tabId": tab_id, "closed": bool(cl.get("ok")), "detail": cl}

        return {"ok": False, "error": f"unsupported_subagent_action:{action}"}

    return {"ok": False, "error": f"unknown_tool:{name}"}


def _write_jsonrpc(obj: dict[str, Any]) -> None:
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    with _stdout_lock:
        sys.stdout.buffer.write(line.encode("utf-8"))
        sys.stdout.buffer.flush()


_BROWSER_GOV_PROPS = frozenset(
    {
        "action",
        "mission_id",
        "item_ids",
        "tier",
        "target_id",
        "change_type",
        "reason",
        "patch",
        "gate_impact",
        "fingerprint",
        "timebox_min",
        "exit_cond",
        "note",
    }
)
_BROWSER_INTERVENE_HOST_ONLY_PROPS = frozenset(
    {
        "mode",
        "director_tab_id",
        "worker_tab_id",
        "clear_bound_tabs",
        "handoff_path",
        "mission_id",
        "build_quota_exhausted_at",
        "slot_id",
        "slot_config",
        "roles",
        "probe_cdp",
        "since_min",
        "clash_group",
        "clash_node",
        "prefer_regions",
        "dry_run",
    }
)
_BROWSER_DISPATCH_HOST_ONLY_PROPS = frozenset({"image_paths", "file_paths"})


_BROWSER_SLIM_TOOL_DESC: dict[str, str] = {
    "web_list_workers": "List bound worker tabs with live status, contextTokens, costTier, contextModel, and protocol network state.",
    "web_dispatch_task": "Dispatch a coding/review task to the bound Build worker. Always pass wait_mode='async' and end your turn immediately.",
    "web_supervise_worker": "Inspect bound Build worker reply/state. Holds up to 85s at 0 tokens if busy; stop polling if status is still_busy.",
    "web_intervene": "Safe browser worker actions: nudge, rescue, stop, reload, new_session, select_model, start_research, dismiss_alert, get_mode, get_gemini_skills.",
    "web_subagent": "Manage up to 2 read-only background Gemini subagents (spawn, list, collect with close_after_collect=true, close).",
    "web_governance": "Mission governance (only when contract bound): get_status, claim_done, submit_cr, rebut_alert.",
}

_BROWSER_SLIM_PROP_DESC: dict[str, str] = {
    "tab_id": "Target bound Chrome/Edge tabId.",
    "prompt": "Task prompt to dispatch.",
    "wait_mode": "Always pass 'async' from browser Director to prevent deadlocks.",
    "profile": "Execution profile ('auto', 'aistudio_autonomous', 'gemini_iterative').",
    "inject_instructions": "'auto' (first turn only), 'always', or 'never'.",
    "append_sentinel": "Append [[SUPERVISOR_DONE]] completion convention.",
    "gemini_tool": "Optional Gemini tool (must match schema enum).",
    "thinking_level": "Generation/thinking mode (must match schema enum).",
    "force_overwrite_draft": "Overwrite non-empty composer draft.",
    "recent_turns": "Recent turns to inspect (default 3).",
    "telemetry_minutes": "Telemetry lookback window in minutes (default 10).",
    "action": "Permitted action.",
    "model": "Model tier: 'neon', 'carbon', 'hydrogen' (or 'auto'/'inherit' for subagent).",
    "message": "Optional message for nudge/rescue.",
    "role": "Subagent role: 'auditor' (carbon), 'scout'/'researcher' (neon), 'mechanic' (hydrogen).",
    "close_after_collect": "Close subagent tab after collecting reply (recommended true).",
    "mission_id": "Active missionId.",
    "item_ids": "Plan item IDs for claim_done.",
    "note": "Concise note.",
    "tier": "CR tier (1=auto, 2=host approval).",
    "target_id": "Target itemId.",
    "change_type": "CR change type.",
    "reason": "Concise justification.",
    "patch": "CR patch object.",
    "gate_impact": "Gate impact summary.",
    "fingerprint": "Drift alert fingerprint.",
    "timebox_min": "Rebuttal timebox in minutes (5-45).",
    "exit_cond": "Verifiable exit condition.",
}


def _tools_for_caller(caller: str | None = None, mode: str | None = None) -> list[dict[str, Any]]:
    """Project role-scoped minimal tool schemas so browser sessions never pay host-only schema token tax."""
    eff_caller = (caller or mode_state.get_caller_role()).strip().lower()
    if eff_caller != "browser":
        return TOOLS
    eff_mode = (mode or mode_state.load_mode_state().get("mode", "direct")).strip().lower()
    if eff_mode != "direct":
        return []

    projected: list[dict[str, Any]] = []
    for tool in TOOLS:
        tname = tool["name"]
        if tname not in mode_state.BROWSER_ALLOWED_TOOLS:
            continue
        tcopy = json.loads(json.dumps(tool))
        if tname in _BROWSER_SLIM_TOOL_DESC:
            tcopy["description"] = _BROWSER_SLIM_TOOL_DESC[tname]
        props = tcopy.get("inputSchema", {}).get("properties", {})
        if tname == "web_governance":
            props = {k: v for k, v in props.items() if k in _BROWSER_GOV_PROPS}
            if "action" in props:
                props["action"]["enum"] = sorted(mode_state.BROWSER_ALLOWED_GOVERNANCE_ACTIONS)
        elif tname == "web_intervene":
            props = {k: v for k, v in props.items() if k not in _BROWSER_INTERVENE_HOST_ONLY_PROPS}
            if "action" in props:
                props["action"]["enum"] = sorted(mode_state.BROWSER_ALLOWED_INTERVENE_ACTIONS)
        elif tname == "web_dispatch_task":
            props = {k: v for k, v in props.items() if k not in _BROWSER_DISPATCH_HOST_ONLY_PROPS}
        elif tname == "web_supervise_worker":
            props["wait_if_busy"] = {"type": "boolean", "description": "0-token long-poll up to 85s if worker is busy (default true)."}
            props["max_wait_sec"] = {"type": "integer", "description": "Max 0-token wait seconds (0-95, default 85)."}
        for pk, pv in props.items():
            if isinstance(pv, dict) and pk in _BROWSER_SLIM_PROP_DESC:
                pv["description"] = _BROWSER_SLIM_PROP_DESC[pk]
        if "inputSchema" in tcopy and isinstance(tcopy["inputSchema"], dict):
            tcopy["inputSchema"]["properties"] = props
        projected.append(tcopy)
    return projected


def _dispatch_jsonrpc_msg(msg: dict[str, Any]) -> None:
    msg_id = msg.get("id")
    method = str(msg.get("method") or "")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    if msg_id is None:
        return

    if method == "initialize":
        client_proto = str(params.get("protocolVersion") or "2024-11-05")
        _write_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": client_proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "web-supervisor", "version": SERVER_VERSION},
                },
            }
        )
        return

    if method == "ping":
        _write_jsonrpc({"jsonrpc": "2.0", "id": msg_id, "result": {}})
        return

    if method == "tools/list":
        _write_jsonrpc({"jsonrpc": "2.0", "id": msg_id, "result": {"tools": _tools_for_caller()}})
        return

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            result = _handle_tool_call(tool_name, tool_args)
            is_err = not bool(result.get("ok", True))
            _write_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                            }
                        ],
                        "isError": is_err,
                    },
                }
            )
        except Exception as exc:
            _log(f"tool {tool_name} exception: {exc}")
            _write_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False),
                            }
                        ],
                        "isError": True,
                    },
                }
            )
        return

    _write_jsonrpc(
        {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
    )


def main() -> None:
    _log(
        f"supervisor_mcp.py v{SERVER_VERSION} started (bridge="
        + BRIDGE_BASE
        + ", caller="
        + mode_state.get_caller_role()
        + ", mode="
        + mode_state.load_mode_state().get("mode", "direct")
        + ")"
    )
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="sup-mcp")
    try:
        for raw_line in sys.stdin.buffer:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                _log(f"invalid json: {exc}")
                continue
            if not isinstance(msg, dict) or msg.get("id") is None:
                continue
            pool.submit(_dispatch_jsonrpc_msg, msg)
    finally:
        pool.shutdown(wait=True)


if __name__ == "__main__":
    main()
