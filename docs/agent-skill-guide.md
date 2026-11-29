# TeamInfo Agent Skill 与 CLI 使用及部署指南

本指南面向课题组成员与系统管理员，说明如何在内网 AI Coding Agent（Claude Code、Codex、Gemini CLI、Cursor、Antigravity、OpenCode 等）与本地终端中安全安装、配置和排查 TeamInfo Skill（`teaminfo-library`）及零依赖 CLI（`teaminfo_cli.py`）。

> **面向新成员的场景化教程：** 如果希望结合典型科研场景（文献检索、批量归档、目录整理、版本更新）分步骤上手，可参阅 [课题组资料库使用手册 · 第五章：AI Agent 与 Skill 接入教程](guide/05-agent-skills.md)（系统内登录后亦可直接访问 `/guide/agent-skills/`）。

---

## 1. 安全红线与 PAT 权限卫生

1. **严禁明文传参**：绝不在命令行使用 `--token <secret>` 或 URL `?token=<secret>`；请使用环境变量 `TEAMINFO_TOKEN`，或通过 `login --token-stdin` / 交互式隐藏输入写入本地凭证文件。
2. **严禁令牌进入对话或仓库**：不要把 `ti_pat_...` 粘贴到聊天窗口、Prompt、脚本源码或 Git 仓库文件。
3. **最小权限原则（Scope Hygiene）**：
   - 仅检索、阅读全文切片、导出引用与下载时，只勾选 **`read`**（Web 表单默认仅勾选 `read`）。
   - 需要上传、更新元数据、整理目录、添加批注/关联或导入 BibTeX 时，按需勾选 **`write`**。
   - 仅在需要软删除或从回收站恢复资料/目录时勾选 **`delete`**。Agent API 永不暴露永久清理（Hard Purge）接口。
4. **本地凭证文件权限**：`~/.config/teaminfo/config.json` 在 POSIX（macOS / Linux）上强制保持 `0600` 权限；非回环地址建议使用 `https://`。

---

## 2. 创建与管理个人访问令牌（PAT）

1. 登录 TeamInfo Web 界面，进入 **个人设置**（`/account/`）或 **Agent API 与 Skill 接入引导**（`/account/agent-skill/`）。
2. 在“创建访问令牌”表单填写令牌名称（如 `claude-workstation`）、选择最小必要权限范围（默认 `read`）及可选有效期（天数）。
3. 提交后页面将以 `Cache-Control: private, no-store` **仅本次展示一次** 完整明文令牌（格式：`ti_pat_<8位十六进制前缀>_<随机密钥>`）。请立即复制保存，刷新后服务端仅保留前缀与 SHA-256 哈希。
4. 若令牌泄露或不再使用，可随时在 `/account/` 或 `/account/agent-skill/` 自行吊销；管理员也可在 `/manage/users/` 强制吊销成员全部或指定令牌（均记录审计日志 `AuditLog`）。

---

## 3. 跨平台安装渠道（macOS / Linux / Windows）

`skills/teaminfo-library/` 是单一事实源（Single Source of Truth）。安装后统一落盘至规范目录 **`~/.agents/skills/teaminfo-library/`**，并链接/同步到各 Agent 目录：

| Agent | 默认技能目录（`<home>` 相对路径） |
|---|---|
| Universal Canonical Store | `~/.agents/skills/teaminfo-library/` |
| Claude Code | `~/.claude/skills/teaminfo-library` |
| Codex CLI | `~/.codex/skills/teaminfo-library` |
| Gemini CLI | `~/.gemini/skills/teaminfo-library` |
| Cursor | `~/.cursor/skills/teaminfo-library` |
| Antigravity（可选 `--agents antigravity`） | `~/.gemini/antigravity/skills/teaminfo-library` |
| OpenCode（可选 `--agents opencode`） | `$XDG_CONFIG_HOME/opencode/skills/teaminfo-library`（或 `~/.config/opencode/skills/teaminfo-library`） |

### 渠道 1：`npx skills`（适合已安装 Node.js 的工作站）

```bash
# 从本地克隆或内网 Git 仓库安装至常用 Agent
npx skills add /path/to/TeamInfo --skill teaminfo-library --agent claude-code codex gemini-cli cursor -g
```

### 渠道 2：课题组内网离线安装包（零 Git / 零 Node）

