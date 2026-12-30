# 部署与运维指南

本文适用于维护团队站点的管理员。只想在电脑上试用，请按[本机启动步骤](../../README.md#快速开始)操作。

| 当前任务 | 阅读顺序 | 完成标志 |
| --- | --- | --- |
| 新建站点 | 第 1、2 节准备主机，按第 3、4 节配置和启动。对外提供服务前看第 5 或第 9 节 | 服务健康、能登录、能打开手册，已确认备份可恢复 |
| 维护已有站点 | 第 6 节检查健康、队列与维护任务，第 7 节检查备份 | 关键依赖正常、备份可读、恢复演练数据一致 |
| 升级应用 | 第 7 节先备份，再查第 8、9 节的迁移与回退条件 | 应用与静态资源版本一致，已有记录和附件可读 |

以下命令从项目根目录执行。示例使用默认的 Compose 文件和存储路径。已有部署请沿用现场的项目名、配置文件组合、数据目录和启用的服务。**不要用示例覆盖运行中的配置，也不要删除数据卷。**

## 1. 环境要求与镜像构建

- **生产主机（Docker Compose）**：Linux 主机，已安装 Docker Engine 与 Docker Compose v2 插件；建议最低配置 **4 vCPU**、**8 GB 内存**、数据盘预留 **10 GB 以上**可用空间。
- **镜像内置组件（多阶段构建与供应链锁定）**：[`Dockerfile`](../../Dockerfile) 基于固定 SHA-256 摘要的 `python:3.13-slim-bookworm@sha256:...` 拆分为 `base`、`web` 与 `worker` 三个阶段（[`compose.yaml`](../../compose.yaml) 分别指定 `target: web` 与 `target: worker`），并通过 `pip install --require-hashes` 校验 [`requirements.txt`](../../requirements.txt) 全量依赖哈希及 `COPY --chown=appuser:appuser . /app` 避免产生双倍层体积：
  - `base`：通过 `--require-hashes` 安装 Python 依赖、Web 同步期必需的系统工具（`7zip`、`libarchive-tools`、`fonts-noto-cjk`——供 CJK PDF 水印及同步归档格式检验/清单查看使用）并创建非 root 用户 `appuser`（UID `10001`）。
  - `web`（`target: web`）：不包含 LibreOffice、Tesseract OCR 与 Poppler，面向轻量、低攻击面的 Web / API 服务（亦用于按需启用的 `maintenance` 服务）。
  - `worker`（`target: worker`）：额外安装后台任务依赖 `poppler-utils`（`pdftotext`/`pdftoppm`/`pdfinfo`）、`tesseract-ocr` 含 `chi_sim`/`eng` 语言包及 `libreoffice-writer`、`libreoffice-impress`、`libreoffice-calc`（支持 Office 转 PDF 在线预览与扫描件逐页 OCR），镜像默认入口与 `compose.yaml` 一致，按 `search notifications default ocr` 队列顺序消费任务。
  - 两个镜像构建时均通过 `.dockerignore` 排除 `tests/` 与 `library/tests/`，并打包 `skills/teaminfo-library/`（驱动 `/account/agent-skill/` 离线包）与 `docs/guide/`（驱动站内 `/guide/` 使用手册）。
  - **容器日志轮转与 Nginx 进程上限**：[`compose.yaml`](../../compose.yaml) 为全部服务（`db`、`redis`、`redis-cache`、`meilisearch`、`web`、`worker`、可选 `scaled` `worker-heavy`、`nginx` 及可选 `maintenance`）统一配置 `json-file` 日志驱动与轮转上限（`max-size: "20m"`、`max-file: "5"`），并通过 [`deploy/nginx-main.conf`](../../deploy/nginx-main.conf) 固定 Nginx `worker_processes`，防止高核数宿主机触发 `pids_limit` 耗尽。
  - **可选内网出站网络（[`compose.egress.yaml`](../../compose.egress.yaml)）**：`compose.yaml` 默认将 `backend` 网络设为 `internal: true`，仅 `nginx` 挂载 `edge` 网络以实现最小暴露面；若需从 `web`/`worker`/`maintenance` 访问内网 OIDC、LDAP、SMTP、Webhook、外部 OCR、ClamAV 或（在显式开启时）外部元数据补全服务，可叠加 `compose.egress.yaml`（`docker compose -f compose.yaml -f compose.egress.yaml up -d`）为应用层容器附加 `egress` 网桥（`internal: false`），同时保持 `db`、`redis`、`redis-cache`、`meilisearch` 严格隔离在 `backend` 内网。

### 国内网络构建镜像源参数（可选）

`Dockerfile` 默认使用官方 Debian 源（`APT_MIRROR=""`）与 PyPI 源（`PIP_INDEX_URL="https://pypi.org/simple"`），便于 CI 及海外主机直接构建。国内环境可通过构建参数或在 `.env` 中指定镜像源（注意 `APT_MIRROR` 仅传域名，不含协议与 `/debian` 路径；两个镜像共享的 `base` 阶段使用这两项参数，`worker` 阶段还会使用 `APT_MIRROR` 安装文档处理工具）：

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
├── files/         # StoredFile objects/<2>/<sha256>、历史 originals/、previews/、thumbnails/<2>/ 与 tiff_pages/（属主 UID 10001）
└── backup-status/ # scripts/backup.sh 写入的 status.json（由 web 与 maintenance 以 :ro 挂载展示）
```

仅在**新建的空目录**中执行以下初始化。先安装提供 `setfacl` 的 `acl` 软件包，核对镜像中的应用 UID 为 10001、Nginx UID 为 101。若自定义了 `HOST_DATA_ROOT`，同步修改下面的路径。

```bash
sudo mkdir -p /srv/teaminfo/data/{postgres,meilisearch,files,backup-status}
sudo chown 10001:10001 /srv/teaminfo/data/files
sudo chmod 700 /srv/teaminfo/data/files
sudo setfacl -m u:101:rx,d:u::rwx,d:u:101:rx,d:g::---,d:o::--- /srv/teaminfo/data/files
sudo getfacl /srv/teaminfo/data/files
```

确认应用用户可读写，Nginx 可读取和遍历目录，其他本机用户没有访问权。备份任务还需能读取文件并写入 `backup-status/`。升级或迁移已有目录时，先检查历史文件和子目录的所有者、访问控制列表与磁盘空间，不要递归覆盖权限。数据库目录和附件目录要一同保留。

## 3. 环境变量参考（唯一权威清单）

### 生产环境（`.env`，模板见 [`.env.example`](../../.env.example)）

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `DJANGO_SECRET_KEY` | *（必填）* | `DJANGO_DEBUG=0` 时必须为长度不少于 50 字符的强随机串，且不得包含 `replace-with` |
| `DJANGO_DEBUG` | `0` | 生产环境必须保持 `0` |
| `DJANGO_ENV` | `""` | 设为 `production` 时强制按生产配置执行密钥与安全策略校验 |
| `DJANGO_ALLOWED_HOSTS` | `localhost,127.0.0.1` | 逗号分隔的允许访问域名或内网 IP |
| `LAN_BIND_IP` | `127.0.0.1` | Nginx 对宿主机暴露 `8080` 端口的绑定地址（`${LAN_BIND_IP}:8080:80`） |
| `ENABLE_HTTPS` | `0` | 前置 TLS 反向代理时设为 `1`（启用 HSTS、安全 Cookie、`SECURE_SSL_REDIRECT` 与 `X-Forwarded-Proto`） |
| `CSRF_TRUSTED_ORIGINS` | `""` | 使用 HTTPS 或外部反代时的受信任源（如 `https://docs.lab.local`） |
| `SECURE_HSTS_SECONDS` | `31536000` | `ENABLE_HTTPS=1` 时的 HSTS 有效期（秒） |
| `SECURE_HSTS_INCLUDE_SUBDOMAINS` | `0` | 设为 `1` 以在 HSTS 中包含子域 |
| `SECURE_HSTS_PRELOAD` | `0` | 设为 `1` 以启用 HSTS 预加载标记 |
| `TRUSTED_PROXY_CIDRS` | `""`（Compose 默认 `127.0.0.1/32,10.250.10.0/24`） | 允许从 `X-Forwarded-For` 提取客户端真实 IP 的可信代理网段（`compose.yaml` 默认收窄为本机与 `backend` 子网，不再包含宽泛 `172.16.0.0/12`） |
| `DATABASE_NAME` / `DATABASE_USER` / `DATABASE_PORT` | `teaminfo` / `teaminfo` / `5432` | PostgreSQL 数据库名、用户名与端口 |
| `DATABASE_PASSWORD` | *（必填）* | PostgreSQL 数据库密码 |
| `REDIS_PASSWORD` | 模板含占位值 | 为队列与缓存 Redis 设置独立于数据库的随机密码。更新时须同步协调 Redis 与所有应用容器。 |
| `MEILI_MASTER_KEY` | *（必填）* | Meilisearch 主密钥 |
| `MEILI_INDEX` / `MEILI_MAX_TOTAL_HITS` | `teaminfo_documents` / `50000` | Meilisearch 索引名称与单次最大命中上限 |
| `MEILI_REQUIRED_FOR_READY` | `0` | 设为 `1` 时 `/health/ready` 要求 Meilisearch 必须健康 |
| `MEILI_CB_FAILURE_THRESHOLD` / `OPEN_SECONDS` / `FAILURE_WINDOW_SECONDS` | `5` / `30` / `60` | Meilisearch 熔断器触发失败次数（兼容旧别名 `MEILI_CIRCUIT_FAILURE_THRESHOLD`）、开路时长（秒）与滑窗时长（秒） |
| `HOST_DATA_ROOT` | `/srv/teaminfo/data` | 宿主机数据挂载根目录 |
| `DOCKER_BACKEND_SUBNET` / `DOCKER_EDGE_SUBNET` | `10.250.10.0/24` / `10.250.11.0/24` | Compose 内部与边缘网桥子网，避开常见校园网 `172.16.0.0/12` 路由冲突 |
| `NGINX_X_ACCEL_REDIRECT_PREFIX` | `""`（Compose 内设 `/internal-files`） | 非空时下载、预览与缩略图（`thumbnails/`）通过 Nginx `X-Accel-Redirect` 内部转流 |
| `MAX_UPLOAD_SIZE` / `MAX_BATCH_UPLOAD_SIZE` | `104857600` / `1073741824` | 单文件上限（100 MB）与单批次上限（1 GB） |
| `MAX_UPLOAD_FILES` | `500` | 单批次最多文件数 |
| `UPLOAD_CHUNK_MAX_FILES` / `SIZE_MB` | `50` / `200` | 前端分片队列每片文件数与体积上限（MB） |
| `DATA_UPLOAD_MAX_NUMBER_FILES` / `FIELDS` | `1000` / `10000` | Django multipart 请求体文件数与字段数上限 |
| `PREVIEW_TEXT_MAX_BYTES` | `2097152` | 纯文本/代码在线预览上限（2 MB） |
| `PREVIEW_CSV_MAX_ROWS` / `COLS` | `500` / `100` | CSV 表格在线预览行列上限 |
| `PREVIEW_TIFF_MAX_PAGES` / `XLSX_MAX_SHEETS` | `50` / `10` | 多页 TIFF 预览最大页数与 XLSX 预览最大工作表数 |
| `PREVIEW_ZIP_MAX_ENTRIES` / `COMPRESSION_RATIO` | `500` / `100` | 压缩包目录预览最大条目数与解压压缩比上限 |
| `MAX_IMAGE_PIXELS` | `25000000` | 图像解码/OCR/预览最大像素上限（防止解码炸弹） |
| `PREVIEW_RATE_LIMIT` / `WINDOW_SECONDS` | `120` / `60` | 在线预览速率限制（次数 / 窗口秒数）；合法 `HTTP_RANGE` 续传请求使用独立更高配额桶 |
| `PUBLICATION_EXPORT_MAX_ROWS` / `SEARCH_EXPORT_MAX_ROWS` | `2000` / `2000` | 成果库与检索结果 CSV/BibTeX 导出最大行数 |
| `LOGIN_THROTTLE_LIMIT` / `IP_LIMIT` / `WINDOW_SECONDS` | `5` / `20` / `300` | 登录防暴力破解阈值（单账号+IP / 单 IP / 窗口秒数） |
| `RQ_PROCESS_TIMEOUT` / `MAX_QUEUE_DEPTH` / `MIN_WORKERS` | `600` / `500` / `0` | 后台文件处理任务超时（秒）、队列背压深度上限与 `/health/ready` 最低存活 Worker 数要求 |
| `STALE_PROCESSING_MINUTES` | `15` | 判定“处理中”任务僵死的时间阈值（分钟） |
| `AGENT_API_ALLOWED_CIDRS` | `""` | 可选，逗号分隔的允许调用 `/api/v1/` 的内网网段（经 `TRUSTED_PROXY_CIDRS` 解析源 IP；配置时确保 `TRUSTED_PROXY_CIDRS` 仅含可信反代以防 `X-Forwarded-For` 伪造）；留空跟随网络边界 |
| `AGENT_API_RATE_LIMIT` / `WINDOW_SECONDS` | `120` / `60` | 单个 PAT 的 `/api/v1/` 限流阈值（`<= 0` 关闭限流） |
| `AGENT_API_IP_FAIL_LIMIT` / `WINDOW_SECONDS` | `30` / `60` | `/api/v1/` 查库前单来源 IP 连续鉴权失败限流阈值与窗口秒数（超限零数据库查询返回 `429`） |
| `API_AUTH_AUDIT_WINDOW_SECONDS` / `BURST` | `60` / `10` | `/api/v1/` 鉴权失败审计日志节流窗口与突发上限 |
| `MAX_ACTIVE_PATS_PER_USER` / `MAX_PAT_TTL_DAYS` | `50` / `365` | 单个用户允许同时持有的有效 PAT 上限与令牌最长有效期（天，0 表示不限） |
| `AGENT_API_MAX_TEXT_SLICE` | `50000` | `/api/v1/materials/<id>/text/` 单次允许的最大字符切片长度 |
| `TEAMINFO_SERVER_VERSION` | `1.0.0` | `GET /api/v1/capabilities/` 返回的服务端版本 |
| `TEAMINFO_SKILL_VERSION` / `MIN_SKILL_VERSION` | `1.0.0` / `1.0.0` | 推荐及最低兼容的 `teaminfo-library` Skill/CLI 版本（用于 `doctor` 漂移与兼容性检查） |
| `TEAMINFO_CA_BUNDLE` / `SSL_CERT_FILE` | `""` | 客户端工具（`teaminfo_cli.py`、`teaminfo_mcp.py`、`install.py`）校验内部自签 HTTPS 证书时使用的自定义 CA PEM 路径（命令行 `--ca-bundle` 优先级最高） |
| `DJANGO_LOG_LEVEL` | `INFO` | 应用日志级别 |
| `REDIS_URL` / `REDIS_HOST` / `PORT` / `DB` / `PASSWORD` | `""`（Compose 自动按 URL 编码拼装 `redis:6379/0`） | RQ 任务队列 Redis 连接参数；当 `REDIS_URL` 留空时由 `config/settings.py` 对 `REDIS_PASSWORD` 执行安全 URL 编码组装 |
| `REDIS_CACHE_URL` / `REDIS_CACHE_HOST` / `PORT` / `DB` / `PASSWORD` | `""`（Compose 指向 `redis-cache:6379/0`） | 独立的 Django 缓存 Redis 连接参数（`allkeys-lru`）；若仅配置了 `REDIS_URL` 且未设 `REDIS_CACHE_HOST`，则自动派生 `/1` 库隔离 RQ 队列 |
| `REDIS_CACHE_MAXMEMORY` / `MEM_LIMIT` / `CPUS` / `PIDS_LIMIT` | `256mb` / `512m` / `0.5` / `128` | `redis-cache` 容器内存驱逐上限（`allkeys-lru`）及 Docker 资源限制 |
| `CACHE_BACKEND` | `""`（自动判断） | 可选缓存覆盖：`locmem` 强制使用进程内 `LocMemCache`；`redis` 在非测试态且 `REDIS_CACHE_URL`（或派生 URL）有效（非 0 端口）时启用 `RedisCache`（带 1s Socket 超时与 `retry_on_timeout=False`）；留空时仅在非测试态、`DEV_SYNC_FILE_PROCESSING=0` 且缓存 Redis URL 有效时自动启用 `RedisCache` |
| `NOTIFICATION_EMAIL_ENABLED` / `PUBLIC_BASE_URL` | `0` / `""` | 邮件通知开关及邮件正文链接的规范外部基地址（如 `https://docs.lab.internal`） |
| `EMAIL_BACKEND` / `HOST` / `PORT` / `HOST_USER` / `HOST_PASSWORD` / `USE_TLS` / `USE_SSL` / `DEFAULT_FROM_EMAIL` | `smtp.EmailBackend` / `localhost` / `25` / `""` / `""` / `0` / `0` / `webmaster@localhost` | Django SMTP 邮件发送配置（`EMAIL_USE_TLS` 与 `EMAIL_USE_SSL` 互斥，同时开启将触发 `ImproperlyConfigured`） |
| `NOTIFICATION_WEBHOOK_ENABLED` / `STRICT_DNS` / `ALLOWED_HOSTS` / `SECRET_KEY` / `FALLBACK_KEYS` / `TIMEOUT` / `ALLOW_PRIVATE_URLS` | `0` / `1` / `""` / `""` / `""` / `5` / `0` | Webhook 通知开关、DNS 严格校验、主机白名单、密钥加密与轮换、请求超时（秒）及内网逃生开关 |
| `AUTH_OIDC_ENABLED` / `OIDC_*` | `0` / 见 `.env.example` | OIDC 单点登录开关、`CLIENT_ID`/`SECRET`、`ISSUER`/`AUTHORIZE_URL`/`TOKEN_URL`/`USERINFO_URL`/`JWKS_URI`/`REDIRECT_URI`、`OIDC_SCOPE`（默认 `openid profile email`）、`OIDC_TIMEOUT_SECONDS`（`10`）、`OIDC_JWKS_CACHE_TTL`（`300`）、`OIDC_ALLOWED_ALGS`、`OIDC_AUTO_CREATE_USER`（`0`）、`OIDC_AUTO_LINK_VERIFIED_EMAIL`（`0`） |
| `AUTH_LDAP_ENABLED` / `LDAP_*` | `0` / 见 `.env.example` | LDAP 登录开关、`LDAP_SERVER_URL`、`LDAP_STARTTLS`、`LDAP_CA_CERT_FILE`、`LDAP_BIND_DN`/`PASSWORD`、`LDAP_USER_SEARCH_BASE`/`FILTER`、`LDAP_BIND_DN_TEMPLATE`、`LDAP_USER_ATTR`、`LDAP_AUTO_CREATE_USER`（`0`） |
| `TOTP_ENCRYPTION_KEY` / `FALLBACK_KEYS` / `ALLOW_SECRET_KEY_FALLBACK` | `""` / `""` / `1` | 2FA TOTP 独立加密密钥、轮换回退密钥与兼容 `SECRET_KEY` 开关 |
| `CLAMAV_HOST` / `PORT` / `FAIL_CLOSED` | `""` / `3310` / `1` | ClamAV 病毒扫描服务地址与连接异常 fail-closed 策略；配合 `UPLOAD_BLOCK_MACROS`、`UPLOAD_BLOCK_MALWARE`、`UPLOAD_XLSX_MAX_UNCOMPRESSED_BYTES`（50 MiB）、`UPLOAD_XLSX_MAX_ZIP_RATIO`（100） |
| `OCR_ENABLED` / `OCR_BACKEND` | `1` / `auto` | OCR 开关与后端链（`auto` 按 `http` → `rapidocr` → `tesseract` 依次尝试；支持 `http`/`rapidocr`/`tesseract`/`none`） |
| `OCR_HTTP_URL` / `OCR_HTTP_TOKEN` | `""` | 可选外部内网 OCR 服务地址与 Bearer 令牌 |
| `OCR_TIMEOUT_SECONDS` / `OCR_MIN_CHARS_PER_PAGE` / `OCR_MAX_PAGES` | `120` / `30` / `100` | 单份文档 OCR 超时（秒）、判定低文本 PDF 触发 OCR 的页均有效字符阈值与最大处理页数 |
| `MAX_CHUNKED_FILE_SIZE` / `UPLOAD_CHUNKED_PART_SIZE` | `2147483648` / `20971520` | 断点续传分片上传单文件上限（2 GiB）与默认单片大小（20 MiB） |
| `MAX_ACTIVE_CHUNKED_UPLOADS_PER_USER` / `MAX_CHUNKED_STAGED_BYTES_PER_USER` / `TOTAL` | `5` / `4 GiB` / `16 GiB` | 单用户并发分片上传会话上限、单用户暂存字节配额与全站分片暂存字节上限 |
| `MEDIA_MIN_FREE_BYTES` | `104857600` | 上传与分片初始化时要求磁盘保留的最小可用字节数（100 MiB） |
| `PENDING_UPLOAD_TTL_SECONDS` | `86400` | 临时待清理上传文件宽限期（秒） |
| `USER_SESSION_STALE_SECONDS` / `LAST_SEEN_THROTTLE_SECONDS` | `max(SESSION_COOKIE_AGE, 86400)` / `300` | `UserSession` 过期回收阈值（秒）与活跃会话 `last_seen_at` 刷新节流间隔（秒） |
| `AUDIT_LOG_RETENTION_DAYS` / `NOTIFICATION_RETENTION_DAYS` / `CHUNKED_UPLOAD_RETENTION_DAYS` | `0` / `0` / `7` | `run_maintenance` 自动清理旧审计日志/通知（`0` 表示永久保留）与已完结分片会话记录的天数 |
| `MAINTENANCE_INTERVAL_SECONDS` | `3600` | `compose.yaml` `--profile maintenance` 守护容器执行 `run_maintenance` 的间隔秒数 |
| `LOG_FORMAT` / `TELEMETRY_ENABLED` | `""` / `1` | 设为 `json` 输出结构化 JSON 日志；启用 HTTP/RQ/OCR 指标采集 |
| `METRICS_BEARER_TOKEN` / `METRICS_ALLOWLIST` / `METRICS_DB_CACHE_TTL_SECONDS` | `""` / `""` / `15` | `/metrics` 端点 Bearer 令牌、允许抓取网段及 DB 聚合计数缓存 TTL（秒） |
| `SEMANTIC_SEARCH_ENABLED` / `EMBEDDING_API_URL` / `EMBEDDING_API_KEY` / `EMBEDDING_MODEL` / `EMBEDDING_DIMENSIONS` / `EMBEDDING_TIMEOUT_SECONDS` | `0` / `""` / `""` / `""` / `1024` / `10` | 可选混合/语义检索开关及向量 Embedding 接口地址、密钥、模型、维度与建库请求超时（秒） |
| `HYBRID_EMBED_BATCH_SIZE` / `CACHE_TTL` / `QUERY_EMBED_CACHE_TTL` | `32` / `604800` / `60` | 混合向量检索批量大小、文档向量与查询向量 Redis 缓存 TTL（秒） |
| `EMBEDDING_QUERY_TIMEOUT_SECONDS` / `SEND_DIMENSIONS` / `MAX_RESPONSE_BYTES` | `2` / `0` / `4194304` | 在线查询向量超时（秒）、是否传递维度参数与 Embedding 响应体上限（4 MiB） |
| `EMBEDDING_CB_FAILURE_THRESHOLD` / `OPEN_SECONDS` / `FAILURE_WINDOW_SECONDS` | `5` / `30` / `60` | Embedding 服务熔断器阈值、开路时长与滑窗时长 |
| `OCR_HTTP_MAX_RESPONSE_BYTES` | `16777216` | 外部 HTTP OCR 服务响应体字节上限（16 MiB） |
| `WATERMARK_DISK_CACHE_DIR` / `TTL_SECONDS` / `BUCKET_SECONDS` / `MAX_BYTES` | `""` / `300` / `300` / `2147483648` | 流式 PDF 动态水印短时磁盘缓存目录、有效期、时间桶粒度与缓存容量上限（2 GiB） |
| `ENABLE_EXTERNAL_METADATA_ENRICHER` / `TIMEOUT` / `MAX_BYTES` / `ALLOWED_HOSTS` | `0` / `5` / `262144` / `api.crossref.org,export.arxiv.org` | 默认关闭的外部 DOI/arXiv 元数据补全开关及 SSRF 主机白名单/超时/字节上限 |
| `REVIEW_DUE_SOON_DAYS` / `RESEARCH_STATS_CACHE_TTL` | `3` / `900` | `run_maintenance` 审阅临期提醒天数阈值与 `/publications/stats/` 聚合缓存 TTL（秒） |
| `BACKUP_STATUS_DIR` / `BACKUP_STATUS_FILE` | `${DATA_ROOT}/backup-status` | 备份状态文件 `status.json` 目录（由 `scripts/backup.sh` 写入，`web` 以 `:ro` 挂载在 `/system/` 展示） |
| `BACKUP_STALE_HOURS` / `MAINTENANCE_STALE_HOURS` / `SYSTEM_OPS_MAX_QUEUE_DEPTH` | `36` / `24` / `500` | `/system/` 最近备份过期告警阈值（小时）、周期维护心跳告警阈值（小时）及受控在线重索引/OCR 队列背压深度上限 |
| `<SERVICE>_MEM_LIMIT` / `CPUS` / `PIDS_LIMIT` | 见 `compose.yaml` | 支持按服务（`DB`/`REDIS`/`REDIS_CACHE`/`MEILI`/`WEB`/`WORKER`/`WORKER_HEAVY`/`NGINX`/`MAINTENANCE`）通过 `.env` 覆写容器内存、CPU 与进程数上限 |

> **多 Worker 共享缓存与 4 队列隔离**：`compose.yaml` 默认启动 3 个 Gunicorn `gthread` Worker（`--workers 3 --threads 4 --worker-tmp-dir /dev/shm`，`DB_ENGINE=postgres` 启用 `CONN_HEALTH_CHECKS`，默认 `DEV_SYNC_FILE_PROCESSING=0`）并显式注入 `RUNNING_UNDER_COMPOSE=1`（生产级密码哈希保护，限制 `TEAMINFO_TEST_FAST_HASHERS` 仅在 `TESTING` 或 `DEBUG` 态生效）。`redis` 服务（`--maxmemory-policy noeviction`、AOF + RDB 持久化）专用于 RQ 任务队列（`REDIS_HOST=redis`，由 `config/settings.py` 对 `REDIS_PASSWORD` 执行 URL 编码组装），而独立的 `redis-cache` 服务（`--save "" --appendonly no --maxmemory-policy allkeys-lru`）专用于 Django 共享缓存，避免缓存打满拖垮 RQ 队列；`worker` 服务依次消费 `search`、`notifications`、`default` 与 `ocr` 四个独立队列（避免重 OCR/转码阻塞搜索索引与通知推送；`--profile scaled` 可额外拉起 `worker-heavy` 专门分担 `default`/`ocr`）并设置 `stop_grace_period: 120s`。非测试态下 `CACHES["default"]` 自动使用 `redis-cache`（或派生 `/1` 库）的 `RedisCache`（配置 1s 连接/读写超时且不重试超时，保障单 PAT 限流、IP 失败限流、强制改密状态与首页分面版本缓存一致；登录限流优先基于 `AuditLog.remote_ip` 查询）。本地 `DEV_SYNC_FILE_PROCESSING=1`、端口为 `0` 的占位 `REDIS_URL` 或测试态自动回退 `LocMemCache`（本地 SQLite 模式由 `config/settings.py` 与 `LibraryConfig.ready()` 自动启用 `WAL`、`busy_timeout=15000`、`synchronous=NORMAL`、`foreign_keys=ON` 与 `IMMEDIATE` 事务），亦可通过 `CACHE_BACKEND=locmem|redis` 显式覆盖。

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

### 创建配置并核对访问地址

以下示例仅在文件不存在时复制模板。已有 `.env` 时先检查其来源和权限。

```bash
(umask 077 && test ! -e .env && cp .env.example .env)
```

1. 在受控终端用密码管理器或 `openssl rand -hex 32` 分别生成四个不同的值，填入 `DJANGO_SECRET_KEY`、`DATABASE_PASSWORD`、`REDIS_PASSWORD` 和 `MEILI_MASTER_KEY`。删除模板占位值，保持 `DJANGO_DEBUG=0`。凭据只保存在受保护的位置。
2. 先在主机上验收时，使用 `LAN_BIND_IP=127.0.0.1` 和 `DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1`。内网直连时绑定主机实际内网 IP，并把客户端访问的 IP 或域名加入允许列表，保留本机健康检查所需的地址。核对防火墙和网段。
3. 采用 HTTPS 网关时先读第 5 节，直接在 Nginx 配置证书时见第 9 节。HTTP 无传输加密，请勿在不可信网络提交密码、令牌或资料。

### 启动与检查

```bash
docker compose config -q
docker compose up -d --build --wait
docker compose ps
docker compose exec -T web python manage.py migrate --check
curl -fsS http://127.0.0.1:8080/health/ready
```

上面使用默认本机 HTTP 地址。修改过绑定地址或启用 TLS 后请换成实际地址。Web 启动时会执行迁移、配置搜索和收集静态资源。默认启动七个服务。若检查失败，先查看 `docker compose logs --tail 80 web worker`，检查密钥、目录权限、端口和数据库状态。日志可能含内部信息，请脱敏后分享。

如需出站访问，按第 1 节叠加 `compose.egress.yaml`。周期维护默认关闭，确认保留策略后按第 6 节演练并启用 `--profile maintenance`，此时共有八个服务。避免同一任务同时由宿主机与容器重复调度。

### 建立首个账号

```bash
docker compose exec web python manage.py bootstrap_admin
```

按提示两次输入管理员密码。命令创建 `admin` 和「公共资料」组。重复执行保留既有管理员密码，并会重新启用已停用的公开组。普通账号占用 `admin` 时请先处理该账号。

用刚设置的密码登录，打开「项目资料」和「使用手册」。日常管理使用 `/manage/`，底层 Django 维护入口为 `/admin/`。给成员开户和交付一次性密码见[管理员手册](../guide/06-admin-and-faq.md)。开放团队使用前，验证 HTTPS、备份、恢复和普通成员的访问范围。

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

- **健康探针与 `redis-cache` 可观测性**：`curl -fsS http://${LAN_BIND_IP:-127.0.0.1}:8080/health/`、`http://${LAN_BIND_IP:-127.0.0.1}:8080/health/ready` 与 `/nginx-health`。`/health/ready` 校验 `database`、`redis`/`rq_worker`、`meilisearch`（受 `MEILI_REQUIRED_FOR_READY` 控制）及 `media_root`（可写且剩余空间满足 `MEDIA_MIN_FREE_BYTES`），同时以**非阻塞观测项**报告 `redis_cache` 状态与内存使用率（`redis-cache` 降级不影响服务就绪状态，`status=degraded` 会同步体现在 `/system/` 与 `/metrics` `teaminfo_redis_memory_*` 指标中）。
- **Nginx 网关限流、静态缓存与耗时日志（`deploy/nginx.conf`）**：Nginx 关闭 `server_tokens`、通过 `upstream teaminfo_web`（`keepalive 32`）连接后端，通过 `$teaminfo_forwarded_proto` 安全透传外置 TLS 代理协议头并支持可选 `/etc/nginx/realip*.conf`（默认保持单跳 `X-Forwarded-For $remote_addr` 防伪造），并对 `text/csv` 与 `application/x-bibtex` 启用 gzip 压缩及为带 12 位内容哈希的静态资产设置 1 年 `immutable` 缓存；`/login/`、`/password/change/`、`/account/`、`/account/agent-skill/` 与 `/admin/` 通过 `map $request_method $limit_post_key` 仅对 `POST` 提交实施 `limit_req` 防暴力破解，完全放行 `GET`/`HEAD` 页面浏览与重定向（触发限流返带 `Retry-After: 60` 与 Strict CSP 的中文 HTML `429`）；`/api/v1/` 独立启用 `api_limit`（`120r/m`，`burst=40`）并通过 `@api_rate_limited` 返回标准化 JSON `429` 响应；访问日志采用 `teaminfo_timing` 格式记录 `rt=$request_time` 与 `urt="$upstream_response_time"`，且请求行仅记录 `$request_method $uri $server_protocol`，不记录查询字符串、Cookie 与 `Authorization` 请求头。
- **系统状态页（`/system/`）、7 类冗余存储明细、配置矩阵与受控运维触发**：管理员、`ops_admin`（系统运维员）及 `auditor`（仅只读，所有运维写操作返回 `403`）可访问 `/system/`，集中查看磁盘空间、**7 类可清理冗余存储**（失效文件记录、冗余预览文件、未关联磁盘文件、冗余原件、冗余缩略图、冗余 TIFF 分页、过期临时文件；非测试态缓存，可通过 `POST action="refresh_storage"` 刷新扫描）、`redis-cache` 状态、RQ 4 队列（`default`/`search`/`notifications`/`ocr`）与 DLQ 失败任务（支持 `dlq_retry`/`dlq_discard`）、Meilisearch 索引漂移与语义向量覆盖率/熔断器、最近备份 `status.json`（超过 `BACKUP_STALE_HOURS` 显示过期告警）、最近周期维护心跳（`system.maintenance` 审计缺失或超过 `MAINTENANCE_STALE_HOURS` 显示告警提示检查 `maintenance` 服务）、未扫描安全标签统计、分组密级名称不匹配告警，以及底部**严格脱敏的 8 模块只读配置生效总览矩阵**（OCR、ClamAV、Webhook、SMTP、OIDC/LDAP、外部元数据补全、混合语义向量检索、动态水印磁盘缓存；`WATERMARK_DISK_CACHE_DIR` 留空时默认落盘 `${DATA_ROOT}/files/_watermark_cache` 并通过按键文件锁消除并发 Range 渲染惊群）。非审计员的运维/管理员还可通过带 `confirm_ops=1` 二次确认的受控表单直接触发 `gc_storage`（支持 `preview` Dry-Run 与 `execute`）、`reindex_pdf_pages`（单次上限 200 份缺页码活跃 PDF）与 `ocr_backfill`（单次上限 200 份空文本活跃 PDF，`force_ocr=True`），后两者受队列深度上限（`SYSTEM_OPS_MAX_QUEUE_DEPTH`）与 60 秒防连点冷却保护，所有动作均记录 `system.maintenance` 审计日志。
- **数据库搜索与存储索引迁移（`0017`）**：迁移 `0017_search_and_storage_indexes`（保持 `0011` 历史迁移不变）为 `MaterialVersion.sha256` 建立 B-Tree 索引 `mv_sha256_idx`，在 PostgreSQL 上为 `PublicationMetadata.authors_search` 与 `corresponding_authors` 建立 trigram GIN 索引，并删除已由 `MaterialTextChunk` 替代的 `pg_mat_search_tsv_idx` / `pg_mv_search_tsv_idx` 索引，消除 1 MB 正文更新时的 GIN 写入放大。
- **命令行零停机重建搜索索引**：`web` 容器启动时会自动执行 `configure_search`；升级或灾难恢复后可手动全量重建（通过 `--batch-size` 控制每批文档数，默认 `50`；底层写入临时索引并通过 `/swap-indexes` 原子切换，重建期间在线检索不中断，同时覆盖纯 BibTeX 成果）：
  ```bash
  docker compose exec web python manage.py configure_search
  docker compose exec web python manage.py rebuild_search_index --batch-size 50
  ```
- **生产存量数据安全回填演练清单（升级后必做，严格先 `--dry-run` 预演再分批落库）**：升级至包含期刊分级、页码分块与 OCR 补齐功能的版本（迁移 `0029` 及以上）后，建议在确认备份已落盘的前提下按以下顺序执行幂等、限流回填（`reindex_pdf_pages` 自动跳过并保护已有高质 OCR 正文与 `extraction_meta`，不会覆写有效 OCR 文本；若库内 PDF 较多，可按需追加 `--enqueue` 交由 `worker` 异步处理）：
  ```bash
  # 1. 离线期刊/会议分级目录同步演练与落库（默认仅补全空白字段；如需合并年份裂变会议加 --merge-conferences，谨慎使用 --overwrite）
  docker compose exec -T web python manage.py sync_journal_rankings --dry-run
  docker compose exec -T web python manage.py sync_journal_rankings

  # 2. 存量 PDF 页码分块回填演练与分批限流执行
  docker compose exec -T web python manage.py reindex_pdf_pages --dry-run
  docker compose exec -T web python manage.py reindex_pdf_pages --batch-size 25 --sleep 0.2

  # 3. 存量空文本/不可用扫描 PDF 与图片 OCR 补齐演练，并零停机刷新 Meilisearch 索引
  docker compose exec -T web python manage.py ocr_backfill --dry-run
  docker compose exec -T web python manage.py ocr_backfill --limit 200
  docker compose exec -T web python manage.py rebuild_search_index --batch-size 50

  # 4. 历史文件安全标签无损回填演练与落库（--dry-run 绝不写库）
  docker compose exec -T web python manage.py backfill_security_flags --dry-run
  docker compose exec -T web python manage.py backfill_security_flags
  ```
- **内置 `maintenance` 定时维护服务（`compose.yaml` `--profile maintenance`）**：[`compose.yaml`](../../compose.yaml) 已声明按需启用的 `maintenance` 服务（`profiles: ["maintenance"]`），基于 `target: web` 以非 root 用户运行 `python manage.py run_maintenance`（默认每 `3600` 秒执行一次，可通过 `MAINTENANCE_INTERVAL_SECONDS` 调整）。服务捕获 `SIGTERM`/`SIGINT` 并设置 `stop_grace_period: 120s`，收到停止信号时立即终止后台 `sleep` 子进程并等待当前周期 `run_maintenance` 安全收尾后退出；每轮执行完毕向 `/tmp/maintenance-heartbeat` 写入当前时间戳，配合 `healthcheck`（`start_period: 120s`）校验守护循环存活与心跳新鲜度。单次运行依次执行：`run_storage_gc`（含过期 `_pending_uploads` / `_chunk_uploads` 及 `tiff_pages/`）、将过期 `ChunkedUploadSession` 标记为 `EXPIRED` 并清理暂存分片、回收超时 `UserSession` 及其 `django_session`、按配置清理旧 `AuditLog`/`Notification`/已完结分片记录、发送 `REVIEW_DUE_SOON_DAYS` 审阅截止期幂等提醒、调用 `recover_stale_processing_versions` 恢复僵死处理任务、刷新 `/system/` 孤儿存储缓存（`/metrics` 严禁抓取线程同步扫盘）并写入 `system.maintenance` 审计日志。
  - **现状与启用方式**：默认 `docker compose up -d` 不自动拉起 `maintenance`，以免在未规划时额外占用后台资源；团队核查确认后可通过 `--profile maintenance` 独立启停该周期维护服务（`/system/` 监控面板会核查最近 `system.maintenance` 心跳是否及时），或使用宿主机 `cron` / [`deploy/monitoring/systemd/`](../../deploy/monitoring/systemd/) 定时器模板（含 `teaminfo-backup.service` / `teaminfo-backup.timer`）及 [`deploy/monitoring/prometheus_alerts.yml`](../../deploy/monitoring/prometheus_alerts.yml) 告警规则：
  ```bash
  # 预览一次维护影响（不修改数据与文件）
  docker compose exec -T web python manage.py run_maintenance --dry-run --json
  # 启用 Compose 内置定时维护守护容器（同时保留既有业务容器运行）
  docker compose --profile maintenance up -d
  # 如已叠加 compose.egress.yaml 允许出站，请保持相同的 compose 文件组合启停 maintenance：
  # docker compose -f compose.yaml -f compose.egress.yaml --profile maintenance up -d
  ```
- **物理存储垃圾回收与完整性校验**：在回收站彻底清理记录后，可先预览再回收超过宽限期的未引用物理文件（覆盖 `objects/`、历史 `originals/`、`previews/`、`thumbnails/` 与 `tiff_pages/`；采用 `~Exists` 与预加载引用集合 O(1) 常量数据库查询，仅在 `unlink` 前在事务内复核引用与 `st_mtime`），并核验磁盘 SHA-256：
  ```bash
  docker compose exec web python manage.py gc_storage --dry-run --grace-hours 24
  docker compose exec web python manage.py gc_storage --grace-hours 24
  docker compose exec web python manage.py verify_storage
  ```
- **定时维护任务（`clearsessions` 与 `gc_storage`）**：建议在宿主机通过 `cron` 或 `systemd timer` 定期清理过期数据库会话与孤儿物理文件（将下方示例中的 `/opt/TeamInfo` 替换为实际部署目录）：
  ```cron
  # /etc/cron.d/teaminfo-maintenance（示例：每日凌晨清理过期会话，每周日回收 24 小时前孤儿文件）
  15 3 * * * root cd /opt/TeamInfo && docker compose exec -T web python manage.py clearsessions >/dev/null
  30 3 * * 0 root cd /opt/TeamInfo && docker compose exec -T web python manage.py gc_storage --grace-hours 24 >/var/log/teaminfo-gc.log 2>&1
  ```
  如需使用 `systemd` 定时器，可分别创建 `teaminfo-maintenance.service`（`ExecStart=/usr/bin/docker compose -f /opt/TeamInfo/compose.yaml exec -T web sh -c "python manage.py clearsessions && python manage.py gc_storage --grace-hours 24"`）与每日 `OnCalendar=03:30` 的 `teaminfo-maintenance.timer`。
- **拓扑验证、恢复演练与规模基准门禁脚本**：[`scripts/verify_topology.sh`](../../scripts/verify_topology.sh) 用于验证完整容器拓扑（临时环境变量对齐 `compose.yaml` 的 `TRUSTED_PROXY_CIDRS=127.0.0.1/32,10.250.10.0/24`，并以只读挂载 `./tests/integration:/app/tests/integration:ro` 向 `web` 容器注入集成测试），[`scripts/restore-check.sh`](../../scripts/restore-check.sh) 用于执行非破坏性恢复演练；[`scripts/benchmark_scale.py`](../../scripts/benchmark_scale.py) 支持 SQLite 与临时 PostgreSQL 引擎（`--db-engine sqlite|postgres`）、真实 UTF-8 大正文与分块造数（`--realistic-text-kb`、`--stored-files`）及 37 条核心 Web/API 路由的 SQL 查询上限校验（`--assert-sql-budget`，覆盖 `SQL_QUERY_BUDGETS`）。CI（[`.github/workflows/ci.yml`](../../.github/workflows/ci.yml)）在每次构建自动执行 `pip-audit` 依赖审计、`Validate Agent Skill, CLI, and Plugin Manifest`（校验 `SKILL.md < 500` 词、`marketplace.json`、CLI/安装器、`teaminfo_mcp.py` JSON-RPC `initialize`+`tools/list`+`resources/templates/list`+`prompts/list`+`--profile read` 禁令牌/禁硬删 Schema 与 `install.py --home` 安装/校验/卸载闭环）、真跑 `scripts/backup.sh --mode postgres` → `restore-check.sh` → `pg_restore` DR 演练，以及 `Scale SQL regression benchmark`（SQLite 与 PostgreSQL 32 KB 真实正文 `--assert-sql-budget` 门禁）。

## 7. 备份与恢复

系统不在 Web 页面内置定时备份，统一通过宿主机命令行脚本 [`scripts/backup.sh`](../../scripts/backup.sh) 与 [`scripts/restore.sh`](../../scripts/restore.sh) 执行打包与恢复（均支持 `--dry-run` 与 `--help`）：

- **归档格式、原子落盘、凭证安全与校验（`format=3` + `scripts/_archive_verify.sh`）**：
  - `backup.sh` 每次成功生成归档后，会自动以临时文件 + `mv -f` 方式原子写入 `${BACKUP_STATUS_DIR:-${DATA_ROOT_RESOLVED}/backup-status}/status.json`（包含 `ok`、`timestamp`、`mode`、`sha256`、`bytes`、`archive_name`）；若中途失败则通过 `trap` 原子回写 `"ok": false` 至 `status.json`。`web` 与 `maintenance` 容器已以 `:ro` 只读方式挂载该目录，管理员可在 `/system/` 页面实时核查最近一次备份状态。
  - `backup.sh` 默认 `--mode auto` 在未显式传入 `--env-file` 时，若检测到 `.env` 中配置了 `DB_ENGINE=postgres` 或存在运行中的 `db` 容器，将优先读取 `.env` 并执行 PostgreSQL 备份，仅在其余场景回退至 `.env.local`（显式 `--mode sqlite` / `--mode postgres` 行为不变）。
  - 使用 [`deploy/monitoring/systemd/teaminfo-backup.service`](../../deploy/monitoring/systemd/teaminfo-backup.service) 与 `teaminfo-backup.timer`（或宿主机 `cron`，例如 `0 2 * * * root cd <实际部署目录> && bash scripts/backup.sh --mode postgres --env-file <实际部署目录>/.env --output-dir <备份目录> --keep-count 14`）配置定时备份时，**请务必将单元文件或示例中的 `/srv/teaminfo/app`（含 `Documentation=`、`WorkingDirectory=`、`ExecStart=` 与 `--env-file` 参数）以及 `/srv/teaminfo/backups`、`/srv/teaminfo/data/backup-stage` 替换为实际部署目录与 `HOST_DATA_ROOT`**（`systemd` 的 `WorkingDirectory=` 需使用绝对路径），再启用定时器。
  - `backup.sh` 默认生成 **`format=3`** 归档（直接将 `files/` 流式写入最终 `.tar.gz`，彻底消除 `/tmp` 2× 爆盘，同时保留 `--format 2` 可选兼容），自动排除 `_chunk_uploads/`、`_pending_uploads/` 与 `.gc_storage.lock`，`--exclude-previews` 时同步排除 `previews/`、`thumbnails/` 与 `tiff_pages/`；优雅容忍在线写入的 GNU tar exit 1（仅限 `file changed as we read it`）；采用安全键值解析替代直接 `source .env`，支持 `--stage-dir`、`--pg-direct`（当指定 `--pg-direct` 或设置 `DATABASE_HOST` 且非 Compose 场景时直接使用本机 `pg_dump -Fc`）、`--encrypt age|gpg`（配合 `--encrypt-recipient`）以及 `--keep-count N`。
  - 归档压缩包与 `.sha256` 伴生校验文件均先写入目标目录临时文件（`TMP_ARCHIVE` / `TMP_SHA256` `*.tmp`），校验完成后通过 `mv -f` 原子切换到位，并在 `EXIT` 清理陷阱中自动清除中途失败遗留的临时文件。
  - SQLite 备份与恢复均通过 `sqlite_quote_dot_arg` 对路径参数（含单引号如 `lab's src`、双引号及反斜杠）进行安全转义，同时严格保留 `.timeout 15000` 与 `PRAGMA integrity_check;` 校验。
  - PostgreSQL Compose 模式备份与恢复通过命令级作用域环境变量 `PGPASSWORD="$DATABASE_PASSWORD" docker compose ... exec -T -e PGPASSWORD ...` 透传密码（不在父 Shell 中 `export PGPASSWORD`，也不在命令行参数传 `-e PGPASSWORD="$DATABASE_PASSWORD"`，避免通过进程命令行 `ps` 泄露）。
  - `restore.sh` 与 `restore-check.sh` 共享 [`scripts/_archive_verify.sh`](../../scripts/_archive_verify.sh)，同时完整兼容 `format=1`（`files.tar.gz`）、`format=2`（`files.tar`）与 `format=3`（直接 `files/`），在解压前强制通过 `tar -tv[z]f` 拦截符号链接、硬链接、设备节点、FIFO、`..` 与反斜杠路径，并验证 `SHA256SUMS` 完整覆盖 `metadata.txt`、数据库载荷及媒体归档；`restore.sh` 支持 `--decrypt auto|age|gpg|none`、`--identity`、`--stage-dir`（默认复用目标 `files/` 父目录避免跨分区 `/tmp` 爆盘）与 `--reindex`，正式恢复时同步停用 `web`/`worker`/`maintenance`/`nginx`、在 Postgres 恢复前自动留存 pre-restore dump、清理陈旧 Redis 队列/缓存、解包媒体归档强制附加 `--no-same-owner --no-same-permissions`，并在替换现有 `files/` 目录前移至 `.pre-restore-*`（由 `EXIT` 陷阱追踪 `PRE_RESTORE_MEDIA` 自动回滚）。

### 第一步，按数据库类型创建备份

在受保护的目录中运行，确保有空间容纳归档和演练副本。默认保留历史备份。确定保留策略后才设置 `--keep-count N`，该选项会删除超出数量的旧归档。

**PostgreSQL / Compose** 使用 `pg_dump -Fc` 并打包附件。直连数据库时核对连接参数，按需加 `--pg-direct`。

```bash
bash scripts/backup.sh --mode postgres --env-file .env --output-dir ./backups
```

**本地 SQLite** 需要安装 `sqlite3`。脚本在开启 WAL 时也会创建一致快照并检查完整性。

```bash
bash scripts/backup.sh --mode sqlite --env-file .env.local --output-dir ./backups
```

### 第二步，核验归档与恢复条件

复制输出中 `Backup created` 后的完整路径。以下示例使用 PostgreSQL。SQLite 用户将前两行改为 `mode=sqlite` 和 `config=.env.local`。归档与配置必须对应同一套部署。

```bash
mode=postgres
config=.env
read -r -p '输入要核验的归档路径 ' archive
(
  set -e
  test -s "$archive"
  bash scripts/restore-check.sh --mode "$mode" --archive "$archive" --env-file "$config"
  bash scripts/restore.sh --mode "$mode" --archive "$archive" --env-file "$config" --dry-run
)
```

两条校验命令都应成功退出。预演检查归档和载荷，实际可恢复性还要在隔离的空实例验证。使用独立的数据库、配置和数据根目录，避免连接生产服务。核对关键表的记录数、版本、文件摘要和可读性。

### 第三步，仅在确需替换目标数据时正式恢复

**正式恢复会覆盖目标数据库和文件。** 先停写，另存现状和备份后的增量，核对目标主机、数据库名、数据目录、归档路径和上一步结果。确认可以中断服务后，在已核对的 `restore.sh` 命令中把 `--dry-run` 改成 `--yes`。PostgreSQL 的 Compose 部署可再加 `--reindex` 重建搜索索引。确认数据库、附件、队列、索引和服务健康后再开放访问。

数据库和 `files/` 共同构成完整资料。Redis 的临时队列与可重建的 Meilisearch 索引不在归档内。密钥和环境配置应另行安全保管，确保恢复后仍能解密已有数据。

## 8. 科研协作版本升级

### 检索与工作台更新

统计缓存键已分版，区分账号、管理员、超级用户和受限职责。切换时需替换所有旧进程，避免旧进程继续读取旧缓存。无需清空 Redis。验证时在隔离副本先以管理员预热统计，再撤销管理权限并重新请求，核对私有项目已不再计入。旧版缺少这项保护，回退时请先限制统计入口，保留权限修复。

从 `aebaaa3` 升级本次变更无需新增数据库迁移、重建全文索引或更换 API。按第 7 节备份并在隔离副本核对恢复结果。先核对迁移计划与系统检查，用同一发布包生成静态清单，将新旧哈希文件并存至切换完成。重启 Web、Worker 与维护进程，检查段落第二页、返回标题、批次自动及手动刷新和统计权限。确认代理按 JavaScript 类型发送 `.mjs`，访问日志不记录查询字符串。

64 位 SQLite 文件库每个连接请求最多 1 GiB 只读页映射，按访问使用物理页，实际大小受文件和 SQLite 构建上限约束。内存库和 32 位环境不设映射。它不改变文件格式。回退时切回配套的应用与静态资源并重启连接，保留用户新增资料与版本。旧代码会重新出现回退检索分页缺陷，回退期间请核对段落总数与版本。不要为回退界面而恢复旧数据库。

可选 PostgreSQL 加速仍默认关闭。安装前要为段落表重写、排他锁和 WAL 预留维护窗口。回退时先关闭开关并重启所有相关进程，确认 `passage_rank_vector status` 显示 `enabled=False`，再按下文移除。恢复后先检查列定义和状态，再决定是否开关。

1. 备份数据库和文件，先在隔离副本检查 `python manage.py migrate --plan`。迁移 0030 建立科研协作记录，0031 增加必交规则、登录偏好、书目例外与订阅命中。默认登录资料检索，既有筛选不自动订阅。
2. 在使用新代码的应用环境执行 `python manage.py migrate --noinput` 和 `python manage.py collectstatic --noinput`，按部署方式重启 Web、工作进程和维护服务。检查 `python manage.py check --deploy`，核对静态资源与上传存储挂载。
3. 按第 6 节启用周期维护。用 `python manage.py run_maintenance --dry-run --json` 检查配置，演练不会发通知或推进订阅时间。正式运行的 `subscription_alerts_created` 为新建通知数。每天或每周为最小投递间隔，实际投递取决于维护调度。单条异常保持到期以便重试。科研和订阅通知仅进站内收件箱。
4. 验收时用两组账号检查交付导出、撤权、旧批注复审、接收确认和订阅打开。大于 8 MiB 的 ZIP 可落到临时盘，注意容量与请求超时。生产回退前保留新增科研数据，逆迁移会删除相应表及字段，应优先恢复成套副本并核对附件。

## 9. 协作任务与直接 HTTPS

### 数据库与应用

已应用 `0035_delivery_candidate` 的站点可以先检查 `python manage.py migrate --plan`。若没有待执行项，按正常流程发布同一版本的 Web、Worker、维护服务和静态资源即可。站内手册随镜像发布，验收时打开 `/guide/` 搜索「回收站」，检查能否直接进入恢复步骤。较早版本按下文逐项核对迁移和回退限制。

先备份并完成归档检查。在隔离副本运行迁移计划，确认迁移窗口内暂停写入。0032 添加组会任务和订阅进度字段。默认不重写段落表。可选加速仅适用于 PostgreSQL，在维护窗口执行 `python manage.py passage_rank_vector install`，运行 `python manage.py passage_rank_vector status` 确认 installed=True，再设置 `PASSAGE_RANK_VECTOR=1` 并重启所有应用服务。恢复副本后也要核对列是否存在。先关掉该设置并重启所有服务，再用 `python manage.py passage_rank_vector remove` 移除加速列。PostgreSQL 添加列会重写段落表并获取排他锁，需按实际库规模预留表重写、索引和 WAL 空间。升级前先在相近规模副本测量，不要在高峰时直接执行。先迁移，再发布新版 Web、Worker、维护服务和静态资源。回退应用先使用旧镜像，保留新表和字段；移除生成列不会立即释放全部空间。已写入的组会任务在回退 0032 时会被删除。运行维护服务可按第 6 节启用 maintenance 配置。

### 升级到项目计划

迁移 `0033_project_planning` 依赖 0032，创建项目任务、前置关系、里程碑和年度目标表。旧组会任务保留原导读关联，不自动复制。项目负责人可以在升级后按需创建计划。

1. 在备份副本执行 `python manage.py migrate --plan` 核对待执行迁移。按上述维护流程完成备份、暂停写入，使用新版本执行 `python manage.py migrate --noinput`，用 `python manage.py showmigrations library` 确认 0033 已应用。
2. 执行 `python manage.py collectstatic --noinput`，发布同一版本的应用和静态资源。项目计划与周月报不需要新增计划任务。
3. 用负责人账号进入项目总览，验证创建里程碑、分配任务、更新目标和导出报告。用成员账号核对任务通知和状态更新，使用仅能访问公开资料的账号确认无法查看内部计划。
4. 如需应用回退，保留 0033 的新表并恢复上一版本应用与静态资源。直接逆迁移会删除全部新计划、依赖和目标数据。需要恢复数据库时，先保全升级后新增记录，再按备份恢复流程操作。

### 升级到交付补交与责任核查

迁移 `0034_delivery_follow_up` 依赖 0033。它为核对记录增加 `gap` 字段，并用 `DeliveryFollowUp` 关联一条缺项记录、一个项目任务及其创建人。已有核对记录的标记默认为假。迁移不创建任务，不指派审阅人，也不修改截止日期。

1. 按第 7 节备份数据库和附件。在隔离副本执行 `python manage.py migrate --plan`，核对历史核对记录和项目任务数量。暂停写入后用新版本执行 `python manage.py migrate --noinput`，以 `python manage.py showmigrations library` 确认 0034 已应用。
2. 执行 `python manage.py collectstatic --noinput`，更新 Web、工作进程、维护服务和静态资源。检查 `python manage.py check --deploy`。使用隔离测试项目验证预览无写入、审阅指派与日程导出、离组改派、登记缺项、创建任务、完成后人工复核。确认迁移前已有的核对历史仍可查。
3. 若尚未登记缺项，可以保留新增结构回退应用和静态资源。数据库为旧版写入提供了默认值。**已登记缺项后不要直接切换到旧应用**，旧代码无法区分缺项与通过的核对，逆迁移还会丢失标记和任务关联。暂停写入，保全升级后新增数据，优先修复新版。需要恢复时按第 7 节恢复配套副本，另行核对并处理增量数据。

### 升级到补交候选版本

`0035_delivery_candidate` 依赖 0034。它新建候选表，允许旧任务没有候选，原核对记录、任务和附件无需回填。清单返回和交接导航不增加表或配置项。

1. 按第 7 节备份并在隔离副本验证恢复。用新代码执行 `python manage.py migrate --plan`，记录原任务和核对记录数量。暂停写入后执行 `python manage.py migrate --noinput`，用 `python manage.py showmigrations library` 确认 0035 已应用。先建表再接受新版请求。
2. 执行 `python manage.py collectstatic --noinput`，同步更新应用、工作进程及静态资源，完成 `python manage.py check --deploy --fail-level WARNING`。复核原记录数量。在测试项目完成一项带候选的补交，检查复核前正式清单仍为缺项、手动复核后才有证据。再测试清单取消和交接返回。
3. 需要回退时先暂停写入，保留候选表，应用和静态文件一并退回支持 0034 的版本。旧代码不显示候选，回退期间避免删除关联任务、版本或人员。**逆迁移会删除全部补交候选历史**。如需恢复数据库，先保全新增记录及附件并按第 7 节恢复配套副本。已有缺项记录时继续遵守上节关于 0034 的限制。

### 可选的 Nginx 直接 TLS

已有 TLS 网关的环境继续使用第 5 节中的代理配置。没有网关的独立部署可使用 Docker Compose 2.24.4 或更新版本合并 [compose.https.yaml](../../compose.https.yaml)。默认 compose.yaml 仍提供原 HTTP 入口。切换前确保 443 可用、DNS 正确，客户端信任证书链；使用签发给实际域名的证书。不要将证书私钥放入仓库、构建目录或静态文件。将 fullchain.pem 和 privkey.pem 放到专用的外部目录中，挂载目录要能独立读取文件，不能包含指向挂载范围之外的符号链接。

在部署环境设置下列变量，替换示例域名、路径与监听地址。

```dotenv
TLS_HOST=docs.lab.example
TLS_CERT_DIR=/srv/teaminfo/tls
LAN_BIND_IP=127.0.0.1
```

```bash
docker compose -f compose.yaml -f compose.https.yaml config -q
docker compose -f compose.yaml -f compose.https.yaml --profile maintenance up -d --build --wait
docker compose -f compose.yaml -f compose.https.yaml exec -T web python manage.py check --deploy --fail-level WARNING
docker compose -f compose.yaml -f compose.https.yaml exec -T nginx nginx -t
curl --fail https://docs.lab.example/health/
```

只发布 HTTPS 443，内部 80 供健康检查使用，不额外发布 8080。客户端直接使用 HTTPS 地址。初次验证可在环境中将 SECURE_HSTS_SECONDS 设为短周期，验证后按组织策略提高。启用 HSTS 后请保留有效 HTTPS 入口。后续更新都要指定两个 Compose 文件，可将 COMPOSE_FILE 设为 compose.yaml:compose.https.yaml。轮换证书后先检查 nginx -t，确认无误再执行 nginx -s reload。
