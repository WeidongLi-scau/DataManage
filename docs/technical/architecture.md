# 系统架构说明

DataManage（TeamInfo）是面向课题组内网的服务端渲染（SSR）Django 5.2 LTS 单体应用，提供分级项目目录、内容寻址去重存储、多格式安全预览、中文全文检索、学术成果协同、站内使用手册以及面向 AI Agent 的分层规范接口。

## 1. 运行拓扑

### 生产拓扑（Docker Compose）

编排定义见 [`compose.yaml`](../../compose.yaml) 与 [`deploy/nginx.conf`](../../deploy/nginx.conf)：

```text
课题组内网浏览器 / AI Agent（或前置 HTTPS 反向代理）
   │ HTTP :8080（绑定至 LAN_BIND_IP，默认 127.0.0.1）
   ▼
Nginx 1.28-alpine（连接 edge 与 backend 网络，worker UID 101，server_tokens off，nginx-main.conf 固定 worker_processes）
   ├── /static/         ──► static_data 卷（带 12 位哈希资产 1 年 immutable 缓存，普通静态资源 7 天缓存，gzip 含 text/csv 与 bibtex）
   ├── /internal-files/ ──► internal X-Accel-Redirect media_data 卷（RFC 9110 Range、CSP/nosniff）
   ├── /api/v1/         ──► upstream teaminfo_web（keepalive 32，api_limit 120r/m burst=40，@api_rate_limited JSON 429）
   └── /*               ──► gunicorn web:8000（3 workers × 4 gthread 线程，180s 超时，认证与 /account/agent-skill/ POST 限流）
                              ├── PostgreSQL 18-alpine（backend 内部网络，CONN_HEALTH_CHECKS）
                              ├── Meilisearch v1.56.2  （backend 内部网络）
                              ├── Redis 7.4-alpine     （backend 内部网络，/0 RQ + /1 共享缓存）
                              └── 共享文件卷（HOST_DATA_ROOT/files -> /app/data/files）+ backup-status:ro
                                      ▲
worker（manage.py rqworker search default，stop_grace_period 120s，非 root 用户 appuser UID 10001）
   └── LibreOffice Writer/Impress/Calc + poppler-utils（pdftotext/pdftoppm/pdfinfo）+ tesseract-ocr（chi_sim/eng）+ 7zip/bsdtar + pypdf + Pillow + nh3
maintenance（按需启用 --profile maintenance，基于 target: web，定期执行 manage.py run_maintenance）
```

- `backend` 网络设置为 `internal: true`，PostgreSQL、Redis 与 Meilisearch 均不向宿主机暴露端口。
- `web`（多阶段 `target: web`，不含 LibreOffice）与 `worker`（多阶段 `target: worker`，包含 LibreOffice 与 Noto CJK）均以非 root 用户 `appuser`（UID `10001`）运行；多用户宿主机上 `HOST_DATA_ROOT/files` 仅向 UID `10001`（`rwX`）与 Nginx UID `101`（`rX`）开放访问（详见 [`deployment.md`](deployment.md)）。

### 本地开发拓扑

入口见 [`run-local.sh`](../../run-local.sh) 与 [`.env.local.example`](../../.env.local.example)：

- 默认使用 SQLite（`SQLITE_PATH`）、进程内同步文件处理（`DEV_SYNC_FILE_PROCESSING=1`）和数据库回退检索（`MEILI_ENABLED=0`），仅需 Python 3.13 虚拟环境即可运行；如需本地预览 Office 转 PDF，额外安装系统 `libreoffice` 即可。

## 2. 代码目录与模块职责

- `config/`
  - `settings.py`：环境变量驱动的数据库（PostgreSQL 启用 `CONN_HEALTH_CHECKS`；SQLite 配置 `timeout=15` 与 `transaction_mode="IMMEDIATE"`，并由 `LibraryConfig.ready()` 注入连接 PRAGMA）、缓存（支持独立 `REDIS_CACHE_URL`，未配置时基于 `REDIS_URL` 自动派生 `/1` 库隔离 RQ `/0`，配置 1s Socket 超时与 `retry_on_timeout=False`；非测试态、有效端口且非同步开发模式或显式 `CACHE_BACKEND=redis` 时启用 `RedisCache`，否则回退 `LocMemCache`）、`RQ_QUEUES`（`default` 与 `search` 队列）、存储路径、HTTPS 与代理安全、上传/预览阈值、Agent API 配置（`MAX_ACTIVE_PATS_PER_USER=50`、`AGENT_API_IP_FAIL_LIMIT=30`、`AGENT_API_IP_FAIL_WINDOW_SECONDS=60`）、Meilisearch、日志配置，以及测试态自动切换 `MD5PasswordHasher`。
  - `apps.py`：`LibraryConfig.ready()` 注册 `connection_created` 钩子（为 SQLite 依次设置 `busy_timeout=15000`、`synchronous=NORMAL`、`foreign_keys=ON` 及非内存库 `journal_mode=WAL`）、`UserAccountState` `post_save`/`post_delete` 密码状态缓存双阶段（立即 + `transaction.on_commit`）失效信号，以及按字段过滤的 `User` `post_save` 分面缓存失效信号（登录 `last_login` 更新不失效首页分面缓存）。
  - `urls.py`：挂载 Django Admin（`/admin/`）、Agent REST API（`/api/v1/` → `library.api.urls`）及主应用路由（`/` → `library.urls`）。
