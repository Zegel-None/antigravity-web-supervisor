# Antigravity Web Supervisor

> 一套底座、两种零重启热切模式：既支持 **宿主主导（`host`）**（如 Antigravity 额度充裕时当技术主脑，双网页当程序员），也支持 **网页直连托管（`direct`，默认）**（由 Gemini 网页当技术主脑、AI Studio Build 当程序员、DSH/Antigravity 仅做 0-Token 通道运维与甲方接口）。

[English Documentation](./README_EN.md) | [外部 Agent / 本地 DeepSeek 自主适配指南](./docs/DEEPSEEK_ADAPTER_GUIDE.md) | [直连 MCP 通道与双模式指南](./docs/DIRECT_MCP_CHANNEL.md)

---

## 为什么做这套工具

1. **充分利用双网页独立额度池**：AI Studio Build 适合带着完整规格书一口气从 0 跑到 100%，Gemini 网页端适合多轮讨论、代码审校、Deep Research 与 Canvas；平时切来切去手动复制粘贴太耗精力。
2. **复用真实登录态与原生 MCP 能力**：不另起 Playwright / CDP 浏览器，直接复用 `MCP-SuperAssistant-G` 的原生注入通道、文件附件上传和本地工具调用（如 WebCodex），不抢窗口焦点、不丢登录态。
3. **解决网页端长程运行容易卡死的痛点**：内置 **Plan B v3 全局看门狗**（自动点未执行的工具卡、自动批量插入工具结果、防空转死锁）与 **AI Studio Build 全局系统指令读写接口**。
4. **防止主对话在上下文压缩后「忘了规矩自己撸代码」**：提供会话级 **防越权编排锁（`orchestrator_guard.py`）**，仅在声明 `开启网页编排模式` 的单个对话内生效，物理拦截直接改源码，只允许写计划/验收文档与调度网页端。
5. **高清多模态看图升级**：配套 `render_pdf_pages` / `read_media` 工具与插件补丁，将 PDF 单页/局部裁剪图与本地图片转为原生浏览器 `File` 附件直接注入 AI Studio / Gemini 输入框，文本里 0 字节 Base64 污染。

---

## 系统架构

```mermaid
flowchart LR
  User["人类用户<br/>(只和 Antigravity 对话)"] <--> AGY["Antigravity<br/>编排 / 审校 / 验收<br/>(+ orchestrator_guard.py)"]
  AGY <-->|"stdio MCP (9 个 web_* 工具)"| MCP["mcp/supervisor_mcp.py<br/>(+ mcp/watch_worker.py 0-Token 哨兵)"]
  MCP <-->|"HTTP + X-Supervisor-Token<br/>127.0.0.1:17755"| Bridge["bridge/server.py<br/>(HTTP/SSE 共享桥 + HD PDF/看图)"]
  Bridge <-->|"SSE 推送 + /ack 回执"| ExtBG["Edge / Chrome 扩展<br/>MCP-SuperAssistant-G (v0.3.0 + 补丁)<br/>background.js"]
  ExtBG <--> AIS["Google AI Studio Build<br/>0%→100% 重施工<br/>(Global System Instructions + Plan B v3)"]
  ExtBG <--> GEM["Google Gemini Web<br/>迭代分析 / 审校 / 原生工具<br/>(Deep Research / Canvas / Search / Media)"]
  AIS -.->|"MCP 工具调用"| Local["本地代码库 / Shell<br/>(WebCodex 等本地 MCP)"]
  GEM -.->|"MCP 工具调用"| Local
```

---

## 核心能力一览

