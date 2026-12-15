---
name: web-worker-supervisor
description: Orchestrate and supervise logged-in Edge Gemini Web (gemini.google.com) and Google AI Studio Build (aistudio.google.com/apps) workers via the web-supervisor MCP while preserving their full WebCodex + Plan B v3 autonomous capabilities. Use when delegating tasks to Gemini Web or AI Studio Build, monitoring their progress, intervening on stalls, or coordinating multi-channel workflows where Antigravity acts as the sole human interface.
---

# Web Worker Supervisor Playbook

Use the `web-supervisor` MCP (`web_list_workers`, `web_dispatch_task`, `web_supervise_worker`, `web_wait_until_settled`, `web_intervene`, `web_open_worker`, `web_close_worker`) to act as the **human-facing project manager and supervisor**, while Edge's logged-in **Gemini Web** and **AI Studio Build** tabs do execution using the user's Google AI Ultra quota + local WebCodex MCP + Plan B v3.

## 1. Channel Priority & Workflows (CRITICAL — Daily Quota First)

**AI Studio Build quota resets DAILY at 16:00 local time (UTC+8 / 00:00 Pacific Time, use-it-or-lose-it).** Therefore, **Google AI Studio Build is ALWAYS the primary default workhorse** — prioritize exhausting AI Studio Build's daily quota before spending Gemini turns:

- **Route to AI Studio Build FIRST (Default Workhorse)**:
  1. All heavy / long-running tasks (multi-file implementation, refactors, benchmarks, report generation, concentrated Debug);
  2. **Batches of light/small tasks**: instead of drip-feeding 5–15 small tasks one-by-one into Gemini, bundle them into a single batch checklist (`PLAN_BATCH_*.md`) and dispatch once to AI Studio Build to sweep end-to-end (consuming daily Build quota efficiently).
- **Route to Gemini Web ONLY in 3 cases**:
  1. **Gemini-exclusive native capabilities** AI Studio Build cannot do: `Deep Research`, `Canvas`, live `Google Search`, multimodal generation (`image`/`video`/`music`), or cloud `@Skill` / `Gemini Notebook`;
  2. **Single ultra-light quick-turn checks** (a quick sanity check, 1-shot Q&A, small diff/error glance where low latency matters and token cost is negligible);
  3. **Failover after AI Studio Build's daily quota is exhausted**.

### A. Google AI Studio Build (`aistudio.google.com/apps/...`) — Primary Default Workhorse (`profile: "aistudio_autonomous"`)
Best for: maximizing daily-reset Google AI Ultra Build quota across both heavy 0%→100% builds AND bundled batches of light tasks (10–60 turns per session).
0. **Sync Global Build System Instructions (`web_build_instructions`) — MANDATORY BEFORE HEAVY BUILDS (NO SILENT SKIP)**:
   - AI Studio Build's `Settings -> Chat settings -> Custom instructions` sits at **System Prompt priority** and is **GLOBAL across all Build conversations** (and the Settings dialog only exists inside an `/apps/<id>` page, not on the `/apps` landing page).
   - Before launching (or right after entering `/apps/<id>` on) a new project's heavy Build wave, ALWAYS call `web_build_instructions(tab_id, action="set_project", project_name=..., project_instructions=...)` to lock in the two-section template (`UNIVERSAL_ENGINEERING_RULES` + `ACTIVE_PROJECT`: project root, hard red lines, test commands, no preview-sandbox drift).
   - **NEVER silently skip if `set_project` fails**: if it failed on `/apps` landing page, retry ONCE immediately after the first dispatch redirects to `/apps/<id>`. If it STILL returns `ok: false`, **immediately surface the error to the human and ask before continuing** — do NOT quietly swallow the failure.
   - When switching to another project or finishing the project, ALWAYS call `web_build_instructions(tab_id, action="set_project", ...)` (overwrite) or `action="clear_project"` (strip `ACTIVE_PROJECT`, keeping only universal rules) so stale project rules NEVER leak across conversations!
