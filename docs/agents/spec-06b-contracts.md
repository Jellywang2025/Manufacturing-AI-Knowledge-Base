# Spec-06b 共享契约与联调清单

冻结依据为 [实施规格](../../spec/implement/06b-rules-harness-hitl-and-im-sso.md) 和 2026-12-29 项目总管裁定。Git 基线 `c9d18ac48cca979b8d7bc74ceb0ae4eb1da7ae00`。0 号门禁 11/11 通过，隔离 POC 三平台回调 22 项、白名单 OAuth 21 项通过。下文限定跨票交界，字段类型以 [共享端口](../../backend/app/decision_ports.py) 为准。

## 依赖与装配

1. 同一冻结提交派发 #55、#56 和 #57 独立身份红灯。红灯通过有效失败证明、交接受保护测试提交后，在该提交派发 #57 实现。独立开发允许上游端口替身，集成和终审只允许替代平台外部响应，须跑真实服务。顺序为 S1 → S2 → 红灯及 S3，集齐后一次独立终审。红灯所有权只属独立测试官。
2. 已核 `alembic heads` 唯一头 `0028_otc_commitments_and_claims`。顺接 `0029_knowledge_rule_assets`、`0030_harness_outbox`、`0031_im_identity_and_replay`。各片只写自己的迁移，沿用 0028 降级保护。独立开发缺前置迁移时可在仓外复制迁移目录用于切片自测，缺失的前置编号仅用空桥占位并明确记录，严禁入库或作为真实升级证据。集成后在真实 PG 复核带数据升级、空表降级与有业务数据拒绝降级。
3. 三片分别拥有 `backend/app/modules/rule_assets`、`harness`、`im` 和 `frontend/src/features/rule-assets`、`harness`、`im`，及相应测试。S2 另负责统一对话内卡片与既有业务源的事务事件接入，S3 负责登录入口、回跳和评测。父独占规格列出的全部接线文件、共享端口及本文件。只调用服务，不反向导入适配器、不互调路由。因接线需调整公共文件先通知父会话。
4. 每个后端模块的 `assembly.py` 导出 `ROUTERS: tuple[APIRouter, ...]`、`PERMISSIONS: dict[str,str]`、`AUDIT_ACTIONS: dict[str,str]` 和 `install(app: FastAPI) -> None`。父按 S1、S2、S3 注册，install 分别设置 `app.state.rule_assets: RuleAssetsPort`、`app.state.harness: DecisionsPort`、`app.state.im: NotificationPort`，运行时读取后装配的通知端口。每片 `history_projection.py` 导出 `HISTORY_DETAILS` 和 `add_history(db, context, include, add)`，形状同 OTC，采用 business 类别，各片分别用 rule_、harness_、im_ 前缀，交接时列全状态、操作人、权限及详情路径。每片 `sandbox.py` 的 `stage(db, context, today, users, batches) -> None` 用与 `stage_otc_sandbox` 相同形参、外层事务，按 S1→S2→S3 调用，禁止给真实平台发消息。保留原有角色与故事线，老板代码 chair。
5. 三个前端目录的 `index.ts` 分别导出 `RuleAssetsPage`、`InboxPage`、`ImPage`，均收 `{context: PageContext}`。前端路径依次为 `/knowledge/rule-assets`、`/business/inbox`、`/system/im`。S2 再导出 `InboxPanel` 供父嵌首页，收相同参数，自行接入助手。路由子页、历史、筛选分页与失效重取适用既有框架。共用 API 根 `/api/v1`，列表采用 `q,status,from,to,limit,offset` 按适用项过滤，返回 `{items,total,limit,offset}`，稳定排序。写入采用严格模型，拒绝未声明字段。认证失败 401、无操作权 403、不可见对象 404、已处置或旧版本 409、格式错误 422，JSON `{detail: string}`，禁止回显敏感内容。平台握手及原卡回包使用各自协议。

## S1 提供规则与指导书服务

