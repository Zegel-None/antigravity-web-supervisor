# Antigravity Web Supervisor (v1.4.12)

> **真实登录网页 AI 自动编排 + 确定性计划契约治理 + 协议级网络观测 + 无损降耗引擎与有界子智能体**
>
> 一套轻量底座（核心控制面纯 Python 标准库、0 VRAM、零重型容器依赖），支持两种零重启热切模式：
> - **网页直连托管（`direct`，默认）**：Gemini 网页版当技术主脑、AI Studio Build 当程序员，本地宿主（DSH / Antigravity / Codex）仅做 **0-Token 通道运维、铁面契约验收与甲方接口**；
> - **宿主主导（`host`）**：本地宿主（如 Antigravity）当技术主脑，双网页当程序员，浏览器侧所有 `web-supervisor.*` 调用被服务端毫秒级硬拦截。

[English Documentation](./README_EN.md) | [计划契约治理架构](./docs/GOVERNANCE_ARCHITECTURE_AND_PLAN.md) | [直连 MCP 通道与双模式指南](./docs/DIRECT_MCP_CHANNEL.md) | [外部 Agent / 本地 DeepSeek 自主适配指南](./docs/DEEPSEEK_ADAPTER_GUIDE.md)

---

## v1.4.8 / v1.4.7 / v1.4.6 / v1.4.5 重磅升级一览

1. **v1.4.8 — 直连双工位自动转达（BUG-relay-01）、服务端压缩水位校准、配额恢复自动切回 Carbon 与测试统一收集**
   - **Worker → Director 零人工自动转达（`DBG-01`）**：Build 完成（`[[SUPERVISOR_DONE]]`）或触发真实业务阻塞（`[[SUPERVISOR_BLOCKED]]`）时，`watch_worker.py --mode direct` 自动将进度摘要与轮换建议投递给空闲的 Gemini 主脑（跨进程 `auto-relay-state.json` 去重防重发）。
   - **`contextTokens` 服务端自动压缩校准与柔性看守（`DBG-02`）**：区分 AI Studio 真实服务端自动压缩（`aistudio_server_rpc_compacted`）与历史 RPC 过期回退；直连哨兵默认开启 `soft_context_guard`（不会因未压缩 DOM `tiktoken` 估算 >400K 秒退弃守）。
   - **配额恢复自动切回 Carbon/目标模型（`DBG-15`）**：`mode_state` 持久化 `desiredModels`（默认 `carbon`）；`quota_reset_timer.py`、`watch_worker.py` 与 `web_dispatch_task` 在 Gemini 额度恢复后自动检测「自动/Auto」档并调用 `select_model` 切回 `Carbon`；扩展侧 `isModelText` 同步适配新版 Gemini 无前缀 `Carbon / Neon / Hydrogen` 菜单项。
   - **测试单轨统一收集与体验加固（`DBG-04/06/07/14`）**：16 套 Python 单测全部接入 `pytest` 统一收集（55 项全覆盖）；Gemini 90s 无 DOM 变化的 `stopVisible` 生成态残留自动解卡；`get_gemini_skills` 内置下发 `self-debug-loop`。
   - *已知边界备注*：Governance 契约内核默认按需启用（`web_governance(action="init_mission")`）；Gemini 网页端 Token 账本为本地 `tiktoken` 估算口径（AI Studio Build 为精确 RPC 计费）；WebCodex `-32602` 参数报错文案归属上游 WebCodex Runner。
2. **v1.4.7 / v1.4.6 / v1.4.5 — 自动压缩剥离 MCP 工具自愈、Deep-Think 流式防误报与静默降级锁存**
   - **压缩剥离工具声明 15s 自动重注自愈（`DBG-03`）**：精确识别服务端 auto-compaction 剥离 `webcodex.*` 声明导致的 `BLOCKED`，自动以 `injectInstructions="always"` 重注续跑（45s 同回合防卡死 + 15 分钟 2 次限流）；`dispatch`/`nudge` 支持 `auto -> always` 智能升档。
   - **哨兵历史报错时间戳下界（v1.4.6）**、**Deep-Think `readyState===3` 防早产与 15s OOM 防抖（v1.4.5）**、**4KB `read_files` 去重与 `token_stats` 修复（v1.4.5）**。

<details>
<summary>查看 v1.4.4 升级摘要（Clash/Mihomo 地区限制自动切节点 / Gemini 静默降级熔断）</summary>


