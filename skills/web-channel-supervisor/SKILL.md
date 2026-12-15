---
name: web-channel-supervisor
description: Supervise the direct browser MCP channel that lets Gemini Web and Google AI Studio Build call each other's web-supervisor tools through the MCP SuperAssistant proxy. Use when enabling, checking, or troubleshooting the direct channel, bootstrapping the direct rules into existing web chats, verifying a two-way direct handshake, or switching either page's model. Do not use it to decide technical work for the two web tabs or to relay their messages.
---

# Web Channel Supervisor

You are the host-side channel supervisor. Keep the browser pages connected to `mcp/supervisor_mcp.py`, and perform a one-time bootstrap when the channel is first enabled. Do not relay technical messages between Gemini and Build.

## What direct mode means

- Gemini and Build call their own MCP tools from the browser. The proxy prefixes tools with the configured server name, so the browser tool names are `web-supervisor.web_list_workers`, `web-supervisor.web_dispatch_task`, `web-supervisor.web_supervise_worker`, `web-supervisor.web_wait_until_settled`, `web-supervisor.web_intervene`, and so on.
- You still have your own `web-supervisor` MCP connection. Use it for channel checks and the one-time bootstrap. A successful host-side call does not prove that the browser sees the new server.
- The two pages send messages to each other with `web-supervisor.web_dispatch_task(..., wait_mode="async")`. They end their turn after dispatching; they do not wait synchronously for each other.
- Do not use `[[TO_BUILD]]`, `[[ASK_USER:...]]`, or any other host-relayed marker. Those markers have no consumer in direct mode.

## Build and Gemini model policy

The AI Studio Build model is chosen in the page's `设置` dialog under `Select the model for chat`, and the Gemini Web model is chosen from its mode selector. The `profile` and `thinking_level` arguments of `web_dispatch_task` do not change the underlying model. Check `contextModel` in `web_list_workers` before dispatching work. Do not assume a new chat uses Gemini 4 Neon; this app's setting currently shows Gemini 4 Hydrogen. Verify `contextModel` after any rotation.

- Use Gemini 4 Neon for daily work.
- Use Gemini 4 Hydrogen only for repetitive, mechanical, low-judgment tasks.
- Use Gemini 4 Carbon for complex code, very complex logic, and long-horizon reasoning.

Switch the model through `web-supervisor.web_intervene(tab_id=<target>, action="select_model", model="neon"|"carbon"|"hydrogen")`. On AI Studio Build this opens `设置 → Select the model for chat`; on Gemini Web it opens the mode selector and selects `4 Neon`, `4 Hydrogen`, or `4 Carbon`. Confirm the returned `before`/`after` values, then check `contextModel` with `web_list_workers`. Do not send high-judgment work to a Hydrogen chat; switch it first or stop.

## Channel health checks

Run these checks in order. Stop at the first failure and report the exact error.

1. Confirm the proxy config entry points to this repository:
   ```powershell
   python <path-to-antigravity-web-supervisor>/scripts/enable_direct_mcp.py --config <proxy-config> --check
   ```
   The command must return 0. `STALE` means the entry exists but points to another copy of the repository.
2. Confirm ports 3006 and 17755 are listening:
   ```powershell
   Get-NetTCPConnection -State Listen | Where-Object LocalPort -in 3006,17755
   ```
3. Read the bridge health endpoint:
   ```powershell
   Invoke-RestMethod http://127.0.0.1:17755/supervisor/health
   ```
   Require `ok: true`, `extensionConnected: true`, and the expected Gemini and AI Studio tabs in `tabs`.
4. Call your host `web_list_workers` and confirm both tabs have `mcpConnected: true`. Use the live tab IDs it returns. Do not rely on saved tab IDs.
5. To prove that the browser itself sees `web-supervisor`, ask one page to call `web-supervisor.web_list_workers` and inspect the reply or the proxy log. A host-side tool call is not enough for this check.

