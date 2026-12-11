# 部署与运维指南

本文档面向负责搭建、升级、监控与备份 DataManage（TeamInfo）的运维人员与管理员。

## 1. 环境要求与镜像构建

- **生产主机（Docker Compose）**：Linux 主机，已安装 Docker Engine 与 Docker Compose v2 插件；建议最低配置 **4 vCPU**、**8 GB 内存**、数据盘预留 **10 GB 以上**可用空间。
- **镜像内置组件（多阶段构建）**：[`Dockerfile`](../../Dockerfile) 基于 `python:3.13-slim-bookworm` 拆分为 `base`、`web` 与 `worker` 三个阶段（[`compose.yaml`](../../compose.yaml) 分别指定 `target: web` 与 `target: worker`），并通过 `COPY --chown=appuser:appuser . /app` 避免产生双倍层体积：
  - `base`：安装 Python 依赖、系统基础工具（`poppler-utils` 提供 `pdftotext`/`pdftoppm`/`pdfinfo`、`tesseract-ocr` 含 `chi_sim`/`eng` 语言包、`7zip`、`libarchive-tools`、`fonts-noto-cjk`）并创建非 root 用户 `appuser`（UID `10001`）。
  - `web`（`target: web`）：不包含 LibreOffice，面向轻量、低攻击面的 Web / API 服务（亦用于按需启用的 `maintenance` 服务）。
  - `worker`（`target: worker`）：额外预装 `libreoffice-writer`、`libreoffice-impress`、`libreoffice-calc`（支持 Office 转 PDF 在线预览与分页文本提取）。
  - 两个镜像构建时均打包 `skills/teaminfo-library/`（驱动 `/account/agent-skill/` 离线包）与 `docs/guide/`（驱动站内 `/guide/` 使用手册）。
  - **容器日志轮转与 Nginx 进程上限**：[`compose.yaml`](../../compose.yaml) 为全部服务（`db`、`redis`、`meilisearch`、`web`、`worker`、`nginx` 及可选 `maintenance`）统一配置 `json-file` 日志驱动与轮转上限（`max-size: "20m"`、`max-file: "5"`），并通过 [`deploy/nginx-main.conf`](../../deploy/nginx-main.conf) 固定 Nginx `worker_processes`，防止高核数宿主机触发 `pids_limit` 耗尽。

### 国内网络构建镜像源参数（可选）

