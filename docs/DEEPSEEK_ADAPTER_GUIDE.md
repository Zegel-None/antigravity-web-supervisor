# 外部 Agent / 本地 DeepSeek 自主适配指南（Self-Adaptation Guide）

> 本文档面向 **本地 DeepSeek（如 DeepSeek Harness / DSH、以及任何支持标准 MCP stdio 或本地 HTTP/Shell 的 Agent 宿主）** 编写。
> 你可以把本文档直接交给你本地的 DeepSeek Agent，让它**自主阅读、挂载 MCP、接通 0-Token 哨兵、落地纯编排防护并完成端到端自测**，从而直接指挥浏览器里已登录的 **Google AI Studio Build** 与 **Google Gemini 网页端**。

---

## 1. 为什么可以零改造直接接入（架构解耦说明）

本套件（`antigravity-web-supervisor`）的底层控制链路**完全不绑定 Google Antigravity**：

```text
任意本地 Agent 宿主（DeepSeek / DSH / Claude Code / Codex / Antigravity / 自研脚本）
   │
   ├── 通道 A（推荐）：标准 MCP JSON-RPC 2.0 over stdio ──▶ mcp/supervisor_mcp.py (9 个 web_* 工具)
   ├── 通道 B（零 Token 后台等待）：Shell 启动 ───────────▶ mcp/watch_worker.py (每 15s 轮询，0 LLM Token)
   └── 通道 C（无 MCP 宿主兜底）：本地 HTTP RPC ──────────▶ http://127.0.0.1:17755/supervisor/rpc
                                                               │
                                                               ▼ (HTTP + X-Supervisor-Token)
                                                    bridge/server.py (127.0.0.1:17755)
                                                               │
                                                               ▼ (SSE /atp/events + /supervisor/ack)
                                                    Edge / Chrome 扩展 MCP-SuperAssistant-G (已打 Patch 1~9)
                                                      ├─ Google AI Studio Build (0%→100% 重施工 + 精确服务端 Token 探针)
                                                      └─ Google Gemini Web (Deep Research / Canvas / 快速审校 / 降级接力)
```

### 多宿主安全共存（Zero-Conflict Coexistence）
- **不要另起第二个 `bridge/server.py`**：只要本机已经跑着 `127.0.0.1:17755` 桥接服务与已打补丁的浏览器扩展，DeepSeek 只需**直接挂载 `mcp/supervisor_mcp.py`**，即可与 Antigravity 共享同一套浏览器控制桥。
- **不要改动浏览器扩展目录**：除非升级本仓库并执行 `extension/patch_extension.mjs`，否则 DeepSeek **严禁**手改扩展源码或在有任务运行时调用 `reload_extension`。
- **令牌位置**：本机共享令牌固定位于 `~/mcp-superassistant/supervisor-bridge.token`（`mcp/supervisor_mcp.py` 与 `mcp/watch_worker.py` 自动读取，无需手动硬编码）。

---

## 2. 接入第 1 步：挂载标准 MCP Server（`mcp/supervisor_mcp.py`）

`mcp/supervisor_mcp.py` 是纯标准库实现的无状态 stdio MCP Server（可选 `tiktoken` 用于离线 Gemini 400K 分词计数）。

### 2.1 标准 MCP 配置片段（通用 JSON）
将 `<PATH_TO_REPO>` 替换为本仓库实际绝对路径，加入到你的 Agent 宿主（如 DeepSeek Harness / DSH 的 MCP bundle 或宿主 `mcp_config.json`）：

```json
{
  "mcpServers": {
    "web-supervisor": {
      "command": "python",
      "args": ["<PATH_TO_REPO>/mcp/supervisor_mcp.py"],
      "env": {
        "WEB_SUPERVISOR_CONTEXT_LIMIT": "400000"
      }
    }
  }
}
```

