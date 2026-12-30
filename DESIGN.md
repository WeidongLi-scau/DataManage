---
name: TeamInfo Research Workspace
description: Neutral Paper & Ink and Deep Graphite knowledge base for research groups — crisp 1px surfaces, restrained cobalt-indigo accent, zero CDN dependencies.
colors:
  cobalt-primary: "#2254d1"
  cobalt-primary-hover: "#1a43ad"
  cobalt-ink: "#1d44ab"
  cobalt-dark: "#6c9eff"
  paper-canvas: "#f7f7f8"
  paper-rail: "#f0f1f4"
  paper-surface: "#ffffff"
  paper-elevated: "#ffffff"
  paper-hover: "#f5f6f8"
  paper-subtle: "#f4f5f7"
  paper-strong: "#e9ecf0"
  paper-accent-tint: "#eef2ff"
  ink-primary: "#111318"
  ink-secondary: "#343a46"
  ink-muted: "#525968"
  ink-placeholder: "#596070"
  hairline-border: "#e5e8ee"
  hairline-subtle: "#eef0f4"
  hairline-strong: "#cdd2dc"
  accent-border-subtle: "#c5d4f5"
  control-border: "#858d9e"
  graphite-canvas: "#0d0f12"
  graphite-rail: "#090b0e"
  graphite-surface: "#14171d"
  graphite-elevated: "#1b2028"
  graphite-hover: "#1c212b"
  graphite-subtle: "#181c24"
  graphite-text: "#eef0f4"
  graphite-border: "#232833"
  graphite-border-subtle: "#1b2029"
  graphite-hairline-strong: "#353d4d"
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
  metric:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"Segoe UI\", \"PingFang SC\", \"Noto Sans SC\", \"Microsoft YaHei\", sans-serif"
    fontSize: "1.5rem"
    fontWeight: 600
    lineHeight: "2rem"
  headline:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"Segoe UI\", \"PingFang SC\", \"Noto Sans SC\", \"Microsoft YaHei\", sans-serif"
    fontSize: "1.25rem"
    fontWeight: 600
    lineHeight: "1.75rem"
  section:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"Segoe UI\", \"PingFang SC\", \"Noto Sans SC\", \"Microsoft YaHei\", sans-serif"
    fontSize: "1rem"
    fontWeight: 600
    lineHeight: "1.5rem"
  body:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"Segoe UI\", \"PingFang SC\", \"Noto Sans SC\", \"Microsoft YaHei\", sans-serif"
    fontSize: "0.875rem"
    fontWeight: 400
    lineHeight: "1.375rem"
  compact:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"Segoe UI\", \"PingFang SC\", \"Noto Sans SC\", \"Microsoft YaHei\", sans-serif"
    fontSize: "0.8125rem"
    fontWeight: 400
    lineHeight: "1.25rem"
  label:
    fontFamily: "-apple-system, BlinkMacSystemFont, \"Segoe UI\", \"PingFang SC\", \"Noto Sans SC\", \"Microsoft YaHei\", sans-serif"
    fontSize: "0.75rem"
    fontWeight: 400
    lineHeight: "1.125rem"
  mono:
    fontFamily: "ui-monospace, \"SFMono-Regular\", Menlo, Consolas, \"Liberation Mono\", monospace"
    fontSize: "0.75rem"
    fontWeight: 400
    lineHeight: "1.125rem"
fontWeights:
  regular: 400
  medium: 500
  strong: 600
controls:
  sm: "1.75rem"
  md: "2rem"
  lg: "2.25rem"
  touchMin: "2.75rem"
rounded:
  xs: "0.25rem"
  sm: "0.375rem"
  md: "0.5rem"
  lg: "0.75rem"
  pill: "999px"
spacing:
  space-0_5: "0.125rem"
  space-1: "0.25rem"
  space-1_5: "0.375rem"
  space-2: "0.5rem"
  space-3: "0.75rem"
  space-4: "1rem"
  space-5: "1.25rem"
  space-6: "1.5rem"
  space-8: "2rem"
  space-12: "3rem"
