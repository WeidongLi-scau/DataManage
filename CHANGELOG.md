# 变更日志

本文件记录 **DataManage（TeamInfo）** 的全部重要功能演进与问题修复，格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

## [未发布]

## [2026-11-30] — Agent API、跨平台 Skill、课题组手册、文档体系统一与 CI 修复

### AI Agent REST API（`/api/v1/`）与细粒度 PAT（L1）
- 新增 `PersonalAccessToken` 模型（`library/models.py`，迁移 `0012_personalaccesstoken`）：入库仅保存短前缀（`ti_pat_<8hex>`）与 SHA-256 `token_hash`，明文仅在创建时展示一次（`Cache-Control: private, no-store`），支持 `read` / `write` / `delete` 三级权限域（Web 表单默认仅勾选 `read`）。
- 实现严格的 Bearer 鉴权与安全护栏（`library/api/auth.py`）：拒绝 URL 查询令牌与 Session Cookie 回退，强制 `user.is_active=True` 与 `must_change_password=False`，支持 `AGENT_API_ALLOWED_CIDRS` 网段校验、单令牌限流（`429 RATE_LIMITED` + `Retry-After`）、`ArchiveGroup` 404 隐匿以及带 `source="agent_api"` 与 `token_prefix` 的全量审计落盘。
- 交付 28 条 `/api/v1/` 路由（37 个 HTTP 操作），覆盖能力自发现（`/capabilities/`、`/me/`、`/openapi.json`）、检索与 `fields` 裁剪、详情与三格式引用、全文分页切片（`offset`/`limit`）、`Range`/`X-Accel-Redirect` 下载、目录树、工作台、已存筛选、成果导出、SHA-256 查重、Multipart 上传（`dry_run`）、强制 `expected_updated_at` 乐观锁更新/替换（`409 CONFLICT_OPTIMISTIC_LOCK`）、原子批量整理（`batch-organize`）、目录/星标/批注/关联/`.bib` 导入，以及仅软删除与恢复（刻意不暴露永久清理接口）。
- 在 `/account/`、`/account/agent-skill/` 与管理员 `/manage/users/` 新增符合 Strict CSP 与 WCAG 2.2 AA 的 PAT 创建、查看与强制吊销界面。

### 零依赖 CLI 与跨平台 Skill（L2 / L3）
- 实现纯 Python 3.9+ 标准库 CLI [`skills/teaminfo-library/scripts/teaminfo_cli.py`](skills/teaminfo-library/scripts/teaminfo_cli.py)，支持环境变量 > `0600` 配置文件优先级、禁止命令行 `--token`、上传查重、`--dry-run` 预览、`--json`/`--table` 输出及稳定退出码（`0/2/3/4/5/6`）。
- 依 `/writing-skills` TDD 流程（RED → GREEN → REFACTOR）编写符合 `agentskills.io` 规范的 [`skills/teaminfo-library/SKILL.md`](skills/teaminfo-library/SKILL.md)（`< 500` 词）及 `references/` 速查文档。
- 实现三渠道单一事实源分发：`npx skills`、站内自托管离线包（`/account/agent-skill/bundle.{tar.gz,zip}`、`SHA256SUMS` 与 `install.{py,sh,ps1}`）及 `.claude-plugin/marketplace.json`，并在 `docs/technical/architecture.md` 定义薄 MCP Stdio 适配层扩展契约。

### 课题组使用手册、站内 `/guide/` 与文档体系重组
- 在 [`docs/guide/`](docs/guide/README.md) 新增 7 篇面向课题组成员与管理员的中文使用手册，并通过 `library/services/guide.py`、`library/views/guide.py`、`templates/library/guide.html` 与 `library/static/library/css/guide.css` 直接在站内 `/guide/` 渲染（`Markdown` + `nh3` 清洗、键盘可滚动表格/代码块、Strict CSP 与 WCAG 2.2 AA）。
- 统一整理项目文档体系为纯中文并消除重复：`docs/` 收拢为 `docs/README.md` + `guide/`、`technical/`（`architecture.md`、`deployment.md`）、`specs/` 三分区；移除重复的 `docs/agent-skill-guide.md` 与 `docs/design-system.md` 并分别吸收至 `docs/guide/`、`docs/technical/` 与根目录 `DESIGN.md`；根目录 `README.md`、`CONTRIBUTING.md`、`SECURITY.md`、`CHANGELOG.md`、`CODE_OF_CONDUCT.md` 与 `DESIGN.md` 同步更新为简体中文。

