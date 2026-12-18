# Antigravity Web Supervisor (v1.4.12)

> Unified dual-mode web orchestration + deterministic Plan Contract Governance + protocol-level network stream monitoring + zero-intelligence-loss quota optimization & bounded Gemini sub-agents for **Google AI Studio Build** and **Google Gemini Web** (zero third-party deps in `mcp/`, 0 GPU VRAM, 100% real-login browser reuse).

[中文完整安装与实战教学](./README.md) | [Plan Contract Governance Architecture](./docs/GOVERNANCE_ARCHITECTURE_AND_PLAN.md) | [Direct Browser MCP Channel & Dual-Mode Guide (中文)](./docs/DIRECT_MCP_CHANNEL.md) | [Local DeepSeek / External Agent Guide (中文)](./docs/DEEPSEEK_ADAPTER_GUIDE.md)

---

## What's New in v1.4.8 (incl. v1.4.5–v1.4.7)

- **Autonomous Worker -> Director Relay (`DBG-01`) & Soft Context Guard (`DBG-02`)**: `watch_worker.py --mode direct` stays alive across high uncompacted DOM estimates (`soft_context_guard`), distinguishes fresh AI Studio server-side compaction (`aistudio_server_rpc_compacted`) from stale RPCs, and automatically relays Build Worker `[[SUPERVISOR_DONE]]` / `[[SUPERVISOR_BLOCKED]]` summaries directly to Gemini Director via shared cross-process deduplication.
- **Post-Compaction MCP Tool-Loss Auto-Heal (`DBG-03`, v1.4.7)**: Detects MCP tool-schema stripping after server-side auto-compaction and re-injects `injectInstructions='always'` within 1 poll (guarded by a 45s same-turn check and 2-per-15m rate limit).
- **Automatic Quota-Recovery Failback to Carbon (`DBG-15`, v1.4.8)**: Tracks `desiredModels` (`carbon` default) in `supervisor-mode.json`; `quota_reset_timer.py`, `watch_worker.py`, and `web_dispatch_task` automatically switch Gemini off `Auto / 自动` back to `Carbon` once quota recovers; updated extension `select_model` matcher for bare `Carbon / Neon / Hydrogen` menu items.
- **Unified `pytest` Collection & Hardening (`DBG-04/06/14`)**: All 16 Python test suites + 2 Node VM suites are unified under `pytest`; stale `>=90s` Gemini `stopVisible` residuals auto-clear; `get_gemini_skills` now bundles `self-debug-loop`.

## What's New in v1.4.4

- **AI Studio / Gemini Region-Block Auto-Failover via Clash / Mihomo (`mcp/clash_region_failover.py`)**:
  - Pure Python stdlib controller supporting both **Clash Verge Rev 2.x Windows Named Pipes** (`\\.\pipe\verge-mihomo-...`) and standard TCP HTTP controllers, auto-discovering `secret`, `mixed-port`, and the active Selector group routing `aistudio.google.com` / `google`.
  - Excludes blocked/info/MITM entries (HK/CN/MO/RU/etc.), ranks AI-Studio-safe regions (`US -> SG -> TW -> JP -> Other`), runs concurrent `/proxies/<node>/delay` probes, switches to the fastest reachable node, closes only stale Google/AI Studio connections, verifies `https://aistudio.google.com/` does not redirect to `/docs/available-regions`, and blacklists dirty IPs for 30 minutes.
  - Extension detects `regionBlocked` / `hasRetryButton` / `state="region_blocked"` (ignoring historical earlier-turn error cards once recovered) and supports clicking inline **`Retry`** buttons (`action="retry_error"`); `watch_worker.py` performs autonomous 0-token Clash failover + Retry recovery in both single-worker and direct modes; Host-only `web_intervene(action="switch_clash_node")` exposed for manual control.
- **5 Verified Live-Combat Gaps Closed**:
  - **Gemini Silent Downgrade Detection**: Reads Gemini's live mode-picker DOM label (`liveDomModelLabel`) and triggers `modelDowngraded=true` -> `quota_exhausted` if Carbon/Pro silently drops to `Gemini Auto / Fast`, while matching quota reset banners.
  - **Zero-Noise Watchdog Filtering**: Suppresses self-healed transient tool errors in `_collect_new_wake_errors`, prevents explicit 0-turn tabs from being misdiagnosed as `error_loop` via shared telemetry, and debounces transient `<15s` reload-window `oom_high_risk` flickers.
  - **Sentinel & Session Reset Hardening**: `parseSentinel` strips Gemini trailing suggestion footers and enforces standalone-line `[[SUPERVISOR_DONE]]`/`[[SUPERVISOR_BLOCKED]]`; `rescue` uses structured `_hasStructuredToolResult`; Gemini `new_session` verifies URL & `turnCount === 0` (`verifiedReset`).
  - **18 Automated Test Suites** (`tests/test_clash_region_failover.py` added; `tests/test_watch_worker.py` expanded to 26/26).

