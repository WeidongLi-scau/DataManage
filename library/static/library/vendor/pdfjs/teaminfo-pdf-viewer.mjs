/**
 * TeamInfo Offline PDF.js Canvas Viewer (Apache-2.0 wrapper around pdfjs-dist v4).
 *
 * Security & CSP invariants:
 * - Canvas-only rendering (NO TextLayer / AnnotationLayer inline styles).
 * - Zero .style / setAttribute('style', ...) / .cssText writes.
 * - Same-origin .mjs module worker via Worker(..., { type: "module" }); never blob:.
 * - Progressive enhancement: leaves <noscript> / fallback <iframe> visible until first page renders.
 */

const PAGE_HINT_PATTERNS = [
  /(?:^|[\s(,;:/])(?:第\s*(\d{1,5})\s*页)/i,
  /(?:^|[\s(,;:/])(?:page|pg)\s*[:.#-]?\s*(\d{1,5})\b/i,
  /(?:^|[\s(,;:/])p\.?\s*(\d{1,5})\b/i,
  /^#?page=(\d{1,5})$/i,
];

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

function parsePageFromLocationHash() {
  const rawHash = window.location.hash || "";
  if (!rawHash) return null;
  const match = /[#&]page=(\d{1,5})\b/i.exec(rawHash);
  if (!match) return null;
  const num = Number.parseInt(match[1], 10);
  return Number.isFinite(num) && num >= 1 ? num : null;
}

function isImeEvent(event) {
  return Boolean(event?.isComposing || event?.keyCode === 229);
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

  if (!root.querySelector("[data-pdf-toolbar]")) {
    const toolbar = document.createElement("div");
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

    statusEl = document.createElement("span");
    statusEl.className = "pdf-viewer-status muted";
    statusEl.setAttribute("data-pdf-status", "");
    statusEl.setAttribute("aria-live", "polite");
    statusEl.textContent = "正在加载 PDF…";

    toolbar.append(navGroup, zoomGroup, statusEl);
    root.prepend(toolbar);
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

  return {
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

  let pdfjsLib;
  let moduleWorker = null;
  let pdfWorker = null;
  let pdfDoc = null;
  let currentPage = parsePageFromLocationHash() || Number.parseInt(root.dataset.initialPage || "1", 10) || 1;
  let userScale = 1;
  let activeRenderTask = null;
  let renderSeq = 0;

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

  const renderPage = async (targetPage) => {
    if (!pdfDoc) return;
    const total = pdfDoc.numPages;
    const clamped = Math.max(1, Math.min(total, targetPage));
    currentPage = clamped;
    syncControls();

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
      const wrapWidth = Math.max(260, (controls.canvasWrap?.clientWidth || 720) - 24);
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
      if (fallbackFrame) fallbackFrame.hidden = true;
      controls.canvas.hidden = false;
      setStatus(`第 ${clamped} / ${total} 页`);
    } catch (err) {
      if (err && err.name === "RenderingCancelledException") return;
      setStatus("PDF 渲染失败，可尝试刷新或下载原件。");
      if (fallbackFrame) fallbackFrame.hidden = false;
    }
  };

  const goToPage = (pageNum, { updateHash = false } = {}) => {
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
    void renderPage(clamped);
  };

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
    currentPage = Math.max(1, Math.min(pdfDoc.numPages, currentPage));
    syncControls();
    await renderPage(currentPage);
  } catch {
    setStatus("无法启用增强 PDF 阅读器，已切换至浏览器内置预览。");
    if (fallbackFrame) fallbackFrame.hidden = false;
  }

  controls.prevBtn?.addEventListener("click", () => goToPage(currentPage - 1, { updateHash: true }));
  controls.nextBtn?.addEventListener("click", () => goToPage(currentPage + 1, { updateHash: true }));
  controls.zoomOutBtn?.addEventListener("click", () => {
    userScale = Math.max(0.6, Math.round((userScale - 0.2) * 10) / 10);
    void renderPage(currentPage);
  });
  controls.zoomInBtn?.addEventListener("click", () => {
    userScale = Math.min(2.4, Math.round((userScale + 0.2) * 10) / 10);
    void renderPage(currentPage);
  });
  controls.zoomResetBtn?.addEventListener("click", () => {
    userScale = 1;
    void renderPage(currentPage);
  });

  if (controls.pageInput) {
    controls.pageInput.addEventListener("change", () => {
      const parsed = Number.parseInt(controls.pageInput.value, 10);
      if (Number.isFinite(parsed) && parsed >= 1) {
        goToPage(parsed, { updateHash: true });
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
          goToPage(parsed, { updateHash: true });
        }
      }
    });
  }

  const handleHashChange = () => {
    const hashPage = parsePageFromLocationHash();
    if (hashPage !== null) {
      goToPage(hashPage);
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
      goToPage(pageNum, { updateHash: true });
      root.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  };
  root.addEventListener("teaminfo:pdf-jump", handleJumpEvent);
  document.addEventListener("teaminfo:pdf-jump", handleJumpEvent);

  const cleanup = () => {
    window.removeEventListener("hashchange", handleHashChange);
    document.removeEventListener("teaminfo:pdf-jump", handleJumpEvent);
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
