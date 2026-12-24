"""Standard MCP stdio JSON-RPC 2.0 server for multi-source, multi-format local documents.

Exposes 6 orthogonal tools:
- Read-only: list_notes, search_notes, read_note (.md/.txt/.pdf/.docx/.pptx)
- Write (sandboxed): write_draft (drafts/ only), export_document (exports/ only), propose_git_patch (isolated Git branch only)
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

from pkm_agent import __version__
from pkm_agent.mcp_server.exporter import default_templates_dir, export_document as _export_document
from pkm_agent.mcp_server.indexer import VaultIndexer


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
    indexer.rebuild()
    return json.dumps(
        {"status": "written", "rel_path": target.relative_to(indexer.workspace_root).as_posix(), "chars": len(content)},
        ensure_ascii=False,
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
        indexer.rebuild()


def handle_tool_call(indexer: VaultIndexer, name: str, args: dict[str, Any]) -> tuple[str, bool]:
    try:
        if name == "list_notes":
            items = indexer.list_notes(
                dir_prefix=str(args.get("dir_prefix", "")),
                status=str(args.get("status", "")),
                domain=str(args.get("domain", "")),
                limit=int(args.get("limit", 30)),
            )
            return json.dumps(items, ensure_ascii=False, indent=2), False

        if name == "search_notes":
            query = str(args.get("query", "")).strip()
            if not query:
                return "Missing required parameter: query", True
            items = indexer.search_notes(
                query=query,
                domain=str(args.get("domain", "")),
                top_k=int(args.get("top_k", 8)),
            )
            return json.dumps(items, ensure_ascii=False, indent=2), False

        if name == "read_note":
            rel_path = str(args.get("rel_path", "")).strip()
            if not rel_path:
                return "Missing required parameter: rel_path", True
            return indexer.read_note(rel_path), False

        if name == "write_draft":
            filename = str(args.get("filename", "")).strip()
            content = str(args.get("content", ""))
            if not filename or not content:
                return "Missing required parameters: filename and content", True
            return _write_draft(indexer, filename, content), False

        if name == "export_document":
            filename = str(args.get("filename", "")).strip()
            fmt = str(args.get("format", "")).strip()
            content = str(args.get("content", ""))
            source_rel_path = str(args.get("source_rel_path", "")).strip()
            title = str(args.get("title", "")).strip()
            template_raw = str(args.get("template_path", "")).strip()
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
            branch = str(args.get("branch", "")).strip()
            rel_path = str(args.get("rel_path", "")).strip()
            new_content = str(args.get("new_content", ""))
            commit_msg = str(args.get("commit_msg", "")).strip()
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
) -> None:
    indexer = VaultIndexer(
        vault_root=vault_dir,
        source_files=source_files,
        workspace_root=workspace_dir,
    )
    print(
        f"[pkm-server] Indexed sources: vault={vault_dir} files={len(source_files or [])} workspace={indexer.workspace_root}",
        file=sys.stderr,
        flush=True,
    )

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
            text, is_error = handle_tool_call(indexer, tool_name, tool_args)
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


def main() -> None:
    parser = argparse.ArgumentParser(description="PKM Multi-Source & Multi-Format MCP stdio Server")
    parser.add_argument("--vault", default=None, help="Optional local folder path (plain folder or WizNote Git mirror)")
    parser.add_argument("--files", nargs="*", default=[], help="Optional explicit list of local files (.md/.txt/.pdf/.docx/.pptx)")
    parser.add_argument("--workspace", default=None, help="Fallback workspace directory for drafts/ and exports/ when --vault is omitted")
    args = parser.parse_args()
    vault_path = Path(args.vault) if args.vault else None
    file_paths = [Path(f) for f in args.files] if args.files else []
    ws_path = Path(args.workspace) if args.workspace else None
    serve_stdio(vault_dir=vault_path, source_files=file_paths, workspace_dir=ws_path)


if __name__ == "__main__":
    main()
