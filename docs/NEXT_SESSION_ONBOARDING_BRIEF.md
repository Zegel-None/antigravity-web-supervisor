# Next Session Onboarding Brief — Browser Control, Transport Adapter & Channel Pool Research

> **Prepared**: 2026-12-17
> **Primary Repo**: `D:\Agent-Studio\antigravity-web-supervisor` (pre-indexed with `srclight` + `codegraph`, both gitignored)
> **Local Reference Repos**: `D:\Agent-Studio\Deepseek-Harness\DSH-Oss-Research-and-Deployments\web-supervisor-oss-refs\` (all 5 shallow-cloned & pre-indexed with `srclight`)

---

## 1. `antigravity-web-supervisor` Current Architecture Map (25 Code Files, 9 Test Suites All Green)

| Layer | Files | Symbols | Status & Role |
| :--- | :--- | :---: | :--- |
| **Transport / Bridge** | `bridge\server.py` (69 KB)<br>`extension\patch_extension.mjs` (191 KB) | 103<br>62 | **Target of upcoming upgrade**: loopback bridge (`127.0.0.1:17755`) + Edge extension patcher (DOM injection, Plan B v3 watchdog, tool telemetry writer). |
| **MCP Control Plane & Watcher** | `mcp\supervisor_mcp.py`<br>`mcp\mode_state.py`<br>`mcp\watch_worker.py`<br>`mcp\quota_reset_timer.py`<br>`mcp\ai_studio_rescue_retry.py` | 69<br>40<br>40<br>20<br>14 | Stdio MCP server (zero third-party deps), hot-switch `direct`/`host` mode + browser least-privilege guard + caller-scoped `tools/list` projection, 0-token single/direct watcher (`0/2/3` exit codes). |
| **Plan Contract Governance Kernel** *(MUST PRESERVE)* | `mcp\governance_store.py`<br>`mcp\governance_probe.py`<br>`mcp\governance_verifier.py`<br>`mcp\governance_guard.py`<br>`mcp\governance_cli.py` | 73<br>30<br>30<br>21<br>15 | **Complete & verified across 6 audit rounds**: out-of-band root-of-trust (`~/mcp-superassistant/governance/<missionId>/`), SHA-256 protected assets (Git + non-Git), hash-chained `ledger.jsonl`, 0-token drift/budget/sequence probe, independent E3 verifier (`cmd`/`http`/`metric_json`), 0ms pre-write/pre-push guard, `--governance-auto-nudge`, `GOVERNANCE_ANCHOR` auto-injection. See `docs\GOVERNANCE_ARCHITECTURE_AND_PLAN.md`. |
| **Host Guard & Skills** | `hooks\orchestrator_guard.py`<br>`skills\web-supervisor\SKILL.md`<br>`scripts\install.ps1` | 37 | Antigravity PreToolUse guard (now includes 0ms governance check); single-source skill synced to `~/.dsh/skills/web-supervisor/SKILL.md` and `~/.gemini/config/skills/web-supervisor/SKILL.md`. |
| **Test Suite** | `tests\test_*.py` (9 suites) + `tests\test_supervisor_bridge.mjs` | — | Run all Python suites + sync skills via `powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -Target all -InstallSkills -RunTests`. |

---

## 2. Pre-Cloned & Pre-Indexed Open-Source Reference Repos (Ready Locally)

Root: `D:\Agent-Studio\Deepseek-Harness\DSH-Oss-Research-and-Deployments\web-supervisor-oss-refs\`

| Repo | Local Path | Stack | Indexed Files / Symbols | Immediate Entry Docs & Focus |
| :--- | :--- | :--- | :---: | :--- |
| **AIStudioToAPI** | `...\web-supervisor-oss-refs\AIStudioToAPI` | Node.js / JS | 69 / 830 | Read `CLAUDE.md`, `README.md`, `src/` — how it drives AI Studio Build & exposes OpenAI/Gemini/Anthropic API |
| **AIStudio2API** | `...\web-supervisor-oss-refs\AIStudio2API` | Go | 515 / 8,756 | Read `README.md`, `cmd/`, `internal/` — Playground/Build reverse proxy, multi-client API & streaming/error detection |
| **nanobrowser** | `...\web-supervisor-oss-refs\nanobrowser` | TS / WXT Chrome Ext | 374 / 3,063 | Read `AGENTS.md`, `CLAUDE.md`, `entrypoints/`, `src/` — real-login extension multi-agent messaging, state sync & recovery |
| **chrome-devtools-mcp** | `...\web-supervisor-oss-refs\chrome-devtools-mcp` | TypeScript / CDP | 348 / 2,675 | Read `AGENTS.md`, `src/`, `skills/` — standard CDP attach to real browser, Network stream/429 capture & console diagnostics |
| **WebAI2API** | `...\web-supervisor-oss-refs\WebAI2API` | Node.js / JS | 81 / 1,374 | Read `README.md`, `config.example.yaml`, `src/`, `supervisor.js` — Adapter registry, multi-window/account Pool & quota failover |

---

## 3. Verified Fast-Reading Commands (Windows)

```powershell
# 1. Instant symbol search & file outline (NOTE: on Windows pass backslash relative paths to `srclight symbols`)
cd "D:\Agent-Studio\antigravity-web-supervisor"
srclight search "dispatch"
srclight symbols "bridge\server.py"
codegraph explore "direct pair watcher"
codegraph callers "_rpc"

# 2. Query any pre-indexed reference repo without reading whole directories
cd "D:\Agent-Studio\Deepseek-Harness\DSH-Oss-Research-and-Deployments\web-supervisor-oss-refs\nanobrowser"
srclight search "message"

# 3. Structural AST search across Python / JS / TS
sg -p 'function $_($$$)' "D:\Agent-Studio\antigravity-web-supervisor\extension\patch_extension.mjs"

# 4. JS/TS dependency architecture graph (great for nanobrowser, chrome-devtools-mcp, WebAI2API)
depcruise --output-type err-long src
```
