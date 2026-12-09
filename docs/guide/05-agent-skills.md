# 五、AI 助手与 Skill 接入指南

如果日常使用 Claude Code、Codex、Cursor、Antigravity、Gemini CLI、OpenCode、GitHub Copilot、Windsurf 或 Cline 等 AI 编程与科研助手，可以接入资料库内置的 **`teaminfo-library` Skill**，让 AI 助手在严格受控的权限范围内协助检索文献、分片精读、整理引用、批量归档、更新版本及维护批注关联。

## 1. 接入方式与安全设计

系统不建议让 AI 助手抓取网页或复用浏览器 Cookie，而是通过三部分协同完成安全接入：

- **个人访问接口（`/api/v1/`）**：仅接受个人访问令牌（PAT，支持最有效期限制与 **CIDR 网段白名单**），与网页端共用同一套四级项目组角色、敏感度保护、404 隐匿、乐观锁并发保护和审计日志，并通过 `/api/v1/capabilities/` 自发现服务端版本、限制、支持预览的源码/文档扩展名、`author_roles` 与 `extra_metadata_schemas`，且**不提供永久彻底清理接口**（`/api/v1/recycle-bin/*` 恒返 404）。
- **本地零依赖命令行工具与 MCP 适配层（`teaminfo_cli.py` / `teaminfo_mcp.py`）**：纯 Python 3.9+ 标准库实现，无需安装第三方包或 Node.js。`teaminfo_cli.py` 内置 `--ca-bundle` 私有 CA 校验、默认拒绝非回环明文 `http://` 携带令牌（`INSECURE_HTTP_WITH_TOKEN`，仅显式传入 `--allow-insecure-http` 或设置 `TEAMINFO_ALLOW_INSECURE_HTTP=1` 放行）、仅对幂等 `GET`/`HEAD`/`PUT` 重试连接重置、支持大文件断点分片上传（`upload --chunked` / `upload-chunked`）、段落块检索（`search-passages`）、推荐与关系图谱（`similar-materials` / `material-graph`）、站内通知（`notifications` / `notification-read`）、智能元数据采纳（`adopt-metadata`）、安全转 ZIP（`convert-to-zip`）、批量元数据与生命周期流转（`bulk-metadata` / `bulk-lifecycle`）、清单与成果导出（`materials-export` / `publications-compile` / `collection-export`）、上传前查重与纯元数据 `--dry-run` 预检、正文分页切片、`.teaminfoignore` 双向文件夹增量同步（`sync push` / `sync pull`）、重定向拦截（`UNSAFE_REDIRECT`）及稳定退出码；`teaminfo_mcp.py` 提供基于 `stdin`/`stdout` JSON-RPC 2.0（`2024-11-05`）的薄 MCP stdio 适配层，在拉起子进程前先执行枚举/范围/非布尔整型校验（不合法直接返回 `-32602`），按 `TEAMINFO_MCP_TIMEOUT`（默认 `120` 秒）限超时并透传 `TEAMINFO_ALLOW_INSECURE_HTTP`，严格委托 `teaminfo_cli.py --json` 执行并对响应、超时与执行异常中的 `ti_pat_*` 字面量统一脱敏为 `ti_pat_[REDACTED]`。
- **跨平台 Skill 规范（`teaminfo-library`）**：通过 `SKILL.md` 及参考文档向 AI 助手明确安全边界与标准流程——先查合法 ID、批量写操作与文件夹同步前必须 `--dry-run` 预检并等待你确认、遇并发冲突不盲目覆盖、严禁泄露令牌。

## 2. 第一步：申请最小权限个人访问令牌

请先在浏览器登录系统并确认已完成首次改密。

1. 在左侧栏打开**协作与工具 → Agent 与 Skill**（`/account/agent-skill/`），或在**个人设置**中进入访问令牌区域。
2. 填写便于区分设备的令牌名称（例如 `cursor-laptop` 或 `claude-lab-pc`）。
3. **按最小权限原则选择权限域**：
   - `read`（默认勾选）：检索资料、读取元数据与目录树、分片阅读正文、下载原件与导出引用。**日常检索与写论文引用仅勾选 `read` 即可。**
   - `write`（按需勾选）：上传文件、替换新版本、修改元数据、批量整理目录、添加批注/关联与导入 `.bib`。
   - `delete`（谨慎勾选）：将资料或目录软删除至回收站及恢复。即使勾选此项，AI 助手也无法永久粉碎文件。
