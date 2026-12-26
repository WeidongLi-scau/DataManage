# DataManage（TeamInfo）— 课题组文档资料管理系统

项目文件清单支持跨页勾选、批量移动和返回原位置。经办人可在补交任务内查找和关联附件，再提交候选版本。负责人可在毕业交接和成员管理中核查三类待办。升级前请阅读[部署说明第 9 节](docs/technical/deployment.md)，确认数据库迁移至 `0035_delivery_candidate` 和可选 HTTPS 配置。

DataManage（TeamInfo）是一套面向课题组与科研团队的内部资料与学术成果管理系统。系统基于 Django 5.2 LTS 服务端渲染架构构建，集成 PostgreSQL、Redis、Meilisearch 与 Nginx，支持在内网环境下稳定提供安全、轻量的知识归档与团队协作体验。

> **开源协议**：本项目采用 [MIT License](LICENSE) 开源授权，详情见 [`LICENSE`](LICENSE) 与 [`CONTRIBUTING.md`](CONTRIBUTING.md)。

## 核心能力

- **科研协作工作区**　登录后进入 `/research/`，按成果管理交付包、跨版本复审、实验复现与组会，按项目执行毕业交接。支持书目缺项核对、已存筛选站内订阅及带版本出处的本地摘录对比。见[协作手册](docs/guide/04-publications-and-collab.md)与[升级说明](docs/technical/deployment.md)。

- **安全认证与严格访问隔离**：支持一次性强随机初始密码、强制首次改密、职责分离（`standard`/`ops_admin`/`auditor`）、可选 TOTP 双因素认证（独立密钥轮换）、OIDC（PKCE + JWKS + `ExternalIdentity`）/LDAP（StartTLS）登录及活跃会话管理；项目组为唯一权限边界，无权访问的资源在页面、搜索、统计与导出中均隐匿存在性。
- **多级项目空间与目录治理**：每个项目组内支持最多 20 层嵌套目录，提供目录结构模板（支持存量项目关联复用与必交目录缺口一键补齐）与必交文件进度追踪、密级徽章与名称不匹配告警；支持整文件夹上传、2 GiB 可断点续传分片上传、递归祖先链目录锁定、批量整理/审阅指派以及项目间安全移动。
- **多类型科研档案与版本管理**：内置一般资料、已发表成果、专利软著、科研项目、学位论文、代码数据及教学材料 7 类结构化档案；按 SHA-256 去重保存底层文件，支持历史版本追踪、单遍差异对比、编辑冲突保护、建议元数据待核对队列与回收站恢复。
- **多格式在线预览与中英文检索**：原生离线预览 PDF（含 Strict-CSP 命中高亮叠加画布、可复制/引用为批注的文本摘录抽屉、页码批注筛选徽章、旋转、连续滚动、缩略图侧栏、单文件强制重提 OCR 与跨设备续读同步）、音视频、办公文档、Markdown/KaTeX/Mermaid、Jupyter Notebook、表格、源码与常见压缩包（`.zip`/`.tar*`/`.7z`/`.rar` 单成员沙箱预览与下载），支持逐页选择性 OCR、基于 Meilisearch/PostgreSQL `ts_rank_cd` 的中英双语段落协同检索与检索模式透明提示。
- **成果管理、科研统计与团队协作**：支持离线期刊/会议分级库同步与重复合并、中科院分区/CCF 等级/年份区间（含 `unclassified`/`unspecified` 缺项）筛选、无附件与替换已有 PDF 批量拖拽智能匹配挂载、批量导入 BibTeX、可选外部 DOI/arXiv 全字段书目补全与查重/引文推荐、作者署名角色智能预填、导出 GB/T 7714 / APA / IEEE / BibTeX / RIS / CSL-JSON 引用与 Markdown 阅读笔记（`notes.md`）、可配置成果汇编向导及图表可点击下钻的 ACL 隔离科研统计看板（`/publications/stats/` 原生语义 SVG 图表）、基于版本的批注与 `@` 提醒、审阅截止期提醒、双向关联图谱与专题合集。
- **规范的 AI 助手接入能力**：提供无状态 `/api/v1/` 接口（95 路径 / 119 操作）、零依赖 Python 命令行工具（`teaminfo_cli.py`，含期刊同步合并、建议元数据审校、单文件重提 OCR、批量审阅、模板缺口补齐与安全增量 `sync push`/`pull`）、88 工具零依赖 MCP 适配脚本（`teaminfo_mcp.py`，支持 `--profile` 上下文裁剪、Tool Annotations、`resources` 与 `prompts`）与跨平台 `teaminfo-library` Skill，支持精细到项目组与 IP 网段的访问令牌管控。
- **供应链加固、高可用拓扑与站内手册**：`Dockerfile` 锁定基础镜像摘要与 `pip --require-hashes`、`compose.yaml` 拆分 RQ 队列 Redis（`noeviction`）与缓存 Redis（`allkeys-lru`）并提供 `compose.egress.yaml` 可选出站网络、`backup.sh` 支持 `format=3` 流式归档与 `--pg-direct`，配合 Django 单测与 Playwright/axe-core 端到端验证；使用手册以 [`docs/guide/`](docs/guide/README.md) 为单一来源，登录后可在 `/guide/` 查阅。

