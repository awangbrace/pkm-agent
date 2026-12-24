# Changelog

All notable changes to `pkm-agent` are documented in this file.

## [0.8.3] - 2026-12-24

### Added
- **外置静态 Web UI 模板**：将 `WEB_UI_HTML` 拆分为 `src/pkm_agent/web_assets/index.html`，同步配置 `pyproject.toml` `package-data`、PyInstaller `--add-data` 与 smoke 检查，并保留 `WEB_UI_HTML` 模块级导出兼容源码、wheel 与冻结态加载。
- **解耦只读统计接口**：从 `web_ui.py` 抽离 `read_knowledge_stats()`（`indexer.py`）与 `read_memory_stats()`（`memory.py`），统一使用 `mode=ro` + `timeout=5.0` + `PRAGMA busy_timeout=5000;`。

### Fixed
- **加固并发锁与 SQLite 初始化顺序**：`VaultIndexer` 与 `MemoryStore` 在 `PRAGMA journal_mode=WAL;` 之前先设置 `timeout=5.0` 与 `busy_timeout=5000`；`_mirror_file_lock` 改用同进程按路径 `threading.Lock` + 系统临时目录哈希锁文件（不再在用户 Vault 生成 `.MEMORY.md.lock` 污染 Git），并修复 Windows `msvcrt.locking` 竞态与未加锁误解锁问题。
- **修复会话记忆前缀缓存失效与容量限制**：`_session_sys_memory` 在切换 Vault（`_sync_pkm_server`）、Web UI 增删记忆（`POST /api/memories`、`POST /api/memories/delete`）、重置与分叉会话时及时失效，并限制最大缓存 256 个会话。
- **加固飞书审批卡片与布尔参数校验**：`FeishuBotBridge.handle_card_action()` 配置 `get_approval_fn` 时仅信任服务端 `server_meta`（即使字段为空字符串也不再回退 `action_value`）；`_parse_bool()` 正确处理 `None`，并在 `WebConfigStore` 加载/更新、`POST /api/approvals/<id>`、`POST /api/chat` 与 `POST /api/feishu/quick-setup` 全链路统一使用。
- **修复 macOS 桌面包 `Python.framework` 签名校验失败**：`scripts/build_desktop.py` 在打包后自动检测并 ad-hoc 重签名因剥离资源导致签名失效的 Mach-O 二进制，打通 Intel (`x64`) 与原生 Apple Silicon M1–M4 (`arm64`) 全平台发布流程。

## [0.8.2] - 2026-12-24

### Fixed
- **修复 Web UI 前端 JS `SyntaxError` 导致卡在「加载中...」与无法打开设置弹窗的严重问题**：`WEB_UI_HTML` 改为原始字符串 `r"""..."""`，防止 `.join("\n")` 与 `.split(/\r?\n/)` 被 Python 提前转义成真实换行破坏浏览器 `<script>` 解析；未绑定本地目录时状态栏友好显示「工作区模式（未绑定本地目录）」，并对设置读写接口补齐错误提示。
- **修复 macOS 原生 Apple Silicon (`arm64` / M1–M4) 交叉构建脚本**：`scripts/prepare_universal2_venv.py` 跳过构建工具包、直接复用已发布的 `universal2` wheel（如 `lxml`），并通过 `.venv-u2/bin/delocate-fuse` 绝对路径调用融合器；`scripts/build_desktop.py` 增加全包 Mach-O 切片与 `codesign --verify --strict` 严格校验。

### Added
- 新增自动化前端回归测试 `test_web_ui_html_js_syntax_and_dom_integrity`（校验 `WEB_UI_HTML` 转义、DOM ID/事件函数完整性及 `node --check` 语法检查）。

## [0.8.1] - 2026-12-24

