# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

- **导师 / 课题组负责人（PI / 管理员）**：维护项目授权边界、成员账户与安全审计，快速核查论文终稿、经费台账、专利与系统运行健康度。
- **硕博研究生与博士后（常规科研成员 / 项目负责人）**：高频检索课题组论文、实验数据、代码与课件，在线预览核对（PDF / Office / ZIP / 代码 / 图片），维护版本与批注、建立双向关联、导出学术引文，并批量归档实验材料。
- **使用 AI 助手的科研成员（Agent / CLI 用户）**：签发按权限域与项目组收窄的个人访问令牌（PAT），通过 `teaminfo_cli.py`、薄 MCP stdio 适配层 `teaminfo_mcp.py` 与 `teaminfo-library` Skill 在内网安全读写授权资料。

## Product Purpose

DataManage（TeamInfo）是课题组内部的高信息密度科研归档与知识工作台，以「项目组为唯一授权边界、多级目录为唯一归档位置、SHA-256 为内容去重底座」，解决科研资料散落、版本覆盖与检索低效问题。成功标准是成员在首屏即可直达目标资料与正文，低摩擦完成检索、阅读、引用、归档与治理，且绝不越权暴露私有分组信息。

## Positioning

区别于通用云盘或公网 SaaS 笔记，TeamInfo 是**纯内网零外部 CDN、服务端渲染优先（100% 无 JS 可完成核心读写）、严格项目组 404 存在性隐匿、内置六格式学术书目引文与零解压 ZIP 审计预览、并原生集成受控 Agent API/Skill** 的科研知识工作台。

## Operating Context

- 部署于课题组内网（`http://172.26.19.123:8080` 及受保护反代入口），需在无外网环境稳定工作。
- 主场景为实验室桌面显示器（`1440×900`+）与科研笔记本（`1280×800`），辅以移动端（`390×844` / `320×640`）查资料、复制引文与值守排查。
- 中英文学术混排高频（中文正文、英文论文标题、DOI、BibTeX、长下划线文件名、中文 IME 输入法）。
- 日常核心闭环为「检索/定位 → 预览核对 → 复制引用或下载 → 批注/关联 → 批量归档」，后台治理与系统观测为低频高风险任务。

## Capabilities and Constraints

- **核心能力**：7 类科研档案与扩展属性、SHA-256 内容去重与不可变版本历史（支持 `version_label` 与 `change_note`、浏览器/服务端上传预检及 `difflib` 版本文本差异对比）、全链路乐观锁并发冲突保护（HTTP 409，覆盖编辑、版本替换、生命周期流转、目录移动、批注/筛选修改与 API 写操作）、资料生命周期状态（草稿/待审阅/已审定/定稿/已归档）与文件/目录锁定（`is_locked`）、4 级分组角色（`viewer`/`contributor`/`editor`/`manager`）及公开组写入策略（`allow_public_write`）、双负责人跨组移动与组内所有权批量移交、职责分离（`standard`/`security_admin`/`auditor`）、可选 TOTP 双因素认证与外置 OIDC/LDAP 登录、活跃会话管理与 PAT CIDR 白名单、分组密级与 PDF 动态水印、受控外链分享（`/s/<token>/`）与上传内容安全扫描、2 GiB 可断点续传分片上传、多格式在线预览（离线 Canvas-only PDF.js 阅读器——支持分层工具栏、`目录`书签大纲、`护眼纸面`浅暖/深色切换、`文内查页`与命中页码导航条、`批注当前页`自动联动桌面端`对照批注`分栏、「复制本页链接」、`localStorage` 续读进度条与重置、聚焦作用域 IME 安全键盘翻页及无 JS 服务端兜底——以及全站统一行内 `#quick-preview-dialog` 弹窗按需挂载/销毁 PDF.js Canvas 预览、透传命中页码并以 `[`/`]` 切换条目；另支持 KaTeX/Mermaid 沙箱预览、安全只读 ZIP/tar.gz/7z/rar 目录树、单成员沙箱预览/下载、安全转 ZIP 与原子保留结构解压导入、内容寻址缩略图磁盘缓存、扩展源码预览及行号渲染与按需懒加载「已提取全文」/ `?view=text`）、扫描 PDF 与多格式图片 OCR 识别（含 `pdftotext` 容错回退、Pillow 图像规范化、低文本页高 DPI 与 `BoxBlur` 背景匀光抢救、单页 PDF/图片/PDF 预览办公文档精确页码分块及幂等回填命令 `reindex_pdf_pages` / `ocr_backfill`）、PDF/OOXML 元数据自动提取与一键采纳、详情与上传批次自动状态轮询及一键重试、零停机 Meilisearch 相关性/混合检索与首页「命中第 N 页」直达、一等公民化的 SSR「按正文段落（`view=passages`）」视图（含 `j`/`k`/`Enter`/`p`/`s` 键盘流、同文档连续命中柔和归组、直达命中页快速预览与 `⌘K` 命令面板「按段落检索“关键词”」快捷入口）、标题/正文高亮检索（覆盖 `folder_path`、`extra_metadata`、批注正文、规范化 `Tag`、中英文同义词词典与状态标记，配 ACL 严格隔离的标签自动补全/同义词合并与上下文动态分面 `/search/facets/`）及按需显露的已存筛选栏、`/publications/` 关键词与排序检索、BibTeX 预检批量导入、详情页与成果页一致的六格式引文（`BibTeX` / `GB/T 7714` / `APA` / `IEEE` / `RIS` / `CSL-JSON`）、收敛式批量引用栏、15 列表格导出与年度/基金成果汇编报告、个人工作台（`/workbench/`，支持可点击锚点概览、`继续阅读 / 最近访问` PDF 续读页码徽章、紧凑空态待办摘要、未解决批注直达页码链接与审阅截止期提醒）、渐进增强无刷新「标为已读」站内通知与群 Webhook 推送、一级嵌套版本批注（含位置线索与已解决标记）、10 类双向关联与 1–2 跳关系图谱、个人阅读清单与横向专题合集（支持「上移 / 下移」按钮与序号排序、快速预览与策展备注）、星标与最近动态、目录结构脚手架模板（`FolderTemplate`）与含 `MANIFEST.json` + `references.bib` 的文件夹归档导出、软删除回收站（支持普通成员自助恢复本人可管理资料，O(1) 存储治理覆盖 `objects/`/`originals/`/`previews/`/`thumbnails/`）、强化校验的灾备备份恢复（`format=2` + 防恶意归档检测 + `backup-status/status.json` 状态上报）、`/api/v1/` PAT 令牌（单用户上限、停用自动吊销、`/api/v1/capabilities/` 自发现与 `/api/v1/search/passages/`）、`teaminfo_cli.py`（含 `.teaminfoignore` 双向增量 `sync push`/`sync pull`）、76 工具零依赖 MCP stdio 适配层（`teaminfo_mcp.py`）与供应链加固的跨平台 Skill 离线安装器，以及站内 `/guide/` 使用手册。
- **硬性约束**：
  - 零外部 CDN（纯内网离线可用，兼容 `ManifestStaticFilesStorage`）。
  - Strict CSP 零内联（模板零 `style=`/`on*=`，JS 零 `.style.*` 写入）。
  - 100% 无 JS 渐进增强（禁用 JS 仍可完成所有核心任务）。
  - 严格 ACL 过滤与存在性隐匿（任何新增检索/预览/文内查页入口均不得泄露私有分组存在、名称或数量）。
  - 保持既有 URL 路由、核心表单字段、15 列导出契约与 `/api/v1/` 向后兼容。