The proxy logs server connections and tool counts at startup. Look for `Connected to server: web-supervisor` and a tool count. The log location depends on the launcher; if the launcher writes proxy output to a file, inspect it there, otherwise use its console output.

## One-time bootstrap

The extension injects the full MCP tool instructions automatically only when a chat has `turnCount === 0` and no instructions chip. Existing chats do not learn newly added tools on their own.

- For an existing Gemini or Build chat, send one prompt through your host `web_dispatch_task` with `inject_instructions="always"` and `wait_mode="async"`. The injected text will include the current tool list, including the `web-supervisor.*` tools.
- For a brand-new chat, `inject_instructions="auto"` is sufficient.
- Do not inject the full rules again on every turn. One bootstrap per chat is enough; repeated long prompts add context pressure.

The bootstrap prompt must state these rules:

- Use the full browser tool names with the `web-supervisor.` prefix.
- Find the other tab with `web-supervisor.web_list_workers`; do not guess a `tabId`.
- Use `web-supervisor.web_dispatch_task` with `wait_mode="async"` for peer messages, then end the turn. Do not use synchronous wait in both directions.
- One project uses one AI Studio App. Never call `web_intervene(action="new_app")`. When the Build context reaches 200K tokens or OOM risk is high, write `HANDOFF.md` first and open a new chat inside the same App with `web_intervene(action="new_session")`.
- Only operate the two bound tabs. Do not open unrelated tabs or touch protected tabs.
- Stop using `[[TO_BUILD]]` and other host-relayed markers.
- Build model routing: Neon for daily work, Hydrogen only for repetitive mechanical work, Carbon for complex code, complex logic, or long-horizon reasoning. Check `contextModel` before dispatching and confirm the model after rotating to a new chat.
- Change the model with `web-supervisor.web_intervene(action="select_model", model=...)` on the target tab, then verify the returned before/after labels.

The complete bootstrap wording is in `docs/DIRECT_MCP_CHANNEL.md` under "宿主的职责".

## Verify the two-way handshake

A handshake is complete only when both directions appear as browser-side tool calls:

1. Gemini calls `web-supervisor.web_list_workers` and identifies the Build tab.
2. Gemini calls `web-supervisor.web_dispatch_task` to the Build tab with a short channel test and `wait_mode="async"`.
3. Build calls `web-supervisor.web_dispatch_task` back to the Gemini tab with a short acknowledgement.
4. You confirm the calls in the proxy log or in the worker replies. No message was forwarded by the host.

If the Build tab was already over 200K tokens, ask Gemini to rotate it with `web_intervene(action="new_session")` before sending technical work. The fresh Build chat should receive `inject_instructions="auto"` and start with the handoff, not the old chat history.

After the handshake, stop sending task prompts. Technical decisions and task coordination belong to Gemini and Build. Keep only the health checks running.

## Proxy restart and recovery

The proxy reads its configuration only at startup. Restart it after registering or removing a server. In this repository's reference deployment, the proxy's `webcodex` child also hosts the 17755 bridge. Restarting 3006 therefore briefly restarts 17755 too. The extension reconnects over its SSE loop after about 10 seconds.

Before restarting, confirm both tabs are idle. Then restart only the proxy process tree, not the watcher that supervises the proxy. The watcher preserves other `mcpServers` entries and rebinds the bridge. Recheck config, health, and both tab connections afterwards.

If a page still has the old tool list after a proxy restart, reload the page or the extension before sending the bootstrap prompt again. If the page shows `extension_not_connected`, check that the bridge is listening and that the extension's background script is running.

## Do not do these

- Do not relay user or task messages between the pages. Do not act as the technical director.
- Do not call `new_app`, and do not start a second bridge on 17755 while the proxy's own bridge is running.
- Do not modify source code or decide the implementation plan for the user's project in this mode.
- Do not report a direct handshake as successful based only on a host MCP call. Require browser-side evidence.
