/**
 * TeamInfo Offline PDF.js Canvas Viewer (Apache-2.0 wrapper around pdfjs-dist v4).
 *
 * Security & CSP invariants:
 * - Canvas-only rendering (NO TextLayer / AnnotationLayer DOM overlays).
 * - Zero inline attribute or CSSOM mutations (uses CSS classes & adoptedStyleSheets).
 * - Same-origin .mjs module worker via Worker(..., { type: "module" }); never blob:.
 * - Progressive enhancement: leaves <noscript> / fallback <iframe> visible until first page renders.
 */

const PAGE_HINT_PATTERNS = [
  /(?:^|[\s(,;:/])(?:第\s*(\d{1,5})\s*页)/i,
  /(?:^|[\s(,;:/])(?:page|pg)\s*[:.#-]?\s*(\d{1,5})\b/i,
  /(?:^|[\s(,;:/])p\.?\s*(\d{1,5})\b/i,
  /^#?page=(\d{1,5})$/i,
];

const MIN_SCALE = 0.6;
const MAX_SCALE = 2.4;
const PAPER_TONE_KEY = "teaminfo:pdf-paper-tone";
const POS_KEY_PREFIX = "teaminfo:pdf-pos:";
const MAX_LOCAL_PROGRESS_KEYS = 100;
const MAX_HIGHLIGHT_RECTS = 200;
const SERVER_SYNC_DEBOUNCE_MS = 1500;
const CONTINUOUS_BUFFER_PAGES = 2;

let viewerInstanceSeq = 0;
let fallbackSheet = null;
const fallbackCssRules = new Map();

function setViewerCssRule(key, selector, declarations) {
  if (typeof window !== "undefined" && typeof window.TeamInfoCore?.setCssRule === "function") {
    return window.TeamInfoCore.setCssRule(key, selector, declarations);
  }
  if (typeof CSSStyleSheet !== "function" || !Array.isArray(document.adoptedStyleSheets)) {
    return false;
  }
  if (!fallbackSheet) {
    try {
      fallbackSheet = new CSSStyleSheet();
      document.adoptedStyleSheets = [...document.adoptedStyleSheets, fallbackSheet];
    } catch {
      fallbackSheet = null;
      return false;
    }
  }
  deleteViewerCssRule(key);
  if (!selector || !declarations) return false;
  try {
    const idx = fallbackSheet.insertRule(`${selector} { ${declarations} }`, fallbackSheet.cssRules.length);
    fallbackCssRules.set(key, fallbackSheet.cssRules[idx]);
    return true;
  } catch {
    return false;
  }
}

function deleteViewerCssRule(key) {
  if (typeof window !== "undefined" && typeof window.TeamInfoCore?.deleteCssRule === "function") {
    return window.TeamInfoCore.deleteCssRule(key);
  }
  const existing = fallbackCssRules.get(key);
  if (!existing || !fallbackSheet) {
    fallbackCssRules.delete(key);
    return false;
  }
  try {
    const idx = Array.prototype.indexOf.call(fallbackSheet.cssRules, existing);
    if (idx !== -1) {
      fallbackSheet.deleteRule(idx);
    }
  } catch {
    // ignore rule deletion errors
  }
  fallbackCssRules.delete(key);
  return true;
}

function getCsrfTokenLocal() {
  if (typeof window !== "undefined" && typeof window.TeamInfoCore?.getCsrfToken === "function") {
    return window.TeamInfoCore.getCsrfToken();
  }
  const meta = document.querySelector('meta[name="csrf-token"]');
  const metaToken = meta?.getAttribute("content");
  if (metaToken) return metaToken;
  const input = document.querySelector('input[name="csrfmiddlewaretoken"]');
  return input instanceof HTMLInputElement && input.value ? input.value : "";
}

export function parsePageNumberFromHint(rawHint) {
  const text = String(rawHint || "").trim();
  if (!text) return null;
  for (const pattern of PAGE_HINT_PATTERNS) {
    const match = pattern.exec(text);
    if (match) {
      const num = Number.parseInt(match[1], 10);
      if (Number.isFinite(num) && num >= 1) return num;
    }
  }
  return null;
}

function parsePositiveInt(rawVal) {
  const text = String(rawVal || "").trim();
  if (!/^\d{1,5}$/.test(text)) return null;
  const num = Number.parseInt(text, 10);
  return Number.isFinite(num) && num >= 1 ? num : null;
}

function parsePageFromLocationHash() {
  const rawHash = window.location.hash || "";
  if (!rawHash) return null;
  const match = /[#&]page=(\d{1,5})\b/i.exec(rawHash);
  if (!match) return null;
  const num = Number.parseInt(match[1], 10);
  return Number.isFinite(num) && num >= 1 ? num : null;
}

function clampScale(rawScale) {
  if (!Number.isFinite(rawScale)) return 1;
  return Math.max(MIN_SCALE, Math.min(MAX_SCALE, Math.round(rawScale * 100) / 100));
}

function isImeEvent(event) {
  return Boolean(event?.isComposing || event?.keyCode === 229);
}

function isTypingTargetLocal(el) {
  if (typeof window.TeamInfoCore?.isTypingTarget === "function" && window.TeamInfoCore.isTypingTarget(el)) {
    return true;
  }
  if (!(el instanceof Element)) return false;
  if (el instanceof HTMLElement && el.isContentEditable) return true;
  const ce = el.closest("[contenteditable]");
  if (ce && ce.getAttribute("contenteditable") !== "false") return true;
  const tag = el.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
}

function readSavedPaperTone() {
  try {
    return window.localStorage.getItem(PAPER_TONE_KEY) === "eyecare" ? "eyecare" : "standard";
  } catch {
    return "standard";
  }
}

function persistPaperTone(tone) {
  try {
    window.localStorage.setItem(PAPER_TONE_KEY, tone === "eyecare" ? "eyecare" : "standard");
  } catch {
    // Ignore storage quota or private mode errors
  }
}

function canAnnotateViewer(root, previewIsShare) {
  if (previewIsShare) return false;
  const attr = root.dataset.canAnnotate;
  if (attr === "1") return true;
  if (attr === "0") return false;
  return Boolean(document.getElementById("ann-location-input"));
}

function parseAnnotationPageCounts(rawJson) {
  if (!rawJson) return {};
  try {
    const parsed = JSON.parse(rawJson);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
    const out = {};
    for (const [k, v] of Object.entries(parsed)) {
      const pageNum = parsePositiveInt(k);
      const countNum = Number.parseInt(String(v), 10);
      if (pageNum && Number.isFinite(countNum) && countNum > 0) {
        out[String(pageNum)] = countNum;
      }
    }
    return out;
  } catch {
    return {};
  }
}

function enforceLocalProgressCap(keepKey, limit = MAX_LOCAL_PROGRESS_KEYS) {
  try {
    const storage = window.localStorage;
    if (!storage) return;
    const entries = [];
    let hasKeep = false;
    for (let i = 0; i < storage.length; i += 1) {
      const key = storage.key(i);
      if (!key || !key.startsWith(POS_KEY_PREFIX)) continue;
      if (keepKey && key === keepKey) {
        hasKeep = true;
        continue;
      }
      let ts = 0;
      try {
        const parsed = JSON.parse(storage.getItem(key) || "null");
        if (parsed && typeof parsed === "object" && Number.isFinite(Number(parsed.ts))) {
          ts = Number(parsed.ts);
        }
      } catch {
        ts = 0;
      }
      entries.push({ key, ts });
    }
    const totalCount = entries.length + (hasKeep ? 1 : 0);
    if (totalCount <= limit) return;
    entries.sort((a, b) => a.ts - b.ts);
    const evictCount = totalCount - limit;
    for (let i = 0; i < evictCount && i < entries.length; i += 1) {
      storage.removeItem(entries[i].key);
    }
  } catch {
    // Ignore storage access errors
  }
}

function extractSearchTokens(rawQuery) {
  const trimmed = String(rawQuery || "").trim().toLowerCase();
  if (!trimmed) return [];
  const parts = trimmed.split(/\s+/).filter((t) => t.length > 0);
  const seen = new Set();
  const tokens = [];
  if (parts.length > 1) {
    seen.add(trimmed);
    tokens.push(trimmed);
  }
  for (const part of parts) {
    if (!seen.has(part)) {
      seen.add(part);
      tokens.push(part);
    }
  }
  return tokens;
}

function findMatchRangesInText(str, tokens) {
  if (!str || !tokens.length) return [];
  const lower = str.toLowerCase();
  const ranges = [];
  for (const token of tokens) {
    if (!token) continue;
    let fromIdx = 0;
    while (fromIdx < lower.length) {
      const found = lower.indexOf(token, fromIdx);
      if (found === -1) break;
      ranges.push([found, found + token.length]);
      fromIdx = found + Math.max(1, token.length);
    }
  }
  if (ranges.length <= 1) return ranges;
  ranges.sort((a, b) => a[0] - b[0] || b[1] - a[1]);
  const merged = [ranges[0]];
  for (let i = 1; i < ranges.length; i += 1) {
    const prev = merged[merged.length - 1];
    const cur = ranges[i];
    if (cur[0] <= prev[1]) {
      prev[1] = Math.max(prev[1], cur[1]);
    } else {
      merged.push([cur[0], cur[1]]);
    }
  }
  return merged;
}

function formatTextContentForCopy(textContent) {
  const items = Array.isArray(textContent?.items) ? textContent.items : [];
  if (!items.length) return "";
  const chunks = [];
  let prevEndedSpace = true;
  let prevY = null;
  for (const item of items) {
    if (!item || typeof item !== "object") continue;
    const rawStr = typeof item.str === "string" ? item.str : "";
    const curY = Array.isArray(item.transform) && item.transform.length >= 6 ? item.transform[5] : null;
    if (chunks.length > 0 && !prevEndedSpace && curY !== null && prevY !== null && Math.abs(curY - prevY) > 6) {
      chunks.push("\n");
      prevEndedSpace = true;
    }
    if (rawStr) {
      if (
        chunks.length > 0 &&
        !prevEndedSpace &&
        !/^\s/.test(rawStr) &&
        /[A-Za-z0-9]$/.test(chunks[chunks.length - 1]) &&
        /^[A-Za-z0-9]/.test(rawStr)
      ) {
        chunks.push(" ");
      }
      chunks.push(rawStr);
      prevEndedSpace = /\s$/.test(rawStr);
    }
    if (item.hasEOL) {
      if (!prevEndedSpace || !chunks.length || chunks[chunks.length - 1] !== "\n") {
        chunks.push("\n");
      }
      prevEndedSpace = true;
    }
    if (curY !== null) {
      prevY = curY;
    }
  }
  return chunks.join("").replace(/\n{3,}/g, "\n\n").trim();
}

function makeSpriteIcon(spriteUrl, symbolId, fallbackText) {
  if (typeof document.createElementNS === "function" && spriteUrl) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("class", "icon");
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", `${spriteUrl}#${symbolId}`);
    svg.appendChild(use);
    return svg;
  }
  const span = document.createElement("span");
  span.setAttribute("aria-hidden", "true");
  span.textContent = fallbackText || "";
  return span;
}

function makeToolbarDivider(extraClass) {
  const sep = document.createElement("span");
  sep.className = extraClass ? `toolbar-divider ${extraClass}` : "toolbar-divider";
  sep.setAttribute("aria-hidden", "true");
  return sep;
}

function ensureControls(root, instanceId, { previewIsShare, isFragment, detailUrl }) {
  const popoverId = `pdf-more-popover-${instanceId}`;
  const outlineDrawerId = `pdf-outline-drawer-${instanceId}`;
  const thumbsDrawerId = `pdf-thumbs-drawer-${instanceId}`;
  const textDrawerId = `pdf-text-drawer-${instanceId}`;
  const allowAnnotate = canAnnotateViewer(root, previewIsShare);
  const spriteUrl = root.getAttribute("data-sprite-url") || "";

  root.dataset.pdfViewerId = String(instanceId);

  let stageEl = root.querySelector("[data-pdf-stage]");
  let thumbsDrawer = root.querySelector("[data-pdf-thumbs-drawer]");
  let outlineDrawer = root.querySelector("[data-pdf-outline-drawer]");
  let textDrawer = root.querySelector("[data-pdf-text-drawer]");
  let textTitleEl = root.querySelector("[data-pdf-text-title]");
  let textCopyBtn = root.querySelector("[data-pdf-text-copy]");
  let textQuoteBtn = root.querySelector("[data-pdf-text-quote]");
  let textStatusEl = root.querySelector("[data-pdf-text-status]");
  let textCloseBtn = root.querySelector("[data-pdf-text-close]");
  let textBody = root.querySelector("[data-pdf-text-body]");
  let canvasWrap = root.querySelector("[data-pdf-canvas-wrap]");
  let pageLayer = root.querySelector("[data-pdf-page-layer]");
  let canvas = root.querySelector("[data-pdf-canvas]");
  let overlayCanvas = root.querySelector("[data-pdf-overlay-canvas]");
  let prevBtn = root.querySelector("[data-pdf-prev]");
  let nextBtn = root.querySelector("[data-pdf-next]");
  let pageInput = root.querySelector("[data-pdf-page-input]");
  let totalEl = root.querySelector("[data-pdf-page-total]");
  let zoomOutBtn = root.querySelector("[data-pdf-zoom-out]");
  let zoomInBtn = root.querySelector("[data-pdf-zoom-in]");
  let zoomResetBtn = root.querySelector("[data-pdf-zoom-reset]");
  let zoomFitPageBtn = root.querySelector("[data-pdf-zoom-fit-page]");
  let zoomLabel = root.querySelector("[data-pdf-zoom-label]");
  let rotateCcwBtn = root.querySelector("[data-pdf-rotate-ccw]");
  let rotateCwBtn = root.querySelector("[data-pdf-rotate-cw]");
  let statusEl = root.querySelector("[data-pdf-status]");
  let searchForm = root.querySelector("[data-pdf-search-form]");
  let searchInput = root.querySelector("[data-pdf-search-input]");
  let searchSubmitBtn = root.querySelector("[data-pdf-search-submit]");
  let searchClearBtn = root.querySelector("[data-pdf-search-clear]");
  let annotateBtn = root.querySelector("[data-pdf-annotate-page]");
  let annBadge = root.querySelector("[data-pdf-ann-badge]");
  let thumbsToggleBtn = root.querySelector("[data-pdf-thumbs-toggle]");
  let outlineToggleBtn = root.querySelector("[data-pdf-outline-toggle]");
  let textToggleBtn = root.querySelector("[data-pdf-text-toggle]");
  let scrollModeBtn = root.querySelector("[data-pdf-scroll-mode-toggle]");
  let moreTrigger = root.querySelector("[data-pdf-more-trigger]");
  let stopOverflowSync;
  let morePopover = root.querySelector("[data-pdf-more-popover]");
  let sepiaToggleBtn = root.querySelector("[data-pdf-sepia-toggle]");
  let copyLinkBtn = root.querySelector("[data-pdf-copy-link]");
  let moreResetBtn = root.querySelector("[data-pdf-more-reset]");
  let copyStatusEl = root.querySelector("[data-pdf-copy-status]");
  let restoreBanner = root.querySelector("[data-pdf-restore-banner]");
  let restoreTextEl = root.querySelector("[data-pdf-restore-text]");
  let resetProgressBtn = root.querySelector("[data-pdf-reset-progress]");
  let restoreDismissBtn = root.querySelector("[data-pdf-restore-dismiss]");
  let matchBar = root.querySelector("[data-pdf-match-bar]");

  let toolbar = root.querySelector("[data-pdf-toolbar]");
  if (!toolbar) {
    toolbar = document.createElement("div");
    toolbar.className = "pdf-viewer-toolbar";
    toolbar.setAttribute("data-pdf-toolbar", "");
    toolbar.setAttribute("role", "toolbar");
    toolbar.setAttribute("aria-label", "PDF 页面导航与缩放");

    const navGroup = document.createElement("div");
    navGroup.className = "pdf-viewer-nav";

    prevBtn = document.createElement("button");
    prevBtn.type = "button";
    prevBtn.className = "icon-button sm";
    prevBtn.setAttribute("data-pdf-prev", "");
    prevBtn.setAttribute("aria-label", "上一页");
    prevBtn.title = "上一页";
    prevBtn.append(makeSpriteIcon(spriteUrl, "i-chevron-left", "上一页"));

    const pageLabel = document.createElement("label");
    pageLabel.className = "pdf-viewer-page-field";
    const pageSpan = document.createElement("span");
    pageSpan.className = "visually-hidden";
    pageSpan.textContent = "页码";
    pageInput = document.createElement("input");
    pageInput.type = "number";
    pageInput.min = "1";
    pageInput.value = "1";
    pageInput.className = "pdf-viewer-page-input";
    pageInput.setAttribute("data-pdf-page-input", "");
    pageInput.setAttribute("aria-label", "当前页码");

    totalEl = document.createElement("span");
    totalEl.className = "pdf-viewer-page-total tabular";
    totalEl.setAttribute("data-pdf-page-total", "");
    totalEl.textContent = "/ —";

    pageLabel.append(pageSpan, pageInput, totalEl);

    nextBtn = document.createElement("button");
    nextBtn.type = "button";
    nextBtn.className = "icon-button sm";
    nextBtn.setAttribute("data-pdf-next", "");
    nextBtn.setAttribute("aria-label", "下一页");
    nextBtn.title = "下一页";
    nextBtn.append(makeSpriteIcon(spriteUrl, "i-chevron-right", "下一页"));

    navGroup.append(prevBtn, pageLabel, nextBtn);

    const zoomGroup = document.createElement("div");
    zoomGroup.className = "pdf-viewer-zoom";

    zoomOutBtn = document.createElement("button");
    zoomOutBtn.type = "button";
    zoomOutBtn.className = "icon-button sm";
    zoomOutBtn.setAttribute("data-pdf-zoom-out", "");
    zoomOutBtn.setAttribute("aria-label", "缩小 PDF");
    zoomOutBtn.title = "缩小";
    zoomOutBtn.append(makeSpriteIcon(spriteUrl, "i-minus", "−"));

    zoomLabel = document.createElement("span");
    zoomLabel.className = "pdf-viewer-zoom-label tabular";
    zoomLabel.setAttribute("data-pdf-zoom-label", "");
    zoomLabel.textContent = "100%";

    zoomInBtn = document.createElement("button");
    zoomInBtn.type = "button";
    zoomInBtn.className = "icon-button sm";
    zoomInBtn.setAttribute("data-pdf-zoom-in", "");
    zoomInBtn.setAttribute("aria-label", "放大 PDF");
    zoomInBtn.title = "放大";
    zoomInBtn.append(makeSpriteIcon(spriteUrl, "i-plus", "+"));

    zoomResetBtn = document.createElement("button");
    zoomResetBtn.type = "button";
    zoomResetBtn.className = "icon-button sm pdf-tb-secondary";
    zoomResetBtn.setAttribute("data-pdf-zoom-reset", "");
    zoomResetBtn.setAttribute("aria-pressed", "true");
    zoomResetBtn.setAttribute("aria-label", "适应宽度");
    zoomResetBtn.title = "适应宽度";
    zoomResetBtn.append(makeSpriteIcon(spriteUrl, "i-fit-width", "适应宽度"));

    zoomFitPageBtn = document.createElement("button");
    zoomFitPageBtn.type = "button";
    zoomFitPageBtn.className = "icon-button sm pdf-tb-secondary";
    zoomFitPageBtn.setAttribute("data-pdf-zoom-fit-page", "");
    zoomFitPageBtn.setAttribute("aria-pressed", "false");
    zoomFitPageBtn.setAttribute("aria-label", "适应整页");
    zoomFitPageBtn.title = "适应整页";
    zoomFitPageBtn.append(makeSpriteIcon(spriteUrl, "i-fit-page", "适应整页"));

    rotateCcwBtn = document.createElement("button");
    rotateCcwBtn.type = "button";
    rotateCcwBtn.className = "icon-button sm pdf-tb-secondary";
    rotateCcwBtn.setAttribute("data-pdf-rotate-ccw", "");
    rotateCcwBtn.setAttribute("aria-label", "逆时针旋转 90°");
    rotateCcwBtn.title = "逆时针旋转 90°";
    rotateCcwBtn.append(makeSpriteIcon(spriteUrl, "i-rotate-ccw", "↺"));

    rotateCwBtn = document.createElement("button");
    rotateCwBtn.type = "button";
    rotateCwBtn.className = "icon-button sm pdf-tb-secondary";
    rotateCwBtn.setAttribute("data-pdf-rotate-cw", "");
    rotateCwBtn.setAttribute("aria-label", "顺时针旋转 90°");
    rotateCwBtn.title = "顺时针旋转 90°";
    rotateCwBtn.append(makeSpriteIcon(spriteUrl, "i-rotate-cw", "↻"));

    zoomGroup.append(
      zoomOutBtn,
      zoomLabel,
      zoomInBtn,
      makeToolbarDivider("pdf-tb-secondary"),
      zoomResetBtn,
      zoomFitPageBtn,
      rotateCcwBtn,
      rotateCwBtn
    );

    searchForm = document.createElement("form");
    searchForm.className = "pdf-viewer-search";
    searchForm.setAttribute("role", "search");
    searchForm.setAttribute("aria-label", "文内查页");
    searchForm.setAttribute("data-pdf-search-form", "");

    searchInput = document.createElement("input");
    searchInput.type = "search";
    searchInput.className = "pdf-viewer-search-input";
    searchInput.setAttribute("data-pdf-search-input", "");
    searchInput.placeholder = "查页…";
    searchInput.setAttribute("aria-label", "文内查页");
    searchInput.autocomplete = "off";
    searchInput.maxLength = 200;

    searchSubmitBtn = document.createElement("button");
    searchSubmitBtn.type = "submit";
    searchSubmitBtn.className = "icon-button sm";
    searchSubmitBtn.setAttribute("data-pdf-search-submit", "");
    searchSubmitBtn.setAttribute("aria-label", "查页");
    searchSubmitBtn.title = "文内查页";
    searchSubmitBtn.append(makeSpriteIcon(spriteUrl, "i-search", "查页"));

    searchClearBtn = document.createElement("button");
    searchClearBtn.type = "button";
    searchClearBtn.className = "icon-button sm";
    searchClearBtn.setAttribute("data-pdf-search-clear", "");
    searchClearBtn.setAttribute("aria-label", "清除文内查页");
    searchClearBtn.title = "清除查页";
    searchClearBtn.append(makeSpriteIcon(spriteUrl, "i-x", "清除"));
    searchClearBtn.hidden = true;

    searchForm.append(searchInput, searchSubmitBtn, searchClearBtn);

    const actionsGroup = document.createElement("div");
    actionsGroup.className = "pdf-viewer-actions";

    if (allowAnnotate) {
      annotateBtn = document.createElement("button");
      annotateBtn.type = "button";
      annotateBtn.className = "icon-button sm pdf-tb-secondary";
      annotateBtn.setAttribute("data-pdf-annotate-page", "");
      annotateBtn.setAttribute("aria-label", "批注当前页");
      annotateBtn.title = "批注当前页";
      annotateBtn.append(makeSpriteIcon(spriteUrl, "i-message-square", "批注当前页"));
      actionsGroup.append(annotateBtn);
    }

    if (!previewIsShare) {
      const hasInPageAnnotations = Boolean(
        !isFragment &&
          !root.closest("dialog") &&
          (document.getElementById("sec-annotations") || document.getElementById("annotations-section"))
      );
      if (hasInPageAnnotations) {
        annBadge = document.createElement("button");
        annBadge.type = "button";
        annBadge.setAttribute("aria-pressed", "false");
      } else if (detailUrl) {
        annBadge = document.createElement("a");
        annBadge.href = `${detailUrl}#sec-annotations`;
      } else {
        annBadge = document.createElement("span");
      }
      annBadge.className = "pdf-ann-badge tabular";
      annBadge.setAttribute("data-pdf-ann-badge", "");
      annBadge.hidden = true;
      actionsGroup.append(annBadge);
    }

    thumbsToggleBtn = document.createElement("button");
    thumbsToggleBtn.type = "button";
    thumbsToggleBtn.className = "icon-button sm pdf-tb-secondary";
    thumbsToggleBtn.setAttribute("data-pdf-thumbs-toggle", "");
    thumbsToggleBtn.setAttribute("aria-expanded", "false");
    thumbsToggleBtn.setAttribute("aria-controls", thumbsDrawerId);
    thumbsToggleBtn.setAttribute("aria-label", "缩略图");
    thumbsToggleBtn.title = "缩略图";
    thumbsToggleBtn.append(makeSpriteIcon(spriteUrl, "i-grid", "缩略图"));
    actionsGroup.append(thumbsToggleBtn);

    outlineToggleBtn = document.createElement("button");
    outlineToggleBtn.type = "button";
    outlineToggleBtn.className = "icon-button sm pdf-tb-secondary";
    outlineToggleBtn.setAttribute("data-pdf-outline-toggle", "");
    outlineToggleBtn.setAttribute("aria-expanded", "false");
    outlineToggleBtn.setAttribute("aria-controls", outlineDrawerId);
    outlineToggleBtn.setAttribute("aria-label", "目录");
    outlineToggleBtn.title = "目录";
    outlineToggleBtn.append(makeSpriteIcon(spriteUrl, "i-list", "目录"));
    outlineToggleBtn.hidden = true;
    actionsGroup.append(outlineToggleBtn);

    textToggleBtn = document.createElement("button");
    textToggleBtn.type = "button";
    textToggleBtn.className = "icon-button sm pdf-tb-secondary";
    textToggleBtn.setAttribute("data-pdf-text-toggle", "");
    textToggleBtn.setAttribute("aria-expanded", "false");
    textToggleBtn.setAttribute("aria-controls", textDrawerId);
    textToggleBtn.setAttribute("aria-label", "页文摘录");
    textToggleBtn.title = "页文摘录";
    textToggleBtn.append(makeSpriteIcon(spriteUrl, "i-text", "页文摘录"));
    actionsGroup.append(textToggleBtn);

    scrollModeBtn = document.createElement("button");
    scrollModeBtn.type = "button";
    scrollModeBtn.className = "icon-button sm pdf-tb-secondary";
    scrollModeBtn.setAttribute("data-pdf-scroll-mode-toggle", "");
    scrollModeBtn.setAttribute("aria-pressed", "false");
    scrollModeBtn.setAttribute("aria-label", "切换为连续滚动模式");
    scrollModeBtn.title = "切换为连续滚动模式";
    scrollModeBtn.append(makeSpriteIcon(spriteUrl, "i-scroll", "连续滚动"));
    actionsGroup.append(scrollModeBtn);

    const moreWrap = document.createElement("span");
    moreWrap.className = "pdf-more-wrap";

    moreTrigger = document.createElement("button");
    moreTrigger.type = "button";
    moreTrigger.className = "icon-button sm pdf-more-trigger";
    moreTrigger.setAttribute("command", "toggle-popover");
    moreTrigger.setAttribute("commandfor", popoverId);
    moreTrigger.setAttribute("data-popover-trigger", popoverId);
    moreTrigger.setAttribute("data-pdf-more-trigger", "");
    moreTrigger.setAttribute("aria-expanded", "false");
    moreTrigger.setAttribute("aria-controls", popoverId);
    moreTrigger.setAttribute("aria-label", "更多阅读器操作");
    moreTrigger.title = "更多阅读器操作";
    moreTrigger.append(makeSpriteIcon(spriteUrl, "i-more-horizontal", "更多"));

    morePopover = document.createElement("div");
    morePopover.id = popoverId;
    morePopover.className = "action-popover pdf-more-popover";
    morePopover.setAttribute("data-anchored-popover", "");
    morePopover.setAttribute("data-pdf-more-popover", "");
    morePopover.setAttribute("popover", "auto");
    morePopover.setAttribute("aria-label", "更多阅读器操作");

    const mobileOverflowItems = [];
    const isMobileToolbarViewport = () =>
      typeof window !== "undefined" &&
      typeof window.matchMedia === "function" &&
      window.matchMedia("(max-width: 47.999rem)").matches;
    const syncMobileOverflowItems = () => {
      const showMobile = isMobileToolbarViewport();
      for (const el of mobileOverflowItems) {
        el.hidden = !showMobile;
      }
    };

    const addOverflowProxy = (label, targetBtn) => {
      if (!targetBtn) return;
      const item = document.createElement("button");
      item.type = "button";
      item.className = "action-popover-item pdf-mobile-only-item";
      item.textContent = label;
      item.hidden = !isMobileToolbarViewport();
      item.addEventListener("click", () => {
        if (typeof morePopover.hidePopover === "function") {
          try {
            morePopover.hidePopover();
          } catch (_e) {}
        }
        targetBtn.click();
      });
      mobileOverflowItems.push(item);
      morePopover.append(item);
    };

    sepiaToggleBtn = document.createElement("button");
    sepiaToggleBtn.type = "button";
    sepiaToggleBtn.className = "action-popover-item";
    sepiaToggleBtn.setAttribute("data-pdf-sepia-toggle", "");
    sepiaToggleBtn.setAttribute("aria-pressed", "false");
    sepiaToggleBtn.textContent = "护眼纸面";

    copyLinkBtn = document.createElement("button");
    copyLinkBtn.type = "button";
    copyLinkBtn.className = "action-popover-item";
    copyLinkBtn.setAttribute("data-pdf-copy-link", "");
    copyLinkBtn.title = "复制当前页链接";
    copyLinkBtn.textContent = "复制本页链接";

    moreResetBtn = document.createElement("button");
    moreResetBtn.type = "button";
    moreResetBtn.className = "action-popover-item";
    moreResetBtn.setAttribute("data-pdf-more-reset", "");
    moreResetBtn.title = "清除阅读进度并回到第 1 页";
    moreResetBtn.textContent = "回到第 1 页";

    morePopover.append(sepiaToggleBtn, copyLinkBtn, moreResetBtn);
    addOverflowProxy("适应宽度", zoomResetBtn);
    addOverflowProxy("适应整页", zoomFitPageBtn);
    addOverflowProxy("顺时针旋转 90°", rotateCwBtn);
    addOverflowProxy("逆时针旋转 90°", rotateCcwBtn);
    if (allowAnnotate) addOverflowProxy("批注当前页", annotateBtn);
    addOverflowProxy("缩略图", thumbsToggleBtn);
    addOverflowProxy("页文摘录", textToggleBtn);
    addOverflowProxy("连续滚动", scrollModeBtn);
    if (typeof window !== "undefined" && typeof window.matchMedia === "function") {
      const mql = window.matchMedia("(max-width: 47.999rem)");
      if (typeof mql.addEventListener === "function") {
        mql.addEventListener("change", syncMobileOverflowItems);
        stopOverflowSync = () => mql.removeEventListener("change", syncMobileOverflowItems);
      }
    }
    moreTrigger.addEventListener("click", syncMobileOverflowItems);
    moreWrap.append(moreTrigger, morePopover);

    copyStatusEl = document.createElement("span");
    copyStatusEl.className = "pdf-viewer-copy-status copy-status";
    copyStatusEl.setAttribute("data-pdf-copy-status", "");
    copyStatusEl.setAttribute("role", "status");
    copyStatusEl.setAttribute("aria-live", "polite");

    actionsGroup.append(moreWrap, copyStatusEl);

    statusEl = document.createElement("span");
    statusEl.className = "pdf-viewer-status visually-hidden";
    statusEl.setAttribute("data-pdf-status", "");
    statusEl.setAttribute("aria-live", "polite");
    statusEl.textContent = "正在加载 PDF…";

    toolbar.append(
      navGroup,
      makeToolbarDivider(),
      zoomGroup,
      makeToolbarDivider(),
      searchForm,
      makeToolbarDivider("pdf-tb-secondary"),
      actionsGroup,
      statusEl
    );
    root.prepend(toolbar);
  }

  if (!restoreBanner) {
    restoreBanner = document.createElement("div");
    restoreBanner.className = "pdf-restore-banner";
    restoreBanner.setAttribute("data-pdf-restore-banner", "");
    restoreBanner.setAttribute("role", "status");
    restoreBanner.hidden = true;

    restoreTextEl = document.createElement("span");
    restoreTextEl.className = "pdf-restore-text";
    restoreTextEl.setAttribute("data-pdf-restore-text", "");

    const restoreActions = document.createElement("div");
    restoreActions.className = "pdf-restore-actions";

    resetProgressBtn = document.createElement("button");
    resetProgressBtn.type = "button";
    resetProgressBtn.className = "button sm ghost";
    resetProgressBtn.setAttribute("data-pdf-reset-progress", "");
    resetProgressBtn.setAttribute("aria-label", "回到第 1 页（清除阅读进度）");
    resetProgressBtn.textContent = "回到第 1 页";

    restoreDismissBtn = document.createElement("button");
    restoreDismissBtn.type = "button";
    restoreDismissBtn.className = "icon-button pdf-restore-dismiss";
    restoreDismissBtn.setAttribute("data-pdf-restore-dismiss", "");
    restoreDismissBtn.setAttribute("aria-label", "关闭提示");
    restoreDismissBtn.append(makeSpriteIcon(spriteUrl, "i-x", "关闭"));

    restoreActions.append(resetProgressBtn, restoreDismissBtn);
    restoreBanner.append(restoreTextEl, restoreActions);
    toolbar.after(restoreBanner);
  }

  if (!matchBar) {
    matchBar = document.createElement("div");
    matchBar.className = "pdf-viewer-match-bar";
    matchBar.setAttribute("data-pdf-match-bar", "");
    matchBar.setAttribute("role", "region");
    matchBar.setAttribute("aria-label", "文内关键词命中页码");
    matchBar.hidden = true;
    restoreBanner.after(matchBar);
  }

  if (!stageEl) {
    stageEl = document.createElement("div");
    stageEl.className = "pdf-viewer-stage";
    stageEl.setAttribute("data-pdf-stage", "");
    root.append(stageEl);
  }

  if (!thumbsDrawer) {
    thumbsDrawer = document.createElement("aside");
    thumbsDrawer.id = thumbsDrawerId;
    thumbsDrawer.className = "pdf-thumbs-drawer";
    thumbsDrawer.setAttribute("data-pdf-thumbs-drawer", "");
    thumbsDrawer.setAttribute("aria-label", "页面缩略图");
    thumbsDrawer.tabIndex = -1;
    thumbsDrawer.hidden = true;
    stageEl.append(thumbsDrawer);
  }

  if (!outlineDrawer) {
    outlineDrawer = document.createElement("aside");
    outlineDrawer.id = outlineDrawerId;
    outlineDrawer.className = "pdf-outline-drawer";
    outlineDrawer.setAttribute("data-pdf-outline-drawer", "");
    outlineDrawer.setAttribute("aria-label", "文档目录大纲");
    outlineDrawer.hidden = true;
    stageEl.append(outlineDrawer);
  }

  if (!canvasWrap) {
    canvasWrap = document.createElement("div");
    canvasWrap.className = "pdf-viewer-canvas-wrap";
    canvasWrap.setAttribute("data-pdf-canvas-wrap", "");
    canvasWrap.tabIndex = 0;
    canvasWrap.setAttribute("role", "region");
    canvasWrap.setAttribute("aria-label", "PDF 页面画布");
    stageEl.append(canvasWrap);
  } else if (canvasWrap.parentElement !== stageEl) {
    stageEl.append(canvasWrap);
  }

  if (!pageLayer) {
    pageLayer = document.createElement("div");
    pageLayer.className = "pdf-viewer-page-layer";
    pageLayer.setAttribute("data-pdf-page-layer", "");
    canvasWrap.append(pageLayer);
  } else if (pageLayer.parentElement !== canvasWrap) {
    canvasWrap.append(pageLayer);
  }

  if (!canvas) {
    canvas = document.createElement("canvas");
    canvas.className = "pdf-viewer-canvas";
    canvas.setAttribute("data-pdf-canvas", "");
    pageLayer.append(canvas);
  } else if (canvas.parentElement !== pageLayer) {
    pageLayer.append(canvas);
  }

  if (!overlayCanvas) {
    overlayCanvas = document.createElement("canvas");
    overlayCanvas.className = "pdf-viewer-overlay-canvas";
    overlayCanvas.setAttribute("data-pdf-overlay-canvas", "");
    overlayCanvas.setAttribute("aria-hidden", "true");
    pageLayer.append(overlayCanvas);
  } else if (overlayCanvas.parentElement !== pageLayer) {
    pageLayer.append(overlayCanvas);
  }

  if (!textDrawer) {
    textDrawer = document.createElement("aside");
    textDrawer.id = textDrawerId;
    textDrawer.className = "pdf-text-drawer";
    textDrawer.setAttribute("data-pdf-text-drawer", "");
    textDrawer.setAttribute("aria-label", "当前页文字摘录");
    textDrawer.tabIndex = -1;
    textDrawer.hidden = true;

    const head = document.createElement("div");
    head.className = "pdf-text-drawer-head";

    textTitleEl = document.createElement("strong");
    textTitleEl.setAttribute("data-pdf-text-title", "");
    textTitleEl.textContent = "第 1 页文字摘录";

    textCloseBtn = document.createElement("button");
    textCloseBtn.type = "button";
    textCloseBtn.className = "icon-button pdf-text-close";
    textCloseBtn.setAttribute("data-pdf-text-close", "");
    textCloseBtn.setAttribute("aria-label", "关闭页文摘录");
    textCloseBtn.append(makeSpriteIcon(spriteUrl, "i-x", "关闭"));

    head.append(textTitleEl, textCloseBtn);

    const actions = document.createElement("div");
    actions.className = "pdf-text-drawer-actions";

    textCopyBtn = document.createElement("button");
    textCopyBtn.type = "button";
    textCopyBtn.className = "button sm secondary";
    textCopyBtn.setAttribute("data-pdf-text-copy", "");
    textCopyBtn.textContent = "复制本页文本";

    textStatusEl = document.createElement("span");
    textStatusEl.className = "pdf-text-copy-status copy-status";
    textStatusEl.setAttribute("data-pdf-text-status", "");
    textStatusEl.setAttribute("role", "status");
    textStatusEl.setAttribute("aria-live", "polite");

    if (allowAnnotate && !previewIsShare) {
      textQuoteBtn = document.createElement("button");
      textQuoteBtn.type = "button";
      textQuoteBtn.className = "button sm primary";
      textQuoteBtn.setAttribute("data-pdf-text-quote", "");
      textQuoteBtn.textContent = "引用为本页批注";
      actions.append(textCopyBtn, textQuoteBtn, textStatusEl);
    } else {
      actions.append(textCopyBtn, textStatusEl);
    }

    textBody = document.createElement("textarea");
    textBody.readOnly = true;
    textBody.className = "pdf-text-drawer-body";
    textBody.setAttribute("data-pdf-text-body", "");
    textBody.setAttribute("aria-label", "当前页提取文本");

    textDrawer.append(head, actions, textBody);
    stageEl.append(textDrawer);
  }

  if (!root.hasAttribute("tabindex")) {
    root.tabIndex = -1;
  }

  return {
    popoverId,
    toolbar,
    restoreBanner,
    restoreTextEl,
    resetProgressBtn,
    restoreDismissBtn,
    matchBar,
    stageEl,
    thumbsDrawer,
    thumbsToggleBtn,
    outlineDrawer,
    outlineToggleBtn,
    textDrawer,
    textToggleBtn,
    textTitleEl,
    textCopyBtn,
    textQuoteBtn,
    textStatusEl,
    textCloseBtn,
    textBody,
    scrollModeBtn,
    canvasWrap,
    pageLayer,
    canvas,
    overlayCanvas,
    prevBtn,
    nextBtn,
    pageInput,
    totalEl,
    zoomOutBtn,
    zoomInBtn,
    zoomResetBtn,
    zoomFitPageBtn,
    zoomLabel,
    rotateCcwBtn,
    rotateCwBtn,
    statusEl,
    searchForm,
    searchInput,
    searchSubmitBtn,
    searchClearBtn,
    annotateBtn,
    annBadge,
    moreTrigger,
    stopOverflowSync,
    morePopover,
    sepiaToggleBtn,
    copyLinkBtn,
    moreResetBtn,
    copyStatusEl,
    spriteUrl,
  };
}

export function mountPdfViewer(root) {
  if (!root || root.dataset.pdfViewerMounted === "1") return null;
  const pdfUrl = root.dataset.pdfUrl || "";
  if (!pdfUrl) return null;
  root.dataset.pdfViewerMounted = "1";

  const instanceId = ++viewerInstanceSeq;
  const previewIsShare = root.dataset.previewIsShare === "1";
  const isFragment = root.dataset.isFragment === "1";
  const detailUrl = (root.dataset.detailUrl || "").trim();
  const controls = ensureControls(root, instanceId, { previewIsShare, isFragment, detailUrl });
  const fallbackFrame = root.querySelector("[data-pdf-fallback]");
  const pdfjsModuleUrl = root.dataset.pdfjsUrl || new URL("./pdf.min.mjs", import.meta.url).href;
  const workerModuleUrl = root.dataset.workerUrl || new URL("./pdf.worker.min.mjs", import.meta.url).href;
  const cmapsUrl = root.dataset.cmapsUrl || new URL("./cmaps/", import.meta.url).href;
  const pageMatchesUrl = previewIsShare ? "" : (root.dataset.pageMatchesUrl || "").trim();
  const progressUrl = previewIsShare ? "" : (root.dataset.progressUrl || "").trim();
  const materialId = (root.dataset.materialId || "").trim();
  const versionId = (root.dataset.versionId || "").trim();
  const initialQuery = (root.dataset.initialQuery || "").trim().slice(0, 200);
  const storageKey =
    !previewIsShare && materialId && versionId ? `${POS_KEY_PREFIX}m${materialId}:v${versionId}` : "";
  const annotationPageCounts = previewIsShare
    ? {}
    : parseAnnotationPageCounts(root.dataset.annotationPages || "");
  const popoverRuleKey = `pdf-more-popover:${controls.popoverId}`;
  const singleLayerRuleKey = `pdf-single-layer:${instanceId}`;
  const continuousDefaultRuleKey = `pdf-continuous-default:${instanceId}`;
  const continuousCustomRuleKeys = new Set();
  const inDialog = Boolean(root.closest("dialog"));

  const findFallbackBar = () => {
    if (inDialog) {
      return root.closest("dialog")?.querySelector("[data-pdf-fallback-bar]") || null;
    }
    const scope = root.closest(".inline-preview-panel, [data-preview-workspace], #preview-section");
    return scope?.querySelector("[data-pdf-fallback-bar]") || document.querySelector("[data-pdf-fallback-bar]");
  };

  const readSavedProgress = () => {
    if (previewIsShare || !storageKey) return null;
    try {
      const raw = window.localStorage.getItem(storageKey);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== "object") return null;
      const pageNum = parsePositiveInt(parsed.page);
      const parsedScale = Number.parseFloat(String(parsed.scale ?? ""));
      const tsNum = Number.parseInt(String(parsed.ts ?? "0"), 10);
      return {
        page: pageNum,
        scale: Number.isFinite(parsedScale) ? clampScale(parsedScale) : null,
        ts: Number.isFinite(tsNum) && tsNum > 0 ? tsNum : 0,
      };
    } catch {
      return null;
    }
  };

  const readServerProgress = () => {
    if (previewIsShare) return null;
    const serverLastVersionId = (root.dataset.initialLastVersionId || "").trim();
    if (versionId && serverLastVersionId && serverLastVersionId !== versionId) {
      return null;
    }
    const serverPage = parsePositiveInt(root.dataset.initialLastPage);
    if (serverPage === null) return null;
    const rawScale = (root.dataset.initialLastScale || "").trim();
    let parsedScale = null;
    let parsedFitMode = "width";
    if (rawScale === "page-width" || rawScale === "auto") {
      parsedFitMode = "width";
      parsedScale = 1;
    } else if (rawScale) {
      const num = Number.parseFloat(rawScale);
      if (Number.isFinite(num)) {
        parsedScale = clampScale(num);
      }
    }
    const serverTs = Number.parseInt(root.dataset.initialProgressTs || "0", 10);
    return {
      page: serverPage,
      scale: parsedScale,
      fitMode: parsedFitMode,
      ts: Number.isFinite(serverTs) && serverTs > 0 ? serverTs : 0,
    };
  };

  const hashPage = inDialog ? null : parsePageFromLocationHash();
  const attrPage = parsePositiveInt(root.dataset.initialPage);
  const savedProgress = readSavedProgress();
  const serverProgress = readServerProgress();

  let disposed = false;
  let hasDispatchedReady = false;
  let pdfjsLib = null;
  let moduleWorker = null;
  let pdfWorker = null;
  let loadingTask = null;
  let pdfDoc = null;
  let currentPage = hashPage || attrPage || 1;
  let userScale = 1;
  let fitMode = "width";
  let rotation = 0;
  let scrollMode = "single";
  let activeRenderTask = null;
  let renderSeq = 0;
  let lastRenderedClientWidth = 0;

  let activeQuery = initialQuery;
  let activeMatches = [];
  let matchFetchState = "idle";
  let searchAbortCtrl = null;
  let searchSeq = 0;
  let resizeTimer = null;
  let resizeObserver = null;
  let popoverSyncListener = null;
  let popoverSyncRaf = 0;
  let outlineButtons = [];

  const textContentCache = new Map();
  let textDrawerLoadSeq = 0;

  // Thumbnail state
  let thumbsBuilt = false;
  let thumbObserver = null;
  const thumbItems = new Map();
  const thumbRenderTasks = new Map();

  // Continuous scroll state
  let slotObserver = null;
  const slotMap = new Map();
  const slotRenderTasks = new Map();
  const visibleSlotPages = new Set();
  let suppressScrollSyncUntil = 0;
  let continuousScrollRaf = 0;

  // Reading progress sync state
  let serverSyncTimer = null;
  let hasPendingSync = false;
  let lastSyncedSignature = "";

  const serializedScaleForServer = () => {
    if (fitMode === "width" && Math.abs(userScale - 1) < 0.01) {
      return "page-width";
    }
    return String(clampScale(userScale));
  };

  const sendProgressToServer = ({ keepalive = false, pageOverride = null, scaleOverride = null } = {}) => {
    if (previewIsShare || !progressUrl || !versionId || disposed) return;
    const pageToSend = pageOverride ?? currentPage;
    const scaleToSend = scaleOverride ?? serializedScaleForServer();
    if (!Number.isFinite(pageToSend) || pageToSend < 1) return;
    const signature = `${pageToSend}:${scaleToSend}:${versionId}`;
    if (signature === lastSyncedSignature && !hasPendingSync) return;
    const csrfToken = getCsrfTokenLocal();
    const headers = {
      "Content-Type": "application/json",
      "X-Requested-With": "XMLHttpRequest",
    };
    if (csrfToken) {
      headers["X-CSRFToken"] = csrfToken;
    }
    hasPendingSync = false;
    lastSyncedSignature = signature;
    try {
      void fetch(progressUrl, {
        method: "POST",
        credentials: "same-origin",
        keepalive,
        headers,
        body: JSON.stringify({
          page: pageToSend,
          scale: scaleToSend,
          version_id: Number.parseInt(versionId, 10),
        }),
      }).catch(() => {
        // Ignore transient offline sync errors; localStorage retains state
      });
    } catch {
      // Ignore fetch errors
    }
  };

  const scheduleServerSync = () => {
    if (previewIsShare || !progressUrl || !versionId || disposed) return;
    hasPendingSync = true;
    if (serverSyncTimer !== null) {
      clearTimeout(serverSyncTimer);
    }
    serverSyncTimer = setTimeout(() => {
      serverSyncTimer = null;
      sendProgressToServer({ keepalive: false });
    }, SERVER_SYNC_DEBOUNCE_MS);
  };

  const handlePageHideSync = () => {
    if (previewIsShare || !hasPendingSync || !pdfDoc) return;
    if (serverSyncTimer !== null) {
      clearTimeout(serverSyncTimer);
      serverSyncTimer = null;
    }
    sendProgressToServer({ keepalive: true });
  };
  window.addEventListener("pagehide", handlePageHideSync);

  const applyPaperTone = (tone, { persist = false, broadcast = false } = {}) => {
    const normalized = tone === "eyecare" ? "eyecare" : "standard";
    const isEyecare = normalized === "eyecare";
    root.classList.toggle("is-eyecare-paper", isEyecare);
    root.dataset.paperTone = normalized;
    if (controls.sepiaToggleBtn) {
      controls.sepiaToggleBtn.setAttribute("aria-pressed", String(isEyecare));
      controls.sepiaToggleBtn.classList.toggle("is-active", isEyecare);
    }
    if (persist) {
      persistPaperTone(normalized);
    }
    if (broadcast) {
      document.dispatchEvent(
        new CustomEvent("teaminfo:pdf-paper-tone-change", {
          detail: { tone: normalized, source: root },
        })
      );
    }
  };

  applyPaperTone(readSavedPaperTone(), { persist: false, broadcast: false });

  const handleToneSync = (event) => {
    if (disposed || event?.detail?.source === root) return;
    applyPaperTone(event?.detail?.tone, { persist: false, broadcast: false });
  };
  document.addEventListener("teaminfo:pdf-paper-tone-change", handleToneSync);

  const saveProgress = () => {
    if (previewIsShare || !storageKey || !pdfDoc || disposed) return;
    const payload = JSON.stringify({
      page: currentPage,
      scale: clampScale(userScale),
      ts: Date.now(),
    });
    try {
      window.localStorage.setItem(storageKey, payload);
      enforceLocalProgressCap(storageKey, MAX_LOCAL_PROGRESS_KEYS);
    } catch {
      enforceLocalProgressCap(storageKey, Math.max(10, MAX_LOCAL_PROGRESS_KEYS - 10));
      try {
        window.localStorage.setItem(storageKey, payload);
      } catch {
        // Ignore storage quota or private mode errors
      }
    }
    scheduleServerSync();
  };

  const clearSavedProgress = () => {
    if (previewIsShare || !storageKey) return;
    try {
      window.localStorage.removeItem(storageKey);
    } catch {
      // Ignore storage errors
    }
    if (serverSyncTimer !== null) {
      clearTimeout(serverSyncTimer);
      serverSyncTimer = null;
    }
    hasPendingSync = false;
    if (progressUrl && versionId) {
      hasPendingSync = true;
      sendProgressToServer({ keepalive: false, pageOverride: 1, scaleOverride: "page-width" });
    }
  };

  const setStatus = (msg) => {
    if (!disposed && controls.statusEl) controls.statusEl.textContent = msg;
  };

  const hideRestoreBanner = () => {
    if (controls.restoreBanner) controls.restoreBanner.hidden = true;
  };

  const getPageTextContent = async (page) => {
    const pNum = page.pageNumber;
    if (textContentCache.has(pNum)) {
      const cached = textContentCache.get(pNum);
      textContentCache.delete(pNum);
      textContentCache.set(pNum, cached);
      return cached;
    }
    const content = await page.getTextContent();
    if (textContentCache.size >= 30) {
      const oldestKey = textContentCache.keys().next().value;
      if (oldestKey !== undefined) textContentCache.delete(oldestKey);
    }
    textContentCache.set(pNum, content);
    return content;
  };

  const syncAnnotationBadge = () => {
    const badge = controls.annBadge;
    if (!badge || previewIsShare) return;
    const count = Number(annotationPageCounts[String(currentPage)] || 0);
    if (!Number.isFinite(count) || count <= 0) {
      badge.hidden = true;
      badge.textContent = "";
      return;
    }
    badge.hidden = false;
    badge.textContent = `本页批注 ${count}`;
    badge.title = `第 ${currentPage} 页有 ${count} 条批注`;
    const isBtnBadge = String(badge.tagName || "").toUpperCase() === "BUTTON";
    const isAnchorBadge =
      typeof HTMLAnchorElement !== "undefined"
        ? badge instanceof HTMLAnchorElement
        : String(badge.tagName || "").toUpperCase() === "A";
    if (isBtnBadge) {
      badge.setAttribute("aria-label", `本页批注 ${count}，筛选第 ${currentPage} 页批注`);
    } else if (isAnchorBadge) {
      const hasInPageAnnotations = Boolean(
        !isFragment &&
          !inDialog &&
          (document.getElementById("sec-annotations") || document.getElementById("annotations-section"))
      );
      if (hasInPageAnnotations) {
        badge.setAttribute("href", "#sec-annotations");
      } else if (detailUrl) {
        try {
          const targetUrl = new URL(detailUrl, window.location.origin);
          targetUrl.searchParams.set("page", String(currentPage));
          targetUrl.hash = "sec-annotations";
          badge.setAttribute("href", `${targetUrl.pathname}${targetUrl.search}${targetUrl.hash}`);
        } catch {
          badge.setAttribute("href", `${detailUrl}#sec-annotations`);
        }
      }
    }
  };

  const syncThumbsSelection = () => {
    if (!thumbsBuilt) return;
    thumbItems.forEach((entry, pageNum) => {
      const isCurrent = pageNum === currentPage;
      entry.button.classList.toggle("is-active", isCurrent);
      if (isCurrent) {
        entry.button.setAttribute("aria-current", "true");
      } else {
        entry.button.removeAttribute("aria-current");
      }
    });
  };

  const syncControls = () => {
    const total = pdfDoc ? pdfDoc.numPages : 0;
    if (controls.totalEl) {
      controls.totalEl.textContent = total ? `/ ${total}` : "/ —";
    }
    if (controls.pageInput) {
      if (total) controls.pageInput.max = String(total);
      controls.pageInput.value = String(currentPage);
    }
    if (controls.prevBtn) controls.prevBtn.disabled = !pdfDoc || currentPage <= 1;
    if (controls.nextBtn) controls.nextBtn.disabled = !pdfDoc || currentPage >= total;
    if (controls.zoomLabel) {
      controls.zoomLabel.textContent = `${Math.round(userScale * 100)}%`;
    }
    if (controls.zoomResetBtn) {
      const isFitWidth = fitMode === "width" && Math.abs(userScale - 1) < 0.01;
      controls.zoomResetBtn.setAttribute("aria-pressed", String(isFitWidth));
      controls.zoomResetBtn.classList.toggle("is-active", isFitWidth);
    }
    if (controls.zoomFitPageBtn) {
      const isFitPage = fitMode === "page";
      controls.zoomFitPageBtn.setAttribute("aria-pressed", String(isFitPage));
      controls.zoomFitPageBtn.classList.toggle("is-active", isFitPage);
    }
    if (controls.scrollModeBtn) {
      const isCont = scrollMode === "continuous";
      controls.scrollModeBtn.setAttribute("aria-pressed", String(isCont));
      controls.scrollModeBtn.classList.toggle("is-active", isCont);
      const label = isCont ? "切换为单页模式" : "切换为连续滚动模式";
      controls.scrollModeBtn.setAttribute("aria-label", label);
      controls.scrollModeBtn.title = label;
    }
    syncAnnotationBadge();
  };

  const syncMatchBarSelection = () => {
    const bar = controls.matchBar;
    if (!bar || bar.hidden) return;
    const pills = Array.from(bar.querySelectorAll("[data-pdf-match-page]"));
    pills.forEach((pill) => {
      const p = Number.parseInt(pill.getAttribute("data-pdf-match-page") || "", 10);
      const isCurrent = p === currentPage;
      pill.classList.toggle("is-active", isCurrent);
      if (isCurrent) {
        pill.setAttribute("aria-current", "true");
      } else {
        pill.removeAttribute("aria-current");
      }
    });
    const onlySamePage =
      activeMatches.length === 1 && Number(activeMatches[0]?.page_number) === currentPage;
    const prevMatchBtn = bar.querySelector("[data-pdf-match-prev]");
    const nextMatchBtn = bar.querySelector("[data-pdf-match-next]");
    if (prevMatchBtn) prevMatchBtn.disabled = activeMatches.length === 0 || onlySamePage;
    if (nextMatchBtn) nextMatchBtn.disabled = activeMatches.length === 0 || onlySamePage;

    const snippetEl = bar.querySelector("[data-pdf-match-snippet]");
    if (snippetEl) {
      const currentMatch = activeMatches.find((m) => Number(m?.page_number) === currentPage);
      const snippetText = (currentMatch?.snippet || "").trim();
      snippetEl.textContent = snippetText;
      snippetEl.hidden = !snippetText;
    }
  };

  const findPrevMatchPage = () => {
    if (!activeMatches.length) return null;
    for (let i = activeMatches.length - 1; i >= 0; i -= 1) {
      const p = Number(activeMatches[i].page_number);
      if (p < currentPage) return p;
    }
    return Number(activeMatches[activeMatches.length - 1].page_number);
  };

  const findNextMatchPage = () => {
    if (!activeMatches.length) return null;
    for (let i = 0; i < activeMatches.length; i += 1) {
      const p = Number(activeMatches[i].page_number);
      if (p > currentPage) return p;
    }
    return Number(activeMatches[0].page_number);
  };

  const computeEffectiveScale = (baseViewport) => {
    const liveClientWidth = controls.canvasWrap?.clientWidth || 0;
    const wrapWidth = liveClientWidth > 0 ? Math.max(180, liveClientWidth - 24) : 696;
    const fitWidthScale = wrapWidth / Math.max(1, baseViewport.width);
    let fitScale = fitWidthScale;
    if (fitMode === "page") {
      const liveHeight = controls.canvasWrap?.clientHeight || 0;
      const wrapHeight = Math.max(
        260,
        (liveHeight > 220 ? liveHeight : Math.round(window.innerHeight * 0.65)) - 24
      );
      const fitHeightScale = wrapHeight / Math.max(1, baseViewport.height);
      fitScale = Math.min(fitWidthScale, fitHeightScale);
    }
    return {
      effectiveScale: Math.max(0.4, Math.min(3.5, fitScale * userScale)),
      liveClientWidth,
    };
  };

  const drawPageHighlights = async (page, viewport, overlayCanvas, outputScale, isStaleFn) => {
    if (!overlayCanvas || disposed || isStaleFn()) return;
    const octx = overlayCanvas.getContext("2d");
    if (!octx) return;
    octx.setTransform(1, 0, 0, 1, 0, 0);
    octx.clearRect(0, 0, overlayCanvas.width, overlayCanvas.height);

    const tokens = extractSearchTokens(activeQuery);
    if (!tokens.length || !overlayCanvas.width || !overlayCanvas.height) return;

    let textContent;
    try {
      textContent = await getPageTextContent(page);
    } catch {
      return;
    }
    if (disposed || isStaleFn()) return;

    const items = Array.isArray(textContent?.items) ? textContent.items : [];
    if (!items.length) return;

    octx.setTransform(outputScale, 0, 0, outputScale, 0, 0);
    octx.fillStyle = "rgba(255, 212, 0, 0.38)";
    octx.strokeStyle = "rgba(217, 119, 6, 0.72)";
    octx.lineWidth = 1;

    let rectCount = 0;
    for (const item of items) {
      if (rectCount >= MAX_HIGHLIGHT_RECTS) break;
      const str = typeof item?.str === "string" ? item.str : "";
      if (!str || !Array.isArray(item.transform) || item.transform.length < 6) continue;
      const ranges = findMatchRangesInText(str, tokens);
      if (!ranges.length) continue;

      const tx = pdfjsLib.Util.transform(viewport.transform, item.transform);
      const bx = tx[4];
      const by = tx[5];
      const baseLen = Math.hypot(tx[0], tx[1]);
      const ascLen = Math.hypot(tx[2], tx[3]);
      const fontH = ascLen || baseLen || Math.max(8, (item.height || 12) * viewport.scale);
      const ux = baseLen > 0 ? tx[0] / baseLen : 1;
      const uy = baseLen > 0 ? tx[1] / baseLen : 0;
      const vx = ascLen > 0 ? tx[2] / ascLen : 0;
      const vy = ascLen > 0 ? tx[3] / ascLen : -1;
      const itemWidthPx = Math.max(0, (item.width || 0) * viewport.scale) || baseLen * str.length * 0.55;

      for (const [startIdx, endIdx] of ranges) {
        if (rectCount >= MAX_HIGHLIGHT_RECTS) break;
        const startFrac = startIdx / str.length;
        const endFrac = endIdx / str.length;
        const rx = startFrac * itemWidthPx;
        const rw = Math.max(4, (endFrac - startFrac) * itemWidthPx);

        octx.save();
        octx.transform(ux, uy, vx, vy, bx, by);
        octx.fillRect(rx, -0.18 * fontH, rw, 1.12 * fontH);
        octx.strokeRect(rx, -0.18 * fontH, rw, 1.12 * fontH);
        octx.restore();
        rectCount += 1;
      }
    }
  };

  const refreshOverlayHighlights = async () => {
    if (disposed || !pdfDoc) return;
    if (scrollMode === "single") {
      const seq = renderSeq;
      try {
        const page = await pdfDoc.getPage(currentPage);
        if (disposed || seq !== renderSeq || scrollMode !== "single") return;
        const baseViewport = page.getViewport({ scale: 1, rotation });
        const { effectiveScale } = computeEffectiveScale(baseViewport);
        const viewport = page.getViewport({ scale: effectiveScale, rotation });
        const outputScale = Math.min(window.devicePixelRatio || 1, 2);
        await drawPageHighlights(
          page,
          viewport,
          controls.overlayCanvas,
          outputScale,
          () => disposed || seq !== renderSeq || scrollMode !== "single"
        );
      } catch {
        // ignore highlight refresh errors
      }
      return;
    }

    const activeSlots = Array.from(slotMap.entries()).filter(
      ([, entry]) => entry.slot.dataset.slotRendered === "1" && entry.overlayCanvas.width > 0
    );
    for (const [pNum, entry] of activeSlots) {
      const token = entry.renderToken;
      try {
        const page = await pdfDoc.getPage(pNum);
        if (disposed || scrollMode !== "continuous" || entry.renderToken !== token) continue;
        const baseViewport = page.getViewport({ scale: 1, rotation });
        const { effectiveScale } = computeEffectiveScale(baseViewport);
        const viewport = page.getViewport({ scale: effectiveScale, rotation });
        const outputScale = Math.min(window.devicePixelRatio || 1, 2);
        await drawPageHighlights(
          page,
          viewport,
          entry.overlayCanvas,
          outputScale,
          () => disposed || scrollMode !== "continuous" || entry.renderToken !== token
        );
      } catch {
        // ignore slot highlight errors
      }
    }
  };

  const refreshTextDrawer = async () => {
    const drawer = controls.textDrawer;
    if (!drawer || drawer.hidden || disposed || !pdfDoc) return;
    const seq = ++textDrawerLoadSeq;
    const targetPage = currentPage;
    if (controls.textTitleEl) {
      controls.textTitleEl.textContent = `第 ${targetPage} 页文字摘录`;
    }
    if (controls.textStatusEl) {
      controls.textStatusEl.textContent = "";
    }
    if (controls.textBody) {
      controls.textBody.value = "";
      controls.textBody.placeholder = "正在提取本页文本…";
    }
    try {
      const page = await pdfDoc.getPage(targetPage);
      if (disposed || seq !== textDrawerLoadSeq || drawer.hidden) return;
      const content = await getPageTextContent(page);
      if (disposed || seq !== textDrawerLoadSeq || drawer.hidden) return;
      const formatted = formatTextContentForCopy(content);
      if (controls.textBody) {
        controls.textBody.value = formatted;
        controls.textBody.placeholder = formatted
          ? ""
          : "本页暂无可选文字（可能是扫描版 PDF，可切换至“已提取全文”标签页查看 OCR 结果）。";
      }
    } catch {
      if (disposed || seq !== textDrawerLoadSeq || drawer.hidden) return;
      if (controls.textBody) {
        controls.textBody.value = "";
        controls.textBody.placeholder = "本页文本提取失败，可切换至“已提取全文”标签页查看。";
      }
    }
  };

  const renderMatchBar = () => {
    const bar = controls.matchBar;
    if (!bar || disposed) return;
    if (!activeQuery) {
      bar.hidden = true;
      bar.replaceChildren();
      return;
    }
    bar.hidden = false;

    if (matchFetchState === "loading") {
      const loadingEl = document.createElement("span");
      loadingEl.className = "pdf-match-loading muted";
      loadingEl.setAttribute("role", "status");
      loadingEl.textContent = "正在检索命中页码…";
      bar.replaceChildren(loadingEl);
      return;
    }

    if (matchFetchState === "error") {
      const errEl = document.createElement("span");
      errEl.className = "pdf-match-empty muted";
      errEl.setAttribute("role", "status");
      errEl.textContent = "文内查页请求失败，请稍后重试。";
      bar.replaceChildren(errEl);
      return;
    }

    if (!activeMatches.length) {
      const emptyEl = document.createElement("span");
      emptyEl.className = "pdf-match-empty muted";
      emptyEl.setAttribute("role", "status");
      emptyEl.textContent = "未在已提取页码中找到匹配";
      bar.replaceChildren(emptyEl);
      return;
    }

    const headRow = document.createElement("div");
    headRow.className = "pdf-match-bar-head";

    const summaryEl = document.createElement("span");
    summaryEl.className = "pdf-match-summary tabular";
    summaryEl.textContent = `共命中 ${activeMatches.length} 页`;

    const navEl = document.createElement("div");
    navEl.className = "pdf-match-nav";

    const prevMatchBtn = document.createElement("button");
    prevMatchBtn.type = "button";
    prevMatchBtn.className = "button sm ghost";
    prevMatchBtn.setAttribute("data-pdf-match-prev", "");
    prevMatchBtn.setAttribute("aria-label", "上一命中页");
    prevMatchBtn.textContent = "上一命中页";
    prevMatchBtn.addEventListener("click", () => {
      const target = findPrevMatchPage();
      if (target) goToPage(target, { updateHash: !inDialog, persist: true });
    });

    const nextMatchBtn = document.createElement("button");
    nextMatchBtn.type = "button";
    nextMatchBtn.className = "button sm ghost";
    nextMatchBtn.setAttribute("data-pdf-match-next", "");
    nextMatchBtn.setAttribute("aria-label", "下一命中页");
    nextMatchBtn.textContent = "下一命中页";
    nextMatchBtn.addEventListener("click", () => {
      const target = findNextMatchPage();
      if (target) goToPage(target, { updateHash: !inDialog, persist: true });
    });

    navEl.append(prevMatchBtn, nextMatchBtn);

    const pillsWrap = document.createElement("div");
    pillsWrap.className = "pdf-match-pills";
    pillsWrap.setAttribute("role", "group");
    pillsWrap.setAttribute("aria-label", "命中页码列表");

    activeMatches.forEach((matchItem) => {
      const pageNum = Number(matchItem.page_number);
      const pill = document.createElement("button");
      pill.type = "button";
      pill.className = "pdf-match-pill";
      pill.setAttribute("data-pdf-match-page", String(pageNum));
      pill.textContent = `第 ${pageNum} 页`;
      if (matchItem.snippet) {
        pill.title = String(matchItem.snippet);
      }
      pill.addEventListener("click", () => {
        goToPage(pageNum, { updateHash: !inDialog, persist: true });
      });
      pillsWrap.append(pill);
    });

    headRow.append(summaryEl, navEl, pillsWrap);

    const snippetEl = document.createElement("p");
    snippetEl.className = "pdf-match-snippet muted";
    snippetEl.setAttribute("data-pdf-match-snippet", "");
    snippetEl.hidden = true;

    bar.replaceChildren(headRow, snippetEl);
    syncMatchBarSelection();
  };

  const markReadyOnce = (pageNum, total) => {
    if (fallbackFrame) fallbackFrame.hidden = true;
    root.dataset.pdfRenderState = "ready";
    const fbBar = findFallbackBar();
    if (fbBar) fbBar.hidden = true;
    if (!hasDispatchedReady) {
      hasDispatchedReady = true;
      root.dispatchEvent(
        new CustomEvent("teaminfo:pdf-ready", {
          bubbles: true,
          detail: { page: pageNum, total, materialId, versionId },
        })
      );
    }
  };

  const cancelSlotTasks = () => {
    slotRenderTasks.forEach((task) => {
      try {
        task.cancel();
      } catch {
        // ignore
      }
    });
    slotRenderTasks.clear();
  };

  const clearContinuousRuleKeys = () => {
    deleteViewerCssRule(continuousDefaultRuleKey);
    continuousCustomRuleKeys.forEach((key) => deleteViewerCssRule(key));
    continuousCustomRuleKeys.clear();
  };

  const releaseSlotCanvases = (entry) => {
    if (!entry) return;
    entry.renderToken = (entry.renderToken || 0) + 1;
    const task = slotRenderTasks.get(entry.pageNum);
    if (task) {
      try {
        task.cancel();
      } catch {
        // ignore
      }
      slotRenderTasks.delete(entry.pageNum);
    }
    if (entry.canvas.width !== 0) entry.canvas.width = 0;
    if (entry.canvas.height !== 0) entry.canvas.height = 0;
    if (entry.overlayCanvas.width !== 0) entry.overlayCanvas.width = 0;
    if (entry.overlayCanvas.height !== 0) entry.overlayCanvas.height = 0;
    delete entry.slot.dataset.slotRendered;
    delete entry.slot.dataset.renderSignature;
  };

  const renderSlotPage = async (pageNum, renderSignature) => {
    if (disposed || !pdfDoc || scrollMode !== "continuous") return;
    const entry = slotMap.get(pageNum);
    if (!entry) return;
    if (entry.slot.dataset.slotRendered === "1" && entry.slot.dataset.renderSignature === renderSignature) {
      return;
    }

    const existingTask = slotRenderTasks.get(pageNum);
    if (existingTask) {
      try {
        existingTask.cancel();
      } catch {
        // ignore
      }
      slotRenderTasks.delete(pageNum);
    }

    const token = (entry.renderToken || 0) + 1;
    entry.renderToken = token;

    try {
      const page = await pdfDoc.getPage(pageNum);
      if (disposed || scrollMode !== "continuous" || entry.renderToken !== token) return;

      const baseViewport = page.getViewport({ scale: 1, rotation });
      const { effectiveScale, liveClientWidth } = computeEffectiveScale(baseViewport);
      const viewport = page.getViewport({ scale: effectiveScale, rotation });
      const outputScale = Math.min(window.devicePixelRatio || 1, 2);

      const cssW = Math.max(1, Math.round(viewport.width));
      const cssH = Math.max(1, Math.round(viewport.height));
      const customRuleKey = `pdf-slot:${instanceId}:${pageNum}`;
      continuousCustomRuleKeys.add(customRuleKey);
      setViewerCssRule(
        customRuleKey,
        `[data-pdf-viewer-id="${instanceId}"] [data-pdf-page-slot="${pageNum}"] .pdf-viewer-page-layer`,
        `inline-size: ${cssW}px; block-size: ${cssH}px;`
      );

      const pixelW = Math.max(1, Math.floor(viewport.width * outputScale));
      const pixelH = Math.max(1, Math.floor(viewport.height * outputScale));
      entry.canvas.width = pixelW;
      entry.canvas.height = pixelH;
      entry.canvas.setAttribute("aria-label", `PDF 第 ${pageNum} 页，共 ${pdfDoc.numPages} 页`);
      entry.overlayCanvas.width = pixelW;
      entry.overlayCanvas.height = pixelH;

      const ctx = entry.canvas.getContext("2d", { alpha: false });
      if (ctx) {
        ctx.setTransform(outputScale, 0, 0, outputScale, 0, 0);
        const task = page.render({ canvasContext: ctx, viewport });
        slotRenderTasks.set(pageNum, task);
        await task.promise;
      }
      if (disposed || scrollMode !== "continuous" || entry.renderToken !== token) return;
      slotRenderTasks.delete(pageNum);
      entry.slot.dataset.slotRendered = "1";
      entry.slot.dataset.renderSignature = renderSignature;
      lastRenderedClientWidth = liveClientWidth;
      markReadyOnce(currentPage, pdfDoc.numPages);

      await drawPageHighlights(
        page,
        viewport,
        entry.overlayCanvas,
        outputScale,
        () => disposed || scrollMode !== "continuous" || entry.renderToken !== token
      );
    } catch (err) {
      slotRenderTasks.delete(pageNum);
      if (disposed || (err && err.name === "RenderingCancelledException")) return;
    }
  };

  const scheduleContinuousWindowRender = () => {
    if (disposed || !pdfDoc || scrollMode !== "continuous") return;
    const total = pdfDoc.numPages;
    let minVis = currentPage;
    let maxVis = currentPage;
    if (visibleSlotPages.size > 0) {
      minVis = total;
      maxVis = 1;
      visibleSlotPages.forEach((p) => {
        if (p < minVis) minVis = p;
        if (p > maxVis) maxVis = p;
      });
    }
    const winStart = Math.max(1, minVis - CONTINUOUS_BUFFER_PAGES);
    const winEnd = Math.min(total, maxVis + CONTINUOUS_BUFFER_PAGES);
    const renderSignature = `${fitMode}:${userScale}:${rotation}:${controls.canvasWrap?.clientWidth || 0}`;

    slotMap.forEach((entry, pNum) => {
      if (pNum < winStart || pNum > winEnd) {
        releaseSlotCanvases(entry);
      }
    });

    for (let p = winStart; p <= winEnd; p += 1) {
      void renderSlotPage(p, renderSignature);
    }
  };

  const updateCurrentPageFromContinuousScroll = () => {
    if (disposed || !pdfDoc || scrollMode !== "continuous") return;
    if (Date.now() < suppressScrollSyncUntil) return;
    const wrap = controls.canvasWrap;
    if (!wrap) return;
    const wrapRect = wrap.getBoundingClientRect();
    const candidates = visibleSlotPages.size > 0 ? Array.from(visibleSlotPages) : [currentPage];
    let bestPage = currentPage;
    let bestScore = -Infinity;
    for (const pNum of candidates) {
      const entry = slotMap.get(pNum);
      if (!entry) continue;
      const rect = entry.slot.getBoundingClientRect();
      const visTop = Math.max(rect.top, wrapRect.top);
      const visBot = Math.min(rect.bottom, wrapRect.bottom);
      const visH = Math.max(0, visBot - visTop);
      const topDist = Math.abs(rect.top - wrapRect.top);
      const score = visH - topDist * 0.15;
      if (score > bestScore) {
        bestScore = score;
        bestPage = pNum;
      }
    }
    if (bestPage !== currentPage) {
      currentPage = bestPage;
      syncControls();
      syncMatchBarSelection();
      syncThumbsSelection();
      setStatus(`第 ${currentPage} / ${pdfDoc.numPages} 页`);
      saveProgress();
      if (!controls.textDrawer?.hidden) {
        void refreshTextDrawer();
      }
    }
  };

  const scrollSlotIntoView = (pageNum) => {
    const entry = slotMap.get(pageNum);
    const wrap = controls.canvasWrap;
    if (!entry || !wrap) return;
    suppressScrollSyncUntil = Date.now() + 350;
    const targetTop = Math.max(0, entry.slot.offsetTop - 8);
    wrap.scrollTop = targetTop;
  };

  const buildContinuousSlots = async () => {
    if (disposed || !pdfDoc || !controls.canvasWrap) return;
    cancelSlotTasks();
    if (slotObserver) {
      slotObserver.disconnect();
      slotObserver = null;
    }
    slotMap.clear();
    visibleSlotPages.clear();
    clearContinuousRuleKeys();
    deleteViewerCssRule(singleLayerRuleKey);

    try {
      const page1 = await pdfDoc.getPage(1);
      if (disposed || scrollMode !== "continuous") return;
      const baseVp = page1.getViewport({ scale: 1, rotation });
      const { effectiveScale, liveClientWidth } = computeEffectiveScale(baseVp);
      const vp1 = page1.getViewport({ scale: effectiveScale, rotation });
      lastRenderedClientWidth = liveClientWidth;
      setViewerCssRule(
        continuousDefaultRuleKey,
        `[data-pdf-viewer-id="${instanceId}"] .pdf-viewer-canvas-wrap.is-continuous .pdf-viewer-page-layer`,
        `inline-size: ${Math.max(1, Math.round(vp1.width))}px; block-size: ${Math.max(1, Math.round(vp1.height))}px;`
      );
    } catch {
      // Fallback sizing handled by CSS defaults
    }

    const fragment = document.createDocumentFragment();
    for (let p = 1; p <= pdfDoc.numPages; p += 1) {
      const slot = document.createElement("div");
      slot.className = "pdf-page-slot";
      slot.setAttribute("data-pdf-page-slot", String(p));

      const layer = document.createElement("div");
      layer.className = "pdf-viewer-page-layer";
      layer.setAttribute("data-pdf-page-layer", String(p));

      const slotCanvas = document.createElement("canvas");
      slotCanvas.className = "pdf-viewer-canvas";
      slotCanvas.setAttribute("data-pdf-canvas", "");
      slotCanvas.setAttribute("data-pdf-page-canvas", String(p));
      slotCanvas.width = 0;
      slotCanvas.height = 0;

      const slotOverlay = document.createElement("canvas");
      slotOverlay.className = "pdf-viewer-overlay-canvas";
      slotOverlay.setAttribute("data-pdf-overlay-canvas", "");
      slotOverlay.setAttribute("aria-hidden", "true");
      slotOverlay.width = 0;
      slotOverlay.height = 0;

      layer.append(slotCanvas, slotOverlay);

      const label = document.createElement("span");
      label.className = "pdf-page-slot-label muted tabular";
      label.textContent = `第 ${p} 页`;

      slot.append(layer, label);
      fragment.append(slot);
      slotMap.set(p, { pageNum: p, slot, layer, canvas: slotCanvas, overlayCanvas: slotOverlay, renderToken: 0 });
    }

    controls.canvasWrap.classList.add("is-continuous");
    controls.canvasWrap.replaceChildren(fragment);

    if (typeof IntersectionObserver === "function") {
      slotObserver = new IntersectionObserver(
        (entries) => {
          if (disposed || scrollMode !== "continuous") return;
          entries.forEach((ioEntry) => {
            const p = Number.parseInt(ioEntry.target.getAttribute("data-pdf-page-slot") || "", 10);
            if (!Number.isFinite(p)) return;
            if (ioEntry.isIntersecting) {
              visibleSlotPages.add(p);
            } else {
              visibleSlotPages.delete(p);
            }
          });
          updateCurrentPageFromContinuousScroll();
          scheduleContinuousWindowRender();
        },
        {
          root: controls.canvasWrap,
          rootMargin: "600px 0px",
          threshold: [0, 0.1, 0.5],
        }
      );
      slotMap.forEach((entry) => slotObserver.observe(entry.slot));
    }

    scrollSlotIntoView(currentPage);
    visibleSlotPages.add(currentPage);
    setStatus(`第 ${currentPage} / ${pdfDoc.numPages} 页`);
    scheduleContinuousWindowRender();
  };

  const relayoutContinuousSlots = async () => {
    if (disposed || !pdfDoc || scrollMode !== "continuous") return;
    cancelSlotTasks();
    clearContinuousRuleKeys();
    try {
      const page1 = await pdfDoc.getPage(1);
      if (disposed || scrollMode !== "continuous") return;
      const baseVp = page1.getViewport({ scale: 1, rotation });
      const { effectiveScale, liveClientWidth } = computeEffectiveScale(baseVp);
      const vp1 = page1.getViewport({ scale: effectiveScale, rotation });
      lastRenderedClientWidth = liveClientWidth;
      setViewerCssRule(
        continuousDefaultRuleKey,
        `[data-pdf-viewer-id="${instanceId}"] .pdf-viewer-canvas-wrap.is-continuous .pdf-viewer-page-layer`,
        `inline-size: ${Math.max(1, Math.round(vp1.width))}px; block-size: ${Math.max(1, Math.round(vp1.height))}px;`
      );
    } catch {
      // ignore
    }
    slotMap.forEach((entry) => {
      delete entry.slot.dataset.renderSignature;
    });
    scheduleContinuousWindowRender();
  };

  const enterSinglePageMode = () => {
    if (slotObserver) {
      slotObserver.disconnect();
      slotObserver = null;
    }
    cancelSlotTasks();
    slotMap.forEach((entry) => releaseSlotCanvases(entry));
    slotMap.clear();
    visibleSlotPages.clear();
    clearContinuousRuleKeys();
    controls.canvasWrap?.classList.remove("is-continuous");
    controls.canvasWrap?.replaceChildren(controls.pageLayer);
  };

  const renderPage = async (targetPage, { persist = false } = {}) => {
    if (disposed || !pdfDoc) return;
    const total = pdfDoc.numPages;
    const clamped = Math.max(1, Math.min(total, targetPage));
    currentPage = clamped;
    syncControls();
    syncMatchBarSelection();
    syncThumbsSelection();
    if (persist) saveProgress();
    if (!controls.textDrawer?.hidden) {
      void refreshTextDrawer();
    }

    if (scrollMode === "continuous") {
      setStatus(`第 ${clamped} / ${total} 页`);
      scrollSlotIntoView(clamped);
      visibleSlotPages.clear();
      visibleSlotPages.add(clamped);
      scheduleContinuousWindowRender();
      return;
    }

    const seq = ++renderSeq;
    if (activeRenderTask) {
      try {
        activeRenderTask.cancel();
      } catch {
        // Ignore cancellation errors on completed tasks
      }
      activeRenderTask = null;
    }

    setStatus(`正在渲染第 ${clamped} / ${total} 页…`);
    try {
      const page = await pdfDoc.getPage(clamped);
      if (disposed || seq !== renderSeq || scrollMode !== "single") return;

      const baseViewport = page.getViewport({ scale: 1, rotation });
      const { effectiveScale, liveClientWidth } = computeEffectiveScale(baseViewport);
      const viewport = page.getViewport({ scale: effectiveScale, rotation });
      const outputScale = Math.min(window.devicePixelRatio || 1, 2);

      const cssW = Math.max(1, Math.round(viewport.width));
      const cssH = Math.max(1, Math.round(viewport.height));
      setViewerCssRule(
        singleLayerRuleKey,
        `[data-pdf-viewer-id="${instanceId}"] .pdf-viewer-canvas-wrap:not(.is-continuous) .pdf-viewer-page-layer`,
        `inline-size: ${cssW}px; block-size: ${cssH}px;`
      );

      const canvas = controls.canvas;
      const overlayCanvas = controls.overlayCanvas;
      const ctx = canvas.getContext("2d", { alpha: false });
      const pixelW = Math.max(1, Math.floor(viewport.width * outputScale));
      const pixelH = Math.max(1, Math.floor(viewport.height * outputScale));
      canvas.width = pixelW;
      canvas.height = pixelH;
      canvas.setAttribute("aria-label", `PDF 第 ${clamped} 页，共 ${total} 页`);
      if (overlayCanvas) {
        overlayCanvas.width = pixelW;
        overlayCanvas.height = pixelH;
      }

      if (ctx) {
        ctx.setTransform(outputScale, 0, 0, outputScale, 0, 0);
        const task = page.render({ canvasContext: ctx, viewport });
        activeRenderTask = task;
        await task.promise;
      }
      if (disposed || seq !== renderSeq || scrollMode !== "single") return;
      activeRenderTask = null;
      lastRenderedClientWidth = liveClientWidth;
      controls.canvas.hidden = false;
      markReadyOnce(clamped, total);
      setStatus(`第 ${clamped} / ${total} 页`);

      await drawPageHighlights(
        page,
        viewport,
        overlayCanvas,
        outputScale,
        () => disposed || seq !== renderSeq || scrollMode !== "single"
      );
    } catch (err) {
      if (disposed || (err && err.name === "RenderingCancelledException")) return;
      setStatus("PDF 渲染失败，可尝试刷新或下载原件。");
      root.dataset.pdfRenderState = "error";
      if (fallbackFrame) fallbackFrame.hidden = false;
      const fbBar = findFallbackBar();
      if (fbBar) fbBar.hidden = false;
    }
  };

  const goToPage = (pageNum, { updateHash = false, persist = true } = {}) => {
    if (disposed) return;
    if (!pdfDoc) {
      currentPage = Math.max(1, pageNum);
      return;
    }
    const clamped = Math.max(1, Math.min(pdfDoc.numPages, pageNum));
    if (updateHash && !inDialog) {
      const nextHash = `#page=${clamped}`;
      if (window.location.hash !== nextHash) {
        try {
          window.history.replaceState(null, "", nextHash);
        } catch {
          window.location.hash = nextHash;
        }
      }
    }
    void renderPage(clamped, { persist });
  };

  const resetReadingProgress = () => {
    clearSavedProgress();
    userScale = 1;
    fitMode = "width";
    hideRestoreBanner();
    if (!inDialog && parsePageFromLocationHash() !== null) {
      try {
        window.history.replaceState(null, "", `${window.location.pathname}${window.location.search}`);
      } catch {
        window.location.hash = "";
      }
    }
    if (pdfDoc) {
      if (scrollMode === "continuous") {
        currentPage = 1;
        syncControls();
        void relayoutContinuousSlots();
        scrollSlotIntoView(1);
      } else {
        void renderPage(1, { persist: false });
      }
    } else {
      currentPage = 1;
      syncControls();
    }
    window.TeamInfoCore?.announce?.("已清除阅读进度并回到第 1 页");
  };

  const renderThumbnailPage = async (pageNum) => {
    if (disposed || !pdfDoc || !controls.thumbsDrawer || controls.thumbsDrawer.hidden) return;
    const entry = thumbItems.get(pageNum);
    if (!entry || entry.button.dataset.thumbRendered === "1") return;

    const existing = thumbRenderTasks.get(pageNum);
    if (existing) {
      try {
        existing.cancel();
      } catch {
        // ignore
      }
      thumbRenderTasks.delete(pageNum);
    }

    try {
      const page = await pdfDoc.getPage(pageNum);
      if (disposed || !controls.thumbsDrawer || controls.thumbsDrawer.hidden) return;
      const baseVp = page.getViewport({ scale: 1, rotation });
      const thumbScale = 130 / Math.max(1, baseVp.width);
      const vp = page.getViewport({ scale: thumbScale, rotation });
      entry.canvas.width = Math.max(1, Math.floor(vp.width));
      entry.canvas.height = Math.max(1, Math.floor(vp.height));
      const ctx = entry.canvas.getContext("2d", { alpha: false });
      if (ctx) {
        const task = page.render({ canvasContext: ctx, viewport: vp });
        thumbRenderTasks.set(pageNum, task);
        await task.promise;
      }
      if (disposed) return;
      thumbRenderTasks.delete(pageNum);
      entry.button.dataset.thumbRendered = "1";
    } catch {
      thumbRenderTasks.delete(pageNum);
    }
  };

  const buildThumbnails = () => {
    const drawer = controls.thumbsDrawer;
    if (!drawer || !pdfDoc || thumbsBuilt || disposed) return;
    thumbsBuilt = true;

    const head = document.createElement("div");
    head.className = "pdf-thumbs-head";
    const titleEl = document.createElement("strong");
    titleEl.textContent = "页面缩略图";
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "icon-button pdf-thumbs-close";
    closeBtn.setAttribute("aria-label", "关闭缩略图");
    closeBtn.append(makeSpriteIcon(controls.spriteUrl, "i-x", "关闭"));
    closeBtn.addEventListener("click", () => {
      drawer.hidden = true;
      controls.thumbsToggleBtn?.setAttribute("aria-expanded", "false");
      controls.thumbsToggleBtn?.focus({ preventScroll: true });
    });
    head.append(titleEl, closeBtn);

    const list = document.createElement("div");
    list.className = "pdf-thumbs-list";
    list.setAttribute("role", "list");

    const frag = document.createDocumentFragment();
    for (let p = 1; p <= pdfDoc.numPages; p += 1) {
      const itemWrap = document.createElement("div");
      itemWrap.setAttribute("role", "listitem");

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "pdf-thumb-item";
      btn.setAttribute("data-pdf-thumb-page", String(p));
      btn.setAttribute("aria-label", `跳转到第 ${p} 页`);

      const tCanvas = document.createElement("canvas");
      tCanvas.className = "pdf-thumb-canvas";
      tCanvas.setAttribute("data-pdf-thumb-canvas", String(p));
      tCanvas.setAttribute("aria-hidden", "true");

      const label = document.createElement("span");
      label.className = "pdf-thumb-label tabular";
      label.textContent = `第 ${p} 页`;

      btn.append(tCanvas, label);
      btn.addEventListener("click", () => {
        goToPage(p, { updateHash: !inDialog, persist: true });
      });

      itemWrap.append(btn);
      frag.append(itemWrap);
      thumbItems.set(p, { button: btn, canvas: tCanvas });
    }
    list.append(frag);
    drawer.replaceChildren(head, list);

    if (typeof IntersectionObserver === "function") {
      thumbObserver = new IntersectionObserver(
        (entries) => {
          if (disposed || drawer.hidden) return;
          entries.forEach((ioEntry) => {
            if (!ioEntry.isIntersecting) return;
            const pNum = Number.parseInt(ioEntry.target.getAttribute("data-pdf-thumb-page") || "", 10);
            if (Number.isFinite(pNum)) {
              void renderThumbnailPage(pNum);
            }
          });
        },
        { root: drawer, rootMargin: "200px 0px" }
      );
      thumbItems.forEach((entry) => thumbObserver.observe(entry.button));
    }
    syncThumbsSelection();
  };

  const invalidateThumbs = () => {
    thumbRenderTasks.forEach((t) => {
      try {
        t.cancel();
      } catch {
        // ignore
      }
    });
    thumbRenderTasks.clear();
    thumbItems.forEach((entry) => {
      delete entry.button.dataset.thumbRendered;
    });
    if (controls.thumbsDrawer && !controls.thumbsDrawer.hidden && thumbsBuilt) {
      const start = Math.max(1, currentPage - 3);
      const end = Math.min(pdfDoc ? pdfDoc.numPages : 1, currentPage + 3);
      for (let p = start; p <= end; p += 1) {
        void renderThumbnailPage(p);
      }
    }
  };

  const runPageMatchSearch = async (rawQuery, { jumpToFirst = true, showLoading = true, announceResult = true } = {}) => {
    if (disposed) return [];
    const cleaned = String(rawQuery || "").trim().slice(0, 200);
    activeQuery = cleaned;
    if (controls.searchClearBtn) {
      controls.searchClearBtn.hidden = !cleaned;
    }
    if (!cleaned) {
      searchAbortCtrl?.abort();
      searchSeq += 1;
      activeMatches = [];
      matchFetchState = "idle";
      renderMatchBar();
      void refreshOverlayHighlights();
      return [];
    }
    if (!pageMatchesUrl) {
      activeMatches = [];
      matchFetchState = "done";
      renderMatchBar();
      void refreshOverlayHighlights();
      return [];
    }

    searchAbortCtrl?.abort();
    searchAbortCtrl = new AbortController();
    const mySeq = ++searchSeq;
    if (showLoading) {
      matchFetchState = "loading";
      renderMatchBar();
    }

    try {
      const url = new URL(pageMatchesUrl, window.location.origin);
      url.searchParams.set("q", cleaned);
      if (versionId) {
        url.searchParams.set("version_id", versionId);
      }
      const resp = await fetch(url.toString(), {
        headers: {
          Accept: "application/json",
          "X-Requested-With": "XMLHttpRequest",
        },
        credentials: "same-origin",
        signal: searchAbortCtrl.signal,
      });
      if (disposed || mySeq !== searchSeq) return [];
      if (!resp.ok) {
        activeMatches = [];
        matchFetchState = "error";
        renderMatchBar();
        void refreshOverlayHighlights();
        return [];
      }
      const data = await resp.json();
      if (disposed || mySeq !== searchSeq) return [];
      const rawMatches = Array.isArray(data?.matches) ? data.matches : [];
      activeMatches = rawMatches.filter(
        (item) => Number.isFinite(Number(item?.page_number)) && Number(item.page_number) >= 1
      );
      matchFetchState = "done";
      renderMatchBar();
      if (jumpToFirst && activeMatches.length > 0 && pdfDoc) {
        const target = Number(activeMatches[0].page_number);
        if (target === currentPage) {
          void refreshOverlayHighlights();
        } else {
          goToPage(target, { updateHash: !inDialog, persist: true });
        }
      } else {
        void refreshOverlayHighlights();
      }
      if (announceResult) {
        window.TeamInfoCore?.announce?.(
          activeMatches.length > 0 ? `文内查页共命中 ${activeMatches.length} 页` : "未在已提取页码中找到匹配"
        );
      }
      return activeMatches;
    } catch (err) {
      if (disposed || err?.name === "AbortError" || mySeq !== searchSeq) return [];
      activeMatches = [];
      matchFetchState = "error";
      renderMatchBar();
      return [];
    }
  };

  const renderOutlineTree = (items) => {
    const drawer = controls.outlineDrawer;
    if (!drawer || disposed || !Array.isArray(items) || !items.length) return;
    outlineButtons = [];

    const buildList = (nodes, isRootList = false) => {
      const ul = document.createElement("ul");
      ul.className = isRootList ? "pdf-outline-list" : "pdf-outline-sublist";
      nodes.forEach((node) => {
        if (!node || typeof node !== "object") return;
        const li = document.createElement("li");
        li.className = "pdf-outline-node";
        const label = String(node.title || "未命名章节").trim() || "未命名章节";

        if (node.dest != null) {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "pdf-outline-item";
          btn.setAttribute("data-pdf-outline-item", "");
          btn.textContent = label;
          btn.addEventListener("click", async () => {
            if (disposed || !pdfDoc) return;
            try {
              const destArr =
                typeof node.dest === "string" ? await pdfDoc.getDestination(node.dest) : node.dest;
              if (disposed || !pdfDoc) return;
              const ref = Array.isArray(destArr) ? destArr[0] : null;
              if (ref == null) return;
              const pageIndex = typeof ref === "number" ? ref : await pdfDoc.getPageIndex(ref);
              if (disposed || !pdfDoc) return;
              if (Number.isFinite(pageIndex) && pageIndex >= 0 && pageIndex < pdfDoc.numPages) {
                outlineButtons.forEach((other) => {
                  other.classList.remove("is-active");
                  other.removeAttribute("aria-current");
                });
                btn.classList.add("is-active");
                btn.setAttribute("aria-current", "true");
                goToPage(pageIndex + 1, { updateHash: !inDialog, persist: true });
              }
            } catch {
              // Safely ignore malformed or unresolvable outline destination
            }
          });
          outlineButtons.push(btn);
          li.append(btn);
        } else {
          const span = document.createElement("span");
          span.className = "pdf-outline-label is-disabled";
          span.setAttribute("aria-disabled", "true");
          if (node.url) {
            span.title = "已禁用外部链接书签";
          }
          span.textContent = label;
          li.append(span);
        }

        if (Array.isArray(node.items) && node.items.length > 0) {
          li.append(buildList(node.items, false));
        }
        ul.append(li);
      });
      return ul;
    };

    const heading = document.createElement("div");
    heading.className = "pdf-outline-head";
    const titleEl = document.createElement("strong");
    titleEl.textContent = "文档目录";
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "icon-button pdf-outline-close";
    closeBtn.setAttribute("aria-label", "关闭文档目录");
    closeBtn.append(makeSpriteIcon(controls.spriteUrl, "i-x", "关闭"));
    closeBtn.addEventListener("click", () => {
      drawer.hidden = true;
      controls.outlineToggleBtn?.setAttribute("aria-expanded", "false");
      controls.outlineToggleBtn?.focus({ preventScroll: true });
    });
    heading.append(titleEl, closeBtn);

    drawer.replaceChildren(heading, buildList(items, true));
    if (controls.outlineToggleBtn) {
      controls.outlineToggleBtn.hidden = false;
      controls.outlineToggleBtn.setAttribute("aria-expanded", "false");
    }
  };

  controls.outlineToggleBtn?.addEventListener("click", () => {
    if (!controls.outlineDrawer) return;
    const willOpen = controls.outlineDrawer.hidden;
    controls.outlineDrawer.hidden = !willOpen;
    controls.outlineToggleBtn?.setAttribute("aria-expanded", String(willOpen));
    if (willOpen) {
      if (controls.thumbsDrawer && !controls.thumbsDrawer.hidden) {
        controls.thumbsDrawer.hidden = true;
        controls.thumbsToggleBtn?.setAttribute("aria-expanded", "false");
      }
      const targetFocus =
        controls.outlineDrawer.querySelector('[data-pdf-outline-item][aria-current="true"]') ||
        controls.outlineDrawer.querySelector("[data-pdf-outline-item]");
      if (targetFocus instanceof HTMLElement) {
        targetFocus.focus({ preventScroll: true });
      }
    }
  });

  controls.outlineDrawer?.addEventListener("keydown", (event) => {
    if (isImeEvent(event)) return;
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      controls.outlineDrawer.hidden = true;
      controls.outlineToggleBtn?.setAttribute("aria-expanded", "false");
      controls.outlineToggleBtn?.focus({ preventScroll: true });
      return;
    }
    if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
    const items = outlineButtons.filter((b) => b.isConnected && !b.disabled);
    if (!items.length) return;
    const currentIdx = items.indexOf(document.activeElement);
    let nextIdx = 0;
    if (event.key === "ArrowDown") {
      nextIdx = currentIdx < 0 ? 0 : (currentIdx + 1) % items.length;
    } else if (event.key === "ArrowUp") {
      nextIdx = currentIdx < 0 ? items.length - 1 : (currentIdx - 1 + items.length) % items.length;
    } else if (event.key === "Home") {
      nextIdx = 0;
    } else if (event.key === "End") {
      nextIdx = items.length - 1;
    }
    event.preventDefault();
    event.stopPropagation();
    items[nextIdx].focus({ preventScroll: true });
  });

  controls.thumbsToggleBtn?.addEventListener("click", () => {
    if (!controls.thumbsDrawer) return;
    const willOpen = controls.thumbsDrawer.hidden;
    controls.thumbsDrawer.hidden = !willOpen;
    controls.thumbsToggleBtn?.setAttribute("aria-expanded", String(willOpen));
    if (willOpen) {
      if (controls.outlineDrawer && !controls.outlineDrawer.hidden) {
        controls.outlineDrawer.hidden = true;
        controls.outlineToggleBtn?.setAttribute("aria-expanded", "false");
      }
      buildThumbnails();
      syncThumbsSelection();
      const activeThumb = thumbItems.get(currentPage)?.button;
      if (activeThumb) {
        activeThumb.scrollIntoView({ block: "nearest" });
        activeThumb.focus({ preventScroll: true });
      } else {
        controls.thumbsDrawer.focus({ preventScroll: true });
      }
      if (pdfDoc) {
        const start = Math.max(1, currentPage - 2);
        const end = Math.min(pdfDoc.numPages, currentPage + 3);
        for (let p = start; p <= end; p += 1) {
          void renderThumbnailPage(p);
        }
      }
    }
  });

  controls.thumbsDrawer?.addEventListener("keydown", (event) => {
    if (isImeEvent(event)) return;
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      controls.thumbsDrawer.hidden = true;
      controls.thumbsToggleBtn?.setAttribute("aria-expanded", "false");
      controls.thumbsToggleBtn?.focus({ preventScroll: true });
    }
  });

  controls.textToggleBtn?.addEventListener("click", () => {
    if (!controls.textDrawer) return;
    const willOpen = controls.textDrawer.hidden;
    controls.textDrawer.hidden = !willOpen;
    controls.textToggleBtn?.setAttribute("aria-expanded", String(willOpen));
    if (willOpen) {
      void refreshTextDrawer();
      controls.textDrawer.focus({ preventScroll: true });
    }
  });

  controls.textCloseBtn?.addEventListener("click", () => {
    if (!controls.textDrawer) return;
    controls.textDrawer.hidden = true;
    controls.textToggleBtn?.setAttribute("aria-expanded", "false");
    controls.textToggleBtn?.focus({ preventScroll: true });
  });

  controls.textDrawer?.addEventListener("keydown", (event) => {
    if (isImeEvent(event)) return;
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      controls.textDrawer.hidden = true;
      controls.textToggleBtn?.setAttribute("aria-expanded", "false");
      controls.textToggleBtn?.focus({ preventScroll: true });
    }
  });

  controls.textCopyBtn?.addEventListener("click", async () => {
    const bodyText = (controls.textBody?.value || "").trim();
    if (!bodyText) {
      if (controls.textStatusEl) controls.textStatusEl.textContent = "本页暂无可复制文本";
      return;
    }
    const okMsg = `已复制第 ${currentPage} 页文本`;
    let copied = false;
    if (typeof window.TeamInfoCore?.copyText === "function") {
      copied = await window.TeamInfoCore.copyText(bodyText, {
        trigger: controls.textCopyBtn,
        successMessage: okMsg,
      });
    } else if (navigator.clipboard?.writeText) {
      try {
        await navigator.clipboard.writeText(bodyText);
        copied = true;
      } catch {
        copied = false;
      }
    }
    if (!disposed && controls.textStatusEl) {
      controls.textStatusEl.textContent = copied ? okMsg : "复制失败，请手动全选复制";
    }
  });

  controls.textQuoteBtn?.addEventListener("click", () => {
    if (previewIsShare) return;
    const rawBody = controls.textBody?.value || "";
    const selStart = typeof controls.textBody?.selectionStart === "number" ? controls.textBody.selectionStart : 0;
    const selEnd = typeof controls.textBody?.selectionEnd === "number" ? controls.textBody.selectionEnd : 0;
    const selected = selEnd > selStart ? rawBody.slice(selStart, selEnd).trim() : "";
    let picked = selected || rawBody.trim();
    if (picked.length > 600) {
      picked = `${picked.slice(0, 597).trimEnd()}...`;
    }
    if (!picked) {
      if (controls.textStatusEl) controls.textStatusEl.textContent = "本页暂无可引用文本";
      return;
    }
    const reqEvent = new CustomEvent("teaminfo:pdf-annotate-request", {
      bubbles: true,
      cancelable: true,
      detail: { page: currentPage, quote: picked, materialId, versionId },
    });
    const notCancelled = root.dispatchEvent(reqEvent);
    if (!disposed && controls.textStatusEl) {
      controls.textStatusEl.textContent = `已引用第 ${currentPage} 页文本到批注表单`;
    }
    if (!notCancelled) return;
    const locInput = document.getElementById("ann-location-input");
    const bodyInput = document.getElementById("ann-body-input");
    if (locInput && bodyInput) {
      locInput.value = `第 ${currentPage} 页`;
      const quoted = picked
        .split(/\r?\n/)
        .map((line) => `> ${line.trim()}`)
        .join("\n");
      const cur = bodyInput.value || "";
      if (!cur.includes(quoted)) {
        bodyInput.value = cur.trim() ? `${quoted}\n\n${cur}` : `${quoted}\n\n`;
      }
      bodyInput.focus({ preventScroll: true });
    } else if (detailUrl) {
      try {
        const targetUrl = new URL(detailUrl, window.location.origin);
        targetUrl.searchParams.set("page", String(currentPage));
        targetUrl.hash = "sec-annotations";
        window.location.assign(targetUrl.toString());
      } catch {
        // ignore invalid detail URL
      }
    }
  });

  if (String(controls.annBadge?.tagName || "").toUpperCase() === "BUTTON") {
    controls.annBadge.addEventListener("click", () => {
      if (previewIsShare) return;
      const filterEvent = new CustomEvent("teaminfo:pdf-ann-filter-page", {
        bubbles: true,
        cancelable: true,
        detail: { page: currentPage, materialId, versionId },
      });
      root.dispatchEvent(filterEvent);
    });
  }

  controls.scrollModeBtn?.addEventListener("click", () => {
    if (!pdfDoc || disposed) return;
    if (scrollMode === "single") {
      scrollMode = "continuous";
      if (activeRenderTask) {
        try {
          activeRenderTask.cancel();
        } catch {
          // ignore
        }
        activeRenderTask = null;
      }
      syncControls();
      void buildContinuousSlots();
      window.TeamInfoCore?.announce?.("已切换为连续滚动模式");
    } else {
      scrollMode = "single";
      enterSinglePageMode();
      syncControls();
      void renderPage(currentPage, { persist: false });
      window.TeamInfoCore?.announce?.("已切换为单页模式");
    }
  });

  // Popover fallback positioning & toggle synchronization (delegated to TeamInfoCore when available)
  const core = typeof window !== "undefined" ? window.TeamInfoCore : null;
  const delegatedToCore = Boolean(
    core?.handlesAnchoredPopovers &&
      typeof core.registerAnchoredPopover === "function" &&
      typeof core.closeAnchoredPopover === "function"
  );

  const positionMorePopoverFallback = () => {
    const popover = controls.morePopover;
    const trigger = controls.moreTrigger;
    if (!popover || !trigger || disposed) return;
    const tr = trigger.getBoundingClientRect();
    const popRect = popover.getBoundingClientRect();
    const popW = Math.max(popRect.width || 184, 184);
    const popH = Math.max(popRect.height || 112, 80);
    const gap = 4;
    const spaceBelow = window.innerHeight - tr.bottom - 8;
    const spaceAbove = tr.top - 8;
    const flipBlock = spaceBelow < popH && spaceAbove > spaceBelow;
    const top = flipBlock
      ? Math.max(8, tr.top - popH - gap)
      : Math.min(window.innerHeight - popH - 8, tr.bottom + gap);
    const preferredLeft = tr.right - popW;
    const left = Math.max(8, Math.min(preferredLeft, window.innerWidth - popW - 8));
    popover.classList.add("is-fallback-positioned");
    setViewerCssRule(
      popoverRuleKey,
      `#${CSS.escape(controls.popoverId)}.is-fallback-positioned`,
      `position: fixed; position-anchor: auto; position-area: none; inset: auto; margin: 0; top: ${Math.round(top)}px; left: ${Math.round(left)}px;`
    );
  };

  const stopPopoverSync = () => {
    if (popoverSyncRaf) {
      cancelAnimationFrame(popoverSyncRaf);
      popoverSyncRaf = 0;
    }
    if (popoverSyncListener) {
      window.removeEventListener("resize", popoverSyncListener);
      window.removeEventListener("scroll", popoverSyncListener, { capture: true });
      popoverSyncListener = null;
    }
    controls.morePopover?.classList.remove("is-fallback-positioned");
    deleteViewerCssRule(popoverRuleKey);
  };

  if (controls.morePopover && controls.moreTrigger) {
    if (delegatedToCore) {
      core.registerAnchoredPopover(controls.morePopover, controls.moreTrigger);
    } else {
      const supportsAnchorPos =
        typeof CSS !== "undefined" &&
        typeof CSS.supports === "function" &&
        CSS.supports("position-anchor: --a") &&
        CSS.supports("position-area: block-end");
      const supportsAnchorScope =
        typeof CSS !== "undefined" &&
        typeof CSS.supports === "function" &&
        CSS.supports("anchor-scope: --a");

      controls.morePopover.addEventListener("toggle", (event) => {
        const isOpen = event.newState === "open";
        controls.moreTrigger?.setAttribute("aria-expanded", String(isOpen));
        if (!isOpen) {
          stopPopoverSync();
          return;
        }
        const needsFallback = () => {
          if (!supportsAnchorPos || !supportsAnchorScope || !("commandForElement" in HTMLButtonElement.prototype)) {
            return true;
          }
          const tr = controls.moreTrigger.getBoundingClientRect();
          const pr = controls.morePopover.getBoundingClientRect();
          const verticallyNear = Math.abs(pr.top - tr.bottom) <= 48 || Math.abs(tr.top - pr.bottom) <= 48;
          const horizontallyNear = pr.right <= tr.right + 48 && pr.left >= tr.left - 280;
          return !(verticallyNear && horizontallyNear);
        };
        requestAnimationFrame(() => {
          if (disposed || !controls.morePopover?.matches(":popover-open")) return;
          if (needsFallback()) {
            positionMorePopoverFallback();
            if (!popoverSyncListener) {
              popoverSyncListener = () => {
                if (popoverSyncRaf) return;
                popoverSyncRaf = requestAnimationFrame(() => {
                  popoverSyncRaf = 0;
                  if (!disposed && controls.morePopover?.matches(":popover-open")) {
                    positionMorePopoverFallback();
                  }
                });
              };
              window.addEventListener("resize", popoverSyncListener, { passive: true });
              window.addEventListener("scroll", popoverSyncListener, { passive: true, capture: true });
            }
          }
        });
      });

      controls.morePopover.addEventListener("keydown", (event) => {
        if (isImeEvent(event)) return;
        const items = Array.from(controls.morePopover.querySelectorAll(".action-popover-item, button, a[href]")).filter(
          (el) => el instanceof HTMLElement && !el.hidden && !el.hasAttribute("disabled")
        );
        if (event.key === "Escape") {
          event.preventDefault();
          event.stopPropagation();
          closeMorePopover({ restoreFocus: true });
          return;
        }
        if (!items.length) return;
        const currentIdx = items.indexOf(document.activeElement);
        let nextIdx = -1;
        if (event.key === "ArrowDown") {
          nextIdx = currentIdx < 0 ? 0 : (currentIdx + 1) % items.length;
        } else if (event.key === "ArrowUp") {
          nextIdx = currentIdx < 0 ? items.length - 1 : (currentIdx - 1 + items.length) % items.length;
        } else if (event.key === "Home") {
          nextIdx = 0;
        } else if (event.key === "End") {
          nextIdx = items.length - 1;
        }
        if (nextIdx >= 0) {
          event.preventDefault();
          event.stopPropagation();
          items[nextIdx].focus({ preventScroll: true });
        }
      });

      if (typeof controls.morePopover.togglePopover !== "function") {
        controls.morePopover.hidden = true;
        controls.moreTrigger.addEventListener("click", (event) => {
          event.preventDefault();
          const nextOpen = controls.morePopover.hidden;
          controls.morePopover.hidden = !nextOpen;
          controls.morePopover.classList.toggle("is-popover-open", nextOpen);
          controls.morePopover.classList.toggle("is-open", nextOpen);
          controls.moreTrigger?.setAttribute("aria-expanded", String(nextOpen));
          if (nextOpen) positionMorePopoverFallback();
          else stopPopoverSync();
        });
      }
    }
  }

  const closeMorePopover = ({ restoreFocus = false } = {}) => {
    if (delegatedToCore) {
      core.closeAnchoredPopover(controls.morePopover, { restoreFocus });
      return;
    }
    if (controls.morePopover && typeof controls.morePopover.hidePopover === "function") {
      try {
        if (controls.morePopover.matches(":popover-open")) {
          controls.morePopover.hidePopover();
        }
      } catch {
        // ignore popover state errors
      }
    } else if (controls.morePopover) {
      controls.morePopover.hidden = true;
      controls.morePopover.classList.remove("is-popover-open", "is-open");
      controls.moreTrigger?.setAttribute("aria-expanded", "false");
      stopPopoverSync();
    }
    if (restoreFocus && controls.moreTrigger?.isConnected) {
      controls.moreTrigger.focus({ preventScroll: true });
    }
  };

  let initialMatchPromise = null;
  if (initialQuery) {
    if (controls.searchInput) controls.searchInput.value = initialQuery;
    if (controls.searchClearBtn) controls.searchClearBtn.hidden = false;
    initialMatchPromise = runPageMatchSearch(initialQuery, {
      jumpToFirst: false,
      showLoading: true,
      announceResult: false,
    });
  }

  // Kick off async PDF.js load & initial render while mountPdfViewer returns { root, goToPage, cleanup } synchronously
  void (async () => {
    try {
      pdfjsLib = await import(pdfjsModuleUrl);
      if (disposed) return;
      pdfjsLib.GlobalWorkerOptions.workerSrc = workerModuleUrl;
      if (typeof Worker !== "undefined") {
        moduleWorker = new Worker(workerModuleUrl, { type: "module" });
        pdfWorker = new pdfjsLib.PDFWorker({ port: moduleWorker });
      }
      if (disposed) {
        if (pdfWorker) {
          try {
            pdfWorker.destroy();
          } catch {}
          pdfWorker = null;
        }
        if (moduleWorker) {
          try {
            moduleWorker.terminate();
          } catch {}
          moduleWorker = null;
        }
        return;
      }
      loadingTask = pdfjsLib.getDocument({
        url: pdfUrl,
        worker: pdfWorker || undefined,
        cMapUrl: cmapsUrl,
        cMapPacked: true,
        isEvalSupported: false,
        disableAutoFetch: true,
        rangeChunkSize: 262144,
      });
      pdfDoc = await loadingTask.promise;
      if (disposed) {
        try {
          await pdfDoc.destroy();
        } catch {}
        pdfDoc = null;
        return;
      }

      if (initialMatchPromise && hashPage === null && attrPage === null) {
        await initialMatchPromise;
        if (disposed) return;
      }

      let resolvedStart = 1;
      let restoredFromProgress = false;
      if (hashPage !== null) {
        resolvedStart = hashPage;
      } else if (attrPage !== null) {
        resolvedStart = attrPage;
      } else if (activeMatches.length > 0) {
        resolvedStart = Number(activeMatches[0].page_number) || 1;
      } else if (!previewIsShare) {
        const hasLocal = Boolean(savedProgress && savedProgress.page !== null);
        const hasServer = Boolean(serverProgress && serverProgress.page !== null);
        if (hasLocal && hasServer) {
          if (savedProgress.ts > serverProgress.ts) {
            resolvedStart = savedProgress.page;
            if (savedProgress.scale !== null) userScale = savedProgress.scale;
          } else {
            resolvedStart = serverProgress.page;
            if (serverProgress.scale !== null) userScale = serverProgress.scale;
            if (serverProgress.fitMode) fitMode = serverProgress.fitMode;
          }
          restoredFromProgress = true;
        } else if (hasLocal) {
          resolvedStart = savedProgress.page;
          if (savedProgress.scale !== null) userScale = savedProgress.scale;
          restoredFromProgress = true;
        } else if (hasServer) {
          resolvedStart = serverProgress.page;
          if (serverProgress.scale !== null) userScale = serverProgress.scale;
          if (serverProgress.fitMode) fitMode = serverProgress.fitMode;
          restoredFromProgress = true;
        }
      }

      currentPage = Math.max(1, Math.min(pdfDoc.numPages, resolvedStart));
      if (!previewIsShare && serverProgress && serverProgress.page === currentPage) {
        lastSyncedSignature = `${currentPage}:${serializedScaleForServer()}:${versionId}`;
      }
      if (restoredFromProgress && currentPage > 1 && controls.restoreBanner && controls.restoreTextEl) {
        controls.restoreTextEl.textContent = `已从上次阅读位置恢复到第 ${currentPage} 页`;
        controls.restoreBanner.hidden = false;
      } else {
        hideRestoreBanner();
      }

      syncControls();
      syncMatchBarSelection();
      await renderPage(currentPage, { persist: false });
      if (disposed) return;

      try {
        const outline = await pdfDoc.getOutline();
        if (!disposed && Array.isArray(outline) && outline.length > 0) {
          renderOutlineTree(outline);
        }
      } catch {
        // Unsupported or malformed outline metadata must not break PDF rendering
      }
    } catch {
      if (disposed) return;
      setStatus("无法启用增强 PDF 阅读器，已切换至浏览器内置预览。");
      root.dataset.pdfRenderState = "error";
      if (fallbackFrame) fallbackFrame.hidden = false;
      const fbBar = findFallbackBar();
      if (fbBar) fbBar.hidden = false;
    }
  })();

  const applyViewChange = () => {
    if (!pdfDoc || disposed) return;
    if (scrollMode === "continuous") {
      syncControls();
      saveProgress();
      void relayoutContinuousSlots();
    } else {
      void renderPage(currentPage, { persist: true });
    }
  };

  controls.prevBtn?.addEventListener("click", () =>
    goToPage(currentPage - 1, { updateHash: !inDialog, persist: true })
  );
  controls.nextBtn?.addEventListener("click", () =>
    goToPage(currentPage + 1, { updateHash: !inDialog, persist: true })
  );
  controls.zoomOutBtn?.addEventListener("click", () => {
    userScale = clampScale(userScale - 0.2);
    applyViewChange();
  });
  controls.zoomInBtn?.addEventListener("click", () => {
    userScale = clampScale(userScale + 0.2);
    applyViewChange();
  });
  controls.zoomResetBtn?.addEventListener("click", () => {
    fitMode = "width";
    userScale = 1;
    applyViewChange();
  });
  controls.zoomFitPageBtn?.addEventListener("click", () => {
    fitMode = "page";
    userScale = 1;
    applyViewChange();
  });
  controls.rotateCcwBtn?.addEventListener("click", () => {
    rotation = (rotation + 270) % 360;
    invalidateThumbs();
    window.TeamInfoCore?.announce?.(`页面已旋转至 ${rotation}°`);
    if (!pdfDoc || disposed) return;
    if (scrollMode === "continuous") {
      void relayoutContinuousSlots();
    } else {
      void renderPage(currentPage, { persist: false });
    }
  });
  controls.rotateCwBtn?.addEventListener("click", () => {
    rotation = (rotation + 90) % 360;
    invalidateThumbs();
    window.TeamInfoCore?.announce?.(`页面已旋转至 ${rotation}°`);
    if (!pdfDoc || disposed) return;
    if (scrollMode === "continuous") {
      void relayoutContinuousSlots();
    } else {
      void renderPage(currentPage, { persist: false });
    }
  });

  controls.canvasWrap?.addEventListener(
    "scroll",
    () => {
      if (scrollMode !== "continuous" || disposed || !pdfDoc) return;
      if (continuousScrollRaf) return;
      continuousScrollRaf = requestAnimationFrame(() => {
        continuousScrollRaf = 0;
        updateCurrentPageFromContinuousScroll();
      });
    },
    { passive: true }
  );

  controls.searchForm?.addEventListener("submit", (event) => {
    event.preventDefault();
    void runPageMatchSearch(controls.searchInput?.value || "", { jumpToFirst: true });
  });

  controls.searchInput?.addEventListener("input", () => {
    if (controls.searchClearBtn) {
      controls.searchClearBtn.hidden = !(controls.searchInput.value.trim() || activeQuery);
    }
  });

  controls.searchInput?.addEventListener("keydown", (event) => {
    if (isImeEvent(event)) return;
    if (event.key === "Escape" && (controls.searchInput.value || activeQuery)) {
      event.preventDefault();
      controls.searchInput.value = "";
      void runPageMatchSearch("", { jumpToFirst: false, announceResult: false });
    }
  });

  controls.searchClearBtn?.addEventListener("click", () => {
    if (controls.searchInput) controls.searchInput.value = "";
    void runPageMatchSearch("", { jumpToFirst: false, announceResult: false });
    controls.searchInput?.focus({ preventScroll: true });
    window.TeamInfoCore?.announce?.("已清除文内查页");
  });

  controls.annotateBtn?.addEventListener("click", () => {
    if (previewIsShare) return;
    const reqEvent = new CustomEvent("teaminfo:pdf-annotate-request", {
      bubbles: true,
      cancelable: true,
      detail: { page: currentPage, materialId, versionId },
    });
    const notCancelled = root.dispatchEvent(reqEvent);
    if (!notCancelled) return;

    const locInput = document.getElementById("ann-location-input");
    if (inDialog || isFragment || !locInput) {
      const rawDetailUrl =
        detailUrl ||
        document.querySelector("#quick-preview-dialog [data-qp-detail]")?.getAttribute("href") ||
        (materialId ? `/materials/${materialId}/` : "");
      if (rawDetailUrl) {
        const targetUrl = new URL(rawDetailUrl, window.location.origin);
        targetUrl.searchParams.set("page", String(currentPage));
        targetUrl.hash = "sec-annotations";
        window.location.assign(targetUrl.toString());
      }
      return;
    }

    const bodyInput = document.getElementById("ann-body-input");
    const annSection = document.getElementById("annotations-section");
    if (annSection) annSection.hidden = false;
    let ancestor = locInput.parentElement;
    while (ancestor) {
      if (ancestor.tagName === "DETAILS") {
        ancestor.open = true;
      }
      ancestor = ancestor.parentElement;
    }
    const hintText = `第 ${currentPage} 页`;
    locInput.value = hintText;
    locInput.dispatchEvent(new Event("input", { bubbles: true }));
    (annSection || locInput).scrollIntoView({ behavior: "smooth", block: "start" });
    bodyInput?.focus({ preventScroll: true });
    window.TeamInfoCore?.announce?.(`已填入批注位置：${hintText}`);
  });

  controls.sepiaToggleBtn?.addEventListener("click", () => {
    const nextTone = root.dataset.paperTone === "eyecare" ? "standard" : "eyecare";
    applyPaperTone(nextTone, { persist: true, broadcast: true });
    window.TeamInfoCore?.announce?.(nextTone === "eyecare" ? "已开启护眼纸面模式" : "已切换为标准纸面");
  });

  controls.copyLinkBtn?.addEventListener("click", async () => {
    const baseHref =
      inDialog && detailUrl
        ? detailUrl
        : `${window.location.origin}${window.location.pathname}`;
    const targetUrl = new URL(baseHref, window.location.origin);
    // Page links are shareable. Keep searches and list origins private.
    targetUrl.search = "";
    targetUrl.hash = `page=${currentPage}`;
    const canonicalUrl = targetUrl.toString();
    const okMsg = `已复制第 ${currentPage} 页链接`;

    let copied = false;
    if (typeof window.TeamInfoCore?.copyText === "function") {
      copied = await window.TeamInfoCore.copyText(canonicalUrl, {
        trigger: controls.copyLinkBtn,
        successMessage: okMsg,
      });
    } else if (navigator.clipboard?.writeText) {
      try {
        await navigator.clipboard.writeText(canonicalUrl);
        copied = true;
      } catch {
        copied = false;
      }
    }
    if (!disposed && controls.copyStatusEl) {
      controls.copyStatusEl.textContent = copied ? okMsg : "复制失败，请手动复制";
    }
    closeMorePopover();
  });

  controls.resetProgressBtn?.addEventListener("click", () => {
    resetReadingProgress();
  });

  controls.moreResetBtn?.addEventListener("click", () => {
    resetReadingProgress();
    closeMorePopover();
  });

  controls.restoreDismissBtn?.addEventListener("click", () => {
    hideRestoreBanner();
  });

  if (controls.pageInput) {
    controls.pageInput.addEventListener("change", () => {
      const parsed = Number.parseInt(controls.pageInput.value, 10);
      if (Number.isFinite(parsed) && parsed >= 1) {
        goToPage(parsed, { updateHash: !inDialog, persist: true });
      } else {
        syncControls();
      }
    });
    controls.pageInput.addEventListener("keydown", (event) => {
      if (isImeEvent(event)) return;
      if (event.key === "Enter") {
        event.preventDefault();
        const parsed = Number.parseInt(controls.pageInput.value, 10);
        if (Number.isFinite(parsed) && parsed >= 1) {
          goToPage(parsed, { updateHash: !inDialog, persist: true });
        }
      }
    });
  }

  const handleRootKeydown = (event) => {
    if (disposed || root.closest("[hidden]")) return;
    if (isImeEvent(event)) return;
    if (isTypingTargetLocal(event.target)) return;
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    if (!pdfDoc) return;

    if (event.key === "ArrowLeft" || event.key === "PageUp") {
      event.preventDefault();
      if (currentPage > 1) {
        goToPage(currentPage - 1, { updateHash: !inDialog, persist: true });
      }
    } else if (event.key === "ArrowRight" || event.key === "PageDown") {
      event.preventDefault();
      if (currentPage < pdfDoc.numPages) {
        goToPage(currentPage + 1, { updateHash: !inDialog, persist: true });
      }
    } else if (event.key === "Home" && (event.target === controls.canvasWrap || event.target === root)) {
      event.preventDefault();
      goToPage(1, { updateHash: !inDialog, persist: true });
    } else if (event.key === "End" && (event.target === controls.canvasWrap || event.target === root)) {
      event.preventDefault();
      goToPage(pdfDoc.numPages, { updateHash: !inDialog, persist: true });
    }
  };
  root.addEventListener("keydown", handleRootKeydown);

  const handlePanelShown = () => {
    if (disposed || root.closest("[hidden]") || !pdfDoc) return;
    const liveW = controls.canvasWrap?.clientWidth || 0;
    if (scrollMode === "continuous") {
      if (liveW > 0 && (lastRenderedClientWidth === 0 || Math.abs(liveW - lastRenderedClientWidth) >= 8)) {
        void relayoutContinuousSlots();
      } else {
        scheduleContinuousWindowRender();
      }
      return;
    }
    if (
      liveW > 0 &&
      (lastRenderedClientWidth === 0 ||
        Math.abs(liveW - lastRenderedClientWidth) >= 8 ||
        controls.canvas.width === 0)
    ) {
      void renderPage(currentPage, { persist: false });
    }
  };
  root.addEventListener("teaminfo:preview-panel-shown", handlePanelShown);

  if (typeof ResizeObserver === "function" && controls.canvasWrap) {
    resizeObserver = new ResizeObserver(() => {
      if (disposed || root.closest("[hidden]") || !pdfDoc) return;
      const liveW = controls.canvasWrap?.clientWidth || 0;
      if (liveW <= 0) return;
      if (lastRenderedClientWidth === 0 || Math.abs(liveW - lastRenderedClientWidth) >= 12) {
        if (resizeTimer !== null) clearTimeout(resizeTimer);
        resizeTimer = setTimeout(() => {
          resizeTimer = null;
          if (!disposed && !root.closest("[hidden]") && pdfDoc && (controls.canvasWrap?.clientWidth || 0) > 0) {
            if (scrollMode === "continuous") {
              void relayoutContinuousSlots();
            } else {
              void renderPage(currentPage, { persist: false });
            }
          }
        }, 120);
      }
    });
    resizeObserver.observe(controls.canvasWrap);
  }

  const handleHashChange = () => {
    if (disposed || inDialog) return;
    const hashPageNext = parsePageFromLocationHash();
    if (hashPageNext !== null) {
      goToPage(hashPageNext, { updateHash: false, persist: true });
    }
  };
  if (!inDialog) {
    window.addEventListener("hashchange", handleHashChange);
  }

  const handleJumpEvent = (event) => {
    if (disposed || !document.contains(root)) return;
    const targetEl = event?.target instanceof Element ? event.target : null;
    const eventViewer = targetEl?.closest("[data-pdf-viewer]") || null;
    if (eventViewer && eventViewer !== root) return;

    const detail = event?.detail || {};
    if (
      detail.materialId !== undefined &&
      detail.materialId !== null &&
      materialId &&
      String(detail.materialId) !== materialId
    ) {
      return;
    }
    const pageNum =
      typeof detail.page === "number" && Number.isFinite(detail.page)
        ? Math.floor(detail.page)
        : parsePageNumberFromHint(detail.page || detail.hint);
    if (pageNum && pageNum >= 1) {
      goToPage(pageNum, { updateHash: !inDialog, persist: true });
      root.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  };
  document.addEventListener("teaminfo:pdf-jump", handleJumpEvent);

  const cleanup = () => {
    if (disposed) return;
    disposed = true;
    window.removeEventListener("hashchange", handleHashChange);
    window.removeEventListener("pagehide", handlePageHideSync);
    window.removeEventListener("pagehide", cleanup);
    document.removeEventListener("teaminfo:pdf-jump", handleJumpEvent);
    document.removeEventListener("teaminfo:pdf-paper-tone-change", handleToneSync);
    root.removeEventListener("keydown", handleRootKeydown);
    root.removeEventListener("teaminfo:preview-panel-shown", handlePanelShown);
    controls.stopOverflowSync?.();
    if (delegatedToCore) {
      core.closeAnchoredPopover(controls.morePopover, { restoreFocus: false });
    } else {
      stopPopoverSync();
    }
    deleteViewerCssRule(singleLayerRuleKey);
    clearContinuousRuleKeys();
    searchAbortCtrl?.abort();
    if (serverSyncTimer !== null) {
      clearTimeout(serverSyncTimer);
      serverSyncTimer = null;
    }
    if (continuousScrollRaf) {
      cancelAnimationFrame(continuousScrollRaf);
      continuousScrollRaf = 0;
    }
    if (resizeTimer !== null) {
      clearTimeout(resizeTimer);
      resizeTimer = null;
    }
    if (resizeObserver) {
      try {
        resizeObserver.disconnect();
      } catch {
        // ignore
      }
      resizeObserver = null;
    }
    if (slotObserver) {
      try {
        slotObserver.disconnect();
      } catch {
        // ignore
      }
      slotObserver = null;
    }
    if (thumbObserver) {
      try {
        thumbObserver.disconnect();
      } catch {
        // ignore
      }
      thumbObserver = null;
    }
    cancelSlotTasks();
    slotMap.forEach((entry) => releaseSlotCanvases(entry));
    slotMap.clear();
    thumbRenderTasks.forEach((t) => {
      try {
        t.cancel();
      } catch {
        // ignore
      }
    });
    thumbRenderTasks.clear();
    thumbItems.forEach((entry) => {
      entry.canvas.width = 0;
      entry.canvas.height = 0;
    });
    thumbItems.clear();
    textContentCache.clear();
    if (activeRenderTask) {
      try {
        activeRenderTask.cancel();
      } catch {
        // ignore
      }
      activeRenderTask = null;
    }
    if (loadingTask) {
      try {
        loadingTask.destroy();
      } catch {
        // ignore
      }
      loadingTask = null;
    }
    if (pdfDoc) {
      try {
        pdfDoc.destroy();
      } catch {
        // ignore
      }
      pdfDoc = null;
    }
    if (pdfWorker) {
      try {
        pdfWorker.destroy();
      } catch {
        // ignore
      }
      pdfWorker = null;
    }
    if (moduleWorker) {
      try {
        moduleWorker.terminate();
      } catch {
        // ignore
      }
      moduleWorker = null;
    }
    delete root.dataset.pdfViewerMounted;
  };
  window.addEventListener("pagehide", cleanup, { once: true });

  return { root, goToPage, cleanup };
}

function bindJumpLinks() {
  if (document.documentElement.dataset.pdfJumpBound === "1") return;
  document.documentElement.dataset.pdfJumpBound = "1";

  document.addEventListener("click", (event) => {
    const trigger = event.target?.closest?.("[data-pdf-jump-page], [data-location-hint-jump]");
    if (!trigger) return;
    const rawPage = trigger.getAttribute("data-pdf-jump-page");
    const pageNum =
      rawPage && /^\d+$/.test(rawPage.trim())
        ? Number.parseInt(rawPage.trim(), 10)
        : parsePageNumberFromHint(trigger.getAttribute("data-location-hint") || trigger.textContent);
    if (!pageNum || pageNum < 1) return;

    const viewer =
      document.querySelector("#quick-preview-dialog[open] [data-pdf-viewer]") ||
      document.querySelector("[data-pdf-viewer]");
    if (!viewer) return;
    event.preventDefault();

    const workspace = viewer.closest("[data-preview-workspace]");
    const origTab = workspace?.querySelector('[data-preview-mode="original"]');
    if (origTab && origTab.getAttribute("aria-selected") !== "true") {
      origTab.click();
    }
    viewer.dispatchEvent(new CustomEvent("teaminfo:pdf-jump", { bubbles: true, detail: { page: pageNum } }));
  });
}

export function initPdfViewers(scope = document, { excludeDialogs = false } = {}) {
  bindJumpLinks();
  const rootScope = scope instanceof Element || scope instanceof Document ? scope : document;
  const handles = [];
  rootScope.querySelectorAll("[data-pdf-viewer]").forEach((el) => {
    if (excludeDialogs && el.closest("dialog")) return;
    const instance = mountPdfViewer(el);
    if (instance) handles.push(instance);
  });
  return handles;
}

if (typeof document !== "undefined") {
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => initPdfViewers(document, { excludeDialogs: true }));
  } else {
    initPdfViewers(document, { excludeDialogs: true });
  }
}
