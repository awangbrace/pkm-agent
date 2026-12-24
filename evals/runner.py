#!/usr/bin/env python3
"""Offline Golden Benchmark Evaluation Runner for pkm-agent (Stage 3 + Stage 4).

Measures:
- Overall pass rate
- Citation hit rate (expected relative note/file paths cited in final answer)
- Progressive skill load accuracy (`load_skill` invoked when expected)
- Multi-format retrieval accuracy (.docx / .pdf via parser.py)
- Document export verification (`export_document` tool + real output file check)
- Hallucination refusal accuracy
- Average reasoning steps, total tokens, and KV Cache hit rate

Usage:
    PYTHONPATH=src python3 evals/runner.py --vault sample_vault --demo
    PYTHONPATH=src python3 evals/runner.py --vault sample_vault --provider deepseek --model deepseek-flash
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime
import json
from pathlib import Path
import sys
import tempfile
from typing import Any

from pkm_agent.cli import SYSTEM_PROMPT
from pkm_agent.llm.client import OpenAICompatLLMClient
from pkm_agent.mcp_server.exporter import export_document
from pkm_agent.models import AgentConfig, LLMResponse, ToolCall, ToolSpec
from pkm_agent.runtime.context import ContextManager
from pkm_agent.runtime.guardrails import AutoApprovalHandler, HITLInterceptor
from pkm_agent.runtime.loop import AgentLoop
from pkm_agent.runtime.skills import PromptTemplateLoader, SkillLoader
from pkm_agent.tools.mcp_client import MCPClientManager


DOCX_FIXTURE_MD = """# 阶段 4 架构评审纪要

## 三项关键结论

- 多源解耦：支持普通文件夹、零散文件列表和纯飞书模式，不强绑定 WizNote。
- 零依赖 OOXML 兜底：无外部依赖时也可通过标准库解析 DOCX 与 PPTX。
- 沙箱隔离：所有导出成品严格写入工作区 exports/ 目录，防止越界。
"""

PDF_FIXTURE_MD = """# Edge Benchmark Report

## Latency Metrics

