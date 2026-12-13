/**
 * TeamInfo Offline PDF.js Canvas Viewer (Apache-2.0 wrapper around pdfjs-dist v4).
 *
 * Security & CSP invariants:
 * - Canvas-only rendering (NO TextLayer / AnnotationLayer DOM overlays).
 * - Zero inline attribute or CSSOM mutations.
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

let viewerInstanceSeq = 0;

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
  return Math.max(MIN_SCALE, Math.min(MAX_SCALE, Math.round(rawScale * 10) / 10));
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

function canAnnotateViewer(root) {
  const attr = root.dataset.canAnnotate;
  if (attr === "1") return true;
  if (attr === "0") return false;
  return Boolean(document.getElementById("ann-location-input"));
}

function ensureControls(root, instanceId) {
  const popoverId = `pdf-more-popover-${instanceId}`;
  const outlineDrawerId = `pdf-outline-drawer-${instanceId}`;
  const allowAnnotate = canAnnotateViewer(root);

  let stageEl = root.querySelector("[data-pdf-stage]");
  let outlineDrawer = root.querySelector("[data-pdf-outline-drawer]");
  let canvasWrap = root.querySelector("[data-pdf-canvas-wrap]");
  let canvas = root.querySelector("[data-pdf-canvas]");
  let prevBtn = root.querySelector("[data-pdf-prev]");
  let nextBtn = root.querySelector("[data-pdf-next]");
  let pageInput = root.querySelector("[data-pdf-page-input]");
  let totalEl = root.querySelector("[data-pdf-page-total]");
  let zoomOutBtn = root.querySelector("[data-pdf-zoom-out]");
  let zoomInBtn = root.querySelector("[data-pdf-zoom-in]");
  let zoomResetBtn = root.querySelector("[data-pdf-zoom-reset]");
  let zoomFitPageBtn = root.querySelector("[data-pdf-zoom-fit-page]");
  let zoomLabel = root.querySelector("[data-pdf-zoom-label]");
  let statusEl = root.querySelector("[data-pdf-status]");
  let searchForm = root.querySelector("[data-pdf-search-form]");
  let searchInput = root.querySelector("[data-pdf-search-input]");
  let searchSubmitBtn = root.querySelector("[data-pdf-search-submit]");
  let searchClearBtn = root.querySelector("[data-pdf-search-clear]");
  let annotateBtn = root.querySelector("[data-pdf-annotate-page]");
  let outlineToggleBtn = root.querySelector("[data-pdf-outline-toggle]");
  let moreTrigger = root.querySelector("[data-pdf-more-trigger]");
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
    prevBtn.className = "button sm ghost";
    prevBtn.setAttribute("data-pdf-prev", "");
    prevBtn.setAttribute("aria-label", "上一页");
    prevBtn.textContent = "上一页";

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
    nextBtn.className = "button sm ghost";
    nextBtn.setAttribute("data-pdf-next", "");
    nextBtn.setAttribute("aria-label", "下一页");
    nextBtn.textContent = "下一页";

    navGroup.append(prevBtn, pageLabel, nextBtn);

    const zoomGroup = document.createElement("div");
    zoomGroup.className = "pdf-viewer-zoom";

    zoomOutBtn = document.createElement("button");
    zoomOutBtn.type = "button";
    zoomOutBtn.className = "button sm ghost";
    zoomOutBtn.setAttribute("data-pdf-zoom-out", "");
    zoomOutBtn.setAttribute("aria-label", "缩小 PDF");
    zoomOutBtn.textContent = "−";

    zoomLabel = document.createElement("span");
    zoomLabel.className = "pdf-viewer-zoom-label tabular";
    zoomLabel.setAttribute("data-pdf-zoom-label", "");
    zoomLabel.textContent = "100%";

    zoomInBtn = document.createElement("button");
    zoomInBtn.type = "button";
    zoomInBtn.className = "button sm ghost";
    zoomInBtn.setAttribute("data-pdf-zoom-in", "");
    zoomInBtn.setAttribute("aria-label", "放大 PDF");
    zoomInBtn.textContent = "+";

    zoomResetBtn = document.createElement("button");
    zoomResetBtn.type = "button";
    zoomResetBtn.className = "button sm ghost";
    zoomResetBtn.setAttribute("data-pdf-zoom-reset", "");
    zoomResetBtn.setAttribute("aria-pressed", "true");
    zoomResetBtn.textContent = "适应宽度";

    zoomFitPageBtn = document.createElement("button");
    zoomFitPageBtn.type = "button";
    zoomFitPageBtn.className = "button sm ghost";
    zoomFitPageBtn.setAttribute("data-pdf-zoom-fit-page", "");
    zoomFitPageBtn.setAttribute("aria-pressed", "false");
    zoomFitPageBtn.textContent = "适应整页";

    zoomGroup.append(zoomOutBtn, zoomLabel, zoomInBtn, zoomResetBtn, zoomFitPageBtn);

    searchForm = document.createElement("form");
    searchForm.className = "pdf-viewer-search";
    searchForm.setAttribute("role", "search");
    searchForm.setAttribute("aria-label", "文内查页");
    searchForm.setAttribute("data-pdf-search-form", "");

    searchInput = document.createElement("input");
    searchInput.type = "search";
    searchInput.className = "pdf-viewer-search-input";
    searchInput.setAttribute("data-pdf-search-input", "");
    searchInput.placeholder = "文内查页…";
    searchInput.setAttribute("aria-label", "文内查页");
    searchInput.autocomplete = "off";
    searchInput.maxLength = 200;

    searchSubmitBtn = document.createElement("button");
    searchSubmitBtn.type = "submit";
    searchSubmitBtn.className = "button sm secondary";
    searchSubmitBtn.setAttribute("data-pdf-search-submit", "");
    searchSubmitBtn.textContent = "查页";

    searchClearBtn = document.createElement("button");
    searchClearBtn.type = "button";
    searchClearBtn.className = "button sm ghost";
    searchClearBtn.setAttribute("data-pdf-search-clear", "");
    searchClearBtn.setAttribute("aria-label", "清除文内查页");
    searchClearBtn.textContent = "清除";
    searchClearBtn.hidden = true;

    searchForm.append(searchInput, searchSubmitBtn, searchClearBtn);

    const actionsGroup = document.createElement("div");
    actionsGroup.className = "pdf-viewer-actions";

    if (allowAnnotate) {
      annotateBtn = document.createElement("button");
      annotateBtn.type = "button";
      annotateBtn.className = "button sm secondary";
      annotateBtn.setAttribute("data-pdf-annotate-page", "");
      annotateBtn.setAttribute("aria-label", "批注当前页");
      annotateBtn.textContent = "批注当前页";
      actionsGroup.append(annotateBtn);
    }

    outlineToggleBtn = document.createElement("button");
    outlineToggleBtn.type = "button";
    outlineToggleBtn.className = "button sm ghost";
    outlineToggleBtn.setAttribute("data-pdf-outline-toggle", "");
    outlineToggleBtn.setAttribute("aria-expanded", "false");
    outlineToggleBtn.setAttribute("aria-controls", outlineDrawerId);
    outlineToggleBtn.textContent = "目录";
    outlineToggleBtn.hidden = true;
    actionsGroup.append(outlineToggleBtn);

    const moreWrap = document.createElement("span");
    moreWrap.className = "pdf-more-wrap";

    moreTrigger = document.createElement("button");
    moreTrigger.type = "button";
    moreTrigger.className = "button sm ghost pdf-more-trigger";
    moreTrigger.setAttribute("command", "toggle-popover");
    moreTrigger.setAttribute("commandfor", popoverId);
    moreTrigger.setAttribute("data-popover-trigger", popoverId);
    moreTrigger.setAttribute("data-pdf-more-trigger", "");
    moreTrigger.setAttribute("aria-expanded", "false");
    moreTrigger.textContent = "更多 ▾";

    morePopover = document.createElement("div");
    morePopover.id = popoverId;
    morePopover.className = "action-popover pdf-more-popover";
    morePopover.setAttribute("data-anchored-popover", "");
    morePopover.setAttribute("data-pdf-more-popover", "");
    morePopover.setAttribute("popover", "auto");
    morePopover.setAttribute("aria-label", "更多阅读器操作");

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
    moreWrap.append(moreTrigger, morePopover);

    copyStatusEl = document.createElement("span");
    copyStatusEl.className = "pdf-viewer-copy-status copy-status";
    copyStatusEl.setAttribute("data-pdf-copy-status", "");
    copyStatusEl.setAttribute("role", "status");
    copyStatusEl.setAttribute("aria-live", "polite");

    actionsGroup.append(moreWrap, copyStatusEl);

    statusEl = document.createElement("span");
    statusEl.className = "pdf-viewer-status muted";
    statusEl.setAttribute("data-pdf-status", "");
    statusEl.setAttribute("aria-live", "polite");
    statusEl.textContent = "正在加载 PDF…";

    toolbar.append(navGroup, zoomGroup, searchForm, actionsGroup, statusEl);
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
    restoreDismissBtn.textContent = "×";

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

  if (!canvas) {
    canvas = document.createElement("canvas");
    canvas.className = "pdf-viewer-canvas";
    canvas.setAttribute("data-pdf-canvas", "");
    canvasWrap.append(canvas);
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
    outlineDrawer,
    outlineToggleBtn,
    canvasWrap,
    canvas,
    prevBtn,
    nextBtn,
    pageInput,
    totalEl,
    zoomOutBtn,
    zoomInBtn,
    zoomResetBtn,
    zoomFitPageBtn,
    zoomLabel,
    statusEl,
    searchForm,
    searchInput,
    searchSubmitBtn,
    searchClearBtn,
    annotateBtn,
    moreTrigger,
    morePopover,
    sepiaToggleBtn,
    copyLinkBtn,
    moreResetBtn,
    copyStatusEl,
  };
}

export function mountPdfViewer(root) {
  if (!root || root.dataset.pdfViewerMounted === "1") return null;
  const pdfUrl = root.dataset.pdfUrl || "";
  if (!pdfUrl) return null;
  root.dataset.pdfViewerMounted = "1";

  const instanceId = ++viewerInstanceSeq;
  const controls = ensureControls(root, instanceId);
  const fallbackFrame = root.querySelector("[data-pdf-fallback]");
  const pdfjsModuleUrl = root.dataset.pdfjsUrl || new URL("./pdf.min.mjs", import.meta.url).href;
  const workerModuleUrl = root.dataset.workerUrl || new URL("./pdf.worker.min.mjs", import.meta.url).href;
  const cmapsUrl = root.dataset.cmapsUrl || new URL("./cmaps/", import.meta.url).href;
  const pageMatchesUrl = (root.dataset.pageMatchesUrl || "").trim();
  const materialId = (root.dataset.materialId || "").trim();
  const versionId = (root.dataset.versionId || "").trim();
  const initialQuery = (root.dataset.initialQuery || "").trim().slice(0, 200);
  const storageKey = materialId && versionId ? `teaminfo:pdf-pos:m${materialId}:v${versionId}` : "";
  const popoverRuleKey = `pdf-more-popover:${controls.popoverId}`;
  const inDialog = Boolean(root.closest("dialog"));

  const findFallbackBar = () => {
    if (inDialog) {
      return root.closest("dialog")?.querySelector("[data-pdf-fallback-bar]") || null;
    }
    const scope = root.closest(".inline-preview-panel, [data-preview-workspace], #preview-section");
    return scope?.querySelector("[data-pdf-fallback-bar]") || document.querySelector("[data-pdf-fallback-bar]");
  };

  const readSavedProgress = () => {
    if (!storageKey) return null;
    try {
      const raw = window.localStorage.getItem(storageKey);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== "object") return null;
      const pageNum = parsePositiveInt(parsed.page);
      const parsedScale = Number.parseFloat(String(parsed.scale ?? ""));
      return {
        page: pageNum,
        scale: Number.isFinite(parsedScale) ? clampScale(parsedScale) : null,
      };
    } catch {
      return null;
    }
  };

  const hashPage = inDialog ? null : parsePageFromLocationHash();
  const attrPage = parsePositiveInt(root.dataset.initialPage);
  const savedProgress = readSavedProgress();

  let disposed = false;
  let hasDispatchedReady = false;
  let pdfjsLib = null;
  let moduleWorker = null;
  let pdfWorker = null;
  let loadingTask = null;
  let pdfDoc = null;
  let currentPage = hashPage || attrPage || savedProgress?.page || 1;
  let userScale = savedProgress?.scale ?? 1;
  let fitMode = "width";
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
    if (!storageKey || !pdfDoc || disposed) return;
    try {
      window.localStorage.setItem(
        storageKey,
        JSON.stringify({ page: currentPage, scale: clampScale(userScale) })
      );
    } catch {
      // Ignore storage quota or private mode errors
    }
  };

  const clearSavedProgress = () => {
    if (!storageKey) return;
    try {
      window.localStorage.removeItem(storageKey);
    } catch {
      // Ignore storage errors
    }
  };

  const setStatus = (msg) => {
    if (!disposed && controls.statusEl) controls.statusEl.textContent = msg;
  };

  const hideRestoreBanner = () => {
    if (controls.restoreBanner) controls.restoreBanner.hidden = true;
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

  const renderPage = async (targetPage, { persist = false } = {}) => {
    if (disposed || !pdfDoc) return;
    const total = pdfDoc.numPages;
    const clamped = Math.max(1, Math.min(total, targetPage));
    currentPage = clamped;
    syncControls();
    syncMatchBarSelection();
    if (persist) saveProgress();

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
      if (disposed || seq !== renderSeq) return;

      const baseViewport = page.getViewport({ scale: 1 });
      const liveClientWidth = controls.canvasWrap?.clientWidth || 0;
      const wrapWidth = Math.max(260, (liveClientWidth || 720) - 24);
      const fitWidthScale = wrapWidth / Math.max(1, baseViewport.width);
      let fitScale = fitWidthScale;
      if (fitMode === "page") {
        const liveHeight = controls.canvasWrap?.clientHeight || 0;
        const wrapHeight = Math.max(260, (liveHeight > 220 ? liveHeight : Math.round(window.innerHeight * 0.65)) - 24);
        const fitHeightScale = wrapHeight / Math.max(1, baseViewport.height);
        fitScale = Math.min(fitWidthScale, fitHeightScale);
      }
      const effectiveScale = Math.max(0.4, Math.min(3.5, fitScale * userScale));
      const viewport = page.getViewport({ scale: effectiveScale });
      const outputScale = Math.min(window.devicePixelRatio || 1, 2);

      const canvas = controls.canvas;
      const ctx = canvas.getContext("2d", { alpha: false });
      canvas.width = Math.max(1, Math.floor(viewport.width * outputScale));
      canvas.height = Math.max(1, Math.floor(viewport.height * outputScale));
      canvas.setAttribute("aria-label", `PDF 第 ${clamped} 页，共 ${total} 页`);

      if (ctx) {
        ctx.setTransform(outputScale, 0, 0, outputScale, 0, 0);
        const task = page.render({ canvasContext: ctx, viewport });
        activeRenderTask = task;
        await task.promise;
      }
      if (disposed || seq !== renderSeq) return;
      activeRenderTask = null;
      lastRenderedClientWidth = liveClientWidth;
      if (fallbackFrame) fallbackFrame.hidden = true;
      controls.canvas.hidden = false;
      root.dataset.pdfRenderState = "ready";
      const fbBar = findFallbackBar();
      if (fbBar) fbBar.hidden = true;
      setStatus(`第 ${clamped} / ${total} 页`);
      if (!hasDispatchedReady) {
        hasDispatchedReady = true;
        root.dispatchEvent(
          new CustomEvent("teaminfo:pdf-ready", {
            bubbles: true,
            detail: { page: clamped, total, materialId, versionId },
          })
        );
      }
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
      void renderPage(1, { persist: false });
    } else {
      currentPage = 1;
      syncControls();
    }
    window.TeamInfoCore?.announce?.("已清除阅读进度并回到第 1 页");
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
      return [];
    }
    if (!pageMatchesUrl) {
      activeMatches = [];
      matchFetchState = "done";
      renderMatchBar();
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
        goToPage(Number(activeMatches[0].page_number), { updateHash: !inDialog, persist: true });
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
    closeBtn.textContent = "×";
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

  // Popover fallback positioning & toggle synchronization (CSP-safe via TeamInfoCore.setCssRule)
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
    window.TeamInfoCore?.setCssRule?.(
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
    window.TeamInfoCore?.deleteCssRule?.(popoverRuleKey);
  };

  if (controls.morePopover && controls.moreTrigger) {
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

    if (typeof controls.morePopover.togglePopover !== "function") {
      controls.morePopover.hidden = true;
      controls.moreTrigger.addEventListener("click", () => {
        const nextOpen = controls.morePopover.hidden;
        controls.morePopover.hidden = !nextOpen;
        controls.morePopover.classList.toggle("is-open", nextOpen);
        controls.moreTrigger?.setAttribute("aria-expanded", String(nextOpen));
        if (nextOpen) positionMorePopoverFallback();
        else stopPopoverSync();
      });
    }
  }

  const closeMorePopover = () => {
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
      controls.morePopover.classList.remove("is-open");
      controls.moreTrigger?.setAttribute("aria-expanded", "false");
      stopPopoverSync();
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
      let restoredFromStorage = false;
      if (hashPage !== null) {
        resolvedStart = hashPage;
      } else if (attrPage !== null) {
        resolvedStart = attrPage;
      } else if (activeMatches.length > 0) {
        resolvedStart = Number(activeMatches[0].page_number) || 1;
      } else if (savedProgress?.page !== null && savedProgress?.page !== undefined) {
        resolvedStart = savedProgress.page;
        restoredFromStorage = true;
      }

      currentPage = Math.max(1, Math.min(pdfDoc.numPages, resolvedStart));
      if (restoredFromStorage && currentPage > 1 && controls.restoreBanner && controls.restoreTextEl) {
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

  controls.prevBtn?.addEventListener("click", () =>
    goToPage(currentPage - 1, { updateHash: !inDialog, persist: true })
  );
  controls.nextBtn?.addEventListener("click", () =>
    goToPage(currentPage + 1, { updateHash: !inDialog, persist: true })
  );
  controls.zoomOutBtn?.addEventListener("click", () => {
    userScale = clampScale(userScale - 0.2);
    void renderPage(currentPage, { persist: true });
  });
  controls.zoomInBtn?.addEventListener("click", () => {
    userScale = clampScale(userScale + 0.2);
    void renderPage(currentPage, { persist: true });
  });
  controls.zoomResetBtn?.addEventListener("click", () => {
    fitMode = "width";
    userScale = 1;
    void renderPage(currentPage, { persist: true });
  });
  controls.zoomFitPageBtn?.addEventListener("click", () => {
    fitMode = "page";
    userScale = 1;
    void renderPage(currentPage, { persist: true });
  });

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
    const reqEvent = new CustomEvent("teaminfo:pdf-annotate-request", {
      bubbles: true,
      cancelable: true,
      detail: { page: currentPage, materialId, versionId },
    });
    const notCancelled = root.dispatchEvent(reqEvent);
    if (!notCancelled) return;

    const locInput = document.getElementById("ann-location-input");
    if (inDialog || !locInput) {
      const rawDetailUrl =
        root.dataset.detailUrl ||
        document.querySelector("#quick-preview-dialog [data-qp-detail]")?.getAttribute("href") ||
        (materialId ? `/materials/${materialId}/` : "");
      if (rawDetailUrl) {
        const targetUrl = new URL(rawDetailUrl, window.location.origin);
        targetUrl.searchParams.set("page", String(currentPage));
        targetUrl.hash = "annotations-section";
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
      inDialog && root.dataset.detailUrl
        ? root.dataset.detailUrl
        : `${window.location.origin}${window.location.pathname}`;
    const targetUrl = new URL(baseHref, window.location.origin);
    const linkQuery = activeQuery || (controls.searchInput?.value || "").trim();
    if (linkQuery) {
      targetUrl.searchParams.set("q", linkQuery);
    }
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
            void renderPage(currentPage, { persist: false });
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
    window.removeEventListener("pagehide", cleanup);
    document.removeEventListener("teaminfo:pdf-jump", handleJumpEvent);
    document.removeEventListener("teaminfo:pdf-paper-tone-change", handleToneSync);
    root.removeEventListener("keydown", handleRootKeydown);
    root.removeEventListener("teaminfo:preview-panel-shown", handlePanelShown);
    stopPopoverSync();
    searchAbortCtrl?.abort();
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