- `library/`
  - `models.py`：核心领域模型（含 `ArchiveGroup`、`GroupMembership`、`Tag`、`MaterialCategory`、`Journal`、`MaterialCollection`、`CollectionItem`、`FolderTemplate`、`UploadBatch`、`ChunkedUploadSession`、`StoredFile`、`Folder`、`Material`、`MaterialVersion`、`MaterialTextChunk`、`UploadBatchItem`、`PublicationMetadata`、`UserAccountState`、`UserTOTPDevice`、`UserSession`、`ExternalShareLink`、`Notification`、`NotificationWebhook`、`SearchSynonym`、`AuditLog`、`StarredMaterial`、`RecentMaterialAccess`、`SavedFilter`、`MaterialAnnotation`、`MaterialRelation`、`PersonalAccessToken`），对应增量迁移 `0001`–`0025`（保留 `0001`–`0017` 历史基线不可变；`0017`–`0021` 涵盖索引、`version_label`/`change_note`、四级分组角色与 `Tag`；`0022`–`0025` 涵盖职责分离 `security_role`、2FA/会话、期刊计量与 OCR 元数据、审阅截止期/通知/同义词、`MaterialTextChunk.page_number` 复合索引 `mtc_ver_page_idx`、密级/外链分享与分片上传）。`MaterialRelation.relation_pairs_for` 预加载双方 `uploaded_by` 并延迟 `extracted_text`。
  - `api/`：版本化 Agent REST API（`/api/v1/`）
    - `auth.py`：Bearer PAT 解析（`ti_pat_<8hex>_<secret>`）、单次 `select_related("user", "user__account_state")` 鉴权、鉴权全部通过后再按需预取 `allowed_groups`、可选 `allowed_cidrs` 校验、`last_used_at` ≥60s 节流更新、URL 令牌与 Session 回退拦截、`AGENT_API_ALLOWED_CIDRS` 网段校验、查库前来源 IP 连续失败限流（`AGENT_API_IP_FAIL_LIMIT` / `AGENT_API_IP_FAIL_WINDOW_SECONDS`，达阈值零数据库查询返 `429 RATE_LIMITED`）、单令牌限流（`429 + Retry-After`）与统一 JSON 错误信封。
    - `serializers.py`：能力自发现、`/me/`、资料（支持按 `fields` 裁剪跳过 `folder` 路径计算与 `extracted_text` 延迟）、目录、版本、批注、关联、已存筛选与成果序列化器。
    - `views_discovery.py`：`GET /api/v1/capabilities/`（暴露 `author_roles` 与 `extra_metadata_schemas` 供 Agent 自发现校验）、`GET /api/v1/me/`、`GET /api/v1/openapi.json`。
    - `views_read.py`：检索（复用 `services/material_query.py`，支持 `search_materials_page(..., clamp_page=False)` 分页下推、`updated_at` / `-updated_at` 排序与 `_formatted` 摘录复用）、段落检索（`/api/v1/search/passages/` 复用 `search_passages_page()`）、相似资料与 1–2 跳关系图谱、详情、基于数据库 `Length`/`Substr` 切片的全文分页接口（不加载整段 1 MB `extracted_text`）、流式下载（`_material_download_view` 与 Web 共享 `Range` 断点续传审计配额：仅在 `120s` 窗口内存在 `start == 0` 预热访问且续传次数未超 `60` 次时跳过重复审计，未预热冷 `Range` 请求仍强制审计）、目录树、工作台（按需 `build_folder_path_map`）、通知列表、分片上传状态、已存筛选与成果引文导出/汇编（复用 `year_date_bounds` SARGable 区间过滤）；全链路列表/详情/下载视图均 `.defer("extracted_text")`。
    - `views_write/`：由原单体 `views_write.py` 拆分的写操作视图包（`__init__.py`、`_common.py`、`materials/` 子包、`batch.py`、`folders.py`、`annotations.py`、`relations.py`、`filters.py`、`collections.py`、`groups.py`、`tags.py`、`notifications.py`、`publications.py`），通过 `_pkg_attr` 动态查找保持全部既有测试补丁接缝；提供哈希查重（`.defer("extracted_text")`）、上传（支持纯元数据 JSON `dry_run=true` `file_manifests` 预检与 2 GiB 分片断点续传）、版本替换/回滚/重试/元信息采纳/转 ZIP、原子批量整理（`batch-organize` 预加载 `col_group_map` 消除合集分组循环 N+1）、目录管理、星标/已存筛选/批注（全路径 `.defer("extracted_text")` 与 `.defer("version__extracted_text")`）/关联/BibTeX 导入（`publications.py` 支持 `author_role`/`corresponding_authors` 并返回 `journal_abbreviation`，事务提交后同步 `_call_enqueue_index_materials`），以及仅软删除与恢复（零永久清理端点）；所有写/删/恢复位点统一经资料级 `_call_enqueue_index_materials` 同步（覆盖无物理文件纯 BibTeX 成果）。
    - `openapi.py` 与 `urls.py`：OpenAPI 3.1 契约生成器，与全部 75 条路径（93 个 HTTP 操作）保持测试同步。
  - `permissions.py`：`ArchiveGroup` 授权谓词（`accessible_groups`、`accessible_materials`、`can_publish_to_group`、`can_manage_material`、`manageable_groups`、`accessible_collections`、`token_allowed_group_id_set`）与 Web/导出可见标签过滤辅助（配合 `library_extras` `render_context` 缓存实现零 N+1 过滤）；采用 Scheme A 权责分离——`can_publish_to_group` 治理向启用公共组发布/移动/编辑资料（需配合 `confirm_public` 二次确认与 PAT `allowed_groups` 交集），而新建目录仍由 `services/folders.py::can_create` 严格限定为成员/负责人/管理员；对携带 `allowed_groups` 的 PAT 在管理员短路前优先实施交集收敛。
  - `forms.py`：认证、上传、元数据、改密（含默认勾选的既有 PAT 吊销选项）、令牌创建（支持可选分组收窄与 `MAX_ACTIVE_PATS_PER_USER` 上限校验）、BibTeX 导入及管理中心表单，内置主键边界校验。
  - `middleware.py` 与 `context_processors.py`：`StrictCSPMiddleware`（请求级 nonce、安全响应头）、`AgentAPIMiddleware`（将 `/api/v1/` 非 JSON `400`/`401`/`403`/`404`/`405`/`413`/`429`/`5xx` 统一封装为标准 JSON 错误信封并保留 `Retry-After`）、`PasswordChangeRequiredMiddleware`（对 `/health/`、`/favicon.ico` 与 `/api/v1/` 走零数据库/零会话快速通道，保留 `/logout/` 状态计算，其余路径使用 `must_change_pw:v1:{user_id}` 60s 信号失效缓存）及 `account_flags` 上下文处理器。
  - `views/`：按业务领域拆分的 Web 视图包（经 `library/views/__init__.py` 统一导出）：
    - `auth.py`：登录限流（按 `connection.features.supports_json_field_contains` 分支对齐 PostgreSQL `details__contains` GIN 索引与 SQLite `details__remote_ip`）、可信代理 IP 解析、强制改密（复用中间件 `request.must_change_password` 避免重复查库）、个人设置与 PAT 管理（`/account/`，捕获并发创建令牌上限 `ValidationError`）、Agent 与 Skill 引导及离线包下载（`/account/agent-skill/`）。
    - `search.py`：首页 `/` 检索、筛选、排序与已存筛选——含关键词时默认按「相关度优先（`relevance`）」排序并允许 `updated_at`/`-updated_at` 排序；查询筛选统一委托至 `services/material_query.py::apply_material_queryset_filters`（消除重复逻辑与非 SARGable 日期/年份筛选）；采用两步轻量分页水合、模型信号同步失效的 30s 筛选分面缓存、Meilisearch 分页下推（通过 `attributesToCrop`/`_formatted` 直接返回标题高亮 `highlighted_title` 与上下文摘录，零额外 SQL 正文查询）、多词与 PostgreSQL `MaterialTextChunk` GIN 数据库回退及 XSS 安全高亮；存在关键词时通过 `get_material_matched_pages_map()` 以至多 1 次批量查询为列表/卡片/表格视图解析 `matched_page` 与 `matched_page_count`，并支持 SSR **「按段落（`view=passages`）」**视图（委托 `search_passages_page(..., material_queryset=...)` 与单次批量可见分组标签过滤）。
    - `workspace.py`：星标切换（支持 JS 与无 JS `formaction` 回跳）、`/workbench/` 个人工作台、`/workspace/starred/`、`/workspace/recent/`、`/filters/saved/` 与快捷搜索（Meilisearch `page_size=8` 分页下推 + `build_folder_path_map` + `.defer("current_version__extracted_text")` 并保持有界查询预算）。
    - `uploads.py`：统一文件/整文件夹分片上传（`/upload/`，预加载 `active_categories` 消除按文件循环的分类 N+1）、2 GiB 可断点续传分片上传（`/upload/chunked/*`）、批次详情与失败重试（`/batches/<id>/` 通过嵌套 `Prefetch` 延迟 `material__current_version__extracted_text` 并预取 `material__groups`）、只读状态轮询接口（`/batches/<id>/status/` → `upload_batch_status`，同步 `.defer("material__current_version__extracted_text").prefetch_related("material__groups")`）、个人上传历史（`/my/uploads/`）与批量 BibTeX 导入（`/publications/import-bib/`，复用 `services/bib_import.py` 预加载全部活跃 `Journal` 消除 N+1，并在事务提交后同步索引新建成果）。
    - `materials.py`：资料详情（`original` 模式仅通过 `Length` 统计字数不加载整段 `extracted_text`，切换「已提取全文」时由 JS 懒加载或无 JS `?view=text` 渲染；PDF 带 `?q=` 访问时调用 `get_version_matched_pages()` 渲染无 JS 命中页码跳转条并支持 `?page=N`；不可预览格式直接展示摘录）、只读处理状态轮询接口（`/materials/<id>/status/` → `material_processing_status`，`Cache-Control: private, no-store`）、元数据自动采纳（`adopt_metadata`）、转 ZIP（`convert_to_zip`）、受控外链管理（`material_shares_view`）、多种引文、批注（全路径 `.defer("extracted_text")`）、双向关联与 JS 按需关联候选（`material_relation_search` 使用 `.only(...).prefetch_related(None)` 消除冗余 `groups` 预取）、带 `expected_updated_at` 乐观锁的编辑（单次查询校验分组与合集归属）/版本替换（`replace_material` 返回 `409` 并支持 `force_overwrite`）、支持 `next` 安全回跳的 `retry_processing`（锁查延迟 `extracted_text`）、软删除撤销及分页回收站（`/recycle-bin/`，彻底清理时同步调用 `_call_delete_index_materials` 移除索引文档）。
    - `files.py`：授权下载、速率受限缩略图（`material_thumbnail` 接入 `check_preview_rate_limit` 与磁盘缓存）、独立全文懒加载端点 `/materials/<id>/preview/text/`（`material_extracted_text`，速率受限 + `no-store` JSON）、PDF 文内页码匹配端点 `GET /materials/<id>/preview/page-matches/`（`material_preview_page_matches`，Strict ACL + 404 隐匿 + `Cache-Control: private, no-store`，基于 `get_version_matched_pages()` 返回去重升序 `page_number` 与片段，挂载于 Web 路由不改动 OpenAPI 契约）、KaTeX/Mermaid 沙箱帧（`preview_diagram_frame`）与多格式在线预览（Quick Preview `fragment=1` 直接返回服务端渲染的 `partials/preview_stage.html` 并跳过 `extracted_text` 抽取；`Range`、`ETag`/`304`、`X-Accel-Redirect` 及无效 `Range` 416 前置校验；高密分组 PDF 实时动态水印；`download_material`/`preview_content` 对 `304`/`416` 及 `120s` 预热窗口内且未超 `60` 次配额的 `start > 0` 续传跳过重复审计与近期访问写入，未预热冷 `Range` 仍强制审计；`READY` 图片跳过冗余二次全量解码；`.defer("extracted_text")`）。
    - `directories.py`：项目目录树、目录检索 Meilisearch 分页下推（`page_size=30`、`updated_at:desc`，`scope="all"` 配合 `build_folder_path_map`）、目录增改移删（含乐观锁及带 `updated_at=now` 的批量更新；`move_materials` 与 `batch_folders` 经 `transaction.on_commit(bump_facet_catalog_version)` 同步失效分面缓存）、跨项目及公共组暴露权限确认移动（`move_materials` 校验 `can_publish_to_group` 与 `confirm_public`）、目录 ZIP 下载及按批次恢复。
    - `workflows.py`：项目空间列表、历史版本恢复（GET 路径 `.defer("extracted_text")`，POST 保留完整字段供正文复制）、批量资料操作（同步 `_call_enqueue_index_materials`）、成果目录（支持 `q` 关键词检索、`sort` 排序、单次 `PUBLICATION_EXPORT_MAX_ROWS` 默认 2000 行上限及 `xlsx` / `csv` / `bib` / `gbt7714` / `apa` 五格式导出）。
    - `management.py`：自有 `/manage/` 管理中心（成员按角色/状态筛选、停用账号自动吊销全量有效 PAT 与强制吊销 PAT、项目组与负责人维护、专题合集、分类改名触发关联资料重索引、期刊改名/改缩写全量同步含无文件成果在内的资料索引，以及 `/manage/audit/` 审计日志中心）。
    - `system.py`：`/health/` 健康探针、`/system/` 运行诊断（`active_indexable_count` 统计含纯 BibTeX 资料、Redis 连接 `try/finally` 关闭、SQL `GROUP BY` 聚合去重分组存储、生产环境 300s 缓存的孤儿存储扫描及无 JS 兼容的 `POST action="refresh_storage"` 手动刷新）、超时任务恢复与全量重建索引（`system_reindex_search` 优先投递独立 `"search"` RQ 队列）。
    - `guide.py`：登录受保护的站内使用手册门户（`/guide/`、`/guide/<slug>/`），支持全册关键词检索、章节路线图与上下文操作直达。
    - `_helpers.py`：公共审计辅助、权限装饰器、带队列背压（`RQ_MAX_QUEUE_DEPTH`）和超时控制的任务入队封装（`_enqueue_processing` 异常与背压路径使用 `MaterialVersion.objects.defer("extracted_text").get(...)`），以及兼容历史 `enqueue_index_versions` 测试补丁的资料级 `_call_enqueue_index_materials` / `_call_delete_index_materials` 桥接器。
  - `services/`：领域服务模块（`material_query.py`、`material_ops.py`、`bib_import.py`、`uploads.py`、`preview.py`、`ocr.py`、`archives.py`、`watermark.py`、`shares.py`、`content_security.py`、`oidc_ldap.py`、`totp.py`、`notifications.py`、`graph.py`、`metadata_extract.py`、`metadata_schemas.py`、`storage_governance.py`、`audit.py`、`skill_bundle.py`、`guide.py`、`folders.py`、`exports.py`、`bibliography.py`、`search/` 子包、`tasks.py`、`validation.py`）。其中：
    - `material_query.py`、`material_ops.py`、`bib_import.py`：统一 Web 视图与 `/api/v1/` 的成果/资料查询（`apply_material_queryset_filters`、`build_publication_queryset` 显式 `.defer("current_version__extracted_text")`、`PagedSearchPaginator`、`map_sort_to_meili` 支持 `"updated_at": ["updated_at:asc"]` 与 `-updated_at` 双向排序，并通过 `local_date_range_bounds` / `year_date_bounds` 以半开区间 `[start, end)` 实现全站日期/年份查询的 SARGable 化，消除 SQL `EXTRACT`/`CAST`/`django_date_trunc` 索引失效）、事务性写操作（`toggle_material_star`、标签规范化与合并、乐观锁、软删除/恢复，其中 `soft_delete_folder_subtree` 通过 `transaction.on_commit(bump_facet_catalog_version)` 同步失效分面缓存、批注/关联校验）及 `.bib` 批量解析预检与导入流水线。
    - `exports.py` 与 `bibliography.py`：统一使用 `parse_author_list` 拆分作者；扩展成果 `HEADERS` 至 15 列（新增「署名角色」「通讯作者」「期刊缩写」，保持「项目组」位于最后一列）并支持 `gbt7714` / `apa` / `ieee` / `ris` / `csljson` / `bibtex` 与年度基金成果汇编导出。
    - `search/`（`__init__.py`、`meili.py`、`lexical.py`、`hybrid.py`、`passages.py`）：以 `Material` 为中心的索引与检索子包。`meili.py` 维护 `_MEILI_SESSION`、`_ensure_index_cached()`、`rebuild_search_index_all`（分布式锁 `teaminfo:search:rebuild_lock` + 临时索引 + keyset 分页 + `/swap-indexes` 原子切换）与中英文同义词；`lexical.py` 提供 `highlight_meili_formatted` 平衡标签高亮、混合/关键词分页与数据库回退；`hybrid.py` 封装可选 Meilisearch 向量混合检索；`passages.py` 提供 `iter_text_chunk_spans(..., default_page_number=...)`（为页数明确为 1 的分页类文档即单页 PDF、OCR 图片与 PDF 预览 Office 文档写入 `page_number=1`，非分页纯文本/Markdown/源码/`.xlsx` 保持 `None`）、`sync_version_text_chunks()`、`get_version_matched_pages()`、`get_material_matched_pages_map()`（单次批量 SQL 查询支持首页命中页码徽章）及 `search_passages_page(..., material_queryset=...)`。
    - `ocr.py`、`preview.py` 与 `tasks.py`：`ocr.py` 按 `http` → `rapidocr` → `tesseract` 链执行 OCR——`_prepare_image_pages()` 对所有 `OCR_IMAGE_EXTENSIONS` 通过 Pillow 进行 `exif_transpose` 并把透明/CMYK/16 位/调色板图像合成白底 RGB PNG 后交由 Tesseract（同步写入单页 `page_count=1`）；`_render_pdf_pages()` 支持批量 `pdftoppm` 失败后的逐页 `-f P -l P` 降级；对有效字符 `< 15` 的阴影/水印扫描页自动触发纯 Pillow `BoxBlur(18)` 背景匀光 + `autocontrast` 与 `>= 220 DPI` + `--psm 6` 局部重渲染抢救。`tasks.py` 的 `_extract_pdf_pages_bounded()` 按页捕获 `pypdf` 流错误并在单页报错或有效字符 `< 30`（含外层 `PdfReader` 失败）时回退 Poppler `pdftotext -enc UTF-8`；`_enrich_office_text_from_preview_pdf()` 仅对 PDF 预览类 Office 格式（`.docx`/`.docm`/`.doc`/`.pptx`/`.ppt`/`.xls`，排除 `.xlsx`）从预览 PDF 补充 `\f` 分页正文与 `page_count`；`preview.py` 维护多格式在线预览、行号代码预览及安全只读压缩包目录树。
    - `folders.py`：`build_folder_path_map` 按层级批量解析目录路径（`O(depth)` 查询替代逐条 `O(N * depth)` 祖先回溯）。
    - `storage_governance.py`：基于 `~Exists`、`iterator(chunk_size=200)` 与预加载引用集合实现的 O(1) 常量查询存储估算与清理，覆盖 `objects/`、历史 `originals/`、`previews/` 与 `thumbnails/`，仅对候选孤儿文件在 `unlink` 前执行单条 TOCTOU 复核。
    - `metadata_schemas.py`、`guide.py`、`skill_bundle.py` 分别维护 7 类科研档案扩展属性（`serialize_extra_metadata_schemas()`）、`/guide/` 缓存渲染与 `nh3` 清洗，以及内置 Skill 离线包确定性构建（`skill_bundle_available()` 强制要求 `SKILL.md`、`teaminfo_cli.py` 与 `teaminfo_mcp.py` 齐全并扫描拦截密钥泄露）。
  - `management/commands/`：`bootstrap_admin`、`configure_search`、`rebuild_search_index`、`gc_storage`、`verify_storage`、`ocr_backfill`、`reindex_pdf_pages`、`run_maintenance`。
  - `search.py` 与 `tasks.py`：向后兼容的薄导入垫片，保留既有的 RQ `library.tasks.*` 队列路径。
  - `static/library/` 与 `templates/`：按页按需加载的模块化 CSS（`app.css` 核心 + `search.css`/`publications.css`/`auth.css`/`account.css`/`detail.css`/`directory.css`/`guide.css`/`upload.css`/`manage.css`）、门控 CSRF `<meta>`、零内联脚本/样式、按页加载的原生 JS 模块（已移除 `workflows.js`）以及离线 Canvas-only PDF.js 阅读器（`vendor/pdfjs/teaminfo-pdf-viewer.mjs`：内置「文内查页」与纯 DOM 命中页码条、「批注当前页」、「复制本页链接」、`localStorage` 阅读进度记忆与重置、聚焦作用域 IME 安全键盘翻页及零 `.style.*` Strict CSP 合规）；详见 [`DESIGN.md`](../../DESIGN.md)。
  - `tests/`：Django 单元与回归测试套件（详见 [`CONTRIBUTING.md`](../../CONTRIBUTING.md)）。
