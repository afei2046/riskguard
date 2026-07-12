"""MCP 闸门:让 AI 代理"拿得到接口、拿不到钥匙"的独立进程。

riskguard 作为进程内库,挡不住一个会写代码的 AI 直接 ``import`` 券商 SDK。
闸门把风控搬到进程边界:``riskguard serve-mcp --config riskguard.toml`` 启动
一个持有券商凭据的进程,通过 MCP(stdio,JSON-RPC 2.0)只暴露四个工具——
check_order / submit_order / get_digest / run_stress。熔断复位**刻意没有工具**,
只能由人在闸门主机上跑 ``riskguard reset-breaker``。

零依赖:MCP 的 stdio 传输就是逐行 JSON-RPC 2.0,tools-only 服务器只需要
initialize / tools/list / tools/call / ping 几个方法,纯标准库实现
(:mod:`riskguard.gateway.mcp_server`)。工具层(:mod:`riskguard.gateway.tools`)
与传输完全解耦,可单独测试、也可日后换官方 SDK 外壳。
"""

from .config import GatewayConfig, load_gateway_config
from .mcp_server import serve
from .tools import GatewayToolset, ToolError, UnknownToolError

__all__ = [
    "GatewayConfig",
    "GatewayToolset",
    "ToolError",
    "UnknownToolError",
    "load_gateway_config",
    "serve",
]
