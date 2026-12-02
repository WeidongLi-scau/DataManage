# 系统架构说明

DataManage（TeamInfo）是面向课题组内网的服务端渲染（SSR）Django 5.2 LTS 单体应用，提供分级项目目录、内容寻址去重存储、多格式安全预览、中文全文检索、学术成果协同以及面向 AI Agent 的三层规范接口。

## 1. 运行拓扑

### 生产拓扑（Docker Compose）

编排定义见 [`compose.yaml`](../../compose.yaml) 与 [`deploy/nginx.conf`](../../deploy/nginx.conf)：

```text
课题组内网浏览器 / AI Agent（或前置 HTTPS 反向代理）
   │ HTTP :8080（绑定至 LAN_BIND_IP，默认 127.0.0.1）
   ▼
Nginx 1.28-alpine（连接 edge 与 backend 网络）
   ├── /static/         ──► static_data 卷（ManifestStaticFilesStorage，gzip，7 天缓存）
   ├── /internal-files/ ──► internal X-Accel-Redirect media_data 卷（RFC 9110 Range、CSP/nosniff）
   └── /*               ──► gunicorn web:8000（3 workers，180s 超时，认证路由限流）
                              ├── PostgreSQL 18-alpine（backend 内部网络）
                              ├── Meilisearch v1.56.2  （backend 内部网络）
                              ├── Redis 7.4-alpine     （backend 内部网络）
                              └── 共享文件卷（HOST_DATA_ROOT/files -> /app/data/files）
                                      ▲
worker（manage.py rqworker default，非 root 用户 appuser UID 10001）
   └── LibreOffice Writer/Impress/Calc（隔离临时配置目录）+ pypdf + python-docx + Pillow + nh3
```

- `backend` 网络设置为 `internal: true`，PostgreSQL、Redis 与 Meilisearch 均不向宿主机暴露端口。
- `web` 与 `worker` 均以非 root 用户 `appuser`（UID `10001`）运行。

### 本地开发拓扑

入口见 [`run-local.sh`](../../run-local.sh) 与 [`.env.local.example`](../../.env.local.example)：

- 默认使用 SQLite（`SQLITE_PATH`）、进程内同步文件处理（`DEV_SYNC_FILE_PROCESSING=1`）和数据库回退检索（`MEILI_ENABLED=0`），仅需 Python 3.13 虚拟环境即可运行；如需本地预览 Office 转 PDF，可额外安装系统 `libreoffice`。

## 2. 代码目录与模块职责

- `config/`
  - `settings.py`：环境变量驱动的数据库（SQLite / PostgreSQL）、缓存（非测试态、配置有效非 0 端口 `REDIS_URL`、`CACHE_BACKEND != "locmem"` 且 `CACHE_BACKEND == "redis"` 或关闭 `DEV_SYNC_FILE_PROCESSING` 时启用 `RedisCache`，否则回退 `LocMemCache`）、文件存储、HTTPS/代理安全、上传与分片上限、预览上限/限流、Agent API 配置、Meilisearch、RQ 与结构化日志配置。
  - `urls.py`：挂载 Django Admin（`/admin/`）、Agent REST API（`/api/v1/` → `library.api.urls`）及主应用路由（`/` → `library.urls`）。
