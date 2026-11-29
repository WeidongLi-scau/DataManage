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

# Design System: TeamInfo Research Workspace

## Overview

**Creative North Star: "The Archival Instrument"**

TeamInfo is a high-density, server-rendered research-group knowledge base modeled after precision productivity tools (Linear, GitHub, Notion, Stripe, Zotero). Every surface recedes so technical papers, datasets, directory trees, and bibliographic metadata lead from the first pixel. Light mode adopts cool archival paper with crisp carbon ink; dark mode adopts deep graphite with elevated slate panels and zero neon haze.

Confirmed visual rejections: no mint-green SaaS canvases, no oversized marketing hero headers, no nested card-in-card shells, no rainbow pill clutter, and no permanently occupying bulk toolbars when nothing is selected.

**Key Characteristics:**
- Neutral paper-and-ink light mode paired with deep-graphite dark mode, switchable across Light / Dark / System without first-paint flash (zero FOUC).
- Strict 1px hairline borders defining hierarchy instead of diffuse ambient shadows.
- Restrained cobalt-indigo accent reserved exclusively for primary actions, keyboard focus, and active navigation states.
- Zero external CDN dependencies: native system sans + CJK typography, monochrome inline SVG icons, CSS `@layer` cascade, and progressive enhancement without JavaScript.

## Colors

A quiet neutral palette with one disciplined accent voice and strictly muted semantic status tones, engineered to exceed WCAG AA (`>= 4.5:1` text, `>= 3.0:1` UI controls) in both light and dark schemes.

### Primary
- **Archival Cobalt** (`#2254d1` light / `#6c9eff` dark): Primary submit buttons, active sidebar indicators, active tab underlines, keyboard focus rings, and drag-and-drop drop targets. Paired with `#ffffff` ink in light mode and `#091326` ink in dark mode.
- **Cobalt Deep Hover** (`#1a43ad` light / `#89b2ff` dark): Hover and active state for primary interactive controls.

### Neutral
- **Paper Canvas & Graphite Canvas** (`#f7f7f8` / `#0d0f12`): Page background behind all workspace cards.
- **Workspace Rail** (`#f1f2f4` / `#101318`): Persistent left navigation rail separated by a single 1px vertical hairline.
- **Elevated Surface** (`#ffffff` / `#15181e`): Primary cards, data tables, search panels, and modal dialogs.
- **Subtle Surface** (`#f4f5f7` / `#1b1f27`): Toolbar backgrounds, inactive segmented switches, code blocks, and hover rows.
- **Ink Hierarchy** (`#111318` primary, `#343a46` secondary, `#525968` muted in light; `#eef0f4`, `#cbd1dc`, `#98a1b3` in dark): Ensures metadata recedes cleanly without dropping below WCAG AA contrast.
- **Hairline & Control Borders** (`#e2e5eb` structural, `#cdd2dc` strong, `#858d9e` interactive controls in light; `#252b36`, `#353d4d`, `#6c7589` in dark): Preserves clear control boundaries (`>= 3.0:1`).

### Semantic Status
- **Ready / Verified** (`#156235` on `#effaf3` light; `#7ee2a8` on `#11241b` dark): Ready versions, healthy services, active accounts.
- **Pending / Warning / Conflict** (`#824b0b` on `#fef9ec` light; `#f7c96b` on `#261e10` dark): Queued processing, low-disk alerts, optimistic lock conflicts, duplicate queue warnings.
- **Failed / Destructive** (`#991b1b` on `#fef2f2` light; `#fca5a5` on `#2a1416` dark): Failed parsing/conversion alerts and destructive confirmation controls (`#dc2626` hover with `#ffffff` ink in dark mode).
- **Search Match Highlight** (`#fef3c7` / `#111318` light; `#453512` / `#fde68a` dark): `<mark class="search-hl">` keyword highlight across titles and snippets.

### Named Rules
**The One Accent Rule.** Cobalt-indigo appears on at most 10% of any viewport—strictly primary buttons, active nav/tabs, focus outlines, and links. Never tint page canvases or neutral cards with brand color.

