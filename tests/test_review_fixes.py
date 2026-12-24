"""Regression tests covering all P0/P1/P2/P3 code review fixes."""

from __future__ import annotations

import asyncio
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
import urllib.error
import urllib.request

from pkm_agent import __version__
from pkm_agent.llm.client import CLIENT_USER_AGENT, OpenAICompatLLMClient
from pkm_agent.mcp_server import exporter, feishu_server, pkm_server
from pkm_agent.mcp_server.feishu_server import FeishuAPIClient, handle_tool_call as feishu_handle_tool_call
from pkm_agent.mcp_server.indexer import VaultIndexer
from pkm_agent.mcp_server.parser import _read_zip_member_limited
from pkm_agent.mcp_server.pkm_server import handle_tool_call as pkm_handle_tool_call
from pkm_agent.models import AgentConfig, LLMResponse, ToolCall, ToolResult
from pkm_agent.runtime.context import ContextBudget, ContextManager
from pkm_agent.runtime.loop import AgentLoop
from pkm_agent.runtime.session import SessionTree
from pkm_agent.web_ui import PKMWebApp, WEB_UI_HTML, WebConfigStore, _detect_lan_ip


class TestReviewFixes(unittest.IsolatedAsyncioTestCase):
    def test_version_consistency(self) -> None:
        self.assertEqual(__version__, "0.8.2")
        pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
        with pyproject_path.open("rb") as fh:
            pyproject_data = tomllib.load(fh)
        self.assertEqual(pyproject_data["project"]["version"], __version__)
        self.assertEqual(CLIENT_USER_AGENT, f"pkm-agent/{__version__}")
        self.assertEqual(pkm_server.SERVER_INFO["version"], __version__)
        self.assertEqual(feishu_server.SERVER_INFO["version"], __version__)

    def test_cli_demo_smoke(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        env = {**os.environ, "PYTHONPATH": str(repo_root / "src")}
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pkm_agent.cli",
                    "--vault",
                    str(repo_root / "sample_vault"),
                    "--demo",
                    "--query",
                    "总结上下文工程要点",
                    "--state-dir",
                    tmp,
                ],
                env=env,
                text=True,
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
            self.assertIn("research/context_engineering.md", proc.stdout)

    def test_feishu_client_timeout_lark_url_frontmatter_and_root_move(self) -> None:
        c_feishu = FeishuAPIClient(app_id="a", app_secret="b", timeout=12.5)
        self.assertEqual(c_feishu.timeout, 12.5)
        self.assertEqual(c_feishu.web_base_url, "https://feishu.cn")

        c_lark = FeishuAPIClient(
            user_access_token="u",
            base_url="https://open.larksuite.com/open-apis",
            min_interval_sec=0.0,
        )
        self.assertEqual(c_lark.web_base_url, "https://www.larksuite.com")

        class _FakeClient(FeishuAPIClient):
            def _http_json(self, method: str, path: str, body=None, token=None):
                if path == "/docx/v1/documents":
                    return {"code": 0, "data": {"document": {"document_id": "doc_lark_1"}}}
                if path.endswith("/children"):
                    return {"code": 0, "data": {}}
                if path.endswith("/raw_content"):
                    return {"code": 0, "data": {"content": "正文内容"}}
                if path.endswith("/move"):
                    return {"code": 0, "data": {"node": {"node_token": "nd_root"}}}
                if "/wiki/v2/spaces/get_node" in path:
                    return {
                        "code": 0,
                        "data": {
                            "node": {
                                "obj_token": "doc_1",
                                "obj_type": "docx",
                                "title": '标题: 含冒号 "引号"\n换行',
                            }
                        },
                    }
                raise AssertionError(f"Unexpected: {method} {path}")

        fake = _FakeClient(
            user_access_token="u",
            base_url="https://open.larksuite.com/open-apis",
            min_interval_sec=0.0,
        )
        created = fake.create_doc("测试", "# Hi")
        self.assertEqual(created["url"], "https://www.larksuite.com/docx/doc_lark_1")

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state = Path(tmp) / "state"
            out, is_err = feishu_handle_tool_call(
                fake, vault, state, "feishu_sync_to_vault", {"doc_url_or_token": "https://x.feishu.cn/wiki/wik123"}
            )
            self.assertFalse(is_err, out)
            synced_file = vault / json.loads(out)["rel_path"]
            synced_text = synced_file.read_text(encoding="utf-8")
            self.assertIn('title: "标题: 含冒号 \\"引号\\"\\n换行"', synced_text)

            # Root wiki node move with empty orig_parent_token must succeed
            mv_out, mv_err = feishu_handle_tool_call(
                fake,
                vault,
                state,
                "feishu_move_item",
                {
                    "plan_id": "plan_root",
                    "mode": "wiki",
                    "space_id": "sp1",
                    "item_token": "nd_root",
                    "orig_parent_token": "",
                    "target_parent_token": "nd_folder",
                },
            )
            self.assertFalse(mv_err, mv_out)
            self.assertEqual(json.loads(mv_out)["status"], "moved")

    async def test_session_fork_and_compaction_persist_across_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sfile = Path(tmp) / "sessions" / "persist.jsonl"
            tree = SessionTree(sfile, "persist")
            n1 = tree.append({"role": "user", "content": "问题一"})
            tree.append({"role": "assistant", "content": "分支A"})
            tree.fork(n1)

            reloaded = SessionTree(sfile, "persist")
            self.assertEqual(reloaded.head_id, n1)
            self.assertEqual([m["content"] for m in reloaded.get_branch_messages()], ["问题一"])

            # Fork to root (None) persists too
            reloaded.fork(None)
            reloaded_root = SessionTree(sfile, "persist")
            self.assertIsNone(reloaded_root.head_id)
            self.assertEqual(reloaded_root.get_branch_messages(), [])

            # Compaction persists in active context while full branch history stays intact
            sfile2 = Path(tmp) / "sessions" / "compact.jsonl"
            s2 = SessionTree(sfile2, "compact")
            ctx = ContextManager(
                system_prompt="SYS",
                budget=ContextBudget(max_context_chars=400, compact_ratio=0.75, keep_recent_messages=2),
                session=s2,
            )
            ctx.append_user("U1 " + "x" * 160)
            ctx.append_assistant("A1 " + "y" * 160)
            ctx.append_user("U2 " + "z" * 160)
            ctx.append_assistant("A2")
            self.assertTrue(ctx.maybe_compact())

            s2_reloaded = SessionTree(sfile2, "compact")
            self.assertEqual(len(s2_reloaded.get_branch_messages()), 4)
            ctx_reloaded = ContextManager(system_prompt="SYS", session=s2_reloaded)
            msgs = ctx_reloaded.build_messages()
            self.assertIn("[上下文自动压缩摘要", msgs[1]["content"])
            self.assertEqual(msgs[-1]["content"], "A2")

    async def test_cross_thread_approval_resolve_and_lan_ip(self) -> None:
        # _detect_lan_ip must not raise NameError for missing socket import
        ip = _detect_lan_ip()
        self.assertIsInstance(ip, str)

        with tempfile.TemporaryDirectory() as tmp:
            app = PKMWebApp(vault_dir=None, state_dir=Path(tmp), host="127.0.0.1", port=0)
            app.approval_handler.set_loop(asyncio.get_running_loop())
            from pkm_agent.runtime.guardrails import RiskLevel

            req_task = asyncio.create_task(
                app.approval_handler.request_approval(
                    ToolCall("t1", "write_draft", {"filename": "x.md"}),
                    RiskLevel.LOW_WRITE,
                    '{"filename": "x.md"}',
                )
            )
            await asyncio.sleep(0.05)
            aid = app.approval_handler.list_pending()[0]["approval_id"]

            result_holder: list[bool] = []

            def _worker() -> None:
                result_holder.append(app.approval_handler.resolve(aid, True, "ok from ws thread"))

            th = threading.Thread(target=_worker)
            th.start()
            await asyncio.to_thread(th.join, 5.0)
            self.assertEqual(result_holder, [True])
            decision = await asyncio.wait_for(req_task, timeout=2.0)
            self.assertTrue(decision.approved)

    def test_security_sandboxing_and_html_link_sanitization(self) -> None:
        # HTML link sanitization blocks javascript: and data:
        safe_html = exporter._inline_to_html("[ok](https://example.com) [bad](javascript:alert(1)) [d](data:text/html,x)")
        self.assertIn('<a href="https://example.com">ok</a>', safe_html)
        self.assertNotIn("javascript:", safe_html)
        self.assertNotIn("data:text/html", safe_html)
        self.assertIn("bad", safe_html)

        # call_id path traversal sanitized in ContextManager
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp) / "offload"
            ctx = ContextManager(
                system_prompt="SYS",
                budget=ContextBudget(max_tool_output_chars=50),
                tmp_dir=tmp_dir,
            )
            ctx.append_tool_result(
                ToolResult(call_id="../../escape_attempt", tool_name="read_note", ok=True, content="A" * 200)
            )
            self.assertFalse((Path(tmp).parent / "escape_attempt.txt").exists())
            self.assertTrue(list(tmp_dir.glob("*.txt")))

        # Hidden dotfile blocked in read_note, template_path sandboxed in export_document
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            outside = Path(tmp) / "outside.docx"
            vault.mkdir()
            (vault / ".env").write_text("SECRET=1", encoding="utf-8")
            (vault / "note.md").write_text("# Visible\nHello 100%_real", encoding="utf-8")
            outside.write_bytes(b"fake")

            indexer = VaultIndexer(vault_root=vault, workspace_root=vault)
            with self.assertRaises(PermissionError):
                indexer.read_note(".env")

            # SQL LIKE wildcards escaped in list_notes
            self.assertEqual(indexer.list_notes(dir_prefix="%"), [])
            self.assertEqual(indexer.list_notes(dir_prefix="_"), [])

            # template_path outside allowed roots rejected
            msg, is_err = pkm_handle_tool_call(
                indexer,
                "export_document",
                {"filename": "out.html", "format": "html", "content": "# hi", "template_path": str(outside)},
            )
            self.assertTrue(is_err)
            self.assertIn("outside allowed directories", msg)

        # Incremental upload indexing without vault_root
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            up_dir = ws / "uploads" / "default"
            up_dir.mkdir(parents=True)
            indexer = VaultIndexer(vault_root=None, workspace_root=ws)
            self.assertEqual(indexer.list_notes(), [])
            new_file = up_dir / "dropped.md"
            new_file.write_text("# Dropped\nUniqueUploadTokenXYZ", encoding="utf-8")
            hits = indexer.search_notes("UniqueUploadTokenXYZ")
            self.assertEqual(len(hits), 1)
            self.assertIn("dropped.md", hits[0]["rel_path"])

        # Zip member size guard
        import io
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("word/document.xml", b"a" * 1024)
        buf.seek(0)
        with zipfile.ZipFile(buf, "r") as zf:
            with self.assertRaises(ValueError):
                _read_zip_member_limited(zf, "word/document.xml", max_bytes=128)

    async def test_agent_loop_budget_exceeded_no_dangling_tool_calls(self) -> None:
        class _OverBudgetLLM:
            async def chat(self, messages, tools, session_id=""):
                return LLMResponse(
                    content="调用工具",
                    tool_calls=[ToolCall(id="tc_over", name="list_notes", arguments={})],
                    prompt_tokens=600,
                    completion_tokens=500,
                )

        class _DummyMCP:
            def list_tools(self):
                return []

        with tempfile.TemporaryDirectory() as tmp:
            session = SessionTree(Path(tmp) / "sessions" / "b.jsonl", "b")
            ctx = ContextManager(system_prompt="SYS", session=session, tmp_dir=Path(tmp) / "tmp")
            loop = AgentLoop(
                llm=_OverBudgetLLM(),
                context=ctx,
                mcp=_DummyMCP(),  # type: ignore[arg-type]
                config=AgentConfig(max_total_tokens=1000, state_dir=tmp),
            )
            res = await loop.run("test")
            self.assertEqual(res.status, "budget_exceeded")
            # No dangling assistant message with tool_calls in session history
            self.assertFalse(any(m.get("tool_calls") for m in session.get_branch_messages()))

    def test_llm_parse_raw_response_edge_cases(self) -> None:
        with self.assertRaises(RuntimeError):
            OpenAICompatLLMClient.parse_raw_response("")
        with self.assertRaises(RuntimeError):
            OpenAICompatLLMClient.parse_raw_response(json.dumps({"error": {"message": "bad"}}))
        with self.assertRaises(RuntimeError):
            OpenAICompatLLMClient.parse_raw_response(json.dumps({"choices": []}))

        parsed = OpenAICompatLLMClient.parse_raw_response(
            json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {"id": "1", "function": {"name": "a", "arguments": ""}},
                                    {"id": "2", "function": {"name": "b", "arguments": "{broken"}},
                                ],
                            }
                        }
                    ]
                }
            )
        )
        self.assertEqual(parsed.tool_calls[0].arguments, {})
        self.assertEqual(parsed.tool_calls[1].arguments, {"_raw_arguments": "{broken"})

    async def test_web_ui_http_hardening_and_config_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            store = WebConfigStore(state)
            store.update({"provider": "deepseek", "api_key": "sk-live-secret-12345"})
            mode = stat.S_IMODE(store.config_file.stat().st_mode)
            self.assertEqual(mode, 0o600)

            app = PKMWebApp(
                vault_dir=None,
                state_dir=state,
                host="127.0.0.1",
                port=0,
                auth_token="tok-123",
            )
            host, port = await app.start_server()
            base = f"http://{host}:{port}"
            try:
                def _raw_post(path: str, headers: dict[str, str], body: bytes) -> tuple[int, str]:
                    conn = http.client.HTTPConnection(host, port, timeout=5)
                    conn.request("POST", path, body=body, headers=headers)
                    resp = conn.getresponse()
                    data = resp.read().decode("utf-8", errors="replace")
                    conn.close()
                    return resp.status, data

                # Negative / non-numeric Content-Length -> 400
                code_neg, _ = await asyncio.to_thread(
                    _raw_post, "/api/auth/login", {"Content-Length": "-5"}, b""
                )
                self.assertEqual(code_neg, 400)
                code_bad, _ = await asyncio.to_thread(
                    _raw_post, "/api/auth/login", {"Content-Length": "abc"}, b""
                )
                self.assertEqual(code_bad, 400)

                # Invalid JSON body -> 400
                code_json, _ = await asyncio.to_thread(
                    _raw_post,
                    "/api/auth/login",
                    {"Content-Type": "application/json"},
                    b"{not-json",
                )
                self.assertEqual(code_json, 400)

                # Untrusted base_url on preset provider in /api/models -> 400 (no key exfiltration)
                def _get_models() -> int:
                    req = urllib.request.Request(
                        f"{base}/api/models?provider=deepseek&base_url=https://evil.example.com/v1",
                        headers={"Authorization": "Bearer tok-123"},
                    )
                    try:
                        urllib.request.urlopen(req, timeout=5)
                        return 200
                    except urllib.error.HTTPError as exc:
                        return exc.code

                self.assertEqual(await asyncio.to_thread(_get_models), 400)

                # Non-challenge Feishu webhook without verification token under auth_token -> 403
                wh_code, _ = await asyncio.to_thread(
                    _raw_post,
                    "/api/feishu/events",
                    {"Content-Type": "application/json"},
                    json.dumps({"header": {"event_type": "im.message.receive_v1"}, "event": {}}).encode("utf-8"),
                )
                self.assertEqual(wh_code, 403)

                # JSON array body -> 400 (must be JSON object)
                arr_code, _ = await asyncio.to_thread(
                    _raw_post,
                    "/api/auth/login",
                    {"Content-Type": "application/json"},
                    b"[]",
                )
                self.assertEqual(arr_code, 400)

                # Invalid base64 upload -> 400
                b64_code, _ = await asyncio.to_thread(
                    _raw_post,
                    "/api/upload",
                    {"Content-Type": "application/json", "Authorization": "Bearer tok-123"},
                    json.dumps({"filename": "bad.md", "content_base64": "!!!not-base64!!!"}).encode("utf-8"),
                )
                self.assertEqual(b64_code, 400)

                # Fork unknown node_id -> 404
                fork_code, _ = await asyncio.to_thread(
                    _raw_post,
                    "/api/sessions/nonexistent_sess/fork",
                    {"Content-Type": "application/json", "Authorization": "Bearer tok-123"},
                    json.dumps({"node_id": "missing_node"}).encode("utf-8"),
                )
                self.assertEqual(fork_code, 404)

                # Too many headers -> 431
                many_hdrs = {f"X-Pad-{i}": "v" for i in range(105)}
                hdr_code, _ = await asyncio.to_thread(_raw_post, "/api/status", many_hdrs, b"")
                self.assertEqual(hdr_code, 431)
            finally:
                await app.shutdown()

    async def test_models_endpoint_does_not_leak_key_across_providers(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            store = WebConfigStore(state)
            store.update(
                {
                    "provider": "deepseek",
                    "api_key": "sk-deepseek-only-secret",
                    "base_url": "https://api.deepseek.com",
                }
            )
            app = PKMWebApp(vault_dir=None, state_dir=state, host="127.0.0.1", port=0)
            host, port = await app.start_server()
            captured_keys: list[tuple[str, str]] = []

            def _fake_fetch(prov: str, api_key: str = "", base_url: str = "") -> list[str]:
                captured_keys.append((prov, api_key))
                return ["m1"]

            try:
                with mock.patch("pkm_agent.web_ui.fetch_provider_models", side_effect=_fake_fetch):
                    def _fetch_url(path: str) -> int:
                        with urllib.request.urlopen(f"http://{host}:{port}{path}", timeout=5) as resp:
                            return resp.status

                    self.assertEqual(await asyncio.to_thread(_fetch_url, "/api/models?provider=gemini"), 200)
                    self.assertEqual(await asyncio.to_thread(_fetch_url, "/api/models?provider=deepseek"), 200)
                self.assertEqual(captured_keys[0], ("gemini", ""))
                self.assertEqual(captured_keys[1], ("deepseek", "sk-deepseek-only-secret"))
            finally:
                await app.shutdown()

    async def test_feishu_ws_transitions_to_connected_and_stops(self) -> None:
        import types
        from pkm_agent.feishu_bot import FeishuBotBridge, FeishuLongConnectionRunner

        started_ev = threading.Event()
        stop_ev = threading.Event()

        class _FakeBuilder:
            def __init__(self, enc: str, ver: str) -> None:
                self._cb = None

            def register_p2_im_message_receive_v1(self, cb):
                self._cb = cb
                return self

            def build(self):
                return self._cb

        class _BlockingWSClient:
            def __init__(self, app_id: str, app_secret: str, event_handler=None, log_level=None) -> None:
                pass

            def start(self) -> None:
                started_ev.set()
                stop_ev.wait(timeout=3.0)

            def disconnect(self) -> None:
                stop_ev.set()

        fake_lark = types.ModuleType("lark_oapi")
        fake_lark.EventDispatcherHandler = types.SimpleNamespace(builder=lambda e, v: _FakeBuilder(e, v))
        fake_lark.LogLevel = types.SimpleNamespace(INFO=2)
        fake_lark.ws = types.SimpleNamespace(Client=_BlockingWSClient)

        bridge = FeishuBotBridge(
            run_agent_fn=lambda sid, q: asyncio.sleep(0, result="ok"),
            resolve_approval_fn=lambda aid, ok, fb: True,
            status_fn=lambda: "ok",
            reset_session_fn=lambda sid: "reset",
            get_config_fn=lambda: {"feishu_bot_enabled": True},
        )
        prev = sys.modules.get("lark_oapi")
        sys.modules["lark_oapi"] = fake_lark
        try:
            runner = FeishuLongConnectionRunner(bridge=bridge, main_loop=asyncio.get_running_loop())
            runner.start("cli_conn_test", "sec_conn_test")
            self.assertTrue(await asyncio.to_thread(started_ev.wait, 2.0))
            await asyncio.sleep(0.65)
            self.assertEqual(runner.status, "connected")
            runner.stop()
            self.assertEqual(runner.status, "stopped")
            self.assertTrue(stop_ev.is_set())
        finally:
            stop_ev.set()
            if prev is None:
                sys.modules.pop("lark_oapi", None)
            else:
                sys.modules["lark_oapi"] = prev

    async def test_mcp_connect_server_cleans_up_on_init_failure(self) -> None:
        from pkm_agent.tools.mcp_client import MCPClientManager

        mcp = MCPClientManager()
        with self.assertRaises((ConnectionError, RuntimeError, TimeoutError, ValueError)):
            await mcp.connect_server(
                name="broken",
                command=[sys.executable, "-c", "import sys; sys.stdout.write('{}\\n'); sys.stdout.flush(); sys.exit(1)"],
            )
        self.assertNotIn("broken", mcp._conns)

    def test_feishu_wiki_root_move_and_rollback_omit_empty_parent(self) -> None:
        payloads: list[dict] = []

        class _CaptureClient(FeishuAPIClient):
            def _http_json(self, method: str, path: str, body=None, token=None):
                if path.endswith("/move"):
                    payloads.append(dict(body or {}))
                    return {"code": 0, "data": {"node": {"node_token": "nd_x"}}}
                raise AssertionError(f"Unexpected: {method} {path}")

        client = _CaptureClient(user_access_token="u", min_interval_sec=0.0)
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            out1, err1 = feishu_handle_tool_call(
                client,
                None,
                state,
                "feishu_move_item",
                {
                    "plan_id": "plan_wiki_root",
                    "mode": "wiki",
                    "space_id": "sp1",
                    "item_token": "nd_x",
                    "orig_parent_token": "",
                    "target_parent_token": "",
                },
            )
            self.assertFalse(err1, out1)
            self.assertNotIn("target_parent_token", payloads[0])

            out2, err2 = feishu_handle_tool_call(
                client,
                None,
                state,
                "feishu_rollback_moves",
                {"plan_id": "plan_wiki_root"},
            )
            self.assertFalse(err2, out2)
            self.assertNotIn("target_parent_token", payloads[1])

    def test_web_ui_html_js_syntax_and_dom_integrity(self) -> None:
        # Ensure raw-string escapes are preserved for the browser
        self.assertIn('join("\\n")', WEB_UI_HTML)
        self.assertIn(r"split(/\r?\n/)", WEB_UI_HTML)

        declared_ids = set(re.findall(r'\bid="([^"]+)"', WEB_UI_HTML))
        used_ids = set(re.findall(r'getElementById\("([^"]+)"\)', WEB_UI_HTML))
        self.assertEqual(sorted(used_ids - declared_ids), [])

        script_match = re.search(r"<script>(.*)</script>", WEB_UI_HTML, re.DOTALL)
        self.assertIsNotNone(script_match)
        js_body = script_match.group(1)

        onclick_fns = set(re.findall(r'onclick="([a-zA-Z0-9_]+)\(', WEB_UI_HTML))
        onchange_fns = set(re.findall(r'onchange="([a-zA-Z0-9_]+)\(', WEB_UI_HTML))
        defined_fns = set(re.findall(r"(?:async\s+)?function\s+([a-zA-Z0-9_]+)\s*\(", js_body))
        self.assertEqual(sorted((onclick_fns | onchange_fns) - defined_fns), [])

        node_bin = shutil.which("node")
        if node_bin:
            with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
                tf.write(js_body)
                js_path = Path(tf.name)
            try:
                proc = subprocess.run([node_bin, "--check", str(js_path)], capture_output=True, text=True, timeout=15)
                self.assertEqual(proc.returncode, 0, msg=f"JS syntax error:\n{proc.stderr}\n{proc.stdout}")
            finally:
                js_path.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
