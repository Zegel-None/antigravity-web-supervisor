---
name: web-orch
description: Dual-mode slash command (/web-orch) for Web-Orchestrated development via AI Studio Build & Gemini Web. In an existing discussion, writes a validated session-handoff HANDOFF.md and emits a minimal new-chat launch prompt; in a fresh chat, activates the pure orchestrator lock, loads HANDOFF.md, syncs AI Studio Build project instructions, and starts supervising web workers.
---

# Web Orchestrator Launcher (`/web-orch`)

Invocable directly via `/web-orch`. Automatically chooses between **Old-Chat Handoff Mode** and **New-Chat Launch Mode**.

## 1. Mode Selection

- **Mode A — Old Chat → Handoff & Prompt Generator** (the current conversation already has substantial planning/discussion, OR the user asks to hand off / generate a prompt for a new chat):
  1. Follow the `session-handoff` skill to write (or update) `<project-root>/HANDOFF.md` and validate it with `validate_handoff.py` (0 secrets, all required sections complete).
  2. Emit a **compact launch prompt** (copy-pasteable into a fresh chat) containing **ONLY** the 5 mandatory elements below — do NOT bloat it with tool parameters or workflow minutiae already covered by `web-worker-supervisor`.
- **Mode B — New Chat → Start Orchestrating** (fresh conversation, OR user pasted a launch prompt / `HANDOFF.md` path):
  1. Ensure the conversation-scoped pure orchestrator lock (`orchestrator_guard.py`) is active.
  2. If a `HANDOFF.md` path is provided, follow `session-handoff` RESUME checklist (`git status`, branch/HEAD check, read gotchas) before dispatching.
  3. Follow `web-worker-supervisor`: bind secondary-monitor tabs via `web_list_workers`, write project red lines into AI Studio Build via `web_build_instructions(action="set_project", ...)`, and execute with 0% local source coding.

## 2. The 5 Mandatory Elements of a Launch Prompt (Write These — Leave the Rest Flexible)

Every generated new-chat launch prompt **MUST** include these 5 items (without them, guardrails or handoff continuity will break):

1. **Line-Start Lock Trigger**: First line starts with `/web-orch` or `开启网页编排模式` (optionally prefixed with `/goal ` for long autonomous runs). Must be at line start so `orchestrator_guard.py` activates cleanly without false positives.
2. **Ground-Truth Entry Pointer**: Exact path to `HANDOFF.md` (or project root + 1-sentence goal if starting from scratch).
3. **Project Hard Red Lines**: Non-negotiable constraints the model cannot guess (e.g., never merge/push `main`, no holdout leakage, GPU VRAM cleanup, read-only source data). Sync these into AI Studio Build's global project slot.
4. **Dual-Pool Quota Failover & Hard Stop**: AI Studio Build exhausted → fail over to Gemini Web; **both** pools exhausted → save `HANDOFF.md` / `ORCHESTRATOR_MISSION.md` and STOP (never fall back to local Antigravity coding).
5. **Stop & Teardown Criteria**: Quantitative/clear completion condition + mandatory teardown (`web_build_instructions(action="clear_project")` + update `HANDOFF.md`).

**Do NOT hardcode** low-level MCP tool arguments, 120s polling loops, Plan B rescue mechanics, `schedule` intervals, or secondary-monitor rules into the prompt — the model already has `web-worker-supervisor` and can adapt autonomously.

## 3. Minimal Launch Prompt Template

```markdown
/web-orch
先按 `session-handoff` 完整读取并核验交接文档：`<path/to/HANDOFF.md>`

项目硬红线：
- <red line 1>
- <red line 2>

执行底线：AI Studio Build 额度用尽切 Gemini 接力；双池均耗尽则更新 HANDOFF.md 立即停机汇报，禁止本地代写业务源码。
完成判据：<clear stop condition>；收尾时清空 AI Studio 全局项目槽位（`clear_project`）并更新 `HANDOFF.md`。
```
