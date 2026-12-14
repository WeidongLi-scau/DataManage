# 变更日志

本文件按时间倒序记录 **DataManage（TeamInfo）** 的重要功能演进、体验优化与安全修复，格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

## [Unreleased] - Track A–F 系统性安全加固、性能优化、交互闭环、科研体验与工程治理

### 安全加固与权限收口（Track A，迁移 `0026_track_a_security_hardening`）
- **分片上传原子态与配额防护（`uploads.py`）**：`ChunkedUploadSession` 新增 `completing` 原子过渡态；`store_chunk` 改为流式分块落盘与增量 SHA-256 计算；`complete_chunked_upload` 锁定过渡态并在分组/目录行锁外完成整文件校验、安全扫描与原子对象落盘；`init_chunked_upload` 校验 `MAX_ACTIVE_CHUNKED_UPLOADS_PER_USER`、暂存配额与 `MEDIA_MIN_FREE_BYTES`。
- **职责分离（SoD）与递归目录锁（`permissions.py`、`folders.py`）**：新增 `is_unrestricted_staff`，阻止具备 `is_staff=True` 的 `ops_admin`/`auditor` 越权获得 `ROLE_MANAGER` 或业务写权限；抽离 `is_folder_tree_locked` 递归检查全祖先链锁定，并在 `get_or_create_folder`、带 `relative_path` 上传与压缩包保留目录解压中强制校验 `can_create_folder_in_group`。
- **全局 Webhook ACL 隔离、DNS 固定防 SSRF 与加密存储（`notifications.py`、`crypto.py`）**：全局 Webhook（`group__isnull=True`）默认仅投递纯公共非涉密通知（永久禁止 `SECRET` 分组内容出组）；投递前单次解析校验并固定连接 IP（`NOTIFICATION_WEBHOOK_STRICT_DNS`、`NOTIFICATION_WEBHOOK_ALLOWED_HOSTS`），加密存储 `NotificationWebhook.secret` 并按 `(notification_id, webhook_id)` 独立投递支持 `Retry(max=3, interval=[10, 60, 300])`。
- **OIDC / LDAP / TOTP / 外链 / 边缘限流加固（`oidc_ldap.py`、`totp.py`、`shares.py`、`archives.py`、`content_security.py`、`deploy/nginx.conf`）**：OIDC 强制 PKCE（`S256`）与 JWKS `id_token` 验签，新增 `ExternalIdentity` 绑定模型并修复 `_sanitize_username_candidate` 正则区间；LDAP 补充 `LDAP_STARTTLS`、`LDAP_CA_CERT_FILE`、search-then-bind 与完整 BER 读；支持独立 `TOTP_ENCRYPTION_KEY` 与 `rotate_totp_keys` 轮换及 6 位码快速失败；`.tar*`/`.xlsx` 实时炸弹/XXE 与 OOXML `xl/macrosheets/`/`embeddings/` 检测，默认 `CLAMAV_FAIL_CLOSED=1`；外链 `max_views` 改用 `600s` 短 TTL + 有界下载余量授权对象；Nginx 补齐 `/login/2fa/`、`/login/oidc/`、`/s/`、`/api/v1/uploads/chunked/` 限流及 `413`/`429`/`502`/`504` JSON 错误映射。

### 配置闭环、数据库约束与运维灾备（Track B，迁移 `0027_track_b_constraints_indexes`）
- **配置与 Redis 拓扑隔离（`settings.py`、`compose.yaml`、`compose.egress.yaml`）**：完整接入 SMTP、`PUBLIC_BASE_URL` 与 25+ 项业务环境变量；限制 `TEAMINFO_TEST_FAST_HASHERS` 仅在 `TESTING`/`DEBUG` 生效；拆分 RQ 队列 `redis`（`noeviction`）与缓存 `redis-cache`（`allkeys-lru`）；新增可选 `compose.egress.yaml` 解决应用出站需求，为 `maintenance` 补充 `SIGTERM` 退出与 `healthcheck`。
- **数据库约束、索引与存储 GC 闭环**：新增 `MaterialTextChunk(version, seq)` 唯一约束、`Tag` 大小写不敏感唯一约束、`Folder` 非自环约束、`MaterialRelation` 无向边去重与 `ChunkedUploadSession.total_size` 非负约束及高频复合索引；`run_storage_gc` 纳入 `MEDIA_ROOT/tiff_pages/` 并修复去重并发 TOCTOU；`UserSession.last_seen_at` 节流刷新，`run_maintenance` 同步清理过期会话与可配置保留期的审计/通知/分片记录。
- **灾备升级（`backup.sh`、`restore.sh`、`restore-check.sh`、`_archive_verify.sh`）**：默认启用流式 `format=3`（消除 `/tmp` 2× 爆盘，完整兼容 `format=1/2`），新增 `--pg-direct`、`--stage-dir`、`--encrypt age|gpg`、`--reindex`、安全 `.env` 解析、`trap` 失败原子写 `status.json` 与恢复前自动留存 pre-restore dump。

### 检索/OCR、动态水印、队列分流与可观测性（Track C）
- **段落排序、`.ipynb`/全归档索引与向量缓存**：PostgreSQL 段落检索改用 `ts_rank_cd` 数据库侧排序与精确分页；`process_version` 补齐 `.ipynb`（剥离 base64 图片）与 `.tar*`/`.7z`/`.rar` 内容索引；`hybrid.py` 增加批量 Embedding、内容/查询向量缓存与熔断。
- **逐页选择性 OCR 与流式低内存水印**：OCR 改为逐页低文本选择性识别与总 `deadline` 控制，保护混合 PDF 及 >`OCR_MAX_PAGES` 文档既有文本；`apply_pdf_watermark` 改为文件路径流式读写（ASCII 走轻量 PDF Form XObject，CJK 回退单份共享平铺 Stamp XObject + 短时磁盘缓存）并优雅容错加密 PDF；ZIP 导出对已压缩媒体启用 `ZIP_STORED`；公开分享页复用 `preview_stage.html` 与 `X-Accel-Redirect`。
- **预览线程安全、单遍 Diff、4 队列隔离与监控**：修复 `preview.py` 全局 PIL 状态竞争与线性 Markdown 围栏状态机；`diff.py` 合并为单遍 `SequenceMatcher`；RQ 拆分为 `search`、`notifications`、`default`、`ocr` 四队列；`/metrics` 禁止抓取线程同步 `os.walk` 并补齐延迟/RQ/OCR/Redis 指标与 `deploy/monitoring/` Prometheus 告警及 `systemd` 备份模板。

### 前端可靠性、跨浏览器 Popover 与 A11y（Track D）
- 修复 `upload-queue.js` 断点续传持久化、批次中止与 `AbortController` 取消、`detail-workspace.js` 下拉同步与 TIFF URL 保留、`ui-controls.js` 无 Popover 回退点击排除、`directory.js` 失败续传与目录树计数联动、`quick-preview.js`/`search-filters.js`/`publications-bulk.js` 键盘与筛选交互。
- 拆分 `@supports ((position-area: block-end) and (position-anchor: --a))` 与带 `anchor-scope` 声明适配跨浏览器定位回退，移动端抽屉开启时对 `.workspace-content-col` 设置 `inert` 并为 `#workspace-nav-panel` 添加 `aria-modal="true"`，清理重复 CSS 选择器。

