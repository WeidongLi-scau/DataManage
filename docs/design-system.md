# Design System & Frontend Specification

TeamInfo uses a zero-CDN, server-rendered CSS and vanilla JS design system built for long-form technical archival work in both light and dark OS color schemes.

## 1. Visual Language & Color Tokens

Implemented in [`library/static/library/app.css`](../library/static/library/app.css), [`templates/library/base.html`](../templates/library/base.html), and standalone [`templates/500.html`](../templates/500.html):

- **Light & Dark Scheme Support:**
  - `base.html` and `500.html` declare `<meta name="color-scheme" content="light dark">` and paired `<meta name="theme-color">` values (`#f3f6f4` light, `#0f1613` dark).
  - `:root` sets `color-scheme: light dark`, `accent-color: var(--accent)`, and `scrollbar-color: var(--scrollbar-thumb) var(--scrollbar-track)`.
  - `@media (prefers-color-scheme: dark)` overrides all semantic surface, text, border, status, badge, shadow, and focus tokens.
- **Core Token Groups:**
  - **Surfaces:** `--canvas`, `--surface`, `--surface-soft`, `--surface-subtle`, `--surface-accent`, `--surface-accent-hover`
  - **Text & Muted:** `--text`, `--text-soft`, `--muted`, `--muted-soft`
  - **Borders & Controls:** `--border`, `--border-strong`, `--border-control`
  - **Accent & Semantic Status:** `--accent`, `--accent-hover`, `--accent-ink`, `--accent-on`, `--danger*`, `--warn*`, `--ok*`, `--info*`
  - **Document Type Badges:** `--word-*`, `--img-*`, `--journal-*`
  - **Focus & Elevation:** `--focus-ring`, `--focus-halo`, `--backdrop-scrim`, `--scroll-shadow`, `--shadow`, `--shadow-hover`
- **Contrast & Forced Colors:**
  - Text/surface pairings exceed WCAG AA `4.5:1` (`>= 5.25:1` in light mode, `>= 6.43:1` in dark mode).
  - Non-text controls (`.button.secondary`, `.button.ghost`, form borders, `--focus-ring`) meet WCAG 1.4.11 `>= 3.0:1` (`>= 3.11:1` light, `>= 3.34:1` dark).
  - `@media (forced-colors: active)` preserves visible button/badge borders and `3px solid Highlight` focus outlines.

## 2. Typography & OS Text Scaling

- `<meta name="text-scale" content="scale">` is declared in `base.html`.
- Root `font-size` is intentionally **not** overridden on `html` or `:root`, preserving browser and OS text scaling.
- All typographic sizing uses `rem` (`0.9375rem/1.55` body default) and containers use `min-block-size` instead of fixed `height`.
- Mobile form inputs enforce `font-size: max(1rem, 1em)` (`app.css`) to prevent iOS Safari auto-zoom on focus.

## 3. Layout, Responsive Tables & Directory Tree

- **Container-Query Tables (`.table-wrap` + `.manage-table`):**
  - `.table-wrap` sets `container-type: inline-size`.
  - `@container (inline-size >= 600px)` renders full tabular columns (`min-width: 35rem`); `@container (inline-size < 600px)` switches to stacked cards (`thead { display: none; }`, `td[data-label]::before`) across all 6 management/batch tables (`manage_users`, `manage_groups`, `manage_collections`, `manage_categories`, `manage_journals`, `upload_batch`).
- **Directory Tree (`.directory-tree` + `directory_tree_link.html`):**
  - `.tree-folder-name` wraps cleanly (`white-space: normal; overflow-wrap: anywhere;`) without relying on hover-only `title` tooltips.
  - Scrollability cues use `@property --tree-fade-top` / `--tree-fade-bottom` `no-clip subtract` mask bands driven by `animation-timeline: scroll(self block)` with `scroll-padding-block` and `@supports not (animation-timeline: scroll())` radial shadow fallbacks; `scrollbar-width` stays `auto`.

## 4. Accessibility, Interactive Controls & IME Safety