- `skills/teaminfo-library/`：跨平台 Agent Skill 单一事实源（`SKILL.md`、`references/*.md`、`scripts/teaminfo_cli.py`、`scripts/teaminfo_mcp.py` 与跨平台安装脚本 `scripts/install.{py,sh,ps1}`）。
- `.claude-plugin/marketplace.json`：Claude Code 插件市场清单，直接指向 `./skills/teaminfo-library`。
- `docs/guide/`：7 篇中文课题组使用手册（经 `.dockerignore` 例外规则随镜像打包，驱动站内 `/guide/`）。
- `scripts/`：宿主机运维与基准脚本（`_archive_verify.sh` 共享归档安全与清单校验、`backup.sh`、`restore.sh`、`restore-check.sh`、`verify_topology.sh`、`benchmark_scale.py`）。
- `.github/workflows/ci.yml`：CI 门禁流水线，除静态检查、Django 单测与双模式 Playwright/axe-core E2E 外，执行 Agent Skill / CLI / `teaminfo_mcp.py` / `install.py` 校验及 SQLite + PostgreSQL 规模 SQL 预算回归基准（`benchmark_scale.py --assert-sql-budget`）。
- `tests/`：黑盒 Playwright + 自托管 `axe-core` E2E 套件（`tests/e2e/`）与容器拓扑集成测试（`tests/integration/`）。