### 离线 PDF 阅读器与科研工作流闭环（Track E，迁移 `0028_track_e_research_workflows`）
- **PDF 阅读器增强（`teaminfo-pdf-viewer.mjs`、`preview_stage.html`）**：Strict-CSP 独立叠加 `<canvas>` 命中高亮、无障碍可复制当前页文本摘录抽屉、90° 顺/逆时针旋转、带视口虚拟化的连续垂直滚动、缩略图侧栏、每页批注数量徽章与跨设备续读进度同步（`RecentMaterialAccess` + `/materials/<id>/reading-progress/`）。
- **成果筛选、笔记导出、批量 PDF 配对、智能补全与科研看板**：`cas_partition`、`ccf_rank`、`year_from`、`year_to` 全链路接入 Web/API 筛选与成果分布芯片；`SavedFilter` 支持 `home`/`publications` 作用域；新增单篇/合集 Markdown 阅读笔记导出（`/materials/<id>/notes.md`、`/collections/<id>/notes.md` 及合集 ZIP `NOTES.md`）；新增 `has_file=0` 书目批量拖拽 PDF 智能匹配向导（`/publications/match-pdfs/`）；新增默认关闭（纯内网安全）的 DOI/arXiv 外部元数据补全器、重复成果预警与 `cites` 关联推荐；`run_maintenance` 增补审阅截止期幂等提醒；新增严格 ACL 隔离的课题组科研统计看板（`/publications/stats/`，原生语义 SVG/CSS 图表）。

### Agent/CLI/MCP 升级、供应链加固、模块化拆分与覆盖率抬升（Track F）
- **`/api/v1/` 扩展与 OpenAPI 同步（84 路径 / 104 操作）**：补齐外链分享 CRUD/revoke、文内页码匹配、阅读进度同步、Markdown 笔记导出、无附件 PDF 配对与科研统计 API，并将 `zip-entries`/`zip-download` 扩展支持 `.tar*`/`.7z`/`.rar` 单成员下载。
- **CLI 与 MCP 升级**：`teaminfo_cli.py` 新增 `share`、`page-matches`，修复 `sync push`（默认 `--on-conflict fail`、自动大分片续传、`--confirm-public`、并发建目录 `409` 恢复与水印防回写清单）与 `sync pull`（默认 `--on-conflict skip`、`backup`/`overwrite`、下载校验与 `.teaminfo-sync-manifest.json`）；`teaminfo_mcp.py` 扩展至 **80 工具**，新增 `--profile read|research|collab|admin|all`、`--tools`、`--subprocess`、Tool Annotations、`2025-06-18` 协议协商、`resources`、`prompts` 与线程安全的低延迟进程内调度。
- **供应链、模块化与测试基线**：`Dockerfile` 锁定 `python:3.13-slim-bookworm@sha256:...` 与 `pip install --require-hashes`（`web` 保留 `7zip`/`libarchive-tools`/`fonts-noto-cjk`，`tesseract-ocr*` 与 `poppler-utils` 迁至 `worker`），新增 `VENDOR_MANIFEST.json`（179 文件 SHA-256），CI 固定 Actions/服务镜像 SHA 并新增 `pip-audit` 与真跑 `backup.sh --mode postgres` DR 门禁；渐进拆分 `services/graph.py`、`material_ops/`、`preview/`、`api/views_read/`、`views/materials/`、`views/uploads/`、`detail_*.html`、`app-overlays.css`/`app-widgets.css` 与 `upload-hasher.js`/`upload-chunked.js`（全量保留导入兼容与零 SQL 回归）；全量单测提升至 **952 项**、覆盖率门禁 **`>= 85%`**、E2E 用例 **400 项**（43 个测试模块），并完成全仓文档零漂移同步。

## [2026-12-13] - UI/UX 精雕与核心科研工作流体验闭环

### 修复与结构去冗余（R1）
- **快速编辑元数据保留完整分组与合集（`detail-workspace.js`、`detail.html`）**：精准更新 `[data-taxonomy-group="classification"]` 与 `[data-taxonomy-group="tags"]` 子组，保留 `.group-tag` 项目组标签与 `所属专题合集` 链接不被误清空。
- **详情页扁平化与冗余入口收敛（`detail.html`、`materials.py`、`shares.py`、`teaminfo-pdf-viewer.mjs`）**：将右侧检查器外部分享从嵌套 `.detail-card` 重构为扁平 `.detail-section` 内 `<details class="detail-shares-details">`（带有效数量徽章与提交/出错自动展开）；移除 Hero 区重复的「在线预览」按钮（保留工具栏「独立窗口打开」）；PDF.js 首页渲染成功后自动隐藏 `[data-pdf-fallback-bar]`，失败或无 JS 时保留兜底条。
- **全页严格唯一 `aria-current="page"`（`base.html`、各 `<main>` 子导航模板与样式表）**：移除侧栏主导航重复的「个人设置」链接（统一由 `.rail-dock` `<nav class="sidebar-account-nav">` 与命令面板承接），并将 `<main>` 内面包屑切换为 `aria-current="location"`、筛选/视图/树节点/版本/图谱/章节激活项切换为 `aria-current="true"`。
- **消除 `teaminfo:pdf-jump` 双渲染竞态（`teaminfo-pdf-viewer.mjs`）**：统一为 `document` 级单监听并按 `[data-pdf-viewer]` 归属过滤，避免同拍双触发导致的跳页渲染取消。

### 新增与优化（R2–R4）
- **PDF 沉浸精读闭环与全站快速预览统一（R2）**：
  - PDF 工具栏收敛主高频控件并将「护眼纸面」（`teaminfo:pdf-paper-tone`，支持浅暖/深石墨反转及 `forced-colors: active` 重置）、「复制本页链接」与「回到第 1 页」收拢至 `popover="auto"` 菜单；仅在从 `localStorage` 自动恢复至第 `N > 1` 页时显示可关闭/回首页的轻提示条；
  - 新增纯 DOM 解析渲染的 `pdfDoc.getOutline()` 书签「目录」侧抽屉（含外链安全过滤与键盘上下键导航）；
  - 桌面宽屏（`>= 1200px`）点击「批注当前页」自动展开「对照批注」并预填 `第 N 页` 聚焦正文输入框；
  - `#quick-preview-dialog` 按需动态 `import()` 离线 `teaminfo-pdf-viewer.mjs` 渲染 Canvas PDF（切换与关闭时严格调用 `cleanup()` 销毁 PDFWorker），支持检索卡片与段落卡片透传 `q`/`page` 直达命中页，并以 `[` / `]` 切换上/下一条资料（同步更新 `#shortcut-help-dialog`）。
- **首页首屏减脂与段落检索一等公民化（R3）**：
  - 尚无已存筛选且未应用筛选时隐藏空态 `.preset-bar`，确保 `1440×900` / `1280×800` 首屏呈现 4–5 条完整资料；抽离共享 `partials/search_view_toggle.html` 分隔「资料展示形态」与「按正文段落（`view=passages`）」，空关键词点击时聚焦搜索框并给出状态提示；
  - `#passage-results-list` 接入 `j`/`k`/`Enter`/`p`/`s` 键盘流、`.card-thumb-ext` 徽章、目录路径链接、直达命中页快速预览（单次批量 SQL 零 N+1）及同文档连续命中柔和归组；
  - `⌘K` 命令面板输入关键词时动态呈现「按段落检索“关键词”」直达入口。
- **跨页一致引文、个人工作台与协作微交互（R4）**：
  - `detail.html` 补齐与成果库一致的 6 种引文格式（`BibTeX` / `GB/T 7714` / `APA` / `IEEE` / `RIS` / `CSL-JSON`），`publications.html` 批量栏收敛为「复制 GB/T 7714 + 更多格式 ▾ (`popover="auto"`) + 取消选择」；
  - `/workbench/` 新增可点击锚点概览、`继续阅读 / 最近访问`（`workbench.js` 叠加 `读至第 N 页 · 继续阅读` 徽章与直达链接）、紧凑空态摘要条及未解决批注直达 `#annotation-<id>` 链接；
  - `/notifications/` 强化未读左缘强调线并支持渐进增强的无刷新「标为已读」与侧栏徽章同步；`collection_detail.html` 补齐文件类型徽章、快速预览与原子事务「上移 / 下移」按钮排序；
  - `app.css` `:root` 统一定义 `--pdf-paper-bg` 与 `--media-backdrop` 语义令牌，清理 `detail.css` 硬编码色值并同步新手引导与文档。

