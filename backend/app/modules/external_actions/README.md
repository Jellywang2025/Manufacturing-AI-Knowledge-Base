# 受控外部动作

业务入口为「业务中心 → 受控外部动作」。华兴沙箱从回放档开始，内含一项用友销售单字段预览。可从动作详情查关联合同、步骤回执和全量变更。需要拍板时可前往统一待办。财务专员进入「异常补偿」可按原单核对唯一回执。只有已证明未发出、查证没有执行回执且能沿用远端幂等键的步骤允许单步补办。

## 接入和验证

- 由实施工程师选定工作空间并新建连接器，配置范围限定到相同目标。编辑名称、地址、业务字段或凭据后重新核验。核验和停用均有版本历史。
- 飞书多维表格先在「多源接入」配置对应应用、表格、修改时间及来源字段。外发连接器绑定同一数据源，并使用同一应用身份和来源水印字段。入站接线按空间、数据源 ID、版本和分页记录 ID 调用批量回执端口。只有原始创建回执签发的修改版本用于抑制入站回声。补偿查证的当前行仅用于认定执行结果。
- 金蝶通过专用目标网关部署草稿账号。网关同一 HTTPS 原点提供 `GET /makb/capabilities`，返回冻结契约中的账套、表单、外部单号字段和三项能力标志。请求带应用身份及当前账套、操作人范围。生产网关应校验身份与范围，并将调用限定到草稿和唯一外部号查询。目标实际表单、字段、未过账标志及允许的写入权限必须在隔离账套体验证。
- OpenAPI、Webhook 和金蝶协作通知共用固定操作 `gateway_notify` 与物理目标幂等键。企微待办与卡片共用 `wecom_taskcard`。协作网关的通知入口为 `POST /makb/notifications/{target_id}`，发送稳定 `Idempotency-Key` 并保留 `external_no`。该路径追加外部号使用 GET 查询回执。
- Tier 2 的六类预设字段支持浏览、编辑和绑定。客户现场完成适配前，模板保持预览权限。
- 老板先选择放权档位。可为已核验连接器授予单笔额度和到期时间。未被有效额度覆盖的受控外发进入人工拍板。位置靠后的未派发步骤同样复查原会话、当前订单、目标配置和控制版本。
- 外发及补办先锁定业务来源、目标和额度，再在写入派发登记前核对当前熔断状态及放权代际。熔断和控制历史同事务写入，以控制记录为历史的外键锚点。工作台和全站历史均可核对操作者及变更前后的状态。

## 权限证据网关

飞书多维表格、飞书审批、企微和钉钉需要由部署方在服务进程的 `MAKB_EXTERNAL_EVIDENCE_ORIGINS` 登记受信 HTTPS 原点，多个原点用逗号隔开。连接器填写相应的 `evidence_url`，独立配置仅有证据读取权限的 `evidence_token`。平台应用凭据仅发送到平台原点，证据令牌仅发送到已登记证据原点。

- `GET /makb/capabilities` 用查询参数传 `kind`、规范 `operation` 和目标绑定字段。飞书多维表格绑定 `app_id`、`base_id`、`table_id`；办公平台绑定 `app_id`、`account_id`、`target_id`；通用通知网关绑定 `target_id`。响应中的 `identity` 必须逐项匹配已校验范围，`field_map` 必须匹配业务字段。启用与派发均要求 `can_write`、`can_read_receipt`、`unique_external_key`、`collaboration_only` 全为布尔真。飞书多维表格还须确认 `external_key_field`、`fingerprint_field` 与 `immutable_write_snapshot`。单纯的令牌、搜索或通讯录读取成功不能启用写入。
- 通知网关在相同的受信 `base_url` 提供能力、回执和写出，部署方也将该地址登记到 `MAKB_EXTERNAL_EVIDENCE_ORIGINS`。能力响应的顶层 `credential_scope` 含 `account_id` 和 `idempotency_domain`，由网关使用当次实际业务 Bearer 独立确定。原派发、查证与补办绑定相同远端账户、幂等域、目标和操作。通知网关缺可信证据时不能确认或派发，办公适配沿用原凭据的查证。
- 企微、钉钉及飞书审批通过证据网关的 `GET /makb/receipts/{external_no}` 查证，查询参数同能力核验。回执响应须含已验证的 `identity`、`external_no`、`status: "accepted"`、`receipt_no` 和可核对的 `fields`。确证未产生效果须返回同一身份及外部号，并附 `status: "absent"`、`absence_final: true`，回执号为空。财务可在证据记录后的五分钟内发起同键补办，补办时重新查询并核验写权限。能力不足的目标保持关闭。飞书多维表格与金蝶使用各自按外部号查证的既定专用协议。

