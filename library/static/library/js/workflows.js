(() => {
  const THEME_KEY = "teaminfo:theme";
  const SIDEBAR_KEY = "teaminfo:sidebar";

  // CSP-safe module stylesheet (zero element .style.* writes in JS)
  let dynamicSheet = null;
  const dynamicRules = new Map();
  const ensureDynamicSheet = () => {
    if (dynamicSheet) return dynamicSheet;
    if (typeof CSSStyleSheet === "function" && Array.isArray(document.adoptedStyleSheets)) {
      try {
        dynamicSheet = new CSSStyleSheet();
        document.adoptedStyleSheets = [...document.adoptedStyleSheets, dynamicSheet];
      } catch {
        dynamicSheet = null;
      }
    }
    return dynamicSheet;
  };

  const setDynamicRule = (key, cssText) => {
    const sheet = ensureDynamicSheet();
    if (!sheet) return;
    if (cssText) {
      dynamicRules.set(key, cssText);
    } else {
      dynamicRules.delete(key);
    }
    try {
      sheet.replaceSync(Array.from(dynamicRules.values()).join("\n"));
    } catch {}
  };

  const isTypingTarget = (el) => {
    if (!(el instanceof Element)) return false;
    if (el instanceof HTMLElement && el.isContentEditable) return true;
    const ce = el.closest("[contenteditable]");
    if (ce && ce.getAttribute("contenteditable") !== "false") return true;
    if (
      el.closest(
        '.ui-select-trigger, .ui-select-popover, .ui-select-search, .ui-select-search-input, [role="combobox"], [role="listbox"]'
      )
    ) {
      return true;
    }
    const tag = el.tagName;
    return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
  };

  const announce = (text) => {
    if (!text) return;
    if (typeof document.ariaNotify === "function") {
      try {
        document.ariaNotify(text);
        return;
      } catch {
        // fall through to live region
      }
    }
    const region = document.getElementById("live-announcer");
    if (!region) return;
    region.textContent = "";
    requestAnimationFrame(() => {
      region.textContent = text;
    });
  };

  // --- Active Tri-State Theme Switcher (light / dark / system) ---
  const getSavedTheme = () => {
    try {
      const value = localStorage.getItem(THEME_KEY);
      return value === "light" || value === "dark" ? value : "system";
    } catch {
      return "system";
    }
  };

  const applyTheme = (mode, { persist = true, silent = false } = {}) => {
    const normalized = mode === "light" || mode === "dark" ? mode : "system";
    const root = document.documentElement;
    const csMeta = document.querySelector('meta[name="color-scheme"]');
    if (normalized === "system") {
      delete root.dataset.theme;
      csMeta?.setAttribute("content", "light dark");
      if (persist) {
        try {
          localStorage.removeItem(THEME_KEY);
        } catch {}
      }
    } else {
      root.dataset.theme = normalized;
      csMeta?.setAttribute("content", normalized);
      if (persist) {
        try {
          localStorage.setItem(THEME_KEY, normalized);
        } catch {}
      }
    }
    document.querySelectorAll("[data-theme-set]").forEach((btn) => {
      btn.setAttribute("aria-pressed", String(btn.dataset.themeSet === normalized));
    });
    if (!silent) {
      const labels = { light: "已切换为浅色主题", dark: "已切换为深色主题", system: "主题已设为跟随系统" };
      announce(labels[normalized]);
    }
  };

  // --- Light-dismiss fallback for <dialog closedby="any"> ---
  const bindDialogLightDismiss = (dialog) => {
    if (!dialog || "closedBy" in HTMLDialogElement.prototype) return;
    const isBackdropEvent = (event) => {
      if (event.target !== dialog) return false;
      if (event.detail === 0 && event.clientX === 0 && event.clientY === 0) return false;
      const rect = dialog.getBoundingClientRect();
      return (
        event.clientX < rect.left ||
        event.clientX > rect.right ||
        event.clientY < rect.top ||
        event.clientY > rect.bottom
      );
    };
    let startedInside = false;
    dialog.addEventListener("pointerdown", (event) => {
      startedInside = !isBackdropEvent(event);
    });
    dialog.addEventListener("click", (event) => {
      if (!startedInside && isBackdropEvent(event)) {
        dialog.close();
      }
      startedInside = false;
    });
  };

  // --- Toast Notification API (popover="manual" on #toast-region container) ---
  const showToast = (message, { level = "info", undoForm = null, durationMs = null } = {}) => {
    const region = document.getElementById("toast-region");
    if (!region || !message) return null;
    if (document.querySelector("dialog[open]")) return null;

    const toast = document.createElement("div");
    toast.className = `toast is-${level}`;

    const body = document.createElement("div");
    body.className = "toast-body";
    const text = document.createElement("span");
    text.textContent = message;
    body.append(text);

    if (undoForm) {
      const actions = document.createElement("div");
      actions.className = "toast-actions";
      actions.append(undoForm);
      body.append(actions);
    }

    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "toast-close";
    closeBtn.setAttribute("aria-label", "关闭通知");
    const svgNs = "http://www.w3.org/2000/svg";
    const closeSvg = document.createElementNS(svgNs, "svg");
    closeSvg.setAttribute("class", "icon");
    closeSvg.setAttribute("viewBox", "0 0 24 24");
    closeSvg.setAttribute("aria-hidden", "true");
    const closePath = document.createElementNS(svgNs, "path");
    closePath.setAttribute("d", "M18 6 6 18M6 6l12 12");
    closeSvg.append(closePath);
    closeBtn.append(closeSvg);

    toast.append(body, closeBtn);
    region.append(toast);

    if (typeof region.showPopover === "function") {
      try {
        if (!region.matches(":popover-open")) region.showPopover();
      } catch {}
    }

    const dismiss = () => {
      clearTimeout(timerId);
      toast.remove();
      if (!region.children.length && typeof region.hidePopover === "function") {
        try {
          if (region.matches(":popover-open")) region.hidePopover();
        } catch {}
      }
    };
    closeBtn.addEventListener("click", dismiss);

    const timeout = durationMs ?? (level === "error" || undoForm ? 10000 : 5500);
    let timerId = setTimeout(dismiss, timeout);
    const pause = () => clearTimeout(timerId);
    const resume = () => {
      clearTimeout(timerId);
      timerId = setTimeout(dismiss, 3500);
    };
    toast.addEventListener("mouseenter", pause);
    toast.addEventListener("mouseleave", resume);
    toast.addEventListener("focusin", pause);
    toast.addEventListener("focusout", resume);

    announce(undoForm ? `${message}，提供撤销操作` : message);
    return toast;
  };

  window.TeamInfoUI = { showToast, applyTheme, announce, bindDialogLightDismiss };

  document.addEventListener("DOMContentLoaded", () => {
    // 1. IME-safe Enter guard (never submit form while composing CJK)
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Enter") return;
      if (!event.isComposing && event.keyCode !== 229) return;
      const target = event.target;
      if (!(target instanceof HTMLInputElement) || !target.form) return;
      if (["submit", "button", "reset", "file", "checkbox", "radio", "image"].includes(target.type)) return;
      event.preventDefault();
    });

    // 2. Theme switcher UI reveal + click + cross-tab storage sync
    document.querySelectorAll("[data-theme-group]").forEach((group) => {
      group.hidden = false;
    });
    applyTheme(getSavedTheme(), { persist: false, silent: true });
    document.addEventListener("click", (event) => {
      const btn = event.target.closest("[data-theme-set]");
      if (!btn) return;
      applyTheme(btn.dataset.themeSet, { persist: true });
    });
    window.addEventListener("storage", (event) => {
      if (event.key === THEME_KEY) {
        applyTheme(getSavedTheme(), { persist: false, silent: true });
      }
    });

    // 3. Desktop Sidebar Collapse & Mobile Nav Drawer
    const sidebarBtn = document.querySelector("[data-sidebar-toggle]");
    if (sidebarBtn) {
      const syncSidebarBtn = () => {
        const collapsed = document.documentElement.dataset.sidebar === "collapsed";
        sidebarBtn.setAttribute("aria-pressed", String(collapsed));
      };
      syncSidebarBtn();
      sidebarBtn.addEventListener("click", () => {
        const nextCollapsed = document.documentElement.dataset.sidebar !== "collapsed";
        if (nextCollapsed) {
          document.documentElement.dataset.sidebar = "collapsed";
          try {
            localStorage.setItem(SIDEBAR_KEY, "collapsed");
          } catch {}
        } else {
          delete document.documentElement.dataset.sidebar;
          try {
            localStorage.removeItem(SIDEBAR_KEY);
          } catch {}
        }
        syncSidebarBtn();
      });
    }

    const topbar = document.getElementById("workspace-topbar");
    const mobileBtn = document.querySelector("[data-mobile-drawer-toggle]");
    if (topbar && mobileBtn) {
      const setDrawer = (open) => {
        topbar.classList.toggle("is-drawer-open", open);
        mobileBtn.setAttribute("aria-expanded", String(open));
      };
      mobileBtn.addEventListener("click", () => {
        setDrawer(!topbar.classList.contains("is-drawer-open"));
      });
      document.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && topbar.classList.contains("is-drawer-open")) {
          setDrawer(false);
          mobileBtn.focus();
        }
      });
    }

    // 4. Command Palette (<dialog id="command-palette">) & Global Shortcuts (/, Cmd/Ctrl+K, Esc)
    const cmdDialog = document.getElementById("command-palette");
    const cmdInput = document.getElementById("cmd-palette-input");
    const cmdList = document.getElementById("cmd-palette-results");
    const cmdDynamic = document.getElementById("cmd-palette-dynamic");
    let openCommandPalette = () => {};
    let invalidateQuickSearchCache = () => {};

    if (cmdDialog && cmdInput && cmdList) {
      bindDialogLightDismiss(cmdDialog);
      const quickSearchUrl = cmdDialog.dataset.quickSearchUrl || "";
      const staticItems = Array.from(cmdList.querySelectorAll(".cmd-item"));
      staticItems.forEach((item, idx) => {
        if (!item.id) item.id = `cmd-static-opt-${idx}`;
      });
      const groupTitles = Array.from(cmdList.querySelectorAll(".cmd-group-title"));
      let dynamicSearchItem = null;
      let activeIndex = 0;
      let quickTimer = null;
      let quickAbort = null;
      let quickReqSeq = 0;
      let recentCache = null;

      invalidateQuickSearchCache = () => {
        recentCache = null;
      };

      const visibleItems = () => Array.from(cmdList.querySelectorAll(".cmd-item:not([hidden])"));

      const syncActive = (index) => {
        const items = visibleItems();
        if (!items.length) {
          cmdInput.removeAttribute("aria-activedescendant");
          return;
        }
        activeIndex = ((index % items.length) + items.length) % items.length;
        items.forEach((item, idx) => {
          item.setAttribute("aria-selected", String(idx === activeIndex));
        });
        const current = items[activeIndex];
        if (current?.id) {
          cmdInput.setAttribute("aria-activedescendant", current.id);
        }
        current?.scrollIntoView({ block: "nearest" });
      };

      const renderDynamicStatus = (text) => {
        if (!cmdDynamic) return;
        cmdDynamic.replaceChildren();
        if (!text) return;
        const row = document.createElement("div");
        row.className = "cmd-status-row";
        row.setAttribute("role", "status");
        row.textContent = text;
        cmdDynamic.append(row);
      };

      const renderDynamicMaterials = (items, mode) => {
        if (!cmdDynamic) return;
        cmdDynamic.replaceChildren();
        if (!Array.isArray(items) || !items.length) return;
        const heading = document.createElement("div");
        heading.className = "cmd-group-title";
        heading.textContent = mode === "recent" ? "最近访问" : "授权资料直达";
        cmdDynamic.append(heading);
        items.forEach((item, idx) => {
          const link = document.createElement("a");
          link.id = `cmd-dyn-opt-${item.id ?? idx}`;
          link.className = "cmd-item";
          link.setAttribute("role", "option");
          link.setAttribute("aria-selected", "false");
          link.href = item.url;

          const main = document.createElement("span");
          main.className = "cmd-item-main";
          const badge = document.createElement("span");
          badge.className = "file-badge";
          badge.dataset.ext = item.ext || "file";
          badge.textContent = item.ext_label || "FILE";
          const copy = document.createElement("span");
          copy.className = "cmd-item-copy";
          const titleEl = document.createElement("span");
          titleEl.className = "cmd-item-title";
          titleEl.textContent = item.title || "";
          copy.append(titleEl);
          if (item.path) {
            const pathEl = document.createElement("span");
            pathEl.className = "cmd-item-path";
            pathEl.textContent = item.path;
            copy.append(pathEl);
          }
          main.append(badge, copy);

          const hint = document.createElement("small");
          hint.textContent = item.record_type_label || item.updated_at || "";
          link.append(main, hint);
          cmdDynamic.append(link);
        });
        syncActive(0);
      };

      const fetchQuickMaterials = async (query) => {
        if (!quickSearchUrl) return;
        const reqId = ++quickReqSeq;
        if (!query && recentCache !== null) {
          renderDynamicMaterials(recentCache, "recent");
          return;
        }
        quickAbort?.abort();
        quickAbort = new AbortController();
        try {
          const url = new URL(quickSearchUrl, window.location.origin);
          if (query) url.searchParams.set("q", query);
          const response = await fetch(url.toString(), {
            headers: {
              "Accept": "application/json",
              "X-Requested-With": "XMLHttpRequest",
            },
            credentials: "same-origin",
            signal: quickAbort.signal,
          });
          if (reqId !== quickReqSeq) return;
          if (!response.ok) {
            if (query && cmdInput.value.trim() === query) {
              renderDynamicStatus("实时检索暂不可用，可使用下方快捷跳转或回车全文搜索。");
            }
            return;
          }
          const data = await response.json();
          if (reqId !== quickReqSeq || cmdInput.value.trim() !== query) return;
          const items = Array.isArray(data.items) ? data.items : [];
          if (!query) recentCache = items;
          renderDynamicMaterials(items, data.mode || (query ? "search" : "recent"));
        } catch (err) {
          if (reqId === quickReqSeq && err?.name !== "AbortError" && query && cmdInput.value.trim() === query) {
            renderDynamicStatus("实时检索暂不可用，可使用下方快捷跳转或回车全文搜索。");
          }
        }
      };

      openCommandPalette = () => {
        if (typeof cmdDialog.showModal !== "function") return;
        cmdDialog.showModal();
        cmdInput.setAttribute("aria-expanded", "true");
        syncActive(0);
        cmdInput.focus();
        cmdInput.select();
        fetchQuickMaterials(cmdInput.value.trim());
      };

      const filterPalette = () => {
        const q = cmdInput.value.trim();
        const qLower = q.toLocaleLowerCase();
        dynamicSearchItem?.remove();
        dynamicSearchItem = null;

        let matched = 0;
        staticItems.forEach((item) => {
          const hay = `${item.textContent || ""} ${item.dataset.cmdKeywords || ""}`.toLocaleLowerCase();
          const ok = !qLower || hay.includes(qLower);
          item.hidden = !ok;
          if (ok) matched += 1;
        });
        groupTitles.forEach((title) => {
          title.hidden = Boolean(qLower);
        });

        if (q) {
          dynamicSearchItem = document.createElement("a");
          dynamicSearchItem.id = "cmd-fulltext-search-opt";
          dynamicSearchItem.className = "cmd-item";
          dynamicSearchItem.setAttribute("role", "option");
          dynamicSearchItem.href = `/?q=${encodeURIComponent(q)}`;
          const main = document.createElement("span");
          main.className = "cmd-item-main";
          main.textContent = `在资料库中全文搜索 “${q}”`;
          const hint = document.createElement("small");
          hint.textContent = "Enter";
          dynamicSearchItem.append(main, hint);
          cmdList.append(dynamicSearchItem);
          matched += 1;
        }
        if (matched > 0) syncActive(0);

        clearTimeout(quickTimer);
        if (!q) {
          fetchQuickMaterials("");
        } else {
          if (cmdDynamic) cmdDynamic.replaceChildren();
          quickTimer = setTimeout(() => fetchQuickMaterials(q), 180);
        }
      };

      cmdInput.addEventListener("input", filterPalette);
      cmdDialog.addEventListener("close", () => {
        clearTimeout(quickTimer);
        quickReqSeq += 1;
        quickAbort?.abort();
        cmdDialog.returnValue = "";
        cmdInput.value = "";
        cmdInput.setAttribute("aria-expanded", "false");
        cmdInput.removeAttribute("aria-activedescendant");
        dynamicSearchItem?.remove();
        dynamicSearchItem = null;
        if (cmdDynamic) cmdDynamic.replaceChildren();
        staticItems.forEach((item) => {
          item.hidden = false;
        });
        groupTitles.forEach((title) => {
          title.hidden = false;
        });
      });

      cmdInput.addEventListener("keydown", (event) => {
        if (event.isComposing || event.keyCode === 229) return;
        if (event.key === "Escape") {
          event.preventDefault();
          cmdDialog.close();
          return;
        }
        if (event.key === "ArrowDown") {
          event.preventDefault();
          syncActive(activeIndex + 1);
        } else if (event.key === "ArrowUp") {
          event.preventDefault();
          syncActive(activeIndex - 1);
        } else if (event.key === "Enter") {
          const items = visibleItems();
          const current = items[activeIndex];
          if (current) {
            event.preventDefault();
            current.click();
          }
        }
      });

      cmdList.addEventListener("click", (event) => {
        const themeBtn = event.target.closest("[data-cmd-theme]");
        if (themeBtn) {
          applyTheme(themeBtn.dataset.cmdTheme, { persist: true });
          cmdDialog.close();
        }
      });
    }

    document.querySelectorAll("[data-open-command-palette]").forEach((btn) => {
      btn.hidden = false;
      btn.addEventListener("click", openCommandPalette);
    });

    document.addEventListener("keydown", (event) => {
      if (event.isComposing || event.keyCode === 229) return;
      const openDialog = document.querySelector("dialog[open]");

      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        if (cmdDialog && typeof cmdDialog.showModal === "function") {
          event.preventDefault();
          if (cmdDialog.open) {
            cmdDialog.close();
          } else {
            openCommandPalette();
          }
        }
        return;
      }

      if (event.key === "?" && !event.metaKey && !event.ctrlKey && !event.altKey) {
        if (isTypingTarget(event.target)) return;
        const shortcutDialog = document.getElementById("shortcut-help-dialog");
        if (!shortcutDialog || typeof shortcutDialog.showModal !== "function") return;
        if (openDialog && openDialog !== shortcutDialog) return;
        event.preventDefault();
        if (shortcutDialog.open) {
          shortcutDialog.close();
        } else {
          shortcutDialog.showModal();
        }
        return;
      }

      if (event.key === "/" && !event.metaKey && !event.ctrlKey && !event.altKey) {
        if (openDialog || isTypingTarget(event.target)) return;
        const pageSearch = document.querySelector("#search-query, #directory-query, [data-table-filter]");
        if (pageSearch instanceof HTMLElement) {
          event.preventDefault();
          pageSearch.focus();
          if ("select" in pageSearch) pageSearch.select();
        } else if (cmdDialog && typeof cmdDialog.showModal === "function") {
          event.preventDefault();
          openCommandPalette();
        }
        return;
      }

      if (
        event.key === "Escape" &&
        !openDialog &&
        !isTypingTarget(event.target) &&
        !document.querySelector('.ui-select-trigger[aria-expanded="true"]')
      ) {
        const checkedBoxes = document.querySelectorAll(
          '.bulk-select-form input[name="materials"]:checked, .folder-select-form input[name="folders"]:checked, input[data-pub-select]:checked'
        );
        if (checkedBoxes.length) {
          checkedBoxes.forEach((box) => {
            box.checked = false;
            box.dispatchEvent(new Event("change", { bubbles: true }));
          });
          announce("已清空选择");
        }
      }
    });

    // 5. Upgrade server flash messages to dismissible popover="manual" Toasts
    const serverMessages = document.querySelector("[data-server-messages]");
    if (serverMessages && typeof HTMLElement.prototype.showPopover === "function") {
      const items = Array.from(serverMessages.querySelectorAll("[data-toast-source]"));
      if (items.length) {
        items.forEach((item) => {
          const text = item.querySelector("span")?.textContent?.trim() || item.textContent.trim();
          const level = item.dataset.toastLevel || "info";
          const undoForm = item.querySelector("[data-toast-undo-form]");
          showToast(text, { level, undoForm: undoForm ? undoForm.cloneNode(true) : null });
        });
        serverMessages.hidden = true;
      }
    }

    // 6. Contextual Floating Sticky Bulk Selection Bar (home, directory, recycle bin)
    document.querySelectorAll(".bulk-select-form").forEach((form) => {
      const all = form.querySelector("[data-select-page]");
      const countEls = Array.from(form.querySelectorAll("[data-selection-count]"));
      const stickyBar = form.querySelector("[data-sticky-bar]");
      const clearBtn = form.querySelector("[data-clear-selection]");
      const boxes = Array.from(form.querySelectorAll('[name="materials"]'));
      if (!boxes.length) return;
      const update = () => {
        const count = boxes.filter((box) => box.checked).length;
        if (all) {
          all.checked = count === boxes.length;
          all.indeterminate = count > 0 && count < boxes.length;
        }
        countEls.forEach((el) => {
          el.textContent = `已选 ${count} 项`;
        });
        if (stickyBar) {
          if (count > 0) {
            stickyBar.setAttribute("data-sticky-active", "");
          } else {
            stickyBar.removeAttribute("data-sticky-active");
          }
        }
        boxes[0]?.setCustomValidity(count ? "" : "请先选择至少一份资料。");
      };
      all?.addEventListener("change", () => {
        boxes.forEach((box) => {
          box.checked = all.checked;
        });
        update();
      });
      clearBtn?.addEventListener("click", () => {
        boxes.forEach((box) => {
          box.checked = false;
        });
        update();
      });
      boxes.forEach((box) => box.addEventListener("change", update));
      update();
    });

    // 7. Native modal <dialog> triggers & progressive enhancement (delete + all workspace modals)
    const openDeleteBtn = document.querySelector("[data-open-delete-dialog]");
    const deleteDialog = document.querySelector("#delete-material-dialog");
    const deleteFallback = document.querySelector("[data-delete-fallback]");
    if (openDeleteBtn && deleteDialog && typeof deleteDialog.showModal === "function") {
      deleteFallback?.remove();
      openDeleteBtn.hidden = false;
      bindDialogLightDismiss(deleteDialog);
      deleteDialog.addEventListener("close", () => {
        deleteDialog.returnValue = "";
      });
      if (!("commandForElement" in HTMLButtonElement.prototype)) {
        openDeleteBtn.addEventListener("click", () => deleteDialog.showModal());
      }
    }

    document.querySelectorAll("dialog.modal-dialog, dialog.confirm-dialog").forEach((dialog) => {
      if (dialog === deleteDialog) return;
      bindDialogLightDismiss(dialog);
      dialog.addEventListener("close", () => {
        dialog.returnValue = "";
      });
    });

    document.querySelectorAll("[data-modal-open]").forEach((trigger) => {
      const dialogId = trigger.dataset.modalOpen;
      const dialog = dialogId ? document.getElementById(dialogId) : null;
      if (!dialog || typeof dialog.showModal !== "function") return;
      trigger.hidden = false;
      const fallbackSelector = trigger.dataset.modalReplaces;
      if (fallbackSelector) {
        document.querySelectorAll(fallbackSelector).forEach((el) => {
          el.hidden = true;
        });
      }
      if (!("commandForElement" in HTMLButtonElement.prototype) || !trigger.hasAttribute("commandfor")) {
        trigger.addEventListener("click", (event) => {
          event.preventDefault();
          dialog.showModal();
        });
      }
    });

    document.addEventListener("click", (event) => {
      const closeTrigger = event.target.closest("[data-dialog-close]");
      if (!closeTrigger) return;
      closeTrigger.closest("dialog")?.close();
    });

    // 8. Accessible password visibility toggle (monochrome eye/eye-off SVG)
    document.querySelectorAll("[data-password-toggle]").forEach((button) => {
      const input = document.getElementById(button.dataset.passwordToggle);
      if (!input) return;
      const baseLabel =
        button.dataset.passwordLabel ||
        button.querySelector(".visually-hidden")?.textContent?.trim() ||
        "密码";

      const svgNs = "http://www.w3.org/2000/svg";
      const makeEyeSvg = (hiddenByDefault, pathDs, hasCircle) => {
        const svg = document.createElementNS(svgNs, "svg");
        svg.setAttribute("class", "icon");
        svg.setAttribute("viewBox", "0 0 24 24");
        svg.setAttribute("aria-hidden", "true");
        if (hiddenByDefault) svg.hidden = true;
        pathDs.forEach((d) => {
          const p = document.createElementNS(svgNs, "path");
          p.setAttribute("d", d);
          svg.append(p);
        });
        if (hasCircle) {
          const c = document.createElementNS(svgNs, "circle");
          c.setAttribute("cx", "12");
          c.setAttribute("cy", "12");
          c.setAttribute("r", "3");
          svg.append(c);
        }
        return svg;
      };

      let eyeSvg = button.querySelector("[data-password-eye]");
      let eyeOffSvg = button.querySelector("[data-password-eye-off]");
      let srSpan = button.querySelector(".visually-hidden");
      if (!eyeSvg || !eyeOffSvg) {
        eyeSvg = makeEyeSvg(false, ["M2 12s3.6-6.5 10-6.5S22 12 22 12s-3.6 6.5-10 6.5S2 12 2 12Z"], true);
        eyeSvg.dataset.passwordEye = "1";
        eyeOffSvg = makeEyeSvg(
          true,
          [
            "M3 3l18 18",
            "M10.6 10.6a2 2 0 0 0 2.8 2.8",
            "M9.9 4.2A10.4 10.4 0 0 1 12 4c6.4 0 10 8 10 8a17.6 17.6 0 0 1-3.3 4.5",
            "M6.6 6.6A17.4 17.4 0 0 0 2 12s3.6 8 10 8a10 10 0 0 0 4-.8",
          ],
          false
        );
        eyeOffSvg.dataset.passwordEyeOff = "1";
        srSpan = document.createElement("span");
        srSpan.className = "visually-hidden";
        button.replaceChildren(eyeSvg, eyeOffSvg, srSpan);
      }

      const syncToggleUi = (visible) => {
        const text = visible ? `隐藏${baseLabel}` : `显示${baseLabel}`;
        button.setAttribute("aria-pressed", String(visible));
        button.setAttribute("aria-label", text);
        button.setAttribute("title", text);
        if (srSpan) srSpan.textContent = text;
        if (eyeSvg) eyeSvg.hidden = visible;
        if (eyeOffSvg) eyeOffSvg.hidden = !visible;
      };

      syncToggleUi(input.type !== "password");
      button.hidden = false;
      button.addEventListener("click", () => {
        const nextVisible = input.type === "password";
        input.type = nextVisible ? "text" : "password";
        syncToggleUi(nextVisible);
      });
    });

    // 9. One-click Copy Button (command="--copy" + HTTP LAN execCommand fallback)
    const copyButtons = document.querySelectorAll("[data-copy-target]");
    if (copyButtons.length) {
      copyButtons.forEach((button) => {
        button.hidden = false;
      });
      const timers = new WeakMap();
      let lastMessage = "";

      const legacyCopy = (text) => {
        const previousFocus = document.activeElement;
        const field = Object.assign(document.createElement("textarea"), { value: text });
        field.setAttribute("readonly", "");
        field.className = "clipboard-proxy";
        document.body.append(field);
        field.select();
        try {
          return document.execCommand("copy");
        } finally {
          field.remove();
          previousFocus?.focus({ preventScroll: true });
        }
      };

      const reportCopy = (button, ok) => {
        const statusEl = button.parentElement?.querySelector(".copy-status");
        clearTimeout(timers.get(button));
        button.removeAttribute("data-copied");
        button.removeAttribute("data-failed");
        const okLabel = button.dataset.copySuccess || "已复制到剪贴板";
        let message = ok ? okLabel : "复制失败，请手动全选复制";
        if (message === lastMessage) message += "\u00A0";
        lastMessage = message;
        button.setAttribute(ok ? "data-copied" : "data-failed", "");
        if (statusEl) {
          statusEl.textContent = "";
          requestAnimationFrame(() => {
            statusEl.textContent = message;
          });
        } else {
          showToast(ok ? okLabel : "复制失败，请手动全选复制", { level: ok ? "success" : "warning" });
        }
        timers.set(
          button,
          setTimeout(() => {
            button.removeAttribute("data-copied");
            button.removeAttribute("data-failed");
            if (statusEl) statusEl.textContent = "";
          }, 3000)
        );
      };

      const copyFromTarget = async (button, target) => {
        const text = target.matches("input, textarea") ? target.value : target.textContent.trim();
        if (!text) return;
        try {
          if (navigator.clipboard?.writeText) {
            await navigator.clipboard.writeText(text);
          } else if (!legacyCopy(text)) {
            throw new Error("Copy failed");
          }
          reportCopy(button, true);
        } catch {
          try {
            reportCopy(button, legacyCopy(text));
          } catch {
            reportCopy(button, false);
          }
        }
      };

      if ("CommandEvent" in window) {
        document.addEventListener(
          "command",
          (event) => {
            if (event.command === "--copy" && event.source && event.target) {
              copyFromTarget(event.source, event.target);
            }
          },
          true
        );
      } else {
        document.addEventListener("click", (event) => {
          if (event.defaultPrevented) return;
          const button = event.target.closest('button[command="--copy"]');
          if (!button) return;
          const targetId = button.getAttribute("commandfor") || button.dataset.copyTarget;
          const target = targetId ? document.getElementById(targetId) : null;
          if (target) copyFromTarget(button, target);
        });
      }
    }

    // 10. Citation Format Tabs (BibTeX / GB/T 7714 / APA)
    document.querySelectorAll("[data-citation-box]").forEach((box) => {
      const tabs = Array.from(box.querySelectorAll("[data-cite-tab]"));
      const panels = Array.from(box.querySelectorAll("[data-cite-panel]"));
      const copyBtn = box.querySelector("[data-copy-target]");
      if (!tabs.length || !panels.length) return;
      const activate = (format) => {
        tabs.forEach((tab) => {
          tab.setAttribute("aria-selected", String(tab.dataset.citeTab === format));
        });
        let activePanelId = "";
        panels.forEach((panel) => {
          const active = panel.dataset.citePanel === format;
          panel.hidden = !active;
          if (active) activePanelId = panel.id;
        });
        if (copyBtn && activePanelId) {
          copyBtn.setAttribute("commandfor", activePanelId);
          copyBtn.dataset.copyTarget = activePanelId;
        }
      };
      tabs.forEach((tab, idx) => {
        tab.addEventListener("click", () => activate(tab.dataset.citeTab));
        tab.addEventListener("keydown", (event) => {
          if (event.key !== "ArrowRight" && event.key !== "ArrowLeft") return;
          event.preventDefault();
          const nextIdx = (idx + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
          activate(tabs[nextIdx].dataset.citeTab);
          tabs[nextIdx].focus();
        });
      });
      activate("bibtex");
      box.dataset.citationReady = "1";
    });

    // 10b. Recycle Bin Batch Purge Confirmation Dialog (isolated form, zero inline onclick)
    document.querySelectorAll("[data-open-purge-materials]").forEach((trigger) => {
      const dialog = document.getElementById("purge-selected-materials-dialog");
      const sourceForm = document.getElementById("recycle-materials-form");
      const idsHost = dialog?.querySelector("[data-purge-ids]");
      const countHost = dialog?.querySelector("[data-purge-count]");
      if (!dialog || !sourceForm || !idsHost) return;
      bindDialogLightDismiss(dialog);
      trigger.addEventListener("click", () => {
        const checked = Array.from(sourceForm.querySelectorAll('input[name="materials"]:checked'));
        if (!checked.length) {
          showToast("请先勾选至少 1 份待清理资料。", { level: "warning" });
          return;
        }
        idsHost.replaceChildren();
        checked.forEach((box) => {
          const input = document.createElement("input");
          input.type = "hidden";
          input.name = "materials";
          input.value = box.value;
          idsHost.append(input);
        });
        if (countHost) countHost.textContent = String(checked.length);
        if (typeof dialog.showModal === "function") dialog.showModal();
      });
    });

    // 11. Client-side Table Search/Filter (/manage/* & /system/)
    document.querySelectorAll("[data-table-filter]").forEach((input) => {
      const tableId = input.dataset.tableFilter;
      const table = tableId ? document.getElementById(tableId) : null;
      const countEl = document.querySelector(`[data-table-count="${tableId}"]`);
      if (!table) return;
      const serverQuery = (input.dataset.serverQuery || "").trim();
      const totalCountRaw = Number.parseInt(countEl?.dataset.totalCount || "", 10);
      const hasServerTotal = Number.isFinite(totalCountRaw) && totalCountRaw >= 0;
      const initialCountText = countEl ? countEl.textContent.trim() : "";
      const rows = Array.from(table.querySelectorAll("tbody tr")).filter((row) => !row.dataset.emptyRow);
      let emptyRow = table.querySelector("tbody tr[data-filter-empty]");
      if (!emptyRow && rows.length) {
        const colSpan = table.querySelectorAll("thead th").length || 1;
        emptyRow = document.createElement("tr");
        emptyRow.dataset.filterEmpty = "1";
        emptyRow.hidden = true;
        const td = document.createElement("td");
        td.colSpan = colSpan;
        td.className = "muted";
        td.textContent = "没有匹配当前筛选条件的记录。";
        emptyRow.append(td);
        table.querySelector("tbody")?.append(emptyRow);
      }
      const applyFilter = () => {
        const qRaw = input.value.trim();
        const q = qRaw.toLocaleLowerCase();
        if (serverQuery && qRaw === serverQuery) {
          rows.forEach((row) => {
            row.hidden = false;
          });
          if (emptyRow) emptyRow.hidden = true;
          if (countEl && initialCountText) {
            countEl.textContent = initialCountText;
          }
          return;
        }
        let shown = 0;
        rows.forEach((row) => {
          const match = !q || (row.textContent || "").toLocaleLowerCase().includes(q);
          row.hidden = !match;
          if (match) shown += 1;
        });
        if (emptyRow) emptyRow.hidden = shown > 0 || !rows.length;
        if (countEl) {
          if (!q && hasServerTotal) {
            countEl.textContent = initialCountText || `共 ${totalCountRaw} 项`;
          } else if (q && hasServerTotal && totalCountRaw > rows.length) {
            countEl.textContent = `本页匹配 ${shown} / ${rows.length} 项（共 ${totalCountRaw} 项，回车可全库搜索）`;
          } else {
            countEl.textContent = q ? `匹配 ${shown} / ${rows.length} 项` : `共 ${rows.length} 项`;
          }
        }
      };
      input.addEventListener("input", applyFilter);
      applyFilter();
    });

    // 12. Inline Preview Workspace Controls (tabs / zoom / fit-width / fullscreen) & Split Resizer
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
        const activateMode = (mode, { focusTab = false } = {}) => {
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
        };

        modeTabs.forEach((tab, idx) => {
          tab.addEventListener("click", () => activateMode(tab.dataset.previewMode));
          tab.addEventListener("keydown", (event) => {
            if (event.isComposing || event.keyCode === 229) return;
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
          setDynamicRule("preview-img-zoom", `[data-preview-img] { transform: scale(${scale}); }`);
          stage?.classList.remove("is-fit-width");
        } else if (frame) {
          const baseVh = 72;
          setDynamicRule("preview-frame-zoom", `[data-preview-workspace] iframe { block-size: ${Math.round(baseVh * scale)}dvh; }`);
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
          setDynamicRule("preview-img-zoom", "");
          stage?.classList.toggle("is-fit-width");
        } else if (frame) {
          setDynamicRule("preview-frame-zoom", "");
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

    const DETAIL_SPLIT_KEY = "teaminfo:detail-inspector-width";
    const DEFAULT_INSPECTOR_PX = 344;
    const MIN_INSPECTOR_PX = 280;
    const MAX_INSPECTOR_PX = 520;
    const detailResizer = document.querySelector("[data-detail-resizer]");
    const detailWorkspace = detailResizer?.closest(".detail-workspace");
    if (detailResizer && detailWorkspace) {
      const desktopMq = window.matchMedia("(min-width: 64rem)");

      const getMaxWidth = () => {
        const half = Math.floor(detailWorkspace.clientWidth * 0.48);
        return Math.max(MIN_INSPECTOR_PX, Math.min(MAX_INSPECTOR_PX, half || MAX_INSPECTOR_PX));
      };

      const clampWidth = (px) => Math.max(MIN_INSPECTOR_PX, Math.min(getMaxWidth(), Math.round(px)));

      const applyInspectorWidth = (px, { persist = false } = {}) => {
        const maxW = getMaxWidth();
        const clamped = clampWidth(px);
        setDynamicRule("detail-inspector-w", `.detail-workspace { --inspector-w: ${clamped}px; }`);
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
        setDynamicRule("detail-inspector-w", "");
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
      window.addEventListener("resize", syncDesktopSplit);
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
        const rect = detailWorkspace.getBoundingClientRect();
        applyInspectorWidth(rect.right - event.clientX, { persist: false });
      });

      const finishDrag = () => {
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
        if (event.isComposing || event.keyCode === 229 || !desktopMq.matches) return;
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

    // 13. Material Star Toggle Progressive Enhancement ([data-star-form])
    document.querySelectorAll("[data-star-form]").forEach((form) => {
      const btn = form.querySelector("[data-star-toggle]");
      const labelEl = form.querySelector("[data-star-label]");
      const countEl = form.querySelector("[data-star-count]");
      if (!btn) return;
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
          const response = await fetch(form.action, {
            method: "POST",
            headers: {
              "Accept": "application/json",
              "X-Requested-With": "XMLHttpRequest",
            },
            body: new FormData(form),
          });
          if (!response.ok) throw new Error("star toggle failed");
          const data = await response.json();
          const starred = Boolean(data.starred);
          const syncButton = (targetBtn) => {
            targetBtn.setAttribute("aria-pressed", String(starred));
            targetBtn.classList.toggle("is-starred", starred);
            if (targetBtn.dataset.starTitle) {
              const labelText = starred ? "取消星标" : "加入星标";
              targetBtn.setAttribute("aria-label", `${labelText}：${targetBtn.dataset.starTitle}`);
              targetBtn.setAttribute("title", labelText);
            }
          };
          syncButton(btn);
          document.querySelectorAll("[data-star-form]").forEach((otherForm) => {
            if (otherForm !== form && otherForm.action === form.action) {
              const otherBtn = otherForm.querySelector("[data-star-toggle]");
              if (otherBtn) syncButton(otherBtn);
            }
          });
          if (labelEl) labelEl.textContent = starred ? "已星标" : "星标";
          if (countEl && typeof data.count === "number") countEl.textContent = String(data.count);
          const msg = starred ? "已加入我的星标" : "已取消星标";
          announce(msg);
          showToast(msg, { level: "success" });
        } catch {
          form.submit();
        } finally {
          busy = false;
          btn.removeAttribute("aria-busy");
        }
      });
    });

    // 13b. Non-nested-form Quick Star Toggle ([data-star-url], e.g. home cards inside bulk-select-form)
    const getCsrfToken = () => {
      const input = document.querySelector('input[name="csrfmiddlewaretoken"]');
      if (input instanceof HTMLInputElement && input.value) return input.value;
      const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
      return match ? decodeURIComponent(match[1]) : "";
    };

    document.addEventListener("click", async (event) => {
      const btn = event.target.closest("[data-star-url]");
      if (!btn) return;
      const starUrl = btn.dataset.starUrl;
      if (!starUrl || btn.dataset.starBusy === "1") return;
      event.preventDefault();
      btn.dataset.starBusy = "1";
      btn.setAttribute("aria-busy", "true");
      try {
        const csrf = getCsrfToken();
        const response = await fetch(starUrl, {
          method: "POST",
          headers: {
            "Accept": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            ...(csrf ? { "X-CSRFToken": csrf } : {}),
          },
          credentials: "same-origin",
        });
        if (!response.ok) throw new Error("star toggle failed");
        const data = await response.json();
        const starred = Boolean(data.starred);
        btn.setAttribute("aria-pressed", String(starred));
        btn.classList.toggle("is-starred", starred);
        const labelText = starred ? "取消星标" : "加入星标";
        const itemTitle = btn.dataset.starTitle ? `：${btn.dataset.starTitle}` : "";
        btn.setAttribute("aria-label", `${labelText}${itemTitle}`);
        btn.setAttribute("title", labelText);
        const labelEl = btn.querySelector("[data-star-label]");
        if (labelEl) labelEl.textContent = starred ? "已星标" : "星标";
        const countEl = btn.querySelector("[data-star-count]");
        if (countEl && typeof data.count === "number") countEl.textContent = String(data.count);
        const msg = starred ? "已加入我的星标" : "已取消星标";
        announce(msg);
        showToast(msg, { level: "success" });
      } catch {
        showToast("星标操作失败，请稍后重试", { level: "error" });
      } finally {
        delete btn.dataset.starBusy;
        btn.removeAttribute("aria-busy");
      }
    });

    // 14. Publications Multi-Select Bulk Citation Copy ([data-pub-bulk-bar])
    const pubBulkBar = document.querySelector("[data-pub-bulk-bar]");
    if (pubBulkBar) {
      const selectAll = document.querySelector("[data-pub-select-all]");
      const countEl = pubBulkBar.querySelector("[data-pub-selected-count]");
      const clearBtn = pubBulkBar.querySelector("[data-pub-clear-selection]");
      const copyStatus = document.querySelector("[data-pub-copy-status]");
      const bulkCopyBtns = Array.from(pubBulkBar.querySelectorAll("[data-pub-bulk-copy]"));
      const boxes = Array.from(document.querySelectorAll("[data-pub-select]"));

      const legacyPubCopy = (text) => {
        const previousFocus = document.activeElement;
        const field = Object.assign(document.createElement("textarea"), { value: text });
        field.setAttribute("readonly", "");
        field.className = "clipboard-proxy";
        document.body.append(field);
        field.select();
        try {
          return document.execCommand("copy");
        } finally {
          field.remove();
          previousFocus?.focus({ preventScroll: true });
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
          let copied = false;
          try {
            if (navigator.clipboard?.writeText) {
              await navigator.clipboard.writeText(joined);
              copied = true;
            } else {
              copied = legacyPubCopy(joined);
            }
          } catch {
            try {
              copied = legacyPubCopy(joined);
            } catch {
              copied = false;
            }
          }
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
    }

    // 15. Related Materials Autocomplete Search ([data-relation-add-form])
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
              "Accept": "application/json",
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
            option.textContent = item.extension
              ? `${item.title} (${item.extension.toUpperCase()})`
              : item.title;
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
          option.textContent = item.extension
            ? `${item.title} (${item.extension.toUpperCase()})`
            : item.title;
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
              "Accept": "application/json",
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
        if (event.isComposing || event.keyCode === 229) return;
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

    // 16. Lightweight Invoker Commands Click Fallback & Non-Anchor Popover Positioning Fallback
    const supportsAnchorPos =
      typeof CSS !== "undefined" &&
      typeof CSS.supports === "function" &&
      CSS.supports("position-anchor: --a") &&
      CSS.supports("position-area: block-end");

    const positionAnchoredPopoverFallback = (popover, trigger) => {
      if (!popover || !trigger || supportsAnchorPos) return;
      const tr = trigger.getBoundingClientRect();
      const popRect = popover.getBoundingClientRect();
      const popW = Math.max(popRect.width || 184, 184);
      const popH = Math.max(popRect.height || 112, 80);
      const gap = 4;
      const spaceBelow = window.innerHeight - tr.bottom - 8;
      const spaceAbove = tr.top - 8;
      const flipBlock = spaceBelow < popH && spaceAbove > spaceBelow;
      const top = flipBlock
        ? Math.max(8, tr.top - popH - gap)
        : Math.min(window.innerHeight - popH - 8, tr.bottom + gap);
      const preferredLeft = tr.right - popW;
      const left = Math.max(8, Math.min(preferredLeft, window.innerWidth - popW - 8));
      popover.classList.add("is-fallback-positioned");
      setDynamicRule(
        `anchored-popover:${popover.id}`,
        `#${popover.id}.is-fallback-positioned { position: fixed; position-anchor: auto; position-area: none; inset: auto; margin: 0; top: ${Math.round(top)}px; left: ${Math.round(left)}px; }`
      );
    };

    document.querySelectorAll("[data-anchored-popover][popover]").forEach((popover) => {
      if (!popover.id || supportsAnchorPos) return;
      let syncListener = null;
      const trigger = document.querySelector(`[data-popover-trigger="${popover.id}"], [commandfor="${popover.id}"]`);
      if (!trigger) return;
      popover.addEventListener("toggle", (event) => {
        if (event.newState === "open") {
          positionAnchoredPopoverFallback(popover, trigger);
          requestAnimationFrame(() => {
            if (popover.matches(":popover-open")) {
              positionAnchoredPopoverFallback(popover, trigger);
            }
          });
          syncListener = () => {
            if (popover.matches(":popover-open")) {
              positionAnchoredPopoverFallback(popover, trigger);
            }
          };
          window.addEventListener("resize", syncListener, { passive: true });
          window.addEventListener("scroll", syncListener, { passive: true, capture: true });
        } else {
          if (syncListener) {
            window.removeEventListener("resize", syncListener);
            window.removeEventListener("scroll", syncListener, { capture: true });
            syncListener = null;
          }
          popover.classList.remove("is-fallback-positioned");
          setDynamicRule(`anchored-popover:${popover.id}`, "");
        }
      });
    });

    if (!("commandForElement" in HTMLButtonElement.prototype)) {
      document.addEventListener("click", (event) => {
        const btn = event.target.closest("button[command][commandfor]");
        if (!btn) return;
        const cmd = btn.getAttribute("command");
        const targetId = btn.getAttribute("commandfor");
        const target = targetId ? document.getElementById(targetId) : null;
        if (!target) return;
        if (cmd === "toggle-popover" && typeof target.togglePopover === "function") {
          event.preventDefault();
          target.togglePopover();
        } else if (cmd === "show-popover" && typeof target.showPopover === "function") {
          event.preventDefault();
          target.showPopover();
        } else if (cmd === "hide-popover" && typeof target.hidePopover === "function") {
          event.preventDefault();
          target.hidePopover();
        } else if (cmd === "show-modal" && typeof target.showModal === "function") {
          event.preventDefault();
          target.showModal();
        } else if (cmd === "close" && typeof target.close === "function") {
          event.preventDefault();
          target.close();
        }
      });
    }

    // 17. Reusable Confirmation Dialog (<dialog id="confirm-action-dialog"> + No-JS <details> fallback)
    const confirmDialog = document.getElementById("confirm-action-dialog");
    if (confirmDialog && typeof confirmDialog.showModal === "function") {
      bindDialogLightDismiss(confirmDialog);
      const titleEl = confirmDialog.querySelector("#confirm-action-title");
      const msgEl = confirmDialog.querySelector("[data-confirm-message]");
      const proceedBtn = confirmDialog.querySelector("[data-confirm-proceed]");
      let pendingForm = null;
      let lastConfirmTrigger = null;

      confirmDialog.addEventListener("close", () => {
        confirmDialog.returnValue = "";
        pendingForm = null;
        if (lastConfirmTrigger && document.activeElement === document.body) {
          lastConfirmTrigger.focus({ preventScroll: true });
        }
        lastConfirmTrigger = null;
      });

      proceedBtn?.addEventListener("click", () => {
        const target = pendingForm;
        pendingForm = null;
        lastConfirmTrigger = null;
        confirmDialog.close("confirm");
        if (target) target.submit();
      });

      document.querySelectorAll("[data-confirm-trigger]").forEach((trigger) => {
        const wrap = trigger.closest("[data-confirm-wrap]") || trigger.parentElement;
        const fallback = wrap?.querySelector("[data-confirm-fallback]");
        const form = wrap?.querySelector("[data-confirm-form]");
        if (!form) return;
        if (fallback) fallback.hidden = true;
        trigger.hidden = false;
        trigger.addEventListener("click", () => {
          pendingForm = form;
          lastConfirmTrigger = trigger;
          if (titleEl) titleEl.textContent = form.dataset.confirmTitle || "确认执行此操作？";
          if (msgEl) {
            msgEl.textContent =
              form.dataset.confirmBody ||
              form.dataset.confirmMessage ||
              "此操作生效后无法自动撤销，请确认后再继续。";
          }
          if (proceedBtn) {
            proceedBtn.textContent = form.dataset.confirmSubmit || form.dataset.confirmLabel || "确认执行";
          }
          confirmDialog.showModal();
        });
      });
    }

    // 18. Reusable Inline Quick Preview Modal (<dialog id="quick-preview-dialog"> with Prev/Next)
    const qpDialog = document.getElementById("quick-preview-dialog");
    if (qpDialog && typeof qpDialog.showModal === "function") {
      bindDialogLightDismiss(qpDialog);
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
              "Accept": "application/json",
              "X-Requested-With": "XMLHttpRequest",
            },
            credentials: "same-origin",
            signal: qpAbort.signal,
          });
          const data = await resp.json().catch(() => null);
          if (reqId !== qpReqSeq || !qpDialog.open) return;
          if (!resp.ok || !data || !data.ok) {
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
          }
          announce(`正在预览：${data.title || titleHint}`);
        } catch (err) {
          if (reqId === qpReqSeq && qpDialog.open && err?.name !== "AbortError") {
            renderQpError("网络连接中断或预览请求超时。", previewHref);
            if (qpSub) qpSub.textContent = "";
          }
        }
      };

      qpPrev?.addEventListener("click", () => loadQuickPreview(qpIdx - 1));
      qpNext?.addEventListener("click", () => loadQuickPreview(qpIdx + 1));

      qpDialog.addEventListener("keydown", (event) => {
        if (event.isComposing || event.keyCode === 229 || isTypingTarget(event.target)) return;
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
          trigger.closest("[data-quick-preview-scope], .material-list, .directory-files, .pub-list, .workflow-material-list") ||
          document.querySelector("main") ||
          document;
        qpList = Array.from(scope.querySelectorAll("a[data-quick-preview]")).filter((el) => !el.hidden);
        const idx = Math.max(0, qpList.indexOf(trigger));
        qpIdx = idx;
        qpLastTrigger = document.activeElement instanceof HTMLElement && document.activeElement !== document.body
          ? document.activeElement
          : trigger;
        syncQpNav();
        if (!qpDialog.open) qpDialog.showModal();
        qpBody?.focus({ preventScroll: true });
        loadQuickPreview(idx);
      });
    }

    // 19. Underline Workspace Tabs with hidden="until-found" (Safari-safe fallback) & beforematch sync
    const supportsUntilFound = "onbeforematch" in HTMLElement.prototype;
    if (supportsUntilFound) {
      document.documentElement.classList.add("has-until-found");
    }
    document.querySelectorAll("[data-workspace-tabs]").forEach((container) => {
      const tablist = container.querySelector('[role="tablist"]');
      const tabs = Array.from(container.querySelectorAll(':scope > .workspace-tablist [role="tab"]'));
      const panels = Array.from(container.querySelectorAll(':scope > [role="tabpanel"]'));
      if (!tablist || !tabs.length || !panels.length) return;

      const panelMap = new Map(panels.map((p) => [p.dataset.tabPanel, p]));

      const activate = (key, { focusTab = false, scrollTab = true } = {}) => {
        if (!panelMap.has(key)) return;
        tabs.forEach((tab) => {
          const active = tab.dataset.tabTarget === key;
          tab.setAttribute("aria-selected", String(active));
          tab.tabIndex = active ? 0 : -1;
          if (active && scrollTab) {
            try {
              tab.scrollIntoView({ block: "nearest", inline: "nearest", container: "nearest" });
            } catch {
              try {
                tab.scrollIntoView({ block: "nearest", inline: "nearest" });
              } catch {}
            }
          }
          if (active && focusTab) tab.focus();
        });
        panels.forEach((panel) => {
          const active = panel.dataset.tabPanel === key;
          if (active) {
            panel.removeAttribute("hidden");
          } else if (supportsUntilFound) {
            panel.setAttribute("hidden", "until-found");
          } else {
            panel.hidden = true;
          }
        });
      };

      tabs.forEach((tab, idx) => {
        tab.addEventListener("click", () => activate(tab.dataset.tabTarget));
        tab.addEventListener("keydown", (event) => {
          if (event.isComposing || event.keyCode === 229) return;
          let nextIdx = -1;
          if (event.key === "ArrowRight") nextIdx = (idx + 1) % tabs.length;
          else if (event.key === "ArrowLeft") nextIdx = (idx - 1 + tabs.length) % tabs.length;
          else if (event.key === "Home") nextIdx = 0;
          else if (event.key === "End") nextIdx = tabs.length - 1;
          if (nextIdx >= 0) {
            event.preventDefault();
            activate(tabs[nextIdx].dataset.tabTarget, { focusTab: true });
          }
        });
      });

      container.addEventListener("beforematch", (event) => {
        const matchedPanel = event.target instanceof Element ? event.target.closest('[role="tabpanel"]') : null;
        if (matchedPanel && matchedPanel.parentElement === container && matchedPanel.dataset.tabPanel) {
          activate(matchedPanel.dataset.tabPanel, { focusTab: false });
        }
      });

      const resolveInitialKey = () => {
        const hashId = (window.location.hash || "").replace(/^#/, "");
        if (hashId) {
          const targetEl = document.getElementById(hashId);
          const ownerPanel = targetEl?.closest('[role="tabpanel"]');
          if (ownerPanel && ownerPanel.parentElement === container && ownerPanel.dataset.tabPanel) {
            return ownerPanel.dataset.tabPanel;
          }
        }
        const preferred = container.dataset.initialTab;
        if (preferred && panelMap.has(preferred)) return preferred;
        return tabs[0].dataset.tabTarget;
      };

      activate(resolveInitialKey(), { scrollTab: false });
      window.addEventListener("hashchange", () => {
        const hashId = (window.location.hash || "").replace(/^#/, "");
        if (!hashId) return;
        const targetEl = document.getElementById(hashId);
        const ownerPanel = targetEl?.closest('[role="tabpanel"]');
        if (ownerPanel && ownerPanel.parentElement === container && ownerPanel.dataset.tabPanel) {
          activate(ownerPanel.dataset.tabPanel, { focusTab: false });
        }
      });
    });

    // 19b. Detail Section Nav Active Indicator ([data-detail-section-nav])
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

    // 20. Home Material List Keyboard Navigation (j/k/Enter/p/s — IME & focus protected)
    const kbdList = document.querySelector("[data-kbd-list]");
    if (kbdList) {
      let kbdIdx = -1;
      const getCards = () => Array.from(kbdList.querySelectorAll(".material-card:not([hidden])"));

      const setKbdActive = (nextIdx) => {
        const cards = getCards();
        if (!cards.length) return;
        cards.forEach((card) => card.classList.remove("is-kbd-active"));
        kbdIdx = Math.max(0, Math.min(cards.length - 1, nextIdx));
        const active = cards[kbdIdx];
        active.classList.add("is-kbd-active");
        active.scrollIntoView({ block: "nearest" });
        const titleLink = active.querySelector(".material-title");
        if (titleLink instanceof HTMLElement) {
          titleLink.focus({ preventScroll: true });
        }
      };

      document.addEventListener("keydown", (event) => {
        if (event.isComposing || event.keyCode === 229) return;
        if (event.metaKey || event.ctrlKey || event.altKey) return;
        if (document.querySelector("dialog[open]")) return;
        if (document.querySelector('.ui-select-trigger[aria-expanded="true"]')) return;
        try {
          if (document.querySelector("[popover]:popover-open:not(#toast-region)")) return;
        } catch {}
        if (isTypingTarget(event.target)) return;

        const key = event.key;
        if (key === "j") {
          event.preventDefault();
          setKbdActive(kbdIdx < 0 ? 0 : kbdIdx + 1);
        } else if (key === "k") {
          event.preventDefault();
          setKbdActive(kbdIdx < 0 ? 0 : kbdIdx - 1);
        } else if (kbdIdx >= 0) {
          const cards = getCards();
          const current = cards[kbdIdx];
          if (!current) return;
          if (key === "Enter" && !(event.target instanceof Element && event.target.closest("a, button, summary"))) {
            const titleLink = current.querySelector(".material-title");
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
            const starBtn = current.querySelector("[data-star-url]");
            if (starBtn instanceof HTMLButtonElement) {
              event.preventDefault();
              starBtn.click();
            }
          } else if (key === "Escape") {
            cards.forEach((card) => card.classList.remove("is-kbd-active"));
            kbdIdx = -1;
          }
        }
      });
    }
  });
})();