## [2026-12-11] - 全文段落检索、PDF 页码直达、OCR 补齐与阅读器/批注精读闭环

### 修复与优化（R1 页码分块、文本提取与 OCR 可靠性）
- **单页 PDF / 图片 OCR / Office 预览页码分块修复（`library/services/search/passages.py`、`tasks.py`）**：
  - `iter_text_chunk_spans()` 新增可选 `default_page_number: int | None = None` 参数（保持 5 元组生成器与既有调用兼容），`sync_version_text_chunks()` 为页数明确为 `1` 的分页类文档（单页 `.pdf`、全部 `OCR_IMAGE_EXTENSIONS` 图片、已生成 PDF 预览的 `.docx`/`.docm`/`.doc`/`.pptx`/`.ppt`/`.xls`）写入 `page_number=1`，同时保持纯文本、Markdown、`.ipynb`、源码、`.csv`、`.xlsx` 与压缩包为 `page_number=None`。
  - Office 提取新增 `_enrich_office_text_from_preview_pdf()`，仅对 PDF 预览类 Office 格式（严格排除 HTML 表格预览的 `.xlsx`）补充真实 `\f` 分页正文与 `extraction_meta["page_count"]`，遇到无效/模拟 PDF 字节时安全保留原 XML 正文。
- **PDF 按页容错提取与 `pdftotext` 回退（`library/services/tasks.py`）**：
  - `_extract_pdf_pages_bounded()` 为逐页 `page.extract_text()` 增加异常隔离（防止单页触发 `pypdf.errors.LimitReachedError` 等流错误导致整份 PDF 提取归零），并在单页报错或有效字符 `< 30` 时回退调用容器内置 Poppler `pdftotext -enc UTF-8`（保留 `\f` 分页符并取更完整结果）。
  - 外层 `PdfReader(...)` 失败时同样先尝试 `_run_pdftotext_bounded()`，再交由 `should_run_ocr()` / `run_ocr()` 兜底，不再直接放弃扫描件 OCR。
- **图片标准化与水印/阴影扫描 PDF 抢救通道（`library/services/ocr.py`）**：
  - `_prepare_image_pages()` 对全部 `OCR_IMAGE_EXTENSIONS`（含 `.jpg`/`.jpeg`/`.png`/`.webp`/`.bmp`/`.tif`/`.tiff`）经 Pillow 执行 `ImageOps.exif_transpose()` 并将透明/CMYK/调色板/16 位图像合成白底 RGB PNG 后再送入 Tesseract（根治损坏 JPEG 报 `ocr_status='unavailable'` 问题，并补齐单页图片 `page_count=1`）。
  - `_render_pdf_pages()` 在整批 `pdftoppm` 失败时自动逐页执行 `-f P -l P` 降级渲染，避免单页损坏丢弃其余页。
  - 新增纯 Pillow C 级背景匀光预处理（`BoxBlur(18)` → `ImageChops.subtract` → `ImageChops.invert` → `ImageOps.autocontrast(cutoff=0.5)`）与 `--psm 6` / `>= 220 DPI` 局部重渲染兜底：仅当首轮 OCR 页面有效字符 `< 15` 时触发，对正常清晰文档零额外耗时。
- **幂等页码回填命令与 OCR 补齐联动（`reindex_pdf_pages.py`、`ocr_backfill.py`）**：
  - 新增 `python manage.py reindex_pdf_pages`（支持 `--dry-run`、`--batch-size`、`--limit`、`--sleep`、`--enqueue`、`--material-id`、`--all`、`--no-meili`），幂等重算存量活跃 PDF/图片/PDF 预览 Office 文档的 `MaterialTextChunk.page_number`，并严格保护已有高质 OCR 正文与 `extraction_meta`（如已成功 OCR 的扫描合同不会被空文本覆盖）；同步更新 `ocr_backfill` 的 `_needs_ocr()` 使其可重试 `ocr_status='unavailable'` 或 `ocr_applied=True` 但有效字符为 0 的存量条目。

### 新增（R2 首页命中页码直达与 SSR「按段落」视图）
- **首页结果「命中第 N 页」直达（`library/views/search.py`、`templates/library/home.html`）**：无论走 Meilisearch 还是数据库回退，均通过 `get_material_matched_pages_map()` 以至多 **1 次批量 SQL 查询**（零 N+1）解析当前页可分页文档的首个命中页码及总命中页数，在列表/卡片/表格视图摘要旁展示「命中第 N 页（· 共 M 页）」直达链接（`/materials/<id>/?q=...#page=N`）。
- **Web 端 SSR「按段落（`view=passages`）」视图模式（`search.py`、`home.html`、`search-filters.js`、`search.css`）**：在首页视图切换栏新增「按段落」入口（空结果下仍保留 `.view-toggle` 方便来回切换），100% 服务端渲染并复用 `search_passages_page(..., material_queryset=...)` 与单次批量可见分组查询，展示 XSS 安全高亮段落摘录、页码徽章、`定位到第 N 页` 跳转与「查看详情」，并完整保持目录/分类/类型/标签筛选、分页及 `SavedFilter` 兼容。

### 新增（R3 Canvas PDF 阅读器双向精读闭环与无 JS 兜底）
- **轻量授权页码匹配接口（`library/urls.py`、`library/views/files.py`）**：新增 `GET /materials/<id>/preview/page-matches/?q=...&version_id=...`（基于 `get_version_matched_pages()` 返回去重升序 `page_number` 与摘录，严格校验 `accessible_materials` 与 404 存在性隐匿，响应头附 `Cache-Control: private, no-store` 与 `X-Content-Type-Options: nosniff`），挂载于 Web 路由，不改变 `/api/v1/openapi.json` 契约。
- **离线 Canvas PDF.js 阅读器增强（`teaminfo-pdf-viewer.mjs`、`detail.html`、`preview_stage.html`、`detail-workspace.js`、`detail.css`）**：
  - 维持 Canvas-only 渲染（零 TextLayer / 零 `.style.*` / 零内联脚本样式，Strict CSP 零违规）；
  - 新增工具栏**「文内查页」**检索与清除按钮，支持从 `?q=` 自动挂载或在阅读中动态检索，并在画布上方纯 DOM 渲染**「共命中 N 页」**导航条、页码胶囊、当前页摘录及**「上一命中页 / 下一命中页」**按钮；
  - 新增**「批注当前页」**按钮（有批注权限时显示，自动展开并滚动至批注区、填入 `#ann-location-input` 为 `第 N 页` 并聚焦 `#ann-body-input`）与**「复制本页链接」**按钮（生成带 `#page=N` 与当前查询词的规范链接，兼容纯 HTTP 剪贴板回退并播报 `aria-live`）；
  - 使用 `localStorage`（键 `teaminfo:pdf-pos:m<materialId>:v<versionId>`）按文档版本记忆上次页码与缩放比例（`0.6`–`2.4`），提供显式**「重置第 1 页」**按钮清除进度；
  - 新增聚焦作用域键盘翻页（`ArrowLeft`/`ArrowRight`/`PageUp`/`PageDown`/`Home`/`End`，严格豁免中文 IME 拼写期与输入框，且在预览面板 `hidden` 时不劫持外层快捷键）及切换「已提取全文」/「原始预览」页签或分栏后的画布自适应重绘。
