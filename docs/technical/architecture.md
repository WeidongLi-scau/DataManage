# 系统架构说明

DataManage（TeamInfo）是面向课题组内网的服务端渲染（SSR）Django 5.2 LTS 单体应用，提供分级项目目录、内容寻址去重存储、多格式安全预览、中文全文检索、学术成果协同、站内使用手册以及面向 AI Agent 的分层规范接口。

## 1. 运行拓扑

### 生产拓扑（Docker Compose）

编排定义见 [`compose.yaml`](../../compose.yaml) 与 [`deploy/nginx.conf`](../../deploy/nginx.conf)：

```text
课题组内网浏览器 / AI Agent（或前置 HTTPS 反向代理）
   │ HTTP :8080（绑定至 LAN_BIND_IP，默认 127.0.0.1）
   ▼
Nginx 1.28-alpine（连接 edge 与 backend 网络，worker UID 101）
   ├── /static/         ──► static_data 卷（ManifestStaticFilesStorage，gzip，7 天缓存）
   ├── /internal-files/ ──► internal X-Accel-Redirect media_data 卷（RFC 9110 Range、CSP/nosniff）
   └── /*               ──► gunicorn web:8000（3 workers，180s 超时，认证路由 POST 限流）
                              ├── PostgreSQL 18-alpine（backend 内部网络）
                              ├── Meilisearch v1.56.2  （backend 内部网络）
                              ├── Redis 7.4-alpine     （backend 内部网络，RQ + 共享缓存）
                              └── 共享文件卷（HOST_DATA_ROOT/files -> /app/data/files）
                                      ▲
worker（manage.py rqworker default，非 root 用户 appuser UID 10001）
   └── LibreOffice Writer/Impress/Calc（隔离临时配置目录）+ pypdf + python-docx + Pillow + nh3
```

- `backend` 网络设置为 `internal: true`，PostgreSQL、Redis 与 Meilisearch 均不向宿主机暴露端口。
- `web` 与 `worker` 均以非 root 用户 `appuser`（UID `10001`）运行；多用户宿主机上 `HOST_DATA_ROOT/files` 仅向 UID `10001`（`rwX`）与 Nginx UID `101`（`rX`）开放访问（详见 [`deployment.md`](deployment.md)）。

### 本地开发拓扑

入口见 [`run-local.sh`](../../run-local.sh) 与 [`.env.local.example`](../../.env.local.example)：

- 默认使用 SQLite（`SQLITE_PATH`）、进程内同步文件处理（`DEV_SYNC_FILE_PROCESSING=1`）和数据库回退检索（`MEILI_ENABLED=0`），仅需 Python 3.13 虚拟环境即可运行；如需本地预览 Office 转 PDF，额外安装系统 `libreoffice` 即可。

## 2. 代码目录与模块职责

- `config/`
  - `settings.py`：环境变量驱动的数据库（SQLite / PostgreSQL）、缓存（非测试态、配置有效非 0 端口 `REDIS_URL` 且非同步开发模式或显式 `CACHE_BACKEND=redis` 时启用 `RedisCache`，否则回退 `LocMemCache`）、存储路径、HTTPS 与代理安全、上传/预览阈值、Agent API 配置、Meilisearch、RQ 与日志配置。
  - `urls.py`：挂载 Django Admin（`/admin/`）、Agent REST API（`/api/v1/` → `library.api.urls`）及主应用路由（`/` → `library.urls`）。
