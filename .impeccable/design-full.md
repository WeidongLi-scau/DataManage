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
  paper-elevated: "#ffffff"
  paper-hover: "#f8f9fb"
  paper-subtle: "#f4f5f7"
  paper-strong: "#e9ecf0"
  paper-accent-tint: "#eef2ff"
  ink-primary: "#111318"
  ink-secondary: "#343a46"
  ink-muted: "#525968"
  ink-placeholder: "#596070"
  hairline-border: "#e2e5eb"
  hairline-subtle: "#ebedf2"
  hairline-strong: "#cdd2dc"
  accent-border-subtle: "#c5d4f5"
  control-border: "#858d9e"
  graphite-canvas: "#0d0f12"
  graphite-rail: "#101318"
  graphite-surface: "#15181e"
  graphite-elevated: "#191d25"
  graphite-hover: "#1a1e26"
  graphite-subtle: "#1b1f27"
  graphite-text: "#eef0f4"
  graphite-border: "#252b36"
  graphite-border-subtle: "#1e232d"
  pdf-paper-bg: "#ffffff"
  media-backdrop: "#0b0d10"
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
- **零首屏闪烁（Zero-FOUC）三态主题切换与门控 CSRF**：[`templates/library/base.html`](templates/library/base.html) 头部内联脚本（带请求级 CSP `nonce`）在首次绘制前同步读取 `localStorage["teaminfo:theme"]`，写入 `data-theme`、更新 `<meta name="color-scheme">`、恢复侧边栏折叠状态并标记 `html.has-js`（同时写入 `teaminfo_has_js=1; SameSite=Lax` 提示详情页按需加载关联候选），彻底消除主题闪烁与布局偏移；仅对已登录请求输出 `<meta name="csrf-token" content="{{ csrf_token }}">`（避免匿名探针触发 CSRF Cookie），[`library/static/library/js/app-core.js`](library/static/library/js/app-core.js) 通过 `TeamInfoCore.getCsrfToken()` 统一读取（配合表单隐藏字段回退，零 `document.cookie` 读取）并负责 `[data-theme-set]` 控件交互与跨标签页 `storage` 事件同步。

## 2. 色彩体系

中性克制配色辅以单一主强调色与低饱和语义色，在浅色与深色模式下均严格满足 WCAG 2.2 AA（正文 `>= 4.5:1`，交互控件边框 `>= 3.0:1`）：

- **主强调色（档案钴蓝）**：`#2254d1`（浅色，悬停 `#1a43ad`，配 `#ffffff` 文字）/ `#6c9eff`（深色，悬停 `#89b2ff`，配 `#091326` 文字）。仅用于主提交按钮、当前导航项、活跃标签下划线、键盘焦点环与拖拽投放高亮，严禁用于大面积背景或普通卡片着色（单一强调色原则，单屏占比不超过 10%）。
- **中性表面与字色层级（单源 `light-dark()` + `oklab` 光学混色 + 传统回退）**：
  - 核心 `@layer tokens` 优先通过 `@supports (color: light-dark(white, black))` 单源定义浅/深双色并在 `@supports not` 块中保留传统变量回退，同时在 `@supports (color: color-mix(in oklab, white, black))` 中为 `--surface-hover`、`--border-subtle`、`--skeleton-tone` 与 `--skeleton-highlight` 提供平滑中性混色（严格使用 `in oklab` 而非 `in oklch`，规避 Chromium 低彩度中性色无彩度色相偏移缺陷 `565837690`），同步配合 `color-scheme: light` / `dark` 与零首屏闪烁脚本。
  - 浅色：画布 `#f7f7f8`、侧栏 `#f1f2f4`、卡片面板 `#ffffff`、浮层抬升面 `--surface-elevated: #ffffff`、悬停微阶面 `--surface-hover: #f8f9fb`、次级区域 `#f4f5f7`；字色 `#111318` / `#343a46` / `#525968` / 占位符 `--text-placeholder: #596070`（全局 `::placeholder { opacity: 1; }` 保障 `>= 4.5:1` 对比度）；结构线 `#e2e5eb` / 内部分隔细线 `--border-subtle: #ebedf2` / `#cdd2dc` / 弱强调边 `--border-accent-subtle: #c5d4f5`，控件边框 `#858d9e`、悬停加强边框 `--border-control-hover: #6d7688`。
  - 深色：画布 `#0d0f12`、侧栏 `#101318`、卡片面板 `#15181e`、浮层抬升面 `--surface-elevated: #191d25`、悬停微阶面 `--surface-hover: #1a1e26`、次级区域 `#1b1f27`；字色 `#eef0f4` / `#cbd1dc` / `#98a1b3` / 占位符 `--text-placeholder: #98a2b3`；结构线 `#252b36` / 内部分隔细线 `--border-subtle: #1e232d` / `#353d4d` / `--border-accent-subtle: #2c3f6b`，控件边框 `#6c7589`、悬停加强边框 `--border-control-hover: #8690a6`；深浅双主题辅以极克制 `1px` 顶边内高光（`--specular-top`、`--specular-overlay`、`--specular-primary`），塑造阳极氧化石板质感而非发闷色块。
  - **媒体与阅读纸面令牌（禁止页面 CSS 硬编码 `#fff` / `#000`）**：在 `app.css` `@layer tokens` `:root` 统一定义 `--pdf-paper-bg: #ffffff`（用于 `.pdf-viewer-canvas` 纸面底色）与 `--media-backdrop: #0b0d10`（用于 `.media-preview video` 深色播控背景），`detail.css` 等页面样式表仅引用语义令牌；PDF 阅读器通过纯 CSS 类 `.pdf-viewer-shell.is-eyecare-paper`（持久化至 `localStorage["teaminfo:pdf-paper-tone"]`）提供「护眼纸面」切换：浅色模式应用暖色纸面滤镜（`sepia(0.14) brightness(0.96) contrast(0.96)`），深色模式（`:root[data-theme="dark"]` 或未显式锁定浅色的 `prefers-color-scheme: dark`）应用柔和深石墨反转纸面（`invert(0.88) hue-rotate(180deg) sepia(0.08) contrast(0.94)`），并在 `@media (forced-colors: active)` 下强制重置为 `filter: none; background: Canvas; border-color: CanvasText;`。
  - `base.html` 与 `500.html` 声明 `<meta name="color-scheme" content="light dark">` 与配对 `<meta name="theme-color">`（浅 `#f7f7f8` / 深 `#0d0f12`）。