- **100% 无 JS 渐进增强**：禁用 JS 时，`/materials/<id>/?q=...&page=N` 在服务端渲染命中页码与摘录跳转条，保留 `iframe[data-pdf-fallback]` `#page=N` 锚点及 `?view=original` / `?view=text` 链接中的 `q` 与 `page` 参数。

### 审计与文档运维同步（R4）
- **API / CLI / MCP 与导出契约核验**：确认 `/api/v1/openapi.json`（75 条路径、93 个 HTTP 操作）、`/api/v1/search/passages/`（`PassageHit`）、15 列成果导出（`library/services/exports.py`）与 `teaminfo_cli.py`/`teaminfo_mcp.py`（76 工具）完全兼容，并在 `skills/teaminfo-library/references/cli-reference.md` 补充单页/Office 预览 `page_number` 说明。
- **文档与运维同步**：补全本轮与 R6 变更日志、更新 `PRODUCT.md`（确认 MIT 开源协议与测试规模）、更新用户指南与技术运维文档（明确 `compose.yaml` `--profile maintenance` 与 `scripts/backup.sh` 状态核查及存量回填步骤）。

## [2026-12-09] - R6（Tracks C0–C4：企业级安全治理、多格式精深预览、OCR、段落检索与分片上传）

### 安全与治理（Tracks C0 & C4，迁移 `0022` / `0025`）
- **职责分离（SoD）、双因素认证（2FA）与企业身份源（OIDC / LDAP）**：`UserAccountState` 新增 `security_role`（`standard` / `ops_admin` / `auditor`，早期设计草案曾暂名 `security_admin`）；新增可选 TOTP 双因素认证（`UserTOTPDevice`、`/login/2fa/`、`totp.py`）、外置 OIDC 与 LDAP 认证接入（`/login/oidc/`、`oidc_ldap.py`）以及活跃会话追踪与吊销（`UserSession`、`/account/sessions/`）。
- **分组密级、动态 PDF 水印、受控外链与 PAT CIDR 白名单**：`ArchiveGroup` 新增 `sensitivity`（`normal`/`internal`/`confidential`/`secret`，对高密分组 PDF 下载与预览动态叠加防泄密水印 `watermark.py`）与 `allow_external_share`；新增受控外部临时分享链接（`ExternalShareLink`、`/s/<token>/`、`/materials/<id>/shares/`）；`PersonalAccessToken` 新增 `allowed_cidrs` 网段约束；新增上传内容安全扫描（`MaterialVersion.security_flags`、`content_security.py`）。
- **2 GiB 可断点续传分片上传**：新增 `ChunkedUploadSession` 模型及 Web（`/upload/chunked/*`）与 API（`/api/v1/uploads/chunked/*`）断点续传接口（支持每片 `X-Chunk-Sha256` 校验与中断恢复），Nginx 对分片路由放宽流式缓冲。

### 新增（Tracks C2 & C3：OCR、多格式预览、协同工作台与混合/段落检索，迁移 `0023` / `0024`）
- **离线精深预览与 OCR 文字提取**：引入完全自托管的离线 PDF.js、KaTeX 与 Mermaid 资产（含 `/materials/<id>/preview/diagram-frame/` 沙箱渲染）；新增扫描 PDF 与图片 OCR 流水线（`ocr.py`、`manage.py ocr_backfill`，支持 `http`/`rapidocr`/`tesseract` 链与 `extraction_meta`）；新增 PDF/OOXML 元数据自动提取与一键采纳（`suggested_metadata`、`/materials/<id>/adopt-metadata/`）；支持 `.tar.gz`/`.7z`/`.rar` 在线目录浏览与安全转 ZIP（`archives.py`、`convert-to-zip`）。
- **学术成果计量扩展与汇编导出**：`Journal` 新增中科院分区、CCF 等级、影响因子与 ISSN 字段；`PublicationMetadata` 补充 `entry_type`/`citation_key`/`booktitle`/`publisher`；支持 **RIS / CSL-JSON / IEEE** 导出、年度/基金成果汇编报告（`/publications/compile/`）以及 `/manage/bulk-metadata/` 批量元数据编辑。
- **个人工作台、通知、同义词与混合/段落检索**：新增个人工作台（`/workbench/`）、审阅指派与截止期（`assigned_reviewer`/`due_date`/`due_note`）、站内通知与企业微信/飞书/钉钉 Webhook 推送（`Notification`、`NotificationWebhook`、`/notifications/`、`/manage/webhooks/`）、管理员同义词词典（`SearchSynonym`、`/manage/synonyms/`）、`MaterialTextChunk` `page_number`/`char_start`/`char_end` 与 `/api/v1/search/passages/` 段落检索、可选 Meilisearch 混合/语义检索及 1–2 跳关系图谱与相似资料推荐（`graph.py`）。

### 运维可观测性与生态对齐（Ops & API/CLI/MCP）
- **MIT 协议、健康探针、维护守护与备份状态**：确立 MIT 开源协议（[`LICENSE`](LICENSE)）；新增 `/health/live`、`/health/ready`、`/metrics` 监控端点与 `AuditLog` CSV 导出（`/manage/audit/export/`）；`compose.yaml` 新增按需 `maintenance` profile（`manage.py run_maintenance`）、`nginx` 通过 `deploy/nginx-main.conf` 固定 `worker_processes` 避免高核主机耗尽 `pids_limit`，`scripts/backup.sh` 自动原子更新 `backup-status/status.json` 并在 `/system/` 展示；`/api/v1/` OpenAPI 3.1 扩展至 75 路径 / 93 操作，`teaminfo_mcp.py` 扩展至 76 个工具，并完成全站 UI/UX 自然文案与留白打磨。

## [2026-12-09] - R5.3（Track A 测试/CI 并行加速 + Track B Web/API 对齐、细粒度协同与知识流）

### 新增（Track B1：Web / API 对齐与高频体验补齐）
- **版本标签与变更说明（迁移 `0019_b1_version_notes`）**：为 `MaterialVersion` 新增 `version_label`（`<=64` 字）与 `change_note`（`<=300` 字），完整打通 Web 上传/替换/回滚弹窗、`/api/v1/`、`teaminfo_cli.py` 与 `teaminfo_mcp.py`。
- **上传前 SHA-256 查重预检与三选一交互页**：新增 ACL 严格过滤的 Web `/upload/check-hash/` 端点；HTTPS / `localhost` 安全上下文下浏览器通过 `crypto.subtle` 自动预检，明文 HTTP 或无 JS 环境由服务端自动检测重复并渲染三选一确认页（无需重选文件即可直接作为新版本 `v+1` 升级、创建独立条目或取消）。
- **统一批量整理（`bulk_materials` ↔ `batch-organize`）**：对齐 Web 与 API 批量整理能力，支持单次事务内组合修改标签增/删/覆盖、资料类型、资料日期（含清空）、分类、目录移动、项目组与专题合集，并统一实施 HTTP `409` 乐观锁保护与 `confirm_public` 公开暴露确认。
- **检索与筛选增强**：将标准化标签分词、`has_file` 与 `status` 纳入 Meilisearch 与数据库回退检索；首页与成果列表支持可点击标签及 `我的收藏（starred）`、`文件夹范围（recursive）`、`正文附件（has_file）` 与 `处理状态（status）` 筛选。
- **目录统计、待整理分诊与深度护栏**：使用单次 `GROUP BY` 查询展示子目录直属/含子目录资料数，支持目录排序与子文件夹分页；拆分「待整理资料」与「跨项目共享资料」独立分诊；Web `folder_action`/`batch_folders` 强制校验 20 层嵌套与 2048 字符路径上限。
- **回收站自助恢复与单资料变更审计**：开放普通成员在 `/recycle-bin/` 检索并自助恢复本人上传或当前可管理的软删除资料（永久彻底清理仍严格限系统管理员，`/api/v1/recycle-bin/*` 维持 404）；`detail.html` 为可管理/编辑成员展示脱敏后的单资料结构化 `AuditLog` 变更差异。
- **`/api/v1/` 与 CLI/MCP 对齐**：补齐 `/api/v1/materials/deleted/`、版本恢复/重试、上传批次状态、文件夹 ZIP 下载及对应 CLI/MCP 工具与 OpenAPI 规范同步。

