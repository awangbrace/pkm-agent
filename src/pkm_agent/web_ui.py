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
import sys
from typing import Any
import urllib.parse
import uuid
import webbrowser

from pkm_agent._packaging import frozen_bundle_dir, mcp_server_command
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
from pkm_agent.memory import VALID_MEMORY_CATEGORIES, MemoryStore, read_memory_stats
from pkm_agent.models import AgentConfig, ToolCall
from pkm_agent.runtime.context import ContextManager
from pkm_agent.runtime.guardrails import ApprovalDecision, HITLInterceptor, RiskLevel
from pkm_agent.runtime.engine import create_engine, list_engines
from pkm_agent.runtime.session import SessionTree
from pkm_agent.runtime.skills import PromptTemplateLoader, SkillLoader, default_repo_dir
from pkm_agent.mcp_server.exporter import SUPPORTED_EXPORT_FORMATS
from pkm_agent.mcp_server.indexer import read_knowledge_stats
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


def _parse_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        norm = val.strip().lower()
        if norm in {"1", "true", "yes", "on", "y"}:
            return True
        if norm in {"0", "false", "no", "off", "n", ""}:
            return False
        return default
    return bool(val)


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
        bool_defaults = {k: bool(v) for k, v in defaults.items() if isinstance(v, bool)}
        if self.config_file.is_file():
            try:
                saved = json.loads(self.config_file.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    defaults.update(saved)
            except (json.JSONDecodeError, OSError):
                pass
        for key, orig_default in bool_defaults.items():
            defaults[key] = _parse_bool(defaults.get(key), default=orig_default)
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
                self._data[key] = _parse_bool(val, default=bool(self._data[key]))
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

    def get_pending(self, approval_id: str) -> dict[str, Any] | None:
        item = self.pending.get(approval_id)
        return item.to_dict() if item is not None else None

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
        self._session_sys_memory: dict[str, str] = {}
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
            get_approval_fn=self.approval_handler.get_pending,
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

    def _invalidate_memory_prompt_cache(self, session_id: str | None = None) -> None:
        if session_id is None:
            self._session_sys_memory.clear()
        else:
            self._session_sys_memory.pop(session_id, None)

    def _load_memory_prompt_summary(self) -> str:
        with self._open_memory_store() as ms:
            return ms.build_prompt_summary()

    def _get_knowledge_stats(self) -> dict[str, Any]:
        db_file = self._knowledge_db_path()
        mirror_path = self._effective_workspace_dir() / "memory" / "MEMORY.md"
        doc_stats = read_knowledge_stats(db_file)
        mem_stats = read_memory_stats(db_file, mirror_path=mirror_path)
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
            self._invalidate_memory_prompt_cache()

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
        self._invalidate_memory_prompt_cache(session_id)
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
                if session_id not in self._session_sys_memory:
                    summary = await asyncio.to_thread(self._load_memory_prompt_summary)
                    if len(self._session_sys_memory) >= 256:
                        oldest_key = next(iter(self._session_sys_memory))
                        self._session_sys_memory.pop(oldest_key, None)
                    self._session_sys_memory[session_id] = summary
                mem_summary = self._session_sys_memory[session_id]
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
            self._invalidate_memory_prompt_cache()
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
            if deleted:
                self._invalidate_memory_prompt_cache()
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
                self._invalidate_memory_prompt_cache(sid)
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
            if _parse_bool(body.get("sync"), default=False):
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
                approved=_parse_bool(body.get("approved"), default=False),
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
            include_docs = _parse_bool(payload.get("include_docs"), default=True)
            skip_verify = _parse_bool(payload.get("skip_verify"), default=False)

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



def _load_web_ui_html() -> str:
    """Load the static Web UI HTML from package assets (source tree, wheel, or PyInstaller bundle)."""
    candidates: list[Path] = [Path(__file__).resolve().parent / "web_assets" / "index.html"]
    bundle = frozen_bundle_dir()
    if bundle is not None:
        candidates.append(bundle / "pkm_agent" / "web_assets" / "index.html")
        candidates.append(bundle / "web_assets" / "index.html")
    for cand in candidates:
        if cand.is_file():
            return cand.read_text(encoding="utf-8")
    try:
        from importlib.resources import files

        return files("pkm_agent").joinpath("web_assets/index.html").read_text(encoding="utf-8")
    except Exception as exc:
        raise FileNotFoundError("Bundled web_assets/index.html not found") from exc


WEB_UI_HTML: str = _load_web_ui_html()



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
            "[pkm-agent-web] WARNING: 正在监听局域网地址且未配置 --auth-token，强烈建议设置 --auth-token（或 PKM_WEB_AUTH_TOKEN）并在使用飞书 Webhook 时配置 feishu_verification_token。",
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
