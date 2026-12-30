# 五、AI 助手与 Skill 接入指南

**只想核对论文原文？** 登录网页，打开「科研协作 → 证据助手」，按本章第 7 节查找并导出带出处的摘录。无需安装工具或生成令牌。

**要让本机助手查资料？** 在 [Agent 与 Skill 页面](/account/agent-skill/) 创建只读令牌，安装 `teaminfo-library`，在终端登录并运行 `doctor`。确认能看到目标项目组后，先试一次文献检索。

## 1. 接入结构与安全原则

- **个人访问令牌（PAT）** 控制助手可以做什么。助手通过 `/api/v1/` 接口访问资料，仍受账号权限、项目范围和保密要求约束。不要让助手抓取网页、保存密码或读取登录 Cookie。
- **命令行工具（CLI）** 由 `teaminfo_cli.py` 提供。可在终端直接运行，也可让助手按照 `SKILL.md` 操作。支持 MCP 的客户端还可以通过 `teaminfo_mcp.py` 调用工具。
- **资料使用范围** 也要核对。助手可能把检索结果或正文发送给所用模型。涉及未公开论文、受限数据时，先确认团队允许使用该客户端及模型。批量改动前要求助手列出影响清单，等你确认。

## 2. 第一步：创建最小权限访问令牌

1. 在网页完成首次改密，打开「协作与工具 → Agent 与 Skill → 访问令牌（PAT）」。
2. 在「快速生成令牌」中按设备和用途命名，例如 `lab-laptop-reading`。查文献保留默认的 `read` 即可。
3. 在「授权项目组」中只勾选需要的组。留空会继承账号全部已授权分组。可设置 30–90 天有效期，以页面上限为准。IP 白名单留空表示不限制来源 IP。
4. 点击「生成访问令牌」，立即点击「复制访问令牌」并妥善保存。刷新或离开页面后，无法再查看完整令牌。

| 需要完成的任务 | 在令牌中勾选 |
| --- | --- |
| 检索、阅读、下载、导出引用 | `read` |
| 还需上传预检、上传、换版、编辑或批注 | 增加 `write` |
| 还需将资料或目录移入回收站、从中恢复 | 增加 `delete` |

> **安全红线**：只在自己的终端提示输入时粘贴令牌。不要把它写入命令、AI 对话、截图、群聊或代码仓库。若令牌丢失或泄露，立即在「我的令牌」中找到对应设备，点击「吊销 → 确认吊销」，再签发新令牌。

## 3. 第二步：在本地安装 `teaminfo-library`

CLI 和 MCP 只需 Python 3.9 或更高版本，无需额外安装 Python 包。下面两种方式任选一种。后续命令使用方式 A 的默认安装位置。

### 方式 A：使用内网离线安装包（推荐，适合纯内网主机）

在 [Agent 与 Skill 页面](/account/agent-skill/) 找到「安装 CLI 与连通性自检」，切换到「内网离线包」。下载本机对应的压缩包，点击「查看 SHA256SUMS」，将校验文件按原名保存。把两份文件放在同一个新建的空目录中，在该目录打开终端。

**先校验压缩包。** Linux 应显示 `bundle.tar.gz: OK` 或对应的成功提示。macOS 和 Windows 请将输出与页面上对应文件的 SHA-256 逐位核对，大小写不影响结果。如果不一致，停止解压，重新下载同一版本的两份文件。

| 系统 | 压缩包 | 校验命令 |
| --- | --- | --- |
| Linux | `bundle.tar.gz` | `sha256sum -c --ignore-missing SHA256SUMS` |
| macOS | `bundle.tar.gz` | `shasum -a 256 bundle.tar.gz` |
| Windows PowerShell | `bundle.zip` | `(Get-FileHash .\bundle.zip -Algorithm SHA256).Hash` |

**再解压安装。** 默认关联 Claude Code、Codex、Gemini CLI 和 Cursor。如还需 Antigravity 和 OpenCode，在安装命令末尾加 `--agents all,antigravity,opencode`。只用某个客户端时可以单独指定，如 `--agents codex`。

macOS 或 Linux 使用以下命令。

```bash
tar -xzf bundle.tar.gz
python3 teaminfo-library/scripts/install.py --bundle bundle.tar.gz --sha256-file SHA256SUMS
```

Windows PowerShell 使用以下命令。

```powershell
Expand-Archive -Path .\bundle.zip -DestinationPath .
python .\teaminfo-library\scripts\install.py --bundle .\bundle.zip --sha256-file .\SHA256SUMS
```

### 方式 B：使用 `npx skills` 或 Claude Code 插件市场

已有可信的 TeamInfo 仓库副本时，可将下方路径改为仓库根目录。通过第三方工具安装后，请按该工具显示的位置查找脚本，并由原工具管理升级和卸载。