- `library/`
  - `models.py`：20 个核心领域模型（`ArchiveGroup`、`MaterialCategory`、`Journal`、`MaterialCollection`、`UploadBatch`、`StoredFile`、`Folder`、`Material`、`MaterialVersion`、`MaterialTextChunk`、`UploadBatchItem`、`PublicationMetadata`、`UserAccountState`、`AuditLog`、`StarredMaterial`、`RecentMaterialAccess`、`SavedFilter`、`MaterialAnnotation`、`MaterialRelation`、`PersonalAccessToken`），对应增量迁移 `0001`–`0016`。其中 `Material.extra_metadata` 支持 7 类科研档案扩展属性，`PublicationMetadata` 维护规范化作者检索字段（`authors_search`）、署名角色（`author_role`）与通讯作者（`corresponding_authors`）以支持跨格式作者检索与期刊缩写联查，`PersonalAccessToken.allowed_groups` 支持令牌分组收窄，`MaterialTextChunk` 按 1600 字符重叠切分正文并在 PostgreSQL 中建立 `to_tsvector('simple', search_tokens)` CJK 二元组与 ASCII 词元 GIN 索引。
  - `api/`：版本化 Agent REST API（`/api/v1/`）
    - `auth.py`：Bearer PAT 解析（`ti_pat_<8hex>_<secret>`）、URL 令牌与 Session 回退拦截、`AGENT_API_ALLOWED_CIDRS` 网段校验、单令牌限流（`429 + Retry-After`）与统一 JSON 错误信封。
    - `serializers.py`：能力自发现、`/me/`、资料、目录、版本、批注、关联、已存筛选与成果序列化器。
    - `views_discovery.py`：`GET /api/v1/capabilities/`、`GET /api/v1/me/`、`GET /api/v1/openapi.json`。
    - `views_read.py`：检索、详情、全文字符切片、流式下载、目录树、工作台、已存筛选与成果引文导出。
    - `views_write.py`：哈希查重、上传（`dry_run`）、版本替换与更新（强制 `expected_updated_at` 409 乐观锁）、原子批量整理（`batch-organize`）、目录管理、星标/已存筛选/批注/关联/BibTeX 导入，以及仅软删除与恢复（零永久清理端点）。
    - `openapi.py` 与 `urls.py`：OpenAPI 3.1 契约生成器，与全部 28 条路由（37 个 HTTP 操作）保持测试同步。
  - `permissions.py`：`ArchiveGroup` 授权谓词（`accessible_groups`、`accessible_materials`、`can_manage_material`、`manageable_groups`、`accessible_collections`、`token_allowed_group_id_set`）与 Web/导出可见标签过滤辅助（配合 `library_extras` `render_context` 缓存实现零 N+1 过滤）；对携带 `allowed_groups` 的 PAT 在管理员短路前优先实施交集收敛。
  - `forms.py`：认证、上传、元数据、改密（含默认勾选的既有 PAT 吊销选项）、令牌创建（支持可选分组收窄）、BibTeX 导入及管理中心表单，内置主键边界校验。
  - `middleware.py` 与 `context_processors.py`：`StrictCSPMiddleware`（请求级 nonce、安全响应头）、`AgentAPIMiddleware`（统一 `/api/v1/` 错误格式与安全头）、`PasswordChangeRequiredMiddleware`（豁免 `/api/v1/`）及 `account_flags` 上下文处理器。
  - `views/`：按业务领域拆分的 Web 视图包（经 `library/views/__init__.py` 统一导出）：
    - `auth.py`：登录限流、可信代理 IP 解析、强制改密、个人设置与 PAT 管理（`/account/`）、Agent 与 Skill 引导及离线包下载（`/account/agent-skill/`）。
    - `search.py`：首页 `/` 检索、筛选、排序与已存筛选——采用两步轻量分页水合、模型信号同步失效的 30s 筛选分面缓存、Meilisearch 分页下推（仅取文档 ID）、PostgreSQL `MaterialTextChunk` 亚毫秒正文摘录定位与 XSS 安全高亮。
    - `workspace.py`：星标切换（支持 JS 与无 JS `formaction` 回跳）、`/workspace/starred/`、`/workspace/recent/` 与 `/filters/saved/`。
    - `uploads.py`：统一文件/整文件夹分片上传（`/upload/`）、批次详情与失败重试（`/batches/<id>/`）、个人上传历史（`/my/uploads/`）与批量 BibTeX 导入（`/publications/import-bib/`）。
    - `materials.py`：资料详情（预览与全文切换、三种引文、批注、双向关联与 JS 按需关联候选）、带乐观锁的编辑/版本替换、重试处理、软删除撤销及分页回收站（`/recycle-bin/`）。
    - `files.py`：授权下载与多格式在线预览（`Range`、`ETag`/`304`、`X-Accel-Redirect` 及无效 `Range` 416 前置校验）。
    - `directories.py`：项目目录树、目录增改移删（含乐观锁）、跨项目权限确认移动、目录 ZIP 下载及按批次恢复。
    - `workflows.py`：项目空间列表、历史版本恢复、批量资料操作、成果目录及 XLSX/CSV/BibTeX 导出。
    - `management.py`：自有 `/manage/` 管理中心（成员按角色/状态筛选与强制吊销 PAT、项目组与负责人维护、专题合集、分类、期刊与 `/manage/audit/` 审计日志中心）。
    - `system.py`：`/health/` 健康探针、`/system/` 运行诊断、超时任务恢复与全量重建索引。
    - `guide.py`：登录受保护的站内使用手册门户（`/guide/`、`/guide/<slug>/`），支持全册关键词检索、章节路线图与上下文操作直达。
    - `_helpers.py`：公共审计辅助、权限装饰器与带队列背压（`RQ_MAX_QUEUE_DEPTH`）和超时控制的任务入队封装。
  - `services/`：领域服务模块（`uploads.py`、`preview.py`、`metadata_schemas.py`、`storage_governance.py`、`audit.py`、`skill_bundle.py`、`guide.py`、`folders.py`、`exports.py`、`bibliography.py`、`search.py`、`tasks.py`、`validation.py`）。其中 `metadata_schemas.py` 维护 7 类科研档案扩展属性白名单与 `effective_years` 提取；`preview.py` 与 `tasks.py` 覆盖 `.m`/`.bib` 代码预览（UTF-8 / GB18030 自适应）、新旧版 Office（`.doc/.xls/.ppt/.docm`）预览抽取与零解压 `.zip` Central Directory 目录树预览；`guide.py` 负责 `docs/guide/` 的缓存渲染、`nh3` 白名单清洗、语义提示框、代码块复制栏、小节锚点与全册检索。
  - `management/commands/`：`bootstrap_admin`、`configure_search`、`rebuild_search_index`、`gc_storage`、`verify_storage`。
  - `search.py` 与 `tasks.py`：向后兼容的薄导入垫片，保留既有的 RQ `library.tasks.*` 队列路径。
  - `static/library/` 与 `templates/`：原生 CSS（`@layer` 与分页面样式表）、零依赖模块化 JS（含 `guide.js`）与零内联脚本/样式的 Django 模板（详见 [`DESIGN.md`](../../DESIGN.md)）。
  - `tests/`：Django 单元与回归测试套件（详见 [`CONTRIBUTING.md`](../../CONTRIBUTING.md)）。