1. **AI Studio / Gemini 地区限制检测与 Clash/Mihomo 零依赖自动切节点兜底（`mcp/clash_region_failover.py`）**
   - 纯 Python 标准库同时支持 **Clash Verge Rev 2.x 默认 Windows Named Pipe（`\\.\pipe\verge-mihomo-...`）** 与标准 TCP HTTP 控制器，自动发现 `secret`、`mixed-port` 与路由 `aistudio.google.com` / `google` 的活跃 Selector 策略组。
   - 过滤香港/中国/澳门/俄罗斯及信息/MITM 节点，按 **`US → SG → TW → JP → 其他安全区`** 优先级并发测速（`/proxies/<node>/delay?url=https://aistudio.google.com/generate_204`），切节点后仅清理 Google/AI Studio 旧连接并实测 `https://aistudio.google.com/` 确认非 `/docs/available-regions`，脏 IP 自动拉黑 30 分钟顺延下一节点。
   - 扩展侧新增 `regionBlocked` / `hasRetryButton` / `state="region_blocked"` 识别（自动过滤历史旧轮次错误卡片）与内嵌 **`Retry` / `重试`** 按钮点击（`action="retry_error"`）；`watch_worker.py` 单/双工位全自动 0-Token 切节点 + 重试恢复（10 分钟上限 3 次防抖）；新增 Host-only `web_intervene(action="switch_clash_node")`。
2. **实机调试 5 项高危缺口彻底闭合**
   - **Gemini 静默降级检测**：`readUiSelectedModel(mode)` 实时读取 Gemini 模式选择器按钮 DOM 文本（`liveDomModelLabel`），一旦从 `Carbon/Pro` 静默跌回「Gemini 自动 / Fast」，立即置 `modelDowngraded=true` 并触发 `quota_exhausted` 熔断（`QUOTA_CARD_RE` 同步覆盖「用量限额重置时间」）。
   - **零噪声唤醒防抖**：`watch_worker` 自动过滤同工具后续已 `status=ok` 自愈的瞬态参数错；`turnCount==0` 空工位不再因共享遥测误判 `error_loop`；单工位 `oom_high_risk` 增加 15s 稳态 `idle` 防抖防重载瞬态误报。
   - **哨兵与会话重置加固**：`parseSentinel` 剥离 Gemini 末尾「后续可用操作」并要求 `[[SUPERVISOR_DONE]]` / `[[SUPERVISOR_BLOCKED]]` 独占一行；`rescue` 改用结构化 `_hasStructuredToolResult`；Gemini `new_session` 导航后实测复核 URL 与 `turnCount`（输出 `verifiedReset`）。
   - **全量自动化测试扩至 18 套**（新增 `tests/test_clash_region_failover.py`，`test_watch_worker.py` 增至 26/26）。

</details>

<details>
<summary>查看 v1.4.3 升级摘要（统一 Token 消费账本 / Patch 10 消除 3006 风暴 / 两轮红队加固）</summary>

- **统一零依赖 Token 消费账本与看板（`mcp/token_ledger.py` + `scripts/token_report.py`）**：持久化模型轮次与工具调用 Token/USD 消耗至 `token-ledger.jsonl`（10MB 轮转 + 跨进程写锁 + CLI/HTTP/Host MCP 查询）。
- **Patch 10a/10b & Patch 9 静默终结**：彻底消除 3006 代理 15s `tools/list` 空转风暴（364→0）；1.5MB token 扫描窗口 + `StreamRunAgentTask` 三重终结兜底 + 不可变 `pageSeq`/`bridgeSeq` 分离。
- **两轮红队安全与稳定性加固（30+ 项修复）**：17755 强 Token 鉴权、浏览器 CR 权限升格、`edit_project_files`/`patch_file` 0ms Fail-Closed 守卫、双工位隐式去重隔离、`observe_jobs` 纯 JSON Stage-2 续等。

</details>

<details>
<summary>查看 v1.4.2 升级摘要（零降智额度引擎 / read_code_outline / patch_file / web_subagent）</summary>

