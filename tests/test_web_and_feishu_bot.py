"""Integration tests for Web UI, live LLM/Feishu config store, HITL WebApprovalHandler, Feishu Long-Connection WS, and Webhook."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
import urllib.error
import urllib.request

from pkm_agent.feishu_bot import FeishuBotBridge, FeishuLongConnectionRunner, extract_p2_message
from pkm_agent.models import ToolCall
from pkm_agent.runtime.guardrails import RiskLevel
from pkm_agent.web_ui import PKMWebApp, WebConfigStore


def _http_call(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, str]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url=url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


class TestWebUIAndFeishuBot(unittest.IsolatedAsyncioTestCase):
    def test_config_store_masking_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WebConfigStore(Path(tmp))
            self.assertEqual(store.get_raw()["feishu_bot_mode"], "long_connection")
            pub = store.update(
                {
                    "provider": "deepseek",
                    "model": "deepseek-v4-pro",
                    "api_key": "sk-secret-1234567890",
                    "feishu_enabled": True,
                    "feishu_app_id": "cli_test_app",
                    "feishu_app_secret": "sec_abcdefgh1234",
                }
            )
            self.assertEqual(pub["provider"], "deepseek")
            self.assertEqual(pub["model"], "deepseek-v4-pro")
            self.assertTrue(pub["api_key_set"])
            self.assertNotIn("123456", pub["api_key"])
            self.assertEqual(store.get_raw()["api_key"], "sk-secret-1234567890")

            store.update({"api_key": "", "model": "deepseek-flash"})
            self.assertEqual(store.get_raw()["api_key"], "sk-secret-1234567890")
            self.assertEqual(store.get_raw()["model"], "deepseek-flash")

            reloaded = WebConfigStore(Path(tmp))
            self.assertEqual(reloaded.get_raw()["feishu_app_id"], "cli_test_app")
            self.assertEqual(reloaded.get_raw()["api_key"], "sk-secret-1234567890")

    async def test_feishu_long_connection_runner_with_mock_lark_oapi(self) -> None:
        replies: list[tuple[str, str, str]] = []
        done_ev = asyncio.Event()

        async def _run_agent(sid: str, q: str) -> str:
            return f"echo:{sid}:{q}"

        async def _reply(chat_id: str, message_id: str, text: str) -> None:
            replies.append((chat_id, message_id, text))
            done_ev.set()

        bridge = FeishuBotBridge(
            run_agent_fn=_run_agent,
            resolve_approval_fn=lambda aid, ok, fb: True,
            status_fn=lambda: "ok",
            reset_session_fn=lambda sid: "reset",
            get_config_fn=lambda: {"feishu_bot_enabled": True},
            reply_fn=_reply,
        )

        # Build a minimal fake lark_oapi module matching official ws.Client + EventDispatcherHandler API
        captured: dict[str, object] = {}

        class _FakeBuilder:
            def __init__(self, enc: str, ver: str) -> None:
                captured["builder_args"] = (enc, ver)
                self._cb = None

            def register_p2_im_message_receive_v1(self, cb):
                self._cb = cb
                return self

            def build(self):
                return self._cb

        class _FakeWSClient:
            def __init__(self, app_id: str, app_secret: str, event_handler=None, log_level=None) -> None:
                captured["ws_creds"] = (app_id, app_secret)
                self._cb = event_handler

            def start(self) -> None:
                # Simulate receiving the same message twice (testing message_id deduplication)
                fake_event = types.SimpleNamespace(
                    header=types.SimpleNamespace(event_id="ev_ws_1"),
                    event=types.SimpleNamespace(
                        sender=types.SimpleNamespace(sender_type="user"),
                        message=types.SimpleNamespace(
                            chat_id="oc_ws_chat",
                            message_id="om_ws_msg_1",
                            message_type="text",
                            content=json.dumps({"text": "@_user_1 帮我查一下笔记"}, ensure_ascii=False),
                        ),
                    ),
                )
                assert extract_p2_message(fake_event)["chat_id"] == "oc_ws_chat"
                self._cb(fake_event)
                self._cb(fake_event)  # duplicate message_id must be ignored

        fake_lark = types.ModuleType("lark_oapi")
        fake_lark.EventDispatcherHandler = types.SimpleNamespace(builder=lambda e, v: _FakeBuilder(e, v))
        fake_lark.LogLevel = types.SimpleNamespace(INFO=2)
        fake_lark.ws = types.SimpleNamespace(Client=_FakeWSClient)

        prev = sys.modules.get("lark_oapi")
        sys.modules["lark_oapi"] = fake_lark
        try:
            runner = FeishuLongConnectionRunner(bridge=bridge, main_loop=asyncio.get_running_loop())
            runner.start("cli_ws_app", "sec_ws_123")
            await asyncio.wait_for(done_ev.wait(), timeout=3.0)
            await asyncio.sleep(0.05)

            self.assertEqual(captured["builder_args"], ("", ""))
            self.assertEqual(captured["ws_creds"], ("cli_ws_app", "sec_ws_123"))
            self.assertEqual(len(replies), 1)
            self.assertEqual(replies[0], ("oc_ws_chat", "om_ws_msg_1", "echo:feishu_oc_ws_chat:帮我查一下笔记"))
        finally:
            if prev is None:
                sys.modules.pop("lark_oapi", None)
            else:
                sys.modules["lark_oapi"] = prev

    async def test_web_ui_http_config_chat_hitl_and_feishu_webhook(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        vault_dir = repo_root / "sample_vault"
        bot_replies: list[tuple[str, str, str]] = []
        reply_event = asyncio.Event()

        async def _fake_reply(chat_id: str, message_id: str, text: str) -> None:
            bot_replies.append((chat_id, message_id, text))
            reply_event.set()

        with tempfile.TemporaryDirectory() as tmp:
            app = PKMWebApp(
                vault_dir=vault_dir,
                state_dir=Path(tmp),
                host="127.0.0.1",
                port=0,
                feishu_reply_fn=_fake_reply,
            )
            host, port = await app.start_server()
            base = f"http://{host}:{port}"
            try:
                code, html = await asyncio.to_thread(_http_call, f"{base}/")
                self.assertEqual(code, 200)
                self.assertIn("长连接模式", html)

                code, body = await asyncio.to_thread(
                    _http_call,
                    f"{base}/api/config",
                    "POST",
                    {
                        "provider": "demo",
                        "feishu_enabled": True,
                        "feishu_app_id": "cli_demo",
                        "feishu_bot_mode": "webhook",
                        "feishu_verification_token": "tok_verify_999",
                        "feishu_bot_enabled": True,
                    },
                )
                self.assertEqual(code, 200)
                saved = json.loads(body)
                self.assertIn("feishu_scan_tree", saved["tools"])
                self.assertIn("search_notes", saved["tools"])

                code, body = await asyncio.to_thread(
                    _http_call,
                    f"{base}/api/chat",
                    "POST",
                    {"session_id": "web_test", "query": "总结上下文工程要点", "sync": True},
                )
                self.assertEqual(code, 200)
                self.assertIn("research/context_engineering.md", json.loads(body)["final_answer"])

                approval_task = asyncio.create_task(
                    app.approval_handler.request_approval(
                        ToolCall("c1", "write_draft", {"filename": "a.md"}),
                        RiskLevel.LOW_WRITE,
                        '{"filename": "a.md"}',
                    )
                )
                await asyncio.sleep(0.05)
                aid = app.approval_handler.list_pending()[0]["approval_id"]
                code, _ = await asyncio.to_thread(
                    _http_call, f"{base}/api/approvals/{aid}", "POST", {"approved": True}
                )
                self.assertEqual(code, 200)
                self.assertTrue((await approval_task).approved)

                code, body = await asyncio.to_thread(
                    _http_call,
                    f"{base}/api/feishu/events",
                    "POST",
                    {"type": "url_verification", "token": "tok_verify_999", "challenge": "chal_xyz"},
                )
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(body)["challenge"], "chal_xyz")

                ev_payload = {
                    "schema": "2.0",
                    "header": {
                        "event_id": "ev_001",
                        "event_type": "im.message.receive_v1",
                        "token": "tok_verify_999",
                    },
                    "event": {
                        "sender": {"sender_type": "user"},
                        "message": {
                            "message_id": "om_msg_1",
                            "chat_id": "oc_chat_1",
                            "message_type": "text",
                            "content": json.dumps({"text": "@_user_1 总结上下文工程要点"}, ensure_ascii=False),
                        },
                    },
                }
                code, body = await asyncio.to_thread(_http_call, f"{base}/api/feishu/events", "POST", ev_payload)
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(body)["msg"], "accepted")

                code, dup_body = await asyncio.to_thread(_http_call, f"{base}/api/feishu/events", "POST", ev_payload)
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(dup_body)["msg"], "duplicate_ignored")

                await asyncio.wait_for(reply_event.wait(), timeout=5.0)
                self.assertEqual(len(bot_replies), 1)
                self.assertIn("research/context_engineering.md", bot_replies[0][2])
            finally:
                await app.shutdown()


    def test_feishu_quick_setup_and_permissions_json(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                state_dir = Path(tmp) / "state"
                app = PKMWebApp(vault_dir=None, state_dir=state_dir, host="127.0.0.1", port=0)
                host, port = await app.start_server()
                base = f"http://{host}:{port}"
                try:
                    def _get(path: str) -> dict:
                        with urllib.request.urlopen(base + path, timeout=5) as resp:
                            return json.loads(resp.read().decode("utf-8"))

                    def _post(path: str, payload: dict) -> dict:
                        req = urllib.request.Request(
                            base + path,
                            data=json.dumps(payload).encode("utf-8"),
                            headers={"Content-Type": "application/json"},
                            method="POST",
                        )
                        with urllib.request.urlopen(req, timeout=5) as resp:
                            return json.loads(resp.read().decode("utf-8"))

                    perms = await asyncio.to_thread(_get, "/api/feishu/permissions-json")
                    self.assertIn("im:message", perms["full"]["scopes"]["tenant"])
                    self.assertIn("docx:document", perms["full"]["scopes"]["tenant"])
                    self.assertNotIn("docx:document", perms["bot_only"]["scopes"]["tenant"])

                    qs = await asyncio.to_thread(
                        _post,
                        "/api/feishu/quick-setup",
                        {
                            "app_id": "cli_test_quick_123",
                            "app_secret": "sec_test_quick_456",
                            "include_docs": True,
                            "skip_verify": True,
                        },
                    )
                    self.assertTrue(qs["ok"])
                    self.assertTrue(qs["config"]["feishu_enabled"])
                    self.assertTrue(qs["config"]["feishu_bot_enabled"])
                    self.assertEqual(qs["config"]["feishu_bot_mode"], "long_connection")
                    self.assertIn("feishu_read_doc", qs["tools"])
                finally:
                    await app.shutdown()

        asyncio.run(_run())

    def test_web_ui_auth_token_protection_and_login_cookie(self) -> None:
        import urllib.error

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                state_dir = Path(tmp) / "state"
                app = PKMWebApp(
                    vault_dir=None,
                    state_dir=state_dir,
                    host="127.0.0.1",
                    port=0,
                    auth_token="my-secret-lan-token-2026",
                )
                host, port = await app.start_server()
                base = f"http://{host}:{port}"
                try:
                    def _req(path: str, method: str = "GET", payload: dict | None = None, headers: dict | None = None):
                        hdrs = dict(headers or {})
                        data = None
                        if payload is not None:
                            data = json.dumps(payload).encode("utf-8")
                            hdrs.setdefault("Content-Type", "application/json")
                        req = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
                        try:
                            with urllib.request.urlopen(req, timeout=5) as resp:
                                return resp.status, resp.read().decode("utf-8"), dict(resp.headers.items())
                        except urllib.error.HTTPError as exc:
                            return exc.code, exc.read().decode("utf-8"), dict(exc.headers.items())

                    # 1. Unauthenticated /api/status and /api/events return 401
                    st_code, _, _ = await asyncio.to_thread(_req, "/api/status")
                    self.assertEqual(st_code, 401)
                    ev_code, _, _ = await asyncio.to_thread(_req, "/api/events")
                    self.assertEqual(ev_code, 401)

                    # 2. Feishu webhook endpoint remains accessible (uses Feishu's own verification_token)
                    wh_code, wh_body, _ = await asyncio.to_thread(
                        _req, "/api/feishu/events", "POST", {"type": "url_verification", "challenge": "ok_ch"}
                    )
                    self.assertEqual(wh_code, 200)
                    self.assertIn("ok_ch", wh_body)

                    # 3. Bearer token unlocks API
                    b_code, b_body, _ = await asyncio.to_thread(
                        _req, "/api/status", "GET", None, {"Authorization": "Bearer my-secret-lan-token-2026"}
                    )
                    self.assertEqual(b_code, 200)
                    self.assertTrue(json.loads(b_body)["auth_enabled"])

                    # 4. Wrong login token rejected, valid login sets HttpOnly cookie that unlocks API
                    bad_code, _, _ = await asyncio.to_thread(_req, "/api/auth/login", "POST", {"token": "wrong"})
                    self.assertEqual(bad_code, 401)

                    ok_code, _, ok_hdrs = await asyncio.to_thread(
                        _req, "/api/auth/login", "POST", {"token": "my-secret-lan-token-2026"}
                    )
                    self.assertEqual(ok_code, 200)
                    set_cookie = next((v for k, v in ok_hdrs.items() if k.lower() == "set-cookie"), "")
                    self.assertIn("pkm_auth=", set_cookie)
                    self.assertIn("HttpOnly", set_cookie)
                    cookie_pair = set_cookie.split(";", 1)[0]

                    c_code, _, _ = await asyncio.to_thread(_req, "/api/exports", "GET", None, {"Cookie": cookie_pair})
                    self.assertEqual(c_code, 200)
                finally:
                    await app.shutdown()

        asyncio.run(_run())

    def test_feishu_file_ingest_and_export_auto_reply(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp) / "state"
                replies: list[tuple[str, str, str]] = []
                sent_files: list[tuple[str, str, str]] = []

                async def fake_reply(chat_id: str, msg_id: str, text: str) -> None:
                    replies.append((chat_id, msg_id, text))

                async def fake_download(msg_id: str, file_key: str) -> bytes:
                    return "# 飞书拖入笔记\n\n核心结论：双入口已打通。".encode("utf-8")

                async def fake_send_file(chat_id: str, msg_id: str, fp: Path) -> None:
                    sent_files.append((chat_id, msg_id, fp.name))

                app = PKMWebApp(
                    vault_dir=None,
                    state_dir=state,
                    host="127.0.0.1",
                    port=0,
                    feishu_reply_fn=fake_reply,
                    feishu_download_file_fn=fake_download,
                    feishu_send_file_fn=fake_send_file,
                )
                app.config_store.update({"feishu_bot_enabled": True})
                host, port = await app.start_server()
                try:
                    # 1) Incoming Feishu file message via webhook -> saved to shared uploads/
                    file_payload = {
                        "header": {"event_id": "ev_file_1", "event_type": "im.message.receive_v1"},
                        "event": {
                            "sender": {"sender_type": "user"},
                            "message": {
                                "message_id": "om_file_1",
                                "chat_id": "oc_lan_chat",
                                "message_type": "file",
                                "content": json.dumps({"file_key": "file_k1", "file_name": "meeting.md"}),
                            },
                        },
                    }
                    code, resp = app.feishu_bot.handle_webhook_payload(file_payload)
                    self.assertEqual(code, 200)
                    self.assertEqual(resp["msg"], "accepted")
                    for _ in range(50):
                        if replies:
                            break
                        await asyncio.sleep(0.05)
                    self.assertTrue(any("meeting.md" in r[2] for r in replies))

                    # Shared uploads visible from Web API
                    uploads = app._list_uploaded_files()
                    self.assertTrue(any(u["filename"] == "meeting.md" for u in uploads))

                    # 2) Simulate an export created during a Feishu chat run -> auto-sent back
                    orig_run = app.feishu_bot._run_agent_fn

                    async def run_with_export(sid: str, q: str) -> str:
                        exports_dir = app._effective_workspace_dir() / "exports"
                        exports_dir.mkdir(parents=True, exist_ok=True)
                        (exports_dir / "summary_out.md").write_text("# Summary\nDone", encoding="utf-8")
                        return "已为你生成整理稿。"

                    app.feishu_bot._run_agent_fn = run_with_export
                    try:
                        await app.feishu_bot.handle_incoming_message("oc_lan_chat", "om_txt_1", "帮我导出成文档")
                    finally:
                        app.feishu_bot._run_agent_fn = orig_run

                    self.assertEqual(len(sent_files), 1)
                    self.assertEqual(sent_files[0][2], "summary_out.md")

                    # 3) Cross-channel session list tags feishu vs web
                    app._load_session("feishu_oc_lan_chat").append({"role": "user", "content": "hi"})
                    sessions = app._list_sessions()
                    feishu_s = [s for s in sessions if s["session_id"] == "feishu_oc_lan_chat"]
                    self.assertEqual(len(feishu_s), 1)
                    self.assertEqual(feishu_s[0]["channel"], "feishu")
                finally:
                    await app.shutdown()

        asyncio.run(_run())

    def test_feishu_mcp_v060_tools_and_guardrails(self) -> None:
        from pkm_agent.mcp_server.feishu_server import FeishuAPIClient, handle_tool_call
        from pkm_agent.models import ToolCall
        from pkm_agent.runtime.guardrails import DEFAULT_POLICY_MAP, RiskLevel

        self.assertEqual(DEFAULT_POLICY_MAP["feishu_list_spaces"], RiskLevel.READ_ONLY)
        self.assertEqual(DEFAULT_POLICY_MAP["feishu_search_docs"], RiskLevel.READ_ONLY)
        self.assertEqual(DEFAULT_POLICY_MAP["feishu_append_doc"], RiskLevel.HIGH_RISK)
        self.assertEqual(DEFAULT_POLICY_MAP["feishu_rename_item"], RiskLevel.HIGH_RISK)

        class _MockFeishuClient(FeishuAPIClient):
            def get_access_token(self) -> str:
                return "t_mock"

            def _http_json(self, method: str, path: str, body=None, token: str = ""):
                if path.startswith("/wiki/v2/spaces?"):
                    return {"code": 0, "data": {"items": [{"space_id": "sp_1", "name": "个人笔记"}]}}
                if path == "/suite/docs-api/search/object":
                    return {"code": 0, "data": {"docs_entities": [{"title": "周报", "docs_token": "doc_1", "docs_type": "docx", "url": "https://feishu.cn/docx/doc_1"}]}}
                if path.endswith("/children"):
                    return {"code": 0, "data": {}}
                if path.endswith("/update_title"):
                    return {"code": 0, "data": {}}
                return {"code": 0, "data": {}}

        with tempfile.TemporaryDirectory() as tmp:
            client = _MockFeishuClient()
            out1, err1 = handle_tool_call(client, None, Path(tmp), "feishu_list_spaces", {})
            self.assertFalse(err1)
            self.assertIn("sp_1", out1)

            out2, err2 = handle_tool_call(client, None, Path(tmp), "feishu_search_docs", {"query": "周报"})
            self.assertFalse(err2)
            self.assertIn("doc_1", out2)

            out3, err3 = handle_tool_call(
                client, None, Path(tmp), "feishu_append_doc", {"doc_url_or_token": "doc_1", "markdown_content": "## 补充\n- 完成"}
            )
            self.assertFalse(err3)
            self.assertIn('"status": "appended"', out3)

            out4, err4 = handle_tool_call(
                client, None, Path(tmp), "feishu_rename_item", {"space_id": "sp_1", "node_token": "nd_1", "title": "2026周报"}
            )
            self.assertFalse(err4)
            self.assertIn('"status": "renamed"', out4)

    def test_multi_provider_opencode_gemini_and_pluggable_engine(self) -> None:
        from pkm_agent.llm.client import OpenAICompatLLMClient, create_llm_client
        from pkm_agent.models import AgentRunResult
        from pkm_agent.runtime.engine import create_engine, list_engines, register_engine

        mixed_msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "ok", "reasoning_content": "deepseek-only-thought"},
            {"role": "user", "content": "next"},
        ]

        # 1) DeepSeek keeps reasoning_content & thinking
        ds = create_llm_client(provider="deepseek", api_key="sk-ds")
        assert isinstance(ds, OpenAICompatLLMClient)
        ds_payload = ds.build_payload(mixed_msgs, [])
        self.assertIn("thinking", ds_payload)
        self.assertIn("reasoning_content", ds_payload["messages"][2])

        # 2) OpenCode Go: preset URL, custom User-Agent, x-opencode-session, strips reasoning_content
        oc = create_llm_client(provider="opencode-go", api_key="oc_sk_test")
        assert isinstance(oc, OpenAICompatLLMClient)
        self.assertEqual(oc.base_url, "https://opencode.ai/inference/go/v1")
        oc_headers = oc.build_headers(session_id="feishu_oc_123")
        self.assertEqual(oc_headers["x-opencode-session"], "feishu_oc_123")
        self.assertTrue(oc_headers["User-Agent"].startswith("pkm-agent/"))
        oc_payload = oc.build_payload(mixed_msgs, [])
        self.assertNotIn("thinking", oc_payload)
        self.assertNotIn("reasoning_content", oc_payload["messages"][2])

        # 3) Gemini: Google OpenAI-compat URL, strips reasoning_content
        gm = create_llm_client(provider="gemini", api_key="AIza_test")
        assert isinstance(gm, OpenAICompatLLMClient)
        self.assertEqual(gm.base_url, "https://generativelanguage.googleapis.com/v1beta/openai")
        gm_payload = gm.build_payload(mixed_msgs, [])
        self.assertNotIn("reasoning_content", gm_payload["messages"][2])

        # 4) Custom reserved provider allows empty api_key (e.g. local Ollama/vLLM)
        cu = create_llm_client(provider="custom", api_key="", base_url="http://127.0.0.1:11434/v1", model="qwen3")
        assert isinstance(cu, OpenAICompatLLMClient)
        self.assertNotIn("Authorization", cu.build_headers())

        # 5) Pluggable AgentEngine registry decouples kernel replacement
        class _DummyEngine:
            async def run(self, user_goal: str, session_id: str | None = None) -> AgentRunResult:
                return AgentRunResult(status="completed", final_answer=f"echo:{user_goal}", steps_taken=1, total_tokens=0, cache_hit_tokens=0, trace_path="")

        register_engine("dummy_v2", lambda **kwargs: _DummyEngine())
        self.assertIn("dummy_v2", list_engines())
        eng = create_engine("dummy_v2", llm=create_llm_client("demo"), context=None, mcp=None)  # type: ignore[arg-type]
        res = asyncio.run(eng.run("hello"))
        self.assertEqual(res.final_answer, "echo:hello")

    def test_feishu_interactive_card_hitl_and_env_bootstrap(self) -> None:
        import os
        from pkm_agent.feishu_bot import build_hitl_approval_card

        # 1) Build pending card & verify approve/reject buttons
        card = build_hitl_approval_card("ap_99", "feishu_append_doc", "high_risk", '{"doc": "d1"}')
        self.assertEqual(card["header"]["template"], "orange")
        action_blocks = [el for el in card["elements"] if el.get("tag") == "action"]
        self.assertEqual(len(action_blocks), 1)
        self.assertEqual(len(action_blocks[0]["actions"]), 2)

        # 2) Webhook card.action.trigger resolves approval & returns green updated card
        resolved_calls: list[tuple[str, bool, str]] = []

        def fake_resolve(aid: str, approved: bool, reason: str) -> bool:
            resolved_calls.append((aid, approved, reason))
            return True

        with tempfile.TemporaryDirectory() as tmp:
            app = PKMWebApp(vault_dir=None, state_dir=Path(tmp) / "st", host="127.0.0.1", port=0)
            app.config_store.update({"feishu_bot_enabled": True})
            app.feishu_bot._resolve_approval_fn = fake_resolve
            payload = {
                "header": {"event_id": "ev_card_1", "event_type": "card.action.trigger"},
                "event": {
                    "action": {
                        "value": {
                            "action": "approve",
                            "approval_id": "ap_99",
                            "tool_name": "feishu_append_doc",
                            "risk": "high_risk",
                            "preview": '{"doc": "d1"}',
                        }
                    }
                },
            }
            code, resp = app.feishu_bot.handle_webhook_payload(payload)
            self.assertEqual(code, 200)
            self.assertEqual(resolved_calls, [("ap_99", True, "")])
            self.assertEqual(resp["toast"]["type"], "success")
            self.assertEqual(resp["card"]["data"]["header"]["template"], "green")

        # 3) Env auto-bootstrap detects OPENCODE_API_KEY
        orig_ds = os.environ.pop("DEEPSEEK_API_KEY", None)
        orig_oc = os.environ.get("OPENCODE_API_KEY")
        os.environ["OPENCODE_API_KEY"] = "oc_sk_bootstrap_test"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                store = WebConfigStore(Path(tmp))
                raw = store.get_raw()
                self.assertEqual(raw["provider"], "opencode-go")
                self.assertEqual(raw["api_key"], "oc_sk_bootstrap_test")
        finally:
            if orig_oc is None:
                os.environ.pop("OPENCODE_API_KEY", None)
            else:
                os.environ["OPENCODE_API_KEY"] = orig_oc
            if orig_ds is not None:
                os.environ["DEEPSEEK_API_KEY"] = orig_ds

if __name__ == "__main__":
    unittest.main()
