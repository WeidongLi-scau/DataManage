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
- **零首屏闪烁（Zero-FOUC）三态主题切换**：[`templates/library/base.html`](templates/library/base.html) 头部内联脚本（带请求级 CSP `nonce`）在首次绘制前同步读取 `localStorage["teaminfo:theme"]`，写入 `data-theme`、更新 `<meta name="color-scheme">`、恢复侧边栏折叠状态并标记 `html.has-js`（同时写入 `teaminfo_has_js=1; SameSite=Lax` 提示详情页按需加载关联候选），彻底消除主题闪烁与布局偏移；[`library/static/library/js/workflows.js`](library/static/library/js/workflows.js) 负责 `[data-theme-set]` 控件交互与跨标签页 `storage` 事件同步。

## 2. 色彩体系

中性克制配色辅以单一主强调色与低饱和语义色，在浅色与深色模式下均严格满足 WCAG 2.2 AA（正文 `>= 4.5:1`，交互控件边框 `>= 3.0:1`）：

- **主强调色（档案钴蓝）**：`#2254d1`（浅色，悬停 `#1a43ad`，配 `#ffffff` 文字）/ `#6c9eff`（深色，悬停 `#89b2ff`，配 `#091326` 文字）。仅用于主提交按钮、当前导航项、活跃标签下划线、键盘焦点环与拖拽投放高亮，严禁用于大面积背景或普通卡片着色（单一强调色原则，单屏占比不超过 10%）。
- **中性表面与字色层级**：
  - 浅色：画布 `#f7f7f8`、侧栏 `#f1f2f4`、卡片面板 `#ffffff`、次级区域 `#f4f5f7`；字色 `#111318` / `#343a46` / `#525968`；结构线 `#e2e5eb` / `#cdd2dc`，控件边框 `#858d9e`、悬停加强边框 `--border-control-hover: #6d7688`（确保 `.button.primary.is-queue-empty:hover` 边框对比度 `>= 3.0:1`）。
  - 深色：画布 `#0d0f12`、侧栏 `#101318`、卡片面板 `#15181e`、次级区域 `#1b1f27`；字色 `#eef0f4` / `#cbd1dc` / `#98a1b3`；结构线 `#252b36` / `#353d4d`，控件边框 `#6c7589`、悬停加强边框 `--border-control-hover: #8690a6`。
  - `base.html` 与 `500.html` 声明 `<meta name="color-scheme" content="light dark">` 与配对 `<meta name="theme-color">`（浅 `#f7f7f8` / 深 `#0d0f12`）。
- **语义状态色（单一语义通道原则：同一失败状态不同时混用琥珀底与红胶囊）**：
  - 就绪 / 正常：`#156235` 于 `#effaf3`（浅）/ `#7ee2a8` 于 `#11241b`（深）
  - 待处理 / 警告 / 冲突：`#824b0b` 于 `#fef9ec`（浅）/ `#f7c96b` 于 `#261e10`（深）
  - 失败 / 危险操作：`#991b1b` 于 `#fef2f2`（浅）/ `#fca5a5` 于 `#2a1416`（深），危险按钮悬停切换高对比深红配白字
  - 检索词高亮（`<mark class="search-hl">`）：`#fef3c7` / `#111318`（浅）；`#453512` / `#fde68a`（深）
