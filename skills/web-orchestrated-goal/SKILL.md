---
name: web-orchestrated-goal
description: Transform any ordinary software engineering, research, or recursive optimization goal into a long-running Web-Orchestrated /goal blueprint where Antigravity acts strictly as the 0%-coding Orchestrator (Architect, Spec Author, Supervisor, Verifier, Human Liaison) and delegates 99% of implementation to Edge AI Studio Build (0-to-100% deep-spec autonomous batches) and Gemini Web (incremental analysis, reviews, and error dissection). Use when preparing a project brief, writing a long-running /goal prompt, or converting a direct coding prompt into a compaction-resilient web-delegated construction plan.
---

# Web-Orchestrated Goal Blueprint Skill

Use this skill whenever the user has an ordinary project goal, research plan, or `/goal` prompt and wants to convert it into a **compaction-resilient, zero-DIY-coding, web-delegated execution workflow** powered by `web-supervisor` MCP + `orchestrator_guard.py` (`hooks.json`).

## 1. Core Role Split & Quota Failover Policy (Never Violate)

| Role | Owner | Allowed Actions | Forbidden Actions |
|---|---|---|---|
| **Orchestrator / Human Liaison** | **Antigravity** (locked via `开启网页编排模式`) | Research codebase, internalize external docs, write `ORCHESTRATOR_MISSION.md` & per-wave `PLAN_*.md` / `DEBUG_*.md`, dispatch & supervise web workers, inspect `git diff` / logs / telemetry, run read-only checks & test verification, report to human. | Directly editing source code (`write_file` / `edit_file` / shell writes to code), bypassing `PreToolUse` lock, skipping post-run verification, **or taking over coding when web quotas run out**. |
| **Primary Heavy Builder (0% → 100%)** | **AI Studio Build** (`profile: "aistudio_autonomous"`) | Multi-file implementation, refactors, benchmark runs, worktree commits, writing tests & reports via WebCodex + Plan B v3. | Receiving vague 1-sentence prompts; running >80 turns in a single tab without `HANDOFF.md` rotation. |
| **Iterative Analyst / Reviewer + Quota Failover Builder** | **Gemini Web** (`profile: "gemini_iterative"`) | Error-case dissection, design trade-off review, incremental small-step edits, **AND taking over heavy construction in verifiable incremental slices whenever AI Studio Build's quota pool is exhausted**. | Blindly running 50 unreviewed turns without step checkpoints. |

**Hard-Stop Rule on Dual Quota Exhaustion**:
- If **AI Studio Build** runs out of quota → automatically fail over heavy construction to **Gemini Web** using the same `PLAN_WAVE_*.md` (chunked into verifiable slices).
- If **BOTH AI Studio Build AND Gemini Web** exhaust their independent quota pools → **HARD STOP immediately**: save the exact state/checkpoint in `ORCHESTRATOR_MISSION.md` and report to the human. **Never fall back to Antigravity coding locally.**

## 2. Step 0 & Core 4-Piece Long-Horizon Engineering Stack (Standalone Upstream Tools)

Always use standalone upstream open-source tools directly — never couple to or invoke tools from any unrelated project directory.

### Step 0: Pre-Flight Upstream Update Check (Mandatory Before Launching a New Long-Horizon Flow)
Before starting a new orchestrated project or major multi-wave `/goal`, run the pre-flight checker from your `antigravity-web-supervisor` checkout:
```powershell
& "<path-to-antigravity-web-supervisor>\scripts\check_toolchain_updates.ps1"
```
- Reports local vs. upstream GitHub/npm versions for `openspec`, `specify`, `bd`, `gitnexus`, `repomix`, `rtk`, `agnix`, and `MCP-SuperAssistant-G`.
- Pass `-AutoUpgrade` only when updating safe upstream CLIs; **never blindly overwrite `MCP-SuperAssistant-G`** without verifying `patch_extension.mjs` anchors first.

### Core 4-Piece Engineering Stack (High-Leverage Only — No Bureaucracy)
1. **Lightweight SDD (`openspec` for brownfield incremental / `specify` for greenfield)**:
   - Freeze ONLY 4 essentials into `docs/plans/PLAN_WAVE_<N>.md`: exact scope, hard red lines, interface contracts, and executable acceptance commands. Avoid bloated ceremony docs.
2. **Git-Native Task Dependency Graph (`bd` / Beads)**:
   - For multi-wave or multi-handoff projects (Build tab OOM rotation, Build→Gemini quota failover, Antigravity `/compact`), store tasks and `blocked-by` dependencies in `.beads/`. Any fresh worker tab simply runs `bd ready` to pick up cleanly without chat-history amnesia.
