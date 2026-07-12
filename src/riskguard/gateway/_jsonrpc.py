"""逐行 JSON-RPC 2.0 的最小实现(MCP stdio 传输的底座),纯标准库。

只做闸门需要的事:按行读请求、分发到 handler、按行写响应。错误码遵循
JSON-RPC 2.0 规范;坏 JSON 行报 parse error 后**继续服务**——一个失控代理
发来的垃圾字节不该杀掉守门进程。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, TextIO

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


class JsonRpcError(Exception):
    """带 JSON-RPC 错误码的受控失败;handler 抛出后被转成错误响应。"""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _response(request_id: Any, result: Any) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _write(stdout: TextIO, payload: dict) -> None:
    stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    stdout.flush()


def serve_lines(
    stdin: TextIO,
    stdout: TextIO,
    dispatch: Callable[[str, dict], Any],
) -> None:
    """主循环:一行一个请求,直到 EOF。

    ``dispatch(method, params)`` 返回结果对象;抛 :class:`JsonRpcError` 产生
    对应错误响应,抛其它异常产生 internal error(同样不杀循环——fail-closed
    的意思是拒绝请求,不是拒绝服务)。以 ``notifications/`` 开头或没有 ``id``
    字段的请求视为通知:执行但绝不写响应。
    """
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError as exc:
            _write(stdout, _error(None, PARSE_ERROR, f"parse error: {exc}"))
            continue
        if not isinstance(request, dict) or "method" not in request:
            _write(stdout, _error(None, INVALID_REQUEST, "invalid request"))
            continue

        method = request["method"]
        params = request.get("params") or {}
        is_notification = "id" not in request or str(method).startswith("notifications/")
        if "id" not in request and not str(method).startswith("notifications/"):
            # JSON-RPC 把无 id 的请求定义成通知,但 MCP 只定义了 notifications/*
            # 这一类无 id 消息。对其它方法(尤其 tools/call 这种有副作用的),
            # "执行了却无人收到回执"是最坏的静默副作用——fail-closed:不执行,
            # 并回一条 invalid request 让失配的客户端看得到问题。
            _write(
                stdout,
                _error(
                    None,
                    INVALID_REQUEST,
                    f"request without id for method {method!r} — refusing to "
                    "execute a possibly side-effectful call as a notification",
                ),
            )
            continue
        try:
            result = dispatch(str(method), params if isinstance(params, dict) else {})
        except JsonRpcError as exc:
            if not is_notification:
                _write(stdout, _error(request.get("id"), exc.code, exc.message))
            continue
        except Exception as exc:  # noqa: BLE001 —— 单个请求失败不得中断服务
            if not is_notification:
                _write(
                    stdout,
                    _error(request.get("id"), INTERNAL_ERROR, f"internal error: {exc}"),
                )
            continue
        if not is_notification:
            _write(stdout, _response(request["id"], result))
