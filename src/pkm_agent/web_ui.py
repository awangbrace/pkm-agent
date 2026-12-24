"""Zero-dependency local Web UI + Settings API + SSE + Feishu Bot (Long-Connection / Webhook) server.

Run:
    pkm-agent-web --vault /path/to/wiz-md-mirror --host 127.0.0.1 --port 8765
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import contextvars
from email.parser import BytesParser
from email.policy import default as email_policy
from dataclasses import dataclass, field
from datetime import datetime
import hmac
from http import HTTPStatus
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import sys
from typing import Any
import urllib.parse
import uuid
import webbrowser

from pkm_agent._packaging import mcp_server_command
from pkm_agent.cli import SYSTEM_PROMPT
from pkm_agent.feishu_bot import FeishuBotBridge, FeishuLongConnectionRunner, build_hitl_approval_card
from pkm_agent.feishu_setup import get_permissions_json, is_lark_oapi_installed, verify_feishu_credentials
from pkm_agent.llm.client import (
    PROVIDER_PRESETS,
    create_llm_client,
    fetch_provider_models,
    list_provider_presets,
    normalize_provider_name,
)
from pkm_agent.memory import VALID_MEMORY_CATEGORIES, MemoryStore
from pkm_agent.models import AgentConfig, ToolCall
from pkm_agent.runtime.context import ContextManager
from pkm_agent.runtime.guardrails import ApprovalDecision, HITLInterceptor, RiskLevel
from pkm_agent.runtime.engine import create_engine, list_engines
from pkm_agent.runtime.session import SessionTree
from pkm_agent.runtime.skills import PromptTemplateLoader, SkillLoader, default_repo_dir
from pkm_agent.mcp_server.exporter import SUPPORTED_EXPORT_FORMATS
from pkm_agent.mcp_server.indexer import _db_total_size_bytes
from pkm_agent.mcp_server.parser import SUPPORTED_EXTENSIONS
from pkm_agent.tools.mcp_client import MCPClientManager

MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB
_MAX_HEADERS = 100
_MAX_HEADER_LINE_BYTES = 8192


class _BadRequestError(Exception):
    """Raised when an HTTP request payload violates validation rules."""


def _parse_json_object(raw_body: bytes) -> dict[str, Any]:
    parsed = json.loads(raw_body.decode("utf-8") or "{}")
    if not isinstance(parsed, dict):
        raise _BadRequestError("Request body must be a JSON object")
    return parsed


SECRET_FIELDS = {
    "api_key",
    "feishu_app_secret",
    "feishu_user_access_token",
    "feishu_verification_token",
}


def _mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}...{value[-4:]}"


class WebConfigStore:
    """Persists LLM & Feishu settings in <state_dir>/web_config.json (chmod 600)."""

    def __init__(self, state_dir: Path) -> None:
        self.config_file = state_dir / "web_config.json"
        self._data: dict[str, Any] = self._load_initial()

    def _load_initial(self) -> dict[str, Any]:
        if os.environ.get("DEEPSEEK_API_KEY"):
            default_provider, env_key, default_model, default_base = (
                "deepseek", os.environ["DEEPSEEK_API_KEY"], "deepseek-flash", os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
            )
        elif os.environ.get("OPENCODE_API_KEY"):
            default_provider, env_key, default_model, default_base = (
                "opencode-go", os.environ["OPENCODE_API_KEY"], "kimi-k3", os.environ.get("OPENCODE_BASE_URL", "https://opencode.ai/inference/go/v1")
            )
        elif os.environ.get("GEMINI_API_KEY"):
            default_provider, env_key, default_model, default_base = (
                "gemini", os.environ["GEMINI_API_KEY"], "gemini-2.5-flash", os.environ.get("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai")
            )
        elif os.environ.get("OPENAI_API_KEY"):
            default_provider, env_key, default_model, default_base = (
                "custom", os.environ["OPENAI_API_KEY"], "gpt-4o-mini", os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
            )
        else:
            default_provider, env_key, default_model, default_base = "demo", "", "deepseek-flash", ""
        defaults: dict[str, Any] = {
            "provider": default_provider,
            "model": default_model,
            "api_key": env_key,
            "base_url": default_base,
            "thinking": True,
            "auto_approve_low_write": False,
            "feishu_enabled": bool(os.environ.get("FEISHU_APP_ID") or os.environ.get("FEISHU_USER_ACCESS_TOKEN")),
            "feishu_app_id": os.environ.get("FEISHU_APP_ID", ""),
            "feishu_app_secret": os.environ.get("FEISHU_APP_SECRET", ""),
            "feishu_user_access_token": os.environ.get("FEISHU_USER_ACCESS_TOKEN", ""),
            "feishu_bot_enabled": bool(os.environ.get("FEISHU_APP_ID") and os.environ.get("FEISHU_APP_SECRET")),
            "feishu_bot_mode": "long_connection",
            "feishu_verification_token": os.environ.get("FEISHU_VERIFICATION_TOKEN", ""),
            "vault_dir": "",
            "source_files": [],
        }
        if self.config_file.is_file():
            try:
                saved = json.loads(self.config_file.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    defaults.update(saved)
            except (json.JSONDecodeError, OSError):
                pass
        return defaults

    def get_raw(self) -> dict[str, Any]:
        return dict(self._data)

    def get_public(self) -> dict[str, Any]:
        public = dict(self._data)
        for key in SECRET_FIELDS:
            raw = str(public.get(key) or "")
            public[f"{key}_set"] = bool(raw)
            public[key] = _mask_secret(raw)
        return public

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        for key, val in patch.items():
            if key not in self._data:
                continue
            if key in SECRET_FIELDS:
                sval = str(val or "").strip()
                if sval == "__CLEAR__":
                    self._data[key] = ""
                elif sval and sval != _mask_secret(str(self._data.get(key) or "")):
                    self._data[key] = sval
            elif isinstance(self._data[key], bool):
                self._data[key] = bool(val)
            elif isinstance(self._data[key], list):
                if isinstance(val, list):
                    self._data[key] = [str(x).strip() for x in val if str(x).strip()]
                else:
                    self._data[key] = [ln.strip() for ln in str(val or "").splitlines() if ln.strip()]
            else:
                self._data[key] = str(val or "").strip()

        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        raw_json = json.dumps(self._data, ensure_ascii=False, indent=2).encode("utf-8")
        tmp_file = self.config_file.parent / f".{self.config_file.name}.{uuid.uuid4().hex}.tmp"
        fd = os.open(str(tmp_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw_json)
            os.replace(tmp_file, self.config_file)
        except Exception:
            try:
                tmp_file.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        try:
            os.chmod(self.config_file, 0o600)
        except OSError:
            pass
        return self.get_public()


@dataclass
class PendingApproval:
    approval_id: str
    session_id: str
    tool_name: str
    risk: RiskLevel
    preview: str
    created_at: str
    future: asyncio.Future[ApprovalDecision] = field(repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "session_id": self.session_id,
            "tool_name": self.tool_name,
            "risk": self.risk.value,
            "preview": self.preview,
            "created_at": self.created_at,
        }


class WebApprovalHandler:
    """Async HITL handler that suspends on an asyncio.Future until approved via Web UI or Feishu chat."""

    def __init__(self, on_event: Any, session_id_getter: Any) -> None:
        self._on_event = on_event
        self._session_id_getter = session_id_getter
        self._loop: asyncio.AbstractEventLoop | None = None
        self.pending: dict[str, PendingApproval] = {}

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    async def request_approval(self, call: ToolCall, risk: RiskLevel, preview: str) -> ApprovalDecision:
        loop = asyncio.get_running_loop()
        self._loop = loop
        approval_id = uuid.uuid4().hex[:8]
        fut: asyncio.Future[ApprovalDecision] = loop.create_future()
        item = PendingApproval(
            approval_id=approval_id,
            session_id=self._session_id_getter(),
            tool_name=call.name,
            risk=risk,
            preview=preview,
            created_at=datetime.now().strftime("%H:%M:%S"),
            future=fut,
        )
        self.pending[approval_id] = item
        await self._on_event("hitl_pending", item.to_dict())
        try:
            return await fut
        finally:
            self.pending.pop(approval_id, None)

    async def _resolve_on_loop(self, approval_id: str, approved: bool, feedback: str = "") -> bool:
        item = self.pending.get(approval_id)
        if item is None or item.future.done():
            return False
        item.future.set_result(ApprovalDecision(approved=approved, feedback=feedback))
        task = asyncio.create_task(
            self._on_event(
                "hitl_resolved",
                {"approval_id": approval_id, "approved": approved, "feedback": feedback},
            )
        )
        task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        return True

    def resolve(self, approval_id: str, approved: bool, feedback: str = "") -> bool:
        running_loop: asyncio.AbstractEventLoop | None
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if self._loop is not None and self._loop.is_running() and running_loop is not self._loop:
            fut = asyncio.run_coroutine_threadsafe(
                self._resolve_on_loop(approval_id, approved, feedback),
                self._loop,
            )
            return bool(fut.result(timeout=5.0))

        item = self.pending.get(approval_id)
        if item is None or item.future.done():
            return False
        item.future.set_result(ApprovalDecision(approved=approved, feedback=feedback))
        if running_loop is not None:
            task = running_loop.create_task(
                self._on_event(
                    "hitl_resolved",
                    {"approval_id": approval_id, "approved": approved, "feedback": feedback},
                )
            )
            task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        return True

    def list_pending(self) -> list[dict[str, Any]]:
        return [item.to_dict() for item in self.pending.values()]


class PKMWebApp:
    """Self-contained asyncio HTTP + SSE + Feishu Bot (Long-Connection & Webhook) server."""

    def __init__(
        self,
        vault_dir: Path | None = None,
        state_dir: Path = Path(".agent_state"),
        host: str = "127.0.0.1",
        port: int = 8765,
        feishu_reply_fn: Any = None,
        feishu_download_file_fn: Any = None,
        feishu_send_file_fn: Any = None,
        feishu_send_card_fn: Any = None,
        source_files: list[Path] | None = None,
        auth_token: str = "",
    ) -> None:
        self.auth_token: str = auth_token.strip()
        self.vault_dir: Path | None = vault_dir.resolve() if vault_dir is not None else None
        self.source_files: list[Path] = [Path(f).resolve() for f in (source_files or [])]
        self._uploaded_files: list[Path] = []
        self.state_dir = state_dir.resolve()
        self.host = host
        self.port = port
        self.config_store = WebConfigStore(self.state_dir)
        self.mcp = MCPClientManager()
        self._sse_queues: set[asyncio.Queue[tuple[str, dict[str, Any]]]] = set()
        self._session_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
            "pkm_current_session_id", default="default"
        )
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._sync_lock = asyncio.Lock()
        self.approval_handler = WebApprovalHandler(
            on_event=self._emit_event,
            session_id_getter=lambda: self._session_id_var.get(),
        )
        self.feishu_bot = FeishuBotBridge(
            run_agent_fn=self._run_session_query,
            resolve_approval_fn=self.approval_handler.resolve,
            status_fn=self._format_bot_status,
            reset_session_fn=self._reset_session,
            get_config_fn=self.config_store.get_raw,
            reply_fn=feishu_reply_fn,
            save_file_fn=self._save_uploaded_files,
            download_file_fn=feishu_download_file_fn,
            send_file_fn=feishu_send_file_fn,
            send_card_fn=feishu_send_card_fn,
            exports_snapshot_fn=self._snapshot_exports,
        )
        self.feishu_ws: FeishuLongConnectionRunner | None = None
        self.skill_loader = SkillLoader(default_repo_dir('skills'))
        self.prompt_loader = PromptTemplateLoader(default_repo_dir('prompts'))
        self._server: asyncio.AbstractServer | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def _effective_vault_dir(self) -> Path | None:
        cfg_vault = str(self.config_store.get_raw().get("vault_dir") or "").strip()
        if cfg_vault:
            cand = Path(cfg_vault).expanduser().resolve()
            if cand.is_dir():
                return cand
        return self.vault_dir

    def _effective_source_files(self) -> list[Path]:
        cfg_files = self.config_store.get_raw().get("source_files") or []
        uploads_root = self._effective_workspace_dir() / "uploads"
        disk_uploads = (
            sorted(
                f.resolve()
                for f in uploads_root.rglob("*")
                if f.is_file() and f.suffix.lower() in SUPPORTED_EXTENSIONS
            )
            if uploads_root.is_dir()
            else []
        )
        merged: list[Path] = []
        seen: set[Path] = set()
        for fp in [
            *self.source_files,
            *self._uploaded_files,
            *disk_uploads,
            *(Path(str(x)).expanduser().resolve() for x in cfg_files if str(x).strip()),
        ]:
            if fp.is_file() and fp not in seen:
                seen.add(fp)
                merged.append(fp)
        return merged

    def _list_uploaded_files(self) -> list[dict[str, Any]]:
        uploads_root = self._effective_workspace_dir() / "uploads"
        if not uploads_root.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for fp in sorted(uploads_root.rglob("*"), key=lambda x: x.stat().st_mtime, reverse=True):
            if not fp.is_file() or fp.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            rel_upload = fp.relative_to(uploads_root).as_posix()
            items.append(
                {
                    "id": rel_upload,
                    "filename": fp.name,
                    "format": fp.suffix.lower().lstrip("."),
                    "bytes": fp.stat().st_size,
                    "path": str(fp.resolve()),
                }
            )
        return items

    def _list_exported_files(self) -> list[dict[str, Any]]:
        exports_root = self._effective_workspace_dir() / "exports"
        if not exports_root.is_dir():
            return []
        allowed = {f".{ext}" for ext in SUPPORTED_EXPORT_FORMATS}
        items: list[dict[str, Any]] = []
        for fp in sorted(exports_root.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if not fp.is_file() or fp.suffix.lower() not in allowed:
                continue
            st = fp.stat()
            items.append(
                {
                    "filename": fp.name,
                    "format": fp.suffix.lower().lstrip("."),
                    "bytes": st.st_size,
                    "updated": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                    "download_url": "/api/exports/download/" + urllib.parse.quote(fp.name),
                }
            )
        return items

    def _snapshot_exports(self) -> dict[Path, float]:
        exports_root = self._effective_workspace_dir() / "exports"
        if not exports_root.is_dir():
            return {}
        allowed = {f".{ext}" for ext in SUPPORTED_EXPORT_FORMATS}
        return {
            fp.resolve(): fp.stat().st_mtime
            for fp in exports_root.iterdir()
            if fp.is_file() and fp.suffix.lower() in allowed
        }

    @staticmethod
    def _export_mime_type(suffix: str) -> str:
        return {
            ".md": "text/markdown; charset=utf-8",
            ".html": "text/html; charset=utf-8",
            ".pdf": "application/pdf",
            ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        }.get(suffix.lower(), "application/octet-stream")

    @staticmethod
    def _parse_multipart_files(content_type: str, raw_body: bytes) -> tuple[str, list[tuple[str, bytes]]]:
        """Zero-dependency multipart/form-data parser using stdlib email.parser."""
        header_bytes = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1")
        msg = BytesParser(policy=email_policy).parsebytes(header_bytes + raw_body)
        session_id = "default"
        files: list[tuple[str, bytes]] = []
        if msg.is_multipart():
            for part in msg.iter_parts():
                name = part.get_param("name", header="content-disposition") or ""
                filename = part.get_filename()
                payload = part.get_payload(decode=True) or b""
                if filename:
                    files.append((filename, payload))
                elif name == "session_id":
                    session_id = payload.decode("utf-8", errors="replace").strip() or "default"
        return session_id, files

    async def _save_uploaded_files(
        self, session_id: str, file_blobs: list[tuple[str, bytes]]
    ) -> tuple[list[dict[str, Any]], list[str]]:
        safe_sid = re.sub(r"[^a-zA-Z0-9._-]+", "_", session_id.strip()) or "default"
        uploads_dir = (self._effective_workspace_dir() / "uploads" / safe_sid).resolve()
        uploads_dir.mkdir(parents=True, exist_ok=True)

        saved: list[dict[str, Any]] = []
        rejected: list[str] = []
        for raw_name, blob in file_blobs:
            clean_name = Path(raw_name.replace("\\", "/")).name.strip()
            clean_name = re.sub(r'[\x00-\x1f<>:"/\\|?*]+', "_", clean_name)
            suffix = Path(clean_name).suffix.lower()
            if not clean_name or suffix not in SUPPORTED_EXTENSIONS:
                rejected.append(f"{raw_name}: 不支持的格式（仅支持 {', '.join(sorted(SUPPORTED_EXTENSIONS))}）")
                continue
            target = (uploads_dir / clean_name).resolve()
            if not target.is_relative_to(uploads_dir):
                rejected.append(f"{raw_name}: 非法文件名")
                continue
            target.write_bytes(blob)
            if target not in self._uploaded_files:
                self._uploaded_files.append(target)
            saved.append(
                {
                    "id": target.relative_to(self._effective_workspace_dir() / "uploads").as_posix(),
                    "filename": clean_name,
                    "format": suffix.lstrip("."),
                    "bytes": len(blob),
                    "path": str(target),
                }
            )

        if saved:
            await self._emit_event("files_uploaded", {"session_id": safe_sid, "uploaded": saved})
        return saved, rejected

    def _effective_workspace_dir(self) -> Path:
        v = self._effective_vault_dir()
        ws = v if v is not None else (self.state_dir / "workspace").resolve()
        ws.mkdir(parents=True, exist_ok=True)
        return ws

    def _knowledge_db_path(self) -> Path:
        return (self.state_dir / "knowledge.db").resolve()

    def _open_memory_store(self) -> MemoryStore:
        return MemoryStore(
            db_path=self._knowledge_db_path(),
            mirror_path=self._effective_workspace_dir() / "memory" / "MEMORY.md",
        )

    def _get_knowledge_stats(self) -> dict[str, Any]:
        db_file = self._knowledge_db_path()
        mirror_path = str(self._effective_workspace_dir() / "memory" / "MEMORY.md")
        doc_stats: dict[str, Any] = {
            "total_documents": 0,
            "by_format": {},
            "by_domain": {},
            "by_status": {},
            "by_source": {},
            "duplicate_groups": 0,
            "db_path": str(db_file),
            "db_size_bytes": _db_total_size_bytes(str(db_file)),
        }
        mem_stats: dict[str, Any] = {
            "total_memories": 0,
            "by_category": {},
            "mirror_path": mirror_path,
        }
        if not db_file.is_file():
            return {**doc_stats, "memory": mem_stats}

        conn: sqlite3.Connection | None = None
        try:
            ro_uri = f"{db_file.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(ro_uri, uri=True)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000;")

            has_notes = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='notes_meta'"
            ).fetchone()
            if has_notes:
                total_row = conn.execute("SELECT COUNT(*) AS cnt FROM notes_meta").fetchone()
                doc_stats["total_documents"] = int(total_row["cnt"]) if total_row else 0
                for key, col in (
                    ("by_format", "format"),
                    ("by_domain", "domain"),
                    ("by_status", "status"),
                    ("by_source", "source_type"),
                ):
                    try:
                        rows = conn.execute(
                            f"SELECT {col} AS k, COUNT(*) AS cnt FROM notes_meta "
                            f"GROUP BY {col} ORDER BY cnt DESC, k ASC"
                        ).fetchall()
                        doc_stats[key] = {str(r["k"]): int(r["cnt"]) for r in rows}
                    except sqlite3.OperationalError:
                        pass
                try:
                    dup_row = conn.execute(
                        "SELECT COUNT(*) AS cnt FROM ("
                        "  SELECT content_hash FROM notes_meta WHERE content_hash != '' "
                        "  GROUP BY content_hash HAVING COUNT(*) > 1"
                        ")"
                    ).fetchone()
                    doc_stats["duplicate_groups"] = int(dup_row["cnt"]) if dup_row else 0
                except sqlite3.OperationalError:
                    pass

            has_mem = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
            ).fetchone()
            if has_mem:
                mt_row = conn.execute("SELECT COUNT(*) AS cnt FROM memories").fetchone()
                mem_stats["total_memories"] = int(mt_row["cnt"]) if mt_row else 0
                by_cat: dict[str, int] = {}
                for row in conn.execute(
                    "SELECT category, COUNT(*) AS cnt FROM memories GROUP BY category ORDER BY cnt DESC, category ASC"
                ).fetchall():
                    by_cat[str(row["category"])] = int(row["cnt"])
                mem_stats["by_category"] = by_cat
        except sqlite3.Error as exc:
            doc_stats["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        return {**doc_stats, "memory": mem_stats}

    async def _sync_pkm_server(self) -> None:
        async with self._sync_lock:
            ws = self._effective_workspace_dir()
            vault = self._effective_vault_dir()
            files = self._effective_source_files()
            db_path = self._knowledge_db_path()
            pkm_args = [
                "--workspace",
                str(ws),
                "--db",
                str(db_path),
            ]
            if vault is not None:
                pkm_args.extend(["--vault", str(vault)])
            if files:
                pkm_args.append("--files")
                pkm_args.extend(str(f) for f in files)
            cmd, cmd_env = mcp_server_command("pkm", pkm_args)
            await self.mcp.connect_server(name="pkm", command=cmd, env=cmd_env)

    async def startup(self) -> None:
        loop = asyncio.get_running_loop()
        self.approval_handler.set_loop(loop)
        self.feishu_ws = FeishuLongConnectionRunner(
            bridge=self.feishu_bot,
            main_loop=loop,
        )
        await self._sync_pkm_server()
        await self._sync_feishu_services()

    async def shutdown(self) -> None:
        if self.feishu_ws is not None:
            self.feishu_ws.stop()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        for task in list(self._bg_tasks):
            task.cancel()
        await self.mcp.close_all()

    async def _sync_feishu_services(self) -> None:
        cfg = self.config_store.get_raw()
        if cfg.get("feishu_enabled"):
            feishu_cmd, base_env = mcp_server_command(
                "feishu",
                [
                    "--vault",
                    str(self._effective_workspace_dir()),
                    "--state-dir",
                    str(self.state_dir),
                ],
            )
            feishu_env = {
                **base_env,
                "FEISHU_APP_ID": cfg.get("feishu_app_id", ""),
                "FEISHU_APP_SECRET": cfg.get("feishu_app_secret", ""),
                "FEISHU_USER_ACCESS_TOKEN": cfg.get("feishu_user_access_token", ""),
            }
            await self.mcp.connect_server(
                name="feishu",
                command=feishu_cmd,
                env=feishu_env,
            )
        else:
            await self.mcp.disconnect_server("feishu")

        if self.feishu_ws is not None:
            if cfg.get("feishu_bot_enabled") and cfg.get("feishu_bot_mode", "long_connection") == "long_connection":
                self.feishu_ws.start(
                    app_id=str(cfg.get("feishu_app_id") or ""),
                    app_secret=str(cfg.get("feishu_app_secret") or ""),
                )
            else:
                self.feishu_ws.stop()

    def _feishu_ws_info(self) -> dict[str, str]:
        if self.feishu_ws is None:
            return {"status": "stopped", "detail": ""}
        return {"status": self.feishu_ws.status, "detail": self.feishu_ws.detail}

    def _build_llm(self) -> Any:
        cfg = self.config_store.get_raw()
        provider = str(cfg.get("provider") or "demo").strip().lower()
        api_key = str(cfg.get("api_key") or "").strip()
        if provider == "demo" or (provider != "custom" and not api_key):
            return create_llm_client(provider="demo")
        return create_llm_client(
            provider=provider,
            api_key=api_key,
            model=cfg.get("model") or None,
            base_url=cfg.get("base_url") or None,
            thinking=bool(cfg.get("thinking", True)),
        )

    def _session_path(self, session_id: str) -> Path:
        safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", session_id.strip()) or "default"
        return self.state_dir / "sessions" / f"{safe}.jsonl"

    def _load_session(self, session_id: str) -> SessionTree:
        return SessionTree(self._session_path(session_id), session_id)

    def _list_sessions(self) -> list[dict[str, Any]]:
        sdir = self.state_dir / "sessions"
        if not sdir.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for f in sorted(sdir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True):
            items.append(
                {
                    "session_id": f.stem,
                    "channel": "feishu" if f.stem.startswith("feishu_") else "web",
                    "updated": datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
                }
            )
        return items

    def _reset_session(self, session_id: str) -> str:
        tree = self._load_session(session_id)
        tree.fork(None)
        return f"已为当前会话开启全新分支（session={session_id}）。"

    def _format_bot_status(self) -> str:
        cfg = self.config_store.get_raw()
        tools = [t.name for t in self.mcp.list_tools()]
        pending = self.approval_handler.list_pending()
        ws = self._feishu_ws_info()
        return (
            f"pkm-agent 运行中\n"
            f"- 模型：{cfg.get('provider')} / {cfg.get('model')} (thinking={cfg.get('thinking')})\n"
            f"- 飞书连接：{cfg.get('feishu_bot_mode')} ({ws['status']})\n"
            f"- 已挂载工具（{len(tools)}）：{', '.join(tools)}\n"
            f"- 待审批 HITL：{len(pending)} 项"
        )

    async def _emit_event(self, event_type: str, data: dict[str, Any]) -> None:
        for q in list(self._sse_queues):
            try:
                q.put_nowait((event_type, data))
            except asyncio.QueueFull:
                pass
        if event_type == "hitl_pending":
            sid = str(data.get("session_id") or "")
            if sid.startswith("feishu_"):
                chat_id = sid[len("feishu_") :]
                card = build_hitl_approval_card(
                    approval_id=str(data["approval_id"]),
                    tool_name=str(data["tool_name"]),
                    risk=str(data["risk"]),
                    preview=str(data["preview"]),
                )
                task = asyncio.create_task(self.feishu_bot.send_card(chat_id, "", card))
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)

    async def _run_session_query(self, session_id: str, query: str) -> str:
        lock = self._session_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            token = self._session_id_var.set(session_id)
            try:
                await self._emit_event("run_started", {"session_id": session_id, "query": query})
                session = self._load_session(session_id)
                cfg = self.config_store.get_raw()
                guardrails = HITLInterceptor(
                    handler=self.approval_handler,
                    auto_approve_low_write=bool(cfg.get("auto_approve_low_write", False)),
                )
                expanded_query, _ = self.prompt_loader.expand(query)
                with self._open_memory_store() as ms:
                    mem_summary = ms.build_prompt_summary()
                full_sys = SYSTEM_PROMPT + self.skill_loader.build_catalog_prompt() + mem_summary
                ctx = ContextManager(system_prompt=full_sys, session=session, tmp_dir=self.state_dir / "tmp")
                loop = create_engine(
                    str(cfg.get("engine") or "react"),
                    llm=self._build_llm(),
                    context=ctx,
                    mcp=self.mcp,
                    guardrails=guardrails,
                    config=AgentConfig(max_steps=12, state_dir=str(self.state_dir)),
                    skill_loader=self.skill_loader,
                )
                try:
                    result = await loop.run(expanded_query, session_id=session_id)
                    await self._emit_event(
                        "run_completed",
                        {
                            "session_id": session_id,
                            "status": result.status,
                            "final_answer": result.final_answer,
                            "steps_taken": result.steps_taken,
                            "total_tokens": result.total_tokens,
                            "cache_hit_tokens": result.cache_hit_tokens,
                            "head_id": session.head_id,
                        },
                    )
                    return result.final_answer
                except Exception as exc:
                    err_msg = f"{type(exc).__name__}: {exc}"
                    await self._emit_event("run_error", {"session_id": session_id, "error": err_msg})
                    raise
            finally:
                self._session_id_var.reset(token)

    # ---- Minimal Async HTTP/1.1 + SSE Server ----

    async def start_server(self) -> tuple[str, int]:
        await self.startup()
        self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        sock = self._server.sockets[0]
        actual_host, actual_port = sock.getsockname()[:2]
        return str(actual_host), int(actual_port)

    async def _send_response(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        body: bytes,
        content_type: str = "application/json; charset=utf-8",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        phrase = HTTPStatus(status).phrase
        extra_lines = "".join(f"{k}: {v}\r\n" for k, v in (extra_headers or {}).items())
        header = (
            f"HTTP/1.1 {status} {phrase}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"{extra_lines}"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(header + body)
        await writer.drain()

    async def _send_json(self, writer: asyncio.StreamWriter, status: int, data: Any) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        await self._send_response(writer, status, body, "application/json; charset=utf-8")

    async def _handle_sse(self, writer: asyncio.StreamWriter) -> None:
        header = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: text/event-stream; charset=utf-8\r\n"
            "Cache-Control: no-cache\r\n"
            "Connection: keep-alive\r\n\r\n"
        ).encode("ascii")
        writer.write(header)
        await writer.drain()
        q: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=100)
        self._sse_queues.add(q)
        try:
            writer.write(b": connected\n\n")
            await writer.drain()
            while True:
                try:
                    ev_type, payload = await asyncio.wait_for(q.get(), timeout=15.0)
                    msg = f"event: {ev_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
                    writer.write(msg)
                    await writer.drain()
                except asyncio.TimeoutError:
                    writer.write(b": ping\n\n")
                    await writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            self._sse_queues.discard(q)

    def _is_authorized(self, headers: dict[str, str]) -> bool:
        if not self.auth_token:
            return True
        auth_hdr = headers.get("authorization", "")
        if auth_hdr.lower().startswith("bearer "):
            cand = auth_hdr[7:].strip()
            if hmac.compare_digest(cand, self.auth_token):
                return True
        x_tok = headers.get("x-auth-token", "").strip()
        if x_tok and hmac.compare_digest(x_tok, self.auth_token):
            return True
        cookie_hdr = headers.get("cookie", "")
        if cookie_hdr:
            jar = SimpleCookie()
            try:
                jar.load(cookie_hdr)
                morsel = jar.get("pkm_auth")
                if morsel and hmac.compare_digest(morsel.value, self.auth_token):
                    return True
            except Exception:
                pass
        return False

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            req_line = await asyncio.wait_for(reader.readline(), timeout=10.0)
            if not req_line:
                return
            parts = req_line.decode("latin-1").strip().split()
            if len(parts) < 2:
                await self._send_json(writer, 400, {"error": "Malformed request"})
                return
            method, raw_path = parts[0], parts[1]
            parsed_url = urllib.parse.urlsplit(raw_path)
            path = parsed_url.path

            headers: dict[str, str] = {}
            header_count = 0
            while True:
                hline = await asyncio.wait_for(reader.readline(), timeout=10.0)
                if len(hline) > _MAX_HEADER_LINE_BYTES:
                    await self._send_json(writer, 431, {"error": "Request header fields too large"})
                    return
                if not hline or hline in (b"\r\n", b"\n"):
                    break
                header_count += 1
                if header_count > _MAX_HEADERS:
                    await self._send_json(writer, 431, {"error": "Request header fields too large"})
                    return
                if b":" in hline:
                    k, v = hline.decode("latin-1").split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            try:
                content_length = int(headers.get("content-length") or "0")
            except ValueError:
                await self._send_json(writer, 400, {"error": "Invalid Content-Length header"})
                return
            if content_length < 0:
                await self._send_json(writer, 400, {"error": "Negative Content-Length header"})
                return
            if content_length > MAX_UPLOAD_BYTES:
                await self._send_json(writer, 413, {"error": f"File too large (max {MAX_UPLOAD_BYTES // (1024 * 1024)} MB)"})
                return
            raw_body = (
                await asyncio.wait_for(reader.readexactly(content_length), timeout=30.0) if content_length > 0 else b""
            )

            public_paths = {"/", "/api/auth/login", "/api/auth/logout", "/api/feishu/events"}
            if self.auth_token and path not in public_paths and not self._is_authorized(headers):
                await self._send_json(writer, 401, {"error": "Unauthorized", "auth_required": True})
                return

            if method == "GET" and path == "/api/events":
                await self._handle_sse(writer)
                return

            await self._route_request(method, path, raw_body, writer, headers, query_string=parsed_url.query)
        except (_BadRequestError, json.JSONDecodeError) as exc:
            try:
                msg = str(exc) if isinstance(exc, _BadRequestError) else f"Invalid JSON body: {exc}"
                await self._send_json(writer, 400, {"error": msg})
            except Exception:
                pass
        except Exception as exc:
            try:
                await self._send_json(writer, 500, {"error": f"{type(exc).__name__}: {exc}"})
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _route_request(
        self,
        method: str,
        path: str,
        raw_body: bytes,
        writer: asyncio.StreamWriter,
        headers: dict[str, str] | None = None,
        query_string: str = "",
    ) -> None:
        if method == "GET" and path == "/":
            await self._send_response(writer, 200, WEB_UI_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return

        if method == "POST" and path == "/api/auth/login":
            payload = _parse_json_object(raw_body)
            cand = str(payload.get("token") or "").strip()
            if not self.auth_token or hmac.compare_digest(cand, self.auth_token):
                cookie_val = urllib.parse.quote(self.auth_token, safe="")
                extra = {"Set-Cookie": f"pkm_auth={cookie_val}; Path=/; HttpOnly; SameSite=Lax"} if self.auth_token else {}
                await self._send_response(
                    writer,
                    200,
                    json.dumps({"authenticated": True}, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8",
                    extra_headers=extra,
                )
            else:
                await self._send_json(writer, 401, {"authenticated": False, "error": "访问令牌错误"})
            return

        if method == "POST" and path == "/api/auth/logout":
            await self._send_response(
                writer,
                200,
                json.dumps({"authenticated": False}, ensure_ascii=False).encode("utf-8"),
                "application/json; charset=utf-8",
                extra_headers={"Set-Cookie": "pkm_auth=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"},
            )
            return

        if method == "GET" and path == "/api/status":
            cfg = self.config_store.get_public()
            knowledge_stats = await asyncio.to_thread(self._get_knowledge_stats)
            await self._send_json(
                writer,
                200,
                {
                    "auth_enabled": bool(self.auth_token),
                    "vault": str(self._effective_vault_dir() or ""),
                    "source_files": [str(f) for f in self._effective_source_files()],
                    "workspace": str(self._effective_workspace_dir()),
                    "uploaded_files": self._list_uploaded_files(),
                    "exported_files": self._list_exported_files(),
                    "tools": [
                        {"name": t.name, "server": t.server_name, "description": t.description}
                        for t in self.mcp.list_tools()
                    ],
                    "config": cfg,
                    "sessions": self._list_sessions(),
                    "pending_approvals": self.approval_handler.list_pending(),
                    "feishu_ws": self._feishu_ws_info(),
                    "feishu_webhook_path": "/api/feishu/events",
                    "knowledge_stats": knowledge_stats,
                },
            )
            return

        if method == "GET" and path == "/api/knowledge/stats":
            knowledge_stats = await asyncio.to_thread(self._get_knowledge_stats)
            await self._send_json(writer, 200, knowledge_stats)
            return

        if method == "GET" and path == "/api/memories":
            q = urllib.parse.parse_qs(query_string)
            query = (q.get("q") or [""])[0]
            category = (q.get("category") or [""])[0]
            raw_limit = (q.get("limit") or ["20"])[0]
            try:
                limit = int(raw_limit)
            except ValueError:
                await self._send_json(writer, 400, {"error": "Invalid limit parameter"})
                return

            def _do_recall() -> tuple[list[dict[str, Any]], dict[str, Any]]:
                with self._open_memory_store() as ms:
                    return ms.recall(query=query, category=category, limit=limit), ms.stats()

            items, mem_stats = await asyncio.to_thread(_do_recall)
            await self._send_json(writer, 200, {"memories": items, "stats": mem_stats})
            return

        if method == "POST" and path == "/api/memories":
            payload = _parse_json_object(raw_body)
            content = str(payload.get("content") or "").strip()
            if not content:
                await self._send_json(writer, 400, {"error": "content is required"})
                return
            raw_cat = payload.get("category")
            if raw_cat is None or str(raw_cat).strip() == "":
                category = "fact"
            else:
                category = str(raw_cat).strip().lower()
                if category not in VALID_MEMORY_CATEGORIES:
                    await self._send_json(
                        writer,
                        400,
                        {"error": f"category must be one of: {', '.join(VALID_MEMORY_CATEGORIES)}"},
                    )
                    return
            raw_imp = payload.get("importance", 3)
            if isinstance(raw_imp, bool):
                await self._send_json(writer, 400, {"error": "importance must be an integer"})
                return
            try:
                importance = int(raw_imp)
            except (TypeError, ValueError):
                await self._send_json(writer, 400, {"error": "importance must be an integer"})
                return
            raw_tags = payload.get("tags")
            if raw_tags is not None:
                if isinstance(raw_tags, str):
                    pass
                elif isinstance(raw_tags, list) and all(
                    t is None or (not isinstance(t, (dict, list, bool))) for t in raw_tags
                ):
                    pass
                else:
                    await self._send_json(
                        writer,
                        400,
                        {"error": "tags must be a list of strings or a comma-separated string"},
                    )
                    return
            source = str(payload.get("source") or "web_ui")

            def _do_remember() -> tuple[dict[str, Any], dict[str, Any]]:
                with self._open_memory_store() as ms:
                    res = ms.remember(
                        content=content,
                        category=category,
                        tags=raw_tags,
                        source=source,
                        importance=importance,
                    )
                    return res, ms.stats()

            res, mem_stats = await asyncio.to_thread(_do_remember)
            await self._send_json(writer, 200, {**res, "stats": mem_stats})
            return

        if method == "POST" and path == "/api/memories/delete":
            payload = _parse_json_object(raw_body)
            mem_id = str(payload.get("id") or "").strip()
            if not mem_id:
                await self._send_json(writer, 400, {"error": "id is required"})
                return

            def _do_forget() -> tuple[bool, dict[str, Any]]:
                with self._open_memory_store() as ms:
                    deleted = ms.forget(mem_id)
                    return deleted, ms.stats()

            deleted, mem_stats = await asyncio.to_thread(_do_forget)
            await self._send_json(
                writer,
                200 if deleted else 404,
                {"deleted": deleted, "id": mem_id, "stats": mem_stats},
            )
            return

        if method == "GET" and path == "/api/config":
            await self._send_json(writer, 200, self.config_store.get_public())
            return

        if method == "GET" and path == "/api/models":
            cfg = self.config_store.get_raw()
            q = urllib.parse.parse_qs(query_string)
            prov = (q.get("provider") or [cfg.get("provider", "deepseek")])[0]
            norm_prov = normalize_provider_name(prov)
            saved_prov = normalize_provider_name(str(cfg.get("provider") or "demo"))
            saved_base = str(cfg.get("base_url") or "").strip()
            burl = ((q.get("base_url") or [saved_base if norm_prov == saved_prov else ""])[0] or "").strip()

            api_key_to_use = str(cfg.get("api_key") or "") if norm_prov == saved_prov else ""
            if burl:
                parsed_burl = urllib.parse.urlsplit(burl)
                if parsed_burl.scheme.lower() not in {"http", "https"} or not parsed_burl.netloc:
                    await self._send_json(writer, 400, {"provider": prov, "models": [], "error": "Invalid base_url"})
                    return
                req_origin = (parsed_burl.scheme.lower(), parsed_burl.netloc.lower())
                trusted_origins: set[tuple[str, str]] = set()
                preset = PROVIDER_PRESETS.get(norm_prov)
                if preset and preset.default_base_url:
                    p_def = urllib.parse.urlsplit(preset.default_base_url)
                    if p_def.scheme and p_def.netloc:
                        trusted_origins.add((p_def.scheme.lower(), p_def.netloc.lower()))
                if norm_prov == saved_prov and saved_base:
                    p_saved = urllib.parse.urlsplit(saved_base)
                    if p_saved.scheme and p_saved.netloc:
                        trusted_origins.add((p_saved.scheme.lower(), p_saved.netloc.lower()))
                if req_origin not in trusted_origins:
                    if norm_prov != "custom":
                        await self._send_json(
                            writer,
                            400,
                            {
                                "provider": prov,
                                "models": [],
                                "error": "Untrusted base_url for provider; save base_url in config first.",
                            },
                        )
                        return
                    # Do not forward stored API key to an unconfigured custom origin
                    api_key_to_use = ""

            try:
                models = await asyncio.to_thread(
                    fetch_provider_models, prov, api_key_to_use, burl
                )
                await self._send_json(
                    writer,
                    200,
                    {"provider": prov, "models": models, "presets": list_provider_presets(), "engines": list_engines()},
                )
            except Exception as exc:
                await self._send_json(
                    writer,
                    502,
                    {"provider": prov, "models": [], "error": f"{type(exc).__name__}: {exc}", "presets": list_provider_presets()},
                )
            return

        if method == "POST" and path == "/api/config":
            patch = _parse_json_object(raw_body)
            updated = self.config_store.update(patch)
            if "vault_dir" in patch or "source_files" in patch:
                await self._sync_pkm_server()
            await self._sync_feishu_services()
            await self._send_json(
                writer,
                200,
                {
                    "status": "saved",
                    "config": updated,
                    "tools": [t.name for t in self.mcp.list_tools()],
                    "feishu_ws": self._feishu_ws_info(),
                },
            )
            return

        if method == "GET" and path == "/api/sessions":
            await self._send_json(writer, 200, {"sessions": self._list_sessions()})
            return

        if method == "GET" and path.startswith("/api/sessions/") and not path.endswith("/fork"):
            sid = urllib.parse.unquote(path[len("/api/sessions/") :]).strip("/")
            tree = self._load_session(sid)
            nodes_out = []
            for nid, node in tree.nodes.items():
                content = str(node.message.get("content") or "").replace("\n", " ")[:70]
                nodes_out.append(
                    {
                        "id": nid,
                        "parent_id": node.parent_id,
                        "role": node.message.get("role", ""),
                        "preview": content,
                        "is_head": nid == tree.head_id,
                    }
                )
            await self._send_json(
                writer,
                200,
                {
                    "session_id": sid,
                    "head_id": tree.head_id,
                    "messages": tree.get_branch_messages(),
                    "nodes": nodes_out,
                },
            )
            return

        if method == "POST" and path.startswith("/api/sessions/") and path.endswith("/fork"):
            sid = urllib.parse.unquote(path[len("/api/sessions/") : -len("/fork")]).strip("/")
            body = _parse_json_object(raw_body)
            node_id = body.get("node_id")
            tree = self._load_session(sid)
            try:
                tree.fork(node_id)
            except KeyError:
                await self._send_json(writer, 404, {"error": f"Session node not found: {node_id}"})
                return
            await self._send_json(writer, 200, {"status": "forked", "session_id": sid, "head_id": tree.head_id})
            return

        if method == "POST" and path == "/api/chat":
            body = _parse_json_object(raw_body)
            query = str(body.get("query") or "").strip()
            session_id = str(body.get("session_id") or "").strip() or datetime.now().strftime("web_%Y%m%d_%H%M%S")
            if not query:
                await self._send_json(writer, 400, {"error": "query is required"})
                return
            if body.get("sync"):
                answer = await self._run_session_query(session_id, query)
                await self._send_json(
                    writer, 200, {"status": "completed", "session_id": session_id, "final_answer": answer}
                )
                return
            task = asyncio.create_task(self._run_session_query(session_id, query))
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
            await self._send_json(writer, 202, {"status": "accepted", "session_id": session_id})
            return

        if method == "GET" and path == "/api/exports":
            await self._send_json(writer, 200, {"exported_files": self._list_exported_files()})
            return

        if method == "GET" and path.startswith("/api/exports/download/"):
            raw_name = urllib.parse.unquote(path[len("/api/exports/download/") :])
            if "/" in raw_name or "\\" in raw_name or raw_name in {"", ".", ".."}:
                await self._send_json(writer, 404, {"error": "Exported file not found"})
                return
            exports_root = (self._effective_workspace_dir() / "exports").resolve()
            target = (exports_root / raw_name).resolve()
            if not target.is_relative_to(exports_root) or not target.is_file():
                await self._send_json(writer, 404, {"error": "Exported file not found"})
                return
            ascii_fallback = re.sub(r"[^a-zA-Z0-9._-]+", "_", target.name) or f"export{target.suffix}"
            utf8_encoded = urllib.parse.quote(target.name)
            disp = f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{utf8_encoded}'
            await self._send_response(
                writer,
                200,
                target.read_bytes(),
                content_type=self._export_mime_type(target.suffix),
                extra_headers={"Content-Disposition": disp},
            )
            return

        if method == "GET" and path == "/api/uploads":
            await self._send_json(writer, 200, {"uploaded_files": self._list_uploaded_files()})
            return

        if method == "POST" and path == "/api/upload":
            ctype = (headers or {}).get("content-type", "")
            session_id = "default"
            file_blobs: list[tuple[str, bytes]] = []
            if ctype.lower().startswith("multipart/form-data"):
                session_id, file_blobs = self._parse_multipart_files(ctype, raw_body)
            else:
                payload = _parse_json_object(raw_body)
                session_id = str(payload.get("session_id") or "default")
                if "files" in payload and isinstance(payload["files"], list):
                    for item in payload["files"]:
                        if not isinstance(item, dict):
                            raise _BadRequestError("Each entry in 'files' must be a JSON object")
                        fname = str(item.get("filename") or "")
                        b64 = str(item.get("content_base64") or "")
                        if fname:
                            try:
                                blob = base64.b64decode(b64, validate=True)
                            except (ValueError, binascii.Error) as exc:
                                raise _BadRequestError(f"Invalid base64 content for '{fname}'") from exc
                            file_blobs.append((fname, blob))
                elif payload.get("filename"):
                    fname = str(payload["filename"])
                    b64 = str(payload.get("content_base64") or "")
                    try:
                        blob = base64.b64decode(b64, validate=True)
                    except (ValueError, binascii.Error) as exc:
                        raise _BadRequestError(f"Invalid base64 content for '{fname}'") from exc
                    file_blobs.append((fname, blob))
            if not file_blobs:
                await self._send_json(writer, 400, {"error": "No files received"})
                return
            saved, rejected = await self._save_uploaded_files(session_id, file_blobs)
            status_code = 200 if saved else 400
            await self._send_json(
                writer,
                status_code,
                {
                    "status": "indexed" if saved else "rejected",
                    "uploaded": saved,
                    "rejected": rejected,
                    "uploaded_files": self._list_uploaded_files(),
                },
            )
            return

        if method == "POST" and path == "/api/uploads/remove":
            payload = _parse_json_object(raw_body)
            rel_id = str(payload.get("id") or "").strip()
            uploads_root = (self._effective_workspace_dir() / "uploads").resolve()
            target = (uploads_root / rel_id).resolve()
            if not rel_id or not target.is_relative_to(uploads_root) or not target.is_file():
                await self._send_json(writer, 404, {"error": "Uploaded file not found"})
                return
            target.unlink()
            self._uploaded_files = [f for f in self._uploaded_files if f.resolve() != target]
            await self._send_json(writer, 200, {"removed": rel_id, "uploaded_files": self._list_uploaded_files()})
            return

        if method == "GET" and path == "/api/approvals":
            await self._send_json(writer, 200, {"pending": self.approval_handler.list_pending()})
            return

        if method == "POST" and path.startswith("/api/approvals/"):
            approval_id = urllib.parse.unquote(path[len("/api/approvals/") :]).strip("/")
            body = _parse_json_object(raw_body)
            ok = self.approval_handler.resolve(
                approval_id=approval_id,
                approved=bool(body.get("approved", False)),
                feedback=str(body.get("feedback") or ""),
            )
            await self._send_json(writer, 200 if ok else 404, {"resolved": ok, "approval_id": approval_id})
            return

        if method == "GET" and path == "/api/feishu/permissions-json":
            await self._send_json(
                writer,
                200,
                {
                    "full": get_permissions_json(include_docs=True),
                    "bot_only": get_permissions_json(include_docs=False),
                },
            )
            return

        if method == "POST" and path == "/api/feishu/quick-setup":
            payload = _parse_json_object(raw_body)
            raw_cfg = self.config_store.get_raw()
            app_id = str(payload.get("app_id") or raw_cfg.get("feishu_app_id") or "").strip()
            app_secret = str(payload.get("app_secret") or raw_cfg.get("feishu_app_secret") or "").strip()
            include_docs = bool(payload.get("include_docs", True))
            skip_verify = bool(payload.get("skip_verify", False))

            if not app_id or not app_secret:
                await self._send_json(writer, 400, {"ok": False, "error": "请先填入 FEISHU_APP_ID 和 FEISHU_APP_SECRET"})
                return

            if skip_verify:
                token_ok, token_msg = True, "已跳过联网校验（离线模式）"
            else:
                token_ok, token_msg = await asyncio.to_thread(verify_feishu_credentials, app_id, app_secret)
                if not token_ok:
                    await self._send_json(writer, 400, {"ok": False, "token_ok": False, "error": token_msg})
                    return

            updated = self.config_store.update(
                {
                    "feishu_app_id": app_id,
                    "feishu_app_secret": app_secret,
                    "feishu_enabled": include_docs,
                    "feishu_bot_enabled": True,
                    "feishu_bot_mode": "long_connection",
                }
            )
            await self._sync_feishu_services()
            has_sdk = is_lark_oapi_installed()
            ws_info = self._feishu_ws_info()
            next_step = (
                "请先安装长连接依赖：pip install -e '.[feishu-ws]' 并重启服务。"
                if not has_sdk
                else "长连接已启动！现在去飞书后台「事件与回调」选择「使用长连接接收事件」点保存，并订阅 im.message.receive_v1 后发布版本即可对话。"
            )
            await self._send_json(
                writer,
                200,
                {
                    "ok": True,
                    "token_ok": token_ok,
                    "token_message": token_msg,
                    "lark_oapi_installed": has_sdk,
                    "feishu_ws": ws_info,
                    "config": updated,
                    "tools": [t.name for t in self.mcp.list_tools()],
                    "next_step": next_step,
                },
            )
            return

        if method == "POST" and path == "/api/feishu/events":
            payload = _parse_json_object(raw_body)
            expected_vtoken = str(self.config_store.get_raw().get("feishu_verification_token") or "").strip()
            if (
                self.auth_token
                and payload.get("type") != "url_verification"
                and not expected_vtoken
                and not self._is_authorized(headers or {})
            ):
                await self._send_json(
                    writer,
                    403,
                    {"error": "feishu_verification_token is required when auth_token is enabled"},
                )
                return
            status_code, resp_body = self.feishu_bot.handle_webhook_payload(payload)
            await self._send_json(writer, status_code, resp_body)
            return

        await self._send_json(writer, 404, {"error": f"Not found: {method} {path}"})


WEB_UI_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>pkm-agent 本地工作台</title>
  <style>
    :root { --bg:#0f172a; --panel:#1e293b; --border:#334155; --text:#e2e8f0; --muted:#94a3b8; --accent:#38bdf8; --ok:#22c55e; --warn:#f59e0b; --danger:#ef4444; }
    * { box-sizing:border-box; }
    body { margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--text); display:flex; height:100vh; overflow:hidden; }
    aside { width:280px; background:var(--panel); border-right:1px solid var(--border); display:flex; flex-direction:column; padding:14px; gap:12px; overflow-y:auto; }
    main { flex:1; display:flex; flex-direction:column; min-width:0; }
    header { padding:12px 18px; border-bottom:1px solid var(--border); display:flex; align-items:center; justify-content:space-between; gap:12px; background:#111c33; }
    .badge { font-size:12px; padding:3px 8px; border-radius:999px; background:#0b2942; color:var(--accent); border:1px solid #1d4ed8; }
    .badge.ok { background:#052e16; color:#4ade80; border-color:#16a34a; }
    .badge.warn { background:#2a1f0d; color:#fbbf24; border-color:#d97706; }
    button { background:var(--accent); color:#0f172a; border:none; border-radius:8px; padding:7px 12px; font-weight:600; cursor:pointer; font-size:13px; }
    button.sec { background:#334155; color:var(--text); }
    button.danger { background:var(--danger); color:#fff; }
    button.ok { background:var(--ok); color:#052e16; }
    .section-title { font-size:12px; text-transform:uppercase; color:var(--muted); letter-spacing:.05em; margin:4px 0; }
    .list-item { padding:7px 9px; border-radius:6px; cursor:pointer; font-size:13px; border:1px solid transparent; margin-bottom:4px; }
    .list-item:hover, .list-item.active { background:#0f172a; border-color:var(--border); }
    .node-item { font-size:12px; padding:5px 7px; border-left:2px solid var(--border); margin-bottom:4px; cursor:pointer; color:var(--muted); }
    .node-item.head { border-left-color:var(--accent); color:var(--text); background:#0f172a; }
    #chat { flex:1; overflow-y:auto; padding:18px; display:flex; flex-direction:column; gap:12px; }
    .msg { max-width:85%; padding:10px 14px; border-radius:10px; line-height:1.55; white-space:pre-wrap; word-break:break-word; font-size:14px; }
    .msg.user { align-self:flex-end; background:#0369a1; color:#fff; }
    .msg.assistant { align-self:flex-start; background:var(--panel); border:1px solid var(--border); }
    .msg.tool { align-self:flex-start; background:#0b1324; border:1px dashed var(--border); color:var(--muted); font-size:12px; }
    details.reasoning { margin-bottom:8px; font-size:12px; color:var(--muted); background:#0b1324; padding:6px 8px; border-radius:6px; }
    #approvals { padding:0 18px; display:flex; flex-direction:column; gap:8px; }
    .approval-card { background:#2a1f0d; border:1px solid var(--warn); border-radius:8px; padding:12px; font-size:13px; }
    .approval-card pre { background:#0f172a; padding:8px; border-radius:6px; overflow-x:auto; max-height:150px; font-size:12px; }
    .composer { padding:12px 18px; border-top:1px solid var(--border); display:flex; gap:10px; background:#111c33; }
    textarea { flex:1; background:var(--bg); color:var(--text); border:1px solid var(--border); border-radius:8px; padding:10px; resize:none; height:52px; font-family:inherit; font-size:14px; }
    .modal-bg { position:fixed; inset:0; background:rgba(2,6,23,.75); display:none; align-items:center; justify-content:center; z-index:50; }
    .modal { width:min(580px,92vw); max-height:88vh; overflow-y:auto; background:var(--panel); border:1px solid var(--border); border-radius:12px; padding:18px; display:flex; flex-direction:column; gap:10px; }
    label { display:flex; flex-direction:column; gap:4px; font-size:13px; color:var(--muted); }
    input[type=text], input[type=password], select { background:var(--bg); color:var(--text); border:1px solid var(--border); border-radius:6px; padding:8px; font-size:13px; }
    .row { display:flex; gap:10px; align-items:center; flex-wrap:wrap; }
    .pill { display:inline-block; font-size:11px; padding:2px 7px; border-radius:999px; background:#0f172a; border:1px solid var(--border); margin:2px; color:var(--muted); }
    .drop-zone { border:1.5px dashed var(--border); border-radius:8px; padding:10px; text-align:center; font-size:12px; color:var(--muted); cursor:pointer; background:#0f172a; transition:border-color .15s, background .15s; }
    .drop-zone:hover, .drop-zone.drag-over { border-color:var(--accent); background:#0b2942; color:var(--text); }
    main.drag-over { outline:2px dashed var(--accent); outline-offset:-6px; }
    .file-chip { display:flex; align-items:center; justify-content:space-between; gap:6px; font-size:12px; padding:5px 8px; border-radius:6px; background:#0f172a; border:1px solid var(--border); margin-top:4px; }
    .file-chip button { padding:2px 6px; font-size:11px; background:#334155; color:var(--text); }
  </style>
</head>
<body>
  <aside>
    <div class="row" style="justify-content:space-between;">
      <strong>pkm-agent</strong>
      <button class="sec" onclick="newSession()">+ 新会话</button>
    </div>
    <div class="section-title">会话列表</div>
    <div id="sessionList"></div>
    <div class="section-title">树状分支（点击分叉）</div>
    <div id="treeList"></div>
    <div class="section-title">拖拽上传文档（即时索引）</div>
    <div id="dropZone" class="drop-zone" onclick="document.getElementById('fileInput').click()">
      拖拽或点击上传<br/>.md / .txt / .pdf / .docx / .pptx
    </div>
    <input id="fileInput" type="file" multiple accept=".md,.markdown,.txt,.pdf,.docx,.pptx" style="display:none" />
    <div id="uploadedFiles"></div>
    <div class="section-title">导出成品（点击下载）</div>
    <div id="exportedFiles"></div>
    <div class="row" style="justify-content:space-between;">
      <div class="section-title" style="margin:0;">本地知识库与长期记忆</div>
      <button class="sec" style="padding:2px 7px;font-size:11px;" onclick="addMemoryPrompt()">+ 记一条</button>
    </div>
    <div id="knowledgeStats" style="font-size:12px;color:var(--muted);"></div>
    <div id="memoryList"></div>
    <div class="section-title">已挂载 MCP 工具</div>
    <div id="toolPills"></div>
  </aside>

  <main>
    <header>
      <div class="row">
        <span id="modelBadge" class="badge">加载中...</span>
        <span id="feishuWsBadge" class="badge">飞书长连接: 未启用</span>
        <span id="vaultLabel" style="font-size:12px;color:var(--muted);"></span>
      </div>
      <div class="row">
        <span id="runStatus" style="font-size:12px;color:var(--muted);">就绪</span>
        <button class="sec" onclick="openSettings()">模型与飞书设置</button>
        <button id="logoutBtn" class="sec" style="display:none" onclick="logoutAuth()">退出</button>
      </div>
    </header>
    <div id="chat"></div>
    <div id="approvals"></div>
    <div class="composer">
      <textarea id="queryInput" placeholder="输入问题、整理要求或飞书文档链接（Ctrl+Enter 发送）..."></textarea>
      <button onclick="sendChat()">发送</button>
    </div>
  </main>

  <div id="authModal" class="modal-bg" style="z-index:80;">
    <div class="modal" style="width:min(380px,92vw);">
      <strong>pkm-agent 访问验证</strong>
      <div style="font-size:12px;color:var(--muted);">当前服务已启用 --auth-token 保护，请输入访问令牌。</div>
      <input id="authTokenInput" type="password" placeholder="输入访问令牌..." />
      <div id="authErr" style="font-size:12px;color:var(--danger);"></div>
      <button onclick="submitAuth()">验证并进入</button>
    </div>
  </div>

  <div id="settingsModal" class="modal-bg">
    <div class="modal">
      <div class="row" style="justify-content:space-between;">
        <strong>模型、飞书文档与飞书机器人配置</strong>
        <button class="sec" onclick="closeSettings()">关闭</button>
      </div>
      <div class="section-title">0. 知识源配置（可选：文件夹 / 文件列表 / 纯飞书模式）</div>
      <label>本地文件夹路径（留空则为纯飞书或仅文件列表模式）<input id="cfg_vault_dir" type="text" placeholder="/path/to/folder（可选）" /></label>
      <label>指定文件列表（每行一个路径，支持 .md/.txt/.pdf/.docx/.pptx）<textarea id="cfg_source_files" rows="3" placeholder="/path/to/report.pdf&#10;/path/to/spec.docx"></textarea></label>

      <div class="section-title">1. 大模型配置</div>
      <label>服务商
        <select id="cfg_provider" onchange="onProviderChange()">
          <option value="deepseek">DeepSeek（deepseek-flash / deepseek-v4-pro）</option>
          <option value="opencode-go">OpenCode Go（单 Key 畅用多模型）</option>
          <option value="gemini">Google Gemini（gemini-2.5-flash / pro）</option>
          <option value="custom">Custom（其他 OpenAI 兼容 / 本地 Ollama 预留）</option>
          <option value="demo">离线 Demo Mock（免 Key 测试）</option>
        </select>
      </label>
      <label>模型名称
        <div style="display:flex;gap:8px;align-items:center">
          <input id="cfg_model" list="modelSuggestions" type="text" placeholder="deepseek-flash" style="flex:1" />
          <button type="button" class="btn-secondary" onclick="fetchModelsList()" style="white-space:nowrap">拉取模型</button>
        </div>
        <datalist id="modelSuggestions"></datalist>
        <div id="modelsHint" style="font-size:11px;color:var(--muted);margin-top:4px"></div>
      </label>
      <label>API Key（留空保持原值）<input id="cfg_api_key" type="password" placeholder="sk-..." /></label>
      <label>自定义 Base URL（可选）<input id="cfg_base_url" type="text" placeholder="https://api.deepseek.com" /></label>
      <div class="row">
        <label style="flex-direction:row;align-items:center;"><input id="cfg_thinking" type="checkbox" /> 启用思考模式（Thinking）</label>
        <label style="flex-direction:row;align-items:center;"><input id="cfg_auto_low" type="checkbox" /> 自动放行本地草稿写入</label>
      </div>

      <div class="section-title">2. 飞书机器人与云文档 · 一键极速配置</div>
      <div style="background:#0f172a;border:1px solid var(--border);border-radius:8px;padding:10px;display:flex;flex-direction:column;gap:8px;">
        <div style="font-size:12px;color:var(--muted);">
          只需 2 步：① 在飞书后台批量导入权限 JSON → ② 填好下方 App ID / Secret 点击「一键校验并启用」。
        </div>
        <div class="row">
          <a href="https://open.feishu.cn/app" target="_blank" style="color:var(--accent);font-size:12px;text-decoration:none;">打开飞书开放平台 ↗</a>
          <button type="button" class="sec" onclick="copyFeishuPerms()">一键复制权限 JSON</button>
          <button type="button" class="ok" onclick="quickSetupFeishu()">一键校验并启用飞书机器人</button>
        </div>
        <div id="feishuQuickMsg" style="font-size:12px;color:var(--accent);"></div>
      </div>
      <label style="flex-direction:row;align-items:center;"><input id="cfg_feishu_enabled" type="checkbox" /> 启用飞书云文档与目录整理 MCP（11 工具）</label>
      <label>FEISHU_APP_ID <input id="cfg_feishu_app_id" type="text" placeholder="cli_..." /></label>
      <label>FEISHU_APP_SECRET（留空保持原值）<input id="cfg_feishu_app_secret" type="password" /></label>
      <label>FEISHU_USER_ACCESS_TOKEN（个人云空间可选）<input id="cfg_feishu_uat" type="password" /></label>

      <div class="section-title">3. 飞书机器人对话</div>
      <label style="flex-direction:row;align-items:center;"><input id="cfg_feishu_bot" type="checkbox" /> 启用飞书机器人对话</label>
      <label>接入方式
        <select id="cfg_feishu_bot_mode">
          <option value="long_connection">长连接模式（WebSocket，免公网 IP，需 pip install lark-oapi）</option>
          <option value="webhook">Webhook 回调模式（POST /api/feishu/events）</option>
        </select>
      </label>
      <label>FEISHU_VERIFICATION_TOKEN（仅 Webhook 模式需要）<input id="cfg_feishu_vtoken" type="password" /></label>
      <div style="font-size:12px;color:var(--muted);">
        机器人指令：<code>/approve &lt;id&gt;</code>、<code>/reject &lt;id&gt; 原因</code>、<code>/new</code>、<code>/status</code>
      </div>

      <div class="row" style="justify-content:flex-end;margin-top:8px;">
        <button onclick="saveSettings()">保存并热重载</button>
      </div>
    </div>
  </div>

  <script>
    let currentSession = "default";
    let pendingApprovals = [];

    let sse = null;
    function connectSSE() {
      if (sse) return;
      sse = new EventSource("/api/events");
      sse.addEventListener("hitl_pending", e => {
        pendingApprovals.push(JSON.parse(e.data));
        renderApprovals();
      });
      sse.addEventListener("hitl_resolved", e => {
        const d = JSON.parse(e.data);
        pendingApprovals = pendingApprovals.filter(x => x.approval_id !== d.approval_id);
        renderApprovals();
      });
      sse.addEventListener("run_completed", e => {
        const d = JSON.parse(e.data);
        document.getElementById("runStatus").textContent = `完成（${d.steps_taken}步 | Tokens: ${d.total_tokens}）`;
        if (d.session_id === currentSession) loadSession(currentSession);
        fetchStatus();
      });
      sse.addEventListener("files_uploaded", () => { fetchStatus(); });
      sse.addEventListener("run_error", e => {
        const d = JSON.parse(e.data);
        document.getElementById("runStatus").textContent = `出错：${d.error}`;
      });
    }

    async function submitAuth() {
      const tok = document.getElementById("authTokenInput").value;
      const res = await fetch("/api/auth/login", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({token: tok})
      });
      if (res.ok) {
        document.getElementById("authModal").style.display = "none";
        document.getElementById("authErr").textContent = "";
        await fetchStatus();
      } else {
        document.getElementById("authErr").textContent = "访问令牌错误，请重试";
      }
    }

    async function logoutAuth() {
      await fetch("/api/auth/logout", {method: "POST"});
      if (sse) { sse.close(); sse = null; }
      document.getElementById("authTokenInput").value = "";
      document.getElementById("authModal").style.display = "flex";
    }

    async function fetchStatus() {
      const res = await fetch("/api/status");
      if (res.status === 401) {
        document.getElementById("authModal").style.display = "flex";
        return;
      }
      const data = await res.json();
      if (data.auth_enabled) document.getElementById("logoutBtn").style.display = "inline-block";
      connectSSE();
      document.getElementById("vaultLabel").textContent = data.vault || "工作区模式（未绑定本地目录）";
      document.getElementById("modelBadge").textContent = `${data.config.provider} / ${data.config.model}`;
      const ws = data.feishu_ws || {status: "stopped", detail: ""};
      const wsBadge = document.getElementById("feishuWsBadge");
      wsBadge.title = ws.detail || "";
      if (ws.status === "connected" || ws.status === "starting") {
        wsBadge.className = "badge ok";
        wsBadge.textContent = `飞书长连接: ${ws.status === "connected" ? "已连接" : "连接中"}`;
      } else if (ws.status === "missing_lark_oapi" || ws.status === "error") {
        wsBadge.className = "badge warn";
        wsBadge.textContent = `飞书长连接: ${ws.detail || ws.status}`;
      } else {
        wsBadge.className = "badge";
        wsBadge.textContent = data.config.feishu_bot_enabled ? `飞书机器人: ${data.config.feishu_bot_mode}` : "飞书机器人: 未启用";
      }

      const toolPillsEl = document.getElementById("toolPills");
      toolPillsEl.innerHTML = "";
      for (const t of data.tools || []) {
        const span = document.createElement("span");
        span.className = "pill";
        span.title = String(t.description || "");
        span.textContent = String(t.name || "");
        toolPillsEl.appendChild(span);
      }
      renderUploadedFiles(data.uploaded_files || []);
      renderExportedFiles(data.exported_files || []);
      renderKnowledgeStats(data.knowledge_stats || null);
      await fetchMemories();
      const sl = document.getElementById("sessionList");
      sl.innerHTML = "";
      const sessions = data.sessions || [];
      if (!sessions.length) {
        const empty = document.createElement("div");
        empty.style.cssText = "font-size:12px;color:var(--muted)";
        empty.textContent = "暂无历史会话";
        sl.appendChild(empty);
      } else {
        for (const s of sessions) {
          const item = document.createElement("div");
          item.className = "list-item" + (s.session_id === currentSession ? " active" : "");
          item.addEventListener("click", () => loadSession(s.session_id));
          const titleDiv = document.createElement("div");
          const tag = document.createElement("span");
          tag.style.cssText = s.channel === "feishu"
            ? "font-size:10px;padding:1px 5px;border-radius:4px;margin-right:4px;background:#dbeafe;color:#1d4ed8"
            : "font-size:10px;padding:1px 5px;border-radius:4px;margin-right:4px;background:#e2e8f0;color:#334155";
          tag.textContent = s.channel === "feishu" ? "飞书" : "Web";
          titleDiv.appendChild(tag);
          titleDiv.appendChild(document.createTextNode(String(s.session_id || "")));
          const updatedDiv = document.createElement("div");
          updatedDiv.style.cssText = "font-size:11px;color:var(--muted)";
          updatedDiv.textContent = String(s.updated || "");
          item.appendChild(titleDiv);
          item.appendChild(updatedDiv);
          sl.appendChild(item);
        }
      }
      pendingApprovals = data.pending_approvals || [];
      renderApprovals();
    }

    async function loadSession(sid) {
      currentSession = sid;
      const res = await fetch(`/api/sessions/${encodeURIComponent(sid)}`);
      const data = await res.json();
      const chat = document.getElementById("chat");
      chat.innerHTML = "";
      for (const m of data.messages) {
        const div = document.createElement("div");
        div.className = `msg ${m.role}`;
        if (m.reasoning_content) {
          const det = document.createElement("details");
          det.className = "reasoning";
          const sum = document.createElement("summary");
          sum.textContent = "思考过程";
          det.appendChild(sum);
          det.appendChild(document.createTextNode(String(m.reasoning_content)));
          div.appendChild(det);
        }
        const body = document.createElement("div");
        body.textContent = m.role === "tool" ? `[工具 ${m.name}] ${m.content}` : (m.content || (m.tool_calls ? `调用工具: ${m.tool_calls.map(c => c.function.name).join(', ')}` : ""));
        div.appendChild(body);
        chat.appendChild(div);
      }
      chat.scrollTop = chat.scrollHeight;
      const treeList = document.getElementById("treeList");
      treeList.innerHTML = "";
      for (const n of data.nodes || []) {
        const nd = document.createElement("div");
        nd.className = "node-item" + (n.is_head ? " head" : "");
        nd.textContent = `[${n.id}] ${n.role}: ${n.preview || ""}`;
        nd.addEventListener("click", () => forkNode(n.id));
        treeList.appendChild(nd);
      }
      fetchStatus();
    }

    async function forkNode(nid) {
      if (!confirm(`从节点 ${nid} 分叉新建分支？原分支记录不会被删除。`)) return;
      await fetch(`/api/sessions/${encodeURIComponent(currentSession)}/fork`, {
        method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({node_id: nid})
      });
      await loadSession(currentSession);
    }

    function newSession() {
      currentSession = "web_" + new Date().toISOString().replace(/[-:T]/g, "").slice(0, 14);
      document.getElementById("chat").innerHTML = "";
      document.getElementById("treeList").innerHTML = "";
      fetchStatus();
    }

    async function sendChat() {
      const box = document.getElementById("queryInput");
      const query = box.value.trim();
      if (!query) return;
      box.value = "";
      document.getElementById("runStatus").textContent = "思考与检索中...";
      await fetch("/api/chat", {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({session_id: currentSession, query})
      });
      await loadSession(currentSession);
    }

    function renderApprovals() {
      const el = document.getElementById("approvals");
      el.innerHTML = "";
      for (const a of pendingApprovals) {
        const card = document.createElement("div");
        card.className = "approval-card";
        const header = document.createElement("div");
        const strong = document.createElement("strong");
        strong.textContent = `[HITL 审批 #${a.approval_id}]`;
        header.appendChild(strong);
        header.appendChild(document.createTextNode(" 工具："));
        const codeEl = document.createElement("code");
        codeEl.textContent = String(a.tool_name || "");
        header.appendChild(codeEl);
        header.appendChild(document.createTextNode(`（风险：${a.risk}，会话：${a.session_id}）`));
        const pre = document.createElement("pre");
        pre.textContent = String(a.preview || "");
        const row = document.createElement("div");
        row.className = "row";
        const okBtn = document.createElement("button");
        okBtn.className = "ok";
        okBtn.textContent = "批准执行";
        okBtn.addEventListener("click", () => resolveApproval(a.approval_id, true));
        const rejectBtn = document.createElement("button");
        rejectBtn.className = "danger";
        rejectBtn.textContent = "拒绝并反馈";
        rejectBtn.addEventListener("click", () => resolveApproval(a.approval_id, false));
        row.appendChild(okBtn);
        row.appendChild(rejectBtn);
        card.appendChild(header);
        card.appendChild(pre);
        card.appendChild(row);
        el.appendChild(card);
      }
    }

    async function resolveApproval(id, approved) {
      let feedback = "";
      if (!approved) {
        feedback = prompt("可选：输入拒绝原因或修改建议（将直接回传给 Agent）") || "";
      }
      await fetch(`/api/approvals/${id}`, {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({approved, feedback})
      });
      pendingApprovals = pendingApprovals.filter(x => x.approval_id !== id);
      renderApprovals();
    }

    async function openSettings() {
      const res = await fetch("/api/config");
      if (!res.ok) {
        let msg = "读取配置失败（HTTP " + res.status + "）";
        try {
          const err = await res.json();
          if (err && err.error) msg = err.error;
        } catch (_) {}
        alert(msg);
        return;
      }
      const c = await res.json();
      document.getElementById("cfg_vault_dir").value = c.vault_dir || "";
      document.getElementById("cfg_source_files").value = (c.source_files || []).join("\n");
      document.getElementById("cfg_provider").value = c.provider;
      document.getElementById("cfg_model").value = c.model;
      document.getElementById("cfg_api_key").value = "";
      document.getElementById("cfg_api_key").placeholder = c.api_key_set ? `已配置 (${c.api_key})，留空保持不变` : "sk-...";
      document.getElementById("cfg_base_url").value = c.base_url || "";
      document.getElementById("cfg_thinking").checked = !!c.thinking;
      document.getElementById("cfg_auto_low").checked = !!c.auto_approve_low_write;
      document.getElementById("cfg_feishu_enabled").checked = !!c.feishu_enabled;
      document.getElementById("cfg_feishu_app_id").value = c.feishu_app_id || "";
      document.getElementById("cfg_feishu_app_secret").value = "";
      document.getElementById("cfg_feishu_app_secret").placeholder = c.feishu_app_secret_set ? `已配置 (${c.feishu_app_secret})` : "";
      document.getElementById("cfg_feishu_uat").value = "";
      document.getElementById("cfg_feishu_uat").placeholder = c.feishu_user_access_token_set ? `已配置 (${c.feishu_user_access_token})` : "";
      document.getElementById("cfg_feishu_bot").checked = !!c.feishu_bot_enabled;
      document.getElementById("cfg_feishu_bot_mode").value = c.feishu_bot_mode || "long_connection";
      document.getElementById("cfg_feishu_vtoken").value = "";
      document.getElementById("cfg_feishu_vtoken").placeholder = c.feishu_verification_token_set ? `已配置 (${c.feishu_verification_token})` : "";
      document.getElementById("settingsModal").style.display = "flex";
    }

    function closeSettings() { document.getElementById("settingsModal").style.display = "none"; }

    async function copyFeishuPerms() {
      const res = await fetch("/api/feishu/permissions-json");
      const data = await res.json();
      const text = JSON.stringify(data.full, null, 2);
      const msgEl = document.getElementById("feishuQuickMsg");
      try {
        await navigator.clipboard.writeText(text);
        msgEl.textContent = "已复制飞书权限 JSON！请到飞书开放平台「权限管理 → 批量导入/导出权限」粘贴导入。";
      } catch {
        prompt("请手动复制以下飞书权限 JSON：", text);
      }
    }

    async function quickSetupFeishu() {
      const msgEl = document.getElementById("feishuQuickMsg");
      msgEl.textContent = "正在校验飞书凭证并启动长连接...";
      const res = await fetch("/api/feishu/quick-setup", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({
          app_id: document.getElementById("cfg_feishu_app_id").value,
          app_secret: document.getElementById("cfg_feishu_app_secret").value,
          include_docs: true
        })
      });
      const data = await res.json();
      if (!data.ok) {
        msgEl.textContent = "配置失败：" + (data.error || "请检查 App ID / App Secret");
        return;
      }
      document.getElementById("cfg_feishu_enabled").checked = true;
      document.getElementById("cfg_feishu_bot").checked = true;
      document.getElementById("cfg_feishu_bot_mode").value = "long_connection";
      msgEl.textContent = "✅ " + data.token_message + "。" + data.next_step;
      await fetchStatus();
    }

    async function saveSettings() {
      const payload = {
        vault_dir: document.getElementById("cfg_vault_dir").value,
        source_files: document.getElementById("cfg_source_files").value.split(/\r?\n/).map(s => s.trim()).filter(Boolean),
        provider: document.getElementById("cfg_provider").value,
        model: document.getElementById("cfg_model").value,
        api_key: document.getElementById("cfg_api_key").value,
        base_url: document.getElementById("cfg_base_url").value,
        thinking: document.getElementById("cfg_thinking").checked,
        auto_approve_low_write: document.getElementById("cfg_auto_low").checked,
        feishu_enabled: document.getElementById("cfg_feishu_enabled").checked,
        feishu_app_id: document.getElementById("cfg_feishu_app_id").value,
        feishu_app_secret: document.getElementById("cfg_feishu_app_secret").value,
        feishu_user_access_token: document.getElementById("cfg_feishu_uat").value,
        feishu_bot_enabled: document.getElementById("cfg_feishu_bot").checked,
        feishu_bot_mode: document.getElementById("cfg_feishu_bot_mode").value,
        feishu_verification_token: document.getElementById("cfg_feishu_vtoken").value,
      };
      const res = await fetch("/api/config", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload) });
      if (!res.ok) {
        let msg = "保存配置失败（HTTP " + res.status + "）";
        try {
          const err = await res.json();
          if (err && err.error) msg = err.error;
        } catch (_) {}
        alert(msg);
        return;
      }
      closeSettings();
      await fetchStatus();
    }

    function renderExportedFiles(files) {
      const el = document.getElementById("exportedFiles");
      el.innerHTML = "";
      if (!files.length) {
        const empty = document.createElement("div");
        empty.style.cssText = "font-size:12px;color:var(--muted);";
        empty.textContent = "暂无导出文件";
        el.appendChild(empty);
        return;
      }
      for (const f of files) {
        const chip = document.createElement("div");
        chip.className = "file-chip";
        const span = document.createElement("span");
        span.title = String(f.updated || "");
        span.textContent = `${f.filename} (${Math.max(1, Math.round(f.bytes / 1024))}KB)`;
        chip.appendChild(span);
        const url = String(f.download_url || "");
        if (url.startsWith("/api/exports/download/")) {
          const link = document.createElement("a");
          link.href = url;
          link.setAttribute("download", String(f.filename || ""));
          link.style.cssText = "color:var(--accent);text-decoration:none;font-weight:600;";
          link.textContent = "下载";
          chip.appendChild(link);
        }
        el.appendChild(chip);
      }
    }

    function renderUploadedFiles(files) {
      const el = document.getElementById("uploadedFiles");
      el.innerHTML = "";
      if (!files.length) return;
      for (const f of files) {
        const chip = document.createElement("div");
        chip.className = "file-chip";
        const span = document.createElement("span");
        span.title = String(f.path || "");
        span.textContent = `${f.filename} (${Math.max(1, Math.round(f.bytes / 1024))}KB)`;
        const btn = document.createElement("button");
        btn.textContent = "×";
        btn.addEventListener("click", () => removeUploadedFile(f.id));
        chip.appendChild(span);
        chip.appendChild(btn);
        el.appendChild(chip);
      }
    }

    function renderKnowledgeStats(ks) {
      const el = document.getElementById("knowledgeStats");
      if (!el || !ks) return;
      const docs = Number(ks.total_documents || 0);
      const mems = Number((ks.memory && ks.memory.total_memories) || 0);
      const kb = Math.max(0, Math.round(Number(ks.db_size_bytes || 0) / 1024));
      el.textContent = `已索引 ${docs} 篇文档 · ${mems} 条记忆 · DB ${kb} KB`;
    }

    let memoriesReqSeq = 0;

    async function fetchMemories() {
      const el = document.getElementById("memoryList");
      if (!el) return;
      const reqId = ++memoriesReqSeq;
      const res = await fetch("/api/memories?limit=20");
      if (!res.ok || reqId !== memoriesReqSeq) return;
      const data = await res.json();
      if (reqId !== memoriesReqSeq) return;
      const items = data.memories || [];
      el.innerHTML = "";
      if (!items.length) {
        const empty = document.createElement("div");
        empty.style.cssText = "font-size:12px;color:var(--muted);";
        empty.textContent = "暂无长期记忆";
        el.appendChild(empty);
        return;
      }
      for (const m of items) {
        const chip = document.createElement("div");
        chip.className = "file-chip";
        const span = document.createElement("span");
        span.title = `[${m.category}] 重要度 ${m.importance}`;
        const text = String(m.content || "");
        span.textContent = `[${m.category}] ${text.length > 36 ? text.slice(0, 36) + "…" : text}`;
        const btn = document.createElement("button");
        btn.textContent = "×";
        btn.addEventListener("click", () => deleteMemory(m.id));
        chip.appendChild(span);
        chip.appendChild(btn);
        el.appendChild(chip);
      }
    }

    async function addMemoryPrompt() {
      const content = (prompt("输入要长期记住的内容（跨会话生效）：") || "").trim();
      if (!content) return;
      const category = (prompt("分类（preference / fact / project / decision / insight）：", "fact") || "fact").trim();
      const res = await fetch("/api/memories", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({content, category})
      });
      if (res.ok) {
        await fetchStatus();
      } else {
        let errMsg = "保存记忆失败";
        try {
          const errData = await res.json();
          if (errData && errData.error) errMsg = errData.error;
        } catch (_) {}
        alert(errMsg);
      }
    }

    async function deleteMemory(id) {
      const res = await fetch("/api/memories/delete", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({id})
      });
      if (res.ok) {
        await fetchStatus();
      } else {
        let errMsg = "删除记忆失败";
        try {
          const errData = await res.json();
          if (errData && errData.error) errMsg = errData.error;
        } catch (_) {}
        alert(errMsg);
      }
    }

    async function uploadFiles(fileList) {
      if (!fileList || !fileList.length) return;
      const fd = new FormData();
      fd.append("session_id", currentSession);
      for (const f of fileList) fd.append("file", f, f.name);
      document.getElementById("runStatus").textContent = `正在上传并索引 ${fileList.length} 个文件...`;
      const res = await fetch("/api/upload", { method: "POST", body: fd });
      const data = await res.json();
      if (data.uploaded && data.uploaded.length) {
        renderUploadedFiles(data.uploaded_files || []);
        const warn = (data.rejected && data.rejected.length) ? `（忽略 ${data.rejected.length} 个不支持文件）` : "";
        document.getElementById("runStatus").textContent = `已上传并索引 ${data.uploaded.length} 个文件${warn}，可直接提问`;
      } else {
        document.getElementById("runStatus").textContent = `上传失败：${(data.rejected || [data.error || "未知错误"]).join("; ")}`;
      }
    }

    async function removeUploadedFile(id) {
      const res = await fetch("/api/uploads/remove", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({id})
      });
      const data = await res.json();
      renderUploadedFiles(data.uploaded_files || []);
      document.getElementById("runStatus").textContent = "已移除文档并刷新索引";
    }

    const dropZone = document.getElementById("dropZone");
    const mainEl = document.querySelector("main");
    document.getElementById("fileInput").addEventListener("change", e => {
      uploadFiles(e.target.files);
      e.target.value = "";
    });
    for (const target of [dropZone, mainEl]) {
      target.addEventListener("dragover", e => { e.preventDefault(); target.classList.add("drag-over"); });
      target.addEventListener("dragleave", () => target.classList.remove("drag-over"));
      target.addEventListener("drop", e => {
        e.preventDefault();
        target.classList.remove("drag-over");
        if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
          uploadFiles(e.dataTransfer.files);
        }
      });
    }

    const PROVIDER_DEFAULTS = {
      deepseek: { base_url: "https://api.deepseek.com", model: "deepseek-flash" },
      "opencode-go": { base_url: "https://opencode.ai/inference/go/v1", model: "kimi-k3" },
      gemini: { base_url: "https://generativelanguage.googleapis.com/v1beta/openai", model: "gemini-2.5-flash" },
      custom: { base_url: "https://api.openai.com/v1", model: "gpt-4o-mini" },
      demo: { base_url: "", model: "demo-mock" }
    };
    function onProviderChange() {
      const p = document.getElementById("cfg_provider").value;
      const d = PROVIDER_DEFAULTS[p];
      if (!d) return;
      const baseEl = document.getElementById("cfg_base_url");
      const modelEl = document.getElementById("cfg_model");
      if (baseEl) baseEl.value = d.base_url;
      if (modelEl) modelEl.value = d.model;
    }
    async function fetchModelsList() {
      const p = document.getElementById("cfg_provider").value;
      const b = document.getElementById("cfg_base_url").value;
      const hint = document.getElementById("modelsHint");
      hint.textContent = "正在拉取模型列表...";
      try {
        const res = await fetch(`/api/models?provider=${encodeURIComponent(p)}&base_url=${encodeURIComponent(b)}`);
        const data = await res.json();
        const dl = document.getElementById("modelSuggestions");
        const list = data.models || [];
        dl.innerHTML = "";
        for (const m of list) {
          const opt = document.createElement("option");
          opt.value = String(m || "");
          dl.appendChild(opt);
        }
        hint.textContent = list.length ? `已拉取 ${list.length} 个模型，点击上方输入框下拉即可选择。` : `未获取到模型：${data.error || "请先保存 API Key"}`;
      } catch (e) {
        hint.textContent = "拉取失败：" + e;
      }
    }

    function escapeHtml(s) {
      return String(s)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }



    document.getElementById("queryInput").addEventListener("keydown", e => {
      if ((e.ctrlKey || e.metaKey) && e.key === "Enter") sendChat();
    });

    fetchStatus();
  </script>
</body>
</html>
"""