1. 登录 TeamInfo 访问 `/account/agent-skill/`，下载 **`bundle.tar.gz`**（macOS / Linux）或 **`bundle.zip`**（Windows），以及 **`SHA256SUMS`**。服务端确定性打包，严禁且不会包含任何个人令牌或配置文件。
2. 校验并安装：

**macOS / Linux：**

```bash
# Linux 单包校验（macOS 若无 sha256sum 可改用 grep 'bundle\.tar\.gz' SHA256SUMS | shasum -a 256 -c -，或直接由 install.sh 内置校验）
sha256sum -c --ignore-missing SHA256SUMS
tar -xzf bundle.tar.gz
sh teaminfo-library/scripts/install.sh --bundle bundle.tar.gz --sha256-file SHA256SUMS
```

**Windows PowerShell：**

```powershell
# 可选校验 SHA-256：Get-FileHash .\bundle.zip -Algorithm SHA256
Expand-Archive -Path .\bundle.zip -DestinationPath . -Force
powershell -ExecutionPolicy Bypass -File .\teaminfo-library\scripts\install.ps1 --bundle .\bundle.zip --sha256-file .\SHA256SUMS
```

> **Windows 链接策略：** `install.py` 在 Windows 依次尝试目录符号链接 → 免管理员 NTFS Junction（`cmd /c mklink /J`）→ 安全目录复制回退（自动忽略 `__pycache__` / `*.pyc` / `.teaminfo-install.json`）。如需强制复制，可传 `--copy`。

**安装自检、更新与卸载：**

```bash
# 检查本地文件完整性、SKILL.md 字数（< 500）、Agent 链接以及服务端版本漂移
python3 ~/.agents/skills/teaminfo-library/scripts/install.py --check --url https://teaminfo.lab.internal

# 从新版离线包升级并同步所有 Agent 链接/副本
python3 ~/.agents/skills/teaminfo-library/scripts/install.py --update --bundle ./bundle.tar.gz --sha256-file ./SHA256SUMS

# 干净卸载（仅移除 teaminfo-library，保留其他技能目录）
python3 ~/.agents/skills/teaminfo-library/scripts/install.py --uninstall
```

### 渠道 3：Claude Code 插件市场（`.claude-plugin/marketplace.json`）

仓库根目录的 `.claude-plugin/marketplace.json` 直接通过 `./skills/teaminfo-library` 指向同一份 Skill 源码，无任何重复文件或密钥：

```bash
claude plugin marketplace add /path/to/TeamInfo
claude plugin install teaminfo-library@teaminfo-marketplace
```

---

## 4. CLI 凭证配置与常用工作流

`teaminfo_cli.py` 仅使用 Python 3.9+ 标准库（无需 `pip install`）。凭证优先级为：**`TEAMINFO_URL` / `TEAMINFO_TOKEN` 环境变量 > `~/.config/teaminfo/config.json`（支持 `--profile`）**。

```bash
# 方式 1：交互式隐藏输入（推荐日常开发机）
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py login --url https://teaminfo.lab.internal

# 方式 2：标准输入管道（适合脚本/CI）
printf '%s\n' "$TEAMINFO_TOKEN" | python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py login --url https://teaminfo.lab.internal --token-stdin

# 连通性、权限域与版本漂移检查
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py doctor --json
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py whoami
```

在 Claude Code、Codex、Gemini CLI 或 Cursor 中，Agent 发现 `teaminfo-library` Skill 后会遵循以下规范流程：
- **检索与分片阅读**：先用 `search` / `get` 定位资料并读取 `version_token`，再通过 `text <id> --offset 0 --limit 20000`（上限 `50000`）分片读取或 `download` 下载原文件。
- **两段式写操作确认**：`upload`、`organize`、`bib-import` 必须先带 `--dry-run` 预览重复检测/变更清单，经用户确认后再执行真实写入；`update` / `replace` 必须传入 `--expected-updated-at <version_token>`。
- **引用与安全删除**：`cite <ids> --format gbt7714|apa|bibtex` 批量导出引用；`delete` 仅移入回收站，可用 `restore` 恢复。

---

## 5. 常见错误码与排障手册