---

## Key Features

- **Dual-Channel Orchestration (`mcp/supervisor_mcp.py` + `mcp/watch_worker.py`)**: 10 stateless standard stdio MCP tools (`web_list_workers`, `web_dispatch_task`, `web_supervise_worker`, `web_wait_until_settled`, `web_intervene`, `web_build_instructions`, `web_download_media`, `web_open_worker`, `web_close_worker`, `web_governance`) + **0-Token deterministic background watcher** (`watch_worker.py`), daily 16:00 (00:00 PT) Build quota failback, protocol-grade HTTP 429 & quota card detection (`quota_exhausted`), thinking/model tier switching (`thinking_level`), and early-exit alerts for AI Studio Secrets prompts (`env_var_required`).
- **Exact 400K Context Cap & 1-App-Per-Project Rotation**:
  - **AI Studio Build**: MAIN-world read-only XHR/fetch tap (`content/token_tap_main.js`) captures exact Google server-side `uncached + cached` input tokens from `LoadCodeAssistantInteractionHistory` and live stream signals from `StreamRunAgentTask` (0 generation quota). `web_intervene(action="new_session")` clicks the in-app **`+` (New chat)** button inside the existing project app (avoiding `CreateApplet 429` while preserving `Max` mode); `action="new_app"` is reserved for starting a brand-new project.
  - **Gemini Web**: collects full `textContent` (including collapsed tool result panels) and counts exact tokens via free Google `countTokens` API (3,000 RPM when `GEMINI_API_KEY` is set) or local `tiktoken o200k_base` fallback. Reaching 400K triggers `context_limit_200k` / `done_context_200k_warning` for `HANDOFF.md` + `new_session` rotation.
- **Host-Agnostic / DeepSeek Ready**: Any local MCP-capable agent (such as DeepSeek Harness / DSH, Claude Code, or Codex) can mount `mcp/supervisor_mcp.py` and run `mcp/watch_worker.py` directly against the shared `127.0.0.1:17755` bridge — see [docs/DEEPSEEK_ADAPTER_GUIDE.md](./docs/DEEPSEEK_ADAPTER_GUIDE.md).
- **Zero-Restart Dual-Mode State & Least-Privilege Guard (`mcp/mode_state.py`)**: Register `web-supervisor` once in the browser MCP SuperAssistant proxy via `scripts/enable_direct_mcp.py` (which injects `WEB_SUPERVISOR_CALLER=browser`). Switch anytime via `web_intervene(action="set_mode", mode="direct"|"host", director_tab_id=..., worker_tab_id=..., handoff_path=...)` with zero restarts:
  - In `host` mode, all browser-side `web-supervisor.*` calls are immediately hard-blocked server-side.
  - In `direct` mode, browser callers are restricted to the bound `(directorTabId, workerTabId)` pair, forced to `wait_mode="async"` (no mutual sync deadlock), and hard-blocked from high-risk actions (`new_app`, `open/close`, `reload_extension`, `set_mode`, local file attachments, unbound personal tabs).
  - `watch_worker.py --mode direct` monitors both tabs at 0 LLM tokens, recognizes `waiting_for_peer` (no false `stalled` alarms on Gemini while Build works or on fresh 0-turn Build tabs), and wakes the host on 400K limits, 16:00 daily quota resets, errors, or `[[SUPERVISOR_DONE]]`.
- **Fresh-Auth Token Tap & Stale-RPC Fallback**: `content/token_tap_main.js` refreshes expired `Authorization` headers from live `StreamRunAgentTask` requests, resets thread state on in-app `+` `new_session`, and `supervisor_mcp.py` cross-checks stale RPC counts against local `tiktoken o200k_base` + `uiSelectedModel` so 400K & model monitoring never goes blind.
- **Native Browser Extension Bridge (`extension/patch_extension.mjs` + `bridge/server.py`)**: Idempotent patcher for upstream `MCP-SuperAssistant-G v0.3.0` adding:
  - **Plan B v3 Autonomous Watchdog**: auto-executes stuck tool cards, batch-inserts pending tool results, and maintains session continuity across `/apps -> /apps/<id>` redirects.
  - **AI Studio Build Global Custom Instructions API**: cleanly manages two-section instructions (`UNIVERSAL_ENGINEERING_RULES` + `ACTIVE_PROJECT`) with `local_webcodex` and `cloud_publish_app` presets.
  - **Gemini Native `+` Menu Tool Toggle**: automatically switches `deep_research`, `canvas`, `search`, `image`, `video`, and `music` via Gemini's native composer menu, plus `start_research` confirmation.
  - **HD Multimodal File Injection**: renders PDF pages / local images (`render_pdf_pages`, `read_media`) and injects real browser `File` attachments into AI Studio / Gemini with zero Base64 text pollution.
