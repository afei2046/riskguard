"""闸门配置:``riskguard.toml`` → 组装好的引擎 + broker。

一条铁律:**券商凭据绝不写进配置文件**。``[broker]`` 节只放环境变量的**名字**
(``api_key_env`` / ``api_secret_env``),真实凭据由闸门进程启动时从自己的环境
读取——AI 代理拿得到配置文件,也拿不到钥匙。有人把真钥匙写进文件
(``api_key`` / ``api_secret`` 字面量键)?直接拒绝启动。

解析用 stdlib ``tomllib``(Python 3.11+;核心库其余部分保持 3.10 兼容)。
一切配置错误抛 :class:`~riskguard.exceptions.ConfigError`、fail-closed:
未知的节、未知的键、非法的值,一律拒绝启动,绝不猜测着跑起来。

示例::

    [risk]
    preset = "balanced"           # 可选,再用同名键覆盖任意 RiskConfig 字段
    max_daily_loss_pct = 0.02

    [state]
    db = "/var/lib/riskguard/state.db"
    key = "live"

    [audit]
    backend = "jsonl"             # 或 "sqlite"
    path = "/var/log/riskguard/audit.jsonl"

    [broker]
    type = "paper"                # 或 "alpaca"
    cash = 100000
    # type = "alpaca" 时:
    # api_key_env = "ALPACA_API_KEY"
    # api_secret_env = "ALPACA_API_SECRET"
    # paper = true
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass

from ..audit.base import AuditSink
from ..brokers.base import Broker
from ..config import RiskConfig
from ..engine import RiskEngine
from ..exceptions import ConfigError
from ..persistence import SqliteStateStore
from ..presets import get_preset

_KNOWN_SECTIONS = {"risk", "state", "audit", "broker"}


@dataclass(frozen=True)
class GatewayConfig:
    """一套组装完成、可直接 serve 的闸门部件。"""

    engine: RiskEngine
    broker: Broker
    state_store: SqliteStateStore | None = None
    audit: AuditSink | None = None

    def close(self) -> None:
        if self.state_store is not None:
            self.state_store.close()
        if self.audit is not None:
            close = getattr(self.audit, "close", None)
            if close is not None:
                close()


def _load_toml(path: str) -> dict:
    if sys.version_info < (3, 11):  # pragma: no cover —— CI 的 3.10 跑不到闸门测试
        raise ConfigError(
            "the MCP gateway requires Python >= 3.11 (stdlib tomllib); "
            "the riskguard core library itself still supports 3.10"
        )
    import tomllib

    try:
        with open(path, "rb") as fh:
            return tomllib.load(fh)
    except FileNotFoundError as exc:
        raise ConfigError(f"gateway config not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"gateway config is not valid TOML: {exc}") from exc


def _build_risk_config(section: dict) -> RiskConfig:
    section = dict(section)
    preset = section.pop("preset", None)
    base = get_preset(preset) if preset is not None else RiskConfig()
    if not section:
        return base
    try:
        return base.replace(**section)
    except TypeError as exc:
        # dataclasses.replace 对未知字段抛 TypeError → 统一成配置错误
        raise ConfigError(f"[risk] has unknown option(s): {exc}") from exc


def _build_broker(section: dict) -> Broker:
    section = dict(section)
    broker_type = section.pop("type", None)
    if broker_type == "paper":
        from ..brokers.paper import PaperBroker

        cash = section.pop("cash", 100_000.0)
        slippage_bps = section.pop("slippage_bps", 0.0)
        commission_bps = section.pop("commission_bps", 0.0)
        marks = section.pop("marks", {})
        if section:
            raise ConfigError(f"[broker] has unknown option(s): {sorted(section)}")
        if not isinstance(cash, (int, float)) or cash < 0:
            raise ConfigError(f"[broker] cash must be a number >= 0, got {cash!r}")
        if not isinstance(marks, dict):
            raise ConfigError("[broker] marks must be a table of SYMBOL = price")
        return PaperBroker(
            float(cash),
            slippage_bps=float(slippage_bps),
            commission_bps=float(commission_bps),
            marks={str(k): float(v) for k, v in marks.items()},
        )
    if broker_type == "alpaca":
        for literal in ("api_key", "api_secret", "secret_key"):
            if literal in section:
                raise ConfigError(
                    f"[broker] {literal} must NOT be written in the config file — "
                    "put the credential in an environment variable and reference "
                    "it via api_key_env / api_secret_env"
                )
        key_env = section.pop("api_key_env", None)
        secret_env = section.pop("api_secret_env", None)
        paper = section.pop("paper", True)
        if section:
            raise ConfigError(f"[broker] has unknown option(s): {sorted(section)}")
        if not key_env or not secret_env:
            raise ConfigError(
                "[broker] type='alpaca' requires api_key_env and api_secret_env "
                "(names of environment variables holding the credentials)"
            )
        api_key = os.environ.get(str(key_env))
        api_secret = os.environ.get(str(secret_env))
        if not api_key or not api_secret:
            raise ConfigError(
                f"[broker] environment variable {key_env!r} / {secret_env!r} is "
                "not set in the gateway process — refusing to start without "
                "credentials (fail closed)"
            )
        from ..brokers.alpaca import AlpacaBroker

        return AlpacaBroker(api_key, api_secret, paper=bool(paper))
    raise ConfigError(
        f"[broker] type must be 'paper' or 'alpaca', got {broker_type!r}"
    )


def _build_audit(section: dict) -> AuditSink:
    section = dict(section)
    backend = section.pop("backend", "jsonl")
    path = section.pop("path", None)
    hmac_key_env = section.pop("hmac_key_env", None)
    if section:
        raise ConfigError(f"[audit] has unknown option(s): {sorted(section)}")
    if not path:
        raise ConfigError("[audit] requires 'path'")
    hmac_key = None
    if hmac_key_env:
        hmac_key = os.environ.get(str(hmac_key_env))
        if not hmac_key:
            raise ConfigError(
                f"[audit] environment variable {hmac_key_env!r} is not set"
            )
    if backend == "jsonl":
        from ..audit.jsonl import JsonlAuditSink

        return JsonlAuditSink(str(path), hmac_key=hmac_key)
    if backend == "sqlite":
        from ..audit.sqlite import SqliteAuditSink

        return SqliteAuditSink(str(path), hmac_key=hmac_key)
    raise ConfigError(f"[audit] backend must be 'jsonl' or 'sqlite', got {backend!r}")


def load_gateway_config(path: str) -> GatewayConfig:
    """读取 ``riskguard.toml``,返回组装好的 :class:`GatewayConfig`。

    引擎以 ``raise_on_reject=True`` 构造——闸门需要把拒单原因完整带给代理,
    异常路径携带 :class:`~riskguard.models.RiskDecision`,比裸 ``None`` 有用得多。
    """
    data = _load_toml(path)
    unknown = set(data) - _KNOWN_SECTIONS
    if unknown:
        raise ConfigError(f"unknown config section(s): {sorted(unknown)}")
    if "broker" not in data:
        raise ConfigError("config must have a [broker] section")

    config = _build_risk_config(dict(data.get("risk", {})))
    broker = _build_broker(dict(data["broker"]))

    state_store = None
    if "state" in data:
        state = dict(data["state"])
        db = state.pop("db", None)
        key = state.pop("key", "default")
        if state:
            raise ConfigError(f"[state] has unknown option(s): {sorted(state)}")
        if not db:
            raise ConfigError("[state] requires 'db'")
        state_store = SqliteStateStore(str(db), key=str(key))

    audit = _build_audit(dict(data["audit"])) if "audit" in data else None

    engine = RiskEngine(
        config,
        broker=broker,
        state_store=state_store,
        audit=audit,
        raise_on_reject=True,
    )
    return GatewayConfig(engine=engine, broker=broker, state_store=state_store, audit=audit)