motion:
  dur-1: "100ms"
  dur-2: "150ms"
  dur-3: "200ms"
  dur-4: "300ms"
  ease-out: "cubic-bezier(0.16, 1, 0.3, 1)"
  ease-in: "cubic-bezier(0.4, 0, 1, 1)"
  ease-standard: "cubic-bezier(0.2, 0, 0, 1)"
zIndex:
  base: 0
  raised: 10
  rail: 20
  sticky: 30
  dropdown: 40
  overlay: 90
  toast: 120
components:
  button-primary:
    backgroundColor: "{colors.cobalt-primary}"
    textColor: "{colors.paper-surface}"
    rounded: "{rounded.sm}"
    padding: "0.25rem 0.75rem"
  button-primary-hover:
    backgroundColor: "{colors.cobalt-primary-hover}"
    textColor: "{colors.paper-surface}"
  button-secondary:
    backgroundColor: "{colors.paper-surface}"
    textColor: "{colors.ink-primary}"
    rounded: "{rounded.sm}"
    padding: "0.25rem 0.75rem"
  button-ghost:
    backgroundColor: "transparent"
    textColor: "{colors.ink-secondary}"
    rounded: "{rounded.sm}"
    padding: "0.25rem 0.75rem"
  button-danger:
    backgroundColor: "{colors.status-bad-bg}"
    textColor: "{colors.status-bad-ink}"
    rounded: "{rounded.sm}"
    padding: "0.25rem 0.75rem"
  icon-button:
    backgroundColor: "transparent"
    textColor: "{colors.ink-muted}"
    rounded: "{rounded.sm}"
    padding: "0"
  input-field:
    backgroundColor: "{colors.paper-surface}"
    textColor: "{colors.ink-primary}"
    rounded: "{rounded.sm}"
    padding: "0.25rem 0.75rem"
  filter-chip:
    backgroundColor: "{colors.paper-subtle}"
    textColor: "{colors.ink-secondary}"
    rounded: "{rounded.pill}"
    padding: "0.125rem 0.5rem"
  material-row:
    backgroundColor: "{colors.paper-surface}"
    textColor: "{colors.ink-primary}"
    rounded: "{rounded.md}"
    padding: "0.375rem 0.75rem"
  workspace-card:
    backgroundColor: "{colors.paper-surface}"
    textColor: "{colors.ink-primary}"
    rounded: "{rounded.md}"
    padding: "1rem 1.25rem"
---

# 设计系统与前端规范：TeamInfo 科研工作区

<!-- impeccable:design-map -->
Name: TeamInfo Research Workspace
Colors: primary: cobalt-primary #2254d1; neutral: paper-canvas #f7f7f8; semantic: status-ok-ink #156235; neutral: graphite-canvas #0d0f12; semantic: status-warn-ink #824b0b (+1 more in the sidecar)
Fonts: -apple-system (display, headline, title, body, label); ui-monospace (mono)
Spacing: xs 0.25rem, sm 0.5rem, md 0.75rem, lg 1rem, xl 1.5rem
Radius: xs 0.25rem, sm 0.375rem, md 0.5rem, lg 0.75rem, pill 999px
Map: .impeccable/design.json
Map: templates/library/base.html
Map: library/static/library/js/app-core.js
Map: library/static/library/css/app.css
Map: library/static/library/css/app-overlays.css
Map: library/static/library/css/app-widgets.css
Map: library/static/library/css/search.css
Map: library/static/library/css/detail.css
Map: library/static/library/css/directory.css
Map: library/static/library/css/publications.css
Map: library/static/library/css/stats.css
Map: library/static/library/css/workbench.css
Map: library/static/library/css/upload.css
Map: library/static/library/css/manage.css
Map: library/static/library/css/guide.css
Map: library/static/library/css/auth.css
Map: library/static/library/css/account.css
Map: library/static/library/icons/sprite.svg
Full: .impeccable/design-full.md (read a section when you need its detail)

## 关键架构约定速览