- 前缀 `/knowledge/rule-assets`。GET 根路径按 kind=rule|guide 查询，GET /pending 查待激活卡，GET /exceptions 查特批台账，GET /{asset_id} 查详情，POST /{asset_id}/decisions 使用 ActivationCommand，返回 ActivationCard。独立创建、编辑、提交、停用、版本与台账详情由 S1 实现。统一激活权限 `rules:activate` 只授给企业决策角色，读取 `rules:read`。FDE 可起草、提交，不能代老板拍板。三种处置是 activate、decline 和 return，按资产版本防止旧卡误批。
- S2 通过 RuleAssetsPort 调用 S1。pending 按当前用户过滤，decide 和 grant_exception 均由调用方提交，后者仅接受 S2 授权后持锁重读的事实，授权 `harness:decide`，返回特批 ID，同一提案至多登记一次。勾选 propose_rule 只生成待批规则。expires_on 为企业业务日期，含当日，到次日恢复，拒绝过去日期。
- RiskFacts 的 object_id 为工作空间内稳定原单键，receivable 使用回款原单键，commitment 使用承诺 ID 的十进制文本。metrics 约定 receivable 的 `amount_due`（未收金额 Decimal）、`days_overdue`（Decimal 天数，临期为负）；commitment 的 `priority`（重点单 bool）、`days_late`（Decimal 天数）、`promise_invalid`（bool）。缺据不可编造零值。S1 仅按已激活且有效的版本评估，特批抑制触发，其次单厂、行业，无匹配返回 none/false。S1 为华兴准备可命中两实例的行业规则以及待激活单厂规则和指导书。S2 用真实源判定资格，不以推送正文或客户端金额作为来源。

## S2 提供提案、通知与运行控制

- `harness:read` 查看本人待办，`harness:decide` 处置本人获授权提案。老板、财务总监、销售总监按实例和原单权限分工。GET `/harness/inbox`，业务提案列表支持 kind=proposal 和 risk=receivable|commitment，返回的提案项含 ProposalCard 全部字段；其他闸门走各自原权限。GET `/harness/proposals/{proposal_id}` 返回 ProposalCard。POST `/harness/proposals/{proposal_id}/decisions` 接收 DecisionCommand，返回 DecisionReceipt。批准、要求重算的驳回、本单特批、转交或暂缓分别用 approve、reject、exception、transfer 或 snooze。只有提交成功才能展示生效。锁表 `harness_proposal` 主键 id，空间字段 workspace_id。S2 提供 `POST /harness/scan` 供获授权的企业决策者在当前空间触发双实例重扫，响应 202 和 `{queued:int}`，无前端传入的可信事实。
- 正常来源写入与 Outbox 同事务。统一队列 kind 为 `harness_event`，S2 `harness/worker.py` 提供 `execute(app, queue, claim) -> None`，与 Queue.owned、finish、失败重试及死信衔接；提醒通过现有队列定时调度。EventBusPort 接受持久事件，S2 保留配置切换模拟外部 MQ 的路径。风险按空间、类型、原单去重；状态变更的事件按空间、提案 ID、版本及事件类型唯一，消费端幂等。Notification.event_id 是稳定事件标识，按收件人和平台去重，重投不得重复业务动作或打扰。通知可见性发送前复核，缺 IM 配置不影响本地待办。
- Web、助手、IM 和内嵌表单共用 DecisionsPort。S3 提交时必须提供 check_binding，在提案锁内复查已核验的身份、租户、已投递卡、有效动作及版本，校验只读本地数据。S2 再校验授权、本人、状态、事实与规则。事务内写处置、审计及唯一 Outbox，禁止内部 commit。调用方在成功 commit 后才能刷新回执；同卡竞争仅一方成功，另一方 409 且额外业务写入为零，失权或过期亦单列拒绝审计。S2 在 `harness/replay.py` 暴露 `assess(facts: RiskFacts, result: RuleResult) -> str | None`，使用与正式提案一致的风险判定和首选动作，None 表示不触发。回放与影子共用实际判定，不调用正式写入驱动。

## S3 提供三平台适配与受保护红灯入口