### 1. Antigravity MCP 工具集（`mcp/supervisor_mcp.py`）
| 工具名 | 作用 |
|---|---|
| `web_list_workers` | 枚举当前浏览器里所有 AI Studio / Gemini 标签页状态、空闲/生成中、Plan B 指标、上下文膨胀风险与近期工具遥测 |
| `web_dispatch_task` | 向指定标签页派发任务；支持附带本地文件/图片（`.md`/`.pdf`/`.png` 等最多 6 个）；支持 Gemini 切换原生工具（`deep_research` / `canvas` / `search` / `image` / `video` / `music`）以及双边思考/模型档位切换（`thinking_level`：`default` / `max` / `deep_think` / `pro` / `flash` / `neon`）；默认保护人类未发送草稿 |
| `web_supervise_worker` | 无干扰读取标签页最新回复、完成信号（`[[SUPERVISOR_DONE]]` / `[[SUPERVISOR_BLOCKED]]`）、精确 `contextTokens`（200K 上下文换窗预警）、限额卡片（`quota_exhausted`）、卡死/密钥弹窗（`env_var_required`）、Deep Research 沉浸式长报告与近期报错 |
| `web_wait_until_settled` | 分片等待网页端完成（单次上限 140s，避免触发 Antigravity 180s MCP 超时），遇到卡死/额度耗尽/断连/需要填环境变量密钥立即提前返回；长任务推荐直接改用后台 0-Token 哨兵 `mcp/watch_worker.py` |
| `web_intervene` | 干预与模式控制：`set_mode` / `get_mode`（**宿主专属、零重启热切** `direct`/`host` 模式并绑定工位白名单与 `HANDOFF.md` 接力路径）、`select_model`（Build 设置或 Gemini 模式菜单切 Neon/Carbon/Hydrogen）、`nudge`、`rescue`、`stop`、`reload`、`new_session`（Build 应用内点 **`+` 新对话** 保持一项目一 App 避免 `CreateApplet 429`；Gemini 原地开新会话）、`new_app`（仅全新项目用）、`start_research`、`dismiss_alert`、`focus` |
| `web_build_instructions` | 读写 AI Studio Build 的**全局 Custom instructions**，内置双段模板（通用工程底线 + 当前项目槽位），支持 `local_webcodex` 与 `cloud_publish_app` 两套预设，切换/结束项目一键清空防串味 |
| `web_download_media` | 将 Gemini / AI Studio 最新一轮生成的图片、视频、音频或已打开的 Canvas 代码/文档直接提取并保存到指定本地目录 |
| `web_open_worker` / `web_close_worker` | 按站点同窗口打开或关闭受控标签页（仅允许 `aistudio.google.com` / `gemini.google.com`） |

### 2. 浏览器扩展补丁（`extension/patch_extension.mjs`）
基于上游 `MCP-SuperAssistant-G v0.3.0` 的幂等补丁脚本（自动备份原文件，可反复执行并带 `node --check` 语法校验）：
- **Plan B v3 全局自主看门狗**：自动补点漏执行的工具卡、自动批量插入多个待插入结果、首轮 `/apps -> /apps/<id>` URL 跳转不断链。
- **原生文件/高清图片注入**：拦截 MCP `ImageContent` 并剥离 Base64，自动转为 `File` 附件注入输入框，等待附件上传就绪后再自动发送。
- **AI Studio Build 全局指令自动化** + **Gemini `+` 菜单（「上传和工具」→「更多工具」）自动化切换** + **Deep Research / Canvas 沉浸式长报告提取**。
- **Patch 9 精确 200K 上下文守护**：
  - AI Studio Build：通过 `manifest.json` 注册 MAIN-world 只读旁路脚本（`content/token_tap_main.js`），直接捕获 Google 服务端真实 `uncached + cached` 输入 Token，并在每轮 `StreamRunAgentTask` 结束后静默只读刷新（0 推理消耗）。
  - Gemini Web：提取含折叠工具结果卡片的完整 `textContent`，由 `supervisor_mcp.py` 优先调 Google 官方免费 `countTokens`（配 `GEMINI_API_KEY` 时，3,000 RPM 免费）或本地 `tiktoken o200k_base` 精确分词统计，到 200K 自动触发写 `HANDOFF.md` + `new_session`。
- **一项目一 App + `/apps` 429 防假报**：同项目轮换默认点应用内 `+` 开空线程不碰 `CreateApplet`；`/apps` 落地页点发送后校验 2.5s 跳转，遇 `429` 明确返回 `landing_submit_rejected_or_rate_limited`。
- **0-Token 后台哨兵（`mcp/watch_worker.py`）**：长任务挂后台每 15s 确定性轮询，期间消耗 **0 LLM Token**，完成/异常/200K/25m 心跳秒级唤醒主对话。
- **UI 噪音清理**：回读 Gemini / AI Studio 回复时自动过滤思考过程与推荐追问按钮文案。

