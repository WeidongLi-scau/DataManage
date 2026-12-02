# 五、AI Agent 与 Skill 接入教程

课题组成员日常使用 Claude Code、Codex、Cursor、Antigravity、Gemini CLI、OpenCode、GitHub Copilot、Windsurf 或 Cline 等 AI 编程与科研助手时，可以接入 TeamInfo 提供的 **`teaminfo-library` Skill** 与零依赖 CLI 工具，在课题组内网环境中安全、规范地完成文献检索、分片精读、引用整理、批量上传、目录归档、版本更新、批注与知识关联。

## 1. 为什么采用三层解耦接入

系统不鼓励让 Agent 直接抓取网页 HTML 或复用浏览器登录 Cookie，而是提供规范的三层架构：

1. **L1 服务端 Agent REST API（`/api/v1/`）**：仅接受 `Authorization: Bearer` 个人访问令牌（PAT），严格复用项目组权限与 404 隐匿、强制 `expected_updated_at` 乐观锁、所有写删下载记入审计日志，且**永不暴露回收站永久彻底清理接口**。
2. **L2 零外部依赖 CLI（`~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py`）**：纯 Python 3.9+ 标准库编写，无需 `pip install` 或 Node.js，屏蔽上传分片、SHA-256 去重预检（含独立 `check-hash`）、公开暴露确认（`--confirm-public`）、全文切片分页与错误码解析（Windows PowerShell 路径为 `%USERPROFILE%\.agents\skills\teaminfo-library\scripts\teaminfo_cli.py`）。
3. **L3 跨平台标准 Skill（`skills/teaminfo-library/`）**：遵循 `agentskills.io` 开放规范，向各类 Agent 约束操作顺序与安全红线（先查合法 ID、写前 `--dry-run` 预检并经人工确认、遇 409 冲突绝不盲目覆盖、绝不泄露令牌）。

## 2. 第一步：申请个人访问令牌（PAT）

使用前，先在浏览器登录 TeamInfo，并确保账号已完成首次改密。

1. 打开左侧栏 **Agent 与 Skill**（`/account/agent-skill/`），或进入**个人设置**（`/account/`）的访问令牌管理区块。
2. 在“快速生成令牌”表单中填写易于区分用途的名称（例如 `cursor-laptop` 或 `claude-lab-pc`）。
3. **按最小权限原则选择权限域（Scope）**：
   - `read`（默认已勾选）：检索资料、查看元数据与目录树、分片读取全文、下载原件、导出引用。**日常检索与写论文引用只勾选 `read` 即可。**
   - `write`（按需勾选）：上传资料、替换新版本、修改元数据、批量整理目录、添加批注/关联、导入 `.bib`。
   - `delete`（谨慎勾选）：软删除资料或目录至回收站，以及从回收站恢复。注意：即使勾选 `delete`，Agent 也无法执行永久彻底清理。
4. **按需收窄分组权限（`allowed_groups`，可选）**：可勾选只允许该令牌访问的特定项目组（如仅勾选 `算法组` 或 `公共资料`）；留空表示向后兼容继承账号全部已授权分组。即使管理员签发的令牌，一旦勾选指定分组也会在所有 `/api/v1/` 端点严格受限于所选分组（含不自动包含未勾选的公开组）。
5. 可按需设置过期天数（建议为短期实验机设置 30–90 天有效期）。
6. 点击**生成访问令牌**。完整令牌（格式为 `ti_pat_<8位前缀>_<随机密钥>`）**仅本次展示一次**，请立即复制；刷新页面后服务端只保留前缀与 SHA-256 哈希，无法再次查看明文。修改个人密码时默认勾选同时吊销名下现有 PAT，管理员重置成员密码时也会立即吊销该成员全部有效 PAT。

> **安全红线**：不要把 `ti_pat_...` 粘贴到 AI 对话框、Prompt 文本、团队群聊、笔记文件或 Git 仓库里；也不要在命令行参数中使用 `--token <secret>`。建议为外部自动化或共享主机脚本单独创建最小权限的非管理员（非 `staff`）专用 Agent 账号并配置带有效期的 PAT，配合服务端 `AGENT_API_ALLOWED_CIDRS` 与 `TRUSTED_PROXY_CIDRS` 收敛调用来源。

## 3. 第二步：在本地工作站安装 `teaminfo-library` Skill

安装完成后，Skill 统一存放在 `~/.agents/skills/teaminfo-library/`，并自动同步链接至本机已安装的各类 Agent 目录：

| AI Agent | 自动识别的 Skill 目录 |
|---|---|
| 通用规范目录 | `~/.agents/skills/teaminfo-library/` |
| Claude Code | `~/.claude/skills/teaminfo-library` |
| Codex CLI | `~/.codex/skills/teaminfo-library` |
| Cursor | `~/.cursor/skills/teaminfo-library` |
| Gemini CLI | `~/.gemini/skills/teaminfo-library` |
| Antigravity（指定 `--agents antigravity` 或 `npx skills`） | `~/.gemini/antigravity/skills/teaminfo-library`（或 `~/.gemini/config/skills/`） |
| OpenCode（指定 `--agents opencode` 或 `npx skills`） | `~/.config/opencode/skills/teaminfo-library` |

