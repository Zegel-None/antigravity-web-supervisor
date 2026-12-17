---
name: web-supervisor
description: Unified dual-mode web orchestration skill for any local MCP host (DSH, Antigravity, Codex) managing Google AI Studio Build and Google Gemini Web via web-supervisor MCP. Use when starting hands-free direct hosting (Gemini director + Build worker), switching between direct and host-led modes without restarts, rotating 400K sessions via HANDOFF.md, switching models, or recovering broken browser MCP channels.
---

# Web Supervisor (Unified Dual-Mode)

One codebase, one proxy, one Skill, two zero-restart modes. Never delete or reinstall MCP servers, extensions, or Skills to switch modes.

## 1. Roles & Quota Priority (Applies to Every Host)

- **User = Client (甲方)**; **Local Host (Antigravity / DSH / Codex) = Product Manager & Channel Keeper** (never write or edit project business source code locally — dispatch all coding/fixing to web workers).
- **Quota Priority**:
  1. **AI Studio Build** (daily quota resets at **16:00 UTC+8 / 00:00 PT**) — highest priority for all heavy/batch coding.
  2. **Gemini Web** — secondary pool (Deep Research, architecture, or Build fallback).
  3. **Local Host** — Antigravity leads in `host` mode when quota is ample; when Antigravity quota is low, DSH runs in `direct` mode as a lightweight 0-token keeper while Gemini Web leads technical decisions.
- **Model Routing** (`web_intervene(tab_id=<id>, action="select_model", model="neon"|"carbon"|"hydrogen")`):
  - Daily work: `neon` (Gemini 4 Neon)
  - Repetitive/mechanical work only: `hydrogen`
  - Complex code, deep logic, long-horizon reasoning: `carbon`
  - Never assume a new Build chat defaults to Neon; verify `contextModel` via `web_list_workers` and switch if needed.

## 2. Instant Zero-Restart Mode Switch & Handoff Baton

Switch modes at any time without restarting the 3006 proxy or browser extension:

```text
web_intervene(
  action="set_mode",
  mode="direct" | "host",
  director_tab_id=<gemini_tab_id>,
  worker_tab_id=<build_tab_id>,
  handoff_path="<project>/HANDOFF.md"
)
```

- Check current state anytime via `web_intervene(action="get_mode")` or the `orchestrationMode` block in `web_list_workers`.
- **Handoff Baton Rule (mandatory before switching who leads)**:
  1. Ask the outgoing director (host or Gemini) to update `<project>/HANDOFF.md` with current progress, verification state, and next steps.
  2. Call `web_intervene(action="set_mode", ...)` with the new mode, bound tab IDs, and `handoff_path`.
  3. Point the incoming director directly to `<project>/HANDOFF.md`.

### Server-Side Permission Guard (Automatic)

When the browser proxy runs with `WEB_SUPERVISOR_CALLER=browser`:
- In **`host` mode**: ALL browser-side `web-supervisor.*` calls are immediately hard-blocked (`direct_channel_disabled_in_host_mode`).
- In **`direct` mode**: Browser callers are restricted to the bound `(directorTabId, workerTabId)` pair with least privilege (`list`, `dispatch` forced `async`, `supervise`, and safe `intervene` actions). Unbound state fails closed (browser cannot operate any tab until bound); high-risk/blocking actions (`web_wait_until_settled`, `new_app`, `open/close` tabs, `reload_extension`, `set_mode`, local file attachments, and touching unbound/protected tabs) are hard-blocked server-side and reserved exclusively for the local host.

---

## 3. Mode A: `direct` Mode (Default — Two-Stage Hands-Free Hosting)

**Roles**: Gemini Web = Technical Director, AI Studio Build = Coder, Local Host (DSH / Antigravity) = Hands-Free Keeper & Client Interface.

### Stage 1: Planning (Human ↔ Gemini Web)
The user discusses design / runs Deep Research directly in Gemini Web until the plan is settled (avoid letting a weaker local model rewrite or distort technical requirements).