**The Single Semantic Channel Rule.** Never pair warning-amber backgrounds with danger-red pills on the same error state; every failure state uses danger tokens consistently.

## Typography

**Display & Body Font:** Native system UI + CJK stack (`-apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Noto Sans SC", "Microsoft YaHei", sans-serif`)
**Mono / Code Font:** `ui-monospace, "SFMono-Regular", Menlo, Consolas, "Liberation Mono", monospace`

**Character:** Compact, crisp editorial-engineering proportions that preserve OS text scaling (`<meta name="text-scale" content="scale">`, never hardcoding `px` on `html`). All file sizes, dates, counts, version numbers, and pagination enforce `font-variant-numeric: tabular-nums`.

### Hierarchy
- **Display** (`680`, `1.375rem`, `1.3` line-height, `-0.015em` tracking): Focused auth headings and primary page titles.
- **Headline** (`680`, `1.25rem`, `1.3` line-height): Material detail titles and top-level workspace views.
- **Title** (`620`, `0.9375rem`, `1.4` line-height): Section headings, material row titles, dialog titles.
- **Body** (`400`, `0.875rem`, `1.55` line-height): Descriptions, metadata values, form controls.
- **Label** (`560`, `0.75rem`, `1.35` line-height): Form labels, table column headers, rail section headers, compact metadata chips.
- **Mono** (`500`, `0.78125rem`, `1.5` line-height): Version identifiers (`v2`), BibTeX / citation panels, file extension badges, keyboard shortcut `<kbd>` hints.

### Named Rules
**The Tabular Numerals Rule.** Every numeric column, file size, date, version stamp, and counter applies `font-variant-numeric: tabular-nums` so rows align vertically without jitter.

**The Unbroken-Token Wrap Rule.** Filenames, DOIs, and paths always enforce `overflow-wrap: anywhere` so long underscore-joined filenames never punch out of narrow `320px` containers.

## Layout

- **Workspace Shell (`css/app.css` `@layer layout`):** On desktop (`>= 64rem`), a full-height collapsible sticky left rail (`14.75rem`, collapses to `4.125rem` icon rail) flanks the centered main workspace (`max-inline-size: 76rem`). Below `64rem`, the rail collapses into a clean `3.375rem` sticky topbar + slide-over navigation drawer. Cross-document navigations opt into MPA `@view-transition { navigation: auto; }` (`150ms` fade) inside `@media (prefers-reduced-motion: no-preference)` with explicit `@media (prefers-reduced-motion: reduce) { @view-transition { navigation: none; } }`.
- **Navigation IA:** Split into two semantic groups—**工作区** (资料检索, 我的星标, 最近动态, 项目资料, 已发表成果, 上传资料) and **治理与维护** (旧资料集合, 回收站, 系统状态, 系统管理 [含审计日志中心])—plus a bottom utility dock holding the tri-state Theme Switcher and Account/Logout controls.
- **Page-Specific Layouts (`css/directory.css`, `css/detail.css`, `css/upload.css`, `css/manage.css`):**
  - **Home Search (`<= 48rem` Mobile):** Secondary filter controls (`.filter-row`, `.folder-filter-context`, `.filter-footer`) collapse into `<details class="search-filters-disclosure" data-mobile-filters>` on mobile (`<= 48rem`, keeping active `.filter-chips-bar` and `.preset-bar` visible) so `#material-results-list` leads on the first viewport at `390×844` and `320×640`; desktop (`> 48rem`) and No-JS keep filters expanded.
  - **Directory:** Two-column tree sidebar (`17.5rem` desktop) + drag-and-drop main workspace.
  - **Detail:** Collaborative two-column preview (`原始预览 / 已提取全文` tabs, Markdown/CSV/code/image/PDF stage) + keyboard/pointer draggable split resizer (`[data-detail-resizer]`) + metadata inspector (`minmax(0, 1fr) 21.5rem` at `>= 64rem`), flat hairline version timeline, version-bound annotations, and bidirectional related materials.
  - **Upload & Publications:** Balanced 6-track desktop metadata grid, batch queue metadata bar + chunked serial progress/ETA, batch BibTeX import (`/publications/import-bib/`) with DOI/title duplicate warnings, and restrained publications year/journal overview strip + multi-select bulk citation copy bar.
  - **Manage Hub, Audit Center & System:** Compact single-row overview strip, symmetrical 3×2 desktop module grid, searchable/paginated `/manage/audit/` compliance table & `/recycle-bin/`, `/system/` Meilisearch health/drift & per-group storage share bars, and responsive `@container (inline-size < 36rem)` stacked card tables.
