from datetime import date, datetime, time, timedelta

from app.modules.exploration.models import ExplorationAsset
from app.modules.exploration.planning import BUSINESS_TOOLS, Plan, Route, Tool
from app.modules.ingestion.quality_values import BUSINESS_TZ
from app.spec07_ports import ExploreInput


def next_business_day(now: datetime) -> datetime:
    day = now.astimezone(BUSINESS_TZ).date() + timedelta(days=1)
    return datetime.combine(day, time.min, BUSINESS_TZ)


def saved_input(row: ExplorationAsset, day: date) -> tuple[ExploreInput, Plan]:
    form = ExploreInput.model_validate({"question": row.path["question"], "space_id": row.path["space_id"]})
    route = Route.model_validate(row.path["route"])
    if not route.tools or any(tool in {"draft_stop", "inbox"} for tool in route.tools):
        raise ValueError("失效的只读查证路径")
    scopes = row.path.get("scopes")
    bindings: dict[Tool, Route] = {tool: Route.model_validate(scopes[tool]) for tool in BUSINESS_TOOLS
                                  if isinstance(scopes, dict) and tool in scopes and tool in route.tools}
    return form, Plan(route, day, form.space_id, scopes=bindings)