4. **按需限定项目组与来源网段（可选）**：勾选只允许该令牌访问的项目组（留空则沿用账号全部可访问分组，一旦指定则严格收窄）；如部署在固定科研主机或跳板机，可额外配置 **CIDR IP 白名单**（如 `10.10.0.0/16`）进一步锁死调用来源。
5. 建议为临时或共享环境设置过期天数（例如 30–180 天，不超过系统允许的最高 PAT 有效期上限）。每个账号默认最多同时保有 **50 个有效访问令牌**（已吊销或已过期的令牌不计入上限），如达到上限请先吊销不再使用的旧令牌。
6. 点击**生成访问令牌**后，完整令牌（格式为 `ti_pat_<前缀>_<随机密钥>`）**仅本次展示一次**，请立即复制保存。之后服务端只保留前缀与哈希，无法再次查看明文。

> **安全红线**：切勿将完整令牌粘贴到 AI 对话框、提示词、群聊记录、个人笔记或 Git 仓库，也不要在命令行参数中直接传入明文令牌。修改个人密码时默认勾选同时吊销名下所有现有令牌，管理员重置密码或停用账号时也会自动吊销全部有效令牌。如需在自动化脚本或共用服务器上长期调用，请联系管理员单独建立最小权限的专用非管理员账号。

## 3. 第二步：在本地安装 `teaminfo-library` Skill

安装后，Skill 默认存放在 `~/.agents/skills/teaminfo-library/`，并自动链接至本机已安装的常见 AI 助手目录：

| AI 助手 | 识别路径 |
| :--- | :--- |
| 通用规范目录 | `~/.agents/skills/teaminfo-library/` |
| Claude Code | `~/.claude/skills/teaminfo-library` |
| Codex CLI | `~/.codex/skills/teaminfo-library` |
| Cursor | `~/.cursor/skills/teaminfo-library` |
| Gemini CLI | `~/.gemini/skills/teaminfo-library` |
| Antigravity（附加 `--agents antigravity` 或 `npx skills`） | `~/.gemini/antigravity/skills/teaminfo-library` |
| OpenCode（附加 `--agents opencode` 或 `npx skills`） | `~/.config/opencode/skills/teaminfo-library` |

按本机网络与环境，任选以下一种方式安装即可。

### 方式 A：内网离线安装包（推荐，无需 Git 或 Node.js）

适合实验室纯内网主机、计算节点和普通个人电脑，只需本机有 Python 3.9+。

1. 在浏览器打开 **Agent 与 Skill**（`/account/agent-skill/`）。
2. 下载校验文件 `SHA256SUMS` 与对应系统的离线包：macOS / Linux 下载 **`bundle.tar.gz`**，Windows 下载 **`bundle.zip`**。（离线包由服务端统一构建，不含任何个人凭证。）
3. 在终端完成校验与安装：

**macOS / Linux：**

```bash
sha256sum -c --ignore-missing SHA256SUMS
tar -xzf bundle.tar.gz
sh teaminfo-library/scripts/install.sh --bundle bundle.tar.gz --sha256-file SHA256SUMS
```

**Windows PowerShell：**

```powershell
Expand-Archive -Path .\bundle.zip -DestinationPath . -Force
powershell -ExecutionPolicy Bypass -File .\teaminfo-library\scripts\install.ps1 --bundle .\bundle.zip --sha256-file .\SHA256SUMS
```

> **提示**：如需一并链接 Antigravity 或 OpenCode，可在命令末尾添加 `--agents claude-code,codex,cursor,gemini-cli,antigravity,opencode`。在 Windows 无管理员权限创建符号链接时，脚本会自动回退为目录联接或安全复制（也可手动加 `--copy`）。

### 方式 B：通过 `npx skills` 安装（已安装 Node.js 18+）

```bash
npx skills add /path/to/TeamInfo --skill teaminfo-library --agent claude-code codex gemini-cli cursor -g
```

### 方式 C：通过 Claude Code 插件市场安装

```bash
claude plugin marketplace add /path/to/TeamInfo
claude plugin install teaminfo-library@teaminfo-marketplace
```

