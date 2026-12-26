# 五、AI 助手与 Skill 接入指南

如果日常使用 Claude Code、Codex、Cursor、Antigravity、Gemini CLI、OpenCode 等 AI 编程或科研助手，可以接入课题组资料库内置的 **`teaminfo-library` Skill**。接入后，AI 助手可以在你授权的范围内协助检索文献、分段精读正文、整理参考文献、批量上传文档并维护项目目录。

## 1. 接入结构与安全原则

系统不要求也禁止 AI 助手抓取网页或保存登录密码，而是通过以下三层协同保障安全与稳定：

- **个人访问接口（`/api/v1/`）**：所有读写均通过规范接口执行，仅接受个人访问令牌（PAT），与网页端遵守完全一致的项目组权限边界、保密级别与操作审计规则，并且不开放永久删除回收站的接口。
- **本地命令行工具与 MCP 适配层（`teaminfo_cli.py` / `teaminfo_mcp.py`）**：纯 Python 3.9+ 标准库实现，零第三方依赖。支持普通检索、段落检索、文内页码匹配、分片读取、上传前查重、超过 100 MB 大文件断点续传、受控外链分享管理、多格式归档成员单取（`.zip`/`.tar.gz`/`.7z`/`.rar`）、安全的双向文件夹同步、科研统计查询（`stats-research`）、期刊分级同步合并、待核对建议元数据批处理、单文件 PDF 强制重提/OCR、批量审阅指派、项目模板缺口补齐、全批原子元数据更新以及多种引文与自定义成果汇编导出；同时内置了标准 **MCP** 服务模式（支持 `--profile` 工具裁剪、`resources`、`prompts` 以及只读高阶科研复合工具），可直接挂载到支持 MCP 的客户端中运行。
- **安全操作规范（`SKILL.md`）**：明确约束 AI 助手的行为准则——先核对合法的项目组和目录编号、批量修改或同步前必须先运行预检预览、遇到编辑冲突时不强制覆盖、严禁在对话中打印或传输令牌明文。

## 2. 第一步：创建最小权限访问令牌

请先在浏览器完成账号登录与首次改密，随后进入访问令牌管理界面：

1. 在左侧栏打开**协作与工具 → Agent 与 Skill**（[Agent 与 Skill 页面](/account/agent-skill/)）。
2. 为当前设备填写易分辨的名称（例如 `lab-workstation` 或 `my-laptop`）。
3. **按需勾选最小权限范围**：
   - **只读（`read`）**：搜索资料、阅读正文、下载文件和导出引用。如果只用 AI 辅助阅读和写论文，保持仅勾选只读即可。
   - **写入（`write`）**：上传文件、更新版本、修改资料信息和添加批注关联。
   - **删除（`delete`）**：将资料或目录移入回收站及从回收站恢复（无永久清理权限）。
4. **按需收窄范围（推荐）**：可勾选只允许该令牌访问的指定项目组，也可填写允许接入的 IP 网段限制与有效天数。每个账号默认最多同时保有 50 个有效令牌。
5. 点击**生成访问令牌**后，完整令牌仅在页面上显示这一次，请立即复制妥善保存。

> **安全红线**：切勿把完整令牌明文直接贴入 AI 对话框、群聊消息、代码仓库或个人笔记中。修改密码或管理员重置账户时，名下所有已签发令牌会同步自动失效。

## 3. 第二步：在本地安装 `teaminfo-library`

安装脚本会把工具包部署到用户主目录下的 `~/.agents/skills/teaminfo-library/`，并自动关联本机常见的 AI 助手配置目录：

| 客户端 / 规范 | 本地识别目录 |
| :--- | :--- |
| 通用规范路径 | `~/.agents/skills/teaminfo-library/` |
| Claude Code | `~/.claude/skills/teaminfo-library` |
| Codex CLI | `~/.codex/skills/teaminfo-library` |
| Cursor | `~/.cursor/skills/teaminfo-library` |
| Gemini CLI | `~/.gemini/skills/teaminfo-library` |
| Antigravity（可附加 `--agents antigravity`） | `~/.gemini/antigravity/skills/teaminfo-library` |
| OpenCode（可附加 `--agents opencode`） | `~/.config/opencode/skills/teaminfo-library` |

请根据当前主机的网络环境选择一种安装方式。

### 方式 A：使用内网离线安装包（推荐，适合纯内网主机）

无需访问外部网络，本机只需已安装 Python 3.9 及以上版本：

1. 打开 [Agent 与 Skill 页面](/account/agent-skill/)。
2. 下载校验文件 `SHA256SUMS` 以及对应系统的压缩包：macOS / Linux 下载 **`bundle.tar.gz`**，Windows 下载 **`bundle.zip`**。
3. 在本地终端完成完整性校验并安装：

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

### 方式 B：使用 `npx skills` 或 Claude Code 插件市场

若工作站具备代码仓库本地副本及 Node.js / Claude Code 环境，也可以执行以下命令快速安装：

