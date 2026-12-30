# 系统架构说明

DataManage（TeamInfo）是面向课题组内网的服务端渲染（SSR）Django 5.2 LTS 单体应用，提供分级项目目录、内容寻址去重存储、多格式安全预览、中文全文检索、学术成果协同、站内使用手册以及面向 AI Agent 的分层规范接口。

部署与升级请看[运维指南](deployment.md)。维护者可按任务跳转到[运行拓扑](#1-运行拓扑)、[代码职责](#2-代码目录与模块职责)、[权限与存储](#3-核心领域与存储不变量)、[AI 接口](#6-ai-agent-分层接入架构)或[科研协作](#8-科研协作与权限投影)。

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
                              ├── Redis 7.4-alpine     （redis: noeviction 专用于 RQ 队列；redis-cache: allkeys-lru 专用于 Django 缓存）
                              └── 共享文件卷（HOST_DATA_ROOT/files -> /app/data/files）+ backup-status:ro
                                      ▲
worker（manage.py rqworker search notifications default ocr，stop_grace_period 120s，非 root 用户 appuser UID 10001；可选 scaled profile 增配 worker-heavy 消费 default ocr）
   └── LibreOffice Writer/Impress/Calc + poppler-utils（pdftotext/pdftoppm/pdfinfo）+ tesseract-ocr（chi_sim/eng）+ 7zip/bsdtar + pypdf + Pillow + nh3
maintenance（按需启用 --profile maintenance，基于 target: web，支持 SIGTERM 优雅退出与心跳 healthcheck，定期执行 manage.py run_maintenance）
```

- `backend` 网络设置为 `internal: true`，PostgreSQL、Redis 与 Meilisearch 均不向宿主机暴露端口；如需 `web`/`worker`/`maintenance` 访问内网 OIDC/LDAP/SMTP/Webhook/OCR/ClamAV，可叠加 [`compose.egress.yaml`](../../compose.egress.yaml) 挂载 `egress` 网络。
- `web`（多阶段 `target: web`，继承 `base` 保留同步必需的 `7zip`、`libarchive-tools` 与 `fonts-noto-cjk`，不含 LibreOffice、Tesseract 与 Poppler）与 `worker`（多阶段 `target: worker`，包含 LibreOffice、`poppler-utils` 与 `tesseract-ocr*`）均以非 root 用户 `appuser`（UID `10001`）运行，并启用 `pip install --require-hashes` 与基础镜像摘要固定；多用户宿主机上 `HOST_DATA_ROOT/files` 仅向 UID `10001`（`rwX`）与 Nginx UID `101`（`rX`）开放访问（详见 [`deployment.md`](deployment.md)）。

### 本地开发拓扑

入口见 [`run-local.sh`](../../run-local.sh) 与 [`.env.local.example`](../../.env.local.example)：

- 默认使用 SQLite（`SQLITE_PATH`）、进程内同步文件处理（`DEV_SYNC_FILE_PROCESSING=1`）和数据库回退检索（`MEILI_ENABLED=0`），仅需 Python 3.13 虚拟环境即可运行；如需本地预览 Office 转 PDF，额外安装系统 `libreoffice` 即可。

## 2. 代码目录与模块职责

- `config/`
  - `settings.py`：环境变量驱动的数据库（PostgreSQL 启用 `CONN_HEALTH_CHECKS`；SQLite 配置 `timeout=15` 与 `transaction_mode="IMMEDIATE"`，并由 `LibraryConfig.ready()` 注入连接 PRAGMA）、缓存（默认由独立 `redis-cache` 服务承载 `RedisCache` 避免 `noeviction` RQ 队列受影响，未设 `REDIS_CACHE_HOST` 时基于 `REDIS_URL` 自动派生 `/1` 库，配置 1s Socket 超时与 `retry_on_timeout=False`；非测试态、有效端口且非同步开发模式或显式 `CACHE_BACKEND=redis` 时启用 `RedisCache`，否则回退 `LocMemCache`）、`RQ_QUEUES`（`search`、`notifications`、`default` 与 `ocr` 四个独立队列隔离轻重任务）、存储路径、HTTPS 与代理安全、上传/预览/分片配额阈值、Agent API 配置（`MAX_ACTIVE_PATS_PER_USER=50`、`AGENT_API_IP_FAIL_LIMIT=30`、`AGENT_API_IP_FAIL_WINDOW_SECONDS=60`）、Meilisearch（含 `MEILI_CB_FAILURE_THRESHOLD`、`MEILI_CB_OPEN_SECONDS`、`MEILI_CB_FAILURE_WINDOW_SECONDS`）、OIDC/LDAP/TOTP/ClamAV/Webhook、科研工作流开关（`ENABLE_EXTERNAL_METADATA_ENRICHER=0`、`REVIEW_DUE_SOON_DAYS`、`RESEARCH_STATS_CACHE_TTL`）、日志配置，以及限定仅在 `TESTING`/`DEBUG` 生效的快速密码哈希。
  - `apps.py`：`LibraryConfig.ready()` 注册 `connection_created` 钩子（为 SQLite 依次设置 `busy_timeout=15000`、`synchronous=NORMAL`、`foreign_keys=ON` 及非内存库 `journal_mode=WAL`）、`UserAccountState` `post_save`/`post_delete` 密码状态缓存双阶段（立即 + `transaction.on_commit`）失效信号、分面缓存失效信号（覆盖 `Material`、`Folder`、`FolderTemplate`、`ArchiveGroup`、`GroupMembership`、`Journal`、`MaterialCategory`、`PublicationMetadata`、`Tag`、`MaterialVersion` 仅限创建/删除或 `extension` 变更、指定 `User` 资料字段与 `Material.groups`/`tag_items`/`ArchiveGroup.members`/`managers` M2M 变更——登录 `last_login` 更新不失效首页分面缓存），以及 `Notification` `post_save`/`post_delete` 双阶段未读数缓存失效信号。
  - `urls.py`：挂载 Django Admin（`/admin/`）、Agent REST API（`/api/v1/` → `library.api.urls`）及主应用路由（`/` → `library.urls`）。
- `library/`
  - `data/journal_rankings.json`：内置离线期刊/会议分级参考库（`CCF-6th & CAS-2025 Builtin Reference`，131 条 CCF A/B/C 与中科院分区/Top/ISSN/会议系列别名条目），纯内网离线可用。
  - `models.py`：核心领域模型（含 `ArchiveGroup`、`GroupMembership`、`Tag`、`MaterialCategory`、`Journal`、`MaterialCollection`、`CollectionItem`、`FolderTemplate`、`UploadBatch`、`ChunkedUploadSession`、`StoredFile`、`Folder`、`Material`、`MaterialVersion`、`MaterialTextChunk`、`UploadBatchItem`、`PublicationMetadata`、`UserAccountState`、`ExternalIdentity`、`UserTOTPDevice`、`UserSession`、`ExternalShareLink`、`Notification`、`NotificationWebhook`、`SearchSynonym`、`AuditLog`、`StarredMaterial`、`RecentMaterialAccess`、`SavedFilter`、`MaterialAnnotation`、`MaterialRelation`、`PersonalAccessToken`），对应增量迁移 `0001`–`0031`（保留 `0001`–`0017` 历史基线不可变；`0018`–`0029` 依次涵盖发布日期索引、`version_label`/`change_note`、四级分组角色与成员回填、`Tag` 模型、职责分离 `security_role`、2FA/会话、期刊计量与 OCR 元数据、审阅截止期/通知/同义词、页码索引、密级/外链/分片上传过渡态、密钥加密存储与 `ExternalIdentity`、数据库唯一性/完整性约束、跨设备续读与作用域已存筛选、`Journal` 别名/`is_top`/分级来源字段及 `ArchiveGroup.publication_author_rules` 默认作者匹配规则 JSON 字段）。`MaterialRelation.relation_pairs_for` 预加载双方 `uploaded_by` 并延迟 `extracted_text`。
  - `api/`：版本化 Agent REST API（`/api/v1/`）
    - `auth.py`：Bearer PAT 解析（`ti_pat_<8hex>_<secret>`）、单次 `select_related("user", "user__account_state")` 鉴权、鉴权全部通过后再按需预取 `allowed_groups`、可选 `allowed_cidrs` 校验、`last_used_at` ≥60s 节流更新、URL 令牌与 Session 回退拦截、`AGENT_API_ALLOWED_CIDRS` 网段校验、查库前来源 IP 连续失败限流（`AGENT_API_IP_FAIL_LIMIT` / `AGENT_API_IP_FAIL_WINDOW_SECONDS`，达阈值零数据库查询返 `429 RATE_LIMITED`）、单令牌限流（`429 + Retry-After`）与统一 JSON 错误信封。
    - `serializers.py`：能力自发现、`/me/`、资料（支持按 `fields` 裁剪跳过 `folder` 路径计算与 `extracted_text` 延迟）、目录、版本、批注、关联、已存筛选与成果（含 `cas_partition`/`ccf_rank`/`year_from`/`year_to`）序列化器。
    - `views_discovery.py`：`GET /api/v1/capabilities/`（暴露 `author_roles` 与 `extra_metadata_schemas` 供 Agent 自发现校验）、`GET /api/v1/me/`、`GET /api/v1/openapi.json`。
    - `views_read/`：由原单体 `views_read.py` 拆分的只读视图包（`__init__.py`、`_common.py`、`materials.py`、`publications.py`、`journals.py`、`workspace.py`、`archives_diff.py`），通过 `_pkg_attr` 保持全部测试补丁接缝；提供检索（复用 `services/material_query.py`，支持 `search_materials_page(..., clamp_page=False)` 分页下推、`updated_at`/`-updated_at` 排序、`unclassified`/`unspecified` 筛选与 `_formatted` 摘录复用）、段落检索（`/api/v1/search/passages/` 复用 `search_passages_page()` 与 PostgreSQL `ts_rank_cd`）、文内页码匹配（`/api/v1/materials/<id>/preview/page-matches/`）、多格式归档成员清单与单成员下载（`/api/v1/materials/<id>/zip-entries/` 与 `zip-entries/download/` 复用 `archives.py` 支持 `.zip`/`.tar*`/`.7z`/`.rar`）、相似资料与 1–2 跳关系图谱、详情、待核对建议元数据队列（`/api/v1/materials/suggested-metadata/`）、期刊分级查询与表格导出（`/api/v1/journals/`、`/api/v1/journals/io/`）、基于数据库 `Length`/`Substr` 切片的全文分页接口、流式下载（与 Web 共享 `Range` 断点续传审计配额）、目录树、工作台、通知列表、分片上传状态、带 `scope` 的已存筛选与成果引文导出/可配置汇编（`/api/v1/publications/compile/`）；全链路列表/详情/下载视图均 `.defer("extracted_text")`。
    - `views_shares.py`、`views_notes.py`、`views_reading.py`、`views_stats.py`：分别提供外链分享 CRUD/revoke（`/api/v1/materials/<id>/shares/`）、Markdown 笔记导出（`/api/v1/materials/<id>/notes/` 与 `/api/v1/collections/<id>/notes/`）、跨设备阅读进度同步（`/api/v1/materials/<id>/reading-progress/`）与 ACL 隔离的科研统计（`/api/v1/stats/research/`）。
    - `views_write/`：写操作视图包（`__init__.py`、`_common.py`、`materials/` 子包、`batch.py`、`folders.py`、`annotations.py`、`relations.py`、`filters.py`、`collections.py`、`groups.py`、`journals.py`、`tags.py`、`notifications.py`、`publications.py`、`publications_match.py`），通过 `_pkg_attr` 动态查找保持全部既有测试补丁接缝；提供哈希查重、上传（支持 `dry_run` `file_manifests` 预检与 2 GiB 分片断点续传）、版本替换/回滚/重试/元信息采纳/单文件 PDF 强制重提 OCR（`reextract`）/转 ZIP、待核对建议元数据审校（`suggested-metadata/review/`）、原子批量整理与审阅指派（`batch-organize` 支持 `lifecycle_status`/`assigned_reviewer`/`due_date`/`due_note`）、全批原子可选批量元数据更新（`atomic`）、目录管理、现有项目目录模板应用与必交目录缺口补齐（`apply-template`/`backfill-template`）、无附件与替换模式成果批量 PDF 配对（`/api/v1/publications/match-pdfs/`）、期刊分级增改停用/离线同步/重复合并/CSV-XLSX 导入（`journals/`、`sync/`、`merge/`、`io/`）、星标/已存筛选/批注/关联/BibTeX 导入，以及仅软删除与恢复（零永久清理端点）；全部写端点同步执行 `is_unrestricted_staff` 与 `is_folder_tree_locked` 守卫。
    - `openapi.py` 与 `urls.py`：OpenAPI 3.1 契约生成器，与全部 **95 条路径（119 个 HTTP 操作）**保持测试同步。
  - `permissions.py`：`ArchiveGroup` 授权谓词（`accessible_groups`、`accessible_materials`、`can_publish_to_group`、`can_manage_material`、`manageable_groups`、`accessible_collections`、`token_allowed_group_id_set`、`is_restricted_security_role`、`is_unrestricted_staff`）与递归目录锁守卫（`folders.py::is_folder_tree_locked`）；限制 `ops_admin` / `auditor` 即使具备 `is_staff=True` 也绝不获得 `ROLE_MANAGER` 或业务写权限；采用发布与建目录权责分离——`can_publish_to_group` 治理向启用公共组发布/移动/编辑资料（需配合 `confirm_public` 二次确认与 PAT `allowed_groups` 交集），而新建目录仍由 `services/folders.py::can_create` 严格限定为成员/负责人/管理员；对携带 `allowed_groups` 的 PAT 在管理员短路前优先实施交集收敛。
  - `forms.py`：认证、上传、元数据、改密（含默认勾选的既有 PAT 吊销选项）、令牌创建（支持可选分组收窄与 `MAX_ACTIVE_PATS_PER_USER` 上限校验）、BibTeX 导入及管理中心表单，内置主键边界校验。
  - `middleware.py` 与 `context_processors.py`：`StrictCSPMiddleware`（请求级 nonce、安全响应头）、`AgentAPIMiddleware`（将 `/api/v1/` 非 JSON `400`/`401`/`403`/`404`/`405`/`413`/`429`/`5xx` 统一封装为标准 JSON 错误信封并保留 `Retry-After`）、`PasswordChangeRequiredMiddleware`（对 `/health/`、`/favicon.ico` 与 `/api/v1/` 走零数据库/零会话快速通道，保留 `/logout/` 状态计算，其余路径使用 `must_change_pw:v1:{user_id}` 60s 信号失效缓存）及 `account_flags` 上下文处理器（含 Redis 断连降级容错的未读通知数）。
  - `views/`：按业务领域拆分的 Web 视图包（经 `library/views/__init__.py` 统一导出）：
    - `auth.py`：登录限流（优先基于已索引的 `AuditLog.remote_ip` 查询）、可信代理 IP 解析、强制改密、2FA（6 位码快速失败）、OIDC（PKCE + JWKS + `ExternalIdentity`）/LDAP（StartTLS）、个人设置与 PAT 管理（`/account/`）、Agent 与 Skill 引导及离线包下载（`/account/agent-skill/`）。
    - `search.py`：首页 `/` 检索、筛选（含 `cas_partition`/`ccf_rank`/`year_from`/`year_to` 及 `unclassified`/`unspecified` 缺项过滤）、排序与按 `scope` 隔离的已存筛选——含关键词时默认按 `relevance` 排序并允许 `updated_at`/`-updated_at` 排序；查询筛选统一委托至 `services/material_query.py::apply_material_queryset_filters`；支持 Meilisearch 分页下推、PostgreSQL `MaterialTextChunk` `ts_rank_cd` 数据库排序与回退、首页检索模式透明提示（`hybrid_reranked` / `postgres_fallback` / 熔断提示）、「命中第 N 页」批量解析及 SSR **「按段落（`view=passages`）」**视图。
    - `workspace.py`：星标切换、`/workbench/` 个人工作台（含跨设备续读位置展示与审阅截止期提醒）、`/workspace/starred/`、`/workspace/recent/`（叠加 PDF `读至第 N 页 · 续读` 徽章）、`/filters/saved/` 与快捷搜索。
    - `uploads/`：由原单体 `uploads.py` 拆分的上传视图包（`__init__.py`、`_helpers.py`、`standard.py`、`batches.py`、`bibtex.py`、`chunked.py`），负责统一文件/整文件夹上传、2 GiB 可断点续传分片上传、批次详情/状态轮询与批量 BibTeX 导入。
    - `materials/`：由原单体 `materials.py` 拆分的资料视图包（`__init__.py`、`_helpers.py`、`detail.py`、`mutations.py`、`recycle_bin.py`、`collab.py`、`metadata.py`），负责详情与预览工作区（调用 `services/graph.py` 保留 `preloaded_pairs` 零额外 SQL 路径；展示文本来源/OCR 统计摘要与单文件 `reextract_material` 重提入口）、版本替换/编辑/锁定/流转乐观锁、回收站恢复与彻底清理、批注/关联、外链管理、元数据采纳/DOI-arXiv 全字段外部回写/转 ZIP 与单资料状态轮询。
    - `suggested_metadata.py`：集中待核对建议元数据审校队列（`/materials/suggested-metadata/`），强制仅填空白字段、校验 `expected_updated_at` 乐观锁与归档锁定边界并拦截 `ops_admin`/`auditor`。
    - `notes.py`、`reading_progress.py`、`publications_match.py`、`stats.py`：分别提供单篇/合集 Markdown 阅读笔记导出（`notes.md`）、跨设备续读进度同步、无附件与替换模式（`mode=unattached|replace_existing`）书目批量拖拽 PDF 智能匹配向导（`/publications/match-pdfs/`）以及 ACL 隔离、全图表/图例可点击下钻至成果库/首页/期刊库的科研统计看板（`/publications/stats/`）。
    - `files.py`：授权下载、速率受限缩略图（`material_thumbnail` 返回 `Cache-Control: private, max-age=300`）、独立全文懒加载端点 `/materials/<id>/preview/text/`、PDF 文内页码匹配端点 `GET /materials/<id>/preview/page-matches/`、KaTeX/Mermaid 沙箱帧（`preview_diagram_frame`）与多格式在线预览（Quick Preview `fragment=1`、`Range`、`ETag`/`304`、`X-Accel-Redirect`、高密分组流式低内存 PDF 动态水印 `X-Watermark-Applied: 1`）。
    - `directories.py`：项目目录树、目录检索、增改移删（含 `is_folder_tree_locked` 递归锁与乐观锁）、现有项目 `FolderTemplate` 预览/关联复用/必交目录缺口补齐（`apply_group_folder_template` / `backfill_group_folder_template`）、跨项目及公共组确认移动、目录 ZIP 下载与按批次恢复。
    - `projects.py` 负责项目列表、项目概览和 `/projects/<group_id>/files/list/` 文件清单。保留 `views.projects` 对外入口和原有路由名称。
    - `workflows.py`：历史版本恢复、批量资料操作（含批量流转状态与指派审阅人/截止日期）、成果目录（全链路接入 `cas_partition`/`ccf_rank`/`year_from`/`year_to` 与 `unclassified`/`unspecified` 筛选、分布芯片、作者署名角色智能预填预览 `infer_author_role`、批量笔记导出/DOI 补全/署名角色设置/标签合集整理、`PUBLICATION_EXPORT_MAX_ROWS` 及 `xlsx`/`csv`/`bib`/`gbt7714`/`apa` 导出）与交互式成果汇编配置页（`/publications/compile/`，`?download=1` 直下）。
    - `management.py`、`notifications.py`：自有 `/manage/` 管理中心（成员/分组含密级徽章与名称不匹配告警/合集/分类/期刊含离线分级同步与重复合并及 CSV-XLSX 导入导出/同义词/标签/目录模板/支持 `atomic` 全批原子回滚的批量元数据 `/manage/bulk-metadata/` 与 `/manage/audit/` 审计日志中心）及支持编辑、`clear_secret`、`test_ping` 连通测试与项目组严格隔离的 `/manage/webhooks/`。
    - `system.py`：`/health/`、`/health/live`、`/health/ready`（含非阻塞 `redis_cache` 观测探针）、`/metrics`（Prometheus 指标采集严禁抓取线程同步 `os.walk` 扫盘，补充 HTTP 状态/延迟、RQ 队列耗时/失败率、OCR/LibreOffice 失败率与 Redis `rq`/`cache` 内存指标，配套 `deploy/monitoring/prometheus_alerts.yml`）与 `/system/` 运行诊断（展示 7 类孤儿存储明细、`redis-cache` 状态、严格脱敏的 8 模块只读配置生效总览矩阵、语义向量覆盖率、队列状态、Meilisearch 索引漂移、最近备份 `status.json`，并向非审计员运维/管理员提供带 `confirm_ops=1` 二次确认的 `gc_storage`、`reindex_pdf_pages` 与 `ocr_backfill` 受控运维触发入口，严格拦截 `auditor` 写操作返回 `403`）。
    - `guide.py`：登录受保护的站内使用手册门户（`/guide/`、`/guide/<slug>/`）。
    - `_helpers.py`：公共审计辅助、权限装饰器、带队列背压（`RQ_MAX_QUEUE_DEPTH`）和超时控制的任务入队封装及测试桥接器。
  - `services/`：领域服务模块，核心大型模块已按内聚职责拆包并保留顶层兼容导出与 `_pkg_attr` 接缝：
    - `material_ops/`（`__init__.py`、`_common.py`、`lifecycle.py`、`organize.py`、`governance.py`）、`preview/`（`__init__.py`、`constants.py`、`archives.py`、`media.py`、`markdown_code.py`、`tables_ipynb.py`、`context.py`）、`search/`（`__init__.py`、`meili.py`、`lexical.py`、`hybrid.py`、`passages.py`）。
    - `graph.py`：从原 `materials.py` 抽离并统一的 1–2 跳关系图谱服务（提供 `build_1hop_relation_graph_from_pairs` 与 `preloaded_pairs` 零额外 SQL 短路）。
    - `material_query.py`、`bib_import.py`、`journal_rankings.py`、`publication_compile.py`、`uploads.py`、`ocr.py`、`archives.py`、`watermark.py`、`shares.py`、`content_security.py`、`crypto.py`、`oidc_ldap.py`、`totp.py`、`notifications.py`、`diff.py`、`metadata_extract.py`、`metadata_schemas.py`、`stats.py`、`telemetry.py`、`storage_governance.py`、`audit.py`、`skill_bundle.py`、`guide.py`、`folders.py`、`exports.py`、`bibliography.py`、`tasks.py`、`validation.py`。
    - 其中：`journal_rankings.py` 提供离线分级库匹配、会议系列届次规范化（`normalize_conference_series_name`）、重复聚类检测与原子合并（`merge_journals`）及 CSV/XLSX 公式/炸弹安全导入导出；`publication_compile.py` 提供汇编规模估算与可配置 ZIP 构建；`watermark.py` 采用文件路径流式读写（ASCII 走轻量 PDF Form XObject，CJK 回退单份共享平铺 Stamp XObject 与短时磁盘缓存，优雅容错加密 PDF）；`exports.py` 对已压缩媒体（`.pdf`/`.jpg`/`.png`/`.webp`/`.zip`/`.docx`）使用 `ZIP_STORED` 并支持合集可选 `NOTES.md`；`diff.py` 合并为单遍 `SequenceMatcher`；`preview/markdown_code.py` 采用线性围栏状态机消除 `O(N²)` 正则与多线程 PIL 全局状态竞争；`ocr.py` 实行逐页低文本选择性 OCR 与整篇 `deadline` 控制；`metadata_extract.py` 含默认关闭的外部 DOI/arXiv 全字段补全器与参考文献 `cites` 推荐；`storage_governance.py` 全覆盖 `objects/`、`originals/`、`previews/`、`thumbnails/` 与 `tiff_pages/`。
  - `management/commands/`：`bootstrap_admin`、`configure_search`、`rebuild_search_index`、`sync_journal_rankings`、`gc_storage`、`verify_storage`、`ocr_backfill`、`reindex_pdf_pages`、`run_maintenance`、`rotate_totp_keys`。
  - `search.py` 与 `tasks.py`：向后兼容的薄导入垫片，保留既有的 RQ `library.tasks.*` 队列路径。
  - `static/library/` 与 `templates/`：按 `@layer` 拆分的 CSS（`app.css` + `app-overlays.css` + `app-widgets.css` 及按页样式含 `stats.css`）、拆分的 JS（`upload-hasher.js` + `upload-chunked.js` + `upload-queue.js`、`publications-match.js` 等）、`templates/library/partials/detail_*.html` 局部模板、离线自托管资产清单 `vendor/VENDOR_MANIFEST.json`（179 文件 SHA-256），以及升级后的离线 Canvas-only PDF.js 阅读器（`vendor/pdfjs/teaminfo-pdf-viewer.mjs`：Strict-CSP 叠加 `<canvas>` 命中高亮、可复制文本摘录抽屉、90° 旋转、虚拟化连续滚动、缩略图侧栏、批注数量徽章、跨设备续读进度同步及无 JS 服务端兜底）；详见 [`DESIGN.md`](../../DESIGN.md)。
  - `tests/`：Django 单元与回归测试套件（详见 [`CONTRIBUTING.md`](../../CONTRIBUTING.md)）。
- `skills/teaminfo-library/`：跨平台 Agent Skill 单一事实源（`SKILL.md`、`references/*.md`、`scripts/teaminfo_cli.py`、`scripts/teaminfo_mcp.py` 与跨平台安装脚本 `scripts/install.{py,sh,ps1}`）。
- `.claude-plugin/marketplace.json`：Claude Code 插件市场清单，直接指向 `./skills/teaminfo-library`。
- `docs/guide/`：7 篇中文课题组使用手册（经 `.dockerignore` 例外规则随镜像打包，驱动站内 `/guide/`）。
- `scripts/`：宿主机运维与基准脚本（`_archive_verify.sh` 共享归档安全与清单校验、`backup.sh`、`restore.sh`、`restore-check.sh`、`verify_topology.sh`、`benchmark_scale.py`）。
- `.github/workflows/ci.yml`：CI 门禁流水线，除静态检查、Django 单测与双模式 Playwright/axe-core E2E 外，执行 Agent Skill / CLI / `teaminfo_mcp.py` / `install.py` 校验及 SQLite + PostgreSQL 规模 SQL 预算回归基准（`benchmark_scale.py --assert-sql-budget`）。
- `tests/`：黑盒 Playwright + 自托管 `axe-core` E2E 套件（`tests/e2e/`）与容器拓扑集成测试（`tests/integration/`）。

### 手册渲染与搜索

`library/views/guide.py` 校验登录状态并选择章节。`library/services/guide.py` 根据章名表读取同一份 Markdown，生成目录、重写相对链接、清理 HTML，再按文件时间和大小缓存。二、三级标题依次获得 `sec-N` 锚点。

`/guide/?q=…` 仅搜索手册。空白分开的关键词必须全部出现在同一小节的标题和正文范围内。章节标题、摘要和开头说明共同对应章首。页面按相关性显示最多 24 条，多取一条判断是否需要提示缩小搜索范围。手册不查询项目内容，也不依赖 Meilisearch。

## 3. 核心领域与存储不变量

### 权限边界与 404 隐匿

- **`ArchiveGroup` 是唯一授权边界**：成员可见资料的条件为所属项目组 `is_active=True`、用户 `is_active=True`，且用户位于 `members` / `managers` 或该组 `is_public=True`；`managers` 隐式拥有所属分组访问与组内管理权限，无需重复加入 `members`。公共分组（`is_public=True`）允许编辑名称与简介，成员范围与启用状态受保护。
- **`MaterialCollection` 不扩展访问权限**：专题合集仅用于跨目录横向聚合，所有查询始终与 `accessible_materials(user)` 取交集。
- **跨组标签与导出过滤一致**：多组共享资料与跨组专题合集在所有 Web 页面、首页筛选参数校验及 CSV/XLSX 导出中，统一按当前用户可见范围过滤标签并拒绝未授权分组推断。
- **负责人管理边界与回收站恢复**：非上传者负责人仅在资料所属全部启用分组均由其负责（且非空）时方可编辑、移动、软删除或从回收站恢复；跨未负责分组的条目由系统管理员处理；彻底粉碎（`purge`）仅限 `staff` / `superuser`。
- **统一 404 隐匿与同级保护**：未授权的资料、目录、上传批次、`/manage/`、`/system/` 与 `/api/v1/` 资源均返回 `404`；普通 `is_staff` 管理员不可编辑、停用、重置密码或吊销其他同级 `is_staff` 与 `superuser` 账号的 PAT（仅允许自助维护本人信息）。
- **结构化审计与公开二次确认**：管理与写入操作均记录脱敏后的 `before` / `after` / `changed_fields` 差异；将私有或无目录资料加入公共组，或存在私有组的成员上传/编辑/移动/批量整理/导入至公共组时，Web 与 `/api/v1/` 均强制要求显式二次确认（`confirm_public`）。
- **公共组发布与建目录分离**：任何活跃账号均可向启用的公共组发布、移动或归属资料（`can_publish_to_group`），但公共组下新建文件夹仍由 `folders.can_create` 限定为显式成员、负责人或管理员。

### 项目目录与文件清单

- `services/project_files.py` 在项目访问校验之后，用同一个项目范围查询统计已入目录、待整理和跨项目共享项。存放位置与生命周期独立。项目列表及目录首页复用 `location_filter`。单文件、分片和 API 上传共用 `services/folders.py` 的 `DEFAULT_INBOX_NAME`。无需搬移旧文件或改变存储键。
- `services/directory_sections.py` 负责根目录两组资料的独立分页，以及项目概览和目录页的模板预览。跨项目来源只为有权访问的活跃项目构造路径。清单只匹配本地目录，按当前资料、目录或祖先的锁定状态筛选时排除共享资料。
- `permissions.manageable_material_ids` 为已授权的结果批量计算可操作项。资料权限和目录锁只在一次读取内复用。写入时重新核对资料、项目与目标目录权限。清单仅限项目内移动，原目录入口保留跨项目确认机制。带逐项版本的提交在行锁下逐份校验，任一冲突返回 HTTP 409，整批不写入。旧的无版本调用仍兼容。
- 清单按当前筛选统计三类资料并复用对应计数分页。详情签名仍保留四个字段。`InventoryOrigin` 绑定用户、项目、规范化条件和本页序位。预览优先定位本页选中项的首行，若只勾选了其他页则取本页首行，结果已空仍保留筛选。成功后再绑定目标目录。签名仅供导航，无授权或冲突豁免作用。
- `project_files` 的 GET 读取清单，POST 通过 `inventory_selection_page` 接收翻页方向对应的页码和显式勾选的逐份快照。选择不写入会话或查询参数。回到已选行保留最初的更新时间，其他页资料只取授权所需字段，逐次按本项目可见性和可移动范围复查。每批上限 200，标准表单超限返回 400 并保留可调整的选择。无选择时重定向回 GET。
- `move_materials` 在项目、目录、资料依次加锁后批量重查管理范围与目录锁，校验整批快照后才拆出实际移动项。清单发生冲突时要求明确复核并使用最新逐项快照。已在目标的资料不更新时间、不追加移动审计、不加入提交后索引任务。大规模回归见 `scripts/benchmark_scale.py`。
- 清单返回和驾驶舱责任明细共用 `services/list_navigation.resolve_position`。调用方按当前用户重新取有序查询集，窗口函数按列表的排序及并列规则只返回主键和序位。原行移出时取原序位或末行，空集回到第一页且不生成行锚点。无效目录筛选只在恢复已签名来源时降级。清单常规浏览无需排名查询。

### 内容寻址去重与存储治理

在 `DATA_ROOT/files`（`MEDIA_ROOT`）目录下：

- `objects/<sha256[:2]>/<sha256>`：由 `StoredFile` 跟踪的内容寻址二进制对象；`originals/`：历史版本直存文件路径。删除或软删除资料不会删除仍被任何 `MaterialVersion`（含回收站内版本）引用的物理对象；彻底清理后由运维通过 `manage.py gc_storage` 按宽限期与活跃上传窗口以 O(1) 查询回收 `objects/`、`originals/`、`previews/`、`thumbnails/` 与 `tiff_pages/` 中未引用的孤儿文件，并通过 `manage.py verify_storage` 校验磁盘 SHA-256 完整性。
- `previews/<material_id>/<version_number>/<uuid>.pdf`：Office 文档经 LibreOffice 转换生成的 PDF 预览缓存。
- `thumbnails/<sha256[:2]>/<sha256>_<w>x<h>.(png|jpg)`：图片缩略图内容寻址原子磁盘缓存（替代 Redis 缓存存储），由 `manage.py gc_storage` 一并统计与回收不再被 `MaterialVersion` 或 `StoredFile` 引用的孤儿缩略图。
- `tiff_pages/<sha256[:2]>/`：多页 TIFF 按页渲染的 PNG 预览磁盘缓存，由 `run_storage_gc` 与 `manage.py gc_storage` 同步清理孤儿目录与过期缓存。

### 并发加锁顺序

数据库事务统一遵循规范的 `select_for_update()` 加锁顺序以避免死锁：

`ArchiveGroup` → `Folder`（祖先目录优先于子目录）→ `Material` → `MaterialVersion`

`Folder` 通过部分唯一约束保障同一项目组下同级活跃目录名不重复（大小写不敏感）。

## 4. 关键路由与可观测性端点

- **系统管理中心**：`/manage/`（含成员、项目组、专题合集、分类、期刊与 `/manage/audit/` 审计日志中心）；`/admin/` 仅作底层维护入口。
- **业务路由**：`/`、`/workspace/starred/`、`/workspace/recent/`、`/workbench/`、`/notifications/`、`/filters/saved/`、`/login/`、`/login/2fa/`、`/login/oidc/`、`/logout/`、`/password/change/`、`/account/`、`/account/agent-skill/`（及离线包与 `SHA256SUMS`）、`/guide/`、`/guide/<slug>/`、`/upload/`、`/batches/<id>/`、`/my/uploads/`、`/projects/`、`/projects/<id>/`、`/collections/`、`/collections/<id>/notes.md`、`/publications/`、`/publications/compile/`、`/publications/match-pdfs/`、`/publications/stats/`、`/publications/import-bib/`、`/materials/suggested-metadata/`、`/materials/<id>/notes.md`、`/materials/<id>/reading-progress/`、`/materials/<id>/reextract/`、`/recycle-bin/`。
- **Agent REST API**：`/api/v1/*`（无状态 Bearer PAT 鉴权，详见第 6 节）。
- **健康检查、可观测性与详情页预览**：`GET /health/`、`GET /health/live`、`GET /health/ready`（含 `database`/`redis`/`rq_worker`/`redis_cache` 非阻塞观测/`meilisearch`/`media_root`）与 `/metrics`（支持 `METRICS_BEARER_TOKEN`/`METRICS_ALLOWLIST`，禁止抓取线程同步 `os.walk`）；`GET|POST /system/`（管理员/运维员/审计员可见，展示 7 类孤儿存储明细、`redis-cache` 状态、只读 8 模块配置总览矩阵、队列与索引漂移、最近备份 `status.json`，并为管理员/运维员提供 `gc_storage`/`reindex_pdf_pages`/`ocr_backfill`/`recover_stale_tasks`/`system_reindex_search` 受控触发）；Web 端 PDF 阅读器页码匹配接口 `GET /materials/<id>/preview/page-matches/`（严格 ACL + 404 隐匿）。

## 5. 性能与容量基线

### 检索、返回与出处

普通检索的空排序值表示自动选择，有词用相关度，无词用最新上传。显式排序和旧链接仍有效。`services/result_navigation.py` 只保留指定字段和多值标签，用账号、资料、版本、已知路由和行位置签名，一天内有效。签名提供完整性，内容可解码，不用于授权。返回时重新按当前权限查询，位置改变时按原项或邻近行定位。普通详情、段落、日程、清单、审阅与驾驶舱保留各自的来源入口。共享链接省略来源与查询，日志应保留路由名并排除查询串。

Web 与 API 共用 `search_passages_page`。调用方范围与账号、项目及令牌权限求交，仅查当前版本。PostgreSQL 可构造查询时沿用 GIN 过滤、数据库计数及 `ts_rank_cd`。其余路径每批读取 128 个匹配段落的主键、版本、序号和正文。逐个按既有 Unicode 折叠与同义词规则评分，只保留前 `offset + limit` 个排序键。同分按版本和序号升序。加载当页关联对象时复核查询范围。全量计数需要扫完匹配集，深页增加排序键内存。Web 越界落到有效页，API 保留请求页并返回空列表和真实总数。

证据助手使用独立的有界候选。未指定资料时取全局前 60 段。已选时最多 6 份，每个当前版本独立取前 12 段，数据库窗口或分版本堆保证配额。原句去重后每份最多 2 条，显示和导出都重新查询，出处指向具体版本。候选数不作为索引覆盖数。无需共享正文缓存。

解析进度模块通过静态清单提供的同源地址加载，仅在发现轮询标记时导入。每个标记只绑定一次，标签页隐藏时暂停。脚本不可用时保留手动刷新。

- **查询预算、正文减负、SARGable 索引与零停机重建**：首页通过两步轻量分页水合、30s 信号失效分面缓存（目录删除/批量移动/目录批量操作均经 `transaction.on_commit(bump_facet_catalog_version)` 同步刷新）、Meilisearch `_formatted` 平衡 `<mark class="search-hl">` 摘录直出与 `MaterialTextChunk` GIN 索引控制在 `12`–`15` 次查询内完成；全链路列表/详情/上传批次/批注/版本恢复/入队失败回退与快捷预览统一 `.defer("extracted_text")`（详情页切换「已提取全文」时再按需请求或通过 `?view=text` 渲染）；全部日期与年份筛选使用 `local_date_range_bounds` / `year_date_bounds` 配合 `pub_date_idx` 实现 SARGable 索引命中；后台列表、回收站与审计中心全部实施服务端检索分页；Meilisearch 索引任务与全量重建统一投递独立 `"search"` RQ 队列，批量写入受条数（`50`）与单次 UTF-8 序列化字节预算（`MEILI_MAX_BATCH_BYTES = 20 MiB`）双重约束，并通过 `teaminfo:search:rebuild_lock` 分布式锁 + 临时索引 + keyset 分页 + 增量窗口重放 + `/swap-indexes` 原子切换实现零停机重建；Web 与 API 下载/预览对 `120s` 预热窗口内的 `start > 0` 续传实施 `60` 次配额审计去重（未预热冷 `Range` 仍强制审计），`force=True` 重处理后通过 `transaction.on_commit` 自动清理无引用旧预览文件。
- **测量范围**　上文的 12–15 次为历史样本。关闭 Meilisearch 后，用 `scripts/benchmark_scale.py` 在 SQLite 与 PostgreSQL 的 500 和 5,200 份样本上复测，成员和管理员无词首页均为 17 次，管理员关键词检索为 16 次。实际预算见基准脚本。
- **流式打包与导出历史样本**　500 文件（约 500 MiB）目录流式 ZIP 耗时约 `2.5–3.6s`（峰值 RSS `~77–79 MiB`）。2,000 条成果导出约 `1.6–2.2s`（XLSX）与 `0.6s`（CSV）。本轮在隔离环境以合成书目复测，同样条数的三次中位数分别约为 397 ms 和 101 ms。不同数据和运行环境下的结果不能直接计算加速比。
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

### 6.2 `/api/v1/` 端点清单（95 条开放路径，119 个 HTTP 操作；以下列出核心代表端点）

| 分类 | 路由 | 方法 | 权限域 | 用途 |
| :--- | :--- | :--- | :--- | :--- |
| 自发现 | `/api/v1/capabilities/` | `GET` | `read` | 服务端与 Skill 版本、上限、支持格式与特性开关 |
| 自发现 | `/api/v1/me/` | `GET` | `read` | 当前用户、令牌状态（含 `is_group_scoped` / `allowed_group_ids`）、可见项目组（含 `role` / `can_create` / `can_manage_folders`）/合集/分类/期刊摘要 |
| 自发现 | `/api/v1/openapi.json` | `GET` | `read` | 与 `library/api/urls.py` 同步的 OpenAPI 3.1 契约 |
| 资料读取 | `/api/v1/materials/` | `GET` | `read` | Meilisearch/DB 回退检索、多维筛选、`recursive`、`starred` 与 `fields` 裁剪 |
| 资料读取 | `/api/v1/materials/<id>/` | `GET` | `read` | 元数据、`version_token`、版本列表、六格式引文、批注与权限过滤后的关联 |
| 资料读取 | `/api/v1/materials/<id>/text/` | `GET` | `read` | 已提取正文分页切片（`offset >= 0`、`limit <= AGENT_API_MAX_TEXT_SLICE`） |
| 资料读取 | `/api/v1/materials/<id>/preview/page-matches/` | `GET` | `read` | 文内关键词命中页码与片段匹配（Strict ACL + 404 隐匿） |
| 资料读取 | `/api/v1/materials/<id>/zip-entries/` 与 `zip-entries/download/` | `GET` | `read` | 安全检视或单成员下载 `.zip`/`.tar*`/`.7z`/`.rar` 归档成员 |
| 资料读取 | `/api/v1/materials/<id>/download/` | `GET` | `read` | 当前版本二进制流下载（`Range`、`ETag`、`X-Accel-Redirect`、动态水印 `X-Watermark-Applied: 1`） |
| 资料读取 | `/api/v1/materials/<id>/versions/<vid>/download/` | `GET` | `read` | 指定历史版本二进制流下载 |
| 资料读取 | `/api/v1/materials/<id>/reading-progress/` | `GET`、`POST` | `read` / `write` | 读取或同步当前用户的 PDF 跨设备续读位置 |
| 资料读取 | `/api/v1/materials/<id>/notes/` | `GET` | `read` | 导出单篇资料 Markdown 阅读笔记（含引文与 ACL 批注） |
| 资料写入 | `/api/v1/materials/check-hash/` | `POST` | `write` | 可见范围内的 SHA-256 批量查重 |
| 资料写入 | `/api/v1/materials/upload/` | `POST` | `write` | Multipart 单文件/小批量上传，支持 `dry_run` 与重复检测 |
| 资料写入 | `/api/v1/uploads/chunked/*` | `POST`、`PUT`、`GET` | `write` | 2 GiB 分片断点续传（`init`/`chunk`/`status`/`complete`/`abort`） |
| 资料写入 | `/api/v1/materials/<id>/` | `PATCH` | `write` | 元数据增量更新（强制 `expected_updated_at`） |
| 资料写入 | `/api/v1/materials/<id>/replace/` 与 `reextract/` | `POST` | `write` | 上传新版本文件（强制 `expected_updated_at`）或触发单文件 PDF 强制重提与全页 OCR |
| 资料写入 | `/api/v1/materials/suggested-metadata/` 与 `review/` | `GET`、`POST` | `read` / `write` | 列出待核对建议元数据队列并按“只填空白”语义批量采纳或忽略 |
| 资料写入 | `/api/v1/materials/bulk-metadata/` | `POST` | `write` | 批量更新元数据与审阅字段，支持 `dry_run` 与 `atomic` 全批原子回滚 |
| 资料写入 | `/api/v1/materials/batch-organize/` | `POST` | `write` | 原子批量移动/增删标签/改分类合集/流转状态与指派审阅人（支持 `dry_run` 与逐条乐观锁） |
| 外链分享 | `/api/v1/materials/<id>/shares/` | `GET`、`POST` | `read` / `write` | 列出或创建受控外部分享链接（绝密组阻断，不返回明文口令/哈希） |
| 外链分享 | `/api/v1/materials/<id>/shares/<sid>/` 与 `revoke/` | `DELETE`、`POST` | `write` | 幂等吊销外部分享链接 |
| 协同与知识 | `/api/v1/materials/<id>/star/` | `POST`、`DELETE` | `write` | 星标或取消星标 |
| 协同与知识 | `/api/v1/materials/<id>/annotations/` | `GET`、`POST` | `read` / `write` | 查看或新增绑定版本号 `vN` 的批注 |
| 协同与知识 | `/api/v1/annotations/<id>/` | `PATCH`、`DELETE` | `write` | 编辑或删除批注（本人或管理员） |
| 协同与知识 | `/api/v1/materials/<id>/relations/` | `GET`、`POST` | `read` / `write` | 查看或建立双向资料关联（双方须均可见） |
| 协同与知识 | `/api/v1/materials/<id>/relations/<rid>/` | `DELETE` | `write` | 解除双向关联 |
| 目录管理 | `/api/v1/projects/<group_id>/tree/` | `GET` | `read` | 项目组目录树（可选 `folder_id` 指定子树） |
| 目录管理 | `/api/v1/projects/<group_id>/folders/` | `POST` | `write` | 在已授权项目组内新建目录 |
| 目录管理 | `/api/v1/projects/<group_id>/apply-template/` 与 `backfill-template/`（含 `/groups/<id>/*` 别名） | `POST` | `write` | 将目录模板预览/绑定到已有项目组并按需补齐缺失必交目录 |
| 目录管理 | `/api/v1/folders/<id>/` | `PATCH` | `write` | 重命名或移动目录（强制 `expected_updated_at`） |
| 工作台与合集 | `/api/v1/workspace/starred/` 与 `recent/` | `GET` | `read` | 当前用户星标资料、近期访问与组内动态 |
| 工作台与合集 | `/api/v1/collections/<id>/notes/` | `GET` | `read` | 导出专题合集 Markdown 阅读笔记 |
| 工作台与合集 | `/api/v1/filters/saved/` 与 `<id>/` | `GET`、`POST`、`PATCH`、`DELETE` | `read` / `write` | 查看、新建、更新或删除带 `scope` 的个人已存筛选 |
| 学术成果与统计 | `/api/v1/publications/` 与 `compile/` | `GET` | `read` | 成果查询（支持 `cas_partition`/`ccf_rank`/`year_from`/`year_to`/`unclassified`/`unspecified`）、批量引文导出与可配置年度汇编 |
| 学术成果与统计 | `/api/v1/publications/import-bib/` 与 `match-pdfs/` | `POST` | `write` | `.bib` 批量导入及无附件/替换已有 PDF 批量智能匹配挂载 |
| 学术成果与统计 | `/api/v1/journals/`、`sync/`、`merge/`、`io/` 与 `<id>/` | `GET`、`POST`、`PATCH`、`DELETE` | `read` / `write` | 期刊/会议分级目录检索、离线库同步、重复合并与 CSV/XLSX 导入导出 |
| 学术成果与统计 | `/api/v1/stats/research/` | `GET` | `read` | 严格 ACL 隔离的课题组科研统计聚合指标 |
| 软删除与恢复 | `/api/v1/materials/<id>/` | `DELETE` | `delete` | 软删除资料至回收站 |
| 软删除与恢复 | `/api/v1/materials/<id>/restore/` | `POST` | `delete` | 从回收站恢复资料 |
| 软删除与恢复 | `/api/v1/folders/<id>/` | `DELETE` | `delete` | 软删除目录子树及内含资料 |
| 软删除与恢复 | `/api/v1/folders/<id>/restore/` | `POST` | `delete` | 按删除批次恢复目录 |

### 6.3 薄 MCP Stdio 适配层（`teaminfo_mcp.py`）

- **传输、上下文裁剪与凭证边界**：`skills/teaminfo-library/scripts/teaminfo_mcp.py` 为零第三方依赖的 Python 3.9+ 标准库 MCP 服务端（JSON-RPC 2.0，支持协议版本 `2025-06-18`、`2025-03-26` 与 `2024-11-05` 协商），仅经 `stdin`/`stdout` 收发 JSON-RPC 消息，诊断信息仅输出至 `stderr`。支持 `--profile {read,research,collab,admin,all}`（`TEAMINFO_MCP_PROFILE`：`read` 30、`research` 53、`collab` 49、`admin` 62、`all` 88）与 `--tools`（`TEAMINFO_MCP_TOOLS`）按需裁剪上下文，全量 **88 个工具**均携带 MCP Tool Annotations（`readOnlyHint`/`destructiveHint`/`idempotentHint`/`openWorldHint: false`）并严禁在 `inputSchema` 定义 `token`、`cookie` 或 `hard_purge`；同步暴露 `resources`（`teaminfo://materials/{id}` 与 `teaminfo://materials/{id}/text`）及 4 个科研 `prompts`（`literature-review`、`citation-compile`、`paper-triage`、`sync-preflight`），并自动对工具/资源/提示词输出与错误中的 `ti_pat_*` 字面量进行 `[REDACTED]` 脱敏。
- **低延迟调度与安全透传**：默认通过线程锁串行化 `sys.stdin`/`sys.stdout`/`sys.stderr` 与 `os.environ` 在进程内复用 `teaminfo_cli.py --json`（显式支持 `--subprocess` 或 `TEAMINFO_MCP_SUBPROCESS=1` 退回子进程模式，并无缝兼容 `subprocess.run` 测试接缝），保持 `limit <= 50000`、`teaminfo_upload` / `teaminfo_upload_chunked` / `teaminfo_bulk_metadata` / `teaminfo_organize_materials` / `teaminfo_bib_import` 默认 `dry_run=true`、强制 `expected_updated_at`、404 隐匿以及零永久清理工具暴露，并将 CLI 非零退出码 `2/3/4/5/6` 统一映射为 MCP `isError: true` 结构化载荷 `{code, message, details, exit_code}`。

## 7. 历史规格归档

项目初期原始需求与方案文档集中归档在 [`docs/specs/README.md`](../specs/README.md)，仅供设计溯源参考。

## 8. 科研协作与权限投影

`library/views/research.py` 提供登录态 SSR 页面。写入使用 CSRF、事务和对象资格检查。资料身份由 `accessible_materials` 确定，合集、关联关系、统计链接和站内通知本身均不授予阅读权。资料级写入核对当前版本。审计记录操作和对象标识，不写入问题原文、复现实验内容或批注答复。

|模块|数据与失效规则|
|---|---|
|交付|DeliveryCheck 追加记录。先确定各项最新记录，再投影可见性。来源指纹覆盖版本、摘要、书目和交付要求。失效证据不会回退到旧核对。打包重查版本和授权，复用已有水印写入与 BibTeX 生成逻辑。|
|复审与复现|RevisionResponse 关联旧批注及答复版本，禁止自审。ExperimentRecord 固定成果与三项依赖版本，展示时取四者权限交集。|
|组会与交接|ReadingMeeting 同时要求项目可见和资料仍属该组。ResearchHandover 保存单组资料、版本、状态及审阅人，接收和执行时重算，复用原有批量移交事务。|
|书目|QualityDecision 按资料、问题和更新时间匹配。标记例外不会改写出版字段。|
|订阅|FilterSubscription 关联个人 SavedFilter。SubscriptionHit 用订阅、资料和版本唯一约束去重，仅书目版本键为 0。每次最多处理 500 项，余项留待下次。批次按发送时间分组，读取时重新应用检索与 ACL。取消后级联清理命中记录。|
|证据|services/evidence.py 调用本地段落检索，在候选窗口中按问题词和主题信号排序，不发送给外部模型。正文提取及断句可能有误，摘录附来源供人工确认。|

SQLite 对可直接计数的关键词第一页用窗口计数，带去重或分组的查询保留原分页路径。项目组管理单独聚合活跃资料，避免成员和资料同时连接。规模测试覆盖科研档案列表、单项、书目核对和证据助手。数据库差异用独立 PostgreSQL 测试库复验。

### 审阅、交付与协作任务

- `/workbench/dispatch/` 复用未指派审阅队列，按可管理项目和当前权限筛选。`review_workload.py` 按成员聚合负载，每批最多 25 份。`review_dispatch.py` 按选中的最终期限计算日程和导出数量。页面快照及预览分别签名，绑定到操作者和项目，30 分钟内有效。
- 确认时按项目、文件夹和资料主键顺序加锁，再批量检查归属、版本、目录锁和成员资格。整批在同一事务内与单份编辑共用 `_save_review_metadata`。逐份写入审计并按规则通知，提交后按批次刷新索引。单测覆盖 1、5、25 份的读取和写入预算，PostgreSQL 另测并发争用。
- `agenda_navigation.py` 将筛选、位置和记录信息签名并绑定到当前用户，详情页通过 `agenda_position` 对当前可见的日期、来源和主键排序，单次查询定位原事项、原序位或末行。仅选择审阅来源时，按期限和主键连续处理。日历导出独立使用不含签名和筛选的规范链接，事件标识仍按该链接生成。
- `library/services/review_queue.py` 统一截止日期、项目范围和管理权限。连续审阅对授权队列用窗口函数计算前后项、位置和总数，外层按主键只取一行。工作台保存后按提交前的截止日期、更新时间和主键重新定位后继项，无后继时返回当前队列末页。详情页中的审阅操作与来源链接分离，指定审阅人可对未锁定的待审资料提交结果。服务端在事务中再次检查指派、版本与状态。
- 交付筛选只分批加载已有核对的记录，每个资料、每个种类取最新记录，再按当前关系和证据可见性计算有效性。未检查的资料默认缺定稿。当前版本实验的输入输出都可见时才显示待复验。全范围缺项筛选的成本随已核对数量上升。
- `DeliveryCheck.gap` 记录当前必交项的人工缺项判断，不能充当有效证据。`delivery_followup.py` 在项目和资料锁内校验版本、要求、人员和最新记录。`DeliveryFollowUp` 保证每条缺项记录只建一个任务。任务完成后按项目可见性列入待复核，负责人确认后追加核对记录。任务标题不复制资料名和缺项说明。
- 项目任务详情收到 `attachment_q` 后，`delivery_followup.task_candidates` 才按标题、原名、标签查询，限本项目可见、已有版本且尚未关联的其他资料，每页 8 项。`plan_actions.link_attachment` 只供有权完成相应补交任务的人使用。项目及任务锁内验证状态、权限、时间和前置任务，再按主键顺序锁定两份资料，复核缺项、项目可见性和附件当前版本。复用 `MaterialRelation.link`，仅新增普通双向关联时写一次审计。已有关系类型不变。该操作不改变任务、授权、候选、核对或通知。既有跨项目附件仍按当前查看人的可见性读取。
- `DeliveryCandidate` 按补交关联与本次任务完成时间唯一，记录提交人和代码、数据或汇报的候选版本。完成任务时先锁项目和任务，按主键序锁来源与附件，复查最新缺项、授权、关联和当前版，和原审计、通知一起提交。完成审计只增加 `has_candidate`。重开后历史候选不能用于新一轮完成。显示前按当前项目、来源、关联及证据可见性过滤，版本变更需重新核实。交付导出和统计仍只使用正式核对。
- 组会任务与原导读版本绑定，创建、改派、完成和取消都通过组会权限检查。行锁和更新时间防止旧表单覆盖新状态。个人待办只显示仍在项目中的负责人自己的未关闭任务。个人日历沿用筛选范围，导出记录写入审计，任务通知仅写站内收件箱。交接页按页批量加载资料，按项目与原成员统计可见任务，写入时仍在事务内重新检查清单。
- 订阅按到期项加行锁，命中记录和单次通知在同一事务中写入。每轮每订阅最多 1,500 条，成功后记录时间；如有积压保留到期状态。出错回滚后再记失败时间，不推进周期。上一轮待补数仅用于提示，读取时重新核对范围。
- PostgreSQL 段落过滤仍使用既有表达式 GIN 索引。可选加速仅替换排序时的向量来源，生成表达式与原查询一致。启用步骤和回退顺序见部署说明。默认关闭，SQLite 不受影响。
- 证据助手用当前可访问的选中集或合集统计覆盖情况。选句后按版本和段落索引合并查询上下文，避免对每个引文再查一次数据库。前后段各最多展示 800 字符。

### 项目驾驶舱

`/projects/dashboard/` 只接受登录用户的 GET 请求。项目选择来自 `accessible_groups`，默认按可见资料最近更新时间选择。指定的项目、队列或人员无效时返回 404。页面使用服务端 HTML 和本地样式，筛选与翻页不依赖脚本。

- `services/project_dashboard.py` 对同一组条件分别执行聚合和明细筛选。审阅按待审状态和本地日期计数。实验通过 `Exists` 检查当前版本可见且尚未复验的记录。任务沿用 `tasks_for` 的会议权限，取消的任务不参与统计。
- `services/dashboard_delivery.py` 复用科研档案核对逻辑，按 300 条分批读取有核对记录的资料，跳过附件正文。交付明细先按标题缩小候选范围。必交目录沿用项目概览的模板规则，与逐份资料的核对状态分开计算。
- `services/dashboard_team.py` 分别聚合审阅、组会任务和项目任务，按总数、逾期数降序排列。仅内部项目可读取计划。个人组会任务沿用成员关系约束。负责人按 `plan_people` 核对可指派成员，待改派任务计入项目未完成数并单列。普通成员的个人负载与日程一致，保留改派前仍可见的本人任务。成员审阅、组会明细仅重查名单，不重复计算负载。进入审阅调度的数量沿用 `review_queues` 的跨项目权限判定。
- CSV 导出限当前项目管理者，复用页面汇总与 `sanitize_csv_cell`，记录 `research.dashboard.export`。指标反映请求时的实时状态，刷新或重新下载时会重算。第七列明确为未完成组会任务，第十列新增未完成项目任务。数量、逾期、近期到期均包含上述三类待办。项目任务摘要包含未完成、已完成、逾期和待改派。

### 项目计划、成果及报告

- `accessible_groups(user, include_public=False)` 是内部计划的项目范围。项目、计划、报告和导出按请求重新鉴权。资料查询还会经过 `accessible_materials`，排除回收站、已删除目录及当前角色不可见的资料。
- `/projects/portfolio/` 以同一份资料的主键对跨项目资料和待审阅去重。单项目明细保留各自的关联，个人负载与团队负载分开计算。团队负载仅来自本人管理项目中的有效成员。未指派审阅和里程碑计入项目，不计入个人。
- `/projects/<id>/plan/` 使用单独的 `ProjectTask`、`ProjectMilestone` 和任务前置关系表。组会行动项仍绑定原导读版本。看板按优先级及截止日期排序，已完成任务排在未完成任务之后。甘特图按所选月相交区间绘制，首尾日期都计入。里程碑完成数和分母均排除已取消任务。
- `task_responsibilities.py` 对照 `plan_people` 计算当前未完成且负责人已不符合条件的任务，仅负责人可核查。改派复用任务锁和更新时间校验，只更新负责人及更新时间，保留进度和依赖。审计记录原负责人和新负责人。
- 毕业交接页用 `dashboard_team.with_owner_roster` 批量判断原成员是否仍在项目负载名单中。负责人从记录进入项目任务核查、个人组会和审阅明细。名单外后两项使用对应的名单外队列并带原责任人编号。审阅设置保存保留可验证的驾驶舱来源。入口只读，三类改派各走原表单和授权，移交资料不修改责任和成员权限。
- `project_dashboard._assignments` 对 `outside_tasks` 和 `outside_reviews` 强制校验管理权。排除有效名册后按当前项目、类型和可见未结工作聚合人员，供筛选和逐行展示。可选的 `member` 只是人员过滤条件。未指定或表单空值沿用全组，非法值与重复值返回 404。无相关事项的有效编号统一显示不含身份的空态，不跨人回退。关键词仅过滤结果。签名返回按当前权限重新定位，沿用原四元素格式和旧链接，返回计算不求值人员选项。CSV 仍只导出原汇总。
- `group_membership_manage` 先验证成员管理权限，项目任务沿用责任核查口径。`dashboard_team.annotate_member_assignments` 批量读取负载名单、可见组会任务和待审资料，给显式成员行补充数量，同时计算全组名单外两类合计。名单沿用驾驶舱规则，包含符合资格的历史成员关系。确认移出时显示页面加载快照，仅供人工核查。移出仍只更新原成员关系并写原审计，三类责任和资料所有权分别处理。
- `plan_actions.apply_action` 在事务中先锁项目，再复核角色、项目归属和记录更新时间。指派、图依赖校验、状态、站内通知与审计同事务提交。管理者维护全图，可写成员仅能开始或完成本人任务。PostgreSQL 行锁串行化同一项目内相互影响的编辑，SQLite 用于本地开发，不提供等价的行锁保证。
- 年度目标按项目、年份和成果类型唯一。保存时复核绑定用户、项目、年度及原记录状态的签名。冲突返回 409，校验失败返回 400。统计与明细复用相同查询，已发表成果按发表年份，专利与软著、学位论文、代码与数据按资料日期，限已审定、定稿和已归档的可见记录。
- `/projects/<id>/report/` 按本地午夜构造左闭右开时间段，合并新增资料、完成的项目任务与组会任务、已完成里程碑、已复验实验。报告按当前可见记录重算，逾期按查看当日另列。管理者可流式下载当期全部明细，记录 `project.report.export`。无需配置定时任务。
