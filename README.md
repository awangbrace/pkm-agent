# pkm-agent (v0.8.2)

轻量级、纯 Python 3.11+ 标准库（核心零外部依赖）的**数据源无关**个人知识库通用 Agent。不绑定 WizNote，支持任意本地文件夹、零散文件列表、浏览器拖拽上传或纯飞书云文档模式，完整跑通 **多源多格式解析 → Agent Loop → Context Engineering → MCP 工具沙箱 → 树状 JSONL 会话 → HITL 安全护栏 → 本地 Web 工作台（热配置 / 拖拽上传 / 成品下载）→ 飞书长连接机器人 → 渐进式 `SKILL.md` → 离线黄金集评测 → 多格式文档导出**。

完整架构设计与演进路线见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)（v1.9），Linux/Docker 与飞书长连接部署清单见 [`docs/DEPLOY_AND_USAGE.md`](docs/DEPLOY_AND_USAGE.md)。

## 核心特性

- **数据源无关（3 种输入源自由组合）**：
  - **任意本地文件夹（`--vault` 可选）**：支持普通文件夹或 WizNote Markdown + Git 镜像；非 Git 目录可直接检索、问答、写草稿与导出，仅 `propose_git_patch` 要求 Git 仓库。
  - **指定文件列表（`--files`）**：直接传入分散在磁盘各处的 `.md`/`.txt`/`.pdf`/`.docx`/`.pptx`，自动映射为 `files/<文件名>` 并启用白名单沙箱隔离。
  - **纯飞书模式（无本地目录）**：省略 `--vault` 与 `--files` 即可直接对接飞书云文档与长连接机器人，草稿与导出默认落入 `.agent_state/workspace/`。
- **多格式解析与模板导出（`parser.py` + `exporter.py`）**：
  - 统一解析 `.md`、`.markdown`、`.txt`、`.pdf`、`.docx`、`.pptx` 并写入 SQLite FTS5 + 中文子串混合索引；`.docx`/`.pptx` 内置纯标准库 `zipfile + ElementTree` 兜底解析，安装可选依赖 `pkm-agent[docs]` 后自动无缝升级为 `python-docx` / `python-pptx` / `pypdf`。
  - 新增 `export_document` MCP 工具（`LOW_WRITE`），支持将正文或已有笔记导出为 `.md`、`.html`、`.docx`、`.pptx`、`.pdf`（写入工作区 `exports/`，内置默认模板 `templates/reference.docx`（A4）与 `templates/slides_master.pptx`（16:9 宽屏）自动套用，并支持自定义 `template_path` 与 PDF 中文 `STSong-Light` 字体）。
- **DeepSeek 原生适配 & 上下文工程**：默认对接 `https://api.deepseek.com`（`deepseek-flash` / `deepseek-v4-pro`），支持 `thinking` 思考模式、活跃工具链 `reasoning_content` 完整回传、旧轮次推理清理、75% 阈值自动压缩（`maybe_compact()`）、Keep-Alive 容错与 `prompt_cache_hit_tokens` 统计。
- **本地 Web 工作台（`pkm-agent-web`）**：纯标准库 `asyncio` HTTP/1.1 + SSE 服务（默认 `127.0.0.1:8765`），支持：
  - 浏览器内热配置本地目录/文件列表、大模型 Key 与飞书凭证（`0600` 脱敏持久化）。
  - **文件拖拽上传与即时索引**（`POST /api/upload`，支持 `multipart/form-data` 与 JSON base64，25 MB 限额，支持随时移除并刷新索引）。
  - **导出成品列表与一键下载**（`GET /api/exports` + `GET /api/exports/download/<filename>`，RFC 5987 中文文件名兼容与路径穿越防护，任务完成后通过 SSE 自动刷新）。
  - 可视化树状分叉与实时 HITL 审批卡片。
- **飞书云文档 11 工具双向 MCP + 免公网 IP 长连接机器人**：支持读取、递归扫描目录树、列出知识库空间、搜索文档、同步入库、创建云文档（支持代码块与有序列表）、追加内容、重命名节点、建目录、带 JSONL 事务日志的安全移动与容错逆序回滚（严禁删除接口）；机器人默认采用 `lark-oapi` WebSocket 长连接，支持飞书内 `/approve <id>`、`/reject <id> 原因`、`/new`、`/status`。
- **本地持久化知识库 & 跨会话长期记忆（Phase 1 + Phase 2）**：
  - 索引持久化至 `.agent_state/knowledge.db`（SQLite WAL + FTS5 + SHA-256 内容哈希），冷启动跳过未变更文件零重解析；删除 `knowledge.db` 后可从本地原文件与 `memory/MEMORY.md` 无损重建。
  - 新增 `save_knowledge`（`LOW_WRITE`，将草稿/结论归档至 `knowledge/<domain>/` 并基于 SHA-256 自动去重）、`remember`（`LOW_WRITE`）与 `recall_memory`（`READ_ONLY`）跨会话记忆工具，并同步写入人类可读的 `memory/MEMORY.md`。
- **渐进式 `SKILL.md` + 斜杠命令 + 离线评测**：按需通过 `load_skill` 加载 `skills/*/SKILL.md`；支持 `/curate`、`/brief`、`/feishu-tidy` 斜杠模板展开；内置 `evals/runner.py` 与 9 条黄金评测集（覆盖 Markdown/DOCX/PDF 检索、拒答防幻觉、技能加载与 `export_document` 导出校验）。