### 2.2 可选环境变量
| 变量名 | 默认值 | 说明 |
|---|---|---|
| `WEB_SUPERVISOR_BRIDGE_URL` | `http://127.0.0.1:17755` | 本地 HTTP/SSE 桥地址 |
| `MCP_SUPERASSISTANT_DIR` | `~/mcp-superassistant` | 共享状态目录（存放 `supervisor-bridge.token`、`supervisor-mode.json`、`tool-telemetry.jsonl`） |
| `WEB_SUPERVISOR_MODE_FILE` | `<MCP_SUPERASSISTANT_DIR>/supervisor-mode.json` | 全局双模式状态文件路径（可选独立覆盖） |
| `WEB_SUPERVISOR_CALLER` | `host` | 调用方身份：本地宿主保持默认 `host`；3006 浏览器代理必须设为 `browser` 以启用服务端最小权限锁 |
| `WEB_SUPERVISOR_CONTEXT_LIMIT` | `400000` | 双端触发换窗告警的上下文 Token 上限 |
| `WEB_SUPERVISOR_RESET_HOUR_LOCAL` | *(自动按 00:00 PT)* | 可选覆盖每日重置小时；默认自动按 `America/Los_Angeles` 午夜（自动适配冬/夏令时） |
| `GEMINI_API_KEY`（或 `GOOGLE_API_KEY`） | *(空)* | 可选。配置后 Gemini 网页端优先调 Google 官方免费 `countTokens` API（3,000 RPM 免费，不扣推理额度）；未配置时自动使用本地 `tiktoken`（`o200k_base`）真实分词 |

### 2.3 暴露的 9 个 MCP 工具速查

| 工具名 | 核心参数 | 用途与关键返回字段 |
|---|---|---|
| `web_list_workers` | 无 | 列出所有在线 AI Studio / Gemini 标签页，含 `tabId`、`channelMode`、`state`、`diagnosis`、`contextTokens`、`oomRisk` |
| `web_dispatch_task` | `tab_id`, `prompt`, `profile` (`aistudio_autonomous` / `gemini_iterative`), `wait_mode` (`async` / `sync`), `thinking_level` (`auto`/`max`/`default`/`plan`/`deep_think`/`pro`/`flash`/`neon`), `gemini_tool` (`none`/`deep_research`/`canvas`/`search`/`image`/`video`/`music`), `file_paths`, `image_paths` | 注入并提交任务；默认保护未发送草稿；在 AI Studio `/apps` 落地页自动校验 2.5s 跳转，若遇 `CreateApplet 429` 返回 `ok: false, error: "landing_submit_rejected_or_rate_limited"` |
| `web_supervise_worker` | `tab_id`, `recent_turns`, `telemetry_minutes` | 获取最新回复、`sentinel`（`DONE`/`BLOCKED`）、精确 `contextTokens`（AI Studio 服务端 `uncached + cached`；Gemini `countTokens`/`tiktoken`）、`contextHighRisk`、`quotaExhausted`、`envVarRequired`、`hasImmersivePanel` |
| `web_wait_until_settled` | `tab_id`, `timeout_sec` (≤140), `settle_grace_sec` | 适合 `<2` 分钟短任务等待；遇到异常/完成立即提前返回 |
| `web_intervene` | `tab_id`（`get_mode`/`set_mode`/`reload_extension` 可省略）, `action` (`set_mode`/`get_mode`/`select_model`/`nudge`/`rescue`/`stop`/`reload`/`reload_extension`/`new_session`/`new_app`/`start_research`/`dismiss_alert`/`focus`), `mode`, `director_tab_id`, `worker_tab_id`, `handoff_path`, `message`, `model` | **重要**：`set_mode` 可零重启热切 `direct`/`host` 并绑定白名单；在 AI Studio 项目应用 (`/apps/<id>`) 内调用 `new_session` 会点击应用内右上角 **`+`（新对话）** 原地开 0 上下文空线程（保留 Max、不调 `CreateApplet`）；仅启动全新项目时才用 `new_app`。`select_model` 用 `model` 选 `neon`/`carbon`/`hydrogen` |
| `web_build_instructions` | `tab_id`, `action` (`get`/`set_project`/`clear_project`/`set_raw`/`reset`), `project_name`, `project_instructions`, `mode_preset` (`local_webcodex`/`cloud_publish_app`) | 读写 AI Studio Build **账号级全局** Custom Instructions（必须在进入 `/apps/<id>` 后调用；**每次新开/换绑 Build 工位必须 `set_project`（极简 `<=800` 字）或 `reset` 清空防串味**） |
| `web_subagent` | `action` (`spawn`/`list`/`collect`/`close`), `role` (`auditor`/`scout`/`mechanic`/`researcher`), `model` (`auto`/`inherit`/`neon`/`carbon`/`hydrogen`), `prompt`, `tab_id`, `close_after_collect` | 派生/回收独立只读 Gemini 子代理（上限 2 个并发；自动显式切换模型档位），用于独立红队审校与大文件/日志侦察省主对话上下文 |
| `web_governance` | `action`, `mission_id`, `contract_path`, `item_ids`, ... | 确定性计划契约治理（带外锁、SHA-256 资产校验、独立 E3 验收与 CR 审批） |
| `web_download_media` | `tab_id`, `save_dir`, `include_canvas`, `max_items`, `filename_prefix` | 导出 Gemini / AI Studio 生成的图片、视频、音频、Canvas 或 Deep Research 沉浸式长报告（`immersive_report.md`） |
| `web_open_worker` | `channel` (`aistudio_build`/`gemini`), `url`, `background` | 后台打开新工位标签页（已有副屏工位时优先复用，勿乱开新标签） |
| `web_close_worker` | `tab_id` | 关闭指定受控标签页（仅在确认无未保存工作时调用） |