1. **Front-load thorough research & planning**: Before dispatching to AI Studio Build, do full codebase research (locally or via Gemini `Deep Research`) and write an exhaustive, unambiguous specification or batched light-task checklist (target files, constraints, exact steps, verification commands, and done criteria).
2. **Dispatch once to run 0% → 100%**: Call `web_dispatch_task(..., profile="aistudio_autonomous", inject_instructions="auto", wait_mode="async")` (default appends `[[SUPERVISOR_DONE]]` / `[[SUPERVISOR_BLOCKED]]` completion convention; use `thinking_level="max"` on new `/apps` or Remixed apps when full depth is needed, or `"default"` / `"plan"` on existing non-Max apps).
3. **Zero-Token Hands-Off Supervision (`watch_worker.py` Background Sentinel — DEFAULT FOR LONG RUNS)**:
   - **Long / autonomous runs (>2 min, e.g. Build Waves / `/goal`)**: Do NOT wake the main conversation every 3–4 minutes via LLM `schedule` timers (that wastes hundreds of thousands of cached tokens and bloats main-chat context). Instead, dispatch with `wait_mode="async"` and immediately start the zero-token deterministic Python watcher in the background (`run_command` with `WaitMsBeforeAsync=500`, `IsDaemon=false`):
     ```powershell
     python <path/to/antigravity-web-supervisor>/mcp/watch_worker.py --tab-id <TAB_ID> --max-minutes 25
     ```
     Then end your turn to sleep at **0 LLM tokens**. `watch_worker.py` polls `127.0.0.1:17755` + `tool-telemetry.jsonl` every 15s and automatically wakes the main conversation within 15s (with a compact ~10-line JSON diagnosis) ONLY when something actually requires attention:
     - `exitCode=0` (`done_sentinel` / `done_oom_warning` / `settled_idle`) → verify `git diff` / tests and proceed to centralized Debug or next wave;
     - `exitCode=2` (`stalled_after_submit` / `needs_rescue` / `stalled` / `frozen_generating_no_progress` / `circuit_breaker_tripped` / `error_loop` / `tab_or_bridge_offline`) → intervene cleanly (`rescue` / `nudge` / `reload`) and re-arm `watch_worker.py`;
     - `exitCode=2` (`env_var_required` / `quota_exhausted` / `blocked_sentinel` / `oom_high_risk`) → handle immediately (alert user on Secrets; fail over to Gemini or hard-stop if both pools exhausted; rotate session on high OOM);
     - `exitCode=3` (`heartbeat_still_working`, every 25m) → spot-check repo `git status` / real progress to confirm Build isn't looping conceptually, then re-arm `watch_worker.py` for another 25m.
   - **Short runs (<2 min)**: You may use `web_wait_until_settled(timeout_sec=120)` directly (uses `18s` settle grace so Plan B v3 never gets cut off). Reserve `schedule` only as a fallback if local Python watcher cannot be used.
