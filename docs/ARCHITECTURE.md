---
title: 个人通用 Agent（pkm-agent）设计思路与架构文档
domain: architecture
tags: [agent, pkm, mcp, pi, deepseek, feishu, web-ui, skills, evals]
status: curated
summary: 个人通用 Agent（pkm-agent）完整设计思路、通用 Agent 五大支柱、双轨落地策略、Pi 极简哲学融合、Python 项目架构、飞书云文档与长连接机器人、本地 Web 工作台以及阶段 3 技能与评测体系。
updated: 2026-12-23
---

# 个人通用 Agent（pkm-agent）设计思路与架构文档

- **文档版本**：v1.9（阶段 1–3 全部落地：DeepSeek + 树状 JSONL Session + 异步 HITL + Git 脏工作区护栏 + 跨进程自动索引 + 上下文压缩 + 飞书 7 工具双向整理 + Web 热配置/SSE 审批卡片 + 飞书 WebSocket 长连接 + 渐进式 `SKILL.md` / 斜杠命令 / 离线黄金集评测）
- **整理日期**：2026-12-23
- **目标定位**：个人知识库管理（PKM）+ 通用 Agent 开发学习实战项目

## 1. 背景与双目标定位

本项目同时服务于两个明确目标：
- **实用目标**：围绕现有 WizNote 增量 Markdown + Git 镜像库，完成历史杂乱笔记的渐进式整理（清洗、打标、摘要、主题索引），并能基于知识库稳定输出带溯源引用的技术方案、调研综述与复盘文档。
- **学习目标**：以个人知识库为真实实验田，在不依赖重型黑盒框架的前提下，亲手跑通通用 Agent 开发的核心知识体系与标准工程流程（Agent Loop、Context Engineering、MCP/CLI 工具、HITL 安全护栏、Eval 离线评测）。

## 2. 通用 Agent 核心架构与设计原则

通用 Agent 的本质是以大语言模型为推理内核、围绕上下文与环境反馈持续闭环运行的运行时系统（Agent Runtime）。现代工程实践已收敛到“极简核心循环 + 精细上下文工程 + 隔离执行沙箱”。

### 2.1 五大架构支柱
1. **推理与规划循环（Execution Loop）**：以 ReAct（思考 → 工具调用 → 观察）为基本原语；面对多步骤长链路任务，维护动态任务清单（Checklist/Plan），允许根据中间报错实时纠偏，而非写死静态 DAG。
2. **上下文工程（Context Engineering）**：通用 Agent 的上限受限于有限窗口内的信噪比。核心策略包括：保护静态前缀以最大化 KV Cache 命中率、工具与 Skill 渐进式披露、超长观测结果落盘截断、长程会话主动压缩（Compaction）。
3. **工具抽象与执行沙箱（Tools & Sandbox）**：通过文件系统与脚本执行（Code-as-Action）提供通用泛化能力，辅以少量正交原语或标准 MCP 接口，避免工具膨胀。
4. **分层记忆系统（Memory）**：拆分为工作记忆（当前会话与临时文件）、长期语义记忆（跨会话偏好与项目事实）、程序性记忆（可复用的 Skill 模板），做到写时提炼去噪、读时按需召回。
5. **护栏与可观测性（Guardrails & Eval）**：按风险对动作分级（只读放行、外部或破坏性写操作强制人工确认 HITL），配合全链路 Trace 与离线基准评测集量化任务完成率、步数与 Token 成本。

### 2.2 常见编排模式对比

| 架构模式 | 核心机制 | 适用场景 | 主要权衡 |
| :--- | :--- | :--- | :--- |
| 单体通用循环 | 单一模型 + 工具集 + 沙箱持续迭代 | 绝大多数开放式任务、个人知识库与排障 | 延迟与复杂度最低，但单窗口易被长探索撑爆 |
| 编排器 + 子 Agent | 主 Agent 拆分独立子任务，并发派发隔离上下文的子 Agent | 多源调研、多方案对比、大型代码库并行分析 | 上下文隔离佳、吞吐高，但协调与总 Token 开销上升 |
| 工作流 + Agent 节点 | 外层确定性代码控制状态机，局部节点交由 LLM 决策 | 审批流、CI/CD 自动化、强合规业务链路 | 可控性与稳定性最高，应对未知异常泛化较弱 |

