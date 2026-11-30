---
name: TeamInfo Research Workspace
description: Neutral Paper & Ink and Deep Graphite knowledge base for research groups — crisp 1px surfaces, restrained cobalt-indigo accent, zero CDN dependencies.
colors:
  cobalt-primary: "#2254d1"
  cobalt-primary-hover: "#1a43ad"
  cobalt-ink: "#1d44ab"
  cobalt-dark: "#6c9eff"
  paper-canvas: "#f7f7f8"
  paper-rail: "#f1f2f4"
  paper-surface: "#ffffff"
  paper-subtle: "#f4f5f7"
  paper-strong: "#e9ecf0"
  paper-accent-tint: "#eef2ff"
  ink-primary: "#111318"
  ink-secondary: "#343a46"
  ink-muted: "#525968"
  hairline-border: "#e2e5eb"
  hairline-strong: "#cdd2dc"
  control-border: "#858d9e"
  graphite-canvas: "#0d0f12"
  graphite-rail: "#101318"
  graphite-surface: "#15181e"
  graphite-subtle: "#1b1f27"
  graphite-text: "#eef0f4"
  graphite-border: "#252b36"
  status-ok-ink: "#156235"
  status-ok-bg: "#effaf3"
  status-warn-ink: "#824b0b"
  status-warn-bg: "#fef9ec"
  status-bad-ink: "#991b1b"
  status-bad-bg: "#fef2f2"
  highlight-bg: "#fef3c7"
typography:
  display:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"Segoe UI\", \"PingFang SC\", \"Noto Sans SC\", \"Microsoft YaHei\", sans-serif"
    fontSize: "1.375rem"
    fontWeight: 680
    lineHeight: 1.3
    letterSpacing: "-0.015em"
  headline:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"Segoe UI\", \"PingFang SC\", \"Noto Sans SC\", \"Microsoft YaHei\", sans-serif"
    fontSize: "1.25rem"
    fontWeight: 680
    lineHeight: 1.3
    letterSpacing: "-0.01em"
  title:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"Segoe UI\", \"PingFang SC\", \"Noto Sans SC\", \"Microsoft YaHei\", sans-serif"
    fontSize: "0.9375rem"
    fontWeight: 620
    lineHeight: 1.4
  body:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"Segoe UI\", \"PingFang SC\", \"Noto Sans SC\", \"Microsoft YaHei\", sans-serif"
    fontSize: "0.875rem"
    fontWeight: 400
    lineHeight: 1.55
  label:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"Segoe UI\", \"PingFang SC\", \"Noto Sans SC\", \"Microsoft YaHei\", sans-serif"
    fontSize: "0.75rem"
    fontWeight: 560
    lineHeight: 1.35
  mono:
    fontFamily: "ui-monospace, \"SFMono-Regular\", Menlo, Consolas, \"Liberation Mono\", monospace"
    fontSize: "0.78125rem"
    fontWeight: 500
    lineHeight: 1.5
rounded:
  xs: "0.25rem"
  sm: "0.375rem"
  md: "0.5rem"
  lg: "0.75rem"
  pill: "999px"
spacing:
  xs: "0.25rem"
  sm: "0.5rem"
  md: "0.75rem"
  lg: "1rem"
  xl: "1.5rem"
components:
  button-primary:
    backgroundColor: "{colors.cobalt-primary}"
    textColor: "{colors.paper-surface}"
    rounded: "{rounded.sm}"
    padding: "0.4375rem 0.875rem"
  button-primary-hover:
    backgroundColor: "{colors.cobalt-primary-hover}"
    textColor: "{colors.paper-surface}"
  button-secondary:
    backgroundColor: "{colors.paper-surface}"
    textColor: "{colors.ink-primary}"
    rounded: "{rounded.sm}"
    padding: "0.4375rem 0.875rem"
  button-ghost:
    backgroundColor: "transparent"
    textColor: "{colors.ink-secondary}"
    rounded: "{rounded.sm}"
    padding: "0.4375rem 0.75rem"
  input-field:
    backgroundColor: "{colors.paper-surface}"
    textColor: "{colors.ink-primary}"
    rounded: "{rounded.sm}"
    padding: "0.4375rem 0.6875rem"
  filter-chip:
    backgroundColor: "{colors.paper-subtle}"
    textColor: "{colors.ink-secondary}"
    rounded: "{rounded.pill}"
    padding: "0.1875rem 0.625rem"
  workspace-card:
    backgroundColor: "{colors.paper-surface}"
    textColor: "{colors.ink-primary}"
    rounded: "{rounded.lg}"
    padding: "1rem 1.125rem"
