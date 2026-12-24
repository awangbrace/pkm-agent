"""ReAct Agent Loop with HITL guardrails, progressive SkillLoader, circuit breakers, cache tracking, and JSONL tracing."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any

from pkm_agent.llm.client import LLMClient
from pkm_agent.models import AgentConfig, AgentRunResult, ToolCall, ToolResult
from pkm_agent.runtime.context import ContextManager
from pkm_agent.runtime.guardrails import HITLInterceptor, RiskLevel
from pkm_agent.runtime.skills import SkillLoader
from pkm_agent.tools.mcp_client import MCPClientManager


class AgentLoop:
    def __init__(
        self,
        llm: LLMClient,
        context: ContextManager,
        mcp: MCPClientManager,
        guardrails: HITLInterceptor | None = None,
        config: AgentConfig | None = None,
        skill_loader: SkillLoader | None = None,
    ) -> None:
        self.llm = llm
        self.context = context
        self.mcp = mcp
        self.guardrails = guardrails
        self.config = config or AgentConfig()
        self.skill_loader = skill_loader

    def _trace_event(self, trace_file: Path, event_type: str, data: dict[str, Any]) -> None:
        trace_file.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": event_type,
            **data,
        }
        with trace_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    @staticmethod
    def _call_signature(call: ToolCall) -> str:
        raw = f"{call.name}:{json.dumps(call.arguments, sort_keys=True, ensure_ascii=False)}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]

    async def _invoke_tool(self, call: ToolCall) -> ToolResult:
        if call.name == "load_skill" and self.skill_loader is not None:
            skill_name = str(call.arguments.get("skill_name") or "").strip()
            text, is_err = self.skill_loader.load_skill(skill_name)
            return ToolResult(
                call_id=call.id,
                tool_name=call.name,
                ok=not is_err,
                content=text,
                error_hint="请从可用技能列表中选择正确的 skill_name。" if is_err else None,
            )
        return await self.mcp.call_tool(call.id, call.name, call.arguments)

    async def _execute_calls_with_guardrails(
        self,
        calls: list[ToolCall],
        trace_file: Path,
        step: int,
    ) -> list[ToolResult]:
        approved_readonly: list[tuple[int, ToolCall]] = []
        approved_writes: list[tuple[int, ToolCall]] = []
        results_by_idx: dict[int, ToolResult] = {}

        for idx, tc in enumerate(calls):
            if self.guardrails is not None:
                risk = self.guardrails.classify(tc)
                decision = await self.guardrails.gate(tc)
                self._trace_event(
                    trace_file,
                    "hitl_gate",
                    {
                        "step": step,
                        "tool": tc.name,
                        "risk": risk.value,
                        "approved": decision.approved,
                        "feedback": decision.feedback,
                    },
                )
                if not decision.approved:
                    results_by_idx[idx] = ToolResult(
                        call_id=tc.id,
                        tool_name=tc.name,
                        ok=False,
                        content="操作未获人工批准（HITL 拦截）。",
                        error_hint=decision.feedback or "请根据用户要求调整参数或改为只读操作。",
                    )
                    continue
                if risk == RiskLevel.READ_ONLY:
                    approved_readonly.append((idx, tc))
                else:
                    approved_writes.append((idx, tc))
            else:
                approved_readonly.append((idx, tc))

        if approved_readonly:
            ro_results = await asyncio.gather(*(self._invoke_tool(tc) for _, tc in approved_readonly))
            for (idx, _), res in zip(approved_readonly, ro_results):
                results_by_idx[idx] = res

        for idx, tc in approved_writes:
            results_by_idx[idx] = await self._invoke_tool(tc)

        return [results_by_idx[i] for i in range(len(calls))]

    async def run(self, user_goal: str, session_id: str | None = None) -> AgentRunResult:
        sid = session_id or datetime.now().strftime("%Y%m%d_%H%M%S")
        trace_file = Path(self.config.state_dir) / "traces" / f"{sid}.jsonl"

        self.context.append_user(user_goal)
        self._trace_event(trace_file, "user_goal", {"goal": user_goal})

        tools = list(self.mcp.list_tools())
        if self.skill_loader is not None and self.skill_loader.list_skills():
            tools.append(self.skill_loader.get_tool_spec())

        total_tokens = 0
        total_cache_hits = 0
        recent_sigs: list[str] = []

        for step in range(1, self.config.max_steps + 1):
            if self.context.maybe_compact():
                self._trace_event(
                    trace_file,
                    "context_compacted",
                    {"step": step, "chars_after": self.context.estimate_chars()},
                )
            messages = self.context.build_messages()
            try:
                response = await self.llm.chat(messages=messages, tools=tools, session_id=sid)
            except TypeError:
                response = await self.llm.chat(messages=messages, tools=tools)
            total_tokens += response.total_tokens
            total_cache_hits += response.cache_hit_tokens

            self._trace_event(
                trace_file,
                "llm_turn",
                {
                    "step": step,
                    "tokens": response.total_tokens,
                    "cache_hit_tokens": response.cache_hit_tokens,
                    "reasoning_chars": len(response.reasoning_content or ""),
                    "tool_calls": [tc.name for tc in response.tool_calls],
                },
            )
            if response.tool_calls and total_tokens >= self.config.max_total_tokens:
                self._trace_event(
                    trace_file,
                    "budget_exceeded",
                    {"step": step, "total_tokens": total_tokens, "cache_hit_tokens": total_cache_hits},
                )
                return AgentRunResult(
                    status="budget_exceeded",
                    final_answer="已达到单次运行 Token 预算上限，任务提前中止。",
                    steps_taken=step,
                    total_tokens=total_tokens,
                    cache_hit_tokens=total_cache_hits,
                    trace_path=str(trace_file),
                )

            self.context.append_assistant(
                content=response.content,
                tool_calls=response.tool_calls,
                reasoning_content=response.reasoning_content,
            )

            if not response.tool_calls:
                self._trace_event(
                    trace_file,
                    "completed",
                    {"steps": step, "total_tokens": total_tokens, "cache_hit_tokens": total_cache_hits},
                )
                return AgentRunResult(
                    status="completed",
                    final_answer=response.content,
                    steps_taken=step,
                    total_tokens=total_tokens,
                    cache_hit_tokens=total_cache_hits,
                    trace_path=str(trace_file),
                )

            results = await self._execute_calls_with_guardrails(response.tool_calls, trace_file, step)

            repeat_detected = False
            for tc, res in zip(response.tool_calls, results):
                sig = self._call_signature(tc)
                recent_sigs.append(sig)
                if recent_sigs.count(sig) > self.config.max_repeat_calls:
                    repeat_detected = True

                self.context.append_tool_result(res)
                self._trace_event(
                    trace_file,
                    "tool_result",
                    {"step": step, "tool": tc.name, "ok": res.ok, "chars": len(res.content)},
                )

            if repeat_detected:
                self.context.append_user(
                    "[系统提示] 检测到重复调用相同工具与参数。请换用不同关键词，或基于已有信息直接给出带引用的结论。",
                    clear_prior_reasoning=False,
                )

        return AgentRunResult(
            status="max_steps",
            final_answer="已达到最大推理步数限制，请缩小检索范围后重试。",
            steps_taken=self.config.max_steps,
            total_tokens=total_tokens,
            cache_hit_tokens=total_cache_hits,
            trace_path=str(trace_file),
        )