### 新增（Track B2：细粒度角色、标签分面、安全 ZIP 与协同工作流）
- **4 级分组角色与细粒度锁治理（迁移 `0020` / `0021`）**：引入 `GroupMembership` 四级角色（`viewer` 只读查看者 / `contributor` 协作成员 / `editor` 内容编辑者 / `manager` 项目组负责人）并完成历史 M2M 双向同步与回填；新增公开组写入策略 `ArchiveGroup.allow_public_write`（默认开启，可切换为仅管理员/员工可写）、`Folder.is_locked` 与 `Material.is_locked`（锁定后仅负责人/管理员可改）、双负责人跨项目移动、项目负责人管理本组成员及「毕业/离组资料所有权批量移交」。
- **规范化 `Tag`、同义词合并与上下文动态分面**：新增 `Tag` 模型并与 `Material.tags` 双向同步，提供严格按 ACL 隔离的 `/tags/suggest/` 与 `/api/v1/tags/` 自动补全/计数及 `/manage/tags/` 同义词重命名合并；Meilisearch 与回退检索新增 `folder_path`、`extra_metadata` 与 `annotations_text` 索引，首页新增 ACL 严格的上下文动态分面（`/search/facets/`，按资料类型动态展示法律状态/项目阶段/学位类别计数及热门标签分面）。
- **安全 ZIP 单文件预览/下载、原子解压导入与归档导出**：支持 ZIP 内单成员在线预览与下载（强制校验路径穿越、符号链接与压缩炸弹，响应附加 `X-Content-Type-Options: nosniff` 与沙箱 CSP）；支持上传或详情页一键「解压并保留目录结构导入」（原子事务失败自动回滚）；文件夹打包下载新增可选 `MANIFEST.json`（含 SHA-256 与元数据）与 `references.bib` 归档导出。
- **目录脚手架模板、生命周期状态、文本 Diff、阅读清单与嵌套批注**：新增 `FolderTemplate`（`/manage/folder-templates/`，支持目录页一键生成标准化目录树）；新增 `Material.lifecycle_status`（`draft` 草稿 / `in_review` 待审阅 / `approved` 已审定 / `final` 定稿 / `archived` 已归档 + HTTP `409` 并发保护）；新增基于 `difflib` 的版本文本对照差异视图；新增个人私密阅读清单与横向专题合集（`/collections/`、`CollectionItem` `SeparateDatabaseAndState` 支持序号排序与策展备注）；批注升级为带 `location_hint`（位置线索）、一级回复讨论串与 `resolve`（标记已解决/重新打开）的协同流。
- **CLI 双向增量同步与 62 工具 MCP 扩展**：`teaminfo_cli.py` 新增 `sync push` / `sync pull`（支持 `--dry-run`、`.teaminfoignore`、SHA-256 增量比对、符号链接/路径穿越拦截及 `409`/`429` 重试策略），`teaminfo_mcp.py` 扩展至 **62 个** 与 CLI 对齐的工具并同步 `OpenAPI` 与 `SKILL.md`。

### 优化与基建（Track A1 + Track A2：E2E 引擎与 GitHub Actions CI 加速）
- **Track A1（E2E 五大基础设施瓶颈消除）**：
  - 在 `config/settings.py`、`tests/e2e/run_e2e.py` 与 `tests/e2e/harness.py` 中新增非生产门控 `TEAMINFO_TEST_FAST_HASHERS=1`；
  - 跨 WSGI 与子进程 `LiveE2EServer` 复用预收集只读 `STATIC_ROOT`（`TEAMINFO_E2E_SHARED_STATIC_ROOT`），消除重复 `collectstatic` 开销；
  - 将重复 Playwright 包装合并至持久化 `tests/e2e/playwright_runner.py`，支持按 `(base_url, username)` 缓存 `storageState` 并以 `waitUntil: "load"` + 就绪探测替代高耗时等待；
  - 去重重叠的 `axe-core` 路由矩阵为 PR 精简清单（~34 条核心路由），完整 4 视口 × 3 主题全矩阵由 `--full-a11y` 按需触发；
  - `tests/e2e/run_e2e.py` 新增成本加权 `--shard k/N` 与本地隔离 `-j N` 并行执行器，并将 `F3`/`F10`/`F12`/`F13` 重构为类级共享 `LiveE2EServer`。
- **Track A2（GitHub Actions CI 流水线精简与断言解耦）**：
  - `.github/workflows/ci.yml` 去重 `push`/`pull_request` 触发器、保留 `main` 非取消并发并新增路径过滤（仅文档 PR 仅执行 `lint-and-checks`；`docker-validate` 仅在容器/依赖变更时运行并启用 BuildKit `type=gha` 缓存）；
  - `unit-tests` 启用并行覆盖率（`--parallel-mode --concurrency=multiprocessing` + `--parallel=auto`、`--fail-under=80`），并拆分 `<5s` 的 `library/tests/test_debug_static_handler.py` 替代耗时的整套 `--debug` E2E 作业；
  - `e2e-tests` 改为 **3 分片** `DJANGO_DEBUG=0` 并行执行（缓存 Playwright Chromium，`full_matrix` 时追加 `--full-a11y`）；
  - 精简 `postgres-topology-integration`（移除冗余 LibreOffice 安装、将 `pub_date_idx` 与 `MAX_DB_INT32` 断言合并至 `PostgresAndServicesTopologyTests`、PR 聚焦 13 个核心 DB 测试模块）并解耦脆弱的字面量/FakeDOM 断言。

### 性能对比（Before vs After 实测基准）

| 指标 / 目标套件 | 优化前（Baseline `ba916ee` / Run `48069856548`） | 优化后（R5.3 实测 / Run `48093451326`） | 提升幅度 |
| :--- | :--- | :--- | :--- |
| 单元测试 + 并行覆盖率 | `96.59s`（544 tests，覆盖率 85%） | **`28.08s`**（573 tests，覆盖率 81%） | **3.44x 加速**（+29 项新回归测试） |
| `test_phase3_a11y_axe.py` | `266.86s` | **`75.99s`** | **3.51x 加速** |
| `test_f8_ui_playwright.py` | `49.06s` | **`12.15s`** | **4.04x 加速** |
| `test_f3_search_export.py` | `9.27s` | **`3.93s`** | **2.36x 加速** |
| `test_phase3_governance_and_scale.py` | `79.77s` | **`45.93s`** | **1.74x 加速** |
| `a11y_axe.py --smoke` | `48.49s` | **`13.08s`** | **3.71x 加速** |
| 全量 E2E 套件（`run_e2e.py -j 4`） | 串行基线约 23–25 分钟级（33 模块 / 372 tests） | **`2m41.94s`**（35 模块 / **377 tests**，4 并发 worker） | **全套 377 项零失败通过** |
| GitHub Actions PR CI（Wall-Clock / Runner-Min） | Run `48069856548`：`25m46s` / `~56.2 runner-min` | Run `48093451326`：**`~4m20s` wall-clock** / **`~16.2 runner-min`**（3 shards） | **耗时 -83%，算力消耗 -71%** |