### Added
- **跨平台 PC 桌面端可执行程序打包（macOS / Linux / Windows）**：
  - 新增 `src/pkm_agent/_packaging.py`、`src/pkm_agent/launcher.py` 与 `packaging/entry.py`（并在 `pyproject.toml` 注册 `pkm-agent-app`）：统一调度 `web`、`cli`、`feishu-setup` 与冻结态内部 MCP 子命令 `_mcp-pkm` / `_mcp-feishu`；无参数双击启动自动拉起本地 Web 工作台并打开默认浏览器（`--open-browser`）。
  - `default_repo_dir()` 与 `default_templates_dir()` 支持优先从 PyInstaller `sys._MEIPASS` 打包目录加载 `skills/`、`prompts/` 与 `templates/`。
  - 新增 `scripts/build_desktop.py` 与 `.github/workflows/release.yml`：打 `v*` Tag 时自动在 macOS (`arm64`)、Linux (`x64`)、Windows (`x64`) 原生环境构建内置 `.[all]` 全功能依赖的 `--onedir` 压缩包，自动执行二进制冒烟测试（验证版本、内置模板、子进程 `_mcp-pkm` 与持久化 `knowledge.db`），并附 `SHA256SUMS.txt` 发布至 GitHub Release。

### Fixed
- **Windows 兼容性加固**：`mcp_client.py` 注入 `PYTHONUTF8=1` / `PYTHONIOENCODING=utf-8`，`pkm_server.py` 与 `feishu_server.py` 在 `serve_stdio()` 启动时强制 UTF-8 stdio；`web_ui.py` 只读 SQLite 连接改用 `Path.resolve().as_uri()` 兼容 Windows 盘符与含空格路径。

## [0.8.0] - 2026-12-24

### Added
- **Phase 1 — 持久化本地知识库（`knowledge.db`）**：`VaultIndexer` 支持 SQLite WAL + FTS5 schema v3 持久化索引，冷启动跳过未变更文件解析，记录 `mtime_ns`、`file_size`、`content_hash`（整文件 SHA-256）、`body_hash`（归一化正文 SHA-256）、`source_type` 与 `indexed_at`，并追踪 `indexer_vault_root` 防止切换知识库时产生跨库脏缓存；显式排除 `memory/MEMORY.md` 防止自索引污染；`db_size_bytes` 计入主库与 `-wal`/`-shm` 总大小。
- **Phase 2 — 知识归档沉淀与跨会话长期记忆**：
  - `pkm_server.py` 扩展至 **9 个工具**：新增 `save_knowledge`（`LOW_WRITE`，归档至 `knowledge/<domain>/`，`body_hash` 索引级 O(1) 去重、同名防静默覆盖 `exists_skipped`、临时文件原子替换）、`remember`（`LOW_WRITE`）与 `recall_memory`（`READ_ONLY`），CLI/Web 自动注入长期记忆摘要。
  - 新增 `src/pkm_agent/memory.py`（`MemoryStore`）：SQLite FTS5 + 原子无损 `memory/MEMORY.md` 镜像，支持删库自动重建与跨 vault 切换时先合并目标 `MEMORY.md`。
  - Web UI 新增 `GET /api/knowledge/stats`（纯只读 `mode=ro`，库不存在时不建空库，损坏时优雅返回 `error` 字段）、`GET/POST /api/memories` 与 `POST /api/memories/delete`（`asyncio.to_thread` 异步卸载与严格参数校验），前端侧边栏新增记忆管理面板与请求序号防乱序。

### Fixed
- 修复 `save_knowledge` 在 `overwrite=False` 时同名不同内容文件被静默覆盖的问题。
- 修复 `MEMORY.md` 镜像往返解析中 `\r\n`、`<!--`、`-->` 导致的截断、非原子写入风险、脏元数据崩溃以及 `content_hash` 冲突时的 `memories_fts` 孤儿行残留。
- 修复 `handle_tool_call` 在 LLM 传入 JSON `null` 可选参数时生成 `"None"` 路径或触发 `TypeError` 的问题，并在 `:memory:` 模式下复用会话级 `MemoryStore`。
- 修复 `cli.py` 中 `create_llm_client` 调用错误、`FeishuLongConnectionRunner` 状态停留在 `starting`、`SessionTree` 分叉/压缩持久化及 `AgentLoop` 预算耗尽时的悬挂 `tool_calls` 问题。
- 更新 `cli.py` `--auto-approve-drafts` 帮助说明及 `docs/ARCHITECTURE.md` 架构文档以匹配 9 工具与持久化知识库设计。

### Security
- 收紧 `GET /api/models` 服务商 API Key 隔离（切换下拉框时不跨 provider 泄漏已保存密钥）及 `base_url` 校验。
- 加固 Web HTTP 请求头/请求体解析限制、配置文件 `0600` 原子写入、OOXML ZIP 炸弹解压大小限制与 HTML 链接协议过滤。

