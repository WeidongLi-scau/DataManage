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

    // §14 Publications Multi-Select Bulk Citation Copy ([data-pub-bulk-bar])
    const pubBulkBar = document.querySelector("[data-pub-bulk-bar]");
    if (!pubBulkBar) return;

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

    let statusTimer = null;
    bulkCopyBtns.forEach((btn) => {
      btn.addEventListener("click", async () => {
        const format = btn.dataset.pubBulkCopy || "gbt";
        const checkedItems = boxes
          .filter((box) => box.checked)
          .map((box) => box.closest(".pub-list > li"))
          .filter(Boolean);
        if (!checkedItems.length) return;
        const entries = checkedItems
          .map((item) => item.querySelector(`[data-cite-panel="${format}"]`)?.textContent?.trim() || "")
          .filter(Boolean);
        if (!entries.length) return;
        const joined =
          format === "csljson"
            ? `[\n${entries.join(",\n")}\n]`
            : entries.join(format === "bibtex" || format === "ris" ? "\n\n" : "\n");
        const copied = Boolean(await copyText(joined, { trigger: btn, silent: true }));
        const enclosingPopover = btn.closest("#pub-bulk-more-popover");
        if (enclosingPopover) {
          if (typeof core.closeAnchoredPopover === "function") {
            core.closeAnchoredPopover(enclosingPopover, { restoreFocus: false });
          } else {
            closeMorePopover({ restoreFocus: false });
          }
        }
        const labels = {
          gbt: "GB/T 7714",
          apa: "APA",
          ieee: "IEEE",
          bibtex: "BibTeX",
          ris: "RIS",
          csljson: "CSL-JSON",
        };
        const msg = copied
          ? `已批量复制 ${entries.length} 篇 ${labels[format] || format} 参考文献`
          : "批量复制失败，请检查剪贴板权限";
        if (copyStatus) {
          copyStatus.textContent = msg;
          clearTimeout(statusTimer);
          statusTimer = setTimeout(() => {
            copyStatus.textContent = "";
          }, 3500);
        }
        showToast(msg, { level: copied ? "success" : "warning" });
      });
    });

    syncPubSelection();
  });
})();