## 3. 核心领域与存储不变量

### 权限边界与 404 隐匿

- **`ArchiveGroup` 是唯一授权边界**：成员可见资料的条件为所属项目组 `is_active=True`、用户 `is_active=True`，且用户位于 `members` / `managers` 或该组 `is_public=True`；`managers` 隐式拥有所属分组访问与组内管理权限，无需重复加入 `members`。公共分组（`is_public=True`）允许编辑名称与简介，成员范围与启用状态受保护。
- **`MaterialCollection` 不扩展访问权限**：专题合集仅用于跨目录横向聚合，所有查询始终与 `accessible_materials(user)` 取交集。
- **跨组标签与导出过滤一致**：多组共享资料与跨组专题合集在所有 Web 页面、首页筛选参数校验及 CSV/XLSX 导出中，统一按当前用户可见范围过滤标签并拒绝未授权分组推断。
- **负责人管理边界与回收站恢复**：非上传者负责人仅在资料所属全部启用分组均由其负责（且非空）时方可编辑、移动、软删除或从回收站恢复；跨未负责分组的条目由系统管理员处理；彻底粉碎（`purge`）仅限 `staff` / `superuser`。
- **统一 404 隐匿与同级保护**：未授权的资料、目录、上传批次、`/manage/`、`/system/` 与 `/api/v1/` 资源均返回 `404`；普通 `is_staff` 管理员不可编辑、停用、重置密码或吊销其他同级 `is_staff` 与 `superuser` 账号的 PAT（仅允许自助维护本人信息）。
- **结构化审计与公开二次确认**：管理与写入操作均记录脱敏后的 `before` / `after` / `changed_fields` 差异；将私有或无目录资料加入公共组，或存在私有组的成员上传/编辑/移动/批量整理/导入至公共组时，Web 与 `/api/v1/` 均强制要求显式二次确认（`confirm_public`）。
- **公共组发布与建目录分离（Scheme A）**：任何活跃账号均可向启用的公共组发布、移动或归属资料（`can_publish_to_group`），但公共组下新建文件夹仍由 `folders.can_create` 限定为显式成员、负责人或管理员。