3. **Code Knowledge Graph (`gitnexus`)**:
   - **Pre-dispatch**: Antigravity runs `gitnexus` (`impact` / `context`) to compute exact affected files and call chains, embedding them directly into `PLAN_WAVE_<N>.md` (saves AI Studio Build 10–15 blind scouting turns and prevents DOM bloat).
   - **Post-wave verification**: Antigravity runs `detect_changes` on the worker's `git diff` to catch missed callers.
4. **Red-Green TDD + `RTK` (plus On-Demand `repomix` & `semgrep`)**:
   - Require every Build Spec Packet to follow **Red (failing verification test) → Green (implementation passes) → Full regression proof** before outputting `[[SUPERVISOR_DONE]]`.
   - Keep `rtk` output compression active in WebCodex shell commands to reduce Build DOM growth.
   - **On-demand only**: use `repomix --include "<subdir>"` + `web_dispatch_task(file_paths=[...])` when giving Gemini Web a whole subsystem for review/error dissection; use `semgrep` during final verification of auth/SQL/shell/filesystem changes.

## 3. Five-Step Goal Transformation Protocol

When transforming an ordinary user goal into a Web-Orchestrated Goal, execute ALL 5 steps:

### Step 1: Audit External Path & Environment Boundaries (Context Staging)
Web workers access files through WebCodex (`~p1`, rooted at the authorized project directory).
- Scan the user's goal for **any referenced path outside the WebCodex root** (e.g., Antigravity brain artifacts `C:\Users\...\brain\...\*.md`, Desktop files, or external datasets).
- Plan an explicit **Stage 0 (Context Staging)** task for Antigravity: copy or distill external plans/specs into the workspace under `docs/plans/` (or pass via `web_dispatch_task(file_paths=[...])`), and explicitly state which external data paths (e.g. `C:\RAG-Bench\...`) must be accessed via `webcodex.run_shell` rather than `webcodex.read_files`.

### Step 2: Decompose into Channel-Aligned Waves & Work Packets
Break the goal into **discrete, independently verifiable Waves** (each Wave targeting 15–50 WebCodex turns so AI Studio Build stays well below the ~120+ turn OOM cliff):
- **Design / Research / Asset / Strategy Waves** → assign to **Gemini Web (`gemini_iterative`)**:
  - Use `gemini_tool="deep_research"` (+ `web_intervene(action="start_research")`) for Stage 0 broad technology/architecture/market/mechanics research;
  - Use `gemini_tool="canvas"` for long-form specs, design documents, or interactive prototypes;
  - Use `gemini_tool="image" | "video" | "music"` when the project (e.g., web app, presentation, or game) needs concept art, UI/sprite assets, animations, or audio drafts via Ultra web quota.
- **Implementation / Multi-File Refactor / Hosted App Waves** → assign to **AI Studio Build (`aistudio_autonomous`)**:
  - For **local repository projects** (apps, services, games, libraries, CLIs): set `web_build_instructions(action="set_project", mode_preset="local_webcodex", ...)` → 1 complete Spec Packet `PLAN_WAVE_<N>.md` per Wave → 0%→100% autonomous execution → centralized Antigravity verification → 1 concentrated `DEBUG_WAVE_<N>.md` pass if needed.
  - For **hosted public web apps / demos / Workspace-integrated tools**: set `web_build_instructions(action="set_project", mode_preset="cloud_publish_app", ...)` so Build leverages native **`Publish`** (public URL with private code/chat), **`Integrations`** (Drive/Sheets/Gmail/Calendar), and **`Versions`**.
  - Always call `web_build_instructions(action="clear_project")` when finishing or switching projects.
- **Recursive Optimization Loops** (e.g., tune → eval → keep/revert):
  - Pair **Gemini Web** (diagnose `tune` error cases & propose 1 clean hypothesis per round) with **AI Studio Build** (implement hypothesis in worktree, run fast screen + full gate, update `RECURSIVE_LOG.md`, merge or revert).
  - Rotate to a fresh AI Studio Build tab every **2–3 rounds** or whenever `oomRisk` reaches `"medium"`/`"high"`.

### Step 3: Establish the Persistent Mission Ledger (Anti-Compaction Memory)
Because `orchestrator_mode.json` only stores a short goal summary, ALWAYS create a durable workspace file `ORCHESTRATOR_MISSION.md` (explicitly whitelisted by `orchestrator_guard.py`) containing:
1. **Hard Red Lines** (never violate across compactions: e.g., no `main` merge/push, no holdout leakage, GPU VRAM cleanup rules).
2. **Wave Checklist** (`Wave ID | Owner (Build/Gemini) | Spec Packet Path | Acceptance Command | Status`).
3. **Active Worker Table** (`Channel | tab_id | Current Packet | Turn Budget`).
4. **Stop Criteria** (exact quantitative/boolean exit conditions).