- `skills/teaminfo-library/`：跨平台 Agent Skill 单一事实源（`SKILL.md`、`references/*.md`、`scripts/teaminfo_cli.py` 与跨平台安装脚本 `scripts/install.{py,sh,ps1}`）。
- `.claude-plugin/marketplace.json`：Claude Code 插件市场清单，直接指向 `./skills/teaminfo-library`。
- `docs/guide/`：7 篇中文课题组使用手册（经 `.dockerignore` 例外规则随镜像打包，驱动站内 `/guide/`）。
- `scripts/`：宿主机运维脚本（`backup.sh`、`restore.sh`、`restore-check.sh`、`verify_topology.sh`、`benchmark_scale.py`）。
- `tests/`：黑盒 Playwright + 自托管 `axe-core` E2E 套件（`tests/e2e/`）与容器拓扑集成测试（`tests/integration/`）。

## 3. 核心领域与存储不变量

### 权限边界与 404 隐匿

- **`ArchiveGroup` 是唯一授权边界**：成员可见资料的条件为所属项目组 `is_active=True`、用户 `is_active=True`，且用户位于 `members` / `managers` 或该组 `is_public=True`；`managers` 隐式拥有所属分组访问与组内管理权限，无需重复加入 `members`。公共分组（`is_public=True`）允许编辑名称与简介，成员范围与启用状态受保护。
- **`MaterialCollection` 不扩展访问权限**：专题合集仅用于跨目录横向聚合，所有查询始终与 `accessible_materials(user)` 取交集。
- **跨组标签与导出过滤一致**：多组共享资料与跨组专题合集在所有 Web 页面、首页筛选参数校验及 CSV/XLSX 导出中，统一按当前用户可见范围过滤标签并拒绝未授权分组推断。
- **负责人管理边界与回收站恢复**：非上传者负责人仅在资料所属全部启用分组均由其负责（且非空）时方可编辑、移动、软删除或从回收站恢复；跨未负责分组的条目由系统管理员处理；彻底粉碎（`purge`）仅限 `staff` / `superuser`。
- **统一 404 隐匿与同级保护**：未授权的资料、目录、上传批次、`/manage/`、`/system/` 与 `/api/v1/` 资源均返回 `404`；普通 `is_staff` 管理员不可编辑、停用、重置密码或吊销其他同级 `is_staff` 与 `superuser` 账号的 PAT（仅允许自助维护本人信息）。
- **结构化审计与公开二次确认**：管理与写入操作均记录脱敏后的 `before` / `after` / `changed_fields` 差异；将私有资料加入公共组或存在私有组的成员上传/导入至公共组时，Web 与 `/api/v1/` 均强制要求显式二次确认（`confirm_public`）。

