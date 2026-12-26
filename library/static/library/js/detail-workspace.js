(() => {
  document.addEventListener("DOMContentLoaded", () => {
    const core = window.TeamInfoCore || {};
    const setCssRule = core.setCssRule || (() => false);
    const deleteCssRule = core.deleteCssRule || (() => false);
    const getCsrfToken = core.getCsrfToken || (() => "");
    const debounce =
      core.debounce ||
      ((fn, ms = 200) => {
        let timer = null;
        const debounced = (...args) => {
          clearTimeout(timer);
          timer = setTimeout(() => {
            timer = null;
            fn(...args);
          }, ms);
        };
        debounced.cancel = () => {
          if (timer !== null) {
            clearTimeout(timer);
            timer = null;
          }
        };
        return debounced;
      });
    const showToast = core.showToast || (() => null);
    const announce = core.announce || (() => {});
    const isImeEvent = core.isImeEvent || ((event) => Boolean(event?.isComposing || event?.keyCode === 229));

    // §12 Inline Preview Workspace Controls (tabs / zoom / fit-width / fullscreen) & Lazy Extracted Text
    document.querySelectorAll("[data-preview-workspace]").forEach((workspace) => {
      const stage = workspace.querySelector("[data-preview-stage]");
      const img = workspace.querySelector("[data-preview-img]");
      const frame = workspace.querySelector("iframe");
      const zoomLabel = workspace.querySelector("[data-preview-zoom-label]");
      const modeTabs = Array.from(workspace.querySelectorAll("[data-preview-mode]"));
      const modePanels = Array.from(workspace.querySelectorAll("[data-preview-panel]"));
      const originalControls = workspace.querySelector("[data-preview-original-controls]");
      let scale = 1;

      if (modeTabs.length && modePanels.length) {
        const textPanel = workspace.querySelector("#panel-preview-text");
        let textAbortController = null;
        window.addEventListener("pagehide", () => {
          if (textAbortController) {
            textAbortController.abort();
            textAbortController = null;
          }
        });

        const loadExtractedText = () => {
          if (!textPanel || textPanel.dataset.textLoaded === "1") return;
          const textUrl = textPanel.dataset.textUrl || "";
          if (!textUrl) return;
          const statusEl = textPanel.querySelector("[data-extracted-text-status]");
          const bodyEl = textPanel.querySelector("[data-extracted-text-body]");
          const emptyEl = textPanel.querySelector("[data-extracted-text-empty]");
          const copyWrap = textPanel.querySelector("[data-extracted-text-copy]");
          const countEl = textPanel.querySelector("[data-extracted-text-count]");
          if (textAbortController) textAbortController.abort();
          textAbortController = new AbortController();
          const { signal } = textAbortController;
          if (statusEl) {
            statusEl.textContent = "正在加载已提取全文…";
            statusEl.hidden = false;
          }
          fetch(textUrl, { headers: { Accept: "application/json" }, signal })
            .then(async (resp) => {
              if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
              return resp.json();
            })
            .then((data) => {
              if (signal.aborted) return;
              const text = typeof data?.text === "string" ? data.text : "";
              const hasText = Boolean(data?.has_text ?? text.trim().length > 0);
              const lengthVal = typeof data?.length === "number" ? data.length : text.length;
              if (countEl) countEl.textContent = String(lengthVal);
              if (statusEl) {
                statusEl.textContent = "";
                statusEl.hidden = true;
              }
              if (hasText) {
                if (bodyEl) {
                  bodyEl.textContent = text;
                  bodyEl.hidden = false;
                }
                if (emptyEl) emptyEl.hidden = true;
                if (copyWrap) copyWrap.hidden = false;
              } else {
                if (bodyEl) {
                  bodyEl.textContent = "";
                  bodyEl.hidden = true;
                }
                if (emptyEl) emptyEl.hidden = false;
                if (copyWrap) copyWrap.hidden = true;
              }
              textPanel.dataset.textLoaded = "1";
            })
            .catch((err) => {
              if (err?.name === "AbortError" || signal.aborted) return;
              if (statusEl) {
                statusEl.textContent = "加载已提取全文失败，请稍后重试或刷新页面。";
                statusEl.hidden = false;
              }
            });
        };

        const activateMode = (mode, { focusTab = false } = {}) => {
          if (mode !== "text" && textAbortController) {
            textAbortController.abort();
            textAbortController = null;
          }
          modeTabs.forEach((tab) => {
            const active = tab.dataset.previewMode === mode;
            tab.setAttribute("aria-selected", String(active));
            if (active && focusTab) tab.focus();
          });
          modePanels.forEach((panel) => {
            panel.hidden = panel.dataset.previewPanel !== mode;
          });
          if (originalControls) {
            originalControls.hidden = mode !== "original";
          }
          if (mode === "text") {
            loadExtractedText();
          } else if (mode === "original") {
            const origPanel = modePanels.find((panel) => panel.dataset.previewPanel === "original");
            if (origPanel) {
              origPanel.dispatchEvent(new CustomEvent("teaminfo:preview-panel-shown", { bubbles: true }));
              origPanel.querySelectorAll("[data-pdf-viewer]").forEach((viewer) => {
                viewer.dispatchEvent(new CustomEvent("teaminfo:preview-panel-shown", { bubbles: true }));
              });
            }
          }
        };

        modeTabs.forEach((tab, idx) => {
          tab.addEventListener("click", () => activateMode(tab.dataset.previewMode));
          tab.addEventListener("keydown", (event) => {
            if (isImeEvent(event)) return;
            let nextIdx = -1;
            if (event.key === "ArrowRight") {
              nextIdx = (idx + 1) % modeTabs.length;
            } else if (event.key === "ArrowLeft") {
              nextIdx = (idx - 1 + modeTabs.length) % modeTabs.length;
            } else if (event.key === "Home") {
              nextIdx = 0;
            } else if (event.key === "End") {
              nextIdx = modeTabs.length - 1;
            }
            if (nextIdx >= 0) {
              event.preventDefault();
              activateMode(modeTabs[nextIdx].dataset.previewMode, { focusTab: true });
            }
          });
        });
      }

      const updateZoom = () => {
        if (img) {
          setCssRule("preview-img-zoom", "[data-preview-img]", `transform: scale(${scale});`);
          stage?.classList.remove("is-fit-width");
        } else if (frame) {
          const baseVh = 72;
          setCssRule("preview-frame-zoom", "[data-preview-workspace] iframe", `block-size: ${Math.round(baseVh * scale)}dvh;`);
        }
        if (zoomLabel) zoomLabel.textContent = `${Math.round(scale * 100)}%`;
      };

      workspace.querySelector("[data-preview-zoom-in]")?.addEventListener("click", () => {
        scale = Math.min(2, Math.round((scale + 0.2) * 10) / 10);
        updateZoom();
      });
      workspace.querySelector("[data-preview-zoom-out]")?.addEventListener("click", () => {
        scale = Math.max(0.6, Math.round((scale - 0.2) * 10) / 10);
        updateZoom();
      });
      workspace.querySelector("[data-preview-fit]")?.addEventListener("click", () => {
        scale = 1;
        if (img) {
          deleteCssRule("preview-img-zoom");
          stage?.classList.toggle("is-fit-width");
        } else if (frame) {
          deleteCssRule("preview-frame-zoom");
        }
        if (zoomLabel) zoomLabel.textContent = "100%";
      });
      workspace.querySelector("[data-preview-fullscreen]")?.addEventListener("click", () => {
        if (document.fullscreenElement) {
          document.exitFullscreen?.();
        } else {
          workspace.requestFullscreen?.();
        }
      });
    });

    // Detail Split Resizer ([data-detail-resizer], rAF-throttled pointermove & resize)
    const DETAIL_SPLIT_KEY = "teaminfo:detail-inspector-width";
    const DEFAULT_INSPECTOR_PX = 344;
    const MIN_INSPECTOR_PX = 280;
    const MAX_INSPECTOR_PX = 520;
    const detailResizer = document.querySelector("[data-detail-resizer]");
    const detailWorkspace = detailResizer?.closest(".detail-workspace");
    if (detailResizer && detailWorkspace) {
      const desktopMq = window.matchMedia("(min-width: 64rem)");
      let dragRaf = 0;
      let resizeRaf = 0;
      let pendingClientX = 0;

      const getMaxWidth = () => {
        const half = Math.floor(detailWorkspace.clientWidth * 0.48);
        return Math.max(MIN_INSPECTOR_PX, Math.min(MAX_INSPECTOR_PX, half || MAX_INSPECTOR_PX));
      };

      const clampWidth = (px) => Math.max(MIN_INSPECTOR_PX, Math.min(getMaxWidth(), Math.round(px)));

      const applyInspectorWidth = (px, { persist = false } = {}) => {
        const maxW = getMaxWidth();
        const clamped = clampWidth(px);
        setCssRule("detail-inspector-w", ".detail-workspace", `--inspector-w: ${clamped}px;`);
        detailResizer.setAttribute("aria-valuemax", String(maxW));
        detailResizer.setAttribute("aria-valuenow", String(clamped));
        if (persist) {
          try {
            localStorage.setItem(DETAIL_SPLIT_KEY, String(clamped));
          } catch {}
        }
        return clamped;
      };

      const resetInspectorWidth = () => {
        deleteCssRule("detail-inspector-w");
        detailResizer.setAttribute("aria-valuemax", String(getMaxWidth()));
        detailResizer.setAttribute("aria-valuenow", String(DEFAULT_INSPECTOR_PX));
        try {
          localStorage.removeItem(DETAIL_SPLIT_KEY);
        } catch {}
      };

      const syncDesktopSplit = () => {
        const isDesktop = desktopMq.matches;
        detailResizer.hidden = !isDesktop;
        detailWorkspace.classList.toggle("has-resizer", isDesktop);
        if (!isDesktop) {
          detailWorkspace.classList.remove("is-resizing-split");
          detailResizer.classList.remove("is-dragging");
          return;
        }
        let saved = null;
        try {
          const raw = localStorage.getItem(DETAIL_SPLIT_KEY);
          if (raw !== null) {
            const parsed = Number.parseInt(raw, 10);
            if (Number.isFinite(parsed)) saved = parsed;
          }
        } catch {}
        if (saved !== null) {
          applyInspectorWidth(saved, { persist: false });
        } else {
          detailResizer.setAttribute("aria-valuemax", String(getMaxWidth()));
          detailResizer.setAttribute("aria-valuenow", String(DEFAULT_INSPECTOR_PX));
        }
      };

      syncDesktopSplit();
      window.addEventListener("resize", () => {
        if (resizeRaf) return;
        resizeRaf = requestAnimationFrame(() => {
          resizeRaf = 0;
          syncDesktopSplit();
        });
      });
      if (typeof desktopMq.addEventListener === "function") {
        desktopMq.addEventListener("change", syncDesktopSplit);
      }

      detailResizer.addEventListener("pointerdown", (event) => {
        if (event.button !== 0 || !desktopMq.matches) return;
        event.preventDefault();
        detailResizer.classList.add("is-dragging");
        detailWorkspace.classList.add("is-resizing-split");
        detailResizer.setPointerCapture?.(event.pointerId);
      });

      detailResizer.addEventListener("pointermove", (event) => {
        if (!detailResizer.classList.contains("is-dragging")) return;
        pendingClientX = event.clientX;
        if (dragRaf) return;
        dragRaf = requestAnimationFrame(() => {
          dragRaf = 0;
          if (!detailResizer.classList.contains("is-dragging")) return;
          const rect = detailWorkspace.getBoundingClientRect();
          applyInspectorWidth(rect.right - pendingClientX, { persist: false });
        });
      });

      const finishDrag = () => {
        if (dragRaf) {
          cancelAnimationFrame(dragRaf);
          dragRaf = 0;
        }
        if (!detailResizer.classList.contains("is-dragging")) return;
        detailResizer.classList.remove("is-dragging");
        detailWorkspace.classList.remove("is-resizing-split");
        const current = Number.parseInt(detailResizer.getAttribute("aria-valuenow") || "", 10);
        if (Number.isFinite(current)) {
          applyInspectorWidth(current, { persist: true });
        }
      };

      detailResizer.addEventListener("lostpointercapture", finishDrag);
      detailResizer.addEventListener("pointerup", finishDrag);
      detailResizer.addEventListener("pointercancel", finishDrag);

      detailResizer.addEventListener("dblclick", () => {
        if (!desktopMq.matches) return;
        resetInspectorWidth();
        announce("已重置元数据检查器宽度");
      });

      detailResizer.addEventListener("keydown", (event) => {
        if (isImeEvent(event) || !desktopMq.matches) return;
        const step = event.shiftKey ? 48 : 16;
        const current = Number.parseInt(detailResizer.getAttribute("aria-valuenow") || String(DEFAULT_INSPECTOR_PX), 10);
        if (event.key === "ArrowLeft") {
          event.preventDefault();
          const next = applyInspectorWidth(current + step, { persist: true });
          announce(`元数据检查器宽度 ${next} 像素`);
        } else if (event.key === "ArrowRight") {
          event.preventDefault();
          const next = applyInspectorWidth(current - step, { persist: true });
          announce(`元数据检查器宽度 ${next} 像素`);
        } else if (event.key === "Home") {
          event.preventDefault();
          resetInspectorWidth();
          announce("已重置元数据检查器宽度");
        }
      });
    }

    // §15 Related Materials Autocomplete Search ([data-relation-add-form])
    document.querySelectorAll("[data-relation-add-form]").forEach((form) => {
      const searchInput = form.querySelector("[data-relation-search]");
      const resultsList = form.querySelector("[data-relation-results]");
      const emptyStatus = form.querySelector("[data-relation-empty]");
      const targetSelect = form.querySelector("[data-relation-select]");
      const searchUrl = form.dataset.searchUrl;
      if (!searchInput || !resultsList || !targetSelect || !searchUrl) return;

      let activeController = null;
      let lazyController = null;
      let activeIdx = -1;
      let lazyCandidatesLoaded = targetSelect.options.length > 1;
      let lazyLoading = false;
      let pointerDownInsideResults = false;

      const ensureSelectCandidatesLoaded = async () => {
        if (lazyCandidatesLoaded || lazyLoading || targetSelect.options.length > 1) return;
        lazyLoading = true;
        lazyController?.abort();
        lazyController = new AbortController();
        const { signal } = lazyController;
        try {
          const url = new URL(searchUrl, window.location.origin);
          url.searchParams.set("q", "");
          const response = await fetch(url.toString(), {
            headers: {
              Accept: "application/json",
              "X-Requested-With": "XMLHttpRequest",
            },
            signal,
          });
          if (!response.ok || signal.aborted) return;
          const data = await response.json();
          if (signal.aborted) return;
          const items = Array.isArray(data.results) ? data.results : [];
          items.forEach((item) => {
            const val = String(item.id);
            if (Array.from(targetSelect.options).some((opt) => opt.value === val)) return;
            const option = document.createElement("option");
            option.value = val;
            option.textContent = item.extension ? `${item.title} (${item.extension.toUpperCase()})` : item.title;
            targetSelect.append(option);
          });
          lazyCandidatesLoaded = true;
          window.TeamInfoUIControls?.refreshSelect(targetSelect);
        } catch (err) {
          if (err?.name === "AbortError") return;
          // Ignore transient fetch failures
        } finally {
          lazyLoading = false;
          if (lazyController?.signal === signal) {
            lazyController = null;
          }
        }
      };

      const selectHost = targetSelect.closest(".ui-select-wrap") || targetSelect;
      selectHost.addEventListener("pointerdown", ensureSelectCandidatesLoaded, { capture: true });
      selectHost.addEventListener("focusin", ensureSelectCandidatesLoaded);

      const closeResults = () => {
        debouncedSearch.cancel?.();
        activeController?.abort();
        activeController = null;
        resultsList.hidden = true;
        resultsList.replaceChildren();
        if (emptyStatus) emptyStatus.hidden = true;
        searchInput.setAttribute("aria-expanded", "false");
        searchInput.removeAttribute("aria-activedescendant");
        activeIdx = -1;
      };

      const selectCandidate = (item) => {
        const val = String(item.id);
        let option = Array.from(targetSelect.options).find((opt) => opt.value === val);
        if (!option) {
          option = document.createElement("option");
          option.value = val;
          option.textContent = item.extension ? `${item.title} (${item.extension.toUpperCase()})` : item.title;
          targetSelect.append(option);
        }
        targetSelect.value = val;
        window.TeamInfoUIControls?.refreshSelect(targetSelect);
        searchInput.value = item.title;
        closeResults();
        announce(`已选择关联资料：${item.title}`);
      };

      const syncOptionFocus = (nextIdx) => {
        const opts = Array.from(resultsList.querySelectorAll('[role="option"]'));
        if (!opts.length) return;
        activeIdx = ((nextIdx % opts.length) + opts.length) % opts.length;
        opts.forEach((opt, idx) => {
          opt.setAttribute("aria-selected", String(idx === activeIdx));
        });
        if (opts[activeIdx]?.id) {
          searchInput.setAttribute("aria-activedescendant", opts[activeIdx].id);
        }
      };

      const runSearch = async (query) => {
        activeController?.abort();
        activeController = new AbortController();
        const { signal } = activeController;
        try {
          const url = new URL(searchUrl, window.location.origin);
          url.searchParams.set("q", query);
          const response = await fetch(url.toString(), {
            headers: {
              Accept: "application/json",
              "X-Requested-With": "XMLHttpRequest",
            },
            signal,
          });
          if (signal.aborted) return;
          if (!response.ok) {
            closeResults();
            return;
          }
          const data = await response.json();
          if (signal.aborted) return;
          const items = Array.isArray(data.results) ? data.results : [];
          resultsList.replaceChildren();
          searchInput.removeAttribute("aria-activedescendant");
          activeIdx = -1;
          if (!items.length) {
            resultsList.hidden = true;
            if (emptyStatus) emptyStatus.hidden = false;
            searchInput.setAttribute("aria-expanded", "false");
          } else {
            if (emptyStatus) emptyStatus.hidden = true;
            items.forEach((item, idx) => {
              const btn = document.createElement("button");
              btn.type = "button";
              btn.id = `rel-option-${item.id ?? idx}`;
              btn.className = "relation-suggest-btn";
              btn.setAttribute("role", "option");
              btn.setAttribute("aria-selected", "false");
              btn.dataset.relId = String(item.id ?? "");
              btn.tabIndex = -1;
              const titleSpan = document.createElement("span");
              titleSpan.textContent = item.title;
              const metaSpan = document.createElement("small");
              metaSpan.textContent = item.extension
                ? `${item.record_type} · ${item.extension.toUpperCase()}`
                : item.record_type;
              btn.append(titleSpan, metaSpan);
              btn.addEventListener("click", () => selectCandidate(item));
              resultsList.append(btn);
            });
            resultsList.hidden = false;
            searchInput.setAttribute("aria-expanded", "true");
          }
        } catch (err) {
          if (err?.name !== "AbortError") closeResults();
        }
      };

      const debouncedSearch = debounce((q) => runSearch(q), 200);
      searchInput.addEventListener("input", () => {
        debouncedSearch(searchInput.value.trim());
      });

      searchInput.addEventListener("keydown", (event) => {
        if (isImeEvent(event)) return;
        const opts = Array.from(resultsList.querySelectorAll('[role="option"]'));
        if (event.key === "ArrowDown" && opts.length) {
          event.preventDefault();
          syncOptionFocus(activeIdx + 1);
        } else if (event.key === "ArrowUp" && opts.length) {
          event.preventDefault();
          syncOptionFocus(activeIdx - 1);
        } else if (event.key === "Enter" && !resultsList.hidden && activeIdx >= 0 && opts[activeIdx]) {
          event.preventDefault();
          opts[activeIdx].click();
        } else if (event.key === "Escape") {
          closeResults();
        }
      });

      resultsList.addEventListener("pointerdown", () => {
        pointerDownInsideResults = true;
      });
      const clearPointerDownInsideResults = () => {
        pointerDownInsideResults = false;
      };
      window.addEventListener("pointerup", clearPointerDownInsideResults);
      window.addEventListener("pointercancel", clearPointerDownInsideResults);

      form.addEventListener("focusout", (event) => {
        if (pointerDownInsideResults) return;
        const nextTarget = event.relatedTarget;
        if (nextTarget instanceof Node && form.contains(nextTarget)) return;
        closeResults();
      });

      window.addEventListener("pagehide", () => {
        debouncedSearch.cancel?.();
        activeController?.abort();
        activeController = null;
        lazyController?.abort();
        lazyController = null;
      });

      document.addEventListener("click", (event) => {
        if (!form.contains(event.target)) closeResults();
      });
    });

    // §19b Detail Section Nav Active Indicator ([data-detail-section-nav])
    const detailSectionNav = document.querySelector("[data-detail-section-nav]");
    if (detailSectionNav) {
      const navLinks = Array.from(detailSectionNav.querySelectorAll('a[href^="#"]'));
      const sectionPairs = navLinks
        .map((link) => {
          const id = (link.getAttribute("href") || "").slice(1);
          const anchorEl = id ? document.getElementById(id) : null;
          if (!anchorEl) return null;
          const observeEl =
            anchorEl.classList.contains("detail-sec-anchor") && anchorEl.nextElementSibling
              ? anchorEl.nextElementSibling
              : anchorEl;
          return { link, section: anchorEl, observeEl, id };
        })
        .filter(Boolean);

      const markActiveSection = (activeId) => {
        sectionPairs.forEach(({ link, id }) => {
          const isCurrent = id === activeId;
          link.classList.toggle("is-active", isCurrent);
          if (isCurrent) {
            link.setAttribute("aria-current", "location");
          } else {
            link.removeAttribute("aria-current");
          }
        });
      };

      if (sectionPairs.length) {
        const hashId = (window.location.hash || "").slice(1);
        const initialId = sectionPairs.some((p) => p.id === hashId) ? hashId : sectionPairs[0].id;
        markActiveSection(initialId);

        sectionPairs.forEach(({ link, id }) => {
          link.addEventListener("click", () => markActiveSection(id));
        });

        if (typeof IntersectionObserver === "function") {
          const visibleIds = new Set();
          const observeToId = new Map(sectionPairs.map((p) => [p.observeEl, p.id]));
          const io = new IntersectionObserver(
            (entries) => {
              entries.forEach((entry) => {
                const secId = observeToId.get(entry.target);
                if (!secId) return;
                if (entry.isIntersecting) visibleIds.add(secId);
                else visibleIds.delete(secId);
              });
              const firstVisible = sectionPairs.find((p) => visibleIds.has(p.id));
              if (firstVisible) markActiveSection(firstVisible.id);
            },
            { rootMargin: "-10% 0px -65% 0px", threshold: 0 }
          );
          sectionPairs.forEach(({ observeEl }) => io.observe(observeEl));
        }
      }
    }

    // §21 Wide-viewport Preview + Annotations Side-by-Side Toggle (>= 1200px)
    const splitPrimary = document.querySelector(".detail-primary");
    const splitToggleBtn = document.querySelector("[data-preview-ann-split-toggle]");
    const SPLIT_ANN_KEY = "teaminfo:detail-ann-split";
    if (splitPrimary && splitToggleBtn) {
      const applySplitMode = (active, { persist = true } = {}) => {
        splitPrimary.classList.toggle("is-preview-ann-split", active);
        splitToggleBtn.setAttribute("aria-pressed", String(active));
        splitToggleBtn.classList.toggle("primary", active);
        splitToggleBtn.classList.toggle("ghost", !active);
        if (persist) {
          try {
            localStorage.setItem(SPLIT_ANN_KEY, active ? "1" : "0");
          } catch {}
        }
      };
      try {
        if (localStorage.getItem(SPLIT_ANN_KEY) === "1") {
          applySplitMode(true, { persist: false });
        }
      } catch {}
      splitToggleBtn.addEventListener("click", () => {
        const next = !splitPrimary.classList.contains("is-preview-ann-split");
        applySplitMode(next, { persist: true });
        announce(next ? "已开启预览与批注分栏对照" : "已关闭预览与批注分栏对照");
        document.querySelectorAll("[data-pdf-viewer]").forEach((viewer) => {
          viewer.dispatchEvent(new CustomEvent("teaminfo:preview-panel-shown", { bubbles: true }));
        });
      });
    }

    // §21b PDF "Annotate Current Page" + Side-by-Side Split Synchronization
    document.addEventListener("teaminfo:pdf-annotate-request", (event) => {
      const targetEl = event.target instanceof Element ? event.target : null;
      if (targetEl?.closest("#quick-preview-dialog")) return;
      const locInput = document.getElementById("ann-location-input");
      if (!locInput) return;
      event.preventDefault();

      const rawPage = Number(event.detail?.page);
      const pageNum = Number.isFinite(rawPage) && rawPage >= 1 ? Math.floor(rawPage) : 1;
      const hintText = `第 ${pageNum} 页`;

      const annSection = document.getElementById("annotations-section");
      const bodyInput = document.getElementById("ann-body-input");
      if (annSection) annSection.hidden = false;
      let ancestor = locInput.parentElement;
      while (ancestor) {
        if (ancestor.tagName === "DETAILS") {
          ancestor.open = true;
        }
        ancestor = ancestor.parentElement;
      }

      const isWideDesktop = window.matchMedia("(min-width: 1200px)").matches;
      if (isWideDesktop && splitPrimary && splitToggleBtn) {
        if (!splitPrimary.classList.contains("is-preview-ann-split")) {
          splitToggleBtn.click();
        }
      }

      locInput.value = hintText;
      locInput.dispatchEvent(new Event("input", { bubbles: true }));

      const rawQuote = String(event.detail?.quote || "").trim();
      if (rawQuote && bodyInput) {
        const quoted = rawQuote
          .split(/\r?\n/)
          .map((line) => `> ${line.trim()}`)
          .join("\n");
        const existingBody = bodyInput.value || "";
        if (!existingBody.includes(quoted)) {
          bodyInput.value = existingBody.trim() ? `${quoted}\n\n${existingBody}` : `${quoted}\n\n`;
        }
        bodyInput.dispatchEvent(new Event("input", { bubbles: true }));
      }

      if (!isWideDesktop || !splitToggleBtn) {
        (annSection || locInput).scrollIntoView({ behavior: "smooth", block: "start" });
      }
      bodyInput?.focus({ preventScroll: true });
      announce(rawQuote ? `已引用第 ${pageNum} 页文本并填入批注表单` : `已填入批注位置：${hintText}`);
    });

    // §22 Annotations Unresolved + Page Filter Toggle + Progressive Resolve/Reopen Undo Toast
    const unresolvedToggle = document.querySelector("[data-ann-unresolved-toggle]");
    const pageFilterBadge = document.querySelector("[data-ann-page-filter-badge]");
    const pageFilterLabel = document.querySelector("[data-ann-page-filter-label]");
    let activeAnnPageFilter = null;

    const syncAnnotationFilters = () => {
      const unresolvedOnly = unresolvedToggle?.dataset.active === "1";
      if (unresolvedToggle) {
        unresolvedToggle.classList.toggle("primary", unresolvedOnly);
        unresolvedToggle.classList.toggle("ghost", !unresolvedOnly);
        if (unresolvedOnly) {
          unresolvedToggle.setAttribute("aria-current", "true");
        } else {
          unresolvedToggle.removeAttribute("aria-current");
        }
      }
      const hasPageFilter = Number.isInteger(activeAnnPageFilter) && activeAnnPageFilter >= 1;
      if (pageFilterBadge && pageFilterLabel) {
        pageFilterBadge.hidden = !hasPageFilter;
        pageFilterLabel.textContent = hasPageFilter ? `第 ${activeAnnPageFilter} 页` : "";
      }
      document.querySelectorAll("[data-pdf-ann-badge]").forEach((badge) => {
        if (badge instanceof HTMLButtonElement) {
          badge.classList.toggle("is-active", hasPageFilter);
          badge.setAttribute("aria-pressed", hasPageFilter ? "true" : "false");
        }
      });
      const pageRegex = hasPageFilter ? new RegExp(`第\\s*${activeAnnPageFilter}\\s*页`) : null;
      document.querySelectorAll(".annotation-list > .annotation-item").forEach((item) => {
        const hideResolved = unresolvedOnly && item.classList.contains("is-resolved");
        let hidePage = false;
        if (pageRegex) {
          const hint =
            item.getAttribute("data-location-hint") ||
            item.querySelector(".location-hint-badge")?.textContent ||
            "";
          hidePage = !pageRegex.test(hint);
        }
        item.hidden = hideResolved || hidePage;
      });
    };
    const syncUnresolvedFilterView = syncAnnotationFilters;
    const updateUnresolvedCountBadges = (deltaOrExact, isExact = false) => {
      const counts = Array.from(document.querySelectorAll("[data-unresolved-count], [data-nav-ann-count]"));
      counts.forEach((el) => {
        const cur = Number.parseInt(el.textContent || "0", 10);
        const next = isExact ? deltaOrExact : Math.max(0, (Number.isFinite(cur) ? cur : 0) + deltaOrExact);
        el.textContent = String(next);
      });
    };

    if (unresolvedToggle || pageFilterBadge) {
      syncAnnotationFilters();
    }
    if (unresolvedToggle) {
      unresolvedToggle.addEventListener("click", (event) => {
        event.preventDefault();
        const nextActive = unresolvedToggle.dataset.active !== "1";
        unresolvedToggle.dataset.active = nextActive ? "1" : "0";
        syncAnnotationFilters();
        try {
          const url = new URL(window.location.href);
          if (nextActive) url.searchParams.set("ann_filter", "unresolved");
          else url.searchParams.delete("ann_filter");
          window.history.replaceState(null, "", url.toString());
        } catch {}
        announce(nextActive ? "仅显示未解决批注" : "显示全部批注");
      });
    }

    pageFilterBadge?.addEventListener("click", () => {
      activeAnnPageFilter = null;
      syncAnnotationFilters();
      announce("已清除批注页码筛选");
    });

    document.addEventListener("teaminfo:pdf-ann-filter-page", (event) => {
      const targetEl = event.target instanceof Element ? event.target : null;
      if (targetEl?.closest("#quick-preview-dialog")) return;
      const rawPage = Number(event.detail?.page);
      const pageNum = Number.isFinite(rawPage) && rawPage >= 1 ? Math.floor(rawPage) : 1;
      event.preventDefault();

      if (activeAnnPageFilter === pageNum) {
        activeAnnPageFilter = null;
        syncAnnotationFilters();
        announce(`已恢复显示全部页码批注`);
        return;
      }

      activeAnnPageFilter = pageNum;
      syncAnnotationFilters();

      const annSection = document.getElementById("annotations-section");
      const locInput = document.getElementById("ann-location-input");
      if (annSection) annSection.hidden = false;
      if (locInput) {
        locInput.value = `第 ${pageNum} 页`;
        locInput.dispatchEvent(new Event("input", { bubbles: true }));
      }
      const isWideDesktop = window.matchMedia("(min-width: 1200px)").matches;
      if (isWideDesktop && splitPrimary && splitToggleBtn) {
        if (!splitPrimary.classList.contains("is-preview-ann-split")) {
          splitToggleBtn.click();
        }
      } else if (annSection) {
        annSection.scrollIntoView({ behavior: "smooth", block: "start" });
      }
      announce(`已筛选第 ${pageNum} 页批注`);
    });

    const syncTokenInputs = (nextToken) => {
      if (!nextToken) return;
      document.querySelectorAll("[data-expected-token-input]").forEach((input) => {
        input.value = nextToken;
      });
    };

    document.querySelectorAll("[data-ann-resolve-form]").forEach((form) => {
      const submitResolve = async (targetResolved) => {
        const csrf = getCsrfToken() || form.querySelector('input[name="csrfmiddlewaretoken"]')?.value || "";
        const fd = new FormData();
        if (csrf) fd.append("csrfmiddlewaretoken", csrf);
        fd.append("is_resolved", targetResolved ? "1" : "0");
        const resp = await fetch(form.getAttribute("action") || form.action, {
          method: "POST",
          body: fd,
          headers: {
            Accept: "application/json",
            "X-Requested-With": "XMLHttpRequest",
            ...(csrf ? { "X-CSRFToken": csrf } : {}),
          },
          credentials: "same-origin",
        });
        if (!resp.ok) throw new Error("resolve failed");
        return resp.json();
      };

      const applyResolvedDom = (isResolved) => {
        const item = form.closest(".annotation-item");
        const wasResolved = item?.classList.contains("is-resolved");
        if (item) item.classList.toggle("is-resolved", isResolved);
        const hiddenInput = form.querySelector('input[name="is_resolved"]');
        if (hiddenInput) hiddenInput.value = isResolved ? "0" : "1";
        const btn = form.querySelector('button[type="submit"]');
        if (btn) btn.textContent = isResolved ? "重新打开" : "标记已解决";
        const meta = item?.querySelector(".annotation-item-meta");
        let badge = meta?.querySelector(".resolved-badge");
        if (isResolved && meta && !badge) {
          badge = document.createElement("span");
          badge.className = "resolved-badge";
          badge.textContent = "已解决";
          meta.append(badge);
        } else if (!isResolved && badge) {
          badge.remove();
        }
        if (wasResolved !== isResolved) {
          updateUnresolvedCountBadges(isResolved ? -1 : 1, false);
        }
        syncUnresolvedFilterView();
      };

      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const hiddenInput = form.querySelector('input[name="is_resolved"]');
        const wantResolved = hiddenInput?.value === "1";
        const btn = form.querySelector('button[type="submit"]');
        if (btn) btn.disabled = true;
        try {
          const data = await submitResolve(wantResolved);
          const nowResolved = Boolean(data.is_resolved);
          applyResolvedDom(nowResolved);
          const msg = nowResolved ? "批注已标记为已解决" : "批注已重新打开";
          announce(msg);
          showToast(msg, {
            level: "success",
            actionLabel: "撤销",
            onUndo: async () => {
              const undoData = await submitResolve(!nowResolved);
              applyResolvedDom(Boolean(undoData.is_resolved));
              showToast(undoData.is_resolved ? "已恢复为已解决" : "已撤销解决状态", { level: "info" });
            },
          });
        } catch {
          showToast("批注状态更新失败，请重试", { level: "error" });
        } finally {
          if (btn) btn.disabled = false;
        }
      });
    });

    // §23 Lifecycle Quick-Change with Undo Toast + 409 Handling
    const lifecycleForm = document.querySelector("[data-lifecycle-form]");
    if (lifecycleForm) {
      const selectEl = lifecycleForm.querySelector('select[name="lifecycle_status"]');
      const forceWrap = lifecycleForm.querySelector("[data-lifecycle-force-wrap]");
      const forceBox = forceWrap?.querySelector('input[name="force_overwrite"]');
      const conflictAlert = lifecycleForm.querySelector("[data-lifecycle-conflict-alert]");
      const submitBtn = lifecycleForm.querySelector('button[type="submit"]');
      const heroBadge = document.querySelector(".detail-hero-card .lifecycle-badge");
      const reviewShortcut = document.querySelector("[data-review-shortcut]");

      const postLifecycle = async (statusVal, { force = false } = {}) => {
        const csrf = getCsrfToken() || lifecycleForm.querySelector('input[name="csrfmiddlewaretoken"]')?.value || "";
        const tokenInput = lifecycleForm.querySelector("[data-expected-token-input]");
        const fd = new FormData();
        if (csrf) fd.append("csrfmiddlewaretoken", csrf);
        fd.append("lifecycle_status", statusVal);
        if (tokenInput?.value) fd.append("expected_updated_at", tokenInput.value);
        if (force) fd.append("force_overwrite", "1");
        const resp = await fetch(lifecycleForm.getAttribute("action") || lifecycleForm.action, {
          method: "POST",
          body: fd,
          headers: {
            Accept: "application/json",
            "X-Requested-With": "XMLHttpRequest",
            ...(csrf ? { "X-CSRFToken": csrf } : {}),
          },
          credentials: "same-origin",
        });
        let data = {};
        try {
          data = await resp.json();
        } catch {
          data = {};
        }
        return { status: resp.status, ok: resp.ok, data };
      };

      const applyLifecycleDom = (statusVal, labelText, nextToken) => {
        if (reviewShortcut) reviewShortcut.hidden = statusVal !== "in_review";
        if (selectEl) {
          selectEl.value = statusVal;
          window.TeamInfoUIControls?.refreshSelect?.(selectEl);
        }
        if (heroBadge) {
          heroBadge.className = `lifecycle-badge is-${statusVal}`;
          heroBadge.textContent = labelText;
        }
        if (nextToken) syncTokenInputs(nextToken);
        if (conflictAlert) conflictAlert.hidden = true;
        if (forceWrap) forceWrap.hidden = true;
        if (forceBox) forceBox.checked = false;
      };

      lifecycleForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (!selectEl) return;
        const targetStatus = selectEl.value;
        const force = Boolean(forceBox?.checked);
        if (submitBtn) submitBtn.disabled = true;
        try {
          const res = await postLifecycle(targetStatus, { force });
          if (res.status === 409 && res.data?.conflict) {
            if (conflictAlert) conflictAlert.hidden = false;
            if (forceWrap) forceWrap.hidden = false;
            if (res.data.expected_updated_at) syncTokenInputs(res.data.expected_updated_at);
            showToast(res.data.error || "资料状态已变更，请确认后再覆盖", { level: "warning" });
            return;
          }
          if (!res.ok || !res.data?.ok) {
            showToast(res.data?.error || "更新生命周期状态失败", { level: "error" });
            return;
          }
          const prevStatus = res.data.previous_status;
          applyLifecycleDom(res.data.lifecycle_status, res.data.lifecycle_label, res.data.expected_updated_at);
          const msg = `生命周期状态已更新为「${res.data.lifecycle_label}」`;
          announce(msg);
          showToast(msg, {
            level: "success",
            actionLabel: prevStatus && prevStatus !== res.data.lifecycle_status ? "撤销" : "",
            onUndo:
              prevStatus && prevStatus !== res.data.lifecycle_status
                ? async () => {
                    try {
                      const undoRes = await postLifecycle(prevStatus, { force: false });
                      if (undoRes.status === 409 && undoRes.data?.conflict) {
                        if (conflictAlert) conflictAlert.hidden = false;
                        if (forceWrap) forceWrap.hidden = false;
                        if (undoRes.data.expected_updated_at) syncTokenInputs(undoRes.data.expected_updated_at);
                        showToast(undoRes.data.error || "资料状态已变更，请确认后再覆盖", { level: "warning" });
                        return;
                      }
                      if (undoRes.ok && undoRes.data?.ok) {
                        applyLifecycleDom(
                          undoRes.data.lifecycle_status,
                          undoRes.data.lifecycle_label,
                          undoRes.data.expected_updated_at
                        );
                        showToast(`已撤销，恢复为「${undoRes.data.lifecycle_label}」`, { level: "info" });
                      } else {
                        showToast(undoRes.data?.error || "撤销生命周期状态失败", { level: "error" });
                      }
                    } catch {
                      showToast("网络异常，撤销生命周期状态失败", { level: "error" });
                    }
                  }
                : null,
          });
        } catch {
          showToast("网络异常，更新生命周期状态失败", { level: "error" });
        } finally {
          if (submitBtn) submitBtn.disabled = false;
        }
      });
    }

    // §24 Inline Quick-Edit Metadata Form with Optimistic Lock
    const quickEditForm = document.querySelector("[data-quick-edit-form]");
    if (quickEditForm) {
      const alertEl = quickEditForm.querySelector("[data-quick-edit-alert]");
      const alertTextEl = quickEditForm.querySelector("[data-quick-edit-error-text]");
      const forceWrap = quickEditForm.querySelector("[data-quick-edit-force-wrap]");
      const forceBox = forceWrap?.querySelector('input[name="force_overwrite"]');
      const submitBtn = quickEditForm.querySelector('button[type="submit"]');

      quickEditForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (alertEl) alertEl.hidden = true;
        if (submitBtn) submitBtn.disabled = true;
        const csrf = getCsrfToken() || quickEditForm.querySelector('input[name="csrfmiddlewaretoken"]')?.value || "";
        try {
          const resp = await fetch(quickEditForm.getAttribute("action") || quickEditForm.action, {
            method: "POST",
            body: new FormData(quickEditForm),
            headers: {
              Accept: "application/json",
              "X-Requested-With": "XMLHttpRequest",
              ...(csrf ? { "X-CSRFToken": csrf } : {}),
            },
            credentials: "same-origin",
          });
          let data = {};
          try {
            data = await resp.json();
          } catch {
            data = {};
          }
          if (resp.status === 409 && data?.conflict) {
            if (alertTextEl) alertTextEl.textContent = data.error || "资料已被他人更新，请确认后再覆盖。";
            if (alertEl) alertEl.hidden = false;
            if (forceWrap) forceWrap.hidden = false;
            if (data.expected_updated_at) syncTokenInputs(data.expected_updated_at);
            showToast("检测到并发修改，请确认是否覆盖", { level: "warning" });
            return;
          }
          if (!resp.ok || !data?.ok) {
            if (alertTextEl) alertTextEl.textContent = data?.error || "保存失败，请检查表单内容。";
            if (alertEl) alertEl.hidden = false;
            showToast(data?.error || "快速编辑保存失败", { level: "error" });
            return;
          }

          if (forceWrap) forceWrap.hidden = true;
          if (forceBox) forceBox.checked = false;
          if (data.expected_updated_at) syncTokenInputs(data.expected_updated_at);

          const h1 = document.querySelector(".detail-title-main h1");
          if (h1 && data.title) h1.textContent = data.title;
          const docDateEl = document.querySelector("[data-detail-doc-date]");
          if (docDateEl && typeof data.document_date === "string") {
            docDateEl.textContent = data.document_date || "未填写";
          }
          const taxWrap = document.querySelector("[data-detail-taxonomies]");
          if (taxWrap) {
            const homeUrl = (taxWrap.dataset.homeUrl || "/").split("?")[0] || "/";
            const categoryName = typeof data.category_name === "string" ? data.category_name.trim() : "";

            // Update classification group without touching .group-tag or [data-taxonomy-group="collections"]
            let clsGroup = taxWrap.querySelector('[data-taxonomy-group="classification"]');
            let clsRow = clsGroup?.querySelector('[data-taxonomy-row="classification"]') || null;
            if (clsRow) {
              clsRow.querySelectorAll("[data-detail-category-tag]").forEach((el) => el.remove());
            } else {
              taxWrap.querySelectorAll("[data-detail-category-tag]").forEach((el) => el.remove());
            }
            if (categoryName) {
              if (!clsGroup || !clsRow) {
                clsGroup = document.createElement("div");
                clsGroup.className = "detail-taxonomy-group";
                clsGroup.dataset.taxonomyGroup = "classification";
                const clsLabel = document.createElement("span");
                clsLabel.className = "detail-taxonomy-label";
                clsLabel.textContent = "分类与项目组";
                clsRow = document.createElement("div");
                clsRow.className = "tag-row";
                clsRow.dataset.taxonomyRow = "classification";
                clsGroup.append(clsLabel, clsRow);
                const firstLaterGroup = taxWrap.querySelector(
                  '[data-taxonomy-group="collections"], [data-taxonomy-group="tags"]'
                );
                if (firstLaterGroup) {
                  taxWrap.insertBefore(clsGroup, firstLaterGroup);
                } else {
                  taxWrap.prepend(clsGroup);
                }
              }
              const catSpan = document.createElement("span");
              catSpan.className = "tag";
              catSpan.dataset.detailCategoryTag = "";
              catSpan.textContent = categoryName;
              clsRow.prepend(catSpan);
            } else if (clsGroup && clsRow && clsRow.children.length === 0) {
              clsGroup.remove();
            }

            // Update tags group cleanly while preserving collections
            const tagList = Array.isArray(data.tag_list)
              ? data.tag_list.map((t) => String(t).trim()).filter(Boolean)
              : [];
            let tagsGroup = taxWrap.querySelector('[data-taxonomy-group="tags"]');
            if (tagList.length > 0) {
              let tagsRow = tagsGroup?.querySelector('[data-taxonomy-row="tags"]') || null;
              if (!tagsGroup || !tagsRow) {
                tagsGroup = document.createElement("div");
                tagsGroup.className = "detail-taxonomy-group";
                tagsGroup.dataset.taxonomyGroup = "tags";
                const tagsLabel = document.createElement("span");
                tagsLabel.className = "detail-taxonomy-label";
                tagsLabel.textContent = "标签";
                tagsRow = document.createElement("div");
                tagsRow.className = "tag-row";
                tagsRow.dataset.taxonomyRow = "tags";
                tagsGroup.append(tagsLabel, tagsRow);
                taxWrap.append(tagsGroup);
              }
              const tagNodes = tagList.map((tagText) => {
                const a = document.createElement("a");
                a.className = "tag-link";
                a.href = `${homeUrl}?tags=${encodeURIComponent(tagText)}`;
                const span = document.createElement("span");
                span.className = "tag";
                span.textContent = tagText;
                a.append(span);
                return a;
              });
              tagsRow.replaceChildren(...tagNodes);
            } else if (tagsGroup) {
              tagsGroup.remove();
            }
          }

          const parentDetails = quickEditForm.closest("details.quick-edit-details");
          if (parentDetails) parentDetails.open = false;
          showToast("资料元数据已快速更新", { level: "success" });
          announce("资料元数据已更新");
        } catch {
          showToast("网络异常，保存失败", { level: "error" });
        } finally {
          if (submitBtn) submitBtn.disabled = false;
        }
      });
    }

    // §25 XLSX Multi-Sheet Tabs ([data-xlsx-viewer])
    document.querySelectorAll("[data-xlsx-viewer]").forEach((viewer) => {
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
            activateSheet(tabs[nextIdx].dataset.xlsxTab, { focusTab: true });
          }
        });
      });
    });

    // §26 Multi-Page TIFF Page Switcher ([data-tiff-viewer])
    document.querySelectorAll("[data-tiff-viewer]").forEach((viewer) => {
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

    // §27 Code Line Location Hint Anchors ([data-code-jump-line])
    document.addEventListener("click", (event) => {
      const trigger = event.target?.closest?.("[data-code-jump-line]");
      if (!trigger) return;
      const lineNum = Number.parseInt(trigger.getAttribute("data-code-jump-line") || "", 10);
      if (!Number.isFinite(lineNum) || lineNum < 1) return;
      const targetEl = document.getElementById(`line-${lineNum}`);
      if (!targetEl) return;
      event.preventDefault();

      const workspace = targetEl.closest("[data-preview-workspace]");
      const origTab = workspace?.querySelector('[data-preview-mode="original"]');
      if (origTab && origTab.getAttribute("aria-selected") !== "true") {
        origTab.click();
      }
      document.querySelectorAll(".code-preview-line.is-jump-highlight").forEach((el) => {
        el.classList.remove("is-jump-highlight");
      });
      const lineRow = targetEl.closest(".code-preview-line") || targetEl;
      lineRow.classList.add("is-jump-highlight");
      targetEl.scrollIntoView({ behavior: "smooth", block: "center" });
    });

    // §28 Sync explicit light/dark theme to sandboxed Mermaid diagram frames
    const syncMermaidFrameThemes = () => {
      const theme = (document.documentElement.dataset.theme || "").trim().toLowerCase();
      if (theme !== "light" && theme !== "dark") return;
      document.querySelectorAll(".mermaid-diagram-frame").forEach((frame) => {
        const rawSrc = frame.getAttribute("src") || "";
        if (!rawSrc) return;
        try {
          const url = new URL(rawSrc, window.location.origin);
          if (url.searchParams.get("theme") !== theme) {
            url.searchParams.set("theme", theme);
            frame.setAttribute("src", `${url.pathname}${url.search}`);
          }
        } catch {}
      });
    };
    syncMermaidFrameThemes();
    if (typeof MutationObserver === "function") {
      const themeObserver = new MutationObserver((mutations) => {
        if (mutations.some((m) => m.attributeName === "data-theme")) {
          syncMermaidFrameThemes();
        }
      });
      themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    }
  });
})();
