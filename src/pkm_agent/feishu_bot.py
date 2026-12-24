"""Feishu/Lark Bot Event Bridge (Long-Connection WebSocket + Webhook fallback).

Supports:
- Feishu Open Platform **Long-Connection (WebSocket)** mode via optional `lark-oapi` SDK
  (zero public IP / zero domain / zero frp required!).
- Webhook `url_verification` challenge handshake & `verification_token` validation (fallback).
- `im.message.receive_v1` idempotent deduplication by `message_id` (and `event_id`).
- Incoming `text` AND `file` messages (downloads PDF/DOCX/PPTX/MD/TXT into shared `uploads/`).
- Outgoing `text` replies AND automatic `file` attachment replies when `exports/` gains new files.
- Direct in-chat HITL commands (`/approve <id>`, `/reject <id> [reason]`, `/new`, `/status`).
"""

from __future__ import annotations

import asyncio
from collections import deque
import hmac
import importlib
import json
from pathlib import Path
import re
import threading
from typing import Any, Awaitable, Callable
import urllib.request
import uuid

from pkm_agent.mcp_server.feishu_server import FeishuAPIClient


MENTION_RE = re.compile(r"@_user_\d+\s*")
MAX_FEISHU_FILE_BYTES = 25 * 1024 * 1024  # 25 MB


def _feishu_upload_file_type(suffix: str) -> str:
    return {
        ".pdf": "pdf",
        ".doc": "doc",
        ".docx": "doc",
        ".xls": "xls",
        ".xlsx": "xls",
        ".ppt": "ppt",
        ".pptx": "ppt",
    }.get(suffix.lower(), "stream")


def _encode_multipart(fields: dict[str, str], file_field: str, filename: str, data: bytes) -> tuple[bytes, str]:
    """Zero-dependency multipart/form-data encoder for Feishu /im/v1/files."""
    boundary = f"----pkmagent{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for key, val in fields.items():
        chunks.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
            f"{val}\r\n".encode("utf-8")
        )
    safe_name = filename.replace('"', "_")
    chunks.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{file_field}"; filename="{safe_name}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
    )
    chunks.append(data)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _parse_message_fields(
    msg_type: str, raw_content: str, event_id: str, chat_id: str, message_id: str
) -> dict[str, str] | None:
    if not chat_id:
        return None
    if msg_type == "text":
        try:
            text = str(json.loads(raw_content).get("text") or "")
        except json.JSONDecodeError:
            text = raw_content
        if not text.strip():
            return None
        return {
            "event_id": event_id,
            "chat_id": chat_id,
            "message_id": message_id,
            "message_type": "text",
            "text": text,
        }
    if msg_type == "file":
        try:
            parsed = json.loads(raw_content)
        except json.JSONDecodeError:
            return None
        file_key = str(parsed.get("file_key") or "").strip()
        file_name = str(parsed.get("file_name") or "").strip() or f"{file_key}.bin"
        if not file_key:
            return None
        return {
            "event_id": event_id,
            "chat_id": chat_id,
            "message_id": message_id,
            "message_type": "file",
            "file_key": file_key,
            "file_name": file_name,
        }
    return None


def extract_p2_message(data: Any) -> dict[str, str] | None:
    """Extract normalized text or file message fields from a lark-oapi P2ImMessageReceiveV1 object."""
    event = getattr(data, "event", None)
    if event is None:
        return None
    sender = getattr(event, "sender", None)
    if getattr(sender, "sender_type", "") == "app":
        return None
    message = getattr(event, "message", None)
    if message is None:
        return None

    header = getattr(data, "header", None)
    return _parse_message_fields(
        msg_type=str(getattr(message, "message_type", "") or ""),
        raw_content=str(getattr(message, "content", "") or "{}"),
        event_id=str(getattr(header, "event_id", "") or ""),
        chat_id=str(getattr(message, "chat_id", "") or ""),
        message_id=str(getattr(message, "message_id", "") or ""),
    )



