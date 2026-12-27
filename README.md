# TeamInfo · 课题组资料库

TeamInfo（DataManage）供科研团队在内网保存实验记录、管理论文版本和跟进项目任务。成员可以从一段原文定位到论文，用同一份资料提交修订稿，再把具体版本交给负责人复核。

**已有资料库账号？** 打开课题组提供的网址，登录后点「使用手册」或访问站点的 `/guide/`。找文件请用「资料检索」。新成员无需在电脑上部署服务。

## 文档导航

| 我想做什么 | 从这里开始 |
| --- | --- |
| 第一次登录、收藏组会报告 | [新成员快速上手](docs/guide/01-quick-start.md) |
| 找到论文中的实验条件、订阅相关资料 | [检索、预览与工作台](docs/guide/02-search-and-browse.md) |
| 上传数据、整理一批文件、恢复旧版 | [上传、目录与版本](docs/guide/03-upload-and-folders.md) |
| 导出参考文献、处理审阅和补交任务 | [学术成果与协作](docs/guide/04-publications-and-collab.md) |
| 让本地助手检索论文或同步目录 | [AI 助手与 Skill](docs/guide/05-agent-skills.md) |
| 移交毕业生资料、改派待办、排查故障 | [负责人和管理员指南](docs/guide/06-admin-and-faq.md) |
| 搭建或升级团队站点、检查备份 | [部署与运维](docs/technical/deployment.md) |
| 了解代码、运行测试、参与开发 | [架构](docs/technical/architecture.md) · [贡献指南](CONTRIBUTING.md) · [变更日志](CHANGELOG.md) |

[手册总览](docs/guide/README.md) · [全部文档](docs/README.md) · [界面规范](DESIGN.md) · [安全策略](SECURITY.md) · [行为准则](CODE_OF_CONDUCT.md)

## 核心能力

- **归档和修订**。按项目组分配访问权限，用目录模板核对必交项。支持文件夹上传、分片续传、跨页批量移动、文件去重、历史版本对比和回收站恢复。
- **检索和阅读**。按标题、标签、书目或正文段落检索。可预览 PDF、Office、表格、音视频、代码、Notebook 和压缩包。扫描件可通过 OCR 提取文字。
- **成果和协作**。批量导入 BibTeX / RIS，配对 PDF，核对署名和期刊分级，导出引文与成果汇编。在科研档案记录交付、复审和实验复现，用工作台与日程跟进项目任务、组会和审阅。
- **账号和接入**。支持本地账号、双因素认证及可选 OIDC / LDAP。命令行和 AI 助手通过 `/api/v1/` 操作，受账号权限和令牌范围共同限制。

## 快速开始

### 在本机试用

以下命令适用于 Linux、Bash 和 Python 3.13。在仓库根目录操作，使用独立的 SQLite 数据库。本地模式同步处理文件，默认使用数据库检索。预览 Office 文件需要另装 LibreOffice。

**1. 准备环境。** 在新检出的项目中执行。已安装开发依赖的维护者可跳过安装。

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r requirements.txt
test -e .env.local || cp .env.local.example .env.local
```

**2. 初始化本地管理员。** 先检查 `.env.local` 来自可信的本机配置，确认 `DB_ENGINE=sqlite`、`SQLITE_PATH=.local-data/db.sqlite3`、`DATA_ROOT=.local-data`。下面的命令会执行该文件。按提示两次输入自己设置的密码，终端不会回显。

```bash
(
  set -e
  set -a
  source .env.local
  set +a
  mkdir -p "$DATA_ROOT/files"
  .venv/bin/python manage.py migrate
  .venv/bin/python manage.py bootstrap_admin
)
```

看到「管理员账户 admin 已创建」后即可登录。已有管理员的密码不会被重置。该命令还会创建或启用「公共资料」分组。

**3. 启动服务。**

```bash
bash run-local.sh
```

打开 [本机资料库](http://127.0.0.1:8000/)，用 `admin` 和刚才设置的密码登录，检查「项目资料」和「使用手册」。按 `Ctrl+C` 停止服务。下次只需执行第 3 步。若换终端执行管理命令，仍需先加载同一份本地配置。

### 部署团队站点

生产环境使用 Docker Compose、Django 5.2 LTS、PostgreSQL、Redis、Meilisearch 和 Nginx。请按[部署与运维指南](docs/technical/deployment.md)第 1 至 4 节准备存储、生成独立密钥、启动和验收。默认入口仅绑定本机 `127.0.0.1:8080`。向团队开放前请配置受信任的 HTTPS 入口并验证备份。

已有站点先读第 7 至 9 节。核对迁移 `0035_delivery_candidate`，在隔离环境确认能恢复数据库和附件后再升级。

## AI 助手接入速览

登录后打开「Agent 与 Skill」（`/account/agent-skill/`），先创建限定项目的只读令牌。内网环境可下载离线包并校验，再用 `install.sh`、`install.ps1` 或 `install.py` 安装。不要把令牌粘贴到对话或命令行参数里。

[第五章](docs/guide/05-agent-skills.md)提供自检、检索和同步示例，以及 `npx skills` 和 Claude Code 插件市场安装方式。开发者可直接查看 [SKILL.md](skills/teaminfo-library/SKILL.md)、[命令行工具](skills/teaminfo-library/scripts/teaminfo_cli.py) 和 [MCP 适配器](skills/teaminfo-library/scripts/teaminfo_mcp.py)。

## 顶层目录

| 路径 | 内容 |
| --- | --- |
| `config/`、`library/`、`templates/` | Django 配置、业务代码、静态资源和页面模板 |
| `docs/` | 站内手册、技术说明与历史规格 |
| `skills/teaminfo-library/`、`.claude-plugin/` | Skill、客户端、安装脚本和插件清单 |
| `library/tests/`、`tests/` | Django 单测、浏览器验证和服务集成测试 |
| `deploy/`、`scripts/`、`Dockerfile`、`compose.yaml` | 反向代理、备份与恢复脚本、镜像和部署配置 |

## 开源协议

采用 [MIT License](LICENSE)。
