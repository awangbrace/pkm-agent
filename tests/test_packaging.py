"""Unit tests for frozen-binary packaging helpers, launcher dispatch, and Windows-safe SQLite URIs."""

from __future__ import annotations

import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from pkm_agent import __version__
from pkm_agent._packaging import mcp_server_command
from pkm_agent import launcher
from pkm_agent.mcp_server.exporter import default_templates_dir
from pkm_agent.mcp_server.indexer import VaultIndexer
from pkm_agent.runtime.skills import default_repo_dir
from pkm_agent.web_ui import PKMWebApp


class TestPackaging(unittest.TestCase):
    def test_mcp_server_command_unfrozen_and_frozen(self) -> None:
        cmd_pkm, env_pkm = mcp_server_command("pkm", ["--workspace", "/tmp/ws"])
        self.assertEqual(cmd_pkm[:3], [sys.executable, "-m", "pkm_agent.mcp_server.pkm_server"])
        self.assertIn("PYTHONPATH", env_pkm)

        cmd_fs, env_fs = mcp_server_command("feishu", ["--state-dir", "/tmp/st"])
        self.assertEqual(cmd_fs[:3], [sys.executable, "-m", "pkm_agent.mcp_server.feishu_server"])
        self.assertIn("PYTHONPATH", env_fs)

        with self.assertRaises(ValueError):
            mcp_server_command("unknown", [])

        with mock.patch.object(sys, "frozen", True, create=True):
            f_pkm, f_env_pkm = mcp_server_command("pkm", ["--workspace", "/tmp/ws"])
            self.assertEqual(f_pkm, [sys.executable, "_mcp-pkm", "--workspace", "/tmp/ws"])
            self.assertEqual(f_env_pkm, {})

            f_fs, f_env_fs = mcp_server_command("feishu", ["--state-dir", "/tmp/st"])
            self.assertEqual(f_fs, [sys.executable, "_mcp-feishu", "--state-dir", "/tmp/st"])
            self.assertEqual(f_env_fs, {})

    def test_resource_discovery_from_frozen_meipass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            (bundle / "skills").mkdir(parents=True)
            (bundle / "prompts").mkdir(parents=True)
            (bundle / "templates").mkdir(parents=True)
            empty_cwd = Path(tmp) / "empty_cwd"
            empty_cwd.mkdir()

            with (
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(sys, "_MEIPASS", str(bundle), create=True),
                mock.patch.object(Path, "cwd", return_value=empty_cwd),
            ):
                self.assertEqual(default_repo_dir("skills"), (bundle / "skills").resolve())
                self.assertEqual(default_repo_dir("prompts"), (bundle / "prompts").resolve())
                self.assertEqual(default_templates_dir(), (bundle / "templates").resolve())

    def test_launcher_dispatch_routing(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            launcher.dispatch(["--version"])
        self.assertIn(f"pkm-agent {__version__}", out.getvalue())

        help_out = io.StringIO()
        with contextlib.redirect_stdout(help_out):
            launcher.dispatch(["--help"])
        self.assertIn("pkm-agent web", help_out.getvalue())
        self.assertIn("pkm-agent cli", help_out.getvalue())

        orig_argv = sys.argv[:]
        try:
            with mock.patch("pkm_agent.web_ui.main") as web_main:
                launcher.dispatch([])
                web_main.assert_called_once()
                self.assertIn("--open-browser", sys.argv)

            with mock.patch("pkm_agent.web_ui.main") as web_main:
                launcher.dispatch(["web", "--port", "9000"])
                web_main.assert_called_once()
                self.assertEqual(sys.argv, ["pkm-agent web", "--port", "9000"])

            with mock.patch("pkm_agent.cli.main") as cli_main:
                launcher.dispatch(["cli", "--demo", "--query", "hi"])
                cli_main.assert_called_once()
                self.assertEqual(sys.argv, ["pkm-agent cli", "--demo", "--query", "hi"])

            with mock.patch("pkm_agent.cli.main") as cli_main:
                launcher.dispatch(["--query", "hi", "--demo"])
                cli_main.assert_called_once()
                self.assertEqual(sys.argv, ["pkm-agent cli", "--query", "hi", "--demo"])

            with mock.patch("pkm_agent.mcp_server.pkm_server.main") as pkm_main:
                launcher.dispatch(["_mcp-pkm", "--workspace", "/tmp/w"])
                pkm_main.assert_called_once()
                self.assertEqual(sys.argv, ["pkm-mcp", "--workspace", "/tmp/w"])

            with mock.patch("pkm_agent.mcp_server.feishu_server.main") as fs_main:
                launcher.dispatch(["_mcp-feishu", "--state-dir", "/tmp/s"])
                fs_main.assert_called_once()
                self.assertEqual(sys.argv, ["feishu-mcp", "--state-dir", "/tmp/s"])

            with mock.patch("pkm_agent.feishu_setup.main") as setup_main:
                launcher.dispatch(["feishu-setup", "--print-permissions"])
                setup_main.assert_called_once()
                self.assertEqual(sys.argv, ["pkm-agent feishu-setup", "--print-permissions"])
        finally:
            sys.argv = orig_argv

    def test_web_ui_readonly_stats_uri_with_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "dir with spaces"
            vault = root / "my vault"
            state = root / "my state"
            vault.mkdir(parents=True)
            state.mkdir(parents=True)
            (vault / "note.md").write_text("# Hello\n\nSpacePathToken\n", encoding="utf-8")

            idx = VaultIndexer(vault_root=vault, db_path=state / "knowledge.db", workspace_root=vault)
            idx.close()

            app = PKMWebApp(vault_dir=vault, state_dir=state, host="127.0.0.1", port=0)
            stats = app._get_knowledge_stats()
            self.assertNotIn("error", stats)
            self.assertEqual(stats["total_documents"], 1)


if __name__ == "__main__":
    unittest.main()