`Dockerfile` 默认使用官方 Debian 源（`APT_MIRROR=""`）与 PyPI 源（`PIP_INDEX_URL="https://pypi.org/simple"`），便于 CI 及海外主机直接构建。国内环境可通过构建参数或在 `.env` 中指定镜像源（注意 `APT_MIRROR` 仅传域名，不含协议与 `/debian` 路径；其中 `web` 阶段仅使用 `PIP_INDEX_URL`，`worker` 阶段同时使用 `APT_MIRROR` 与 `PIP_INDEX_URL`）：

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
├── files/         # StoredFile objects/<2>/<sha256>、历史 originals/、previews/ 与 thumbnails/<2>/（属主 UID 10001）
└── backup-status/ # scripts/backup.sh 写入的 status.json（由 web 与 maintenance 以 :ro 挂载展示）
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
| `TRUSTED_PROXY_CIDRS` | `""`（Compose 默认 `127.0.0.1/32,10.250.10.0/24`） | 允许从 `X-Forwarded-For` 提取客户端真实 IP 的可信代理网段（`compose.yaml` 默认收窄为本机与 `backend` 子网，不再包含宽泛 `172.16.0.0/12`） |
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
| `AGENT_API_ALLOWED_CIDRS` | `""` | 可选，逗号分隔的允许调用 `/api/v1/` 的内网网段（经 `TRUSTED_PROXY_CIDRS` 解析源 IP；配置时确保 `TRUSTED_PROXY_CIDRS` 仅含可信反代以防 `X-Forwarded-For` 伪造）；留空跟随网络边界 |
| `AGENT_API_RATE_LIMIT` / `WINDOW_SECONDS` | `120` / `60` | 单个 PAT 的 `/api/v1/` 限流阈值（`<= 0` 关闭限流） |
| `AGENT_API_IP_FAIL_LIMIT` / `WINDOW_SECONDS` | `30` / `60` | `/api/v1/` 查库前单来源 IP 连续鉴权失败限流阈值与窗口秒数（超限零数据库查询返回 `429`） |
| `MAX_ACTIVE_PATS_PER_USER` | `50` | 单个用户允许同时持有的有效 PAT 上限 |
| `AGENT_API_MAX_TEXT_SLICE` | `50000` | `/api/v1/materials/<id>/text/` 单次允许的最大字符切片长度 |
| `TEAMINFO_SERVER_VERSION` | `1.0.0` | `GET /api/v1/capabilities/` 返回的服务端版本 |
| `TEAMINFO_SKILL_VERSION` / `MIN_SKILL_VERSION` | `1.0.0` / `1.0.0` | 推荐及最低兼容的 `teaminfo-library` Skill/CLI 版本（用于 `doctor` 漂移与兼容性检查） |
| `TEAMINFO_CA_BUNDLE` / `SSL_CERT_FILE` | `""` | 客户端工具（`teaminfo_cli.py`、`teaminfo_mcp.py`、`install.py`）校验内部自签 HTTPS 证书时使用的自定义 CA PEM 路径（命令行 `--ca-bundle` 优先级最高） |
| `DJANGO_LOG_LEVEL` | `INFO` | 应用日志级别 |
| `REDIS_CACHE_URL` | `""`（自动派生 `REDIS_URL` `/1`） | 独立的 Django 缓存 Redis 连接地址；未配置时自动基于 `REDIS_URL` 通过 `urlsplit`/`urlunsplit` 派生 `/1` 库以隔离 RQ 任务队列（`/0`） |
| `CACHE_BACKEND` | `""`（自动判断） | 可选缓存覆盖：`locmem` 强制使用进程内 `LocMemCache`；`redis` 在非测试态且 `REDIS_CACHE_URL`（或派生 URL）有效（非 0 端口）时启用 `RedisCache`（带 1s Socket 超时与 `retry_on_timeout=False`）；留空时仅在非测试态、`DEV_SYNC_FILE_PROCESSING=0` 且缓存 Redis URL 有效时自动启用 `RedisCache` |
| `OCR_ENABLED` / `OCR_BACKEND` | `1` / `auto` | OCR 开关与后端链（`auto` 按 `http` → `rapidocr` → `tesseract` 依次尝试；支持 `http`/`rapidocr`/`tesseract`/`none`） |
| `OCR_HTTP_URL` / `OCR_HTTP_TOKEN` | `""` | 可选外部内网 OCR 服务地址与 Bearer 令牌 |
| `OCR_TIMEOUT_SECONDS` / `OCR_MIN_CHARS_PER_PAGE` / `OCR_MAX_PAGES` | `120` / `30` / `100` | 单份文档 OCR 超时（秒）、判定低文本 PDF 触发 OCR 的页均有效字符阈值与最大处理页数 |
| `MAX_CHUNKED_FILE_SIZE` / `UPLOAD_CHUNKED_PART_SIZE` | `2147483648` / `20971520` | 断点续传分片上传单文件上限（2 GiB）与默认单片大小（20 MiB） |
| `MAINTENANCE_INTERVAL_SECONDS` | `3600` | `compose.yaml` `--profile maintenance` 守护容器执行 `run_maintenance` 的间隔秒数 |
| `BACKUP_STATUS_DIR` / `BACKUP_STATUS_FILE` | `${DATA_ROOT}/backup-status` | 备份状态文件 `status.json` 目录（由 `scripts/backup.sh` 写入，`web` 以 `:ro` 挂载在 `/system/` 展示） |
| `<SERVICE>_MEM_LIMIT` / `CPUS` / `PIDS_LIMIT` | 见 `compose.yaml` | 支持按服务（`DB`/`REDIS`/`MEILI`/`WEB`/`WORKER`/`NGINX`/`MAINTENANCE`）通过 `.env` 覆写容器内存、CPU 与进程数上限 |

