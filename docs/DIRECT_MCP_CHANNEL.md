# 直接 MCP 通道

本文说明如何让 Gemini Web 与 Google AI Studio Build 两个网页通过 MCP SuperAssistant 代理直接调用本仓库的 `web-supervisor` 工具，以及宿主（Antigravity、DSH、Codex 等本地 MCP 客户端）在其中的职责。读完后，你能完成代理配置、判断通道是否健康，并知道网页端需要遵守的规则。

## 架构

```text
Gemini Web / Google AI Studio Build
        │  调用 web-supervisor.web_*
        ▼
MCP SuperAssistant Proxy（SSE 3006，聚合多个 MCP server）
        │  stdio
        ▼
mcp/supervisor_mcp.py（9 个 web_* 工具）
        │  HTTP 127.0.0.1:17755，X-Supervisor-Token
        ▼
127.0.0.1:17755 HTTP/SSE 桥
        │  SSE 命令与回执
        ▼
浏览器扩展 MCP-SuperAssistant-G v0.3.0 → Gemini / AI Studio 标签页

宿主（Antigravity / DSH / Codex）
        └─ 只检查代理配置、3006 端口、17755 桥、扩展连接与工位状态，不转发消息
```

宿主仍然可以挂载同一个 `mcp/supervisor_mcp.py`，用于巡检、一次性引导和直连验证。网页端的消息由它们自己的 MCP 工具调用直接送达对方标签页。

代理会在工具名前加上 server 名。配置里的 server 名是 `web-supervisor` 时，网页看到的工具名是 `web-supervisor.web_list_workers`、`web-supervisor.web_dispatch_task` 等。宿主自己的 MCP 工具名由宿主的命名规则决定，DSH 中它们以 `mcp__web-supervisor__` 开头。

## 前置条件

- 浏览器扩展 MCP-SuperAssistant-G v0.3.0 已按本仓库安装步骤打补丁并加载，并且扩展已连接 `http://127.0.0.1:17755/atp/events`。直连通道不需要再改扩展源码。
- MCP SuperAssistant Proxy 已运行，SSE 端口为 3006。本仓库按 `@srbhptl39/mcp-superassistant-proxy@0.1.9` 验证。
- 代理配置中已有 `webcodex` 或其他本地 MCP server，便于同时使用 WebCodex 工具。
- 至少一个 Gemini 标签页和一个 AI Studio Build 标签页已打开。
- 宿主侧已能通过自己的 `web-supervisor` MCP 调用 `web_list_workers`。

## 配置浏览器代理

脚本 `scripts/enable_direct_mcp.py` 向代理配置文件中的 `mcpServers` 加入一个 `web-supervisor` 条目。它保留原有 server 和其他键，在写入前生成带时间戳的备份，并且只改配置文件，不启动或停止进程。

Windows 下默认读取 `%LOCALAPPDATA%\mcp-superassistant-webcodex.json`。如果代理启动器通过 `CONFIG_PATH` 指定了其他位置，请用 `--config` 传入同一个文件。

先预演并检查备份目标：

```powershell
python scripts/enable_direct_mcp.py --config "C:\Users\<you>\AppData\Local\mcp-superassistant-webcodex.json" --dry-run
```

确认输出中的 Python 路径和 `mcp/supervisor_mcp.py` 路径正确后写入：

```powershell
python scripts/enable_direct_mcp.py --config "C:\Users\<you>\AppData\Local\mcp-superassistant-webcodex.json"
```

脚本默认使用当前 Python 解释器。代理运行在另一个进程里，找不到 Python 时，用 `--python "<path-to-python>"` 指定绝对路径。

写入后检查配置：

```powershell
python scripts/enable_direct_mcp.py --config "C:\Users\<you>\AppData\Local\mcp-superassistant-webcodex.json" --check
```

`--check` 只有在条目名为 `web-supervisor`、启动参数指向当前仓库的 `mcp/supervisor_mcp.py` 且 `env.WEB_SUPERVISOR_CALLER == "browser"` 时才返回 0。指向旧副本时返回 1 并打印 `STALE`，缺少 `caller=browser` 标记时返回 1 并打印 `STALE_CALLER`。