### 3. 会话级防越权编排锁（`hooks/orchestrator_guard.py`）
- **默认完全静默**：普通对话零影响。
- **按需激活（行首精确触发，不误触闲聊）**：在任意 Antigravity 对话首行顶格输入 `/web-orch` 或 `开启网页编排模式`（可前置 `/goal`），仅锁定当前对话：
  - 物理拦截 `write_file` / `edit_file` / 写源码类 Shell 命令 / 写代码类 MCP 工具；
  - 放行计划文档（`PLAN*.md`、`HANDOFF*.md`、`ORCHESTRATOR_MISSION.md`、`docs/*.md`）与只读/测试命令（`git diff`、`pytest`、`rg` 等）；
  - 检测到 `/compact` 上下文压缩后，自动重新注入角色提醒与已绑定的标签页 ID。
- **随时解锁**：`临时放行本地修改`（单轮临时放行，下一轮自动重新上锁）；`关闭网页编排模式`（永久关闭本对话锁定）。

### 4. 配套 Skills（`skills/`）
- **`web-supervisor`（唯一统一主 Skill，全宿主通用）**：同时适用于 DSH / Codex / Antigravity，用同一份 Skill 管理 `direct`（两段式彻底托管）与 `host`（宿主主导）双模式、零重启切换、`HANDOFF.md` 换主脑接力、模型路由、200K 主动轮换与 16:00 切回 Build；不再需要删装多套冲突 Skill。
- `web-orch`（Antigravity 斜杠命令 `/web-orch`）：双态启动器——在旧对话里自动按 `session-handoff` 写 `HANDOFF.md` + 生成极简新对话启动词；在新对话里直接触发物理编排锁并按 `web-supervisor`（`host` 模式）开工。

### 5. 统一双模式热切与最小权限护栏（`mcp/mode_state.py` + 3006 代理）
- **一套底座，零重启切换**：3006 代理永久挂载 `web-supervisor` 并设置 `WEB_SUPERVISOR_CALLER=browser`（通过 `scripts/enable_direct_mcp.py` 写入）；全局状态落在 `~/mcp-superassistant/supervisor-mode.json`（默认 `direct`）。
- **`host` 模式**：宿主调 `web_intervene(action="set_mode", mode="host")` 后，服务端**毫秒级硬拦截**浏览器侧所有 `web-supervisor.*` 调用，无需改代理配置、无需重启 3006。
- **`direct` 模式**：放行 Gemini ↔ Build 互调，但服务端硬拦截高危操作（禁 `new_app` / `open/close` 标签页 / `reload_extension` / `set_mode` / 本地文件附件 / 同步等待死锁），且严格限制网页端只能操作宿主绑定的那一对 `(directorTabId, workerTabId)` 工作标签页，受保护私人标签页在列表和调用层均被隔离。
- **双工位 0-Token 哨兵（`watch_worker.py --mode direct`）**：同时盯 Gemini 主脑与 Build 程序员；Build 干活时 Gemini 等待自动识别为 `waiting_for_peer`（不误报 `stalled`），遇断连/卡死/双边静默/200K/16:00 重置立即唤醒宿主执行分级自愈或轮换。详见 [直连 MCP 通道与双模式指南](./docs/DIRECT_MCP_CHANNEL.md)。

---

## 环境要求