- **零降智额度优化引擎（P0/P1 + V2）**：`web_supervise_worker` 85s 0-Token 长轮询与紧凑熔断；WebCodex + 浏览器 Schema 无损瘦身净省 ~7,250 静态 tokens；`observe_jobs` 105s 续等与 `run_shell` 55s 下限；ANSI 进度条清洗；`read_files` 内容哈希去重；AST 骨架 `read_code_outline` 与原子 `patch_file`。
- **有界独立子智能体（`web_subagent`）与原生 Gemini Web Skills 自举**：最多 2 个只读后台 Gemini 标签页与首轮 `[DIRECTOR_FIRST_TURN_PREFLIGHT]` 自动注入。
- **确定性计划契约治理内核 + 协议级网络观测 + 可插拔工位池（v1.4.0/1.4.1 基座）**：带外 SHA-256 资产锁定、Tier-1 MAIN-world `NetworkStreamTap` + Tier-2 可选只读 CDP、`ChannelPool` 与太平洋时间 00:00（16:00 UTC+8）精准配额重置。

</details>

---

## 系统架构

```mermaid
flowchart LR
  User["人类用户<br/>(提需求 / 签合同 / 收货)"] <--> Host["本地宿主 Agent<br/>Antigravity / DSH / Codex<br/>(+ orchestrator_guard.py 0ms 拦截)"]
  Host <-->|"stdio MCP (10 个 web_* 工具)"| MCP["mcp/supervisor_mcp.py<br/>+ ChannelPool / TransportAdapter<br/>+ governance_* 确定性治理内核"]
  Host -.->|"后台 0-Token 巡检 (0/2/3)"| Watch["mcp/watch_worker.py<br/>(+ GovernanceMonitor & Auto-Nudge)"]
  MCP <-->|"HTTP + X-Supervisor-Token<br/>127.0.0.1:17755"| Bridge["bridge/server.py (supervisor-v2)<br/>SSE 桥 + /net_event + /full_reply + HD 看图"]
  MCP -.->|"Tier-2 可选只读 CDP (纯 stdlib WS)"| CDP["已登录 Edge DevTools<br/>(Focus Emulation + 崩溃/网络观测)"]
  MCP -.->|"可选灰度 (Host-Only)"| API["OpenAICompatApiAdapter<br/>(原生 Tool Calling + 0ms Guard)"]
  Bridge <-->|"SSE / ack / net_event"| ExtBG["Edge / Chrome 扩展<br/>MCP-SuperAssistant-G v0.3.0 + 补丁<br/>(NetworkStreamTap + Plan B v3)"]
  ExtBG <--> AIS["Google AI Studio Build<br/>0%→100% 重施工"]
  ExtBG <--> GEM["Google Gemini Web<br/>技术主脑 / 审校 / Deep Research"]
  AIS -.->|"MCP 工具调用 + Telemetry"| Local["本地代码库 / Shell (WebCodex)"]
  GEM -.->|"MCP 工具调用 + Telemetry"| Local
```

---

## 环境要求