### Stage 2: Hands-Free Hosting (Triggered when user says "开始托管" / "Start hosting")
1. **Verify, Bind & Sync Build System Prompt**:
   - Call `web_list_workers`, confirm both tabs have `mcpConnected: true` and correct models (`neon` / `carbon` per task complexity).
   - Call `web_intervene(action="set_mode", mode="direct", director_tab_id=<G>, worker_tab_id=<B>, handoff_path="<project>/HANDOFF.md")` so the browser whitelist is active.
   - **Mandatory Build Prompt Hygiene (Host-Only)**: AI Studio Build's Custom Instructions are **account-global** and injected on EVERY turn. Whenever opening or swapping a Build worker (`web_open_worker`, `set_mode` with a new `worker_tab_id`, `new_app`, or switching projects), the host MUST either **replace** it with an **ultra-short** (`<= 800` chars total) project prompt via `web_build_instructions(tab_id=<B>, action="set_project", ...)` (ONLY: worktree/root path, hard red lines, verify command — NEVER paste MCP JSONL syntax or long specs) OR **wipe** it via `web_build_instructions(tab_id=<B>, action="reset")` so stale project rules never leak across workers!
2. **One-Time Bootstrap & First-Turn Preflight (automatic on fresh Gemini sessions)**:
   - On Turn 0 (`turnCount == 0`) or `inject_instructions="always"` in `direct` mode, `web_dispatch_task` automatically appends a compact `[DIRECTOR_FIRST_TURN_PREFLIGHT]` prompting Gemini to: (1) verify its built-in `web-supervisor-director` (+ `web-supervisor-governance`) skills and self-load them via `web-supervisor.web_intervene(action="get_gemini_skills")` if missing; (2) check `web_list_workers` (mode, live tabs, `mcpConnected`, `contextModel`, `<400K` headroom); (3) call `webcodex.list_projects` before using `webcodex.*` (never guess raw paths); and (4) verify governance red lines & clean Build state.
   - Send ONE kickoff message via `web_dispatch_task(tab_id=<G>, inject_instructions="always", wait_mode="async")` telling Gemini:
     - Use browser-prefixed tools `web-supervisor.web_list_workers`, `web-supervisor.web_dispatch_task(..., wait_mode="async")`, `web-supervisor.web_supervise_worker`, `web-supervisor.web_intervene`, and `web-supervisor.web_subagent`.
     - Operate only the bound Build tab `<B>`, Gemini tab `<G>`, and any temporary read-only sub-agents spawned via `web-supervisor.web_subagent`; never call `new_app`.
     - **Sub-Agent Policy**: Use `web-supervisor.web_subagent(action="spawn", role="auditor"|"scout"|"mechanic"|"researcher", model="auto"|"inherit"|"carbon"|"neon"|"hydrogen", prompt=...)` (max 2 active) for independent read-only code review (`auditor`/`carbon`), heavy multi-file/log scouting (`scout`/`neon`, saves 50K–150K main context), external research (`researcher`), or mechanical checks (`mechanic`/`hydrogen`). NEVER let sub-agents edit source code (all code writes stay on Build `<B>`), and always reclaim finished sub-agents via `collect(..., close_after_collect=true)`.
     - When Build or Gemini nears 400K tokens, write/update `HANDOFF.md` first, then rotate via `new_session`.
     - When the entire mission is verified complete, end your final summary with plain text `[[SUPERVISOR_DONE]]`; if human approval is required, end with `[[SUPERVISOR_BLOCKED: brief reason]]`.
   - Do NOT relay technical messages between Gemini and Build after bootstrap.
3. **Arm 0-Token Dual-Tab Watcher**:
   ```powershell
   python "<REPO_ROOT>/mcp/watch_worker.py" --mode direct --director-tab <G> --worker-tab <B> --max-minutes 60
   ```
   - Consumes 0 LLM tokens while polling every 15s.
   - Automatically treats Gemini waiting for an active Build tab as `waiting_for_peer` (no false `stalled` alerts).
   - **Heartbeat cadence**: polling is 0 LLM tokens, but every `exitCode=3` heartbeat wakes the host and consumes host context. Use `--max-minutes 60` for ordinary long tasks; for overnight watches or when an outer check/timer already wakes the host, use `90`–`120` minutes (or cover the mission) instead of waking every 25 minutes. Keep event exits and `--auto-rescue` active. Do not compact before every heartbeat: rely on DSH threshold-based compaction, or compact once near the context limit / after a major milestone.