- **Spacing Rhythm:** Strict `4px` (`0.25rem`) base grid (`0.25 / 0.5 / 0.75 / 1 / 1.5rem`).

## Elevation & Depth

Surfaces are **flat by default**. Structural hierarchy comes from surface tonal stepping (`--canvas` → `--surface` → `--surface-subtle`) and crisp `1px` hairline borders (`--border`). Shadows appear only on genuinely floating overlays that sit above scrolling content.

### Shadow Vocabulary
- **Subtle Control Lift (`--shadow-xs`):** `0 1px 2px rgb(17 19 24 / 5%)` (light) / `0 1px 2px rgb(0 0 0 / 30%)` (dark) — Active segmented toggle segments (`列表/卡片`, `浅色/系统/深色`, recycle tabs).
- **Floating Layer (`--shadow-float`):** `0 14px 36px rgb(17 19 24 / 14%), 0 2px 6px rgb(17 19 24 / 6%)` (light) / `0 18px 44px rgb(0 0 0 / 56%), 0 2px 8px rgb(0 0 0 / 35%)` (dark) — Command Palette `<dialog>`, confirmation `<dialog>` modals, Sticky Bulk Action Bar, Toast stack, and disclosure dropdowns.

### Named Rules
**The Flat-By-Default Rule.** Static cards, panels, and list containers never cast diffuse drop shadows; depth is reserved strictly for overlays, modals, and floating action bars.

## Shapes

- **Compact Radii:** Controls, inputs, buttons, and tags use tight corners (`0.375rem` / `6px`); panels, search bars, and cards use restrained curvature (`0.5rem–0.75rem` / `8px–12px`); pills, filter chips, and status dots use full pill radius (`999px`).
- **Monochrome Line Icons:** `1.65–1.8px` uniform stroke inline SVG icons (`fill: none; stroke: currentColor; stroke-linecap: round; stroke-linejoin: round`) — never emoji or raster icons for UI chrome.

## Components

### Buttons
Refined, tactile controls with clear visual hierarchy (`min-block-size: 2.25rem` default, `1.875rem` compact `.sm`, `--target-size: 2.75rem` / `>= 44×44px` on `@media (pointer: coarse)` touch targets, minimum `24×24px` WCAG 2.5.8).
- **Shape:** Tight corners (`0.375rem`).
- **Primary:** Cobalt fill (`#2254d1` light / `#6c9eff` dark) with crisp high-contrast ink; shifts to muted subtle state (`.is-queue-empty`) when upload queue is empty while remaining clickable for accessible validation.
- **Secondary / Ghost / Danger:** Surface fill with `--border-control` (`>= 3:1`) for secondary; borderless/hairline subtle hover for ghost; `--bad-bg`/`--bad-ink` default transitioning to solid crimson (`#b91c1c` / `#dc2626`) with white text on hover.

### Filter Chips & Segmented Controls
- **Filter Chips:** Compact removable pills (`999px`) displaying `key: value ×` in `--surface-subtle` with 1px `--border`, paired with `重置全部` and `保存筛选组合` (server-synced `SavedFilter` with `localStorage` offline fallback, shown only when results > 0).
- **Segmented Controls (`.view-toggle`, `.theme-switch`, `.filter-tabs`):** Nested `0.1875rem` padded track in `--surface-subtle`, active item elevated on `--surface` with `--shadow-xs` and crisp `forced-colors` Highlight outline.