> **多 Worker 共享缓存与队列隔离**：`compose.yaml` 默认启动 3 个 Gunicorn `gthread` Worker（`--workers 3 --threads 4 --worker-tmp-dir /dev/shm`，`DB_ENGINE=postgres` 启用 `CONN_HEALTH_CHECKS`，默认 `DEV_SYNC_FILE_PROCESSING=0`）并注入 `REDIS_URL=redis://redis:6379/0`；`worker` 服务同时消费 `search`（`DEFAULT_TIMEOUT=300`）与 `default` 队列并设置 `stop_grace_period: 120s`。非测试态下 `CACHES["default"]` 自动使用 Redis `/1` 库的 `RedisCache`（配置 1s 连接/读写超时且不重试超时，保障单 PAT 限流、IP 失败限流、强制改密状态与首页分面版本缓存一致；登录限流直接基于 `AuditLog` 数据库查询）。本地 `DEV_SYNC_FILE_PROCESSING=1`、端口为 `0` 的占位 `REDIS_URL` 或测试态自动回退 `LocMemCache`（本地 SQLite 模式由 `config/settings.py` 与 `LibraryConfig.ready()` 自动启用 `WAL`、`busy_timeout=15000`、`synchronous=NORMAL`、`foreign_keys=ON` 与 `IMMEDIATE` 事务），亦可通过 `CACHE_BACKEND=locmem|redis` 显式覆盖。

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

`compose.yaml` 内的 Nginx 仅监听 HTTP `80` 端口并映射至 `${LAN_BIND_IP}:8080`。[`deploy/nginx.conf`](../../deploy/nginx.conf) 通过 `map $http_x_forwarded_proto $teaminfo_forwarded_proto` 仅透传合法的 `https`/`http` 请求头（其它非法值回落 `$scheme`），并在所有代理位置转发 `X-Forwarded-Proto $teaminfo_forwarded_proto`，从而在 `ENABLE_HTTPS=1` 下避免无限 `301` 重定向循环；同时默认保持 `proxy_set_header X-Forwarded-For $remote_addr;` 防止单跳直连场景下的请求头伪造。如需启用 HTTPS：

1. 在宿主机或网关部署 TLS 终结反向代理（Nginx / Caddy / Traefik），将流量转发至 `${LAN_BIND_IP}:8080`，并传递 `Host` 与 `X-Forwarded-Proto: https`。
2. 在 `.env` 中配置：
   ```dotenv
   ENABLE_HTTPS=1
   CSRF_TRUSTED_ORIGINS=https://docs.lab.example
   DJANGO_ALLOWED_HOSTS=docs.lab.example
   TRUSTED_PROXY_CIDRS=127.0.0.1/32,10.250.10.0/24,<反代节点IP>/32
   ```
3. （可选）若外置反向代理位于独立网段（`EXTERNAL_PROXY_CIDR`）且需要网关 `limit_req` 与日志按真实客户端 IP 计数，可在宿主机生成 `/etc/nginx/realip.conf` 并通过 `compose.yaml` 挂载至容器 `/etc/nginx/realip.conf`（`deploy/nginx.conf` 顶层已包含 `include /etc/nginx/realip*.conf;`，特意放在 `/etc/nginx/conf.d/*.conf` 之外以免与 `nginx:1.28-alpine` 默认 `nginx.conf` 双重加载报错；未挂载时自动无感跳过，保持单跳 `$remote_addr` 防伪造语义）：
   ```nginx
   # /etc/nginx/realip.conf（按实际 EXTERNAL_PROXY_CIDR 替换）
   set_real_ip_from 10.0.0.0/8;
   real_ip_header X-Forwarded-For;
   real_ip_recursive on;
   ```
4. 重启服务后执行部署安全预检：
   ```bash
   docker compose exec web python manage.py check --deploy --fail-level WARNING
   ```

## 6. 日常运维、索引与存储治理

