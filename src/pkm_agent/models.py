"""Core data contracts shared across LLM, MCP, Context, and Runtime layers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass(slots=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    server_name: str = "pkm"

    def to_openai_tool(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.input_schema,
            },
        }


@dataclass(slots=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(slots=True)
class ToolResult:
    call_id: str
    tool_name: str
    ok: bool
    content: str
    error_hint: str | None = None

    def format_for_llm(self) -> str:
        if self.ok:
            return self.content
        hint = f"\n[修正建议] {self.error_hint}" if self.error_hint else ""
        return f"[工具执行失败: {self.tool_name}] {self.content}{hint}"


@dataclass(slots=True)
class LLMResponse:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    reasoning_content: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_hit_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@dataclass(slots=True)
class AgentConfig:
    max_steps: int = 12
    max_total_tokens: int = 100_000
    max_repeat_calls: int = 2
    state_dir: str = ".agent_state"


@dataclass(slots=True)
class AgentRunResult:
    status: Literal["completed", "max_steps", "budget_exceeded"]
    final_answer: str
    steps_taken: int
    total_tokens: int
    cache_hit_tokens: int
    trace_path: str
