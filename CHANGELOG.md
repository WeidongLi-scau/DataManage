# 变更日志

本文件按时间倒序记录 **DataManage（TeamInfo）** 的重要功能演进、体验优化与安全修复，格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

## [2026-12-07] - Phase 4（Agent Skill / MCP 适配、离线安装器供应链加固与规模基准 CI 门禁）

### 新增
- **零依赖 MCP Stdio 适配层（`teaminfo_mcp.py`，R6.2）**：新增纯 Python 3.9+ 标准库 JSON-RPC 2.0（`2024-11-05`）stdio 服务端 `skills/teaminfo-library/scripts/teaminfo_mcp.py`，暴露 18 个工具并严格委托 `teaminfo_cli.py --json` 执行（仅 `stdin`/`stdout` 通信、日志走 `stderr`）；所有工具 Schema 禁用 `token` 与 `hard_purge` 入参，批量写工具（`teaminfo_organize_materials`、`teaminfo_bib_import`）默认 `dry_run=true`，输出与错误统一脱敏 `ti_pat_*` 字面量并将非零 CLI 退出码映射为 `{code, message, details, exit_code}`；`library/services/skill_bundle.py::skill_bundle_available()` 同步校验 `teaminfo_mcp.py` 随离线包一同分发。
- **上传纯元数据 `dry_run` 预检与客户端传输加固（R6.2）**：`/api/v1/materials/upload/` 支持纯 JSON `dry_run=true` + `file_manifests` 预检，`teaminfo_cli.py upload --dry-run` 仅提交 `file_manifests`（`filename`/`size`/`sha256`）而不传输文件字节；`teaminfo_cli.py` 新增 `--ca-bundle`（覆写 `TEAMINFO_CA_BUNDLE`/`SSL_CERT_FILE`）、有界 HTTP 连接池（每主机最多 `4` 条、最多 `16` 个主机键）、拒绝 HTTP `3xx` 重定向（`UNSAFE_REDIRECT`）及受控 `429` 退避（最多 `3` 次重试、累计休眠 `<= 5.0s`）。
- **规模基准增强与 CI 门禁补齐（R6.3）**：`scripts/benchmark_scale.py` 新增 `--db-engine postgres`、`--realistic-text-kb`、`--stored-files` 与 `--assert-sql-budget`（覆盖 16 条核心 Web/API 路由的 `SQL_QUERY_BUDGETS` 断言）；`.github/workflows/ci.yml` 新增 Agent Skill / CLI / `teaminfo_mcp.py` / `install.py` `--home` 闭环校验门禁，并在集成测试末尾执行 SQLite 与 PostgreSQL 32 KB 真实正文规模 SQL 预算回归门禁。

### 安全与修复
- **离线安装器供应链与原子化加固（`install.py`，R6.1）**：新增有界流式下载（离线包 `20 MiB`、能力探针 `1 MiB`）、防压缩炸弹/符号链接/路径穿越解压保护（最多 `500` 条目、总量 `32 MiB`、单文件 `8 MiB`、压缩比 `<= 100`）、`--ca-bundle` 与禁用重定向（`UNSAFE_REDIRECT`）、非回环 `http://` 携带令牌校验拦截（`INSECURE_HTTP_WITH_TOKEN`，需显式 `--allow-insecure-http`）、本地 `--bundle` 强制同目录 `SHA256SUMS` 校验（`SHA256_REQUIRED`）、双向 `--check` 文件清单与意外文件审计（`unexpected:<rel>`、`sha256sums_missing`）、Windows 目录联接归属核验及多目标失败自动原子回滚。

## [2026-12-07] - Phase 3（前端 CSS/JS 模块化拆分、交互性能与后端领域服务重构）

