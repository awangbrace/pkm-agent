---
title: WizNote 增量 Markdown 镜像方案
domain: projects
tags: [wiznote, markdown, git, pkm]
status: evergreen
summary: 使用定时增量同步将 WizNote 笔记转为标准 GFM Markdown 与相对路径资源并自动提交 Git。
updated: 2026-12-22
---

# WizNote 增量 Markdown 镜像方案

当前策略是先将 PC 与 Android 客户端统一到标准 GFM Markdown + `./assets/` 相对路径，再通过增量同步脚本输出到本地 Git 仓库。
这层纯文本镜像是后续接入个人 Agent 检索与文档生成的单一事实源。
