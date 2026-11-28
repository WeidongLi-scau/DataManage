(() => {
  const THEME_KEY = "teaminfo:theme";
  const SIDEBAR_KEY = "teaminfo:sidebar";

  const isTypingTarget = (el) => {
    if (!(el instanceof HTMLElement)) return false;
    if (el.isContentEditable) return true;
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
    let backdropDown = false;
    dialog.addEventListener("pointerdown", (event) => {
      backdropDown = event.target === dialog;
    });
    dialog.addEventListener("pointerup", (event) => {
      if (backdropDown && event.target === dialog) {
        dialog.close();
      }
      backdropDown = false;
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
    closeBtn.innerHTML =
      '<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M18 6 6 18M6 6l12 12"/></svg>';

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

      if (event.key === "Escape" && !openDialog && !isTypingTarget(event.target)) {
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

    // 8. Accessible password visibility toggle
    document.querySelectorAll("[data-password-toggle]").forEach((button) => {
      const input = document.getElementById(button.dataset.passwordToggle);
      if (!input) return;
      button.hidden = false;
      button.addEventListener("click", () => {
        const nextVisible = input.type === "password";
        input.type = nextVisible ? "text" : "password";
        button.setAttribute("aria-pressed", String(nextVisible));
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
        field.style.cssText = "position:fixed;inset-block-start:0;opacity:0";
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
        const q = input.value.trim().toLocaleLowerCase();
        let shown = 0;
        rows.forEach((row) => {
          const match = !q || (row.textContent || "").toLocaleLowerCase().includes(q);
          row.hidden = !match;
          if (match) shown += 1;
        });
        if (emptyRow) emptyRow.hidden = shown > 0 || !rows.length;
        if (countEl) {
          countEl.textContent = q ? `匹配 ${shown} / ${rows.length} 项` : `共 ${rows.length} 项`;
        }
      };
      input.addEventListener("input", applyFilter);
      applyFilter();
    });

    // 12. Inline Preview Workspace Controls (zoom / fit-width / fullscreen)
    document.querySelectorAll("[data-preview-workspace]").forEach((workspace) => {
      const stage = workspace.querySelector("[data-preview-stage]");
      const img = workspace.querySelector("[data-preview-img]");
      const frame = workspace.querySelector("iframe");
      const zoomLabel = workspace.querySelector("[data-preview-zoom-label]");
      let scale = 1;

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
  });
})();
