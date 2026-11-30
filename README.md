# DataManage（TeamInfo）— 课题组文档资料管理系统

DataManage（TeamInfo）是面向课题组与科研团队的内部文档资料与学术成果管理系统，基于 Django 5.2 LTS 服务端渲染架构构建，提供分级项目目录、SHA-256 去重存储、多格式在线预览、中文全文检索、多角色权限隔离以及面向 AI Agent 的三层规范接口。

> **开源协议状态**：本仓库当前尚未包含 `LICENSE` 文件，正式开源协议待维护者确认并补充。在正式发布或二次分发前，请先与维护者确认授权条款（参见 [`CONTRIBUTING.md`](CONTRIBUTING.md)）。

## 核心特性

- **认证与角色隔离**：一次性强随机初始密码（`no-store` 保护）、首次登录及重置后强制改密、登录限流（支持 `TRUSTED_PROXY_CIDRS` 与 Nginx 限流）以及严格的 `staff` / `superuser` 权限边界。
- **项目空间与多级目录**：以项目组（`ArchiveGroup`）为唯一访问权限边界，未授权资源统一返回 `404` 隐匿存在性；支持多级文件夹（最长 `2048` 字符、最多 `20` 层嵌套）、整文件夹上传、跨项目权限确认移动与按批次恢复。
- **版本控制与 SHA-256 去重**：内容寻址对象存储（`StoredFile`：`objects/<2>/<sha256>`）避免重复二进制落盘；每条资料保留独立元数据、不可变版本历史（`MaterialVersion`）、乐观锁并发保护（`expected_updated_at` HTTP `409`）与软删除回收站。
- **学术成果与协作**：支持一般资料与已发表成果切换、期刊目录（`Journal`）、单条与批量 `.bib` 预检导入、GB/T 7714 / APA / BibTeX 引用复制、XLSX/CSV/BibTeX 导出、版本号批注（`MaterialAnnotation`）及双向关联（`MaterialRelation`）。
- **多格式安全预览与中文检索**：支持 PDF、PNG/JPEG/WebP、Markdown（`nh3` 清洗）、CSV、纯文本/代码以及 LibreOffice 转换的 DOCX/PPTX/XLSX 在线预览；集成 Meilisearch 中文正文检索，离线时自动回退至数据库检索。
- **AI Agent 规范接口与跨平台 Skill**：采用 **L1（`/api/v1/` + 细粒度 PAT）→ L2（纯 Python 3.9+ 标准库 CLI `teaminfo_cli.py`）→ L3（`agentskills.io` 标准 `SKILL.md` 与三渠道分发）** 三层架构，严禁 Agent 爬取 HTML 或执行回收站永久清理。
- **课题组内嵌使用手册**：以 [`docs/guide/`](docs/guide/README.md) 为单一事实源，登录后可直接通过左侧栏「使用教程」（`/guide/`）或命令面板查阅完整中文教程。

## 顶层目录概览

```text
.
├── config/                  # Django 配置、根路由与 WSGI 入口
├── library/                 # 核心业务应用（api/、views/、services/、migrations/、static/、tests/）
├── templates/               # Django HTML 模板与 403/404/500 页面（零内联脚本/样式）
├── skills/teaminfo-library/ # 跨平台 Agent Skill（SKILL.md、references/、teaminfo_cli.py、install.*）
├── .claude-plugin/          # Claude Code 插件市场清单（marketplace.json）
├── docs/                    # 课题组手册（guide/）、开发运维文档（technical/）、历史归档（specs/）
├── tests/                   # 黑盒 Playwright E2E 测试（tests/e2e/）与容器拓扑测试（tests/integration/）
├── deploy/ & scripts/       # Nginx 配置及宿主机备份、恢复与校验脚本
└── Dockerfile & compose.yaml
```

完整代码模块清单与数据模型说明见 [`docs/technical/architecture.md`](docs/technical/architecture.md)。

## 快速开始

### 1. 本地开发模式（Python + SQLite，无需 Docker）

