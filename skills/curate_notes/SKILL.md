---
name: curate_notes
description: 历史杂乱笔记清洗、补充 YAML Frontmatter、去重合并建议与生成 MOC（Map of Content）主题索引的标准工作流。
triggers: [整理笔记, 清洗, 打标, frontmatter, 归类, MOC, 索引]
---

# Skill: 历史笔记清洗与整理规范（curate_notes）

执行历史 Markdown 笔记整理任务时，严格遵循以下步骤：

1. **只读摸底（先扫描后动手）**：
   - 先调用 `list_notes`（按 `dir_prefix` 或 `status: raw` 过滤）获取候选清单，再调用 `read_note` 核对目标原文。
   - 不要凭文件名猜测内容，禁止未读取原文就提出改写方案。

2. **YAML Frontmatter 统一规范**：
   - 每篇整理后的笔记必须具备以下字段：
     - `title`: 清晰可读的中文或双语标题
     - `domain`: 一级主题域（如 `projects` / `research` / `feishu` / `architecture`）
     - `tags`: 3–5 个精简标签列表
     - `status`: `raw` → `curated`（已清洗结构化）或 `evergreen`（长期常青参考）
     - `summary`: 1–2 句高密度核心摘要（供检索首屏快速判断）
     - `updated`: `YYYY-MM-DD`

3. **安全写入与人工审阅护栏**：
   - 仅生成整理方案或主题索引（MOC）时，优先调用 `write_draft` 写入 `drafts/`。
   - 若需修改原有笔记，必须调用 `propose_git_patch` 提交到独立 `agent/curate-YYYYMMDD` 分支，绝不尝试直接修改 `main` / `master`。
   - 输出中必须列出所有涉及的源笔记相对路径，并说明每处改动理由。