### Cards & Lists
- **Compact List Default:** Single-border container (`.material-list`) with 1px row hairlines (never card-in-card), hover tint in `--surface-subtle`, switchable to a 2-column `.is-cards` grid on desktop.
- **Sticky Contextual Bulk Bar:** `position: sticky` / `fixed` floating bar (`--surface` / `--border-strong` + `--shadow-float`) hidden at 0 selected (`display: none`), floating cleanly when `>= 1` item is checked with main-column bottom-padding compensation (`body:has(.bulk-selection-toolbar[data-sticky-bar][data-sticky-active])`).

### Inputs & Forms
- **Style:** 1px `--border-control` stroke, `--surface` fill, `0.375rem` radius, `min-block-size: 2.25rem` (`>= 2.75rem` under `@media (pointer: coarse)` and `font-size: max(1rem, 1em)` under `@media (max-width: 48rem), (pointer: coarse)` to prevent iOS Safari zoom).
- **Focus:** Dual ring (`border-color: var(--focus-ring)` + `outline: 2px solid var(--focus-ring)` on `:focus-visible`).

### Modals, Command Palette, Shortcut Help & Toasts
- **Native `<dialog>`:** Confirmations (`delete-material-dialog`, `purge-*`, `restore-version-*`), directory actions (`New Folder`, `Rename`, `Delete`, `Move`), `⌘K` / `Ctrl+K` Command Palette (`#command-palette`), and `?` Keyboard Shortcut Help (`#shortcut-help-dialog`) use native `<dialog closedby="any">` with `overscroll-behavior: contain` on `dialog:modal` + `dialog::backdrop`, `autofocus` on safe cancel/close action, and JS light-dismiss fallback. Every modal workflow preserves a non-JS fallback route.
- **Toast Stack:** Top-layer `popover="manual"` dismissible notifications with optional one-click Undo action (e.g., undo soft-delete).

## Do's and Don'ts

### Do:
- **Do** use CSS `@layer reset, tokens, base, layout, components, pages, utilities;` without `@import`, splitting page-specific styles into `css/{directory,detail,upload,manage}.css`, and placing MPA `@view-transition { navigation: auto; }` inside `@media (prefers-reduced-motion: no-preference)` with explicit `@media (prefers-reduced-motion: reduce) { @view-transition { navigation: none; } }`.
- **Do** mark JS-only progressive controls with `data-js-only` (revealed synchronously by the `<head>` `html.has-js` script before first paint) and expose `#publication-fields` plus all 3 citation formats (`BibTeX`, `GB/T 7714`, `APA`) without JS to maintain `CLS = 0` and 100% No-JS parity.
- **Do** guard every keyboard shortcut (`Enter`, `/`, `?`, `⌘K`, `Esc`) against active IME composition (`event.isComposing || event.keyCode === 229`) and editable inputs (`input`, `textarea`, `select`, `[contenteditable]`).
- **Do** preserve `scrollbar-width: auto`, explicit `@media (forced-colors: active)` borders, `prefers-reduced-motion: reduce` overrides, and self-hosted `axe-core` WCAG 2.2 AA verification (`0` critical/serious violations, `0` horizontal overflow).
- **Do** keep every numeric metric, date, version, and file size in `tabular-nums`, and wrap long unbroken identifiers with `overflow-wrap: anywhere`.

### Don't:
- **Don't** reintroduce tinted green/blue page canvases, marketing hero banners, or diffuse ambient shadows on static cards.
- **Don't** nest bordered cards inside bordered cards; use hairline dividers (`border-block-end: 1px solid var(--border)`) for lists, timelines, and metadata rows.
- **Don't** load external fonts, icon libraries, or third-party CDNs; keep 100% of assets self-hosted for `ManifestStaticFilesStorage`.
- **Don't** display raw Python exception class names (`ValueError`, `RuntimeError`) in researcher-facing UI notices.
- **Don't** break non-JS progressive enhancement routes or existing server-rendered URLs when adding `<dialog>` modal shortcuts.