### 内容寻址去重与存储治理

在 `DATA_ROOT/files`（`MEDIA_ROOT`）目录下：

- `objects/<sha256[:2]>/<sha256>`：由 `StoredFile` 跟踪的内容寻址二进制对象；`originals/`：历史版本直存文件路径。删除或软删除资料不会删除仍被任何 `MaterialVersion`（含回收站内版本）引用的物理对象；彻底清理后由运维通过 `manage.py gc_storage` 按宽限期与活跃上传窗口以 O(1) 查询回收 `objects/`、`originals/`、`previews/` 与 `thumbnails/` 中未引用的孤儿文件，并通过 `manage.py verify_storage` 校验磁盘 SHA-256 完整性。
- `previews/<material_id>/<version_number>/<uuid>.pdf`：Office 文档经 LibreOffice 转换生成的 PDF 预览缓存。
- `thumbnails/<sha256[:2]>/<sha256>_<w>x<h>.(png|jpg)`：图片缩略图内容寻址原子磁盘缓存（替代 Redis 缓存存储），由 `manage.py gc_storage` 一并统计与回收不再被 `MaterialVersion` 或 `StoredFile` 引用的孤儿缩略图。

### 并发加锁顺序

数据库事务统一遵循规范的 `select_for_update()` 加锁顺序以避免死锁：

