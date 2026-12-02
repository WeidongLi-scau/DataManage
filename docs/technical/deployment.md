# 部署与运维指南

本文档面向负责搭建、升级、监控与备份 DataManage（TeamInfo）的运维人员与管理员。

## 1. 环境要求与镜像构建

- **生产主机（Docker Compose）**：Linux 主机，已安装 Docker Engine 与 Docker Compose v2 插件；建议最低配置 **4 vCPU**、**8 GB 内存**、数据盘预留 **10 GB 以上**可用空间。
- **镜像内置组件**：[`Dockerfile`](../../Dockerfile) 基于 `python:3.13-slim-bookworm`，预装 `libreoffice-writer`、`libreoffice-impress`、`libreoffice-calc` 与 `fonts-noto-cjk`（支持 Office 转 PDF 在线预览与中文字体渲染），容器进程以非 root 用户 `appuser`（UID `10001`）运行。镜像构建时会一并打包 `skills/teaminfo-library/`（驱动 `/account/agent-skill/` 离线包）与 `docs/guide/`（驱动站内 `/guide/` 使用手册）。

### 国内网络构建镜像源参数（可选）

`Dockerfile` 默认使用官方 Debian 源（`APT_MIRROR=""`）与 PyPI 源（`PIP_INDEX_URL="https://pypi.org/simple"`），便于 CI 及海外主机直接构建。国内环境可通过构建参数或在 `.env` 中指定镜像源（注意 `APT_MIRROR` 仅传域名，不含协议与 `/debian` 路径）：

```bash
docker compose build \
  --build-arg APT_MIRROR=mirrors.aliyun.com \
  --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple
```

## 2. 宿主机持久化目录与权限

生产数据统一存放在 `HOST_DATA_ROOT`（默认 `/srv/teaminfo/data`）：

```text
/srv/teaminfo/data/
├── postgres/      # PostgreSQL 18 数据库文件
├── meilisearch/   # 可随时重建的 Meilisearch v1.56.2 索引目录
└── files/         # StoredFile objects/<2>/<sha256> 与 previews/（属主 UID 10001）
```

首次部署前先初始化目录并赋予容器文件属主权限；在多用户共享宿主机上，还应收紧 `files/` 的 POSIX ACL（移除 `other` 全部权限，仅向 `web`/`worker` UID `10001` 授予 `rwX`、向 Nginx UID `101` 授予 `rX` 以保障 `X-Accel-Redirect` 转流），防止普通本地 Linux 账户绕过应用层 ACL 直接读取存储对象：

```bash
sudo mkdir -p /srv/teaminfo/data/{postgres,meilisearch,files}
sudo chown -R 10001:10001 /srv/teaminfo/data/files
sudo setfacl -R -m u:10001:rwX,u:101:rX,o::--- /srv/teaminfo/data/files
sudo find /srv/teaminfo/data/files -type d -exec setfacl -m d:u:10001:rwX,d:u:101:rX,d:o::--- {} +
sudo chmod -R o-rwx /srv/teaminfo/data/files
```

> **注意**：版本升级或重建容器时，切勿删除 `HOST_DATA_ROOT` 下的数据目录。

## 3. 环境变量参考（唯一权威清单）