### 内容寻址去重与存储治理

在 `DATA_ROOT/files`（`MEDIA_ROOT`）目录下：

- `objects/<sha256[:2]>/<sha256>`：由 `StoredFile` 跟踪的内容寻址二进制对象。删除或软删除资料不会删除仍被任何 `MaterialVersion`（含回收站内版本）引用的物理对象；彻底清理后由运维通过 `manage.py gc_storage` 按宽限期回收未引用对象，并通过 `manage.py verify_storage` 校验磁盘 SHA-256 完整性。
- `previews/<material_id>/<version_number>/<uuid>.pdf`：Office 文档经 LibreOffice 转换生成的 PDF 预览缓存。

### 并发加锁顺序

数据库事务统一遵循规范的 `select_for_update()` 加锁顺序以避免死锁：

`ArchiveGroup` → `Folder`（祖先目录优先于子目录）→ `Material` → `MaterialVersion`

`Folder` 通过部分唯一约束保障同一项目组下同级活跃目录名不重复（大小写不敏感）。

## 4. 关键路由与可观测性端点

- **系统管理中心**：`/manage/`（含成员、项目组、专题合集、分类、期刊与 `/manage/audit/` 审计日志中心）；`/admin/` 仅作底层维护入口。
- **业务路由**：`/`、`/workspace/starred/`、`/workspace/recent/`、`/filters/saved/`、`/login/`、`/logout/`、`/password/change/`、`/account/`、`/account/agent-skill/`（及离线包与 `SHA256SUMS`）、`/guide/`、`/guide/<slug>/`、`/upload/`、`/batches/<id>/`、`/my/uploads/`、`/projects/`、`/projects/<id>/files/`、`/publications/`、`/publications/import-bib/`、`/recycle-bin/`。
- **Agent REST API**：`/api/v1/*`（无状态 Bearer PAT 鉴权，详见第 6 节）。
- **健康检查与系统诊断**：`GET /health/`（免登录探测数据库连通性，正常 `200` / 异常 `503`）；`GET /system/`（管理员可见，展示磁盘容量、去重体积、队列状态、Meilisearch 索引漂移并提供超时恢复与重建索引操作）。

## 5. 性能与容量基线

- **查询预算与索引分批**：首页通过两步轻量分页水合、30s 信号失效分面缓存与 `MaterialTextChunk` GIN 索引控制在 `12`–`15` 次查询内完成；后台列表、回收站与审计中心全部实施服务端检索分页；Meilisearch 批量写入受条数（`50`）与序列化字节预算（`MEILI_MAX_BATCH_BYTES = 20 MiB`）双重约束，避免大文档触发 `413`。
- **流式打包与导出实测**：500 文件（约 500 MiB）目录流式 ZIP 耗时约 `2.5–3.6s`（峰值 RSS `~77–79 MiB`）；2,000 条成果导出约 `1.6–2.2s`（XLSX）与 `0.6s`（CSV）。
- **关键上限**：单文件 `100 MB`、单批次 `1 GB` / `500` 文件、前端分片阈值 `50` 文件 / `200 MB`、文本预览 `2 MB`、CSV 预览 `500` 行 / `100` 列、ZIP 目录树预览 `500` 条目（后台说明文件索引上限 `128 KiB` / 压缩比 `<= 100`）、预览限流 `120` 次 / `60s`、Meilisearch 最大命中 `50,000`、上传路径最长 `2048` 字符且最多嵌套 `20` 层、批量资料 ZIP 上限 `200` 条 / `1 GB`、目录 ZIP 上限 `2,000` 条 / `1 GB`、批量目录选择上限 `100` 个、Nginx `client_max_body_size 1050m`。

## 6. AI Agent 分层接入架构

为避免 AI Agent 爬取 HTML 页面、复用浏览器 Cookie 或绕过权限与乐观锁边界，系统采用三层解耦架构：