### 新增
- **已发表成果全文检索、排序与五格式 15 列导出（R5.3）**：`/publications/` 新增关键词检索 `q`（覆盖标题、作者、通讯作者、期刊全称/缩写、DOI、引用键与标签）与多维 `sort` 排序；`exports.py` 统一使用 `parse_author_list`，将表格导出扩展至 15 列（新增「署名角色」「通讯作者」「期刊缩写」并保持「项目组」在末尾），新增 `gbt7714` 与 `apa` 批量导出及 `PUBLICATION_EXPORT_MAX_ROWS`（默认 `2000`）单次行数上限保护。
- **处理状态自动轮询、一键重试与 `/api/v1/` 自发现增强（R5.3）**：新增 `/materials/<id>/status/` 与 `/batches/<id>/status/` 状态接口及支持安全 `next` 回跳的 `retry_processing`，在资料详情页与上传批次页提供自动轮询（后台标签页自动暂停）及无 JS 刷新回退；`/api/v1/capabilities/` 新增 `author_roles` 与 `extra_metadata_schemas`（7 类档案扩展属性），`/api/v1/publications/import-bib/` 支持 `author_role`、`corresponding_authors`（含逐条 `entry_overrides` 及 BibTeX 自定义标签）并返回 `journal_abbreviation`。
- **源码/配置预览扩展与 CSS 行号渲染（R5.1 / R5.3）**：大幅扩展 `CODE_TEXT_PREVIEW_EXTENSIONS` 覆盖主流编程语言、脚本、SQL、配置与日志格式，并在 `PREVIEW_CODE_MAX_LINES = 5000` 行内渲染 CSS 计数器行号（`detail.css` 与 `app.css` 快捷预览共用 `<ol class="code-preview-lines">`）。

### 优化
- **CSS 模块化拆分与首页卡片 DOM 瘦身（R5.1）**：从 `app.css` 抽离 `search.css`、`publications.css` 与 `auth.css`（保留 `@rate_limited` 与共享基元并移除死选择器 `.pub-title-row`），将各页面专属粗指针与高对比度规则迁至 `detail.css`、`directory.css`、`guide.css` 与 `manage.css`；`home.html` 合并 `.file-badge` 与 `.card-thumb`（照片卡片仅 1 个 `<img>`，非照片卡片使用 CSS `mask-image` `.card-thumb-glyph` 消除逐卡 `<svg>` DOM 膨胀），并将 `search-filters.js` 移入 `extra_js`。
- **JS 按需拆分、门控 CSRF `<meta>` 与控件性能修复（R5.2）**：移除单体 `workflows.js`，拆分为全局核心 `app-core.js`（`window.TeamInfoCore`）及 `detail-workspace.js`、`publications-bulk.js`、`quick-preview.js`、`list-actions.js`、`table-filter.js` 六个模块；`base.html` 仅对已登录用户输出 `<meta name="csrf-token">`（配合 `TeamInfoCore.getCsrfToken` 彻底移除 `document.cookie` CSRF 读取）；`app-core.js` 与 `ui-controls.js` 改用 `CSSRule` 对象引用映射的增量 `CSSStyleSheet.insertRule`/`deleteRule`（替代 `replaceSync`）、`rAF` 节流分隔条/浮层重排、`CSS.escape` 浮层选择器、单例 `hashchange` 监听、双通道星标同步，以及 `ui-controls.js` `mousemove` 守卫、日期组初始化守卫与 `MutationObserver` 自跳过和 `removedNodes` 自动销毁清理。
- **后端领域服务抽离与 `views_write/` 包拆分（R5.3）**：新增 `library/services/material_query.py`、`material_ops.py` 与 `bib_import.py` 消除 Web 与 API 重复逻辑；将 `library/api/views_write.py` 拆分为 `library/api/views_write/` 子模块包，保持 `_pkg_attr` 动态补丁接缝与全部 URL 契约向后兼容。

## [2026-12-07] - Phase 2（存储垃圾回收重写、灾备脚本加固与多阶段容器构建）

### 新增
- **归档安全校验共享库与 `format=2` 灾备升级（R4.2）**：新增 `scripts/_archive_verify.sh` 供 `scripts/restore.sh` 与 `scripts/restore-check.sh` 共用，统一在解包前通过 `tar -tv[z]f` 拦截符号链接、硬链接、设备节点、FIFO、`..` 与反斜杠路径，并强制校验 `SHA256SUMS` 完整覆盖全部载荷成员；`scripts/backup.sh` 升级为 `format=2` 单次外层 gzip（消除 `files.tar.gz` 二次压缩），新增 `--exclude-previews`、`--keep-count N` 保留轮转及 SQLite `.timeout 15000`；`scripts/restore.sh` 保持 `format=1`/`format=2` 双格式兼容，新增 `--stage-dir` 同分区原子切换，并在恢复 PostgreSQL 时先停用 `web`/`worker`/`nginx`、终止残留数据库连接、以 `--single-transaction --exit-on-error` 事务还原且在重启前修正 UID `10001` 目录属主。
- **多阶段 Dockerfile 与精简 `web` 镜像（R4.3）**：`Dockerfile` 拆分为 `base`、`web`（不含 LibreOffice 与 Noto CJK，降低攻击面与镜像体积）与 `worker`（含 LibreOffice + `fonts-noto-cjk`）三个阶段，改用 `COPY --chown=appuser:appuser . /app` 消除双倍层；`compose.yaml` 分别为 `web` 与 `worker` 指定 `target: web` / `target: worker`（`web` 移除冗余 `APT_MIRROR` 构建参数）。

