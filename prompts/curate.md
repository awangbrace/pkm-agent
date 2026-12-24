---
name: curate
description: 扫描指定目录或状态的笔记并按 curate_notes 规范给出清洗与整理方案
---
请先调用 `load_skill` 加载 `curate_notes` 技能，然后针对以下目标范围执行只读摸底、Frontmatter 检查与整理方案输出（如需落盘先写入 `drafts/`）：

目标范围：{{args}}