- `library/`
  - `models.py`：20 个领域模型（`ArchiveGroup`、`MaterialCategory`、`Journal`、`MaterialCollection`、`UploadBatch`、`StoredFile`、`Folder`、`Material`、`MaterialVersion`、`MaterialTextChunk`、`UploadBatchItem`、`PublicationMetadata`、`UserAccountState`、`AuditLog`、`StarredMaterial`、`RecentMaterialAccess`、`SavedFilter`、`MaterialAnnotation`、`MaterialRelation`、`PersonalAccessToken`），对应迁移 `0001`–`0015`（含 `0009` 乐观锁时间戳、`0010` 协同与复合审计索引、`0011` PostgreSQL `pg_trgm`/`SearchVector` GIN 索引、`0012` `PersonalAccessToken`、`0013` 7 类科研档案 `RecordType`、轻量 `Material.extra_metadata` JSONField、`MaterialCategory` 排序与说明字段及 10 类 `MaterialRelation.RelationType`、`0014` `PersonalAccessToken.allowed_groups` 分组收窄 M2M 字段，以及 `0015` `MaterialTextChunk` 1600 字符重叠正文分块表、无损回填与 PostgreSQL `to_tsvector('simple', search_tokens)` GIN 索引）。
  - `api/`：版本化 Agent REST API（`/api/v1/`）
    - `auth.py`：Bearer PAT 解析（`ti_pat_<8hex>_<secret>`）、URL 令牌与 Session 回退拦截、`AGENT_API_ALLOWED_CIDRS` 校验、单令牌限流（`429 + Retry-After`）、`agent_method_dispatch` 与统一 JSON 错误信封。
    - `serializers.py`：能力探测、`/me/`、资料、目录、版本、批注、关联、已存筛选与成果序列化器。
    - `views_discovery.py`：`GET /api/v1/capabilities/`、`GET /api/v1/me/`、`GET /api/v1/openapi.json`。
    - `views_read.py`：检索、详情、全文字符切片、流式下载、目录树、工作台、已存筛选与成果引文导出端点。
    - `views_write.py`：哈希查重、上传（`dry_run`）、版本替换与更新（强制 `expected_updated_at` 409 乐观锁）、原子批量整理（`batch-organize`）、目录管理、星标/已存筛选/批注/关联/BibTeX 导入，以及软删除与恢复（零永久清理端点）。
    - `openapi.py` 与 `urls.py`：轻量 OpenAPI 3.1 契约生成器，与全部 28 条路由（37 个 HTTP 操作）保持测试同步。
  - `permissions.py`：`ArchiveGroup` 权限谓词（`accessible_groups`、`accessible_materials`、`can_manage_material`、`manageable_groups`、`accessible_collections`、`token_allowed_group_id_set`）及 Web/导出/合集展示过滤辅助（`visible_group_id_set`、`visible_collection_id_set`、`managed_group_id_set`、`visible_material_groups`、`visible_material_collections`、`visible_collection_groups`，与 `library_extras` `render_context` 缓存模板标签协同实现零 N+1 过滤），在 M2M 中间表上使用 `Exists(...)` 子查询并默认延迟加载 `current_version__extracted_text`，同时对携带 `allowed_groups` 的 PAT（含 `is_staff`/`is_superuser`）在管理员短路前优先实施分组交集收敛。
  - `forms.py`：登录、上传、元数据、个人资料、`TeamInfoPasswordChangeForm`（含默认勾选的现有 PAT 吊销选项）、`PersonalAccessTokenCreateForm`（支持可选 `allowed_groups` 分组收窄）、批量 BibTeX 导入与管理中心表单，内置 `BoundedModelChoiceField` / `BoundedModelMultipleChoiceField` 主键边界校验。
  - `middleware.py` 与 `context_processors.py`：`StrictCSPMiddleware`（每请求生成 `request.csp_nonce`，常规响应 `style-src 'self'`，仅 `500.html` 允许 `'nonce-<nonce>'`，附加 `Referrer-Policy`、`Permissions-Policy`、`COOP`、`nosniff`、`X-Frame-Options`）、`AgentAPIMiddleware`（规范化 `/api/v1/` 错误与安全头）、`PasswordChangeRequiredMiddleware`（豁免 `/api/v1/` 以避免把 Bearer 请求重定向至 HTML）、`account_flags` 上下文处理器。
  - `views/`：按领域拆分的 Web 视图包（经 `library/views/__init__.py` 统一导出）：
    - `auth.py`：登录限流、可信代理 IP 解析、强制改密、登出、个人设置与 PAT 自助管理（`/account/`）、Agent Skill 引导与离线包下载（`/account/agent-skill/` 及 `bundle.tar.gz`、`bundle.zip`、`SHA256SUMS`）。
    - `search.py`：首页 `/` 检索/筛选/排序——使用两步轻量分页水合（先以零多表连接查出当页 `(pk, record_type)`，再按需仅对当页 `<= 20` 条水合 `current_version`/`uploaded_by`/`category` 与条件性 `publication__journal`，并复用已加载 `folder_map`/`group_map` 消除 `library_folder`/`library_archivegroup` 连接）、单次合并查询与模型信号同步失效的 `uploaders`/`extensions` 缓存（30s TTL，测试态自动旁路）、Python 预计算卡片展示字段/URL 与分组下拉选项以减少模板开销；在无仅限 DB 的精细书目条件时将分页 `page`/`hitsPerPage=20`、ACL 过滤与排序下推至 Meilisearch（仅请求 `attributesToRetrieve: ["id"]`，配合 `_MEILI_SESSION` 连接池、字节预算 `MEILI_MAX_BATCH_BYTES=20MB` 分批索引及 `mode == "list"` 回退 `collections` 预取）；扩展 `needs_extracted_text_for_snippet` 在任一可见元数据已命中时跳过正文窗口查询，PostgreSQL 下经 `MaterialTextChunk` 表达式 GIN 索引（CJK 二元组 + ASCII 词元）亚毫秒定位命中分块（SQLite 与纯单字保持 `StrIndex`+`Substr` 回退），统一由 `build_search_snippet` 生成 XSS 安全 `<mark class="search-hl">` 摘要；以及服务端同步 `SavedFilter` 预设与筛选标签。
    - `workspace.py`：星标切换（支持同源 `POST`/`GET` `next` 回跳以兼容 HTML5 `formaction`）、`/workspace/starred/`、`/workspace/recent/`（使用 `Exists` 半连接与裁剪 `select_related` 并批量查询 `starred_ids`）与 `/filters/saved/`。
    - `uploads.py`：统一文件/整文件夹分片上传（`/upload/`，使用 `folder_choices` 单查询构建目录路径消除 N+1）、批次详情与失败重试（`/batches/<id>/`）、个人上传历史（`/my/uploads/`）及批量 BibTeX 导入（`/publications/import-bib/`）。
    - `materials.py`：资料详情（原始预览/已提取全文切换、可拖拽分隔条、三种引文格式、版本批注、双向关联及 JS 模式下按需加载 `relation_candidates`）、带乐观锁的编辑/版本替换、重试处理、软删除与会话撤销，以及服务端搜索分页回收站（`/recycle-bin/`）和二次确认彻底清理。
    - `files.py`：授权下载与多格式在线预览（支持 RFC 9110 `Range`、`ETag`/`304`、`X-Accel-Redirect`，并在分流前前置校验无效 `Range` 416 以保留 `Cache-Control: private, no-store`）。
    - `directories.py`：项目目录树（批量附带 `is_starred` / `is_previewable`）、新建/重命名/移动/删除目录（含乐观锁）、跨项目移动、目录 ZIP 下载、批量目录操作与按批次恢复。
    - `workflows.py`：项目空间列表、历史版本恢复、批量资料操作/ZIP、成果目录（附带 `is_previewable` 直达预览）及 XLSX/CSV/BibTeX 导出。
    - `management.py`：自有 `/manage/` 管理中心（成员按 `?role=`/`?status=` 筛选及强制吊销 PAT、项目组含公开/受限私有 ACL 徽章与活跃资料数统计、专题合集、带排序权重与说明的资料分类、期刊目录与 `/manage/audit/` 审计日志中心）。
    - `system.py`：`/health/` 健康检查、`/system/` 运行诊断、`POST /system/recover-stale/` 与 `POST /system/reindex/`。
    - `guide.py`：登录受保护的站内使用手册视图（`/guide/`、`/guide/<slug>/`），直接渲染 `docs/guide/` 白名单章节。
    - `_helpers.py`：公共审计辅助函数、权限装饰器及带队列深度背压（`RQ_MAX_QUEUE_DEPTH`）与超时控制（`RQ_PROCESS_TIMEOUT`）的任务入队封装。
  - `services/`：领域服务模块（`uploads.py`、`preview.py`、`metadata_schemas.py`、`storage_governance.py`、`audit.py`、`skill_bundle.py`、`guide.py`、`folders.py`、`exports.py`、`bibliography.py`、`search.py`、`tasks.py`、`validation.py`）。其中 `metadata_schemas.py` 维护 7 类科研档案扩展属性的白名单校验、按当前 `record_type` 隔离的详情展示/检索文本与有效年份集合提取（`effective_years`）；`preview.py` 与 `tasks.py` 支持 `.m`/`.bib` 代码预览（含 UTF-8 / GB18030 自适应解码）、`.doc`/`.xls`/`.ppt`（OLE2 校验）与 `.docm`（安全 `word/document.xml` 直抽与 LibreOffice 无头转换）及只读 Central Directory `.zip` 目录树预览与有界 `ARCHIVE_README.md` 索引（`preview_content` 严禁 inline 流式输出原始 `.zip` 二进制字节）。
  - `management/commands/`：`bootstrap_admin`、`configure_search`、`rebuild_search_index`、`gc_storage`、`verify_storage`。
  - `search.py` 与 `tasks.py`：向后兼容的薄导入垫片，保留既有的 RQ `library.tasks.*` 任务路径与测试补丁目标。
  - `static/library/` 与 `templates/`：原生 CSS（`@layer` 与分页面样式表）、零依赖模块化 JS 与无内联事件/样式的 Django 模板（详见 [`DESIGN.md`](../../DESIGN.md)）。
  - `tests/`：Django 单元与回归测试套件（411 项测试）。
