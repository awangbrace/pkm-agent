# pkm-agent 本地部署与使用操作清单（Linux / Docker + DeepSeek + 飞书长连接）

本清单覆盖在本地 Linux 或 Docker 环境下启动 `pkm-agent-web`、热配置 DeepSeek API Key、配置免公网 IP 的飞书长连接机器人，以及快速验收闭环。

## 1. 本地 Linux 直接启动（推荐日常使用）

确保本机为 Python 3.11+，在项目根目录下执行：

```bash
python3 -m venv .venv && source .venv/bin/activate

# 安装全部可选能力（PDF/Word/PPT 解析导出 + 飞书 WebSocket 长连接）
pip install -e ".[all]"

# 按需选择以下任意一种方式启动 Web 工作台（默认仅监听本机 127.0.0.1:8765）：
# A. 纯飞书 / 浏览器拖拽上传模式（无需指定本地目录）
pkm-agent-web --host 127.0.0.1 --port 8765

# B. 挂载任意本地文件夹（普通目录或 WizNote 镜像均可）
pkm-agent-web --vault /path/to/your_notes --host 127.0.0.1 --port 8765

# C. 直接挂载零散文件列表（支持 .md/.txt/.pdf/.docx/.pptx）
pkm-agent-web --files /path/a.pdf /path/b.docx --host 127.0.0.1 --port 8765
```

## 2. Docker 后台常驻启动（可选）

在 `pkm-agent/` 根目录直接运行：

```bash
docker run -d --name pkm-agent-web --restart unless-stopped \
  -p 127.0.0.1:8765:8765 \
  -v "$(pwd)":/app \
  -v "$(pwd)/.agent_state":/data/state \
  -v /path/to/your_notes:/data/vault \
  -w /app \
  python:3.11-slim \
  bash -c 'pip install --no-cache-dir -e ".[all]" && pkm-agent-web --vault /data/vault --state-dir /data/state --host 0.0.0.0 --port 8765'
```

如无需挂载本地目录（纯飞书或拖拽上传模式），去掉 `-v /path/to/your_notes:/data/vault` 与 `--vault /data/vault` 即可；宿主机端口仍绑定 `127.0.0.1:8765`，避免把未鉴权的本地工作台暴露到局域网；如需在局域网或内网服务器访问，可传 `--host 0.0.0.0 --auth-token <自定义令牌>`（或环境变量 `PKM_WEB_AUTH_TOKEN`），浏览器首次打开将自动弹出访问令牌验证，并通过 `HttpOnly` Cookie 保持登录态。

## 3. Web 端热配置 DeepSeek API Key 与知识源

1. 浏览器打开 `http://127.0.0.1:8765`，点击右上角 **「模型与飞书设置」**。
2. **知识源配置（可选）**：随时填入或清空本地文件夹路径、指定文件列表，保存后自动热重载本地索引。
3. **大模型配置**：
   - 服务商选 **DeepSeek**，模型填 `deepseek-flash`（日常主力）或 `deepseek-v4-pro`（复杂归纳）。
   - 填入你的 `DEEPSEEK_API_KEY`（Base URL 留空自动对接 `https://api.deepseek.com`）。
   - 勾选 **启用思考模式（Thinking）**，点击 **「保存并热重载」**。配置以 `0600` 权限持久化至 `.agent_state/web_config.json`。

## 4. 飞书长连接机器人一键配置（免公网 IP）

已内置 **Web 端一键配置** 与 **命令行向导 `pkm-agent-feishu-setup`**，全程只需填 `App ID` 与 `App Secret` 两项：

1. **批量导入权限（无需逐个勾选）**：
   - 在本地 Web 端打开 **「模型与飞书设置」**，点击 **「一键复制权限 JSON」**（或在终端运行 `pkm-agent-feishu-setup --print-permissions`）。
   - 打开 [飞书开放平台](https://open.feishu.cn/app) 创建「企业自建应用」→ 开启「机器人」能力 → 进入 **「权限管理 → 批量导入/导出权限」** 直接粘贴导入全部权限。
2. **一键校验并启动长连接**：
   - **Web 方式**：复制应用的 `App ID` 与 `App Secret` 粘贴进设置抽屉，点击绿色按钮 **「一键校验并启用飞书机器人」**（自动联网验证凭证、开启云文档 MCP、切换为长连接模式并启动 WebSocket）。
   - **CLI 方式**：终端直接运行 `pkm-agent-feishu-setup` 按提示粘贴两项凭证即可自动校验并写入 `.agent_state/web_config.json`（`0600` 权限）。
3. **飞书后台保存长连接并发布**：
   - 确认本地服务已运行后，在飞书后台 **「事件与回调」** 选择 **「使用长连接接收事件」** 保存，订阅 **`im.message.receive_v1`**，创建版本发布即可在飞书对话。

## 5. 上线后 3 步快速验收

- **Web 拖拽与导出闭环**：把任意 `.pdf` / `.docx` / `.md` 拖入左侧上传区，提问核对引用后要求导出为 Word 或 PPT，确认左侧 **「导出成品（点击下载）」** 出现对应文件并可一键下载（默认自动套用 `templates/reference.docx` 与 `templates/slides_master.pptx`）。
- **飞书机器人与远程 HITL**：在飞书私聊机器人或群聊 `@机器人` 发送 `/status`，确认返回模型、长连接状态与工具数；触发写操作时测试回复 `/approve <id>` 或 `/reject <id> 修改意见`。
- **真实模型评测基线**：
  ```bash
  DEEPSEEK_API_KEY="sk-your-key" PYTHONPATH=src python3 evals/runner.py --provider deepseek --model deepseek-flash
  ```
  跑完 9 条黄金评测集，在 `.agent_state/evals/latest_report.json` 查看通过率、引用命中率、导出成功率与 KV Cache 命中统计。
