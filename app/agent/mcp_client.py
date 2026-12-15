from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import os
from typing import Any, Dict, List, Optional


SAFE_MCP_ENV = {"PATH", "LANG", "LC_ALL", "TERM", "HOME", "TMPDIR", "TEMP", "TMP"}


@dataclass
class McpServerProcess:
    name: str
    command: str
    args: List[str]
    env: Dict[str, str] = field(default_factory=dict)
    read_only: bool = True
    process: Optional[asyncio.subprocess.Process] = None
    tools: List[Dict[str, Any]] = field(default_factory=list)
    pending: Dict[int, asyncio.Future[Dict[str, Any]]] = field(default_factory=dict)
    reader_task: Optional[asyncio.Task[None]] = None
    seq: int = 0
    error: Optional[str] = None
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def start(self) -> None:
        clean_env = {k: v for k, v in os.environ.items() if k in SAFE_MCP_ENV}
        for k, v in self.env.items():
            clean_env[str(k)] = str(v)
        self.process = await asyncio.create_subprocess_exec(
            self.command,
            *self.args,
            env=clean_env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self.reader_task = asyncio.create_task(self._read_loop())
        await self.request(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "agentopslab", "version": "3.0.0"},
            },
        )
        await self._write({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        res = await self.request("tools/list", {})
        self.tools = list(res.get("tools") or [])

    async def close(self) -> None:
        if self.reader_task:
            self.reader_task.cancel()
        for fut in self.pending.values():
            if not fut.done():
                fut.set_exception(RuntimeError("MCP server closed"))
        self.pending.clear()
        if self.process and self.process.returncode is None:
            self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), timeout=2)
            except asyncio.TimeoutError:
                self.process.kill()

    async def request(self, method: str, params: Dict[str, Any], timeout: float = 20.0) -> Dict[str, Any]:
        if not self.process or not self.process.stdin:
            raise RuntimeError(f"MCP server {self.name} is not running")
        async with self._lock:
            self.seq += 1
            req_id = self.seq
            fut: asyncio.Future[Dict[str, Any]] = asyncio.get_running_loop().create_future()
            self.pending[req_id] = fut
            try:
                await self._write({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
                return await asyncio.wait_for(fut, timeout=timeout)
            finally:
                self.pending.pop(req_id, None)

    async def _write(self, payload: Dict[str, Any]) -> None:
        assert self.process and self.process.stdin
        self.process.stdin.write((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
        await self.process.stdin.drain()

    async def _read_loop(self) -> None:
        assert self.process and self.process.stdout
        try:
            while True:
                raw = await self.process.stdout.readline()
                if not raw:
                    raise RuntimeError("MCP server exited")
                msg = json.loads(raw.decode("utf-8"))
                req_id = msg.get("id")
                fut = self.pending.get(req_id)
                if fut and not fut.done():
                    if "error" in msg:
                        fut.set_exception(RuntimeError(msg["error"].get("message", "MCP error")))
                    else:
                        fut.set_result(msg.get("result", {}))
        except asyncio.CancelledError:
            return
        except Exception as exc:
            self.error = str(exc)
            for fut in self.pending.values():
                if not fut.done():
                    fut.set_exception(exc)


class McpClientManager:
    """Optional cross-platform stdio MCP client manager with strict env isolation."""

    def __init__(self, servers_json: str = "") -> None:
        self.servers_json = servers_json
        self.servers: Dict[str, McpServerProcess] = {}

    async def start(self) -> None:
        if not self.servers_json:
            return
        try:
            configs = json.loads(self.servers_json)
        except json.JSONDecodeError:
            return
        if not isinstance(configs, list):
            return
        for cfg in configs:
            if not isinstance(cfg, dict) or not cfg.get("enabled", True) or not cfg.get("command"):
                continue
            name = str(cfg.get("name") or "mcp")
            srv = McpServerProcess(
                name=name,
                command=str(cfg["command"]),
                args=[str(a) for a in cfg.get("args", [])],
                env=dict(cfg.get("env") or {}),
                read_only=bool(cfg.get("read_only", True)),
            )
            self.servers[name] = srv
            try:
                await asyncio.wait_for(srv.start(), timeout=15.0)
            except Exception as exc:
                srv.error = str(exc)

    async def close(self) -> None:
        await asyncio.gather(*(srv.close() for srv in self.servers.values()), return_exceptions=True)

    def tool_definitions(self, *, mode: str = "react") -> List[Dict[str, Any]]:
        defs: List[Dict[str, Any]] = []
        for sname, srv in self.servers.items():
            if srv.error:
                continue
            if mode == "plan" and not srv.read_only:
                continue
            for tool in srv.tools:
                defs.append(
                    {
                        "type": "function",
                        "function": {
                            "name": f"mcp__{sname}__{tool['name']}",
                            "description": tool.get("description", f"MCP tool {tool['name']}"),
                            "parameters": tool.get("inputSchema", {"type": "object"}),
                        },
                    }
                )
        return defs

    async def call_tool(self, compound_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        _, sname, tname = compound_name.split("__", 2)
        srv = self.servers.get(sname)
        if not srv or srv.error:
            raise RuntimeError(f"MCP server '{sname}' unavailable")
        result = await srv.request("tools/call", {"name": tname, "arguments": arguments})
        return {
            "content": result.get("content", []),
            "isError": bool(result.get("isError", False)),
        }