- **语义文件类型徽章与记录类型徽章（低饱和微着色）**：在浅/深双色下定义 `--badge-{pdf,doc,xls,ppt,img,code,arc}-{bg,fg,bd}` 三元组令牌，驱动 `.file-badge[data-ext]` 与 `.mobile-ext-badge[data-ext]` 对 `PDF`、`DOC/DOCX/DOCM`、`XLS/XLSX/CSV`、`PPT/PPTX`、`IMG/PNG/JPG/WEBP/EPS`、`MD/M/BIB/代码`、`ZIP/压缩包` 7 组扩展名及 `.record-type-label.{publication,patent,project,thesis,code_data,teaching}` 科研档案记录类型进行克制微着色；管理后台 `/manage/groups/` 与 `/manage/users/` 使用 `.acl-badge.is-public` / `.acl-badge.is-private` / `.acl-badge.is-manager`（并在 `@media (forced-colors: active)` 下保留 `CanvasText` 边框）清晰区分公开、受限私有与项目负责人角色边界，并在用户编辑面板通过 `.manage-access-summary` 展示生效权限与负责分组提示。
- **系统高对比度与原生细节**：统一设置 `::selection`、`caret-color`、`accent-color`、`scrollbar-color`（保持 `scrollbar-width: auto`）；`@media (forced-colors: active)` 下为按钮、卡片、分段切换器、胶囊、筛选折叠框、快捷键表、`.error-code-badge`、`.date-preset-chip[aria-pressed="true"]`、自定义矢量复选框（`Highlight`/`HighlightText` 配 `forced-color-adjust: none` SVG 掩码）、`.ui-select-option` 四态轮廓与禁用抑制、`<dialog>` 以及 `@layer utilities` 末尾的 `.preview-stage:focus-visible, .dialog-body:focus-visible`（`outline: 2px solid Highlight; outline-offset: -2px`）保留显式高对比轮廓。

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
  - 左侧导航拆分为三层结构：**工作区**（资料检索、我的星标、最近动态、项目资料、已发表成果、上传资料）、**协作与工具**（专题合集、Agent 与 Skill、使用手册；命令面板含个人设置）与**系统治理**（回收站、系统状态、系统管理；仅向具备相应权限的管理员或分组负责人展示），底部挂载三态主题切换与账号/退出入口；页脚、快捷键弹窗及上传/成果/管理页面均提供轻量的上下文使用手册入口。