### 优化
- **O(1) 常量查询存储垃圾回收（R4.1）**：重写 `library/services/storage_governance.py` 的 `estimate_orphan_storage` 与 `run_storage_gc`，将 `Count("versions")` 替换为 `~Exists` + `iterator(chunk_size=200)` 并将 `originals/` 纳入估算与清理；通过预加载引用集合跳过所有已引用文件的逐文件数据库查询（全量无孤儿场景保持常量级 SQL 查询），仅对候选孤儿在 `unlink` 前执行单条 TOCTOU 复核；`manage.py gc_storage` 同步输出 `orphan_originals_deleted` 与 `orphan_thumbnails_deleted`。

## [2026-12-07] - Phase 1（检索架构、相关性与全链路正文减负）

### 新增
- **资料级 Meilisearch 生命周期与零停机重建（R3.1）**：新增 `search_document_for_material`、`index_material`、`index_materials`、`delete_materials_from_index` 与投递 `"search"` RQ 队列的 `enqueue_index_materials`（统一覆盖无物理文件的纯 BibTeX 成果）；补齐 Web/API 批量 BibTeX 导入、分类改名、期刊更新及回收站彻底清理的索引同步，修正 `/system/` 索引漂移统计口径；`manage.py rebuild_search_index --batch-size` 改由 `rebuild_search_index_all` 通过临时索引 + keyset 分页 + 4 任务流水线与 `/swap-indexes` 原子切换实现零停机全量重建。
- **相关性排序、标题与上下文高亮摘录（R3.2）**：重排 `searchableAttributes`（13 项结构化元数据优先于 `extracted_text`）、将 `corresponding_authors` 纳入 `cmn` 分词并增加 `updated_at` 排序字段；首页搜索默认按「相关度优先（`relevance`）」排序；`search_materials_page` 启用 `attributesToCrop`/`attributesToHighlight` 与 XSS 安全的 `highlight_meili_formatted`，为首页直接输出 `highlighted_title` 与摘录（零额外 SQL 正文查询）；目录浏览（`directories::browse`）、`/api/v1/materials/`（`clamp_page=False`）与工作台快捷搜索全面接入 Meilisearch 分页下推；数据库回退检索升级为多词跨字段匹配并结合 PostgreSQL `MaterialTextChunk` GIN 索引。
- **数据库索引治理与详情页正文懒加载（R3.3）**：保留 `0011` 历史迁移不变，新增 `0017_search_and_storage_indexes`（添加 `mv_sha256_idx` 与 PostgreSQL `pg_pub_authors_search_trgm_idx` / `pg_pub_corresp_trgm_idx` trigram GIN 索引，移除已废弃的 `pg_mat_search_tsv_idx` / `pg_mv_search_tsv_idx`）；全链路 API/Web 查询统一 `.defer("extracted_text")`，API `/api/v1/materials/<id>/text/` 改为数据库 `Length`/`Substr` 切片；详情页默认不加载整段正文，新增 `/materials/<id>/preview/text/` 按需懒加载接口并保持无 JS `?view=text` 完整可用，快捷预览跳过正文读取。

### 优化
- **认证、目录路径、后台处理与系统状态性能提升（R3.3）**：`api/auth.py` 合并 `user__account_state` 联查、鉴权通过后再按需预取 `allowed_groups` 并对 `last_used_at` 实施 60s 节流写入；新增 `build_folder_path_map`（`O(depth)` 批量解析）与 API `fields` 按需裁剪；`BibTeX` 预览预加载活跃期刊；`directories` 批量操作显式更新 `updated_at=now`；`/system/` 改用 SQL `GROUP BY` 聚合分组存储、300s 缓存孤儿扫描并提供无 JS 手动刷新（`POST action="refresh_storage"`）；`process_version` 增加已知 SHA-256 跳过、PDF 100 万字符早停（`_extract_pdf_text_bounded`）及同 `(stored_file_id, extension)` 已就绪版本直通复用。

## [2026-12-07]

