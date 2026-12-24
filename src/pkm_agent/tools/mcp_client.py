"""Async MCP stdio client manager (pure Python stdlib, JSON-RPC 2.0)."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from pkm_agent import __version__
from pkm_agent.models import ToolResult, ToolSpec


_MCP_STREAM_LIMIT = 16 * 1024 * 1024  # 16 MiB


class _StdioMCPConnection:
    def __init__(self, name: str, proc: asyncio.subprocess.Process) -> None:
        self.name = name
        self.proc = proc
        self._next_id = 1
        self._lock = asyncio.Lock()

    async def request(self, method: str, params: dict[str, Any] | None = None, timeout: float = 30.0) -> dict[str, Any]:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        async with self._lock:
            req_id = self._next_id
            self._next_id += 1
            payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
            self.proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            await self.proc.stdin.drain()

            deadline = asyncio.get_running_loop().time() + timeout
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise asyncio.TimeoutError(f"Timed out waiting for MCP response id={req_id} from '{self.name}'")
                raw = await asyncio.wait_for(self.proc.stdout.readline(), timeout=remaining)
                if not raw:
                    stderr_out = ""
                    if self.proc.stderr:
                        stderr_out = (await self.proc.stderr.read()).decode("utf-8", errors="replace")
                    raise ConnectionError(f"MCP server '{self.name}' closed stdout. stderr={stderr_out}")
                resp = json.loads(raw.decode("utf-8"))
                if resp.get("id") != req_id:
                    continue
                if "error" in resp:
                    raise RuntimeError(f"MCP error {resp['error']}")
                return resp.get("result", {})

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        assert self.proc.stdin is not None
        async with self._lock:
            payload = {"jsonrpc": "2.0", "method": method, "params": params or {}}
            self.proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            await self.proc.stdin.drain()

    async def close(self) -> None:
        if self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                self.proc.kill()


class MCPClientManager:
    """Manages one or more stdio MCP servers and routes tool calls."""

    def __init__(self) -> None:
        self._conns: dict[str, _StdioMCPConnection] = {}
        self._tool_map: dict[str, ToolSpec] = {}

    async def disconnect_server(self, name: str) -> None:
        conn = self._conns.pop(name, None)
        if conn is not None:
            await conn.close()
        self._tool_map = {k: v for k, v in self._tool_map.items() if v.server_name != name}

    async def connect_server(
        self,
        name: str,
        command: list[str],
        env: dict[str, str] | None = None,
    ) -> list[ToolSpec]:
        if name in self._conns:
            await self.disconnect_server(name)
        merged_env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", **(env or {})}
        proc = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=merged_env,
            limit=_MCP_STREAM_LIMIT,
        )
        conn = _StdioMCPConnection(name, proc)
        try:
            await conn.request(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "pkm-agent", "version": __version__},
                },
            )
            await conn.notify("notifications/initialized")
            tools_resp = await conn.request("tools/list")
        except Exception:
            await conn.close()
            self._conns.pop(name, None)
            raise
        self._conns[name] = conn

        specs: list[ToolSpec] = []
        for item in tools_resp.get("tools", []):
            spec = ToolSpec(
                name=item["name"],
                description=item.get("description", ""),
                input_schema=item.get("inputSchema", {"type": "object", "properties": {}}),
                server_name=name,
            )
            self._tool_map[spec.name] = spec
            specs.append(spec)
        return specs

    def list_tools(self) -> list[ToolSpec]:
        return list(self._tool_map.values())

    async def call_tool(self, call_id: str, name: str, arguments: dict[str, Any]) -> ToolResult:
        spec = self._tool_map.get(name)
        if not spec:
            return ToolResult(
                call_id=call_id,
                tool_name=name,
                ok=False,
                content=f"Tool '{name}' is not registered.",
                error_hint=f"可用工具列表: {', '.join(self._tool_map.keys())}",
            )

        conn = self._conns[spec.server_name]
        try:
            result = await conn.request("tools/call", {"name": name, "arguments": arguments})
            parts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
            text = "\n".join(parts)
            is_err = bool(result.get("isError", False))
            hint = "请检查参数名称或路径（先用 list_notes / search_notes 确认真实路径）" if is_err else None
            return ToolResult(call_id=call_id, tool_name=name, ok=not is_err, content=text, error_hint=hint)
        except Exception as exc:
            return ToolResult(
                call_id=call_id,
                tool_name=name,
                ok=False,
                content=f"{type(exc).__name__}: {exc}",
                error_hint="工具调用超时或异常，请精简参数后重试。",
            )

    async def close_all(self) -> None:
        for conn in self._conns.values():
            await conn.close()
        self._conns.clear()
        self._tool_map.clear()