- **典型页面布局**：
  - **首页检索**：统一 6 列筛选器高度、字重与间距并精简常驻提示干扰（辅助说明收拢为 `.visually-hidden` 并通过 `aria-describedby` 关联）；记录类型下拉支持全部 7 类科研档案（通过 `data-searchable="false"` 保持紧凑无冗余搜索框），「更多筛选」支持按专题合集与跨类型有效年份（`?year=`）筛选；移动端（`<= 48rem`）次要筛选条件折叠在 `<details class="search-filters-disclosure" data-mobile-filters>` 内（保留活跃筛选标签与预设栏），确保首屏即展示检索结果列表，桌面端与无 JS 模式保持展开。已存筛选栏（`[data-saved-presets]`）保持可见并在无预设时展示引导文案，保存触发器按 `current_filter_query` 门控（支持保存零结果守候筛选）并统一 JS/无 JS 内联命名折叠区（`<details class="save-filter-disclosure">` 预填建议名称并自动聚焦全选，按钮文案统一为「重命名」）。结果列表结合 `.file-badge[data-ext]` 低饱和语义微着色、记录类型徽章、目录路径面包屑（`.archive-path`）与标签胶囊，并在悬停/聚焦态提供 `.card-actions` 快捷操作区（预览按钮、非嵌套表单 JS `[data-star-url]` + 无 JS HTML5 `formaction` 星标按钮——由 `library/views/search.py` 单次批量查询当前页 `starred_ids` 驱动，以及弱化后的「查看」详情链接）。
  - **项目目录与成果库**：`directory.css` 通过容器查询（`@container directory-layout-shell` 与 `directory-main`）自适应分栏与窄列工具栏，配合目录树选中态（`aria-current="page"`）、层级引导线对齐、`.toolbar-disclosure` 折叠菜单与 `directory.js` 轻关闭交互，使用单色 SVG 图标与右侧拖拽上传列表区；文件行通过 `.directory-file-actions` 集成在线预览、双模式星标与下载（390px 移动端网格零溢出），成果库列表行在「详情」与「下载」间直接提供可预览「预览」入口，上传与编辑页使用 `.acl-badge` 清晰标示「公开 / 受限私有」分组属性。
  - **资料详情与工作台**：桌面端双栏预览（`原始预览 / 已提取全文` 标签，含零解压 `.zip` Central Directory 目录树预览卡片 `.zip-preview-summary` / `.zip-preview-table` 与 `.m`/`.bib` 代码阅读）+ 支持鼠标与键盘左右方向键拖拽的分隔条（`[data-detail-resizer]`）+ 右侧元数据（含 `.extra-metadata-details` 结构化扩展属性 `<dl>` 卡片及冷存储路径/SHA-256 等宽一键复制）、扁平版本时间线、版本批注与 10 类双向关联栏（JS 模式按需加载关联候选、无 JS 模式保留精简下拉）；`.preview-stage` 设置 `tabindex="0" role="region"` 与 `overflow: auto; scrollbar-width: auto` 保障放大后键盘可滚动无障碍，`.image-preview img` 采用 `transform-origin: top left` 防止窄视口缩放左缘裁切；最近动态页（`workspace_recent.html`）在三段列表行均通过 `.workflow-item-actions` 嵌入即时/同步双通星标按钮。
  - **上传与编辑表单**：[`templates/library/partials/extra_metadata_fields.html`](templates/library/partials/extra_metadata_fields.html) 承接各记录类型专属扩展属性及通用冷存储/来源备注；启用 JS 时由 `bibtex.js` 随 `#id_record_type` 联动显示当前类型分区并同步刷新增强 `<select>`，无 JS 下全部基于语义化 `<details class="extra-metadata-disclosure">` 完整可填提交。
  - **站内使用手册门户（`/guide/`）**：采用「单纸面阅读区 + 无边框粘性辅助栏」布局以避免与全局侧栏形成三层边框挤压；总览页提供内置全册搜索栏（无 JS 服务端直达）与 6 章路线图卡片栅格；章节页展示适用对象、预计阅读时长与任务直达操作按钮，正文控制 `68ch` 舒适中文行宽（`text-wrap: pretty`）与平衡标题（`text-wrap: balance`），支持小节锚点深链、全边框浅底语义提示框（`.guide-callout`）、带语言栏与一键复制（Invoker Commands + 点击回退）的代码块以及原生 CSS `scroll-target-group` + `IntersectionObserver` 滚动同步目录（[`guide.css`](library/static/library/css/guide.css)、[`guide.js`](library/static/library/js/guide.js)）。
  - **认证、管理、审计与错误页**：登录与改密页优化居中比例、品牌抬头层次及 `[data-password-toggle]` 预渲染单色眼睛 SVG 切换；`.table-wrap` 使用 `@container (inline-size < 36rem)` 转为堆叠卡片，`manage.css`（`@container manage-columns-shell`）基于容器宽度自适应栏数，`/manage/users/` 支持 `?role=`/`?status=` 服务端筛选，`/manage/groups/` 成员与负责人复选框区支持本地搜索（`.checklist-filter-bar` + `aria-live="polite"` 匹配计数）；`403/404/500.html` 统一 `.error-state-panel` 与 `.error-code-badge`（`500.html` 维持请求级 `nonce` 与零 `/static/` 依赖），网关 Nginx `@rate_limited` 亦使用同套 `.error-state-panel` 与 Strict CSP 输出中文 UTF-8 `429` 提示页。
- **层次与圆角**：静态卡片与面板默认扁平，依靠 `1px` 细线边框区分层次；仅在浮动弹窗、命令面板、悬浮批量操作栏与 Toast 层使用 `--shadow-float`。控件圆角 `0.375rem`，面板 `0.5rem–0.75rem`，标签胶囊 `999px`，间距遵循 `4px`（`0.25rem`）基准网格。

## 5. 核心组件与模块化 JavaScript