- **设计 Token 与静态单测强制约束**：全站 CSS（除 `pygments.css` 外）严格收敛为 3 档字重（`--fw-regular: 400` / `--fw-medium: 500` / `--fw-strong: 600`）、6 档字号与固定行高（`--fs-12/lh-12` 至 `--fs-24/lh-24`）、10 档间距（`--space-0_5` 至 `--space-12`）、3 档控件高度（`--control-sm: 28px` / `md: 32px` / `lg: 36px`，触控 `>= 44px`）、5 档圆角（`--radius-xs/sm/md/lg/pill`）、4 档动效时长（`--dur-1..4`）与 7 档 z-index（`--z-base..toast`），由 [`test_css_tokens.py`](library/tests/test_css_tokens.py) 强制校验。全站图标收敛至同源 SVG Sprite [`sprite.svg`](library/static/library/icons/sprite.svg)（描边 1.5，UI 16px、侧栏导航 20px）。
- **收敛组件约定**：按钮收敛为 `.button` + `{primary | secondary | ghost | danger}` × `{sm | md}` 与 `.icon-button`（每视图至多 1 个 `primary`）；徽章收敛为 `.badge-status` / `.badge-neutral` / `.chip-filter`（“受限私有”使用中性色加锁图标）；所有资料列表复用 [`material_row.html`](templates/library/partials/material_row.html)（默认 56px / 紧凑 44px，支持个人密度偏好与无 JS 服务端 Cookie 持久化），页头复用 [`page_header.html`](templates/library/partials/page_header.html)（固定距顶 24px）。
- **样式分层与模板拆包**：[`base.html`](templates/library/base.html) 按 `@layer` 级联顺序依次加载核心样式 [`app.css`](library/static/library/css/app.css)、浮层样式 [`app-overlays.css`](library/static/library/css/app-overlays.css) 与组件样式 [`app-widgets.css`](library/static/library/css/app-widgets.css)（兼容 `ManifestStaticFilesStorage`）；科研统计看板使用 [`stats.css`](library/static/library/css/stats.css) 渲染非缩放 12px 标签与自适应高度的原生 `<svg role="group">` 图表（零外部图表库）。资料详情页 [`detail.html`](templates/library/detail.html) 拆分为 6 个语义局部模板（`templates/library/partials/detail_{preview_workspace,notes_export_action,bibliography,versions_diff,annotations_relations,inspector_sidebar}.html`），采用通栏标题、单行 40px PDF 工具栏与右侧可折叠检查器（引用 / 元数据 / 生命周期 / 版本）。
- **光学与阅读表面令牌**：全局 `:root` 在 [`app.css`](library/static/library/css/app.css) 定义 `--pdf-paper-bg: #ffffff` 与 `--media-backdrop: #0b0d10`，页面 CSS（如 [`detail.css`](library/static/library/css/detail.css)）严禁硬编码 `#fff` / `#000`。PDF 阅读器（[`teaminfo-pdf-viewer.mjs`](library/static/library/vendor/pdfjs/teaminfo-pdf-viewer.mjs)）支持 Strict-CSP 独立叠加 `<canvas>` 命中高亮、可复制当前页文本摘录抽屉、90° 顺/逆时针旋转、带视口虚拟化的连续垂直滚动模式、缩略图侧栏、当前页批注数量徽章、跨设备续读进度同步，以及纯 CSS 类 `.is-eyecare-paper` 护眼纸面切换（`@media (forced-colors: active)` 下强制重置为 `filter: none; background: Canvas; border-color: CanvasText;`）。
- **跨浏览器 Popover / Anchor Positioning 与移动端抽屉无障碍**：严禁 `.detail-card` 嵌套 `.detail-card`（如详情页外部分享收拢为 `.detail-section` + `<details class="detail-shares-details">`）。全局唯一菜单使用 `@supports ((position-area: block-end) and (position-anchor: --a))`，同一列表多实例作用域菜单使用 `@supports ((position-area: block-end) and (position-anchor: --a) and (anchor-scope: --a))`，并在缺失支持时由 [`app-core.js`](library/static/library/js/app-core.js) 与 [`teaminfo-pdf-viewer.mjs`](library/static/library/vendor/pdfjs/teaminfo-pdf-viewer.mjs) 统一执行无内联 `style` 的定位回退与无 Popover API 回退（`ui-controls.js` 对挂入 `document.body` 的回退浮层排除 `popover.contains(event.target)` 点击误闭）。移动端导航抽屉展开时，为 `#workspace-nav-panel` 设置 `aria-modal="true"` 并对 `.workspace-content-col` 设置 `inert`。
- **严格 `aria-current` 语义分层**：全页严格保持**唯一 1 个 `aria-current="page"`**（仅作用于左侧壳层 `<nav class="main-nav">` 或 `<nav class="sidebar-account-nav">` 当前路由）；`<main>` 内面包屑使用 `aria-current="location"`，筛选标签页、视图切换器、目录树节点、版本标签与目录大纲激活项使用 `aria-current="true"`。
- **返回定位与键盘操作**。文件清单和责任明细的行锚点使用 `tabindex="-1"`，将焦点带回可见行。行已移出时定位到相邻行，空列表省略锚点。移动冲突在变化项旁标注「请核对」，使用独立复选框确认。窄屏的项目路径链接和资料详情快捷设置摘要使用现有 32px 控件高度，触控环境下使用 44px 目标尺寸。滚动到资料管理操作时避开顶部固定栏。
- **跨页整理**。翻页按钮和移动按钮共用清单表单，当前页全选、跨页已选数量和整批上限分别说明。无脚本时仍可逐项选择和翻页。确认页列出整批文件，已在目标的文件不计入实际移动数。
- **任务和成员核对**。补交页把查找、逐行关联和完成任务拆为独立表单。以版本编号和原文件名区分同名附件。窄屏计划导航为固定顶栏留出滚动余量，标签最小高度使用 `--space-12`。成员管理按三类显示本组可见待办，确认弹窗和无脚本确认区均显示账号和加载时的数量。长账号、文件名与反馈消息允许折行。
- **名单外明细**。责任人与关键词共用一个搜索表单。原生选择框在窄屏可换行，行内保留账号和任务编号。返回定位限制在选定人员的当前结果中，清空时提供明确的全组入口。

