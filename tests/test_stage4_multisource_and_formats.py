"""Stage-4 tests: multi-source input (folder / file list / pure Feishu) + multi-format parser & exporter."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from pkm_agent.mcp_server.exporter import export_document
from pkm_agent.mcp_server.indexer import VaultIndexer
from pkm_agent.mcp_server.parser import parse_document
from pkm_agent.mcp_server.pkm_server import handle_tool_call
from pkm_agent.runtime.guardrails import DEFAULT_POLICY_MAP, RiskLevel
from pkm_agent.web_ui import PKMWebApp

_HAS_DOCS = all(
    importlib.util.find_spec(mod) is not None for mod in ("docx", "pptx", "pypdf", "reportlab")
)


SAMPLE_MD = """# 多源知识库设计备忘

这是 Stage-4 多格式解析与导出的端到端测试文档。

## 核心能力

- 支持普通文件夹、零散文件列表和纯飞书模式
- 支持 PDF、DOCX、PPTX 统一索引检索

| 格式 | 解析后端 | 导出支持 |
| --- | --- | --- |
| DOCX | python-docx / stdlib | 支持 |
| PPTX | python-pptx / stdlib | 支持 |
| PDF | pypdf | reportlab |

## 代码示例

```python
print("hello pkm-agent")
```
"""


class TestStage4MultiSourceAndFormats(unittest.TestCase):
    @unittest.skipUnless(_HAS_DOCS, "requires optional pkm-agent[docs] dependencies")
    def test_exporter_and_parser_roundtrip_all_formats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            # 1. Export to all 5 formats
            for fmt in ("md", "html", "docx", "pptx", "pdf"):
                raw_res = export_document(ws, f"stage4_demo.{fmt}", fmt, SAMPLE_MD, title="多源知识库设计备忘")
                res = json.loads(raw_res)
                self.assertEqual(res["status"], "exported")
                self.assertEqual(res["format"], fmt)
                out_file = Path(res["abs_path"])
                self.assertTrue(out_file.is_file())
                self.assertGreater(res["bytes"], 0)
                self.assertTrue(out_file.resolve().is_relative_to((ws / "exports").resolve()))

            # 2. Parse DOCX via python-docx AND zero-dep stdlib-ooxml fallback
            docx_file = ws / "exports" / "stage4_demo.docx"
            parsed_docx = parse_document(docx_file, force_stdlib=False)
            self.assertEqual(parsed_docx.fmt, "docx")
            self.assertIn("核心能力", parsed_docx.body)
            self.assertIn("python-docx / stdlib", parsed_docx.body)

            parsed_docx_stdlib = parse_document(docx_file, force_stdlib=True)
            self.assertEqual(parsed_docx_stdlib.backend, "stdlib-ooxml")
            self.assertIn("核心能力", parsed_docx_stdlib.body)
            self.assertIn("python-docx / stdlib", parsed_docx_stdlib.body)

            # 3. Parse PPTX via python-pptx AND zero-dep stdlib-ooxml fallback
            pptx_file = ws / "exports" / "stage4_demo.pptx"
            parsed_pptx = parse_document(pptx_file, force_stdlib=False)
            self.assertEqual(parsed_pptx.fmt, "pptx")
            self.assertIn("Slide", parsed_pptx.body)
            self.assertIn("核心能力", parsed_pptx.body)

            parsed_pptx_stdlib = parse_document(pptx_file, force_stdlib=True)
            self.assertEqual(parsed_pptx_stdlib.backend, "stdlib-ooxml")
            self.assertIn("核心能力", parsed_pptx_stdlib.body)

            # 4. Parse PDF via pypdf
            pdf_file = ws / "exports" / "stage4_demo.pdf"
            parsed_pdf = parse_document(pdf_file, force_stdlib=False)
            self.assertEqual(parsed_pdf.fmt, "pdf")
            self.assertEqual(parsed_pdf.backend, "pypdf")
            self.assertGreaterEqual(parsed_pdf.page_count, 1)
            self.assertIn("Stage-4", parsed_pdf.body)

    @unittest.skipUnless(_HAS_DOCS, "requires optional pkm-agent[docs] dependencies")
    def test_file_list_mode_and_sandbox_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dir_a = root / "folder_a"
            dir_b = root / "folder_b"
            ws = root / "workspace"
            dir_a.mkdir()
            dir_b.mkdir()

            f_md = dir_a / "notes.md"
            f_md.write_text("# 零散笔记\n\n关键词：AlphaToken2026\n", encoding="utf-8")
            f_secret = dir_a / "unlisted_secret.md"
            f_secret.write_text("SECRET_DO_NOT_READ", encoding="utf-8")

            # Generate a real .docx in dir_b
            exp = json.loads(export_document(dir_b, "brief.docx", "docx", "# 架构简报\n\n关键词：BetaDocxToken\n"))
            f_docx = Path(exp["abs_path"])

            # Index ONLY the explicit file list (vault_root=None)
            indexer = VaultIndexer(vault_root=None, source_files=[f_md, f_docx], workspace_root=ws)
            items = indexer.list_notes()
            paths = {it["rel_path"] for it in items}
            self.assertEqual(paths, {"files/notes.md", "files/brief.docx"})

            # Hybrid search finds keyword inside .docx!
            hits = indexer.search_notes("BetaDocxToken")
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["rel_path"], "files/brief.docx")
            self.assertEqual(hits[0]["format"], "docx")

            # Reading listed .docx returns parsed Markdown
            content = indexer.read_note("files/brief.docx")
            self.assertIn("BetaDocxToken", content)

            # Unlisted sibling file cannot be read
            with self.assertRaises((FileNotFoundError, PermissionError)):
                indexer.read_note("files/unlisted_secret.md")

            # export_document tool via MCP handle_tool_call works and writes into workspace/exports/
            out_txt, is_err = handle_tool_call(
                indexer,
                "export_document",
                {"filename": "from_source.html", "format": "html", "source_rel_path": "files/brief.docx"},
            )
            self.assertFalse(is_err, out_txt)
            out_obj = json.loads(out_txt)
            self.assertTrue(Path(out_obj["abs_path"]).is_file())
            self.assertEqual(DEFAULT_POLICY_MAP["export_document"], RiskLevel.LOW_WRITE)

            # propose_git_patch fails gracefully when no Git vault is mounted
            err_msg, is_err = handle_tool_call(
                indexer,
                "propose_git_patch",
                {"branch": "agent/test", "rel_path": "files/notes.md", "new_content": "x", "commit_msg": "msg"},
            )
            self.assertTrue(is_err)
            self.assertIn("propose_git_patch requires a local Git folder", err_msg)

    def test_web_ui_pure_feishu_mode_and_hot_reload_files(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state_dir = root / "state"
                extra_txt = root / "standalone.txt"
                extra_txt.write_text("独立文本文件\n关键词：GammaStandalone", encoding="utf-8")

                # Start PKMWebApp with NO vault_dir and NO source_files (Pure Feishu / workspace-only mode)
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

                    st = await asyncio.to_thread(_get, "/api/status")
                    self.assertEqual(st["vault"], "")
                    self.assertEqual(st["source_files"], [])
                    tool_names = [t["name"] for t in st["tools"]]
                    self.assertIn("export_document", tool_names)

                    # Hot-reload source_files via POST /api/config
                    cfg_res = await asyncio.to_thread(_post, "/api/config", {"source_files": [str(extra_txt)]})
                    self.assertEqual(cfg_res["status"], "saved")
                    st2 = await asyncio.to_thread(_get, "/api/status")
                    self.assertEqual(len(st2["source_files"]), 1)

                    # Verify MCP tool can now search the hot-reloaded file!
                    search_res = await app.mcp.call_tool("t1", "search_notes", {"query": "GammaStandalone"})
                    self.assertTrue(search_res.ok)
                    self.assertIn("files/standalone.txt", search_res.content)
                finally:
                    await app.shutdown()

        asyncio.run(_run())


    @unittest.skipUnless(_HAS_DOCS, "requires optional pkm-agent[docs] dependencies")
    def test_web_ui_drag_drop_multipart_upload_and_remove(self) -> None:
        import base64

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state_dir = root / "state"
                gen_dir = root / "gen"
                docx_res = json.loads(
                    export_document(gen_dir, "arch_upload.docx", "docx", "# 上传测试\n\n关键词：UploadDocxMagic99\n")
                )
                pdf_res = json.loads(
                    export_document(gen_dir, "paper_upload.pdf", "pdf", "# PDF Upload\n\nKeyword: UploadPdfMagic77\n")
                )
                docx_bytes = Path(docx_res["abs_path"]).read_bytes()
                pdf_bytes = Path(pdf_res["abs_path"]).read_bytes()

                app = PKMWebApp(vault_dir=None, state_dir=state_dir, host="127.0.0.1", port=0)
                host, port = await app.start_server()
                base = f"http://{host}:{port}"
                try:
                    # 1. Multipart form-data upload (.docx + .md + unsupported .exe)
                    boundary = "----PKMAgentTestBoundary12345"
                    body_parts = [
                        f"--{boundary}\r\nContent-Disposition: form-data; name=\"session_id\"\r\n\r\nsess_drop\r\n".encode("utf-8"),
                        (
                            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"arch_upload.docx\"\r\n"
                            "Content-Type: application/vnd.openxmlformats-officedocument.wordprocessingml.document\r\n\r\n"
                        ).encode("utf-8") + docx_bytes + b"\r\n",
                        (
                            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"quick.md\"\r\n"
                            "Content-Type: text/markdown\r\n\r\n"
                        ).encode("utf-8") + "# 速记\n关键词：UploadMdMagic88\n".encode("utf-8") + b"\r\n",
                        (
                            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"malware.exe\"\r\n"
                            "Content-Type: application/octet-stream\r\n\r\nMZ"
                        ).encode("utf-8") + b"\r\n",
                        f"--{boundary}--\r\n".encode("utf-8"),
                    ]
                    mp_body = b"".join(body_parts)

                    def _upload_mp() -> dict:
                        req = urllib.request.Request(
                            base + "/api/upload",
                            data=mp_body,
                            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                            method="POST",
                        )
                        with urllib.request.urlopen(req, timeout=10) as resp:
                            return json.loads(resp.read().decode("utf-8"))

                    up_res = await asyncio.to_thread(_upload_mp)
                    self.assertEqual(up_res["status"], "indexed")
                    self.assertEqual(len(up_res["uploaded"]), 2)
                    self.assertEqual(len(up_res["rejected"]), 1)
                    self.assertIn("malware.exe", up_res["rejected"][0])

                    # 2. Immediately searchable via MCP tools
                    s1 = await app.mcp.call_tool("u1", "search_notes", {"query": "UploadDocxMagic99"})
                    self.assertTrue(s1.ok)
                    self.assertIn("arch_upload.docx", s1.content)

                    s2 = await app.mcp.call_tool("u2", "search_notes", {"query": "UploadMdMagic88"})
                    self.assertTrue(s2.ok)
                    self.assertIn("quick.md", s2.content)

                    # 3. JSON base64 upload (.pdf)
                    def _post_json(path: str, payload: dict) -> dict:
                        req = urllib.request.Request(
                            base + path,
                            data=json.dumps(payload).encode("utf-8"),
                            headers={"Content-Type": "application/json"},
                            method="POST",
                        )
                        with urllib.request.urlopen(req, timeout=10) as resp:
                            return json.loads(resp.read().decode("utf-8"))

                    pdf_up = await asyncio.to_thread(
                        _post_json,
                        "/api/upload",
                        {
                            "session_id": "sess_drop",
                            "filename": "paper_upload.pdf",
                            "content_base64": base64.b64encode(pdf_bytes).decode("ascii"),
                        },
                    )
                    self.assertEqual(pdf_up["status"], "indexed")
                    s3 = await app.mcp.call_tool("u3", "search_notes", {"query": "UploadPdfMagic77"})
                    self.assertTrue(s3.ok)
                    self.assertIn("paper_upload.pdf", s3.content)

                    # 4. Remove uploaded quick.md and verify it disappears from index
                    quick_id = next(x["id"] for x in pdf_up["uploaded_files"] if x["filename"] == "quick.md")
                    rm_res = await asyncio.to_thread(_post_json, "/api/uploads/remove", {"id": quick_id})
                    self.assertEqual(rm_res["removed"], quick_id)
                    s4 = await app.mcp.call_tool("u4", "search_notes", {"query": "UploadMdMagic88"})
                    self.assertNotIn("quick.md", s4.content)
                finally:
                    await app.shutdown()

        asyncio.run(_run())

    @unittest.skipUnless(_HAS_DOCS, "requires optional pkm-agent[docs] dependencies")
    def test_web_ui_exports_list_and_download(self) -> None:
        import urllib.error

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state_dir = root / "state"
                app = PKMWebApp(vault_dir=None, state_dir=state_dir, host="127.0.0.1", port=0)
                host, port = await app.start_server()
                base = f"http://{host}:{port}"
                try:
                    # Export a Chinese-named Word document and a PDF via MCP export_document
                    r1 = await app.mcp.call_tool(
                        "e1",
                        "export_document",
                        {"filename": "阶段4总结.docx", "format": "docx", "content": "# 阶段4总结\n\n测试一键下载。"},
                    )
                    self.assertTrue(r1.ok, r1.content)
                    exp_path = Path(json.loads(r1.content)["abs_path"])

                    def _get_json(path: str) -> dict:
                        with urllib.request.urlopen(base + path, timeout=5) as resp:
                            return json.loads(resp.read().decode("utf-8"))

                    exp_list = await asyncio.to_thread(_get_json, "/api/exports")
                    self.assertEqual(len(exp_list["exported_files"]), 1)
                    item = exp_list["exported_files"][0]
                    self.assertEqual(item["filename"], "阶段4总结.docx")
                    self.assertEqual(item["format"], "docx")

                    # Download binary and verify exact bytes + headers
                    def _download(url_path: str) -> tuple[bytes, str, str]:
                        with urllib.request.urlopen(base + url_path, timeout=5) as resp:
                            return (
                                resp.read(),
                                resp.headers.get("Content-Type", ""),
                                resp.headers.get("Content-Disposition", ""),
                            )

                    blob, ctype, cdisp = await asyncio.to_thread(_download, item["download_url"])
                    self.assertEqual(blob, exp_path.read_bytes())
                    self.assertIn("wordprocessingml", ctype)
                    self.assertIn("attachment;", cdisp)
                    self.assertIn("filename*=UTF-8''", cdisp)

                    # Path traversal must be rejected with 404
                    def _try_traversal() -> int:
                        try:
                            urllib.request.urlopen(base + "/api/exports/download/..%2Fweb_config.json", timeout=5)
                            return 200
                        except urllib.error.HTTPError as e:
                            return e.code

                    code = await asyncio.to_thread(_try_traversal)
                    self.assertEqual(code, 404)
                finally:
                    await app.shutdown()

        asyncio.run(_run())

    @unittest.skipUnless(_HAS_DOCS, "requires optional pkm-agent[docs] dependencies")
    def test_default_templates_auto_applied_for_docx_and_pptx(self) -> None:
        import docx
        import pptx

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            docx_res = json.loads(export_document(ws, "templated.docx", "docx", SAMPLE_MD, title="模板测试 Word"))
            self.assertEqual(docx_res["template_used"], "reference.docx")
            d = docx.Document(docx_res["abs_path"])
            # A4 width ~21.0cm from templates/reference.docx and custom header text preserved
            self.assertAlmostEqual(d.sections[0].page_width.cm, 21.0, places=1)
            self.assertIn("pkm-agent", d.sections[0].header.paragraphs[0].text)

            pptx_res = json.loads(export_document(ws, "templated.pptx", "pptx", SAMPLE_MD, title="模板测试 PPT"))
            self.assertEqual(pptx_res["template_used"], "slides_master.pptx")
            prs = pptx.Presentation(pptx_res["abs_path"])
            # 16:9 widescreen (13.333 x 7.5 in) from templates/slides_master.pptx
            self.assertAlmostEqual(prs.slide_width.inches, 13.333, places=2)
            self.assertAlmostEqual(prs.slide_height.inches, 7.5, places=2)
            self.assertGreaterEqual(len(prs.slides), 2)

    @unittest.skipUnless(_HAS_DOCS, "requires optional pkm-agent[docs] dependencies")
    def test_exporter_inline_markdown_and_pptx_table_pagination(self) -> None:
        import docx
        import pptx
        from pkm_agent.mcp_server.exporter import export_document

        md = (
            "# 季度复盘\n\n"
            "这是包含 **重点加粗**、*斜体*、`code_val` 和 [文档链接](https://example.com) 的段落。\n\n"
            "## 要点拆页测试\n"
            "- **第一条** 内容\n- 第二条 内容\n- 第三条 内容\n- 第四条 内容\n"
            "- 第五条 内容\n- 第六条 内容\n- 第七条 自动翻页\n- 第八条 自动翻页\n\n"
            "## 对比表\n"
            "| 维度 | 方案A | 方案B |\n"
            "| --- | --- | --- |\n"
            "| 速度 | **快** | 慢 |\n"
            "| 成本 | 低 | 高 |\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            # DOCX: no raw ** markers, bold run applied
            res_docx = json.loads(export_document(ws, "inline_check", "docx", md))
            d = docx.Document(res_docx["abs_path"])
            full_docx_text = "\n".join(p.text for p in d.paragraphs)
            self.assertNotIn("**", full_docx_text)
            self.assertIn("重点加粗", full_docx_text)
            self.assertTrue(any(r.bold and "重点加粗" in r.text for p in d.paragraphs for r in p.runs))

            # PPTX: auto-pagination (8 bullets -> 2 slides) + native table slide + no raw **
            res_pptx = json.loads(export_document(ws, "inline_check", "pptx", md))
            prs = pptx.Presentation(res_pptx["abs_path"])
            titles = [s.shapes.title.text for s in prs.slides if s.shapes.title]
            self.assertTrue(any("（续）" in t for t in titles), f"Expected continuation slide, got {titles}")
            has_native_table = any(sh.has_table for s in prs.slides for sh in s.shapes)
            self.assertTrue(has_native_table, "Expected native PowerPoint table shape")
            all_ppt_text = "\n".join(
                sh.text for s in prs.slides for sh in s.shapes if sh.has_text_frame
            )
            self.assertNotIn("**", all_ppt_text)

if __name__ == "__main__":
    unittest.main()