- **语义状态色（单一语义通道原则：同一失败状态不同时混用琥珀底与红胶囊）**：
  - 就绪 / 正常：`#156235` 于 `#effaf3`（浅）/ `#7ee2a8` 于 `#11241b`（深）
  - 待处理 / 警告 / 冲突：`#824b0b` 于 `#fef9ec`（浅）/ `#f7c96b` 于 `#261e10`（深）
  - 失败 / 危险操作：`#991b1b` 于 `#fef2f2`（浅）/ `#fca5a5` 于 `#2a1416`（深），危险按钮悬停切换高对比深红配白字
  - 检索词高亮（`<mark class="search-hl">`）：`#fef3c7` / `#111318`（浅）；`#453512` / `#fde68a`（深）
- **语义文件类型徽章与记录类型徽章（低饱和微着色）**：在浅/深双色下定义 `--badge-{pdf,doc,xls,ppt,img,code,arc}-{bg,fg,bd}` 三元组令牌，由统一模板过滤器 `ext_badge_key` / `ext_badge_label` 驱动：首页使用统一 `.card-thumb` / `.card-thumb-ext[data-ext]`（照片类卡片仅输出 1 个 `<img>`，非照片文档在 `.card-thumb-glyph` 中通过 CSS `mask-image` 渲染分类图标、零逐卡内联 `<svg>`），目录、星标、回收站与成果库继续复用 `.file-badge[data-ext]` 与 `.mobile-ext-badge[data-ext]`（含仅书目记录 `BIB` 徽章）；所有项目与权限入口（`projects.html`、`directory.html`、`upload.html`、`publications_import_bib.html`、`manage_groups.html`、`manage_users.html`、`system_status.html`）统一使用 `.acl-badge.is-public` / `.acl-badge.is-private` / `.acl-badge.is-manager`。
- **系统高对比度与原生细节**：统一设置 `::selection`、`caret-color`、`accent-color`、`scrollbar-color`（保持 `scrollbar-width: auto`）；`@media (forced-colors: active)` 下为 `.button.primary`（`Highlight`/`HighlightText` 保障深色高对比可读）、卡片、分段切换器、侧栏账号激活态（`.sidebar-account-nav a[aria-current="page"]`）、标签页下划线、键盘激活行、浮层菜单、筛选折叠框、自定义矢量复选框、`<dialog>` 以及 `.preview-stage:focus-visible, .dialog-body:focus-visible` 保留显式系统颜色与轮廓。
- **最小字号底线**：全站可见 UI 标签、徽章、路径与提示统一不低于 `0.75rem`（`12px`），无低于 `12px` 的细碎文字。

## 3. 排版与字号规范