def build_hitl_approval_card(
    approval_id: str,
    tool_name: str,
    risk: str,
    preview: str,
    resolved_status: str = "",
) -> dict[str, Any]:
    """Build a Feishu Interactive Card for one-tap HITL approve/reject (or resolved state)."""
    if resolved_status == "approved":
        header_title = f"✅ 已批准执行 #{approval_id}"
        header_template = "green"
    elif resolved_status == "rejected":
        header_title = f"❌ 已拒绝执行 #{approval_id}"
        header_template = "grey"
    else:
        header_title = f"🔐 安全审批请求 #{approval_id}"
        header_template = "orange"

    clipped_preview = preview if len(preview) <= 420 else preview[:420] + "\n..."
    elements: list[dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": (
                f"**工具**：`{tool_name}`\n"
                f"**风险级别**：`{risk}`\n"
                f"**参数预览**：\n```json\n{clipped_preview}\n```"
            ),
        }
    ]
    if resolved_status == "approved":
        elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": "已批准，Agent 继续执行中。"}]})
    elif resolved_status == "rejected":
        elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": "已拒绝该写操作，反馈已回传 Agent。"}]})
    else:
        elements.append(
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "✅ 批准放行"},
                        "type": "primary",
                        "value": {
                            "action": "approve",
                            "approval_id": approval_id,
                            "tool_name": tool_name,
                            "risk": risk,
                            "preview": clipped_preview,
                        },
                    },
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "❌ 拒绝执行"},
                        "type": "danger",
                        "value": {
                            "action": "reject",
                            "approval_id": approval_id,
                            "tool_name": tool_name,
                            "risk": risk,
                            "preview": clipped_preview,
                        },
                    },
                ],
            }
        )
        elements.append(
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": f"也可直接回复 /approve {approval_id} 或 /reject {approval_id} 原因（Web 端亦可审批）",
                    }
                ],
            }
        )

    return {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": header_title}, "template": header_template},
        "elements": elements,
    }


