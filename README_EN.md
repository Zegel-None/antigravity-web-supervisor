# Antigravity Web Supervisor (v1.4.0)

> Unified dual-mode web orchestration + deterministic Plan Contract Governance + protocol-level network stream monitoring & pluggable transport/channel pool for **Google AI Studio Build** and **Google Gemini Web** (zero third-party deps in `mcp/`, 0 GPU VRAM, 100% real-login browser reuse).

[中文完整安装与实战教学](./README.md) | [Plan Contract Governance Architecture](./docs/GOVERNANCE_ARCHITECTURE_AND_PLAN.md) | [Direct Browser MCP Channel & Dual-Mode Guide (中文)](./docs/DIRECT_MCP_CHANNEL.md) | [Local DeepSeek / External Agent Guide (中文)](./docs/DEEPSEEK_ADAPTER_GUIDE.md)

---

## What's New in v1.4.0

- **Deterministic Plan Contract Governance Kernel (`mcp/governance_*.py` + `web_governance`)**: Out-of-band root of trust under `~/mcp-superassistant/governance/<missionId>/`, SHA-256 protected asset locking (Git + non-Git), hash-chained `ledger.jsonl`, 0ms pre-write/pre-push guard (`governance_guard.py` + Git `pre-push` hook), independent E3 verifier (`cmd` / `http` / `metric_json` / `wrapped_runner` with output redaction and 2-strike circuit breaker), `--governance-auto-nudge` 0-token first-strike rejection loop, role-scoped `tools/list` projection, and browser shorthand sentinels (`[[GOV_CLAIM_DONE]]` / `[[GOV_REBUT]]` / `[[GOV_CR_T1]]`).
- **Protocol-Level Network Stream Monitoring & Un-Truncated Replies**:
  - **Tier 1 `NetworkStreamTap`** (zero infobar, zero browser restart): upgraded MAIN-world read-only XHR/fetch tap covering both AI Studio Build (`StreamRunAgentTask` / `CreateApplet` / `GenerateContent`) and Gemini Web (`StreamGenerate`), capturing real HTTP `429/503/403`, `Retry-After`, active streaming chunks, and true completion timestamps — paired with `bridge/server.py` (`supervisor-v2`) `/supervisor/net_event` + `/supervisor/full_reply` and `read_full_reply` RPC so sentinels are never lost to 300-char tail truncation.
  - **Tier 2 Optional Read-Only CDP Observer (`mcp/transport/cdp_observer.py`)**: pure Python stdlib RFC 6455 loopback WebSocket client (zero Node/Puppeteer), supporting `DevToolsActivePort` / `--remote-debugging-port` discovery, `Emulation.setFocusEmulationEnabled(true)` against background-tab throttling, and `Inspector.targetCrashed` detection, degrading silently when debugging is off.
- **Unified `WorkerTransportAdapter` & `ChannelPool` (`mcp/transport/*` + `mcp/channel_pool.py`)**:
  - Backward-compatible `mode_state.py` `schemaVersion: 2` (synthesizes default slots automatically from `boundTabs` with zero extra config).
  - Protocol-grade 429 cooldown classifier (`quota_policy.py`: Pacific midnight PST/PDT reset, `resets in` parser, minute windows, escalating backoff, and `rejectedSizeBytes` size-aware filtering).
  - Pluggable host-only `OpenAICompatApiAdapter` (native `tool_calls`, mandatory 0ms `governance_guard`, standard `tool-telemetry.jsonl` emission, 2-strike HTTP 403 circuit breaker with automatic failover back to real-login `browser_ext`).
- **14 Automated Test Suites**: Run via `powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -RunTests` (plus optional `-PatchExtension -ExtensionDir "<path>"` to patch and run extension VM tests).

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