- `skills/teaminfo-library/`：跨平台 Skill 单一事实源（`SKILL.md`、`references/*.md`、L2 `scripts/teaminfo_cli.py` 与跨平台安装器 `scripts/install.{py,sh,ps1}`）。
- `.claude-plugin/marketplace.json`：Channel 3 Claude Code 插件市场清单，直接指向 `./skills/teaminfo-library`。
- `docs/guide/`：7 篇中文课题组使用手册（经 `.dockerignore` 中的 `!docs/guide` 例外规则随镜像发布，驱动站内 `/guide/`）。
- `scripts/`：宿主机运维脚本（`backup.sh`、`restore.sh`、`restore-check.sh`、`verify_topology.sh`、`benchmark_scale.py`）。
- `tests/`：独立 5 层黑盒 Playwright + 自托管 `axe-core` E2E 测试套件（`tests/e2e/`，368 项测试）与容器拓扑集成测试（`tests/integration/test_topology.py`）。

## 3. 核心领域与存储不变量

### 权限边界与 404 隐匿

- **`ArchiveGroup` 是唯一授权边界**：成员可见资料的条件为所属项目组 `is_active=True`、用户 `is_active=True`，且用户位于 `members` / `managers` 或该组 `is_public=True`；`managers` 独立拥有管理权限且默认有权查看/上传/管理该组（无需重复加入 `members`）。公共分组（`is_public=True`）支持编辑名称与简介，成员范围与启用状态仍受保护。
- **`MaterialCollection` 不扩展访问权限**：专题合集仅用于跨目录/跨组横向聚合，所有查询始终与 `accessible_materials(user)` 取交集。
- **跨组标签与导出过滤一致**：多组共享资料与跨组专题合集在全部 Web 视图（检索卡片、详情页、我的星标、最近动态、批量确认页、`/manage/collections/` 列表及 `?q=` 分组名检索）、首页 `?group=`/`?collection=` 筛选以及 CSV/XLSX 成果导出中，均按当前用户的 `accessible_groups(user)` / `accessible_collections(user)` / `manageable_groups(user)` 过滤可见标签并拒绝未授权分组/合集推断。
- **管理边界与回收站恢复**：非上传者负责人仅在资料所属全部启用分组均由其负责（且非空）时方可管理；文件夹移动/删除/恢复及回收站恢复均遵循同组边界，跨未负责分组的资料与文件夹需交由系统管理员处理；彻底粉碎（`purge`）仅限 `staff` / `superuser`。
- **统一 404 隐匿与同级保护**：无权访问的资料、目录、上传批次、`/manage/`、`/system/` 与 `/api/v1/` 资源均返回 `404`，不暴露存在性；双向关联仅展示当前用户有权访问的目标。非超管 `is_staff` 可管理普通成员与项目组，但不能编辑、停用、重置密码或撤销其他 `is_staff` 与 `superuser` 账号（仅超管可改；允许自助维护自身账号）。
- **结构化审计与公开暴露二次确认**：管理与写入操作记录脱敏后的 `before` / `after` / `changed_fields` 结构化变更；将私有资料暴露至公共组或存在私有组的用户新建上传/BibTeX 导入至公共组时，Web 与 `/api/v1/` 均强制要求显式二次确认（`confirm_public`）。