def _detect_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return str(s.getsockname()[0])
    except Exception:
        return ""


async def _serve_forever(args: argparse.Namespace) -> None:
    bind_host = "0.0.0.0" if getattr(args, "lan", False) else args.host
    auth_token = (args.auth_token or os.environ.get("PKM_WEB_AUTH_TOKEN", "")).strip()
    if bind_host not in {"127.0.0.1", "localhost", "::1"} and not auth_token:
        print(
            "[pkm-agent-web] WARNING: 正在监听局域网地址且未配置 --auth-token，强烈建议设置 --auth-token 或 PKM_WEB_AUTH_TOKEN。",
            file=sys.stderr,
            flush=True,
        )
    app = PKMWebApp(
        vault_dir=Path(args.vault) if args.vault else None,
        source_files=[Path(f) for f in (args.files or [])],
        state_dir=Path(args.state_dir),
        host=bind_host,
        port=args.port,
        auth_token=auth_token,
    )
    host, port = await app.start_server()
    ws = app._feishu_ws_info()
    print(f"[pkm-agent-web] Local Web UI: http://127.0.0.1:{port}", flush=True)
    if host in {"0.0.0.0", "::"}:
        lan_ip = _detect_lan_ip()
        if lan_ip:
            print(f"[pkm-agent-web] LAN Web UI:   http://{lan_ip}:{port}", flush=True)
    print(f"[pkm-agent-web] Auth Token:   {'enabled' if auth_token else 'disabled'}", flush=True)
    print(f"[pkm-agent-web] Feishu Long-Connection: {ws['status']} {ws['detail']}", flush=True)
    if getattr(args, "open_browser", False):
        try:
            webbrowser.open(f"http://127.0.0.1:{port}")
        except Exception:
            pass
    try:
        await asyncio.Event().wait()
    finally:
        await app.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(description="pkm-agent Local Web UI & Feishu Long-Connection Bot Server")
    parser.add_argument("--vault", default=None, help="可选：本地文件夹路径（普通目录或 WizNote 镜像，不填则进入纯飞书/文件列表模式）")
    parser.add_argument("--files", nargs="*", default=[], help="可选：直接挂载的本地文件列表（支持 .md/.txt/.pdf/.docx/.pptx）")
    parser.add_argument("--state-dir", default=".agent_state", help="Session、配置与 Trace 存储目录")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1；局域网访问可传 0.0.0.0 或加 --lan）")
    parser.add_argument("--lan", action="store_true", help="快捷开启局域网监听（等价于 --host 0.0.0.0，建议配合 --auth-token）")
    parser.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    parser.add_argument("--auth-token", default="", help="可选：启用访问令牌鉴权（也可通过环境变量 PKM_WEB_AUTH_TOKEN 配置）")
    parser.add_argument("--open-browser", action="store_true", help="启动后自动用默认浏览器打开工作台")
    args = parser.parse_args()
    try:
        asyncio.run(_serve_forever(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