```bash
# 通过 npx skills 安装
npx skills add /path/to/TeamInfo --skill teaminfo-library --agent claude-code codex gemini-cli cursor -g

# 或在 Claude Code 插件市场中启用
claude plugin marketplace add /path/to/TeamInfo
claude plugin install teaminfo-library@teaminfo-marketplace
```

### 校验安装状态与后续升级

当服务端更新后，下载新安装包并通过 `install.py` 完成校验与原地升级（失败会自动回滚，不会损坏现有配置）：

```bash
# 校验本地安装包文件完整性与助手目录链接
python3 ~/.agents/skills/teaminfo-library/scripts/install.py --check --url http://<内网地址>:8080

# 使用新版离线包升级
python3 ~/.agents/skills/teaminfo-library/scripts/install.py --update --bundle ./bundle.tar.gz --sha256-file ./SHA256SUMS

# 卸载工具包
python3 ~/.agents/skills/teaminfo-library/scripts/install.py --uninstall
```

## 4. 第三步：保存本地登录凭证并自检

推荐在本地终端执行交互式登录。输入令牌时屏幕不会回显，也不会写入终端历史记录，凭证将安全存储在权限仅本人可读的本地配置文件中：

```bash
# 交互式登录（内部测试使用非加密 http 内网地址时可按需附加 --allow-insecure-http）
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py login --url http://<内网地址>:8080

# 验证连通性、令牌有效性及当前可见项目组权限
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py doctor
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py me
```

如需在支持 **MCP** 协议的客户端中直接以工具方式调用，将启动命令配置为以下形式即可（支持 `2025-06-18` / `2025-03-26` / `2024-11-05` 协议协商，默认低延迟进程内调度并暴露带只读/破坏性标注的工具集、`resources` 与科研 `prompts`）：

```bash
# 推荐日常科研对话使用 --profile core（精简核心高频工具集，大幅压缩上下文 Token 占用）
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_mcp.py --profile core
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_mcp.py --profile read
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_mcp.py --profile research
# 全量工具集，也可使用 --tools 工具1,工具2 精确过滤，或加 --subprocess 强制逐次拉起子进程
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_mcp.py
```

可用的 `--profile` 档位包括：`core`（日常科研极简高频工具集，工具数精简且 Schema 体积严格控制在 15 KB 内）、`read`（只读检索与阅读工具，含科研统计与只读证据综合/治理体检复合工具）、`research`（检索、上传、笔记、建议元数据与同步工具）、`collab`（批注、关联、合集、外链与批量审阅工具）、`admin`（目录、模板补齐、标签、期刊分级、分组与治理工具）以及 `all`（默认全量工具集）。其中新增的只读复合工具 `teaminfo_stats_research`、`teaminfo_synthesize_evidence` 与 `teaminfo_governance_audit` 可直接汇总科研产出统计、多篇文献命中段落与规范引文，以及待核对队列与未分区期刊概览。

## 5. 常见科研协作与文件同步示例

完成配置后，在 AI 助手中直接用自然语言描述目标即可，助手会自动调用命令行或 MCP 工具执行。

### 场景一：检索文献、精读段落并导出引用

> **对话示例**：“帮我在资料库中查找 2024 到 2026 年关于钙钛矿电池稳定性的论文，提取最相关两篇的核心结论，然后按 GB/T 7714 和 BibTeX 格式整理参考文献。”

助手会先组合关键词、同义词与年份/分区筛选定位目标资料，通过段落检索与 `page-matches`（如 `teaminfo_cli.py page-matches <id> --q "..."`）快速找到关键页码并用分段读取获取完整内容，最后按指定引文格式整理输出；如果资料有多个版本，还可直接比对版本差异；对 `.zip`/`.tar.gz`/`.7z`/`.rar` 归档资料，也可用 `zip-entries` 与 `zip-download` 直接查看或单取包内文件；需要向校外评审提供单份资料时，可通过 `share list` / `share create` / `share revoke` 管理受控外链。

### 场景二：论文查重、大文件分片上传与批量归档

> **对话示例**：“把当前 `papers/` 目录下的 12 篇 PDF 上传到‘光电器件组’的‘2026 参考文献’文件夹并加上 `perovskite,review` 标签；再把 800 MB 的实验数据集上传上去。”

助手会先查询目标项目组与文件夹编号，计算文件摘要并与库内查重预检（不直接发送数据）；待你核对重复结果与权限确认后再正式上传。对于超过 100 MB 的大数据集，工具会自动采用断点分片上传以保证大文件传输稳定。

### 场景三：本地与云端文件夹增量同步

> **对话示例**：“先把本地 `exp-notes/` 目录和项目文件夹 #18 做一次差异比对，确认没问题后再把新增和改动的文件同步上去。”