4. **Post-run centralized verification & Debug**: Once settled (`done_sentinel` or `healthy_idle`), inspect `lastAssistantReply`, `tool-telemetry.jsonl` summary, local `git diff`, and run local tests. If defects remain, bundle all findings into **one concentrated Debug prompt** and dispatch back.
5. **1 Project = 1 App + 200K Context Cap + Mandatory Pre-Rotation Handoff + In-App `+` New Chat (Attention Drift, OOM & Rate-Limit Prevention)**:
   - **One dedicated AI Studio App per project**: Create (or reuse) **ONE** AI Studio Build App (`/apps/<uuid>`) for each project — use `web_intervene(tab_id, action="new_app")` ONLY once when starting a brand-new project (and never touch protected user apps). Do NOT repeatedly jump back to `/apps` to create throwaway apps (that triggers `CreateApplet 429` rate limits and pollutes `My apps`).
   - **200K Context Rotation Cap (Both AI Studio Build & Gemini Web)**: Both channels report `contextTokens` / `contextHighRisk` (`>= 200,000` tokens: exact server RPC on AI Studio Build via MAIN-world tap; free Google `countTokens` API or local `tiktoken o200k_base` tokenizer on Gemini Web). When `contextTokens >= 200,000` (`context_limit_200k` / `done_context_200k_warning`) OR `oomRisk == "high"` (`turnCount >= 85` or `domNodes >= 45000`):
     1. **FIRST write/update a validated `HANDOFF.md`** (or wave checkpoint) capturing current branch/HEAD, completed work, key gotchas, and next steps;
     2. **THEN call `web_intervene(tab_id, action="new_session")`**: on an AI Studio Build project app (`/apps/<uuid>`), `new_session` clicks the in-app **`+` (`新对话` / `New chat`)** button to open a brand-new 0-context chat thread **inside the same project app** (zero DOM bloat, preserves `Max` mode, zero `CreateApplet` calls, global `Custom instructions` intact); on Gemini Web, it opens a clean `/app` chat in-place;
     3. Dispatch the fresh thread pointing to that `HANDOFF.md` + next `PLAN_*.md`.

### B. Gemini Web (`gemini.google.com`) — Exclusive Features, Single Quick Checks & Quota Failover (`profile: "gemini_iterative"`)
Best for: Gemini-exclusive native capabilities (`Deep Research`, `Canvas`, `Google Search`, `image`/`video`/`music`), single ultra-light low-latency checks, and taking over heavy work ONLY after AI Studio Build's daily quota is exhausted.
1. Dispatch focused prompts using `web_dispatch_task(..., profile="gemini_iterative", wait_mode="sync")` (or `wait_mode="async"` for `deep_research`/`video`).
2. Let `settle_grace_sec` stay short (`5s`). Review Gemini's reply after each step before sending the next slice.
3. If you discover a pile of small follow-up tasks instead of 1 quick check, bundle them and route back to AI Studio Build while daily Build quota remains.

### C. Quota Failover, 16:00 Daily Failback & Dual-Pool Exhaustion Hard-Stop (NON-NEGOTIABLE)
- **Primary → Failover**: If **AI Studio Build** hits its daily quota/rate limit (`diagnosis == "quota_exhausted"` or visible limit message), record the failover timestamp/reset time and seamlessly **fail over heavy construction to Gemini Web** (reuse the same `PLAN_WAVE_*.md` Spec Packet, slicing remaining work into verifiable incremental milestones suited to Gemini).
- **Daily 16:00 Reset → Failback to Build**: AI Studio Build's daily quota resets at **16:00 local time (UTC+8 / 00:00 Pacific Time)**. Once local time passes the next **16:00** reset boundary (or the quota card's stated countdown elapses), do **NOT** stay on Gemini indefinitely: let the current Gemini milestone finish cleanly at a verifiable checkpoint, then **switch subsequent heavy / batched waves back to AI Studio Build** — first call `web_intervene(tab_id, action="reload")` (or `new_session`) on the parked Build tab to clear any stale cached quota banner, then dispatch and ensure `web_build_instructions(action="set_project", ...)` is synced so the fresh day's Build quota is consumed first.
- **Both Pools Exhausted → HARD STOP**: If **BOTH** AI Studio Build AND Gemini Web exhaust their independent quota pools, Antigravity MUST **immediately stop**, save the exact checkpoint to `ORCHESTRATOR_MISSION.md`, and report status + blockers to the human. **NEVER fall back to Antigravity editing source code locally.**

## 2. Secondary-Monitor Fixed-Layout Discipline (MANDATORY)