### 内容寻址去重与存储治理

在 `DATA_ROOT/files`（`MEDIA_ROOT`）目录下：

- `objects/<sha256[:2]>/<sha256>`：由 `StoredFile` 跟踪的内容寻址二进制对象。删除或软删除资料不会删除仍被任何 `MaterialVersion`（含回收站内版本）引用的物理对象。事务回滚时通过 `rollback_blob_cleanup` 清理未落库孤儿文件；彻底清理记录后，由运维通过 `manage.py gc_storage [--dry-run] [--grace-hours 24]` 在行锁保护下回收过期未引用对象，并通过 `manage.py verify_storage` 校验磁盘 SHA-256 完整性。
- `previews/<material_id>/<version_number>/<uuid>.pdf`：Office 文档经 LibreOffice 转换生成的 PDF 预览缓存。

### 并发加锁顺序

为避免并发请求与后台 Worker 产生死锁，数据库事务统一遵循规范的 `select_for_update()` 加锁顺序：

`ArchiveGroup` → `Folder`（父/祖先目录优先于子目录）→ `Material` → `MaterialVersion`

`Folder` 通过部分唯一约束保障同一项目组下同级活跃目录名不重复（大小写不敏感）。

## 4. 关键路由与可观测性端点

### 权限与管理路由

