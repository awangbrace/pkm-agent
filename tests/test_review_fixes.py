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
        self.assertEqual(__version__, "0.8.3")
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



    def test_web_assets_static_html_loaded_and_bundled(self) -> None:
        from pkm_agent.web_ui import WEB_UI_HTML

        repo_root = Path(__file__).resolve().parents[1]
        html_path = repo_root / "src" / "pkm_agent" / "web_assets" / "index.html"
        self.assertTrue(html_path.is_file())
        self.assertEqual(WEB_UI_HTML, html_path.read_text(encoding="utf-8"))
        self.assertIn("web_assets/*.html", (repo_root / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertIn("web_assets", (repo_root / "scripts" / "build_desktop.py").read_text(encoding="utf-8"))

    async def test_config_store_parse_bool_strings(self) -> None:
        from pkm_agent.runtime.guardrails import RiskLevel
        from pkm_agent.web_ui import WebConfigStore, _parse_bool

        self.assertFalse(_parse_bool("false"))
        self.assertFalse(_parse_bool("0"))
        self.assertFalse(_parse_bool("no"))
        self.assertFalse(_parse_bool("off"))
        self.assertTrue(_parse_bool("true"))
        self.assertTrue(_parse_bool("1"))
        self.assertTrue(_parse_bool(None, default=True))
        self.assertFalse(_parse_bool(None, default=False))

        with tempfile.TemporaryDirectory() as tmp:
            store = WebConfigStore(Path(tmp))
            store.update({"thinking": "false", "auto_approve_low_write": "true"})
            raw = store.get_raw()
            self.assertFalse(raw["thinking"])
            self.assertTrue(raw["auto_approve_low_write"])
            store.update({"auto_approve_low_write": "0"})
            self.assertFalse(store.get_raw()["auto_approve_low_write"])

            # Verify hand-edited string booleans in web_config.json are normalized on load
            cfg_file = Path(tmp) / "web_config.json"
            cfg_data = json.loads(cfg_file.read_text(encoding="utf-8"))
            cfg_data["thinking"] = "false"
            cfg_file.write_text(json.dumps(cfg_data), encoding="utf-8")
            reloaded = WebConfigStore(Path(tmp))
            self.assertIs(reloaded.get_raw()["thinking"], False)

            # Verify POST /api/approvals/<id> with {"approved": "false"} rejects instead of approving
            tmp_path = Path(tmp)
            app = PKMWebApp(vault_dir=tmp_path / "vault", state_dir=tmp_path / "state", host="127.0.0.1", port=0)
            host, port = await app.start_server()
            try:
                call = ToolCall(id="tc_1", name="write_note", arguments={"path": "a.md"})
                approval_task = asyncio.create_task(
                    app.approval_handler.request_approval(call, RiskLevel.HIGH_RISK, "preview")
                )
                await asyncio.sleep(0.05)
                pending = app.approval_handler.list_pending()
                self.assertEqual(len(pending), 1)
                aid = pending[0]["approval_id"]

                def _post_reject() -> tuple[int, dict]:
                    req = urllib.request.Request(
                        f"http://{host}:{port}/api/approvals/{aid}",
                        data=json.dumps({"approved": "false", "feedback": "deny"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))

                status, payload = await asyncio.to_thread(_post_reject)
                self.assertEqual(status, 200)
                self.assertTrue(payload["resolved"])
                decision = await asyncio.wait_for(approval_task, timeout=5.0)
                self.assertFalse(decision.approved)
            finally:
                await app.shutdown()

    async def test_session_memory_prompt_cache_stability_and_reset(self) -> None:
        from pkm_agent.web_ui import PKMWebApp

        seen_system_prompts: list[str] = []

        class _RecordingLLM:
            async def chat(self, messages, tools=None):
                seen_system_prompts.append(str(messages[0]["content"]))
                return LLMResponse(content="ok")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            app = PKMWebApp(vault_dir=tmp_path / "vault", state_dir=tmp_path / "state")
            app._build_llm = lambda: _RecordingLLM()  # type: ignore[method-assign]
            with app._open_memory_store() as ms:
                ms.remember("初始偏好：简洁输出", category="preference", importance=5)

            # Turn 1 snapshots memory summary into the session cache via _run_session_query
            await app._run_session_query("s1", "hello 1")
            self.assertEqual(len(seen_system_prompts), 1)
            snap1 = seen_system_prompts[0]
            self.assertIn("初始偏好：简洁输出", snap1)

            # Mid-session DB-level write must NOT mutate cached prefix for s1
            with app._open_memory_store() as ms:
                ms.remember("中途新增：使用英文标题", category="preference", importance=5)
            await app._run_session_query("s1", "hello 2")
            self.assertEqual(len(seen_system_prompts), 2)
            self.assertEqual(seen_system_prompts[1], snap1)
            self.assertNotIn("中途新增：使用英文标题", seen_system_prompts[1])

            # Explicit invalidation (as done on Vault switch / UI memory CRUD) refreshes next turn
            app._invalidate_memory_prompt_cache()
            await app._run_session_query("s1", "hello 3")
            self.assertEqual(len(seen_system_prompts), 3)
            self.assertIn("中途新增：使用英文标题", seen_system_prompts[2])

            # Resetting session clears only that session's cached snapshot
            app._reset_session("s1")
            self.assertNotIn("s1", app._session_sys_memory)

    def test_memory_mirror_concurrent_lock_safety(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        from pkm_agent.memory import MemoryStore

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "knowledge.db"
            mirror_path = tmp_path / "memory" / "MEMORY.md"

            def _worker(idx: int) -> None:
                with MemoryStore(db_path=db_path, mirror_path=mirror_path) as ms:
                    ms.remember(f"并发记忆条目 #{idx}", category="fact", importance=3)

            with ThreadPoolExecutor(max_workers=6) as pool:
                list(pool.map(_worker, range(12)))

            mirror_text = mirror_path.read_text(encoding="utf-8")
            for idx in range(12):
                self.assertIn(f"并发记忆条目 #{idx}", mirror_text)
            self.assertFalse((mirror_path.parent / f".{mirror_path.name}.lock").exists())

    def test_feishu_card_action_uses_server_side_approval_metadata(self) -> None:
        from pkm_agent.feishu_bot import FeishuBotBridge

        async def _dummy_run(sid: str, q: str) -> str:
            return "ok"

        server_records = {
            "apr_1": {"approval_id": "apr_1", "tool_name": "propose_git_patch", "risk": "high_risk", "preview": "real-preview"},
            "apr_2": {"approval_id": "apr_2", "tool_name": "write_note", "risk": "low_write", "preview": ""},
        }
        bridge = FeishuBotBridge(
            run_agent_fn=_dummy_run,
            resolve_approval_fn=lambda aid, ok, fb: aid in server_records,
            status_fn=lambda: "ok",
            reset_session_fn=lambda sid: "ok",
            get_config_fn=lambda: {},
            get_approval_fn=lambda aid: server_records.get(aid),
        )
        # Spoofed tool_name / preview in callback payload should be overridden by server-side metadata
        res = bridge.handle_card_action(
            {
                "action": "approve",
                "approval_id": "apr_1",
                "tool_name": "spoofed_tool",
                "risk": "low_write",
                "preview": "spoofed-preview",
            }
        )
        card_json = json.dumps(res["card"]["data"], ensure_ascii=False)
        self.assertIn("propose_git_patch", card_json)
        self.assertIn("real-preview", card_json)
        self.assertNotIn("spoofed_tool", card_json)
        self.assertNotIn("spoofed-preview", card_json)

        # Empty server-side preview MUST NOT fall back to spoofed action_value preview
        res2 = bridge.handle_card_action(
            {
                "action": "approve",
                "approval_id": "apr_2",
                "tool_name": "spoofed_tool",
                "risk": "low_write",
                "preview": "spoofed-preview",
            }
        )
        card_json2 = json.dumps(res2["card"]["data"], ensure_ascii=False)
        self.assertIn("write_note", card_json2)
        self.assertNotIn("spoofed-preview", card_json2)

        # Unknown approval_id must return expired/handled notice cleanly
        res3 = bridge.handle_card_action({"action": "approve", "approval_id": "missing"})
        self.assertNotIn("card", res3)

    def test_decoupled_read_knowledge_and_memory_stats(self) -> None:
        from pkm_agent.mcp_server.indexer import VaultIndexer, read_knowledge_stats
        from pkm_agent.memory import MemoryStore, read_memory_stats

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "knowledge.db"
            # Missing DB returns clean zeroes
            empty_doc = read_knowledge_stats(db_path)
            empty_mem = read_memory_stats(db_path)
            self.assertEqual(empty_doc["total_documents"], 0)
            self.assertEqual(empty_mem["total_memories"], 0)

            # Populate DB and verify read-only stats
            vault = tmp_path / "vault"
            vault.mkdir()
            (vault / "note.md").write_text("# 标题\n正文内容", encoding="utf-8")
            idx = VaultIndexer(vault_root=vault, db_path=db_path)
            try:
                idx.rebuild()
            finally:
                idx.close()
            with MemoryStore(db_path=db_path, mirror_path=vault / "memory" / "MEMORY.md") as ms:
                ms.remember("测试统计记忆", category="decision", importance=4)

            doc_stats = read_knowledge_stats(db_path)
            mem_stats = read_memory_stats(db_path, mirror_path=vault / "memory" / "MEMORY.md")
            self.assertEqual(doc_stats["total_documents"], 1)
            self.assertEqual(mem_stats["total_memories"], 1)
            self.assertEqual(mem_stats["by_category"].get("decision"), 1)


    def test_llm_pkm_model_isolation_null_usage_alias_and_env_base_url(self) -> None:
        from unittest.mock import patch
        import io
        from pkm_agent.llm.client import (
            OpenAICompatLLMClient,
            _CUSTOM_PROVIDER_FACTORIES,
            create_llm_client,
            fetch_provider_models,
            register_llm_provider,
        )

        # 1. PKM_MODEL must NOT leak when provider is explicitly specified
        with patch.dict(os.environ, {"PKM_MODEL": "deepseek-custom", "GEMINI_API_KEY": "gk", "DEEPSEEK_API_KEY": "dk"}):
            g_client = OpenAICompatLLMClient(provider="gemini")
            self.assertEqual(g_client.model, "gemini-2.5-flash")
            auto_client = OpenAICompatLLMClient(provider="auto")
            self.assertEqual(auto_client.model, "deepseek-custom")

        # 2. Explicit nulls in usage must not raise TypeError
        raw = json.dumps({
            "choices": [{"message": {"role": "assistant", "content": "hi"}}],
            "usage": {"prompt_tokens": None, "completion_tokens": None, "prompt_tokens_details": {"cached_tokens": None}},
        })
        parsed = OpenAICompatLLMClient.parse_raw_response(raw)
        self.assertEqual(parsed.prompt_tokens, 0)
        self.assertEqual(parsed.completion_tokens, 0)
        self.assertEqual(parsed.cache_hit_tokens, 0)

        # 3. fetch_provider_models honors env_base_url
        seen_urls: list[str] = []

        class _FakeResp(io.BytesIO):
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        def _fake_urlopen(req, timeout=10.0):
            seen_urls.append(req.full_url)
            return _FakeResp(json.dumps({"data": [{"id": "m1"}]}).encode("utf-8"))

        with patch.dict(os.environ, {"OPENCODE_BASE_URL": "https://proxy.example/v1"}), patch(
            "urllib.request.urlopen", side_effect=_fake_urlopen
        ):
            models = fetch_provider_models("opencode-go", api_key="ok")
        self.assertEqual(models, ["m1"])
        self.assertEqual(seen_urls, ["https://proxy.example/v1/models"])

        # 4. create_llm_client normalizes alias before _CUSTOM_PROVIDER_FACTORIES lookup
        sentinel = object()
        register_llm_provider("opencode-go", lambda **kwargs: sentinel)
        try:
            self.assertIs(create_llm_client("opencode"), sentinel)
        finally:
            _CUSTOM_PROVIDER_FACTORIES.pop("opencode-go", None)

    def test_llm_sync_post_retries_transient_http_errors(self) -> None:
        from unittest.mock import patch
        import io
        import urllib.error
        from pkm_agent.llm.client import OpenAICompatLLMClient

        client = OpenAICompatLLMClient(provider="deepseek", api_key="sk-test")
        calls = 0

        class _FakeResp(io.BytesIO):
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        def _flaky_urlopen(req, timeout=120.0):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise urllib.error.HTTPError(
                    req.full_url, 503, "Service Unavailable", hdrs={}, fp=io.BytesIO(b"busy")
                )
            return _FakeResp(b'{"choices":[{"message":{"content":"ok"}}]}')

        with patch("urllib.request.urlopen", side_effect=_flaky_urlopen), patch("time.sleep"):
            body = client._sync_post({"model": "deepseek-flash", "messages": []})
        self.assertEqual(calls, 2)
        self.assertIn('"ok"', body)

    def test_feishu_http_retry_token_refresh_and_create_doc_context(self) -> None:
        from unittest.mock import patch
        import io
        from pkm_agent.mcp_server.feishu_server import FeishuAPIClient

        client = FeishuAPIClient(app_id="cli_test", app_secret="sec_test", min_interval_sec=0.0)
        client._tenant_token = "old_tok"
        client._tenant_expire_at = 9999999999.0
        seen: list[tuple[str, str]] = []

        class _FakeResp(io.BytesIO):
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        responses = [
            {"code": 99991400, "msg": "rate limit"},
            {"code": 99991663, "msg": "token expired"},
            {"code": 0, "tenant_access_token": "new_tok", "expire": 7200},
            {"code": 0, "data": {"ok": True}},
        ]

        def _fake_urlopen(req, timeout=30.0):
            seen.append((req.full_url, req.headers.get("Authorization", "")))
            payload = responses.pop(0)
            return _FakeResp(json.dumps(payload).encode("utf-8"))

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen), patch("time.sleep"):
            res = client._http_json("GET", "/wiki/v2/spaces", token="old_tok")
        self.assertTrue(res["data"]["ok"])
        self.assertEqual(client._tenant_token, "new_tok")
        self.assertEqual(seen[-1][1], "Bearer new_tok")

        # create_doc includes document_id and url when appending blocks fails
        def _fail_append(doc_id, blocks, access_token):
            raise RuntimeError("append boom")

        with patch.object(client, "get_access_token", return_value="tok"), patch.object(
            client, "_http_json", return_value={"code": 0, "data": {"document": {"document_id": "doc_123"}}}
        ), patch.object(client, "_append_blocks_in_chunks", side_effect=_fail_append):
            with self.assertRaises(RuntimeError) as ctx:
                client.create_doc("标题", "内容")
        self.assertIn("doc_123", str(ctx.exception))
        self.assertIn("/docx/doc_123", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