`ArchiveGroup` → `Folder`（祖先目录优先于子目录）→ `Material` → `MaterialVersion`

`Folder` 通过部分唯一约束保障同一项目组下同级活跃目录名不重复（大小写不敏感）。

## 4. 关键路由与可观测性端点

- **系统管理中心**：`/manage/`（含成员、项目组、专题合集、分类、期刊与 `/manage/audit/` 审计日志中心）；`/admin/` 仅作底层维护入口。
- **业务路由**：`/`、`/workspace/starred/`、`/workspace/recent/`、`/filters/saved/`、`/login/`、`/logout/`、`/password/change/`、`/account/`、`/account/agent-skill/`（及离线包与 `SHA256SUMS`）、`/guide/`、`/guide/<slug>/`、`/upload/`、`/batches/<id>/`、`/my/uploads/`、`/projects/`、`/projects/<id>/files/`、`/publications/`、`/publications/import-bib/`、`/recycle-bin/`。
- **Agent REST API**：`/api/v1/*`（无状态 Bearer PAT 鉴权，详见第 6 节）。
- **健康检查、可观测性与详情页预览**：`GET /health/`、`GET /health/live`、`GET /health/ready` 与 `/metrics`；`GET /system/`（管理员可见，展示磁盘容量、去重体积、队列状态、Meilisearch 索引漂移、最近备份状态 `backup-status/status.json` 并提供超时恢复与重建索引操作）；Web 端 PDF 阅读器页码匹配接口 `GET /materials/<id>/preview/page-matches/`（严格 ACL + 404 隐匿）。