根据工作站网络与软件环境，任选以下三种渠道之一安装即可。

### 方式 A：课题组纯内网离线安装（推荐，零 Git / 零 Node.js）

适合仅能访问内网或未安装 Node.js 的实验室主机、计算节点与个人电脑，只需本机有 Python 3.9+。

1. 在浏览器登录 TeamInfo，打开 `/account/agent-skill/`。
2. 下载 `SHA256SUMS` 以及对应系统的压缩包：macOS / Linux 下载 **`bundle.tar.gz`**，Windows 下载 **`bundle.zip`**。（安装包由服务端确定性构建，绝不包含任何个人令牌。）
3. 在终端校验并安装：

**macOS / Linux：**

```bash
# 校验完整性（macOS 若无 sha256sum，可跳过此行，install.sh 内置了 Python SHA-256 校验）
sha256sum -c --ignore-missing SHA256SUMS

tar -xzf bundle.tar.gz
sh teaminfo-library/scripts/install.sh --bundle bundle.tar.gz --sha256-file SHA256SUMS
```

**Windows PowerShell：**

```powershell
Expand-Archive -Path .\bundle.zip -DestinationPath . -Force
powershell -ExecutionPolicy Bypass -File .\teaminfo-library\scripts\install.ps1 --bundle .\bundle.zip --sha256-file .\SHA256SUMS
```

> **提示**：如需一并链接 Antigravity 或 OpenCode，可在命令末尾附加 `--agents claude-code,codex,cursor,gemini-cli,antigravity,opencode`；在 Windows 无管理员权限创建符号链接时，安装脚本会自动降级使用 NTFS Junction 或安全目录复制，如需强制复制可传入 `--copy`。

### 方式 B：使用 `npx skills`（适合已安装 Node.js 18+ 的工作站）

如果你已克隆本仓库，或内网部署了 Git 仓库地址：

```bash
# 全局安装到常用 Agent（以本地克隆目录为例）
npx skills add /path/to/TeamInfo --skill teaminfo-library --agent claude-code codex gemini-cli cursor -g
```

### 方式 C：Claude Code 插件市场

仓库根目录提供 `.claude-plugin/marketplace.json`，指向同一份 Skill 源码：

```bash
claude plugin marketplace add /path/to/TeamInfo
claude plugin install teaminfo-library@teaminfo-marketplace
```

### 验证安装、升级与卸载

```bash
# 校验 Skill 文件完整性、Agent 链接以及与服务端的版本兼容性
python3 ~/.agents/skills/teaminfo-library/scripts/install.py --check --url http://<内网地址>:8080

# 后续服务端发布新版 Skill 时，用新离线包升级
python3 ~/.agents/skills/teaminfo-library/scripts/install.py --update --bundle ./bundle.tar.gz --sha256-file ./SHA256SUMS

# 卸载（仅移除 teaminfo-library，不影响其他 Skill）
python3 ~/.agents/skills/teaminfo-library/scripts/install.py --uninstall
```

## 4. 第三步：配置本地凭证与连通性自检

凭证按以下优先级读取：**环境变量（`TEAMINFO_URL` / `TEAMINFO_TOKEN`）> 本地配置文件 `~/.config/teaminfo/config.json`（POSIX 权限自动设为 `0600`）**。

推荐使用交互式隐藏输入完成一次性本地登录（终端不回显令牌，也不会写入 shell 历史记录）：

```bash
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py login --url http://<内网地址>:8080
```

如在脚本或自动化环境中配置，可通过标准输入管道传入：

```bash
printf '%s\n' "$TEAMINFO_TOKEN" | python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py login --url http://<内网地址>:8080 --token-stdin
```

登录完成后运行自检与身份确认（非本机回环地址建议优先使用 `https://`）：

```bash
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py doctor
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py whoami
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py me
```

当 `doctor` 输出连通正常、令牌有效且 Skill 版本与服务端兼容时，即表示接入成功（`me` 会返回当前 PAT 的 `is_group_scoped` / `allowed_group_ids` 与各组 `role` / `can_create` / `can_manage_folders` 能力）。如果你需要同时连接多个环境（如测试服与正式服），可使用 `--profile <名称>` 隔离配置；在 Windows PowerShell 中请将命令中的 `~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py` 替换为 `"$env:USERPROFILE\.agents\skills\teaminfo-library\scripts\teaminfo_cli.py"`。

## 5. 常见科研协作场景实战

安装好 Skill 后，在 Claude Code、Codex、Cursor、Gemini CLI 或 Antigravity 中直接用自然语言提出任务即可。Agent 会自动发现 `teaminfo-library` 并调用 `teaminfo_cli.py`。以下是五类高频场景与预期交互方式：

### 场景一：文献检索、分片精读与综述引用整理