使用 Node.js 环境中的 `npx` 安装。

```bash
npx skills add /path/to/TeamInfo --skill teaminfo-library --agent claude-code codex gemini-cli cursor -g
```

或在 Claude Code 中启用插件。

```bash
claude plugin marketplace add /path/to/TeamInfo
claude plugin install teaminfo-library@teaminfo-marketplace
```

### 校验安装状态与后续升级

方式 A 会将文件安装到 `~/.agents/skills/teaminfo-library/`。检查、升级和卸载时，如果安装时指定了 `--agents`，请带上相同的参数。

- **离线检查时**，macOS 或 Linux 运行 `python3 ~/.agents/skills/teaminfo-library/scripts/install.py --check`。Windows 使用 `python "$HOME\.agents\skills\teaminfo-library\scripts\install.py" --check`。检查通过后重启助手或新开会话。
- **升级时**，重新下载并校验新版压缩包和校验文件，在新目录解压，给对应安装命令加上 `--update`。安装器会尝试在失败时回滚。升级后再运行 `--check` 和下一节的 `doctor`。
- **卸载时**，把离线检查命令中的 `--check` 改成 `--uninstall`。如设备停用，还要在网页吊销对应令牌。

如果检查通过但助手仍找不到 Skill，请核对所选客户端的默认查找位置。下列对应目录中应有 `teaminfo-library`。

| 客户端 | 默认目录 |
| --- | --- |
| Claude Code / Codex | `~/.claude/skills/` 或 `~/.codex/skills/` |
| Gemini CLI / Cursor | `~/.gemini/skills/` 或 `~/.cursor/skills/` |
| Antigravity / OpenCode | `~/.gemini/antigravity/skills/` 或 `~/.config/opencode/skills/` |

## 4. 第三步：保存本地登录凭证并自检

把示例中的 `https://teaminfo.example.org` 换成浏览器地址栏中的实际站点地址，保留协议和端口，去掉网页路径。在自己的交互式终端运行对应命令。看到 `TeamInfo Personal Access Token:` 后粘贴令牌并回车，输入时不会回显。

macOS 或 Linux 使用以下命令。

```bash
cli="$HOME/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py"
python3 "$cli" login --url https://teaminfo.example.org
```

Windows PowerShell 使用以下命令。

```powershell
$cli = "$HOME\.agents\skills\teaminfo-library\scripts\teaminfo_cli.py"
python "$cli" login --url https://teaminfo.example.org
```

登录成功后，令牌会保存在本机配置文件中。请保护该文件，不要将其内容提供给助手。接下来在**同一终端**自检。下文以 macOS 或 Linux 为例，PowerShell 下将 `python3` 换成 `python`。新开终端时重新执行对应的变量赋值行即可。

```bash
python3 "$cli" doctor --json
python3 "$cli" me --section groups --json
```

确认 `doctor` 返回正确的站点、账号和权限，`healthy` 为 `true`。如为 `false`，先看 `warnings` 中的配置权限、版本或连接提示。再从 `me` 的 `accessible_groups` 找到目标项目组并记下编号。

默认拒绝通过非本机回环地址的明文 HTTP 发送令牌。优先请管理员提供 HTTPS 地址。仅在已获准使用明文连接的受控测试环境中，才给登录和后续各条命令分别加上 `--allow-insecure-http`。

**接入 MCP 客户端（可选）**

已能通过 Skill 调用 CLI 的用户可直接进入第 5 节。若需 MCP，请在客户端配置本地标准输入输出（stdio）服务，先使用只读工具集。

```bash
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_mcp.py --profile read
```

图形客户端中将 Python 解释器填入「命令」，将脚本绝对路径、`--profile`、`read` 分别填入参数栏。请展开主目录路径，不要把令牌写入参数。连接后可让助手运行 `teaminfo_whoami`，将账号、权限和可见项目组数量与自检结果核对。

- `read` 提供检索与阅读，还可用 `teaminfo_stats_research` 查科研统计、`teaminfo_synthesize_evidence` 汇总原文证据与引文、`teaminfo_governance_audit` 检查待核对条目及未分区期刊。
- `core` 精简了工具数量，仍包含上传和编辑。`research` 面向科研资料整理，`collab` 面向批注、合集、外链和审阅，`admin` 面向目录、模板和分组治理。省略配置时默认使用 `all`。工具可见范围不会扩大令牌权限。
- 可用 `--tools` 指定逗号分隔的工具名，或用 `--subprocess` 为每次调用启动独立进程。服务支持 `resources`、`prompts` 和 `2025-06-18`、`2025-03-26`、`2024-11-05` 协议版本。

## 5. 常见科研协作与文件同步示例