### 2.3 工程落地高频避坑点
- **避免工具膨胀（Tool Bloat）**：一次性塞入过多重叠工具会显著稀释注意力并降低参数准确率；保持核心原语正交精简，其余能力按需加载。
- **避免报错不可操作导致死循环**：工具失败时需返回具体错误原因与可修正线索，同时在 Runtime 层加装最大步数、重复调用检测与 Token 预算熔断器。
- **避免过早引入重型框架**：早期手写清晰透明的原生循环，把工程精力集中在上下文管理、沙箱边界和自动化评测上。

## 3. 个人知识库落地路线：双轨混合策略

### 3.1 数据底座：AI 友好的 Markdown + Git 中间层
继续以现有的 WizNote 增量 Markdown + Git 镜像库作为单一事实源，与老旧私有服务端彻底解耦。引入极简 YAML Frontmatter 规范（`title`、`domain`、`tags`、`status: raw/curated/evergreen`、`summary`、`updated`），让 Agent 先按目录和摘要过滤，再精准加载少量原文。

### 3.2 Google 笔记本（Gemini Notebook / NotebookLM） vs 自建轻量 Agent

| 维度 | Google 笔记本（Gemini Notebook） | 自建 Markdown + MCP Agent | 实际影响 |
| :--- | :--- | :--- | :--- |
| 搭建与维护成本 | 极低，开箱即用，免去分块与向量库调优 | 中等，需维护索引脚本或 MCP Server | 短期快速产出文档时，Google 笔记本完胜 |
| 带引用输出文档 | 极强，强绑定来源、幻觉率低 | 依赖 Prompt 与检索质量，需自行调优 | 调研综述、方案初稿非常适合直接用 Google 笔记本 |
| 整理并回写旧库 | 不支持，无法直接改写、去重、打标本地文件 | 原生支持，可在 Git 分支批量改写并 Diff 审阅 | 历史笔记清洗与重构必须在本地完成 |
| 容量与增量同步 | 免费版单本上限 50 来源（Plus 100 / Pro 300），单源最高 50 万字或 200 MB；无法跨笔记本联合查询；本地 `.md` 为静态快照（关联 Google Docs 可刷新同步） | 无来源数与跨目录限制，本地 Git 实时生效 | 零散短笔记需按主题合并打包后再导入 Google 笔记本 |

### 3.3 务实的双轨并行方案
- **业务线（立刻见效）**：本地保留 Markdown + Git 作为单一事实源；使用独立的 `bundle_vault_for_notebooklm.py` 打包脚本按一级主题目录将零散 `.md` 合并成合集文件（保留原路径、多行 YAML 标签与安全分隔线，控制在 50 万字上限内），按需上传或转为 Google Docs 同步到对应主题的 Google 笔记本，立即用于高质量带引用文档输出。
- **工程线（系统学习与长期演进）**：基于同一份本地 Markdown 镜像库，从零手写轻量 Python `pkm-agent`，承接历史笔记批量清洗、打标、MOC（Map of Content）主题索引生成以及未来的全库检索与自动化写作闭环。

## 4. 借鉴 Pi 的极简核心哲学