## 5. 性能与容量基线

- **查询预算、正文减负、SARGable 索引与零停机重建**：首页通过两步轻量分页水合、30s 信号失效分面缓存（目录删除/批量移动/目录批量操作均经 `transaction.on_commit(bump_facet_catalog_version)` 同步刷新）、Meilisearch `_formatted` 平衡 `<mark class="search-hl">` 摘录直出与 `MaterialTextChunk` GIN 索引控制在 `12`–`15` 次查询内完成；全链路列表/详情/上传批次/批注/版本恢复/入队失败回退与快捷预览统一 `.defer("extracted_text")`（详情页切换「已提取全文」时再按需请求或通过 `?view=text` 渲染）；全部日期与年份筛选使用 `local_date_range_bounds` / `year_date_bounds` 配合 `pub_date_idx` 实现 SARGable 索引命中；后台列表、回收站与审计中心全部实施服务端检索分页；Meilisearch 索引任务与全量重建统一投递独立 `"search"` RQ 队列，批量写入受条数（`50`）与单次 UTF-8 序列化字节预算（`MEILI_MAX_BATCH_BYTES = 20 MiB`）双重约束，并通过 `teaminfo:search:rebuild_lock` 分布式锁 + 临时索引 + keyset 分页 + 增量窗口重放 + `/swap-indexes` 原子切换实现零停机重建；Web 与 API 下载/预览对 `120s` 预热窗口内的 `start > 0` 续传实施 `60` 次配额审计去重（未预热冷 `Range` 仍强制审计），`force=True` 重处理后通过 `transaction.on_commit` 自动清理无引用旧预览文件。
- **流式打包与导出实测**：500 文件（约 500 MiB）目录流式 ZIP 耗时约 `2.5–3.6s`（峰值 RSS `~77–79 MiB`）；2,000 条成果导出约 `1.6–2.2s`（XLSX）与 `0.6s`（CSV）。
- **关键上限**：单文件 `100 MB`、单批次 `1 GB` / `500` 文件、前端分片阈值 `50` 文件 / `200 MB`、文本预览 `2 MB`、CSV 预览 `500` 行 / `100` 列、ZIP 目录树预览 `500` 条目（后台说明文件索引上限 `128 KiB` / 压缩比 `<= 100`）、预览限流 `120` 次 / `60s`、Meilisearch 最大命中 `50,000`、上传路径最长 `2048` 字符且最多嵌套 `20` 层、批量资料 ZIP 上限 `200` 条 / `1 GB`、目录 ZIP 上限 `2,000` 条 / `1 GB`、批量目录选择上限 `100` 个、Nginx `client_max_body_size 1050m`。

## 6. AI Agent 分层接入架构

为避免 AI Agent 爬取 HTML 页面、复用浏览器 Cookie 或绕过权限与乐观锁边界，系统采用三层解耦架构：

