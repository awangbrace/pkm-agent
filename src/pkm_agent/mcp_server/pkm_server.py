"""Standard MCP stdio JSON-RPC 2.0 server for multi-source, multi-format local documents.

Exposes 9 orthogonal tools:
- Read-only: list_notes, search_notes, read_note (.md/.txt/.pdf/.docx/.pptx), recall_memory
- Write (sandboxed): write_draft (drafts/ only), save_knowledge (knowledge/ only, SHA-256 dedup), remember (SQLite + MEMORY.md), export_document (exports/ only), propose_git_patch (isolated Git branch only)
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any
import uuid

from pkm_agent import __version__
from pkm_agent.mcp_server.exporter import default_templates_dir, export_document as _export_document
from pkm_agent.mcp_server.indexer import VaultIndexer, parse_frontmatter
from pkm_agent.memory import VALID_MEMORY_CATEGORIES, MemoryStore


SERVER_INFO = {"name": "pkm-document-server", "version": __version__}
PROTOCOL_VERSION = "2024-11-05"
PROTECTED_BRANCHES = {"main", "master"}
BRANCH_NAME_RE = re.compile(r"^[a-zA-Z0-9._/-]{3,80}$")

TOOLS_CATALOG: list[dict[str, Any]] = [
    {
        "name": "list_notes",
        "description": "按目录、领域或状态列出已挂载知识源（本地文件夹或文件列表，支持 .md/.txt/.pdf/.docx/.pptx）中的文档清单及摘要。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dir_prefix": {"type": "string", "description": "可选目录前缀，例如 projects/ 或 files/"},
                "status": {"type": "string", "description": "可选状态过滤：raw / curated / evergreen"},
                "domain": {"type": "string", "description": "可选领域过滤"},
                "limit": {"type": "integer", "default": 30},
            },
        },
    },
    {
        "name": "search_notes",
        "description": "按关键词混合检索（FTS5 + 中文子串）本地文件夹或文件列表中的多格式文档，返回匹配路径、格式、摘要和片段。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索关键词（支持中英文空格分词）"},
                "domain": {"type": "string", "description": "可选领域过滤"},
                "top_k": {"type": "integer", "default": 8},
            },
            "required": ["query"],
        },
    },
    {
        "name": "read_note",
        "description": "读取指定相对路径的文档全文（.md/.txt 返回原文；.pdf/.docx/.pptx 自动解析为结构化 Markdown，受路径沙箱保护）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rel_path": {"type": "string", "description": "文档相对路径（如 projects/note.md 或 files/report.pdf）"},
            },
            "required": ["rel_path"],
        },
    },
    {
        "name": "write_draft",
        "description": "在工作区 drafts/ 目录下创建或更新一篇新 Markdown 草稿文档（不会修改原有文件）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "草稿文件名（例如 tech_summary.md）"},
                "content": {"type": "string", "description": "完整 Markdown 草稿内容（需附源文档引用）"},
            },
            "required": ["filename", "content"],
        },
    },
    {
        "name": "export_document",
        "description": "将 Markdown 内容或已有草稿/笔记导出为 .md / .html / .docx / .pptx / .pdf 文件，写入工作区 exports/ 目录。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "输出文件名（如 q4_summary.docx 或 deck.pptx）"},
                "format": {
                    "type": "string",
                    "enum": ["md", "html", "docx", "pptx", "pdf"],
                    "description": "目标导出格式",
                },
                "content": {"type": "string", "description": "要导出的 Markdown 正文（与 source_rel_path 二选一）"},
                "source_rel_path": {"type": "string", "description": "可选：直接读取已有文档/草稿相对路径作为导出源"},
                "title": {"type": "string", "description": "可选文档标题"},
                "template_path": {"type": "string", "description": "可选 .docx/.pptx 模板文件路径"},
            },
            "required": ["filename", "format"],
        },
    },
    {
        "name": "propose_git_patch",
        "description": "在独立 Git 分支（禁止 main/master）修改指定笔记并提交 commit，返回 diff 与 commit hash 供人工审阅（仅当挂载了本地 Git 目录时可用）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "branch": {"type": "string", "description": "目标隔离分支名，例如 agent/curate-20261223"},
                "rel_path": {"type": "string", "description": "相对于知识库根目录的目标笔记路径"},
                "new_content": {"type": "string", "description": "更新后的完整 Markdown 内容"},
                "commit_msg": {"type": "string", "description": "清晰的 Git commit 说明"},
            },
            "required": ["branch", "rel_path", "new_content", "commit_msg"],
        },
    },
    {
        "name": "save_knowledge",
        "description": "将整理好的结论或已有笔记/草稿归档沉淀到长期知识库 knowledge/<domain>/ 目录（自动补全 YAML Frontmatter 并基于 SHA-256 去重）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "知识文档标题"},
                "domain": {"type": "string", "default": "general", "description": "领域/主题目录名（单层安全目录名）"},
                "content": {"type": "string", "description": "要归档的 Markdown 正文（与 source_rel_path 二选一）"},
                "source_rel_path": {"type": "string", "description": "可选：直接晋升/归档已有文档或草稿的相对路径"},
                "filename": {"type": "string", "description": "可选输出文件名（默认由标题生成 .md）"},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "可选标签列表"},
                "summary": {"type": "string", "description": "可选一句话摘要"},
                "status": {
                    "type": "string",
                    "enum": ["raw", "curated", "evergreen"],
                    "default": "curated",
                    "description": "知识成熟度状态",
                },
                "overwrite": {"type": "boolean", "default": False, "description": "发现同内容/同名时是否强制覆盖"},
            },
            "required": ["title"],
        },
    },
    {
        "name": "remember",
        "description": "记录一条跨会话长期记忆（用户偏好、项目事实、关键决策、洞察），持久化至本地 knowledge.db 并同步为可读的 memory/MEMORY.md。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "要长期记住的简洁事实或偏好"},
                "category": {
                    "type": "string",
                    "enum": list(VALID_MEMORY_CATEGORIES),
                    "default": "fact",
                    "description": "记忆分类",
                },
                "tags": {"type": "array", "items": {"type": "string"}, "description": "可选标签列表"},
                "importance": {"type": "integer", "minimum": 1, "maximum": 5, "default": 3, "description": "重要度 1-5"},
                "source": {"type": "string", "description": "可选来源路径或会话说明"},
            },
            "required": ["content"],
        },
    },
    {
        "name": "recall_memory",
        "description": "检索跨会话长期记忆（FTS5 + 中文子串混合检索）；留空 query 时按重要度与更新时间列出最新记忆。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": "", "description": "检索关键词（留空列出最新重要记忆）"},
                "category": {"type": "string", "default": "", "description": "可选分类过滤"},
                "limit": {"type": "integer", "default": 10, "description": "最多返回条数"},
            },
        },
    },
]


def _run_git(vault_root: Path, *git_args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *git_args],
        cwd=str(vault_root),
        text=True,
        capture_output=True,
        timeout=15,
    )


def _write_draft(indexer: VaultIndexer, filename: str, content: str) -> str:
    clean_name = Path(filename).name
    if not clean_name or clean_name in {".", ".."}:
        raise ValueError(f"Invalid draft filename: {filename}")
    if not clean_name.endswith(".md"):
        clean_name += ".md"
    drafts_dir = (indexer.workspace_root / "drafts").resolve()
    drafts_dir.mkdir(parents=True, exist_ok=True)
    target = (drafts_dir / clean_name).resolve()
    if not target.is_relative_to(drafts_dir):
        raise PermissionError(f"Draft path escaped drafts/: {filename}")
    target.write_text(content, encoding="utf-8")
    indexer.ensure_fresh()
    return json.dumps(
        {"status": "written", "rel_path": target.relative_to(indexer.workspace_root).as_posix(), "chars": len(content)},
        ensure_ascii=False,
    )


def _save_knowledge(
    indexer: VaultIndexer,
    *,
    title: str,
    domain: str = "general",
    content: str = "",
    source_rel_path: str = "",
    filename: str = "",
    tags: list[str] | str | None = None,
    summary: str = "",
    status: str = "curated",
    overwrite: bool = False,
) -> str:
    clean_title = str(title or "").strip()
    if not clean_title:
        raise ValueError("title is required")

    body = str(content or "")
    if not body.strip() and source_rel_path:
        body = indexer.read_note(source_rel_path)
    if not body.strip():
        raise ValueError("content or source_rel_path is required")

    # Strip existing frontmatter from promoted source so we write one clean normalized header
    existing_meta, stripped_body = parse_frontmatter(body, fallback_title=clean_title)
    norm_body = stripped_body.strip()
    if not norm_body:
        norm_body = body.strip()

    body_hash = hashlib.sha256(norm_body.encode("utf-8")).hexdigest()

    safe_domain = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff_-]+", "_", str(domain or "general").strip()).strip("._") or "general"
    raw_fname = str(filename or "").strip()
    if not raw_fname:
        slug = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff_-]+", "_", clean_title).strip("._") or body_hash[:10]
        raw_fname = f"{slug[:60]}.md"
    clean_name = Path(raw_fname.replace("\\", "/")).name
    clean_name = re.sub(r'[\x00-\x1f<>:"/\\|?*]+', "_", clean_name).strip()
    if not clean_name or clean_name in {".", ".."}:
        raise ValueError(f"Invalid knowledge filename: {filename}")
    if not clean_name.lower().endswith(".md"):
        clean_name += ".md"

    norm_status = str(status or "curated").strip().lower()
    if norm_status not in {"raw", "curated", "evergreen"}:
        norm_status = "curated"

    if tags is None:
        raw_tags = existing_meta.get("tags", [])
    else:
        raw_tags = tags
    if isinstance(raw_tags, str):
        tag_list = [t.strip() for t in raw_tags.split(",") if t.strip()]
    elif raw_tags is None:
        tag_list = []
    elif isinstance(raw_tags, (list, tuple, set)):
        tag_list = []
        for t in raw_tags:
            if isinstance(t, (dict, list, tuple, set)):
                raise ValueError("tags must be a list of strings or a comma-separated string")
            if t is None:
                continue
            s = str(t).strip()
            if s:
                tag_list.append(s)
    else:
        raise ValueError("tags must be a list of strings or a comma-separated string")

    first_line = next((ln.strip() for ln in norm_body.splitlines() if ln.strip()), "")
    clean_summary = str(summary or existing_meta.get("summary") or first_line[:120]).strip()
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    ws_root = indexer.workspace_root.resolve()
    knowledge_root = (ws_root / "knowledge").resolve()
    domain_dir = (knowledge_root / safe_domain).resolve()
    if not domain_dir.is_relative_to(knowledge_root):
        raise PermissionError(f"Domain escaped knowledge/: {domain}")
    target = (domain_dir / clean_name).resolve()
    if not target.is_relative_to(domain_dir):
        raise PermissionError(f"Knowledge path escaped knowledge/{safe_domain}/: {filename}")

    if not overwrite:
        # O(1) index lookup matching both full-file content_hash and normalized body_hash
        dup_paths = [
            match["rel_path"]
            for match in indexer.find_by_hash(body_hash)
            if match["rel_path"].startswith("knowledge/")
        ]
        if dup_paths:
            return json.dumps(
                {
                    "status": "duplicate_skipped",
                    "existing_paths": dup_paths,
                    "content_hash": body_hash,
                },
                ensure_ascii=False,
                indent=2,
            )
        if target.is_file():
            return json.dumps(
                {
                    "status": "exists_skipped",
                    "existing_path": target.relative_to(ws_root).as_posix(),
                    "message": "Target file already exists with different content; pass a different filename or overwrite=true.",
                },
                ensure_ascii=False,
                indent=2,
            )

    domain_dir.mkdir(parents=True, exist_ok=True)
    tags_yaml = "[" + ", ".join(json.dumps(t, ensure_ascii=False) for t in tag_list) + "]"
    frontmatter_lines = [
        "---",
        f"title: {json.dumps(clean_title, ensure_ascii=False)}",
        f"domain: {json.dumps(safe_domain, ensure_ascii=False)}",
        f"tags: {tags_yaml}",
        f"status: {norm_status}",
        f"summary: {json.dumps(clean_summary, ensure_ascii=False)}",
        f"updated: {today_str}",
        f"content_hash: {json.dumps(body_hash, ensure_ascii=False)}",
    ]
    if source_rel_path:
        frontmatter_lines.append(f"source: {json.dumps(source_rel_path, ensure_ascii=False)}")
    frontmatter_lines.append("---")

    full_md = "\n".join(frontmatter_lines) + "\n\n" + norm_body + "\n"
    tmp_file = domain_dir / f".{clean_name}.{uuid.uuid4().hex}.tmp"
    try:
        tmp_file.write_text(full_md, encoding="utf-8")
        os.replace(tmp_file, target)
    except Exception:
        try:
            tmp_file.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    indexer.ensure_fresh()
    return json.dumps(
        {
            "status": "saved",
            "rel_path": target.relative_to(ws_root).as_posix(),
            "domain": safe_domain,
            "content_hash": body_hash,
            "chars": len(full_md),
        },
        ensure_ascii=False,
        indent=2,
    )


def _propose_git_patch(
    indexer: VaultIndexer,
    branch: str,
    rel_path: str,
    new_content: str,
    commit_msg: str,
) -> str:
    if indexer.vault_root is None:
        raise RuntimeError(
            "propose_git_patch requires a local Git folder (--vault). "
            "Use write_draft or export_document when running in file-list or Feishu-only mode."
        )

    branch = branch.strip()
    if branch in PROTECTED_BRANCHES:
        raise PermissionError(f"Refusing to commit directly to protected branch '{branch}'. Use an agent/* branch.")
    if not BRANCH_NAME_RE.match(branch) or ".." in branch:
        raise ValueError(f"Invalid branch name: {branch}")

    target = (indexer.vault_root / rel_path).resolve()
    if not target.is_relative_to(indexer.vault_root):
        raise PermissionError(f"Access denied outside vault root: {rel_path}")

    check_repo = _run_git(indexer.vault_root, "rev-parse", "--is-inside-work-tree")
    if check_repo.returncode != 0:
        raise RuntimeError("Vault is not a Git repository. Run `git init` in the vault before using propose_git_patch.")

    dirty_proc = _run_git(indexer.vault_root, "status", "--porcelain", "--untracked-files=no")
    if dirty_proc.returncode == 0 and dirty_proc.stdout.strip():
        raise RuntimeError(
            "Working tree has uncommitted changes on tracked files. "
            "Please commit or stash them before running propose_git_patch."
        )

    orig_branch_proc = _run_git(indexer.vault_root, "rev-parse", "--abbrev-ref", "HEAD")
    orig_branch = orig_branch_proc.stdout.strip() if orig_branch_proc.returncode == 0 else ""

    branch_exists = _run_git(indexer.vault_root, "rev-parse", "--verify", f"refs/heads/{branch}").returncode == 0
    checkout = (
        _run_git(indexer.vault_root, "checkout", branch)
        if branch_exists
        else _run_git(indexer.vault_root, "checkout", "-b", branch)
    )
    if checkout.returncode != 0:
        raise RuntimeError(f"git checkout failed: {checkout.stderr.strip()}")

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(new_content, encoding="utf-8")

        rel_posix = target.relative_to(indexer.vault_root).as_posix()
        diff_out = _run_git(indexer.vault_root, "diff", "--", rel_posix).stdout
        add_proc = _run_git(indexer.vault_root, "add", "--", rel_posix)
        if add_proc.returncode != 0:
            raise RuntimeError(f"git add failed: {add_proc.stderr.strip()}")

        commit_proc = _run_git(indexer.vault_root, "commit", "-m", commit_msg)
        if commit_proc.returncode != 0:
            raise RuntimeError(f"git commit failed: {commit_proc.stderr.strip() or commit_proc.stdout.strip()}")

        sha = _run_git(indexer.vault_root, "rev-parse", "--short", "HEAD").stdout.strip()
        return json.dumps(
            {
                "status": "committed",
                "branch": branch,
                "commit": sha,
                "rel_path": rel_posix,
                "diff_preview": diff_out[:1200],
            },
            ensure_ascii=False,
            indent=2,
        )
    finally:
        if orig_branch and orig_branch != branch and orig_branch != "HEAD":
            _run_git(indexer.vault_root, "checkout", orig_branch)
        indexer.ensure_fresh()


def _opt_str(args: dict[str, Any], key: str, default: str = "") -> str:
    val = args.get(key)
    if val is None:
        return default
    return str(val)


def _opt_int(args: dict[str, Any], key: str, default: int) -> int:
    val = args.get(key)
    if val is None:
        return default
    if isinstance(val, bool):
        raise ValueError(f"{key} must be an integer")
    return int(val)


def _lazy_memory_store(indexer: VaultIndexer) -> tuple[MemoryStore, bool]:
    if indexer.db_path == ":memory:":
        if indexer._ephemeral_memory_store is None:
            indexer._ephemeral_memory_store = MemoryStore(
                db_path=":memory:",
                mirror_path=indexer.workspace_root / "memory" / "MEMORY.md",
            )
        return indexer._ephemeral_memory_store, False
    return (
        MemoryStore(
            db_path=indexer.db_path,
            mirror_path=indexer.workspace_root / "memory" / "MEMORY.md",
        ),
        True,
    )


def handle_tool_call(
    indexer: VaultIndexer,
    name: str,
    args: dict[str, Any],
    memory_store: MemoryStore | None = None,
) -> tuple[str, bool]:
    try:
        if name == "list_notes":
            items = indexer.list_notes(
                dir_prefix=_opt_str(args, "dir_prefix"),
                status=_opt_str(args, "status"),
                domain=_opt_str(args, "domain"),
                limit=_opt_int(args, "limit", 30),
            )
            return json.dumps(items, ensure_ascii=False, indent=2), False

        if name == "search_notes":
            query = _opt_str(args, "query").strip()
            if not query:
                return "Missing required parameter: query", True
            items = indexer.search_notes(
                query=query,
                domain=_opt_str(args, "domain"),
                top_k=_opt_int(args, "top_k", 8),
            )
            return json.dumps(items, ensure_ascii=False, indent=2), False

        if name == "read_note":
            rel_path = _opt_str(args, "rel_path").strip()
            if not rel_path:
                return "Missing required parameter: rel_path", True
            return indexer.read_note(rel_path), False

        if name == "write_draft":
            filename = _opt_str(args, "filename").strip()
            content = _opt_str(args, "content")
            if not filename or not content:
                return "Missing required parameters: filename and content", True
            return _write_draft(indexer, filename, content), False

        if name == "save_knowledge":
            title = _opt_str(args, "title").strip()
            if not title:
                return "Missing required parameter: title", True
            return _save_knowledge(
                indexer,
                title=title,
                domain=_opt_str(args, "domain", "general") or "general",
                content=_opt_str(args, "content"),
                source_rel_path=_opt_str(args, "source_rel_path").strip(),
                filename=_opt_str(args, "filename").strip(),
                tags=args.get("tags"),
                summary=_opt_str(args, "summary").strip(),
                status=_opt_str(args, "status", "curated").strip() or "curated",
                overwrite=bool(args.get("overwrite", False)),
            ), False

        if name == "remember":
            content = _opt_str(args, "content").strip()
            if not content:
                return "Missing required parameter: content", True
            if memory_store is not None:
                store, owns_store = memory_store, False
            else:
                store, owns_store = _lazy_memory_store(indexer)
            try:
                raw_tags = args.get("tags")
                if raw_tags is not None and not isinstance(raw_tags, (str, list, tuple, set)):
                    raise ValueError("tags must be a list of strings or a comma-separated string")
                res = store.remember(
                    content=content,
                    category=_opt_str(args, "category", "fact") or "fact",
                    tags=raw_tags,
                    source=_opt_str(args, "source"),
                    importance=_opt_int(args, "importance", 3),
                )
            finally:
                if owns_store:
                    store.close()
            return json.dumps(res, ensure_ascii=False, indent=2), False

        if name == "recall_memory":
            if memory_store is not None:
                store, owns_store = memory_store, False
            else:
                store, owns_store = _lazy_memory_store(indexer)
            try:
                items = store.recall(
                    query=_opt_str(args, "query"),
                    category=_opt_str(args, "category"),
                    limit=_opt_int(args, "limit", 10),
                )
            finally:
                if owns_store:
                    store.close()
            return json.dumps(items, ensure_ascii=False, indent=2), False

        if name == "export_document":
            filename = _opt_str(args, "filename").strip()
            fmt = _opt_str(args, "format").strip()
            content = _opt_str(args, "content")
            source_rel_path = _opt_str(args, "source_rel_path").strip()
            title = _opt_str(args, "title").strip()
            template_raw = _opt_str(args, "template_path").strip()
            if not filename or not fmt:
                return "Missing required parameters: filename and format", True
            if not content and source_rel_path:
                content = indexer.read_note(source_rel_path)
            if not content:
                return "Missing content (provide either content or source_rel_path)", True
            template_path: Path | None = None
            if template_raw:
                cand_tpl = Path(template_raw).expanduser().resolve()
                allowed_roots = [indexer.workspace_root.resolve(), default_templates_dir().resolve()]
                if indexer.vault_root is not None:
                    allowed_roots.append(indexer.vault_root.resolve())
                if not any(cand_tpl.is_relative_to(r) for r in allowed_roots):
                    raise PermissionError(f"template_path is outside allowed directories: {template_raw}")
                if cand_tpl.suffix.lower() not in {".docx", ".pptx"}:
                    raise PermissionError(f"Unsupported template extension: {cand_tpl.suffix}")
                template_path = cand_tpl
            return _export_document(
                workspace_root=indexer.workspace_root,
                filename=filename,
                fmt=fmt,
                content=content,
                title=title,
                template_path=template_path,
            ), False

        if name == "propose_git_patch":
            branch = _opt_str(args, "branch").strip()
            rel_path = _opt_str(args, "rel_path").strip()
            new_content = _opt_str(args, "new_content")
            commit_msg = _opt_str(args, "commit_msg").strip()
            if not all([branch, rel_path, new_content, commit_msg]):
                return "Missing required parameters: branch, rel_path, new_content, commit_msg", True
            return _propose_git_patch(indexer, branch, rel_path, new_content, commit_msg), False

        return f"Unknown tool: {name}", True
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}", True


def send_json(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def serve_stdio(
    vault_dir: Path | None = None,
    source_files: list[Path] | None = None,
    workspace_dir: Path | None = None,
    db_path: Path | None = None,
) -> None:
    from pkm_agent._packaging import configure_utf8_stdio

    configure_utf8_stdio()
    effective_db: str | Path = db_path.resolve() if db_path is not None else ":memory:"
    indexer = VaultIndexer(
        vault_root=vault_dir,
        db_path=effective_db,
        source_files=source_files,
        workspace_root=workspace_dir,
    )
    memory_store = MemoryStore(
        db_path=effective_db,
        mirror_path=indexer.workspace_root / "memory" / "MEMORY.md",
    )
    print(
        f"[pkm-server] Indexed sources: vault={vault_dir} files={len(source_files or [])} "
        f"workspace={indexer.workspace_root} db={indexer.db_path}",
        file=sys.stderr,
        flush=True,
    )

    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                send_json({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}})
                continue

            req_id = req.get("id")
            method = req.get("method", "")
            params = req.get("params") or {}

            if req_id is None:
                continue

            if method == "initialize":
                send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": PROTOCOL_VERSION,
                            "capabilities": {"tools": {}},
                            "serverInfo": SERVER_INFO,
                        },
                    }
                )
            elif method == "tools/list":
                send_json({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_CATALOG}})
            elif method == "tools/call":
                tool_name = params.get("name", "")
                tool_args = params.get("arguments") or {}
                text, is_error = handle_tool_call(indexer, tool_name, tool_args, memory_store=memory_store)
                send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": text}],
                            "isError": is_error,
                        },
                    }
                )
            else:
                send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Method not found: {method}"},
                    }
                )
    finally:
        memory_store.close()
        indexer.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="PKM Multi-Source & Multi-Format MCP stdio Server")
    parser.add_argument("--vault", default=None, help="Optional local folder path (plain folder or WizNote Git mirror)")
    parser.add_argument("--files", nargs="*", default=[], help="Optional explicit list of local files (.md/.txt/.pdf/.docx/.pptx)")
    parser.add_argument("--workspace", default=None, help="Fallback workspace directory for drafts/ and exports/ when --vault is omitted")
    parser.add_argument("--db", default=None, help="Optional persistent SQLite knowledge database path (e.g. .agent_state/knowledge.db)")
    args = parser.parse_args()
    vault_path = Path(args.vault) if args.vault else None
    file_paths = [Path(f) for f in args.files] if args.files else []
    ws_path = Path(args.workspace) if args.workspace else None
    db_path = Path(args.db) if args.db else None
    serve_stdio(vault_dir=vault_path, source_files=file_paths, workspace_dir=ws_path, db_path=db_path)


if __name__ == "__main__":
    main()