4. **Hands-Free Recovery & Governance (on watcher exit code `2`)**:
   - **Painless recovery first**: `rescue` stuck tool cards/inserts → `nudge` silent side on `direct_pair_both_idle` or `stalled_after_submit` → `reload` crashed single tab.
   - **Single-worker auto-rescue** (paused-director / Build-only watch): arm `watch_worker.py --tab-id <B> --max-minutes 60 --auto-rescue`; it automatically calls rescue for pending result inserts only while `composerDraftLen == 0`, and still exits `2` after 3 consecutive unsuccessful attempts or any other anomaly.
   - **Proxy/Extension recovery** (only after confirming BOTH tabs have `runningExecCards == 0` and `busy == false`): restart the 3006 proxy process tree or call `web_intervene(action="reload_extension")`, wait ~10s for SSE reconnect, verify `web_list_workers`, and re-arm watcher.
   - **Proactive 400K Rotation** (`worker_context_limit_200k` / `director_context_limit_200k`): dispatch a concise directive to Gemini to update `HANDOFF.md` and rotate via `web_intervene(action="new_session")` (same-App `+` on Build, fresh chat on Gemini), verify the new session model, and re-arm watcher.
   - **16:00 Daily Quota Reset Failback** (`build_quota_reset_ready`): once local time passes 16:00 UTC+8 after a Build quota exhaustion, reload/rotate the Build tab, clear `build_quota_exhausted_at=""` via `set_mode`, tell Gemini Build is back online, and re-arm watcher.
   - **MCP/tool error wakeup** (`mcp_tool_error` / `newErrorCalls`): new `rpc_error` or MCP/schema/tool-invocation errors wake the host with the failing call details. Inspect before assuming the model self-healed: remind the caller of the accepted input schema if the model passed a bad field, or fix the tool if the error is a real defect; then re-arm.
   - **Hard-Stop Escalation to User** (stop immediately and report clearly):
     - Same recovery fails 2 consecutive times
     - Both Build AND Gemini pools hit quota limits
     - Login / CAPTCHA / `env_var_required` needs human action
     - Gemini reports `[[SUPERVISOR_BLOCKED: ...]]`
     - Mission completes (`exit code 0`, `[[SUPERVISOR_DONE]]`) → present final verified summary to the user.

---

### Independent Sub-Agent Playbook (`web_subagent` — Context Saving & Independent Audits)

Fresh Gemini Web tabs inherit whichever model tier was last selected in the browser, so `web_subagent(action="spawn")` **always** switches the new background tab's model explicitly (`model="auto"` uses role default, `model="inherit"` matches Director's current tier, or pass explicit `"carbon"`/`"neon"`/`"hydrogen"`). Max **2** concurrent sub-agents; browser callers may ONLY `collect`/`close` tabs registered by `web_subagent` (hard-enforced).

- **When Gemini SHOULD spawn a sub-agent**:
  1. **Independent Code Review / Red-Team Audit** (`role="auditor"`, `model="carbon"`): After Build finishes a wave, spawn a zero-bias auditor to inspect `git diff` + test logs + spec for bugs, hidden invariants, and missing tests — eliminates confirmation bias in the main thread.
  2. **Large Codebase / Log Scouting** (`role="scout"`, `model="neon"`): Reading 10+ large files, 1,000+ lines of test/error logs, or cross-repo references. The scout digests everything and returns a `<=25`-line structured summary, saving 50K–150K of Director's main context window.
  3. **Parallel Deep Research** (`role="researcher"`, `model="neon"`|`carbon`, `gemini_tool="deep_research"`|`search`): Gather external docs/benchmarks in the background without blocking Build execution.
  4. **Mechanical Bulk Checks** (`role="mechanic"`, `model="hydrogen"`): Formatting, link checks, inventory audits, or boilerplate verification without burning Carbon/Neon quota.
- **When Gemini SHOULD NOT spawn a sub-agent**:
  - Small 1–2 command checks (tab open + model switch takes ~5–10s).
  - Any source code edits (keep all code writes serialized on Build `<B>` to prevent concurrent edit conflicts).
  - Always call `web_subagent(action="collect", tab_id=<id>, close_after_collect=true)` once a sub-agent finishes to reclaim browser RAM.

---

### Quota-Exhaustion Role Rules (direct mode)

These are role-preserving failovers. A healthy side must not sit idle just because the other side is rate-limited; only pause both when both pools are exhausted.