下面的项目组 `3`、文件夹 `18`、资料 `42` 和 `55` 都是示例编号。请先用 `me` 确认项目组，再运行 `python3 "$cli" tree 3` 核对目录。只有项目组和目标目录都正确时，才继续操作。

### 场景一：检索文献、精读段落并导出引用

> **对话示例**：“只查光电器件组 2024 至 2026 年的钙钛矿电池论文。选两篇比较稳定性，分别列出测试条件、保持率、原句和页码。没有证据的地方标明缺失，最后导出 GB/T 7714 和 BibTeX 引用。”

先检索题录和正文段落，核对标题、年份及资料编号。

```bash
python3 "$cli" search --q "钙钛矿" --group 3 --json
python3 "$cli" search-passages --q "稳定性" --group 3 --json
```

再按实际编号定位原文并导出引文。长文可增加 `--offset` 分段读取。英文论文可改用原文关键词，如 `stability`。

```bash
python3 "$cli" page-matches 42 --q "稳定性"
python3 "$cli" text 42 --offset 0 --limit 20000
python3 "$cli" cite 42 55 --format gbt7714
python3 "$cli" cite 42 55 --format bibtex
```

引用前核对资料版本、页码和实验条件。多个版本可用 `diff 42 --v1 1 --v2 2` 比较正文。对 ZIP、TAR.GZ、7Z 或 RAR 资料，可用 `zip-entries` 查看目录、`zip-download` 单取文件。对外提供资料前先核实分享权限和保密要求，再用 `share list`、`share create`、`share revoke` 管理外链。

### 场景二：文件查重、大文件分片上传与批量归档

> **对话示例**：“请预检两篇论文和一个实验数据包，目标是光电器件组的‘2026 参考文献’目录。列出同文件命中、目标路径和可见范围，等我确认后再上传。”

上传预检需要 `write`。普通上传预检发送文件名、大小、SHA-256 和相关元数据。分片预检查询摘要并估算分片数。两者都不传文件正文。查重用于识别内容完全相同的文件，无法判断论文文字相似度。

```bash
python3 "$cli" upload a.pdf b.pdf --group 3 --folder 18 --tags perovskite,review --dry-run
python3 "$cli" upload-chunked data.zip --group 3 --folder 18 --dry-run
```

逐项核对重复结果。已归档的文件可跳过，修订稿先确认对应的原资料。确认后只对需要上传的命令去掉 `--dry-run`，完成后核对目标目录和版本。单个大文件请显式使用 `upload-chunked` 或 `upload --chunked`。中断时可用原文件和 `--resume-upload-id` 指定原上传会话继续。

### 场景三：本地与云端文件夹增量同步

> **对话示例**：“先比较本地 exp-notes 和项目文件夹 18。只列出准备上传的新增文件、修改项和冲突项，不要覆盖任何一侧。”

**文件夹同步需要显式预检。** CLI 传入 `--dry-run`，MCP 的 `teaminfo_sync_push` 和 `teaminfo_sync_pull` 传入 `dry_run=true`。省略这些参数会尝试执行写入。助手应先列出差异，等待本人确认操作方向、目录和影响范围。

**从本机推送到资料库**，先预览要上传的差异。

```bash
python3 "$cli" sync push ./exp-notes --folder 18 --dry-run
```

推送默认遇冲突报错（`fail`）。核对最新版本后可选择 `--on-conflict skip` 跳过，或用 `retry` 重试。正式推送时按服务器单文件限额自动切换分片，预览和无法取得限额时按 100 MiB 估算。向公开组推送前确认可见范围，再加 `--confirm-public`。

遇到版本冲突时，CLI 默认以退出码 `5` 结束。先用 `get` 查看最新版本，保留本地副本并核对其他成员的修订，再重新预检。此前已完成的文件可能已写入，请逐项核对结果。

**从资料库拉取到本机**，另行预览本地会收到哪些变化。

```bash
python3 "$cli" sync pull 18 ./exp-notes --dry-run
```

拉取默认跳过冲突文件（`skip`）。想保留本地副本再拉取时选 `--on-conflict backup`。只有确认可丢弃本地改动时才用 `overwrite`。

每次只选一个方向，核对预览后再去掉 `--dry-run`。完成后检查跳过和失败的文件，重新预览剩余差异。用 `.teaminfoignore` 排除临时文件，保留 `.teaminfo-sync-manifest.json` 同步清单，帮助识别带动态水印的下载副本，避免把副本推回覆盖原件。

### 场景四：批量整理、建议元数据核对与期刊/模板治理

> **对话示例**：“预检 refs.bib，列出重复条目和缺少 DOI 的记录。再核对期刊名称，给我一份不含 PDF 附件的年度成果汇编。”

