# Design System & Frontend Specification

TeamInfo uses a zero-CDN, server-rendered CSS (`@layer`) and vanilla JS design system tailored for high-density research-group archival workflows. The normative token and visual-direction specification lives at the repository root in [`DESIGN.md`](../DESIGN.md) and its machine-readable sidecar [`.impeccable/design.json`](../.impeccable/design.json).

## 1. Visual Language, Modular CSS & Active Theme Switcher

Implemented across layered, page-split stylesheets without `@import`:

- **Core stylesheet:** [`library/static/library/css/app.css`](../library/static/library/css/app.css) declares `@layer reset, tokens, base, layout, components, pages, utilities;` plus MPA cross-document `@view-transition { navigation: auto; }` inside `@media (prefers-reduced-motion: no-preference)` (explicitly disabled via `@media (prefers-reduced-motion: reduce) { @view-transition { navigation: none; } }`).
- **Page-specific stylesheets:** [`css/account.css`](../library/static/library/css/account.css), [`css/directory.css`](../library/static/library/css/directory.css), [`css/detail.css`](../library/static/library/css/detail.css), [`css/guide.css`](../library/static/library/css/guide.css), [`css/upload.css`](../library/static/library/css/upload.css), and [`css/manage.css`](../library/static/library/css/manage.css), loaded selectively via `{% block extra_css %}`.
- **Neutral Paper/Ink & Deep Graphite Palette:**
  - Light canvas `#f7f7f8`, rail `#f1f2f4`, surface `#ffffff`, ink `#111318`, cobalt accent `#2254d1`.
  - Dark canvas `#0d0f12`, rail `#101318`, surface `#15181e`, ink `#eef0f4`, cobalt accent `#6c9eff`.
  - `base.html` and `500.html` declare `<meta name="color-scheme" content="light dark">` and paired `<meta name="theme-color">` values (`#f7f7f8` light, `#0d0f12` dark).
- **Zero-FOUC Tri-State Theme Switcher (`浅色 / 系统 / 深色`):**
  - Inline `<head>` script (with request CSP `nonce="{{ request.csp_nonce }}"`) in [`templates/library/base.html`](../templates/library/base.html) reads `localStorage["teaminfo:theme"]`, stamps `data-theme`, updates `<meta name="color-scheme">`, restores sidebar collapse state, and adds `html.has-js` synchronously before first paint (eliminating FOUC and progressive-enhancement CLS).
  - [`js/workflows.js`](../library/static/library/js/workflows.js) binds `[data-theme-set]` controls and synchronizes theme preferences across browser tabs via `storage` events.
- **Contrast, Surfaces & Forced Colors:**
  - Text/surface pairings exceed WCAG AA `4.5:1` and control borders (`--border-control`) exceed WCAG 1.4.11 `3.0:1` in both schemes.
  - Styles `::selection`, `caret-color`, `accent-color`, and `scrollbar-color` (keeping `scrollbar-width: auto`).
  - `@media (forced-colors: active)` preserves explicit `CanvasText` / `Highlight` outlines on buttons, cards, segmented controls (`.view-toggle`, `.theme-switch`, `.filter-tabs`), pills, filter disclosures, shortcut tables, and `<dialog>`s.

## 2. Workspace Shell, Typography & Layout

- **Workspace Shell:** Collapsible sticky desktop left rail (`14.75rem` expanded / `4.125rem` collapsed) grouped into **工作区** (资料检索, 我的星标, 最近动态, 项目资料, 已发表成果, 上传资料) and **治理与维护** (旧资料集合, Agent 与 Skill, 使用教程, 回收站, 系统状态, 系统管理); mobile (`< 64rem`) renders a compact sticky topbar (`3.375rem`) with slide-over navigation drawer.
- **Typography & Text Scaling:** Declares `<meta name="text-scale" content="scale">`, never hardcodes `px` on `html`, uses `font-variant-numeric: tabular-nums` across dates/sizes/versions/counters, enforces `font-size: max(1rem, 1em)` on mobile/coarse-pointer inputs to prevent iOS zoom, and applies `overflow-wrap: anywhere` on unbroken filenames/DOIs.
- **Touch Targets & Mobile Filter Ergonomics:** `@media (pointer: coarse)` enforces `--target-size: 2.75rem` (`44×44px`) on interactive controls, checkboxes/labels, and inputs. On mobile (`<= 48rem`), secondary homepage filters collapse inside `<details class="search-filters-disclosure" data-mobile-filters>` (hidden pre-paint under `html.has-js` before `js/search-filters.js` runs, remaining open on desktop and No-JS) so `#material-results-list` appears on the first screen at `390×844` and `320×640`.
- **Responsive Tables, Directory Tree & Detail Split:** `.table-wrap` uses `container-type: inline-size` (`@container (inline-size < 36rem)` stacked cards). Directory tree uses monochrome inline SVG icons, smooth scroll cues (`scrollbar-width: auto`), and screen-reader `.tree-current-label`. Material detail supports `原始预览 / 已提取全文` tabs and a keyboard/pointer-accessible desktop split resizer (`[data-detail-resizer]`).

