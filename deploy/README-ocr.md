# 离线资料识别部署

基础 Compose 保留应用、PostgreSQL 和 MinIO 三个容器。离线应用镜像在同一个应用容器内运行识别进程。普通镜像仍可预览上传文件、读取有权访问的历史证据和提取可辨认的电子文字层。扫描页缺少离线环境时，资料详情显示可重试的失败原因。

## 封装

准备适用的 Linux amd64 基础应用镜像、PostgreSQL 和 MinIO 镜像，以及经工单 #10 核准的第三方离线包。离线包来源目录保留 `manifest.sha256.json` 和清单中 `wheelhouse`、`debs`、`models/docling`、`uv-linux` 的相对布局。工作目录为仓库根目录。示例版本标签由部署方按当前候选选定。

```sh
python deploy/scripts/stage_ocr_assets.py /media/approved-ocr-package /tmp/verified-ocr-assets
docker build -f deploy/Dockerfile -t makb-app:release .
docker build --network=none -f deploy/Dockerfile.ocr \
  --build-arg APP_IMAGE=makb-app:release \
  --build-context ocr_assets=/tmp/verified-ocr-assets \
  -t makb-app:release-offline .
docker image save -o makb-offline.tar makb-app:release-offline \
  pgvector/pgvector:pg16 minio/minio:RELEASE.2025-09-07T16-13-09Z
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
