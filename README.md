# DataManage（TeamInfo）— 课题组文档资料管理系统

DataManage（TeamInfo）是面向课题组与科研团队的内部文档资料与学术成果管理系统，基于 Django 5.2 LTS 服务端渲染架构构建，提供分级项目目录、SHA-256 去重存储、多格式在线预览、中文全文检索、多角色权限隔离以及面向 AI 助手的规范接入能力。

> **开源协议**：本项目采用 [MIT License](LICENSE) 开源授权。详情请参见根目录 [`LICENSE`](LICENSE) 与 [`CONTRIBUTING.md`](CONTRIBUTING.md)。

## 核心能力

- **身份认证与权限隔离**：一次性强随机初始密码、首次登录及重置后强制改密、同级管理员保护、公开资料二次确认、登录防爆破限流，以及跨页面与导出的严格项目组名称隔离。
- **项目空间与多级目录**：以项目组为唯一授权边界，未授权资源统一返回 `404` 隐匿存在性；支持项目负责人隐式访问与组内非跨组管理、最多 20 层嵌套目录树、整文件夹上传与按批次恢复。
- **多类型档案与版本控制**：内置 7 类科研档案（一般资料、已发表成果、专利与软著、科研项目、学位论文、代码与数据、教学材料）及结构化扩展属性；底层采用 SHA-256 内容寻址去重，支持不可变历史版本、乐观锁并发保护（HTTP `409`）与软删除回收站。
- **多格式安全预览与中文检索**：支持 PDF、图片、新旧版 Office（`.docx/.doc/.pptx/.ppt/.xlsx/.xls/.docm` 转 PDF）、安全只读 `.zip` 目录树（零解压防压缩炸弹）、Markdown、CSV 及 `.m`/`.bib`/源码在线阅读；集成 Meilisearch 中文检索与 PostgreSQL 正文分块索引，支持多维筛选与已存筛选预设。
- **学术成果与协作**：支持期刊目录、单条与批量 `.bib` 预检导入、GB/T 7714 / APA / BibTeX 一键复制与导出、按版本号批注、10 类双向资料关联、星标收藏与最近动态。
- **AI 助手规范接入**：通过无状态 `/api/v1/` 接口（支持按权限域与项目组收窄的个人访问令牌）、零依赖 Python 3.9+ 命令行工具 `teaminfo_cli.py` 与跨平台 `teaminfo-library` Skill 协同工作，严禁爬取 HTML 或执行永久清理。
- **站内课题组使用手册**：以 [`docs/guide/`](docs/guide/README.md) 为单一事实源，登录后在 `/guide/` 提供章节路线图、全册关键词检索、代码块一键复制与滚动同步目录。

## 顶层目录

```text
.
├── config/                  # Django 配置、根路由与 WSGI 入口
├── library/                 # 核心业务应用（api/、views/、services/、migrations/、static/、tests/）
├── templates/               # Django HTML 模板与错误页（零内联脚本与样式）
├── skills/teaminfo-library/ # 跨平台 Agent Skill、CLI（teaminfo_cli.py）与安装脚本
├── .claude-plugin/          # Claude Code 插件市场清单
├── docs/                    # 课题组使用手册（guide/）、技术与运维文档（technical/）、历史归档（specs/）
├── tests/                   # 黑盒 Playwright E2E 测试（tests/e2e/）与容器拓扑测试（tests/integration/）
├── deploy/ & scripts/       # Nginx 配置及宿主机备份、恢复与校验脚本
└── Dockerfile & compose.yaml
```

## 快速开始

### 1. 本地开发（Python + SQLite，无需 Docker）

默认启用 SQLite、进程内同步文件处理（`DEV_SYNC_FILE_PROCESSING=1`）与数据库回退检索（`MEILI_ENABLED=0`）；如需本地预览 Office 转 PDF，额外安装系统 `libreoffice` 即可。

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

默认监听 `127.0.0.1:8000`；远程调试请使用 SSH 端口转发，勿直接将开发服务器暴露至公网。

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

浏览器访问 `http://<LAN_BIND_IP>:8080`，首次登录后按提示修改初始密码；日常治理请使用 `/manage/`。详细环境变量、宿主机 POSIX ACL 加固、国内镜像构建、HTTPS 反向代理与备份恢复见 [`docs/technical/deployment.md`](docs/technical/deployment.md)。

## AI 助手接入速览

成员登录 `/account/agent-skill/` 即可签发最小权限 PAT（默认仅 `read`，可按需限定项目组）并任选以下渠道安装 `teaminfo-library`（支持 Claude Code、Codex、Cursor、Gemini CLI、Antigravity、OpenCode 等）：

1. **内网离线安装包（零 Git / 零 Node.js）**：下载站内 `bundle.tar.gz` / `bundle.zip` 与 `SHA256SUMS`，运行 `install.sh` / `install.ps1` / `install.py`。
2. **`npx skills`**：`npx skills add <仓库路径或地址> --skill teaminfo-library --agent claude-code codex gemini-cli cursor -g`。
3. **Claude Code 插件市场**：通过根目录 `.claude-plugin/marketplace.json` 直接引用 `./skills/teaminfo-library`。

完整操作步骤与场景示例见 [`docs/guide/05-agent-skills.md`](docs/guide/05-agent-skills.md)（站内 `/guide/agent-skills/`）。

## 文档导航

全仓库文档按读者角色划分职责、避免重复，总索引见 [`docs/README.md`](docs/README.md)：

| 文档 | 适用对象 | 职责范围 |
| :--- | :--- | :--- |
| [课题组使用手册（`docs/guide/`）](docs/guide/README.md) | 课题组成员、负责人、管理员 | 上手、检索预览、上传目录、成果引用、AI 助手接入与故障排查（站内 `/guide/` 同步呈现） |
| [系统架构说明（`docs/technical/architecture.md`）](docs/technical/architecture.md) | 开发者 | 运行拓扑、模块与数据模型、领域不变量、性能基线、`/api/v1/` 接口与扩展契约 |
| [部署与运维指南（`docs/technical/deployment.md`）](docs/technical/deployment.md) | 运维人员 | 宿主机目录与 ACL、完整环境变量表、HTTPS 反代、网关限流、存储治理与备份恢复 |
| [设计系统与前端规范（`DESIGN.md`）](DESIGN.md) | 前端维护者 | 色彩与排版 Token、页面与组件规范、模块化 JS、Strict CSP 与 WCAG 2.2 AA 门禁 |
| [贡献指南（`CONTRIBUTING.md`）](CONTRIBUTING.md) | 贡献者 | 开发环境、兼容性红线、代码风格、提交前完整验证命令与 PR 规范 |
| [安全策略（`SECURITY.md`）](SECURITY.md) | 安全审阅与运维 | 威胁模型、漏洞私密上报渠道、内置安全机制与安全核对清单 |
| [变更日志（`CHANGELOG.md`）](CHANGELOG.md) | 全体维护者 | 按日期倒序记录的版本功能演进与修复摘要 |
| [行为准则（`CODE_OF_CONDUCT.md`）](CODE_OF_CONDUCT.md) | 社区参与者 | 协作行为标准 |
| [历史规格归档（`docs/specs/README.md`）](docs/specs/README.md) | 设计溯源参考 | 早期原始需求与技术方案（只读归档） |

## 开源协议

Licensed under the [MIT License](LICENSE).
