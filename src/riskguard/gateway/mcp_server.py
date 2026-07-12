"""MCP(Model Context Protocol)stdio 服务器外壳:握手 + 工具分发。

MCP 的 stdio 传输就是逐行 JSON-RPC 2.0;一个 tools-only 服务器只需要响应
``initialize`` / ``notifications/initialized`` / ``tools/list`` / ``tools/call`` /
``ping``。这里用纯标准库实现这个稳定的小切面,不引官方 SDK(它会拖进
pydantic/anyio/httpx 一整串依赖,违背本库"核心零依赖"的立身之本)。协议若
日后长出闸门需要的新能力,工具层(:mod:`riskguard.gateway.tools`)与传输已经
解耦,可以在 ``riskguard[mcp]`` extra 后面挂官方 SDK 外壳而不动核心。

协议行为约定:

* 工具**执行**失败(参数非法、风控内部错误)按 MCP 规范以
  ``result.isError = true`` 的内容返回——那是"工具跑了但失败",代理应当读文本;
* **未知工具**(含被刻意排除的 ``reset_breaker``)是协议层错误,报
  JSON-RPC ``invalid params``;
* 人读的日志一律走 stderr——stdout 是协议信道,一个杂散 print 就能毒死会话。
"""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from .. import __version__
from ._jsonrpc import (
    INVALID_PARAMS,
    METHOD_NOT_FOUND,
    JsonRpcError,
    serve_lines,
)
from .tools import GatewayToolset, ToolError, UnknownToolError

#: 实现的 MCP 协议版本;客户端报同版本则回显,否则回我们支持的这个。
PROTOCOL_VERSION = "2025-03-26"


def _tool_result(payload: dict, *, is_error: bool = False) -> dict:
    content = [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]
    result: dict[str, Any] = {"content": content}
    if is_error:
        result["isError"] = True
    return result


def serve(
    toolset: GatewayToolset,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> None:
    """在 ``stdin``/``stdout`` 上跑一个 MCP 会话直到 EOF。

    参数可注入内存流用于测试;缺省用真实的进程标准流。
    """
    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stdout

    def dispatch(method: str, params: dict) -> Any:
        if method == "initialize":
            client_version = params.get("protocolVersion")
            return {
                "protocolVersion": (
                    client_version if client_version == PROTOCOL_VERSION else PROTOCOL_VERSION
                ),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "riskguard", "version": __version__},
                "instructions": (
                    "RiskGuard gateway: every order must pass the hard-coded risk "
                    "rules; circuit-breaker reset is human-only via the CLI on the "
                    "gateway host."
                ),
            }
        if method.startswith("notifications/"):
            return None
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": toolset.list_tools()}
        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments") or {}
            if not isinstance(name, str):
                raise JsonRpcError(INVALID_PARAMS, "tools/call requires a tool name")
            try:
                payload = toolset.call(name, arguments)
            except UnknownToolError as exc:
                # 未知工具是协议层错误(而非"工具跑了但失败")
                raise JsonRpcError(INVALID_PARAMS, str(exc)) from exc
            except ToolError as exc:
                return _tool_result({"error": str(exc)}, is_error=True)
            return _tool_result(payload)
        raise JsonRpcError(METHOD_NOT_FOUND, f"method not found: {method}")

    serve_lines(stdin, stdout, dispatch)