- **健康探针**：`curl -fsS http://${LAN_BIND_IP:-127.0.0.1}:8080/health/` 与 `/nginx-health`。
- **Nginx 网关限流、静态缓存与耗时日志（`deploy/nginx.conf`）**：Nginx 关闭 `server_tokens`、通过 `upstream teaminfo_web`（`keepalive 32`）连接后端，通过 `$teaminfo_forwarded_proto` 安全透传外置 TLS 代理协议头并支持可选 `/etc/nginx/realip*.conf`（默认保持单跳 `X-Forwarded-For $remote_addr` 防伪造），并对 `text/csv` 与 `application/x-bibtex` 启用 gzip 压缩及为带 12 位内容哈希的静态资产设置 1 年 `immutable` 缓存；`/login/`、`/password/change/`、`/account/`、`/account/agent-skill/` 与 `/admin/` 通过 `map $request_method $limit_post_key` 仅对 `POST` 提交实施 `limit_req` 防暴力破解，完全放行 `GET`/`HEAD` 页面浏览与重定向（触发限流返带 `Retry-After: 60` 与 Strict CSP 的中文 HTML `429`）；`/api/v1/` 独立启用 `api_limit`（`120r/m`，`burst=40`）并通过 `@api_rate_limited` 返回标准化 JSON `429` 响应；访问日志采用 `teaminfo_timing` 格式记录 `rt=$request_time` 与 `urt="$upstream_response_time"`，且请求行仅记录 `$request_method $uri $server_protocol`，不记录查询字符串、Cookie 与 `Authorization` 请求头。
- **系统状态页与分组存储统计**：管理员登录访问 `/system/`，查看存储占用、后台处理队列、Meilisearch 索引漂移（含无物理文件的纯 BibTeX 成果）及 RQ Worker 状态，并可直接触发超时任务恢复或全量重建索引。各项目组存储占比通过数据库 `GROUP BY` 聚合去重统计；孤儿存储估算在非测试态缓存 `300s`，如需即时重扫可直接在页面点击手动刷新按钮（`POST action="refresh_storage"`，PRG 重定向并记录 `system.storage.refresh` 审计日志）。
- **数据库搜索与存储索引迁移（`0017`）**：迁移 `0017_search_and_storage_indexes`（保持 `0011` 历史迁移不变）为 `MaterialVersion.sha256` 建立 B-Tree 索引 `mv_sha256_idx`，在 PostgreSQL 上为 `PublicationMetadata.authors_search` 与 `corresponding_authors` 建立 trigram GIN 索引，并删除已由 `MaterialTextChunk` 替代的 `pg_mat_search_tsv_idx` / `pg_mv_search_tsv_idx` 索引，消除 1 MB 正文更新时的 GIN 写入放大。
- **命令行零停机重建搜索索引**：`web` 容器启动时会自动执行 `configure_search`；升级或灾难恢复后可手动全量重建（通过 `--batch-size` 控制每批文档数，默认 `50`；底层写入临时索引并通过 `/swap-indexes` 原子切换，重建期间在线检索不中断，同时覆盖纯 BibTeX 成果）：
  ```bash
  docker compose exec web python manage.py configure_search
  docker compose exec web python manage.py rebuild_search_index --batch-size 50
  ```
- **存量 PDF 页码分块回填与 OCR 补齐**：升级至支持单页页码分块、Poppler `pdftotext` 回退、Pillow 图像标准化与 `BoxBlur` 背景匀光抢救的新版本后，可按以下幂等、可限流步骤回填存量活跃文档（`reindex_pdf_pages` 自动跳过并保护已有高质 OCR 正文与 `extraction_meta`，不会覆写有效 OCR 文本；若库内文档较多，可加 `--enqueue` 交由 `worker` 异步队列处理）：
  ```bash
  # 1. 预览待补齐页码分块 / 异常提取的活跃 PDF、图片与 PDF 预览 Office 文档
  docker compose exec -T web python manage.py reindex_pdf_pages --dry-run
  # 2. 按批次限流执行同步回填（或改用 --enqueue 入队由 worker 处理）
  docker compose exec -T web python manage.py reindex_pdf_pages --batch-size 25 --sleep 0.2
  # 3. 预览并补齐低文本/此前不可用或空文本的扫描 PDF 与图片 OCR
  docker compose exec -T web python manage.py ocr_backfill --dry-run
  docker compose exec -T web python manage.py ocr_backfill --limit 200
  # 4. 零停机刷新 Meilisearch 搜索索引
  docker compose exec -T web python manage.py rebuild_search_index --batch-size 50
  ```
- **内置 `maintenance` 定时维护服务（`compose.yaml` `--profile maintenance`）**：[`compose.yaml`](../../compose.yaml) 已声明按需启用的 `maintenance` 服务（`profiles: ["maintenance"]`），基于 `target: web` 以非 root 用户运行 `python manage.py run_maintenance`（默认每 `3600` 秒执行一次，可通过 `MAINTENANCE_INTERVAL_SECONDS` 调整）。单次运行依次执行：`run_storage_gc`（含过期 `_pending_uploads` / `_chunk_uploads`）、将过期 `ChunkedUploadSession` 标记为 `EXPIRED` 并清理暂存分片、回收超时 `UserSession`、调用 `recover_stale_processing_versions` 恢复僵死处理任务、刷新 `/system/` 孤儿存储缓存并写入 `system.maintenance` 审计日志。
  - **现状与启用方式**：默认 `docker compose up -d` 不自动拉起 `maintenance`，以免在未规划时额外占用后台资源；团队核查确认后可通过如下命令独立启停，或继续使用宿主机 `cron`/`systemd timer`：
  ```bash
  # 预览一次维护影响（不修改数据与文件）
  docker compose exec -T web python manage.py run_maintenance --dry-run --json
  # 启用 Compose 内置定时维护守护容器（同时保留既有业务容器运行）
  docker compose --profile maintenance up -d
  ```