### 2.4 如果宿主不支持 stdio MCP：直接 HTTP RPC 兜底
任意语言/脚本只需读取 `~/mcp-superassistant/supervisor-bridge.token`，向 `http://127.0.0.1:17755/supervisor/rpc` 发 `POST`：

```http
POST http://127.0.0.1:17755/supervisor/rpc
Content-Type: application/json
X-Supervisor-Token: <token-from-file>

{
  "action": "list_workers",
  "payload": {}
}
```

支持的核心 `action`：`list_workers`、`inspect`、`dispatch`、`intervene`、`new_session`、`new_app`、`reload_worker`、`custom_instructions`、`extract_media`、`open_worker`、`close_worker`；健康探测：`GET http://127.0.0.1:17755/supervisor/health`。

---

## 3. 接入第 2 步：接入 0-Token 后台哨兵（`mcp/watch_worker.py`）

对于 `>2` 分钟的长程开发任务（尤其是 AI Studio Build 0%→100% 施工），**切勿让 DeepSeek 每 2–3 分钟循环调用 `web_supervise_worker`**（会浪费大量主模型上下文与 Token）。

请用后台进程 / 长命令调用（`host` 模式盯单工位，`direct` 直连托管盯双工位）：

```bash
# host 模式（单工位）
python <PATH_TO_REPO>/mcp/watch_worker.py --tab-id <TAB_ID> --max-minutes 60

# direct 模式（双工位彻底托管：同时盯 Gemini 主脑与 Build 程序员）
python <PATH_TO_REPO>/mcp/watch_worker.py --mode direct --director-tab <G_TAB> --worker-tab <B_TAB> --max-minutes 60
```

`watch_worker.py` 每 15 秒轮询本地 `127.0.0.1:17755` 与 `tool-telemetry.jsonl`（**0 LLM Token 消耗**），仅在发生关键事件时退出并向 `stdout` 输出 ~10 行精简 JSON：

> 心跳节律：轮询本身 0 Token，但每次 `exitCode=3` 心跳会唤醒宿主并消耗一轮上下文。普通长任务用 `--max-minutes 60`；夜间或已有外层定时检查时拉长到 `90`–`120` 分钟，事件型退出与 `--auto-rescue` 保持不变。不要为每次心跳专门做 Compact（按阈值自动压缩即可）。

