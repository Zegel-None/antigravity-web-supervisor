# Antigravity Web Supervisor

> Let **Google Antigravity** orchestrate, dispatch, and supervise your logged-in **Google AI Studio Build** and **Google Gemini Web** tabs — reusing your native browser session, subscription quotas, and `MCP-SuperAssistant-G` local MCP tooling without Playwright/CDP fragility.

[中文文档](./README.md)

---

## Key Features

- **Dual-Channel Orchestration (`mcp/supervisor_mcp.py`)**: 9 stateless MCP tools (`web_list_workers`, `web_dispatch_task`, `web_supervise_worker`, `web_wait_until_settled`, `web_intervene`, `web_build_instructions`, `web_download_media`, `web_open_worker`, `web_close_worker`) with channel-specific profiles (`aistudio_autonomous` for 0%→100% heavy runs, `gemini_iterative` for step-by-step analysis & review), thinking/model tier switching (`thinking_level`), and early-exit alerts for AI Studio Secrets prompts (`env_var_required`).
- **Native Browser Extension Bridge (`extension/patch_extension.mjs` + `bridge/server.py`)**: Idempotent patcher for upstream `MCP-SuperAssistant-G v0.3.0` adding:
  - **Plan B v3 Autonomous Watchdog**: auto-executes stuck tool cards, batch-inserts pending tool results, and maintains session continuity across `/apps -> /apps/<id>` redirects.
  - **AI Studio Build Global Custom Instructions API**: cleanly manages two-section instructions (`UNIVERSAL_ENGINEERING_RULES` + `ACTIVE_PROJECT`) with `local_webcodex` and `cloud_publish_app` presets.
  - **Gemini Native `+` Menu Tool Toggle**: automatically switches `deep_research`, `canvas`, `search`, `image`, `video`, and `music` via Gemini's native composer menu, plus `start_research` confirmation.
  - **HD Multimodal File Injection**: renders PDF pages / local images (`render_pdf_pages`, `read_media`) and injects real browser `File` attachments into AI Studio / Gemini with zero Base64 text pollution.
- **Conversation-Scoped 0%-Coding Orchestrator Lock (`hooks/orchestrator_guard.py`)**: Inactive by default. Triggered per-conversation via `开启网页编排模式` (bypass one turn via `临时放行本地修改`, disable via `关闭网页编排模式`). Physically blocks source code edits while allowing plans/docs and read-only verification, and automatically re-anchors after `/compact`.
- **Ready-to-Use Antigravity Skills (`skills/`)**: `web-orch` (dual-mode `/web-orch` slash command for old-chat handoff & new-chat launch) and `web-worker-supervisor`.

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
4. **Register in Antigravity**:
   - Merge [config/mcp_config.example.json](./config/mcp_config.example.json) into `~/.gemini/config/mcp_config.json`.
   - *(Optional)* Merge [config/hooks.example.json](./config/hooks.example.json) into `~/.gemini/config/hooks.json`.
5. **Test**: Open AI Studio Build and/or Gemini Web in Edge/Chrome, reload `web-supervisor` MCP in Antigravity, and call `web_list_workers`.

---

## Security Model

- Loopback-only (`127.0.0.1:17755`, `SO_EXCLUSIVEADDRUSE` on Windows).
- 48-char random bearer token (`~/mcp-superassistant/supervisor-bridge.token`) required via `X-Supervisor-Token` on all `/supervisor/rpc` calls.
- Extension-only CORS `Origin` validation and strict `aistudio.google.com` / `gemini.google.com` URL allowlist.
- Never overwrites unsent human drafts unless `force_overwrite_draft=true`.

## Running Tests

```powershell
python tests/test_orchestrator_guard.py
node tests/test_supervisor_bridge.mjs --ext-dir "C:\Path\To\patched-mcp-superassistant-g"
```

## License

[MIT](./LICENSE)