- **控件尺寸与反馈**：常规按钮 `min-block-size: 2.25rem`（紧凑 `.sm` `1.875rem`），触控设备 `@media (pointer: coarse)` 统一不小于 `2.75rem`（`44×44px`），所有焦点目标符合 WCAG 2.5.8（`>= 24×24px`）；`:focus-visible` 提供双环钴蓝焦点指示。
- **原生 `<select>` 渐进增强**：采用静态与增强双层方案 —— 无 JS 或未增强状态下通过 `@supports (appearance: base-select)` 美化 `::picker(select)` 与 `::picker-icon`；启用 JS 后由 [`ui-controls.js`](library/static/library/js/ui-controls.js) 将 `<select>` 封装进 `.ui-select-wrap`（保留底层 `.ui-select-native`：`opacity: 0; pointer-events: none; tabindex="-1"; aria-hidden="true"`，兼容原生表单提交与 `selectOption`），构建 ARIA `combobox`/`listbox` + `popover="auto"` 顶层浮层，通过 `@supports (position-anchor: --a) and (position-area: block-end)` 与 `position-try-fallbacks`（模块级 `CSSStyleSheet` / `document.adoptedStyleSheets` 注入 `--ui-select-<uid>`）及 `getBoundingClientRect()` 视口碰撞翻转回退实现零内联 `style` 定位；支持 `<optgroup>` 分组、`" / "` 多级目录路径分层、单色勾选 SVG、选项 `>= 8` 项或 8 个归档目录选择器自动内嵌搜索（含 `isComposing || keyCode === 229` 与 IME `Escape` 防误关）、完整键盘导航（`↑`/`↓`/`Home`/`End`/`Enter`/`Space`/`Esc`/首字符跳转）与 `MutationObserver` 动态联动（`#search-group` ↔ `#search-folder`、`#rel-target-select`、上传队列行）。
- **折叠交互（`<details>/<summary>`）**：统一全站 14 处 `<details>`（含 `details.advanced-filters`、`guide-disclosure`、`toolbar-disclosure` 等）为幽灵胶囊/按钮 + 单色 SVG Chevron/Sliders 掩码图标、`::details-content` 平滑展开过渡（排除 `.toolbar-disclosure`，尊重 `prefers-reduced-motion`）与 `updateAdvancedFilterCount` 动态计数徽章（`更多筛选 · N`）。
- **表单错误与横幅（`.alert` / `ul.errorlist`）**：`.alert` 采用 CSS Grid 与单色语义状态 SVG 掩码（`.alert.error/warning/success/info`），清理 `.alert ul.errorlist` 与 `.alert ul` 默认列表圆点与左缩进；通过 `.field:has(.field-error:not([hidden]))` 与 `.manage-checks:has(.field-error:not([hidden]))` 控制校验红框仅在真实报错时显示。上传、编辑与批量 BibTeX 导入页使用内嵌 `role="alert"` 的 `.alert.warning` 公开访问确认框（`#public-confirm-box` / `confirm_public`），在保留文件队列与已填表单状态的同时实现 100% 无 JS 降级与 Strict CSP 兼容；`/account/`、`/account/agent-skill/` 与 `/manage/users/` 使用 `.manage-checks`、`.tag.group-tag`、`.processing-pill.failed` 与 `.checkbox-field` 承载 PAT `allowed_groups` 分组收窄与改密时默认勾选的令牌吊销开关（全套无 JS 可提交且 390px 移动端零溢出）。
- **自定义矢量复选框**：全站 `input[type="checkbox"]` 使用 `appearance: none` + `1px` 描边 + `0.25rem` 圆角 + SVG mask 居中对勾与 `:indeterminate` 半选横线，`.manage-checks > div:has(> label)` 提供多列栅格与移动端 `44×44px` 触控热区。
- **日期输入与文件上传控件**：`input[type="date"]` 统一定制 `--date-calendar-bg` 与深色 `color-scheme`，首页与 `/manage/audit/` 提供基于本地日历的 `[data-date-preset-group]` 快捷时间段（近 7 天 / 近 30 天 / 本年 / 清除）；`detail.html` 与 `publications_import_bib.html` 采用 `.ui-file-picker[data-file-picker]` 自定义拖拽选择框（展示已选文件名与大小、直接子元素 `[data-file-picker-clear]` `z-index: 2` 清除按钮与无 JS 原生回退，并与 `/upload/` 队列 `#upload-drop-zone` / `#id_files` 解耦）。
- **原生弹窗与轻提示**：确认弹窗、目录操作弹窗、命令面板（`Ctrl+K` / `⌘K`）与快捷键速查（`?`）均基于原生 `<dialog closedby="any">`，带 `overscroll-behavior: contain`、安全取消按钮默认聚焦与完整无 JS 路由降级；Toast 提示采用顶层 `popover="manual"` 并支持软删除一键撤销。
- **JS 模块职责**（[`library/static/library/js/`](library/static/library/js)）：
  - `ui-controls.js`：全站 `<select>` ARIA 组合框与 `popover="auto"` 浮层增强、`CSSStyleSheet`/`adoptedStyleSheets` 定位、高级筛选计数徽章、`[data-date-preset-group]` 日期预设、`[data-file-picker]` 选择器管理以及 `[data-checklist-filter]` 复选框列表本地搜索过滤。
  - `workflows.js`：全局运行时 —— IME 组合输入保护（`isComposing || keyCode === 229`）与 `isTypingTarget` 组合框守卫、主题切换与跨标签同步、侧边栏折叠、移动抽屉、`/` 聚焦、命令面板、`?` 帮助、`Esc` 关闭、弹窗轻关闭回退、Toast 栈、悬浮批量栏底边距补偿、三格式引文复制（含纯 HTTP 内网回退）、管理表格即时过滤、详情预览缩放/全屏/分隔条、预渲染单色眼睛 SVG 密码显隐、`[data-star-url]` 非嵌套表单快捷星标、成果批量复制与关联资料自动补全（同步调用 `TeamInfoUIControls.refreshSelect`）。
  - `search-filters.js`：项目组→目录联动与 `refreshSelect` 同步、移动端筛选折叠同步、列表/卡片视图切换与服务端 `SavedFilter` 预设同步（含本地离线回退）。
  - `directory.js`：目录树展开折叠、`.toolbar-disclosure` 轻关闭、向当前目录直接拖拽上传及移动资料弹窗。
  - `guide.js`：站内使用手册代码块一键复制（支持 Invoker Commands、点击回退、内网 HTTP 剪贴板回退与 `role="status"` 播报）及本页目录滚动同步（原生 `scroll-target-group` + `IntersectionObserver` 回退）。
  - `bibtex.js`、`upload-queue.js`、`upload.js`：多文件/整文件夹上传队列、批量元数据应用、队列行增强下拉刷新（`enhanceAll`/`refreshSelect`）、超阈值串行分片上传、实时速率/ETA/断网恢复、上传前重名/空文件/超限预警、传输中取消（`xhr.abort()`）、失败单条重试及 BibTeX 解析回填。