### 功能验证清单（R5.3 Functional Verification Checklist）
- [x] **代码规范与迁移一致性**：`.venv/bin/ruff check .`、`ruff format --check .`、`DJANGO_DEBUG=1 python manage.py check` 与 `makemigrations --check --dry-run` 全部零告警通过（SQLite 与 PostgreSQL 18 迁移 `0019`–`0021` 均通过校验）。
- [x] **并行单测与覆盖率门禁**：573 项单元测试 `28.08s` 全通过，分支与语句总覆盖率 `81%`（满足 `--fail-under=80`），含 `test_debug_static_handler`、`test_b1_parity_and_friction` 与 `test_b2_roles_knowledge_workflows`（含 Gate 2 回归）。
- [x] **并行 E2E 与无障碍/CSP 门禁**：`run_e2e.py -j 4` 全部 35 模块 377 项 E2E 用例 `2m41.94s` 零失败通过，覆盖 B1 对齐、B2 协同流、Strict CSP 零内联、零外部请求、`axe-core` WCAG 2.2 AA 与 4 视口零水平溢出。
- [x] **Agent CLI / MCP / Skill 契约对齐**：`teaminfo_cli.py sync push`/`pull`（`.teaminfoignore`、SHA-256、符号链接/穿越拦截、409/429 重试）、62 工具 `teaminfo_mcp.py` 与 `SKILL.md`（`<500` 词）全链路闭环通过。
- [x] **CI 3 分片与混合架构门禁**：GitHub Actions PR CI Run `48093451326` 以 `~4m20s` / `~16.2 runner-min` 通过 3 分片 E2E、PostgreSQL 拓扑集成与 500 份文档规模 SQL 预算检查。

## [2026-12-08] - UI / UX 企业级质感深度精修（视觉微阶、交互闭环与全站页面打磨）

### 优化与精修
- **双主题光学微阶、四级高程阶梯与排版节奏（`app.css`、`DESIGN.md`、`.impeccable/design.json`）**：建立 `--shadow-xs` / `--shadow-sm` / `--shadow-md` / `--shadow-float` 四级高程阶梯与 `--surface-elevated` / `--surface-hover` / `--border-subtle` 微阶令牌；基于 `@supports (color: color-mix(in oklab, ...))` 实现平滑中性混色（严格规避 Chromium `oklch` 低彩度色相偏移缺陷 `565837690`）并辅以传统十六进制与 `light-dark()` 回退；为浅/深双主题主按钮、面板与浮层引入克制 `1px` 顶边内高光（`--specular-top` / `--specular-overlay` / `--specular-primary`）；打磨 `<kbd>` 键帽微立体感、表头 `text-wrap: balance`、桌面工作区门控 `scrollbar-gutter: stable`（排除移动端与登录页全宽顶栏），以及 `.table-wrap` 纯 CSS 滚动边缘提示阴影。
- **全组件交互态闭环、顶层 `@starting-style` 微动效与低闪烁加载骨架（`app.css`、`app-core.js`）**：补全按钮、输入框、增强下拉（`.ui-select-trigger` / `.ui-select-popover`）、复选框与徽章的 `:active` 触感按压、`[aria-disabled="true"]`、`[aria-busy="true"]` 与聚焦/校验环状态；为 `<dialog>`、`#command-palette`、`#quick-preview-dialog`、`.action-popover`、`.toast` 与粘性批量栏升级 `150–160ms` `--ease-out-expo` `@starting-style` 入场/退场过渡，并将减少动态偏好改为定向关闭位移/扫光/视图过渡；为命令面板异步检索（`renderDynamicLoading`）与行内快速预览新增零内联样式骨架态，并为 `.processing-pill.processing` 与 `.empty-state` 补齐视觉反馈与描边图标圆章。
- **全站核心高频页面专项打磨（`login.html`、`auth.css`、`search.css`、`directory.css`、`detail.css`、`publications.css`、`upload.css`、`manage.css`、`account.css`、`guide.css`）**：
  - 登录页将左侧占位线框升级为与真实归档架构一致的主题联动矢量微工作台示意图（含目录树、PDF/PY/ZIP 归档行、代码行号槽、SHA-256 指纹与学术引文预览，并完整适配 `forced-colors: active`）并提升登录卡片高程质感；
  - 首页检索收敛头部纵向堆叠、细化 `.preset-chip` 与 `.material-list` / `.material-card` 视觉重心及 `j`/`k` 键盘激活态；
  - 资料详情页与快捷预览为 `.code-preview-lines` 打造类 GitHub 着色行号槽（CSS Grid + `subgrid` 跨行对齐，消除 10/100 行错位）与悬停行高亮，优化分段切换与右侧检查器元数据/危险区边界；
  - 成果库将桌面宽屏筛选栅格重构为对称 4 列（`>= 75rem`，按 `1.22fr / 0.85fr / 1.38fr / minmax(10.5rem, 0.95fr)` 配比，中等视口自适应多列，`<= 30rem` 自动单列），彻底消除 `1024px` 按钮折行与 `1280px` 作者输入框占位符截断；
  - 补全深色模式 `.table-wrap` 滚动边缘阴影（`--scroll-shadow`）、强制高对比度模式（`forced-colors: active`）下的侧栏/命令面板选中态与上传 `<progress>` 填充条、以及全站 `prefers-reduced-motion` 位移门控与命令面板异步中断清理；
  - 终审视觉核验修复详情页头部简介半宽分隔线（`detail.css`）、PAT 创建面板底部分隔线局部截断与双倍顶部留白（`account.css`）、使用手册检索框内嵌阴影/双聚焦环/高对比度轮廓与占位符截断（`guide.css`）、复选框聚焦光晕泄漏与表格滚动遮罩比例（`app.css`）、高对比度模式下分段激活标签辨识度（`app.css`、`search.css`、`detail.css`）、全站折叠箭头/复选框/缩放图 `prefers-reduced-motion: reduce` 补全、`/manage/users/` 表格操作列跨行对齐与 `390px` 移动端筛选输入框满宽排布（`app.css`、`manage.css`）以及登录示意图指纹右侧光学留白与代码槽直边贴合（`login.html`）；
  - 项目目录、上传投放区、系统状态/管理页、个人设置/Agent Skill 代码卡片及使用手册（右侧 TOC 轨对齐激活指示线）同步统一表面层次与微交互反馈。

## [2026-12-08] - Phase 4（Agent CLI/MCP 安全加固、离线包校验对齐与规模基准/CI 门禁补全）

### 安全与修复
- **P4-1 `teaminfo_cli.py` 幂等重试收敛、非回环明文 HTTP 拦截（Decision 3）、乐观锁对齐与 `bib-import` 参数补齐**：长连接复用下的断开重试收敛为仅允许幂等 `GET`/`HEAD` 请求（彻底杜绝 `POST`/`PATCH`/`DELETE` 在套接口重置时重复执行）；默认拒绝经非回环明文 `http://` 传输 Bearer PAT（退出码 `2`、`INSECURE_HTTP_WITH_TOKEN`），并提供显式 `--allow-insecure-http` 参数与 `TEAMINFO_ALLOW_INSECURE_HTTP=1` 逃生开关；对齐 Decision 2 在 `filter update` 与 `annotate edit` 中强制要求 `--expected-updated-at`（缺省报 `MISSING_EXPECTED_UPDATED_AT`）；`bib-import` 新增 `--author-role`、`--corresponding-authors`、`--journal-abbreviation` 与 `--entry-overrides-json` 四个元数据参数。
- **P4-2 `teaminfo_mcp.py` 启动前入参校验、受控超时与全链路脱敏（Contract #23）**：`_validate_tool_arguments` 在拉起 CLI 子进程前强制校验 Schema 中的 `enum`、`minimum` 与 `maximum` 约束（并在数值比较前显式拒绝布尔值 `bool`），违规直接返回 JSON-RPC `-32602`；`subprocess.run` 接入 `TEAMINFO_MCP_TIMEOUT`（默认 `120.0` 秒，对非正数/`NaN`/`Inf` 及非法格式安全回落默认值），并将 `TimeoutExpired` 与 `OSError` 分别映射为 `CLI_TIMEOUT` / `CLI_EXEC_ERROR`（所有输出与错误载荷统一脱敏为 `ti_pat_[REDACTED]`）；子进程环境完整透传 `TEAMINFO_ALLOW_INSECURE_HTTP`；`teaminfo_bib_import` Schema 与参数构造器同步补齐 `author_role`、`corresponding_authors`、`journal_abbreviation` 与 `entry_overrides_json`（保持 `additionalProperties: false` 且零暴露 `token`/`cookie`/`hard_purge`）。
- **P4-3 `install.py` 强制清单纳入 `teaminfo_mcp.py`（Contract #22）**：`REQUIRED_SKILL_FILES` 与 `_validate_skill_tree` 同步要求 `scripts/teaminfo_mcp.py` 存在且为有效 UTF-8 编码，与服务端离线包完整性及 `--check` 双向校验契约保持一致。