## 快速开始

### 0. PC 桌面可执行程序（免装 Python）

前往 [GitHub Releases](https://github.com/awangbrace/pkm-agent/releases) 下载对应平台压缩包（内置 `.[all]` 全功能依赖与默认模板，`--onedir` 极速启动）：

- **macOS (Apple Silicon M1/M2/M3/M4 原生)**：`pkm-agent-v0.8.2-macos-arm64.tar.gz` — 解压后运行 `./pkm-agent/pkm-agent`（如遇 Gatekeeper 提示，先执行 `xattr -dr com.apple.quarantine ./pkm-agent`）
- **macOS (Intel x64)**：`pkm-agent-v0.8.2-macos-x64.tar.gz` — 解压后运行 `./pkm-agent/pkm-agent`
- **Windows (x64)**：`pkm-agent-v0.8.2-windows-x64.zip` — 解压后双击 `pkm-agent\pkm-agent.exe`（若遇 SmartScreen 提示，点「更多信息 → 仍要运行」）
- **Linux (x64)**：`pkm-agent-v0.8.2-linux-x64.tar.gz` — 解压后运行 `./pkm-agent/pkm-agent`

无参数启动会自动打开本地 Web 工作台；也可使用子命令 `pkm-agent web`、`pkm-agent cli --vault ./notes --query "..."`、`pkm-agent feishu-setup`。

### 1. 安装与可选依赖

```bash
# 核心功能（零外部依赖，含 .md/.txt 及 .docx/.pptx 标准库兜底解析）
pip install -e .

# 启用完整 PDF/Word/PPT 解析与导出（pypdf / python-docx / python-pptx / reportlab）
pip install -e ".[docs]"

# 启用免公网 IP 的飞书机器人 WebSocket 长连接模式
pip install -e ".[feishu-ws]"

# 一次性安装全部可选能力
pip install -e ".[all]"
```

### 2. 三种启动方式（CLI 与 Web 工作台）

```bash
# 方式 A：任意本地文件夹（普通目录或 WizNote 镜像）
PYTHONPATH=src python3 -m pkm_agent.cli --vault ./sample_vault --demo --query "总结上下文工程要点"

# 方式 B：直接传入零散文件列表（支持 .md/.txt/.pdf/.docx/.pptx）
PYTHONPATH=src python3 -m pkm_agent.cli --files report.pdf spec.docx ./sample_vault/projects/wiznote_mirror.md --query "对比核心结论并导出 Word"

# 方式 C：纯飞书模式或 Web 拖拽上传模式（无需指定 --vault）
PYTHONPATH=src python3 -m pkm_agent.web_ui --host 127.0.0.1 --port 8765
```

### 3. 连接 DeepSeek 与斜杠命令

```bash
export DEEPSEEK_API_KEY="sk-your-key"

# 使用 /brief 模板自动加载 write_tech_doc 技能并撰写带引用简报
pkm-agent --vault /path/to/any_folder --provider deepseek --query "/brief 上下文工程与镜像方案"

# 使用 /curate 模板按 curate_notes 规范整理目录
pkm-agent --vault /path/to/any_folder --provider deepseek --query "/curate projects/"

# 查看会话树状分支并从指定节点分叉重试
pkm-agent --vault /path/to/any_folder --session my_session --show-tree
pkm-agent --vault /path/to/any_folder --session my_session --fork <node_id> --query "换一种结构重写"
```

### 4. Web 端拖拽上传、导出下载与飞书长连接机器人

1. 运行 `pkm-agent-web`（可省略 `--vault`），浏览器打开 `http://127.0.0.1:8765`。
2. 直接把 `.md` / `.pdf` / `.docx` / `.pptx` 拖入左侧上传区或聊天窗口即可即时索引问答；Agent 生成的导出文件会自动出现在左侧 **「导出成品（点击下载）」** 列表中。
3. 点击右上角 **「模型与飞书设置」**，可随时热更新本地文件夹/文件列表、大模型 API Key、飞书 `FEISHU_APP_ID` / `FEISHU_APP_SECRET` 与长连接机器人开关。
4. 在飞书开放平台开启「机器人」能力、配置消息权限并在「事件与回调」选择 **「使用长连接接收事件」** 订阅 `im.message.receive_v1`，发布后即可在飞书私聊或群聊 `@机器人` 对话。

### 5. 运行测试与离线黄金集评测

```bash
# 运行全部单元与集成测试
PYTHONPATH=src python3 -m unittest discover -s tests -v

# 离线跑通 9 条黄金评测用例（验证引用命中率、多格式解析、导出成功率与技能加载）
PYTHONPATH=src python3 evals/runner.py --demo

# 接真实 DeepSeek 模型跑黄金评测对比模型效果
DEEPSEEK_API_KEY=sk-your-key PYTHONPATH=src python3 evals/runner.py --provider deepseek --model deepseek-flash
```

## 扩展自定义 Skill 与斜杠命令

- **新增领域技能**：在 `skills/<skill_name>/SKILL.md` 创建带 YAML Frontmatter（`name`、`description`、`triggers`）的 Markdown 文件，重启或下次对话即自动出现在 `load_skill` 目录中。
- **新增斜杠命令**：在 `prompts/<cmd_name>.md` 创建模板文件（使用 `{{args}}` 占位参数），CLI、Web 工作台与飞书机器人均可直接输入 `/<cmd_name> 参数` 触发。