助手会自动过滤掉 `.teaminfoignore` 与 `.teaminfo-sync-manifest.json` 排除的临时与清单文件，按校验和比对本地目录树与远端文件夹差异：`sync push` 默认 `--on-conflict fail`（遇冲突不盲目覆盖，需显式 `--on-conflict skip|retry`）、向公开组同步需显式确认 `--confirm-public`、超过单文件上限自动转入分片断点续传，并依托本地清单避免把带动态水印的下载副本反向覆盖服务端原件；`sync pull` 默认 `--on-conflict skip`（可选 `backup` 或 `overwrite`），逐个校验 `Content-Length` 与 SHA-256（自动识别动态水印响应头），不会静默覆盖本地未提交改动。

```bash
# 预览目录差异（只比对，不改动远端资料）
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py sync push ./exp-notes --folder 18 --dry-run

# 确认无误后执行同步（向公开组同步时附加 --confirm-public）
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py sync push ./exp-notes --folder 18

# 增量拉取到本地（默认跳过本地已修改文件；可选 --on-conflict backup 备份本地副本后拉取）
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py sync pull 18 ./exp-notes --on-conflict skip
```

### 场景四：批量整理、建议元数据核对与期刊/模板治理

> **对话示例**：“把‘待整理资料’文件夹里 2025 年的组会 PPT 移到‘2025 组会报告’，并统一追加 `weekly-meeting` 标签；再把 `refs.bib` 预检导入算法组成果库，核对待采纳的建议元数据并生成不含 PDF 附件的年度成果汇编。”

批量整理、修改标签或批量导入 `.bib` 文献前，助手会先执行预检并列出影响清单与重复条目，只有得到你的明确确认后才会正式写入；如遇并发修改，操作会自动中止并保留原状。常用新增长尾与治理命令示例：

```bash
# 1. 待核对建议元数据队列：筛选后只填空白采纳或忽略
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py suggested-metadata list --group 3
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py suggested-metadata accept 42 --fields doi,journal_name

# 2. 单文件 PDF 重新提取文本与强制 OCR
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py reextract 42

# 3. 批量指派审阅人、截止日期与流转状态（支持 --dry-run 预检）
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py bulk-review --ids 41,42 --lifecycle-status in_review --assigned-reviewer alice --due-date 2026-12-31 --dry-run

# 4. 期刊/会议分级目录：筛选未分类、预览离线分级库同步或合并重复会议（管理员）
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py journals list --filter unclassified
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py journals sync --dry-run --merge-conferences

# 5. 现有项目关联目录模板与缺失必交目录补齐（支持 --dry-run）
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py template-backfill 3 --template-id 2 --dry-run

# 6. 全批原子提交批量元数据、科研统计与自定义成果汇编导出
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py bulk-metadata --file updates.xlsx --dry-run --atomic
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py stats-research --year-from 2024 --year-to 2026
python3 ~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py publications-compile --cas-partition unclassified --no-pdfs --include-notes --format gbt7714 --output ./report.zip
```

## 6. 日常使用守则

1. **批量改动前先核对预检清单**：若助手在未先预览清单的情况下直接请求大量上传、批量整理或删除操作，请及时中止并要求先展示影响清单。
2. **遇权限提示先核对作用域**：如提示权限不足，先用 `teaminfo_cli.py me` 查看当前令牌勾选的读写权限和所限定的项目组范围。
3. **遇编辑冲突时勿盲目覆盖**：说明在你读取之后已有其他成员更新了同一份资料，建议重新读取最新状态再决定是否提交。
4. **误删可随时撤回**：AI 助手的所有删除操作都只将资料移入回收站，可直接在网页端或通过命令随时恢复。

管理访问令牌与下载离线安装包请前往 [Agent 与 Skill 页面](/account/agent-skill/)；常见错误代码速查请阅读 [六、负责人与管理员指南及常见问题](06-admin-and-faq.md)。

## 7. 在站内核实原文证据

打开「科研协作 → 证据助手」，输入有辨识度的问题或关键词，例如「触觉识别的准确率是多少」。可限定阅读清单，或先在科研档案同一页选择最多六份资料。按研究问题、方法与实验设置、评价指标与结果、局限与后续研究切换侧重点。

助手只用站内当前版本已经提取的正文，按关键词和主题对片段排序。每篇最多两条，最多十二条。对照表的编号链接到摘录，附资料版本、段落索引和可用页码。省略号表示截断。导出 TXT 前请回到原始版本核实上下文与数字，尤其是扫描件、表格和公式。没有匹配只说明本轮缺乏证据，可简化问题或检查解析状态。无需提供外部模型密钥。

---

下一步建议阅读：[六、负责人与管理员指南及常见问题](06-admin-and-faq.md)。

查询结果会列出本次授权范围内的资料数、有索引段落的资料数、处理中和失败数。索引与文件处理状态分别统计，可能重叠。没有附件的书目也计入范围。无匹配时可先确认正文是否可用。点击「查看原文上下文」阅读命中段落和相邻段落节选。切段有重叠，请用原始版本确认上下文。文本导出带版本 ID、段落索引和可用的页码、字符区间。