### 生产环境（`.env`，模板见 [`.env.example`](../../.env.example)）

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `DJANGO_SECRET_KEY` | *（必填）* | `DJANGO_DEBUG=0` 时必须为长度不少于 50 字符的强随机串，且不得包含 `replace-with` |
| `DJANGO_DEBUG` | `0` | 生产环境必须保持 `0` |
| `DJANGO_ALLOWED_HOSTS` | `localhost,127.0.0.1` | 逗号分隔的允许访问域名或内网 IP |
| `LAN_BIND_IP` | `127.0.0.1` | Nginx 对宿主机暴露 `8080` 端口的绑定地址（`${LAN_BIND_IP}:8080:80`） |
| `ENABLE_HTTPS` | `0` | 前置 TLS 反向代理时设为 `1`（启用 HSTS、安全 Cookie、`SECURE_SSL_REDIRECT` 与 `X-Forwarded-Proto`） |
| `CSRF_TRUSTED_ORIGINS` | `""` | 使用 HTTPS 或外部反代时的受信任源（如 `https://docs.lab.local`） |
| `SECURE_HSTS_SECONDS` | `31536000` | `ENABLE_HTTPS=1` 时的 HSTS 有效期（秒） |
| `SECURE_HSTS_INCLUDE_SUBDOMAINS` | `0` | 设为 `1` 以在 HSTS 中包含子域 |
| `SECURE_HSTS_PRELOAD` | `0` | 设为 `1` 以启用 HSTS 预加载标记 |
| `TRUSTED_PROXY_CIDRS` | `127.0.0.1/32,172.16.0.0/12` | 允许从 `X-Forwarded-For` 提取客户端真实 IP 的可信代理网段（`compose.yaml` 已默认注入；启用 `AGENT_API_ALLOWED_CIDRS` 时建议收窄为实际反代/Compose 边缘网段如 `127.0.0.1/32,10.250.10.0/24`） |
| `DATABASE_NAME` / `DATABASE_USER` | `teaminfo` | PostgreSQL 数据库名与用户名 |
| `DATABASE_PASSWORD` | *（必填）* | PostgreSQL 数据库密码 |
| `MEILI_MASTER_KEY` | *（必填）* | Meilisearch 主密钥 |
| `MEILI_INDEX` / `MEILI_MAX_TOTAL_HITS` | `teaminfo_documents` / `50000` | Meilisearch 索引名称与单次最大命中上限 |
| `HOST_DATA_ROOT` | `/srv/teaminfo/data` | 宿主机数据挂载根目录 |
| `DOCKER_BACKEND_SUBNET` / `DOCKER_EDGE_SUBNET` | `10.250.10.0/24` / `10.250.11.0/24` | Compose 内部与边缘网桥子网，避开常见校园网 `172.16.0.0/12` 路由冲突 |
| `NGINX_X_ACCEL_REDIRECT_PREFIX` | `""`（Compose 内设 `/internal-files`） | 非空时下载与预览通过 Nginx `X-Accel-Redirect` 内部转流 |
| `MAX_UPLOAD_SIZE` / `MAX_BATCH_UPLOAD_SIZE` | `104857600` / `1073741824` | 单文件上限（100 MB）与单批次上限（1 GB） |
| `MAX_UPLOAD_FILES` | `500` | 单批次最多文件数 |
| `UPLOAD_CHUNK_MAX_FILES` / `SIZE_MB` | `50` / `200` | 前端分片队列每片文件数与体积上限（MB） |
| `DATA_UPLOAD_MAX_NUMBER_FILES` / `FIELDS` | `1000` / `10000` | Django multipart 请求体文件数与字段数上限 |
| `PREVIEW_TEXT_MAX_BYTES` | `2097152` | 纯文本/代码在线预览上限（2 MB） |
| `PREVIEW_CSV_MAX_ROWS` / `COLS` | `500` / `100` | CSV 表格在线预览行列上限 |
| `PREVIEW_RATE_LIMIT` / `WINDOW_SECONDS` | `120` / `60` | 在线预览速率限制（次数 / 窗口秒数） |
| `LOGIN_THROTTLE_LIMIT` / `IP_LIMIT` / `WINDOW_SECONDS` | `5` / `20` / `300` | 登录防暴力破解阈值（单账号+IP / 单 IP / 窗口秒数） |
| `RQ_PROCESS_TIMEOUT` / `MAX_QUEUE_DEPTH` | `600` / `500` | 后台文件处理任务超时（秒）与队列背压深度上限 |
| `STALE_PROCESSING_MINUTES` | `15` | 判定“处理中”任务僵死的时间阈值（分钟） |
| `AGENT_API_ALLOWED_CIDRS` | `""` | 可选，逗号分隔的允许调用 `/api/v1/` 的内网网段（经 `TRUSTED_PROXY_CIDRS` 解析源 IP；配置时应同步收窄 `TRUSTED_PROXY_CIDRS` 避免来自内网 `172.16.0.0/12` 的 `X-Forwarded-For` 伪造）；留空跟随网络边界 |
| `AGENT_API_RATE_LIMIT` / `WINDOW_SECONDS` | `120` / `60` | 单个 PAT 的 `/api/v1/` 限流阈值（`<= 0` 关闭限流） |
| `AGENT_API_MAX_TEXT_SLICE` | `50000` | `/api/v1/materials/<id>/text/` 单次允许的最大字符切片长度 |
| `TEAMINFO_SERVER_VERSION` | `1.0.0` | `GET /api/v1/capabilities/` 返回的服务端版本 |
| `TEAMINFO_SKILL_VERSION` / `MIN_SKILL_VERSION` | `1.0.0` / `1.0.0` | 推荐及最低兼容的 `teaminfo-library` Skill/CLI 版本（用于 `doctor` 漂移与兼容性检查） |
| `DJANGO_LOG_LEVEL` | `INFO` | 应用日志级别 |
| `CACHE_BACKEND` | `""`（自动判断） | 可选缓存覆盖：`locmem` 强制使用进程内 `LocMemCache`；`redis` 在非测试态且 `REDIS_URL` 有效（非 0 端口）时启用 `RedisCache`；留空时仅在非测试态、`DEV_SYNC_FILE_PROCESSING=0` 且 `REDIS_URL` 有效时自动启用 `RedisCache` |