- **正文字体栈**：`-apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Noto Sans SC", "Microsoft YaHei", sans-serif`
- **等宽字体栈**：`ui-monospace, "SFMono-Regular", Menlo, Consolas, "Liberation Mono", monospace`
- **层级**：Display（`680` / `1.375rem`）、Headline（`680` / `1.25rem`）、Title（`620` / `0.9375rem`）、Body（`400` / `0.875rem` / `1.55` 行高）、Label（`560` / `0.75rem`）、Mono（`500` / `0.78125rem`，用于版本号 `v2`、引文、扩展名与 `<kbd>`）。
- **关键排版规则**：
  - 声明 `<meta name="text-scale" content="scale">`，绝不在 `html` 硬编码 `px`，尊重操作系统字体缩放；
  - 所有数字指标、日期、文件大小、版本号与页码强制 `font-variant-numeric: tabular-nums`；标题与表头（`th`）启用 `text-wrap: balance`，长段正文与说明启用 `text-wrap: pretty`；
  - 桌面端工作区（`@media (min-width: 64rem)` 且 `html:has(.workspace-frame:not(.is-auth-shell))`）启用 `scrollbar-gutter: stable` 消除筛选展开/弹窗切换时的水平抖动，同时避免移动端与登录页全宽顶栏出现右侧留白缺口；`<kbd>` 采用微立体底缘阴影（`--kbd-shadow`）；
  - 长文件名、DOI 与路径强制 `overflow-wrap: anywhere`，防止在 `320px` 窄屏撑破容器；
  - 移动端及粗指针设备（`<= 48rem` 或 `pointer: coarse`）输入框字号 `max(1rem, 1em)`，避免 iOS Safari 自动放大。

## 4. 样式分层、布局与页面架构

- **CSS 模块化分层（无 `@import`）**：
  - 核心样式表 [`library/static/library/css/app.css`](library/static/library/css/app.css) 声明 `@layer reset, tokens, base, layout, components, pages, utilities;`，保留设计令牌、全局工作区壳层、Nginx `@rate_limited` / 错误页所需选择器及跨页共享基元（如 `.file-badge`、`.search-surface`、`.citation-box`、`.bulk-selection-toolbar`、`.saved-filter-rename-disclosure` 与 `#quick-preview-dialog` 代码预览行号样式），在 `@media (prefers-reduced-motion: no-preference)` 内启用跨文档平滑过渡 `@view-transition { navigation: auto; }`（减少动态模式下显式设为 `none`）。
  - 页面专用样式表通过 `{% block extra_css %}` 按需加载：[`search.css`](library/static/library/css/search.css)（首页检索、星标与回收站列表卡片及统一 `.card-thumb`）、[`publications.css`](library/static/library/css/publications.css)（已发表成果页与粘性引用栏；已清理死选择器 `.pub-title-row`）、[`auth.css`](library/static/library/css/auth.css)（登录与首次改密页）、[`account.css`](library/static/library/css/account.css)、[`directory.css`](library/static/library/css/directory.css)、[`detail.css`](library/static/library/css/detail.css)、[`guide.css`](library/static/library/css/guide.css)、[`upload.css`](library/static/library/css/upload.css)、[`manage.css`](library/static/library/css/manage.css)；各页面专属粗指针（`pointer: coarse`）与系统高对比度（`forced-colors: active`）规则已随模块一并迁移至各自样式表。
- **工作区壳层与导航信息架构**：
  - 桌面端（`>= 64rem`）为可折叠粘性左侧栏（展开 `14.75rem` / 折叠 `4.125rem`）+ 居中主工作区（`max-inline-size: 76rem`）；窄屏（`< 64rem`）自动转为 `3.375rem` 粘性顶栏与侧滑抽屉。
  - **左侧壳层与严格 `aria-current` 语义分层**：
    - 左侧导航拆分为三层结构：**工作区**（资料检索、我的工作台、我的星标、最近动态、项目资料、已发表成果、上传资料）、**协作与工具**（站内通知、合集与阅读清单、Agent 与 Skill、使用手册）与**系统治理**（回收站、系统状态、系统管理；仅向具备相应权限的管理员或分组负责人展示），底部 `.rail-dock` 挂载三态主题切换、`<nav class="sidebar-account-nav">` 个人设置入口（覆盖 `personal_settings` / `account_security` / `account_sessions`）与退出按钮（命令面板同步提供个人设置跳转，消除主导航重复项）；页脚、快捷键弹窗及上传/成果/管理页面均提供轻量的上下文使用手册入口。
    - **唯一 `aria-current="page"` 约束**：任意路由全页严格仅保留 **1 个 `aria-current="page"`**（仅用于左侧壳层 `<nav class="main-nav">` 或 `<nav class="sidebar-account-nav">` 当前激活路由）；`<main>` 内次级导航严禁使用 `aria-current="page"` —— 目录与指南面包屑统一使用 `aria-current="location"`，筛选标签页、视图切换器、目录树节点、版本标签、关系图谱跳数、指南章节与 PDF 目录大纲/页码匹配激活项统一使用 `aria-current="true"`。