```text
跨平台 Skill 分发层（skills/teaminfo-library/）
├── 渠道 1：npx skills add ... -> ~/.agents/skills/teaminfo-library/
├── 渠道 2：/account/agent-skill/bundle.{tar.gz,zip} + SHA256SUMS + install.{py,sh,ps1}
└── 渠道 3：.claude-plugin/marketplace.json（及可选薄 MCP Stdio 适配层）
      │ 通过 python3 显式调用
      ▼
本地命令行层（skills/teaminfo-library/scripts/teaminfo_cli.py，纯 Python 3.9+ 标准库）
├── 凭证优先级：TEAMINFO_URL / TEAMINFO_TOKEN > ~/.config/teaminfo/config.json（0600）
├── 安全护栏：禁止命令行 --token、上传前 SHA-256 查重、写前 dry-run、正文切片 <= 50,000
└── 稳定退出码：0 成功、2 参数/兼容错误、3 认证/权限不足、4 不存在、5 冲突、6 网络/限流
      │ Authorization: Bearer ti_pat_<prefix>_<secret>
      ▼
服务端接口层（/api/v1/*，library/api/）
├── 鉴权：PersonalAccessToken SHA-256 哈希、read/write/delete 权限域与可选 allowed_groups 分组收窄
├── 边界：禁止 ?token= 与 Session 回退、可选 AGENT_API_ALLOWED_CIDRS、单令牌 429 限流
├── 领域：ArchiveGroup 404 隐匿、expected_updated_at 409 乐观锁、仅软删除（无永久清理）
└── 审计：AuditLog（记录 source="agent_api"、token_prefix 与客户端 IP）
```

### 6.1 PAT 安全模型与接口不变量

- **令牌格式与生命周期**：采用 `ti_pat_<8位十六进制前缀>_<32+位随机密钥>`；数据库仅存 `prefix` 与 SHA-256 `token_hash`（常量时间比对），明文仅在创建时展示一次（`Cache-Control: private, no-store`）。管理员重置密码强制吊销名下全部有效 PAT；成员自行改密默认勾选吊销既有 PAT。
- **权限域与分组收窄**：支持 `read`（默认）、`write`、`delete` 三级权限域及可选 `allowed_groups` 分组收窄（留空兼容账号全部分组，非空则对含管理员在内的所有端点严格取有效交集，分组停用时 fail-closed）。缺少令牌权限域返回 `403 SCOPE_INSUFFICIENT`，缺少对象/分组角色或超出 `allowed_groups` 返回 `403 PERMISSION_DENIED`。
- **统一 JSON 错误信封**：所有错误统一返回 `{"error": {"code", "message", "details"}}` 并附带 `Cache-Control: private, no-store` 与 `X-Content-Type-Options: nosniff`，核心错误码包括 `AUTH_INVALID`（401）、`SCOPE_INSUFFICIENT`（403）、`PERMISSION_DENIED`（403）、`NOT_FOUND`（404）、`VALIDATION_ERROR`（400）、`CONFLICT_OPTIMISTIC_LOCK`（409，附 `details.latest`）、`HASH_DUPLICATE`（409）、`PAYLOAD_TOO_LARGE`（413）与 `RATE_LIMITED`（429）。
- **乐观锁与软删除红线**：资料更新、版本替换、目录编辑与 `batch-organize` 均强制校验 `expected_updated_at`；删除端点仅移入回收站并配套 `/restore/` 撤回，`/api/v1/` 永不暴露永久清理接口（`hard_purge_exposed: false`）。

### 6.2 `/api/v1/` 端点清单（28 条路由，37 个操作）