class FeishuBotBridge:
    """Bridges Feishu Bot events (WebSocket Long-Connection or Webhook) to pkm-agent's async runtime."""

    def __init__(
        self,
        run_agent_fn: Callable[[str, str], Awaitable[str]],
        resolve_approval_fn: Callable[[str, bool, str], bool],
        status_fn: Callable[[], str],
        reset_session_fn: Callable[[str], str],
        get_config_fn: Callable[[], dict[str, Any]],
        reply_fn: Callable[[str, str, str], Awaitable[None]] | None = None,
        save_file_fn: Callable[[str, list[tuple[str, bytes]]], Awaitable[tuple[list[dict[str, Any]], list[str]]]]
        | None = None,
        download_file_fn: Callable[[str, str], Awaitable[bytes]] | None = None,
        send_file_fn: Callable[[str, str, Path], Awaitable[None]] | None = None,
        send_card_fn: Callable[[str, str, dict[str, Any]], Awaitable[None]] | None = None,
        exports_snapshot_fn: Callable[[], dict[Path, float]] | None = None,
        get_approval_fn: Callable[[str], dict[str, Any] | None] | None = None,
    ) -> None:
        self._run_agent_fn = run_agent_fn
        self._resolve_approval_fn = resolve_approval_fn
        self._status_fn = status_fn
        self._reset_session_fn = reset_session_fn
        self._get_config_fn = get_config_fn
        self._custom_reply_fn = reply_fn
        self._save_file_fn = save_file_fn
        self._custom_download_file_fn = download_file_fn
        self._custom_send_file_fn = send_file_fn
        self._custom_send_card_fn = send_card_fn
        self._exports_snapshot_fn = exports_snapshot_fn
        self._get_approval_fn = get_approval_fn

        self._seen_keys: set[str] = set()
        self._seen_order: deque[str] = deque()
        self._chat_locks: dict[str, asyncio.Lock] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()

    def _build_client(self) -> FeishuAPIClient:
        cfg = self._get_config_fn()
        return FeishuAPIClient(
            app_id=cfg.get("feishu_app_id", ""),
            app_secret=cfg.get("feishu_app_secret", ""),
            user_access_token=cfg.get("feishu_user_access_token", ""),
        )

    def mark_seen(self, message_id: str = "", event_id: str = "") -> bool:
        """Idempotent dedup preferring message_id (per Feishu docs), falling back to event_id."""
        key = f"msg:{message_id}" if message_id else (f"ev:{event_id}" if event_id else "")
        if not key:
            return True
        if key in self._seen_keys:
            return False
        self._seen_keys.add(key)
        self._seen_order.append(key)
        while len(self._seen_order) > 500:
            old = self._seen_order.popleft()
            self._seen_keys.discard(old)
        return True

    async def send_reply(self, chat_id: str, message_id: str, text: str) -> None:
        """Reply with a Feishu text message using tenant_access_token (or injected mock in tests)."""
        if self._custom_reply_fn is not None:
            await self._custom_reply_fn(chat_id, message_id, text)
            return

        client = self._build_client()
        clipped = text if len(text) <= 4500 else text[:4450] + "\n\n...(内容较长，完整结果请查看 Web 端)"
        payload = {
            "msg_type": "text",
            "content": json.dumps({"text": clipped}, ensure_ascii=False),
        }

        def _send_sync() -> None:
            token = client.get_access_token()
            if message_id:
                client._http_json("POST", f"/im/v1/messages/{message_id}/reply", body=payload, token=token)
            else:
                client._http_json(
                    "POST",
                    "/im/v1/messages?receive_id_type=chat_id",
                    body={"receive_id": chat_id, **payload},
                    token=token,
                )

        await asyncio.to_thread(_send_sync)

    async def send_card(self, chat_id: str, message_id: str, card: dict[str, Any]) -> None:
        """Send a Feishu Interactive Card (msg_type='interactive'), falling back to text mock if injected."""
        if self._custom_send_card_fn is not None:
            await self._custom_send_card_fn(chat_id, message_id, card)
            return
        if self._custom_reply_fn is not None:
            title = str(((card.get("header") or {}).get("title") or {}).get("content") or "审批请求")
            await self._custom_reply_fn(chat_id, message_id, title)
            return

        client = self._build_client()
        payload = {
            "msg_type": "interactive",
            "content": json.dumps(card, ensure_ascii=False),
        }

        def _send_sync() -> None:
            token = client.get_access_token()
            if message_id:
                client._http_json("POST", f"/im/v1/messages/{message_id}/reply", body=payload, token=token)
            else:
                client._http_json(
                    "POST",
                    "/im/v1/messages?receive_id_type=chat_id",
                    body={"receive_id": chat_id, **payload},
                    token=token,
                )

        await asyncio.to_thread(_send_sync)

    def handle_card_action(self, action_value: dict[str, Any]) -> dict[str, Any]:
        """Resolve HITL approval from a Feishu interactive card button click and return toast + updated card."""
        action = str(action_value.get("action") or "").strip().lower()
        approval_id = str(action_value.get("approval_id") or "").strip()

        if not approval_id or action not in {"approve", "reject"}:
            return {"toast": {"type": "warning", "content": "无效的审批卡片操作"}}

        if self._get_approval_fn is not None:
            server_meta = self._get_approval_fn(approval_id)
            if server_meta is not None:
                tool_name = str(server_meta.get("tool_name") or "tool")
                risk = str(server_meta.get("risk") or "high_risk")
                preview = str(server_meta.get("preview") or "")
            else:
                tool_name = "tool"
                risk = "high_risk"
                preview = ""
        else:
            tool_name = str(action_value.get("tool_name") or "tool")
            risk = str(action_value.get("risk") or "high_risk")
            preview = str(action_value.get("preview") or "")

        approved = action == "approve"
        reason = "" if approved else "飞书交互卡片拒绝执行该写操作。"
        ok = self._resolve_approval_fn(approval_id, approved, reason)
        if not ok:
            return {"toast": {"type": "info", "content": f"审批项 #{approval_id} 已处理或已过期"}}

        status = "approved" if approved else "rejected"
        updated_card = build_hitl_approval_card(
            approval_id=approval_id,
            tool_name=tool_name,
            risk=risk,
            preview=preview,
            resolved_status=status,
        )
        return {
            "toast": {
                "type": "success" if approved else "warning",
                "content": f"已批准 #{approval_id}，Agent 继续执行中" if approved else f"已拒绝 #{approval_id}",
            },
            "card": {"type": "raw", "data": updated_card},
        }

    async def download_message_file(self, message_id: str, file_key: str) -> bytes:
        """Download a user-uploaded file from a Feishu message via im/v1/messages/.../resources."""
        if self._custom_download_file_fn is not None:
            return await self._custom_download_file_fn(message_id, file_key)

        client = self._build_client()

        def _download_sync() -> bytes:
            token = client.get_access_token()
            url = f"{client.base_url}/im/v1/messages/{message_id}/resources/{file_key}?type=file"
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"}, method="GET")
            with urllib.request.urlopen(req, timeout=client.timeout) as resp:
                data = resp.read(MAX_FEISHU_FILE_BYTES + 1)
            if len(data) > MAX_FEISHU_FILE_BYTES:
                raise ValueError("文件超过 25 MB 限制")
            return data

        return await asyncio.to_thread(_download_sync)

    async def send_file(self, chat_id: str, message_id: str, file_path: Path) -> None:
        """Upload a local exported file to Feishu (/im/v1/files) and send it back in chat."""
        if self._custom_send_file_fn is not None:
            await self._custom_send_file_fn(chat_id, message_id, file_path)
            return

        client = self._build_client()

        def _upload_and_send_sync() -> None:
            raw_bytes = file_path.read_bytes()
            if len(raw_bytes) > MAX_FEISHU_FILE_BYTES:
                raise ValueError(f"导出文件 {file_path.name} 超过 25 MB，请到 Web 端下载。")
            token = client.get_access_token()
            body, ctype = _encode_multipart(
                fields={
                    "file_type": _feishu_upload_file_type(file_path.suffix),
                    "file_name": file_path.name,
                },
                file_field="file",
                filename=file_path.name,
                data=raw_bytes,
            )
            req = urllib.request.Request(
                f"{client.base_url}/im/v1/files",
                data=body,
                headers={"Authorization": f"Bearer {token}", "Content-Type": ctype},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=client.timeout) as resp:
                uploaded = json.loads(resp.read().decode("utf-8"))
            if uploaded.get("code", 0) != 0:
                raise RuntimeError(f"Feishu file upload error {uploaded.get('code')}: {uploaded.get('msg')}")
            file_key = str((uploaded.get("data") or {}).get("file_key") or "")
            if not file_key:
                raise RuntimeError("Feishu /im/v1/files returned empty file_key")

            payload = {
                "msg_type": "file",
                "content": json.dumps({"file_key": file_key}, ensure_ascii=False),
            }
            if message_id:
                client._http_json("POST", f"/im/v1/messages/{message_id}/reply", body=payload, token=token)
            else:
                client._http_json(
                    "POST",
                    "/im/v1/messages?receive_id_type=chat_id",
                    body={"receive_id": chat_id, **payload},
                    token=token,
                )

        await asyncio.to_thread(_upload_and_send_sync)

    @staticmethod
    def _session_id_for_chat(chat_id: str) -> str:
        return f"feishu_{re.sub(r'[^a-zA-Z0-9_-]+', '_', chat_id)}"

    async def handle_incoming_file(
        self, chat_id: str, message_id: str, file_key: str, file_name: str
    ) -> str:
        """Download an incoming Feishu file message into shared uploads/ and trigger indexing."""
        session_id = self._session_id_for_chat(chat_id)
        if self._save_file_fn is None:
            reply = f"当前未启用文件入库功能，请将 `{file_name}` 上传到 Web 端。"
            await self.send_reply(chat_id, message_id, reply)
            return reply

        lock = self._chat_locks.setdefault(chat_id, asyncio.Lock())
        async with lock:
            try:
                blob = await self.download_message_file(message_id, file_key)
                saved, rejected = await self._save_file_fn(session_id, [(file_name, blob)])
                if saved:
                    info = saved[0]
                    size_kb = max(1, round(int(info.get("bytes", len(blob))) / 1024))
                    reply = (
                        f"已接收并索引文件 `{info['filename']}`（{size_kb} KB，Web 端与飞书端已同步）。\n"
                        f"现在你可以直接让我总结内容、整理归档到飞书文档，或导出为 Word / PPT / Markdown。"
                    )
                else:
                    reason = "; ".join(rejected) if rejected else "不支持的文件格式或超过 25 MB"
                    reply = f"文件 `{file_name}` 无法入库：{reason}"
            except Exception as exc:
                reply = f"接收文件 `{file_name}` 失败：{type(exc).__name__}: {exc}"
            await self.send_reply(chat_id, message_id, reply)
            return reply

    async def handle_incoming_message(self, chat_id: str, message_id: str, raw_text: str) -> str:
        """Process a single incoming Feishu text message (shared by WebSocket and Webhook)."""
        text = MENTION_RE.sub("", raw_text or "").strip()
        if not text:
            return ""

        session_id = self._session_id_for_chat(chat_id)

        # Fast-path control commands (never blocked by active chat lock so /approve works mid-run)
        if text.startswith("/approve "):
            approval_id = text.split(maxsplit=1)[1].strip()
            ok = self._resolve_approval_fn(approval_id, True, "")
            reply = f"已批准操作 `{approval_id}`，Agent 继续执行中。" if ok else f"未找到待审批项 `{approval_id}`。"
            await self.send_reply(chat_id, message_id, reply)
            return reply

        if text.startswith("/reject "):
            parts = text.split(maxsplit=2)
            approval_id = parts[1].strip() if len(parts) > 1 else ""
            reason = parts[2].strip() if len(parts) > 2 else "飞书端拒绝执行该写操作。"
            ok = self._resolve_approval_fn(approval_id, False, reason)
            reply = f"已拒绝操作 `{approval_id}`（反馈已回传 Agent）。" if ok else f"未找到待审批项 `{approval_id}`。"
            await self.send_reply(chat_id, message_id, reply)
            return reply

        if text == "/status":
            reply = self._status_fn()
            await self.send_reply(chat_id, message_id, reply)
            return reply

        if text == "/new":
            reply = self._reset_session_fn(session_id)
            await self.send_reply(chat_id, message_id, reply)
            return reply

        lock = self._chat_locks.setdefault(chat_id, asyncio.Lock())
        async with lock:
            before_exports = self._exports_snapshot_fn() if self._exports_snapshot_fn else {}
            try:
                answer = await self._run_agent_fn(session_id, text)
            except Exception as exc:
                answer = f"执行出错：{type(exc).__name__}: {exc}"
            await self.send_reply(chat_id, message_id, answer)

            if self._exports_snapshot_fn is not None:
                after_exports = self._exports_snapshot_fn()
                new_files = [
                    fp for fp, mtime in after_exports.items() if before_exports.get(fp, -1.0) < mtime
                ]
                for fp in sorted(new_files, key=lambda p: after_exports[p]):
                    try:
                        await self.send_file(chat_id, message_id, fp)
                    except Exception as exc:
                        await self.send_reply(
                            chat_id,
                            message_id,
                            f"导出文件 `{fp.name}` 回传飞书失败（{type(exc).__name__}: {exc}），可直接到 Web 端下载。",
                        )
            return answer

    def _schedule_parsed(self, parsed: dict[str, str]) -> None:
        if parsed["message_type"] == "file":
            coro = self.handle_incoming_file(
                parsed["chat_id"], parsed["message_id"], parsed["file_key"], parsed["file_name"]
            )
        else:
            coro = self.handle_incoming_message(parsed["chat_id"], parsed["message_id"], parsed["text"])
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    def handle_webhook_payload(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Handle Feishu Event Subscription HTTP POST synchronously (<50ms) and dispatch async work."""
        cfg = self._get_config_fn()
        expected_token = str(cfg.get("feishu_verification_token") or "").strip()

        if payload.get("type") == "url_verification":
            if expected_token and not hmac.compare_digest(str(payload.get("token") or ""), expected_token):
                return 403, {"error": "Invalid verification token"}
            return 200, {"challenge": payload.get("challenge", "")}

        header = payload.get("header") or {}
        if expected_token:
            req_token = str(header.get("token") or payload.get("token") or "")
            if not hmac.compare_digest(req_token, expected_token):
                return 403, {"error": "Invalid verification token"}

        if not cfg.get("feishu_bot_enabled", True):
            return 200, {"code": 0, "msg": "feishu_bot_disabled"}

        # Support Feishu Interactive Card button callback (v2 card.action.trigger or legacy action payload)
        event_type = header.get("event_type", "")
        if event_type == "card.action.trigger" or ("action" in payload and not event_type):
            action_obj = ((payload.get("event") or {}).get("action") if event_type else payload.get("action")) or {}
            action_val = action_obj.get("value") if isinstance(action_obj, dict) else {}
            if isinstance(action_val, str):
                try:
                    action_val = json.loads(action_val)
                except json.JSONDecodeError:
                    action_val = {}
            return 200, self.handle_card_action(action_val if isinstance(action_val, dict) else {})

        if event_type != "im.message.receive_v1":
            return 200, {"code": 0, "msg": f"ignored_{event_type or 'unknown'}"}

        event = payload.get("event") or {}
        message = event.get("message") or {}
        sender = event.get("sender") or {}
        if sender.get("sender_type") == "app":
            return 200, {"code": 0, "msg": "self_message_ignored"}

        msg_type = str(message.get("message_type") or "")
        if msg_type not in {"text", "file"}:
            return 200, {"code": 0, "msg": "unsupported_message_type_ignored"}

        event_id = str(header.get("event_id") or "")
        message_id = str(message.get("message_id") or "")
        if not self.mark_seen(message_id=message_id, event_id=event_id):
            return 200, {"code": 0, "msg": "duplicate_ignored"}

        parsed = _parse_message_fields(
            msg_type=msg_type,
            raw_content=str(message.get("content") or "{}"),
            event_id=event_id,
            chat_id=str(message.get("chat_id") or ""),
            message_id=message_id,
        )
        if not parsed:
            return 200, {"code": 0, "msg": "empty_message"}

        self._schedule_parsed(parsed)
        return 200, {"code": 0, "msg": "accepted"}


class FeishuLongConnectionRunner:
    """Runs Feishu's official lark-oapi WebSocket client in a dedicated background daemon thread."""

    def __init__(self, bridge: FeishuBotBridge, main_loop: asyncio.AbstractEventLoop) -> None:
        self._bridge = bridge
        self._main_loop = main_loop
        self._thread: threading.Thread | None = None
        self._ws_client: Any = None
        self._ws_loop: asyncio.AbstractEventLoop | None = None
        self._connect_timer: threading.Timer | None = None
        self._generation: int = 0
        self._active_creds: tuple[str, str] | None = None
        self.status: str = "stopped"
        self.detail: str = ""

    def start(self, app_id: str, app_secret: str) -> str:
        app_id = app_id.strip()
        app_secret = app_secret.strip()
        if not app_id or not app_secret:
            self.status = "missing_credentials"
            self.detail = "请先配置 FEISHU_APP_ID 和 FEISHU_APP_SECRET"
            return self.status

        if self._thread is not None and self._thread.is_alive() and self._active_creds == (app_id, app_secret):
            return self.status

        if self._thread is not None and self._thread.is_alive():
            self.stop()

        try:
            lark = importlib.import_module("lark_oapi")
        except ImportError:
            self.status = "missing_lark_oapi"
            self.detail = "未安装 lark-oapi，请运行: pip install lark-oapi"
            return self.status

        self._generation += 1
        gen = self._generation

        def _mark_connected() -> None:
            if gen == self._generation and self.status == "starting":
                self.status = "connected"
                self.detail = f"长连接已启动，等待首条事件确认 (app_id={app_id[:8]}...)"

        def _on_p2_message(data: Any) -> None:
            if gen != self._generation:
                return
            _mark_connected()
            parsed = extract_p2_message(data)
            if not parsed:
                return
            if not self._bridge.mark_seen(message_id=parsed["message_id"], event_id=parsed["event_id"]):
                return
            if parsed["message_type"] == "file":
                coro = self._bridge.handle_incoming_file(
                    parsed["chat_id"], parsed["message_id"], parsed["file_key"], parsed["file_name"]
                )
            else:
                coro = self._bridge.handle_incoming_message(
                    parsed["chat_id"], parsed["message_id"], parsed["text"]
                )
            asyncio.run_coroutine_threadsafe(coro, self._main_loop)

        def _on_p2_card_action(data: Any) -> Any:
            if gen != self._generation:
                return {"toast": {"type": "info", "content": "连接已切换，请重试"}}
            _mark_connected()
            ev = getattr(data, "event", None)
            act = getattr(ev, "action", None)
            val = getattr(act, "value", None) or {}
            if isinstance(val, str):
                try:
                    val = json.loads(val)
                except json.JSONDecodeError:
                    val = {}
            resp_dict = self._bridge.handle_card_action(val if isinstance(val, dict) else {})
            card_resp_cls = getattr(
                getattr(getattr(getattr(lark, "event", None), "callback", None), "model", None),
                "p2_card_action_trigger",
                None,
            )
            resp_ctor = getattr(card_resp_cls, "P2CardActionTriggerResponse", None)
            if resp_ctor is not None:
                return resp_ctor(resp_dict)
            return resp_dict

        builder = lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(_on_p2_message)
        if hasattr(builder, "register_p2_card_action_trigger"):
            builder = builder.register_p2_card_action_trigger(_on_p2_card_action)
        event_handler = builder.build()
        log_level = getattr(getattr(lark, "LogLevel", None), "INFO", None)
        ws_kwargs: dict[str, Any] = {"event_handler": event_handler}
        if log_level is not None:
            ws_kwargs["log_level"] = log_level
        ws_client = lark.ws.Client(app_id, app_secret, **ws_kwargs)
        self._ws_client = ws_client

        def _run_ws() -> None:
            ws_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(ws_loop)
            timer: threading.Timer | None = None
            if gen == self._generation:
                self._ws_loop = ws_loop
                self.status = "starting"
                self.detail = f"正在建立飞书长连接 (app_id={app_id[:8]}...)"
            try:
                if gen == self._generation:
                    ws_loop.call_later(0.25, _mark_connected)
                    timer = threading.Timer(0.5, _mark_connected)
                    timer.daemon = True
                    self._connect_timer = timer
                    timer.start()
                    ws_client.start()
                    if gen == self._generation:
                        self.status = "stopped"
                        self.detail = "飞书长连接已退出"
            except Exception as exc:
                if gen == self._generation:
                    self.status = "error"
                    self.detail = f"{type(exc).__name__}: {exc}"
            finally:
                if timer is not None:
                    timer.cancel()
                if self._connect_timer is timer:
                    self._connect_timer = None
                if self._ws_loop is ws_loop:
                    self._ws_loop = None
                try:
                    ws_loop.close()
                except Exception:
                    pass

        self._active_creds = (app_id, app_secret)
        self.status = "starting"
        self.detail = "正在建立飞书 WebSocket 长连接..."
        self._thread = threading.Thread(target=_run_ws, name="feishu-ws-client", daemon=True)
        self._thread.start()
        return self.status

    def stop(self) -> None:
        self._generation += 1
        timer = self._connect_timer
        ws_client = self._ws_client
        ws_loop = self._ws_loop
        self._connect_timer = None
        self._ws_client = None
        self._ws_loop = None
        self._active_creds = None
        self.status = "stopped"
        self.detail = "飞书长连接未启用"
        if timer is not None:
            timer.cancel()
        if ws_client is not None:
            disconnect = getattr(ws_client, "disconnect", None) or getattr(ws_client, "stop", None)
            if callable(disconnect):
                try:
                    res = disconnect()
                    if asyncio.iscoroutine(res) and ws_loop is not None and ws_loop.is_running():
                        asyncio.run_coroutine_threadsafe(res, ws_loop)
                except Exception:
                    pass
        if ws_loop is not None and ws_loop.is_running():
            try:
                ws_loop.call_soon_threadsafe(ws_loop.stop)
            except Exception:
                pass
