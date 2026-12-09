(() => {
  document.addEventListener("DOMContentLoaded", () => {
    const core = window.TeamInfoCore || {};
    const debounce =
      core.debounce ||
      ((fn, ms = 200) => {
        let timer = null;
        return (...args) => {
          clearTimeout(timer);
          timer = setTimeout(() => fn(...args), ms);
        };
      });
    const isImeEvent = core.isImeEvent || ((event) => Boolean(event?.isComposing || event?.keyCode === 229));
    const announce = core.announce || (() => {});

    const dialog = document.querySelector("[data-collection-picker-dialog]");
    const openBtn = document.querySelector("[data-collection-picker-open]");
    if (!(dialog instanceof HTMLDialogElement) || !openBtn) return;

    openBtn.hidden = false;
    const panel = openBtn.closest(".manage-panel");
    if (panel) {
      panel.querySelectorAll("[data-js-only]").forEach((el) => {
        el.hidden = false;
      });
    }

    const replacesSelector = openBtn.dataset.collectionPickerReplaces || "";
    if (replacesSelector) {
      document.querySelectorAll(replacesSelector).forEach((el) => {
        el.hidden = true;
      });
    }

    const searchUrl = dialog.dataset.searchUrl || "";
    const form = dialog.querySelector("[data-collection-picker-form]");
    const searchInput = dialog.querySelector("[data-collection-picker-input]");
    const resultsList = dialog.querySelector("[data-collection-picker-results]");
    const statusEl = dialog.querySelector("[data-collection-picker-status]");
    const hiddenValue = dialog.querySelector("[data-collection-picker-value]");
    const selectedInput = dialog.querySelector("[data-collection-picker-selected]");
    const submitBtn = dialog.querySelector("[data-collection-picker-submit]");
    const closeBtn = dialog.querySelector("[data-dialog-close]");

    if (!form || !searchInput || !resultsList || !hiddenValue || !submitBtn) return;

    let controller = null;
    let activeIdx = -1;
    let composing = false;

    const closeResults = () => {
      resultsList.hidden = true;
      resultsList.replaceChildren();
      searchInput.setAttribute("aria-expanded", "false");
      searchInput.removeAttribute("aria-activedescendant");
      activeIdx = -1;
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
        opts[activeIdx].scrollIntoView({ block: "nearest" });
      }
    };

    const selectCandidate = (item) => {
      hiddenValue.value = String(item.id ?? "");
      if (selectedInput) {
        selectedInput.value = item.extension
          ? `${item.title} (${String(item.extension).replace(/^\./, "").toUpperCase()})`
          : String(item.title || "");
      }
      submitBtn.disabled = !hiddenValue.value;
      closeResults();
      if (statusEl) {
        statusEl.textContent = `已选定：${item.title}`;
      }
      announce(`已选择加入清单的资料：${item.title}`);
    };

    const runSearch = async (query) => {
      if (!searchUrl) return;
      controller?.abort();
      controller = new AbortController();
      if (statusEl) statusEl.textContent = "正在检索候选资料…";
      try {
        const url = new URL(searchUrl, window.location.origin);
        url.searchParams.set("q", query);
        const resp = await fetch(url.toString(), {
          headers: {
            Accept: "application/json",
            "X-Requested-With": "XMLHttpRequest",
          },
          signal: controller.signal,
        });
        if (!resp.ok) {
          closeResults();
          if (statusEl) statusEl.textContent = "候选资料加载失败，请稍后重试。";
          return;
        }
        const data = await resp.json();
        const items = Array.isArray(data.results) ? data.results : [];
        resultsList.replaceChildren();
        searchInput.removeAttribute("aria-activedescendant");
        activeIdx = -1;
        if (!items.length) {
          resultsList.hidden = true;
          searchInput.setAttribute("aria-expanded", "false");
          if (statusEl) statusEl.textContent = "未找到符合条件的候选资料。";
          return;
        }
        items.forEach((item, idx) => {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.id = `col-picker-opt-${item.id ?? idx}`;
          btn.className = "relation-suggest-btn";
          btn.setAttribute("role", "option");
          btn.setAttribute("aria-selected", "false");
          btn.tabIndex = -1;
          const titleSpan = document.createElement("span");
          titleSpan.textContent = item.title || "";
          const metaSpan = document.createElement("small");
          const ext = item.extension ? String(item.extension).replace(/^\./, "").toUpperCase() : "";
          metaSpan.textContent = ext ? `${item.record_type || "资料"} · ${ext}` : (item.record_type || "资料");
          btn.append(titleSpan, metaSpan);
          btn.addEventListener("click", () => selectCandidate(item));
          resultsList.append(btn);
        });
        resultsList.hidden = false;
        searchInput.setAttribute("aria-expanded", "true");
        if (statusEl) statusEl.textContent = `找到 ${items.length} 份候选资料，可用上下键或点击选择。`;
      } catch (err) {
        if (err?.name !== "AbortError") {
          closeResults();
          if (statusEl) statusEl.textContent = "候选资料加载失败，请稍后重试。";
        }
      }
    };

    const debouncedSearch = debounce((q) => runSearch(q), 200);

    searchInput.addEventListener("compositionstart", () => {
      composing = true;
    });
    searchInput.addEventListener("compositionend", () => {
      composing = false;
      debouncedSearch(searchInput.value.trim());
    });
    searchInput.addEventListener("input", () => {
      if (composing) return;
      debouncedSearch(searchInput.value.trim());
    });

    searchInput.addEventListener("keydown", (event) => {
      if (isImeEvent(event) || composing) return;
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
      } else if (event.key === "Escape" && !resultsList.hidden) {
        event.preventDefault();
        event.stopPropagation();
        closeResults();
      }
    });

    const openPickerDialog = () => {
      if (!dialog.open) {
        dialog.showModal();
      }
      searchInput.focus();
      runSearch(searchInput.value.trim());
    };

    if (!("commandForElement" in HTMLButtonElement.prototype)) {
      openBtn.addEventListener("click", openPickerDialog);
    } else {
      openBtn.addEventListener("click", () => {
        setTimeout(() => runSearch(searchInput.value.trim()), 0);
      });
    }

    if (closeBtn) {
      closeBtn.addEventListener("click", () => dialog.close());
    }

    if (!("closedBy" in HTMLDialogElement.prototype)) {
      dialog.addEventListener("click", (event) => {
        if (event.target === dialog) {
          dialog.close();
        }
      });
    }

    dialog.addEventListener("close", () => {
      controller?.abort();
      closeResults();
    });

    form.addEventListener("submit", (event) => {
      if (!hiddenValue.value) {
        event.preventDefault();
        if (statusEl) statusEl.textContent = "请先从候选列表中选择一份资料。";
        searchInput.focus();
      }
    });

    window.addEventListener("pagehide", () => {
      controller?.abort();
    });
  });
})();
