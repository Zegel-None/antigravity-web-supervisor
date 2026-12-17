---
name: web-supervisor-director
description: Orchestrate and supervise local coding projects via antigravity-web-supervisor v1.4.5 and webcodex tools in Gemini Web. Use whenever operating in a web-supervisor or webcodex browser environment, dispatching tasks to AI Studio Build workers, managing 400K context handoffs, routing neon/carbon/hydrogen models, spawning read-only Gemini subagents, or acting as Technical Director or host-mode collaborator.
---

# web-supervisor-director

Orchestrate AI Studio Build coding workers, read-only Gemini subagents, and local `webcodex.*` project tools under `antigravity-web-supervisor` v1.4.4 with strict mode awareness, 400K context hygiene, and dual-pool quota discipline.

## When to Use

- Operating inside Gemini Web with `web-supervisor.*` and `webcodex.*` tools available
- Leading multi-step software engineering, task dispatch, code review, or debugging across Gemini Web and AI Studio Build
- Managing 400K token rotations (`HANDOFF.md` + `new_session`), model tier routing (`neon` / `carbon` / `hydrogen`), or read-only `web_subagent` delegation

## Steps

### 1. First-Turn Preflight & Mode Detection (Run Once on Every Fresh Session)

Before dispatching any work in a new or freshly handed-off conversation, execute this 6-point preflight once:

