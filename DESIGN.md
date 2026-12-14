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
Map: library/static/library/css/publications.css
Map: library/static/library/css/stats.css
Map: library/static/library/css/workbench.css
Map: library/static/library/css/auth.css
Map: library/static/library/css/account.css
Full: .impeccable/design-full.md (read a section when you need its detail)

## 关键架构约定速览

- **样式分层与模板拆包**：[`base.html`](templates/library/base.html) 按 `@layer` 级联顺序依次加载核心样式 [`app.css`](library/static/library/css/app.css)、浮层样式 [`app-overlays.css`](library/static/library/css/app-overlays.css) 与组件样式 [`app-widgets.css`](library/static/library/css/app-widgets.css)（兼容 `ManifestStaticFilesStorage`）；科研统计看板使用 [`stats.css`](library/static/library/css/stats.css) 渲染服务端原生语义 `<svg role="img">` 图表（零外部图表库）。资料详情页 [`detail.html`](templates/library/detail.html) 拆分为 6 个语义局部模板（`templates/library/partials/detail_{preview_workspace,notes_export_action,bibliography,versions_diff,annotations_relations,inspector_sidebar}.html`）。
- **光学与阅读表面令牌**：全局 `:root` 在 [`app.css`](library/static/library/css/app.css) 定义 `--pdf-paper-bg: #ffffff` 与 `--media-backdrop: #0b0d10`，页面 CSS（如 [`detail.css`](library/static/library/css/detail.css)）严禁硬编码 `#fff` / `#000`。PDF 阅读器（[`teaminfo-pdf-viewer.mjs`](library/static/library/vendor/pdfjs/teaminfo-pdf-viewer.mjs)）支持 Strict-CSP 独立叠加 `<canvas>` 命中高亮、可复制当前页文本摘录抽屉、90° 顺/逆时针旋转、带视口虚拟化的连续垂直滚动模式、缩略图侧栏、当前页批注数量徽章、跨设备续读进度同步，以及纯 CSS 类 `.is-eyecare-paper` 护眼纸面切换（`@media (forced-colors: active)` 下强制重置为 `filter: none; background: Canvas; border-color: CanvasText;`）。
- **跨浏览器 Popover / Anchor Positioning 与移动端抽屉无障碍**：严禁 `.detail-card` 嵌套 `.detail-card`（如详情页外部分享收拢为 `.detail-section` + `<details class="detail-shares-details">`）。全局唯一菜单使用 `@supports ((position-area: block-end) and (position-anchor: --a))`，同一列表多实例作用域菜单使用 `@supports ((position-area: block-end) and (position-anchor: --a) and (anchor-scope: --a))`，并在缺失支持时由 [`app-core.js`](library/static/library/js/app-core.js) 与 [`teaminfo-pdf-viewer.mjs`](library/static/library/vendor/pdfjs/teaminfo-pdf-viewer.mjs) 统一执行无内联 `style` 的定位回退与无 Popover API 回退（`ui-controls.js` 对挂入 `document.body` 的回退浮层排除 `popover.contains(event.target)` 点击误闭）。移动端导航抽屉展开时，为 `#workspace-nav-panel` 设置 `aria-modal="true"` 并对 `.workspace-content-col` 设置 `inert`。
- **严格 `aria-current` 语义分层**：全页严格保持**唯一 1 个 `aria-current="page"`**（仅作用于左侧壳层 `<nav class="main-nav">` 或 `<nav class="sidebar-account-nav">` 当前路由）；`<main>` 内面包屑使用 `aria-current="location"`，筛选标签页、视图切换器、目录树节点、版本标签与目录大纲激活项使用 `aria-current="true"`。