- **OS**：Windows 10/11（PowerShell 5.1+ / 7+；核心 Python/Node 脚本兼容 macOS/Linux，安装脚本目前针对 Windows）
- **Python**：3.11+（`mcp/supervisor_mcp.py` 与 `hooks/orchestrator_guard.py` 为纯标准库零依赖；完整 PDF/图片渲染需 `requirements.txt`）
- **Node.js**：18+（用于运行扩展补丁与单元测试）
- **浏览器扩展**：上游 [MCP-SuperAssistant-G](https://github.com/andrewngcanton-gif/MCP-SuperAssistant-G) **v0.3.0** 解压版（开发模式加载到 Edge 或 Chrome）
- **Antigravity**：支持 `mcp_config.json`、`hooks.json` 与 `skills/` 的版本
- **MCP SuperAssistant Proxy**（仅直连通道需要）：`@srbhptl39/mcp-superassistant-proxy@0.1.9`，SSE 端口 3006，并已配置至少一个本地 MCP server。

---

## 快速开始（6 步上手）

### 第 1 步：克隆仓库
```powershell
git clone https://github.com/Zegel-None/antigravity-web-supervisor.git
cd antigravity-web-supervisor
```

### 第 2 步：下载并解压上游 `MCP-SuperAssistant-G v0.3.0`
1. 从 [MCP-SuperAssistant-G Releases](https://github.com/andrewngcanton-gif/MCP-SuperAssistant-G/releases) 下载 `v0.3.0` 扩展包并解压到本地目录（例如 `C:\Tools\mcp-superassistant-g`）。
2. 在 Edge/Chrome 打开 `edge://extensions`（或 `chrome://extensions`），开启**开发人员模式** → **加载解压缩的扩展**，选中该目录。

### 第 3 步：运行安装与补丁脚本
```powershell
.\scripts\install.ps1 -ExtensionDir "C:\Tools\mcp-superassistant-g"
```
脚本会自动完成：
1. 安装 `requirements.txt`（`httpx`、`PyMuPDF`、`Pillow`、`tiktoken`）；
2. 将统一的 `web-supervisor` 与 `web-orch`（`/web-orch` 斜杠命令）Skill 安装到 `~/.gemini/config/skills/`（传 `-Target dsh` 或 `-Target all` 时同步安装 `web-supervisor` 到 `~/.dsh/skills/`）；
3. 自动备份原版 `index.iife.js` / `background.js` 并打入本套件全部补丁；
4. 运行模式与权限锁测试 + Hook 单元测试 + 哨兵单元测试 + 扩展 VM 单元测试 + 直连配置工具测试 + 模型选择测试；
5. 输出带本机绝对路径的配置片段。

完成后，在浏览器扩展页点击一次 **重新加载 `MCP SuperAssistant G`**。

### 第 4 步：启动本地桥接服务（`127.0.0.1:17755`）
根据你是否使用 WebCodex 二选一：
- **方式 A（推荐，配合 WebCodex + 高清看图）**：参考 [config/superassistant-proxy.example.json](./config/superassistant-proxy.example.json)，在 MCP SuperAssistant Proxy 中将 `webcodex` 的启动命令指向 `python <repo>/bridge/server.py`。
- **方式 B（纯网页编排，无需 WebCodex）**：直接运行独立桥接模式（无需 PyMuPDF）：
  ```powershell
  python bridge/server.py --bridge-only
  ```

### 第 5 步：可选，开启网页直连 MCP 通道
如果你希望 Gemini Web 与 AI Studio Build 两个页面直接调用 `web-supervisor` 工具互相派活：
```powershell
python scripts/enable_direct_mcp.py --config "$env:LOCALAPPDATA\mcp-superassistant-webcodex.json"
# 重启一次 3006 代理，再查看代理日志和 17755 /supervisor/health
```
脚本会保留 `webcodex` 等已有 server 并生成配置备份。完整规则、工具全名和双向握手验收见 [直连 MCP 通道指南](./docs/DIRECT_MCP_CHANNEL.md)。宿主只监督通道健康，不转发消息。

### 第 6 步：接入 Antigravity
1. 将 [config/mcp_config.example.json](./config/mcp_config.example.json) 中的 `web-supervisor` 段合并到 `~/.gemini/config/mcp_config.json`（替换 `<PATH_TO_REPO>` 为本机路径）。
2. *（推荐）* 将 [config/hooks.example.json](./config/hooks.example.json) 合并到 `~/.gemini/config/hooks.json`，启用会话级防越权编排锁。
3. 重载 Antigravity MCP，在浏览器打开一个 AI Studio Build 标签页和/或一个 Gemini 标签页（建议双屏用户将两个网页左右并排放在副屏），然后在 Antigravity 里直接问：
   > 帮我看看当前在线的网页 worker（调用 `web_list_workers`）。

---

## 日常使用速查

- **纯编排模式**：对话开头说 `开启网页编排模式` → Antigravity 只做调研、写规格书、派单监督与结果验收，绝不抢着自己改源码。
- **双通道分工**：
  - **AI Studio Build 每日 16:00 重置优先与回切**：0→100% 大体量编码、重构、跑测试及成批零碎轻活打包均优先派给 AI Studio Build；若当日额度用尽自动降级由 Gemini 接力，跨过下一个 **16:00（UTC+8 / 00:00 PT）** 重置点且当前 Gemini 里程碑收口后自动切回 Build；双池均耗尽则落盘 `HANDOFF.md` 立即停机汇报，绝不退回本地硬写源码。
  - **一项目一 App + 200K 换窗**：每个项目只建/复用 1 个 AI Studio App，双端上下文触达 200K（或 `oomRisk == "high"`）时先写 `HANDOFF.md` 再用 `new_session` 开新线程。
  - **接入本地 DeepSeek / 其他 MCP Agent**：参见 [docs/DEEPSEEK_ADAPTER_GUIDE.md](./docs/DEEPSEEK_ADAPTER_GUIDE.md)，可直接发给本地 DeepSeek 自主完成挂载与自检。
- **工具链更新检查**：
  ```powershell
  .\scripts\check_toolchain_updates.ps1 -ExtensionDir "C:\Tools\mcp-superassistant-g"
  ```

---

## 安全与边界设计

- **仅监听本机回环**：桥接服务绑定 `127.0.0.1:17755`（Windows 启用 `SO_EXCLUSIVEADDRUSE` 防端口抢占）。
- **令牌鉴权**：首次启动自动生成 48 字符随机令牌保存在 `~/mcp-superassistant/supervisor-bridge.token`，所有 `/supervisor/rpc` 请求必须校验 `X-Supervisor-Token`。
- **严格 CORS 与域名白名单**：仅放行浏览器扩展来源 `Origin`；仅允许操控 `aistudio.google.com` 与 `gemini.google.com` 标签页。
- **人类草稿保护**：输入框内有未发送草稿时默认拒发，除非显式传 `force_overwrite_draft=true`。

---

## 目录结构

```text
├── bridge/server.py                      # 127.0.0.1:17755 HTTP/SSE 桥 + WebCodex 高清 PDF/图片 MCP 门面
├── mcp/mode_state.py                     # 零重启双模式状态机、fail-closed 权限锁与绑定白名单
├── mcp/supervisor_mcp.py                 # 无状态标准 stdio MCP Server (9 个 web_* 工具 + 200K 上下文守护)
├── mcp/watch_worker.py                   # 0-Token 确定性后台哨兵 CLI（单工位 & 直连双工位 --mode direct）
├── hooks/orchestrator_guard.py           # Antigravity 会话级防越权编排锁
├── extension/patch_extension.mjs         # MCP-SuperAssistant-G v0.3.0 幂等补丁脚本 (Patch 1~9 + MAIN-world token tap)
├── docs/DEEPSEEK_ADAPTER_GUIDE.md        # 外部 Agent / 本地 DeepSeek 自主适配与自检指南
├── docs/DIRECT_MCP_CHANNEL.md            # 网页直连 MCP 通道与零重启双模式的配置、权限与验收
├── skills/                               # 统一 Skills (web-supervisor / web-orch)
├── config/                               # mcp_config / hooks / proxy 配置示例
├── scripts/                              # install.ps1 / enable_direct_mcp.py / check_toolchain_updates.ps1 / analyze_telemetry.py
└── tests/                                # 模式与权限锁 + Hook + 哨兵 + 扩展 VM + 直连配置 + 模型选择全量测试
```

---

## 致谢与上游项目

- [MCP-SuperAssistant-G](https://github.com/andrewngcanton-gif/MCP-SuperAssistant-G)（本扩展补丁面向其 `v0.3.0` 构建；本仓库不重新分发上游二进制产物，仅提供补丁脚本）
- WebCodex / RTK 等本地开发生态工具

## License

[MIT](./LICENSE)
