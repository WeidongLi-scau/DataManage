(() => {
  const THEME_KEY = "teaminfo:theme";
  const SIDEBAR_KEY = "teaminfo:sidebar";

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
    let openCommandPalette = () => {};

    if (cmdDialog && cmdInput && cmdList) {
      bindDialogLightDismiss(cmdDialog);
      const staticItems = Array.from(cmdList.querySelectorAll(".cmd-item"));
      const groupTitles = Array.from(cmdList.querySelectorAll(".cmd-group-title"));
      let dynamicSearchItem = null;
      let activeIndex = 0;

      const visibleItems = () => Array.from(cmdList.querySelectorAll(".cmd-item:not([hidden])"));

      const syncActive = (index) => {
        const items = visibleItems();
        if (!items.length) return;
        activeIndex = ((index % items.length) + items.length) % items.length;
        items.forEach((item, idx) => {
          item.setAttribute("aria-selected", String(idx === activeIndex));
        });
        items[activeIndex]?.scrollIntoView({ block: "nearest" });
      };

      openCommandPalette = () => {
        if (typeof cmdDialog.showModal !== "function") return;
        cmdDialog.showModal();
        syncActive(0);
        cmdInput.focus();
        cmdInput.select();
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
          dynamicSearchItem.className = "cmd-item";
          dynamicSearchItem.setAttribute("role", "option");
          dynamicSearchItem.href = `/?q=${encodeURIComponent(q)}`;
          const main = document.createElement("span");
          main.className = "cmd-item-main";
          main.textContent = `在资料库中搜索 “${q}”`;
          const hint = document.createElement("small");
          hint.textContent = "Enter";
          dynamicSearchItem.append(main, hint);
          cmdList.append(dynamicSearchItem);
          matched += 1;
        }
        if (matched > 0) syncActive(0);
      };

      cmdInput.addEventListener("input", filterPalette);
      cmdDialog.addEventListener("close", () => {
        cmdDialog.returnValue = "";
        cmdInput.value = "";
        filterPalette();
      });

      cmdInput.addEventListener("keydown", (event) => {
        if (event.isComposing || event.keyCode === 229) return;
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
          '.bulk-select-form input[name="materials"]:checked, .folder-select-form input[name="folders"]:checked'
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
          img.style.transform = `scale(${scale})`;
          stage?.classList.remove("is-fit-width");
        } else if (frame) {
          const baseVh = 72;
          frame.style.blockSize = `${Math.round(baseVh * scale)}dvh`;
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
          img.style.transform = "";
          stage?.classList.toggle("is-fit-width");
        } else if (frame) {
          frame.style.blockSize = "";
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
        detailWorkspace.style.setProperty("--inspector-w", `${clamped}px`);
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
        detailWorkspace.style.removeProperty("--inspector-w");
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
      const selectAll = pubBulkBar.querySelector("[data-pub-select-all]");
      const countEl = pubBulkBar.querySelector("[data-pub-selected-count]");
      const clearBtn = pubBulkBar.querySelector("[data-pub-clear-selection]");
      const copyStatus = pubBulkBar.querySelector("[data-pub-copy-status]");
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
  });
})();