### 安全
- **公共资料组发布与目录权限解耦（Scheme A）**：新增 `can_publish_to_group` 统一治理 Web 与 `/api/v1/` 的资料发布、编辑与目录归属授权（允许活跃账号向启用的公共组发布资料），同时保留 `folders.can_create` 对公共组新建目录的成员/负责人/管理员限制；`move_materials` 跨入或从无目录暴露至公共组时强制校验目标组权限与 `confirm_public` 二次确认。
- **Web 版本替换乐观锁与 PAT 生命周期加固**：Web `replace_material` 接入 `expected_updated_at` 409 并发冲突检测与显式 `force_overwrite` 确认（冲突时零孤儿文件）；`/manage/users/` 停用账号自动吊销全部有效 PAT 并记录 `token.force_revoke`；新增 `MAX_ACTIVE_PATS_PER_USER`（默认 `50`）单用户有效令牌上限，并在模型事务锁、表单与视图并发竞争捕获中强制执行。
- **Strict CSP 全面零内联**：消除 `upload-queue.js` 全部 `.style.*` 操作（改用精确 `rows` 计算与 CSS `field-sizing: content`），新增全量 JS 静态 CSP 回归扫描；同步修正 `SECURITY.md` 中 `base-uri 'none'` 描述。
- **API 查库前 IP 失败限流与网关 JSON 信封闭环**：`/api/v1/` 鉴权前新增来源 IP 连续失败限流（`AGENT_API_IP_FAIL_LIMIT=30` / `60s`，超限零数据库查询直接返 `429`）；`AgentAPIMiddleware` 统一将 `/api/v1/` 下非 JSON `400`/`401`/`403`/`413`/`429` 转换为标准 JSON 错误信封；Nginx 网关新增 `api_limit`（`120r/m`, `burst=40`）与 `@api_rate_limited` JSON 429 响应、`/account/agent-skill/` POST 限流、`server_tokens off` 及 `compose.yaml` 收窄默认 `TRUSTED_PROXY_CIDRS`（`127.0.0.1/32,10.250.10.0/24`）。

### 优化
- **缩略图硬化与磁盘缓存**：`material_thumbnail` 接入 `check_preview_rate_limit`（`304`/`429` 保留 `nosniff` 与沙箱 CSP），`READY` 图片预览跳过冗余二次全量解码；缩略图由内存/Redis 迁移至 `MEDIA_ROOT/thumbnails/<sha[:2]>/` 内容寻址原子磁盘缓存，并纳入 `gc_storage` 孤儿清理统计。
- **数据库、Redis 隔离、信号与中间件运行时优化**：PostgreSQL 启用 `CONN_HEALTH_CHECKS`；SQLite 连接通过 `config/settings.py` 与 `LibraryConfig.ready()` 统一配置 `IMMEDIATE` 事务、`busy_timeout=15000`、`synchronous=NORMAL`、`foreign_keys=ON` 与非内存库 `WAL`；引入 `REDIS_CACHE_URL`（默认自动派生 `/1` 隔离 RQ `/0`）与 1s Socket 超时、`RQ_QUEUES["search"]`、`User` `post_save` 字段过滤（登录 `last_login` 不再失效分面缓存）、`PasswordChangeRequiredMiddleware` 快速通道与 60s 信号失效缓存，以及 `_is_login_throttled` 的 PostgreSQL `details__contains` GIN 索引分支对齐。
- **容器与构建加固**：`compose.yaml` 为 Gunicorn 启用 `gthread`（`--workers 3 --threads 4 --worker-tmp-dir /dev/shm`）、`worker` 监听 `search default` 队列（`stop_grace_period: 120s`）及全服务资源限额；Nginx 增加 `upstream teaminfo_web`（`keepalive 32`）、带哈希静态资源 1 年 `immutable` 缓存及 `text/csv`/`application/x-bibtex` gzip 压缩；测试态自动启用 `MD5PasswordHasher` 加速单测。

## [2026-12-03]

### 新增
- **成果署名角色标识与筛选**：为 `PublicationMetadata` 新增 `author_role`（第一作者 / 通讯作者 / 第一且通讯作者 / 共同第一作者）与 `corresponding_authors` 字段；在「已发表成果」、首页「资料检索」、项目目录、我的星标与资料详情页标题旁展示醒目的署名角色徽章；支持在「已发表成果」、首页「更多筛选」、已存筛选、`/api/v1/` 与 `teaminfo_cli.py` 中按署名角色（含「第一或通讯作者」）筛选，并在上传、编辑与批量 BibTeX 导入时录入。