### 校验安装、升级与卸载

```bash
# 检查文件完整性（双向核对 SHA256SUMS、检测多余文件 unexpected:*）、助手目录链接及与服务端的版本兼容性
python3 ~/.agents/skills/teaminfo-library/scripts/install.py --check --url http://<内网地址>:8080
# 若为自签 HTTPS 证书可传 --ca-bundle /path/to/ca.pem；仅在受控内网明确允许通过非回环 http:// 携带令牌校验时才可附加 --allow-insecure-http

# 服务端发布新版后，用新离线包原地升级（强制校验同目录 SHA256SUMS，支持失败自动原子回滚）
python3 ~/.agents/skills/teaminfo-library/scripts/install.py --update --bundle ./bundle.tar.gz --sha256-file ./SHA256SUMS

# 卸载（仅移除 teaminfo-library）
python3 ~/.agents/skills/teaminfo-library/scripts/install.py --uninstall
```

> **提示**：离线安装器 `install.py` 强制校验必要文件清单（`SKILL.md`、`scripts/teaminfo_cli.py` 与 `scripts/teaminfo_mcp.py` 均需存在且为有效 UTF-8），内置流式体积上限（离线包 `20 MiB`、能力探针 `1 MiB`）、防压缩炸弹/符号链接/路径穿越解压保护（最多 `500` 文件、总计 `32 MiB`、单文件 `8 MiB`、压缩比 `<= 100`）、本地离线包强制 `SHA256SUMS` 校验以及禁用不安全重定向（`UNSAFE_REDIRECT`）。

## 4. 第三步：配置本地凭证并自检

凭证按**环境变量（`TEAMINFO_URL` / `TEAMINFO_TOKEN`）优先于本地配置文件 `~/.config/teaminfo/config.json`（权限自动设为 `0600`）**的顺序读取。

推荐通过交互式隐藏输入完成一次性登录（终端不回显令牌，不留命令历史）：

```bash
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py login --url http://<内网地址>:8080
```

在脚本环境中可通过标准输入管道导入：

```bash
printf '%s\n' "$TEAMINFO_TOKEN" | python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py login --url http://<内网地址>:8080 --token-stdin
```

随后运行连通性与身份自检（如跨非信任网络访问，建议优先使用 `https://`；`teaminfo_cli.py` 默认拒绝通过非回环明文 `http://` 发送访问令牌并报 `INSECURE_HTTP_WITH_TOKEN` 退出码 `2`，仅在受控内网明确允许时才可附加 `--allow-insecure-http` 或设置 `TEAMINFO_ALLOW_INSECURE_HTTP=1`）：

```bash
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py doctor
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py whoami
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py me
```

当 `doctor` 显示连通正常、令牌有效且版本兼容时，接入即完成；`me` 会清晰列出当前令牌可见的项目组、你在各组的角色以及是否启用了分组收窄。如需区分多个环境，可传入 `--profile <名称>`；如使用内部自签 HTTPS CA，可传 `--ca-bundle /path/to/ca.pem` 或设置环境变量 `TEAMINFO_CA_BUNDLE`。在 Windows PowerShell 中，将脚本路径替换为 `"$env:USERPROFILE\.agents\skills\teaminfo-library\scripts\teaminfo_cli.py"` 即可。

### 可选：通过 MCP Stdio 接入支持 MCP 的 AI 客户端

若所用客户端支持标准 MCP（Model Context Protocol）stdio 服务，可直接配置：

```bash
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_mcp.py
```

