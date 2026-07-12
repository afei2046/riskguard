"""MCP stdio 服务器(零依赖 JSON-RPC 2.0)测试。

用内存文本流驱动 :func:`riskguard.gateway.serve`,不起子进程、不碰网络。
钉住的协议行为:initialize 握手、tools/list、tools/call、ping、未知方法报
JSON-RPC 错误、坏 JSON 行不杀主循环、工具执行失败以 ``isError`` 内容返回、
notifications 不产生响应、reset_breaker 被拒并指向人工 CLI。
"""

from __future__ import annotations

import io
import json

from riskguard import PaperBroker, RiskConfig, RiskEngine
from riskguard.gateway import GatewayToolset, serve

SYMBOL = "AAPL"


def make_toolset(**config_kwargs: object) -> GatewayToolset:
    broker = PaperBroker(cash=100_000.0, marks={SYMBOL: 200.0})
    engine = RiskEngine(
        RiskConfig(**config_kwargs),  # type: ignore[arg-type]
        broker=broker,
        raise_on_reject=True,
    )
    return GatewayToolset(engine, broker)


def run_session(lines: list[dict | str], **config_kwargs: object) -> list[dict]:
    """把请求逐行喂给 serve(),收集全部响应。"""
    payload = "\n".join(
        line if isinstance(line, str) else json.dumps(line) for line in lines
    )
    stdin = io.StringIO(payload + "\n")
    stdout = io.StringIO()
    serve(make_toolset(**config_kwargs), stdin=stdin, stdout=stdout)
    return [json.loads(ln) for ln in stdout.getvalue().splitlines() if ln.strip()]


INIT = {
    "jsonrpc": "2.0",
    "id": 0,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}


def by_id(responses: list[dict], rid: int) -> dict:
    return next(r for r in responses if r.get("id") == rid)


# ---------------------------------------------------------------------------
def test_initialize_handshake():
    responses = run_session([INIT, INITIALIZED])
    reply = by_id(responses, 0)
    assert reply["result"]["protocolVersion"] == "2025-03-26"
    assert "tools" in reply["result"]["capabilities"]
    assert reply["result"]["serverInfo"]["name"] == "riskguard"


def test_notifications_produce_no_response():
    responses = run_session([INIT, INITIALIZED])
    assert len(responses) == 1  # 只有 initialize 的响应


def test_tools_list():
    responses = run_session(
        [INIT, INITIALIZED, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}]
    )
    tools = by_id(responses, 1)["result"]["tools"]
    assert {t["name"] for t in tools} == {
        "check_order", "submit_order", "get_digest", "run_stress",
    }


def test_tools_call_submit_order():
    responses = run_session(
        [
            INIT,
            INITIALIZED,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "submit_order",
                    "arguments": {"symbol": SYMBOL, "side": "buy", "quantity": 10},
                },
            },
        ]
    )
    result = by_id(responses, 2)["result"]
    assert result.get("isError") is not True
    body = json.loads(result["content"][0]["text"])
    assert body["submitted"] is True
    assert body["status"] == "filled"


def test_tools_call_bad_args_returns_is_error_not_crash():
    responses = run_session(
        [
            INIT,
            INITIALIZED,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "check_order",
                    "arguments": {"symbol": SYMBOL, "side": "buy", "quantity": -1},
                },
            },
            {"jsonrpc": "2.0", "id": 4, "method": "ping"},
        ]
    )
    result = by_id(responses, 3)["result"]
    assert result["isError"] is True
    assert "quantity" in result["content"][0]["text"]
    # 服务器没死:ping 仍有响应
    assert by_id(responses, 4)["result"] == {}


def test_reset_breaker_refused_with_pointer_to_cli():
    responses = run_session(
        [
            INIT,
            INITIALIZED,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "reset_breaker", "arguments": {}},
            },
        ]
    )
    reply = by_id(responses, 5)
    # 未知工具 → JSON-RPC invalid params 错误,信息里指向人工 CLI
    assert "error" in reply
    assert "reset-breaker" in reply["error"]["message"]


def test_unknown_method_returns_method_not_found():
    responses = run_session(
        [INIT, INITIALIZED, {"jsonrpc": "2.0", "id": 6, "method": "resources/list"}]
    )
    assert by_id(responses, 6)["error"]["code"] == -32601


def test_malformed_json_line_does_not_kill_loop():
    responses = run_session(
        [
            INIT,
            INITIALIZED,
            "this is not json {",
            {"jsonrpc": "2.0", "id": 7, "method": "ping"},
        ]
    )
    # 坏行产生 parse error(id 为 null),循环继续,ping 正常
    parse_errors = [r for r in responses if r.get("error", {}).get("code") == -32700]
    assert parse_errors
    assert by_id(responses, 7)["result"] == {}


def test_full_agent_flow_hits_risk_rules():
    """一个 AI 代理的完整会话:体检 → 试单 → 巨单被缩量 → 压力测试。"""
    responses = run_session(
        [
            INIT,
            INITIALIZED,
            {"jsonrpc": "2.0", "id": 10, "method": "tools/call",
             "params": {"name": "get_digest", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 11, "method": "tools/call",
             "params": {"name": "check_order",
                        "arguments": {"symbol": SYMBOL, "side": "buy",
                                      "quantity": 1000}}},
            {"jsonrpc": "2.0", "id": 12, "method": "tools/call",
             "params": {"name": "run_stress", "arguments": {"shock": -0.2}}},
        ],
        max_position_pct=0.10,
    )
    digest = json.loads(by_id(responses, 10)["result"]["content"][0]["text"])
    assert digest["report"]["equity"] == 100_000.0
    check = json.loads(by_id(responses, 11)["result"]["content"][0]["text"])
    assert check["decision"] == "resize"
    assert check["approved_quantity"] == 50.0
    stress = json.loads(by_id(responses, 12)["result"]["content"][0]["text"])
    assert "report" in stress


def test_side_effect_tool_without_id_is_not_executed():
    """JSON-RPC 通知(无 id)不该执行 tools/call:一笔真实订单成交却无人收到
    回执,是最坏的静默副作用。fail-closed:不执行,并回一条 invalid request。"""
    toolset = make_toolset()
    stdin = io.StringIO(
        json.dumps(INIT) + "\n"
        + json.dumps(INITIALIZED) + "\n"
        + json.dumps({  # 无 id 的 submit_order
            "jsonrpc": "2.0", "method": "tools/call",
            "params": {"name": "submit_order",
                       "arguments": {"symbol": SYMBOL, "side": "buy", "quantity": 10}},
        }) + "\n"
    )
    stdout = io.StringIO()
    serve(toolset, stdin=stdin, stdout=stdout)
    # 订单没有被执行
    assert toolset.broker.get_portfolio().position(SYMBOL).quantity == 0.0
    # 有一条 invalid request 错误(id null),让失配的客户端看得到问题
    replies = [json.loads(ln) for ln in stdout.getvalue().splitlines() if ln.strip()]
    assert any(r.get("error", {}).get("code") == -32600 for r in replies)
