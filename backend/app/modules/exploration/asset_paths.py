from datetime import UTC, date, datetime, time, timedelta

from app.modules.exploration.models import ExplorationAsset
from app.modules.exploration.planning import BUSINESS_TOOLS, Plan, Route, Tool
from app.modules.ingestion.quality_values import BUSINESS_TZ
from app.spec07_ports import ExploreInput


def next_business_day(now: datetime) -> datetime:
    day = now.astimezone(BUSINESS_TZ).date() + timedelta(days=1)
    # 按营业日取零点，再转为队列使用的 UTC。SQLite 写入时会丢弃时区偏移。
    return datetime.combine(day, time.min, BUSINESS_TZ).astimezone(UTC)


def saved_input(row: ExplorationAsset, day: date) -> tuple[ExploreInput, Plan]:
    if "space_id" not in row.path:
        raise ValueError("保存路径缺少已确认的资料范围")
    form = ExploreInput.model_validate({"question": row.path.get("question"), "space_id": row.path["space_id"]})
    route = Route.model_validate(row.path.get("route"))
    if not route.tools or any(tool in {"draft_stop", "inbox"} for tool in route.tools):
        raise ValueError("失效的只读查证路径")
    required = set(route.tools).intersection(BUSINESS_TOOLS)
    scopes = row.path.get("scopes")
    if "scopes" not in row.path and len(required) <= 1:
        # 旧的单工具路径只有一个已确认的业务范围，仍可按原范围重跑。
        return form, Plan(route, day, form.space_id, asset_id=row.id)
    if not isinstance(scopes, dict) or not required.issubset(scopes):
        raise ValueError("保存路径缺少已确认的工具范围")
    bindings: dict[Tool, Route] = {tool: Route.model_validate(scopes[tool]) for tool in required}
    if any(binding.tools != [tool] for tool, binding in bindings.items()):
        raise ValueError("保存的工具范围与查证路径不符")
    return form, Plan(route, day, form.space_id, scopes=bindings, asset_id=row.id)
