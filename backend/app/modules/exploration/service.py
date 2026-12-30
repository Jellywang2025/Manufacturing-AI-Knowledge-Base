"""Web 与 MCP 共用准备和最终放行。模型调用期间不持有数据库事务。"""

from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from functools import partial
from secrets import token_urlsafe
from threading import Lock
from time import monotonic, perf_counter

import anyio
from fastapi import FastAPI, HTTPException
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.infra.model_gateway import ModelConfig, ModelGateway, ModelUnavailable
from app.modules.analytics.overview_service import business_date
from app.modules.exploration.orders import open_draft, require_draft
from app.modules.exploration.planning import (
    MARGIN_READ,
    READ,
    TOOLS,
    UNSAFE,
    Plan,
    Route,
    authorize_plan,
    explicit_intent,
    local_route,
    model_route,
)
from app.modules.exploration.reads import (
    ROUND_SECONDS,
    TIMEOUT,
    Verified,
    business_read,
    data_stamp,
    expired,
    proposal_versions,
    read_session,
    rule_versions,
    shell,
    statement_budget,
)
from app.modules.knowledge import qa_index, qa_material
from app.modules.knowledge import service as knowledge
from app.modules.knowledge.contract_projection_service import (
    lock_contract_confirmation,
    lock_mapping,
)
from app.modules.ontology.facade import ontology_queries
from app.modules.system.service import effective_model
from app.spec07_ports import (
    DraftInput,
    ExploreInput,
    JsonObject,
    MarginPort,
    MarginQuery,
    Recheck,
    StopPort,
)

type Command = ExploreInput | MarginQuery | DraftInput
type Complete = Callable[[Session], JsonObject]


def left(deadline: float, *, reserve: float = 0) -> float:
    remaining = deadline - perf_counter() - reserve
    if remaining <= 0:
        raise TimeoutError(TIMEOUT)
    return remaining


@dataclass(frozen=True)
class SavedPath:
    context: PermissionContext
    form: ExploreInput
    plan: Plan
    verified: bool
    until: float

    def authorizes(self, context: PermissionContext) -> bool:
        return (
            self.until > monotonic() and self.context == context
            and self.context.web_auth_version == context.web_auth_version
            and self.context.web_session_id == context.web_session_id
            and self.context.im_binding == context.im_binding
        )


