"""MCP 闸门的工具层:与传输无关的工具注册表。

这是"AI 动脑,系统守纪律"的架构化落点。riskguard 作为进程内库有一个绕不过的
现实:AI 写代码时可以直接 ``import`` 券商 SDK,把风控整个跳过去。闸门把纪律
搬到**进程边界**上——闸门进程持有券商凭据,AI 代理只拿得到这四个工具:

* ``check_order`` / ``submit_order`` —— 每一笔指令必过全部风控规则;
* ``get_digest`` / ``run_stress`` —— 只读的体检与推演。

**刻意不存在的工具**:``reset_breaker``。熔断复位必须由人经 CLI
(``riskguard reset-breaker``)执行——"不把原因想明白,不许重启"没有 AI 版本。

安全性质(测试钉死):

* 组合快照永远来自闸门自己的 broker,工具入参里没有任何让调用方自报
  equity/持仓的字段,多余字段一律拒绝——AI 不能谎报家底骗过限额;
* 输入校验 fail-closed:未知工具、缺参、类型错、非有限数 → 报错,
  绝不构造半截订单。

本模块零依赖、不含任何传输逻辑,可以脱离 MCP 单独测试;
:mod:`riskguard.gateway.mcp_server` 只是它的一个 stdio 外壳。
"""

from __future__ import annotations

import math
from typing import Any

from ..brokers.base import Broker
from ..engine import RiskEngine
from ..exceptions import OrderRejected, RiskGuardError
from ..models import Order, OrderType, RiskDecision, Side


class ToolError(RiskGuardError):
    """工具调用失败(参数非法、执行异常)。fail-closed:报错,不做半截动作。"""


class UnknownToolError(ToolError):
    """调用了不存在的工具。"""


_ORDER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "symbol": {"type": "string", "minLength": 1, "description": "标的代码"},
        "side": {"type": "string", "enum": ["buy", "sell"]},
        "quantity": {
            "type": "number",
            "exclusiveMinimum": 0,
            "description": "数量幅度(恒正,方向由 side 表达)",
        },
        "order_type": {
            "type": "string",
            "enum": ["market", "limit"],
            "default": "market",
        },
        "limit_price": {
            "type": "number",
            "exclusiveMinimum": 0,
            "description": "限价(order_type=limit 时必填)",
        },
        "strategy_id": {"type": "string", "description": "策略标识(隔离观察期用)"},
        "reduce_only": {"type": "boolean", "default": False},
    },
    "required": ["symbol", "side", "quantity"],
    "additionalProperties": False,
}

_STRESS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "shock": {
            "type": "number",
            "minimum": -0.99,
            "maximum": 10,
            "description": "统一冲击幅度,带符号(-0.20 = 所有持仓下跌 20%)",
        }
    },
    "required": ["shock"],
    "additionalProperties": False,
}

_EMPTY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}


def _require_no_extras(name: str, arguments: dict, allowed: set[str]) -> None:
    extras = set(arguments) - allowed
    if extras:
        raise ToolError(
            f"{name}: unexpected argument(s) {sorted(extras)} — the gateway pulls "
            "portfolio/equity from its own broker; callers cannot supply them"
        )


def _parse_order(arguments: dict) -> Order:
    """手工校验(零依赖,不引 jsonschema),fail-closed:任何含糊都拒绝。"""
    _require_no_extras("order", arguments, set(_ORDER_SCHEMA["properties"]))

    symbol = arguments.get("symbol")
    if not isinstance(symbol, str) or not symbol.strip():
        raise ToolError("order: 'symbol' must be a non-empty string")

    side = arguments.get("side")
    if side not in ("buy", "sell"):
        raise ToolError("order: 'side' must be 'buy' or 'sell'")

    quantity = arguments.get("quantity")
    if (
        isinstance(quantity, bool)
        or not isinstance(quantity, (int, float))
        or not math.isfinite(quantity)
        or quantity <= 0
    ):
        raise ToolError("order: 'quantity' must be a finite number > 0")

    order_type = arguments.get("order_type", "market")
    if order_type not in ("market", "limit"):
        raise ToolError("order: 'order_type' must be 'market' or 'limit'")

    limit_price = arguments.get("limit_price")
    if order_type == "limit":
        if (
            isinstance(limit_price, bool)
            or not isinstance(limit_price, (int, float))
            or not math.isfinite(limit_price)
            or limit_price <= 0
        ):
            raise ToolError(
                "order: 'limit_price' must be a finite number > 0 for limit orders"
            )
    elif limit_price is not None:
        raise ToolError("order: 'limit_price' only valid with order_type='limit'")

    strategy_id = arguments.get("strategy_id", "default")
    if not isinstance(strategy_id, str) or not strategy_id.strip():
        raise ToolError("order: 'strategy_id' must be a non-empty string")

    reduce_only = arguments.get("reduce_only", False)
    if not isinstance(reduce_only, bool):
        raise ToolError("order: 'reduce_only' must be a boolean")

    return Order(
        symbol=symbol.strip(),
        side=Side(side),
        quantity=float(quantity),
        order_type=OrderType.LIMIT if order_type == "limit" else OrderType.MARKET,
        limit_price=float(limit_price) if order_type == "limit" else None,
        strategy_id=strategy_id,
        reduce_only=reduce_only,
    )