> **多 Worker 共享缓存**：`compose.yaml` 默认启动 3 个 Gunicorn Worker（`DB_ENGINE=postgres`，默认 `DEV_SYNC_FILE_PROCESSING=0`）并注入 `REDIS_URL=redis://redis:6379/0`，非测试态下 `CACHES["default"]` 自动启用跨 Worker 共享的 `RedisCache`（保障单 PAT 限流与首页分面版本缓存一致；登录限流直接基于 `AuditLog` 数据库查询）。本地 `DEV_SYNC_FILE_PROCESSING=1`、端口为 `0` 的占位 `REDIS_URL` 或测试态自动回退 `LocMemCache`，亦可通过 `CACHE_BACKEND=locmem|redis` 显式覆盖。

### 本地开发（`.env.local`，模板见 [`.env.local.example`](../../.env.local.example)）

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `DJANGO_DEBUG` | `1` | 开启本地调试模式与普通静态文件服务 |
| `DJANGO_ALLOWED_HOSTS` | `localhost,127.0.0.1` | 本地服务允许访问的主机名 |
| `DB_ENGINE` / `SQLITE_PATH` | `sqlite` / `.local-data/db.sqlite3` | 本地 SQLite 数据库模式与文件路径 |
| `DATA_ROOT` | `.local-data` | 本地文件存储根目录（`${DATA_ROOT}/files`） |
| `DEV_SYNC_FILE_PROCESSING` | `1` | 设为 `1` 时同步执行文本抽取与预览转换，无需启动 Redis/RQ |
| `MEILI_ENABLED` | `0` | 设为 `0` 时使用数据库回退检索 |
| `MEILI_URL` / `REDIS_URL` | `127.0.0.1:7700` / `6379` | 可选的本地 Meilisearch 与 Redis 地址 |
| `LOCAL_BIND_ADDRESS` | `127.0.0.1:8000` | `run-local.sh` 读取的本地监听地址（与 Compose 的 `LAN_BIND_IP` 区分） |
| `ENABLE_HTTPS` | `0` | 本地 HTTP `runserver` 保持 `0` |

## 4. 首次生产上线

```bash
cp .env.example .env
chmod 600 .env
# 编辑 .env，设置强随机 DJANGO_SECRET_KEY、DATABASE_PASSWORD、MEILI_MASTER_KEY、LAN_BIND_IP 与 DJANGO_ALLOWED_HOSTS

docker compose up -d --build
docker compose ps
docker compose exec web python manage.py bootstrap_admin
```

- 浏览器访问 `http://<LAN_BIND_IP>:8080`，首次登录后按提示修改初始密码。
- 日常账号、项目组、专题合集、分类、期刊与审计管理统一在 **`/manage/`** 完成；`/admin/` 仅作底层 Django Admin 维护入口。

## 5. 配置 HTTPS 反向代理（`ENABLE_HTTPS=1`）

`compose.yaml` 内的 Nginx 仅监听 HTTP `80` 端口并映射至 `${LAN_BIND_IP}:8080`。如需启用 HTTPS：

1. 在宿主机或网关部署 TLS 终结反向代理（Nginx / Caddy / Traefik），将流量转发至 `${LAN_BIND_IP}:8080`，并传递 `Host` 与 `X-Forwarded-Proto: https`。
2. 在 `.env` 中配置：
   ```dotenv
   ENABLE_HTTPS=1
   CSRF_TRUSTED_ORIGINS=https://docs.lab.example
   DJANGO_ALLOWED_HOSTS=docs.lab.example
   TRUSTED_PROXY_CIDRS=127.0.0.1/32,172.16.0.0/12,<反代节点IP>/32
   ```