### 修复与优化
- **期刊缩写全站检索联动**：首页「资料检索」、「已发表成果」、快捷搜索、我的星标及 `/api/v1/` 的期刊筛选与全文检索均自动匹配 `Journal.abbreviation`（如 `TEVC`、`TWC`、`TMC`），期刊列表与成果元数据同步显示缩写；管理中心修改期刊名称或缩写时自动触发关联成果重索引。
- **跨格式作者检索归一化**：引入 `PublicationMetadata.authors_search` 规范化检索文本，同时保留原始作者展示与引用格式；检索 `Peng Chaoda`、`Chaoda Peng` 或 `Peng, Chaoda` 均可完整命中 IEEE（`Last, First`）与 Elsevier/ScienceDirect（`First Last`）等不同来源导入的论文。

## [2026-12-02]

### 新增
- **站内使用手册门户升级**：重构面向课题组成员的 7 篇使用手册，并在 `/guide/` 新增全册关键词检索（支持正文高亮与小节直达）、总览章节路线图、预计阅读时长、语义提示框、代码块一键复制、小节锚点链接与滚动同步目录；在上传、成果库、系统管理、快捷键弹窗及页脚补充上下文文档入口。
- **个人访问令牌（PAT）分组收窄**：支持在创建令牌时将其访问范围限定至指定项目组，所有 `/api/v1/` 读、写、检索与查重端点均严格按交集收敛；`/api/v1/me/` 新增各项目组角色与操作能力字段，命令行工具新增 `check-hash` 与 `--confirm-public` 参数。
- **结构化审计差异**：成员、项目组（含负责人变更）、专题合集、分类、期刊、资料与目录管理写操作均记录脱敏后的改前/改后差异。
- **正文分块索引与跨进程缓存**：引入重叠正文分块表及 PostgreSQL 全文索引，生产环境启用基于 Redis 的共享缓存，显著降低首页与全文检索延迟。

### 安全
- **跨组权限名称隔离**：统一过滤首页检索卡片、资料详情、我的星标、最近动态、批量整理确认页、专题合集管理表与成果 CSV/XLSX 导出中的项目组与合集标签，避免跨组资料泄露未授权私有组名称或筛选推断。
- **公开资料二次确认**：私有资料转入公共资料组，或拥有私有组权限的成员上传/导入资料至公共资料组时，网页端与 API 均要求显式确认。
- **同级管理员保护与改密吊销联动**：普通管理员不可编辑、停用、重置密码或吊销其他管理员的访问令牌；管理员重置成员密码时自动吊销名下全部有效令牌，成员自行改密默认勾选吊销既有令牌。
- **接口权限错误语义区分**：将对象、分组与角色权限不足统一返回 `403 PERMISSION_DENIED`，与缺失令牌权限域（`403 SCOPE_INSUFFICIENT`）明确区分。
- **网关限流与耗时观测**：Nginx 认证路由改为仅对 `POST` 限流（彻底消除刷新页面误触发 `429`），补齐符合 Strict CSP 与无障碍标准的中文 `429` 提示页及不含查询参数的耗时访问日志。

### 优化
- **项目负责人权限语义与后台治理**：明确项目负责人隐式拥有所负责项目组的访问、组内非跨组资料/目录管理与回收站恢复权限（无需重复兼任成员）；管理界面直观展示成员实际生效权限，取消成员身份但保留负责人身份时弹出告警；开放公共组名称与简介编辑；成员管理支持按角色与状态筛选，项目组候选人列表排除停用账号与超级管理员并支持本地快速过滤。
- **高频路径与导航架构**：侧边栏与命令面板重构为“工作区 / 协作与工具 / 系统治理”三层结构；优化首页检索、最近动态、上传页与详情页查询开销；补齐首页、目录文件行与最近动态的一键星标（兼容无 JS），成果列表新增直达在线预览，已存筛选支持零结果保存与一步内联命名。
- **移动端可访问性加固**：确保窄屏下所有筛选、操作与目录树控件均达到 `24×24px` 以上触控与焦点目标尺寸，消除长期刊名在窄屏下的横向溢出，全站覆盖桌面与移动端浅/深色 `axe-core` 无障碍回归。

### 修复
- 为 Meilisearch 批量索引加入单批字节预算拆分，避免超大中文文档重建索引时触发 `413 Payload Too Large`。

## [2026-12-01]

