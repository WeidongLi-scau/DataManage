(() => {
  document.addEventListener("DOMContentLoaded", () => {
    const core = window.TeamInfoCore || {};
    const copyText = core.copyText || (async () => false);
    const showToast = core.showToast || (() => null);

    // [data-pub-sort] autosubmit progressive enhancement
    document.querySelectorAll("[data-pub-sort]").forEach((select) => {
      select.addEventListener("change", () => {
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
    const bulkCopyBtns = Array.from(pubBulkBar.querySelectorAll("[data-pub-bulk-copy]"));
    const boxes = Array.from(document.querySelectorAll("[data-pub-select]"));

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
      if (clearBtn) clearBtn.disabled = count === 0;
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
        const joined = entries.join(format === "bibtex" ? "\n\n" : "\n");
        const copied = Boolean(await copyText(joined, { trigger: btn, silent: true }));
        const labels = { gbt: "GB/T 7714", apa: "APA", bibtex: "BibTeX" };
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
