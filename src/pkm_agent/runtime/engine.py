"""Pluggable AgentEngine protocol and registry to decouple entrypoints (Web/Feishu/CLI) from kernel internals."""

from __future__ import annotations

from typing import Callable, Protocol

from pkm_agent.llm.client import LLMClient
from pkm_agent.models import AgentConfig, AgentRunResult
from pkm_agent.runtime.context import ContextManager
from pkm_agent.runtime.guardrails import HITLInterceptor
from pkm_agent.runtime.loop import AgentLoop
from pkm_agent.runtime.skills import SkillLoader
from pkm_agent.tools.mcp_client import MCPClientManager


class AgentEngine(Protocol):
    """Minimal contract any Agent kernel must satisfy to plug into Web UI, Feishu Bot, or CLI."""

    async def run(self, user_goal: str, session_id: str | None = None) -> AgentRunResult: ...


EngineBuilder = Callable[..., AgentEngine]


def _build_react_engine(
    *,
    llm: LLMClient,
    context: ContextManager,
    mcp: MCPClientManager,
    guardrails: HITLInterceptor | None = None,
    config: AgentConfig | None = None,
    skill_loader: SkillLoader | None = None,
) -> AgentEngine:
    return AgentLoop(
        llm=llm,
        context=context,
        mcp=mcp,
        guardrails=guardrails,
        config=config,
        skill_loader=skill_loader,
    )


ENGINE_REGISTRY: dict[str, EngineBuilder] = {
    "react": _build_react_engine,
}


def register_engine(name: str, builder: EngineBuilder) -> None:
    """Register an alternative/upgraded Agent kernel without changing Web, Feishu, or MCP layers."""
    ENGINE_REGISTRY[name.strip().lower()] = builder


def list_engines() -> list[str]:
    return sorted(ENGINE_REGISTRY.keys())


def create_engine(
    engine_name: str = "react",
    *,
    llm: LLMClient,
    context: ContextManager,
    mcp: MCPClientManager,
    guardrails: HITLInterceptor | None = None,
    config: AgentConfig | None = None,
    skill_loader: SkillLoader | None = None,
) -> AgentEngine:
    key = (engine_name or "react").strip().lower()
    builder = ENGINE_REGISTRY.get(key)
    if builder is None:
        raise ValueError(f"Unknown agent engine '{engine_name}'. Available: {list_engines()}")
    return builder(
        llm=llm,
        context=context,
        mcp=mcp,
        guardrails=guardrails,
        config=config,
        skill_loader=skill_loader,
    )