| 退出码 | 事件 (`event`) | DeepSeek 收到后的标准动作 |
|---|---|---|
| **`0`** | `done_sentinel` / `done_oom_warning` / `done_context_200k_warning` / `settled_idle` | 验收本地 `git diff` 与测试；若为 `done_context_200k_warning` / `done_oom_warning`，验收完立即写 `HANDOFF.md` 并调 `new_session` 换新线程 |
| **`2`** | `stalled_after_submit` / `needs_rescue` / `stalled` / `frozen_generating_no_progress` / `circuit_breaker_tripped` / `error_loop` | 立即按 `recommendedAction` 自动干预（`rescue` / `nudge` / `reload`）后重新挂起 `watch_worker.py` |
| **`2`** | `context_limit_200k` / `oom_high_risk` | **先写/更新 `HANDOFF.md`**，再调用 `web_intervene(tab_id, action="new_session")` 清上下文并接力下一波 |
| **`2`** | `quota_exhausted` | AI Studio Build 额度耗尽 → 切到 Gemini Web 接力；双池均耗尽 → 落盘 `HANDOFF.md` **立即停机汇报人类** |
| **`2`** | `env_var_required` / `blocked_sentinel` / `mcp_proxy_disconnected` / `tab_or_bridge_offline` | 立即汇报人类决策或修复环境（禁止静默跳过） |
| **`3`** | `heartbeat_still_working`（默认每 25 分钟） | 抽查 `git status` 确认网页端确实在推进而非概念死循环，然后继续重新挂载 `watch_worker.py` |

---

## 4. 接入第 3 步：在 DeepSeek 宿主侧移植「纯编排纪律与防退化锁」

Antigravity 通过 `hooks/orchestrator_guard.py` 防止长对话压缩后主模型「忘记监工身份、偷偷自己改业务源码」。DeepSeek 侧（例如 DSH 插件中间件 / Skill / 系统提示词约束）应按同等语义实现以下 **5 条核心纪律**：

1. **会话级写源码拦截（参考 `hooks/orchestrator_guard.py`）**：
   - 仅在用户显式开启编排模式（如首行 `/web-orch` 或 `开启网页编排模式`）时锁定当前会话；支持 `临时放行本地修改`（单轮）与 `关闭网页编排模式`。
   - 拦截所有直接修改业务源码的工具调用与写源码 Shell 命令；**放行** `PLAN*.md`、`HANDOFF*.md`、`ORCHESTRATOR_MISSION.md`、`docs/*.md` 以及只读/验收命令（`git status/diff/log`、`pytest`、`rg`、`watch_worker.py` 等）。
   - 上下文压缩后自动重注入角色锚点与已绑定 `tabId`。
2. **通道优先级、每日 16:00 回切与双池硬停**：
   - AI Studio Build 额度**每日 16:00（UTC+8 / 00:00 Pacific Time）重置清零**，默认绝对优先消耗 Build（重活、长活以及成批零碎轻活打包成 `PLAN_BATCH_*.md`）。
   - Gemini Web 仅用于 3 类场景：① Gemini 独占能力（`Deep Research`/`Canvas`/联网/生图视频音乐）；② 单次极轻秒回检查；③ Build 当日额度耗尽后的降级接力。
   - **跨 16:00 自动回切**：若因 Build 耗尽转到了 Gemini，在跨过下一个 16:00 且当前 Gemini 里程碑收口后，先对停放的 Build 页 `reload` 清缓存横幅，再切回 Build。
   - **双池均耗尽 → 必须停机**：写好 `HANDOFF.md` 向人类汇报，**绝不退回本地主模型代写业务源码**。
3. **一项目一 App + 400K 上下文上限 + 换线程前必写 HANDOFF**：
   - 每个项目只建/复用 **1 个** AI Studio Build App（`/apps/<uuid>`），绝不反复回 `/apps` 新建垃圾应用（否则触发 `CreateApplet 429`）。
   - **双端上下文上限均为 400,000 tokens**（AI Studio Build 精确服务端真值；Gemini 免费 `countTokens` 或本地 `tiktoken`）。触达 400K 或 `oomRisk == "high"` 时，**必须先写/更新 `HANDOFF.md`**，再调用 `web_intervene(action="new_session")` 开新线程（AI Studio 内自动点 `+`，Gemini 内原地开新对话）。
4. **AI Studio 全局指令隔离（极简防串味）& 禁止静默吞错**：
   - 开工或每次新开/换绑 Build 工位时，必须调用 `web_build_instructions(action="set_project", ...)` 写入**极简项目规则（<=800 字，仅含根目录、硬红线、验证命令）**或 `action="reset"` 清空；换项目或完工必须 `reset`/`clear_project`。
   - 任何 `ok: false`、warning、`landing_submit_rejected_or_rate_limited`、`env_var_required` 或重载失败，**必须显式上报人类**，禁止静默跳过。
