# Design System & Frontend Specification

TeamInfo uses a zero-CDN, server-rendered CSS (`@layer`) and vanilla JS design system tailored for high-density research-group archival workflows. The normative token and visual-direction specification lives at the repository root in [`DESIGN.md`](../DESIGN.md) and its machine-readable sidecar [`.impeccable/design.json`](../.impeccable/design.json).

## 1. Visual Language, Modular CSS & Active Theme Switcher

Implemented across layered, page-split stylesheets without `@import`:

- **Core stylesheet:** [`library/static/library/app.css`](../library/static/library/app.css) declares `@layer reset, tokens, base, layout, components, pages, utilities;`.
- **Page-specific stylesheets:** [`css/directory.css`](../library/static/library/css/directory.css), [`css/detail.css`](../library/static/library/css/detail.css), [`css/upload.css`](../library/static/library/css/upload.css), and [`css/manage.css`](../library/static/library/css/manage.css), loaded selectively via `{% block extra_css %}`.
- **Neutral Paper/Ink & Deep Graphite Palette:**
  - Light canvas `#f7f7f8`, rail `#f1f2f4`, surface `#ffffff`, ink `#111318`, cobalt accent `#2254d1`.
  - Dark canvas `#0d0f12`, rail `#101318`, surface `#15181e`, ink `#eef0f4`, cobalt accent `#6c9eff`.
  - `base.html` and `500.html` declare `<meta name="color-scheme" content="light dark">` and paired `<meta name="theme-color">` values (`#f7f7f8` light, `#0d0f12` dark).
- **Zero-FOUC Tri-State Theme Switcher (`浅色 / 系统 / 深色`):**
  - Inline `<head>` script in [`templates/library/base.html`](../templates/library/base.html) reads `localStorage["teaminfo:theme"]`, stamps `data-theme`, updates `<meta name="color-scheme">`, restores sidebar collapse state, and adds `html.has-js` synchronously before first paint (eliminating FOUC and progressive-enhancement CLS).
  - [`workflows.js`](../library/static/library/workflows.js) binds `[data-theme-choice]` controls and synchronizes theme preferences across browser tabs via `storage` events.
- **Contrast, Surfaces & Forced Colors:**
  - Text/surface pairings exceed WCAG AA `4.5:1` and control borders (`--border-control`) exceed WCAG 1.4.11 `3.0:1` in both schemes.
  - Styles `::selection`, `caret-color`, `accent-color`, and `scrollbar-color` (keeping `scrollbar-width: auto`).
  - `@media (forced-colors: active)` preserves explicit `CanvasText` / `Highlight` outlines on buttons, cards, segmented controls (`.view-toggle`, `.theme-switch`, `.filter-tabs`), pills, and `<dialog>`s.

## 2. Workspace Shell, Typography & Layout

- **Workspace Shell:** Collapsible sticky desktop left rail (`14.75rem` expanded / `4.125rem` collapsed) grouped into **工作区** and **治理与维护**; mobile (`< 60rem`) renders a compact sticky topbar (`3.375rem`) with slide-over navigation drawer.
- **Typography & Text Scaling:** Declares `<meta name="text-scale" content="scale">`, never hardcodes `px` on `html`, uses `font-variant-numeric: tabular-nums` across dates/sizes/versions/counters, enforces `font-size: max(1rem, 1em)` on mobile inputs to prevent iOS zoom, and applies `overflow-wrap: anywhere` on unbroken filenames/DOIs.
- **Responsive Tables & Directory Tree:** `.table-wrap` uses `container-type: inline-size` (`@container (inline-size < 600px)` stacked cards). Directory tree uses monochrome inline SVG icons, smooth scroll cues (`scrollbar-width: auto`), and screen-reader `.tree-current-label`.

## 3. Modular JavaScript & Productivity Workflows

- [`workflows.js`](../library/static/library/workflows.js) — Global runtime: IME composition guards (`isComposing || keyCode === 229`), tri-state theme switcher + cross-tab sync, sidebar collapse, mobile drawer, `/` search focus, `⌘K` / `Ctrl+K` Command Palette (`<dialog id="command-palette">`), `Esc` dismiss/clear, `<dialog closedby="any">` light-dismiss fallback, top-layer `popover="manual"` Toast stack with Undo action, Contextual Sticky Bulk Action Bar (`body:has([data-sticky-bar].is-visible)` bottom-padding compensation), Citation tabs (BibTeX / GB/T 7714 / APA) + copy with plain-HTTP LAN fallback, instant admin table filter (`data-table-filter`), and collaborative detail preview zoom/fit/fullscreen controls.
- [`search-filters.js`](../library/static/library/search-filters.js) — Project→Folder cascading selector, Compact List / Card View toggle (persisted in `localStorage`), and Saved Filter Presets.
- [`directory.js`](../library/static/library/directory.js) — Directory tree expand/collapse, direct drag-and-drop file/folder upload to current folder with progress feedback, and Move Materials modal.
- [`js/bibtex.js`](../library/static/library/js/bibtex.js), [`js/upload-queue.js`](../library/static/library/js/upload-queue.js), [`upload.js`](../library/static/library/upload.js) — Modular upload pipeline supporting multi-file/folder queueing, pre-upload duplicate/zero-byte/oversize warnings, in-flight XHR cancel (`xhr.abort()`), one-click retry of failed items, and BibTeX parse preview & field autofill.

## 4. Accessibility & Browser Verification

- Skip link (`#main-content`), unique `aria-current="page"` per view, `[hidden] { display: none !important; }`, `data-js-only` zero-CLS hydration, coarse-pointer `>= 44×44px` hit targets, `prefers-reduced-motion` safety, and full non-JS route fallbacks for every `<dialog>` action.
- Verified continuously via `library/tests/test_m2_frontend.py`, `library/tests/test_phase2_upgrades.py`, `tests/e2e/test_f8_ui_playwright.py`, and `tests/e2e/test_phase2_ui_playwright.py` across desktop (`1440×900`, `1280×800`), mobile (`390×844`, `320×640`), Light/Dark/Forced-Colors, `24px` text scale, `javaScriptEnabled: false`, and Chromium CDP CJK IME events.
