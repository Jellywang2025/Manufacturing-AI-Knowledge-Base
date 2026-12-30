# 受控外部动作

业务入口为「业务中心 → 受控外部动作」。华兴沙箱从回放档开始，内含一项用友销售单字段预览。可从动作详情查关联合同、步骤回执和全量变更。需要拍板时可前往统一待办。财务专员进入「异常补偿」可按原单核对唯一回执。只有已证明未发出并能沿用远端幂等键的飞书多维表格和金蝶草稿允许单步补办。

## 接入和验证

- 由实施工程师选定工作空间并新建连接器，配置范围限定到相同目标。编辑名称、地址、业务字段或凭据后重新核验。核验和停用均有版本历史。
- 飞书多维表格先在「多源接入」配置对应应用、表格、修改时间及来源字段。外发连接器绑定同一数据源，并使用同一应用身份和来源水印字段。入站接线按空间、数据源 ID、版本和分页记录 ID 调用批量回执端口。回执字段来自目标原始响应。
- 金蝶通过专用目标网关部署草稿账号。网关同一 HTTPS 原点提供 `GET /makb/capabilities`，返回冻结契约中的账套、表单、外部单号字段和三项能力标志。请求带应用身份及当前账套、操作人范围。生产网关应校验身份与范围，并将调用限定到草稿和唯一外部号查询。目标实际表单、字段、未过账标志及允许的写入权限必须在隔离账套体验证。
- OpenAPI、Webhook 和金蝶协作通知使用同一标准项目网关契约。以只读能力接口确认 `target_id` 与 `collaboration_only` 后，`POST /makb/notifications/{target_id}` 发送固定字段的协作通知。目标以 `Idempotency-Key` 和 `external_no` 对应回执。已接收响应为 `{"external_no":"…","status":"accepted","receipt_no":"…"}`。可查回执时在同一路径追加外部号，以 GET 返回相同结构和目标字段。网关需将该操作登记为通知用途。
- Tier 2 的六类预设字段支持浏览、编辑和绑定。客户现场完成适配前，模板保持预览权限。
- 老板先选择放权档位。可为已核验连接器授予单笔额度和到期时间。未被有效额度覆盖的受控外发进入人工拍板。位置靠后的未派发步骤同样复查原会话、当前订单、目标配置和控制版本。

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