5. **保护用户标签页与已置顶应用**：
   - 复用副屏已有工作标签页，不乱开新标签、不抢前台焦点；
   - **严禁操作人类正在日常对话的标签页或 Pin 住的受保护应用**；
   - **严禁在任何工作标签页处于 `generating` / `tool_running` 时重载浏览器扩展**。

---

## 5. 给本地 DeepSeek 的一键自举适配提示词（可直接复制发给 DeepSeek）

将下面这段提示词里的 `<PATH_TO_REPO>` 替换为本仓库本地路径后，直接发给你的本地 DeepSeek（例如 DeepSeek Harness）：

```markdown
请完整阅读本仓库的外部 Agent 适配文档：
`<PATH_TO_REPO>/docs/DEEPSEEK_ADAPTER_GUIDE.md`
以及统一双模式 Skill 与锁实现参考：
- `<PATH_TO_REPO>/skills/web-supervisor/SKILL.md`
- `<PATH_TO_REPO>/hooks/orchestrator_guard.py`

请按你当前宿主环境（DeepSeek Harness / 本地 Agent）的官方插件/MCP/Skill 规范，为自己完成适配，让你也能稳定编排和监督浏览器里的 Google AI Studio Build 与 Google Gemini 网页端：
1. 挂载标准 stdio MCP Server：`<PATH_TO_REPO>/mcp/supervisor_mcp.py`（复用本机已在运行的 `127.0.0.1:17755` 桥与扩展，不要另起第二个 bridge，不要改动扩展目录）。
2. 为自己配置配套的 Skill / 规则与会话级纯编排护栏（覆盖：Build 每日 16:00 重置优先与回切、一项目一 App + 先写 HANDOFF 再用 `new_session` 点应用内 `+`、双端 400K 上下文换窗门禁、新开/换绑 Build 必重设极简系统提示词、独立子代理 `web_subagent`、长任务挂 `mcp/watch_worker.py` 0-Token 哨兵、双池耗尽硬停、禁止碰用户受保护标签页与运行中扩展）。
3. 严格按文档 §6 的 6 步冒烟检查清单逐项实测验证，每步附上真实命令/工具回执后再向我汇报完成。
```

---

## 6. 适配完成自检清单（6 步实测验收）

DeepSeek 完成自我适配后，必须逐项跑通以下 6 步（全部真实执行并核验输出）：

1. **桥接健康探测**：请求 `GET http://127.0.0.1:17755/supervisor/health` 返回 `200 OK` 且 `ok: true`，确认共享令牌文件 `~/mcp-superassistant/supervisor-bridge.token` 存在可读。
2. **MCP 工具发现**：宿主成功加载 `web-supervisor` MCP，工具清单包含全部 11 个 `web_*` 工具且 `web_intervene.action` 包含 `new_session`、`new_app` 与 `select_model`。
3. **只读工位枚举**：调用 `web_list_workers`，确认能看到在线的 AI Studio Build / Gemini 标签页且无报错（确认识别并避开人类受保护标签页）。
4. **400K 精确 Token 通道验证**：对一个工作标签页调用 `web_supervise_worker`，确认返回 `contextTokens`（AI Studio 侧 `contextTokenSource == "aistudio_server_rpc"`；Gemini 侧 `gemini_count_tokens_api` 或 `local_tiktoken_o200k`）与 `contextLimitTokens == 400000`。
5. **0-Token 哨兵单次探针**：终端运行 `python <PATH_TO_REPO>/mcp/watch_worker.py --tab-id <TAB_ID> --once`，确认正常输出单条紧凑 JSON 且无 Python 异常。
6. **最小无破坏派发与护栏校验**：
   - 在非保护测试标签页上（或用户指定的空测试线程）验证一次最小 `web_dispatch_task(prompt="Reply ONLY with OK [[SUPERVISOR_DONE]]")` 并读回 `DONE`；
   - 验证在开启纯编排锁后，尝试直接编辑业务源码被拦截，而写 `PLAN_TEST.md` 与跑只读 `git status` 被放行。
