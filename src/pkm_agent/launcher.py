"""Unified desktop executable & CLI dispatcher for pkm-agent.

Supports:
- No args (double-click launch): starts Web UI and opens the default browser.
- `web [args...]`           : starts local Web UI & Feishu bot server.
- `cli [args...]`           : runs terminal Agent CLI.
- `feishu-setup [args...]`  : interactive Feishu long-connection setup wizard.
- `version` / `--version`   : prints version and exits.
- `_mcp-pkm` / `_mcp-feishu`: internal stdio MCP server hooks for frozen builds.
"""

from __future__ import annotations

import multiprocessing
import os
from pathlib import Path
import sys

from pkm_agent import __version__
from pkm_agent._packaging import configure_utf8_stdio, is_frozen


_HELP_TEXT = """pkm-agent {version} — 个人知识库通用 Agent

用法:
  pkm-agent                       启动本地 Web 工作台并自动打开浏览器（双击默认行为）
  pkm-agent web [参数...]         启动本地 Web 工作台与飞书长连接机器人
  pkm-agent cli [参数...]         运行命令行 Agent（支持 --vault / --files / --query / --demo）
  pkm-agent feishu-setup [参数]   飞书长连接机器人交互式配置向导
  pkm-agent --version             显示版本号

示例:
  pkm-agent web --port 8765 --open-browser
  pkm-agent cli --vault ./notes --query "汇总架构要点"
  pkm-agent feishu-setup --print-permissions
"""

_CLI_ONLY_FLAGS = frozenset(
    {
        "--query",
        "--demo",
        "--show-tree",
        "--session",
        "--fork",
        "--provider",
        "--model",
        "--max-steps",
        "--auto-approve",
        "--auto-approve-drafts",
        "--no-thinking",
        "--enable-feishu",
        "--skills-dir",
        "--prompts-dir",
        "--engine",
    }
)


def _cwd_is_writable() -> bool:
    cwd = Path.cwd().resolve()
    if str(cwd) == cwd.anchor:
        return False
    return os.access(cwd, os.W_OK | os.X_OK)


def _default_web_args() -> list[str]:
    args = ["--open-browser"]
    if is_frozen() and not _cwd_is_writable():
        args.extend(["--state-dir", str(Path.home() / ".pkm-agent")])
    return args


def dispatch(argv: list[str] | None = None) -> None:
    """Dispatch command-line arguments to the appropriate pkm-agent entrypoint."""
    args = list(sys.argv[1:] if argv is None else argv)

    if not args:
        from pkm_agent import web_ui

        sys.argv = ["pkm-agent web", *_default_web_args()]
        web_ui.main()
        return

    first = args[0]
    rest = args[1:]

    if first in {"--version", "-V", "version"}:
        print(f"pkm-agent {__version__}")
        return

    if first in {"-h", "--help", "help"}:
        print(_HELP_TEXT.format(version=__version__))
        return

    if first == "_mcp-pkm":
        from pkm_agent.mcp_server import pkm_server

        sys.argv = ["pkm-mcp", *rest]
        pkm_server.main()
        return

    if first == "_mcp-feishu":
        from pkm_agent.mcp_server import feishu_server

        sys.argv = ["feishu-mcp", *rest]
        feishu_server.main()
        return

    if first == "web":
        from pkm_agent import web_ui

        sys.argv = ["pkm-agent web", *rest]
        web_ui.main()
        return

    if first == "cli":
        from pkm_agent import cli

        sys.argv = ["pkm-agent cli", *rest]
        cli.main()
        return

    if first == "feishu-setup":
        from pkm_agent import feishu_setup

        sys.argv = ["pkm-agent feishu-setup", *rest]
        feishu_setup.main()
        return

    # Flags passed without an explicit subcommand: infer CLI vs Web UI.
    if any(tok.split("=", 1)[0] in _CLI_ONLY_FLAGS for tok in args):
        from pkm_agent import cli

        sys.argv = ["pkm-agent cli", *args]
        cli.main()
        return

    from pkm_agent import web_ui

    sys.argv = ["pkm-agent web", *args]
    web_ui.main()


def main() -> None:
    multiprocessing.freeze_support()
    configure_utf8_stdio()
    dispatch()


if __name__ == "__main__":
    main()