## 6. 无障碍、Strict CSP 与自动化门禁

- **Strict CSP 零内联**：模板零内联 `on*=` 事件与 `style="..."` 属性，由 `StrictCSPMiddleware` 下发请求级 nonce，运行时浮层定位全部写入模块级 `CSSStyleSheet` + `document.adoptedStyleSheets`（零元素 `.style.` 写入），并由单元测试持续回归锁定。
- **渐进增强与无障碍约束**：跳转主内容链接（`#main-content`）、每页唯一 `<h1>` 与唯一 `aria-current="page"`、`[hidden] { display: none !important; }`、`data-js-only` / `data-no-js-only` 渐进增强（无 JS 下完整展示成果字段、全部三种引文格式以及原生 `<select>`/`<details>`/文件与日期控件），所有快捷键均在输入框、组合框/列表框、弹窗及中文 IME 拼写状态下自动让位。
- **自动化浏览器门禁**：使用自托管 `axe-core` v4.14.1（[`tests/e2e/a11y_axe.py`](tests/e2e/a11y_axe.py)），在每次无障碍扫描前统一等待有限时长 CSS 动画与过渡收敛，覆盖核心业务、管理、工作台及使用手册路由在 `1440×900`、`1280×800`、`390×844`、`320×640` 四种视口与浅色/深色/高对比度三种主题下的全量回归，门禁要求 **0 严重/关键无障碍违规、0 水平溢出**。

