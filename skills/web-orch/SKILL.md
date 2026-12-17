---
name: web-orch
description: Dual-mode slash command (/web-orch) for Web-Orchestrated development via AI Studio Build & Gemini Web. In an existing discussion, writes a validated session-handoff HANDOFF.md and emits a minimal new-chat launch prompt; in a fresh chat, activates the pure orchestrator lock, loads HANDOFF.md, syncs AI Studio Build project instructions, and starts supervising web workers.
---

# Web Orchestrator Launcher (`/web-orch`)

Invocable directly via `/web-orch`. Automatically chooses between **Old-Chat Handoff Mode** and **New-Chat Launch Mode**.

## 1. Mode Selection

- **Mode A — Old Chat → Handoff & Prompt Generator** (the current conversation already has substantial planning/discussion, OR the user asks to hand off / generate a prompt for a new chat):
  1. Follow the `session-handoff` skill to write (or update) `<project-root>/HANDOFF.md` and validate it with `validate_handoff.py` (0 secrets, all required sections complete).
  2. Emit a **compact launch prompt** (copy-pasteable into a fresh chat) containing **ONLY** the 5 mandatory elements below — do NOT bloat it with tool parameters or workflow minutiae already covered by `web-supervisor`.
- **Mode B — New Chat → Start Orchestrating** (fresh conversation, OR user pasted a launch prompt / `HANDOFF.md` path):
  1. Ensure the conversation-scoped pure orchestrator lock (`orchestrator_guard.py`) is active.
  2. If a `HANDOFF.md` path is provided, follow `session-handoff` RESUME checklist (`git status`, branch/HEAD check, read gotchas) before dispatching.
  3. Follow `web-supervisor` (`host` mode): switch mode via `web_intervene(action="set_mode", mode="host", ...)` so browser-side `web-supervisor.*` calls are hard-blocked, bind tabs via `web_list_workers`, follow **1 Project = 1 AI Studio App** (when rotating context/OOM at 400K inside the same project, write/update `HANDOFF.md` first and use `web_intervene(action="new_session")` to click the in-app `+` New chat button instead of creating new apps), **reset or replace** AI Studio Build's account-global Custom Instructions with an ultra-short (`<= 800` chars) project prompt via `web_build_instructions(action="set_project"|"reset", ...)` whenever opening/swapping a Build worker, and execute with 0% local source coding.

## 2. The 5 Mandatory Elements of a Launch Prompt (Write These — Leave the Rest Flexible)

Every generated new-chat launch prompt **MUST** include these 5 items (without them, guardrails or handoff continuity will break):

1. **Line-Start Lock Trigger**: First line starts with `/web-orch` or `开启网页编排模式` (optionally prefixed with `/goal ` for long autonomous runs). Must be at line start so `orchestrator_guard.py` activates cleanly without false positives.
2. **Ground-Truth Entry Pointer**: Exact path to `HANDOFF.md` (or project root + 1-sentence goal if starting from scratch).
3. **Project Hard Red Lines**: Non-negotiable constraints the model cannot guess (e.g., never merge/push `main`, no holdout leakage, GPU VRAM cleanup, read-only source data). Sync these into AI Studio Build's global project slot.
4. **Build-First Daily Quota, 16:00 Failback & Hard Stop**: AI Studio Build quota resets **daily at 16:00 local time (UTC+8 / 00:00 PT)** (use-it-or-lose-it) — always prioritize exhausting Build first (all heavy tasks + batched bundles of light tasks); use Gemini Web only for Gemini-exclusive tools (`Deep Research`/`Canvas`/Search/media), single quick low-latency checks, or failover after Build's daily quota runs out. After failing over to Gemini, once local time passes the next **16:00** reset boundary and the current Gemini milestone cleanly wraps up, **fail back to AI Studio Build** for subsequent heavy/batched work. If **both** pools exhaust → save `HANDOFF.md` / `ORCHESTRATOR_MISSION.md` and STOP (never fall back to local Antigravity coding).
5. **Stop & Teardown Criteria**: Quantitative/clear completion condition + mandatory teardown (`web_build_instructions(action="reset")` or `clear_project` + update `HANDOFF.md`).

**Do NOT hardcode** low-level MCP tool arguments, 120s polling loops, Plan B rescue mechanics, `watch_worker.py` / `schedule` intervals, or secondary-monitor rules into the prompt — the model already has `web-supervisor` and can adapt autonomously.

## 3. Minimal Launch Prompt Template

```markdown
/web-orch
先按 `session-handoff` 完整读取并核验交接文档：`<path/to/HANDOFF.md>`

项目硬红线：
- <red line 1>
- <red line 2>

执行底线：优先把 AI Studio Build 当日额度用满（每日 16:00 重置；重活及批量轻活打包派 Build；仅 Gemini 独占能力、单次极轻秒回或 Build 日额耗尽后转 Gemini；转 Gemini 后跨过下一个 16:00 且当前里程碑收口即切回 Build）；双池均耗尽则更新 HANDOFF.md 立即停机汇报，禁止本地代写业务源码。
完成判据：<clear stop condition>；收尾时清空 AI Studio 全局项目槽位（`clear_project`）并更新 `HANDOFF.md`。
```