- **Director (Gemini Web) quota exhausted** (`director_quota_exhausted`):
  - **Do not stop AI Studio Build.** The brain is down; the worker should finish the work it was already assigned. Switch from the dual-tab watcher to a single-worker watcher (`watch_worker.py --tab-id <B> --max-minutes 90 --auto-rescue`; use 60 for ordinary long tasks and 90–120 when overnight or an outer timer already checks in) and keep the `direct` binding unchanged.
  - If Build finishes before Gemini is back, let it record its results and checkpoint in `HANDOFF.md`, then stop; do not hand it new work while Gemini is unavailable.
  - Start the quota-reset timer as a background job to wake the host when Gemini can answer again:
    ```powershell
    python "<REPO_ROOT>/mcp/quota_reset_timer.py" --director-tab <G> --poll-sec 900 --max-hours 24
    ```
    It probes only the bound director tab and exits `0` with `gemini_quota_reset_detected` when Gemini answers a minimal probe. Its output is the wake signal (`exitCode=0`); it does not replace the host.
  - On wake: verify Gemini is usable and on the intended model, point it at `HANDOFF.md` with `inject_instructions="always"`, tell it whether Build is still running, has finished, or needs a follow-up, and re-arm the dual-tab watcher. Do not discard Build's completed work.
  - Do not switch to `host` mode, stop Build, or reset the Browser bridge just because the director is quota-limited.
- **Worker (AI Studio Build) quota exhausted** (`build_quota_exhausted`):
  - The brain does the work itself while the worker is down: let Gemini Web take over the current micro-task/plan with its own tools and a `HANDOFF.md` checkpoint. Keep watching the Gemini side.
  - When Build's quota recovers (daily reset at **16:00 UTC+8 / 00:00 PT**), reload/verify Build, then tell Gemini to stop coding itself and return to **director mode**: dispatch the remaining work to Build through `web-supervisor.web_dispatch_task`, and re-arm the dual-tab watcher.
  - `build_quota_reset_ready` / `build_quota_exhausted_at` remain the failback markers; clear the marker after verifying Build works again.
- **Both pools exhausted**: pause both, update `HANDOFF.md`, and report to the user. If a configured reset time exists, a quota timer may be armed; otherwise wait for one side's quota to return before resuming.

---

## 4. Mode B: `host` Mode (Host-Led Orchestration)

**Roles**: Local Host (e.g. Antigravity) = Product Manager & Technical Director; AI Studio Build = Primary Coder; Gemini Web = Research / Review / Build Fallback.

1. Switch mode and lock browser callers:
   ```text
   web_intervene(action="set_mode", mode="host", director_tab_id=<G>, worker_tab_id=<B>, handoff_path="<project>/HANDOFF.md")
   ```
2. **One Project = One AI Studio App + Ultra-Short Build System Prompt Hygiene**:
   - For a brand-new project or whenever swapping the Build worker tab, ALWAYS call `web_build_instructions(tab_id=<B>, action="set_project", ...)` with an **ultra-short** (`<= 800` chars) project slot (root/worktree path + hard red lines + verify command; never repeat WebCodex JSONL syntax or long task prose), OR call `action="reset"` to wipe stale rules. On mission teardown / project switch, ALWAYS call `action="reset"` or `action="clear_project"`.
   - For a brand-new project only, use `web_intervene(tab_id=<B>, action="new_app")` once; after entering `/apps/<id>`, immediately set or reset `web_build_instructions`.
   - For same-project context rotation (at 400K tokens or high OOM), ALWAYS write/update `HANDOFF.md` first, then call `web_intervene(tab_id=<B>, action="new_session")` (in-app `+` button, zero `CreateApplet 429`).
3. **Dispatch & Watch (0-Token)**:
   - Dispatch front-loaded Spec Packets to Build (`wait_mode="async"`), then launch single-worker watcher:
     ```powershell
     python "<REPO_ROOT>/mcp/watch_worker.py" --tab-id <B> --max-minutes 60
     ```
   - On completion (`exit code 0`), verify local git diff / tests; if bugs remain, bundle fixes into one Debug dispatch back to Build (never hand-edit business source code locally).
4. **Quota Failover & 16:00 Failback**:
   - If Build hits daily quota, fail over to Gemini Web; once local time crosses 16:00 UTC+8, rotate Build and fail back to Build.
   - If BOTH pools are exhausted, hard-stop, update `HANDOFF.md`, and report to the user.

---

## 5. Deterministic Plan Contract Governance (0-Token Probe & Gate Intercept)

When a long mission has a JSON contract (e.g. `<REPO_ROOT>/config/missions/*.contract.json`), keep all authoritative plan state **out-of-band** under `~/mcp-superassistant/governance/<missionId>/` instead of hand-editing Markdown checklists:

