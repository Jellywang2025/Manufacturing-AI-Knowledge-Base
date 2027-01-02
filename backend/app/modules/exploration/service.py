"""Web 与 MCP 共用准备和最终放行。模型调用期间不持有数据库事务。"""

from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial
from secrets import token_urlsafe
from threading import Lock
from time import monotonic, perf_counter

import anyio
from fastapi import FastAPI, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.decision_ports import fresh_actor
from app.exploration_asset import ExplorationAsset, ExplorationSource, general_proofs
from app.infra.model_gateway import ModelConfig, ModelGateway, ModelUnavailable
from app.modules.analytics.overview_service import business_date
from app.modules.exploration.authority import database_thread
from app.modules.exploration.orders import open_draft, original, require_draft
from app.modules.exploration.planning import (
    BUSINESS_TOOLS,
    MARGIN_READ,
    READ,
    SAVE,
    TOOLS,
    UNSAFE,
    Plan,
    Route,
    Tool,
    authorize_plan,
    explicit_intent,
    local_route,
    model_route,
    same_authority,
)
from app.modules.exploration.reads import (
    ROUND_SECONDS,
    TIMEOUT,
    Verified,
    business_read,
    data_stamp,
    expired,
    margin_stamp,
    proposal_versions,
    read_session,
    rule_versions,
    shell,
    statement_budget,
)
from app.modules.knowledge import qa_index, qa_material
from app.modules.knowledge import service as knowledge
from app.modules.knowledge.contract_projection_service import lock_contract_confirmation
from app.modules.ontology.facade import ontology_queries
from app.modules.system.service import effective_model
from app.spec07_ports import (
    DraftInput,
    ExploreInput,
    JsonObject,
    MarginPort,
    MarginQuery,
    MarginResult,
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


def margin_plan(plan: Plan, result: MarginResult) -> Plan:
    scope = plan.for_tool("margin")
    if result.items:
        item = result.items[0]
        scope = scope.model_copy(update={"basis": item.basis, "include_expedite": item.include_expedite})
    scopes = (plan.scopes or {}) | {"margin": scope}
    return replace(plan, scopes=scopes, policy_version=result.policy_version)


@dataclass(frozen=True)
class AssetProof:
    plan: Plan
    witness: Verified
    embedding_revision: str | None
    gaps: tuple[str, ...]

    @classmethod
    def from_result(cls, plan: Plan, result: Verified, tools: list[Tool], revision: str | None) -> "AssetProof":
        otc = any(tool in {"receivables", "delivery"} for tool in tools)
        delivery = "delivery" in tools
        margin = "margin" in tools
        documents = "documents" in tools
        return cls(
            plan.only(tools) if documents else replace(plan.only(tools), space=None),
            Verified(mapping_id=result.mapping_id if otc else None, data_stamp=result.data_stamp if otc else None,
                     ruling_day=result.ruling_day if delivery else None, ruling_id=result.ruling_id if delivery else None,
                     margin_reads=result.margin_reads if margin else [], margin_stamp=result.margin_stamp if margin else None,
                     anchors=result.anchors if documents else {}, purposes=result.purposes if documents else {},
                     rules=result.rules if "rules" in tools else None),
            revision if documents else None,
            tuple(dict.fromkeys(code for tool in tools for code in result.tool_gaps.get(tool, []))),
        )


@dataclass(frozen=True)
class SavedPath:
    context: PermissionContext
    form: ExploreInput
    plan: Plan
    verified: AssetProof | None
    executed: bool
    until: float

    def authorizes(self, context: PermissionContext) -> bool:
        return (
            self.until > monotonic() and same_authority(self.context, context)
        )


class Exploration:
    def __init__(self, app: FastAPI):
        self.app = app
        self.factory = app.state.session_factory
        self.gateway: ModelGateway = app.state.model_gateway
        self._paths: OrderedDict[str, SavedPath] = OrderedDict()
        self._path_lock = Lock()

    def remember(
        self, context: PermissionContext, form: ExploreInput, plan: Plan, *,
        executed: bool = False, verified: AssetProof | None = None,
    ) -> str:
        key = token_urlsafe(24)
        if context.credential_type == "web":
            with self._path_lock:
                if len(self._paths) >= 2048:
                    self._paths.popitem(last=False)
                self._paths[key] = SavedPath(context, form, plan, verified, executed, monotonic() + 900)
        return key

    def path(self, context: PermissionContext, key: str) -> SavedPath:
        with self._path_lock:
            item = self._paths.get(key)
        # 旧缓存中的人工确认标识不用于续问或保存。新条目只含独立查证结果。
        if item is None or getattr(item, "confirmation", None) is not None or not item.authorizes(context):
            raise HTTPException(409, "查证路径已失效，请重新查证")
        return item

    @staticmethod
    def check(db: Session, initial: PermissionContext, recheck: Recheck, permission: str) -> PermissionContext:
        context = recheck(db)
        if not same_authority(initial, context) or not context.allows(permission) or context.is_fde_admin:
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
        config = await database_thread(deadline, partial(self.model_config, context, form, recheck, deadline))
        day = form.business_date or business_date()
        route = local_route(form.question, explicit_intent(form.question)[0])
        limitation = None
        previous = self.path(context, form.follow_up) if form.follow_up else None
        if previous and not previous.executed:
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
        if previous:
            if previous.form.space_id != form.space_id:
                raise HTTPException(409, "资料空间已切换，请重新指定查证范围")
            # path 已复核会话、主体与岗位。追问沿用放行范围，资产仍只允许保存有证据的工具。
            prior = previous.plan
            if not route.tools and explicit_intent(form.question)[0] is None:
                route = route.model_copy(update={"tools": [tool for tool in prior.route.tools if tool != "draft_stop"]})
        return authorize_plan(context, form, route, day, prior=prior), config, limitation

    def confirm_margin_plan(self, context: PermissionContext, plan: Plan, deadline: float) -> Plan:
        margin: MarginPort = self.app.state.margin
        with read_session(self.factory, deadline) as db:
            query = plan.margin()
            # 查询授权的当前策略版本及其实际参数，覆盖无业务行而策略仍生效的情况。
            probe = query.model_copy(update={"limit": 1})
            try:
                preview = getattr(margin, "preview", None)
                if preview is not None:
                    current: MarginQuery = preview(db, context, probe)
                    scope = plan.for_tool("margin").model_copy(update={
                        "basis": current.basis, "include_expedite": current.include_expedite,
                    })
                    return replace(plan, scopes=(plan.scopes or {}) | {"margin": scope},
                                   policy_version=current.policy_version)
                result = margin.query(db, context, probe)
            except HTTPException as error:
                if error.status_code in {403, 404}:
                    return plan.without("margin")
                raise
        return margin_plan(plan, result)

    async def plan(
        self, context: PermissionContext, form: ExploreInput, recheck: Recheck, *, deadline: float | None = None,
    ) -> JsonObject:
        deadline = deadline if deadline is not None else perf_counter() + 3
        try:
            with anyio.fail_after(left(deadline)):
                plan, _, limitation = await self.planning(context, form, recheck, deadline=deadline)
                if "margin" in plan.route.tools:
                    plan = await database_thread(deadline, partial(self.confirm_margin_plan, context, plan, deadline))
        except Exception as error:
            if isinstance(error, HTTPException) and error.status_code in {403, 404}:
                return {"plan": [], "limitations": ["当前权限不能查证所问范围。"], "follow_up": None}
            if not expired(error):
                raise
            return {"plan": [], "limitations": [TIMEOUT], "follow_up": None}
        if plan.restricted:
            return {"plan": [], "limitations": ["当前权限不能查证所问范围。"], "follow_up": None}
        return {
            "plan": list(plan.steps()),
            "limitations": [*plan.limitations, *([limitation] if limitation else [])],
            "follow_up": self.remember(context, form, plan) if plan.route.tools else None,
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
        deadline: float | None = None, saved_plan: Plan | None = None, permission: str = READ,
    ) -> Complete:
        budget = 1 if isinstance(form, DraftInput) else (
            3 if context.credential_type == "mcp" or isinstance(form, MarginQuery) else ROUND_SECONDS
        )
        deadline = deadline if deadline is not None else perf_counter() + budget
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
        analytical_deadline = deadline
        try:
            with anyio.fail_after(left(deadline)):
                if saved_plan is None:
                    plan, config, limitation = await self.planning(context, form, recheck, deadline=deadline)
                else:
                    if any(not context.allows(TOOLS[tool][0]) for tool in saved_plan.route.tools):
                        raise HTTPException(403, "保存路径的工具授权已变化")
                    config = await database_thread(deadline, partial(self.model_config, context, form, recheck, deadline))
                    plan, limitation = saved_plan, None
                analytical_deadline = min(deadline, perf_counter() + 3)
                result = await database_thread(analytical_deadline, partial(
                    self.read, context, form, plan, config, analytical_deadline,
                ))
                if limitation:
                    result.limitations.append(limitation)
                if result.margin_reads and plan.policy_version is None:
                    plan = margin_plan(plan, result.margin_reads[0][1])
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
            with statement_budget(db, analytical_deadline):
                return self.release(db, context=context, form=form, plan=plan, result=result,
                                    recheck=recheck, deadline=analytical_deadline, permission=permission,
                                    config=config if not result.restricted else None)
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
                return margin_stamp(db, context, form), margin.query(db, context, form)

        try:
            witness, result = await database_thread(deadline, load)
        except Exception as error:
            if not expired(error):
                raise
            raise HTTPException(503, TIMEOUT) from None

        def deliver(db: Session) -> JsonObject:
            with statement_budget(db, deadline):
                current = self.locked_authority(db, context, recheck, MARGIN_READ)
                self.verify_margin(db, current, witness, [(form, result)])
                self.check(db, context, recheck, MARGIN_READ)
                left(deadline)
                return result.model_dump(mode="json")

        return deliver

    def locked_authority(
        self, db: Session, context: PermissionContext, recheck: Recheck, permission: str,
    ) -> PermissionContext:
        lock_contract_confirmation(db, context.selected_workspace())
        return self.after_lock(db, context, recheck, permission)

    def after_lock(
        self, db: Session, context: PermissionContext, recheck: Recheck, permission: str,
    ) -> PermissionContext:
        if context.credential_type == "web" and context.web_session_id:
            fresh_actor(db, context, permission, enterprise_only=True)
        current = self.check(db, context, recheck, permission)
        if permission == SAVE and not current.allows(READ):
            raise HTTPException(403, "当前账号没有经营查证权限")
        return current

    @contextmanager
    def margin_recheck(self, db: Session) -> Iterator[None]:
        """保留外层的放行锁，在同一连接的只读范围内复核业务事实。"""
        if db.get_bind().dialect.name != "postgresql":
            yield
            return
        # 回到保存点同时恢复事务原先的读写模式，后续仍可保存资产及审计。
        with db.begin_nested() as check:
            db.connection().exec_driver_sql("SET LOCAL transaction_read_only = on")
            yield
            check.rollback()

    def verify_margin(
        self, db: Session, current: PermissionContext, stamp: tuple[int | None, ...] | None,
        reads: list[tuple[MarginQuery, MarginResult]],
    ) -> None:
        if not reads:
            return
        with self.margin_recheck(db):
            if stamp is not None and stamp != margin_stamp(db, current, reads[0][0]):
                raise HTTPException(409, "毛利事实或策略已更新，请重新查证")
            sqlite = db.get_bind().dialect.name == "sqlite"
            for query, result in reads:
                if query.order_no or sqlite:
                    latest = self.app.state.margin.query(db, current, query)
                    if latest != result:
                        raise HTTPException(409, "毛利事实或策略已更新，请重新查证")

    def verify_result(
        self, db: Session, *, context: PermissionContext,
        plan: Plan, result: Verified, recheck: Recheck, deadline: float, config: ModelConfig | str | None,
        permission: str = READ,
    ) -> PermissionContext:
        workspace = context.selected_workspace()
        lock_contract_confirmation(db, workspace)
        for space, stamps in sorted(result.anchors.items()):
            qa_material.lock_material(db, workspace, space, set(stamps))
        current = self.after_lock(db, context, recheck, permission)
        if permission == SAVE and any(not current.allows(TOOLS[tool][0]) for tool in plan.route.tools):
            raise HTTPException(403, "当前账号的查证工具授权已变化")
        if plan.space is not None and not (plan.restricted or result.restricted):
            knowledge.space_for(db, current, plan.space)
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
        self.verify_margin(db, current, result.margin_stamp, result.margin_reads)
        if (
            result.proposals is not None and result.proposals != proposal_versions(db, current, plan.day)
            or result.rules is not None and result.rules != rule_versions(db, current)
        ):
            raise HTTPException(409, "待办或生效规则已更新，请重新查证")
        if result.anchors:
            active_model = effective_model(db, workspace, self.app.state.credential_cipher, self.gateway)[0]
            expected = self.gateway.embedding_revision(active_model) if isinstance(config, str) else active_model
            if config != expected:
                raise HTTPException(409, "资料索引模型已更新，请重新查证")
        for space, stamps in sorted(result.anchors.items()):
            if qa_index.source_stamps(db, workspace, set(stamps), current, space) != stamps:
                raise HTTPException(409, "资料原文或授权已更新，请重新查证")
        documents = {identifier for stamps in result.anchors.values() for identifier in stamps}
        if general_proofs(db, workspace, documents) != result.purposes:
            raise HTTPException(409, "资料用途已更新，请重新查证")
        if plan.asset_id is not None and "documents" in plan.route.tools:
            # 监控使用原来核过的出处。禁止以今日同词命中替换历史依据。
            expected_sources = select(ExplorationSource.document_id).join(
                ExplorationAsset, ExplorationAsset.id == ExplorationSource.asset_id,
            ).where(
                ExplorationAsset.id == plan.asset_id, ExplorationAsset.workspace_id == workspace,
                ExplorationAsset.actor_id == current.user_id, ~ExplorationAsset.deferred,
            )
            if not documents or documents != set(db.scalars(expected_sources)) or documents != result.purposes.keys():
                raise HTTPException(409, "资料依据已更新，请重新查证")
        if result.draft is not None:
            require_draft(current)
            latest = original(db, current, plan.draft_order, result.draft.action, customer=plan.customer)
            if latest is None or latest.version != result.draft.fact_version:
                raise HTTPException(409, "提案预览对应的原单已变化，请重新查证")
        self.check(db, context, recheck, permission)
        left(deadline)
        return current

    def release(
        self, db: Session, *, context: PermissionContext, form: ExploreInput,
        plan: Plan, result: Verified, recheck: Recheck, deadline: float, config: ModelConfig | None,
        permission: str = READ,
    ) -> JsonObject:
        current = self.verify_result(db, context=context, plan=plan, result=result, recheck=recheck,
                                     deadline=deadline, config=config, permission=permission)
        for tool in result.denied_tools:
            plan = plan.without(tool)
        follow_up = None
        saveable: list[Tool] = []
        if (
            not plan.restricted and not result.restricted and plan.route.tools
            and (result.evidence or not result.missing and (result.metrics or result.notes))
            and current.credential_type == "web"
        ):
            saveable = [tool for tool in plan.route.tools if tool in result.evidenced_tools]
            if "documents" in plan.route.tools and "documents" not in saveable:
                saveable = [tool for tool in saveable if tool in BUSINESS_TOOLS]
            revision = self.gateway.embedding_revision(config) if config is not None and result.anchors else None
            proof = AssetProof.from_result(plan, result, saveable, revision) if saveable else None
            follow_up = self.remember(current, form, plan, executed=True, verified=proof)
        content = result.json(plan, follow_up=follow_up)
        if current.credential_type == "web":
            content["saveable"] = list(saveable)
        return content