- **典型页面布局与高频工作流**：
  - **全局命令面板（`Ctrl+K` / `⌘K`）与行内快速预览**：`#command-palette` 接入严格 ACL 过滤的 `/workspace/quick-search/` 接口，打开即展示个人最近访问并支持 180ms 防抖实时检索授权资料直达、页面跳转与主题切换，输入关键词时动态呈现「在资料库中全文搜索」与「按段落检索“关键词”」（`/?q=...&view=passages`）；全局 `#quick-preview-dialog` 通过 `/materials/<id>/preview/?fragment=1` 在首页、星标、最近动态、项目目录、成果库与合集阅读清单中提供保留列表上下文的行内预览（遇到 `[data-pdf-viewer]` 时按需动态 `import()` 离线 `teaminfo-pdf-viewer.mjs` Canvas 阅读器并在切换或关闭弹窗时严格调用 `cleanup()` 销毁 PDFWorker），支持检索卡片与段落卡片透传 `q` / `page` 直达命中页；快速预览弹窗内使用 `[` / `]` 切换上一条/下一条资料，与 PDF 阅读器内部 `←` / `→` 翻页完全解耦（非 PDF 内容或焦点不在 `[data-pdf-viewer]` 内时 `←` / `→` 同样可切换条目），无 JS 自动回退独立预览页。
  - **首页检索**：收敛为单行 5 列高频筛选器（项目/课题、归档文件夹、记录类型、分类、文件类型），将排序器移至结果头部（`form="home-search-form"`），默认空态且未应用筛选时隐藏 `.preset-bar`（有已存预设或已应用筛选条件时自动展示），保留头部「+ 上传资料」为页面唯一蓝色主按钮，确保 `1440×900` / `1280×800` 首屏呈现 4–5 条完整资料；抽取共享视图切换器 `partials/search_view_toggle.html`，清晰分隔「资料展示形态（列表 / 卡片 / 表格）」与「按正文段落（`view=passages`）」作用域，空关键词点击「按正文段落」时聚焦搜索框并给出非阻塞提示；`#passage-results-list` 接入 `j`/`k`/`Enter`/`p`/`s` 键盘导航、`.card-thumb-ext` 徽章、归档路径链接、直达命中页快速预览与柔和的同文档连续命中分组（`is-same-doc-continuation` / `本页共 N 处命中`），并对超长列表采用 `content-visibility: auto; contain-intrinsic-size: auto none auto 96px;`；`search-filters.js` 统一下沉至 `{% block extra_js %}` `defer` 加载。
  - **项目目录、个人工作台、通知与成果库**：项目列表卡片展示 `.acl-badge` 边界标签；项目目录采用「浅底左侧导航栏 + 亮白主工作区」表面分层，移动端通过 `<details data-mobile-tree>` 自动折叠目录树以首屏直达当前目录内容；个人工作台（`/workbench/`）顶部 6 项统计指标为可点击锚点（0 待办采用中性 `.is-zero` 样式），新增「继续阅读 / 最近访问」并叠加 `localStorage` 续读页码徽章，空低频待办收拢为底部紧凑 `.workbench-empty-summary` 条，未解决批注含页码时直达 `#annotation-<id>`；站内通知（`/notifications/`）未读条目强化左缘钴蓝强调线与提亮底面，支持渐进增强的无刷新「标为已读」并实时更新侧栏未读角标；专题合集与阅读清单（`collection_detail.html`）补齐 `.card-thumb-ext` 徽章、快速预览与「上移 / 下移」按钮排序；成果库支持关键词检索与多维排序，页头将 5 项导出收拢为原生 `popover="auto"` + CSS Anchor Positioning 导出菜单，批量引用栏仅在勾选条目后浮现，并收敛为「复制 GB/T 7714（高频默认）+ 更多格式 ▾（`#pub-bulk-more-popover` `popover="auto"` + `anchor-name` / `position-anchor`）+ 取消选择」。
  - **资料详情、PDF 分层工具栏与扁平检查器**：独立返回链接与归档路径面包屑；Hero 区收敛冗余预览入口（唯一「独立窗口打开」置于预览工具栏）；左侧主列采用内容优先布局——在线预览 / 已提取全文工作区下方依次排布**6 格式**书目引用（`BibTeX` / `GB/T 7714` / `APA` / `IEEE` / `RIS` / `CSL-JSON`，无 JS 全展开）、版本批注与双向关联；PDF 阅读器工具栏采用分层收敛结构，主行保留翻页、缩放（`−`/`%`/`+`/`适应宽度`/`适应整页`）、文内查页、「批注当前页」（桌面宽屏 `>= 1200px` 自动展开「对照批注」并预填 `第 N 页` 聚焦正文输入框）与按需出现的「目录」（`pdfDoc.getOutline()` 纯 DOM 抽屉），低频操作（「护眼纸面」/「复制本页链接」/「回到第 1 页」）收拢进 `popover="auto"` + `anchor-name: --pdf-more-anchor` / `position-anchor: --pdf-more-anchor` 弹出菜单，仅在从 `localStorage` 自动恢复至第 `N > 1` 页时展示可一键回首页或关闭的 `[data-pdf-restore-banner]` 提示条；PDF.js 渲染成功后自动隐藏 `[data-pdf-fallback-bar]`（仅失败或无 JS 时展示）；右侧检查器严禁卡片套卡片，外部分享链接采用扁平 `.detail-section` 内 `<details class="detail-shares-details">` 折叠面板（有活跃链接时展示数量徽章，创建或校验报错自动展开）。
  - **上传与编辑表单**：文件选择区以独立虚线投放面置顶（消除 `.form-card` 嵌套边框），将「归档位置」与「项目组/专题合集访问权限」合并为单一卡片，保留 `.acl-badge` 与公开访问二次确认机制。
  - **Agent Skill 与个人设置**：沉淀共享 [`templates/library/partials/pat_panel.html`](templates/library/partials/pat_panel.html) 统一 PAT 创建与状态表（前缀 `white-space: nowrap` 不折行），并在 `/account/`、`/account/agent-skill/` 及 `/manage/users/`（列表行 + 编辑栏）全站 4 处 PAT 吊销入口统一采用 `<dialog id="confirm-action-dialog">` + 无 JS `<details data-confirm-fallback>` 二次确认；Agent Skill 安装渠道按严格 `1 → 2 → 3` 顺序通过 `[data-workspace-tabs]`（`hidden="until-found"` + `beforematch` 保障站内查找与无 JS 线性阅读）组织；个人设置移除密码框误抢 `autofocus`，修复密码帮助列表 `<ul>` 合法包裹并将外观主题切换压缩为单行水平条。
  - **管理、系统状态、回收站与使用手册**：修复 `/manage/users/` 筛选栏 `.ui-select-wrap` 单行布局与中文姓名不折行；系统状态统一 `.acl-badge.is-public`、左对齐失败链接与表格 `overflow-wrap: anywhere` 消除溢出；回收站桌面搜索条保持单行；使用手册维持「单纸面阅读区 + 无边框粘性辅助栏」与无外框柔和提示条（`.guide-callout`）。
  - **登录页、成果库与使用手册精修**：登录页左侧采用与真实产品架构对齐的主题联动矢量微工作台示意图（`login.html` / `auth.css`，覆盖顶部工作台栏、目录树、PDF/PY/ZIP 归档行、代码行号预览槽、SHA-256 指纹与引文区，并完整适配 `forced-colors: active`），登录卡片使用 `--surface-elevated` 与 `--shadow-md, var(--specular-overlay)`；成果库筛选项在宽屏（`>= 75rem`）采用对称 4 列（`1.22fr 0.85fr 1.38fr minmax(10.5rem, 0.95fr)`），中等桌面自动回退为自适应多列并在 `<= 30rem` 移动端收敛为单列，消除按钮折行与 `1280px` 下作者输入框占位符截断；代码预览行号槽采用 CSS Grid + `subgrid` 跨行对齐，确保 1/2/3+ 位数行号分隔线笔直无错位；使用手册右侧目录采用左轨精确对齐的垂直激活指示条（`.guide-toc a:is(:target-current, .target-current)::before`），表格容器 `.table-wrap` 内置双主题适配的 `--scroll-shadow` 纯 CSS 滚动边缘提示阴影。
