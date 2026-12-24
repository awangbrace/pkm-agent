"""Frozen-binary and cross-platform runtime helpers (pure stdlib, no internal imports)."""

from __future__ import annotations

from pathlib import Path
import sys


def is_frozen() -> bool:
    """Return True when running inside a PyInstaller (or similar) frozen executable."""
    return bool(getattr(sys, "frozen", False))


def frozen_bundle_dir() -> Path | None:
    """Return the bundled resource root when frozen, otherwise None."""
    if not is_frozen():
        return None
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass).resolve()
    return Path(sys.executable).resolve().parent


def configure_utf8_stdio() -> None:
    """Force UTF-8 encoding on stdio streams (prevents Windows GBK/cp1252 JSON-RPC issues)."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream is None or not hasattr(stream, "reconfigure"):
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError, AttributeError):
            pass


def mcp_server_command(server_name: str, extra_args: list[str]) -> tuple[list[str], dict[str, str]]:
    """Build (argv, env_overrides) to spawn a bundled MCP stdio server."""
    if server_name == "pkm":
        subcmd = "_mcp-pkm"
        module = "pkm_agent.mcp_server.pkm_server"
    elif server_name == "feishu":
        subcmd = "_mcp-feishu"
        module = "pkm_agent.mcp_server.feishu_server"
    else:
        raise ValueError(f"Unknown MCP server name: {server_name}")

    if is_frozen():
        return [sys.executable, subcmd, *extra_args], {}

    src_dir = str(Path(__file__).resolve().parents[1])
    return [sys.executable, "-m", module, *extra_args], {"PYTHONPATH": src_dir}