---

# 设计系统与前端规范：TeamInfo 科研工作区

本文件为 DataManage（TeamInfo）前端设计系统与工程规范的唯一权威文档，顶部 YAML Frontmatter 及机器可读配套文件 [`.impeccable/design.json`](.impeccable/design.json) 定义规范 Token。系统采用零外部 CDN、服务端渲染的 CSS `@layer` 与原生模块化 JavaScript，面向高信息密度的课题组归档与检索场景。

## 1. 视觉方向与核心原则

**核心定位：「精密归档工具」**

界面参考 Linear、GitHub、Notion、Stripe 与 Zotero 的克制工程风格：所有装饰退后，让论文标题、目录树、版本时间线与书目元数据成为第一视觉焦点。浅色模式使用冷调档案纸白与炭黑字色，深色模式采用深石墨灰底与微提亮石板面板，零霓虹光晕。

- **明确排除项**：不使用薄荷绿 SaaS 背景、巨幅营销横幅、卡片套卡片多层边框、彩色胶囊泛滥，也不在未选中条目时常驻占用空间的批量操作栏。
- **零外部 CDN**：全部使用系统原生无衬线 + 中文字体栈、单色内联 SVG 图标与本地静态资源，完全适配 `ManifestStaticFilesStorage` 与课题组纯内网部署。
- **零首屏闪烁（Zero-FOUC）三态主题切换**：[`templates/library/base.html`](templates/library/base.html) 头部内联脚本（带请求级 CSP `nonce`）在首次绘制前同步读取 `localStorage["teaminfo:theme"]`，写入 `data-theme`、更新 `<meta name="color-scheme">`、恢复侧边栏折叠状态并标记 `html.has-js`，彻底消除主题闪烁与布局偏移；[`js/workflows.js`](library/static/library/js/workflows.js) 负责 `[data-theme-set]` 控件交互与跨标签页 `storage` 事件同步。

## 2. 色彩体系

中性克制配色辅以单一主强调色与低饱和语义色，在浅色与深色模式下均严格满足 WCAG 2.2 AA（正文 `>= 4.5:1`，交互控件边框 `>= 3.0:1`）：

- **主强调色（档案钴蓝）**：`#2254d1`（浅色，悬停 `#1a43ad`，配 `#ffffff` 文字）/ `#6c9eff`（深色，悬停 `#89b2ff`，配 `#091326` 文字）。仅用于主提交按钮、当前导航项、活跃标签下划线、键盘焦点环与拖拽投放高亮，严禁用于大面积背景或普通卡片着色（单一强调色原则，单屏占比不超过 10%）。
- **中性表面与字色层级**：
  - 浅色：画布 `#f7f7f8`、侧栏 `#f1f2f4`、卡片面板 `#ffffff`、次级区域 `#f4f5f7`；字色 `#111318` / `#343a46` / `#525968`；结构线 `#e2e5eb` / `#cdd2dc`，控件边框 `#858d9e`。
  - 深色：画布 `#0d0f12`、侧栏 `#101318`、卡片面板 `#15181e`、次级区域 `#1b1f27`；字色 `#eef0f4` / `#cbd1dc` / `#98a1b3`；结构线 `#252b36` / `#353d4d`，控件边框 `#6c7589`。
  - `base.html` 与 `500.html` 声明 `<meta name="color-scheme" content="light dark">` 与配对 `<meta name="theme-color">`（浅 `#f7f7f8` / 深 `#0d0f12`）。
