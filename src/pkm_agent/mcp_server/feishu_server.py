"""Standard MCP stdio JSON-RPC 2.0 server for Feishu/Lark Cloud Docs & Organization (docx/v1, wiki/v2, drive/v1).

Zero third-party dependencies (pure Python stdlib urllib).
Exposes 11 tools (archive-only; intentionally omits DELETE for safety):
- Read-only: feishu_read_doc, feishu_scan_tree, feishu_list_spaces, feishu_search_docs
- Local sync: feishu_sync_to_vault
- Cloud write (HITL gated): feishu_create_doc, feishu_append_doc, feishu_rename_item, feishu_create_folder, feishu_move_item, feishu_rollback_moves
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid

from pkm_agent import __version__


SERVER_INFO = {"name": "feishu-docs-server", "version": __version__}
PROTOCOL_VERSION = "2024-11-05"

FEISHU_URL_RE = re.compile(r"/(docx|wiki|docs)/([A-Za-z0-9]+)")
ORDERED_LIST_RE = re.compile(r"^\d+\.\s+(.+)$")

FEISHU_CODE_LANG_MAP: dict[str, int] = {
    "plaintext": 1,
    "text": 1,
    "c": 10,
    "cpp": 9,
    "c++": 9,
    "css": 12,
    "go": 22,
    "html": 24,
    "java": 29,
    "javascript": 30,
    "js": 30,
    "json": 28,
    "markdown": 39,
    "md": 39,
    "python": 49,
    "py": 49,
    "rust": 53,
    "bash": 60,
    "sh": 60,
    "shell": 60,
    "sql": 56,
    "typescript": 63,
    "ts": 63,
    "yaml": 67,
    "yml": 67,
}

TOOLS_CATALOG: list[dict[str, Any]] = [
    {
        "name": "feishu_read_doc",
        "description": "读取飞书云文档或飞书知识库（Wiki）页面内容；支持直接传入完整飞书链接或 document_id/wiki_token。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc_url_or_token": {
                    "type": "string",
                    "description": "飞书 docx/wiki 链接，或直接的 document_id / wiki_token",
                }
            },
            "required": ["doc_url_or_token"],
        },
    },
    {
        "name": "feishu_scan_tree",
        "description": "只读递归扫描飞书知识库（Wiki）或云空间文件夹（Drive）的目录树，内置分页与限流，可选拉取前 300 字内容预览。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["wiki", "drive"], "description": "wiki=知识库空间，drive=云空间文件夹"},
                "space_id": {"type": "string", "description": "mode=wiki 时必填：知识库 space_id"},
                "parent_token": {"type": "string", "description": "起始父节点/文件夹 token（wiki 可留空表示根目录，drive 必填 folder_token）"},
                "max_depth": {"type": "integer", "default": 4, "description": "最大递归深度（防止过深目录）"},
                "include_preview": {"type": "boolean", "default": False, "description": "是否为 docx 文档附带前 300 字内容预览"},
                "max_preview_docs": {"type": "integer", "default": 15, "description": "单次扫描最多拉取预览的文档数"},
            },
            "required": ["mode"],
        },
    },
    {
        "name": "feishu_list_spaces",
        "description": "只读列出当前应用有权限访问的飞书知识库（Wiki）空间列表，可选同时列出云空间根目录文件，方便自动发现整理入口。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_drive_root": {"type": "boolean", "default": False, "description": "是否同时列出云空间根目录文件"},
                "page_size": {"type": "integer", "default": 20, "description": "每页返回数量（最大 50）"},
            },
        },
    },
    {
        "name": "feishu_search_docs",
        "description": "按关键词只读搜索飞书云文档/知识库文档，返回匹配的标题、token、类型与链接。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键词"},
                "limit": {"type": "integer", "default": 10, "description": "最多返回条数（1-20）"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "feishu_sync_to_vault",
        "description": "将指定飞书云文档或 Wiki 页面拉取并保存为本地知识库 imports/feishu/ 下的标准 Markdown 文件。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc_url_or_token": {"type": "string", "description": "飞书文档链接或 token"},
                "filename": {"type": "string", "description": "可选本地文件名（默认使用文档标题或 token）"},
            },
            "required": ["doc_url_or_token"],
        },
    },
    {
        "name": "feishu_create_doc",
        "description": "在飞书云空间创建一篇新版云文档（docx）并将 Markdown 内容分段写入（高危外部写操作，需 HITL 确认）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "新飞书文档标题"},
                "markdown_content": {"type": "string", "description": "要写入的 Markdown 正文内容"},
                "folder_token": {"type": "string", "description": "可选目标云盘文件夹 token"},
            },
            "required": ["title", "markdown_content"],
        },
    },
    {
        "name": "feishu_append_doc",
        "description": "向已有飞书云文档（docx）或知识库页面末尾追加 Markdown 内容，不覆盖原文（高危写操作，需 HITL 确认）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc_url_or_token": {"type": "string", "description": "已有飞书 docx/wiki 链接或 token"},
                "markdown_content": {"type": "string", "description": "要追加的 Markdown 正文内容"},
            },
            "required": ["doc_url_or_token", "markdown_content"],
        },
    },
    {
        "name": "feishu_rename_item",
        "description": "重命名飞书知识库（Wiki）节点标题，用于整理时统一命名规范（高危写操作，需 HITL 确认）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "space_id": {"type": "string", "description": "知识库 space_id"},
                "node_token": {"type": "string", "description": "要重命名的节点 node_token"},
                "title": {"type": "string", "description": "新标题"},
            },
            "required": ["space_id", "node_token", "title"],
        },
    },
    {
        "name": "feishu_create_folder",
        "description": "在飞书云空间新建文件夹（drive）或在知识库新建目录节点（wiki）（高危写操作，需 HITL 确认）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["wiki", "drive"]},
                "name": {"type": "string", "description": "新文件夹或目录节点名称"},
                "space_id": {"type": "string", "description": "mode=wiki 时必填：知识库 space_id"},
                "parent_token": {"type": "string", "description": "父目录/父节点 token"},
            },
            "required": ["mode", "name"],
        },
    },
    {
        "name": "feishu_move_item",
        "description": "安全移动飞书知识库节点或云空间文件/文件夹，并强制将原父节点与目标父节点写入本地 JSONL 回滚日志（需 HITL 确认）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "plan_id": {"type": "string", "description": "本次整理计划 ID（用于归组 JSONL 回滚日志）"},
                "mode": {"type": "string", "enum": ["wiki", "drive"]},
                "item_token": {"type": "string", "description": "要移动的 node_token（wiki）或 file_token（drive）"},
                "orig_parent_token": {"type": "string", "description": "移动前的原父节点/文件夹 token（用于一键回滚）"},
                "target_parent_token": {"type": "string", "description": "目标父节点/文件夹 token"},
                "space_id": {"type": "string", "description": "mode=wiki 时必填：源知识库 space_id"},
                "target_space_id": {"type": "string", "description": "mode=wiki 时可选：跨空间移动的目标 space_id"},
                "item_type": {"type": "string", "default": "docx", "description": "mode=drive 时的文件类型（docx/folder/sheet/file 等）"},
            },
            "required": ["plan_id", "mode", "item_token", "orig_parent_token", "target_parent_token"],
        },
    },
    {
        "name": "feishu_rollback_moves",
        "description": "按本地 JSONL 事务日志逆序回滚指定 plan_id 下的所有飞书移动操作（高危写操作，需 HITL 确认）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "plan_id": {"type": "string", "description": "要回滚的整理计划 ID"},
            },
            "required": ["plan_id"],
        },
    },
]


def parse_feishu_ref(doc_url_or_token: str) -> tuple[str, str]:
    """Return (kind, token) where kind is 'wiki' or 'docx'."""
    raw = doc_url_or_token.strip()
    match = FEISHU_URL_RE.search(raw)
    if match:
        kind = "wiki" if match.group(1) == "wiki" else "docx"
        return kind, match.group(2)
    if raw.lower().startswith("wik"):
        return "wiki", raw
    return "docx", raw


def markdown_to_feishu_blocks(markdown_text: str) -> list[dict[str, Any]]:
    """Convert Markdown (headings, bullets, ordered lists, fenced code blocks, paragraphs) into Feishu docx Blocks."""
    blocks: list[dict[str, Any]] = []
    in_code_block = False
    code_lang = 1
    code_lines: list[str] = []

    def _flush_code() -> None:
        nonlocal code_lines
        content = "\n".join(code_lines)
        blocks.append(
            {
                "block_type": 14,
                "code": {
                    "elements": [{"text_run": {"content": content}}],
                    "style": {"language": code_lang},
                },
            }
        )
        code_lines = []

    for raw_line in markdown_text.splitlines():
        stripped = raw_line.strip()

        if stripped.startswith("```"):
            if not in_code_block:
                in_code_block = True
                lang_key = stripped[3:].strip().lower()
                code_lang = FEISHU_CODE_LANG_MAP.get(lang_key, 1)
                code_lines = []
            else:
                in_code_block = False
                _flush_code()
            continue

        if in_code_block:
            code_lines.append(raw_line)
            continue

        if not stripped or stripped == "---":
            continue
        if stripped.startswith("### "):
            blocks.append(
                {
                    "block_type": 5,
                    "heading3": {"elements": [{"text_run": {"content": stripped[4:].strip()}}]},
                }
            )
        elif stripped.startswith("## "):
            blocks.append(
                {
                    "block_type": 4,
                    "heading2": {"elements": [{"text_run": {"content": stripped[3:].strip()}}]},
                }
            )
        elif stripped.startswith("# "):
            blocks.append(
                {
                    "block_type": 3,
                    "heading1": {"elements": [{"text_run": {"content": stripped[2:].strip()}}]},
                }
            )
        elif stripped.startswith("- ") or stripped.startswith("* "):
            blocks.append(
                {
                    "block_type": 12,
                    "bullet": {"elements": [{"text_run": {"content": stripped[2:].strip()}}]},
                }
            )
        elif (m := ORDERED_LIST_RE.match(stripped)) is not None:
            blocks.append(
                {
                    "block_type": 13,
                    "ordered": {"elements": [{"text_run": {"content": m.group(1).strip()}}]},
                }
            )
        else:
            blocks.append(
                {
                    "block_type": 2,
                    "text": {"elements": [{"text_run": {"content": stripped}}]},
                }
            )

    if in_code_block and code_lines:
        _flush_code()

    return blocks


class FeishuAPIClient:
    """Minimal Feishu Open Platform REST client using stdlib urllib with polite rate-limiting."""

    def __init__(
        self,
        app_id: str | None = None,
        app_secret: str | None = None,
        user_access_token: str | None = None,
        base_url: str | None = None,
        min_interval_sec: float = 0.25,
        timeout: float = 30.0,
    ) -> None:
        self.app_id = app_id or os.environ.get("FEISHU_APP_ID", "")
        self.app_secret = app_secret or os.environ.get("FEISHU_APP_SECRET", "")
        self.user_access_token = user_access_token or os.environ.get("FEISHU_USER_ACCESS_TOKEN", "")
        self.base_url = (base_url or os.environ.get("FEISHU_API_BASE", "https://open.feishu.cn/open-apis")).rstrip("/")
        env_web_base = os.environ.get("FEISHU_WEB_BASE", "").strip()
        if env_web_base:
            self.web_base_url = env_web_base.rstrip("/")
        elif "larksuite.com" in self.base_url.lower():
            self.web_base_url = "https://www.larksuite.com"
        else:
            self.web_base_url = "https://feishu.cn"
        self.min_interval_sec = min_interval_sec
        self.timeout = timeout
        self._last_req_ts: float = 0.0
        self._tenant_token: str = ""
        self._tenant_expire_at: float = 0.0

    def _throttle(self) -> None:
        if self.min_interval_sec <= 0:
            return
        elapsed = time.monotonic() - self._last_req_ts
        if elapsed < self.min_interval_sec:
            time.sleep(self.min_interval_sec - elapsed)
        self._last_req_ts = time.monotonic()

    def _http_json(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        token: str | None = None,
        max_retries: int = 2,
    ) -> dict[str, Any]:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        active_token = token
        refreshed_once = False
        for attempt in range(max_retries + 1):
            self._throttle()
            headers = {"Content-Type": "application/json; charset=utf-8"}
            if active_token:
                headers["Authorization"] = f"Bearer {active_token}"
            req = urllib.request.Request(url=f"{self.base_url}{path}", data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    parsed = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")
                if exc.code in {429, 502, 503, 504} and attempt < max_retries:
                    time.sleep(0.5 * (2**attempt))
                    continue
                raise RuntimeError(f"Feishu HTTP {exc.code}: {detail}") from exc

            code = int(parsed.get("code") or 0)
            if code == 0:
                return parsed
            # Rate limit retry
            if code == 99991400 and attempt < max_retries:
                time.sleep(0.5 * (2**attempt))
                continue
            # Tenant access token expired/invalid: single forced refresh retry
            if (
                code in {99991661, 99991663, 99991668}
                and not refreshed_once
                and not self.user_access_token
                and active_token
                and active_token == self._tenant_token
                and self.app_id
                and self.app_secret
            ):
                refreshed_once = True
                self._tenant_token = ""
                self._tenant_expire_at = 0.0
                active_token = self.get_access_token()
                continue
            raise RuntimeError(f"Feishu API error {code}: {parsed.get('msg')}")
        raise RuntimeError(f"Feishu request exhausted retries: {method} {path}")

    def get_access_token(self) -> str:
        if self.user_access_token:
            return self.user_access_token
        if self._tenant_token and time.time() < self._tenant_expire_at - 60:
            return self._tenant_token
        if not self.app_id or not self.app_secret:
            raise ValueError(
                "Missing Feishu credentials: set FEISHU_APP_ID + FEISHU_APP_SECRET (or FEISHU_USER_ACCESS_TOKEN)."
            )
        resp = self._http_json(
            "POST",
            "/auth/v3/tenant_access_token/internal",
            body={"app_id": self.app_id, "app_secret": self.app_secret},
        )
        self._tenant_token = resp["tenant_access_token"]
        self._tenant_expire_at = time.time() + int(resp.get("expire", 7200))
        return self._tenant_token

    def resolve_document_id(self, doc_url_or_token: str) -> tuple[str, str]:
        kind, token = parse_feishu_ref(doc_url_or_token)
        if kind != "wiki":
            return token, token
        access_token = self.get_access_token()
        qs = urllib.parse.urlencode({"token": token})
        resp = self._http_json("GET", f"/wiki/v2/spaces/get_node?{qs}", token=access_token)
        node = (resp.get("data") or {}).get("node") or {}
        obj_type = node.get("obj_type", "")
        if obj_type and obj_type != "docx":
            raise ValueError(f"Wiki node is type '{obj_type}', only 'docx' is currently supported.")
        return str(node["obj_token"]), str(node.get("title") or token)

    def read_raw_content(self, doc_url_or_token: str) -> dict[str, Any]:
        doc_id, title_hint = self.resolve_document_id(doc_url_or_token)
        access_token = self.get_access_token()
        resp = self._http_json("GET", f"/docx/v1/documents/{doc_id}/raw_content", token=access_token)
        content = (resp.get("data") or {}).get("content", "")
        return {"document_id": doc_id, "title": title_hint, "content": content}

    def scan_wiki_tree(
        self,
        space_id: str,
        parent_node_token: str = "",
        max_depth: int = 4,
        include_preview: bool = False,
        max_preview_docs: int = 15,
    ) -> list[dict[str, Any]]:
        access_token = self.get_access_token()
        preview_budget = [max_preview_docs]

        def _walk(parent_tok: str, depth: int) -> list[dict[str, Any]]:
            if depth > max_depth:
                return []
            items: list[dict[str, Any]] = []
            page_token = ""
            while True:
                params: dict[str, str] = {"page_size": "50"}
                if parent_tok:
                    params["parent_node_token"] = parent_tok
                if page_token:
                    params["page_token"] = page_token
                qs = urllib.parse.urlencode(params)
                resp = self._http_json("GET", f"/wiki/v2/spaces/{space_id}/nodes?{qs}", token=access_token)
                data = resp.get("data") or {}
                for node in data.get("items") or []:
                    entry: dict[str, Any] = {
                        "node_token": node.get("node_token", ""),
                        "parent_node_token": node.get("parent_node_token", parent_tok),
                        "obj_token": node.get("obj_token", ""),
                        "obj_type": node.get("obj_type", ""),
                        "title": node.get("title", ""),
                        "has_child": bool(node.get("has_child", False)),
                    }
                    if include_preview and entry["obj_type"] == "docx" and preview_budget[0] > 0:
                        try:
                            raw = self._http_json(
                                "GET", f"/docx/v1/documents/{entry['obj_token']}/raw_content", token=access_token
                            )
                            entry["preview"] = ((raw.get("data") or {}).get("content") or "")[:300]
                            preview_budget[0] -= 1
                        except Exception as exc:
                            entry["preview_error"] = str(exc)
                    if entry["has_child"] and depth < max_depth:
                        entry["children"] = _walk(entry["node_token"], depth + 1)
                    items.append(entry)
                if not data.get("has_more"):
                    break
                page_token = str(data.get("page_token") or "")
                if not page_token:
                    break
            return items

        return _walk(parent_node_token, 1)

    def scan_drive_tree(
        self,
        folder_token: str,
        max_depth: int = 4,
        include_preview: bool = False,
        max_preview_docs: int = 15,
    ) -> list[dict[str, Any]]:
        access_token = self.get_access_token()
        preview_budget = [max_preview_docs]

        def _walk(curr_folder: str, depth: int) -> list[dict[str, Any]]:
            if depth > max_depth:
                return []
            items: list[dict[str, Any]] = []
            page_token = ""
            while True:
                params: dict[str, str] = {"folder_token": curr_folder, "page_size": "50"}
                if page_token:
                    params["page_token"] = page_token
                qs = urllib.parse.urlencode(params)
                resp = self._http_json("GET", f"/drive/v1/files?{qs}", token=access_token)
                data = resp.get("data") or {}
                for f in data.get("files") or []:
                    entry: dict[str, Any] = {
                        "token": f.get("token", ""),
                        "parent_token": curr_folder,
                        "name": f.get("name", ""),
                        "type": f.get("type", ""),
                        "url": f.get("url", ""),
                    }
                    if include_preview and entry["type"] == "docx" and preview_budget[0] > 0:
                        try:
                            raw = self._http_json(
                                "GET", f"/docx/v1/documents/{entry['token']}/raw_content", token=access_token
                            )
                            entry["preview"] = ((raw.get("data") or {}).get("content") or "")[:300]
                            preview_budget[0] -= 1
                        except Exception as exc:
                            entry["preview_error"] = str(exc)
                    if entry["type"] == "folder" and depth < max_depth:
                        entry["children"] = _walk(entry["token"], depth + 1)
                    items.append(entry)
                if not data.get("has_more"):
                    break
                page_token = str(data.get("next_page_token") or data.get("page_token") or "")
                if not page_token:
                    break
            return items

        return _walk(folder_token, 1)

    def create_folder(self, mode: str, name: str, parent_token: str = "", space_id: str = "") -> dict[str, Any]:
        access_token = self.get_access_token()
        if mode == "drive":
            if not parent_token:
                raise ValueError("parent_token (folder_token) is required when mode='drive'.")
            resp = self._http_json(
                "POST",
                "/drive/v1/files/create_folder",
                body={"name": name, "folder_token": parent_token},
                token=access_token,
            )
            data = resp.get("data") or {}
            return {"mode": "drive", "token": data.get("token", ""), "name": name, "url": data.get("url", "")}

        if mode == "wiki":
            if not space_id:
                raise ValueError("space_id is required when mode='wiki'.")
            body: dict[str, Any] = {"obj_type": "docx", "node_type": "origin", "title": name}
            if parent_token:
                body["parent_node_token"] = parent_token
            resp = self._http_json(
                "POST", f"/wiki/v2/spaces/{space_id}/nodes", body=body, token=access_token
            )
            node = (resp.get("data") or {}).get("node") or {}
            return {
                "mode": "wiki",
                "space_id": space_id,
                "node_token": node.get("node_token", ""),
                "obj_token": node.get("obj_token", ""),
                "title": name,
            }
        raise ValueError(f"Unsupported mode: {mode}")

    def move_item(
        self,
        mode: str,
        item_token: str,
        target_parent_token: str,
        space_id: str = "",
        target_space_id: str = "",
        item_type: str = "docx",
    ) -> dict[str, Any]:
        access_token = self.get_access_token()
        if mode == "wiki":
            if not space_id:
                raise ValueError("space_id is required when mode='wiki'.")
            body: dict[str, Any] = {}
            if target_parent_token:
                body["target_parent_token"] = target_parent_token
            if target_space_id:
                body["target_space_id"] = target_space_id
            resp = self._http_json(
                "POST",
                f"/wiki/v2/spaces/{space_id}/nodes/{item_token}/move",
                body=body,
                token=access_token,
            )
            return resp.get("data") or {}

        if mode == "drive":
            resp = self._http_json(
                "POST",
                f"/drive/v1/files/{item_token}/move",
                body={"type": item_type, "folder_token": target_parent_token},
                token=access_token,
            )
            return resp.get("data") or {}
        raise ValueError(f"Unsupported mode: {mode}")

    def _append_blocks_in_chunks(self, doc_id: str, blocks: list[dict[str, Any]], access_token: str) -> None:
        for i in range(0, len(blocks), 50):
            batch = blocks[i : i + 50]
            self._http_json(
                "POST",
                f"/docx/v1/documents/{doc_id}/blocks/{doc_id}/children",
                body={"children": batch, "index": -1},
                token=access_token,
            )

    def list_spaces(self, include_drive_root: bool = False, page_size: int = 20) -> dict[str, Any]:
        access_token = self.get_access_token()
        size = max(1, min(int(page_size), 50))
        resp = self._http_json("GET", f"/wiki/v2/spaces?page_size={size}", token=access_token)
        spaces = [
            {
                "space_id": s.get("space_id", ""),
                "name": s.get("name", ""),
                "description": s.get("description", ""),
                "visibility": s.get("visibility", ""),
            }
            for s in ((resp.get("data") or {}).get("items") or [])
        ]
        result: dict[str, Any] = {"wiki_spaces": spaces}
        if include_drive_root:
            dresp = self._http_json("GET", f"/drive/v1/files?page_size={size}", token=access_token)
            result["drive_root_files"] = [
                {
                    "token": f.get("token", ""),
                    "name": f.get("name", ""),
                    "type": f.get("type", ""),
                    "url": f.get("url", ""),
                }
                for f in ((dresp.get("data") or {}).get("files") or [])
            ]
        return result

    def search_docs(self, query: str, limit: int = 10) -> dict[str, Any]:
        access_token = self.get_access_token()
        count = max(1, min(int(limit), 20))
        resp = self._http_json(
            "POST",
            "/suite/docs-api/search/object",
            body={"search_key": query, "count": count, "offset": 0},
            token=access_token,
        )
        items = [
            {
                "title": d.get("title", ""),
                "docs_token": d.get("docs_token", ""),
                "docs_type": d.get("docs_type", ""),
                "url": d.get("url", ""),
            }
            for d in ((resp.get("data") or {}).get("docs_entities") or [])
        ]
        return {"query": query, "count": len(items), "results": items}

    def create_doc(self, title: str, markdown_content: str, folder_token: str = "") -> dict[str, Any]:
        access_token = self.get_access_token()
        body: dict[str, Any] = {"title": title}
        if folder_token:
            body["folder_token"] = folder_token
        created = self._http_json("POST", "/docx/v1/documents", body=body, token=access_token)
        doc = (created.get("data") or {}).get("document") or {}
        doc_id = str(doc["document_id"])

        doc_url = f"{self.web_base_url}/docx/{doc_id}"
        blocks = markdown_to_feishu_blocks(markdown_content)
        try:
            self._append_blocks_in_chunks(doc_id, blocks, access_token)
        except Exception as exc:
            raise RuntimeError(
                f"Document created (document_id={doc_id}, url={doc_url}) but appending blocks failed: {exc}"
            ) from exc

        return {
            "status": "created",
            "document_id": doc_id,
            "title": title,
            "blocks_written": len(blocks),
            "url": doc_url,
        }

    def append_doc(self, doc_url_or_token: str, markdown_content: str) -> dict[str, Any]:
        access_token = self.get_access_token()
        doc_id, _ = self.resolve_document_id(doc_url_or_token)
        blocks = markdown_to_feishu_blocks(markdown_content)
        self._append_blocks_in_chunks(doc_id, blocks, access_token)
        return {
            "status": "appended",
            "document_id": doc_id,
            "blocks_written": len(blocks),
            "url": f"{self.web_base_url}/docx/{doc_id}",
        }

    def rename_wiki_node(self, space_id: str, node_token: str, title: str) -> dict[str, Any]:
        access_token = self.get_access_token()
        self._http_json(
            "POST",
            f"/wiki/v2/spaces/{space_id}/nodes/{node_token}/update_title",
            body={"title": title},
            token=access_token,
        )
        return {"status": "renamed", "space_id": space_id, "node_token": node_token, "title": title}


def _ops_log_path(state_dir: Path, plan_id: str) -> Path:
    safe_plan = re.sub(r"[^a-zA-Z0-9._-]+", "_", plan_id.strip())
    if not safe_plan:
        raise ValueError("Invalid plan_id")
    log_dir = state_dir / "feishu_ops"
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / f"{safe_plan}.jsonl"


def _append_ops_record(log_file: Path, record: dict[str, Any]) -> None:
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def handle_tool_call(
    client: FeishuAPIClient,
    vault_dir: Path | None,
    state_dir: Path,
    name: str,
    args: dict[str, Any],
) -> tuple[str, bool]:
    try:
        if name == "feishu_read_doc":
            ref = str(args.get("doc_url_or_token", "")).strip()
            if not ref:
                return "Missing required parameter: doc_url_or_token", True
            return json.dumps(client.read_raw_content(ref), ensure_ascii=False, indent=2), False

        if name == "feishu_scan_tree":
            mode = str(args.get("mode", "")).strip()
            max_depth = int(args.get("max_depth", 4))
            include_preview = bool(args.get("include_preview", False))
            max_preview = int(args.get("max_preview_docs", 15))
            if mode == "wiki":
                space_id = str(args.get("space_id", "")).strip()
                if not space_id:
                    return "Missing required parameter: space_id for mode='wiki'", True
                tree = client.scan_wiki_tree(
                    space_id=space_id,
                    parent_node_token=str(args.get("parent_token", "")).strip(),
                    max_depth=max_depth,
                    include_preview=include_preview,
                    max_preview_docs=max_preview,
                )
            elif mode == "drive":
                parent = str(args.get("parent_token", "")).strip()
                if not parent:
                    return "Missing required parameter: parent_token (folder_token) for mode='drive'", True
                tree = client.scan_drive_tree(
                    folder_token=parent,
                    max_depth=max_depth,
                    include_preview=include_preview,
                    max_preview_docs=max_preview,
                )
            else:
                return f"Invalid mode: {mode} (expected 'wiki' or 'drive')", True
            return json.dumps({"mode": mode, "nodes": tree}, ensure_ascii=False, indent=2), False

        if name == "feishu_sync_to_vault":
            if vault_dir is None:
                return "Vault directory not configured for feishu_sync_to_vault.", True
            ref = str(args.get("doc_url_or_token", "")).strip()
            if not ref:
                return "Missing required parameter: doc_url_or_token", True
            data = client.read_raw_content(ref)
            raw_name = str(args.get("filename") or data["title"] or data["document_id"]).strip()
            safe_name = re.sub(r"[^\w\u4e00-\u9fff.-]+", "_", Path(raw_name).name)
            if not safe_name.endswith(".md"):
                safe_name += ".md"
            out_dir = (vault_dir.resolve() / "imports" / "feishu").resolve()
            out_dir.mkdir(parents=True, exist_ok=True)
            target = (out_dir / safe_name).resolve()
            if not target.is_relative_to(out_dir):
                raise PermissionError(f"Filename escaped imports/feishu/: {raw_name}")
            safe_title = json.dumps(str(data["title"]), ensure_ascii=False)
            md_body = (
                f"---\n"
                f"title: {safe_title}\n"
                f"domain: feishu\n"
                f"status: raw\n"
                f"source_feishu_id: {data['document_id']}\n"
                f"---\n\n"
                f"{data['content']}\n"
            )
            target.write_text(md_body, encoding="utf-8")
            return json.dumps(
                {
                    "status": "synced",
                    "rel_path": target.relative_to(vault_dir.resolve()).as_posix(),
                    "document_id": data["document_id"],
                },
                ensure_ascii=False,
            ), False

        if name == "feishu_list_spaces":
            res = client.list_spaces(
                include_drive_root=bool(args.get("include_drive_root", False)),
                page_size=int(args.get("page_size", 20)),
            )
            return json.dumps(res, ensure_ascii=False, indent=2), False

        if name == "feishu_search_docs":
            query = str(args.get("query", "")).strip()
            if not query:
                return "Missing required parameter: query", True
            res = client.search_docs(query=query, limit=int(args.get("limit", 10)))
            return json.dumps(res, ensure_ascii=False, indent=2), False

        if name == "feishu_append_doc":
            ref = str(args.get("doc_url_or_token", "")).strip()
            content = str(args.get("markdown_content", ""))
            if not ref or not content:
                return "Missing required parameters: doc_url_or_token and markdown_content", True
            return json.dumps(client.append_doc(ref, content), ensure_ascii=False, indent=2), False

        if name == "feishu_rename_item":
            space_id = str(args.get("space_id", "")).strip()
            node_token = str(args.get("node_token", "")).strip()
            new_title = str(args.get("title", "")).strip()
            if not all([space_id, node_token, new_title]):
                return "Missing required parameters: space_id, node_token, and title", True
            return json.dumps(client.rename_wiki_node(space_id, node_token, new_title), ensure_ascii=False, indent=2), False

        if name == "feishu_create_doc":
            title = str(args.get("title", "")).strip()
            content = str(args.get("markdown_content", ""))
            folder = str(args.get("folder_token", "")).strip()
            if not title or not content:
                return "Missing required parameters: title and markdown_content", True
            return json.dumps(client.create_doc(title, content, folder), ensure_ascii=False, indent=2), False

        if name == "feishu_create_folder":
            mode = str(args.get("mode", "")).strip()
            folder_name = str(args.get("name", "")).strip()
            if not mode or not folder_name:
                return "Missing required parameters: mode and name", True
            res = client.create_folder(
                mode=mode,
                name=folder_name,
                parent_token=str(args.get("parent_token", "")).strip(),
                space_id=str(args.get("space_id", "")).strip(),
            )
            return json.dumps(res, ensure_ascii=False, indent=2), False

        if name == "feishu_move_item":
            plan_id = str(args.get("plan_id", "")).strip()
            mode = str(args.get("mode", "")).strip()
            item_token = str(args.get("item_token", "")).strip()
            orig_parent = str(args.get("orig_parent_token", "")).strip()
            target_parent = str(args.get("target_parent_token", "")).strip()
            space_id = str(args.get("space_id", "")).strip()
            target_space_id = str(args.get("target_space_id", "")).strip()
            item_type = str(args.get("item_type", "docx")).strip()
            if not all([plan_id, mode, item_token]) or (mode == "drive" and not all([orig_parent, target_parent])):
                return "Missing required move parameters.", True

            api_res = client.move_item(
                mode=mode,
                item_token=item_token,
                target_parent_token=target_parent,
                space_id=space_id,
                target_space_id=target_space_id,
                item_type=item_type,
            )
            log_file = _ops_log_path(state_dir, plan_id)
            op_record = {
                "op_id": uuid.uuid4().hex[:8],
                "ts": datetime.now(timezone.utc).isoformat(),
                "action": "move",
                "mode": mode,
                "item_token": item_token,
                "item_type": item_type,
                "space_id": space_id,
                "target_space_id": target_space_id or space_id,
                "orig_parent_token": orig_parent,
                "target_parent_token": target_parent,
            }
            _append_ops_record(log_file, op_record)
            return json.dumps(
                {"status": "moved", "op_id": op_record["op_id"], "rollback_log": str(log_file), "api_result": api_res},
                ensure_ascii=False,
                indent=2,
            ), False

        if name == "feishu_rollback_moves":
            plan_id = str(args.get("plan_id", "")).strip()
            if not plan_id:
                return "Missing required parameter: plan_id", True
            log_file = _ops_log_path(state_dir, plan_id)
            if not log_file.is_file():
                return f"Rollback log not found for plan_id='{plan_id}'", True

            records = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
            rolled_back_ids = {r.get("reverted_op_id") for r in records if r.get("action") == "rollback"}
            pending_moves = [
                r for r in records if r.get("action") == "move" and r.get("op_id") not in rolled_back_ids
            ]

            reverted: list[dict[str, Any]] = []
            failed: list[dict[str, Any]] = []
            # Replay strictly in reverse order; capture per-item errors for partial-rollback visibility
            for op in reversed(pending_moves):
                try:
                    client.move_item(
                        mode=op["mode"],
                        item_token=op["item_token"],
                        target_parent_token=op["orig_parent_token"],
                        space_id=op.get("target_space_id") or op.get("space_id", ""),
                        target_space_id=op.get("space_id", ""),
                        item_type=op.get("item_type", "docx"),
                    )
                    rb_rec = {
                        "op_id": uuid.uuid4().hex[:8],
                        "ts": datetime.now(timezone.utc).isoformat(),
                        "action": "rollback",
                        "reverted_op_id": op["op_id"],
                        "item_token": op["item_token"],
                        "restored_parent_token": op["orig_parent_token"],
                    }
                    _append_ops_record(log_file, rb_rec)
                    reverted.append(rb_rec)
                except Exception as exc:
                    failed.append(
                        {
                            "op_id": op["op_id"],
                            "item_token": op["item_token"],
                            "target_parent_token": op["orig_parent_token"],
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )

            status = "partial_rollback" if failed else "rolled_back"
            return json.dumps(
                {
                    "status": status,
                    "plan_id": plan_id,
                    "reverted_count": len(reverted),
                    "failed_count": len(failed),
                    "reverted": reverted,
                    "failed": failed,
                },
                ensure_ascii=False,
                indent=2,
            ), bool(failed)

        return f"Unknown tool: {name}", True
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}", True


def send_json(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def serve_stdio(vault_dir: Path | None, state_dir: Path) -> None:
    from pkm_agent._packaging import configure_utf8_stdio

    configure_utf8_stdio()
    client = FeishuAPIClient()
    print("[feishu-server] Ready on stdio", file=sys.stderr, flush=True)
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
            text, is_error = handle_tool_call(
                client=client,
                vault_dir=vault_dir,
                state_dir=state_dir,
                name=params.get("name", ""),
                args=params.get("arguments") or {},
            )
            send_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": text}], "isError": is_error},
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
    parser = argparse.ArgumentParser(description="Feishu/Lark Cloud Docs & Organization MCP stdio Server")
    parser.add_argument("--vault", default=None, help="Optional local vault root for feishu_sync_to_vault")
    parser.add_argument("--state-dir", default=".agent_state", help="Directory for JSONL rollback logs")
    args = parser.parse_args()
    serve_stdio(Path(args.vault) if args.vault else None, Path(args.state_dir))


if __name__ == "__main__":
    main()
