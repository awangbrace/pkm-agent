"""HITL (Human-in-the-Loop) risk-tiered tool interceptor."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import Enum
import json
import sys
from typing import Any, Protocol

from pkm_agent.models import ToolCall


class RiskLevel(str, Enum):
    READ_ONLY = "read_only"
    LOW_WRITE = "low_write"
    HIGH_RISK = "high_risk"


@dataclass(slots=True)
class ApprovalDecision:
    approved: bool
    feedback: str = ""


class ApprovalHandler(Protocol):
    async def request_approval(
        self,
        call: ToolCall,
        risk: RiskLevel,
        preview: str,
    ) -> ApprovalDecision: ...


class AutoApprovalHandler:
    """Deterministic approval handler for tests, CI, or explicit --auto-approve mode."""

    def __init__(self, approve: bool = True, feedback: str = "") -> None:
        self.approve = approve
        self.feedback = feedback

    async def request_approval(
        self,
        call: ToolCall,
        risk: RiskLevel,
        preview: str,
    ) -> ApprovalDecision:
        return ApprovalDecision(approved=self.approve, feedback=self.feedback)


class CLIApprovalHandler:
    """Interactive terminal approval prompt returning optional user feedback on rejection."""

    async def request_approval(
        self,
        call: ToolCall,
        risk: RiskLevel,
        preview: str,
    ) -> ApprovalDecision:
        print(f"\n[HITL 安全确认 | 风险级别: {risk.value}] 即将执行工具: {call.name}", file=sys.stderr)
        print(preview, file=sys.stderr)
        try:
            raw = await asyncio.to_thread(
                input,
                "是否放行？输入 y 确认，n 拒绝，或直接输入拒绝原因/修改建议: ",
            )
            ans = raw.strip()
        except EOFError:
            return ApprovalDecision(approved=False, feedback="终端非交互模式，默认拒绝高危写操作。")

        if ans.lower() in {"y", "yes"}:
            return ApprovalDecision(approved=True)
        if ans.lower() in {"", "n", "no"}:
            return ApprovalDecision(approved=False, feedback="用户拒绝执行该写操作，请调整方案或改为只读分析。")
        return ApprovalDecision(approved=False, feedback=ans)


DEFAULT_POLICY_MAP: dict[str, RiskLevel] = {
    "load_skill": RiskLevel.READ_ONLY,
    "list_notes": RiskLevel.READ_ONLY,
    "search_notes": RiskLevel.READ_ONLY,
    "read_note": RiskLevel.READ_ONLY,
    "write_draft": RiskLevel.LOW_WRITE,
    "save_knowledge": RiskLevel.LOW_WRITE,
    "remember": RiskLevel.LOW_WRITE,
    "recall_memory": RiskLevel.READ_ONLY,
    "export_document": RiskLevel.LOW_WRITE,
    "propose_git_patch": RiskLevel.HIGH_RISK,
    "feishu_read_doc": RiskLevel.READ_ONLY,
    "feishu_scan_tree": RiskLevel.READ_ONLY,
    "feishu_list_spaces": RiskLevel.READ_ONLY,
    "feishu_search_docs": RiskLevel.READ_ONLY,
    "feishu_sync_to_vault": RiskLevel.LOW_WRITE,
    "feishu_create_doc": RiskLevel.HIGH_RISK,
    "feishu_append_doc": RiskLevel.HIGH_RISK,
    "feishu_rename_item": RiskLevel.HIGH_RISK,
    "feishu_create_folder": RiskLevel.HIGH_RISK,
    "feishu_move_item": RiskLevel.HIGH_RISK,
    "feishu_rollback_moves": RiskLevel.HIGH_RISK,
}


class HITLInterceptor:
    """Gates every tool call before execution based on risk policy."""

    def __init__(
        self,
        handler: ApprovalHandler,
        policy_map: dict[str, RiskLevel] | None = None,
        auto_approve_low_write: bool = False,
    ) -> None:
        self.handler = handler
        self.policy_map = dict(DEFAULT_POLICY_MAP)
        if policy_map:
            self.policy_map.update(policy_map)
        self.auto_approve_low_write = auto_approve_low_write

    def classify(self, call: ToolCall) -> RiskLevel:
        return self.policy_map.get(call.name, RiskLevel.HIGH_RISK)

    @staticmethod
    def build_preview(call: ToolCall) -> str:
        safe_args: dict[str, Any] = {}
        for k, v in call.arguments.items():
            if isinstance(v, str) and len(v) > 360:
                safe_args[k] = f"{v[:360]}... (共 {len(v)} 字符)"
            else:
                safe_args[k] = v
        return json.dumps(safe_args, ensure_ascii=False, indent=2)

    async def gate(self, call: ToolCall) -> ApprovalDecision:
        risk = self.classify(call)
        if risk == RiskLevel.READ_ONLY:
            return ApprovalDecision(approved=True)
        if risk == RiskLevel.LOW_WRITE and self.auto_approve_low_write:
            return ApprovalDecision(approved=True)
        preview = self.build_preview(call)
        return await self.handler.request_approval(call=call, risk=risk, preview=preview)