- **物理存储垃圾回收与完整性校验**：在回收站彻底清理记录后，可先预览再回收超过宽限期的未引用物理文件（覆盖 `objects/`、历史 `originals/`、`previews/` 与 `thumbnails/` 孤儿缩略图；采用 `~Exists` 与预加载引用集合 O(1) 常量数据库查询，仅在 `unlink` 前对候选孤儿做单条 TOCTOU 复核），并核验磁盘 SHA-256：
  ```bash
  docker compose exec web python manage.py gc_storage --dry-run --grace-hours 24
  docker compose exec web python manage.py gc_storage --grace-hours 24
  docker compose exec web python manage.py verify_storage
  ```
- **定时维护任务（`clearsessions` 与 `gc_storage`）**：建议在宿主机通过 `cron` 或 `systemd timer` 定期清理过期数据库会话与孤儿物理文件：
  ```cron
  # /etc/cron.d/teaminfo-maintenance（示例：每日凌晨清理过期会话，每周日回收 24 小时前孤儿文件）
  15 3 * * * root cd /opt/TeamInfo && docker compose exec -T web python manage.py clearsessions >/dev/null
  30 3 * * 0 root cd /opt/TeamInfo && docker compose exec -T web python manage.py gc_storage --grace-hours 24 >/var/log/teaminfo-gc.log 2>&1
  ```
  如需使用 `systemd` 定时器，可分别创建 `teaminfo-maintenance.service`（`ExecStart=/usr/bin/docker compose -f /opt/TeamInfo/compose.yaml exec -T web sh -c "python manage.py clearsessions && python manage.py gc_storage --grace-hours 24"`）与每日 `OnCalendar=03:30` 的 `teaminfo-maintenance.timer`。
- **拓扑验证、恢复演练与规模基准门禁脚本**：[`scripts/verify_topology.sh`](../../scripts/verify_topology.sh) 用于验证完整容器拓扑（临时环境变量对齐 `compose.yaml` 的 `TRUSTED_PROXY_CIDRS=127.0.0.1/32,10.250.10.0/24`，并以只读挂载 `./tests/integration:/app/tests/integration:ro` 向 `web` 容器注入集成测试），[`scripts/restore-check.sh`](../../scripts/restore-check.sh) 用于执行非破坏性恢复演练；[`scripts/benchmark_scale.py`](../../scripts/benchmark_scale.py) 支持 SQLite 与临时 PostgreSQL 引擎（`--db-engine sqlite|postgres`）、真实 UTF-8 大正文与分块造数（`--realistic-text-kb`、`--stored-files`）及 16 条核心 Web/API 路由的 SQL 查询上限校验（`--assert-sql-budget`，覆盖 `SQL_QUERY_BUDGETS`）。CI（[`.github/workflows/ci.yml`](../../.github/workflows/ci.yml)）在每次构建自动执行 `Validate Agent Skill, CLI, and Plugin Manifest`（校验 `SKILL.md < 500` 词、`marketplace.json`、CLI/安装器、`teaminfo_mcp.py` JSON-RPC `initialize`+`tools/list` 禁令牌/禁硬删 Schema 与 `install.py --home` 安装/校验/卸载闭环）以及 `Scale SQL regression benchmark`（SQLite 与 PostgreSQL 32 KB 真实正文 `--assert-sql-budget` 门禁）。

## 7. 备份与恢复

系统不在 Web 页面内置定时备份，统一通过宿主机命令行脚本 [`scripts/backup.sh`](../../scripts/backup.sh) 与 [`scripts/restore.sh`](../../scripts/restore.sh) 执行打包与恢复（均支持 `--dry-run` 与 `--help`）：

