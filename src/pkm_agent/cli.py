"""CLI entrypoint for Stage-4 pkm-agent (Multi-Source + Multi-Format Parser/Exporter + DeepSeek + Tree Session + HITL + Skills)."""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
import os
from pathlib import Path
import sys

from pkm_agent.llm.client import create_llm_client
from pkm_agent.memory import MemoryStore
from pkm_agent.models import AgentConfig
from pkm_agent.runtime.context import ContextManager
from pkm_agent.runtime.guardrails import AutoApprovalHandler, CLIApprovalHandler, HITLInterceptor
from pkm_agent.runtime.engine import create_engine
from pkm_agent.runtime.session import SessionTree
from pkm_agent.runtime.skills import PromptTemplateLoader, SkillLoader, default_repo_dir
from pkm_agent.tools.mcp_client import MCPClientManager


SYSTEM_PROMPT = """你是一个数据源无关的个人研究与知识整理 Agent，支持本地文件夹（普通目录或 WizNote 镜像）、指定文件列表（.md/.txt/.pdf/.docx/.pptx）以及飞书云文档。
工作原则：
1. 回答或整理前，必须先使用 list_notes / search_notes 或飞书工具（feishu_scan_tree / feishu_read_doc）定位候选文档，并用 read_note 核对原文；涉及用户偏好、项目背景或历史决策时优先用 recall_memory 检索长期记忆。
2. 所有来自知识源的结论必须标注来源路径或文档链接（例如 `projects/wiznote_mirror.md` 或 `files/report.pdf`）；源内无记录时明确说明，绝不编造。
3. 生成临时草稿使用 write_draft 写入 drafts/；值得长期沉淀的整理结论或已有笔记使用 save_knowledge 归档至 knowledge/<domain>/（自动去重）；跨会话复用的偏好、项目事实或决策使用 remember 写入长期记忆（同步至 memory/MEMORY.md）；需要输出 Word/PPT/PDF/HTML/Markdown 成品时使用 export_document 写入 exports/；仅在挂载本地 Git 仓库且确需修改历史笔记时使用 propose_git_patch 提交到独立 agent/* 分支，绝不尝试直接修改 main/master。
4. 如果人工确认（HITL）拒绝了某次写操作并给出反馈，严格按反馈修正方案后继续。"""


async def _run_cli(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir)
    session_id = args.session or datetime.now().strftime("%Y%m%d_%H%M%S")
    session_file = state_dir / "sessions" / f"{session_id}.jsonl"
    session = SessionTree(session_file=session_file, session_id=session_id)

    if args.show_tree:
        print(session.render_tree())
        return 0

    if not args.query:
        print("Error: --query is required unless --show-tree is specified.", file=sys.stderr)
        return 1

    if args.fork:
        session.fork(args.fork)
        print(f"[pkm-agent] Forked session '{session_id}' from node {args.fork}")

    vault_path: Path | None = None
    if args.vault:
        vault_path = Path(args.vault).resolve()
        if not vault_path.is_dir():
            print(f"Error: vault directory not found: {vault_path}", file=sys.stderr)
            return 1

    file_paths: list[Path] = []
    for raw_f in args.files or []:
        fp = Path(raw_f).resolve()
        if not fp.is_file():
            print(f"Error: source file not found: {fp}", file=sys.stderr)
            return 1
        file_paths.append(fp)

    feishu_enabled = bool(
        args.enable_feishu or os.environ.get("FEISHU_APP_ID") or os.environ.get("FEISHU_USER_ACCESS_TOKEN")
    )
    if vault_path is None and not file_paths and not feishu_enabled:
        print(
            "Error: 请至少提供一种输入源：--vault <文件夹>、--files <文件1> <文件2>...，或 --enable-feishu（纯飞书模式）。",
            file=sys.stderr,
        )
        return 1

    workspace_dir = vault_path if vault_path is not None else (state_dir / "workspace").resolve()
    workspace_dir.mkdir(parents=True, exist_ok=True)

    skill_loader = SkillLoader(Path(args.skills_dir) if args.skills_dir else default_repo_dir("skills"))
    prompt_loader = PromptTemplateLoader(Path(args.prompts_dir) if args.prompts_dir else default_repo_dir("prompts"))
    expanded_query, matched_cmd = prompt_loader.expand(args.query)
    if matched_cmd:
        print(f"[pkm-agent] Expanded slash command: /{matched_cmd}")

    db_path = (state_dir / "knowledge.db").resolve()
    mcp = MCPClientManager()
    src_dir = str(Path(__file__).resolve().parents[1])
    try:
        pkm_cmd = [
            sys.executable,
            "-m",
            "pkm_agent.mcp_server.pkm_server",
            "--workspace",
            str(workspace_dir),
            "--db",
            str(db_path),
        ]
        if vault_path is not None:
            pkm_cmd.extend(["--vault", str(vault_path)])
        if file_paths:
            pkm_cmd.append("--files")
            pkm_cmd.extend(str(p) for p in file_paths)

        tools = await mcp.connect_server(
            name="pkm",
            command=pkm_cmd,
            env={"PYTHONPATH": src_dir},
        )
        if feishu_enabled:
            feishu_tools = await mcp.connect_server(
                name="feishu",
                command=[
                    sys.executable,
                    "-m",
                    "pkm_agent.mcp_server.feishu_server",
                    "--vault",
                    str(workspace_dir),
                    "--state-dir",
                    str(state_dir),
                ],
                env={"PYTHONPATH": src_dir},
            )
            tools.extend(feishu_tools)
        mode_desc = []
        if vault_path is not None:
            mode_desc.append(f"folder={vault_path.name}")
        if file_paths:
            mode_desc.append(f"files={len(file_paths)}")
        if feishu_enabled:
            mode_desc.append("feishu=on")
        print(f"[pkm-agent] Sources: {', '.join(mode_desc)} | Connected MCP tools: {[t.name for t in tools]}")
        if skill_loader.list_skills():
            print(f"[pkm-agent] Loaded skills catalog: {[s.name for s in skill_loader.list_skills()]}")

        if args.demo:
            llm = create_llm_client(provider="demo")
        else:
            llm = create_llm_client(
                provider=args.provider,
                model=args.model,
                thinking=not args.no_thinking,
            )
            print(
                f"[pkm-agent] LLM: {getattr(llm, 'provider', args.provider)} / "
                f"{getattr(llm, 'model', args.model)} "
                f"(thinking={getattr(llm, 'thinking', not args.no_thinking)})"
            )

        handler = AutoApprovalHandler(approve=True) if args.auto_approve else CLIApprovalHandler()
        guardrails = HITLInterceptor(handler=handler, auto_approve_low_write=args.auto_approve_drafts)
        with MemoryStore(db_path=db_path, mirror_path=workspace_dir / "memory" / "MEMORY.md") as mem_store:
            mem_summary = mem_store.build_prompt_summary()
        full_system_prompt = SYSTEM_PROMPT + skill_loader.build_catalog_prompt() + mem_summary
        context = ContextManager(system_prompt=full_system_prompt, session=session, tmp_dir=state_dir / "tmp")
        loop = create_engine(getattr(args, "engine", "react"), 
            llm=llm,
            context=context,
            mcp=mcp,
            guardrails=guardrails,
            config=AgentConfig(max_steps=args.max_steps, state_dir=str(state_dir)),
            skill_loader=skill_loader,
        )
        result = await loop.run(expanded_query, session_id=session_id)

        print("\n=== 最终回答 ===")
        print(result.final_answer)
        print(
            f"\n[状态: {result.status} | 步数: {result.steps_taken} | "
            f"Tokens: {result.total_tokens} (Cache Hit: {result.cache_hit_tokens}) | "
            f"Session: {session_file} (head={session.head_id})]"
        )
        return 0
    finally:
        await mcp.close_all()