Update `ORCHESTRATOR_MISSION.md` after every Wave completes. After any `/compact`, read `ORCHESTRATOR_MISSION.md` first before acting.

### Step 4: Author Self-Contained Per-Wave Spec Packets (`PLAN_WAVE_<N>.md`)
Never dump a 5,000-character wall of text into the AI Studio Build textarea. Instead, Antigravity writes `docs/plans/PLAN_WAVE_<N>.md` with:
- **Context & Exact File Paths** (verified by Antigravity beforehand, including line ranges for key symbols).
- **Hard Constraints & Red Lines** (copied verbatim so the web worker cannot miss them).
- **Step-by-Step 0% → 100% Implementation Checklist**.
- **Exact Self-Verification Commands** (including `rtk` / `observe_jobs(wait_secs: 75)` / GPU VRAM cleanup reminders).
- **Done Output Format**: require the worker to output changed files, test outputs, metric table, and end with `[[SUPERVISOR_DONE]]` (or `[[SUPERVISOR_BLOCKED: reason]]`).

Then dispatch to AI Studio Build using only a **3-line pointer prompt**:
```text
请先用 webcodex.read_files 完整阅读项目内 docs/plans/PLAN_WAVE_1.md，严格按其中全部步骤、红线与自测命令从 0% 到 100% 一次性自主完成（不要中途停下来问我）。
全部测试通过并收尾后，输出精炼交付摘要（含改动文件、实测指标与命令结果）并在末尾附 [[SUPERVISOR_DONE]]。
```

### Step 5: Emit a Ready-to-Run `/goal` Orchestrator Prompt
Every transformed prompt MUST start with the activation trigger (`开启网页编排模式`) and include:
1. **Role & Guardrail Contract**: Antigravity stays 0%-coding orchestrator; all source edits go through `web-supervisor` MCP (`web_dispatch_task` / `web_wait_until_settled` / `web_supervise_worker` / `web_intervene`).
2. **Mission Ledger & Red Lines**: Maintain `ORCHESTRATOR_MISSION.md`; re-read after any `/compact`.
3. **Explicit Wave Schedule & Channel Routing**: Which waves go to AI Studio Build vs. Gemini Web, and when to rotate Build tabs (`turnCount >= 60` or between Waves).
4. **Heartbeat Wakeup & Verification Loop**: For long Build waves (>6 min), use Antigravity's native `schedule` tool (every 2.5–3 min patrol via `web_supervise_worker`) instead of blocking blindly — ensuring stalled workers are auto-rescued and Antigravity never sleeps forever. After every Build wave settles, Antigravity inspects `git diff`, `tool-telemetry.jsonl`, and runs read-only verification commands; defects are bundled into ONE `DEBUG_WAVE_<N>.md` and dispatched back (never hand-edited locally).
5. **Anomaly & Escalation Policy**: Auto-`rescue`/`nudge`/`reload` on stalls; ask human before closing active tabs, rotating an unfinished Build session, or resolving `[[SUPERVISOR_BLOCKED]]`.

## 4. Quality Checklist Before Finalizing a Transformed Goal

- [ ] Includes **Step 0** pre-flight upstream toolchain update check (`check_toolchain_updates.ps1`) and **AI Studio Build Global System Instructions sync** (`web_build_instructions(action="set_project", ...)` before heavy Build waves, and `clear_project` on completion/project switch to prevent cross-project pollution).
- [ ] Reuses the user's existing **secondary-monitor side-by-side Gemini & AI Studio Build tabs** (never spawns stray tabs on the primary monitor; any session rotation stays in the same secondary-monitor window).
- [ ] Starts with `开启网页编排模式` so `hooks.json` (`orchestrator_guard.py`) locks the conversation immediately.
- [ ] Every external file outside WebCodex root is explicitly staged into the workspace or attached via `file_paths`.
- [ ] Uses the 4-piece stack where valuable: Lightweight SDD Spec Packet (`PLAN_WAVE_*.md`), `bd` (Beads) task graph for multi-handoff tracking, `gitnexus` blast-radius pre-scouting, and Red-Green TDD acceptance commands.
- [ ] Every Build wave is sized to stay under ~60 turns and uses a local `PLAN_WAVE_*.md` pointer rather than a huge raw prompt.
- [ ] Explicit Quota Failover (Build exhausted → Gemini takes over) + Dual-Pool Exhaustion **HARD STOP** (never fall back to local Antigravity coding).
- [ ] Explicit stop criteria, red lines, and post-wave Antigravity verification commands are preserved verbatim.