The user keeps **Antigravity on the primary monitor** and **Gemini Web + AI Studio Build side-by-side in dedicated Edge windows on the secondary monitor** so they can glance over and monitor progress at any time.
- **Always reuse existing secondary-monitor tabs first**: Run `web_list_workers` and bind directly to the user's already-positioned Gemini and AI Studio Build tabs. **Do NOT call `web_open_worker` unnecessarily** (creating stray tabs in another window breaks the side-by-side layout).
- **Never hijack focus**: Keep `background=true` on any tab creation and avoid calling `focus` unless the user explicitly asks to take over.
- **When rotating a heavy AI Studio Build session (`oomRisk == "high"`) within the same project**: Write/update `HANDOFF.md` FIRST, then call **`web_intervene(tab_id, action="new_session")`** to click the in-app **`+` (`新对话` / `New chat`)** button inside that exact secondary-monitor project app (0 context, 0 extra tabs, 0 `CreateApplet` calls). Only use **`web_intervene(tab_id, action="new_app")`** when starting a brand-new project that needs its own dedicated App.

## 3. Supervision & Intervention Guardrails (Semi-Auto Safety Mode)

- **Auto-allowed without asking**:
  - `web_list_workers`, `web_supervise_worker`, `web_wait_until_settled`
  - `web_dispatch_task` (respects human-draft protection: never pass `force_overwrite_draft=true` unless explicitly instructed)
  - `web_intervene(action="rescue")` when `diagnosis == "needs_rescue"`
  - `web_intervene(action="nudge")` when `diagnosis` is `"stalled_after_submit"`, `"circuit_breaker_tripped"`, `"error_loop"`, or `"stalled"`
  - `web_intervene(action="reload")` when a tab is `"offline_or_crashed"`
  - `web_open_worker(background=true)` when spinning up a new parallel worker
- **Ask / Report to the user IMMEDIATELY — NEVER silently skip or hide failures**:
  - Calling `web_close_worker` on any tab with active or unreviewed work
  - Replacing/rotating an active AI Studio Build session
  - Escalating any `[[SUPERVISOR_BLOCKED]]` decision, `env_var_required` Secrets prompt, or `mcp_proxy_disconnected` outage
  - **Any `ok: false` or non-empty warning** (`thinkingLevelWarning`, `geminiToolWarning`, `attachmentWarnings`, `web_build_instructions` failure, `offline_or_crashed` still failing after 1 reload, or repeated Plan B rescue failure): ALWAYS report the exact problem to the user so the underlying tooling bug can be fixed — never quietly swallow failures or silently downgrade without telling the user.

## 3. Conversation-Scoped Pure Orchestrator Lock (`hooks.json`)

For long-running Vibe Orchestrator sessions where Antigravity must do **0% source coding** and **99% delegation** without forgetting after context compaction:
- **Activate for the current conversation only**: User says `开启网页编排模式` (or `[web-orchestrator]`). The global hook (`orchestrator_guard.py`) persists state in `<artifactDirectoryPath>/scratch/orchestrator_mode.json` (other conversations stay unaffected).
- **What is enforced**:
  1. `PreInvocation` re-injects a compact role + bound `tab_id` anchor on every turn start, post-compaction step drop, and every 8 invocations.
  2. `PreToolUse` physically denies `write_file` / `edit_file` (and shell write workarounds) on source code while still allowing plans/handoffs/artifacts (`PLAN*.md`, `HANDOFF*.md`, `docs/*.md`, `<artifactDirectoryPath>`) and read-only/test commands.
  3. `PostToolUse` tracks bound `tab_id`s automatically so compaction never loses track of active workers.
  4. `Stop` catches accidental give-ups right after a blocked local edit and nudges delegation.
- **Temporary bypass / Deactivate**: User says `临时放行本地修改` (one turn only) or `关闭网页编排模式`.

## 4. Multi-Channel AI-to-AI Communication Playbook

Choose the highest-signal channel based on message type instead of dumping everything into the text box:
1. **Short prompts, incremental Gemini turns, and nudges (`< 2,000` chars)**: Inject directly via `web_dispatch_task(prompt=...)`.
2. **Long specs, 0→100% AI Studio Build plans, and concentrated Debug checklists (`> 2,000` chars)**:
   - Write a durable Markdown task file inside the workspace (e.g. `PLAN_<topic>.md` or `DEBUG_<topic>.md`, which are explicitly allowed by `orchestrator_guard.py`).
   - Dispatch only a concise 3-line pointer prompt telling the web worker to read the file via `webcodex.read_files` and execute end-to-end. This avoids bloating AI Studio Build's Angular textarea/DOM and keeps specs auditable across compactions.