3. 重启服务后执行部署安全预检：
   ```bash
   docker compose exec web python manage.py check --deploy --fail-level WARNING
   ```

## 6. 日常运维、索引与存储治理

- **健康探针**：`curl -fsS http://${LAN_BIND_IP:-127.0.0.1}:8080/health/` 与 `/nginx-health`。
- **Nginx 网关限流与耗时日志（`deploy/nginx.conf`）**：`/login/`、`/password/change/`、`/account/` 与 `/admin/` 通过 `map $request_method $limit_post_key` 仅对 `POST` 提交实施 `limit_req` 防暴力破解，完全放行 `GET`/`HEAD` 页面浏览与重定向；触发限流时经 `error_page 429 @rate_limited` 返回带 `Retry-After: 60`、Strict CSP（`style-src 'self'; script-src 'none'`）及无障碍中文提示的 `429` 页面；访问日志采用 `teaminfo_timing` 格式记录 `rt=$request_time` 与 `urt="$upstream_response_time"`，且请求行仅记录 `$request_method $uri $server_protocol`，不记录查询字符串、Cookie 与 `Authorization` 请求头。
- **系统状态页**：管理员登录访问 `/system/`，查看存储占用、后台处理队列、Meilisearch 索引漂移及 RQ Worker 状态，并可直接触发超时任务恢复或全量重建索引。
- **命令行重建搜索索引**：`web` 容器启动时会自动执行 `configure_search`；升级或灾难恢复后可手动全量重建：
  ```bash
  docker compose exec web python manage.py configure_search
  docker compose exec web python manage.py rebuild_search_index
  ```
- **物理存储垃圾回收与完整性校验**：在回收站彻底清理记录后，可先预览再回收超过宽限期的未引用物理文件，并核验磁盘 SHA-256：
  ```bash
  docker compose exec web python manage.py gc_storage --dry-run --grace-hours 24
  docker compose exec web python manage.py gc_storage --grace-hours 24
  docker compose exec web python manage.py verify_storage
  ```
- **拓扑验证与恢复演练脚本**：[`scripts/verify_topology.sh`](../../scripts/verify_topology.sh) 用于验证完整容器拓扑，[`scripts/restore-check.sh`](../../scripts/restore-check.sh) 用于执行非破坏性恢复演练。

## 7. 备份与恢复

系统不在 Web 页面内置定时备份，统一通过宿主机命令行脚本 [`scripts/backup.sh`](../../scripts/backup.sh) 与 [`scripts/restore.sh`](../../scripts/restore.sh) 执行带 SHA-256 校验（归档内 `SHA256SUMS` 与同级 `.tar.gz.sha256`）的打包与恢复，均支持 `--dry-run` 与 `--help`。

### PostgreSQL + Docker Compose 模式

```bash
# 创建备份（读取 .env，执行 pg_dump -Fc 并打包 HOST_DATA_ROOT/files）
bash scripts/backup.sh --mode postgres --env-file .env --output-dir ./backups

# 非破坏性校验归档完整性
bash scripts/restore.sh --mode postgres --archive ./backups/teaminfo-backup-postgres-<timestamp>.tar.gz --env-file .env --dry-run

# 正式恢复（停用 web/worker，执行 pg_restore --clean，还原 files/ 并重启）
bash scripts/restore.sh --mode postgres --archive ./backups/teaminfo-backup-postgres-<timestamp>.tar.gz --env-file .env --yes
sudo chown -R 10001:10001 /srv/teaminfo/data/files
docker compose exec web python manage.py rebuild_search_index
```

### 本地 SQLite 模式

```bash
# 通过 sqlite3 .backup 生成 WAL 安全快照并打包 files/
bash scripts/backup.sh --mode sqlite --env-file .env.local --output-dir ./backups

# 恢复（替换前自动保留 .pre-restore-* 备份）
bash scripts/restore.sh --mode sqlite --archive ./backups/teaminfo-backup-sqlite-<timestamp>.tar.gz --env-file .env.local --yes
```

> **说明**：Redis（临时队列）与 Meilisearch（可由 `rebuild_search_index` 重建）不纳入备份范围；PostgreSQL 数据库与 `files/` 目录共同构成完整事实源。