开源项目 [earendil-works/pi](https://github.com/earendil-works/pi)（原 `pi-mono`，MIT 协议）的极简可扩展设计非常契合本项目定位：

### 4.1 直接借鉴的 4 个设计精华
1. **三层解耦单脊柱架构**：借鉴 `pi-ai`（统一多模型流式网关）→ `pi-agent-core`（极简事件驱动循环）→ `pi-coding-agent`（CLI / Web / 飞书机器人与扩展层）的分层，核心循环不耦合业务与界面。
2. **极简核心原语与低 Token 开销**：Pi 默认仅提供 `read`、`write`、`edit`、`bash` 4 个基础工具，将新会话的 System Prompt 与工具定义压在 1,000 Token 以内。
3. **树状 JSONL 会话存储（Branchable Session Tree）**：每个会话存为单个 `.jsonl` 文件，每条记录携带 `id` 和 `parentId`，在单文件内形成可分叉的树结构，支持回退分叉重试与 Trace/Eval 回放。
4. **文件夹式 `SKILL.md` 与 `prompts/*.md`**：将清洗规范与写作模板沉淀为独立 Markdown 文件按需加载，保持核心代码零硬编码。

### 4.2 针对个人知识库的 2 项取舍
- **安全边界**：Pi 默认不弹权限确认框、依赖 Docker / micro-VM 隔离；针对个人知识库，本系统保留“只读自动放行 + 写操作强制走独立 Git 分支 / HITL 人工确认”的护栏。
- **工具形态演进**：第一阶段先用极简 stdio MCP Server 跑通，既能直接供本 Agent 使用，也能无缝接入外部支持 MCP 的客户端。

## 5. pkm-agent 轻量 Python 项目架构设计

### 5.1 完整演进目录结构与当前实现状态

```text
pkm-agent/
├── pyproject.toml                  # [已实现] v0.8.1，纯标准库零依赖（可选 extra: docs / feishu-ws / all）
├── README.md                       # [已实现] 快速启动、桌面版下载、Web/飞书接入与评测指南
├── packaging/entry.py              # [已实现] PyInstaller 桌面端统一入口
├── scripts/build_desktop.py        # [已实现] 跨平台 --onedir 打包与真机冒烟测试脚本
├── docs/
│   ├── ARCHITECTURE.md             # [已实现] 本设计文档（v0.8.1：含 Phase 1/2 持久化知识库与桌面端打包）
│   └── DEPLOY_AND_USAGE.md         # [已实现] Linux/Docker 启动、DeepSeek 与飞书长连接部署清单
├── templates/                      # [已实现] 默认美观模板（reference.docx A4 + slides_master.pptx 16:9）
├── skills/                         # [已实现] 渐进式加载的领域技能包（SKILL.md）
│   ├── curate_notes/SKILL.md       # [已实现] 历史笔记清洗、Frontmatter 规范与安全分支提交
│   └── write_tech_doc/SKILL.md     # [已实现] 技术方案/调研综述模板与强制路径溯源约束
├── prompts/                        # [已实现] 斜杠命令模板（/curate、/brief、/feishu-tidy）
├── src/pkm_agent/
│   ├── _packaging.py               # [已实现] sys.frozen / _MEIPASS 资源查找、MCP 调度与 UTF-8 stdio 适配
│   ├── launcher.py                 # [已实现] 桌面端统一分发器（双击打开 Web / cli / feishu-setup / _mcp-*）
│   ├── cli.py                      # [已实现] 终端入口（pkm-agent，支持斜杠命令、SkillLoader 与 --db 知识库）
│   ├── memory.py                   # [已实现] 跨会话长期记忆（SQLite FTS5 + 原子无损 MEMORY.md 镜像）
│   ├── web_ui.py                   # [已实现] 本地零依赖 Web 工作台（SSE + 热配置 + 拖拽上传 + 成品下载 + 记忆面板 + HITL 卡片）
│   ├── feishu_bot.py               # [已实现] 飞书机器人桥接（WebSocket 长连接默认 + Webhook 回退 + 远程审批）
│   ├── models.py                   # [已实现] 统一数据契约（Message / ToolCall / LLMResponse）
│   ├── llm/
│   │   └── client.py               # [已实现] DeepSeek 原生适配 + OpenAI 兼容模型层
│   ├── runtime/
│   │   ├── loop.py                 # [已实现] Agent Loop（执行循环 + load_skill 内置工具 + 压缩触发 + 熔断）
│   │   ├── engine.py               # [已实现] 可插拔 AgentEngine Protocol 与注册表
│   │   ├── context.py              # [已实现] Context Manager（静态前缀 + 历史推理清理 + maybe_compact + 截断）
│   │   ├── session.py              # [已实现] 树状 JSONL Session（id / parentId 分叉与回放）
│   │   ├── guardrails.py           # [已实现] 异步 HITL 拦截器（风险分级 + asyncio.to_thread 非阻塞审批）
│   │   └── skills.py               # [已实现] SkillLoader 渐进加载器 + PromptTemplateLoader 斜杠展开器
│   ├── tools/
│   │   └── mcp_client.py           # [已实现] 异步 MCP stdio Client（支持热断开与重连）
│   └── mcp_server/
│       ├── pkm_server.py           # [已实现] 多源多格式本地文档 MCP Server（9 工具，含 save_knowledge / remember / recall_memory / export_document 与 Git 护栏）
│       ├── feishu_server.py        # [已实现] 飞书云文档与知识库 11 工具双向 MCP Server
│       ├── indexer.py              # [已实现] 持久化 SQLite WAL + FTS5 混合索引（schema v3，body_hash 查重 + vault_root 隔离 + mtime/SHA-256 增量刷新）
│       ├── parser.py               # [已实现] 多格式解析器（.md/.txt/.pdf/.docx/.pptx，含零依赖 OOXML 兜底）
│       └── exporter.py             # [已实现] 多格式导出器（.md/.html/.docx/.pptx/.pdf，支持模板与中文 PDF）
├── tests/
│   ├── test_mvp_e2e.py             # [已实现] 核心运行时/Git/飞书 MCP 端到端测试
│   ├── test_web_and_feishu_bot.py  # [已实现] Web 配置/SSE 审批/飞书长连接与 Webhook 集成测试
│   ├── test_stage3_skills_and_evals.py # [已实现] 技能加载、斜杠命令与黄金评测套件测试
│   ├── test_stage4_multisource_and_formats.py # [已实现] 多源输入、多格式解析导出、默认模板、拖拽上传与下载测试
│   ├── test_review_fixes.py        # [已实现] Review #1/#2 安全性与回归测试
│   └── test_knowledge_and_memory.py # [已实现] Phase 1/2 持久化 knowledge.db、归档查重、记忆镜像与边界回归测试
└── evals/
    ├── cases.json                  # [已实现] 9 条黄金评测用例（引用/拒答/技能加载/DOCX+PDF 检索/导出校验）
    └── runner.py                   # [已实现] 离线评测脚手架（支持 --demo 与真实 DeepSeek/OpenAI）
```

### 5.2 DeepSeek API 与上下文工程实现要点（已实现）
- **最新模型与端点**：对接 `https://api.deepseek.com`，默认模型 `deepseek-flash`（可选 `deepseek-v4-pro`），自动读取 `DEEPSEEK_API_KEY`。
- **思考模式与 `reasoning_content` 精准管理**：通过 `thinking: {"type": "enabled" | "disabled"}` 切换思考模式；`ContextManager` 在当前工具调用链中完整回传 `reasoning_content` 避免 HTTP 400，而在新一轮用户消息到来时自动清理已完结旧轮次的推理文本以节省输入 Token。
- **上下文自动压缩与防污染**：`ContextManager.maybe_compact()` 在上下文字符数接近预算阈值（默认 75%）时自动将较早历史折叠为结构化摘要，同时确保保留尾部不出现孤立 `tool` 消息。
- **Keep-Alive、缓存统计与跨进程索引**：自动清理非流式响应前导 Keep-Alive 空行并统计 `prompt_cache_hit_tokens`；`VaultIndexer.ensure_fresh()` 在每次检索前校验文件 `mtime`，自动感知 `feishu_sync_to_vault` 等跨进程写入；`propose_git_patch` 切分支前校验工作区是否干净，并在 `finally` 切回原分支后再重建索引。

### 5.3 数据源无关设计与多格式解析/导出（阶段 4，已实现）

核心原则：保持 Markdown 作为系统内部的中间表示（IR），同时彻底解除对单一 WizNote 目录或 Git 仓库的强绑定——WizNote 仅作为可选测试/数据源之一，用户可自由组合**任意普通文件夹**、**零散文件列表**、**Web 拖拽上传**或**纯飞书云文档模式**。

- **多源输入解耦（`indexer.py` + `pkm_server.py` + `cli.py`）**：
  - `--vault` 变为可选参数：支持任意包含文档的普通文件夹（非 Git 目录可正常检索、问答、写草稿与导出；仅 `propose_git_patch` 校验 Git 仓库）。
  - 新增 `--files` 文件列表模式：支持直接传入分散在不同路径的多个文件，索引器统一映射为虚拟路径 `files/<文件名>` 并启用严格白名单沙箱（未列入清单的同级文件禁止访问）。
  - 纯飞书 / 工作区模式：省略 `--vault` 与 `--files` 即可启动，草稿与导出自动落入 `.agent_state/workspace/`。
- **多格式解析器（`parser.py`）**：统一支持 `.md`、`.markdown`、`.txt`、`.pdf`、`.docx`、`.pptx` 解析并写入 SQLite FTS5 + 中文子串混合索引（`list_notes`/`search_notes` 返回 `format` 字段，`read_note` 自动将二进制文档转为带页码/幻灯片标题的结构化 Markdown）。延续零依赖哲学：`.docx`/`.pptx` 内置纯标准库 `zipfile + ElementTree` OOXML 兜底解析，安装可选依赖 `pip install -e ".[docs]"` 后自动无缝升级为 `python-docx`、`python-pptx`、`pypdf`。
- **多格式导出器（`exporter.py` + `export_document` 工具）**：在 `pkm_server.py` 新增第 6 个 MCP 工具 `export_document`（在 `guardrails.py` 中分级为 `LOW_WRITE`），支持将 Markdown 正文或已有文档（`source_rel_path`）导出为 `.md`、`.html`（零依赖内置样式）、`.docx`、`.pptx`、`.pdf`（内置中文 CID 字体 `STSong-Light`），严格沙箱落盘至工作区 `exports/` 目录，并支持 `.docx`/`.pptx` 自定义 `template_path` 模板。

### 5.4 飞书云文档与目录整理扩展（`feishu_server.py`，已实现）

通过独立标准 MCP Server 接入飞书开放平台（`docx/v1` + `wiki/v2` + `drive/v1`），与本地 Markdown 知识库解耦，严禁暴露删除接口（仅允许归档移动）：
- **鉴权与限流**：支持 `FEISHU_APP_ID` / `FEISHU_APP_SECRET` 自动换取并缓存 2 小时 `tenant_access_token`，或直接配置 `FEISHU_USER_ACCESS_TOKEN`；内置 0.25s 请求间隔防限流。
- **7 个工具与 HITL 风险分级**：
  - `feishu_read_doc`（`READ_ONLY`）：支持传入飞书 `docx` 或 `wiki` 链接，自动解析 `obj_token` 并拉取原文。
  - `feishu_scan_tree`（`READ_ONLY`）：内置分页与深度控制的飞书 Wiki / Drive 递归目录树扫描，可选拉取前 300 字内容预览。
  - `feishu_sync_to_vault`（`LOW_WRITE`）：将飞书文档拉取并附加 YAML Frontmatter 同步到本地 `imports/feishu/` 目录（本地检索自动感知）。
  - `feishu_create_doc`（`HIGH_RISK`）：创建新版飞书云文档，自动将 Markdown 标题、无序/有序列表、围栏代码块（`block_type=14`）与正文批量写入。
  - `feishu_create_folder`（`HIGH_RISK`）：新建云空间文件夹或知识库目录节点。
  - `feishu_move_item` / `feishu_rollback_moves`（`HIGH_RISK`）：安全移动节点并将原父节点写入 `.agent_state/feishu_ops/<plan_id>.jsonl` 事务日志，支持逆序回滚；中途如遇单条接口异常，返回 `partial_rollback` 及 `reverted`/`failed` 明细，重试可幂等续传。

### 5.5 本地 Web 工作台与飞书长连接机器人（`web_ui.py` + `feishu_bot.py`，已实现）

基于核心运行时已解耦的 `ApprovalHandler` 协议与 `SessionTree`，在不改动 `AgentLoop` 的前提下落地了本地 Web 工作台与免公网 IP 的飞书机器人对话通道：
- **零依赖 Web 服务与热配置（`pkm-agent-web`）**：纯标准库 `asyncio` HTTP/1.1 + SSE 服务，默认仅监听 `127.0.0.1:8765`。前端设置抽屉支持直接配置 DeepSeek / OpenAI 的 API Key、模型、Thinking 开关、飞书云文档凭证与机器人模式；配置持久化至 `.agent_state/web_config.json`（权限 `0600`），接口返回自动脱敏，保存后自动热重连飞书 MCP 与长连接。
- **文件拖拽上传与成品一键下载**：新增 `POST /api/upload`（零依赖 `email.parser.BytesParser` 解析 `multipart/form-data` 及 JSON base64，25 MB 限额，落盘至 `uploads/<session_id>/` 后立即重连 `pkm` MCP Server 完成索引并广播 SSE `files_uploaded`）、`GET /api/uploads` 与 `POST /api/uploads/remove`；同时新增 `GET /api/exports` 与 `GET /api/exports/download/<filename>`（按 RFC 5987 兼容中文文件名并拦截路径穿越），浏览器侧边栏支持拖拽上传和一键下载 Agent 导出的 Word / PPT / PDF，并在 `run_completed` 后自动刷新。
- **树状分叉与 SSE 实时 HITL 审批卡片**：浏览器左侧展示会话列表与可点击的树状节点（支持从任意节点无损 `fork`）；`WebApprovalHandler` 通过 `asyncio.Future` 挂起待审批写操作并经 SSE 推送审批卡片，支持一键放行或附带拒绝意见回传 Agent。
- **飞书 WebSocket 长连接模式（默认，免公网 IP）**：`FeishuLongConnectionRunner` 延迟加载可选依赖 `lark-oapi`（`pip install -e ".[feishu-ws]"`），在独立守护线程中运行 `lark.ws.Client` 与 `EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(...)`，收到事件后按 `message_id` 幂等去重并通过 `run_coroutine_threadsafe` 投递给主异步循环。每个 `chat_id` 拥有独立持久化会话（`feishu_<chat_id>.jsonl`），触发高危写操作时会同步向飞书聊天推送审批通知，支持直接在飞书发送 `/approve <id>`、`/reject <id> 原因`、`/new`、`/status`（同时保留 `POST /api/feishu/events` 作为 Webhook 回退模式）。

### 5.6 渐进式技能、斜杠命令与离线评测体系（阶段 3，已实现）

- **渐进式 `SKILL.md` 加载（`runtime/skills.py` + `skills/`）**：`SkillLoader` 启动时仅将所有技能的「名称 + 一句话描述 + 触发词」（<600 字符）注入静态 System Prompt；`AgentLoop` 内置只读工具 `load_skill`，任务命中时按需加载 `skills/curate_notes/SKILL.md` 或 `skills/write_tech_doc/SKILL.md` 的完整规范，实现能力热插拔与低初始 Token 开销。
- **斜杠命令模板（`prompts/`）**：`PromptTemplateLoader` 自动扫描 `prompts/*.md` 并支持 `{{args}}` 占位替换，已在 CLI、Web 工作台和飞书机器人全链路接入 `/curate`、`/brief`、`/feishu-tidy` 三个高频模板。
- **离线黄金集评测（`evals/cases.json` + `evals/runner.py`）**：内置 6 条黄金评测用例，覆盖单笔记检索引用、跨笔记综合、**未收录主题拒答防幻觉**、`/brief` 与 `/curate` 技能按需加载验证。支持 `--demo` 零成本离线回归验证（6/6 通过，引用命中率与技能加载率均 100%）以及接真实 DeepSeek/OpenAI 模型横向评测，自动量化输出通过率、引用命中率、技能加载率、平均步数、总 Token 与 KV Cache 命中率至 `.agent_state/evals/latest_report.json`。

## 6. 参考开源项目清单与学习顺序

- **极简内核与规范**：`smolagents`、`pydantic/pydantic-ai`、`OpenAI Agents SDK`、`google/adk-python`。
- **极简与工业级 Harness**：[earendil-works/pi](https://github.com/earendil-works/pi)、`Gemini CLI`、`OpenHands`、`bytedance/deer-flow`。
- **状态机、记忆与 Git-Markdown 知识库**：`LangGraph`、`letta-ai/letta`、[dispatchlabs-ai/agent-wiki](https://github.com/dispatchlabs-ai/agent-wiki)。

## 7. 实施路线图与当前进度

- **阶段 0（已完成）**：独立脚本 `bundle_vault_for_notebooklm.py`，将 Markdown 镜像库按一级主题合并导入 Google 笔记本，先跑通日常带引用文档产出。
- **阶段 1（已完成）**：`pkm_server.py` + `mcp_client.py` + `runtime/loop.py` + DeepSeek 原生适配。
- **阶段 2 + Web/飞书机器人扩展（已完成）**：树状 JSONL Session、异步 HITL 拦截器、Git 脏工作区护栏、跨进程索引自动刷新、上下文压缩、飞书云文档 7 工具双向整理与容错回滚、本地 Web 工作台（热配置 + SSE 审批卡片）以及免公网 IP 的飞书 WebSocket 长连接机器人。
- **阶段 3（已完成，13 项测试 + 6 条黄金评测全通过）**：`SkillLoader` + `curate_notes` / `write_tech_doc` 两份 `SKILL.md` 渐进加载、`prompts/` 斜杠命令模板（`/curate`、`/brief`、`/feishu-tidy`）与 `evals/runner.py` 离线黄金集评测体系。
- **阶段 4（已完成，全量 19 项测试 + 9 条黄金评测全通过）**：完成数据源无关改造（可选 `--vault` 普通文件夹 / `--files` 文件列表 / 纯飞书模式）、多格式解析器 `parser.py`（`.md`/`.txt`/`.pdf`/`.docx`/`.pptx` + 零依赖 OOXML 兜底）、多格式导出器 `exporter.py`（`export_document` 导出 `.md`/`.html`/`.docx`/`.pptx`/`.pdf`），以及 Web UI 拖拽上传即时索引与 `exports/` 一键下载闭环。


## v0.6.0 – v0.7.1 架构演进补充（双主入口、多模型与内核解耦）

- **Web + 飞书双主入口对称闭环**：
  - **飞书入口**：通过长连接 WebSocket / Webhook 接收 `text` 与 `file` 消息（自动下载至共享 `uploads/` 并触发热索引），Agent 调用 `export_document` 生成 Word/PPT/PDF/Markdown 后自动上传 `/im/v1/files` 并回传聊天窗；高危写操作通过**飞书交互卡片（`msg_type="interactive"`）**推送一键「批准放行 / 拒绝执行」按钮，支持长连接 `p2_card_action_trigger` 与 Webhook `card.action.trigger` 双通道回调，点击后原地刷新卡片状态并保留 `/approve` 文本兜底。
  - **Web 入口**：新增 `--lan` 快捷局域网监听（自动打印局域网 IP，配合 `--auth-token` 鉴权）、跨端会话列表（`[飞书]` / `[Web]` 通道标识，支持接续飞书对话）及设置页一键「拉取模型」列表。
- **飞书文档 11 工具（只归档不删除）**：在原有 7 工具基础上补齐 `feishu_list_spaces`、`feishu_search_docs`、`feishu_append_doc`（原地追加）、`feishu_rename_item`（重命名节点），写操作全部走 HITL 审批。
- **多模型无缝切换与内核解耦**：
  - `llm/client.py` 内置 `deepseek`、`opencode-go`（默认 `https://opencode.ai/inference/go/v1`，自动携带 `User-Agent` 与 `x-opencode-session`）、`gemini` 与 `custom` 预留项；发送前按厂商能力自动剥离 DeepSeek 专属 `reasoning_content` / `thinking`，保证同一会话中途切模型零报错。
  - `runtime/engine.py` 提供极薄 `AgentEngine` Protocol 与 `create_engine` / `register_engine` 注册表，将 Web/飞书/CLI 入口与 `AgentLoop` 内核彻底解耦。

## Phase 1 + Phase 2 补充：持久化知识库与跨会话长期记忆

- **持久化 `knowledge.db`（`indexer.py` schema v3）**：以 SQLite WAL + FTS5 存储 `notes_meta` 与 `notes_fts`，记录 `mtime_ns`、`file_size`、`content_hash`（整文件 SHA-256）、`body_hash`（归一化正文 SHA-256）、`source_type` 与 `indexed_at`；冷启动基于快照跳过未变更文件重解析；在 `schema_meta` 记录 `indexer_vault_root` 隔离不同知识库，并显式排除 `memory/MEMORY.md` 防止自索引。
- **知识归档与防覆盖（`pkm_server.py`）**：`pkm_server` 扩展至 9 个工具，新增 `save_knowledge`（`LOW_WRITE`），基于 `body_hash` 索引实现 O(1) 查重；在 `overwrite=False` 且目标文件同名但内容不同时返回 `exists_skipped` 拒绝静默覆盖，落盘采用同目录临时文件 + `os.replace()` 原子写入。
- **跨会话长期记忆（`memory.py`）**：`MemoryStore` 将结构化记忆持久化至 `memories` / `memories_fts`，并通过原子替换同步至可读 `memory/MEMORY.md` 镜像（兼容 `\r\n`、`<!--`、`-->` 等特殊字符无损往返、脏元数据容错、FTS5 孤儿行清理及跨 vault 切换时先合并目标 `MEMORY.md`）；删除 `knowledge.db` 后启动自动重建。
- **Web 只读状态与记忆面板（`web_ui.py`）**：`GET /api/knowledge/stats` 与 `/api/status` 以只读 SQLite URI（`mode=ro`）读取统计（DB 未创建时不落盘空库、异常时优雅返回 `error` 字段），全部 SQLite I/O 经 `asyncio.to_thread()` 卸载，并提供 `/api/memories` 增删查接口（严格校验 `category` / `tags` / `importance`）。