需要回退时：

```powershell
python scripts/enable_direct_mcp.py --config "C:\Users\<you>\AppData\Local\mcp-superassistant-webcodex.json" --remove
```

配置文件中的完整条目形状见 `config/superassistant-proxy.example.json`。也可以手工合并，但手工修改没有自动备份。

### 重启代理

代理只在启动时读取配置。写入后需要重启代理进程，代理会重新启动所有 `mcpServers`，并让扩展重新连接。

在本仓库的参考部署里，3006 代理与 17755 桥可能由同一个 `webcodex` 子进程提供，例如自定义的 WebCodex 门面会同时启动 17755 桥。此时重启 3006 会短暂重启 17755，扩展的 SSE 连接会断开，然后自动重连。切换前要确认两个工位都已空闲，并且没有正在执行的工具调用。

不要在 17755 已有桥监听时再启动第二个桥。`bridge/server.py` 支持随 `webcodex` 门面启动，也支持 `--bridge-only` 单独启动，同一时间只选择一种方式。如果单独启动的桥被代理下的门面进程占用，后启动的进程只保留 stdio 门面，容易造成状态和 token 不一致。

重启后查看代理启动日志，应出现类似下面的记录：

```text
Connected to server: webcodex
Connected to server: web-supervisor
Server web-supervisor has 9 tools
```

日志由启动代理的程序输出。如果启动器把代理输出写到文件（本机参考部署为 `~/mcp-superassistant/proxy.log`），按那个文件查看；否则看启动器的控制台输出。

## 网页可用的工具

浏览器中的工具名带代理前缀。当前仓库提供 9 个：

| 浏览器工具名 | 网页端权限（`WEB_SUPERVISOR_CALLER=browser`） | 用途 |
|---|---|---|
| `web-supervisor.web_list_workers` | `direct` 允许（仅返回已绑定工位对） | 列出已绑定标签页状态、工具连接、上下文用量和近期遥测 |
| `web-supervisor.web_dispatch_task` | `direct` 允许（强制 `async`、禁本地附件、限已绑定标签页） | 向对方已绑定标签页异步发送任务或消息 |
| `web-supervisor.web_supervise_worker` | `direct` 允许（限已绑定标签页） | 非阻塞读取对方标签页最新回复、诊断与工具结果 |
| `web-supervisor.web_intervene` | `direct` 允许安全动作（限已绑定标签页；硬禁 `new_app` / `reload_extension` / `focus` / `set_mode`） | `nudge`、`rescue`、`stop`、`reload`、`new_session`、`select_model`、`start_research`、`dismiss_alert`、`get_mode` |
| `web-supervisor.web_governance` | `direct` 允许最小集合（`get_status`/`claim_done`/`submit_cr`/`rebut_alert`） | 查询治理状态、声明子项完成、提交变更申请、限时反驳告警 |
| `web-supervisor.web_subagent` | `direct` 允许（上限 2 个并发子代理，且 `collect`/`close` 仅限受控子代理标签页） | 派生独立只读 Gemini 子代理做红队审校（`auditor`/Carbon）、大仓日志侦察省上下文（`scout`/Neon）、机械核对（`mechanic`/Hydrogen）或联网深研（`researcher`） |
| `web-supervisor.web_wait_until_settled` | **网页端硬禁止**（仅宿主可用） | 防止两个网页互相阻塞 140 秒造成死锁 |
| `web-supervisor.web_open_worker` / `web_close_worker` | **网页端硬禁止**（仅宿主可用） | 打开/关闭受控标签页 |
| `web-supervisor.web_build_instructions` | **网页端硬禁止**（仅宿主可用） | 读写 AI Studio Build 全局自定义指令 |
| `web-supervisor.web_download_media` | **网页端硬禁止**（仅宿主可用） | 下载页面生成媒体到本地磁盘 |

