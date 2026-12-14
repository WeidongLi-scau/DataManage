(() => {
  document.addEventListener("DOMContentLoaded", () => {
    const core = window.TeamInfoCore || {};
    const copyText = core.copyText || (async () => false);
    const showToast = core.showToast || (() => null);
    const announce = core.announce || (() => {});

    // Mobile responsive publication filter disclosure (< 48rem collapsed unless active)
    const pubFilters = document.querySelector("[data-pub-filters]");
    if (pubFilters) {
      if (typeof window.matchMedia === "function") {
        const mobileMq = window.matchMedia("(max-width: 48rem)");
        if (mobileMq.matches && !pubFilters.dataset.keepOpen) {
          pubFilters.open = false;
        }
        pubFilters.querySelector("summary")?.addEventListener("click", () => {
          pubFilters.dataset.userToggled = "1";
        });
        const syncPubFilters = (mq) => {
          if (!mq.matches) {
            pubFilters.open = true;
          } else if (!pubFilters.dataset.keepOpen && !pubFilters.dataset.userToggled) {
            pubFilters.open = false;
          }
        };
        if (typeof mobileMq.addEventListener === "function") {
          mobileMq.addEventListener("change", syncPubFilters);
        }
      }
      pubFilters.dataset.filtersReady = "1";
    }

    // [data-pub-sort] autosubmit progressive enhancement (pointer only; keyboard confirms via "应用筛选")
    document.querySelectorAll("[data-pub-sort]").forEach((select) => {
      select.addEventListener("change", () => {
        const source = window.TeamInfoUIControls?.getLastSelectChangeSource?.(select) || "keyboard";
        if (source !== "pointer") {
          announce("排序方式已更改，请点击“应用筛选”确认");
          return;
        }
        const form = select.closest("form");
        if (!form) return;
        if (typeof form.requestSubmit === "function") {
          form.requestSubmit();
        } else {
          form.submit();
        }
      });
    });

    // §14 Publications On-Demand Citation Fetch + Multi-Select Bulk Copy ([data-pub-bulk-bar])
    const pubBulkBar = document.querySelector("[data-pub-bulk-bar]");
    const pubList = document.querySelector(".pub-list");
    const pubDisclosures = Array.from(document.querySelectorAll("details[data-pub-disclosure]"));
    if (pubDisclosures.length) {
      document.addEventListener("click", (event) => {
        const target = event.target;
        if (!(target instanceof Node)) return;
        pubDisclosures.forEach((details) => {
          if (details.open && !details.contains(target)) {
            details.open = false;
          }
        });
      });
      document.addEventListener("keydown", (event) => {
        if (event.key !== "Escape" || core.isImeEvent?.(event)) return;
        pubDisclosures.forEach((details) => {
          if (details.open) {
            details.open = false;
            details.querySelector("summary")?.focus();
          }
        });
      });
    }

    if (!pubBulkBar) return;

    const appCopyText = window.TeamInfoApp?.copyText || copyText;
    const citationsUrl = (pubList?.dataset.citationsUrl || pubBulkBar.dataset.citationsUrl || "").trim();
    const selectAll = document.querySelector("[data-pub-select-all]");
    const countEl = pubBulkBar.querySelector("[data-pub-selected-count]");
    const clearBtn = pubBulkBar.querySelector("[data-pub-clear-selection]");
    const copyStatus = document.querySelector("[data-pub-copy-status]");
    const morePopover = document.getElementById("pub-bulk-more-popover");
    const moreTrigger = pubBulkBar.querySelector(
      '[data-popover-trigger="pub-bulk-more-popover"], [commandfor="pub-bulk-more-popover"]'
    );
    const bulkCopyBtns = Array.from(
      new Set([
        ...pubBulkBar.querySelectorAll("[data-pub-bulk-copy]"),
        ...(morePopover ? morePopover.querySelectorAll("[data-pub-bulk-copy]") : []),
      ])
    );
    const boxes = Array.from(document.querySelectorAll("[data-pub-select]"));

    const API_FORMAT_MAP = {
      gbt: "gbt7714",
      gbt7714: "gbt7714",
      bibtex: "bibtex",
      apa: "apa",
      ieee: "ieee",
      ris: "ris",
      csljson: "csljson",
    };
    const FORMAT_LABELS = {
      gbt: "GB/T 7714",
      gbt7714: "GB/T 7714",
      apa: "APA",
      ieee: "IEEE",
      bibtex: "BibTeX",
      ris: "RIS",
      csljson: "CSL-JSON",
    };
    const citationCache = new Map();

    const normalizeCitationValue = (raw) => {
      if (typeof raw === "string") return raw.trim();
      if (raw && typeof raw === "object") return JSON.stringify(raw, null, 2);
      return "";
    };

    const storeFetchedCitations = (items) => {
      if (!Array.isArray(items)) return;
      items.forEach((item) => {
        const key = String(item?.id ?? "");
        if (!key || !item?.citations || typeof item.citations !== "object") return;
        const entry = citationCache.get(key) || {};
        Object.entries(item.citations).forEach(([fmtKey, fmtVal]) => {
          const text = normalizeCitationValue(fmtVal);
          if (text) entry[fmtKey] = text;
        });
        citationCache.set(key, entry);
      });
    };

    const fetchCitations = async (ids, apiFormat, { single = false } = {}) => {
      if (!citationsUrl || !ids.length || typeof fetch !== "function") return null;
      const baseOrigin =
        typeof window !== "undefined" && window.location?.origin ? window.location.origin : "http://127.0.0.1";
      const url = new URL(citationsUrl, baseOrigin);
      if (single && ids.length === 1) {
        url.searchParams.set("material_id", String(ids[0]));
      } else {
        url.searchParams.set("ids", ids.map(String).join(","));
      }
      url.searchParams.set("format", apiFormat);
      const resp = await fetch(url.toString(), {
        headers: {
          Accept: "application/json",
          "X-Requested-With": "XMLHttpRequest",
        },
        credentials: "same-origin",
      });
      if (!resp.ok) {
        throw new Error(`Citation fetch failed: ${resp.status}`);
      }
      const data = await resp.json();
      if (!data?.ok) {
        throw new Error(data?.error || "Citation fetch rejected");
      }
      storeFetchedCitations(data.items);
      return data;
    };

    const getCachedCitation = (materialId, uiFormat) => {
      const entry = citationCache.get(String(materialId));
      if (!entry) return "";
      const apiFormat = API_FORMAT_MAP[uiFormat] || uiFormat;
      return entry[apiFormat] || entry[uiFormat] || "";
    };

    let statusTimer = null;
    const reportStatus = (msg, { level = "success" } = {}) => {
      if (copyStatus) {
        copyStatus.textContent = msg;
        clearTimeout(statusTimer);
        statusTimer = setTimeout(() => {
          copyStatus.textContent = "";
        }, 3500);
      }
      announce(msg);
      showToast(msg, { level });
    };

    const closeMorePopover = ({ restoreFocus = false } = {}) => {
      if (!morePopover) return;
      if (typeof core.closeAnchoredPopover === "function") {
        core.closeAnchoredPopover(morePopover, { restoreFocus });
        return;
      }
      if (typeof morePopover.hidePopover === "function") {
        try {
          morePopover.hidePopover();
        } catch {}
      }
      morePopover.hidden = true;
      morePopover.classList.remove("is-popover-open", "is-open", "is-fallback-positioned");
      moreTrigger?.setAttribute("aria-expanded", "false");
      if (restoreFocus && moreTrigger?.isConnected) {
        moreTrigger.focus({ preventScroll: true });
      }
    };

    const syncPubSelection = () => {
      const selected = boxes.filter((box) => box.checked);
      const count = selected.length;
      if (selectAll) {
        selectAll.checked = boxes.length > 0 && count === boxes.length;
        selectAll.indeterminate = count > 0 && count < boxes.length;
      }
      if (countEl) countEl.textContent = `已选 ${count} 篇`;
      bulkCopyBtns.forEach((btn) => {
        btn.disabled = count === 0;
      });
      if (moreTrigger) moreTrigger.disabled = count === 0;
      if (clearBtn) clearBtn.disabled = count === 0;
      if (count === 0) closeMorePopover();
      if (pubBulkBar.hasAttribute("data-sticky-bar")) {
        if (count > 0) {
          pubBulkBar.setAttribute("data-sticky-active", "");
        } else {
          pubBulkBar.removeAttribute("data-sticky-active");
        }
      }
    };

    selectAll?.addEventListener("change", () => {
      boxes.forEach((box) => {
        box.checked = selectAll.checked;
      });
      syncPubSelection();
    });

    clearBtn?.addEventListener("click", () => {
      boxes.forEach((box) => {
        box.checked = false;
      });
      syncPubSelection();
    });

    boxes.forEach((box) => box.addEventListener("change", syncPubSelection));

    const serverBulkForm = document.getElementById("pub-bulk-form");
    serverBulkForm?.addEventListener("submit", (event) => {
      const checkedCount = boxes.filter((box) => box.checked).length;
      if (checkedCount === 0) {
        event.preventDefault();
        const msg = "请先勾选至少一篇成果后再执行批量操作";
        announce(msg);
        showToast(msg, { level: "warning" });
      }
    });

    // Single-row on-demand citation copy ([data-pub-row-copy]) & shared row menu sync
    const sharedCiteMenu = document.getElementById("pub-cite-menu-shared");
    const sharedDetailLink = sharedCiteMenu?.querySelector("[data-pub-cite-detail-link]");
    const syncSharedCiteMenu = (trigger) => {
      if (!sharedCiteMenu || !trigger) return;
      const mid = (trigger.dataset.materialId || "").trim();
      const detailUrl = (trigger.dataset.detailUrl || "").trim();
      if (mid) sharedCiteMenu.dataset.materialId = mid;
      if (sharedDetailLink && detailUrl) sharedDetailLink.setAttribute("href", detailUrl);
    };
    document.querySelectorAll('[data-popover-trigger="pub-cite-menu-shared"]').forEach((trigger) => {
      trigger.addEventListener("pointerdown", () => syncSharedCiteMenu(trigger));
      trigger.addEventListener("click", () => syncSharedCiteMenu(trigger));
      trigger.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " " || event.key === "ArrowDown" || event.key === "ArrowUp") {
          syncSharedCiteMenu(trigger);
        }
      });
    });

    document.querySelectorAll("[data-pub-row-copy]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const uiFormat = btn.dataset.pubRowCopy || "gbt";
        const apiFormat = API_FORMAT_MAP[uiFormat] || uiFormat;
        const enclosingMenu = btn.closest("#pub-cite-menu-shared");
        const materialId = (btn.dataset.materialId || enclosingMenu?.dataset.materialId || "").trim();
        if (!materialId) return;

        let text = "";
        const rowEl = btn.closest(".pub-list > li");
        const domPanel = rowEl?.querySelector(`[data-cite-panel="${uiFormat}"]`);
        if (domPanel?.textContent?.trim()) {
          text = domPanel.textContent.trim();
        } else {
          text = getCachedCitation(materialId, uiFormat);
          if (!text) {
            btn.disabled = true;
            try {
              await fetchCitations([materialId], apiFormat, { single: true });
              text = getCachedCitation(materialId, uiFormat);
            } catch {
              reportStatus("获取引用失败，请稍后重试或前往详情页查看", { level: "warning" });
              return;
            } finally {
              btn.disabled = false;
            }
          }
        }
        if (!text) {
          reportStatus("暂无可复制的引用内容", { level: "warning" });
          return;
        }
        const copied = Boolean(await appCopyText(text, { trigger: btn, silent: true }));
        const enclosingPopover = btn.closest(".pub-cite-menu, [data-anchored-popover]");
        if (enclosingPopover && typeof core.closeAnchoredPopover === "function") {
          core.closeAnchoredPopover(enclosingPopover, { restoreFocus: true });
        }
        const okMsg = btn.dataset.copySuccess || `已复制 ${FORMAT_LABELS[uiFormat] || uiFormat} 引用`;
        reportStatus(copied ? okMsg : "复制失败，请检查剪贴板权限", { level: copied ? "success" : "warning" });
      });
    });

    // Multi-select bulk citation copy
    bulkCopyBtns.forEach((btn) => {
      btn.addEventListener("click", async () => {
        const format = btn.dataset.pubBulkCopy || "gbt";
        const apiFormat = API_FORMAT_MAP[format] || format;
        const checkedBoxes = boxes.filter((box) => box.checked);
        const checkedItems = checkedBoxes.map((box) => box.closest(".pub-list > li")).filter(Boolean);
        if (!checkedBoxes.length) return;

        let entries = checkedItems
          .map((item) => item.querySelector(`[data-cite-panel="${format}"]`)?.textContent?.trim() || "")
          .filter(Boolean);

        let fetchedData = null;
        if (entries.length < checkedBoxes.length) {
          const checkedIds = checkedBoxes.map((box) => String(box.value || "").trim()).filter(Boolean);
          const missingIds = checkedIds.filter((id) => !getCachedCitation(id, format));
          if (missingIds.length) {
            btn.disabled = true;
            try {
              fetchedData = await fetchCitations(missingIds, apiFormat);
            } catch {
              reportStatus("批量获取引文失败，请稍后重试", { level: "warning" });
              syncPubSelection();
              return;
            } finally {
              syncPubSelection();
            }
          }
          entries = checkedIds.map((id) => getCachedCitation(id, format)).filter(Boolean);
        }

        let joined = "";
        if (entries.length) {
          joined =
            format === "csljson"
              ? `[\n${entries.join(",\n")}\n]`
              : entries.join(format === "bibtex" || format === "ris" ? "\n\n" : "\n");
        } else if (typeof fetchedData?.combined === "string" && fetchedData.combined.trim()) {
          joined = fetchedData.combined.trim();
        }
        if (!joined) {
          reportStatus("所选成果暂无可复制的引文内容", { level: "warning" });
          return;
        }

        const copied = Boolean(await appCopyText(joined, { trigger: btn, silent: true }));
        const enclosingPopover = btn.closest("#pub-bulk-more-popover");
        if (enclosingPopover) {
          if (typeof core.closeAnchoredPopover === "function") {
            core.closeAnchoredPopover(enclosingPopover, { restoreFocus: false });
          } else {
            closeMorePopover({ restoreFocus: false });
          }
        }
        const countCopied = entries.length || checkedBoxes.length;
        const msg = copied
          ? `已批量复制 ${countCopied} 篇 ${FORMAT_LABELS[format] || format} 参考文献`
          : "批量复制失败，请检查剪贴板权限";
        reportStatus(msg, { level: copied ? "success" : "warning" });
      });
    });

    syncPubSelection();
  });
})();