| HTTP / 错误码 | CLI 退出码 | 常见原因 | 处置方式 |
|---|---|---|---|
| `401 AUTH_INVALID` | `3` | Token 过期/已吊销、误用 `?token=`、未带 `Bearer` 头、用户 `must_change_password=True` 或客户端 IP 不在 `AGENT_API_ALLOWED_CIDRS` | 先在浏览器完成首次改密并重新签发 PAT；运行 `doctor --json` 排查 URL、Token 与源 IP。 |
| `403 SCOPE_INSUFFICIENT` | `3` | Token 缺少所需权限（例如仅有 `read` 却执行上传或删除） | 在 `/account/agent-skill/` 创建具备相应 `write` / `delete` 权限的新 PAT；不要尝试使用网页 Cookie 绕过。 |
| `404 NOT_FOUND` | `4` | 对象不存在、已软删除，或当前用户无权访问所属 `ArchiveGroup`（404 隐匿策略） | 运行 `me --json` 核对有权限的项目组，或向组管理员申请授权。 |
| `409 CONFLICT_OPTIMISTIC_LOCK` / `HASH_DUPLICATE` | `5` | `expected_updated_at` 缺失或已过期；或文件 SHA-256 与现有版本重复 | 对比 `details.latest` 最新快照并经人工确认后再更新；查重冲突可使用已存在条目或显式 `--allow-duplicate`。 |
| `429 RATE_LIMITED` | `6` | 单令牌触发速率限制（默认 `120` 次 / `60s`） | 读取 `Retry-After` 响应头退避重试，避免高频轮询。 |
| `SKILL_VERSION_INCOMPATIBLE` | `2` | 本地 Skill/CLI 版本低于服务端 `TEAMINFO_MIN_SKILL_VERSION` | 通过对应分发渠道升级 Skill（`install.py --update` 或 `npx skills`）。 |

---

## 6. 薄 MCP Stdio 适配层扩展说明

系统保持 L1/L2 零重型依赖原则，`requirements.txt` 不引入 MCP 运行时框架。若团队客户端需要通过 Model Context Protocol（stdio）调用，可依据 [`docs/architecture.md#63-l2-cli-l3-distribution--thin-mcp-stdio-adapter-specification`](architecture.md#63-l2-cli-l3-distribution--thin-mcp-stdio-adapter-specification) 扩展薄适配层：
- 仅通过 `stdin`/`stdout` 收发 JSON-RPC 2.0，日志全部输出至 `stderr`；
- 仅从环境变量或 `0600` 配置文件读取凭证，工具 Schema 严禁定义 `token` 参数；
- 透传 `teaminfo_cli.py --json`，保留 `limit <= 50000`、`dry_run` 默认预览、`expected_updated_at` 409 乐观锁及禁止 `purge` 的安全约束。

---

## 7. 管理员部署配置清单

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `AGENT_API_ALLOWED_CIDRS` | 空（允许所有可触达部署的 IP） | 逗号分隔的允许访问 `/api/v1/` 的内网 CIDR（经 `TRUSTED_PROXY_CIDRS` 解析真实客户端 IP）。 |
| `AGENT_API_RATE_LIMIT` | `120`（沿用 `PREVIEW_RATE_LIMIT`） | 单 PAT 每个时间窗口允许的最大请求数（`<= 0` 关闭限流）。 |
| `AGENT_API_RATE_WINDOW_SECONDS` | `60` | 速率限制窗口秒数。 |
| `AGENT_API_MAX_TEXT_SLICE` | `50000` | `/api/v1/materials/<id>/text/` 单次允许的最大字符切片长度。 |
| `TEAMINFO_SERVER_VERSION` | `1.0.0` | `/api/v1/capabilities/` 返回的服务端版本号。 |
| `TEAMINFO_SKILL_VERSION` | `1.0.0` | 服务端推荐匹配的 Skill/CLI 目标版本（用于 `doctor` / `install.py --check` 漂移提示）。 |
| `TEAMINFO_MIN_SKILL_VERSION` | `1.0.0` | 服务端允许的最低兼容 Skill/CLI 版本（低于该版本时 `doctor` 与 `--check` 直接报错退出）。 |
| Django `CACHES`（多 Worker 提示） | 默认进程内 `LocMemCache` | `compose.yaml` 默认启动 `--workers 3` 的 Gunicorn；如需严格跨 Worker 全局限流，请在 `config/settings.py` 配置基于 `REDIS_URL` 的 `RedisCache`。 |
