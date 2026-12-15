# 桌 6 · 安全合规与私有化交付运维（专家新增桌）

> **本桌纪律**：只聊账号与权限全生命周期、防泄密与 Web 安全加固、异步长任务稳定性、单机/信创私有化运维与多厂交付迁移。**严禁混入新业务场景或前端交互美化细节。**
> **为什么必须单独开一桌**：制造业老板买私有化产品的第一信任锚是「**安全不漏 + 稳如老狗 + 进厂好装**」。源码审计暴露出一批“重装甲下的小破口”和“单容器一跑大 PDF 就无限重启 OOM”的生产级风险，必须在进真实工厂前清零。

---

## 一、安全合规 5 大真实破口（代码级实证）

1. **离职 / 调岗风控闭环缺失（高危）**：
   - `system/models.py:45-56`：`User` 表无 `is_active` / `disabled_at` / `deleted_at`；
   - `system/router.py:212-230`：部门和用户只有增和查，**无法停用离职员工、无法编辑所属部门或调整角色、无法删除角色、无法管理员重置密码、无法强制踢下线**；
   - 分析报告库无法查看「已分享给谁」及「一键撤回分享」。
2. **退出登录是“假登出” + 登录无防爆破限流**：
   - 无 `POST /auth/logout`（前端退出仅清空 `sessionStorage`，原有 JWT 在 480 分钟有效期内依然有效！）；登录后缺少自主改密入口；
   - `system/router.py:72-88` 登录接口零速率限制、零失败锁定——且因 Argon2id 计算重，恶意并发登录可直接打满 CPU 造成拒绝服务。
3. **中文防下载水印静默失效**：
   - `deploy/Dockerfile:19` 已安装文泉驿微米黑字体，但 `knowledge/preview.py:74-79` 使用 Pillow 默认拉丁字体并主动跳过非 ASCII 字符，导致中国制造厂员工的中文姓名在防泄密水印上完全消失，只剩 `UID <id>` 与 UTC 时间；前端也未拦截右键另存为与打印。
4. **Web 安全响应头与凭据防护薄弱**：
   - 后端全仓 **0 处配置** `CORSMiddleware`、`Content-Security-Policy`、`X-Frame-Options`、`Strict-Transport-Security`、全局 `X-Content-Type-Options`；JWT 明文存 `sessionStorage`（建议评估 `HttpOnly + SameSite` Cookie 或 CSP 严格防护）。
5. **审计日志与多进程吊销不满足企业合规追溯**：
   - `AuditLog` 仅 7 个基础字段，缺少客户端 `ip`、`request_id`、变更前后 diff、筛选分页导出，且 Spec-02/03 动作未全量汉化；
   - `mcp_server/transport.py:928` 将活跃 SSE 连接存于单进程内存，未来多 worker 下吊销 MCP 令牌无法立刻切断其他进程上的长连接。

---

## 二、私有化交付与运维稳定性的 5 颗生产“炸弹”

1. **OCR 毒丸死循环 + 6.3 小时全局阻塞 + 现场零报错日志（极高危）**：
   - `recognition_queue.py:33-208` 全系统共用单一全局 PG advisory lock，1 份 250 页 PDF 最长可把全系统所有工作空间的文档识别堵死 **6.3 小时**；
   - 无 `max_retries` 与死信状态——若某畸形 PDF 导致子进程或容器 OOM 崩溃，重启后 `run_one()` 会再次捞起 `PROCESSING` 状态任务，陷入**无限重启 OOM 死循环**；
   - `recognition.py:462-463` 把 OCR 子进程 `stdout/stderr` 全部扔进 `DEVNULL`，工厂现场一旦出错，运维连一行堆栈都看不到；
   - `main.py:103-104` 停机 `await worker` 卡在同步 OCR 子进程中，无法在 Docker 默认 10s 宽限期内优雅退出，必被 `SIGKILL` 强杀。