## 3. Modular JavaScript & Productivity Workflows

- [`js/workflows.js`](../library/static/library/js/workflows.js) — Global runtime: IME composition guards (`isComposing || keyCode === 229`), tri-state theme switcher + cross-tab sync, sidebar collapse, mobile drawer, `/` search focus, `⌘K` / `Ctrl+K` Command Palette (`<dialog id="command-palette">`), `?` Keyboard Shortcut Help (`<dialog id="shortcut-help-dialog">`, honoring editable/input/IME/modal exemptions), `Esc` dismiss/clear, `<dialog closedby="any">` light-dismiss fallback, top-layer `popover="manual"` Toast stack with Undo action, Contextual Sticky Bulk Action Bar (`body:has(.bulk-selection-toolbar[data-sticky-bar][data-sticky-active])` bottom-padding compensation), Citation tabs (BibTeX / GB/T 7714 / APA) + copy with plain-HTTP LAN fallback, instant admin table filter (`data-table-filter`), collaborative detail preview tabs/zoom/fit/fullscreen & split resizer, star toggle (`[data-star-form]`), publications multi-select bulk copy (`[data-pub-bulk-bar]`), and related-material autocomplete search (`[data-relation-add-form]`).
- [`js/search-filters.js`](../library/static/library/js/search-filters.js) — Project→Folder cascading selector, responsive mobile filter disclosure sync, Compact List / Card View toggle (`localStorage`), and server-synced `SavedFilter` presets with `localStorage` offline fallback.
- [`js/directory.js`](../library/static/library/js/directory.js) — Directory tree expand/collapse, direct drag-and-drop file/folder upload to current folder with progress feedback, and Move Materials modal.
- [`js/bibtex.js`](../library/static/library/js/bibtex.js), [`js/upload-queue.js`](../library/static/library/js/upload-queue.js), [`js/upload.js`](../library/static/library/js/upload.js) — Modular upload pipeline supporting multi-file/folder queueing, batch category/tags/date apply, chunked serial submission above batch thresholds, real-time throughput/ETA/disconnect recovery, pre-upload duplicate/zero-byte/oversize warnings, in-flight XHR cancel (`xhr.abort()`), one-click retry of failed items, and BibTeX parse preview & field autofill.

## 4. Accessibility, Strict CSP & Browser Verification

- Zero inline `on*=` handlers, zero HTML `style="..."` attributes, and request-nonce Strict CSP (`StrictCSPMiddleware`) verified by `library/tests/test_phase3_csp.py`.
- Skip link (`#main-content`), `label-content-name-mismatch`-free `a.brand`, unique `aria-current="page"` per view, `[hidden] { display: none !important; }`, `data-js-only` / `data-no-js-only` progressive enhancement (exposing `#publication-fields` and all 3 citation formats without JS), `24×24px` / coarse `44×44px` hit targets, `prefers-reduced-motion` safety, and full non-JS route fallbacks for every `<dialog>` action.
- Self-hosted WCAG 2.2 AA `axe-core` v4.14.1 gate (`tests/e2e/vendor/axe.min.js`, `tests/e2e/a11y_axe.py`, `tests/e2e/test_phase3_a11y_axe.py`, `tests/e2e/test_agent_dist_a11y.py`) scanning 22+ core routes (including `/account/agent-skill/`, `/guide/`, and `/guide/agent-skills/`) across `1440×900`, `1280×800`, `390×844`, `320×640` × Light / Dark / Forced-Colors with 0 critical/serious violations and 0 horizontal overflow, alongside `library/tests/test_m2_frontend.py`, `library/tests/test_phase2_upgrades.py`, `library/tests/test_guide.py`, `tests/e2e/test_f8_ui_playwright.py`, and `tests/e2e/test_phase2_ui_playwright.py`.