先检查导入结果和已有建议。导入预检需要将书目传给服务器解析。

```bash
python3 "$cli" bib-import refs.bib --group 3 --dry-run
python3 "$cli" suggested-metadata list --group 3
python3 "$cli" get 42 --json
```

核实后才执行 `suggested-metadata accept 42 --fields doi,journal_name`，它只补空白字段。确认忽略建议时用 `suggested-metadata dismiss 42`。若问题出在 PDF 正文提取，可用 `reextract 42` 提交重新提取和强制 OCR 任务，随后到资料详情查看处理结果。

**指派审阅或批量移动、加标签前**，逐条用 `get` 读取最新 `version_token`。将资料编号和对应版本值写入 `items.json`，例如 `{"41":"资料41的版本值","42":"资料42的版本值"}`。版本值用于检测并发修改，切勿填入登录令牌。使用 `--ids` 代替文件时，必须同时提供 `--expected-updated-at`。下面两条预检分别用于整理资料和指派审阅。正式操作前请替换用户名和日期。若先移动了资料，再指派审阅前需重新读取版本值。

```bash
python3 "$cli" organize --items-file items.json --folder 18 --add-tags review --dry-run
python3 "$cli" bulk-review --items-file items.json --lifecycle-status in_review --assigned-reviewer alice --due-date 2026-12-31 --dry-run
```

**其他常用预检**可按职责分别执行。用 `bulk-metadata` 预检表格，要求整批一起成功时，正式提交也要保留 `--atomic`。用 `template-backfill` 检查项目缺少的必交目录。管理员可用 `journals sync` 预览分级同步与重复会议合并，确认后将 `--dry-run` 替换为 `--apply` 才会提交。

```bash
python3 "$cli" bulk-metadata --file updates.xlsx --dry-run --atomic
python3 "$cli" template-backfill 3 --template-id 2 --dry-run
python3 "$cli" journals list --filter unclassified
python3 "$cli" journals sync --dry-run --merge-conferences
```

**导出年度汇编**前先核对资料范围。这里统计项目组 3 在 2024 至 2026 年的成果，再把其中 2025 年的成果导出为本地 ZIP。可按需加 `--cas-partition unclassified` 单独筛出未分区成果，或加 `--include-notes` 附带笔记。

```bash
python3 "$cli" stats-research --group 3 --year-from 2024 --year-to 2026
python3 "$cli" publications-compile --group 3 --year 2025 --no-pdfs --format gbt7714 --output ./report.zip
```

## 6. 日常使用守则

| 遇到的情况 | 处理方法 |
| --- | --- |
| 登录失效、设备更换 | 在「我的令牌」检查有效期、吊销状态和 IP 限制。改密时默认勾选同时吊销令牌。必要时重新签发并登录。 |
| 生成令牌达到上限 | 默认每个账号最多 50 个有效令牌。先核实并吊销停用设备的旧令牌。 |
| 能登录却找不到项目或无法写入 | 用 `me --json` 核对账号、项目组和令牌权限，确认账号在目标组内有相应操作权。 |
| 助手准备直接批量写入 | 先暂停。要求它列出目标、影响范围、重复和冲突项，待确认后再执行。 |
| 操作中断或有人同时改动 | 先查看已成功和失败的项目，重新读取最新版本，仅对剩余项重新预检。不要假定整批已回滚。 |
| 误删资料或目录 | 尽快到网页回收站检查。仍在保留期内且有权限时可恢复。若上级目录也已删除，先恢复目录。Agent 接口不提供永久清理。 |

## 7. 在站内核实原文证据

准备组会时，可以直接在网页查证一个数字，例如某篇论文报告的准确率。

1. 打开「科研协作 → 证据助手」。在「查找范围」中选阅读清单，或点「选择多篇对比」，在科研档案同一页选择最多六份资料。
2. 在「问题或关键词」中输入「触觉识别 准确率」。按需要选择「研究问题」「方法与实验设置」「评价指标与结果」或「局限与后续研究」，点击「查找证据」。
3. 查看结果上方的范围和索引数量。范围包括没有附件的书目。有索引段落、处理中和提取失败分别统计，可能重叠。没有匹配时，先检查附件和提取状态，再缩短关键词或改用原文术语。
4. 点击逐篇对照中的编号，展开「查看原文上下文」。结果来自当前版本已提取的正文，每篇最多两条，共最多十二条。省略号表示截断，相邻段落可能重叠。点击「原始版本」核实数字、单位、表格和公式。
5. 点击「导出摘录与出处」，保存 `evidence.txt`。文件带有版本 ID、段落索引及可用的页码和字符区间，便于其他成员复核。

---

下一步建议阅读：[六、负责人与管理员指南及常见问题](06-admin-and-faq.md)。