- `provider` 固定 feishu、dingtalk、wecom。FDE 管理员明确选择工作空间。PUT `/im/providers/{provider}`，输入 `{tenant_id,app_id,app_secret,callback_token,encoding_key,redirect_uri}`，前三个标识和密钥按平台校验，另按需支持钉钉模板号等字段。callback_token 用于飞书验证令牌、钉钉回调密钥或企微 Token；encoding_key 用于飞书 Encrypt Key 或企微 EncodingAESKey，钉钉可空。只回 `{id,provider,tenant_id,app_id}` 等非密字段。密文入库、固定厂商域名，回跳限受信应用。POST `/im/providers/{provider}/sync` 从绑定租户只读同步，返回含 sync_id 的对象。GET `/im/employees?provider=...` 项含 id、external_id、status（pending/active/disabled）、user_id。POST `/im/employees/{id}/activate` 输入 `{user_id,role_ids,data_scope}`，绑定同空间有效非 FDE 用户，显式选定非空角色并核对既有角色 DataScope，拒绝越界。停用 POST `/im/employees/{id}/disable`。人工激活之外无建号或放权，离职或停用后失效，保留未关联本地账号。
- GET `/im/oauth/{provider}/start?workspace_id=...` 返回 `{authorization_url}`，一次性 state 绑定浏览器、工作空间、租户、应用及用途。POST `/im/oauth/{provider}/callback` 输入 `{state,code}`（前端将钉钉 authCode 归一），返回既有 LoginView，身份不匹配、停用、无匹配或重放返回 401/403。不得将站内令牌拼入 URL。仅替换外部网络，测试注入 `app.state.im_transport`（httpx.MockTransport，缺省使用真实传输），在每次构造客户端时读取。不得为验收添加可绕过鉴权的生产入口。
- POST `/im/callbacks/{provider}/{config_id}` 接收平台原始报文，必要握手依各平台。传输证明、时效、去重、卡片动作及主体绑定按阶段 1 对应协议逐项核对。错签/错绑 401 或 403。已提交的完全重复请求可返回相同成功结果，不能二次处置或更新。不同请求争同卡冲突 409。原卡一键批准，飞书卡内表单，钉钉和企微允许免密端内轻表单，必须绑定原投递和用户、保护一次性提交，禁止信任 URL 中的身份或动作。刷新失败须可追踪，不能回滚处置或重做业务，企微 ResponseCode 单次 24 小时立即使用。
- 回放与影子采用同一真实判定。POST `/im/replay` 输入 `{mode:"replay"|"shadow"}`，由 FDE 在所选空间执行，返回含 total、false_triggers、duplicate_executions、stale_executions、agreement_rate（0～1）的摘要。至少 30 笔，隐藏事后信息，含人工首日拿全数据对照、重复、过期、失败反例，真实业务、通知及下游事件零写入。评测报告可单独保存。

## 投递合并与执行隔离

同一提案的事实变化仍命中规则时，S2 持久化按版本唯一的 `proposal.updated` 事件。它和初次创建都使用 `Notification(kind="created")` 表示让当前版本的待办可见。S3 以空间、平台、收件人和提案识别已有卡片，旧卡存在时更新原卡，同版本重投不重复打扰。旧版本的动作或表单仍须拒绝，不得换绑新版。企微凭证已使用或过期时记录无法刷新的原因，保留站内最新状态。批准事件的下游岗位交接另行幂等消费，不能用原卡回执代替。

生产 Worker 对高频 `harness_event` 复用单个隔离执行进程。调度线程仍按原队列逐个领取、续租和监督，子进程从私有管道接收任务 ID 和本次租约标识，每次重读校验。超时或丢失租约时停止旧执行进程，后续任务按需重建。其他作业保持原有逐任务进程。

## 共同权限和并发守卫

**并行交接补充（2026-12-29）**。激活时选定当前企业成员已拥有的非空有效角色子集，核对 DataScope 与选中角色的实际范围。OAuth 与 IM 回调仅在该子集内授权，密码登录保留原有角色。服务端核验绑定后把角色上限传入 `_build_context` 或 `background_web_context` 的 `role_limit`，不能信任前端角色。所有查询、重读和提交只使用本次上下文中仍有效的角色。组织与身份变更需回收已失效的授权。

入口核验原凭证与所选空间，所有查询注入 PermissionContext 与 DataScope，原单权限与卡权限取交集。任何决策先按授权范围限定目标，再锁定提案或资产行，重新装载；取得业务锁后才锁操作者并调用 fresh_actor 重建权限，IM 同时执行本地绑定复查，禁止等锁前锁住用户导致撤权不能提交。再重读可见来源、当前有效版本与关键事实，必要时锁源或用原子条件写入确保提交一致。变更或已处置返回 409，提示重算或已处理。源变更与审批保持统一锁序，避免循环等待。失败先回滚业务事务再记录拒绝审计，绝不泄露不可见明细。任何外部 HTTP 均在释放数据库事务和锁后发出。回放、重试与并发均须验证没有重复下游写入。

### 规则变更和受保护测试的交界

- S1 行业回款默认条件为未收金额至少 10 万元且逾期天数不小于 −3。重点承诺必须明确 `priority=true`，且 `days_late>0` 或 `promise_invalid=true`。S2 通过 0030 在承诺登记和编辑增加可选重点标记，既有未知值保持空值。行业默认是可覆盖的规则，禁止固化在 Harness 中。
- 生效规则或本单特批改变时，S1 在提交前执行 `db.info.setdefault("harness_rule_changes", set()).add((workspace_id, risk))`。S2 在当前应用的会话工厂同事务登记来源版本和 Outbox，提交与回滚均清理。草案不触发，特批到期实时判断。Worker 在现有维护周期调用 `harness.worker.queue_due(app, queue)`。
- 测试在启动消费前通过华兴正式入口建立工作空间，绑定 chair，调用扫描，再由生产队列消费 `harness_event` 直至无立即任务，捕获原卡。用销售专员在等锁期间 PATCH `/otc/commitments/{id}` 将 priority 改为 false，核对旧卡失效。按空间和提案检查 `harness_outbox` 中 `event_type=proposal.approved` 的唯一 event_id 和 `harness.decision.denied` 拒绝审计。重复回调与不同入口竞争分别验证。