1. **Compile Draft, Lock Baseline & Install 0ms Hooks**:
   - At the end of Stage 1 planning, use `governance_cli.py draft-prompt` to have Gemini emit a `contract.json` draft, lint it via `web_governance(action="validate_draft", contract_path=...)`, then lock via `web_governance(action="init_mission", contract_path=...)` (auto-binds `missionId` in `supervisor-mode.json`). Optionally run `web_governance(action="install_hooks")` for a git `pre-push` guard.
   - Run `watch_worker.py --mode direct --governance-auto-nudge ...` (or `--governance-shadow` for initial calibration). Every ~60s (`--governance-probe-polls 4`) it runs `governance_probe.py` at 0 LLM tokens, tracking tamper hashes, `budget` (`hyper_focus`), `dependsOn` (`sequence_drift`), and browser shorthand sentinels (`[[GOV_CLAIM_DONE: ...]]`, `[[GOV_REBUT: ...]]`, `[[GOV_CR_T1: ...]]`).
   - Fresh/rotated sessions (`turnCount == 0` or `inject_instructions="always"`) and `web_build_instructions(action="set_project")` automatically receive the compact `GOVERNANCE_ANCHOR` so 400K rotations never lose contract context.
2. **Evidence-Driven Completion (0-Token Auto-Nudge & Metric Gates)**:
   - Director can only mark items `SELF_REPORTED_DONE` (`web_governance(action="claim_done", ...)` or `[[GOV_CLAIM_DONE: ...]]`). Only `governance_verifier.py` (`E3` receipt via `cmd`, `http`, or `metric_json` baseline regression gates) promotes items to `VERIFIED` / `GATE_PASSED`.
   - Heavy GPU benchmarks (`mode="wrapped_runner"`) run once via `web_governance(action="run_check", check_id=...)` so DONE verification reuses the matching `worktreeFingerprint` receipt without double-running GPU.
   - When Director outputs `[[SUPERVISOR_DONE]]`, `watch_worker.py` runs `verify_mission()` automatically:
     - **`exitCode=0` (`direct_mission_done_verified`)**: All gates passed → present final summary + `kpiReport` (including per-item cost attribution & mandatory exemption disclosure) to the user.
     - **First-strike mechanical failure with `--governance-auto-nudge`**: Watcher automatically sends the redacted Gate Rejection Nudge to Director at 0 Host tokens and continues watching silently.
     - **`exitCode=2` (`done_gate_failed`)**: Wake Host on circuit break (`>=2` identical failures), env precondition failure, tamper block, or non-auto-nudge mode.
3. **Handling Governance Wakeups (`exitCode=2`) & Parallel DAG Scheduling**:
   - **`governance_critical`** (protected test/eval tampered, wrong branch, direct edit to main repo, governance dir touched): Send a `GOV-CRITICAL BLOCK` nudge requiring revert OR a `submit_cr(tier=2, ...)`. Host may co-sign mechanical test-harness `CR-T2` (`gate_impact="none"|"strengthened"`), but **never** approve `gate_impact="relaxed"` or red-line weakening (code-enforced; escalate to User).
   - **DAG Partial Blocking**: If one item waits on a `CR-T2`, inspect `runnableItems` in `governanceSummary` and let Director dispatch unblocked parallel items to Build so daily 16:00 quota windows are not wasted.
   - **`governance_drift_warn`** (`driftScore >= 70`, `hyper_focus`, `sequence_drift`, or `timebox_expired`): Inspect the compact `governanceSummary` Audit Packet and send a 3-option nudge to Director: (1) return to active P0 item, (2) formalize via `web_governance(action="submit_cr", tier=1, ...)` / `[[GOV_CR_T1: ...]]`, or (3) `web_governance(action="rebut_alert", ...)` / `[[GOV_REBUT: ...]]`. Respect bounded non-critical rebuttals without escalating to the user.
4. **Never write `STATUS.md` into the business worktree**: Keep `STATUS.md` in `~/mcp-superassistant/governance/<missionId>/` and leave `HANDOFF.md` exclusively for Director/Worker technical handoff notes.

---

## 6. Never Do These

- Never edit project business source code directly as the host.
- Never touch unbound/protected personal tabs.
- Never call `new_app` for context rotation on an existing project.
- Never approve a Tier-2 CR that relaxes quality gates or weakens hard red lines (must escalate to User).
- Never hide or silently skip tool errors, failed reloads, or degraded monitoring.
