(() => {
  document.addEventListener("DOMContentLoaded", () => {
    const core = window.TeamInfoCore || {};
    const setCssRule = core.setCssRule || (() => false);
    const deleteCssRule = core.deleteCssRule || (() => false);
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

      let debounceId = null;
      let controller = null;
      let activeIdx = -1;
      let lazyCandidatesLoaded = targetSelect.options.length > 1;
      let lazyLoading = false;

      const ensureSelectCandidatesLoaded = async () => {
        if (lazyCandidatesLoaded || lazyLoading || targetSelect.options.length > 1) return;
        lazyLoading = true;
        try {
          const url = new URL(searchUrl, window.location.origin);
          url.searchParams.set("q", "");
          const response = await fetch(url.toString(), {
            headers: {
              Accept: "application/json",
              "X-Requested-With": "XMLHttpRequest",
            },
          });
          if (!response.ok) return;
          const data = await response.json();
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
        } catch {
          // Ignore transient fetch failures
        } finally {
          lazyLoading = false;
        }
      };

      const selectHost = targetSelect.closest(".ui-select-wrap") || targetSelect;
      selectHost.addEventListener("pointerdown", ensureSelectCandidatesLoaded, { capture: true });
      selectHost.addEventListener("focusin", ensureSelectCandidatesLoaded);

      const closeResults = () => {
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
        controller?.abort();
        controller = new AbortController();
        try {
          const url = new URL(searchUrl, window.location.origin);
          url.searchParams.set("q", query);
          const response = await fetch(url.toString(), {
            headers: {
              Accept: "application/json",
              "X-Requested-With": "XMLHttpRequest",
            },
            signal: controller.signal,
          });
          if (!response.ok) {
            closeResults();
            return;
          }
          const data = await response.json();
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

      searchInput.addEventListener("input", () => {
        clearTimeout(debounceId);
        const q = searchInput.value.trim();
        debounceId = setTimeout(() => runSearch(q), 200);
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
          const section = id ? document.getElementById(id) : null;
          return section ? { link, section, id } : null;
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
          const io = new IntersectionObserver(
            (entries) => {
              entries.forEach((entry) => {
                if (entry.isIntersecting) visibleIds.add(entry.target.id);
                else visibleIds.delete(entry.target.id);
              });
              const firstVisible = sectionPairs.find((p) => visibleIds.has(p.id));
              if (firstVisible) markActiveSection(firstVisible.id);
            },
            { rootMargin: "-10% 0px -65% 0px", threshold: 0 }
          );
          sectionPairs.forEach(({ section }) => io.observe(section));
        }
      }
    }
  });
})();
