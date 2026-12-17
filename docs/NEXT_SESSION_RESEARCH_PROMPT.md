# 新对话启动提示词（可直接整段复制）

> 使用方式：开新对话，直接复制下面分割线之间的全文发送即可。所有参考开源项目已提前克隆并建好 `srclight` 索引，本仓已建好 `srclight` + `codegraph` 索引。

---

你是一位资深 AI Agent 基础设施与浏览器自动化系统架构师。我需要你深度拆解已提前克隆到本地并建好索引的 5 个开源项目，为我正在运行的 `antigravity-web-supervisor`（Gemini Web 主脑 + Google AI Studio Build 工人 + 本地 Host DSH/Antigravity）设计一套**可演进、低维护、抗 Google 页面改版**的下一代“浏览器控制层 + 通道适配层 + 工位池”升级方案。

### 一、先读这两份 1 分钟全局锚点（禁止盲目通读全仓）
1. `D:\Agent-Studio\antigravity-web-supervisor\docs\NEXT_SESSION_ONBOARDING_BRIEF.md`（包含本仓结构、5 个已克隆参考仓本地路径及已验证的 `srclight`/`codegraph`/`sg`/`depcruise` 命令）
2. `D:\Agent-Studio\antigravity-web-supervisor\docs\GOVERNANCE_ARCHITECTURE_AND_PLAN.md`（刚完成并经 9 套测试与 6 轮代码复审验证的计划契约治理内核，**必须完整保留，不得推倒**）

### 二、当前运行痛点与硬约束
1. **当前最脆环节**：
   - `bridge\server.py` + `extension\patch_extension.mjs` 依赖 DOM 注入（`yw()` + 4 行 JSONL 工具调用 + Plan B v3 抢救卡片），200K+ 长会话时易发工具语法漂移（如 `<<<function_call_start>>>`）或随 Google 前端改版失效；
   - 状态感知（生成中/完成/429 限流/卡死）强依赖 DOM 启发式抓取与 `lastReplyTail` 截断，缺少真实网络流/协议级信号；
   - `mode_state.py` 目前硬编码为固定双槽（`directorTabId` + `workerTabId`），缺少多工位/多账号/多通道池抽象。
2. **硬约束**：
   - 必须复用 Windows 本机真实登录态，**严禁**引入 Camoufox/Camoucat 等高风控反指纹绕过方案；
   - 本地 GPU 显存要留给业务评测（`RAG-Retrieval` 需 13GB VRAM），**严禁**引入吃显存的视觉 GUI 模型（如 OmniParser）；
   - `antigravity-web-supervisor` 核心 MCP 保持轻量、零重型容器依赖，且必须无损兼容现有 `governance_*` 治理内核、`mode_state` 服务端最小权限隔离（含 caller-scoped `tools/list`）与 `watch_worker` 0-Token 机制。

### 三、本地已就绪的 5 个参考仓（均已 `srclight index`，直接按符号读源码）
根目录：`D:\Agent-Studio\Deepseek-Harness\DSH-Oss-Research-and-Deployments\web-supervisor-oss-refs\`
1. **`AIStudioToAPI`**（Node.js，先看 `CLAUDE.md` + `src/`）与 **`AIStudio2API`**（Go，先看 `README.md` + `cmd/` + `internal/`）：
   - 重点剖析：它们具体怎么驱动 AI Studio Build（浏览器自动化 / 网络拦截 / 内部 RPC）？转成 OpenAI/Anthropic/Gemini API 后，**原生 Tool Calling 是否真的能干掉我们现在的 4 行 JSONL DOM 注入**？真实代价是什么（稳定性、200K/1M 长上下文、配额与 429 识别、Google 改版脆性、风控/ToS）？
2. **`nanobrowser`**（TS/WXT 扩展，先看 `AGENTS.md` + `CLAUDE.md` + `entrypoints/`）：
   - 重点剖析：Chrome 扩展内多 Agent 消息总线、Service Worker ↔ Content Script 状态同步、崩溃自恢复与鲁棒 DOM 定位，哪些可直接移植进我们的 `extension\` 与 `bridge\`？
3. **`chrome-devtools-mcp`**（TS/CDP，先看 `AGENTS.md` + `src/`）：
   - 重点剖析：在复用已登录 Edge 的前提下，用 CDP 监听 Network（精准抓流结束、HTTP 429、完整无截断响应）+ Console/Page 诊断，能否替代 DOM 轮询？具体接入架构与坑点是什么？
4. **`WebAI2API`**（Node.js，先看 `README.md` + `config.example.yaml` + `src/` + `supervisor.js`）：
   - 重点剖析：Adapter 注册表、Session/Account Pool、熔断与配额切换抽象如何改造我们的 `mode_state.py` + `supervisor_mcp.py`，从“固定双槽”平滑升级为“可插拔多通道池”？

### 四、读码提速要求
本机已装 `srclight`、`codegraph`、`sg`（ast-grep）、`depcruise`、`knip`：
- 优先读各仓自带的 `AGENTS.md` / `CLAUDE.md` / `README.md`，再用 `srclight search` / `codegraph explore` / `sg` / `depcruise` 定点看核心模块，**严禁把无关大文件全文塞进上下文**。

### 五、我期待的输出结构（先出方案报告，等我拍板后再改代码）
1. **五仓实码级深度解剖表**：基于本地真实源码文件与符号，给出每个项目最值得“偷”的 2–3 个具体机制，以及**明确不该照搬的坑**；
2. **架构路线明确裁决**（不和稀泥）：对比
   - 路线 A（升级现有真实登录扩展 + CDP 网络流观测 + 通道池）
   - 路线 B（全面改用 `AIStudioToAPI`/`AIStudio2API` 本地代理 API 接原生 Harness）
   - 路线 C（抽象统一 `WorkerTransportAdapter` 接口：先以 A 稳态升级，再把 B 作为可选高吞吐 Adapter 灰度接入）
   给出你的明确判断与切换前提；
3. **精确到仓库与文件的融合设计**：给出改造后 `antigravity-web-supervisor` 的接口定义（Adapter / Channel Pool / CDP 信号源），并说明如何与现有 `governance_*`、`watch_worker.py`、`supervisor_mcp.py` 零破坏对接；
4. **分阶段 MVP 落地计划（Phase 1 / Phase 2）**：精确到文件、验收测试与回滚方案。

---
