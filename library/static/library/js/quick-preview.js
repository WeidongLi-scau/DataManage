(() => {
  document.addEventListener("DOMContentLoaded", () => {
    const core = window.TeamInfoCore || {};
    const bindLightDismiss = core.bindLightDismiss || (() => {});
    const isTypingTarget = core.isTypingTarget || (() => false);
    const isImeEvent = core.isImeEvent || ((event) => Boolean(event?.isComposing || event?.keyCode === 229));
    const announce = core.announce || (() => {});
    const invalidateQuickSearchCache = core.invalidateQuickSearchCache || (() => {});

    // §18 Reusable Inline Quick Preview Modal (<dialog id="quick-preview-dialog"> with Prev/Next)
    const qpDialog = document.getElementById("quick-preview-dialog");
    if (!qpDialog || typeof qpDialog.showModal !== "function") return;

    bindLightDismiss(qpDialog);
    const qpTitle = qpDialog.querySelector("#quick-preview-title");
    const qpSub = qpDialog.querySelector("[data-qp-sub]");
    const qpBody = qpDialog.querySelector("[data-qp-body]");
    const qpPrev = qpDialog.querySelector("[data-qp-prev]");
    const qpNext = qpDialog.querySelector("[data-qp-next]");
    const qpCounter = qpDialog.querySelector("[data-qp-counter]");
    const qpDetail = qpDialog.querySelector("[data-qp-detail]");
    const qpDownload = qpDialog.querySelector("[data-qp-download]");
    const qpStandalone = qpDialog.querySelector("[data-qp-standalone]");
    let qpList = [];
    let qpIdx = -1;
    let qpAbort = null;
    let qpReqSeq = 0;
    let qpLastTrigger = null;
    let katexLoadPromise = null;

    const loadSameOriginScript = (src) =>
      new Promise((resolve, reject) => {
        if (!src) {
          resolve(false);
          return;
        }
        let resolvedUrl;
        try {
          resolvedUrl = new URL(src, window.location.origin);
        } catch {
          resolve(false);
          return;
        }
        if (resolvedUrl.origin !== window.location.origin) {
          resolve(false);
          return;
        }
        const existing = Array.from(document.querySelectorAll("script[src]")).find(
          (el) => el.src === resolvedUrl.href
        );
        if (existing) {
          if (existing.dataset.loaded === "1") {
            resolve(true);
            return;
          }
          existing.addEventListener("load", () => resolve(true), { once: true });
          existing.addEventListener("error", () => reject(new Error("Script load failed")), { once: true });
          return;
        }
        const script = document.createElement("script");
        script.src = resolvedUrl.href;
        script.defer = true;
        script.addEventListener(
          "load",
          () => {
            script.dataset.loaded = "1";
            resolve(true);
          },
          { once: true }
        );
        script.addEventListener("error", () => reject(new Error("Script load failed")), { once: true });
        document.head.append(script);
      });

    const ensureKatexRendered = async (container) => {
      if (!container) return;
      const mathNodes = container.querySelectorAll(
        "[data-katex], .math-inline, .math-display, .arithmatex, code.language-math"
      );
      if (!mathNodes.length) return;
      if (!(window.katex && typeof window.katex.renderToString === "function")) {
        if (!katexLoadPromise) {
          const katexSrc = qpDialog.dataset.katexSrc || "";
          const renderSrc = qpDialog.dataset.katexRenderSrc || "";
          katexLoadPromise = (async () => {
            await loadSameOriginScript(katexSrc);
            await loadSameOriginScript(renderSrc);
          })().catch(() => {
            katexLoadPromise = null;
          });
        }
        await katexLoadPromise;
      }
      if (window.katex && typeof window.katex.renderToString === "function") {
        document.dispatchEvent(new CustomEvent("teaminfo:render-math", { detail: { root: container } }));
      }
    };

    const enhanceQuickPreviewStage = (container) => {
      if (!container) return;
      container.querySelectorAll("[data-xlsx-viewer]").forEach((viewer) => {
        const tabs = Array.from(viewer.querySelectorAll("[data-xlsx-tab]"));
        const panels = Array.from(viewer.querySelectorAll("[data-xlsx-panel]"));
        if (!tabs.length || !panels.length) return;

        const activateSheet = (sheetIdx, { focusTab = false } = {}) => {
          const targetStr = String(sheetIdx);
          tabs.forEach((tab) => {
            const active = tab.dataset.xlsxTab === targetStr;
            tab.setAttribute("aria-selected", String(active));
            if (active) {
              tab.scrollIntoView({ block: "nearest", inline: "nearest" });
              if (focusTab) tab.focus();
            }
          });
          panels.forEach((panel) => {
            panel.hidden = panel.dataset.xlsxPanel !== targetStr;
          });
        };

        tabs.forEach((tab, idx) => {
          tab.addEventListener("click", () => activateSheet(tab.dataset.xlsxTab));
          tab.addEventListener("keydown", (event) => {
            if (isImeEvent(event)) return;
            let nextIdx = -1;
            if (event.key === "ArrowRight") nextIdx = (idx + 1) % tabs.length;
            else if (event.key === "ArrowLeft") nextIdx = (idx - 1 + tabs.length) % tabs.length;
            else if (event.key === "Home") nextIdx = 0;
            else if (event.key === "End") nextIdx = tabs.length - 1;
            if (nextIdx >= 0) {
              event.preventDefault();
              event.stopPropagation();
              activateSheet(tabs[nextIdx].dataset.xlsxTab, { focusTab: true });
            }
          });
        });
      });

      container.querySelectorAll("[data-tiff-viewer]").forEach((viewer) => {
        const baseUrl = viewer.dataset.tiffBaseUrl || "";
        const total = Number.parseInt(viewer.dataset.tiffPageCount || "1", 10) || 1;
        let curPage = Number.parseInt(viewer.dataset.tiffCurrentPage || "1", 10) || 1;
        const imgEl = viewer.querySelector("[data-tiff-img]");
        const labelEl = viewer.querySelector("[data-tiff-page-label]");
        const prevBtn = viewer.querySelector("[data-tiff-prev]");
        const nextBtn = viewer.querySelector("[data-tiff-next]");
        if (!baseUrl || !imgEl || total <= 1) return;

        const goTiffPage = (pageNum) => {
          curPage = Math.max(1, Math.min(total, pageNum));
          viewer.dataset.tiffCurrentPage = String(curPage);
          const nextUrl = new URL(baseUrl, window.location.origin);
          nextUrl.searchParams.set("page", String(curPage));
          imgEl.src = nextUrl.pathname + nextUrl.search;
          imgEl.alt = `第 ${curPage} 页`;
          if (labelEl) labelEl.textContent = String(curPage);
          if (prevBtn) prevBtn.disabled = curPage <= 1;
          if (nextBtn) nextBtn.disabled = curPage >= total;
        };

        prevBtn?.addEventListener("click", () => goTiffPage(curPage - 1));
        nextBtn?.addEventListener("click", () => goTiffPage(curPage + 1));
      });

      ensureKatexRendered(container);
    };

    const renderSkeleton = () => {
      if (!qpBody) return;
      const sk = document.createElement("div");
      sk.className = "quick-preview-skeleton";
      sk.setAttribute("aria-busy", "true");
      const b1 = document.createElement("div");
      b1.className = "quick-preview-skeleton-bar";
      const b2 = document.createElement("div");
      b2.className = "quick-preview-skeleton-bar is-wide";
      const b3 = document.createElement("div");
      b3.className = "quick-preview-skeleton-bar is-tall";
      sk.append(b1, b2, b3);
      qpBody.replaceChildren(sk);
    };

    const renderQpError = (msg, fallbackUrl) => {
      if (!qpBody) return;
      const box = document.createElement("div");
      box.className = "empty-state preview-empty-flat";
      const heading = document.createElement("h2");
      heading.textContent = "无法加载快速预览";
      const p = document.createElement("p");
      p.textContent = msg || "请尝试在独立预览页打开或直接下载原件。";
      box.append(heading, p);
      if (fallbackUrl) {
        const a = document.createElement("a");
        a.className = "button sm secondary";
        a.href = fallbackUrl;
        a.textContent = "前往独立预览页";
        box.append(a);
      }
      qpBody.replaceChildren(box);
    };

    const syncQpNav = () => {
      const total = qpList.length;
      const prevWasFocused = document.activeElement === qpPrev;
      const nextWasFocused = document.activeElement === qpNext;
      if (qpPrev) qpPrev.disabled = qpIdx <= 0;
      if (qpNext) qpNext.disabled = qpIdx < 0 || qpIdx >= total - 1;
      if (qpCounter) {
        qpCounter.textContent = total > 1 ? `${qpIdx + 1} / ${total}` : "";
        qpCounter.hidden = total <= 1;
      }
      if (qpPrev) qpPrev.hidden = total <= 1;
      if (qpNext) qpNext.hidden = total <= 1;
      if ((prevWasFocused && qpPrev?.disabled) || (nextWasFocused && qpNext?.disabled)) {
        qpBody?.focus({ preventScroll: true });
      }
    };

    const loadQuickPreview = async (index) => {
      if (index < 0 || index >= qpList.length) return;
      qpIdx = index;
      const trigger = qpList[qpIdx];
      const previewHref = (trigger.getAttribute("href") || "").trim();
      const titleHint = trigger.dataset.previewTitle || "在线预览";
      if (qpTitle) qpTitle.textContent = titleHint;
      if (qpSub) qpSub.textContent = "正在加载预览…";
      if (qpStandalone) qpStandalone.href = previewHref || "#";
      if (qpDetail) {
        const detailHref = trigger.dataset.detailUrl || "";
        qpDetail.href = detailHref || previewHref || "#";
        qpDetail.hidden = !detailHref;
      }
      if (qpDownload) {
        const dlHref = trigger.dataset.downloadUrl || "";
        qpDownload.href = dlHref || "#";
        qpDownload.hidden = !dlHref;
      }
      syncQpNav();
      if (!previewHref) {
        renderQpError("缺少有效的预览地址，请进入资料详情页查看。", trigger.dataset.detailUrl || "");
        if (qpSub) qpSub.textContent = "";
        return;
      }
      renderSkeleton();

      qpAbort?.abort();
      qpAbort = new AbortController();
      const reqId = ++qpReqSeq;
      try {
        const url = new URL(previewHref, window.location.origin);
        url.searchParams.set("fragment", "1");
        const resp = await fetch(url.toString(), {
          headers: {
            Accept: "application/json",
            "X-Requested-With": "XMLHttpRequest",
          },
          credentials: "same-origin",
          signal: qpAbort.signal,
        });
        const data = await resp.json().catch(() => null);
        if (reqId !== qpReqSeq || !qpDialog.open) return;
        if (!resp.ok || !data || !data.ok) {
          invalidateQuickSearchCache();
          renderQpError(data?.error || "预览加载失败，请重试或前往独立页面查看。", previewHref);
          if (qpSub) qpSub.textContent = "";
          return;
        }
        invalidateQuickSearchCache();
        if (qpTitle) qpTitle.textContent = data.title || titleHint;
        if (qpSub) qpSub.textContent = [data.filename, data.version_label].filter(Boolean).join(" · ");
        if (qpDetail && data.detail_url) {
          qpDetail.href = data.detail_url;
          qpDetail.hidden = false;
        }
        if (qpDownload && data.download_url) {
          qpDownload.href = data.download_url;
          qpDownload.hidden = false;
        }
        if (qpStandalone && data.preview_page_url) {
          qpStandalone.href = data.preview_page_url;
        }
        if (qpBody) {
          qpBody.innerHTML = data.html || "";
          qpBody.scrollTop = 0;
          enhanceQuickPreviewStage(qpBody);
        }
        announce(`正在预览：${data.title || titleHint}`);
      } catch (err) {
        if (reqId === qpReqSeq && qpDialog.open && err?.name !== "AbortError") {
          invalidateQuickSearchCache();
          renderQpError("网络连接中断或预览请求超时。", previewHref);
          if (qpSub) qpSub.textContent = "";
        }
      }
    };

    qpPrev?.addEventListener("click", () => loadQuickPreview(qpIdx - 1));
    qpNext?.addEventListener("click", () => loadQuickPreview(qpIdx + 1));

    qpDialog.addEventListener("keydown", (event) => {
      if (isImeEvent(event) || isTypingTarget(event.target)) return;
      if (event.key === "ArrowLeft" && qpIdx > 0) {
        event.preventDefault();
        loadQuickPreview(qpIdx - 1);
      } else if (event.key === "ArrowRight" && qpIdx < qpList.length - 1) {
        event.preventDefault();
        loadQuickPreview(qpIdx + 1);
      }
    });

    qpDialog.addEventListener("close", () => {
      qpReqSeq += 1;
      qpAbort?.abort();
      qpDialog.returnValue = "";
      if (qpBody) qpBody.replaceChildren();
      if (qpLastTrigger && qpLastTrigger.isConnected && document.activeElement === document.body) {
        qpLastTrigger.focus({ preventScroll: true });
      }
      qpLastTrigger = null;
    });

    document.addEventListener("click", (event) => {
      const trigger = event.target.closest("a[data-quick-preview]");
      if (!trigger) return;
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return;
      event.preventDefault();
      const scope =
        trigger.closest(
          "[data-quick-preview-scope], .material-list, .directory-files, .pub-list, .workflow-material-list"
        ) ||
        document.querySelector("main") ||
        document;
      qpList = Array.from(scope.querySelectorAll("a[data-quick-preview]")).filter((el) => !el.hidden);
      const idx = Math.max(0, qpList.indexOf(trigger));
      qpIdx = idx;
      qpLastTrigger =
        document.activeElement instanceof HTMLElement && document.activeElement !== document.body
          ? document.activeElement
          : trigger;
      syncQpNav();
      if (!qpDialog.open) qpDialog.showModal();
      qpBody?.focus({ preventScroll: true });
      loadQuickPreview(idx);
    });
  });
})();