## 顶层目录

```text
.
├── config/                  # Django 配置、根路由与 WSGI 入口
├── library/                 # 核心业务应用（api/、views/、services/、migrations/、static/、tests/）
├── templates/               # Django HTML 模板与错误页（零内联样式与脚本）
├── skills/teaminfo-library/ # 跨平台 Agent Skill、CLI（teaminfo_cli.py）与安装脚本
├── .claude-plugin/          # Claude Code 插件市场清单
├── docs/                    # 课题组使用手册（guide/）、技术运维文档（technical/）、历史归档（specs/）
├── tests/                   # Playwright E2E 测试（tests/e2e/）与集成拓扑测试（tests/integration/）
├── deploy/ & scripts/       # Nginx 配置及宿主机备份、恢复与校验脚本
└── Dockerfile & compose.yaml
```

## 快速开始

### 1. 本地开发（Python + SQLite）

本地开发默认启用 SQLite、进程内同步文件处理及数据库检索；如需预览 Office 文档转 PDF，请安装系统 `libreoffice`。

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.local.example .env.local
bash run-local.sh
```

在另一终端初始化管理员账号与默认公开组：

```bash
.venv/bin/python manage.py bootstrap_admin
```

默认监听 `127.0.0.1:8000`；请勿直接将本地开发服务暴露到外部网络。

### 2. 生产部署（Docker Compose）

```bash
cp .env.example .env
chmod 600 .env
# 编辑 .env，配置 DJANGO_SECRET_KEY、DATABASE_PASSWORD、MEILI_MASTER_KEY、LAN_BIND_IP 与 DJANGO_ALLOWED_HOSTS

sudo mkdir -p /srv/teaminfo/data/{postgres,meilisearch,files}
sudo chown -R 10001:10001 /srv/teaminfo/data/files

docker compose up -d --build
docker compose exec web python manage.py bootstrap_admin
```

启动后访问 `http://<LAN_BIND_IP>:8080`，首次登录按引导更改初始密码即可使用。完整环境变量、宿主机目录权限、HTTPS 反向代理及数据备份方案请参考 [`docs/technical/deployment.md`](docs/technical/deployment.md)。

## AI 助手接入速览

在浏览器中访问 `/account/agent-skill/` 生成访问令牌后，可按以下方式在本地安装 `teaminfo-library`（支持 Claude Code、Codex、Cursor、Gemini CLI、Antigravity、OpenCode 等）：

1. **内网离线包（推荐，免 Git 与 Node.js）**：下载站内离线安装包及校验文件，按页面指引执行 `install.sh` / `install.ps1` / `install.py`。
2. **`npx skills`**：`npx skills add <仓库路径或地址> --skill teaminfo-library --agent claude-code codex gemini-cli cursor -g`。
3. **Claude Code 插件市场**：通过根目录 `.claude-plugin/marketplace.json` 直接引用 `./skills/teaminfo-library`。

完整接入方法（含 `SKILL.md` 说明与 `teaminfo_cli.py` 使用示例）请见 [`docs/guide/05-agent-skills.md`](docs/guide/05-agent-skills.md)（站内路径 `/guide/agent-skills/`）。

## 文档导航

全仓库文档按读者对象划分职责，总索引见 [`docs/README.md`](docs/README.md)：

| 文档 | 适用对象 | 主要内容 |
| :--- | :--- | :--- |
| [课题组使用手册（`docs/guide/`）](docs/guide/README.md) | 课题组成员、负责人、管理员 | 上手指引、检索预览、上传与版本管理、成果引用及故障排查 |
| [系统架构说明（`docs/technical/architecture.md`）](docs/technical/architecture.md) | 开发者 | 系统拓扑、数据模型、安全原则、API 规范与扩展契约 |
| [部署与运维指南（`docs/technical/deployment.md`）](docs/technical/deployment.md) | 运维人员 | 目录与权限配置、环境变量、反代限流、维护脚本与备份恢复 |
| [设计系统与前端规范（`DESIGN.md`）](DESIGN.md) | 前端维护者 | 配色与排版规范、页面组件、Strict CSP 与无障碍标准 |
| [贡献指南（`CONTRIBUTING.md`）](CONTRIBUTING.md) | 贡献者 | 开发规范、兼容性红线与提交前测试要求 |
| [安全策略（`SECURITY.md`）](SECURITY.md) | 安全审阅与运维 | 安全模型、漏洞上报机制与内置防护说明 |
| [变更日志（`CHANGELOG.md`）](CHANGELOG.md) | 全体维护者 | 按日期倒序记录的版本功能与修复摘要 |
| [行为准则（`CODE_OF_CONDUCT.md`）](CODE_OF_CONDUCT.md) | 社区参与者 | 协作行为标准 |
| [历史规格归档（`docs/specs/README.md`）](docs/specs/README.md) | 设计溯源参考 | 早期原始方案（只读归档） |

## 开源协议

Licensed under the [MIT License](LICENSE).