- **语义状态色（单一语义通道原则：同一失败状态不同时混用琥珀底与红胶囊）**：
  - 就绪 / 正常：`#156235` 于 `#effaf3`（浅）/ `#7ee2a8` 于 `#11241b`（深）
  - 待处理 / 警告 / 冲突：`#824b0b` 于 `#fef9ec`（浅）/ `#f7c96b` 于 `#261e10`（深）
  - 失败 / 危险操作：`#991b1b` 于 `#fef2f2`（浅）/ `#fca5a5` 于 `#2a1416`（深），危险按钮悬停切换高对比深红配白字
  - 检索词高亮（`<mark class="search-hl">`）：`#fef3c7` / `#111318`（浅）；`#453512` / `#fde68a`（深）
- **系统高对比度与原生细节**：统一设置 `::selection`、`caret-color`、`accent-color`、`scrollbar-color`（保持 `scrollbar-width: auto`）；`@media (forced-colors: active)` 下为按钮、卡片、分段切换器、胶囊、筛选折叠框、快捷键表与 `<dialog>` 保留显式 `CanvasText` / `Highlight` 轮廓。

## 3. 排版与字号规范

- **正文字体栈**：`-apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Noto Sans SC", "Microsoft YaHei", sans-serif`
- **等宽字体栈**：`ui-monospace, "SFMono-Regular", Menlo, Consolas, "Liberation Mono", monospace`
- **层级**：Display（`680` / `1.375rem`）、Headline（`680` / `1.25rem`）、Title（`620` / `0.9375rem`）、Body（`400` / `0.875rem` / `1.55` 行高）、Label（`560` / `0.75rem`）、Mono（`500` / `0.78125rem`，用于版本号 `v2`、引文、扩展名与 `<kbd>`）。
- **关键排版规则**：
  - 声明 `<meta name="text-scale" content="scale">`，绝不在 `html` 硬编码 `px`，尊重操作系统字体缩放；
  - 所有数字指标、日期、文件大小、版本号与页码强制 `font-variant-numeric: tabular-nums`；
  - 长文件名、DOI 与路径强制 `overflow-wrap: anywhere`，防止在 `320px` 窄屏撑破容器；
  - 移动端及粗指针设备（`<= 48rem` 或 `pointer: coarse`）输入框字号 `max(1rem, 1em)`，避免 iOS Safari 自动放大。

## 4. 样式分层、布局与页面架构

- **CSS 模块化分层（无 `@import`）**：
  - 核心样式表 [`library/static/library/css/app.css`](library/static/library/css/app.css) 声明 `@layer reset, tokens, base, layout, components, pages, utilities;`，在 `@media (prefers-reduced-motion: no-preference)` 内启用跨文档平滑过渡 `@view-transition { navigation: auto; }`（减少动态模式下显式设为 `none`）。
  - 页面专用样式表通过 `{% block extra_css %}` 按需加载：[`account.css`](library/static/library/css/account.css)、[`directory.css`](library/static/library/css/directory.css)、[`detail.css`](library/static/library/css/detail.css)、[`guide.css`](library/static/library/css/guide.css)、[`upload.css`](library/static/library/css/upload.css)、[`manage.css`](library/static/library/css/manage.css)。
- **工作区壳层与导航信息架构**：
  - 桌面端（`>= 64rem`）为可折叠粘性左侧栏（展开 `14.75rem` / 折叠 `4.125rem`）+ 居中主工作区（`max-inline-size: 76rem`）；窄屏（`< 64rem`）自动转为 `3.375rem` 粘性顶栏与侧滑抽屉。
  - 左侧导航分为两组：**工作区**（资料检索、我的星标、最近动态、项目资料、已发表成果、上传资料）与**治理与维护**（旧资料集合、Agent 与 Skill、使用教程、回收站、系统状态、系统管理），底部挂载三态主题切换与账号/退出入口。
- **典型页面布局**：
  - **首页检索**：移动端（`<= 48rem`）次要筛选条件折叠在 `<details class="search-filters-disclosure" data-mobile-filters>` 内（保留活跃筛选标签与预设栏），确保首屏即展示检索结果列表；桌面端与无 JS 模式保持展开。
  - **项目目录**：左树（桌面 `17.5rem`）+ 右侧拖拽上传与列表区，使用单色 SVG 图标与无障碍当前目录标签。
  - **资料详情**：桌面端双栏预览（`原始预览 / 已提取全文` 标签）+ 支持鼠标与键盘左右方向键拖拽的分隔条（`[data-detail-resizer]`）+ 右侧元数据、扁平版本时间线、版本批注与双向关联栏。
  - **管理中心、审计与教程页**：`.table-wrap` 使用容器查询 `@container (inline-size < 36rem)` 转为堆叠卡片；教程页 `/guide/` 采用三栏/双栏阅读布局，表格与 `<pre>` 代码块具备键盘可聚焦横向滚动与打印样式。