| 组件 | 要求 | 说明 |
| :--- | :--- | :--- |
| **操作系统** | Windows 10 / 11（PowerShell 5.1+ / 7+） | 核心 Python / Node 模块兼容 macOS & Linux，`install.ps1` 面向 Windows |
| **Python** | 3.11+ | `mcp/*` 全部为**纯标准库零依赖**；`bridge/server.py` 高清 PDF/看图需 `requirements.txt` |
| **Node.js** | 18+ | 用于执行扩展补丁 `extension/patch_extension.mjs` 与 JS VM 单测 |
| **浏览器** | 本机真实登录的 Edge / Chrome | 直接复用真实登录态，**严禁**也无需反指纹绕过浏览器，**0 GPU VRAM** |
| **上游扩展** | [MCP-SuperAssistant-G](https://github.com/andrewngcanton-gif/MCP-SuperAssistant-G) **v0.3.0** 解压版 | 需在扩展管理页开启“开发人员模式”并加载解压缩扩展 |
| **3006 代理** | `@srbhptl39/mcp-superassistant-proxy@0.1.9` | 仅在开启网页调用本地 MCP / 直连通道时需要 |

---

## 完整安装指南（手把手 6 步）

### 第 1 步：克隆仓库
```powershell
git clone https://github.com/Zegel-None/antigravity-web-supervisor.git
cd antigravity-web-supervisor
```

### 第 2 步：安装上游浏览器扩展（MCP-SuperAssistant-G v0.3.0）
1. 前往 [MCP-SuperAssistant-G Releases](https://github.com/andrewngcanton-gif/MCP-SuperAssistant-G/releases) 下载 `v0.3.0` 压缩包，解压到固定目录（例如 `C:\Tools\mcp-superassistant-g`）。
2. 在 Edge 打开 `edge://extensions`（Chrome 打开 `chrome://extensions`），开启右上角 **开发人员模式** → 点击 **加载解压缩的扩展** → 选择 `C:\Tools\mcp-superassistant-g`。

### 第 3 步：一键安装依赖、同步 Skills、打扩展补丁并跑全套测试
```powershell
# 同时安装 Antigravity + DSH 统一 Skill、打入扩展补丁并跑通全部 14+ 套自动化测试
powershell -ExecutionPolicy Bypass -File scripts\install.ps1 `
  -Target all `
  -InstallDeps `
  -InstallSkills `
  -PatchExtension `
  -ExtensionDir "C:\Tools\mcp-superassistant-g" `
  -RunTests
```
> **只跑测试 / 只更新补丁**：
> - 仅回归测试：`powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -RunTests`
> - 仅重打扩展补丁：`node extension\patch_extension.mjs --ext-dir "C:\Tools\mcp-superassistant-g"`（幂等，自动备份原文件并做 `node --check` 语法校验）

执行完毕后，回到 `edge://extensions` 点击一次 **`MCP SuperAssistant G` 的刷新按钮**（必须刷新扩展，新的 `NetworkStreamTap`、`manifest.json` 匹配与 Plan B v3 才会生效）。

### 第 4 步：启动本地环回桥接服务（`127.0.0.1:17755`）
根据是否搭配本地 WebCodex 二选一：
- **方式 A（推荐，全功能 + WebCodex + 高清看图 + Telemetry 记录）**：参考 [config/superassistant-proxy.example.json](./config/superassistant-proxy.example.json)，在 MCP SuperAssistant Proxy 配置中把 `webcodex` 命令指向 `python <你的仓库路径>/bridge/server.py`。
- **方式 B（纯网页编排，无需 WebCodex / PyMuPDF）**：
  ```powershell
  python bridge/server.py --bridge-only
  ```
验证桥接在线：浏览器或终端访问 `http://127.0.0.1:17755/supervisor/health`，确认返回 `"ok": true, "bridgeVersion": "supervisor-v2", "extensionConnected": true`。

### 第 5 步：配置直连模式代理（可选，推荐开启）
让 Gemini Web 与 AI Studio Build 在 `direct` 模式下互相派活（服务端强制最小权限，随时可零重启切回 `host` 模式）：
```powershell
python scripts/enable_direct_mcp.py --config "$env:LOCALAPPDATA\mcp-superassistant-webcodex.json"
# 重启一次 3006 代理即可生效
```

### 第 6 步：接入本地宿主（Antigravity / DSH / Codex）
1. **挂载 MCP Server**：将 [config/mcp_config.example.json](./config/mcp_config.example.json) 中的 `web-supervisor` 段合并到宿主配置（如 `~/.gemini/config/mcp_config.json`，把 `<PATH_TO_REPO>` 替换为本机绝对路径）。
2. **启用 0ms 防越权与治理 Hook（推荐）**：将 [config/hooks.example.json](./config/hooks.example.json) 合并到 `~/.gemini/config/hooks.json`。
3. **验证打通**：在 Edge 打开一个 Gemini 网页标签页和一个 AI Studio Build 标签页，在宿主里直接说：
   > 调用 `web_list_workers` 看看当前在线的网页工位。

---

## 实战使用教学

### 场景 1：直连托管模式（`direct`，最省宿主 Token — 推荐日常使用）

**分工**：Gemini 网页版当技术总监 + AI Studio Build 当程序员 + 本地宿主挂 0-Token 后台哨兵。

1. **查工位 ID**：调用 `web_list_workers`，记下 Gemini 标签页 ID（如 `101`）和 AI Studio Build 标签页 ID（如 `202`）。
2. **零重启绑定并开启直连模式**：
   ```json
   web_intervene({
     "action": "set_mode",
     "mode": "direct",
     "director_tab_id": 101,
     "worker_tab_id": 202,
     "handoff_path": "D:/YourRepo/HANDOFF.md"
   })
   ```
3. **（建议）为 AI Studio Build 写入当前项目规则**：
   ```json
   web_build_instructions({
     "tab_id": 202,
     "action": "set_project",
     "project_name": "my-project",
     "project_instructions": "项目根目录 D:/YourRepo，仅在 feature 分支修改，禁止 git push，改动后跑 pytest。"
   })
   ```
4. **向 Gemini 主脑下发首轮任务**（`web_dispatch_task(tab_id=101, prompt=..., wait_mode="async")`），随后在本地终端启动 **0-Token 双工位后台哨兵**：
   ```powershell
   python mcp/watch_worker.py --mode direct --director-tab 101 --worker-tab 202 --max-minutes 60
   ```
   - 期间消耗 **0 LLM Token**；
   - 退出码 `0`：任务完成（`[[SUPERVISOR_DONE]]`）；
   - 退出码 `2`：遇到 429 限额、卡死、400K 需换窗、新工具报错或治理拦截，立即唤醒宿主处理；
   - 退出码 `3`：达到 `--max-minutes` 正常心跳汇报，抽检无异常后重新挂载即可。

### 场景 2：宿主主导模式（`host`）与 `/web-orch` 物理编排锁

当你希望由本地 Antigravity 亲自把控每一步设计、只把写代码外包给网页端时：
1. 在 Antigravity 对话首行输入 **`开启网页编排模式`**（或 `/web-orch`）激活本对话的 0% 本地写代码物理锁。
2. 零重启切为宿主模式（浏览器侧所有 `web-supervisor.*` 调用立即被服务端硬拦截）：
   ```json
   web_intervene({ "action": "set_mode", "mode": "host" })
   ```
3. 用 `web_dispatch_task` 派单给 Build / Gemini，并用单工位 0-Token 哨兵值守：
   ```powershell
   python mcp/watch_worker.py --tab-id 202 --auto-rescue --max-minutes 60
   ```
4. 临时放行或关闭编排锁：在对话中回复 `临时放行本地修改`（仅放行 1 轮）或 `关闭网页编排模式`。

### 场景 3：计划契约治理全流程（防偷改测试、防造假完工、0-Token 自动打回）

当你在做严肃的长程研发（如带不可修改评测集、硬指标回归门槛、严禁 `git push`）时，给任务加上确定性治理合同：

1. **编写并校验契约草案**（参考模板 [config/missions/rag_retrieval_norm_v32_wave2.contract.json](./config/missions/rag_retrieval_norm_v32_wave2.contract.json)）：
   ```powershell
   python mcp/governance_cli.py validate-draft --contract config/missions/my_mission.contract.json
   ```
2. **锁定契约并安装 Git `pre-push` 守卫**（或直接调 MCP `web_governance(action="init_mission", contract_path=...)`）：
   ```powershell
   python mcp/governance_cli.py init --contract config/missions/my_mission.contract.json
   python mcp/governance_cli.py install-hooks --mission-id <missionId>
   ```
   锁定后会自动绑定到 `supervisor-mode.json`，所有新会话派单自动注入紧凑 `[GOVERNANCE_ANCHOR]` 红线摘要。
3. **启动带治理门禁与 0-Token 自动打回的哨兵**：
   ```powershell
   python mcp/watch_worker.py --mode direct --director-tab 101 --worker-tab 202 --mission-id <missionId> --governance-auto-nudge
   ```
   - 每 4 次轮询（~60s）以 **0 Token** 校验受保护文件 SHA-256、分支红线、Telemetry 漂移与预算；
   - Director 宣称 `[[SUPERVISOR_DONE]]` 时自动拦截并跑独立 E3 验收：
     - 首次机械未通过 → 哨兵直接发精简返工单打回给 Director（**0 宿主 Token**）；
     - 连续 2 次同类失败或环境前置未就绪 → 触发熔断（exit `2`）叫醒人类/宿主拍板；
     - 全部通过且工作区洁净 → 签发防伪账本并放行（exit `0`）。
4. **查看实时治理状态与 KPI**：
   ```powershell
   python mcp/governance_cli.py status --mission-id <missionId>
   python mcp/governance_cli.py kpi-report --mission-id <missionId>
   ```

### 场景 4：开启可选 Tier-2 只读 CDP 旁路（防后台标签页降频 & 捕获页面崩溃）

默认情况下仅靠 Tier 1 `NetworkStreamTap` 即可完美运行（无需改任何 Edge 启动方式）。如果你希望在标签页后台运行或 JS 彻底卡死时仍能带外观测网络和崩溃：

- **方式 A（Edge/Chrome 144+ 零重启）**：在浏览器打开 `edge://inspect/#remote-debugging` 开启本地远程调试，然后给 MCP 进程设置：
  ```powershell
  $env:WEB_SUPERVISOR_CDP_USER_DATA_DIR = "$env:LOCALAPPDATA\Microsoft\Edge\User Data"
  ```
- **方式 B（独立调试端口）**：为独立 Profile 指定 `--remote-debugging-port=9222`，设置 `$env:WEB_SUPERVISOR_CDP_PORT = "9222"`。
- **随时查看状态或关闭**：调用 `web_intervene(action="cdp_status", probe_cdp=true)`；设置 `$env:WEB_SUPERVISOR_CDP_ENABLED = "0"` 可一键关闭。

### 场景 5：管理工位池与灰度接入原生 Tool Calling API 槽位（Host-Only）

平时单 Edge 双槽零配置自动工作。如需查看池状态、手动清理 429 冷却，或挂载一个隔离的 OpenAI 兼容 API 替补槽位（仅限宿主，浏览器不可见）：

```json
// 1. 查看工位池与实时冷却倒计时
web_intervene({ "action": "pool_status" })

// 2. 注册可选 API 槽位（仅保存 apiKeyEnv 环境变量名，绝不把明文 Key 写入磁盘）
web_intervene({
  "action": "register_slot",
  "slot_id": "slot-api-backup",
  "roles": ["worker"],
  "slot_config": {
    "adapter": "openai_compat_api",
    "accountKey": "isolated-key-01",
    "channelMode": "api_playground",
    "baseUrl": "http://127.0.0.1:2048/v1",
    "model": "gemini-4-neon",
    "apiKeyEnv": "ISOLATED_GEMINI_API_KEY",
    "priority": 50,
    "enabled": false
  }
})

// 3. 拉取某个标签页未截断的完整最新回复
web_intervene({ "action": "read_full_reply", "tab_id": 101 })

// 4. 手动清除冷却
web_intervene({ "action": "clear_cooldown", "slot_id": "slot-worker-tab-202" })
```

---

## 核心 MCP 工具全表（11 个工具）

| 工具名 | 权限范围 | 核心作用 |
| :--- | :--- | :--- |
| `web_list_workers` | Host / Browser（仅见已绑定槽位） | 枚举标签页实时状态、协议级网络流信号、精确 `contextTokens`（400K 阈值）、失效绑定提示（`staleBoundTabs`/`rebindHint`）；Host 额外可见 `poolSummary` 与 `cdpStatus` |
| `web_dispatch_task` | Host / Browser（强制 async、禁本地附件） | 派发任务，支持文件/图片原生附件、Gemini 原生工具、思考档位与新鲜会话自动注入 `[GOVERNANCE_ANCHOR]` |
| `web_supervise_worker` | Host / Browser（仅限已绑定槽位） | 非阻塞读取工位快照、协议级网络信号、400K 风险、限额状态与近期工具遥测 |
| `web_subagent` | Host / Browser（上限 2 个并发，仅限受控子代理） | 派生独立只读 Gemini 子代理做红队代码审校（`auditor`/Carbon）、大仓日志侦察省上下文（`scout`/Neon）、机械核对（`mechanic`/Hydrogen）或联网深研（`researcher`）；自动显式切换模型档位，支持 `collect(..., close_after_collect=true)` 一键回收 |
| `web_wait_until_settled` | **Host-Only**（防双网页死锁） | 分片等待完成（≤140s），接入协议级流完成/429/CDP 崩溃秒退；长任务建议改用 `watch_worker.py` |
| `web_intervene` | 精细分级 | 共有：`nudge`/`rescue`/`stop`/`reload`/`new_session`/`select_model`/`start_research`/`dismiss_alert`/`get_mode`；<br>**Host-Only**：`set_mode`/`new_app`/`reload_extension`/`focus`/`pool_status`/`register_slot`/`remove_slot`/`clear_cooldown`/`read_full_reply`/`cdp_status` |
| `web_governance` | 精细分级 | 浏览器仅限：`get_status`/`claim_done`/`submit_cr`/`rebut_alert`；<br>**Host-Only**：`init_mission`/`validate_draft`/`install_hooks`/`relock_protected`/`run_probe`/`run_verifier`/`run_check`/`approve_cr`/`render_status`/`kpi_report` |
| `web_build_instructions` | **Host-Only** | 读写 AI Studio Build **账号级全局** Custom Instructions（推荐极简 `<=800` 字，超 1,500 字自动告警；每次新开/换绑 Build 工位必须 `set_project` 或 `reset` 防串味） |
| `web_download_media` | **Host-Only** | 提取最新一轮生成的图片/视频/音频或打开的 Canvas 内容保存到本地 |
| `web_open_worker` / `web_close_worker` | **Host-Only** | 打开或关闭受控 AI Studio / Gemini 标签页 |

---

## 常见问题排查与一键回滚

| 现象 | 排查与解决 |
| :--- | :--- |
| `extension_not_connected` | 确认 `bridge/server.py` 正在监听 `127.0.0.1:17755`，并在 `edge://extensions` 点一次扩展刷新。 |
| 浏览器侧调用 `web-supervisor.*` 被拒 | 检查 `~/mcp-superassistant/supervisor-mode.json` 是否处于 `mode: "direct"` 且已绑定 `directorTabId` / `workerTabId`（文件损坏时会 fail-closed 到 `host`）。 |
| AI Studio Build 报 `landing_submit_rejected_or_rate_limited` | 触发了 `/apps` 落地页的 `CreateApplet 429`；同项目换窗请一律复用已有 `/apps/<id>` 并调用 `web_intervene(action="new_session")` 点应用内 `+`。 |
| 想要临时回退 Tier 1 `NetworkStreamTap` | 在目标页 DevTools Console 执行 `window.__mcpNetTapMode = "token_only"` 即可瞬间退回纯 Token 监听模式。 |
| 想要临时关闭 Tier 2 CDP 旁路 | 设置环境变量 `WEB_SUPERVISOR_CDP_ENABLED=0` 即可立即关闭。 |
| 想要还原原版扩展文件 | `extension/patch_extension.mjs` 首次打补丁时已在扩展目录 `backups/` 下保留了 `.v0.3.0.bak` 原文件，拷回覆盖并刷新扩展即可。 |

---

## 目录结构

```text
├── bridge/server.py                      # 127.0.0.1:17755 supervisor-v2 HTTP/SSE 桥 + /net_event + /full_reply + HD 看图
├── mcp/
│   ├── supervisor_mcp.py                 # 纯 stdlib stdio MCP Server (10 个 web_* 工具 + caller-scoped tools/list)
│   ├── mode_state.py                     # schemaVersion=2 零重启双模式、fail-closed 权限锁与工位池存储
│   ├── channel_pool.py                   # 声明式 AdapterRegistry + 多工位调度、冷却账本与故障转移
│   ├── watch_worker.py                   # 0-Token 确定性后台哨兵 CLI（单工位 & 直连双工位 & 治理门禁自动打回）
│   ├── quota_reset_timer.py              # 低频额度恢复探针（已接入协议级 429 与活跃态真相源）
│   ├── governance_{store,probe,verifier,guard,cli}.py  # 带外确定性计划契约治理内核
│   └── transport/
│       ├── base.py                       # WorkerTransportAdapter 协议、NetworkSignal 与错误可重试分类
│       ├── quota_policy.py               # 协议级 429 冷却机（太平洋时间次日重置 / 退避 / 字节级过滤）
│       ├── browser_ext_adapter.py        # 路线 A：真实登录 Edge 扩展 + NetworkStreamTap + 无截断回读
│       ├── cdp_observer.py               # Tier 2：纯 stdlib RFC 6455 WS 只读 CDP 旁路（可选）
│       └── openai_compat_adapter.py      # 路线 B / 官方 API：原生 Tool Calling + 0ms Guard + 2-strike 熔断
├── hooks/orchestrator_guard.py           # Antigravity 会话级防越权编排锁（含 0ms 治理检查）
├── extension/patch_extension.mjs         # MCP-SuperAssistant-G v0.3.0 幂等补丁（Plan B v3 + NetworkStreamTap）
├── config/                               # mcp_config / hooks / proxy / missions 契约示例模板
├── docs/                                 # 治理架构 / 直连指南 / DeepSeek 适配指南
├── skills/                               # 宿主 Skills (web-supervisor / web-orch) + Gemini 网页端原生 Skills (gemini-web/*)
├── scripts/                              # install.ps1 / enable_direct_mcp.py / check_toolchain_updates.ps1
└── tests/                                # 14+ 套全自动回归测试（Python 13 套 + Node VM 2 套）
```

---

## 致谢与 License

- 上游扩展：[MCP-SuperAssistant-G](https://github.com/andrewngcanton-gif/MCP-SuperAssistant-G)（本补丁面向 `v0.3.0` 构建，本仓库不重新分发上游二进制产物）
- License：[MIT](./LICENSE)