该适配层仅通过 `stdin`/`stdout` 收发 JSON-RPC 2.0，日志全部输出至 `stderr`，暴露 **76 个**与 CLI 对齐的只读/受控写入/软删除/治理与同步工具（含 `teaminfo_upload_chunked`、`teaminfo_review`、`teaminfo_search_passages`、`teaminfo_similar_materials`、`teaminfo_material_graph`、`teaminfo_notifications`、`teaminfo_adopt_metadata`、`teaminfo_convert_to_zip`、`teaminfo_bulk_metadata`、`teaminfo_bulk_lifecycle`、`teaminfo_materials_export`、`teaminfo_publications_compile`、`teaminfo_collection_export` 等；均不接受 `token`、`cookie` 或 `hard_purge` 入参，批量或同步写工具默认 `dry_run=true`）；调用子进程前先执行 `enum`/`minimum`/`maximum`/非布尔整型静态校验（失败直接返 `-32602`），通过 `TEAMINFO_MCP_TIMEOUT`（默认 `120` 秒，非法/非正数/`NaN`/`Inf` 自动安全回退默认值）控制超时并将超时或启动失败映射为 `CLI_TIMEOUT` / `CLI_EXEC_ERROR`（所有输出与报错均将 `ti_pat_*` 脱敏为 `ti_pat_[REDACTED]`），同时透传 `TEAMINFO_ALLOW_INSECURE_HTTP` 与 `0600` 的 `config.json` 凭证。

## 5. 常用科研协作与增量同步场景

完成安装与自检后，在 AI 助手中直接用自然语言提出需求即可，助手会自动调用本地命令行工具：

### 场景一：文献检索、分面统计、分片精读与引用整理

> **对话示例**：“帮我在课题组资料库里检索 2024–2026 年关于钙钛矿电池稳定性的论文，读取相关度最高的两篇的核心结论，然后按 GB/T 7714 和 BibTeX 格式整理参考文献。”

助手会先通过 `search`（支持 `--tag`、`--starred`、`--has-file`、`--status`、`--lifecycle-status`、`--include-facets` 等筛选与分面返回）、`search-passages`（按段落页码与字符偏移直达原文）、`similar-materials` 与 `material-graph`（1–2 跳关系图谱）定位资料，再用 `text <id> --offset 0 --limit 20000` 分段阅读长文（单次上限 50,000 字符），最后按 `gbt7714` / `apa` / `bibtex` / `ris` / `csljson` / `ieee` 输出引文或用 `publications-compile` / `materials-export` 生成汇编与清单；如需对比同一资料两版全文改动，可直接运行 `diff <id> --v1 <v1_id> --v2 <v2_id>`。

### 场景二：本地论文查重、大文件分片续传与批量归档

> **对话示例**：“把当前 `papers/` 目录下的 12 篇 PDF 上传到‘光电器件组’的‘2026 参考文献’目录，打上 `perovskite,review` 标签；再把 800 MB 的实验数据集以断点分片方式上传。”

助手会先通过 `me` 与 `tree` 查清合法的项目组与目录 ID，运行 `check-hash` 与 `upload --dry-run`（仅提交 `file_manifests` 元数据预检，不上传文件字节）汇报重复文件及是否涉及公共组公开确认（`--confirm-public`），待你确认后再正式上传；超过 100 MB 的大文件可通过 `upload --chunked` 或 `upload-chunked`（支持 `--resume-upload-id` 断点续传与逐片 SHA-256 校验，上限 2 GB）；上传完成可调用 `adopt-metadata` 采纳后台提取元数据，处理中或超时可通过 `batch-status <id>` 与 `version-retry` 追踪重试。

### 场景三：本地与云端目录双向增量同步（`sync push` / `sync pull`）

> **对话示例**：“先把本地 `exp-notes/` 目录与项目文件夹 #18 做一次差异比对预检，确认后再把新增和修改的实验脚本同步上去。”

助手会读取根目录可选的 `.teaminfoignore` 过滤规则（并自动拦截符号链接与 `..` 路径穿越），通过 SHA-256 逐文件比对本地目录树与远端文件夹：

```bash
# 先预览增量上传计划（不改动远端数据）
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py sync push ./exp-notes --folder 18 --dry-run
# 确认无误后执行同步（支持 --change-note 与 --on-conflict retry|fail|skip）
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py sync push ./exp-notes --folder 18 --on-conflict retry

# 或将远端文件夹树增量拉取到本地目录（同样支持 --dry-run 预检）
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py sync pull 18 ./exp-notes-mirror --dry-run
```

### 场景四：批量目录整理、ZIP 解压与归档导出

> **对话示例**：“把‘待整理资料’目录中 2025 年的组会 PPT 移动到‘2025 组会报告’，并统一追加 `weekly-meeting` 标签。”