2. **单容器零资源限额，OCR 随时打挂全厂 Web/MCP**：
   - `deploy/docker-compose.yml` 3 个容器均未设 `mem_limit` / `cpus`；Web + DuckDB + PyTorch/Docling/RapidOCR 挤在单进程 `app` 容器内，一跑重任务即可能触发宿主机 OOM Killer 把整个系统干掉。
3. **跨平台与国产化信创硬不兼容**：
   - `ocr_process.py:6,140` 无条件导入 Unix 专属 `resource` 模块，**Windows 原生环境直接报错不可用**；
   - `recognition.py:447-450` `LD_LIBRARY_PATH` 硬编码 `x86_64-linux-gnu`，**国产化 ARM64（鲲鹏/飞腾）服务器直接失效**。
4. **DuckDB 写锁未跨进程一致 + 大集合 SQL 字面量风险**：
   - `ingestion/loader_raw.py` 仅使用进程内 `threading.Lock`（而 FDE MCP 用了跨进程文件锁），Web 与 stdio MCP 或多 worker 并发落仓会触发 DuckDB 文件锁冲突；
   - `analytics/sql_guard.py:30-35` 将权限键值拼为巨型字面量 `IN ('v1', 'v2', ...)` 而非参数绑定（`unnest(?)`），数千单据时易拖慢解析或 OOM。
5. **停机备份、不可回滚迁移与「沙箱→客户内网迁移包」缺口**：
   - `backup.sh` 需停 `app` 和 `minio`（仅 Bash 脚本、无定时调度、无 Windows 版）；Alembic 已出现 3 次多头合并且部分迁移拒绝对含数据表 `downgrade`；
   - 架构蓝图承诺的「FDE 在沙箱配好映射/口径/模板后，一键脱敏导出配置包导入客户内网」尚未落成自动化工具。

---

## 三、系统性加固方案

1. **账号与安全闭环（P0）**：
   - `User` 表补 `is_active` / `disabled_at` / `must_change_password` 完整状态；补齐用户与部门编辑/停用/调整角色/重置密码/强制下线（递增 `auth_version`）、真实 `POST /auth/logout`、登录后改密、报告已分享清单与撤回；
   - 登录加 IP + 账号双维度滑动窗口限流与渐进锁定；全局注入安全响应头中间件；立即加载容器内置 `fonts-wqy-microhei` 修复中文姓名水印；升级 `AuditLog` 补 `ip` / `request_id` / 变更摘要 / 筛选分页与全动作汉化。
2. **高可用异步 Worker 与防 OOM 隔离（P0）**：
   - 将 OCR / 源库定时同步 / 异步 Embedding / 事件消费抽离到独立 `worker` 容器（或严格受限子进程），给 `docker-compose.yml` 全容器配齐 `mem_limit`、`cpus` 与健康检查；
   - 队列改为 PostgreSQL `SKIP LOCKED` 任务表：支持按工作空间并发限流、明确 `max_retries=3` + `DEAD_LETTER` 状态防毒丸死循环、完整采集并持久化 OCR 子进程 `stderr` 截断日志、支持信号感知优雅停机。
3. **跨平台、信创与单厂交付杠杆（P1）**：
   - 消除 `resource` 模块硬依赖（Windows 自动降级用 `psutil` 或跳过）与 `x86_64` 硬编码路径（按架构动态探测），补齐 ARM64 镜像构建验证；
   - 统一 Web 与 MCP 的 DuckDB 跨进程文件锁；`sql_guard` 改参数化 `unnest(?)`；
   - 交付 **「单厂配置脱敏导入/导出包（Workspace Blueprint Bundle）」**（导出映射 YAML + 口径模板 + 里程碑模板 + 角色权限模板，零业务隐私数据），真正把 FDE 进厂交付压缩到 1~2 周。

---

## 四、本桌待老板逐项拍板清单（决策卡）

- **[D6.1] 认证凭据与企业登录演进**：
  - 选项 A：V1.1 先加固现有 JWT（补真 Logout 吊销、登录限流、安全头、评估切换 `HttpOnly` Cookie 防 XSS），企业 SSO（飞书/企微/LDAP）放 V2
  - 选项 B：V1.1 同步接入飞书或企业微信 OAuth 单点登录（便于与 HITL 推送和审批一步打通）