- **日常系统管理中心**：`/manage/`（含 `/manage/users/`、`/manage/users/<id>/revoke-tokens/`、`/manage/groups/`、`/manage/collections/`、`/manage/categories/`、`/manage/journals/`、`/manage/audit/`）
- **底层 Django Admin**：`/admin/`（仅作底层维护入口）
- **核心业务路由**：`/`、`/workspace/starred/`、`/workspace/recent/`、`/filters/saved/`、`/login/`、`/logout/`、`/password/change/`、`/account/`、`/account/agent-skill/`（及 `bundle.tar.gz`、`bundle.zip`、`SHA256SUMS`）、`/guide/`、`/guide/<slug>/`、`/upload/`、`/batches/<id>/`、`/my/uploads/`、`/projects/`、`/projects/<id>/`、`/projects/<id>/files/`、`/publications/`、`/publications/import-bib/`、`/recycle-bin/`
- **Agent REST API**：`/api/v1/*`（无状态 Bearer PAT 鉴权，详见第 6 节）

### 可观测性与运维端点

- `GET /health/`：免登录 JSON 健康检查端点，执行数据库连通性探测（`SELECT 1`），正常返回 `200`（`{"status": "ok", "database": "ok"}`），数据库异常返回 `503`。
- `GET /system/`：仅管理员可见的运行诊断页，展示磁盘容量、`StoredFile` 去重总字节数、各项目组存储占比、可回收孤儿空间估算、活跃/待处理/失败版本计数、Meilisearch 健康状态与索引漂移数、Redis/RQ Worker 状态，以及 `POST /system/recover-stale/` 和 `POST /system/reindex/` 运维入口。

## 5. 性能与容量基线

- **SQL 查询预算与索引批量上限**：首页 `home` 在两步轻量水合与合并分面查询下，冷分面空查询及 DB 摘要命中路径执行 `13`–`14` 次查询（热缓存 `12` 次，含正文分块窗口 `14`–`15` 次），Meilisearch 命中路径执行 `13` 次查询（含正文分块窗口 `14` 次，仅在无 `totalHits` 的 `mode == "list"` 回退时预取 `collections`）；`manage_users` `6` 次；`manage_groups` `7` 次；5 层目录批量操作预览 `4` 次；成果导出 `6` 次。`/recycle-bin/`、`/manage/*` 与 `/manage/audit/` 全部实施服务端检索分页（`scripts/benchmark_scale.py` 验证 5,200+ 记录规模）。Meilisearch 写入批次同时受条目数（`50`）与序列化字节预算（`MEILI_MAX_BATCH_BYTES = 20 MiB`）约束以规避超大 CJK 文档触发 `413 Payload Too Large`。
- **流式打包与导出实测**：500 文件（约 500 MiB）目录流式 ZIP 耗时 `2.47s–3.64s`，峰值 RSS `~77–79 MiB`；2,000 条成果导出耗时 `1.62s–2.23s`（XLSX）与 `0.57s–0.58s`（CSV）。
- **关键上限**：单文件 `100 MB`、单批次 `1 GB` / `500` 文件、前端分片阈值 `50` 文件 / `200 MB`、文本预览 `2 MB`、CSV 预览 `500` 行 / `100` 列、ZIP 目录树预览 `500` 条目（零解压 Central Directory 探查，后台 `ARCHIVE_README.md` 索引上限 `128 KiB` / 压缩比 `<= 100`）、预览限流 `120` 次 / `60s`、Meilisearch 最大命中 `50,000`、上传相对路径最长 `2048` 字符且最多嵌套 `20` 层、批量资料 ZIP 上限 `200` 条 / `1 GB`、目录下载 ZIP 上限 `2,000` 条 / `1 GB`、批量目录选择上限 `100` 个、Nginx `client_max_body_size 1050m`。

