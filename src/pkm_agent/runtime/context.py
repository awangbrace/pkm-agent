"""Context manager backed by SessionTree: immutable static prefix, DeepSeek reasoning_content, compaction, output offloading."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any

from pkm_agent.models import ToolCall, ToolResult
from pkm_agent.runtime.session import SessionTree


@dataclass(slots=True)
class ContextBudget:
    max_tool_output_chars: int = 8_000
    max_context_chars: int = 96_000
    compact_ratio: float = 0.75
    keep_recent_messages: int = 6


class ContextManager:
    """Maintains a KV-cache-friendly static prefix, offloads oversized outputs, compacts long histories, and syncs to SessionTree."""

    def __init__(
        self,
        system_prompt: str,
        budget: ContextBudget | None = None,
        tmp_dir: Path | None = None,
        session: SessionTree | None = None,
    ) -> None:
        self._system_prompt = system_prompt
        self._budget = budget or ContextBudget()
        self._tmp_dir = tmp_dir or Path(".agent_state/tmp")
        self._session = session
        self._messages: list[dict[str, Any]] = [
            dict(m) for m in (session.get_active_context_messages() if session else [])
        ]

    def _record(self, msg: dict[str, Any]) -> str | None:
        self._messages.append(msg)
        if self._session is not None:
            return self._session.append(msg)
        return None

    def _clear_prior_reasoning_content(self) -> None:
        """Drop reasoning_content from completed prior turns to save input tokens (DeepSeek only needs active chain)."""
        for msg in self._messages:
            if msg.get("role") == "assistant" and "reasoning_content" in msg:
                msg.pop("reasoning_content", None)

    def fork(self, from_node_id: str | None) -> None:
        """Rewind/fork the active branch in SessionTree and reload active messages."""
        if self._session is None:
            raise RuntimeError("ContextManager has no attached SessionTree.")
        self._session.fork(from_node_id)
        self._messages = [dict(m) for m in self._session.get_active_context_messages()]

    def append_user(self, content: str, *, clear_prior_reasoning: bool = True) -> str | None:
        if clear_prior_reasoning:
            self._clear_prior_reasoning_content()
        return self._record({"role": "user", "content": content})

    def append_assistant(
        self,
        content: str,
        tool_calls: list[ToolCall] | None = None,
        reasoning_content: str | None = None,
    ) -> str | None:
        msg: dict[str, Any] = {"role": "assistant", "content": content}
        if reasoning_content is not None:
            msg["reasoning_content"] = reasoning_content
        if tool_calls:
            msg["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": json.dumps(tc.arguments, ensure_ascii=False, sort_keys=True),
                    },
                }
                for tc in tool_calls
            ]
        return self._record(msg)

    def append_tool_result(self, result: ToolResult) -> str:
        text = result.format_for_llm()
        limit = self._budget.max_tool_output_chars
        if len(text) > limit:
            tmp_root = self._tmp_dir.resolve()
            tmp_root.mkdir(parents=True, exist_ok=True)
            safe_id = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(result.call_id)).strip("._") or "tool_output"
            out_file = (tmp_root / f"{safe_id}.txt").resolve()
            if not out_file.is_relative_to(tmp_root):
                raise PermissionError(f"Tool output path escaped tmp dir: {result.call_id}")
            out_file.write_text(text, encoding="utf-8")
            head = text[: limit // 2]
            tail = text[-(limit // 4) :]
            text = (
                f"{head}\n\n... [输出过长已截断，共 {len(text)} 字符；完整内容已落盘至 {out_file}] ...\n\n{tail}"
            )

        self._record(
            {
                "role": "tool",
                "tool_call_id": result.call_id,
                "name": result.tool_name,
                "content": text,
            }
        )
        return text

    def estimate_chars(self) -> int:
        total = len(self._system_prompt)
        for msg in self._messages:
            total += len(str(msg.get("content") or ""))
            total += len(str(msg.get("reasoning_content") or ""))
            if msg.get("tool_calls"):
                total += len(json.dumps(msg["tool_calls"], ensure_ascii=False))
        return total

    def maybe_compact(self) -> bool:
        """Compact older middle messages into a concise digest when context nears budget threshold."""
        threshold = int(self._budget.max_context_chars * self._budget.compact_ratio)
        if self.estimate_chars() < threshold:
            return False

        keep = max(2, self._budget.keep_recent_messages)
        if len(self._messages) <= keep + 1:
            return False

        split_idx = len(self._messages) - keep
        # Never leave an orphaned tool message at the start of the kept tail
        while split_idx > 0 and self._messages[split_idx].get("role") == "tool":
            split_idx -= 1
        if split_idx <= 1:
            return False

        older = self._messages[:split_idx]
        recent = self._messages[split_idx:]

        digest_lines: list[str] = [f"[上下文自动压缩摘要：已折叠较早的 {len(older)} 条对话记录]"]
        for m in older:
            role = m.get("role", "unknown")
            if role == "tool":
                tname = m.get("name", "tool")
                snippet = str(m.get("content") or "").replace("\n", " ")[:120]
                digest_lines.append(f"- tool({tname}): {snippet}")
            elif role == "assistant" and m.get("tool_calls"):
                names = [tc.get("function", {}).get("name", "") for tc in m["tool_calls"]]
                digest_lines.append(f"- assistant 调用工具: {', '.join(names)}")
            else:
                snippet = str(m.get("content") or "").replace("\n", " ")[:160]
                if snippet:
                    digest_lines.append(f"- {role}: {snippet}")

        summary_msg = {"role": "user", "content": "\n".join(digest_lines)}
        self._messages = [summary_msg, *recent]
        if self._session is not None:
            self._session.record_compaction(summary_msg, len(recent))
        return True

    def build_messages(self) -> list[dict[str, Any]]:
        """Always place the immutable system prompt at index 0 for prefix cache reuse."""
        return [{"role": "system", "content": self._system_prompt}, *self._messages]