完整参数、默认值和返回字段见 `docs/DEEPSEEK_ADAPTER_GUIDE.md` 的“9 工具速查”。切到 `host` 模式时，以上所有工具对网页端均立即硬拒绝（无需重启 3006）。

### 两个网页直接互调

1. 宿主先通过 `web_intervene(action="set_mode", mode="direct", director_tab_id=..., worker_tab_id=...)` 绑定工位白名单。
2. 双方调用 `web-supervisor.web_list_workers`，获取已绑定的对方 `tabId`。
3. 一方调用 `web-supervisor.web_dispatch_task`，把 `tab_id` 设为对方标签页并传 `wait_mode="async"`（服务端也会对网页端自动强制 `async`），然后结束本轮。
4. 接收方处理完后，用同样方式把结果异步发回发送方的 `tabId`。
5. 需要了解对方状态时，使用非阻塞的 `web-supervisor.web_supervise_worker` 或 `web-supervisor.web_list_workers`，不要通过宿主转发消息。

## 网页端规则与服务端硬护栏

以下边界由 `mcp/mode_state.py` 在服务端强制拦截（同时提示词仍应写明以减少无效试错）：

- 一个项目只使用一个 AI Studio App。`web_intervene` 的 `new_app` 会回到 `/apps` 创建新 App，只在明确启动全新项目时使用；已有项目严禁使用。需要新会话时，用 `new_session` 在同一个 App 内点 `+` 新对话。
- 当前上下文达到 400K Token 或页面显示高 OOM 风险时，先写或更新 `HANDOFF.md`，再在同一个 App 内用 `new_session` 换新会话，然后把新会话指向交接文件。不要把新任务继续塞进旧会话。
- 只操作已绑定的工作标签页与通过 `web-supervisor.web_subagent` 派生的临时子代理。不要调用 `web_open_worker` 打开无关标签页，也不要对受保护的用户标签页调用 `web_close_worker` 或 `web_intervene`。
- 每次新开或换绑 AI Studio Build 工位时，宿主必须用 `web_build_instructions(action="set_project")` 写入极简项目规则（推荐 `<= 800` 字符，绝不重复冗长 MCP JSONL 语法）或 `action="reset"` 清空旧项目残留。
- 不要继续使用 `[[TO_BUILD]]`、`[[ASK_USER:...]]` 之类由宿主转发的标记。这些标记在直连模式下没有消费者；直接调用对方的 MCP 工具即可。
- 宿主只做通道巡检和一次性引导，不替两个网页决定技术方案。技术判断、派活和验收由 Gemini 与 Build 直接完成。

### Build 和 Gemini 模型选择

AI Studio Build 的底层模型由 AI Studio Build 页面的 `设置` 对话框里的 `Select the model for chat` 下拉设置；Gemini Web 的底层模型由页面上的打开模式选择器设置。`web_dispatch_task` 的 `profile` 与 `thinking_level` 不改变这个模型。派发前用 `web_list_workers` 返回的 `contextModel` 核对当前模型。不要把新会话的模型自动当成 `Gemini 4 Neon`；本机当前这个 App 的设置显示为 `Gemini 4 Hydrogen`，切换后以 `contextModel` 为准。

- 日常默认使用 `Gemini 4 Neon`。
- 只用 `Gemini 4 Hydrogen` 执行重复、机械、判断量很小的任务。
- 复杂代码、非常复杂的逻辑和长程推理使用 `Gemini 4 Carbon`。
- 页面和宿主都可以调用 `web_intervene(tab_id=<目标>, action="select_model", model="neon"|"carbon"|"hydrogen")`。对 AI Studio Build，它打开 `设置 → Select the model for chat` 并选中对应项；对 Gemini Web，它打开模式选择器并选中 `4 Neon`、`4 Hydrogen` 或 `4 Carbon`。返回结果里的 `before` 和 `after` 用于确认切换结果，之后仍用 `web_list_workers` 的 `contextModel` 复核。
- 旧会话已经超过 400K 时，不要继续向旧会话加工作；轮换到新会话后先确认模型符合任务要求。

## 宿主的职责

宿主的职责是维持通道可用，并把配置和规则一次性告诉网页：