## 科研档案与窄屏操作

- 侧栏按找资料、处理任务、项目协作与工具、系统治理分组。无脚本窄屏通过页内锚点展开同一份导航并返回正文。启用脚本后由抽屉控制焦点和背景交互。一个页面只用一个 `aria-current="page"`，内部活动视图用 `true`，路径用 `location`。
- 检索优先显示搜索框、当前条件、总数及结果。默认资料行高 56 px，紧凑模式 44 px，长标题和摘要可增高。返回时把焦点放到标题，锚点为固定顶栏留出空间。快捷面板与标签联想在输入法合成结束后发起查询，忽略已取消的响应。
- 工作台先给本人可执行的事项，管理摘要与继续阅读独立呈现。概览、分类分页和完整审阅队列分别说明范围，批量操作注明当前实际对象数。目录先给出路径与内容，模板配置放在原生折叠区。

- 资料详情的科研档案入口放在章节导航，保持 PDF 首屏空间。档案用同一导航和页内锚点区分交付、复审、实验、组会。进度与结论始终有文本说明，原句与出处成对呈现。
- 检索、目录和成果共用原生 details。宽屏显示控件，窄屏按需展开。禁用脚本时仍能用键盘操作。权限、缺交、锁定、当前筛选与返回路径保持可见。
- 工作台概览显示实际总量。空类别可在摘要中核对。分页携带队列名和锚点，未设期限排在有日期的任务后面。
- 使用 `scripts/ui_snapshots.py --busy --member` 检查普通成员有二十项待审的状态。复验 320、390、1280、1440 宽度，记录首项位置、完整行数和页面横向溢出。强制颜色与无脚本路径另用浏览器测试。
