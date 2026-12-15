---
name: web-supervisor
description: Unified dual-mode web orchestration skill for any local MCP host (DSH, Antigravity, Codex) managing Google AI Studio Build and Google Gemini Web via web-supervisor MCP. Use when starting hands-free direct hosting (Gemini director + Build worker), switching between direct and host-led modes without restarts, rotating 200K sessions via HANDOFF.md, switching models, or recovering broken browser MCP channels.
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
1. **Verify & Bind**:
   - Call `web_list_workers`, confirm both tabs have `mcpConnected: true` and correct models (`neon` / `carbon` per task complexity).
   - Call `web_intervene(action="set_mode", mode="direct", director_tab_id=<G>, worker_tab_id=<B>, handoff_path="<project>/HANDOFF.md")` so the browser whitelist is active.
2. **One-Time Bootstrap (only if Gemini chat has not yet learned `web-supervisor.*`)**:
   - Send ONE message via `web_dispatch_task(tab_id=<G>, inject_instructions="always", wait_mode="async")` telling Gemini:
     - Use browser-prefixed tools `web-supervisor.web_list_workers`, `web-supervisor.web_dispatch_task(..., wait_mode="async")`, `web-supervisor.web_supervise_worker`, `web-supervisor.web_intervene`.
     - Operate only the bound Build tab `<B>` and Gemini tab `<G>`; never call `new_app`.
     - When Build or Gemini nears 200K tokens, write/update `HANDOFF.md` first, then rotate via `new_session`.
     - When the entire mission is verified complete, end your final summary with plain text `[[SUPERVISOR_DONE]]`; if human approval is required, end with `[[SUPERVISOR_BLOCKED: brief reason]]`.
   - Do NOT relay technical messages between Gemini and Build after bootstrap.
3. **Arm 0-Token Dual-Tab Watcher**:
   ```powershell
   python "<REPO_ROOT>/mcp/watch_worker.py" --mode direct --director-tab <G> --worker-tab <B> --max-minutes 25
   ```
   - Consumes 0 LLM tokens while polling every 15s.
   - Automatically treats Gemini waiting for an active Build tab as `waiting_for_peer` (no false `stalled` alerts).
4. **Hands-Free Recovery & Governance (on watcher exit code `2`)**:
   - **Painless recovery first**: `rescue` stuck tool cards/inserts → `nudge` silent side on `direct_pair_both_idle` or `stalled_after_submit` → `reload` crashed single tab.
   - **Proxy/Extension recovery** (only after confirming BOTH tabs have `runningExecCards == 0` and `busy == false`): restart the 3006 proxy process tree or call `web_intervene(action="reload_extension")`, wait ~10s for SSE reconnect, verify `web_list_workers`, and re-arm watcher.
   - **Proactive 200K Rotation** (`worker_context_limit_200k` / `director_context_limit_200k`): dispatch a concise directive to Gemini to update `HANDOFF.md` and rotate via `web_intervene(action="new_session")` (same-App `+` on Build, fresh chat on Gemini), verify the new session model, and re-arm watcher.
   - **16:00 Daily Quota Reset Failback** (`build_quota_reset_ready`): once local time passes 16:00 UTC+8 after a Build quota exhaustion, reload/rotate the Build tab, clear `build_quota_exhausted_at=""` via `set_mode`, tell Gemini Build is back online, and re-arm watcher.
   - **Hard-Stop Escalation to User** (stop immediately and report clearly):
     - Same recovery fails 2 consecutive times
     - Both Build AND Gemini pools hit quota limits
     - Login / CAPTCHA / `env_var_required` needs human action
     - Gemini reports `[[SUPERVISOR_BLOCKED: ...]]`
     - Mission completes (`exit code 0`, `[[SUPERVISOR_DONE]]`) → present final verified summary to the user.

---

## 4. Mode B: `host` Mode (Host-Led Orchestration)

**Roles**: Local Host (e.g. Antigravity) = Product Manager & Technical Director; AI Studio Build = Primary Coder; Gemini Web = Research / Review / Build Fallback.

1. Switch mode and lock browser callers:
   ```text
   web_intervene(action="set_mode", mode="host", director_tab_id=<G>, worker_tab_id=<B>, handoff_path="<project>/HANDOFF.md")
   ```
2. **One Project = One AI Studio App**:
   - For a brand-new project only, use `web_intervene(tab_id=<B>, action="new_app")` once and set `web_build_instructions(action="set_project", ...)`.
   - For same-project context rotation (at 200K tokens or high OOM), ALWAYS write/update `HANDOFF.md` first, then call `web_intervene(tab_id=<B>, action="new_session")` (in-app `+` button, zero `CreateApplet 429`).
3. **Dispatch & Watch (0-Token)**:
   - Dispatch front-loaded Spec Packets to Build (`wait_mode="async"`), then launch single-worker watcher:
     ```powershell
     python "<REPO_ROOT>/mcp/watch_worker.py" --tab-id <B> --max-minutes 25
     ```
   - On completion (`exit code 0`), verify local git diff / tests; if bugs remain, bundle fixes into one Debug dispatch back to Build (never hand-edit business source code locally).
4. **Quota Failover & 16:00 Failback**:
   - If Build hits daily quota, fail over to Gemini Web; once local time crosses 16:00 UTC+8, rotate Build and fail back to Build.
   - If BOTH pools are exhausted, hard-stop, update `HANDOFF.md`, and report to the user.

---

## 5. Never Do These

- Never edit project business source code directly as the host.
- Never touch unbound/protected personal tabs.
- Never call `new_app` for context rotation on an existing project.
- Never hide or silently skip tool errors, failed reloads, or degraded monitoring.
