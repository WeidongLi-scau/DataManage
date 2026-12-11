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

function ensureControls(root) {
  let canvasWrap = root.querySelector("[data-pdf-canvas-wrap]");
  let canvas = root.querySelector("[data-pdf-canvas]");
  let prevBtn = root.querySelector("[data-pdf-prev]");
  let nextBtn = root.querySelector("[data-pdf-next]");
  let pageInput = root.querySelector("[data-pdf-page-input]");
  let totalEl = root.querySelector("[data-pdf-page-total]");
  let zoomOutBtn = root.querySelector("[data-pdf-zoom-out]");
  let zoomInBtn = root.querySelector("[data-pdf-zoom-in]");
  let zoomResetBtn = root.querySelector("[data-pdf-zoom-reset]");
  let zoomLabel = root.querySelector("[data-pdf-zoom-label]");
  let statusEl = root.querySelector("[data-pdf-status]");
  let searchForm = root.querySelector("[data-pdf-search-form]");
  let searchInput = root.querySelector("[data-pdf-search-input]");
  let searchSubmitBtn = root.querySelector("[data-pdf-search-submit]");
  let searchClearBtn = root.querySelector("[data-pdf-search-clear]");
  let annotateBtn = root.querySelector("[data-pdf-annotate-page]");
  let copyLinkBtn = root.querySelector("[data-pdf-copy-link]");
  let copyStatusEl = root.querySelector("[data-pdf-copy-status]");
  let resetProgressBtn = root.querySelector("[data-pdf-reset-progress]");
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
    zoomResetBtn.textContent = "适应宽度";

    zoomGroup.append(zoomOutBtn, zoomLabel, zoomInBtn, zoomResetBtn);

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

    if (document.getElementById("ann-location-input")) {
      annotateBtn = document.createElement("button");
      annotateBtn.type = "button";
      annotateBtn.className = "button sm secondary";
      annotateBtn.setAttribute("data-pdf-annotate-page", "");
      annotateBtn.setAttribute("aria-label", "批注当前页");
      annotateBtn.textContent = "批注当前页";
      actionsGroup.append(annotateBtn);
    }

    const copyWrap = document.createElement("span");
    copyWrap.className = "pdf-viewer-copy-wrap copy-control";

    copyLinkBtn = document.createElement("button");
    copyLinkBtn.type = "button";
    copyLinkBtn.className = "button sm ghost";
    copyLinkBtn.setAttribute("data-pdf-copy-link", "");
    copyLinkBtn.title = "复制当前页链接";
    copyLinkBtn.textContent = "复制本页链接";

    copyStatusEl = document.createElement("span");
    copyStatusEl.className = "pdf-viewer-copy-status copy-status";
    copyStatusEl.setAttribute("data-pdf-copy-status", "");
    copyStatusEl.setAttribute("role", "status");
    copyStatusEl.setAttribute("aria-live", "polite");

    copyWrap.append(copyLinkBtn, copyStatusEl);

    resetProgressBtn = document.createElement("button");
    resetProgressBtn.type = "button";
    resetProgressBtn.className = "button sm ghost";
    resetProgressBtn.setAttribute("data-pdf-reset-progress", "");
    resetProgressBtn.setAttribute("aria-label", "重置第 1 页（清除阅读进度）");
    resetProgressBtn.title = "清除阅读进度并回到第 1 页";
    resetProgressBtn.textContent = "重置第 1 页";

    actionsGroup.append(copyWrap, resetProgressBtn);

    statusEl = document.createElement("span");
    statusEl.className = "pdf-viewer-status muted";
    statusEl.setAttribute("data-pdf-status", "");
    statusEl.setAttribute("aria-live", "polite");
    statusEl.textContent = "正在加载 PDF…";

    toolbar.append(navGroup, zoomGroup, searchForm, actionsGroup, statusEl);
    root.prepend(toolbar);
  }

  if (!matchBar) {
    matchBar = document.createElement("div");
    matchBar.className = "pdf-viewer-match-bar";
    matchBar.setAttribute("data-pdf-match-bar", "");
    matchBar.setAttribute("role", "region");
    matchBar.setAttribute("aria-label", "文内关键词命中页码");
    matchBar.hidden = true;
    toolbar.after(matchBar);
  }

  if (!canvasWrap) {
    canvasWrap = document.createElement("div");
    canvasWrap.className = "pdf-viewer-canvas-wrap";
    canvasWrap.setAttribute("data-pdf-canvas-wrap", "");
    canvasWrap.tabIndex = 0;
    canvasWrap.setAttribute("role", "region");
    canvasWrap.setAttribute("aria-label", "PDF 页面画布");
    root.append(canvasWrap);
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
    toolbar,
    matchBar,
    canvasWrap,
    canvas,
    prevBtn,
    nextBtn,
    pageInput,
    totalEl,
    zoomOutBtn,
    zoomInBtn,
    zoomResetBtn,
    zoomLabel,
    statusEl,
    searchForm,
    searchInput,
    searchSubmitBtn,
    searchClearBtn,
    annotateBtn,
    copyLinkBtn,
    copyStatusEl,
    resetProgressBtn,
  };
}

