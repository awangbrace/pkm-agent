"""End-to-end integration tests for Stage 1 & Stage 2 (DeepSeek, Tree Session, HITL, Git Patch, Feishu)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from pkm_agent.llm.client import DemoMockLLMClient, OpenAICompatLLMClient
from pkm_agent.models import AgentConfig, LLMResponse, ToolCall, ToolResult, ToolSpec
from pkm_agent.runtime.context import ContextBudget, ContextManager
from pkm_agent.runtime.guardrails import ApprovalDecision, HITLInterceptor, RiskLevel
from pkm_agent.runtime.loop import AgentLoop
from pkm_agent.runtime.session import SessionTree
from pkm_agent.tools.mcp_client import MCPClientManager


class _ScriptedWriteLLM:
    """Simulates an agent attempting a risky patch, adapting after HITL rejection, then succeeding."""

    def __init__(self) -> None:
        self.turn = 0

    async def chat(self, messages: list[dict], tools: list[ToolSpec]) -> LLMResponse:
        self.turn += 1
        if self.turn == 1:
            return LLMResponse(
                content="我先尝试直接提交分支修改。",
                reasoning_content="准备给 wiznote_mirror.md 补一段说明。",
                tool_calls=[
                    ToolCall(
                        id="c_patch_1",
                        name="propose_git_patch",
                        arguments={
                            "branch": "agent/first-try",
                            "rel_path": "projects/wiznote_mirror.md",
                            "new_content": "# Updated\nDraft content",
                            "commit_msg": "chore: first try",
                        },
                    )
                ],
                prompt_tokens=200,
                completion_tokens=40,
            )

        if self.turn == 2:
            last_tool = next(m["content"] for m in reversed(messages) if m["role"] == "tool")
            assert "改用 agent/curate-v2" in last_tool
            return LLMResponse(
                content="收到反馈，改为同时输出草稿并在 agent/curate-v2 分支提交。",
                reasoning_content="用户要求改分支名并先留一份草稿。",
                tool_calls=[
                    ToolCall(
                        id="c_draft_1",
                        name="write_draft",
                        arguments={"filename": "summary.md", "content": "# 整理摘要\n来源：`projects/wiznote_mirror.md`"},
                    ),
                    ToolCall(
                        id="c_patch_2",
                        name="propose_git_patch",
                        arguments={
                            "branch": "agent/curate-v2",
                            "rel_path": "projects/wiznote_mirror.md",
                            "new_content": "# WizNote 增量 Markdown 镜像方案\n\n已补充整理摘要。\n",
                            "commit_msg": "docs: curate wiznote mirror note",
                        },
                    ),
                ],
                prompt_tokens=320,
                completion_tokens=75,
            )

        return LLMResponse(
            content="已完成草稿写入（`drafts/summary.md`）并在独立分支 `agent/curate-v2` 提交修改。",
            reasoning_content="两次写操作均成功。",
            tool_calls=[],
            prompt_tokens=450,
            completion_tokens=50,
        )


class _ScriptedApprovalHandler:
    """Rejects agent/first-try with corrective feedback; approves write_draft and agent/curate-v2."""

    def __init__(self) -> None:
        self.events: list[tuple[str, RiskLevel]] = []

    async def request_approval(self, call: ToolCall, risk: RiskLevel, preview: str) -> ApprovalDecision:
        self.events.append((call.name, risk))
        if call.name == "propose_git_patch" and call.arguments.get("branch") == "agent/first-try":
            return ApprovalDecision(approved=False, feedback="请先写一份草稿，并改用 agent/curate-v2 分支提交。")
        return ApprovalDecision(approved=True)


class TestPKMAgentStage2(unittest.IsolatedAsyncioTestCase):
    async def test_mcp_sandbox_and_react_loop(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        vault_dir = repo_root / "sample_vault"
        src_dir = str(repo_root / "src")

        mcp = MCPClientManager()
        try:
            tools = await mcp.connect_server(
                name="pkm",
                command=[sys.executable, "-m", "pkm_agent.mcp_server.pkm_server", "--vault", str(vault_dir)],
                env={"PYTHONPATH": src_dir},
            )
            self.assertEqual(
                {t.name for t in tools},
                {
                    "list_notes",
                    "search_notes",
                    "read_note",
                    "write_draft",
                    "save_knowledge",
                    "remember",
                    "recall_memory",
                    "export_document",
                    "propose_git_patch",
                },
            )

            escape_res = await mcp.call_tool("sec_1", "read_note", {"rel_path": "../pyproject.toml"})
            self.assertFalse(escape_res.ok)
            self.assertIn("Access denied", escape_res.content)

            main_res = await mcp.call_tool(
                "sec_2",
                "propose_git_patch",
                {"branch": "main", "rel_path": "projects/wiznote_mirror.md", "new_content": "x", "commit_msg": "bad"},
            )
            self.assertFalse(main_res.ok)
            self.assertIn("protected branch", main_res.content)

            with tempfile.TemporaryDirectory() as tmp:
                session = SessionTree(Path(tmp) / "sessions" / "e2e.jsonl", "e2e")
                ctx = ContextManager(system_prompt="测试系统提示词", tmp_dir=Path(tmp) / "tmp", session=session)
                loop = AgentLoop(
                    llm=DemoMockLLMClient(),
                    context=ctx,
                    mcp=mcp,
                    config=AgentConfig(max_steps=6, state_dir=tmp),
                )
                result = await loop.run("总结上下文工程要点", session_id="e2e")
                self.assertEqual(result.status, "completed")
                self.assertEqual(result.steps_taken, 3)
                self.assertEqual(result.cache_hit_tokens, 768)
                self.assertIn("research/context_engineering.md", result.final_answer)

                assistant_tool_msgs = [
                    m for m in ctx.build_messages() if m["role"] == "assistant" and m.get("tool_calls")
                ]
                self.assertEqual(len(assistant_tool_msgs), 2)
                for msg in assistant_tool_msgs:
                    self.assertTrue(msg.get("reasoning_content"))
        finally:
            await mcp.close_all()

    def test_tree_jsonl_session_fork_and_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sfile = Path(tmp) / "sessions" / "tree_test.jsonl"
            tree = SessionTree(sfile, "tree_test")
            n1 = tree.append({"role": "user", "content": "初始问题"})
            n2 = tree.append({"role": "assistant", "content": "方向 A 回答"})
            self.assertEqual([m["content"] for m in tree.get_branch_messages()], ["初始问题", "方向 A 回答"])

            tree.fork(n1)
            n3 = tree.append({"role": "assistant", "content": "方向 B 回答"})
            self.assertEqual([m["content"] for m in tree.get_branch_messages()], ["初始问题", "方向 B 回答"])

            reloaded = SessionTree(sfile, "tree_test")
            self.assertEqual([m["content"] for m in reloaded.get_branch_messages(n2)], ["初始问题", "方向 A 回答"])
            self.assertEqual([m["content"] for m in reloaded.get_branch_messages(n3)], ["初始问题", "方向 B 回答"])
            rendered = reloaded.render_tree()
            self.assertIn(n2, rendered)
            self.assertIn(n3, rendered)

    async def test_hitl_rejection_recovery_and_git_branch_patch(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        src_dir = str(repo_root / "src")

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            shutil.copytree(repo_root / "sample_vault", vault)
            subprocess.run(["git", "init", "-b", "main"], cwd=vault, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=vault, check=True)
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=vault, check=True)
            subprocess.run(["git", "add", "."], cwd=vault, check=True)
            subprocess.run(["git", "commit", "-m", "init vault"], cwd=vault, check=True, capture_output=True)

            orig_content = (vault / "projects/wiznote_mirror.md").read_text(encoding="utf-8")

            mcp = MCPClientManager()
            try:
                await mcp.connect_server(
                    name="pkm",
                    command=[sys.executable, "-m", "pkm_agent.mcp_server.pkm_server", "--vault", str(vault)],
                    env={"PYTHONPATH": src_dir},
                )
                handler = _ScriptedApprovalHandler()
                guardrails = HITLInterceptor(handler=handler, auto_approve_low_write=False)
                session = SessionTree(Path(tmp) / "sessions" / "hitl.jsonl", "hitl")
                ctx = ContextManager(system_prompt="系统提示词", session=session, tmp_dir=Path(tmp) / "tmp")
                loop = AgentLoop(
                    llm=_ScriptedWriteLLM(),
                    context=ctx,
                    mcp=mcp,
                    guardrails=guardrails,
                    config=AgentConfig(max_steps=6, state_dir=tmp),
                )
                res = await loop.run("整理 wiznote 笔记并输出草稿", session_id="hitl")
                self.assertEqual(res.status, "completed")
                self.assertEqual(res.steps_taken, 3)

                self.assertEqual(
                    handler.events,
                    [
                        ("propose_git_patch", RiskLevel.HIGH_RISK),
                        ("write_draft", RiskLevel.LOW_WRITE),
                        ("propose_git_patch", RiskLevel.HIGH_RISK),
                    ],
                )

                self.assertTrue((vault / "drafts/summary.md").is_file())

                current_branch = subprocess.run(
                    ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=vault, text=True, capture_output=True, check=True
                ).stdout.strip()
                self.assertEqual(current_branch, "main")
                self.assertEqual((vault / "projects/wiznote_mirror.md").read_text(encoding="utf-8"), orig_content)

                # Verify index reflects restored main branch (NOT agent/curate-v2 content)
                search_res = await mcp.call_tool("chk_idx", "search_notes", {"query": "已补充整理摘要"})
                self.assertTrue(search_res.ok)
                self.assertEqual(json.loads(search_res.content), [])

                # Verify cross-process auto-reindex finds external files (e.g. feishu_sync_to_vault)
                ext_dir = vault / "imports" / "feishu"
                ext_dir.mkdir(parents=True, exist_ok=True)
                (ext_dir / "synced_note.md").write_text(
                    "---\ntitle: 飞书同步测试\ndomain: feishu\n---\n\n跨进程自动重建索引关键字_XYZ987\n",
                    encoding="utf-8",
                )
                ext_search = await mcp.call_tool("chk_ext", "search_notes", {"query": "XYZ987"})
                self.assertTrue(ext_search.ok)
                ext_hits = json.loads(ext_search.content)
                self.assertEqual(len(ext_hits), 1)
                self.assertEqual(ext_hits[0]["rel_path"], "imports/feishu/synced_note.md")

                # Verify dirty tracked working tree blocks propose_git_patch
                (vault / "projects/wiznote_mirror.md").write_text(orig_content + "\n未提交本地修改\n", encoding="utf-8")
                dirty_res = await mcp.call_tool(
                    "chk_dirty",
                    "propose_git_patch",
                    {
                        "branch": "agent/should-fail",
                        "rel_path": "projects/wiznote_mirror.md",
                        "new_content": "override",
                        "commit_msg": "should fail on dirty tree",
                    },
                )
                self.assertFalse(dirty_res.ok)
                self.assertIn("uncommitted changes", dirty_res.content)

                branch_content = subprocess.run(
                    ["git", "show", "agent/curate-v2:projects/wiznote_mirror.md"],
                    cwd=vault,
                    text=True,
                    capture_output=True,
                    check=True,
                ).stdout
                self.assertIn("已补充整理摘要", branch_content)
            finally:
                await mcp.close_all()

    def test_context_reasoning_cleanup_and_compaction(self) -> None:
        ctx = ContextManager(
            system_prompt="SYS",
            budget=ContextBudget(max_context_chars=500, compact_ratio=0.75, keep_recent_messages=3),
        )
        # Turn 1 with reasoning_content + tool call
        ctx.append_user("第一轮问题 " + "A" * 120)
        ctx.append_assistant(
            content="调用检索",
            reasoning_content="第一轮深度思考过程",
            tool_calls=[ToolCall(id="t1", name="search_notes", arguments={"query": "A"})],
        )
        ctx.append_tool_result(ToolResult(call_id="t1", tool_name="search_notes", ok=True, content="B" * 200))
        ctx.append_assistant(content="第一轮最终回答", reasoning_content="第一轮总结推理")

        # Turn 2: new user message must strip reasoning_content from Turn 1 assistant messages
        ctx.append_user("第二轮问题 " + "C" * 120)
        msgs_before = ctx.build_messages()
        prior_assistants = [m for m in msgs_before if m["role"] == "assistant"]
        self.assertTrue(all("reasoning_content" not in m for m in prior_assistants))

        # Add active Turn 2 chain and trigger compaction
        ctx.append_assistant(
            content="第二轮调用",
            reasoning_content="当前轮活跃推理",
            tool_calls=[ToolCall(id="t2", name="read_note", arguments={"rel_path": "x.md"})],
        )
        ctx.append_tool_result(ToolResult(call_id="t2", tool_name="read_note", ok=True, content="D" * 120))

        compacted = ctx.maybe_compact()
        self.assertTrue(compacted)
        msgs_after = ctx.build_messages()
        self.assertEqual(msgs_after[0]["role"], "system")
        self.assertIn("[上下文自动压缩摘要", msgs_after[1]["content"])
        # Active Turn 2 reasoning_content is preserved and no orphaned tool message follows summary
        self.assertNotEqual(msgs_after[2]["role"], "tool")
        active_asst = [m for m in msgs_after if m["role"] == "assistant"][-1]
        self.assertEqual(active_asst.get("reasoning_content"), "当前轮活跃推理")

    def test_deepseek_payload_and_keepalive_parsing(self) -> None:
        client = OpenAICompatLLMClient(
            provider="deepseek",
            api_key="sk-test-dummy",
            model="deepseek-flash",
            thinking=True,
        )
        self.assertEqual(client.base_url, "https://api.deepseek.com")
        payload = client.build_payload(
            messages=[{"role": "user", "content": "hi"}],
            tools=[ToolSpec(name="search_notes", description="search", input_schema={"type": "object"})],
        )
        self.assertEqual(payload["model"], "deepseek-flash")
        self.assertEqual(payload["thinking"], {"type": "enabled"})
        self.assertNotIn("temperature", payload)

        raw_http = "\n\n\n" + json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "reasoning_content": "先搜索知识库",
                            "tool_calls": [
                                {
                                    "id": "call_ds_1",
                                    "type": "function",
                                    "function": {"name": "search_notes", "arguments": "{\"query\": \"MCP\"}"},
                                }
                            ],
                        }
                    }
                ],
                "usage": {
                    "prompt_tokens": 400,
                    "completion_tokens": 50,
                    "prompt_cache_hit_tokens": 320,
                },
            }
        )
        parsed = client.parse_raw_response(raw_http)
        self.assertEqual(parsed.reasoning_content, "先搜索知识库")
        self.assertEqual(parsed.cache_hit_tokens, 320)
        self.assertEqual(parsed.tool_calls[0].arguments, {"query": "MCP"})

    async def test_feishu_mcp_and_block_conversion(self) -> None:
        from pkm_agent.mcp_server.feishu_server import markdown_to_feishu_blocks, parse_feishu_ref

        self.assertEqual(
            parse_feishu_ref("https://my.feishu.cn/wiki/wikcn123456ABC"),
            ("wiki", "wikcn123456ABC"),
        )
        self.assertEqual(
            parse_feishu_ref("https://my.feishu.cn/docx/doxcn987654XYZ"),
            ("docx", "doxcn987654XYZ"),
        )

        md_sample = "# 标题\n## 小节\n- 要点一\n1. 步骤一\n```python\nprint('ok')\n```\n正文内容"
        blocks = markdown_to_feishu_blocks(md_sample)
        self.assertEqual([b["block_type"] for b in blocks], [3, 4, 12, 13, 14, 2])
        self.assertEqual(blocks[4]["code"]["style"]["language"], 49)
        self.assertEqual(blocks[4]["code"]["elements"][0]["text_run"]["content"], "print('ok')")

        repo_root = Path(__file__).resolve().parents[1]
        src_dir = str(repo_root / "src")
        mcp = MCPClientManager()
        try:
            tools = await mcp.connect_server(
                name="feishu",
                command=[sys.executable, "-m", "pkm_agent.mcp_server.feishu_server"],
                env={"PYTHONPATH": src_dir},
            )
            self.assertEqual(
                {t.name for t in tools},
                {
                    "feishu_read_doc",
                    "feishu_scan_tree",
                    "feishu_sync_to_vault",
                    "feishu_create_doc",
                    "feishu_create_folder",
                    "feishu_move_item",
                    "feishu_rollback_moves", "feishu_list_spaces", "feishu_search_docs", "feishu_append_doc", "feishu_rename_item",
                },
            )
            guard = HITLInterceptor(handler=_ScriptedApprovalHandler())
            self.assertEqual(guard.classify(ToolCall("1", "feishu_read_doc", {})), RiskLevel.READ_ONLY)
            self.assertEqual(guard.classify(ToolCall("2", "feishu_sync_to_vault", {})), RiskLevel.LOW_WRITE)
            self.assertEqual(guard.classify(ToolCall("3", "feishu_create_doc", {})), RiskLevel.HIGH_RISK)
        finally:
            await mcp.close_all()

    def test_feishu_scan_move_and_rollback_log(self) -> None:
        from pkm_agent.mcp_server.feishu_server import FeishuAPIClient, handle_tool_call

        class _FakeFeishuClient(FeishuAPIClient):
            def __init__(self) -> None:
                super().__init__(user_access_token="u-test", min_interval_sec=0.0)
                self.move_calls: list[tuple[str, str, str]] = []
                self.fail_on_token: str | None = None

            def _http_json(self, method: str, path: str, body=None, token=None):
                if method == "GET" and "/wiki/v2/spaces/sp1/nodes" in path:
                    if "parent_node_token=node_dir" in path:
                        return {
                            "code": 0,
                            "data": {
                                "has_more": False,
                                "items": [
                                    {
                                        "node_token": "node_leaf",
                                        "parent_node_token": "node_dir",
                                        "obj_token": "doc_leaf",
                                        "obj_type": "docx",
                                        "title": "子笔记",
                                        "has_child": False,
                                    }
                                ],
                            },
                        }
                    return {
                        "code": 0,
                        "data": {
                            "has_more": False,
                            "items": [
                                {
                                    "node_token": "node_dir",
                                    "parent_node_token": "",
                                    "obj_token": "doc_dir",
                                    "obj_type": "docx",
                                    "title": "研发目录",
                                    "has_child": True,
                                }
                            ],
                        },
                    }
                if method == "POST" and "/wiki/v2/spaces/sp1/nodes" in path and path.endswith("/nodes"):
                    return {"code": 0, "data": {"node": {"node_token": "node_archive", "obj_token": "doc_archive"}}}
                if method == "POST" and path.endswith("/move"):
                    tok = path.split("/nodes/")[1].split("/move")[0]
                    if self.fail_on_token == tok:
                        raise RuntimeError("Feishu API error 99991400: rate limit")
                    self.move_calls.append((tok, body.get("target_parent_token", ""), path))
                    return {"code": 0, "data": {"node": {"node_token": tok}}}
                raise AssertionError(f"Unexpected call: {method} {path}")

        fake = _FakeFeishuClient()
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            txt, is_err = handle_tool_call(fake, None, state, "feishu_scan_tree", {"mode": "wiki", "space_id": "sp1"})
            self.assertFalse(is_err)
            scanned = json.loads(txt)
            self.assertEqual(scanned["nodes"][0]["children"][0]["node_token"], "node_leaf")

            txt, is_err = handle_tool_call(
                fake, None, state, "feishu_create_folder", {"mode": "wiki", "space_id": "sp1", "name": "99_归档"}
            )
            self.assertFalse(is_err)
            self.assertEqual(json.loads(txt)["node_token"], "node_archive")

            for tok, orig in [("node_1", "parent_A"), ("node_2", "parent_B")]:
                txt, is_err = handle_tool_call(
                    fake,
                    None,
                    state,
                    "feishu_move_item",
                    {
                        "plan_id": "plan_01",
                        "mode": "wiki",
                        "space_id": "sp1",
                        "item_token": tok,
                        "orig_parent_token": orig,
                        "target_parent_token": "node_archive",
                    },
                )
                self.assertFalse(is_err)

            # Simulate partial rollback failure on node_1: node_2 reverts, node_1 reports failure
            fake.fail_on_token = "node_1"
            txt, is_err = handle_tool_call(fake, None, state, "feishu_rollback_moves", {"plan_id": "plan_01"})
            self.assertTrue(is_err)
            partial = json.loads(txt)
            self.assertEqual(partial["status"], "partial_rollback")
            self.assertEqual(partial["reverted_count"], 1)
            self.assertEqual(partial["failed_count"], 1)
            self.assertEqual(partial["failed"][0]["item_token"], "node_1")

            # Retry rollback after transient error clears -> idempotently reverts only remaining node_1
            fake.fail_on_token = None
            txt, is_err = handle_tool_call(fake, None, state, "feishu_rollback_moves", {"plan_id": "plan_01"})
            self.assertFalse(is_err)
            rb = json.loads(txt)
            self.assertEqual(rb["status"], "rolled_back")
            self.assertEqual(rb["reverted_count"], 1)
            self.assertEqual(rb["failed_count"], 0)
            self.assertEqual(
                [(c[0], c[1]) for c in fake.move_calls],
                [("node_1", "node_archive"), ("node_2", "node_archive"), ("node_2", "parent_B"), ("node_1", "parent_A")],
            )


if __name__ == "__main__":
    unittest.main()
