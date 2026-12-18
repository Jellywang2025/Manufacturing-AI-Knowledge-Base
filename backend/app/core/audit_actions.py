from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class AuditActionRegistry:
    """由应用组装，系统模块依此筛选已登记的业务动作。"""

    enterprise_mcp_calls: tuple[str, ...]