## 回放、影子和重算

历史回放按指定时点只使用此前发布的映射、落仓完成审计、当时的连接器和额度记录。「连接器」可按回放时间检索历史版本及当时的停用状态，同一原单可比较多个截止时间。缺证时给出缺据提示。无法独立重建当时的授权岗位时保留人工拍板建议。影子档用当前事实计算建议，并关联同一原单版本及同一动作的真实批准或驳回。两档均无外发。

在动作详情选择「重新核算待派发步骤」，重新确认相同目标和操作的已核验版本。系统以当前身份与原单事实重新开拍板卡，保留已完成回执和原有外部去重键。原单物理记录、部门和负责人必须一致。已完成步骤所用合同或金额发生变化时，先人工核对已有回执。存在未知步骤时先查证。

若目标已经按原外部号明确证明未产生效果，放权换代或同目标换版后可根据当前原单重新开拍板卡。批准后仍回到异常补偿，由财务在当前目标重新查证，再手动补办本步。换版时须保留原外部号的命名空间和业务字段映射。若待拍板证据需要更新，财务可撤回该卡并按原号重新查证。普通空回读和过期结果不能作为未知步骤的补办凭证。

动作历史中的版本事件随动作和队列状态落地。映射写锁占用时，工作台仍以已完整落库的动作历史核对操作者、原单、暂停原因和真实回执。

## 开发和验收入口

从 `backend` 在独占 PostgreSQL 16 上运行。下面两个 URL 均指向验收专用容器的 PostgreSQL 管理库，仅在当前进程注入。项目插件会为用例创建和回收各自的独立数据库。每轮按独占过程目录设置 `TEMP`、`TMP`、缓存和 `--basetemp`。

```powershell
python -m pytest -p no:cacheprovider -p tests.test_system_04a_postgres --basetemp "$taskTemp/pg" -q tests/test_spec07_actions_slice.py
python -m pytest -p no:cacheprovider -p tests.test_system_04a_postgres --basetemp "$taskTemp/perf" -q -s tests/test_spec07_actions_perf.py
python -m pytest -p no:cacheprovider -p tests.test_system_04a_postgres --basetemp "$taskTemp/ac01" -q tests/test_spec07_actions_protected_http.py tests/test_spec07_actions_protected_bitable.py
```

- `MAKB_SYSTEM_TEST_POSTGRES_URL` 用于真实系统测试，`MAKB_RAW_TEST_POSTGRES_URL` 用于落仓检查。两个 URL 均指本轮独占实例。
- 十万行入口默认每个台账各 100,000 条可见原单、每组预热 5 笔并采 100 次。附加不可见部门及另一空间记录，逐次核对排序、计数和步骤。可用 `MAKB_SPEC07_ACTION_ROWS`、`MAKB_SPEC07_ACTION_SAMPLES` 缩小开发样本。命令输出保留真实请求至响应的 P95、P99、单笔最大值及 SQL 条数。完整的四容器、安装版 Chrome 交互耗时和 100 对锁等待证据随版本验收。
- 前两组局部测试在本片尚未接入父装配时安装相同产品路由和角色增量，用生产队列和专用回环协议执行。保护契约复跑需要父会话的 STOP、Worker 和飞书读入接线。
- 飞书和金蝶回环复用 `tests.test_spec07_actions_protected_http.target`，包括 12 秒故障、取消观测、重复号及错误草稿场景。其余 Tier 1 协作协议运行 `tests/test_spec07_actions_adapters.py`。