1. 确认代理配置条目指向当前仓库，且 3006 与 17755 都在监听。
2. 调用 17755 的 `GET /supervisor/health`。返回的 `extensionConnected` 应为 `true`，`tabs` 应包含目标 Gemini 与 AI Studio 标签页。
3. 用宿主自己的 `web_list_workers` 检查两个标签页的 `mcpConnected` 和状态。
4. 需要确认浏览器真的看到了 `web-supervisor` 工具时，让一个网页调用 `web-supervisor.web_list_workers`，观察调用的返回或代理日志。宿主自己的工具调用成功不能证明浏览器侧可用。
5. 重启代理或首次启用后，给已有对话强制注入一次当前 MCP 工具说明。扩展只在 `turnCount === 0` 时自动注入；旧对话不会自动学习新工具。使用宿主的 `web_dispatch_task`，传 `inject_instructions="always"` 和 `wait_mode="async"`。新建的 Build 会话使用 `inject_instructions="auto"` 即可。
6. 需要切换模型时调用宿主的 `web_intervene(tab_id=..., action="select_model", model="neon"|"carbon"|"hydrogen")`，核对返回的 `before`/`after`，再用 `web_list_workers` 的 `contextModel` 复核。
7. 之后停止转发消息。宿主只在通道断开、代理需要重启、页面需要机械干预时行动。真正的技术协调由两个网页直连完成。

下面的引导词可以在首次启用或换新会话时发给 Gemini，再让它直接告诉 Build：

```text
你现在可以直接调用 MCP 工具。浏览器里的工具名带代理前缀：
web-supervisor.web_list_workers、web-supervisor.web_dispatch_task、
web-supervisor.web_supervise_worker、web-supervisor.web_wait_until_settled、
web-supervisor.web_intervene。

请先调用 web-supervisor.web_list_workers 找到 Gemini 与 AI Studio Build 的 tabId。
向对方派活或回消息时，用 web-supervisor.web_dispatch_task，显式传 wait_mode="async"，
然后结束本轮，不要同步等待。

不要再使用 [[TO_BUILD]] 或其他宿主转发标记。规则：一个项目只用一个 AI Studio App，
严禁 web_intervene(action="new_app")；只在已绑定的工作标签页与受控子代理之间通信；上下文达到 400K 时，
先写 HANDOFF，再在同一个 App 内用 new_session 换新会话。切换模型时调用
web_intervene(action="select_model", model="neon"|"carbon"|"hydrogen")；日常默认 Neon，
机械重复用 Hydrogen，复杂代码或长程推理用 Carbon。需要独立代码审校或消化大文件/长日志以节约主对话上下文时，
调用 web-supervisor.web_subagent(action="spawn", role="auditor"|"scout"|"mechanic"|"researcher", model="auto"|"inherit", prompt=...) 派只读子代理（上限 2 个），完成后用 collect(..., close_after_collect=true) 回收。
```

宿主发送过一次工具说明后，不要为了“提醒规则”反复转发。规则已经进入网页对话上下文；再次长提示会增加 400K 上下文压力。

## 验证与排障

最小验收包含四件事：

1. `python scripts/enable_direct_mcp.py --config <代理配置> --check` 返回 0。
2. 3006 与 17755 都在监听；`/supervisor/health` 的 `extensionConnected` 为 `true`，两个目标标签页都在列表中。
3. 代理日志出现 `web-supervisor` server 已连接和工具数量记录。
4. 一个网页调用 `web-supervisor.web_list_workers` 成功，并能在代理日志或双方对话里看到另一网页通过 `web-supervisor.web_dispatch_task` 发回消息的痕迹。宿主没有转发这条消息。

常见问题：