- **Conversation-Scoped 0%-Coding Orchestrator Lock (`hooks/orchestrator_guard.py`)**: Inactive by default. Triggered per-conversation via `开启网页编排模式` (bypass one turn via `临时放行本地修改`, disable via `关闭网页编排模式`). Physically blocks source code edits while allowing plans/docs and read-only verification, and automatically re-anchors after `/compact`.
- **Ready-to-Use Skills (`skills/`)**: Unified `web-supervisor` Skill (works on DSH, Antigravity, Codex; covers both `direct` and `host` modes without installing/removing Skills), plus Antigravity's `web-orch` (`/web-orch` slash command).

---

## Quick Start (Windows / PowerShell)

1. **Install upstream extension**: Download and unpack [MCP-SuperAssistant-G v0.3.0](https://github.com/andrewngcanton-gif/MCP-SuperAssistant-G/releases), and load it unpacked in Edge/Chrome.
2. **Run installer & patcher**:
   ```powershell
   .\scripts\install.ps1 -ExtensionDir "C:\Path\To\mcp-superassistant-g"
   ```
   Then click **Reload** on `MCP SuperAssistant G` in `edge://extensions` or `chrome://extensions`.
3. **Start the loopback bridge (`127.0.0.1:17755`)**:
   - **Standalone bridge only**: `python bridge/server.py --bridge-only`
   - **Full WebCodex + HD PDF/Media facade**: point MCP SuperAssistant Proxy to `bridge/server.py` (see [config/superassistant-proxy.example.json](./config/superassistant-proxy.example.json)).
4. **Optional: enable the direct browser MCP channel**:
   - Run `python scripts/enable_direct_mcp.py --config <MCP-SuperAssistant-proxy-config>` and restart the proxy once.
   - The script preserves `webcodex` and other servers, backs up the config, and supports `--check` / `--remove` / `--dry-run`.
   - The pages can then call `web-supervisor.web_*` tools directly; see [docs/DIRECT_MCP_CHANNEL.md](./docs/DIRECT_MCP_CHANNEL.md) (中文).
5. **Register in Antigravity**:
   - Merge [config/mcp_config.example.json](./config/mcp_config.example.json) into `~/.gemini/config/mcp_config.json`.
   - *(Optional)* Merge [config/hooks.example.json](./config/hooks.example.json) into `~/.gemini/config/hooks.json`.
6. **Test**: Open AI Studio Build and/or Gemini Web in Edge/Chrome, reload `web-supervisor` MCP in Antigravity, and call `web_list_workers`.

---

## Security Model

- Loopback-only (`127.0.0.1:17755`, `SO_EXCLUSIVEADDRUSE` on Windows).
- 48-char random bearer token (`~/mcp-superassistant/supervisor-bridge.token`) required via `X-Supervisor-Token` on all `/supervisor/rpc` calls.
- Extension-only CORS `Origin` validation and strict `aistudio.google.com` / `gemini.google.com` URL allowlist.
- Never overwrites unsent human drafts unless `force_overwrite_draft=true`.
- When `WEB_SUPERVISOR_CALLER=browser` is set on the proxy entry (`scripts/enable_direct_mcp.py`), `mcp/mode_state.py` enforces least-privilege browser permissions: hard-blocking all browser calls in `host` mode, and in `direct` mode restricting browser callers to bound work tabs while blocking `new_app`, `open/close`, `reload_extension`, `set_mode`, and local file attachments/downloads. Keep ports 3006 and 17755 loopback-only.

## Running Tests

```powershell
python tests/test_mode_state.py
python tests/test_orchestrator_guard.py
python tests/test_watch_worker.py
python tests/test_direct_mcp.py
python tests/test_model_selection.py
node tests/test_supervisor_bridge.mjs --ext-dir "C:\Path\To\patched-mcp-superassistant-g"
```

## License

[MIT](./LICENSE)
