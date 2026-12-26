(() => {
  const THEME_KEY = "teaminfo:theme";
  const SIDEBAR_KEY = "teaminfo:sidebar";

  // CSP-safe incremental CSSOM stylesheet (zero element .style.* / .cssText writes)
  let dynamicSheet = null;
  const dynamicCssRules = new Map();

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

  const deleteCssRule = (key) => {
    const existing = dynamicCssRules.get(key);
    if (!existing) return false;
    const sheet = ensureDynamicSheet();
    if (sheet) {
      try {
        const idx = Array.prototype.indexOf.call(sheet.cssRules, existing);
        if (idx !== -1) {
          sheet.deleteRule(idx);
        }
      } catch {}
    }
    dynamicCssRules.delete(key);
    return true;
  };

  const setCssRule = (key, selector, declarations) => {
    if (!selector || !declarations) {
      return deleteCssRule(key);
    }
    const sheet = ensureDynamicSheet();
    if (!sheet) return false;
    deleteCssRule(key);
    try {
      const idx = sheet.insertRule(`${selector} { ${declarations} }`, sheet.cssRules.length);
      dynamicCssRules.set(key, sheet.cssRules[idx]);
      return true;
    } catch {
      return false;
    }
  };

  const getCsrfToken = () => {
    const meta = document.querySelector('meta[name="csrf-token"]');
    const metaToken = meta?.getAttribute("content");
    if (metaToken) return metaToken;
    const input = document.querySelector('input[name="csrfmiddlewaretoken"]');
    return input instanceof HTMLInputElement && input.value ? input.value : "";
  };

  const escapeHtml = (value) =>
    String(value ?? "").replace(/[&<>"']/g, (ch) => {
      if (ch === "&") return "&amp;";
      if (ch === "<") return "&lt;";
      if (ch === ">") return "&gt;";
      if (ch === '"') return "&quot;";
      return "&#39;";
    });

  const debounce = (fn, delayMs = 200) => {
    let timerId = null;
    const debounced = (...args) => {
      if (timerId !== null) clearTimeout(timerId);
      timerId = setTimeout(() => {
        timerId = null;
        fn(...args);
      }, delayMs);
    };
    debounced.cancel = () => {
      if (timerId !== null) {
        clearTimeout(timerId);
        timerId = null;
      }
    };
    return debounced;
  };

  const formatBytes = (bytes) => {
    const num = Number(bytes) || 0;
    if (num < 1024) return `${num} B`;
    if (num < 1048576) return `${(num / 1024).toFixed(1)} KB`;
    if (num < 1073741824) return `${(num / 1048576).toFixed(1)} MB`;
    return `${(num / 1073741824).toFixed(2)} GB`;
  };

  const isImeEvent = (event) => Boolean(event?.isComposing || event?.keyCode === 229);

  const isTypingTarget = (el) => {
    if (!(el instanceof Element)) return false;
    if (el.closest("dialog:not([open])")) return false;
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
  const bindLightDismiss = (dialog) => {
    if (!dialog || dialog.dataset?.lightDismissReady === "1") return;
    if (dialog.dataset) dialog.dataset.lightDismissReady = "1";
    if (typeof HTMLDialogElement !== "undefined" && "closedBy" in HTMLDialogElement.prototype) return;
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

  const promoteToastRegion = (region) => {
    if (!region || typeof region.showPopover !== "function") return;
    try {
      if (region.matches(":popover-open")) {
        region.hidePopover();
      }
      region.showPopover();
    } catch {}
  };

  // --- Toast Notification API (popover="manual" on #toast-region container) ---
  const showToast = (
    message,
    { level = "info", undoForm = null, actionLabel = "", onUndo = null, undoUrl = "", durationMs = null } = {}
  ) => {
    const region = document.getElementById("toast-region");
    if (!region || !message) return null;

    const toast = document.createElement("div");
    toast.className = `toast is-${level}`;

    const body = document.createElement("div");
    body.className = "toast-body";
    const text = document.createElement("span");
    text.textContent = message;
    body.append(text);

    const hasAction = Boolean(undoForm || onUndo || undoUrl);
    if (undoForm) {
      const actions = document.createElement("div");
      actions.className = "toast-actions";
      actions.append(undoForm);
      body.append(actions);
    } else if (onUndo || undoUrl) {
      const actions = document.createElement("div");
      actions.className = "toast-actions";
      const undoBtn = document.createElement("button");
      undoBtn.type = "button";
      undoBtn.className = "button sm secondary";
      undoBtn.textContent = actionLabel || "撤销";
      undoBtn.addEventListener("click", async () => {
        undoBtn.disabled = true;
        try {
          if (typeof onUndo === "function") {
            await onUndo();
          } else if (undoUrl) {
            const csrf = getCsrfToken();
            const resp = await fetch(undoUrl, {
              method: "POST",
              headers: {
                Accept: "application/json",
                "X-Requested-With": "XMLHttpRequest",
                ...(csrf ? { "X-CSRFToken": csrf } : {}),
              },
              credentials: "same-origin",
            });
            if (!resp.ok) throw new Error("undo failed");
          }
          dismiss();
        } catch {
          undoBtn.disabled = false;
          showToast("撤销操作失败，请刷新页面后重试", { level: "error" });
        }
      });
      actions.append(undoBtn);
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

    promoteToastRegion(region);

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

    const timeout = durationMs ?? (level === "error" || hasAction ? 10000 : 5500);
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

    announce(hasAction ? `${message}，提供撤销操作` : message);
    return toast;
  };

  // --- Unified Clipboard Helper (Clipboard API + HTTP LAN .clipboard-proxy fallback) ---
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

  const copyText = async (text, { trigger = null, successMessage = "已复制到剪贴板", silent = false } = {}) => {
    if (!text) return false;
    let ok = false;
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
        ok = true;
      } else {
        ok = legacyCopy(text);
      }
    } catch {
      try {
        ok = legacyCopy(text);
      } catch {
        ok = false;
      }
    }
    if (!silent) {
      const msg = ok ? successMessage : "复制失败，请手动全选复制";
      if (ok && msg) announce(msg);
      if (!trigger?.parentElement?.querySelector(".copy-status") && msg) {
        showToast(msg, { level: ok ? "success" : "warning" });
      }
    }
    return ok;
  };

  let invalidateQuickSearchCacheImpl = () => {};
  const invalidateQuickSearchCache = () => {
    invalidateQuickSearchCacheImpl();
  };

  // --- Processing Status Polling ([data-processing-poll-url], pauses when document.hidden) ---
  const initStatusPolling = (root = document) => {
    if (!(root instanceof Document || root instanceof Element)) return;
    const banners = [];
    if (root instanceof Element && root.matches("[data-processing-poll-url]")) banners.push(root);
    root.querySelectorAll("[data-processing-poll-url]").forEach((el) => banners.push(el));

    banners.forEach((banner) => {
      if (banner.dataset.pollReady === "1") return;
      const pollUrl = (banner.dataset.processingPollUrl || "").trim();
      if (!pollUrl) return;
      banner.dataset.pollReady = "1";
      const mode = banner.dataset.pollMode === "batch" ? "batch" : "material";

      let timerId = null;
      let abortCtrl = null;
      let attempts = 0;
      let stopped = false;
      let paused = document.hidden;
      let lastFetchAt = 0;
      let currentDelay = 4000;
      const MAX_ATTEMPTS = 60;

      const clearTimer = () => {
        if (timerId !== null) {
          clearTimeout(timerId);
          timerId = null;
        }
      };

      const stopPolling = () => {
        stopped = true;
        clearTimer();
        abortCtrl?.abort();
        abortCtrl = null;
      };

      const scheduleNext = (delayMs = currentDelay) => {
        clearTimer();
        if (stopped || document.hidden || attempts >= MAX_ATTEMPTS) return;
        timerId = setTimeout(pollOnce, delayMs);
      };

      const applyMaterialPayload = (data) => {
        const status = typeof data?.status === "string" ? data.status : "";
        const label = typeof data?.status_label === "string" && data.status_label ? data.status_label : status;
        document.querySelectorAll("[data-processing-pill]").forEach((pill) => {
          if (label) pill.textContent = label;
          if (status) pill.className = `processing-pill ${status}`;
        });
        if (data?.is_terminal === true) {
          stopPolling();
          window.location.reload();
          return true;
        }
        return false;
      };

      const applyBatchPayload = (data) => {
        if (typeof data?.ready_count === "number") {
          document.querySelectorAll("[data-batch-ready-count]").forEach((el) => {
            el.textContent = String(data.ready_count);
          });
        }
        if (typeof data?.pending_count === "number") {
          document.querySelectorAll("[data-batch-pending-count]").forEach((el) => {
            el.textContent = String(data.pending_count);
          });
        }
        if (typeof data?.failed_count === "number") {
          document.querySelectorAll("[data-batch-failed-count]").forEach((el) => {
            el.textContent = String(data.failed_count);
          });
        }
        if (Array.isArray(data?.items)) {
          data.items.forEach((item) => {
            if (item?.id == null) return;
            const row = document.querySelector(`[data-batch-item-id="${CSS.escape(String(item.id))}"]`);
            if (!row) return;
            const pill = row.querySelector(".processing-pill");
            if (pill) {
              if (item.status_label || item.status) {
                pill.textContent = item.status_label || item.status;
              }
              if (item.status) {
                pill.className = `processing-pill ${item.status}`;
              }
            }
            const errCell = row.querySelector('[data-label="说明"]');
            if (errCell && typeof item.error_message === "string") {
              errCell.textContent = item.error_message || "—";
            }
          });
        }
        if (data?.is_terminal === true) {
          stopPolling();
          showToast("上传批次处理完成，正在刷新明细…", {
            level: data.failed_count > 0 ? "warning" : "success",
          });
          window.location.reload();
          return true;
        }
        return false;
      };

      const pollOnce = async () => {
        if (stopped || document.hidden || attempts >= MAX_ATTEMPTS) return;
        attempts += 1;
        lastFetchAt = Date.now();
        currentDelay = Math.min(10000, 4000 + Math.floor(attempts / 3) * 1000);
        abortCtrl?.abort();
        abortCtrl = new AbortController();
        try {
          const resp = await fetch(pollUrl, {
            headers: {
              Accept: "application/json",
              "X-Requested-With": "XMLHttpRequest",
            },
            credentials: "same-origin",
            signal: abortCtrl.signal,
          });
          if (stopped || !resp.ok) {
            if (resp.status === 404 || resp.status === 403) {
              stopPolling();
              return;
            }
            scheduleNext();
            return;
          }
          const data = await resp.json();
          if (stopped) return;
          const finished = mode === "batch" ? applyBatchPayload(data) : applyMaterialPayload(data);
          if (!finished) {
            scheduleNext();
          }
        } catch (err) {
          if (err?.name === "AbortError" || stopped) return;
          scheduleNext();
        }
      };

      document.addEventListener("visibilitychange", () => {
        if (stopped) return;
        if (document.hidden) {
          paused = true;
          clearTimer();
          abortCtrl?.abort();
        } else if (paused) {
          paused = false;
          const elapsed = Date.now() - lastFetchAt;
          if (elapsed >= currentDelay) {
            pollOnce();
          } else {
            scheduleNext(Math.max(250, currentDelay - elapsed));
          }
        }
      });

      window.addEventListener("pagehide", stopPolling);
      if (!document.hidden) {
        scheduleNext(4000);
      }
    });
  };

  let confirmActionImpl = null;
  const confirmAction = (options = {}) => {
    if (typeof confirmActionImpl === "function") {
      return confirmActionImpl(options);
    }
    const text = options?.message || options?.title || "确认执行此操作？";
    const ok = typeof window.confirm === "function" ? window.confirm(text) : true;
    if (ok && typeof options?.onConfirm === "function") {
      options.onConfirm();
    }
    return Promise.resolve(ok);
  };

  const supportsPopoverApi = () =>
    typeof HTMLElement !== "undefined" && typeof HTMLElement.prototype.showPopover === "function";

  const supportsAnchorPos = () =>
    typeof CSS !== "undefined" &&
    typeof CSS.supports === "function" &&
    CSS.supports("position-area: block-end") &&
    CSS.supports("position-anchor: --a");

  const supportsAnchorScope = () =>
    typeof CSS !== "undefined" &&
    typeof CSS.supports === "function" &&
    CSS.supports("anchor-scope: --a");

  const popoverTriggerMap = new WeakMap();
  const popoverFallbackState = new WeakMap();
  const keyboardActivatedPopover = new WeakMap();
  const triggerPointerOpenMap = new WeakMap();
  let anchoredPopoverSeq = 0;

  const isAnchoredPopoverOpen = (popover) => {
    if (!popover) return false;
    if (supportsPopoverApi()) {
      try {
        return popover.matches(":popover-open");
      } catch {
        return false;
      }
    }
    return !popover.hidden && (popover.classList.contains("is-popover-open") || popover.classList.contains("is-open"));
  };

  const isAnyAnchoredPopoverOpen = () => {
    const list = document.querySelectorAll("[data-anchored-popover]");
    for (const el of list) {
      if (isAnchoredPopoverOpen(el)) return true;
    }
    return false;
  };

  const resolveAnchoredTrigger = (popover) => {
    if (!popover) return null;
    const mapped = popoverTriggerMap.get(popover);
    if (mapped && mapped.isConnected) return mapped;
    if (!popover.id) return mapped || null;
    const escapedId = CSS.escape(popover.id);
    return document.querySelector(
      `[data-popover-trigger="${escapedId}"], [commandfor="${escapedId}"], [popovertarget="${escapedId}"]`
    );
  };

  const usesNativeAnchorFor = (popover) =>
    popover.id !== "pub-cite-menu-shared" &&
    supportsPopoverApi() &&
    supportsAnchorPos() &&
    (popover.id === "pub-export-popover" || popover.id === "pub-bulk-more-popover" || supportsAnchorScope());

  const isGeometricAnchorSane = (popover, trigger) => {
    if (!popover || !trigger) return false;
    const tr = trigger.getBoundingClientRect();
    const pr = popover.getBoundingClientRect();
    if (pr.width <= 0 || pr.height <= 0) return false;
    const verticallyNear = Math.abs(pr.top - tr.bottom) <= 48 || Math.abs(tr.top - pr.bottom) <= 48;
    const horizontallyNear = pr.left <= tr.right + 48 && pr.right >= tr.left - 48;
    return verticallyNear && horizontallyNear;
  };

  const positionAnchoredPopoverFallback = (popover, trigger) => {
    if (!popover || !trigger) return;
    if (!popover.id) {
      anchoredPopoverSeq += 1;
      popover.id = `anchored-popover-${anchoredPopoverSeq}`;
    }
    popover.classList.add("is-fallback-positioned");
    if (!dynamicCssRules.has(`anchored-popover:${popover.id}`)) {
      setCssRule(
        `anchored-popover:${popover.id}`,
        `#${CSS.escape(popover.id)}.is-fallback-positioned`,
        "position: fixed; position-anchor: auto; position-area: none; inset: auto; margin: 0;"
      );
    }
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
    setCssRule(
      `anchored-popover:${popover.id}`,
      `#${CSS.escape(popover.id)}.is-fallback-positioned`,
      `position: fixed; position-anchor: auto; position-area: none; inset: auto; margin: 0; top: ${Math.round(top)}px; left: ${Math.round(left)}px;`
    );
  };

  const cleanupAnchoredPopoverFallback = (popover) => {
    if (!popover) return;
    const state = popoverFallbackState.get(popover);
    if (state) {
      if (state.syncRaf) cancelAnimationFrame(state.syncRaf);
      if (state.syncListener) {
        window.removeEventListener("resize", state.syncListener);
        window.removeEventListener("scroll", state.syncListener, { capture: true });
      }
      if (state.onOutsidePointerDown) {
        document.removeEventListener("pointerdown", state.onOutsidePointerDown);
      }
      if (state.onEscapeKeydown) {
        document.removeEventListener("keydown", state.onEscapeKeydown, true);
      }
      popoverFallbackState.delete(popover);
    }
    popover.classList.remove("is-fallback-positioned");
    if (popover.id) {
      deleteCssRule(`anchored-popover:${popover.id}`);
    }
  };

  const getPopoverMenuItems = (popover) =>
    Array.from(popover.querySelectorAll('[role="menuitem"], .action-popover-item, a[href], button')).filter(
      (el) => {
        if (!(el instanceof HTMLElement)) return false;
        if (el.hidden || el.hasAttribute("disabled") || el.getAttribute("aria-disabled") === "true") return false;
        if (typeof window !== "undefined" && typeof window.getComputedStyle === "function") {
          const style = window.getComputedStyle(el);
          if (style.display === "none" || style.visibility === "hidden") return false;
        }
        return true;
      }
    );

  const dispatchSyntheticToggle = (popover, newState) => {
    const oldState = newState === "open" ? "closed" : "open";
    const toggleEvt =
      typeof ToggleEvent === "function"
        ? new ToggleEvent("toggle", { oldState, newState })
        : Object.assign(new Event("toggle"), { oldState, newState });
    popover.dispatchEvent(toggleEvt);
  };

  const attachPopoverFallbackSync = (popover, trigger, { bindLightDismissListeners = false } = {}) => {
    const prev = popoverFallbackState.get(popover);
    if (prev) {
      if (prev.syncRaf) cancelAnimationFrame(prev.syncRaf);
      if (prev.syncListener) {
        window.removeEventListener("resize", prev.syncListener);
        window.removeEventListener("scroll", prev.syncListener, { capture: true });
      }
      if (prev.onOutsidePointerDown) {
        document.removeEventListener("pointerdown", prev.onOutsidePointerDown);
      }
      if (prev.onEscapeKeydown) {
        document.removeEventListener("keydown", prev.onEscapeKeydown, true);
      }
      popoverFallbackState.delete(popover);
    }

    const state = {
      syncRaf: 0,
      syncListener: null,
      onOutsidePointerDown: null,
      onEscapeKeydown: null,
    };

    if (trigger) {
      state.syncListener = () => {
        if (state.syncRaf) return;
        state.syncRaf = requestAnimationFrame(() => {
          state.syncRaf = 0;
          if (popover.isConnected && isAnchoredPopoverOpen(popover)) {
            positionAnchoredPopoverFallback(popover, trigger);
          } else {
            cleanupAnchoredPopoverFallback(popover);
          }
        });
      };
      window.addEventListener("resize", state.syncListener, { passive: true });
      window.addEventListener("scroll", state.syncListener, { passive: true, capture: true });
    }

    if (bindLightDismissListeners) {
      state.onOutsidePointerDown = (ev) => {
        const t = ev.target;
        if (!(t instanceof Node)) return;
        if (popover.contains(t) || (trigger && trigger.contains(t))) return;
        closeAnchoredPopover(popover, { restoreFocus: false });
      };
      state.onEscapeKeydown = (ev) => {
        if (ev.key !== "Escape" || isImeEvent(ev)) return;
        if (!isAnchoredPopoverOpen(popover)) return;
        ev.preventDefault();
        ev.stopPropagation();
        closeAnchoredPopover(popover, { restoreFocus: true });
      };
      document.addEventListener("pointerdown", state.onOutsidePointerDown);
      document.addEventListener("keydown", state.onEscapeKeydown, true);
    }

    popoverFallbackState.set(popover, state);
  };

  const closeAnchoredPopover = (popover, { restoreFocus = false } = {}) => {
    if (!popover) return;
    const trigger = resolveAnchoredTrigger(popover);
    if (supportsPopoverApi()) {
      try {
        if (popover.matches(":popover-open")) {
          popover.hidePopover();
        }
      } catch {}
      trigger?.setAttribute("aria-expanded", "false");
      if (restoreFocus && trigger?.isConnected) {
        trigger.focus({ preventScroll: true });
      }
      return;
    }

    const wasOpen = isAnchoredPopoverOpen(popover);
    popover.hidden = true;
    popover.classList.remove("is-popover-open", "is-open");
    cleanupAnchoredPopoverFallback(popover);
    trigger?.setAttribute("aria-expanded", "false");
    if (wasOpen) {
      dispatchSyntheticToggle(popover, "closed");
    }
    if (restoreFocus && trigger?.isConnected) {
      trigger.focus({ preventScroll: true });
    }
  };

  const openAnchoredPopoverFallback = (popover, explicitTrigger = null) => {
    if (!popover) return;
    const trigger = explicitTrigger || resolveAnchoredTrigger(popover);
    if (trigger && !popoverTriggerMap.has(popover)) {
      popoverTriggerMap.set(popover, trigger);
    }
    if (isAnchoredPopoverOpen(popover)) return;

    document.querySelectorAll("[data-anchored-popover]").forEach((other) => {
      if (other !== popover && isAnchoredPopoverOpen(other)) {
        closeAnchoredPopover(other, { restoreFocus: false });
      }
    });

    popover.classList.add("is-fallback-positioned", "is-popover-open", "is-open");
    popover.hidden = false;
    trigger?.setAttribute("aria-expanded", "true");
    if (trigger) {
      positionAnchoredPopoverFallback(popover, trigger);
    }
    attachPopoverFallbackSync(popover, trigger, { bindLightDismissListeners: true });
    dispatchSyntheticToggle(popover, "open");
    requestAnimationFrame(() => {
      if (popover.isConnected && isAnchoredPopoverOpen(popover) && trigger) {
        positionAnchoredPopoverFallback(popover, trigger);
      }
    });
  };

  const registerAnchoredPopover = (popover, trigger = null) => {
    if (!popover || typeof popover.setAttribute !== "function") return null;
    if (trigger) {
      popoverTriggerMap.set(popover, trigger);
    }
    const resolvedTrigger = trigger || resolveAnchoredTrigger(popover);
    popover.dataset.anchoredPopoverReady = "1";
    if (!supportsPopoverApi()) {
      if (!popover.classList.contains("is-popover-open") && !popover.classList.contains("is-open")) {
        popover.hidden = true;
      }
    }
    if (resolvedTrigger) {
      resolvedTrigger.setAttribute("aria-expanded", String(isAnchoredPopoverOpen(popover)));
      if (popover.id && !resolvedTrigger.hasAttribute("aria-controls")) {
        resolvedTrigger.setAttribute("aria-controls", popover.id);
      }
    }
    return popover;
  };

  window.TeamInfoCore = {
    setCssRule,
    deleteCssRule,
    getCsrfToken,
    escapeHtml,
    debounce,
    formatBytes,
    copyText,
    invalidateQuickSearchCache,
    isTypingTarget,
    isImeEvent,
    announce,
    showToast,
    confirmAction,
    bindLightDismiss,
    initStatusPolling,
    registerAnchoredPopover,
    closeAnchoredPopover,
    handlesAnchoredPopovers: true,
  };

  window.TeamInfoUI = {
    showToast,
    applyTheme,
    announce,
    bindDialogLightDismiss: bindLightDismiss,
  };

  document.addEventListener("DOMContentLoaded", () => {
    // 1. IME-safe Enter guard (never submit form while composing CJK)
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Enter") return;
      if (!isImeEvent(event)) return;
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
      if (event.key === "teaminfo:density") {
        const d = localStorage.getItem("teaminfo:density") === "compact" ? "compact" : "default";
        document.documentElement.dataset.density = d;
        document.querySelectorAll("[data-density-set]").forEach((el) => {
          el.setAttribute("aria-pressed", String(el.dataset.densitySet === d));
        });
      }
    });

    // 2b. Platform shortcut hint (SSR defaults to Ctrl K; Mac switches to ⌘K)
    const navObj = typeof navigator !== "undefined" ? navigator : null;
    const isApplePlatform = Boolean(
      navObj &&
        /(Mac|iPhone|iPad|iPod)/i.test(
          (navObj.userAgentData && navObj.userAgentData.platform) || navObj.platform || navObj.userAgent || ""
        )
    );
    if (isApplePlatform) {
      document.querySelectorAll("[data-shortcut-mod-k]").forEach((el) => {
        el.textContent = "⌘K";
      });
    }

    // 2c. List density progressive toggle (default 56px / compact 44px; cookie-backed for No-JS)
    const syncDensityButtons = (mode) => {
      const normalized = mode === "compact" ? "compact" : "default";
      document.documentElement.dataset.density = normalized;
      document.querySelectorAll("[data-density-set]").forEach((btn) => {
        btn.setAttribute("aria-pressed", String(btn.dataset.densitySet === normalized));
      });
    };
    const initialDensity =
      document.documentElement.dataset.density === "compact" ? "compact" : "default";
    syncDensityButtons(initialDensity);
    document.addEventListener("click", (event) => {
      const btn = event.target.closest("[data-density-set]");
      if (!btn) return;
      event.preventDefault();
      const nextDensity = btn.dataset.densitySet === "compact" ? "compact" : "default";
      syncDensityButtons(nextDensity);
      try {
        localStorage.setItem("teaminfo:density", nextDensity);
      } catch {}
      const form = btn.closest("form.density-form");
      const densityUrl = form?.action || btn.closest("[data-density-url]")?.getAttribute("data-density-url") || "";
      if (densityUrl) {
        const fd = form ? new FormData(form) : new FormData();
        if (!form) {
          fd.set("section", "density");
        }
        fd.set("density", nextDensity);
        fetch(densityUrl, {
          method: "POST",
          body: fd,
          headers: { "X-CSRFToken": getCsrfToken(), "X-Requested-With": "XMLHttpRequest" },
          credentials: "same-origin",
        })
          .then((r) => r.text())
          .catch(() => {});
      }
      announce(nextDensity === "compact" ? "已切换为紧凑行高（44px）" : "已切换为默认行高（56px）");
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
    const navPanel = document.getElementById("workspace-nav-panel");
    const contentCol = document.querySelector(".workspace-content-col");
    const mobileBtn = document.querySelector("[data-mobile-drawer-toggle]");
    const drawerCloseBtn = document.querySelector("[data-mobile-drawer-close]");
    const drawerBackdrop = document.querySelector("[data-mobile-drawer-backdrop]");
    if (topbar && mobileBtn && navPanel) {
      const desktopMedia = typeof window.matchMedia === "function" ? window.matchMedia("(min-width: 64rem)") : null;
      const getDrawerFocusables = () =>
        Array.from(
          navPanel.querySelectorAll(
            'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
          )
        ).filter((el) => el instanceof HTMLElement && !el.hidden && (el.offsetParent !== null || el === document.activeElement));

      const setDrawer = (open, { restoreFocus = false } = {}) => {
        const isMobile = desktopMedia ? !desktopMedia.matches : window.innerWidth < 1024;
        const activeOpen = Boolean(open && isMobile);
        topbar.classList.toggle("is-drawer-open", activeOpen);
        document.body.classList.toggle("is-nav-drawer-open", activeOpen);
        mobileBtn.setAttribute("aria-expanded", String(activeOpen));
        if (drawerBackdrop) drawerBackdrop.hidden = !activeOpen;
        if (activeOpen) {
          navPanel.setAttribute("role", "dialog");
          navPanel.setAttribute("aria-modal", "true");
          navPanel.setAttribute("aria-label", "工作区导航");
          if (contentCol) contentCol.inert = true;
          requestAnimationFrame(() => {
            if (!topbar.classList.contains("is-drawer-open")) return;
            const focusTarget =
              (drawerCloseBtn instanceof HTMLElement && drawerCloseBtn.offsetParent !== null ? drawerCloseBtn : null) ||
              getDrawerFocusables()[0];
            focusTarget?.focus({ preventScroll: true });
          });
        } else {
          navPanel.removeAttribute("role");
          navPanel.removeAttribute("aria-modal");
          navPanel.removeAttribute("aria-label");
          if (contentCol) {
            contentCol.inert = false;
            contentCol.removeAttribute("inert");
          }
          if (restoreFocus) {
            mobileBtn.focus({ preventScroll: true });
          }
        }
      };

      mobileBtn.addEventListener("click", () => {
        setDrawer(!topbar.classList.contains("is-drawer-open"));
      });
      drawerCloseBtn?.addEventListener("click", () => {
        setDrawer(false, { restoreFocus: true });
      });
      drawerBackdrop?.addEventListener("click", () => {
        setDrawer(false, { restoreFocus: true });
      });
      document.addEventListener("pointerdown", (event) => {
        if (!topbar.classList.contains("is-drawer-open")) return;
        const target = event.target;
        if (!(target instanceof Node)) return;
        if (navPanel.contains(target) || mobileBtn.contains(target)) return;
        setDrawer(false, { restoreFocus: false });
      });
      document.addEventListener("keydown", (event) => {
        if (!topbar.classList.contains("is-drawer-open")) return;
        if (event.key === "Escape") {
          event.preventDefault();
          setDrawer(false, { restoreFocus: true });
          return;
        }
        if (event.key === "Tab") {
          const focusables = getDrawerFocusables();
          if (!focusables.length) return;
          const first = focusables[0];
          const last = focusables[focusables.length - 1];
          if (event.shiftKey && (document.activeElement === first || !navPanel.contains(document.activeElement))) {
            event.preventDefault();
            last.focus();
          } else if (!event.shiftKey && (document.activeElement === last || !navPanel.contains(document.activeElement))) {
            event.preventDefault();
            first.focus();
          }
        }
      });
      desktopMedia?.addEventListener?.("change", (ev) => {
        if (ev.matches) {
          setDrawer(false, { restoreFocus: false });
        }
      });
    }

    // 4. Command Palette (<dialog id="command-palette">) & Global Shortcuts (/, ?, Cmd/Ctrl+K, Esc)
    const cmdDialog = document.getElementById("command-palette");
    const cmdInput = document.getElementById("cmd-palette-input");
    const cmdList = document.getElementById("cmd-palette-results");
    const cmdDynamic = document.getElementById("cmd-palette-dynamic");
    let openCommandPalette = () => {};
    let closeCommandPalette = () => {};

    if (cmdDialog && cmdInput && cmdList) {
      bindLightDismiss(cmdDialog);
      const quickSearchUrl = cmdDialog.dataset.quickSearchUrl || "";
      const homeUrl = cmdDialog.dataset.homeUrl || "/";
      const staticItems = Array.from(cmdList.querySelectorAll(".cmd-item"));
      staticItems.forEach((item, idx) => {
        if (!item.id) item.id = `cmd-static-opt-${idx}`;
      });
      const groupTitles = Array.from(cmdList.querySelectorAll(".cmd-group-title"));
      let dynamicSearchItem = null;
      let dynamicPassageSearchItem = null;
      let activeIndex = 0;
      let quickTimer = null;
      let quickAbort = null;
      let quickReqSeq = 0;
      let recentCache = null;
      let cmdPreviousFocus = null;

      invalidateQuickSearchCacheImpl = () => {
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
        cmdDynamic.removeAttribute("aria-busy");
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
        cmdDynamic.removeAttribute("aria-busy");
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

      const renderDynamicLoading = () => {
        if (!cmdDynamic) return;
        cmdDynamic.setAttribute("aria-busy", "true");
        const wrap = document.createElement("div");
        wrap.className = "cmd-loading-skeleton";
        wrap.setAttribute("aria-hidden", "true");
        for (let i = 0; i < 2; i += 1) {
          const row = document.createElement("div");
          row.className = "cmd-loading-row";
          const badge = document.createElement("span");
          badge.className = "cmd-loading-badge";
          const lines = document.createElement("span");
          lines.className = "cmd-loading-lines";
          const b1 = document.createElement("span");
          b1.className = "cmd-loading-bar";
          const b2 = document.createElement("span");
          b2.className = "cmd-loading-bar is-short";
          lines.append(b1, b2);
          row.append(badge, lines);
          wrap.append(row);
        }
        cmdDynamic.replaceChildren(wrap);
      };

      const fetchQuickMaterials = async (query) => {
        if (!quickSearchUrl) return;
        const reqId = ++quickReqSeq;
        if (!query && recentCache !== null) {
          quickAbort?.abort();
          quickAbort = null;
          renderDynamicMaterials(recentCache, "recent");
          return;
        }
        quickAbort?.abort();
        quickAbort = new AbortController();
        renderDynamicLoading();
        try {
          const url = new URL(quickSearchUrl, window.location.origin);
          if (query) url.searchParams.set("q", query);
          const response = await fetch(url.toString(), {
            headers: {
              Accept: "application/json",
              "X-Requested-With": "XMLHttpRequest",
            },
            credentials: "same-origin",
            signal: quickAbort.signal,
          });
          if (reqId !== quickReqSeq) return;
          if (!response.ok) {
            if (query && cmdInput.value.trim() === query) {
              renderDynamicStatus("实时检索暂不可用，可使用下方快捷跳转或回车全文搜索。");
            } else if (cmdDynamic) {
              cmdDynamic.removeAttribute("aria-busy");
              cmdDynamic.replaceChildren();
            }
            return;
          }
          const data = await response.json();
          if (reqId !== quickReqSeq || cmdInput.value.trim() !== query) return;
          const items = Array.isArray(data.items) ? data.items : [];
          if (!query) recentCache = items;
          renderDynamicMaterials(items, data.mode || (query ? "search" : "recent"));
        } catch (err) {
          if (reqId === quickReqSeq && err?.name !== "AbortError") {
            if (query && cmdInput.value.trim() === query) {
              renderDynamicStatus("实时检索暂不可用，可使用下方快捷跳转或回车全文搜索。");
            } else if (cmdDynamic) {
              cmdDynamic.removeAttribute("aria-busy");
              cmdDynamic.replaceChildren();
            }
          }
        }
      };

      const restoreCommandPaletteFocus = () => {
        const active = document.activeElement;
        if (active instanceof HTMLElement && cmdDialog.contains(active)) {
          active.blur();
        }
        const prev = cmdPreviousFocus;
        cmdPreviousFocus = null;
        if (prev && prev.isConnected && prev !== document.body && !cmdDialog.contains(prev)) {
          try {
            prev.focus({ preventScroll: true });
          } catch {}
        }
      };

      closeCommandPalette = () => {
        if (cmdDialog.open) {
          cmdDialog.close();
        }
        restoreCommandPaletteFocus();
      };

      openCommandPalette = () => {
        if (typeof cmdDialog.showModal !== "function") return;
        const active = document.activeElement;
        cmdPreviousFocus =
          active instanceof HTMLElement && !cmdDialog.contains(active) ? active : null;
        cmdDialog.showModal();
        cmdInput.setAttribute("aria-expanded", "true");
        syncActive(0);
        cmdInput.focus();
        cmdInput.select();
        fetchQuickMaterials(cmdInput.value.trim());
      };

      const buildHomeSearchUrl = (query, extraParams = {}) => {
        try {
          const url = new URL(homeUrl, window.location.origin);
          url.searchParams.set("q", query);
          Object.entries(extraParams).forEach(([key, value]) => {
            if (value !== undefined && value !== null && value !== "") {
              url.searchParams.set(key, String(value));
            }
          });
          return `${url.pathname}${url.search}`;
        } catch {
          const params = new URLSearchParams({ q: query });
          Object.entries(extraParams).forEach(([key, value]) => {
            if (value !== undefined && value !== null && value !== "") {
              params.set(key, String(value));
            }
          });
          return `/?${params.toString()}`;
        }
      };

      const filterPalette = () => {
        const q = cmdInput.value.trim();
        const qLower = q.toLocaleLowerCase();
        dynamicSearchItem?.remove();
        dynamicSearchItem = null;
        dynamicPassageSearchItem?.remove();
        dynamicPassageSearchItem = null;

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
          dynamicSearchItem.href = buildHomeSearchUrl(q);
          const main = document.createElement("span");
          main.className = "cmd-item-main";
          main.textContent = `在资料库中全文搜索 “${q}”`;
          const hint = document.createElement("small");
          hint.textContent = "Enter";
          dynamicSearchItem.append(main, hint);

          dynamicPassageSearchItem = document.createElement("a");
          dynamicPassageSearchItem.id = "cmd-passage-search-opt";
          dynamicPassageSearchItem.className = "cmd-item cmd-item-dynamic";
          dynamicPassageSearchItem.setAttribute("role", "option");
          dynamicPassageSearchItem.setAttribute("data-cmd-passage-search", "");
          dynamicPassageSearchItem.href = buildHomeSearchUrl(q, { view: "passages" });
          const passageMain = document.createElement("span");
          passageMain.className = "cmd-item-main";
          passageMain.textContent = `按段落检索“${q}”`;
          const passageHint = document.createElement("small");
          passageHint.textContent = "正文段落";
          dynamicPassageSearchItem.append(passageMain, passageHint);

          cmdList.append(dynamicSearchItem, dynamicPassageSearchItem);
          matched += 2;
        }
        if (matched > 0) syncActive(0);

        clearTimeout(quickTimer);
        if (!q) {
          fetchQuickMaterials("");
        } else {
          quickReqSeq += 1;
          quickAbort?.abort();
          quickAbort = null;
          if (cmdDynamic) {
            cmdDynamic.removeAttribute("aria-busy");
            cmdDynamic.replaceChildren();
          }
          quickTimer = setTimeout(() => fetchQuickMaterials(q), 180);
        }
      };

      cmdInput.addEventListener("input", filterPalette);
      cmdDialog.addEventListener("close", () => {
        clearTimeout(quickTimer);
        quickReqSeq += 1;
        quickAbort?.abort();
        quickAbort = null;
        cmdDialog.returnValue = "";
        cmdInput.value = "";
        cmdInput.setAttribute("aria-expanded", "false");
        cmdInput.removeAttribute("aria-activedescendant");
        dynamicSearchItem?.remove();
        dynamicSearchItem = null;
        dynamicPassageSearchItem?.remove();
        dynamicPassageSearchItem = null;
        if (cmdDynamic) {
          cmdDynamic.removeAttribute("aria-busy");
          cmdDynamic.replaceChildren();
        }
        staticItems.forEach((item) => {
          item.hidden = false;
        });
        groupTitles.forEach((title) => {
          title.hidden = false;
        });
        restoreCommandPaletteFocus();
      });

      cmdInput.addEventListener("keydown", (event) => {
        if (isImeEvent(event)) return;
        if (event.key === "Escape") {
          event.preventDefault();
          closeCommandPalette();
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
          closeCommandPalette();
        }
      });
    }

    document.querySelectorAll("[data-open-command-palette]").forEach((btn) => {
      btn.hidden = false;
      btn.addEventListener("click", openCommandPalette);
    });

    document.addEventListener("keydown", (event) => {
      if (isImeEvent(event)) return;
      const openDialog = document.querySelector("dialog[open]");

      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        if (cmdDialog && typeof cmdDialog.showModal === "function") {
          event.preventDefault();
          if (cmdDialog.open) {
            closeCommandPalette();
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
        const pageSearch = document.querySelector(
          '#search-query, #directory-query, #pub-query, input[type="search"][name="q"], [data-table-filter], input[type="search"]:not(#cmd-palette-input)'
        );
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
        !document.querySelector('.ui-select-trigger[aria-expanded="true"]') &&
        !isAnyAnchoredPopoverOpen()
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

    // Keep #toast-region above newly opened modal <dialog> elements in the Top Layer
    const toastRegion = document.getElementById("toast-region");
    if (toastRegion && typeof MutationObserver !== "undefined" && document.body) {
      const dialogObserver = new MutationObserver((records) => {
        if (!toastRegion.children.length) return;
        for (const record of records) {
          if (record.target instanceof HTMLDialogElement && record.target.open) {
            promoteToastRegion(toastRegion);
            break;
          }
        }
      });
      dialogObserver.observe(document.body, {
        subtree: true,
        attributes: true,
        attributeFilter: ["open"],
      });
    }

    // 4b. Clickable shortcut help triggers ([data-open-shortcut-help])
    document.addEventListener("click", (event) => {
      const trigger = event.target.closest("[data-open-shortcut-help]");
      if (!trigger) return;
      const shortcutDialog = document.getElementById("shortcut-help-dialog");
      if (!shortcutDialog || typeof shortcutDialog.showModal !== "function") return;
      event.preventDefault();
      if (cmdDialog?.open) {
        cmdDialog.close();
      }
      if (!shortcutDialog.open) {
        shortcutDialog.showModal();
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

    // 6. Contextual Floating Sticky Bulk Selection Bar (fallback when list-actions.js is absent)
    if (!window.TeamInfoListActions) {
      document.querySelectorAll(".bulk-select-form").forEach((form) => {
        if (form.dataset.selectionReady === "1") return;
        form.dataset.selectionReady = "1";
        const all = form.querySelector("[data-select-page]");
        const countEls = Array.from(form.querySelectorAll("[data-selection-count]"));
        const stickyBar = form.querySelector("[data-sticky-bar]");
        const clearBtn = form.querySelector("[data-clear-selection]");
        const boxes = Array.from(form.querySelectorAll('[name="materials"]'));
        if (!boxes.length) return;
        const getActiveBoxes = () => boxes.filter((box) => box.isConnected);
        const update = () => {
          const activeBoxes = getActiveBoxes();
          const count = activeBoxes.filter((box) => box.checked).length;
          if (all) {
            all.checked = activeBoxes.length > 0 && count === activeBoxes.length;
            all.indeterminate = count > 0 && count < activeBoxes.length;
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
          boxes.forEach((box) => box.setCustomValidity(""));
          if (activeBoxes.length > 0 && count === 0) {
            activeBoxes[0].setCustomValidity("请先选择至少一份资料。");
          }
        };
        all?.addEventListener("change", () => {
          getActiveBoxes().forEach((box) => {
            box.checked = all.checked;
          });
          update();
        });
        clearBtn?.addEventListener("click", () => {
          getActiveBoxes().forEach((box) => {
            box.checked = false;
          });
          update();
        });
        boxes.forEach((box) => box.addEventListener("change", update));
        update();
      });
    }

    // 7. Native modal <dialog> triggers & progressive enhancement (delete + all workspace modals)
    const openDeleteBtn = document.querySelector("[data-open-delete-dialog]");
    const deleteDialog = document.querySelector("#delete-material-dialog");
    const deleteFallback = document.querySelector("[data-delete-fallback]");
    if (openDeleteBtn && deleteDialog && typeof deleteDialog.showModal === "function") {
      deleteFallback?.remove();
      openDeleteBtn.hidden = false;
      bindLightDismiss(deleteDialog);
      deleteDialog.addEventListener("close", () => {
        deleteDialog.returnValue = "";
      });
      if (!("commandForElement" in HTMLButtonElement.prototype)) {
        openDeleteBtn.addEventListener("click", () => deleteDialog.showModal());
      }
    }

    document.querySelectorAll("dialog.modal-dialog, dialog.confirm-dialog").forEach((dialog) => {
      if (dialog === deleteDialog) return;
      bindLightDismiss(dialog);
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

    // 9. One-click Copy Button (command="--copy" + unified copyText helper)
    const copyButtons = document.querySelectorAll("[data-copy-target]");
    if (copyButtons.length) {
      copyButtons.forEach((button) => {
        button.hidden = false;
      });
      const timers = new WeakMap();
      let lastMessage = "";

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
        const ok = await copyText(text, { trigger: button, silent: true });
        reportCopy(button, ok);
        const parentPopover = button.closest("[popover], [data-anchored-popover]");
        if (parentPopover) {
          closeAnchoredPopover(parentPopover, { restoreFocus: true });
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
      bindLightDismiss(dialog);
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

    // 16. Unified Anchored Popover, Non-Popover/Non-Anchor Fallback & ARIA Menu Keyboard Navigation
    document.querySelectorAll("[data-anchored-popover][popover]").forEach((popover) => {
      registerAnchoredPopover(popover);
    });

    document.addEventListener(
      "toggle",
      (event) => {
        const popover = event.target;
        if (!(popover instanceof HTMLElement) || !popover.matches("[data-anchored-popover]")) {
          return;
        }
        const isOpen = event.newState === "open";
        const trigger = resolveAnchoredTrigger(popover);
        trigger?.setAttribute("aria-expanded", String(isOpen));

        if (isOpen) {
          const kbdMode = keyboardActivatedPopover.get(popover);
          if (kbdMode) {
            keyboardActivatedPopover.delete(popover);
            const focusKbdItem = () => {
              if (!isAnchoredPopoverOpen(popover)) return;
              const items = getPopoverMenuItems(popover);
              const focusEl = kbdMode === "last" ? items[items.length - 1] : items[0];
              focusEl?.focus({ preventScroll: true });
            };
            focusKbdItem();
            requestAnimationFrame(() => {
              if (isAnchoredPopoverOpen(popover) && !popover.contains(document.activeElement)) {
                focusKbdItem();
              }
            });
          }

          if (supportsPopoverApi()) {
            if (!usesNativeAnchorFor(popover)) {
              if (trigger) {
                cleanupAnchoredPopoverFallback(popover);
                positionAnchoredPopoverFallback(popover, trigger);
                attachPopoverFallbackSync(popover, trigger, { bindLightDismissListeners: false });
                requestAnimationFrame(() => {
                  if (popover.isConnected && isAnchoredPopoverOpen(popover)) {
                    positionAnchoredPopoverFallback(popover, trigger);
                  }
                });
              }
            } else if (trigger) {
              requestAnimationFrame(() => {
                if (popover.isConnected && isAnchoredPopoverOpen(popover) && !isGeometricAnchorSane(popover, trigger)) {
                  cleanupAnchoredPopoverFallback(popover);
                  positionAnchoredPopoverFallback(popover, trigger);
                  attachPopoverFallbackSync(popover, trigger, { bindLightDismissListeners: false });
                }
              });
            }
          }
        } else if (supportsPopoverApi()) {
          cleanupAnchoredPopoverFallback(popover);
        }
      },
      true
    );

    let activePointerTrigger = null;
    let activePointerResetTimer = 0;

    document.addEventListener(
      "pointerdown",
      (event) => {
        const btn =
          event.target instanceof Element
            ? event.target.closest('button[command="toggle-popover"][commandfor], [data-popover-trigger]')
            : null;
        if (!btn) return;
        const targetId = btn.getAttribute("commandfor") || btn.dataset.popoverTrigger;
        const target = targetId ? document.getElementById(targetId) : null;
        if (!target) return;
        popoverTriggerMap.set(target, btn);
        keyboardActivatedPopover.delete(target);
        if (!supportsPopoverApi() || typeof btn.commandForElement !== "undefined") return;
        clearTimeout(activePointerResetTimer);
        activePointerResetTimer = 0;
        triggerPointerOpenMap.set(btn, isAnchoredPopoverOpen(target));
        activePointerTrigger = btn;
      },
      true
    );

    const scheduleTriggerPointerReset = () => {
      if (!activePointerTrigger) return;
      const btnRef = activePointerTrigger;
      clearTimeout(activePointerResetTimer);
      activePointerResetTimer = setTimeout(() => {
        activePointerResetTimer = 0;
        triggerPointerOpenMap.delete(btnRef);
        if (activePointerTrigger === btnRef) activePointerTrigger = null;
      }, 0);
    };
    window.addEventListener("pointerup", scheduleTriggerPointerReset, true);
    window.addEventListener("pointercancel", scheduleTriggerPointerReset, true);

    document.addEventListener("click", (event) => {
      const btn =
        event.target instanceof Element
          ? event.target.closest("button[command][commandfor], [data-popover-trigger]")
          : null;
      if (!btn || btn.disabled) return;
      const cmd = btn.getAttribute("command") || (btn.hasAttribute("data-popover-trigger") ? "toggle-popover" : "");
      const targetId = btn.getAttribute("commandfor") || btn.dataset.popoverTrigger;
      const target = targetId ? document.getElementById(targetId) : null;
      if (!target) return;

      const isPopoverCmd = cmd === "toggle-popover" || cmd === "show-popover" || cmd === "hide-popover";
      if (isPopoverCmd) {
        popoverTriggerMap.set(target, btn);
        if (!supportsPopoverApi()) {
          event.preventDefault();
          if (cmd === "toggle-popover") {
            if (isAnchoredPopoverOpen(target)) {
              closeAnchoredPopover(target, { restoreFocus: false });
            } else {
              openAnchoredPopoverFallback(target, btn);
            }
          } else if (cmd === "show-popover") {
            openAnchoredPopoverFallback(target, btn);
          } else if (cmd === "hide-popover") {
            closeAnchoredPopover(target, { restoreFocus: false });
          }
          return;
        }

        if (typeof btn.commandForElement === "undefined") {
          if (cmd === "toggle-popover" && triggerPointerOpenMap.get(btn)) {
            clearTimeout(activePointerResetTimer);
            activePointerResetTimer = 0;
            triggerPointerOpenMap.delete(btn);
            if (activePointerTrigger === btn) activePointerTrigger = null;
            event.preventDefault();
            if (isAnchoredPopoverOpen(target)) {
              closeAnchoredPopover(target, { restoreFocus: false });
            }
            return;
          }
          if (cmd === "toggle-popover" && typeof target.togglePopover === "function") {
            event.preventDefault();
            target.togglePopover();
          } else if (cmd === "show-popover" && typeof target.showPopover === "function") {
            event.preventDefault();
            target.showPopover();
          } else if (cmd === "hide-popover" && typeof target.hidePopover === "function") {
            event.preventDefault();
            target.hidePopover();
          }
        }
        return;
      }

      if (!("commandForElement" in HTMLButtonElement.prototype)) {
        if (cmd === "show-modal" && typeof target.showModal === "function") {
          event.preventDefault();
          target.showModal();
        } else if (cmd === "close" && typeof target.close === "function") {
          event.preventDefault();
          target.close();
        }
      }
    });

    document.addEventListener("keydown", (event) => {
      if (isImeEvent(event)) return;
      const targetEl = event.target instanceof Element ? event.target : null;
      if (!targetEl) return;

      const openPopover = targetEl.closest("[data-anchored-popover]");
      if (openPopover instanceof HTMLElement && isAnchoredPopoverOpen(openPopover)) {
        const items = getPopoverMenuItems(openPopover);
        if (event.key === "Escape") {
          event.preventDefault();
          event.stopPropagation();
          closeAnchoredPopover(openPopover, { restoreFocus: true });
          return;
        }
        if (event.key === "Tab") {
          closeAnchoredPopover(openPopover, { restoreFocus: true });
          return;
        }
        if (!items.length) return;
        const currentIdx = items.indexOf(document.activeElement);
        let nextIdx = -1;
        if (event.key === "ArrowDown") {
          nextIdx = currentIdx < 0 ? 0 : (currentIdx + 1) % items.length;
        } else if (event.key === "ArrowUp") {
          nextIdx = currentIdx < 0 ? items.length - 1 : (currentIdx - 1 + items.length) % items.length;
        } else if (event.key === "Home") {
          nextIdx = 0;
        } else if (event.key === "End") {
          nextIdx = items.length - 1;
        }
        if (nextIdx >= 0) {
          event.preventDefault();
          event.stopPropagation();
          items[nextIdx].focus({ preventScroll: true });
        }
        return;
      }

      const trigger = targetEl.closest(
        'button[command="toggle-popover"][commandfor], button[command="show-popover"][commandfor], [data-popover-trigger]'
      );
      if (trigger instanceof HTMLElement) {
        const popId = trigger.getAttribute("commandfor") || trigger.dataset.popoverTrigger;
        const popover = popId ? document.getElementById(popId) : null;
        if (!(popover instanceof HTMLElement) || !popover.matches("[data-anchored-popover]")) return;
        popoverTriggerMap.set(popover, trigger);

        if (event.key === "Escape" && isAnchoredPopoverOpen(popover)) {
          event.preventDefault();
          event.stopPropagation();
          closeAnchoredPopover(popover, { restoreFocus: true });
          return;
        }
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
          event.preventDefault();
          const mode = event.key === "ArrowUp" ? "last" : "first";
          if (!isAnchoredPopoverOpen(popover)) {
            keyboardActivatedPopover.set(popover, mode);
            if (supportsPopoverApi()) {
              try {
                popover.showPopover?.();
              } catch {}
            } else {
              openAnchoredPopoverFallback(popover, trigger);
            }
          } else {
            const items = getPopoverMenuItems(popover);
            const focusEl = mode === "last" ? items[items.length - 1] : items[0];
            focusEl?.focus({ preventScroll: true });
          }
          return;
        }
        if ((event.key === "Enter" || event.key === " ") && !isAnchoredPopoverOpen(popover)) {
          keyboardActivatedPopover.set(popover, "first");
          setTimeout(() => {
            if (keyboardActivatedPopover.get(popover) === "first" && !isAnchoredPopoverOpen(popover)) {
              keyboardActivatedPopover.delete(popover);
            }
          }, 150);
        }
      }
    });

    // 17. Reusable Confirmation Dialog (<dialog id="confirm-action-dialog"> + No-JS <details> fallback)
    const confirmDialog = document.getElementById("confirm-action-dialog");
    if (confirmDialog && typeof confirmDialog.showModal === "function") {
      bindLightDismiss(confirmDialog);
      const titleEl = confirmDialog.querySelector("#confirm-action-title");
      const msgEl = confirmDialog.querySelector("[data-confirm-message]");
      const proceedBtn = confirmDialog.querySelector("[data-confirm-proceed]");
      let pendingForm = null;
      let pendingResolver = null;
      let pendingCallback = null;
      let lastConfirmTrigger = null;

      confirmDialog.addEventListener("close", () => {
        const result = confirmDialog.returnValue;
        confirmDialog.returnValue = "";
        const resolver = pendingResolver;
        pendingResolver = null;
        pendingCallback = null;
        pendingForm = null;
        if (resolver) {
          resolver(result === "confirm");
        }
        if (lastConfirmTrigger && document.activeElement === document.body) {
          lastConfirmTrigger.focus({ preventScroll: true });
        }
        lastConfirmTrigger = null;
      });

      proceedBtn?.addEventListener("click", () => {
        const target = pendingForm;
        const callback = pendingCallback;
        pendingForm = null;
        pendingCallback = null;
        lastConfirmTrigger = null;
        confirmDialog.close("confirm");
        if (typeof callback === "function") callback();
        if (target) {
          target.dataset.confirmBypass = "1";
          target.submit();
        }
      });

      confirmActionImpl = ({
        title = "确认执行此操作？",
        message = "此操作生效后无法自动撤销，请确认后再继续。",
        confirmLabel = "确认执行",
        onConfirm = null,
        trigger = null,
      } = {}) => {
        if (confirmDialog.open) {
          confirmDialog.close("cancel");
        }
        pendingForm = null;
        pendingCallback = typeof onConfirm === "function" ? onConfirm : null;
        lastConfirmTrigger = trigger instanceof HTMLElement ? trigger : document.activeElement;
        if (titleEl) titleEl.textContent = title;
        if (msgEl) msgEl.textContent = message;
        if (proceedBtn) proceedBtn.textContent = confirmLabel;
        return new Promise((resolve) => {
          pendingResolver = resolve;
          confirmDialog.showModal();
        });
      };

      document.querySelectorAll("[data-confirm-trigger]").forEach((trigger) => {
        const wrap = trigger.closest("[data-confirm-wrap]") || trigger.parentElement;
        const fallback = wrap?.querySelector("[data-confirm-fallback]");
        const form = wrap?.querySelector("[data-confirm-form]");
        if (!form) return;
        if (fallback) fallback.hidden = true;
        trigger.hidden = false;
        trigger.addEventListener("click", () => {
          pendingForm = form;
          pendingCallback = null;
          pendingResolver = null;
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

      document.addEventListener("submit", (event) => {
        const form = event.target;
        if (!(form instanceof HTMLFormElement)) return;
        if (form.dataset.confirmBypass === "1") {
          delete form.dataset.confirmBypass;
          return;
        }
        if (form.hasAttribute("data-confirm-form")) return;
        const msg = form.dataset.confirmMessage || form.dataset.confirmBody;
        if (!msg) return;
        event.preventDefault();
        pendingForm = form;
        pendingCallback = null;
        pendingResolver = null;
        lastConfirmTrigger = event.submitter instanceof HTMLElement ? event.submitter : document.activeElement;
        if (titleEl) titleEl.textContent = form.dataset.confirmTitle || "确认执行此操作？";
        if (msgEl) msgEl.textContent = msg;
        if (proceedBtn) {
          proceedBtn.textContent = form.dataset.confirmSubmit || form.dataset.confirmLabel || "确认执行";
        }
        confirmDialog.showModal();
      });
    }

    // 19. Underline Workspace Tabs with hidden="until-found" (single global hashchange listener)
    const supportsUntilFound = "onbeforematch" in HTMLElement.prototype;
    if (supportsUntilFound) {
      document.documentElement.classList.add("has-until-found");
    }
    const workspaceTabGroups = [];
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
          if (isImeEvent(event)) return;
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
      workspaceTabGroups.push({ container, activate });
    });

    if (workspaceTabGroups.length) {
      window.addEventListener("hashchange", () => {
        const hashId = (window.location.hash || "").replace(/^#/, "");
        if (!hashId) return;
        const targetEl = document.getElementById(hashId);
        if (!targetEl) return;
        const ownerPanel = targetEl.closest('[role="tabpanel"]');
        if (!ownerPanel || !ownerPanel.dataset.tabPanel) return;
        workspaceTabGroups.forEach(({ container, activate }) => {
          if (ownerPanel.parentElement === container) {
            activate(ownerPanel.dataset.tabPanel, { focusTab: false });
          }
        });
      });
    }

    // 20. Progressive enhancement for notification single-item mark-read ([data-notification-read-form])
    document.addEventListener("submit", async (event) => {
      if (event.defaultPrevented) return;
      const form = event.target;
      if (!(form instanceof HTMLFormElement) || !form.matches("form[data-notification-read-form]")) return;
      event.preventDefault();
      if (form.dataset.submitting === "1") return;
      form.dataset.submitting = "1";
      const submitBtn = form.querySelector('button[type="submit"], input[type="submit"]');
      if (submitBtn instanceof HTMLButtonElement || submitBtn instanceof HTMLInputElement) {
        submitBtn.disabled = true;
      }

      try {
        const csrfInput = form.querySelector('input[name="csrfmiddlewaretoken"]');
        const csrf = getCsrfToken() || (csrfInput instanceof HTMLInputElement ? csrfInput.value : "");
        const resp = await fetch(form.action, {
          method: "POST",
          headers: {
            Accept: "application/json",
            "X-Requested-With": "XMLHttpRequest",
            ...(csrf ? { "X-CSRFToken": csrf } : {}),
          },
          credentials: "same-origin",
        });
        if (!resp.ok) throw new Error("mark read failed");
        const data = await resp.json();
        if (!data?.ok) throw new Error("mark read rejected");

        const unreadCount = Math.max(0, Number.parseInt(String(data.unread_count ?? 0), 10) || 0);
        document.querySelectorAll("[data-notification-badge]").forEach((badge) => {
          badge.textContent = String(unreadCount);
          badge.hidden = unreadCount <= 0;
        });
        document.querySelectorAll("[data-notification-sr]").forEach((sr) => {
          sr.textContent = unreadCount > 0 ? `（${unreadCount} 条未读）` : "";
          sr.hidden = unreadCount <= 0;
        });
        document.querySelectorAll(".notification-bell-link").forEach((link) => {
          link.setAttribute("title", unreadCount > 0 ? `站内通知（${unreadCount} 条未读）` : "站内通知");
        });
        document.querySelectorAll("[data-notif-unread]").forEach((el) => {
          el.textContent = String(unreadCount);
        });
        document.querySelectorAll("[data-notif-heading-badge]").forEach((el) => {
          el.hidden = unreadCount <= 0;
        });
        document.querySelectorAll("[data-notif-mark-all-form]").forEach((markAllForm) => {
          markAllForm.hidden = unreadCount <= 0;
        });

        const item = form.closest("[data-notification-item]") || form.closest(".workflow-material-item");
        const section = form.closest("[data-notifications-section]");
        const activeFilter = section?.dataset.activeFilter || "all";

        if (activeFilter === "unread") {
          const list = item?.closest("[data-notifications-list]");
          item?.remove();
          const summaryEl =
            section?.querySelector("[data-notifications-summary]") ||
            document.querySelector("[data-notifications-summary]");
          if (summaryEl) {
            summaryEl.textContent = `共 ${unreadCount} 条`;
          }
          const remaining = list ? list.querySelectorAll("[data-notification-item]").length : 0;
          if (remaining === 0 || unreadCount === 0) {
            if (list) list.hidden = true;
            const emptyEl =
              section?.querySelector("[data-notification-empty]") ||
              document.querySelector("[data-notification-empty]");
            if (emptyEl) emptyEl.hidden = false;
          }
        } else {
          if (item) {
            item.classList.remove("is-unread");
            const statusEl = item.querySelector("[data-notification-status]");
            if (statusEl) {
              statusEl.classList.remove("group-tag");
              statusEl.textContent = "已读";
            }
          }
          form.remove();
        }
        announce("已标记为已读");
      } catch {
        delete form.dataset.submitting;
        if (submitBtn instanceof HTMLButtonElement || submitBtn instanceof HTMLInputElement) {
          submitBtn.disabled = false;
        }
        showToast("标记已读失败，请重试", { level: "error" });
      }
    });

    initStatusPolling(document);
  });
})();

// Keep native disclosures operable without JavaScript. Desktop restores the
// full toolbar, while mobile remembers each explicit expansion until navigation.
(() => {
  const tools = document.querySelectorAll?.("details[data-responsive-tools]") || [];
  if (!tools.length || !window.matchMedia) return;
  const narrow = window.matchMedia("(max-width: 48rem)");
  for (const tool of tools) {
    let expanded = tool.hasAttribute("data-keep-open");
    const summary = tool.querySelector("summary");
    summary.addEventListener("click", () => {
      if (narrow.matches) expanded = !tool.open;
    });
    const sync = () => {
      const wasFocused = tool.contains(document.activeElement);
      tool.open = !narrow.matches || expanded || wasFocused;
      tool.dataset.ready = "1";
    };
    sync();
    narrow.addEventListener?.("change", sync);
  }
})();