## [0.7.1] - 2026-12-24

### Added
- **飞书 HITL 交互审批卡片**：高危写操作自动向飞书发送带「✅ 批准放行 / ❌ 拒绝执行」按钮的交互卡片（`msg_type="interactive"`），同时支持长连接 `register_p2_card_action_trigger` 与 Webhook `card.action.trigger` 回调，点击后原地更新卡片为已批准/已拒绝状态，并保留 `/approve` 文本命令兜底。
- **环境变量自动识别 & Docker 透传**：`WebConfigStore` 首次启动自动识别 `OPENCODE_API_KEY`、`GEMINI_API_KEY`、`DEEPSEEK_API_KEY`、`OPENAI_API_KEY`；`docker-compose.yml` 同步透传新环境变量。
- **Web 设置页「拉取模型」按钮**：前端设置弹窗接入 `GET /api/models`，一键拉取 OpenCode Go / DeepSeek / Gemini 最新模型列表并填入下拉提示。
- **文档同步**：更新 `docs/ARCHITECTURE.md` 同步至 `v0.7.1` 完整架构。

## [0.7.0] - 2026-12-24

### Added
- **多模型无缝切换（DeepSeek / OpenCode Go / Gemini + Custom 预留）**：
  - `llm/client.py` 新增 `PROVIDER_PRESETS` 与 `create_llm_client()` 工厂，开箱内置 `deepseek`、`opencode-go`、`gemini` 与预留 `custom`（兼容其他 OpenAI 协议与本地免 Key 服务），并预留 `register_llm_provider()` 扩展钩子。
  - **OpenCode Go 原生合规**：默认指向 `https://opencode.ai/inference/go/v1`，自动携带独立 `User-Agent: pkm-agent/0.7.0` 与会话级 `x-opencode-session` 请求头，支持路由与 Prompt Cache 优化；新增 `GET /api/models` 动态拉取模型列表。
  - **跨模型字段自动清洗**：发送请求前按厂商能力自动剥离 DeepSeek 专属 `reasoning_content` / `thinking` 字段，同一会话中途在 DeepSeek / OpenCode Go / Gemini 之间热切不会报 HTTP 400。
- **可插拔内核解耦（`runtime/engine.py`）**：新增极薄 `AgentEngine` Protocol 与 `create_engine()` / `register_engine()` 注册表，将 `web_ui.py` 与 `cli.py` 从 `AgentLoop` 具体实现中解耦，方便后续无痛升级内核。

## [0.6.0] - 2026-12-24

### Added
- **Web + 飞书双主入口闭环**：
  - 飞书聊天窗支持直接发送文件（PDF/Word/PPT/Markdown/TXT），机器人自动下载并入库至共享 `uploads/` 索引池，与 Web 端实时同步。
  - 在飞书对话中调用 `export_document` 生成 Word/PPT/PDF/Markdown 后，机器人自动上传并将成稿作为文件消息回传至飞书聊天窗。
  - Web 端会话列表增加 `[飞书]` / `[Web]` 通道标识，支持直接在浏览器切换并接续飞书端对话。
- **飞书文档整理工具补齐（仍坚持只归档不删除）**：新增 `feishu_list_spaces`（列出知识库/云盘入口）、`feishu_search_docs`（关键词搜索飞书文档）、`feishu_append_doc`（原地向已有文档追加内容，HITL 审批）、`feishu_rename_item`（重命名知识库节点，HITL 审批）；一键权限配置清单同步补齐 `im:resource` 与 `search:docs:read`。
- **Web 局域网一键启动**：新增 `pkm-agent-web --lan --auth-token <口令>` 快捷参数，启动时自动打印局域网访问 IP 地址；`docker-compose.yml` 默认支持 `${PKM_BIND_HOST:-0.0.0.0}:8765:8765`。

### Improved
- **多格式导出排版升级**：`exporter.py` 新增统一的行内 Markdown 解析器（支持 `**加粗**`、`*斜体*`、`` `代码` ``、`[文字](链接)`），彻底消除导出 Word/PPT/PDF/HTML 中的裸露星号；PPTX 导出支持原生表格与超长要点自动分页（`（续）`），不再硬截断。