### CI 与可靠性修复
- 修复 Meilisearch v1.x 异步创建同名索引抛出 `index_already_exists` 导致 `ensure_index()` 失败的问题，并修正 `taskUid == 0` 布尔假值判断。
- 在 `library/views/files.py` 中将无效 `Range`（`416`）校验前置至 `X-Accel-Redirect` 之前，防止 Nginx 错误处理丢弃 `Cache-Control: private, no-store`。
- 修复 `tests/integration/test_topology.py` 中失效的 `UploadBatch` 字段参数、消除 `tests/e2e/a11y_axe.py` 在 CSS 过渡动画未结束时的对比度采样竞态、修正 `tests/e2e/test_phase3_tier4_workloads.py` 跨午夜日期筛选对齐，并将 `.github/workflows/ci.yml` 升级至 Node 24 原生 `@v7` Actions。

## [2026-11-29] — 平台协同、多格式预览与治理升级（阶段二至阶段三，`8427e91`）

- **协同与学术工作台（`0009`–`0011`）**：新增星标（`StarredMaterial`）、最近访问（`RecentMaterialAccess`）、服务端同步筛选预设（`SavedFilter`）、版本批注（`MaterialAnnotation`）、双向关联（`MaterialRelation`）、乐观锁并发保护（`expected_updated_at` HTTP `409`）、带重复预警的批量 `.bib` 导入、GB/T 7714 / APA / BibTeX 引用导出，以及 PostgreSQL `pg_trgm` / `SearchVector` GIN 索引。
- **多格式安全预览与流式传输**：扩展在线预览至 `.jpg`/`.jpeg`/`.webp`、`.pptx`/`.xlsx`（LibreOffice→PDF）、`.md`（`nh3` 清洗）、`.csv` 及纯文本/代码；支持 RFC 9110 `Range`、`ETag`/`304` 与 Nginx `X-Accel-Redirect`。
- **治理、规模化与 Strict CSP**：新增 `/manage/audit/` 审计日志中心、`gc_storage` / `verify_storage`、`scripts/restore-check.sh`、`scripts/verify_topology.sh`、`scripts/benchmark_scale.py`、`/recycle-bin/` 与 `/manage/*` 服务端分页、分片上传队列、请求级 nonce `StrictCSPMiddleware`、模块化 CSS/JS、自托管 `axe-core` WCAG 2.2 AA 门禁以及容器拓扑集成测试。

## [2026-11-27] — 安全审计、体验优化与运维完备化

- 加固 `staff` 与 `superuser` 角色边界、登录限流（`TRUSTED_PROXY_CIDRS` + Nginx `limit_req`）、`ENABLE_HTTPS=1` 部署检查、规范 `select_for_update` 加锁顺序、消除 N+1 查询、新增 `/health/` 与 `/system/` 诊断、支持明暗/高对比度主题与 IME 安全快捷键、模块化拆分 `library/views/`、`library/services/` 与 `library/tests/`，并新增宿主机备份恢复脚本（`scripts/backup.sh`、`scripts/restore.sh`）。

## 早期里程碑（`main`）

- **`0dde804`（PR #2 — `codex/project-folder-library`）**：新增项目组内嵌套目录树（`Folder`）、保留层级的整文件夹上传、跨项目权限确认移动、批量目录操作/ZIP 下载、按批次回收恢复与目录树筛选（迁移 `0007`、`0008`）。
- **`c0783a2`（PR #1 — `codex/team-library-workflows`）**：新增多项目组授权（`ArchiveGroup.managers`）、旧资料集合、分类与期刊目录、`PublicationMetadata`/BibTeX 导入导出、`StoredFile` SHA-256 去重、上传批次跟踪、自有 `/manage/` 管理中心与本地 SQLite 开发模式。
- **`59d6d25`**：首个 MVP 版本上线（Django 5.2、PostgreSQL 18、Meilisearch、Redis/RQ、LibreOffice 预览、Nginx 与 Docker Compose）。