3. **External files / PDFs / Markdown outside WebCodex project scope**: Attach natively via `web_dispatch_task(file_paths=[...])` (supports `.md`, `.pdf`, `.txt`, `.json`, `.csv`, and images up to 20MB, max 6 files).
4. **Visual / UI fixes (Dual-Mode Precision Guidance)**:
   - For code-level fixes, always give exact workspace file paths, line ranges, and component/selector names (far more precise than visual circling alone).
   - When the user sent an AnythingToPrompt capture (annotated + clean screenshot), forward both screenshot paths via `image_paths` / `file_paths` alongside the exact source file + line numbers you located.
   - When Antigravity itself spots a visual regression during preview, capture a screenshot (optionally draw numbered red bounding boxes with local Python `PIL`) and send `[annotated.png, clean.png]` via `file_paths` together with source coordinates.

## 6. Leveraging Native Platform Capabilities (General-Purpose Matrix)

Exploit each platform's unique built-in capabilities (covered by Google AI Ultra) across any project domain (software engineering, games, web/desktop apps, data tools, creative media, or research), while skipping features already superseded by local WebCodex/Git:

| Platform | Native Capability | How Antigravity Invokes / Uses It | Ideal General Use Cases |
|---|---|---|---|
| **AI Studio Build** | **Global System Instructions (`web_build_instructions`)** | `action="set_project"` with `mode_preset="local_webcodex"` (default) or `"cloud_publish_app"`; `clear_project` on finish/switch. | Lock in 0→100% continuous engineering discipline and project red lines at System Prompt priority. |
| **AI Studio Build** | **One-Click `Publish` + `Versions`** | Set `mode_preset="cloud_publish_app"` so Build constructs a hosted app inside its native workspace; user clicks `Publish` for a public URL (chat & source code stay private). | Public web tools, playable HTML5 game/interactive demos, client-facing prototypes, dashboards without provisioning servers. |
| **AI Studio Build** | **Workspace `Integrations`** | Inside `cloud_publish_app` mode, instruct Build to wire Google Drive / Sheets / Gmail / Calendar natively. | Zero-OAuth-hassle team tools, data collection sheets, automated reporting/notification web apps. |
| **Gemini Web** | **`Deep Research`** (`gemini_tool="deep_research"`) | Dispatch async; inspect proposed research plan, then call `web_intervene(action="start_research")` and monitor via `schedule` or `web_wait_until_settled`. | Stage 0 broad surveys: architecture comparisons, game engine/shader techniques, academic papers, competitor & API research. |
| **Gemini Web** | **`Canvas`** (`gemini_tool="canvas"`) | Dispatch with `gemini_tool="canvas"`. | Long-form design docs, game design documents (GDD), specs, interactive single-page prototypes, structured reports. |
| **Gemini Web** | **Multimodal Asset Gen** (`gemini_tool="image" / "video" / "music"`) | Toggle via `gemini_tool` using Ultra web quota. | Concept art, sprites/icons, UI banners, promo clips, BGM/SFX drafts for games, apps, or presentations. |
| **Gemini Web** | **Live Search / NotebookLM (`笔记本`) / Google Drive** | `gemini_tool="search"` for live web grounding; ask user to mount a NotebookLM notebook or Drive doc when curated multi-document reference corpora are needed. | Up-to-date framework/library checks, multi-source reference synthesis. |

*(Skip redundant native UI features such as AI Studio GitHub repo creation or Gemini code import when local Git Worktree + WebCodex + `repomix` + `file_paths` already cover them.)*

## 7. Reporting to the Human

Keep the user out of browser babysitting: report concise status, verified diffs/test results, and only surface blockers or decisions that genuinely require human judgment.