async function mountPdfViewer(root) {
  if (!root || root.dataset.pdfViewerMounted === "1") return null;
  const pdfUrl = root.dataset.pdfUrl || "";
  if (!pdfUrl) return null;
  root.dataset.pdfViewerMounted = "1";

  const controls = ensureControls(root);
  const fallbackFrame = root.querySelector("[data-pdf-fallback]");
  const pdfjsModuleUrl = root.dataset.pdfjsUrl || new URL("./pdf.min.mjs", import.meta.url).href;
  const workerModuleUrl = root.dataset.workerUrl || new URL("./pdf.worker.min.mjs", import.meta.url).href;
  const cmapsUrl = root.dataset.cmapsUrl || new URL("./cmaps/", import.meta.url).href;
  const pageMatchesUrl = (root.dataset.pageMatchesUrl || "").trim();
  const materialId = (root.dataset.materialId || "").trim();
  const versionId = (root.dataset.versionId || "").trim();
  const initialQuery = (root.dataset.initialQuery || "").trim().slice(0, 200);
  const storageKey = materialId && versionId ? `teaminfo:pdf-pos:m${materialId}:v${versionId}` : "";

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

  const hashPage = parsePageFromLocationHash();
  const attrPage = parsePositiveInt(root.dataset.initialPage);
  const savedProgress = readSavedProgress();

  let pdfjsLib;
  let moduleWorker = null;
  let pdfWorker = null;
  let pdfDoc = null;
  let currentPage = hashPage || attrPage || savedProgress?.page || 1;
  let userScale = savedProgress?.scale ?? 1;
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

  const saveProgress = () => {
    if (!storageKey || !pdfDoc) return;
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
    if (controls.statusEl) controls.statusEl.textContent = msg;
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
    if (!bar) return;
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
      if (target) goToPage(target, { updateHash: true, persist: true });
    });

    const nextMatchBtn = document.createElement("button");
    nextMatchBtn.type = "button";
    nextMatchBtn.className = "button sm ghost";
    nextMatchBtn.setAttribute("data-pdf-match-next", "");
    nextMatchBtn.setAttribute("aria-label", "下一命中页");
    nextMatchBtn.textContent = "下一命中页";
    nextMatchBtn.addEventListener("click", () => {
      const target = findNextMatchPage();
      if (target) goToPage(target, { updateHash: true, persist: true });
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
        goToPage(pageNum, { updateHash: true, persist: true });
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
    if (!pdfDoc) return;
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
      if (seq !== renderSeq) return;

      const baseViewport = page.getViewport({ scale: 1 });
      const liveClientWidth = controls.canvasWrap?.clientWidth || 0;
      const wrapWidth = Math.max(260, (liveClientWidth || 720) - 24);
      const fitScale = wrapWidth / Math.max(1, baseViewport.width);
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
      if (seq !== renderSeq) return;
      activeRenderTask = null;
      lastRenderedClientWidth = liveClientWidth;
      if (fallbackFrame) fallbackFrame.hidden = true;
      controls.canvas.hidden = false;
      setStatus(`第 ${clamped} / ${total} 页`);
    } catch (err) {
      if (err && err.name === "RenderingCancelledException") return;
      setStatus("PDF 渲染失败，可尝试刷新或下载原件。");
      if (fallbackFrame) fallbackFrame.hidden = false;
    }
  };

  const goToPage = (pageNum, { updateHash = false, persist = true } = {}) => {
    if (!pdfDoc) {
      currentPage = Math.max(1, pageNum);
      return;
    }
    const clamped = Math.max(1, Math.min(pdfDoc.numPages, pageNum));
    if (updateHash) {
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

  const runPageMatchSearch = async (rawQuery, { jumpToFirst = true, showLoading = true, announceResult = true } = {}) => {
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
      if (mySeq !== searchSeq) return [];
      if (!resp.ok) {
        activeMatches = [];
        matchFetchState = "error";
        renderMatchBar();
        return [];
      }
      const data = await resp.json();
      if (mySeq !== searchSeq) return [];
      const rawMatches = Array.isArray(data?.matches) ? data.matches : [];
      activeMatches = rawMatches.filter((item) => Number.isFinite(Number(item?.page_number)) && Number(item.page_number) >= 1);
      matchFetchState = "done";
      renderMatchBar();
      if (jumpToFirst && activeMatches.length > 0 && pdfDoc) {
        goToPage(Number(activeMatches[0].page_number), { updateHash: true, persist: true });
      }
      if (announceResult) {
        window.TeamInfoCore?.announce?.(
          activeMatches.length > 0 ? `文内查页共命中 ${activeMatches.length} 页` : "未在已提取页码中找到匹配"
        );
      }
      return activeMatches;
    } catch (err) {
      if (err?.name === "AbortError" || mySeq !== searchSeq) return [];
      activeMatches = [];
      matchFetchState = "error";
      renderMatchBar();
      return [];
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

  try {
    pdfjsLib = await import(pdfjsModuleUrl);
    pdfjsLib.GlobalWorkerOptions.workerSrc = workerModuleUrl;
    if (typeof Worker !== "undefined") {
      moduleWorker = new Worker(workerModuleUrl, { type: "module" });
      pdfWorker = new pdfjsLib.PDFWorker({ port: moduleWorker });
    }
    const loadingTask = pdfjsLib.getDocument({
      url: pdfUrl,
      worker: pdfWorker || undefined,
      cMapUrl: cmapsUrl,
      cMapPacked: true,
      isEvalSupported: false,
    });
    pdfDoc = await loadingTask.promise;

    if (initialMatchPromise && hashPage === null && attrPage === null) {
      await initialMatchPromise;
    }

    let resolvedStart = 1;
    if (hashPage !== null) {
      resolvedStart = hashPage;
    } else if (attrPage !== null) {
      resolvedStart = attrPage;
    } else if (activeMatches.length > 0) {
      resolvedStart = Number(activeMatches[0].page_number) || 1;
    } else if (savedProgress?.page !== null && savedProgress?.page !== undefined) {
      resolvedStart = savedProgress.page;
    }

    currentPage = Math.max(1, Math.min(pdfDoc.numPages, resolvedStart));
    syncControls();
    syncMatchBarSelection();
    await renderPage(currentPage, { persist: false });
  } catch {
    setStatus("无法启用增强 PDF 阅读器，已切换至浏览器内置预览。");
    if (fallbackFrame) fallbackFrame.hidden = false;
  }

  controls.prevBtn?.addEventListener("click", () => goToPage(currentPage - 1, { updateHash: true, persist: true }));
  controls.nextBtn?.addEventListener("click", () => goToPage(currentPage + 1, { updateHash: true, persist: true }));
  controls.zoomOutBtn?.addEventListener("click", () => {
    userScale = clampScale(userScale - 0.2);
    void renderPage(currentPage, { persist: true });
  });
  controls.zoomInBtn?.addEventListener("click", () => {
    userScale = clampScale(userScale + 0.2);
    void renderPage(currentPage, { persist: true });
  });
  controls.zoomResetBtn?.addEventListener("click", () => {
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
    const locInput = document.getElementById("ann-location-input");
    if (!locInput) return;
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

  controls.copyLinkBtn?.addEventListener("click", async () => {
    const targetUrl = new URL(window.location.origin + window.location.pathname);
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
    if (controls.copyStatusEl) {
      controls.copyStatusEl.textContent = copied ? okMsg : "复制失败，请手动复制";
    }
  });

  controls.resetProgressBtn?.addEventListener("click", () => {
    clearSavedProgress();
    userScale = 1;
    if (parsePageFromLocationHash() !== null) {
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
  });

  if (controls.pageInput) {
    controls.pageInput.addEventListener("change", () => {
      const parsed = Number.parseInt(controls.pageInput.value, 10);
      if (Number.isFinite(parsed) && parsed >= 1) {
        goToPage(parsed, { updateHash: true, persist: true });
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
          goToPage(parsed, { updateHash: true, persist: true });
        }
      }
    });
  }

  const handleRootKeydown = (event) => {
    if (root.closest("[hidden]")) return;
    if (isImeEvent(event)) return;
    if (isTypingTargetLocal(event.target)) return;
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    if (!pdfDoc) return;

    if (event.key === "ArrowLeft" || event.key === "PageUp") {
      event.preventDefault();
      if (currentPage > 1) {
        goToPage(currentPage - 1, { updateHash: true, persist: true });
      }
    } else if (event.key === "ArrowRight" || event.key === "PageDown") {
      event.preventDefault();
      if (currentPage < pdfDoc.numPages) {
        goToPage(currentPage + 1, { updateHash: true, persist: true });
      }
    } else if (event.key === "Home" && (event.target === controls.canvasWrap || event.target === root)) {
      event.preventDefault();
      goToPage(1, { updateHash: true, persist: true });
    } else if (event.key === "End" && (event.target === controls.canvasWrap || event.target === root)) {
      event.preventDefault();
      goToPage(pdfDoc.numPages, { updateHash: true, persist: true });
    }
  };
  root.addEventListener("keydown", handleRootKeydown);

  const handlePanelShown = () => {
    if (root.closest("[hidden]") || !pdfDoc) return;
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
      if (root.closest("[hidden]") || !pdfDoc) return;
      const liveW = controls.canvasWrap?.clientWidth || 0;
      if (liveW <= 0) return;
      if (lastRenderedClientWidth === 0 || Math.abs(liveW - lastRenderedClientWidth) >= 12) {
        if (resizeTimer !== null) clearTimeout(resizeTimer);
        resizeTimer = setTimeout(() => {
          resizeTimer = null;
          if (!root.closest("[hidden]") && pdfDoc && (controls.canvasWrap?.clientWidth || 0) > 0) {
            void renderPage(currentPage, { persist: false });
          }
        }, 120);
      }
    });
    resizeObserver.observe(controls.canvasWrap);
  }

  const handleHashChange = () => {
    const hashPageNext = parsePageFromLocationHash();
    if (hashPageNext !== null) {
      goToPage(hashPageNext, { updateHash: false, persist: true });
    }
  };
  window.addEventListener("hashchange", handleHashChange);

  const handleJumpEvent = (event) => {
    const detail = event?.detail || {};
    const pageNum =
      typeof detail.page === "number" && Number.isFinite(detail.page)
        ? Math.floor(detail.page)
        : parsePageNumberFromHint(detail.page || detail.hint);
    if (pageNum && pageNum >= 1) {
      goToPage(pageNum, { updateHash: true, persist: true });
      root.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  };
  root.addEventListener("teaminfo:pdf-jump", handleJumpEvent);
  document.addEventListener("teaminfo:pdf-jump", handleJumpEvent);

  const cleanup = () => {
    window.removeEventListener("hashchange", handleHashChange);
    document.removeEventListener("teaminfo:pdf-jump", handleJumpEvent);
    root.removeEventListener("keydown", handleRootKeydown);
    root.removeEventListener("teaminfo:preview-panel-shown", handlePanelShown);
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
    }
    if (activeRenderTask) {
      try {
        activeRenderTask.cancel();
      } catch {
        // ignore
      }
    }
    if (pdfWorker) {
      try {
        pdfWorker.destroy();
      } catch {
        // ignore
      }
    }
    if (moduleWorker) {
      try {
        moduleWorker.terminate();
      } catch {
        // ignore
      }
    }
  };
  window.addEventListener("pagehide", cleanup, { once: true });

  return { goToPage, cleanup };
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

    const viewer = document.querySelector("[data-pdf-viewer]");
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

export function initPdfViewers(scope = document) {
  bindJumpLinks();
  scope.querySelectorAll("[data-pdf-viewer]").forEach((el) => {
    void mountPdfViewer(el);
  });
}

if (typeof document !== "undefined") {
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => initPdfViewers(document));
  } else {
    initPdfViewers(document);
  }
}