def main() -> None:
    parser = argparse.ArgumentParser(description="pkm-agent Stage-4 CLI (Folder / File List / Feishu Docs)")
    parser.add_argument("--vault", default=None, help="可选：本地文件夹路径（普通目录或 WizNote 镜像，支持 .md/.txt/.pdf/.docx/.pptx）")
    parser.add_argument("--files", nargs="+", default=[], help="可选：直接传入一个或多个本地文件路径（支持 .md/.txt/.pdf/.docx/.pptx）")
    parser.add_argument("--query", default="", help="要提问、整理或写作的任务（支持 /curate /brief /feishu-tidy）")
    parser.add_argument("--session", default=None, help="指定会话 ID 以续跑或查看树状历史")
    parser.add_argument("--fork", default=None, help="从指定 node_id 分叉新建分支（不破坏原分支）")
    parser.add_argument("--show-tree", action="store_true", help="查看当前会话的树状分支结构并退出")
    parser.add_argument("--provider", choices=["auto", "deepseek", "opencode-go", "gemini", "custom", "openai"], default="auto", help="模型服务商预设")
    parser.add_argument("--model", default=None, help="模型名称（DeepSeek 默认 deepseek-flash，可选 deepseek-v4-pro）")
    parser.add_argument("--engine", default="react", help="Agent 内核引擎名称（默认 react，可插拔扩展）")
    parser.add_argument("--no-thinking", action="store_true", help="关闭 DeepSeek 思考模式")
    parser.add_argument("--auto-approve-drafts", action="store_true", help="自动放行 LOW_WRITE 操作（write_draft / save_knowledge / remember / export_document；高危操作仍需确认）")
    parser.add_argument("--auto-approve", action="store_true", help="自动放行所有写操作（仅建议用于自动化测试）")
    parser.add_argument("--enable-feishu", action="store_true", help="挂载飞书云文档 MCP Server（支持无本地目录的纯飞书模式）")
    parser.add_argument("--skills-dir", default=None, help="自定义 skills/ 目录路径")
    parser.add_argument("--prompts-dir", default=None, help="自定义 prompts/ 斜杠命令目录路径")
    parser.add_argument("--demo", action="store_true", help="使用内置离线 Mock LLM 验证完整链路")
    parser.add_argument("--state-dir", default=".agent_state", help="Session 与 Trace 存储目录")
    parser.add_argument("--max-steps", type=int, default=12)
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run_cli(args)))


if __name__ == "__main__":
    main()