class Exploration:
    def __init__(self, app: FastAPI):
        self.app = app
        self.factory = app.state.session_factory
        self.gateway: ModelGateway = app.state.model_gateway
        self._paths: OrderedDict[str, SavedPath] = OrderedDict()
        self._path_lock = Lock()

    def remember(self, context: PermissionContext, form: ExploreInput, plan: Plan, *, verified: bool) -> str:
        key = token_urlsafe(24)
        if context.credential_type == "web":
            with self._path_lock:
                if len(self._paths) >= 2048:
                    self._paths.popitem(last=False)
                self._paths[key] = SavedPath(context, form, plan, verified, monotonic() + 900)
        return key

    def path(self, context: PermissionContext, key: str, *, verified: bool) -> SavedPath:
        with self._path_lock:
            item = self._paths.get(key)
        if item is None or not item.authorizes(context) or verified and not item.verified:
            raise HTTPException(409, "查证路径已失效，请重新查证")
        return item

    @staticmethod
    def check(db: Session, initial: PermissionContext, recheck: Recheck, permission: str) -> PermissionContext:
        context = recheck(db)
        if context != initial or not context.allows(permission) or context.is_fde_admin:
            raise HTTPException(403, "当前授权已变化，请重新查证")
        return context

    def model_config(
        self, context: PermissionContext, form: ExploreInput, recheck: Recheck, deadline: float,
    ) -> ModelConfig:
        with self.factory() as db, statement_budget(db, deadline):
            self.check(db, context, recheck, READ)
            if form.space_id is not None:
                knowledge.space_for(db, context, form.space_id)
            return effective_model(
                db, context.selected_workspace(), self.app.state.credential_cipher, self.gateway,
            )[0]

    @contextmanager
    def outbound(
        self, context: PermissionContext, form: ExploreInput, recheck: Recheck, config: ModelConfig, deadline: float,
    ) -> Iterator[None]:
        if self.model_config(context, form, recheck, deadline) != config:
            raise HTTPException(409, "模型设置已更新，请重新查证")
        yield

    async def planning(
        self, context: PermissionContext, form: ExploreInput, recheck: Recheck, *, deadline: float,
    ) -> tuple[Plan, ModelConfig, str | None]:
        config = await anyio.to_thread.run_sync(
            self.model_config, context, form, recheck, deadline, abandon_on_cancel=True,
        )
        day = form.business_date or business_date()
        route = local_route(form.question, explicit_intent(form.question)[0])
        limitation = None
        previous = self.path(context, form.follow_up, verified=False) if form.follow_up else None
        if previous and not previous.verified:
            if previous.form.question != form.question:
                raise HTTPException(409, "已展示的查证问题已变化，请重新生成计划")
            if previous.form.space_id != form.space_id or previous.form.business_date != form.business_date:
                raise HTTPException(409, "问题范围已变化，请重新生成查证计划")
            return previous.plan, config, None
        if not (UNSAFE.search(form.question) or self.gateway.mock_mode or not self.gateway.available(config)):
            try:
                # SDK 取消后的观测写入也留在同一轮的时间预算内。
                with anyio.fail_after(left(deadline, reserve=1.2)):
                    route = await model_route(
                        self.gateway, config, form.question,
                        partial(self.outbound, context, form, recheck, config, deadline),
                        seconds=left(deadline, reserve=1.1),
                    )
            except ModelUnavailable:
                limitation = "模型规划未返回可验证结构，本轮采用可识别的固定业务术语。"
        prior = None
        if previous and previous.verified and previous.form.space_id == form.space_id:
            # 延续先前明示的原单、地区和口径。高敏意图每次单独确认。
            prior = previous.plan.route
            if not route.tools and explicit_intent(form.question)[0] is None:
                route = route.model_copy(update={"tools": [tool for tool in prior.tools if tool != "draft_stop"]})
        return authorize_plan(context, form, route, day, prior=prior), config, limitation

    async def plan(
        self, context: PermissionContext, form: ExploreInput, recheck: Recheck, *, deadline: float | None = None,
    ) -> JsonObject:
        deadline = deadline if deadline is not None else perf_counter() + 3
        try:
            with anyio.fail_after(left(deadline)):
                plan, _, limitation = await self.planning(context, form, recheck, deadline=deadline)
        except Exception as error:
            if not expired(error):
                raise
            return {"plan": [], "limitations": [TIMEOUT], "follow_up": None}
        if plan.restricted:
            return {"plan": [], "limitations": ["当前权限不能查证所问范围。"], "follow_up": None}
        return {
            "plan": list(plan.steps()),
            "limitations": [limitation] if limitation else [],
            "follow_up": self.remember(context, form, plan, verified=False) if plan.route.tools else None,
            "guidance": None if plan.route.tools else {
                "type": "data_gap", "label": "前往登记 Data Gap",
                "needed": [f"与「{form.question[:120]}」对应的业务台账和来源凭据"],
            },
        }

    def read(self, context: PermissionContext, form: ExploreInput, plan: Plan, config: ModelConfig, deadline: float):
        margin: MarginPort = self.app.state.margin
        with read_session(self.factory, deadline) as db:
            return business_read(
                db, context, plan, form.question, margin,
                self.gateway.embedding_revision(config), deadline,
            )

    async def prepare(
        self, context: PermissionContext, form: Command, *, recheck: Recheck,
        deadline: float | None = None, saved_plan: Plan | None = None,
    ) -> Complete:
        budget = 3 if context.credential_type == "mcp" or isinstance(form, MarginQuery) else ROUND_SECONDS
        deadline = deadline if deadline is not None else perf_counter() + budget
        permission = READ
        if isinstance(form, DraftInput):
            require_draft(context)
            stops: StopPort = self.app.state.stops
            def submit(db: Session) -> JsonObject:
                with statement_budget(db, deadline):
                    return open_draft(db, context, form, recheck, stops)
            return submit
        if isinstance(form, MarginQuery):
            return await self.prepare_margin(context, form, recheck, deadline)
        if context.is_fde_admin or not context.allows(permission):
            raise HTTPException(403, "当前账号没有经营查证权限")
        plan = Plan(Route(tools=[]), form.business_date or business_date(), form.space_id)
        config = None
        try:
            with anyio.fail_after(left(deadline)):
                if saved_plan is None:
                    plan, config, limitation = await self.planning(context, form, recheck, deadline=deadline)
                else:
                    if any(not context.allows(TOOLS[tool][0]) for tool in saved_plan.route.tools):
                        raise HTTPException(403, "保存路径的工具授权已变化")
                    config = await anyio.to_thread.run_sync(
                        self.model_config, context, form, recheck, deadline, abandon_on_cancel=True,
                    )
                    plan, limitation = saved_plan, None
                result = await anyio.to_thread.run_sync(
                    self.read, context, form, plan, config, deadline, abandon_on_cancel=True,
                )
                if limitation:
                    result.limitations.append(limitation)
        except HTTPException as error:
            if expired(error):
                return lambda db: shell("timeout", plan, TIMEOUT)
            if error.status_code not in {403, 404}:
                raise
            result = Verified(restricted=True)
        except Exception as error:
            if not expired(error):
                raise
            return lambda db: shell("timeout", plan, TIMEOUT)

        def deliver(db: Session) -> JsonObject:
            left(deadline)
            with statement_budget(db, deadline):
                return self.release(db, context=context, form=form, plan=plan, result=result,
                                    recheck=recheck, deadline=deadline, config=config if not result.restricted else None)
        return deliver

    async def prepare_margin(
        self, context: PermissionContext, form: MarginQuery, recheck: Recheck, deadline: float,
    ) -> Complete:
        if context.is_fde_admin or not context.allows(MARGIN_READ):
            raise HTTPException(403, "当前账号没有毛利查询权限")
        margin: MarginPort = self.app.state.margin

        def load():
            with self.factory() as db, statement_budget(db, deadline):
                self.check(db, context, recheck, MARGIN_READ)
            with read_session(self.factory, deadline) as db:
                return margin.query(db, context, form)

        try:
            with anyio.fail_after(left(deadline)):
                result = await anyio.to_thread.run_sync(load, abandon_on_cancel=True)
        except Exception as error:
            if not expired(error):
                raise
            raise HTTPException(503, TIMEOUT) from None

        def deliver(db: Session) -> JsonObject:
            with statement_budget(db, deadline):
                current = self.check(db, context, recheck, MARGIN_READ)
                lock_contract_confirmation(db, current.selected_workspace())
                self.verify_margin(db, current, [(form, result)], deadline)
                left(deadline)
                return result.model_dump(mode="json")

        return deliver

    def verify_margin(self, transaction: Session, current: PermissionContext, reads, deadline: float) -> None:
        if reads:
            with (read_session(self.factory, deadline) if transaction.get_bind().dialect.name == "postgresql"
                  else nullcontext(transaction)) as db:
                for query, result in reads:
                    latest = self.app.state.margin.query(
                        db, current, query.model_copy(update={"policy_version": result.policy_version}),
                    )
                    if latest != result:
                        raise HTTPException(409, "毛利事实或策略已更新，请重新查证")

    def release(
        self, db: Session, *, context: PermissionContext, form: ExploreInput,
        plan: Plan, result: Verified, recheck: Recheck, deadline: float, config: ModelConfig | None,
    ) -> JsonObject:
        current = self.check(db, context, recheck, READ)
        workspace = current.selected_workspace()
        if plan.space is not None and not (plan.restricted or result.restricted):
            knowledge.space_for(db, current, plan.space)
        if result.data_stamp is not None or result.margin_reads:
            lock_contract_confirmation(db, workspace)
        elif result.mapping_id is not None:
            lock_mapping(db, workspace)
        if result.data_stamp is not None and result.data_stamp != data_stamp(db, workspace):
            raise HTTPException(409, "原单批次或结算依据已更新，请重新查证")
        if result.mapping_id is not None:
            mapping = ontology_queries(db, current).active_mapping()
            if mapping is None or mapping.id != result.mapping_id:
                raise HTTPException(409, "业务映射已更新，请重新查证")
            if result.ruling_day is not None:
                ruling = ontology_queries(db, current).effective_ruling(mapping.id, result.ruling_day)
                if (ruling.id if ruling else None) != result.ruling_id:
                    raise HTTPException(409, "交付裁决已更新，请重新查证")
        self.verify_margin(db, current, result.margin_reads, deadline)
        if (
            result.proposals is not None and result.proposals != proposal_versions(db, current, plan.day)
            or result.rules is not None and result.rules != rule_versions(db, current)
        ):
            raise HTTPException(409, "待办或生效规则已更新，请重新查证")
        if result.anchors and config != effective_model(
            db, workspace, self.app.state.credential_cipher, self.gateway,
        )[0]:
            raise HTTPException(409, "资料索引模型已更新，请重新查证")
        for space, stamps in sorted(result.anchors.items()):
            qa_material.lock_material(db, workspace, space, set(stamps))
            if qa_index.source_stamps(db, workspace, set(stamps), current, space) != stamps:
                raise HTTPException(409, "资料原文或授权已更新，请重新查证")
        if result.draft is not None:
            require_draft(current)
        left(deadline)
        follow_up = None
        if (
            not plan.restricted and not result.restricted and plan.route.tools
            and (result.evidence or not result.missing and (result.metrics or result.notes))
            and current.credential_type == "web"
        ):
            follow_up = self.remember(current, form, plan, verified=True)
        return result.json(plan, follow_up=follow_up)
