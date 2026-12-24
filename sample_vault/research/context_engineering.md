---
title: Agent 上下文工程实践要点
domain: research
tags: [agent, context, kv-cache]
status: curated
summary: 总结静态前缀缓存保护、大输出落盘截断、渐进式 Skill 加载与长程会话压缩四项策略。
updated: 2026-12-23
---

# Agent 上下文工程实践要点

1. **静态前缀稳定**：System Prompt 与工具 Schema 保持字节级不变，最大化利用 KV Cache。
2. **大输出落盘截断**：超过 8,000 字符的工具返回直接写入临时文件，只向模型暴露预览与路径。
3. **渐进式披露**：领域模板放进 `skills/*/SKILL.md`，按需读取。
4. **会话压缩（Compaction）**：接近窗口阈值时将早期探索压缩为结构化摘要。