## 华兴故事线 6 同案走查

FDE 从顶栏「工作空间管理」选择「创建 OTC 实景演示工作空间」，在「组织与权限」按岗位管理演示账号。自动化走同一入口 `POST /api/v1/workspaces/sandbox/otc`，只在进程内使用创建回执中的初始登录信息。以下步骤始终选择同一个华兴空间，保留原有业务单号。生产 Worker 须已启动。首次登录按页面提示改密，不把初始密码或登录回执带入验收材料。

1. 老板在「待我拍板」启用“华兴大额回款重点跟进”和“重点订单延期核对指导书”。财务总监可读生效版本，没有代批权限。打开顶栏助手，选知识空间，在「按场景指导书提问」中选交付承诺，核对版本和问数、问因、问策顺序，插入模板后可自行编辑再提问。
2. 财务总监在收件箱或助手问“我有哪些高危单”，核对 HX-HT002 的未收金额与到期日。HX-HT001 的 120 万元起初缺少结算依据。财务专员在经营预警概览补录“验收后 30 天”，将到期日设为业务日前 15 天。待 Worker 消费后，财务总监能在同一空间看到这笔逾期回款提案。再次重查不会生成相同的待办。
3. 保持回款卡打开，由财务专员把 HX-HT001 的到期日更正为业务日后 15 天，再提交旧卡。旧决定应被拒绝，不能产生批准业务事件。另一条路径从老板的 SO-002 卡进入交付承诺，核对重点标记、承诺日期和 90 件分段进度。签收日期仍待核，不能据此虚构实际签收日期。
4. 老板在助手中为重点订单选择本单特批，填写理由、自选到期日，勾选申请沉淀通用规则。查看「规则与场景指导书」里的特批台账和待激活草案。撤销特批后再次命中应生成可独立处置的新一轮。到期验证使用业务时钟，不改宿主时间。
5. 从「变更与追溯总览」核对规则、指导书、提案及特批的操作人、时间和明细。FDE 在「办公平台与账号」核对联调记录，在“同步与回执历史”运行历史回放和影子评测。业务提案、事件与真实投递数量均应保持不变。

本地默认使用 PostgreSQL 发件箱。切至模拟邮箱时，将 Web 和 Worker 的 `HARNESS_EVENT_TRANSPORT` 都设为 `mock`，`HARNESS_MOCK_MQ_DIR` 指定 Worker 可写的绝对目录。需要宿主留档时给该目录配置独立挂载。生产接入外部网关时用 `external` 和 `HARNESS_MQ_ENDPOINT`，只使用获授权的 HTTPS 网关。切换后重建对应服务，按相同事件 ID 核对投递与业务记录。通知逾期和升级默认分别为 24、48 小时。

## 上线前真机联调清单

本版测试以受控外部响应替代外网，以下 15 项缺少授权隔离租户及回调域名，均未执行。上线前在指定测试成员对话逐格记录客户端类型和版本、脱敏原卡与回执、结果、耗时及失败原因，另核对非责任人、离职与过期拦截。外部凭据仅由授权环境提供。

|平台|原卡批准|填写驳回理由|任意特批到期日|原卡刷新|真实租户 OAuth|
|---|---|---|---|---|---|
|飞书|not-run|not-run|not-run|not-run|not-run|
|钉钉|not-run|not-run|not-run|not-run|not-run|
|企业微信|not-run|not-run|not-run|not-run|not-run|

飞书核对卡片 JSON 2.0 表单，钉钉和企微核对端内表单免密往返及原卡刷新，企微核对回执码有效窗口与一次消费。不得据契约模拟宣称三平台真机联调通过。

钉钉核对[按组织签发应用凭证](https://open-dingtalk.github.io/developerpedia/docs/develop/permission/single_to_multi/new_get_app_token/)和[浏览器授权时选择的企业](https://opensource.dingtalk.com/developerpedia/docs/develop/permission/token/browser/get_user_app_token_browser/)。企微换版卡缺少可用单次码时，再核对原卡「开启表单」按钮取得[新的回执码](https://qiyeweixin.apifox.cn/api-10061349)后，用户可以免密进入表单。取得回执码本身不得产生处置。已有可用码时直接打开表单，批准始终保留原卡一键路径。