- **归档格式、原子落盘、凭证安全与校验（`format=2` + `scripts/_archive_verify.sh`）**：
  - `backup.sh` 每次成功生成归档后，会自动以临时文件 + `mv -f` 方式原子写入 `${BACKUP_STATUS_DIR:-${DATA_ROOT_RESOLVED}/backup-status}/status.json`（包含 `ok`、`timestamp`、`mode`、`sha256`、`bytes`、`archive_name`）。`web` 与 `maintenance` 容器已以 `:ro` 只读方式挂载该目录，管理员可在 `/system/` 页面实时核查最近一次备份状态（当前生产宿主机 `/srv/teaminfo/data/backup-status/status.json` 已由 `backup.sh` 正常产出，`ok: true`、`mode: postgres`）。
  - `backup.sh` 默认生成 `format=2` 归档（外层单次 `.tar.gz` 内含未二次压缩的 `files.tar`，兼顾压缩率与速度），支持 `--exclude-previews`（跳过可重建的 `files/previews/`）与 `--keep-count N`（按模式自动保留最新 `N` 份归档及 `.sha256` 伴生校验文件）。
  - 归档压缩包与 `.sha256` 伴生校验文件均先写入目标目录临时文件（`TMP_ARCHIVE` / `TMP_SHA256` `*.tmp`），校验完成后通过 `mv -f` 原子切换到位，并在 `EXIT` 清理陷阱中自动清除中途失败遗留的临时文件。
  - SQLite 备份与恢复均通过 `sqlite_quote_dot_arg` 对路径参数（含单引号如 `lab's src`、双引号及反斜杠）进行安全转义，同时严格保留 `.timeout 15000` 与 `PRAGMA integrity_check;` 校验。
  - PostgreSQL 备份与恢复均通过命令级作用域环境变量 `PGPASSWORD="$DATABASE_PASSWORD" docker compose ... exec -T -e PGPASSWORD ...` 透传密码（不在父 Shell 中 `export PGPASSWORD`，也不在命令行参数传 `-e PGPASSWORD="$DATABASE_PASSWORD"`，避免通过进程命令行 `ps` 泄露）。
  - `restore.sh` 与 `restore-check.sh` 共享 [`scripts/_archive_verify.sh`](../../scripts/_archive_verify.sh)，同时兼容历史 `format=1`（`files.tar.gz`）与 `format=2`（`files.tar`），在解压前强制通过 `tar -tv[z]f` 拦截符号链接、硬链接、设备节点、FIFO、`..` 与反斜杠路径，并验证 `SHA256SUMS` 完整覆盖 `metadata.txt`、数据库载荷及媒体归档；`restore.sh` 解包媒体归档时强制附加 `--no-same-owner --no-same-permissions`，并在替换现有 `files/` 目录前移至 `.pre-restore-*`（由 `EXIT` 陷阱追踪 `PRE_RESTORE_MEDIA`，若后续移动或 `chown` 步骤失败则自动回滚恢复原目录）。

### PostgreSQL + Docker Compose 模式

```bash
# 创建备份（读取 .env，执行 pg_dump -Fc 并打包 HOST_DATA_ROOT/files；可选 --exclude-previews --keep-count 7）
bash scripts/backup.sh --mode postgres --env-file .env --output-dir ./backups --keep-count 7

# 非破坏性校验归档完整性与安全性
bash scripts/restore-check.sh --archive ./backups/teaminfo-backup-postgres-<timestamp>.tar.gz --env-file .env
bash scripts/restore.sh --mode postgres --archive ./backups/teaminfo-backup-postgres-<timestamp>.tar.gz --env-file .env --dry-run

# 正式恢复（自动停用 web/worker/nginx、终止残留 DB 连接、单事务 --exit-on-error 恢复、在目标文件同分区 --stage-dir 暂存并在启动前重置 UID 10001 属主；失败时自动从 .pre-restore-* 回滚）
bash scripts/restore.sh --mode postgres --archive ./backups/teaminfo-backup-postgres-<timestamp>.tar.gz --env-file .env --yes
docker compose exec web python manage.py rebuild_search_index --batch-size 50
```

### 本地 SQLite 模式

```bash
# 通过 sqlite3 .timeout 15000 + .backup 生成 WAL 安全快照并校验 integrity_check
bash scripts/backup.sh --mode sqlite --env-file .env.local --output-dir ./backups --keep-count 7

# 恢复（替换前自动保留 .pre-restore-* 备份；可选 --stage-dir 指定同文件系统暂存目录）
bash scripts/restore.sh --mode sqlite --archive ./backups/teaminfo-backup-sqlite-<timestamp>.tar.gz --env-file .env.local --yes
```

> **说明**：Redis（临时队列）与 Meilisearch（可由 `rebuild_search_index` 重建）不纳入备份范围；PostgreSQL 数据库与 `files/` 目录共同构成完整事实源。