## [0.5.0] - 2026-12-23

### Added
- **Source-Agnostic Multi-Source Input**: Made `--vault` optional across CLI and Web UI, added explicit `--files` file-list mode with allowlist sandboxing (`files/<filename>`), and enabled Pure Feishu / workspace-only mode without requiring WizNote or a local directory.
- **Multi-Format Parser (`parser.py`)**: Unified parsing and SQLite FTS5 + CJK substring indexing for `.md`, `.markdown`, `.txt`, `.pdf`, `.docx`, and `.pptx`, including zero-dependency `zipfile + ElementTree` OOXML fallbacks and seamless `pkm-agent[docs]` upgrades (`pypdf`, `python-docx`, `python-pptx`).
- **Multi-Format Exporter (`exporter.py`) & Default Templates (`templates/`)**: Added `export_document` MCP tool (`LOW_WRITE`) supporting `.md`, `.html`, `.docx`, `.pptx`, and `.pdf` (with built-in CJK `STSong-Light` font) strictly sandboxed under `exports/`; bundled `templates/reference.docx` (A4) and `templates/slides_master.pptx` (16:9 widescreen) auto-applied by default.
- **Web UI Drag-and-Drop Upload & Exports Download**: Added `POST /api/upload` (`multipart/form-data` via stdlib `email.parser` + JSON base64, 25 MB limit, instant reindex + SSE `files_uploaded`), `GET /api/uploads`, `POST /api/uploads/remove`, `GET /api/exports`, and `GET /api/exports/download/<filename>` (RFC 5987 UTF-8 filenames + traversal protection).
- **One-Click Feishu Long-Connection Bot Setup**: Added `src/pkm_agent/feishu_setup.py` (`pkm-agent-feishu-setup`), `GET /api/feishu/permissions-json` (batch-import permissions JSON), and `POST /api/feishu/quick-setup` (live credential check + auto-enable long-connection mode).
- **Optional Web UI Access Auth (`--auth-token`)**: Added constant-time `hmac.compare_digest` token protection supporting `Authorization: Bearer`, `X-Auth-Token`, and `HttpOnly; SameSite=Lax` login cookie (`POST /api/auth/login` & `/api/auth/logout`) for safe LAN/intranet deployment.
- **Stage-4 Golden Evals & Release Kit**: Expanded `evals/cases.json` to 9 cases (adding DOCX retrieval, PDF retrieval, and `export_document` output verification), reached 21/21 passing unit/integration tests, and added `.gitignore`, `LICENSE`, `Dockerfile`, `docker-compose.yml`, `docs/DEPLOY_AND_USAGE.md`, and GitHub Actions CI.

## [0.4.0] - 2026-12-23

### Added
- **Stage 3 Progressive Skills & Slash Prompts**: Added `SkillLoader` (`skills/curate_notes/SKILL.md`, `skills/write_tech_doc/SKILL.md`), built-in `load_skill` read-only tool, and `PromptTemplateLoader` (`/curate`, `/brief`, `/feishu-tidy`) across CLI, Web UI, and Feishu Bot.
- **Offline Golden Eval Runner**: Added `evals/cases.json` and `evals/runner.py` measuring pass rate, citation hit rate, skill load rate, steps, and KV Cache hit tokens.

## [0.3.0] - 2026-12-22

### Added
- **Local Web UI & Feishu Long-Connection Bot**: Built zero-dependency `asyncio` HTTP/1.1 + SSE Web UI (`pkm-agent-web`) with `0600` masked config persistence, tree branching, SSE HITL approval cards, and `lark-oapi` WebSocket Long-Connection Feishu bot (zero public IP) with in-chat `/approve`, `/reject`, `/new`, `/status`.

## [0.2.0] - 2026-12-22

### Added
- **Stage 1 & 2 Core Runtime**: Pure Python 3.11+ stdlib Agent Loop, Context Manager (KV-cache static prefix, prior-turn `reasoning_content` cleanup, 75% auto-compaction), Tree JSONL `SessionTree`, async HITL `GuardrailInterceptor`, DeepSeek native client (`deepseek-flash` / `deepseek-v4-pro`), local Markdown/Git MCP server with dirty-tree guard, and 7-tool archive-only Feishu Docs MCP server with rollback transaction log.
