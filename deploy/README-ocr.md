# 离线资料识别部署

基础 Compose 启动应用、独立 Worker、PostgreSQL 和 MinIO 四个容器。应用负责 Web 和 MCP，Worker 读取统一 PostgreSQL 队列。离线识别引擎只装在 Worker 镜像。普通镜像可预览上传文件、读取有权访问的历史证据和提取可辨认的电子文字层。扫描页缺少离线环境时，资料详情显示可重试的失败原因。

## 封装

准备适用的 Linux amd64 基础应用镜像、PostgreSQL 和 MinIO 镜像，以及经工单 #10 核准的第三方离线包。离线包来源目录保留 `manifest.sha256.json` 和清单中 `wheelhouse`、`debs`、`models/docling`、`uv-linux` 的相对布局。工作目录为仓库根目录。示例版本标签由部署方按当前候选选定。

需要重建同版本 MinIO 镜像时，在联网封装机先运行以下命令，并在后续打包和部署时沿用同一个 `MINIO_IMAGE` 标签。Windows 封装时可将 `TEMP` 和 `TMP` 指向任务临时目录。构建针对 `linux/amd64` 和 `linux/arm64` 分别校验发行物的 SHA-256，镜像内保留两份许可。 [MinIO 发行物与源码](https://github.com/minio/minio/releases/tag/RELEASE.2025-09-07T16-13-09Z) · [mc 发行物与源码](https://github.com/minio/mc/releases/tag/RELEASE.2025-08-13T08-35-41Z)

```sh
export MINIO_IMAGE=makb-minio:release-2025-09-07
python deploy/scripts/build_minio_image.py "$MINIO_IMAGE"
```

```sh
python deploy/scripts/stage_ocr_assets.py /media/approved-ocr-package /tmp/verified-ocr-assets
docker build -f deploy/Dockerfile -t makb-app:release .
docker build --network=none -f deploy/Dockerfile.ocr \
  --build-arg APP_IMAGE=makb-app:release \
  --build-context ocr_assets=/tmp/verified-ocr-assets \
  -t makb-app:release-offline .
docker image save -o makb-offline.tar makb-app:release makb-app:release-offline \
  pgvector/pgvector:pg16 "${MINIO_IMAGE:-minio/minio:RELEASE.2025-09-07T16-13-09Z}"
```

封装脚本校验冻结总清单与 126 项 CPU 组件的长度及 SHA-256。离线安装使用已验证的 wheel 和 Debian 共享库，应用的锁文件独立生效。安装完成后可用 `docker image load` 导入目标主机。模型与依赖无需从目标主机下载。建议在应用能同时承载数据库和对象存储的机器上进行合成件冷启动测量。识别默认单文档、每识别进程三个计算线程。

基础应用镜像在构建时从 Debian Bookworm 安装文泉驿微米黑（`fonts-wqy-microhei`），为未嵌入中文字形的电子 PDF 提供本地预览和坐标回退。字体随基础镜像进入离线镜像，目标主机可断网运行。两份 Dockerfile 都以应用账号断网执行合成页字形与原框检查。离线镜像应从同一版本重新构建的基础镜像封装。Debian 的版权及许可证说明保留在镜像的 `/usr/share/doc/fonts-wqy-microhei/copyright`。 [许可原件](https://metadata.ftp-master.debian.org/changelogs/main/f/fonts-wqy-microhei/fonts-wqy-microhei_0.2.0-beta-3.1_copyright)

```sh
export OCR_APP_IMAGE=makb-app:release-offline
docker compose --env-file deploy/.env \
  -f deploy/docker-compose.yml -f deploy/docker-compose.ocr.yml up -d --pull never --no-build
```

离线部署从同一份 `deploy/.env` 读取[问答模型配置](../docs/tech-architecture.md#3-双形态部署与网络拓扑)。`DEFAULT_EMBEDDING_MODEL` 填写厂内模型服务的检索向量模型名，留空时沿用当前对话模型。

数据库已有扫描识别、复核、证据或校准记录时，迁移会拒绝删除这些表的降级。PostgreSQL 扫描复核降级沿用项目默认的读已提交事务，确保拿到表锁后能看见刚提交的记录。需要回退应用版本时，从与目标版本匹配的升级前备份恢复，并先核对备份后新增的业务记录。

## 产品操作

在企业资料库上传文件后，打开详情查看「文字识别」状态。扫描页识别完成后，从「资料复核」查看原页并核对待处理项和清晰抽查。已有文件可在详情提交识别。需要重新读每一页时选择「强制识别全部页面」。原件查看始终沿用文件当前权限和受保护文件水印。校准后可打开「有效证据」和「校准日志」，查看当前值、原引用及更正关系。

可选视觉提示使用受管理网络中的本地 OpenAI 兼容服务。设置 `OCR_LOCAL_VISION_URL`（含服务的 `/v1` 前缀）和 `OCR_LOCAL_VISION_MODEL`。网关只接受内网或回环字面 IP，不跟随重定向，也不继承代理。提供的提示需经办人核准才会影响正式证据。两项留空时默认只走离线 CPU 与人工复核。

## 资源档位与任务运维

全功能单机建议 16 GB 内存。默认应用、Worker、PostgreSQL 和 MinIO 分别限 768 MiB、3584 MiB、1024 MiB 和 512 MiB。Worker 冷启动及每页识别都有进度限时，健康探针独立于识别子进程，调度停滞时会变为不健康。每个 Worker 同时执行一个任务，每个工作空间最多占用一个租约。失去租约的进程不能提交结果。异常退出重试三次，死信诊断保存在 PostgreSQL 的 `worker_task`，客户资料详情只显示通用失败提示。

8 GB 单机可使用 `docker-compose.light.yml`。外置检索向量模型使用现有部署和空间配置。轻量档关闭离线重型识别，并支持电子件文字提取。复核缺少原页日期证据时返回可重试的 503。SQLite 本地开发可用 `SQLITE_INLINE_WORKER=true` 启用单进程执行适配。

数据源同步方案通过 `GET/PUT /api/v1/ingestion/datasources/{datasource_id}/schedule` 管理。请求提供 `enabled`、`interval_seconds` 和与手动同步相同的 `sync` 对象。计划修改会生成新版本，执行身份是本次配置人。调度采用当前权限复检及同轮批次去重。若 Worker 正在处理上一轮，同一计划的到期时间会合并到下一可处理轮次。批次可在现有落仓历史查看，配置变更记录在审计台账。

## PostgreSQL 在线备份

定时备份默认每天一次，频率由 `WORKER_BACKUP_INTERVAL_SECONDS` 配置，0 关闭定时备份。归档保存在 Worker 的 `backup_data` 卷。运维可用只读 PostgreSQL 连接查看 `worker_task` 中的 `backup` 任务状态，也可在 `docker compose logs worker` 中收集定时备份失败告警。定期将校验通过的产物复制到部署机以外的受控存储并执行隔离恢复演练。归档包含业务数据和加密配置，恢复需使用原加密密钥并保管好数据库及对象存储凭据。

即时备份及恢复使用具备 Docker 访问权限的运维主机，Python 3.12 及以上。运行前通过 `COMPOSE_PROJECT_NAME` 和 `BACKUP_ENV_FILE` 明确选择目标。离线或轻量部署可通过 `BACKUP_COMPOSE_OVERRIDE` 提供所用覆写文件。

```sh
bash deploy/scripts/backup.sh /srv/controlled-backups
bash deploy/scripts/restore.sh /srv/controlled-backups/<archive>
```

```powershell
pwsh -File deploy/scripts/backup.ps1 E:\ControlledBackups
pwsh -File deploy/scripts/restore.ps1 E:\ControlledBackups\<archive>
```

在线备份运行 PostgreSQL 16 的 `pg_dump`，同一 MVCC 快照包含元数据和 `ws_raw_*`。数据库级所有权、授权、连接上限和配置随归档加密保存。目标须预置归档引用的 PostgreSQL 角色，登录凭据由目标部署提供。切换前，以目标应用账号验证暂存库的数据库属性和访问权限。

MinIO 在线归档覆盖配置的一只应用桶，保留对象类型和自定义元数据。发现其他桶、对象版本、删除标记、策略、保留或生命周期配置、内容编码等未覆盖属性以及无法确认范围时，备份和恢复都会拒绝执行。应用文件单独归档。采用本地存储时，恢复的文件根路径须与源在 `/data` 下的相对路径一致。数据库快照引用缺失、对象变动或校验失败会阻止发布归档。

恢复前校验清单和目标桶，恢复期间暂停客户端写入。类 Unix 主机的恢复工具沿用运维调用者的 UID/GID 读取只读挂载的私有归档。恢复使用暂存库和旧数据卷的工作副本，重新确认对象范围后才在工作副本回灌。校验、回灌或服务启动失败时保留或回滚库和原件。旧格式完整卷归档保留原恢复方式，首次升级前应保留离线基线备份。