### 新增与完善
- **P4-4 `benchmark_scale.py` 路由/SQL 卫生断言与 CI 门禁扩展（Contract #24）**：`scripts/benchmark_scale.py` 预置 20 项 `UploadBatch` 样本并将 `upload_batch_detail`、`upload_batch_status`、`home_date_filter`、`home_year_filter` 与 `publications_year_filter` 纳入 `SQL_QUERY_BUDGETS` 与 `--assert-sql-budget` 测量，新增全局 SQL 卫生检查以拦截全量 `"extracted_text"` 读取及非 SARGable 的 `EXTRACT(` / `CAST(... AS date)` / `django_date_trunc`；`.github/workflows/ci.yml` 在 `lint-and-checks` 补齐 7 个 Shell 脚本的 `shellcheck -S warning` 静态检查，并在 `postgres-topology-integration` 校验 `0018` `pub_date_idx` B-tree 索引存在性与 `MAX_DB_INT32` `offset` 边界行为。

## [2026-12-08] - Phase 3（前端可靠性加固、按用户筛选隔离与目录拖拽上传闭环）

### 安全与修复
- **P3-1 `upload-queue.js` 多分片暂停续传、错误高亮、队列锁定与进度校准**：提取单/多分片共用的 `renderFieldErrors(fieldErrors)`（使用 `CSS.escape(fieldName)` 安全查找字段容器，并在 `confirm_public` 报错时自动显露 `#public-confirm-box`）、`setUploadingState(uploading)`（传输期锁定移除/清空/选文件/批量应用/提交控件并在 `finishUi` 恢复）与 `validateBeforeUpload(entries)`（`submit` 与 `retryBtn` 共用）；多分片因网络或校验/HTTP 报错中止（非用户主动取消）时将剩余未发条目统一标记为 `"paused"`，待传过滤统一使用 `entry.status !== "done"`；仅在分片/条目实际成功时累加 `completedBytes`，失败或中止分片仅清零 `chunkLoadedBytes` 而不虚增已完成字节数。
- **P3-2 `ui-controls.js` 事件监听生命周期清理与 `rAF` 聚焦竞态修复**：`enhanceSelect` 内部引入实例级 `AbortController`（将 `{ signal: ac.signal }` 传入 `boundLabel`、`trigger`、`select`、`select.form`、`popover`、`searchInput` 与 `listbox` 监听器并在 `destroy()` 中调用 `ac.abort()` 彻底释放）；`openPopover` 内 `requestAnimationFrame` 搜索框聚焦回调增加 `!isOpen || !searchInput?.isConnected` 守卫，消除浮层提前关闭引起的焦点窃取竞态，同时保留 `selectDestroyMap` 与 `deleteDynamicCssRule` 契约。
- **P3-3 按用户隔离 `localStorage` 已存筛选预设**：`templates/library/home.html` 为 `.preset-bar[data-saved-presets]` 注入 `data-user-id`，`search-filters.js` 对登录用户改用独立键 `teaminfo:saved-filters:u<userId>`（仅匿名场景回退 `teaminfo:saved-filters`）；在 `isServerSynced === "1"` 时严格以服务端 SSR 预设为准，不再读取、迁移或上传旧版未区分用户的 `teaminfo:saved-filters` 键，防止公共终端跨账号预设串扰。
- **P3-4 目录直接拖拽上传公开组 `<dialog>` 确认、顺序分片与批次链接**：`library/views/directories.py::browse` 与 `templates/library/directory.html` 在 `section.directory-main` 输出 `data-group-is-public`、`data-has-private-groups`、`data-chunk-max-files` 与 `data-chunk-max-size-mb`，并新增符合 Strict CSP 的原生 `<dialog id="drop-public-confirm-dialog">`；`directory.js` 补齐 `TeamInfoCore.getCsrfToken()` CSRF 回退、公开组二次弹窗确认（`confirm_public=yes`）、单批上限 `50` 文件 / `200 MB` 的顺序分片上传（第 0 片建立 `batch_id` 并续传），以及使用 `document.createElement("a")` + `textContent`（零 `innerHTML` / 零内联样式）安全渲染 `data.batch_url` 批次详情链接。

## [2026-12-08] - Phase 2（灾备脚本加固、存储治理可观测性与容器拓扑日志轮转）

### 安全与修复
- **P2-1 `backup.sh` 与 `restore.sh` 灾备安全性与原子性加固**：新增 `sqlite_quote_dot_arg` 转义含单/双引号路径的 SQLite 点命令参数并严格保留 `.timeout 15000`；`backup.sh` 通过 `TMP_ARCHIVE`/`TMP_SHA256`（`*.tmp`）原子落盘归档与 `.sha256` 校验文件并在 `EXIT` 陷阱自动清理失败残留；PostgreSQL 备份与恢复统一使用命令级 `PGPASSWORD="$DATABASE_PASSWORD" docker compose ... exec -T -e PGPASSWORD ...` 透传口令（杜绝父环境 `export` 与命令行 `ps` 泄露）；`restore.sh` 解包媒体归档强制附加 `--no-same-owner --no-same-permissions`，并由 `EXIT` 陷阱追踪 `PRE_RESTORE_MEDIA`（`.pre-restore-*`）在 `mv`/`chown` 失败时自动回滚原目录。
- **P2-2 存储 GC 流式遍历、删除前 `st_mtime` 复核与 `/system/` 五类孤儿及队列观测**：`storage_governance.py` 将 `_iter_files_under` 改为基于 `os.walk(..., followlinks=False)` 的流式生成器（移除 `thumbnails/` 阶段 `list(...)` 包装），并在全部分阶段 `unlink()` 前重新 `stat()` 校验 `st_mtime <= cutoff` 消除并发覆写竞态；`/system/` 完整暴露并展示 `orphan_stored_file`、`orphan_preview`、`untracked_object`、`orphan_original` 与 `orphan_thumbnail` 五类孤儿存储明细以及 `rq_search_queue_depth` / `rq_failed_job_count` 队列观测指标；`audit.py` 在 `"system"` 分组注册 `system.storage.refresh` 审计动作与中文标签。
- **P2-3 `verify_topology.sh` 与 `compose.yaml` 日志轮转**：`scripts/verify_topology.sh` 将 `TRUSTED_PROXY_CIDRS` 收窄对齐为 `127.0.0.1/32,10.250.10.0/24` 并以只读方式挂载 `./tests/integration:/app/tests/integration:ro` 至 `web` 容器；`compose.yaml` 为全部 6 个服务（`db`、`redis`、`meilisearch`、`web`、`worker`、`nginx`）统一配置 `json-file` 日志轮转（`max-size: "20m"`、`max-file: "5"`）。