默认使用 SQLite、进程内同步文件处理（`DEV_SYNC_FILE_PROCESSING=1`）与数据库回退检索（`MEILI_ENABLED=0`）；如需本地预览 Office 转 PDF，额外安装系统 `libreoffice` 即可。

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.local.example .env.local
bash run-local.sh
```

在另一终端初始化超级管理员与默认公开组：

```bash
.venv/bin/python manage.py bootstrap_admin
```

默认监听 `127.0.0.1:8000`；远程调试建议使用 SSH 端口转发，勿将开发服务器暴露至公网。

### 2. 生产部署（Docker Compose）

```bash
cp .env.example .env
chmod 600 .env
# 编辑 .env，设置 DJANGO_SECRET_KEY（>= 50 字符）、DATABASE_PASSWORD、MEILI_MASTER_KEY、LAN_BIND_IP 与 DJANGO_ALLOWED_HOSTS

sudo mkdir -p /srv/teaminfo/data/{postgres,meilisearch,files}
sudo chown -R 10001:10001 /srv/teaminfo/data/files

docker compose up -d --build
docker compose exec web python manage.py bootstrap_admin
```

- 浏览器访问 `http://<LAN_BIND_IP>:8080`，首次登录按提示修改初始密码。
- 日常后台治理请使用自有管理中心 **`/manage/`**；完整环境变量、国内镜像构建参数、HTTPS 反向代理、索引维护及备份恢复流程见 [`docs/technical/deployment.md`](docs/technical/deployment.md)。

## AI Agent 与 Skill 接入速览

成员登录 `/account/agent-skill/` 即可签发细粒度 PAT（默认仅含 `read`）并任选以下渠道安装 `teaminfo-library`（支持 Claude Code、Codex、Cursor、Gemini CLI、Antigravity、OpenCode 等）：

1. **内网零 Git / 零 Node 离线包**：下载站内 `bundle.tar.gz` / `bundle.zip` 与 `SHA256SUMS`，运行 `install.sh` / `install.ps1` / `install.py` 安装。
2. **`npx skills`**：`npx skills add <仓库路径或地址> --skill teaminfo-library --agent claude-code codex gemini-cli cursor -g`。
3. **Claude Code 插件市场**：通过根目录 `.claude-plugin/marketplace.json` 直接引用 `./skills/teaminfo-library`。

完整安装步骤、CLI 用法与科研场景实战见 [`docs/guide/05-agent-skills.md`](docs/guide/05-agent-skills.md)（站内 `/guide/agent-skills/`）。

## 文档导航

全仓库文档统一以简体中文维护，按读者角色分流（总索引见 [`docs/README.md`](docs/README.md)）：

| 文档 | 适用对象 | 说明 |
| :--- | :--- | :--- |
| [课题组使用手册（`docs/guide/`）](docs/guide/README.md) | 课题组成员、日常管理员 | 7 篇实用手册（覆盖上手、检索预览、上传目录、成果引用、AI Agent 与 Skill、故障排查；站内 `/guide/` 同步呈现） |
| [系统架构说明（`docs/technical/architecture.md`）](docs/technical/architecture.md) | 开发者 | 运行拓扑、模块与 19 个数据模型、路由、性能基线、`/api/v1/` 清单与薄 MCP 契约 |
| [部署与运维指南（`docs/technical/deployment.md`）](docs/technical/deployment.md) | 系统运维人员 | 宿主机准备、镜像源构建、完整环境变量表、HTTPS 反代、存储 GC 与备份恢复 |
| [设计系统与前端规范（`DESIGN.md`）](DESIGN.md) | 前端/UI 维护者 | 配色与排版 Token、页面布局、组件规则、模块化 JS、Strict CSP 与 WCAG 2.2 AA 门禁 |
| [贡献指南（`CONTRIBUTING.md`）](CONTRIBUTING.md) | 贡献者 | 兼容性红线、代码规范、347 项单测与 354 项双模式 E2E 完整提交前验证命令 |
| [安全策略（`SECURITY.md`）](SECURITY.md) | 运维与安全审阅者 | 威胁模型、私密漏洞上报通道、内置安全机制与运维安全清单 |
| [变更日志（`CHANGELOG.md`）](CHANGELOG.md) | 全体维护者 | 按时间倒序记录的版本功能与修复里程碑 |
| [行为准则（`CODE_OF_CONDUCT.md`）](CODE_OF_CONDUCT.md) | 社区参与者 | 协作行为规范 |
| [历史规格归档（`docs/specs/README.md`）](docs/specs/README.md) | 设计溯源参考 | 早期 MVP 及 PR #1、PR #2 原始中文规格文档（只读归档） |

## 开源协议

License: Pending maintainer selection.

本仓库暂未包含 `LICENSE` 文件；正式开源发布或二次分发前，请向项目维护者确认最终授权协议。