> **对话示例**：“帮我在课题组资料库里查一下 2024–2026 年关于钙钛矿电池稳定性的论文，读取相关度最高的两篇的核心结论，然后按 GB/T 7714 和 BibTeX 两种格式整理参考文献。”

- Agent 会先调用 `search` 定位匹配条目，再用 `get` 获取元数据与引用信息。
- 读取长论文正文时，Agent 会通过 `text <id> --offset 0 --limit 20000` 按切片分批阅读（单次上限 50,000 字符），避免大文档撑爆上下文窗口。
- 最后用 `cite <id1> <id2> --format gbt7714` 和 `--format bibtex` 输出可直接粘贴进论文的标准引文。

### 场景二：批量归档本地论文或实验报告

> **对话示例**：“把当前 `papers/` 目录下的 12 篇 PDF 上传到‘光电器件组’的‘2026 参考文献’目录，打上 `perovskite,review` 标签。”

- Agent 会先用 `me` 和 `tree` 查询合法的 `group_id` 与 `folder_id`（绝不猜测数字 ID）。
- 执行上传前，可先运行 `check-hash <file...>` 查重（CLI 在执行 `upload` 时也会自动计算本地文件 SHA-256 并向 `/api/v1/materials/check-hash/` 查重），随后先运行 `upload --dry-run` 向你汇报将新建哪些条目、哪些文件库内已存在重复内容以及是否触发公开暴露二次确认（`--confirm-public`）。
- 待你确认后，再执行真实上传并汇总新生成的资料 ID。

### 场景三：批量目录整理与标签清洗

> **对话示例**：“把‘待整理资料’目录中 2025 年的组会 PPT 全部移动到‘2025 组会报告’目录，并统一追加标签 `weekly-meeting`。”

- Agent 会先用 `search` 收集目标资料及其最新的 `version_token`，再执行 `organize --dry-run` 展示完整的移动与标签变更清单。
- 经你确认后执行原子批量整理；任一条目在此期间被他人并发修改时，整批事务会安全中止并返回最新快照，不会造成半成品状态。

### 场景四：批量导入 `.bib` 并避免重复建档

> **对话示例**：“把 `refs.bib` 里的文献导入到‘算法组’成果库，先帮我检查有没有和库里 DOI 重复的。”

- Agent 会分两段调用 `bib-import`：先带 `--dry-run` 解析并列出所有条目及重复 DOI/标题预警；经你确认跳过或覆盖策略后再提交正式导入。

### 场景五：版本更新、阅读批注与双向关联

> **对话示例**：“把改好的 `manuscript_v2.pdf` 替换到资料 #42 的新版本，留一条批注说明修改了图 3 误差棒，并把这份稿件和实验数据资料 #19 建立关联。”

- Agent 会先 `get 42` 获取 `version_token`，再携带 `--expected-updated-at` 调用 `replace` 上传新版本。
- 随后调用 `annotate add` 绑定到新版本号，再用 `relate add 42 19` 建立双向关联。

## 6. 日常使用守则与异常处置

1. **所有写删操作坚持“先预览、后确认”**：如果 Agent 跳过 `--dry-run` 就要批量上传、批量移动或删除文件，应立即中止并要求它先展示变更计划。
2. **遇到退出码 `3`（HTTP 401/403）**：`AUTH_INVALID` 表示令牌失效/过期/IP 不在白名单；`SCOPE_INSUFFICIENT` 表示 PAT 缺少 `read`/`write`/`delete` 权限域；`PERMISSION_DENIED` 表示权限域足够但当前账号组内角色或令牌 `allowed_groups` 分组范围无权执行该操作（可运行 `me --section groups --json` 核对）。
3. **遇到退出码 `5`（HTTP 409 乐观锁冲突）**：说明在你和 Agent 读取资料之后，其他成员修改了该条目。让 Agent 重新 `get` 并对比差异、经你确认后再提交，不要盲目覆盖。
4. **遇到退出码 `4`（HTTP 404）**：可能是 ID 写错、资料已被软删除，或你未加入对应项目组/未包含在当前 PAT 的 `allowed_groups` 中。运行 `me` 核对当前有权限的项目组列表即可定位。
5. **误删如何挽回**：Agent 执行 `delete` 只会将资料或目录移入回收站，并会返回恢复命令；直接执行 `restore` 或通知管理员在 Web 回收站恢复即可。
6. **令牌管理、错误码与底层契约**：签发或吊销 PAT 及下载离线安装包请前往站内 [Agent 与 Skill 接入页](/account/agent-skill/)；完整错误码与 CLI 退出码排查见 [六、管理员维护与常见问题排查](06-admin-and-faq.md)；如需查看全部 CLI 子命令与 JSON 字段，可查阅 `skills/teaminfo-library/references/` 目录下的速查文档或架构文档 [系统架构说明](../technical/architecture.md)。

---

下一步建议阅读：[六、管理员维护与常见问题排查](06-admin-and-faq.md)。