## [2026-12-08] - Phase 1（全链路正文减负、N+1 消除、SARGable 索引与检索/传输治理）

### 优化与修复
- **P1-1 全链路 `extracted_text` `.defer()` 减负与 N+1 热点消除**：补齐 Web `upload_batch_detail`（嵌套 `Prefetch` 同时延迟 `material__current_version__extracted_text` 并预取 `material__groups`）、`upload_batch_status`、`material_annotation_create`/`material_annotation_edit`、`restore_version`（GET 路径）、`_enqueue_processing` 异常/背压路径以及 API `_materials_upload_view` 响应水合与批注读写/删除路径的 `.defer("extracted_text")`；在 `batch-organize` 预加载 `col_group_map`、上传循环前预加载 `active_categories`、在 `material_relation_search` 使用 `.only(...).prefetch_related(None)` 消除冗余 `groups` 预取，并显式确保 `build_publication_queryset` 与 `workspace_quick_search` 保持有界查询预算。
- **P1-2 搜索队列隔离、分布式锁与窗口重放、平衡高亮、`updated_at` 排序及分面失效**：`enqueue_index_versions` 与 `system_reindex_search` 优先投递独立 `"search"` RQ 队列以隔离繁重转码任务；`rebuild_search_index_all` 增加 `teaminfo:search:rebuild_lock` 缓存分布式锁（仅持锁者释放）及 `/swap-indexes` 原子切换前的 `rebuild_started_at` 增量窗口重放；重写 `highlight_meili_formatted` 在 HTML 转义后通过令牌遍历配对 `<mark class="search-hl">` 与 `</mark>`，彻底消除未闭合或孤立标签；`map_sort_to_meili` 与检索排序白名单补齐 `"updated_at": ["updated_at:asc"]`；`views/search.py` 查询筛选统一委托 `apply_material_queryset_filters`；`soft_delete_folder_subtree`、`move_materials` 与 `batch_folders` 经 `transaction.on_commit(bump_facet_catalog_version)` 同步失效分面缓存。
- **P1-3 SARGable 日期/年份查询改写与 `0018_publication_date_index`**：新增 `local_date_range_bounds` 与 `year_date_bounds`（半开区间 `[start, end)`），改写 `material_query.py`、`api/views_read.py` 与 `views/search.py` 全部 10 处非 SARGable `__date__gte`/`__date__lte`/`__year` 查询（消除 SQL 中的 `EXTRACT`/`CAST`/`django_date_trunc`）；保持 `0001`–`0017` 历史迁移不变，新增 `library/migrations/0018_publication_date_index.py` 为 `PublicationMetadata.publication_date` 添加 `pub_date_idx` 索引。
- **P1-4 Range 断点续传审计配额治理与 `force=True` 旧预览清理**：Web `download_material` / `preview_content` 与 API `_material_download_view` 对 `304`/`416` 及 `start > 0` 续传实施去重与配额治理（仅在 `120s` 预热窗口内存在 `start == 0` 完整访问且单 `(user_id, version_id, kind)` 窗口内不超过 `60` 次时跳过重复审计与近期访问记录，未预热冷 `Range: bytes=1-` 请求或超额请求仍强制审计）；`process_version` 在 `force=True` 重处理生成新预览文件且路径变更后，通过 `transaction.on_commit` 核验无其余 `MaterialVersion` 引用后自动清理旧预览文件。

## [2026-12-08] - Phase 0（安全基线、并发锁、网关边缘转发与输入/解析防护加固）

### 安全与修复
- **P0-1 `_UNSET` 哨兵权限与查询卫生**：修复 `can_retry_material_version` 与 `annotate_material_display_flags` 默认传 `None` 覆盖 `_UNSET` 导致非 `staff` 项目组负责人权限旁路或循环 N+1 查询的问题；`retry_processing` 加锁查询补充 `.defer("extracted_text")`；保留 `upload_batch_detail` 与 `upload_batch_status` 的 `404` 存在性隐匿边界。
- **P0-2 Nginx 外置 TLS 转发协议映射与可选 Real-IP（Decision 1 Option A）**：`deploy/nginx.conf` 在 `http` 作用域新增 `map $http_x_forwarded_proto $teaminfo_forwarded_proto`（仅透传合法 `https`/`http`，其余值安全回落 `$scheme`），将 7 处代理位置的 `X-Forwarded-Proto` 切换为 `$teaminfo_forwarded_proto` 以消除 `ENABLE_HTTPS=1` 下的无限 `301` 重定向循环；新增顶层 `include /etc/nginx/realip*.conf;`（置于 `/etc/nginx/conf.d/*.conf` 之外避免 `nginx:1.28-alpine` 双重加载报错）支持按 `EXTERNAL_PROXY_CIDR` 还原真实客户端 IP，同时默认保持 `proxy_set_header X-Forwarded-For $remote_addr;` 单跳防伪造。
- **P0-3 并发乐观锁 TOCTOU 与事务一致性加固（Decision 2 Option B）**：`/api/v1/annotations/<id>/` 与 `/api/v1/filters/saved/<id>/` 的 `PATCH` 改为在 `transaction.atomic()` + `select_for_update()` 内强制校验 `expected_updated_at`（缺失或过期返 `409 CONFLICT_OPTIMISTIC_LOCK`），并同步更新 `library/api/openapi.py` 与 `teaminfo_cli.py`（`filter update` / `annotate edit` 强制 `--expected-updated-at`）；Web `saved_filter_edit` 捕获并发重名 `IntegrityError` 返 `400`；Web `upload`、`publications_import_bib` 与 `/api/v1/materials/upload/`、`/api/v1/publications/import-bib/` 在 `select_for_update()` 锁住 `ArchiveGroup` 后二次校验 `can_publish_to_group` 与 `requires_public_upload_confirmation`；`manage_categories` / `manage_journals` 改由事务包裹并通过 `transaction.on_commit` 触发索引更新。
- **P0-4 历史 `deletion_batch=None` 软删除子目录修复**：修复 `recycle_bin`、`folder_restore`、`/api/v1/folders/<id>/restore/` 与 `recycle_bin_batch`（`purge_folder`）中将 `None == None` 误判为与父目录同批删除的缺陷，支持历史无批次软删除子目录正常列表展示、单目录安全恢复（不牵连无关 `folder_deletion_batch=None` 资料）与彻底清理。
- **P0-5 API 403/405 限流、切片溢出、`strip_nul`、图像像素与 `.docx` 解析防护**：`api/auth.py` 在 `403 SCOPE_INSUFFICIENT` 与 `405 METHOD_NOT_ALLOWED` 拒绝前单次计数执行 per-PAT 限流（杜绝正常请求双倍扣减）；`/api/v1/materials/<id>/text/` 的 `offset` 上限收窄为 `MAX_DB_INT32 - 1` 防止 PostgreSQL 32 位整型溢出；`validation.py` 新增 `strip_nul` 并统一清洗 Web 表单/视图与 API `GET` 查询参数中的 `\x00`；`preview.py` 为图片校验与缩略图强制设置 `25_000_000` 像素上限与 `DecompressionBombError` 拦截；`tasks.py` 为 `.docx` 预解析增加 XML/rels 未压缩 `20 MiB`、压缩比 `<= 100`、`<!DOCTYPE`/`<!ENTITY` XXE 检查与 `1_000_000` 字符流式早停。
- **P0-6 `process_version` 惰性查询与脏正文残留修复**：`process_version` 在处理前初始化并在异常路径重置 `version.extracted_text = ""`，消除图片、不可预览二进制及失败任务重跑时的延迟字段 `SELECT` 与历史脏正文残留。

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