- **Skip Link & Navigation:** `<a class="skip-link" href="#main-content">` targets `<main id="main-content" tabindex="-1">`. `.main-nav` and profile links are suppressed when `must_change_password` or `first_password_change` is active. Each nav link sets a unique `aria-current="page"`. `[hidden] { display: none !important; }` is enforced globally.
- **Target Sizes & Reduced Motion:** Interactive controls enforce `>= 24×24px` (`1.5rem`) on desktop and `>= 44×44px` (`2.75rem`) under `@media (pointer: coarse), (max-width: 760px)`. Spatial `transform`s and `scroll-behavior: smooth` are scoped inside `@media (prefers-reduced-motion: no-preference)`.
- **Native `<dialog>` Confirmation (`detail.html`, `workflows.js`):** Single-material delete uses `<dialog id="delete-material-dialog" class="confirm-dialog">` with `command="show-modal"` / `showModal()` fallback, `display: grid` scoped strictly to `dialog.confirm-dialog[open]`, `autofocus` on `取消`, `overscroll-behavior: contain` on `:modal`/`::backdrop`, and progressive-enhancement `<details data-delete-fallback>` for non-JS environments.
- **Forms, Autofill & Validation (`forms.py`, `upload.html`, `upload.js`):** Login and account forms provide semantic `autocomplete`, `autocapitalize="none"`, `enterkeyhint`, and `aria-pressed` password visibility toggles. Upload validation avoids referencing hidden error containers in initial SSR `aria-describedby` and updates `aria-describedby` / `aria-invalid` dynamically.
- **IME Composition `Enter` Guard (`workflows.js`, `upload.js`):** Form `<input>` elements ignore `Enter` while `event.isComposing || event.keyCode === 229` so Chinese/CJK IME confirmation never prematurely submits searches or edits; `.material-fields-form` single-line inputs also block accidental `Enter` submission.
- **Copy Control (`workflows.js`):** `command="--copy"` supports both `navigator.clipboard.writeText` and `document.execCommand("copy")` plain-HTTP LAN fallback, announcing status via an external `role="status"` live region (`.copy-status`) with non-breaking space alternation for repeated announcements.
- **Client Performance & Time Semantics (`upload.js`):** `addFiles()` batches DOM insertions via `DocumentFragment` and batches `fitTitles()` height reads/writes in `requestAnimationFrame`. Timestamps render as `<time datetime="{{ dt|date:'c' }}">`.

## 5. Compliance Summary

| Area | Primary Implementation Files | Verification Coverage |
|---|---|---|
| Light/dark tokens & WCAG contrast | `app.css`, `base.html`, `500.html` | `test_f8_ui_playwright.py` (Porter-Duff alpha contrast) |
| `@container` responsive tables | `app.css`, `manage_*.html`, `upload_batch.html` | `test_m2_frontend.py`, `test_f8_ui_playwright.py` |
| Directory tree scroll & overflow | `app.css`, `directory_tree_link.html`, `directory.js` | `test_directories.py`, `test_f8_ui_playwright.py` |
| Native `<dialog>` & non-JS fallback | `detail.html`, `app.css`, `workflows.js` | `test_m2_frontend.py`, `test_f8_ui_playwright.py` |
| Upload queue, XHR `<progress>` & rAF | `upload.html`, `upload.js` | `test_m2_frontend.py`, `test_f8_ui_playwright.py` |
| IME composition `Enter` guard | `workflows.js`, `upload.js` | `test_f8_ui_playwright.py` & `test_t4_s6` (Chromium CDP) |
| Password toggle, copy, `aria-current`, `<time>` | `base.html`, `forms.py`, `workflows.js`, `manage_users.html` | `test_m2_frontend.py`, `test_f8_ui_playwright.py` |

## 6. Browser & Playwright Verification Matrix

All UI, accessibility, responsive layout, and IME guarantees are verified continuously via `tests/e2e/test_f8_ui_playwright.py` and `tests/e2e/test_tier4_workloads.py` (`test_t4_s6_chromium_playwright_multi_step_user_journey`) using headless Chromium:

- **Viewports & Input Modes:** Desktop (`1440×900`), mobile touch (`390×844`, `hasTouch: true`), and narrow mobile (`320×640`).
- **Color & Motion Preferences:** Light mode (`prefers-color-scheme: light`), Dark mode (`prefers-color-scheme: dark`), and `prefers-reduced-motion: reduce`.
- **Scaling & Progressive Enhancement:** `24px` root text-scale verification and `javaScriptEnabled: false` fallback paths (delete `<details data-delete-fallback>`, form submissions).
- **CJK IME Safety:** Chromium CDP composition events verifying `Enter` during active IME composition never triggers unintended search or form submission.
- **Execution:** Run `.venv/bin/python tests/e2e/run_e2e.py -v` (and `--debug -v`) from repository root.