- **网页看不到新工具**：代理没有重启，扩展没有重连，或当前网页是旧对话且没有强制注入。先确认配置和日志，再重载扩展或页面，最后用 `inject_instructions="always"` 重新注入。
- **`extension_not_connected`**：扩展没有连上 17755。检查浏览器扩展是否启用、是否加载了补丁后的 `background.js`，以及 17755 是否由唯一一个桥进程占用。
- **`mcp_proxy_disconnected`**：网页内扩展的 3006 连接断开。检查 3006 是否在监听，扩展是否重载。
- **`--check` 返回 `STALE`**：条目存在但指向旧仓库或旧路径。运行配置脚本重新写入，或手工改成当前仓库的 `mcp/supervisor_mcp.py`。
- **配置写入后过一会儿又变回原样**：代理启动器可能每 5 秒重写配置。它的更新逻辑应保留其他 `mcpServers`；如果仍然覆盖，检查启动器版本，确认它只修改自己的 server。
- **`HTTP 401` 或标签页列表为空**：`supervisor_mcp.py` 与 17755 桥必须读取同一个 token 文件。默认位置是 `~/mcp-superassistant/supervisor-bridge.token`。不要给桥设置一个与 MCP server 不同的 `MCP_SUPERASSISTANT_DIR`。
- **同步等待卡住**：网页之间使用 `wait_mode="async"`。同步模式最长阻塞 140 秒，双向同步会互相等待。

## 安全边界与零重启模式护栏

`scripts/enable_direct_mcp.py` 会在 3006 代理的 `web-supervisor` 配置中自动注入环境变量 `WEB_SUPERVISOR_CALLER=browser`，而宿主端默认为 `host`。运行模式保存在 `~/mcp-superassistant/supervisor-mode.json`（默认 `direct`），宿主可通过 `web_intervene(action="set_mode", mode="direct"|"host", director_tab_id=..., worker_tab_id=..., handoff_path=...)` 毫秒级切换，无需重启代理或扩展：

- **安全边界（`WEB_SUPERVISOR_CALLER=browser`）**：
  - `host` 模式：服务端立即硬拦截所有浏览器端 `web-supervisor.*` 调用（返回 `direct_channel_disabled_in_host_mode`）；状态文件异常/损坏时采用 **fail-closed** 策略默认回落至 `host` 模式。
  - `direct` 模式：仅放行 `web_list_workers`、`web_dispatch_task`（强制 `async`、禁本地附件）、`web_supervise_worker`、`web_intervene`（安全子动作）、`web_governance`（最小集合）与 `web_subagent`（上限 2 个并发、仅可回收受控子代理标签页）；硬拦截 `web_wait_until_settled`、`web_open_worker`、`web_close_worker`、`web_download_media`、`web_build_instructions` 及 `new_app`/`reload_extension`/`focus`/`set_mode`。
  - 未绑定白名单时，网页端无法操作任何标签页（`bound_tabs_not_configured`）且 `web_list_workers` 返回空列表；绑定 `(directorTabId, workerTabId)` 后，浏览器端严格隔离在该工作对内。

请仍保持 3006 与 17755 仅绑定本机回环（`127.0.0.1`），不暴露至局域网或公网。

## 相关文件

- `mcp/mode_state.py`：零重启热态模式状态机、绑定白名单、最小权限拦截器与 16:00 每日重置判断。
- `mcp/supervisor_mcp.py`：11 个工具和 stdio MCP 入口（含 `web_governance`、`web_subagent`、`set_mode`/`get_mode`/`select_model`、协议级网络信号与 `waiting_for_peer` 诊断）。
- `bridge/server.py`：17755 HTTP/SSE 桥，以及可选的 WebCodex stdio 门面。
- `mcp/watch_worker.py`：供宿主后台运行的 0-Token 工位哨兵（支持单工位 `--tab-id` 与直连双工位 `--mode direct`）。
- `scripts/enable_direct_mcp.py`：写入、移除和检查代理配置（自动注入 `WEB_SUPERVISOR_CALLER=browser`）。
- `config/superassistant-proxy.example.json`：同时包含 `webcodex` 与 `web-supervisor` 的配置示例。
- `skills/web-supervisor/SKILL.md`：全宿主统一双模式 Skill（替代旧版拆分 Skill）。
- `docs/DEEPSEEK_ADAPTER_GUIDE.md`：宿主挂载、9 工具参数和自检步骤。