- **四级高程阶梯、圆角与顶层微动效**：静态内容卡片与面板仍默认扁平，依靠 `1px` 细线边框与克制顶边内高光分层（严禁卡片套卡片）；交互与浮层建立清晰 4 级高程阶梯：`--shadow-xs`（按钮/控件/分段器微抬升）、`--shadow-sm`（粘性栏/卡片悬停微抬升）、`--shadow-md`（下拉菜单、操作气泡、登录卡片）与 `--shadow-float`（顶层 `<dialog>`、命令面板、悬浮批量操作栏与 Toast）。顶层浮层统一采用基于 `@starting-style` 的 `150–160ms` 减速物理曲线（`--ease-out-expo` / `--ease-out-fast`）入场/退场，并在 `@media (prefers-reduced-motion: reduce)` 下实施定向降级（取消位移动画与 shimmer 扫光，保留状态可读性而非粗暴 `0.01ms !important` 清零）。控件圆角 `0.375rem`，面板 `0.5rem–0.75rem`，标签胶囊 `999px`，间距遵循 `4px`（`0.25rem`）基准网格。

## 5. 核心组件与模块化 JavaScript

- **控件尺寸、状态矩阵与加载/空态**：常规按钮 `min-block-size: 2.25rem`（紧凑 `.sm` `1.875rem`），触控设备 `@media (pointer: coarse)` 统一不小于 `2.75rem`（`44×44px`），所有焦点目标符合 WCAG 2.5.8（`>= 24×24px`）；完整覆盖 `default` / `hover` / `focus-visible`（双环钴蓝焦点指示 + `oklab` 柔和聚焦光晕）/ `:active`（在 `prefers-reduced-motion: no-preference` 下提供微按压反馈）/ `disabled` / `[aria-disabled="true"]` / `[aria-busy="true"]` 与输入校验错误态；命令面板异步检索与行内快速预览内置零内联样式的低闪烁骨架态（`.cmd-loading-skeleton` / `.quick-preview-skeleton`），`.processing-pill.processing::before` 提供克制脉冲指示；全站 `.empty-state` 配统一描边图标圆章与明确下一步行动引导。
- **原生 `<select>` 渐进增强**：采用静态与增强双层方案 —— 无 JS 或未增强状态下通过 `@supports (appearance: base-select)` 美化 `::picker(select)` 与 `::picker-icon`；启用 JS 后由 [`ui-controls.js`](library/static/library/js/ui-controls.js) 将 `<select>` 封装进 `.ui-select-wrap`（保留底层 `.ui-select-native`：`opacity: 0; pointer-events: none; tabindex="-1"; aria-hidden="true"`，兼容原生表单提交与 `selectOption`），构建 ARIA `combobox`/`listbox` + `popover="auto"` 顶层浮层，通过 `@supports (position-anchor: --a) and (position-area: block-end)` 与 `position-try-fallbacks`（增量 `CSSStyleSheet.insertRule`/`deleteRule` 配合 `CSSRule` 引用映射跟踪 `--ui-select-<uid>`，支持 `deleteDynamicCssRule` 非 LIFO 安全清理）及 `getBoundingClientRect()` `requestAnimationFrame` 节流定位翻转回退实现零内联 `style` 定位；实例内以 `AbortController`（`const ac = new AbortController()`）统一管理 `boundLabel`、`trigger`、`select`、`select.form`、`popover`、`searchInput` 与 `listbox` 的事件监听（传入 `{ signal: ac.signal }` 并在 `destroy()` 中调用 `ac.abort()` 彻底销毁），`openPopover` 内 `rAF` 聚焦回调附加 `!isOpen || !searchInput?.isConnected` 守卫以消除浮层提前关闭时的焦点窃取竞态；支持 `<optgroup>` 分组、`" / "` 多级目录路径分层、单色勾选 SVG、选项 `>= 8` 项或归档目录选择器自动内嵌搜索（含 `isComposing || keyCode === 229` 与 IME `Escape` 防误关）、`mousemove` 激活态守卫（避免无意义属性抖动与滚动跳动）、完整键盘导航（`↑`/`↓`/`Home`/`End`/`Enter`/`Space`/`Esc`/首字符跳转）、`[data-date-preset-group]` 组级初始化幂等守卫，以及自触发跳过 + `removedNodes` 自动销毁清理（`selectDestroyMap`）的 `MutationObserver` 动态联动（`#search-group` ↔ `#search-folder`、`#rel-target-select`、上传队列行、`[data-checklist-filter]`）。
- **折叠交互（`<details>` 与 `<summary>`）**：统一全站 14 处 `<details>`（含 `details.advanced-filters`、`guide-disclosure`、`toolbar-disclosure` 等）为幽灵胶囊/按钮 + 单色 SVG Chevron/Sliders 掩码图标、`::details-content` 平滑展开过渡（排除 `.toolbar-disclosure`，尊重 `prefers-reduced-motion`）与 `updateAdvancedFilterCount` 动态计数徽章（`更多筛选 · N`）。
- **表单错误与横幅（`.alert` / `ul.errorlist`）**：`.alert` 采用 CSS Grid 与单色语义状态 SVG 掩码（`.alert.error`、`.alert.warning`、`.alert.success`、`.alert.info`），清理 `.alert ul.errorlist` 与 `.alert ul` 默认列表圆点与左缩进；通过 `.field:has(.field-error:not([hidden]))` 与 `.manage-checks:has(.field-error:not([hidden]))` 控制校验红框仅在真实报错时显示。上传队列通过 `renderFieldErrors(fieldErrors)`（单分片与多分片错误路径共用）以 `CSS.escape(fieldName)` 安全查询目标字段容器并渲染服务端错误，当 `fieldName === "confirm_public"` 时自动揭露 `#public-confirm-box`（`publicConfirmBox.hidden = false`）。上传、编辑与批量 BibTeX 导入页使用内嵌 `role="alert"` 的 `.alert.warning` 公开访问确认框（`#public-confirm-box` / `confirm_public`），目录页直接拖拽上传使用符合 Strict CSP 的原生 `<dialog id="drop-public-confirm-dialog">`，在保留文件队列与已填表单状态的同时实现 100% 无 JS 降级与 Strict CSP 兼容；`/account/`、`/account/agent-skill/` 与 `/manage/users/` 使用 `.manage-checks`、`.tag.group-tag`、`.processing-pill.failed` 与 `.checkbox-field` 承载 PAT `allowed_groups` 分组收窄与改密时默认勾选的令牌吊销开关（全套无 JS 可提交且 390px 移动端零溢出）。
- **自定义矢量复选框**：全站 `input[type="checkbox"]` 使用 `appearance: none` + `1px` 描边 + `0.25rem` 圆角 + SVG mask 居中对勾与 `:indeterminate` 半选横线，`.manage-checks > div:has(> label)` 提供多列栅格与移动端 `44×44px` 触控热区。
- **日期输入与文件上传控件**：`input[type="date"]` 统一定制 `--date-calendar-bg` 与深色 `color-scheme`，首页与 `/manage/audit/` 提供基于本地日历的 `[data-date-preset-group]` 快捷时间段（近 7 天 / 近 30 天 / 本年 / 清除）；`detail.html` 与 `publications_import_bib.html` 采用 `.ui-file-picker[data-file-picker]` 自定义拖拽选择框（展示已选文件名与大小、直接子元素 `[data-file-picker-clear]` `z-index: 2` 清除按钮与无 JS 原生回退，并与 `/upload/` 队列 `#upload-drop-zone` / `#id_files` 解耦）。
- **原生弹窗与轻提示**：确认弹窗、目录操作弹窗、命令面板（`Ctrl+K` / `⌘K`）与快捷键速查（`?`）均基于原生 `<dialog closedby="any">`，带 `overscroll-behavior: contain`、安全取消按钮默认聚焦与完整无 JS 路由降级；Toast 提示采用顶层 `popover="manual"` 并支持软删除一键撤销。
- **JS 模块职责**（[`library/static/library/js/`](library/static/library/js)，已移除单体 `workflows.js`，按页面职责拆分为轻量核心与按需模块）：
  - `ui-controls.js`：全站 `<select>` ARIA 组合框与 `popover="auto"` 浮层增强、`AbortController` 生命周期绑定与 `destroy()` 清理、`openPopover` `rAF` 焦点守卫、增量 `CSSStyleSheet` `insertRule`/`deleteRule`（`CSSRule` 引用跟踪 + `deleteDynamicCssRule`）、`rAF` 滚动定位、高级筛选计数徽章、`[data-date-preset-group]` 组守卫日期预设、`[data-file-picker]` 选择器管理、`[data-checklist-filter]` 复选框过滤与 `MutationObserver` 销毁清理（`selectDestroyMap`）。
  - `app-core.js`：全局核心运行时（导出 `window.TeamInfoCore`：`setCssRule` / `deleteCssRule` 增量 CSSOM、`getCsrfToken`、`copyText` 统一剪贴板、`invalidateQuickSearchCache`、`initStatusPolling`、`isTypingTarget`、`isImeEvent`、`announce`、`showToast`、`bindLightDismiss`）—— 负责 IME 保护、主题切换与跨标签同步、侧边栏折叠、移动抽屉、命令面板（含动态 `#cmd-passage-search-opt`）、通知无刷新「标为已读」与角标同步、快捷键速查、Toast 栈、悬浮批量栏底边距补偿、原生 `<dialog>` 触发器与轻关闭回退、密码显隐切换、引用格式标签页、回收站确认弹窗、`#${CSS.escape(...)}` + `rAF` 节流非锚点浮层回退、全局单例 `hashchange` 路由 `[data-workspace-tabs]`，以及带 `document.hidden` 自动暂停的状态轮询。
  - `detail-workspace.js`（按需加载于 `detail.html` 与 `preview.html`）：内联/独立预览标签页切换与全文懒加载、快速编辑元数据精准更新分类/标签并保留项目组与合集结构、`teaminfo:pdf-annotate-request` 宽屏对照批注自动展开与跳转、图片缩放/适应宽度/全屏（通过 `TeamInfoCore.setCssRule` 增量 CSSOM 驱动）、`rAF` 节流的双栏拖拽分隔条、关联资料自动补全与详情分区导航高亮。
  - `publications-bulk.js`（按需加载于 `publications.html`）：成果多选粘性批量引用复制（复用 `TeamInfoCore.copyText`，并在从 `#pub-bulk-more-popover` 复制后自动收起菜单）与排序自动提交。
  - `quick-preview.js`（按需加载于 `home.html`、`directory.html`、`publications.html`、`collection_detail.html`、`workspace_starred.html`、`workspace_recent.html`）：`#quick-preview-dialog` 行内预览弹窗、按需动态 `import()` 离线 `teaminfo-pdf-viewer.mjs` 并严格调用 `cleanup()` 销毁 PDFWorker、`q`/`page` 透传直达命中页、Prev/Next 切换（`[`/`]` 始终切换条目）与 `TeamInfoCore.invalidateQuickSearchCache()` 缓存失效。
  - `workbench.js`（按需加载于 `workbench.html`）：扫描 `localStorage["teaminfo:pdf-pos:m<id>:v<ver>"]` 渐进增强展示 PDF 续读页码徽章（`读至第 N 页 · 继续阅读`）并将入口链接定位至 `?page=N#sec-preview`。
  - `list-actions.js`（按需加载于 `home.html`、`directory.html`、`detail.html`、`workspace_recent.html`）：统一双通道星标同步（同时更新 `[data-star-form]` 与 `[data-star-url]`，零 `document.cookie`）及首页列表 `j`/`k`/`Enter`/`p`/`s` 键盘导航。
  - `table-filter.js`（按需加载于 `/manage/*` 与 `/system/`）：管理表格客户端关键词与下拉即时过滤（兼容服务端检索状态 `serverQuery`）。
  - `search-filters.js`：项目组→目录联动与 `refreshSelect` 同步、移动端筛选折叠同步、列表/卡片视图切换与服务端 `SavedFilter` 预设同步（`isServerSynced === "1"` 时以服务端下发为准，按 `.preset-bar[data-user-id]` 读写 `teaminfo:saved-filters:u<userId>` 隔离缓存且不迁移旧版未分用户键；仅匿名无用户标识场景回退 `teaminfo:saved-filters`）。
  - `directory.js`：目录树展开折叠、`.toolbar-disclosure` 轻关闭、移动资料弹窗及向当前目录直接拖拽上传（整合 `TeamInfoCore.getCsrfToken()` CSRF 回退、Strict-CSP 原生 `<dialog id="drop-public-confirm-dialog">` 公开组二次确认、按单批 `50` 文件 / `200 MB` 顺序分片并延续 `batch_id`，以及零 `innerHTML` 的 `document.createElement("a")` + `textContent` `batch_url` 链接渲染）。
  - `guide.js`：站内使用手册代码块一键复制（支持 Invoker Commands、点击回退、内网 HTTP 剪贴板回退与 `role="status"` 播报）及本页目录滚动同步（原生 `scroll-target-group` + `IntersectionObserver` 回退）。
  - `bibtex.js`、`upload-queue.js`、`upload.js`：多文件/整文件夹上传队列、批量元数据应用、队列行增强下拉刷新（`enhanceAll`/`refreshSelect`）、超阈值串行/并发分片上传、`setUploadingState` 传输期队列控件锁定、`validateBeforeUpload` 统一预检（覆盖提交与重试）、多分片非用户中止标记未发条目为 `"paused"`、仅按实际成功分片/条目累计 `completedBytes`、`renderFieldErrors`（`CSS.escape` 与 `confirm_public` 揭示）、实时速率/ETA/断网恢复、上传前重名/空文件/超限预警、传输中取消（`xhr.abort()`）、失败与暂停条目的单批重试及 BibTeX 解析回填。