- **[D6.2] 国产化信创（ARM64 鲲鹏/飞腾 + 达梦/金仓数据库）优先级**：
  - 选项 A：先修好代码级跨平台硬编码（Windows 兼容 + 去掉 `x86_64` 写死），国产库方言按首批真实试点客户环境再按需接入
  - 选项 B：直接作为 V1.1 必选项，在 CI 中加入 ARM64 构建与国产数据库适配
- **[D6.3] 备份恢复停机窗口容忍度**：
  - 选项 A：中小制造厂可接受凌晨自动定时备份的 **1~2 分钟短停机窗口**（重点补全定时调度 + 校验告警 + Windows/PowerShell 兼容）
  - 选项 B：要求实现 **7×24 零停机在线热备**（PG `pg_basebackup` + DuckDB `CHECKPOINT/COPY` 快照 + MinIO 增量同步）
- **[D6.4] 单厂交付「沙箱→内网配置脱敏迁移包」是否纳入 V1.1？**
  - 选项 A：**纳入**（对 FDE 托管沙箱→客户私有化部署的商业闭环杠杆极高）
  - 选项 B：暂缓，首家工厂先用手工脚本迁移
- **[D6.5] 审计日志合规留存深度**：
  - 选项 A：补齐 `ip`、`request_id`、操作人姓名、中文动作映射、变更前后关键字段 diff、按时间/人/类型筛选分页与 CSV 导出（推荐）
  - 选项 B：只补筛选分页与全动作汉化，暂不改表结构加 diff


---

## 五、✅ 老板最终决议（2026-12-15 已锁定）

1. **安全与高可用止血底线（3 条全确认）**：
   - 补齐用户/部门编辑、停用、调角色、管理员重置密码、强制踢下线、真实服务端 `POST /auth/logout` 吊销、登录后自主改密、报告已分享对象查看与撤回；加载容器内置 `fonts-wqy-microhei` 修复中文姓名水印；补齐登录防爆破限流与全局安全响应头；
   - 配合 4 容器独立 `worker`，全容器配置 `mem_limit` / `cpus` 与健康检查；异步任务改为 PG `SKIP LOCKED` 队列 + 按空间并发限流 + `max_retries=3` 死信队列防无限 OOM 重启 + 持久化 `stderr` 日志 + 优雅停机；
   - 统一 Web 与 MCP 的 DuckDB 跨进程文件锁；`sql_guard` 改参数化 `unnest(?)` 消除大集合字面量风险。
2. **[D6.1] 认证凭据与企业 SSO 演进**：**V1.1 同步接入飞书 / 企业微信 OAuth 单点登录**（与 HITL 提案卡推送和手机端一键拍板闭环打通，同时纯断网厂完整保留加固后的本地账号双轨）。
3. **[D6.2] 跨平台与国产化信创优先级**：**先清掉代码级跨平台硬编码**（Windows 兼容 + 去掉 `x86_64` 硬编码路径），国产数据库方言（达梦/金仓）与 ARM64 信创镜像按首批真实客户环境按需接入。
4. **[D6.3] 备份恢复停机窗口策略**：**接受凌晨自动定时备份的 1~2 分钟短停机窗口**，重点补齐定时调度、校验和失败告警与 Windows PowerShell 脚本兼容。
5. **[D6.4] 沙箱 → 客户内网配置脱敏迁移包**：**纳入 V1.1**，实现映射 YAML、口径模板、里程碑与角色权限模板的一键脱敏导出与内网导入（零隐私数据），直接压缩 FDE 进厂人天。
6. **[D6.5] 审计日志合规留存深度**：**升级为合规级审计台账**——补齐客户端 IP、`request_id`、操作人姓名、全动作中文标签、变更前后关键字段 diff、按时间/人/动作筛选分页与 CSV 导出。
