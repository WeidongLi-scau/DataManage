# DataManage (TeamInfo) — 课题组文档资料管理系统

DataManage (TeamInfo) 是面向课题组与科研团队的内部文档资料与成果管理系统，基于 Django 5.2 LTS 服务端渲染架构构建，提供分级项目目录、SHA-256 去重存储、PDF/DOCX/PNG 在线预览、中文全文检索与多角色权限隔离。

> **开源协议状态（License Status）：** 本仓库当前尚未包含 `LICENSE` 文件，开源协议尚待项目维护者确认并添加。在正式发布或二次分发前，请先与维护者确认授权条款（参见 [`CONTRIBUTING.md`](CONTRIBUTING.md)）。

## 核心功能

- **认证与账户隔离**：强随机初始密码（一次性展示、`no-store` 保护）、首次登录及管理员重置后强制修改密码、登录限流（支持 `TRUSTED_PROXY_CIDRS` 与 Nginx 限流）、严格的 `staff` 与 `superuser` 权限边界。
- **项目空间与多级目录**：以授权项目组（`ArchiveGroup`）为唯一权限边界，支持多级文件夹（`Folder`）、整文件夹选择/拖拽上传（路径最长 `2048` 字符、最多 `20` 层嵌套）、同项目/跨项目移动与批次回收恢复；旧资料集合（`MaterialCollection`）作为组内兼容组织维度，不扩展访问权限。
- **版本化与 SHA-256 去重存储**：内容寻址文件对象（`StoredFile`：`objects/<2>/<sha256>`）避免重复二进制落盘；每条资料独立保留元数据、分类、多组授权、不可变版本历史（`MaterialVersion`）与软删除状态。
- **一般资料与已发表成果**：支持记录类型切换、资料日期、期刊目录（`Journal`）、BibTeX 解析导入以及按筛选条件导出 Excel（XLSX）、CSV 与 BibTeX。
- **在线预览与中文全文检索**：支持 PDF、PNG/JPEG/WebP、Markdown/CSV/代码纯文本，以及 LibreOffice 转换后的 DOCX/PPTX/XLSX 在线预览（带 `CSP` 与 `nosniff` 响应头）；支持 Meilisearch 中文正文检索与筛选下推，在 Meilisearch 不可用时自动回退至数据库检索。
- **批量整理与管理中心**：提供 [`/manage/`](docs/architecture.md#权限与管理路由) 自有系统管理中心（成员、项目组、资料集合、分类、期刊目录、审计日志）、[`/system/`](docs/architecture.md#可观测性与运维端点) 系统状态诊断与 [`/health/`](docs/architecture.md#可观测性与运维端点) 健康检查。
- **明暗主题与无障碍设计**：原生遵循 `prefers-color-scheme` 浅色/深色主题、WCAG 2.2 AA 对比度、容器查询响应式管理表格、原生 `<dialog>` 确认框与中文输入法（IME）安全提交。详见 [设计系统与前端规范](docs/design-system.md)。
- **AI Agent 规范接口与跨平台 Skill**：采用 **L1（`/api/v1/` + 细粒度 PAT）→ L2（零外部依赖 CLI `teaminfo_cli.py`）→ L3（`agentskills.io` 标准 Skill 与三渠道分发）** 三层解耦架构，严禁 Agent 爬取 HTML 或绕过权限/乐观锁/回收站边界。详见 [Agent Skill 使用与部署指南](docs/agent-skill-guide.md)。
- **课题组使用手册与内嵌教程中心**：以 [`docs/guide/`](docs/guide/README.md) 为单一事实源，提供面向新成员、日常用户与管理员的分章节中文使用手册（涵盖快速上手、全文检索与预览、上传与目录管理、成果引用协作、AI Agent 与 Skill 接入实战以及常见问题排查）；登录系统后可直接在侧边栏「使用教程」（`/guide/`）或命令面板查阅，也可在仓库内离线阅读。

## 项目目录结构

```text
.
├── config/                  # Django 项目配置、根路由与 WSGI 入口
├── library/                 # 核心业务应用
│   ├── api/                 # L1 Agent REST API（/api/v1/、PAT 鉴权、限流、CIDR 与 OpenAPI 3.1）
│   ├── views/               # 按领域拆分的视图包（auth/search/uploads/materials/files/directories/workspace/workflows/management/system/guide）
│   ├── services/            # 领域服务（uploads/folders/exports/bibliography/search/tasks/validation/audit/preview/storage_governance/skill_bundle/guide）
│   ├── templatetags/        # 模板过滤器与标签（display_name、split_tags、can_preview 等）
│   ├── management/commands/ # bootstrap_admin、configure_search、rebuild_search_index、gc_storage、verify_storage
│   ├── migrations/          # 数据库迁移（0001..0012）
│   ├── static/library/      # 原生 CSS（css/*.css）与模块化 JS（js/*.js）
│   ├── tests/               # 单元与回归测试套件（347 项测试）
│   ├── search.py            # 向后兼容导入垫片（转发至 library.services.search）
│   └── tasks.py             # 向后兼容 RQ 任务垫片（转发至 library.services.tasks）
├── skills/teaminfo-library/ # L3 单一事实源 Skill（SKILL.md、references/、L2 teaminfo_cli.py 与跨平台安装器）
├── .claude-plugin/          # Channel 3 Claude Code 插件市场清单（marketplace.json）
├── templates/               # Django HTML 模板及自定义 403/404/500 页面
├── tests/
│   ├── e2e/                 # 独立黑盒 5 层端到端测试套件（354 项测试）
│   └── integration/         # PostgreSQL + Redis + Meilisearch + Nginx 容器拓扑集成测试
├── deploy/                  # Nginx 反向代理与限流配置
├── scripts/                 # 宿主机运维脚本（backup.sh、restore.sh、restore-check.sh、verify_topology.sh、benchmark_scale.py）
├── docs/                    # 课题组使用手册（docs/guide/）、架构、部署、Agent Skill 指南、设计系统与历史规格（docs/specs/）
├── Dockerfile               # 支持 APT_MIRROR / PIP_INDEX_URL 构建参数的生产镜像
├── compose.yaml             # PostgreSQL 18 + Redis 7.4 + Meilisearch v1.56.2 + Nginx 1.28 编排
└── pyproject.toml           # Ruff 代码检查/格式化与 Coverage 配置
```

更多架构细节请参阅 [架构说明](docs/architecture.md)。

## 快速开始

### 1. 本地开发模式（Python + SQLite，无需 Docker）

本地模式默认使用 SQLite、同步文件处理（`DEV_SYNC_FILE_PROCESSING=1`）和数据库检索回退（`MEILI_ENABLED=0`），无需启动 Docker、Redis 或 Meilisearch。DOCX 转 PDF 预览需本机安装 `libreoffice`。

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
# 如需参与开发与 lint/覆盖率检查：
.venv/bin/pip install -r requirements-dev.txt

cp .env.local.example .env.local
bash run-local.sh
```

在另一个终端创建初始超级管理员与“公共资料”组：

```bash
.venv/bin/python manage.py bootstrap_admin
```

默认监听 `LOCAL_BIND_ADDRESS=127.0.0.1:8000`。若需从远程主机测试，请使用 SSH 本地端口转发（例如 `ssh -N -L 18000:127.0.0.1:8000 user@host`），不要将开发服务直接绑定到公网接口。

### 2. 生产部署（Docker Compose）

生产环境建议 Linux 主机至少具备 4 vCPU、8 GB RAM 与 10 GB 以上数据盘。

```bash
cp .env.example .env
# 编辑 .env：配置强随机 DJANGO_SECRET_KEY（>= 50 字符）、DATABASE_PASSWORD、MEILI_MASTER_KEY，
# 以及 LAN_BIND_IP、DJANGO_ALLOWED_HOSTS；若前置于 HTTPS 反向代理，设置 ENABLE_HTTPS=1 与 CSRF_TRUSTED_ORIGINS。

sudo mkdir -p /srv/teaminfo/data/{postgres,meilisearch,files}
sudo chown -R 10001:10001 /srv/teaminfo/data/files

docker compose up -d --build
docker compose exec web python manage.py bootstrap_admin
```

- 浏览器访问 `http://<LAN_BIND_IP>:8080`（默认绑定 `127.0.0.1:8080`）。
- 首次登录将强制修改密码。日常成员、项目/课题组、资料集合、分类与期刊维护统一使用自有管理中心 **`/manage/`**；`/admin/` 仅作为底层 Django Admin 维护入口（在 `/manage/users/` 提供超级管理员入口）。
- 国内网络环境构建镜像可通过构建参数指定镜像源（`APT_MIRROR` 仅传镜像域名，不含 `/debian`）：`docker compose build --build-arg APT_MIRROR=mirrors.aliyun.com --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple`。
- 完整环境变量、TLS 反向代理（`ENABLE_HTTPS=1`）、搜索索引重建与升级说明见 [部署与运维指南](docs/deployment.md)。

## Agent API 与跨平台 Skill 接入

TeamInfo 为内网 AI Coding Agent（Claude Code、Codex、Gemini CLI、Cursor 等）提供规范化的三层集成能力：

- **L1（`/api/v1/` + 细粒度 PAT）**：成员在 `/account/` 或 `/account/agent-skill/` 创建个人访问令牌（`ti_pat_<prefix>_<secret>`，入库仅存 SHA-256 哈希，默认仅勾选 `read`）。API 严格要求 `Authorization: Bearer` 请求头（拒绝 `?token=` 与 Session Cookie 回退），复用 `ArchiveGroup` 404 隐匿边界、内容寻址去重、`_version_token` HTTP 409 乐观锁、`AuditLog` 归因及仅软删除回收站策略。
- **L2（零外部依赖 CLI）**：[`skills/teaminfo-library/scripts/teaminfo_cli.py`](skills/teaminfo-library/scripts/teaminfo_cli.py) 基于 Python 3.9+ 标准库实现（无需 `pip install` 或 Node.js），支持 `TEAMINFO_URL` / `TEAMINFO_TOKEN` 与 `~/.config/teaminfo/config.json`（`0600`），覆盖检索、切片全文读取、上传查重、批量整理 `--dry-run`、BibTeX 导入与版本漂移检查（`doctor`）。
- **L3（跨平台分发三渠道）**：
  1. **Channel 1（`npx skills`）**：`npx skills add <repo-or-path> --skill teaminfo-library --agent claude-code codex gemini-cli cursor`
  2. **Channel 2（内网零 Git / 零 Node 离线包）**：登录 `/account/agent-skill/` 下载确定性构建的 `bundle.tar.gz` / `bundle.zip` 与 `SHA256SUMS`（零 Token 夹带），运行 `install.sh` / `install.ps1` / `install.py` 安装至 `~/.agents/skills/teaminfo-library/` 并自动链接各 Agent。
  3. **Channel 3（`.claude-plugin/marketplace.json`）**：仓库根目录清单直接指向 `./skills/teaminfo-library`，无重复副本。

完整安装、配置、排障与管理员清单见 [Agent Skill 使用与部署指南](docs/agent-skill-guide.md)。

## 测试与质量检查

运行隔离的 Django 单元与回归测试（使用临时目录，不影响 `.local-data/`）：

```bash
TMP_TEST=$(mktemp -d) && trap 'rm -rf "$TMP_TEST"' EXIT
SQLITE_PATH="$TMP_TEST/test.sqlite3" DATA_ROOT="$TMP_TEST/data" STATIC_ROOT="$TMP_TEST/static" \
  .venv/bin/python manage.py test -v 2
```

运行 5 层黑盒端到端（E2E）测试套件（自动在 `/tmp/teaminfo-e2e-*` 隔离运行并清理）：

```bash
# 生产对齐模式（DJANGO_DEBUG=0，含 ManifestStaticFilesStorage）
.venv/bin/python tests/e2e/run_e2e.py -v

# 调试模式（DJANGO_DEBUG=1）
.venv/bin/python tests/e2e/run_e2e.py --debug -v
```

代码检查与部署预检：

```bash
# 需先安装 requirements-dev.txt
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/python -m compileall -q config library tests skills
bash -n run-local.sh scripts/backup.sh scripts/restore.sh scripts/restore-check.sh scripts/verify_topology.sh skills/teaminfo-library/scripts/install.sh

TMP_CHECK=$(mktemp -d) && trap 'rm -rf "$TMP_CHECK"' EXIT
DJANGO_DEBUG=1 SQLITE_PATH="$TMP_CHECK/check.sqlite3" DATA_ROOT="$TMP_CHECK/data" \
  .venv/bin/python manage.py makemigrations --check --dry-run
DJANGO_DEBUG=0 ENABLE_HTTPS=1 DJANGO_SECRET_KEY="$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(64))')" \
  SQLITE_PATH="$TMP_CHECK/deploy.sqlite3" DATA_ROOT="$TMP_CHECK/data" \
  .venv/bin/python manage.py check --deploy --fail-level WARNING
test -f .env && docker compose config -q || (cp .env.example .env && trap 'rm -f .env' EXIT && docker compose config -q)
```

## 备份、恢复与安全

- **宿主机 CLI 备份与恢复**：系统提供 [`scripts/backup.sh`](scripts/backup.sh) 与 [`scripts/restore.sh`](scripts/restore.sh)，用于对数据库（PostgreSQL `pg_dump` 或 WAL 安全的 SQLite `.backup`）及 `${HOST_DATA_ROOT}/files` 执行带 SHA-256 校验和的打包与恢复验证（Web 界面不提供自动定时备份）。详情见 [部署与运维指南](docs/deployment.md#7-backup--restore)。
- **安全实践**：生产环境默认 `DJANGO_DEBUG=0`，文件不映射为静态 URL，下载与预览强制 `Cache-Control: private, no-store` 与 `X-Content-Type-Options: nosniff`。漏洞报告与安全机制详见 [`SECURITY.md`](SECURITY.md)。

## 社区与相关文档

- [课题组使用手册 (`docs/guide/README.md`)](docs/guide/README.md)（系统内登录后亦可访问 `/guide/`）
- [Agent Skill 使用与部署指南 (`docs/agent-skill-guide.md`)](docs/agent-skill-guide.md)
- [架构说明 (`docs/architecture.md`)](docs/architecture.md)
- [部署与运维指南 (`docs/deployment.md`)](docs/deployment.md)
- [设计系统与前端规范 (`docs/design-system.md`)](docs/design-system.md)
- [贡献指南 (`CONTRIBUTING.md`)](CONTRIBUTING.md)
- [安全策略 (`SECURITY.md`)](SECURITY.md)
- [行为准则 (`CODE_OF_CONDUCT.md`)](CODE_OF_CONDUCT.md)
- [变更日志 (`CHANGELOG.md`)](CHANGELOG.md)
- [历史需求与技术规格归档索引 (`docs/specs/README.md`)](docs/specs/README.md)（架构与运维细则以 `docs/architecture.md` 与 `docs/deployment.md` 为准）：
  - [需求说明书](docs/specs/需求说明书.md)
  - [技术方案与部署说明](docs/specs/技术方案与部署说明.md)
  - [功能优化需求说明书](docs/specs/功能优化需求说明书.md)
  - [功能优化技术方案](docs/specs/功能优化技术方案.md)
  - [目录管理实施说明](docs/specs/目录管理实施说明.md)

## License

License: Pending maintainer selection.

本仓库暂未包含 `LICENSE` 文件；在正式开源发布或二次分发前，请向项目维护者确认最终授权协议。