## 6. AI Agent 三层架构（L1 / L2 / L3）

为避免 Agent 爬取 HTML 页面、窃取浏览器 Cookie 或绕过权限与乐观锁边界，系统采用严格的三层解耦设计：

```text
L3：跨平台 Agent Skill（skills/teaminfo-library/）
    ├── 渠道 1：npx skills add ... -> ~/.agents/skills/teaminfo-library/
    ├── 渠道 2：/account/agent-skill/bundle.{tar.gz,zip} + SHA256SUMS + install.{py,sh,ps1}
    └── 渠道 3：.claude-plugin/marketplace.json（及可选薄 MCP Stdio 适配层）
          │ 通过 python3 显式调用
          ▼
L2：零外部依赖 Python 3.9+ CLI（skills/teaminfo-library/scripts/teaminfo_cli.py）
    ├── 凭证优先级：TEAMINFO_URL / TEAMINFO_TOKEN > ~/.config/teaminfo/config.json（0600）
    ├── 安全护栏：禁止 --token 命令行参数、上传前 SHA-256 查重、写前 dry-run、正文切片 <= 50,000
    └── 稳定退出码：0 成功、2 参数/兼容错误、3 认证/权限不足、4 不存在、5 冲突、6 网络/限流
          │ Authorization: Bearer ti_pat_<prefix>_<secret>
          ▼
L1：服务端 Agent REST API（/api/v1/*，library/api/）
    ├── 鉴权：PersonalAccessToken SHA-256 哈希、read/write/delete 权限域、强制 must_change_password=False
    ├── 边界：禁止 ?token= 与 Session 回退、可选 AGENT_API_ALLOWED_CIDRS、单令牌 429 限流
    ├── 领域：ArchiveGroup 404 隐匿、expected_updated_at 409 乐观锁、仅软删除（无永久清理）
    └── 审计：AuditLog（记录 source="agent_api"、token_prefix 与客户端 IP）
```

### 6.1 PAT 安全模型与 L1 不变量

- **令牌格式与存储**：采用 `ti_pat_<8位十六进制前缀>_<32+位随机密钥>`；数据库仅存 `prefix` 与 SHA-256 `token_hash`（常量时间比对），创建时在 `Cache-Control: private, no-store` 响应中仅展示一次明文。
- **权限域卫生与分组收窄**：支持 `read`、`write`、`delete`，Web 创建表单默认仅勾选 `read`；支持通过 `PersonalAccessToken.allowed_groups` 将令牌访问范围收窄至指定项目组（留空向后兼容继承用户全部分组，非空则对所有端点及 `staff`/`superuser` 强制按有效交集收敛，分组停用或被移出时 fail-closed）。缺少令牌权限域返回 `403 SCOPE_INSUFFICIENT`，缺少对象/分组角色或超出 `allowed_groups` 边界返回 `403 PERMISSION_DENIED`。
- **严格 Bearer 鉴权与改密/重置吊销**：仅接受 `Authorization: Bearer <token>` 请求头，显式拒绝 `?token=` / `?access_token=` / `?api_key=`，不回退 Session Cookie，并校验 `user.is_active=True`、`must_change_password=False`、未吊销且未过期。管理员重置成员密码时强制吊销名下全部有效 PAT；成员自行修改密码默认勾选同时吊销现有 PAT（仅在表单显式取消勾选时保留），并写入结构化审计日志。
- **网段与限流**：经 `TRUSTED_PROXY_CIDRS` 解析客户端真实 IP，若配置了 `AGENT_API_ALLOWED_CIDRS` 则在查库前先行拦截非法来源；单令牌默认每 `60s` 限流 `120` 次（超限返回 `429 RATE_LIMITED` + `Retry-After`）。生产 Compose 默认启用基于 `REDIS_URL` 的跨 Worker 共享 `RedisCache`（本地 `DEV_SYNC_FILE_PROCESSING=1` 与测试态回退 `LocMemCache`，详见 [`deployment.md`](deployment.md)）。
- **统一 JSON 错误信封**：所有错误统一返回 `{"error": {"code", "message", "details"}}` 并附带 `Cache-Control: private, no-store` 与 `X-Content-Type-Options: nosniff`，核心错误码包括 `AUTH_INVALID`（401）、`SCOPE_INSUFFICIENT`（403）、`PERMISSION_DENIED`（403）、`NOT_FOUND`（404）、`VALIDATION_ERROR`（400）、`CONFLICT_OPTIMISTIC_LOCK`（409，附 `details.latest`）、`HASH_DUPLICATE`（409）、`PAYLOAD_TOO_LARGE`（413）与 `RATE_LIMITED`（429）。
- **乐观锁与软删除红线**：资料更新、版本替换、目录编辑及 `batch-organize` 逐条均强制要求 `expected_updated_at`；删除端点仅移入回收站并配套 `/restore/` 撤回，`/api/v1/` 永不暴露永久彻底清理接口（`hard_purge_exposed: false`）。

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