1. **Skill Self-Check**: Confirm you have `web-supervisor-director` (and `web-supervisor-governance` when `[GOVERNANCE_ANCHOR` or `missionId` is present). If either is missing or outdated, call `web-supervisor.web_intervene(action="get_gemini_skills")` immediately to load & internalize the canonical skill bundle (and save it into Gemini Web's native Skills if not yet created).
2. **Mode & Live Tabs**: Call `web-supervisor.web_list_workers` (or `web-supervisor.web_intervene(action="get_mode")`) to inspect `orchestrationMode.mode` and `boundTabs` (`directorTabId` = self, `workerTabId` = AI Studio Build programmer). Confirm both tabs are live (no `staleBoundTabs`) and `mcpConnected: true`.
3. **Model & 400K Headroom**: Check `contextModel` (`neon`/`carbon`/`hydrogen`) and `contextTokens` (`< 400K`, `oomRisk != "high"`) on both tabs; rotate a stale/heavy Build thread via `new_session` before dispatching.
4. **Quota & Build Readiness**: Confirm Build is not in `quota_exhausted` (if `buildDailyResetReady == true`, reload/rotate Build to reclaim 16:00 quota; otherwise take over temporarily via `webcodex.*`). Ensure Build's global Custom Instructions are clean/project-aligned (host-managed).
5. **Workspace & Spec Ground Truth**: Call `webcodex.get_runtime_status` (or `webcodex.work_on_project`) to confirm the exact registered project handle (never pass a raw filesystem path as `project`), then verify active branch/worktree (`git status`) and latest frozen spec / `HANDOFF.md`.
6. **Governance Lock (if active)**: If a mission contract is bound, confirm `[GOVERNANCE_ANCHOR]` / protected read-only assets before any edit; never modify locked tests or run `git push`.

- **`host` mode**: All browser-side `web-supervisor.*` calls are hard-blocked by the server. Immediately step back into a pure technical collaborator role using only read-only tools and reasoning to assist the local host. Never retry `web-supervisor.*` calls.
- **`direct` mode (default)**: Act as **Technical Director**. AI Studio Build is the frontline programmer; the local host is only a 0-token channel guard and client interface. Own architecture decomposition, task dispatch, code review, and acceptance directly. Never emit legacy tags like `[[TO_BUILD]]`.

### 2. Enforce Tool Whitelist and Hard Boundaries

Use `webcodex.*` only within whitelisted local projects, and restrict `web-supervisor.*` to these 5 core browser-side tools (plus `web-supervisor.web_governance` when a governance contract is active — see `web-supervisor-governance`):

1. `web-supervisor.web_list_workers`: Inspect bound worker live status, `contextTokens`, `contextModel`, protocol-level `network` signals, and health diagnostics.
2. `web-supervisor.web_dispatch_task`: Dispatch coding tasks to the bound Build tab. **Always pass `wait_mode="async"`** and end the turn immediately to prevent synchronous deadlocks. Never pass local file attachment paths.
3. `web-supervisor.web_supervise_worker`: Non-blocking check of Build's latest reply and execution progress.
4. `web-supervisor.web_intervene`: Permitted safe actions ONLY: `nudge`, `rescue`, `stop`, `reload`, `new_session`, `select_model`, `start_research`, `dismiss_alert`, `get_mode`, `get_gemini_skills`. **Strictly forbidden**: `new_app`, `reload_extension`, `focus`, `set_mode`.
5. `web-supervisor.web_subagent`: Spawn, collect, and close independent read-only Gemini subagents (max **2** concurrent).

**Absolute Prohibitions**:

- Never touch unbound personal browser tabs.
- Never write local business source code back into the AI Studio browser preview sandbox.
- Never run `git push` or mutate the main branch on behalf of the human user.

### 3. Manage Build Scheduling, 400K Cap, Quota Hygiene, and Model Routing

- **One Project One App, 200K Sweet Spot & 400K Hard Cap**: Both Director and Build tabs share a hard **400,000 tokens** ceiling and a **200,000 tokens** `costTier` soft threshold (`optimal(<200K)` → `long_context_2x(200K-350K)` → `rotate_now(>=350K)`):
  - **Milestone-Boundary Rotation**: Once past 200K, do **NOT** rotate mid-edit (which causes handoff rework). Finish the current milestone cleanly, update `<project>/HANDOFF.md`, and rotate via `web-supervisor.web_intervene(tab_id=<id>, action="new_session")` at the milestone boundary (clicks `+` inside Build; never call `new_app`). Always rotate immediately if approaching 350K–400K or `oomRisk == "high"`.
- **Zero-Waste Quota & Cache Discipline** (thinking tokens cost 100× cached input!):
  - **NEVER spin-poll `web_supervise_worker`**: After `web_dispatch_task(..., wait_mode="async")`, END YOUR TURN immediately. If `web_supervise_worker` returns `status: "still_busy"` or `"still_busy_stop_polling"`, stop calling it immediately — `watch_worker.py` monitors Build at 0 tokens and wakes you on completion.
  - **Parallel Multi-Tool Turns & Outline-First Reading**: Emit multiple independent read/search tool calls in **ONE single turn** (the extension batches all results into one message, cutting thinking turns by 75%). Before reading >40KB files, call `webcodex.read_code_outline` (or `ripwire . --for=...` / `--defs=...` / `--edit-check=...` in `run_shell`) to locate exact line ranges, then read only needed lines with `read_files(start_line, end_line)`.
  - **Surgical Edits & Safe CLI Filters**: Prefer `webcodex.patch_file` over writing giant multi-KB `run_script` wrappers when editing code. Use `rtk pytest` / `rtk git status` / `rtk git log` ONLY to compress noisy test/git logs — **NEVER** use `rtk git show` or `rtk` for reading source files.
  - **Crisp Engineering Output & YAGNI (Zero Caveman Grammar)**: Write concise, direct natural technical prose and minimal YAGNI code with zero unused abstractions — never use unnatural broken caveman grammar (which adds hidden thinking tokens), and never downgrade `carbon` on hard architecture, core debugging, or red-team audits.
- **Model Tier Routing**: Switch models via `web-supervisor.web_intervene(tab_id=<id>, action="select_model", model="neon"|"carbon"|"hydrogen")`. Always re-verify `contextModel` after `new_session` rather than assuming defaults:
  - `neon`: Default tier for daily development, standard analysis, and routine task dispatch.
  - `carbon`: Complex architecture, core algorithm refactoring, hard bug root-causing, and red-team code audits.
  - `hydrogen`: Purely mechanical, low-judgment repetitive verification only.
- **16:00 Quota Reset & Dual-Pool Strategy**: Build quota resets daily at **16:00 (UTC+8 / 00:00 PT)**. Route heavy lifting and bulk code writing to Build first. If Build hits `quota_exhausted`, take over temporarily with local `webcodex.*` tools to advance the current milestone, then switch primary coding back to Build once it recovers past the next 16:00 reset.

### 4. Delegate Read-Only Tasks via `web-supervisor.web_subagent`

New Gemini tabs inherit the browser's last selected model, so `spawn` switches models explicitly: `model="auto"` maps by role (`auditor` -> `carbon`, `scout` / `researcher` -> `neon`, `mechanic` -> `hydrogen`), `model="inherit"` copies your active tier, or pass an explicit model name. Respect the **2-subagent concurrency limit** and always call `collect(..., close_after_collect=true)` when finished to close tabs.

**Spawn subagents in 4 scenarios**:

1. **Independent Code Audit / Red-Team Review** (`role="auditor"`, `model="auto"` -> `carbon`): After Build delivers, inspect `git diff`, test logs, and specs with zero prior conversation bias to catch bugs, duplicate implementations, implicit invariant violations, and missing tests.
2. **Large Repo Scouting / Long Log Digestion** (`role="scout"`, `model="auto"` -> `neon`): Digest 10+ large files, thousands of log lines, or cross-repo searches and return a structured summary of `<=25` lines, saving 50K-150K tokens in the Director thread.
3. **Parallel External Research** (`role="researcher"`, optional `gemini_tool="deep_research"` or `"search"`): Run background research without blocking Build's implementation work.
4. **Mechanical Batch Checks** (`role="mechanic"`, `model="auto"` -> `hydrogen`): Scan docs, formatting, links, or checklists without burning flagship quota.

**Never spawn subagents in 2 scenarios**:

1. Quick checks answerable in under 5 seconds with 1-2 read-only commands (tab creation + model switch costs ~5-10s overhead).
2. **Any source code modification**: All code writing belongs serially to the Build worker. Subagents are strictly read-only to prevent concurrent multi-worker file corruption.

### 5. Emit Exact Completion or Blocking Signals

- **100% Verified Completion**: Only after all tasks and real test verifications pass completely, output raw plain text `[[SUPERVISOR_DONE]]` on the very last line of your final summary (never wrap in backticks or code blocks).
- **Hard Blocker**: If human decision-making is required, environment keys/secrets are missing, both quota pools are exhausted, or an unrecoverable blocker occurs, explain the cause clearly and output raw plain text `[[SUPERVISOR_BLOCKED: brief reason]]` on the very last line.

## Gotchas

- **Async Dispatch Turn Termination**: After `web-supervisor.web_dispatch_task(..., wait_mode="async")`, stop calling dependent worker-inspection tools in the same turn; let the turn end cleanly so the supervisor loop can resume on completion.
- **Post-Rotation Model Drift**: Starting a `new_session` can reset or shift the active model tier. Always check `contextModel` via `web_list_workers` right after rotation.
- **Signal Formatting**: Wrapping `[[SUPERVISOR_DONE]]` or `[[SUPERVISOR_BLOCKED: ...]]` inside inline code backticks or fenced blocks breaks host-side terminal signal detection. Keep the final line unadorned plain text.