| 分类 | 路由 | 方法 | 权限域 | 用途 |
| :--- | :--- | :--- | :--- | :--- |
| 自发现 | `/api/v1/capabilities/` | `GET` | `read` | 服务端与 Skill 版本、上限、支持格式与特性开关 |
| 自发现 | `/api/v1/me/` | `GET` | `read` | 当前用户、令牌状态（含 `is_group_scoped` / `allowed_group_ids`）、可见项目组（含 `role` / `can_create` / `can_manage_folders`）/合集/分类/期刊摘要 |
| 自发现 | `/api/v1/openapi.json` | `GET` | `read` | 与 `library/api/urls.py` 同步的 OpenAPI 3.1 契约 |
| 资料读取 | `/api/v1/materials/` | `GET` | `read` | Meilisearch/DB 回退检索、多维筛选、`recursive`、`starred` 与 `fields` 裁剪 |
| 资料读取 | `/api/v1/materials/<id>/` | `GET` | `read` | 元数据、`version_token`、版本列表、三种引用、批注与权限过滤后的关联 |
| 资料读取 | `/api/v1/materials/<id>/text/` | `GET` | `read` | 已提取正文分页切片（`offset >= 0`、`limit <= AGENT_API_MAX_TEXT_SLICE`） |
| 资料读取 | `/api/v1/materials/<id>/download/` | `GET` | `read` | 当前版本二进制流下载（`Range`、`ETag`、`X-Accel-Redirect`、审计落盘） |
| 资料读取 | `/api/v1/materials/<id>/versions/<vid>/download/` | `GET` | `read` | 指定历史版本二进制流下载 |
| 资料写入 | `/api/v1/materials/check-hash/` | `POST` | `write` | 可见范围内的 SHA-256 批量查重 |
| 资料写入 | `/api/v1/materials/upload/` | `POST` | `write` | Multipart 单文件/小批量上传，支持 `dry_run` 与重复检测 |
| 资料写入 | `/api/v1/materials/<id>/` | `PATCH` | `write` | 元数据增量更新（强制 `expected_updated_at`） |
| 资料写入 | `/api/v1/materials/<id>/replace/` | `POST` | `write` | 上传新版本文件（强制 `expected_updated_at`） |
| 资料写入 | `/api/v1/materials/batch-organize/` | `POST` | `write` | 原子批量移动/增删标签/改分类合集（支持 `dry_run` 与逐条乐观锁） |
| 协同与知识 | `/api/v1/materials/<id>/star/` | `POST`、`DELETE` | `write` | 星标或取消星标 |
| 协同与知识 | `/api/v1/materials/<id>/annotations/` | `GET`、`POST` | `read` / `write` | 查看或新增绑定版本号 `vN` 的批注 |
| 协同与知识 | `/api/v1/annotations/<id>/` | `PATCH`、`DELETE` | `write` | 编辑或删除批注（本人或管理员） |
| 协同与知识 | `/api/v1/materials/<id>/relations/` | `GET`、`POST` | `read` / `write` | 查看或建立双向资料关联（双方须均可见） |
| 协同与知识 | `/api/v1/materials/<id>/relations/<rid>/` | `DELETE` | `write` | 解除双向关联 |
| 目录管理 | `/api/v1/projects/<group_id>/tree/` | `GET` | `read` | 项目组目录树（可选 `folder_id` 指定子树） |
| 目录管理 | `/api/v1/projects/<group_id>/folders/` | `POST` | `write` | 在已授权项目组内新建目录 |
| 目录管理 | `/api/v1/folders/<id>/` | `PATCH` | `write` | 重命名或移动目录（强制 `expected_updated_at`） |
| 工作台 | `/api/v1/workspace/starred/` | `GET` | `read` | 当前用户星标资料 |
| 工作台 | `/api/v1/workspace/recent/` | `GET` | `read` | 个人近期访问与组内最新动态 |
| 工作台 | `/api/v1/filters/saved/` | `GET`、`POST` | `read` / `write` | 查看或新建个人已存筛选 |
| 工作台 | `/api/v1/filters/saved/<id>/` | `PATCH`、`DELETE` | `write` | 更新或删除已存筛选 |
| 学术成果 | `/api/v1/publications/` | `GET` | `read` | 成果查询及 `json` / `bibtex` / `gbt7714` / `apa` 批量导出 |
| 学术成果 | `/api/v1/publications/import-bib/` | `POST` | `write` | `.bib` 批量解析导入（支持 `dry_run` 与重复 DOI/标题预警） |
| 软删除与恢复 | `/api/v1/materials/<id>/` | `DELETE` | `delete` | 软删除资料至回收站 |
| 软删除与恢复 | `/api/v1/materials/<id>/restore/` | `POST` | `delete` | 从回收站恢复资料 |
| 软删除与恢复 | `/api/v1/folders/<id>/` | `DELETE` | `delete` | 软删除目录子树及内含资料 |
| 软删除与恢复 | `/api/v1/folders/<id>/restore/` | `POST` | `delete` | 按删除批次恢复目录 |

### 6.3 薄 MCP Stdio 适配层扩展契约（预留）

- **传输与凭证边界**：未来若需 MCP 接入，可新增轻量 stdio 进程（如 `python3 scripts/teaminfo_mcp.py`），仅经 `stdin`/`stdout` 收发 JSON-RPC 2.0，日志全部输出至 `stderr`；凭证仅从环境变量或 `0600` 配置文件读取，工具 Schema 严禁定义 `token` 入参。
- **安全透传**：直接委托 `teaminfo_cli.py --json`，维持 `limit <= 50000`、写前 `dry_run=true`、强制 `expected_updated_at`、404 隐匿以及零永久清理工具暴露，将 CLI 退出码 `2/3/4/5/6` 统一映射为 `{code, message, details, exit_code}`。

## 7. 历史规格归档

项目初期原始需求与方案文档集中归档在 [`docs/specs/README.md`](../specs/README.md)，仅供设计溯源参考。
