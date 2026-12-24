"""Tests for Phase 1 (persistent SQLite knowledge.db + SHA-256 dedup) and Phase 2 (save_knowledge + MemoryStore)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request

from pkm_agent.mcp_server import indexer as indexer_mod
from pkm_agent.mcp_server.indexer import VaultIndexer
from pkm_agent.mcp_server.pkm_server import handle_tool_call
from pkm_agent.memory import MemoryStore
from pkm_agent.runtime.guardrails import DEFAULT_POLICY_MAP, RiskLevel
from pkm_agent.tools.mcp_client import MCPClientManager
from pkm_agent.web_ui import PKMWebApp


def _http_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url=url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8", errors="replace") or "{}")


class TestKnowledgeAndMemory(unittest.IsolatedAsyncioTestCase):
    def test_persistent_sqlite_cold_start_hash_dedup_and_rebuild(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault = root / "vault"
            vault.mkdir()
            db_file = root / "state" / "knowledge.db"

            n1 = vault / "a.md"
            n2 = vault / "b.md"
            n1.write_text("# Alpha\n\nSharedBodyToken123\n", encoding="utf-8")
            n2.write_text("# Beta\n\nSharedBodyToken123\n", encoding="utf-8")
            # Exact duplicate file to verify duplicate_groups & find_by_hash
            n3 = vault / "a_copy.md"
            n3.write_text("# Alpha\n\nSharedBodyToken123\n", encoding="utf-8")

            idx1 = VaultIndexer(vault_root=vault, db_path=db_file, workspace_root=vault)
            try:
                stats1 = idx1.get_stats()
                self.assertEqual(stats1["total_documents"], 3)
                self.assertEqual(stats1["duplicate_groups"], 1)
                self.assertGreater(stats1["db_size_bytes"], 0)
                self.assertTrue(db_file.is_file())
            finally:
                idx1.close()

            # Cold-start reopen on unchanged files must NOT re-parse documents
            orig_parse = indexer_mod.parse_document
            with mock.patch.object(indexer_mod, "parse_document", wraps=orig_parse) as spy:
                idx2 = VaultIndexer(vault_root=vault, db_path=db_file, workspace_root=vault)
                try:
                    self.assertEqual(spy.call_count, 0)
                    # Touch mtime without changing content -> still 0 re-parses
                    future = time.time() + 10
                    os.utime(n1, (future, future))
                    self.assertTrue(idx2.ensure_fresh())
                    self.assertEqual(spy.call_count, 0)
                    # Modify content -> exactly 1 re-parse
                    n2.write_text("# Beta Updated\n\nNewContentXYZ\n", encoding="utf-8")
                    self.assertTrue(idx2.ensure_fresh())
                    self.assertEqual(spy.call_count, 1)
                    # Delete file -> removed from index
                    n3.unlink()
                    self.assertTrue(idx2.ensure_fresh())
                    self.assertEqual(idx2.get_stats()["total_documents"], 2)
                finally:
                    idx2.close()

            # Deleting knowledge.db and reopening rebuilds cleanly from source files
            db_file.unlink()
            for suffix in ("-wal", "-shm"):
                p = Path(str(db_file) + suffix)
                if p.exists():
                    p.unlink()
            idx3 = VaultIndexer(vault_root=vault, db_path=db_file, workspace_root=vault)
            try:
                self.assertEqual(idx3.get_stats()["total_documents"], 2)
                hits = idx3.search_notes("NewContentXYZ")
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0]["rel_path"], "b.md")
            finally:
                idx3.close()

    def test_save_knowledge_archival_dedup_and_sandboxing(self) -> None:
        self.assertEqual(DEFAULT_POLICY_MAP["save_knowledge"], RiskLevel.LOW_WRITE)
        self.assertEqual(DEFAULT_POLICY_MAP["remember"], RiskLevel.LOW_WRITE)
        self.assertEqual(DEFAULT_POLICY_MAP["recall_memory"], RiskLevel.READ_ONLY)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            db_file = root / "state" / "knowledge.db"
            drafts = ws / "drafts"
            drafts.mkdir(parents=True)
            (drafts / "temp.md").write_text("---\ntitle: 临时草稿\ntags: [draft]\n---\n\n核心沉淀内容_Arch99\n", encoding="utf-8")

            indexer = VaultIndexer(vault_root=None, db_path=db_file, workspace_root=ws)
            try:
                # 1. Promote draft into knowledge/<domain>/
                txt1, err1 = handle_tool_call(
                    indexer,
                    "save_knowledge",
                    {
                        "title": "架构沉淀",
                        "domain": "../escape_attempt/arch",
                        "source_rel_path": "drafts/temp.md",
                        "tags": ["architecture", "pkm"],
                        "status": "evergreen",
                    },
                )
                self.assertFalse(err1, txt1)
                res1 = json.loads(txt1)
                self.assertEqual(res1["status"], "saved")
                self.assertTrue(res1["rel_path"].startswith("knowledge/"))
                self.assertNotIn("..", res1["rel_path"])

                saved_file = ws / res1["rel_path"]
                self.assertTrue(saved_file.is_file())
                self.assertIn("status: evergreen", saved_file.read_text(encoding="utf-8"))

                # 2. Duplicate body skipped when overwrite=False
                txt2, err2 = handle_tool_call(
                    indexer,
                    "save_knowledge",
                    {
                        "title": "重复沉淀",
                        "domain": "general",
                        "content": "核心沉淀内容_Arch99\n",
                    },
                )
                self.assertFalse(err2, txt2)
                res2 = json.loads(txt2)
                self.assertEqual(res2["status"], "duplicate_skipped")
                self.assertIn(res1["rel_path"], res2["existing_paths"])

                # 3. overwrite=True succeeds
                txt3, err3 = handle_tool_call(
                    indexer,
                    "save_knowledge",
                    {
                        "title": "架构沉淀",
                        "domain": "../escape_attempt/arch",
                        "content": "核心沉淀内容_Arch99\n",
                        "overwrite": True,
                    },
                )
                self.assertFalse(err3, txt3)
                self.assertEqual(json.loads(txt3)["status"], "saved")
            finally:
                indexer.close()

    def test_memory_store_dedup_recall_forget_and_markdown_rebuild(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_file = root / "state" / "knowledge.db"
            mirror = root / "ws" / "memory" / "MEMORY.md"

            # Opening empty store does NOT create MEMORY.md
            with MemoryStore(db_path=db_file, mirror_path=mirror) as ms:
                self.assertEqual(ms.build_prompt_summary(), "")
                self.assertFalse(mirror.exists())

                r1 = ms.remember(
                    "用户偏好简洁的中文技术汇报",
                    category="preference",
                    tags=["style"],
                    importance=4,
                    source="chat_1",
                )
                self.assertEqual(r1["status"], "remembered")
                self.assertTrue(mirror.is_file())

                # Deduplicate same (category, content) -> merge tags and keep max importance
                r2 = ms.remember(
                    "用户偏好简洁的中文技术汇报",
                    category="preference",
                    tags=["output", "style"],
                    importance=5,
                )
                self.assertEqual(r2["status"], "updated_existing")
                self.assertEqual(r2["memory"]["importance"], 5)
                self.assertEqual(set(r2["memory"]["tags"]), {"style", "output"})

                # Multiline content preserved losslessly in mirror
                r3 = ms.remember(
                    "第一行决策\n第二行补充说明",
                    category="decision",
                    tags=["arch"],
                    importance=4,
                )
                self.assertEqual(r3["status"], "remembered")

                # Hybrid recall (CJK + category filter)
                hits = ms.recall(query="中文技术", category="preference")
                self.assertEqual(len(hits), 1)
                self.assertIn("简洁", hits[0]["content"])

                # Prompt summary populated
                summary = ms.build_prompt_summary()
                self.assertIn("[preference]", summary)
                self.assertIn("用户偏好简洁的中文技术汇报", summary)

                # Delete knowledge.db and confirm lossless rebuild from MEMORY.md
                mem_id_to_forget = r1["memory"]["id"]

            db_file.unlink()
            for suffix in ("-wal", "-shm"):
                p = Path(str(db_file) + suffix)
                if p.exists():
                    p.unlink()

            with MemoryStore(db_path=db_file, mirror_path=mirror) as ms_rebuilt:
                all_mems = ms_rebuilt.recall(limit=10)
                self.assertEqual(len(all_mems), 2)
                multi = [m for m in all_mems if m["category"] == "decision"][0]
                self.assertEqual(multi["content"], "第一行决策\n第二行补充说明")
                self.assertTrue(ms_rebuilt.forget(mem_id_to_forget))
                self.assertEqual(ms_rebuilt.stats()["total_memories"], 1)

    async def test_mcp_server_db_persistence_and_web_ui_memory_apis(self) -> None:
        import shutil

        repo_root = Path(__file__).resolve().parents[1]
        src_dir = str(repo_root / "src")

        with tempfile.TemporaryDirectory() as tmp:
            vault_dir = Path(tmp) / "vault"
            shutil.copytree(repo_root / "sample_vault", vault_dir)
            state = Path(tmp) / "state"
            db_file = state / "knowledge.db"

            # 1. Start MCP server #1 with --db, remember a fact, archive knowledge, then close
            mcp1 = MCPClientManager()
            try:
                tools = await mcp1.connect_server(
                    name="pkm",
                    command=[
                        sys.executable,
                        "-m",
                        "pkm_agent.mcp_server.pkm_server",
                        "--vault",
                        str(vault_dir),
                        "--workspace",
                        str(Path(tmp) / "ws"),
                        "--db",
                        str(db_file),
                    ],
                    env={"PYTHONPATH": src_dir},
                )
                self.assertIn("save_knowledge", {t.name for t in tools})
                self.assertIn("remember", {t.name for t in tools})
                self.assertIn("recall_memory", {t.name for t in tools})
                rem = await mcp1.call_tool("m1", "remember", {"content": "跨重启记住的项目代号: Orion-7", "category": "project"})
                self.assertTrue(rem.ok, rem.content)
            finally:
                await mcp1.close_all()

            # 2. Start MCP server #2 pointing at the same --db -> memory persists
            mcp2 = MCPClientManager()
            try:
                await mcp2.connect_server(
                    name="pkm",
                    command=[
                        sys.executable,
                        "-m",
                        "pkm_agent.mcp_server.pkm_server",
                        "--vault",
                        str(vault_dir),
                        "--workspace",
                        str(Path(tmp) / "ws"),
                        "--db",
                        str(db_file),
                    ],
                    env={"PYTHONPATH": src_dir},
                )
                rec = await mcp2.call_tool("m2", "recall_memory", {"query": "Orion-7"})
                self.assertTrue(rec.ok, rec.content)
                self.assertIn("Orion-7", rec.content)
            finally:
                await mcp2.close_all()

            # 3. Web UI exposes /api/knowledge/stats and /api/memories CRUD
            app = PKMWebApp(vault_dir=vault_dir, state_dir=state, host="127.0.0.1", port=0)
            host, port = await app.start_server()
            base = f"http://{host}:{port}"
            try:
                c_st, st = await asyncio.to_thread(_http_json, f"{base}/api/knowledge/stats")
                self.assertEqual(c_st, 200)
                self.assertGreaterEqual(st["total_documents"], 3)
                self.assertGreaterEqual(st["memory"]["total_memories"], 1)

                c_add, added = await asyncio.to_thread(
                    _http_json,
                    f"{base}/api/memories",
                    "POST",
                    {"content": "Web UI 添加的偏好", "category": "preference", "importance": 5},
                )
                self.assertEqual(c_add, 200)
                new_id = added["memory"]["id"]

                c_list, listed = await asyncio.to_thread(_http_json, f"{base}/api/memories?q=Web")
                self.assertEqual(c_list, 200)
                self.assertTrue(any(m["id"] == new_id for m in listed["memories"]))

                # Empty content -> 400
                c_bad, _ = await asyncio.to_thread(_http_json, f"{base}/api/memories", "POST", {"content": "  "})
                self.assertEqual(c_bad, 400)

                # Delete memory -> 200, second delete -> 404
                c_del, d_res = await asyncio.to_thread(_http_json, f"{base}/api/memories/delete", "POST", {"id": new_id})
                self.assertEqual(c_del, 200)
                self.assertTrue(d_res["deleted"])
                c_del2, _ = await asyncio.to_thread(_http_json, f"{base}/api/memories/delete", "POST", {"id": new_id})
                self.assertEqual(c_del2, 404)

                # Verify cross-session memory summary is injected into status/prompt
                with app._open_memory_store() as ms:
                    self.assertIn("Orion-7", ms.build_prompt_summary())
            finally:
                await app.shutdown()


if __name__ == "__main__":
    unittest.main()