def _decision_dict(decision: RiskDecision) -> dict:
    return {
        "decision": decision.decision.value,
        "approved": decision.approved,
        "approved_quantity": decision.order.quantity if decision.approved else 0.0,
        "requested_quantity": decision.original_order.quantity,
        "reasons": decision.reasons(),
        "rules": [
            {
                "rule": r.rule,
                "action": r.action.value,
                "passed": r.passed,
                "message": r.message,
            }
            for r in decision.results
        ],
    }


class GatewayToolset:
    """四个工具的注册表:list_tools() 出清单,call() 执行。"""

    def __init__(self, engine: RiskEngine, broker: Broker) -> None:
        self.engine = engine
        self.broker = broker

    # ------------------------------------------------------------------
    def list_tools(self) -> list[dict]:
        return [
            {
                "name": "check_order",
                "description": (
                    "对一笔订单跑完整风控(不下单)。返回裁决、放行数量与各规则结果。"
                    "注意:check 会观测权益并消耗下单节流预算,不是纯查询。"
                ),
                "inputSchema": _ORDER_SCHEMA,
            },
            {
                "name": "submit_order",
                "description": (
                    "先风控、放行则经闸门的 broker 真正下单。被拒时返回全部原因,"
                    "绝不绕过任何规则。熔断复位没有对应工具——那必须由人经 CLI 执行。"
                ),
                "inputSchema": _ORDER_SCHEMA,
            },
            {
                "name": "get_digest",
                "description": (
                    "每日体检:权益/回撤/日内亏损/熔断状态/持仓 vs 上限,结构化+文本。只读。"
                ),
                "inputSchema": _EMPTY_SCHEMA,
            },
            {
                "name": "run_stress",
                "description": (
                    "压力测试:'如果持仓统一涨跌 X%' 的一次性推演。绝对只读,不碰真实状态。"
                ),
                "inputSchema": _STRESS_SCHEMA,
            },
        ]

    # ------------------------------------------------------------------
    def call(self, name: str, arguments: dict | None = None) -> dict:
        arguments = arguments or {}
        if not isinstance(arguments, dict):
            raise ToolError("arguments must be an object")
        if name == "check_order":
            return self._check_order(arguments)
        if name == "submit_order":
            return self._submit_order(arguments)
        if name == "get_digest":
            return self._get_digest(arguments)
        if name == "run_stress":
            return self._run_stress(arguments)
        if name == "reset_breaker":
            raise UnknownToolError(
                "reset_breaker is deliberately not exposed to agents — circuit "
                "breaker reset requires a human: run `riskguard reset-breaker` "
                "on the gateway host after a manual post-mortem"
            )
        raise UnknownToolError(f"unknown tool {name!r}")

    # ------------------------------------------------------------------
    def _check_order(self, arguments: dict) -> dict:
        order = _parse_order(arguments)
        portfolio = self.broker.get_portfolio()
        decision = self.engine.check(order, portfolio)
        return _decision_dict(decision)

    def _submit_order(self, arguments: dict) -> dict:
        order = _parse_order(arguments)
        portfolio = self.broker.get_portfolio()
        try:
            receipt = self.engine.submit(order, portfolio)
        except OrderRejected as exc:
            return {"submitted": False, **_decision_dict(exc.decision)}
        if receipt is None:  # 引擎未开 raise_on_reject 时的拒单路径
            return {
                "submitted": False,
                "reasons": "order rejected by risk rules (see audit log for details)",
            }
        return {
            "submitted": True,
            "broker_order_id": receipt.broker_order_id,
            "status": receipt.status,
            "filled_quantity": receipt.filled_quantity,
            "filled_avg_price": receipt.filled_avg_price,
            "approved_quantity": receipt.order.quantity,
            "requested_quantity": order.quantity,
        }

    def _get_digest(self, arguments: dict) -> dict:
        from ..reporting import build_digest, render_digest_text

        _require_no_extras("get_digest", arguments, set())
        report = build_digest(self.engine, self.broker.get_portfolio())
        return {"report": report.to_dict(), "text": render_digest_text(report)}

    def _run_stress(self, arguments: dict) -> dict:
        from ..reporting import render_stress_text, run_stress_test

        _require_no_extras("run_stress", arguments, {"shock"})
        shock = arguments.get("shock")
        if (
            isinstance(shock, bool)
            or not isinstance(shock, (int, float))
            or not math.isfinite(shock)
            or not (-0.99 <= shock <= 10)
        ):
            raise ToolError("run_stress: 'shock' must be a finite number in [-0.99, 10]")
        result = run_stress_test(self.engine, self.broker.get_portfolio(), float(shock))
        return {"report": result.to_dict(), "text": render_stress_text(result)}