- **层次与圆角**：静态卡片与面板默认扁平，依靠 `1px` 细线边框区分层次；仅在浮动弹窗、命令面板、悬浮批量操作栏与 Toast 层使用 `--shadow-float`。控件圆角 `0.375rem`，面板 `0.5rem–0.75rem`，标签胶囊 `999px`，间距遵循 `4px`（`0.25rem`）基准网格。

## 5. 核心组件与模块化 JavaScript

- **控件尺寸与反馈**：常规按钮 `min-block-size: 2.25rem`（紧凑 `.sm` `1.875rem`），触控设备 `@media (pointer: coarse)` 统一不小于 `2.75rem`（`44×44px`），所有焦点目标符合 WCAG 2.5.8（`>= 24×24px`）；`:focus-visible` 提供双环钴蓝焦点指示。
- **原生弹窗与轻提示**：确认弹窗、目录操作弹窗、命令面板（`Ctrl+K` / `⌘K`）与快捷键速查（`?`）均基于原生 `<dialog closedby="any">`，带 `overscroll-behavior: contain`、安全取消按钮默认聚焦与完整无 JS 路由降级；Toast 提示采用顶层 `popover="manual"` 并支持软删除一键撤销。
- **JS 模块职责**（[`library/static/library/js/`](library/static/library/js)）：
  - `workflows.js`：全局运行时 —— IME 组合输入保护（`isComposing || keyCode === 229`）、主题切换与跨标签同步、侧边栏折叠、移动抽屉、`/` 聚焦、命令面板、`?` 帮助、`Esc` 关闭、弹窗轻关闭回退、Toast 栈、悬浮批量栏底边距补偿、三格式引文复制（含纯 HTTP 内网回退）、管理表格即时过滤、详情预览缩放/全屏/分隔条、星标切换、成果批量复制与关联资料自动补全。
  - `search-filters.js`：项目组→目录联动、移动端筛选折叠同步、列表/卡片视图切换与服务端 `SavedFilter` 预设同步（含本地离线回退）。
  - `directory.js`：目录树展开折叠、向当前目录直接拖拽上传及移动资料弹窗。
  - `bibtex.js`、`upload-queue.js`、`upload.js`：多文件/整文件夹上传队列、批量元数据应用、超阈值串行分片上传、实时速率/ETA/断网恢复、上传前重名/空文件/超限预警、传输中取消（`xhr.abort()`）、失败单条重试及 BibTeX 解析回填。

## 6. 无障碍、Strict CSP 与自动化门禁

- **Strict CSP 零内联**：模板零内联 `on*=` 事件与 `style="..."` 属性，由 `StrictCSPMiddleware` 下发请求级 nonce，并经 `library/tests/test_phase3_csp.py` 回归锁定。
- **渐进增强与无障碍约束**：跳转主内容链接（`#main-content`）、每页唯一 `<h1>` 与唯一 `aria-current="page"`、`[hidden] { display: none !important; }`、`data-js-only` / `data-no-js-only` 渐进增强（无 JS 下完整展示成果字段与全部三种引文格式），所有快捷键均在输入框、弹窗及中文 IME 拼写状态下自动让位。
- **自动化浏览器门禁**：使用自托管 `axe-core` v4.14.1（`tests/e2e/vendor/axe.min.js`、`tests/e2e/a11y_axe.py`、`test_phase3_a11y_axe.py`、`test_agent_dist_a11y.py`），覆盖 22+ 核心路由（含 `/account/agent-skill/`、`/guide/`、`/guide/agent-skills/`）在 `1440×900`、`1280×800`、`390×844`、`320×640` 四种视口与浅色/深色/高对比度三种主题下的全量扫描，门禁要求 **0 严重/关键无障碍违规、0 水平溢出**。