### 6.3 L2 CLI、L3 分发与薄 MCP Stdio 适配层契约

- **L2 确定性 CLI（`skills/teaminfo-library/scripts/teaminfo_cli.py`）**：仅依赖 Python 3.9+ 标准库（`allow_abbrev=False`，严禁命令行传明文 `--token`），凭证优先级为环境变量 > `0600` 本地配置文件，提供独立 `check-hash` 预检与 `--confirm-public` 公开暴露确认，`doctor` 负责连通性、HTTPS 提示与版本漂移检查。
- **L3 三渠道分发**：
  1. `npx skills`（`agentskills.io` 标准目录 `~/.agents/skills/teaminfo-library/`）；
  2. 站内自托管离线包（`/account/agent-skill/bundle.{tar.gz,zip}` 与 `SHA256SUMS`），由 `library/services/skill_bundle.py` 确定性打包（排序路径、`mtime=0`、不含缓存/配置文件/符号链接/令牌），配套 `scripts/install.{py,sh,ps1}` 完成跨平台安装、检查、升级与卸载；
  3. `.claude-plugin/marketplace.json` 直接引用 `./skills/teaminfo-library`。
- **薄 MCP Stdio 适配层扩展契约**（设计预留，`requirements.txt` 不引入重型 MCP 运行时依赖）：
  - **传输与进程边界**：未来若需 MCP 接入，可新增轻量 stdio 进程（如 `python3 scripts/teaminfo_mcp.py`），仅经 `stdin`/`stdout` 收发按行分隔的 JSON-RPC 2.0，日志全部输出至 `stderr`。
  - **凭证隔离**：仅从环境变量或 `0600` 配置文件读取凭证，任何 MCP 工具 Schema 均不得定义 `token` 入参。
  - **安全透传**：直接委托 `teaminfo_cli.py --json`，保持 `limit <= 50000`、`upload`/`organize`/`bib-import` 默认 `dry_run=true`、`update`/`replace`/`folder_manage` 强制 `expected_updated_at`、404 隐匿以及零 `purge` 工具暴露。
  - **规划工具集**：只读（`teaminfo_doctor`、`teaminfo_me`、`teaminfo_capabilities`、`teaminfo_search`、`teaminfo_get`、`teaminfo_text`、`teaminfo_tree`、`teaminfo_cite`）、写入（`teaminfo_upload`、`teaminfo_update`、`teaminfo_replace`、`teaminfo_organize`、`teaminfo_bib_import`、`teaminfo_folder_manage`、`teaminfo_annotate`、`teaminfo_relate`）、软删除/恢复（`teaminfo_delete`、`teaminfo_restore`、`teaminfo_folder_delete`、`teaminfo_folder_restore`）；CLI 退出码 `2/3/4/5/6` 统一映射为结构化工具错误 `{code, message, details, exit_code}`。

## 7. 历史规格归档

项目早期 MVP 及 PR #1、PR #2 阶段的原始中文需求与方案文档已集中归档，查阅索引及过时项对照见 [`docs/specs/README.md`](../specs/README.md)。