- **开源协议**：已确定采用 **MIT License**（详见仓库根目录 [`LICENSE`](LICENSE) 与 [`README.md`](README.md)）。

## Brand Commitments

- 产品中文名：**组内资料库**（内部代号 TeamInfo / DataManage），副标「课题组知识库」。
- 既有设计规范权威文档：`DESIGN.md` 与 `.impeccable/design.json`。

## Evidence on Hand

- 站内使用手册：`docs/guide/`（6 章，映射 `/guide/`）。
- 架构与规范文档：`README.md`、`DESIGN.md`、`SECURITY.md`、`docs/technical/`。
- 自动化基线：684+ 项 Django 并行单测（覆盖率门禁 ≥ 80%，含 R6 安全/可靠性对抗测试及本轮页码分块/OCR/检索/阅读器回归套件）与 389+ 项 Playwright + 自托管 `axe-core` v4.14.1 端到端用例（覆盖 39+ 个 E2E 测试模块，支持 `run_e2e.py` `--shard k/N`、`-j N` 本地并行及 `--full-a11y` 全矩阵审计），以及 CI 3 分片并行流水线、Agent Skill/CLI/MCP 门禁与 SQLite/PostgreSQL 规模 SQL 预算基准（`scripts/benchmark_scale.py`）。
- 不得编造外部客户案例、指标背书或不存在的功能承诺。

## Product Principles

1. **内容优先于壳层**：资料标题、正文预览、目录结构与核心元数据在首屏立即可达，筛选与工具栏主动退让。
2. **跨页语法一致**：同一份资料在检索、星标、动态、目录、成果视图中保持统一的识别徽章、路径表达与快捷动作。
3. **默认防错且可恢复**：高风险动作（公开上传、吊销令牌、覆盖编辑、删除/清理）具备明确边界与二次确认，低风险动作零弹窗打断。
4. **键盘效率与无 JS 对等并重**：为高频科研用户提供高效键盘路径，同时保证无 JS 与辅助技术用户完整可用。

## Accessibility & Inclusion

- 强制满足 **WCAG 2.2 AA**（自托管 `axe-core` 0 critical / 0 serious 违规）。
- 全视口（`1440×900`、`1280×800`、`390×844`、`320×640`）× 三模式（浅色 / 深色 / 系统高对比度）保持 **0px 水平溢出**。
- 尊重系统减弱动态偏好、操作系统字号缩放（含 200% 缩放）、粗指针设备触控热区及中文 IME 拼写期快捷键让位。