助手会先执行 `organize --dry-run` 列出逐条移动、标签、类型、日期、分类或合集变更清单，经你确认后以原子事务执行；如期间有他人并发修改，整批操作会自动中止并保留原状。对于压缩包与归档目录，也可通过 `zip-entries`、`zip-download`、`extract-zip` 与 `folder-download --include-manifest --include-bib` 安全检查包内条目或打包归档导出。

### 场景五：批量导入 `.bib` 并预警重复

> **对话示例**：“把 `refs.bib` 导入到‘算法组’成果库，先帮我检查有没有和库内 DOI 重复的论文。”

助手会先通过 `/api/v1/capabilities/` 获取服务端支持的 `author_roles` 与 `extra_metadata_schemas`（7 类档案扩展字段规范），再以 `bib-import --dry-run`（或 MCP 工具 `teaminfo_bib_import`）解析全部条目——CLI 支持 `--author-role`、`--corresponding-authors`、`--journal-abbreviation` 与 `--entry-overrides-json` 四个参数（MCP 入参一一对应），并返回匹配后的 `journal_abbreviation` 与重复 DOI/标题标记，待你确认跳过或保留策略后再正式提交。

### 场景六：版本演进、生命周期流转、批注解决与阅读清单

> **对话示例**：“用 `manuscript_v2.pdf` 替换资料 #42 的新版本并标注版本标签 `v2-rebuttal`，流转状态为‘待审阅’，留一条带位置线索的批注并与实验数据 #19 建立关联。”

助手会先核对最新 `version_token`（`--expected-updated-at`），使用 `replace`（支持 `--version-label` 与 `--change-note`）上传新版本（或用 `version-restore` 回滚旧版），通过 `lifecycle` 更新生命周期状态，向新版本号追加带位置线索的批注（后续可用 `annotate resolve` 标记已解决）并建立双向关联；此外还可通过 `collection`、`tag`、`lock`/`folder-lock`、`folder-template`、`group`（成员角色与所有权移交）以及 `deleted-list` / `restore` 完成日常策展与自助恢复。后续若通过 `annotate edit` 修改批注或通过 `filter update` 更新已存筛选，同样必须显式携带 `--expected-updated-at`（缺失或过期将触发 `MISSING_EXPECTED_UPDATED_AT` 或 `409 CONFLICT_OPTIMISTIC_LOCK`）。

## 6. 日常安全守则与常见处理

1. **写删操作坚持先预检、后确认**：若 AI 助手跳过 `--dry-run` 就要批量上传、整理或删除文件，请立即中止并要求其先展示计划。
2. **区分两类权限拒绝（退出码 `3`）**：提示 `SCOPE_INSUFFICIENT` 表示令牌未勾选对应权限域（如仅 `read` 却尝试写入）；提示 `PERMISSION_DENIED` 表示权限域足够，但当前账号组内四级角色、锁定状态（`is_locked`）、公开组写入策略（`allow_public_write`）或令牌分组收窄范围不允许该操作（例如活跃成员可向启用写入的公共组已有目录上传资料，但只有显式成员/负责人/管理员才能在公共组内**新建文件夹**），可运行 `me --section groups --json` 核对。
3. **遇到并发冲突（退出码 `5`）**：说明资料刚被他人修改，请让助手重新读取最新内容并对比差异，经你确认后再提交。
4. **遇到资源不存在（退出码 `4`）**：核对资料 ID、是否已软删除，以及当前账号或令牌分组范围是否覆盖该项目组。
5. **遇到速率限制（退出码 `6`）**：单令牌请求频率过高、Nginx 接口限流或同一来源 IP 连续鉴权失败过多均会返回 `429 RATE_LIMITED`，请按 `Retry-After` 等待后再试，并先用 `teaminfo_cli.py doctor` 排查无效令牌。
6. **误删可随时撤回**：AI 助手的删除操作只会移入回收站并给出恢复命令，直接执行 `restore` 或在网页回收站恢复即可。

管理令牌与下载离线包请前往 [Agent 与 Skill 页面](/account/agent-skill/)；完整故障码排查请查阅 [六、负责人与管理员指南及常见问题](06-admin-and-faq.md)；如需查阅全部命令行子命令与接口定义，可参考仓库内的 [系统架构说明](../technical/architecture.md)。

---

下一步建议阅读：[六、负责人与管理员指南及常见问题](06-admin-and-faq.md)。
