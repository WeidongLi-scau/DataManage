(() => {
  const initSelectionForm = (form) => {
    if (!(form instanceof HTMLFormElement) || form.dataset.selectionReady === "1") return;
    const scope = form.dataset.selectionScope || "";
    const checkboxes = Array.from(
      form.querySelectorAll('input[type="checkbox"][name="materials"], input[type="checkbox"][name="folders"], input[type="checkbox"][data-pub-select]')
    );
    const otherPages = form.querySelectorAll("input[data-other-page]").length;
    if (!checkboxes.length && !otherPages) return;
    form.dataset.selectionReady = "1";

    const masterToggles = Array.from(
      form.querySelectorAll("[data-select-page], [data-select-folders], [data-pub-select-all]")
    );
    const groupToggles = Array.from(form.querySelectorAll("[data-select-group]"));
    const countEls = Array.from(form.querySelectorAll("[data-selection-count], [data-folder-selection-count], [data-pub-selected-count]"));
    const stickyBar = form.querySelector("[data-sticky-bar]");
    const clearBtn = form.querySelector("[data-clear-selection]");
    const quickOrgBtn = form.querySelector("[data-bulk-quick-organize]");
    const quickControls = Array.from(
      form.querySelectorAll('.bulk-governance-controls select, .bulk-governance-controls input[type="date"]')
    );

    const getActiveBoxes = () => checkboxes.filter((box) => box.isConnected);

    const getGroupBoxes = (groupKey) =>
      getActiveBoxes().filter((box) => (box.dataset.selectionGroup || box.name || "") === groupKey);

    const update = () => {
      const activeBoxes = getActiveBoxes();
      const checkedCount = otherPages + activeBoxes.filter((box) => box.checked).length;
      masterToggles.forEach((toggle) => {
        const targetGroup = toggle.dataset.selectTarget || "";
        const targetBoxes = targetGroup ? getGroupBoxes(targetGroup) : activeBoxes;
        const gCount = targetBoxes.filter((b) => b.checked).length;
        toggle.checked = targetBoxes.length > 0 && gCount === targetBoxes.length;
        toggle.indeterminate = gCount > 0 && gCount < targetBoxes.length;
      });
      groupToggles.forEach((toggle) => {
        const targetGroup = toggle.dataset.selectGroup || "";
        const targetBoxes = targetGroup ? getGroupBoxes(targetGroup) : activeBoxes;
        const gCount = targetBoxes.filter((b) => b.checked).length;
        toggle.checked = targetBoxes.length > 0 && gCount === targetBoxes.length;
        toggle.indeterminate = gCount > 0 && gCount < targetBoxes.length;
      });
      countEls.forEach((el) => {
        if (el.hasAttribute("data-folder-selection-count")) {
          const folderCount = getGroupBoxes("folders").filter((b) => b.checked).length;
          el.textContent = `已选 ${folderCount} 个文件夹`;
        } else if (el.hasAttribute("data-pub-selected-count")) {
          el.textContent = `已选 ${checkedCount} 篇`;
        } else {
          el.textContent = `已选 ${checkedCount} 项`;
        }
      });
      if (stickyBar) {
        if (checkedCount > 0) {
          stickyBar.setAttribute("data-sticky-active", "");
        } else {
          stickyBar.removeAttribute("data-sticky-active");
        }
      }
      checkboxes.forEach((box) => box.setCustomValidity(""));
      if (activeBoxes.length > 0 && checkedCount === 0) {
        const emptyMsg =
          scope === "folders" || form.classList.contains("folder-select-form")
            ? "请先选择至少一个文件夹。"
            : "请先选择至少一项资料。";
        activeBoxes[0].setCustomValidity(emptyMsg);
      }
    };

    masterToggles.forEach((toggle) => {
      toggle.addEventListener("change", () => {
        const targetGroup = toggle.dataset.selectTarget || "";
        const targetBoxes = targetGroup ? getGroupBoxes(targetGroup) : getActiveBoxes();
        targetBoxes.forEach((box) => {
          box.checked = toggle.checked;
        });
        update();
      });
    });

    groupToggles.forEach((toggle) => {
      toggle.addEventListener("change", () => {
        const targetGroup = toggle.dataset.selectGroup || "";
        const targetBoxes = targetGroup ? getGroupBoxes(targetGroup) : getActiveBoxes();
        targetBoxes.forEach((box) => {
          box.checked = toggle.checked;
        });
        update();
      });
    });

    clearBtn?.addEventListener("click", () => {
      getActiveBoxes().forEach((box) => {
        box.checked = false;
      });
      update();
    });

    checkboxes.forEach((box) => box.addEventListener("change", update));
    quickControls.forEach((ctrl) => {
      ctrl.addEventListener("change", () => {
        quickControls.forEach((el) => el.setCustomValidity(""));
      });
    });
    if (quickOrgBtn && quickControls.length) {
      form.addEventListener("submit", (event) => {
        if (event.submitter !== quickOrgBtn) {
          quickControls.forEach((el) => el.setCustomValidity(""));
          return;
        }
        const hasAnyGovValue = quickControls.some((el) => (el.value || "").trim() !== "");
        if (!hasAnyGovValue) {
          quickControls[0].setCustomValidity("请至少选择生命周期状态、指派审阅人或截止日期中的一项。");
          quickControls[0].reportValidity();
          event.preventDefault();
        } else {
          quickControls.forEach((el) => el.setCustomValidity(""));
        }
      });
    }
    update();
  };

  const initSelectionControllers = (root = document) => {
    if (!(root instanceof Document || root instanceof Element)) return;
    root.querySelectorAll(".bulk-select-form, .folder-select-form, form[data-selection-scope]").forEach(initSelectionForm);
  };

  window.TeamInfoListActions = {
    initSelectionControllers,
  };

  document.addEventListener("DOMContentLoaded", () => {
    const core = window.TeamInfoCore || {};
    const getCsrfToken = core.getCsrfToken || (() => "");
    const isTypingTarget = core.isTypingTarget || (() => false);
    const isImeEvent = core.isImeEvent || ((event) => Boolean(event?.isComposing || event?.keyCode === 229));
    const announce = core.announce || (() => {});
    const showToast = core.showToast || (() => null);

    initSelectionControllers(document);
    document.querySelectorAll("details[data-compact-filters]").forEach((panel) => {
      const narrow = window.matchMedia("(max-width: 48rem)");
      if (narrow.matches) panel.open = false;
      narrow.addEventListener("change", () => { panel.open = !narrow.matches; });
    });

    const normalizeStarPath = (rawUrl) => {
      if (!rawUrl) return "";
      try {
        return new URL(rawUrl, window.location.origin).pathname;
      } catch {
        return rawUrl;
      }
    };

    const applyStarButtonUi = (targetBtn, starred, count, container = targetBtn) => {
      if (!targetBtn) return;
      targetBtn.setAttribute("aria-pressed", String(starred));
      targetBtn.classList.toggle("is-starred", starred);
      const labelText = starred ? "取消星标" : "加入星标";
      if (targetBtn.dataset.starTitle) {
        targetBtn.setAttribute("aria-label", `${labelText}：${targetBtn.dataset.starTitle}`);
      } else {
        targetBtn.setAttribute("aria-label", labelText);
      }
      targetBtn.setAttribute("title", labelText);
      const labelEl = container.querySelector("[data-star-label]");
      if (labelEl) labelEl.textContent = starred ? "已星标" : "星标";
      const countEl = container.querySelector("[data-star-count]");
      if (countEl && typeof count === "number") countEl.textContent = String(count);
    };

    const syncStarState = (targetUrl, { starred, count }) => {
      const targetPath = normalizeStarPath(targetUrl);
      if (!targetPath) return;

      document.querySelectorAll("[data-star-form]").forEach((form) => {
        if (normalizeStarPath(form.getAttribute("action") || form.action) !== targetPath) return;
        const btn = form.querySelector("[data-star-toggle]");
        applyStarButtonUi(btn, starred, count, form);
      });

      document.querySelectorAll("[data-star-url]").forEach((btn) => {
        if (normalizeStarPath(btn.dataset.starUrl) !== targetPath) return;
        applyStarButtonUi(btn, starred, count, btn);
      });
    };

    const postStarToggle = async (targetUrl, bodyForm = null) => {
      const csrf = getCsrfToken();
      const response = await fetch(targetUrl, {
        method: "POST",
        headers: {
          Accept: "application/json",
          "X-Requested-With": "XMLHttpRequest",
          ...(csrf ? { "X-CSRFToken": csrf } : {}),
        },
        credentials: "same-origin",
        ...(bodyForm ? { body: new FormData(bodyForm) } : {}),
      });
      if (!response.ok) throw new Error("star toggle failed");
      return response.json();
    };

    // §13 Material Star Toggle Progressive Enhancement ([data-star-form])
    const isStarredWorkspacePage = () => window.location.pathname.includes("/workspace/starred");
    document.querySelectorAll("[data-star-form]").forEach((form) => {
      const btn = form.querySelector("[data-star-toggle]");
      if (!btn) return;
      if (form.dataset.starReload === "true" || isStarredWorkspacePage()) {
        return;
      }
      let busy = false;
      form.addEventListener("submit", async (event) => {
        if (busy) {
          event.preventDefault();
          return;
        }
        event.preventDefault();
        busy = true;
        btn.setAttribute("aria-busy", "true");
        try {
          const data = await postStarToggle(form.action, form);
          const starred = Boolean(data.starred);
          syncStarState(form.action, { starred, count: data.count });
          const msg = starred ? "已加入我的星标" : "已取消星标";
          announce(msg);
          showToast(msg, {
            level: "success",
            actionLabel: "撤销",
            onUndo: async () => {
              const undoData = await postStarToggle(form.action, form);
              const nextStarred = Boolean(undoData.starred);
              syncStarState(form.action, { starred: nextStarred, count: undoData.count });
              showToast(nextStarred ? "已恢复星标" : "已撤销星标", { level: "info" });
            },
          });
        } catch {
          form.submit();
        } finally {
          busy = false;
          btn.removeAttribute("aria-busy");
        }
      });
    });

    // §13b Non-nested-form Quick Star Toggle ([data-star-url], e.g. home/directory cards)
    document.addEventListener("click", async (event) => {
      const btn = event.target.closest("[data-star-url]");
      if (!btn) return;
      const starUrl = btn.dataset.starUrl;
      if (!starUrl || btn.dataset.starBusy === "1") return;
      event.preventDefault();
      btn.dataset.starBusy = "1";
      btn.setAttribute("aria-busy", "true");
      try {
        const data = await postStarToggle(starUrl);
        const starred = Boolean(data.starred);
        syncStarState(starUrl, { starred, count: data.count });
        const msg = starred ? "已加入我的星标" : "已取消星标";
        announce(msg);
        showToast(msg, {
          level: "success",
          actionLabel: "撤销",
          onUndo: async () => {
            const undoData = await postStarToggle(starUrl);
            const nextStarred = Boolean(undoData.starred);
            syncStarState(starUrl, { starred: nextStarred, count: undoData.count });
            showToast(nextStarred ? "已恢复星标" : "已撤销星标", { level: "info" });
          },
        });
      } catch {
        showToast("星标操作失败，请稍后重试", { level: "error" });
      } finally {
        delete btn.dataset.starBusy;
        btn.removeAttribute("aria-busy");
      }
    });

    // §20 Unified List Keyboard Navigation (j/k/Enter/p/s/x/Escape — IME & focus protected)
    let compositionActive = false;
    document.addEventListener(
      "compositionstart",
      () => {
        compositionActive = true;
      },
      true
    );
    document.addEventListener(
      "compositionend",
      () => {
        compositionActive = false;
      },
      true
    );

    const isEditableElement = (el) => {
      if (isTypingTarget(el)) return true;
      if (!(el instanceof Element)) return false;
      if (el instanceof HTMLElement && el.isContentEditable) return true;
      const ce = el.closest("[contenteditable]");
      if (ce && ce.getAttribute("contenteditable") !== "false") return true;
      const tag = el.tagName;
      return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
    };

    const getKbdContainer = () =>
      document.querySelector("[data-kbd-list]") ||
      document.querySelector(
        "#passage-results-list, .material-list, .pub-list, .workflow-material-list, .material-table tbody"
      );

    const getListItems = () => {
      const listEl = getKbdContainer();
      if (!listEl) return [];
      const items = Array.from(
        listEl.querySelectorAll(
          "[data-kbd-item]:not([hidden]), .material-card:not([hidden]), .pub-card:not([hidden]), .passage-card:not([hidden]), :scope > li:not([hidden]), :scope > tr:not([hidden])"
        )
      );
      return items.filter((item) => !item.hidden && !item.closest("[hidden]") && (item.offsetParent !== null || !item.hidden));
    };

    const getPrimaryOpenLink = (item) =>
      item.querySelector(
        '[data-kbd-open], .material-title, .pub-title, .workflow-item-title-row a, a[href*="/materials/"]'
      );

    let kbdIdx = -1;
    const setKbdActive = (nextIdx) => {
      const items = getListItems();
      if (!items.length) return;
      items.forEach((item) => item.classList.remove("is-kbd-active"));
      kbdIdx = Math.max(0, Math.min(items.length - 1, nextIdx));
      const active = items[kbdIdx];
      active.classList.add("is-kbd-active");
      active.scrollIntoView({ block: "nearest" });
      const titleLink = getPrimaryOpenLink(active);
      if (titleLink instanceof HTMLElement) {
        titleLink.focus({ preventScroll: true });
      }
    };

    document.addEventListener("keydown", (event) => {
      if (compositionActive || isImeEvent(event) || event.isComposing || event.keyCode === 229) return;
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      if (document.querySelector("dialog[open]")) return;
      if (document.querySelector('.ui-select-trigger[aria-expanded="true"]')) return;
      try {
        if (document.querySelector("[popover]:popover-open:not(#toast-region)")) return;
      } catch {}
      if (isEditableElement(event.target)) return;

      const items = getListItems();
      if (!items.length) return;

      const key = event.key;
      if (key === "j") {
        event.preventDefault();
        setKbdActive(kbdIdx < 0 ? 0 : kbdIdx + 1);
      } else if (key === "k") {
        event.preventDefault();
        setKbdActive(kbdIdx < 0 ? 0 : kbdIdx - 1);
      } else if (kbdIdx >= 0) {
        const current = items[kbdIdx];
        if (!current) return;
        if (key === "Enter" && !(event.target instanceof Element && event.target.closest("a, button, summary"))) {
          const titleLink = getPrimaryOpenLink(current);
          if (titleLink instanceof HTMLAnchorElement) {
            event.preventDefault();
            titleLink.click();
          }
        } else if (key === "p") {
          const prevLink = current.querySelector("a[data-quick-preview]");
          if (prevLink instanceof HTMLAnchorElement) {
            event.preventDefault();
            prevLink.click();
          } else {
            announce("该资料暂无在线预览");
          }
        } else if (key === "s") {
          const starBtn = current.querySelector("[data-star-url], [data-star-toggle]");
          if (starBtn instanceof HTMLButtonElement) {
            event.preventDefault();
            starBtn.click();
          }
        } else if (key === "x") {
          const box = current.querySelector(
            'input[type="checkbox"][name="materials"], input[type="checkbox"][data-pub-select], input[type="checkbox"][name="folders"]'
          );
          if (box instanceof HTMLInputElement) {
            event.preventDefault();
            box.checked = !box.checked;
            box.dispatchEvent(new Event("change", { bubbles: true }));
          }
        } else if (key === "Escape") {
          items.forEach((item) => item.classList.remove("is-kbd-active"));
          kbdIdx = -1;
        }
      }
    });
  });
})();