## 6. 无障碍、Strict CSP 与自动化门禁

- **Strict CSP 零内联**：模板零内联 `on*=` 事件与 `style="..."` 属性，由 `StrictCSPMiddleware` 下发请求级 nonce，运行时浮层定位与缩放/分栏全部通过 `CSSStyleSheet.insertRule`/`deleteRule`（`CSSRule` 引用映射 + `document.adoptedStyleSheets`，零 `replaceSync` 与零元素 `.style.` 写入）注入，并由单元测试持续回归锁定。
- **渐进增强与无障碍约束**：跳转主内容链接（`#main-content`）、每页唯一 `<h1>` 与唯一 `aria-current="page"`（`<main>` 内面包屑使用 `aria-current="location"`、其余局部激活态使用 `aria-current="true"`）、`[hidden] { display: none !important; }`、`data-js-only` / `data-no-js-only` 渐进增强（无 JS 下完整展示成果字段、全部六种引文格式以及原生 `<select>`/`<details>`/文件与日期控件），所有快捷键均在输入框、组合框/列表框、弹窗及中文 IME 拼写状态下自动让位。
- **自动化浏览器门禁**：使用自托管 `axe-core` v4.14.1（[`tests/e2e/a11y_axe.py`](tests/e2e/a11y_axe.py)），在每次无障碍扫描前统一等待有限时长 CSS 动画与过渡收敛，覆盖核心业务、管理、工作台及使用手册路由在 `1440×900`、`1280×800`、`390×844`、`320×640` 四种视口与浅色/深色/高对比度三种主题下的全量回归，门禁要求 **0 严重/关键无障碍违规、0 水平溢出**。

