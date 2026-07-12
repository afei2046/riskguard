"""闸门配置(riskguard.toml → 组装好的引擎/broker)测试。

安全要点:券商凭据**绝不写进配置文件**,配置里只放环境变量名,由闸门进程
启动时读取——AI 代理拿得到配置文件也拿不到钥匙。
"""

from __future__ import annotations

import sys

import pytest

from riskguard import PaperBroker, SqliteStateStore
from riskguard.exceptions import ConfigError
from riskguard.gateway import load_gateway_config

pytestmark = pytest.mark.skipif(
    sys.version_info < (3, 11), reason="gateway config needs stdlib tomllib (3.11+)"
)


def write_toml(tmp_path, body: str) -> str:
    path = tmp_path / "riskguard.toml"
    path.write_text(body, encoding="utf-8")
    return str(path)


def test_minimal_paper_config(tmp_path):
    path = write_toml(
        tmp_path,
        """
        [risk]
        preset = "balanced"

        [broker]
        type = "paper"
        cash = 50000
        """,
    )
    gw = load_gateway_config(path)
    assert isinstance(gw.broker, PaperBroker)
    assert gw.engine.config.max_position_pct == 0.10  # balanced
    assert gw.engine.broker is gw.broker
    assert gw.engine.raise_on_reject is True  # 闸门需要拒单原因,必须走异常路径
    assert gw.engine.state_store is None
    gw.close()


def test_risk_overrides_apply_on_top_of_preset(tmp_path):
    path = write_toml(
        tmp_path,
        """
        [risk]
        preset = "balanced"
        max_daily_loss_pct = 0.02
        max_orders_per_minute = 5

        [broker]
        type = "paper"
        """,
    )
    gw = load_gateway_config(path)
    assert gw.engine.config.max_daily_loss_pct == 0.02
    assert gw.engine.config.max_orders_per_minute == 5
    assert gw.engine.config.max_position_pct == 0.10  # 未覆盖的沿用预设
    gw.close()


def test_state_and_audit_wired(tmp_path):
    db = tmp_path / "state.db"
    audit = tmp_path / "audit.jsonl"
    path = write_toml(
        tmp_path,
        f"""
        [risk]
        preset = "conservative"

        [state]
        db = "{db}"
        key = "live"

        [audit]
        backend = "jsonl"
        path = "{audit}"

        [broker]
        type = "paper"
        """,
    )
    gw = load_gateway_config(path)
    assert isinstance(gw.engine.state_store, SqliteStateStore)
    assert gw.engine.state_store.key == "live"
    assert gw.engine.audit is not None
    gw.close()


def test_alpaca_credentials_come_from_env_not_file(tmp_path, monkeypatch):
    """配置文件里只有环境变量名;真实凭据在闸门进程的环境里。"""
    alpaca = pytest.importorskip("alpaca", reason="alpaca extra not installed")  # noqa: F841
    monkeypatch.setenv("TEST_ALPACA_KEY", "key-123")
    monkeypatch.setenv("TEST_ALPACA_SECRET", "secret-456")
    path = write_toml(
        tmp_path,
        """
        [risk]
        preset = "balanced"

        [broker]
        type = "alpaca"
        api_key_env = "TEST_ALPACA_KEY"
        api_secret_env = "TEST_ALPACA_SECRET"
        paper = true
        """,
    )
    gw = load_gateway_config(path)
    gw.close()


def test_alpaca_missing_env_fails_closed(tmp_path, monkeypatch):
    monkeypatch.delenv("TEST_ALPACA_KEY_MISSING", raising=False)
    path = write_toml(
        tmp_path,
        """
        [risk]
        preset = "balanced"

        [broker]
        type = "alpaca"
        api_key_env = "TEST_ALPACA_KEY_MISSING"
        api_secret_env = "TEST_ALPACA_KEY_MISSING"
        """,
    )
    with pytest.raises(ConfigError):
        load_gateway_config(path)


def test_literal_credentials_in_file_are_rejected(tmp_path):
    """有人把真钥匙写进配置文件?直接拒绝启动,逼着改环境变量。"""
    path = write_toml(
        tmp_path,
        """
        [risk]
        preset = "balanced"

        [broker]
        type = "alpaca"
        api_key = "PKXXXXXXXXXXXX"
        api_secret = "shhh"
        """,
    )
    with pytest.raises(ConfigError):
        load_gateway_config(path)


@pytest.mark.parametrize(
    "body",
    [
        "",  # 空文件:缺 broker
        "[broker]\ntype = 'teleport'",  # 未知 broker 类型
        "[risk]\npreset = 'yolo'\n[broker]\ntype = 'paper'",  # 未知预设
        "[risk]\nmax_position_pct = 5.0\n[broker]\ntype = 'paper'",  # 非法阈值
        "[broker]\ntype = 'paper'\n[typo]\nx = 1",  # 未知配置节
        "[broker]\ntype = 'paper'\ncash = -5",  # 非法现金
    ],
)
def test_invalid_configs_fail_closed(tmp_path, body):
    with pytest.raises(ConfigError):
        load_gateway_config(write_toml(tmp_path, body))


def test_missing_file_raises_config_error(tmp_path):
    with pytest.raises(ConfigError):
        load_gateway_config(str(tmp_path / "nope.toml"))