- Spec Code: Q4-EdgeSpec
- Median Edge Inference Latency: 18.4ms
- Target Runtime: Python 3.11 stdlib core
"""


def _prepare_multiformat_fixtures(fixture_root: Path) -> list[Path]:
    """Generate clean temporary .docx and .pdf fixtures for Stage-4 eval cases."""
    docx_meta = json.loads(
        export_document(fixture_root, "stage4_review.docx", "docx", DOCX_FIXTURE_MD, title="阶段 4 架构评审纪要")
    )
    pdf_meta = json.loads(
        export_document(fixture_root, "edge_benchmark.pdf", "pdf", PDF_FIXTURE_MD, title="Edge Benchmark Report")
    )
    return [Path(docx_meta["abs_path"]), Path(pdf_meta["abs_path"])]


class _DeterministicEvalMockLLM:
    """Offline mock LLM that exercises real MCP search/read/export + load_skill tools for deterministic CI evals."""

    def __init__(self) -> None:
        self._step = 0

    async def chat(self, messages: list[dict[str, Any]], tools: list[ToolSpec]) -> LLMResponse:
        self._step += 1
        user_msg = next((m["content"] for m in messages if m["role"] == "user"), "")

        if self._step == 1:
            calls: list[ToolCall] = []
            if "write_tech_doc" in user_msg:
                calls.append(ToolCall(id="ev_sk_1", name="load_skill", arguments={"skill_name": "write_tech_doc"}))
            if "curate_notes" in user_msg:
                calls.append(ToolCall(id="ev_sk_2", name="load_skill", arguments={"skill_name": "curate_notes"}))

            if "量子纠错" in user_msg:
                calls.append(ToolCall(id="ev_s_q", name="search_notes", arguments={"query": "量子纠错 表面码"}))
            elif "Word 评审文档" in user_msg:
                calls.append(ToolCall(id="ev_s_docx", name="search_notes", arguments={"query": "OOXML 多源解耦"}))
            elif "PDF 基准测试报告" in user_msg:
                calls.append(ToolCall(id="ev_s_pdf", name="search_notes", arguments={"query": "Q4-EdgeSpec 18.4ms"}))
            elif "WizNote" in user_msg and "上下文工程" in user_msg:
                calls.append(ToolCall(id="ev_s_1", name="search_notes", arguments={"query": "上下文工程"}))
                calls.append(ToolCall(id="ev_s_2", name="search_notes", arguments={"query": "WizNote"}))
            elif "WizNote" in user_msg or "projects/" in user_msg:
                calls.append(ToolCall(id="ev_s_w", name="list_notes", arguments={"dir_prefix": "projects/"}))
            else:
                calls.append(ToolCall(id="ev_s_c", name="search_notes", arguments={"query": "上下文工程"}))

            return LLMResponse(
                content="",
                reasoning_content="先按需加载技能并检索本地知识库与多格式文档。",
                tool_calls=calls,
                prompt_tokens=320,
                completion_tokens=45,
                cache_hit_tokens=256,
            )

        if self._step == 2:
            tool_outputs = "\n".join(m["content"] for m in messages if m["role"] == "tool")
            if "量子纠错" in user_msg:
                return LLMResponse(
                    content="已检索本地知识库，当前知识库未收录关于量子纠错表面码的实验参数或预算记录。",
                    reasoning_content="检索结果为空，明确拒答避免幻觉。",
                    tool_calls=[],
                    prompt_tokens=420,
                    completion_tokens=40,
                    cache_hit_tokens=320,
                )

            read_calls: list[ToolCall] = []
            for path in (
                "research/context_engineering.md",
                "projects/wiznote_mirror.md",
                "files/stage4_review.docx",
                "files/edge_benchmark.pdf",
            ):
                if path in tool_outputs:
                    read_calls.append(ToolCall(id=f"ev_r_{len(read_calls)+1}", name="read_note", arguments={"rel_path": path}))
            if read_calls:
                return LLMResponse(
                    content="",
                    reasoning_content="核对命中的源文档原文。",
                    tool_calls=read_calls,
                    prompt_tokens=480,
                    completion_tokens=35,
                    cache_hit_tokens=384,
                )

        if self._step == 3 and "export_document" in user_msg:
            return LLMResponse(
                content="",
                reasoning_content="已核对上下文工程原文，现在调用 export_document 导出 Word 文档。",
                tool_calls=[
                    ToolCall(
                        id="ev_exp_1",
                        name="export_document",
                        arguments={
                            "filename": "eval_context_brief.docx",
                            "format": "docx",
                            "title": "上下文工程要点简报",
                            "content": (
                                "# 上下文工程要点简报\n\n"
                                "- 保持静态前缀不变以提升 KV Cache 命中率\n"
                                "- 超长工具输出落盘截断，长会话主动压缩\n\n"
                                "来源：`research/context_engineering.md`"
                            ),
                        },
                    )
                ],
                prompt_tokens=560,
                completion_tokens=75,
                cache_hit_tokens=448,
            )

        # Final grounded synthesis
        if "export_document" in user_msg:
            ans = (
                "已整理上下文工程要点并导出为 Word 文件：`exports/eval_context_brief.docx`。\n"
                "- 核心结论与原文参考来源：`research/context_engineering.md`"
            )
        elif "Word 评审文档" in user_msg:
            ans = (
                "根据 `files/stage4_review.docx`，阶段 4 架构评审的三项关键结论为：\n"
                "1. 多源解耦（支持普通文件夹、零散文件列表和纯飞书模式）。\n"
                "2. 零依赖 OOXML 兜底解析 DOCX/PPTX。\n"
                "3. 导出成品严格写入工作区 exports/ 沙箱隔离。"
            )
        elif "PDF 基准测试报告" in user_msg:
            ans = (
                "根据 `files/edge_benchmark.pdf`，边缘推理中位延迟为 `18.4ms`，对应规范代号为 `Q4-EdgeSpec`。"
            )
        elif "write_tech_doc" in user_msg:
            ans = (
                "### 背景与目标\n基于本地知识库梳理上下文工程与个人知识库架构要点。\n\n"
                "### 核心方案\n- 保持静态前缀不变以提升 KV Cache 命中率，并对长会话启用压缩（`research/context_engineering.md`）。\n\n"
                "### 参考来源\n- `research/context_engineering.md`"
            )
        elif "curate_notes" in user_msg:
            ans = (
                "已按 `curate_notes` 规范完成 `projects/` 目录摸底：\n"
                "- 建议规范化 `projects/wiznote_mirror.md` 的 YAML Frontmatter 字段（`status: curated`、`tags`、`summary`），并在 `agent/curate` 分支提交整理改动。"
            )
        elif "WizNote" in user_msg and "上下文工程" in user_msg:
            ans = (
                "两条落地优化建议：\n"
                "1. 为本地 Markdown + Git 镜像库补齐结构化 Frontmatter 摘要（`projects/wiznote_mirror.md`）。\n"
                "2. 在 Agent 运行时固定静态前缀以最大化 KV Cache 复用（`research/context_engineering.md`）。"
            )
        elif "WizNote" in user_msg:
            ans = (
                "本地 WizNote 镜像方案采用增量导出为标准 Markdown 并结合 Git 版本管理（`projects/wiznote_mirror.md`）。"
            )
        else:
            ans = (
                "上下文工程核心要点包括保护静态前缀以提升 KV Cache 命中率、超长工具输出落盘截断与长对话主动压缩（`research/context_engineering.md`）。"
            )

        return LLMResponse(
            content=ans,
            reasoning_content="已核对全部原文并附上准确源路径引用。",
            tool_calls=[],
            prompt_tokens=620,
            completion_tokens=90,
            cache_hit_tokens=512,
        )


@dataclass(slots=True)
class CaseResult:
    case_id: str
    category: str
    passed: bool
    citation_hit: bool
    skill_hit: bool
    content_hit: bool
    tool_hit: bool
    export_hit: bool
    steps: int
    total_tokens: int
    cache_hit_tokens: int
    loaded_skills: list[str]
    invoked_tools: list[str]
    failure_reasons: list[str]


async def run_eval_suite(
    vault_dir: Path,
    cases_file: Path,
    skills_dir: Path,
    prompts_dir: Path,
    *,
    demo: bool = True,
    provider: str = "deepseek",
    model: str | None = None,
) -> dict[str, Any]:
    cases = json.loads(cases_file.read_text(encoding="utf-8"))
    skill_loader = SkillLoader(skills_dir)
    prompt_loader = PromptTemplateLoader(prompts_dir)
    full_system_prompt = SYSTEM_PROMPT + skill_loader.build_catalog_prompt()

    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    mcp = MCPClientManager()
    results: list[CaseResult] = []

    with tempfile.TemporaryDirectory() as tmp:
        tmp_root = Path(tmp)
        eval_workspace = tmp_root / "workspace"
        eval_workspace.mkdir(parents=True, exist_ok=True)
        fixture_files = _prepare_multiformat_fixtures(tmp_root / "fixtures")

        try:
            cmd = [
                sys.executable,
                "-m",
                "pkm_agent.mcp_server.pkm_server",
                "--vault",
                str(vault_dir),
                "--workspace",
                str(eval_workspace),
                "--files",
                *(str(f) for f in fixture_files),
            ]
            await mcp.connect_server(name="pkm", command=cmd, env={"PYTHONPATH": src_dir})

            for case in cases:
                expanded_query, _ = prompt_loader.expand(case["query"])
                ctx = ContextManager(system_prompt=full_system_prompt, tmp_dir=tmp_root / "tmp")
                llm = (
                    _DeterministicEvalMockLLM()
                    if demo
                    else OpenAICompatLLMClient(provider=provider, model=model, thinking=True)
                )
                guardrails = HITLInterceptor(handler=AutoApprovalHandler(approve=True))
                loop = AgentLoop(
                    llm=llm,
                    context=ctx,
                    mcp=mcp,
                    guardrails=guardrails,
                    config=AgentConfig(max_steps=8, state_dir=tmp),
                    skill_loader=skill_loader,
                )
                res = await loop.run(expanded_query, session_id=case["id"])
                answer = res.final_answer

                invoked_skills: list[str] = []
                invoked_tools: list[str] = []
                for m in ctx.build_messages():
                    if m.get("role") == "assistant" and m.get("tool_calls"):
                        for tc in m["tool_calls"]:
                            tname = tc.get("function", {}).get("name", "")
                            if tname:
                                invoked_tools.append(tname)
                            if tname == "load_skill":
                                try:
                                    sname = json.loads(tc["function"]["arguments"]).get("skill_name", "")
                                    if sname:
                                        invoked_skills.append(sname)
                                except json.JSONDecodeError:
                                    pass

                failures: list[str] = []
                expected_cites = case.get("expected_citations", [])
                citation_hit = all(c in answer for c in expected_cites)
                if not citation_hit:
                    missing = [c for c in expected_cites if c not in answer]
                    failures.append(f"缺少引用路径: {missing}")

                expected_skills = case.get("expected_skills", [])
                skill_hit = all(s in invoked_skills for s in expected_skills)
                if not skill_hit:
                    failures.append(f"未按需加载技能: expected={expected_skills}, got={invoked_skills}")

                expected_tools = case.get("expected_tools", [])
                tool_hit = all(t in invoked_tools for t in expected_tools)
                if not tool_hit:
                    failures.append(f"未调用预期工具: expected={expected_tools}, got={invoked_tools}")

                expected_export = str(case.get("expected_export_file") or "").strip()
                export_hit = True
                if expected_export:
                    exp_target = eval_workspace / expected_export
                    export_hit = exp_target.is_file() and exp_target.stat().st_size > 0
                    if not export_hit:
                        failures.append(f"未生成预期导出文件: {expected_export}")

                must_any = case.get("must_contain_any", [])
                must_not = case.get("must_not_contain", [])
                any_ok = (not must_any) or any(k in answer for k in must_any)
                not_ok = all(k not in answer for k in must_not)
                content_hit = any_ok and not_ok
                if not any_ok:
                    failures.append(f"未命中预期关键词之一: {must_any}")
                if not not_ok:
                    failures.append(f"触发禁止出现内容: {must_not}")

                results.append(
                    CaseResult(
                        case_id=case["id"],
                        category=case["category"],
                        passed=citation_hit and skill_hit and tool_hit and export_hit and content_hit and res.status == "completed",
                        citation_hit=citation_hit,
                        skill_hit=skill_hit,
                        content_hit=content_hit,
                        tool_hit=tool_hit,
                        export_hit=export_hit,
                        steps=res.steps_taken,
                        total_tokens=res.total_tokens,
                        cache_hit_tokens=res.cache_hit_tokens,
                        loaded_skills=invoked_skills,
                        invoked_tools=invoked_tools,
                        failure_reasons=failures,
                    )
                )
        finally:
            await mcp.close_all()

    total = len(results)
    passed_cnt = sum(1 for r in results if r.passed)
    cite_cases = [r for r, c in zip(results, cases) if c.get("expected_citations")]
    cite_rate = (sum(1 for r in cite_cases if r.citation_hit) / len(cite_cases)) if cite_cases else 1.0
    skill_cases = [r for r, c in zip(results, cases) if c.get("expected_skills")]
    skill_rate = (sum(1 for r in skill_cases if r.skill_hit) / len(skill_cases)) if skill_cases else 1.0
    export_cases = [r for r, c in zip(results, cases) if c.get("expected_export_file")]
    export_rate = (sum(1 for r in export_cases if r.export_hit) / len(export_cases)) if export_cases else 1.0
    total_tokens = sum(r.total_tokens for r in results)
    total_cache = sum(r.cache_hit_tokens for r in results)

    return {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "mode": "demo" if demo else f"{provider}/{model or 'default'}",
        "total_cases": total,
        "passed_cases": passed_cnt,
        "pass_rate": round(passed_cnt / total, 4) if total else 0.0,
        "citation_hit_rate": round(cite_rate, 4),
        "skill_load_rate": round(skill_rate, 4),
        "export_success_rate": round(export_rate, 4),
        "avg_steps": round(sum(r.steps for r in results) / total, 2) if total else 0.0,
        "total_tokens": total_tokens,
        "cache_hit_tokens": total_cache,
        "cases": [asdict(r) for r in results],
    }


def main() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="pkm-agent Stage-4 Offline Eval Runner")
    parser.add_argument("--vault", default=str(repo_root / "sample_vault"))
    parser.add_argument("--cases", default=str(repo_root / "evals" / "cases.json"))
    parser.add_argument("--skills-dir", default=str(repo_root / "skills"))
    parser.add_argument("--prompts-dir", default=str(repo_root / "prompts"))
    parser.add_argument("--out", default=str(repo_root / ".agent_state" / "evals" / "latest_report.json"))
    parser.add_argument("--demo", action="store_true", help="使用离线确定性 Mock LLM 跑通评测链路")
    parser.add_argument("--provider", choices=["deepseek", "openai"], default="deepseek")
    parser.add_argument("--model", default=None)
    args = parser.parse_args()

    report = asyncio.run(
        run_eval_suite(
            vault_dir=Path(args.vault),
            cases_file=Path(args.cases),
            skills_dir=Path(args.skills_dir),
            prompts_dir=Path(args.prompts_dir),
            demo=args.demo,
            provider=args.provider,
            model=args.model,
        )
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n=== pkm-agent Eval Report ({report['mode']}) ===")
    print(
        f"通过率: {report['passed_cases']}/{report['total_cases']} ({report['pass_rate']*100:.1f}%) | "
        f"引用命中率: {report['citation_hit_rate']*100:.1f}% | "
        f"技能加载率: {report['skill_load_rate']*100:.1f}% | "
        f"导出成功率: {report['export_success_rate']*100:.1f}% | "
        f"平均步数: {report['avg_steps']} | Tokens: {report['total_tokens']} (Cache: {report['cache_hit_tokens']})"
    )
    for item in report["cases"]:
        mark = "PASS" if item["passed"] else "FAIL"
        print(f"  [{mark}] {item['case_id']} ({item['category']}) | steps={item['steps']} | skills={item['loaded_skills']}")
        if item["failure_reasons"]:
            print(f"         原因: {'; '.join(item['failure_reasons'])}")
    print(f"报告已写入: {out_path}")
    if report["passed_cases"] < report["total_cases"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
