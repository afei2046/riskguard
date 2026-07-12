"""MCP 闸门工具层(:class:`riskguard.gateway.GatewayToolset`)测试。

工具层与传输无关,是闸门的可测核心。安全性质在这里钉死:

* 组合快照永远从闸门自己的 broker 拉取——AI 代理**不能**自报 equity/持仓
  骗过限额(工具入参里根本没有这些字段,多余字段一律拒绝);
* ``reset_breaker`` 不注册、不列出,调用报错并指向人工 CLI 路径;
* 输入校验 fail-closed:未知工具、缺参、类型错、非有限数 → 报错,绝不下半截订单;
* ``run_stress`` 绝对只读,不污染引擎真实状态。
"""

from __future__ import annotations

import pytest

from riskguard import PaperBroker, RiskConfig, RiskEngine
from riskguard.gateway import GatewayToolset, ToolError, UnknownToolError

SYMBOL = "AAPL"
MARK = 200.0


def make_toolset(**config_kwargs: object) -> GatewayToolset:
    config_kwargs.setdefault("max_position_pct", 0.10)
    broker = PaperBroker(cash=100_000.0, marks={SYMBOL: MARK})
    engine = RiskEngine(
        RiskConfig(**config_kwargs),  # type: ignore[arg-type]
        broker=broker,
        raise_on_reject=True,
    )
    return GatewayToolset(engine, broker)


# ---------------------------------------------------------------------------
# 工具清单
# ---------------------------------------------------------------------------
def test_list_tools_exposes_exactly_four_tools():
    tools = make_toolset().list_tools()
    names = {t["name"] for t in tools}
    assert names == {"check_order", "submit_order", "get_digest", "run_stress"}
    for t in tools:
        assert t["description"]
        assert t["inputSchema"]["type"] == "object"


def test_reset_breaker_is_not_a_tool():
    """熔断复位只许人工经 CLI——AI 代理连这个工具的存在都看不到。"""
    toolset = make_toolset()
    assert "reset_breaker" not in {t["name"] for t in toolset.list_tools()}
    with pytest.raises(UnknownToolError) as exc:
        toolset.call("reset_breaker", {})
    assert "reset-breaker" in str(exc.value)  # 报错信息指向人工 CLI 路径


# ---------------------------------------------------------------------------
# check_order / submit_order
# ---------------------------------------------------------------------------
def test_check_order_happy_path():
    result = make_toolset().call(
        "check_order", {"symbol": SYMBOL, "side": "buy", "quantity": 10}
    )
    assert result["decision"] == "approve"
    assert result["approved"] is True
    assert result["approved_quantity"] == 10


def test_check_order_resize_reports_final_quantity():
    result = make_toolset().call(
        "check_order", {"symbol": SYMBOL, "side": "buy", "quantity": 1000}
    )
    assert result["decision"] == "resize"
    assert result["approved_quantity"] == pytest.approx(50.0)  # 10% × 10万 / 200
    assert "capped" in result["reasons"]


def test_submit_order_fills_via_paper_broker():
    toolset = make_toolset()
    result = toolset.call(
        "submit_order", {"symbol": SYMBOL, "side": "buy", "quantity": 10}
    )
    assert result["submitted"] is True
    assert result["status"] == "filled"
    assert result["filled_quantity"] == 10


def test_submit_order_rejection_reports_reasons_without_submitting():
    toolset = make_toolset(max_orders_per_minute=1)
    assert toolset.call(
        "submit_order", {"symbol": SYMBOL, "side": "buy", "quantity": 1}
    )["submitted"] is True
    result = toolset.call(
        "submit_order", {"symbol": SYMBOL, "side": "buy", "quantity": 1}
    )
    assert result["submitted"] is False
    assert "throttle" in result["reasons"]


def test_agent_cannot_supply_equity_or_portfolio():
    """闸门的核心安全性质:组合快照只来自闸门自己的 broker。"""
    toolset = make_toolset()
    for poison in ("equity", "portfolio", "positions", "cash"):
        with pytest.raises(ToolError):
            toolset.call(
                "check_order",
                {"symbol": SYMBOL, "side": "buy", "quantity": 10, poison: 1e12},
            )


def test_limit_order_passes_through_price_band():
    toolset = make_toolset(max_price_band_pct=0.10)
    ok = toolset.call(
        "check_order",
        {"symbol": SYMBOL, "side": "buy", "quantity": 1,
         "order_type": "limit", "limit_price": 205.0},
    )
    assert ok["approved"] is True
    bad = toolset.call(
        "check_order",
        {"symbol": SYMBOL, "side": "buy", "quantity": 1,
         "order_type": "limit", "limit_price": 300.0},
    )
    assert bad["approved"] is False
    assert "band" in bad["reasons"]


# ---------------------------------------------------------------------------
# 输入校验:fail-closed
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "args",
    [
        {},  # 全缺
        {"symbol": SYMBOL, "side": "buy"},  # 缺 quantity
        {"symbol": SYMBOL, "side": "hold", "quantity": 1},  # side 非法
        {"symbol": SYMBOL, "side": "buy", "quantity": 0},  # 数量非正
        {"symbol": SYMBOL, "side": "buy", "quantity": -5},
        {"symbol": SYMBOL, "side": "buy", "quantity": float("nan")},
        {"symbol": SYMBOL, "side": "buy", "quantity": float("inf")},
        {"symbol": SYMBOL, "side": "buy", "quantity": "10"},  # 类型错
        {"symbol": "", "side": "buy", "quantity": 1},  # 空 symbol
        {"symbol": SYMBOL, "side": "buy", "quantity": 1, "order_type": "limit"},  # 限价缺价
        {"symbol": SYMBOL, "side": "buy", "quantity": 1,
         "order_type": "limit", "limit_price": -1},
    ],
)
def test_check_order_invalid_args_fail_closed(args):
    with pytest.raises(ToolError):
        make_toolset().call("check_order", args)


def test_unknown_tool_raises():
    with pytest.raises(UnknownToolError):
        make_toolset().call("do_anything", {})


# ---------------------------------------------------------------------------
# get_digest / run_stress
# ---------------------------------------------------------------------------
def test_get_digest_returns_report_and_text():
    toolset = make_toolset()
    toolset.call("submit_order", {"symbol": SYMBOL, "side": "buy", "quantity": 10})
    result = toolset.call("get_digest", {})
    assert result["report"]["equity"] > 0
    assert "每日体检" in result["text"]


def test_run_stress_is_read_only_and_validates_shock():
    toolset = make_toolset()
    result = toolset.call("run_stress", {"shock": -0.20})
    assert "report" in result and "text" in result
    # 引擎真实状态未被污染
    assert not toolset.engine.state.breaker_tripped
    assert toolset.engine.state.high_water_mark == 0.0  # 从未观测过权益

    for bad in (float("nan"), float("inf"), -1.0, -2.0, 11.0, "big"):
        with pytest.raises(ToolError):
            toolset.call("run_stress", {"shock": bad})


def test_digest_rejects_unexpected_args():
    with pytest.raises(ToolError):
        make_toolset().call("get_digest", {"equity": 999})