```text
跨平台 Skill 分发层（skills/teaminfo-library/）
├── 渠道 1：npx skills add ... -> ~/.agents/skills/teaminfo-library/
├── 渠道 2：/account/agent-skill/bundle.{tar.gz,zip} + SHA256SUMS + install.{py,sh,ps1}（强制校验/防炸弹/回滚）
└── 渠道 3：.claude-plugin/marketplace.json（及可选薄 MCP Stdio 适配层 teaminfo_mcp.py）
      │ 通过 python3 显式调用（CLI 或 JSON-RPC 2.0 MCP stdio）
      ▼
本地命令行层（skills/teaminfo-library/scripts/teaminfo_cli.py，纯 Python 3.9+ 标准库）
├── 凭证优先级：TEAMINFO_URL / TEAMINFO_TOKEN > ~/.config/teaminfo/config.json（0600）
├── 传输与安全护栏：--ca-bundle、拒绝 3xx 重定向、有界连接池、上传前 SHA-256 查重与纯元数据 dry-run、正文切片 <= 50,000
└── 稳定退出码：0 成功、2 参数/兼容错误、3 认证/权限不足、4 不存在、5 冲突、6 网络/限流（上限 3 次/5s 退避）
      │ Authorization: Bearer ti_pat_<prefix>_<secret>
      ▼
服务端接口层（/api/v1/*，library/api/）
├── 鉴权：PersonalAccessToken SHA-256 哈希、read/write/delete 权限域与可选 allowed_groups 分组收窄
├── 边界：禁止 ?token= 与 Session 回退、可选 AGENT_API_ALLOWED_CIDRS、单令牌 429 限流
├── 领域：ArchiveGroup 404 隐匿、expected_updated_at 409 乐观锁、仅软删除（无永久清理）
└── 审计：AuditLog（记录 source="agent_api"、token_prefix 与客户端 IP）
```

### 6.1 PAT 安全模型与接口不变量

- **令牌格式与生命周期**：采用 `ti_pat_<8位十六进制前缀>_<32+位随机密钥>`；数据库仅存 `prefix` 与 SHA-256 `token_hash`（常量时间比对），明文仅在创建时展示一次（`Cache-Control: private, no-store`）。单用户同时有效 PAT 上限为 `MAX_ACTIVE_PATS_PER_USER`（默认 `50`）；管理员重置密码或停用成员账号均强制吊销名下全部有效 PAT；成员自行改密默认勾选吊销既有 PAT。
- **权限域与分组收窄**：支持 `read`（默认）、`write`、`delete` 三级权限域及可选 `allowed_groups` 分组收窄（留空兼容账号全部分组，非空则对含管理员在内的所有端点严格取有效交集，分组停用时 fail-closed）。缺少令牌权限域返回 `403 SCOPE_INSUFFICIENT`，缺少对象/分组角色或超出 `allowed_groups` 返回 `403 PERMISSION_DENIED`。
- **查库前 IP 失败限流与统一 JSON 错误信封**：`_authenticate_agent_request` 在查询数据库前按来源 IP 拦截高频鉴权失败（`AGENT_API_IP_FAIL_LIMIT=30` / `60s`）；`AgentAPIMiddleware` 与 Nginx `@api_rate_limited` 确保 `/api/v1/` 下所有错误（含 `400`/`401`/`403`/`404`/`405`/`413`/`429`/`5xx`）统一返回 `{"error": {"code", "message", "details"}}` 并附带 `Cache-Control: private, no-store` 与 `X-Content-Type-Options: nosniff`，核心错误码包括 `AUTH_INVALID`（401）、`SCOPE_INSUFFICIENT`（403）、`PERMISSION_DENIED`（403）、`NOT_FOUND`（404）、`VALIDATION_ERROR`（400）、`CONFLICT_OPTIMISTIC_LOCK`（409，附 `details.latest`）、`HASH_DUPLICATE`（409）、`PAYLOAD_TOO_LARGE`（413）与 `RATE_LIMITED`（429）。
- **乐观锁与软删除红线**：资料更新、版本替换、目录编辑与 `batch-organize` 均强制校验 `expected_updated_at`；删除端点仅移入回收站并配套 `/restore/` 撤回，`/api/v1/` 永不暴露永久清理接口（`hard_purge_exposed: false`）。

### 6.2 `/api/v1/` 端点清单（75 条开放路径，93 个 HTTP 操作；以下列出核心代表端点）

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

### 6.3 薄 MCP Stdio 适配层（`teaminfo_mcp.py`）

- **传输与凭证边界**：`skills/teaminfo-library/scripts/teaminfo_mcp.py` 为零第三方依赖的 Python 3.9+ 标准库 MCP 服务端（JSON-RPC 2.0，协议版本 `2024-11-05`），仅经 `stdin`/`stdout` 收发 JSON-RPC 消息，诊断信息仅输出至 `stderr`；凭证仅从环境变量或 `0600` 配置文件读取，全量 76 个工具的 `inputSchema` 均严禁定义 `token` 或 `hard_purge` 入参，并自动对响应及错误中的 `ti_pat_*` 字面量进行 `[REDACTED]` 脱敏。
- **安全透传与错误映射**：严格以子进程形式委托 `teaminfo_cli.py --json` 执行（覆盖自发现、检索/分片阅读/引用、SHA-256 查重/上传/更新/批量整理/BibTeX 导入、批注/关联与软删除/恢复），保持 `limit <= 50000`、`teaminfo_organize_materials` 与 `teaminfo_bib_import` 默认 `dry_run=true`、强制 `expected_updated_at`、404 隐匿以及零永久清理工具暴露，并将 CLI 非零退出码 `2/3/4/5/6` 统一映射为 MCP `isError: true` 结构化载荷 `{code, message, details, exit_code}`。

## 7. 历史规格归档

项目初期原始需求与方案文档集中归档在 [`docs/specs/README.md`](../specs/README.md)，仅供设计溯源参考。