### 新增
- **多类型科研档案与扩展属性**：资料类型扩展至 7 类（一般资料、已发表成果、专利与软著、科研项目、学位论文、代码与数据、教学材料），配套结构化扩展属性卡片、上传/编辑动态表单与跨类型有效年份检索；资料分类新增排序权重与说明；双向资料关联扩展至 10 类科研语义关系。
- **安全只读压缩包预览**：支持基于 `.zip` 中央目录表的零解压目录树预览（防压缩炸弹、兼容中文 GBK/UTF-8 路径，最多展示 500 项）及根目录说明文件有界索引。
- **代码与旧版办公文档适配**：支持 `.m`（MATLAB）与 `.bib` 源码预览及全文索引（兼容 UTF-8 与 GB18030），扩展 `.doc`、`.xls`、`.ppt` 与 `.docm` 的格式校验、在线转 PDF 预览及文本抽取。

### 优化
- 全站将「旧资料集合」统一更名为「专题合集」（路由与数据表保持兼容）；项目组列表新增「公开 / 受限私有」状态徽章与活跃资料统计；命令行工具同步支持全部 7 类资料类型、10 类关联关系与扩展属性读写。

### 修复
- 清洗 PDF 文本抽取结果中的孤立 UTF-16 代理字符与空字符，解决含数学符号的学术文档后台处理失败卡死问题。

## [2026-11-30]

### 新增
- **AI Agent 规范接口与跨平台 Skill**：新增 `/api/v1/` 无状态 REST API（28 条路由、细粒度 PAT、乐观锁并发保护、仅软删除无永久清理）、纯 Python 标准库命令行工具 `teaminfo_cli.py`，以及支持内网离线安装包、`npx skills` 与插件市场三渠道分发的 `teaminfo-library` Skill。
- **站内使用手册体系**：新增 `docs/guide/` 课题组中文手册与站内 `/guide/` 阅读入口；全仓库文档统一为简体中文并消除重复说明。
- **前端控件与设计系统升级**：引入原生 `<select>` 渐进增强（搜索过滤、多级目录层级与键盘导航）、统一折叠面板与动态筛选计数、自定义矢量复选框、快捷日期预设、拖拽文件选择框、文件扩展名微着色徽章与首页卡片快捷预览/星标操作。

### 修复
- 修复 Meilisearch 异步建索引幂等冲突与 `taskUid == 0` 判定问题；前置校验无效 `Range` 请求以保留敏感响应 `no-store` 头；固定 Docker Compose 子网避开常见校园网段冲突；解耦容器拓扑与 Nginx 边缘集成测试并修复无障碍测试动画竞态。

## [2026-11-29]

### 新增
- **学术协同与个人工作台**：新增我的星标、最近动态、服务端同步已存筛选、绑定版本号的文档批注、双向资料关联、乐观锁并发冲突保护（HTTP `409`）、带重复预警的批量 `.bib` 导入，以及 GB/T 7714 / APA / BibTeX 引用导出。
- **扩展在线预览与流式传输**：支持 PNG/JPEG/WebP 图片、PPTX/XLSX 转 PDF、安全清洗 Markdown、CSV 表格与代码文件在线预览，支持 HTTP `Range`、`ETag`/`304` 与 Nginx `X-Accel-Redirect` 内部转流。
- **规模化治理与工程门禁**：新增审计日志中心（`/manage/audit/`）、物理存储垃圾回收与完整性校验命令（`gc_storage` / `verify_storage`）、恢复演练与拓扑校验脚本、分片上传队列、请求级 nonce Strict CSP 中间件及自托管 `axe-core` WCAG 2.2 AA 自动化门禁。

## [2026-11-27]

### 安全与优化
- 加固管理员与超级管理员权限边界、登录暴力破解限流与 HTTPS 生产部署检查；规范事务加锁顺序并消除高频页面 N+1 查询；新增 `/health/` 健康探针与 `/system/` 系统状态诊断页；支持明暗/高对比度主题与中文输入法安全快捷键；模块化拆分视图、服务与测试目录，并新增宿主机备份与恢复脚本（`scripts/backup.sh`、`scripts/restore.sh`）。

## [2026-11-26]

### 新增
- **项目空间与多级目录树**：在项目组内新增嵌套文件夹管理（支持整文件夹保留层级上传、同级唯一性约束、跨项目权限确认移动、批量目录打包下载 ZIP 与按删除批次恢复）。

## [2026-11-24]

### 新增
- **首个可用版本与课题组业务基础**：基于 Django 5.2、PostgreSQL 18、Meilisearch、Redis/RQ、LibreOffice 与 Nginx 上线；提供多项目组授权边界、资料分类与期刊目录、已发表成果与 BibTeX 导入导出、SHA-256 去重内容存储、上传批次追踪、自有 `/manage/` 管理中心及本地 SQLite 开发模式。
