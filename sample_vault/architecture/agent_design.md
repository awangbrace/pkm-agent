---
title: 通用 Agent 极简架构笔记
domain: architecture
tags: [agent, pi, harness]
status: curated
summary: 记录极简四工具内核、三层解耦脊柱与树状 JSONL 会话设计原则。
updated: 2026-12-23
---

# 通用 Agent 极简架构笔记

参考 Pi 的设计哲学，个人通用 Agent 应坚持三层解耦：
1. 模型适配层（统一 Tool Calling 与用量统计）
2. 核心循环层（Agent Loop + 熔断 + Trace）
3. 交互与扩展层（CLI + SKILL.md + MCP Server）

写操作必须通过独立 Git 分支或 HITL 人工确认保护个人数据。
