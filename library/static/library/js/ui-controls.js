(() => {
  const SVG_NS = "http://www.w3.org/2000/svg";
  const FOLDER_SELECT_IDS = new Set([
    "search-folder",
    "upload-folder",
    "modal-move-folder-parent",
    "modal-move-materials-target",
    "move-target",
    "folder-parent",
    "batch-folder-target",
    "restore-parent",
  ]);

  const selectRegistry = new WeakMap();
  const selectDestroyMap = new WeakMap();
  const nativeSelectPointerMap = new WeakMap();
  let uidCounter = 0;
  let initDone = false;
  let mutationObserver = null;
  let anchorStyleSheet = null;
  let anchorSheetAttached = false;
  const dynamicCssRules = new Map();

  const ensureAnchorStyleSheet = () => {
    if (anchorStyleSheet) {
      if (!anchorSheetAttached && typeof document !== "undefined" && "adoptedStyleSheets" in document) {
        try {
          if (!document.adoptedStyleSheets.includes(anchorStyleSheet)) {
            document.adoptedStyleSheets = [...document.adoptedStyleSheets, anchorStyleSheet];
          }
          anchorSheetAttached = true;
        } catch {
          // Ignore if adoptedStyleSheets is non-writable
        }
      }
      return anchorStyleSheet;
    }
    if (typeof CSSStyleSheet === "undefined" || typeof document === "undefined" || !("adoptedStyleSheets" in document)) {
      return null;
    }
    try {
      const sheet = new CSSStyleSheet();
      document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
      anchorStyleSheet = sheet;
      anchorSheetAttached = true;
      return sheet;
    } catch {
      return null;
    }
  };

  const deleteDynamicCssRule = (key) => {
    const existing = dynamicCssRules.get(key);
    if (!existing) return false;
    const sheet = ensureAnchorStyleSheet();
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

  const setDynamicCssRule = (key, selector, declarations) => {
    const sheet = ensureAnchorStyleSheet();
    if (!sheet) return false;
    const ruleText = `${selector} { ${declarations} }`;
    deleteDynamicCssRule(key);
    try {
      const insertedIdx = sheet.insertRule(ruleText, sheet.cssRules.length);
      dynamicCssRules.set(key, sheet.cssRules[insertedIdx]);
      return true;
    } catch {
      return false;
    }
  };

  const isImeEvent = (event) => Boolean(event.isComposing || event.keyCode === 229);

  const createSvgIcon = (className, paths) => {
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("class", className);
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("aria-hidden", "true");
    paths.forEach(({ tag = "path", attrs = {} }) => {
      const node = document.createElementNS(SVG_NS, tag);
      Object.entries(attrs).forEach(([key, val]) => node.setAttribute(key, String(val)));
      svg.append(node);
    });
    return svg;
  };

  const extractWrappingLabelText = (label, wrap, select) => {
    const clone = label.cloneNode(true);
    clone.querySelectorAll(".ui-select-wrap, select, small, .field-help, .field-error").forEach((el) => el.remove());
    return (clone.textContent || select.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim();
  };

  const supportsPopoverApi = () =>
    typeof HTMLElement !== "undefined" && typeof HTMLElement.prototype.showPopover === "function";

  const supportsAnchorPositioning = () =>
    typeof CSS !== "undefined" &&
    typeof CSS.supports === "function" &&
    CSS.supports("position-anchor: --a") &&
    CSS.supports("position-area: block-end");

  const isFolderSelect = (select) =>
    FOLDER_SELECT_IDS.has(select.id) || select.dataset.folderPath === "true";

  const getLastSelectChangeSource = (select) => {
    if (!select || typeof select !== "object" || !("dataset" in select)) return "keyboard";
    const now = Date.now();
    const recordedAt = Number(select.dataset?.uiLastChangeAt || 0);
    const recordedSource = select.dataset?.uiLastChangeSource;
    if (recordedSource === "keyboard" && recordedAt > 0 && now - recordedAt <= 2000) {
      return "keyboard";
    }
    if (recordedSource === "pointer" && recordedAt > 0 && now - recordedAt <= 2000) {
      return "pointer";
    }
    const nativePointerAt = nativeSelectPointerMap.get(select) || 0;
    if (nativePointerAt > 0 && now - nativePointerAt <= 400) {
      return "pointer";
    }
    return "keyboard";
  };

  const isSearchableSelect = (select) => {
    if (select.dataset.searchable === "false") return false;
    return select.dataset.searchable === "true" || isFolderSelect(select) || select.options.length >= 8;
  };

  const enhanceSelect = (select) => {
    if (!(select instanceof HTMLSelectElement)) return null;
    if (select.multiple || select.size > 1 || select.dataset.nativeSelect === "true") return null;

    const existing = selectRegistry.get(select);
    if (existing) {
      existing.refresh();
      return existing;
    }
    if (select.dataset.uiSelectReady === "1") return null;

    const ac = new AbortController();
    uidCounter += 1;
    const uid = uidCounter;
    const anchorUid = `uiselect-${uid}`;
    const listId = `ui-select-list-${uid}`;
    const anchorIdent = `--ui-select-${uid}`;

    const wrap = document.createElement("span");
    wrap.className = "ui-select-wrap";
    select.parentNode?.insertBefore(wrap, select);
    wrap.append(select);

    select.classList.add("ui-select-native");
    select.tabIndex = -1;
    select.setAttribute("aria-hidden", "true");
    select.dataset.uiSelectReady = "1";
    select.dataset.uiAnchor = anchorUid;

    const trigger = document.createElement("button");
    trigger.type = "button";
    trigger.className = "ui-select-trigger";
    trigger.setAttribute("role", "combobox");
    trigger.setAttribute("aria-haspopup", "listbox");
    trigger.setAttribute("aria-expanded", "false");
    trigger.setAttribute("aria-controls", listId);

    const valueEl = document.createElement("span");
    valueEl.className = "ui-select-value";
    const arrowEl = createSvgIcon("icon ui-select-arrow", [{ attrs: { d: "m6 9 6 6 6-6" } }]);
    trigger.append(valueEl, arrowEl);
    wrap.append(trigger);

    // Accessible name resolution without AccName recursion inside wrapped <label>
    let boundLabel = null;
    const externalLabel = select.id
      ? Array.from(document.querySelectorAll(`label[for="${CSS.escape(select.id)}"]`)).find(
          (lbl) => !lbl.contains(wrap)
        )
      : null;

    if (externalLabel) {
      if (!externalLabel.id) externalLabel.id = `ui-select-lbl-${uid}`;
      trigger.setAttribute("aria-labelledby", externalLabel.id);
      boundLabel = externalLabel;
    } else {
      const wrappingLabel = select.closest("label");
      if (wrappingLabel) {
        const labelText = extractWrappingLabelText(wrappingLabel, wrap, select);
        if (labelText) trigger.setAttribute("aria-label", labelText);
        boundLabel = wrappingLabel;
      } else if (select.getAttribute("aria-labelledby")) {
        trigger.setAttribute("aria-labelledby", select.getAttribute("aria-labelledby"));
      } else if (select.getAttribute("aria-label")) {
        trigger.setAttribute("aria-label", select.getAttribute("aria-label"));
      } else if (select.title) {
        trigger.setAttribute("aria-label", select.title);
      }
    }

    if (boundLabel) {
      boundLabel.addEventListener(
        "click",
        (event) => {
          if (wrap.contains(event.target)) return;
          event.preventDefault();
          if (!trigger.disabled) trigger.focus();
        },
        { signal: ac.signal }
      );
    }

    const describedBy = select.getAttribute("aria-describedby");
    if (describedBy) trigger.setAttribute("aria-describedby", describedBy);

    // Lazy popover state
    let popover = null;
    let searchWrap = null;
    let searchInput = null;
    let listbox = null;
    let emptyMsg = null;
    let optionItems = [];
    let activeIndex = -1;
    let isOpen = false;
    let optionsDirty = true;
    let typeaheadBuffer = "";
    let typeaheadTimer = null;
    let cleanupPositionListeners = null;
    let wasOpenOnPointerDown = false;
    let pointerDownResetTimer = 0;

    const usePopover = supportsPopoverApi();
    const useAnchor = usePopover && supportsAnchorPositioning();

    trigger.dataset.uiAnchor = anchorUid;
    if (useAnchor) {
      setDynamicCssRule(
        `trigger:${anchorUid}`,
        `.ui-select-trigger[data-ui-anchor="${anchorUid}"]`,
        `anchor-name: ${anchorIdent}`
      );
    }

    const getVisibleEnabledItems = () =>
      optionItems.filter((item) => !item.hidden && item.getAttribute("aria-disabled") !== "true");

    const setActiveItem = (item, { focusInput = false, scroll = true } = {}) => {
      optionItems.forEach((opt) => opt.removeAttribute("data-active"));
      if (!item) {
        activeIndex = -1;
        trigger.removeAttribute("aria-activedescendant");
        searchInput?.removeAttribute("aria-activedescendant");
        return;
      }
      const visible = getVisibleEnabledItems();
      activeIndex = visible.indexOf(item);
      item.setAttribute("data-active", "true");
      if (!isOpen) {
        trigger.removeAttribute("aria-activedescendant");
        searchInput?.removeAttribute("aria-activedescendant");
        return;
      }
      const useSearch = Boolean(focusInput && searchInput && !searchWrap?.hidden);
      const activeOwner = useSearch ? searchInput : trigger;
      const inactiveOwner = useSearch ? trigger : searchInput;
      inactiveOwner?.removeAttribute("aria-activedescendant");
      activeOwner.setAttribute("aria-activedescendant", item.id);
      if (scroll) {
        item.scrollIntoView?.({ block: "nearest" });
      }
    };

    const syncTriggerDisplay = () => {
      const selectedOpt = select.selectedOptions?.[0] || select.options[select.selectedIndex] || null;
      const text = selectedOpt ? (selectedOpt.textContent || "").trim() : "";
      valueEl.textContent = text;
      valueEl.classList.toggle("is-placeholder", Boolean(!selectedOpt || selectedOpt.value === ""));
      trigger.disabled = select.disabled;
      wrap.classList.toggle("is-disabled", select.disabled);
      const ariaInvalid = select.getAttribute("aria-invalid");
      if (ariaInvalid) {
        trigger.setAttribute("aria-invalid", ariaInvalid);
      } else {
        trigger.removeAttribute("aria-invalid");
      }
      if (optionItems.length) {
        const val = select.value;
        optionItems.forEach((item) => {
          const isSelected = item.dataset.value === val && (val !== "" || select.selectedIndex === Number(item.dataset.optIndex));
          item.setAttribute("aria-selected", isSelected ? "true" : "false");
        });
      }
    };

    const buildOptionNode = (option, optIdx, groupDisabled = false) => {
      const item = document.createElement("div");
      item.id = `ui-select-${uid}-opt-${optIdx}`;
      item.className = "ui-select-option";
      item.setAttribute("role", "option");
      item.dataset.value = option.value;
      item.dataset.optIndex = String(optIdx);
      item.setAttribute("aria-selected", option.selected ? "true" : "false");
      if (groupDisabled || option.disabled) {
        item.setAttribute("aria-disabled", "true");
      }

      const rawText = (option.textContent || "").trim();
      const textWrap = document.createElement("span");
      textWrap.className = "ui-select-option-text";

      if (isFolderSelect(select) && option.value !== "" && rawText.includes(" / ")) {
        const splitAt = rawText.lastIndexOf(" / ");
        const prefixEl = document.createElement("span");
        prefixEl.className = "ui-select-option-path";
        prefixEl.textContent = `${rawText.slice(0, splitAt)} / `;
        const leafEl = document.createElement("span");
        leafEl.textContent = rawText.slice(splitAt + 3);
        textWrap.append(prefixEl, leafEl);
      } else {
        const labelEl = document.createElement("span");
        labelEl.textContent = rawText;
        textWrap.append(labelEl);
      }

      const checkEl = createSvgIcon("icon ui-select-check", [{ attrs: { d: "M5 12.5 9.5 17 19 7" } }]);
      item.append(textWrap, checkEl);
      item.dataset.searchText = rawText.toLocaleLowerCase();
      return item;
    };

    const rebuildOptions = () => {
      if (!popover || !listbox) return;
      listbox.replaceChildren();
      optionItems = [];
      let optIdx = 0;

      const searchable = isSearchableSelect(select);
      if (searchWrap) searchWrap.hidden = !searchable;

      Array.from(select.children).forEach((child, groupIdx) => {
        if (child.tagName === "OPTGROUP") {
          const grp = document.createElement("div");
          grp.className = "ui-select-group";
          const grpLabelId = `ui-select-${uid}-grp-${groupIdx}`;
          grp.setAttribute("role", "group");
          grp.setAttribute("aria-labelledby", grpLabelId);

          const grpLabel = document.createElement("div");
          grpLabel.id = grpLabelId;
          grpLabel.className = "ui-select-group-label";
          grpLabel.setAttribute("role", "presentation");
          grpLabel.textContent = child.label || "";
          grp.append(grpLabel);

          Array.from(child.children).forEach((opt) => {
            if (opt.tagName !== "OPTION") return;
            const item = buildOptionNode(opt, optIdx, child.disabled);
            optIdx += 1;
            optionItems.push(item);
            grp.append(item);
          });
          listbox.append(grp);
        } else if (child.tagName === "OPTION") {
          const item = buildOptionNode(child, optIdx, false);
          optIdx += 1;
          optionItems.push(item);
          listbox.append(item);
        }
      });

      optionsDirty = false;
      applyFilter();
    };

    const applyFilter = () => {
      if (!listbox) return;
      const query = (searchInput && !searchWrap?.hidden ? searchInput.value : "").trim().toLocaleLowerCase();
      let shownCount = 0;
      optionItems.forEach((item) => {
        const matched = !query || (item.dataset.searchText || "").includes(query);
        item.hidden = !matched;
        if (matched) shownCount += 1;
      });
      listbox.querySelectorAll(".ui-select-group").forEach((grp) => {
        const hasVisible = Boolean(grp.querySelector(".ui-select-option:not([hidden])"));
        grp.hidden = !hasVisible;
      });
      if (emptyMsg) emptyMsg.hidden = shownCount > 0;

      const visible = getVisibleEnabledItems();
      const selected = visible.find((item) => item.getAttribute("aria-selected") === "true");
      setActiveItem(selected || visible[0] || null, { focusInput: isOpen && !searchWrap?.hidden });
    };

    const positionFallback = () => {
      if (!popover || useAnchor) return;
      popover.classList.add("is-positioned");
      if (!dynamicCssRules.has(`popover:${anchorUid}`)) {
        setDynamicCssRule(
          `popover:${anchorUid}`,
          `.ui-select-popover[data-ui-anchor="${anchorUid}"]`,
          "position: fixed; inset: auto; margin: 0; position-area: none"
        );
      }
      const rect = trigger.getBoundingClientRect();
      const popWidth = Math.max(rect.width, 176);
      const maxPopWidth = Math.min(416, window.innerWidth - 16);
      const resolvedMinWidth = Math.min(popWidth, maxPopWidth);
      const popHeight = Math.min(popover.scrollHeight || 280, Math.min(352, window.innerHeight * 0.6));
      const spaceBelow = window.innerHeight - rect.bottom - 8;
      const spaceAbove = rect.top - 8;
      const flipTop = spaceBelow < popHeight && spaceAbove > spaceBelow;
      const availHeight = Math.max(120, flipTop ? spaceAbove - 4 : spaceBelow - 4);
      const top = flipTop
        ? Math.max(8, rect.top - Math.min(popHeight, availHeight) - 4)
        : Math.min(window.innerHeight - 16, rect.bottom + 4);
      const left = Math.max(8, Math.min(rect.left, window.innerWidth - resolvedMinWidth - 8));

      setDynamicCssRule(
        `popover:${anchorUid}`,
        `.ui-select-popover[data-ui-anchor="${anchorUid}"]`,
        [
          "position: fixed",
          "inset: auto",
          "margin: 0",
          "position-area: none",
          `left: ${Math.round(left)}px`,
          `top: ${Math.round(top)}px`,
          `min-width: ${Math.round(resolvedMinWidth)}px`,
          `max-height: ${Math.round(Math.min(352, availHeight))}px`,
        ].join("; ")
      );
    };

    const detachPositionListeners = () => {
      if (cleanupPositionListeners) {
        cleanupPositionListeners();
        cleanupPositionListeners = null;
      }
    };

    const attachPositionListeners = () => {
      detachPositionListeners();
      if (useAnchor && usePopover) return;
      let posRaf = 0;
      const updatePos = () => {
        if (!isOpen || posRaf) return;
        posRaf = requestAnimationFrame(() => {
          posRaf = 0;
          if (isOpen) positionFallback();
        });
      };
      const onDocClick = (event) => {
        if (!usePopover && isOpen && !wrap.contains(event.target) && !popover?.contains(event.target)) {
          closePopover({ restoreFocus: false });
        }
      };
      window.addEventListener("resize", updatePos, { passive: true, signal: ac.signal });
      window.addEventListener("scroll", updatePos, { capture: true, passive: true, signal: ac.signal });
      if (!usePopover) document.addEventListener("pointerdown", onDocClick, { signal: ac.signal });
      cleanupPositionListeners = () => {
        if (posRaf) {
          cancelAnimationFrame(posRaf);
          posRaf = 0;
        }
        window.removeEventListener("resize", updatePos);
        window.removeEventListener("scroll", updatePos, { capture: true });
        if (!usePopover) document.removeEventListener("pointerdown", onDocClick);
      };
    };

    const commitOptionItem = (item, source = "keyboard") => {
      if (!item || item.getAttribute("aria-disabled") === "true") return;
      const targetIdx = Number(item.dataset.optIndex);
      const targetOpt = Number.isFinite(targetIdx) ? select.options[targetIdx] : null;
      if (targetOpt) {
        targetOpt.selected = true;
      } else {
        select.value = item.dataset.value || "";
      }
      syncTriggerDisplay();
      closePopover({ restoreFocus: true });
      select.dataset.uiLastChangeSource = source === "pointer" ? "pointer" : "keyboard";
      select.dataset.uiLastChangeAt = String(Date.now());
      select.dispatchEvent(new Event("input", { bubbles: true }));
      select.dispatchEvent(new Event("change", { bubbles: true }));
    };

    const handleOpenKeydown = (event) => {
      if (isImeEvent(event)) {
        if (event.key === "Escape") {
          event.preventDefault();
          event.stopPropagation();
        }
        return;
      }
      const visible = getVisibleEnabledItems();
      const inSearch = Boolean(searchInput && event.target === searchInput);

      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        closePopover({ restoreFocus: true });
        return;
      }
      if (event.key === "Tab") {
        closePopover({ restoreFocus: Boolean(inSearch) });
        return;
      }
      if (event.key === "ArrowDown") {
        event.preventDefault();
        if (!visible.length) return;
        const nextIdx = activeIndex < 0 ? 0 : (activeIndex + 1) % visible.length;
        setActiveItem(visible[nextIdx], { focusInput: inSearch });
        return;
      }
      if (event.key === "ArrowUp") {
        event.preventDefault();
        if (!visible.length) return;
        const prevIdx = activeIndex < 0 ? visible.length - 1 : (activeIndex - 1 + visible.length) % visible.length;
        setActiveItem(visible[prevIdx], { focusInput: inSearch });
        return;
      }
      if (!inSearch && event.key === "Home") {
        event.preventDefault();
        if (visible.length) setActiveItem(visible[0], { focusInput: false });
        return;
      }
      if (!inSearch && event.key === "End") {
        event.preventDefault();
        if (visible.length) setActiveItem(visible[visible.length - 1], { focusInput: false });
        return;
      }
      if (event.key === "Enter") {
        event.preventDefault();
        if (visible[activeIndex]) commitOptionItem(visible[activeIndex], "keyboard");
        return;
      }
      if (!inSearch && event.key === " ") {
        event.preventDefault();
        if (visible[activeIndex]) commitOptionItem(visible[activeIndex], "keyboard");
        return;
      }
      if (!inSearch && event.key.length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey) {
        typeaheadBuffer += event.key.toLocaleLowerCase();
        clearTimeout(typeaheadTimer);
        typeaheadTimer = setTimeout(() => {
          typeaheadBuffer = "";
        }, 600);
        const match = visible.find((item) => (item.dataset.searchText || "").startsWith(typeaheadBuffer));
        if (match) setActiveItem(match, { focusInput: false });
      }
    };

    const ensurePopover = () => {
      if (popover) return popover;
      popover = document.createElement("div");
      popover.className = "ui-select-popover";
      popover.dataset.uiAnchor = anchorUid;
      if (usePopover) {
        popover.setAttribute("popover", "auto");
      } else {
        popover.hidden = true;
      }
      if (useAnchor) {
        setDynamicCssRule(
          `popover:${anchorUid}`,
          `.ui-select-popover[data-ui-anchor="${anchorUid}"]`,
          `position-anchor: ${anchorIdent}`
        );
      }

      searchWrap = document.createElement("div");
      searchWrap.className = "ui-select-search";
      const searchIcon = createSvgIcon("icon ui-select-search-icon", [
        { tag: "circle", attrs: { cx: "10.8", cy: "10.8", r: "6.8" } },
        { attrs: { d: "m16 16 4.2 4.2" } },
      ]);
      searchInput = document.createElement("input");
      searchInput.type = "text";
      searchInput.className = "ui-select-search-input";
      searchInput.setAttribute("role", "combobox");
      searchInput.setAttribute("aria-autocomplete", "list");
      searchInput.setAttribute("aria-expanded", "true");
      searchInput.setAttribute("aria-controls", listId);
      searchInput.setAttribute("aria-label", "筛选选项");
      searchInput.placeholder = "搜索选项…";
      searchInput.autocomplete = "off";
      searchWrap.append(searchIcon, searchInput);

      listbox = document.createElement("div");
      listbox.id = listId;
      listbox.className = "ui-select-list";
      listbox.setAttribute("role", "listbox");
      const triggerName = trigger.getAttribute("aria-label");
      const triggerLabelledBy = trigger.getAttribute("aria-labelledby");
      if (triggerLabelledBy) {
        listbox.setAttribute("aria-labelledby", triggerLabelledBy);
      } else if (triggerName) {
        listbox.setAttribute("aria-label", triggerName);
      }

      emptyMsg = document.createElement("p");
      emptyMsg.className = "ui-select-empty";
      emptyMsg.textContent = "没有匹配的选项";
      emptyMsg.hidden = true;

      popover.append(searchWrap, listbox, emptyMsg);
      if (usePopover) {
        wrap.append(popover);
      } else {
        const fallbackHost = select.closest("dialog") || document.body || wrap;
        fallbackHost.append(popover);
      }

      searchInput.addEventListener("input", applyFilter, { signal: ac.signal });
      searchInput.addEventListener("keydown", handleOpenKeydown, { signal: ac.signal });

      listbox.addEventListener(
        "click",
        (event) => {
          const opt = event.target.closest('[role="option"]');
          if (opt) commitOptionItem(opt, "pointer");
        },
        { signal: ac.signal }
      );

      listbox.addEventListener(
        "mousemove",
        (event) => {
          const opt = event.target.closest('[role="option"]');
          if (!opt || opt.getAttribute("aria-disabled") === "true") return;
          if (opt.getAttribute("data-active") === "true") return;
          setActiveItem(opt, {
            focusInput: Boolean(searchInput && !searchWrap?.hidden && document.activeElement === searchInput),
            scroll: false,
          });
        },
        { signal: ac.signal }
      );

      if (usePopover) {
        popover.addEventListener(
          "toggle",
          (event) => {
            if (event.newState === "closed" && isOpen) {
              onClosedCleanup();
            }
          },
          { signal: ac.signal }
        );
      }

      return popover;
    };

    const onClosedCleanup = () => {
      isOpen = false;
      trigger.setAttribute("aria-expanded", "false");
      detachPositionListeners();
      if (searchInput && searchInput.value) {
        searchInput.value = "";
        applyFilter();
      }
      trigger.removeAttribute("aria-activedescendant");
      searchInput?.removeAttribute("aria-activedescendant");
    };

    const openPopover = () => {
      if (trigger.disabled || isOpen) return;
      ensurePopover();
      if (optionsDirty) rebuildOptions();
      syncTriggerDisplay();

      isOpen = true;
      trigger.setAttribute("aria-expanded", "true");

      if (usePopover) {
        try {
          popover.showPopover({ source: trigger });
        } catch {
          try {
            popover.showPopover();
          } catch {}
        }
      } else {
        const fallbackHost = select.closest("dialog") || document.body || wrap;
        if (popover.parentElement !== fallbackHost) {
          fallbackHost.append(popover);
        }
        if (!useAnchor) popover.classList.add("is-positioned");
        popover.hidden = false;
        popover.classList.add("is-popover-open");
      }

      if (!useAnchor) positionFallback();
      attachPositionListeners();

      const visible = getVisibleEnabledItems();
      const selected = visible.find((item) => item.getAttribute("aria-selected") === "true") || visible[0] || null;
      const useSearchFocus = Boolean(searchInput && !searchWrap?.hidden);
      setActiveItem(selected, { focusInput: useSearchFocus });
      if (useSearchFocus) {
        requestAnimationFrame(() => {
          if (!isOpen || !searchInput?.isConnected) return;
          searchInput.focus({ preventScroll: true });
        });
      }
    };

    const closePopover = ({ restoreFocus = false } = {}) => {
      if (!isOpen || !popover) return;
      if (usePopover) {
        try {
          if (popover.matches(":popover-open")) popover.hidePopover();
        } catch {}
      } else {
        popover.hidden = true;
        popover.classList.remove("is-popover-open");
      }
      onClosedCleanup();
      if (restoreFocus) trigger.focus({ preventScroll: true });
    };

    const schedulePointerDownReset = () => {
      if (!wasOpenOnPointerDown && !pointerDownResetTimer) return;
      clearTimeout(pointerDownResetTimer);
      pointerDownResetTimer = setTimeout(() => {
        pointerDownResetTimer = 0;
        wasOpenOnPointerDown = false;
      }, 0);
    };

    trigger.addEventListener(
      "pointerdown",
      () => {
        clearTimeout(pointerDownResetTimer);
        pointerDownResetTimer = 0;
        wasOpenOnPointerDown = isOpen;
      },
      { signal: ac.signal }
    );

    window.addEventListener("pointerup", schedulePointerDownReset, { signal: ac.signal });
    window.addEventListener("pointercancel", schedulePointerDownReset, { signal: ac.signal });

    trigger.addEventListener(
      "click",
      (event) => {
        if (wasOpenOnPointerDown) {
          clearTimeout(pointerDownResetTimer);
          pointerDownResetTimer = 0;
          wasOpenOnPointerDown = false;
          event.preventDefault();
          if (isOpen) {
            closePopover({ restoreFocus: false });
          }
          return;
        }
        if (isOpen) {
          closePopover({ restoreFocus: false });
        } else {
          openPopover();
        }
      },
      { signal: ac.signal }
    );

    trigger.addEventListener(
      "keydown",
      (event) => {
        if (isImeEvent(event)) {
          if (isOpen && event.key === "Escape") {
            event.preventDefault();
            event.stopPropagation();
          }
          return;
        }
        if (isOpen) {
          handleOpenKeydown(event);
          return;
        }
        if (event.key === "ArrowDown" || event.key === "ArrowUp" || event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          openPopover();
          return;
        }
        if (event.key.length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey) {
          const ch = event.key.toLocaleLowerCase();
          typeaheadBuffer += ch;
          clearTimeout(typeaheadTimer);
          typeaheadTimer = setTimeout(() => {
            typeaheadBuffer = "";
          }, 600);
          const matchOpt = Array.from(select.options).find(
            (opt) => !opt.matches(":disabled") && (opt.textContent || "").trim().toLocaleLowerCase().startsWith(typeaheadBuffer)
          );
          if (matchOpt) {
            matchOpt.selected = true;
            syncTriggerDisplay();
            select.dataset.uiLastChangeSource = "keyboard";
            select.dataset.uiLastChangeAt = String(Date.now());
            select.dispatchEvent(new Event("input", { bubbles: true }));
            select.dispatchEvent(new Event("change", { bubbles: true }));
          }
        }
      },
      { signal: ac.signal }
    );

    select.addEventListener(
      "change",
      () => {
        syncTriggerDisplay();
      },
      { signal: ac.signal }
    );

    select.form?.addEventListener(
      "reset",
      () => {
        requestAnimationFrame(() => {
          if (ac.signal.aborted || !select.isConnected) return;
          optionsDirty = true;
          syncTriggerDisplay();
          if (isOpen) rebuildOptions();
        });
      },
      { signal: ac.signal }
    );

    const selectObserver = new MutationObserver(() => {
      optionsDirty = true;
      syncTriggerDisplay();
      if (isOpen) rebuildOptions();
    });
    selectObserver.observe(select, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["disabled", "required", "aria-invalid"],
    });

    const destroy = () => {
      closePopover({ restoreFocus: false });
      trigger.setAttribute("aria-expanded", "false");
      ac.abort();
      selectObserver.disconnect();
      detachPositionListeners();
      clearTimeout(typeaheadTimer);
      clearTimeout(pointerDownResetTimer);
      pointerDownResetTimer = 0;
      wasOpenOnPointerDown = false;
      popover?.remove();
      popover = null;
      searchWrap = null;
      searchInput = null;
      listbox = null;
      emptyMsg = null;
      deleteDynamicCssRule(`trigger:${anchorUid}`);
      deleteDynamicCssRule(`popover:${anchorUid}`);
      selectRegistry.delete(select);
      selectDestroyMap.delete(select);
      delete select.dataset.uiSelectReady;
      delete select.dataset.uiAnchor;
    };

    const instance = {
      select,
      wrap,
      trigger,
      refresh() {
        optionsDirty = true;
        syncTriggerDisplay();
        if (isOpen) rebuildOptions();
      },
      close() {
        closePopover({ restoreFocus: false });
      },
      destroy,
    };

    selectRegistry.set(select, instance);
    selectDestroyMap.set(select, destroy);
    syncTriggerDisplay();
    return instance;
  };

  const refreshSelect = (select) => {
    if (!(select instanceof HTMLSelectElement)) return null;
    const existing = selectRegistry.get(select);
    if (existing) {
      existing.refresh();
      return existing;
    }
    return enhanceSelect(select);
  };

  const updateAdvancedFilterCount = (detailsEl) => {
    if (!(detailsEl instanceof HTMLElement)) return 0;
    const summary = detailsEl.querySelector(":scope > summary");
    if (!summary) return 0;
    const fieldHosts = Array.from(detailsEl.querySelectorAll(".advanced-filter-fields"));
    const controlSelector =
      'select[name], input[name]:not([type="hidden"]):not([type="submit"]):not([type="button"]):not([type="reset"])';
    const controls = [];
    const seenControls = new Set();
    (fieldHosts.length ? fieldHosts : [detailsEl]).forEach((host) => {
      host.querySelectorAll(controlSelector).forEach((el) => {
        if (!seenControls.has(el)) {
          seenControls.add(el);
          controls.push(el);
        }
      });
    });
    let count = 0;
    controls.forEach((el) => {
      if (el.disabled) return;
      if (el instanceof HTMLInputElement && (el.type === "checkbox" || el.type === "radio")) {
        if (el.checked) count += 1;
      } else if (typeof el.value === "string" && el.value.trim() !== "") {
        count += 1;
      }
    });

    let badge = summary.querySelector("[data-filter-count-badge], .filter-active");
    if (!badge && count > 0) {
      badge = document.createElement("span");
      badge.className = "filter-active";
      badge.dataset.filterCountBadge = "1";
      summary.append(badge);
    }
    if (badge) {
      if (count > 0) {
        badge.hidden = false;
        badge.textContent = `· ${count}`;
      } else {
        badge.hidden = true;
        badge.textContent = "";
      }
    }
    return count;
  };

  const initAdvancedFilterBadges = (root) => {
    if (!(root instanceof Document || root instanceof Element)) return;
    const list = [];
    if (root instanceof Element && root.matches("details.advanced-filters, details.advanced-filters-sub")) {
      list.push(root);
    }
    root.querySelectorAll("details.advanced-filters, details.advanced-filters-sub").forEach((el) => list.push(el));

    list.forEach((detailsEl) => {
      updateAdvancedFilterCount(detailsEl);
      if (detailsEl.dataset.uiFilterCountReady === "1") return;
      detailsEl.dataset.uiFilterCountReady = "1";
      const onUpdate = () => updateAdvancedFilterCount(detailsEl);
      detailsEl.addEventListener("input", onUpdate);
      detailsEl.addEventListener("change", onUpdate);
      detailsEl.closest("form")?.addEventListener("reset", () => {
        requestAnimationFrame(onUpdate);
      });
    });
  };

  const formatLocalDate = (date) => {
    const year = date.getFullYear();
    const month = String(date.getMonth() + 1).padStart(2, "0");
    const day = String(date.getDate()).padStart(2, "0");
    return `${year}-${month}-${day}`;
  };

  const computeDateRange = (preset) => {
    const today = new Date();
    today.setHours(0, 0, 0, 0);
    if (preset === "7d") {
      const start = new Date(today);
      start.setDate(start.getDate() - 6);
      return { from: formatLocalDate(start), to: formatLocalDate(today) };
    }
    if (preset === "30d") {
      const start = new Date(today);
      start.setDate(start.getDate() - 29);
      return { from: formatLocalDate(start), to: formatLocalDate(today) };
    }
    if (preset === "year") {
      return { from: `${today.getFullYear()}-01-01`, to: formatLocalDate(today) };
    }
    if (preset === "clear") {
      return { from: "", to: "" };
    }
    return null;
  };

  const resolveDateInputs = (btn, group) => {
    const fromSelector = btn.dataset.dateFrom || group?.dataset.dateFrom || "";
    const toSelector = btn.dataset.dateTo || group?.dataset.dateTo || "";
    const scope = btn.closest("form") || document;
    const fromInput =
      (fromSelector ? document.querySelector(fromSelector) : null) ||
      scope.querySelector('input[name="after"], input[name="document_after"], input[name="date_from"]');
    const toInput =
      (toSelector ? document.querySelector(toSelector) : null) ||
      scope.querySelector('input[name="before"], input[name="document_before"], input[name="date_to"]');
    return { fromInput, toInput };
  };

  const initDatePresets = (root) => {
    if (!(root instanceof Document || root instanceof Element)) return;
    const buttons = [];
    if (root instanceof Element && root.matches("[data-date-preset]")) buttons.push(root);
    root.querySelectorAll("[data-date-preset]").forEach((btn) => buttons.push(btn));

    const syncedGroups = new Set();
    buttons.forEach((btn) => {
      if (btn.dataset.uiDatePresetReady === "1") return;
      btn.dataset.uiDatePresetReady = "1";
      const group = btn.closest("[data-date-preset-group]");
      const { fromInput, toInput } = resolveDateInputs(btn, group);

      const syncGroupPressed = () => {
        if (!group || !fromInput || !toInput) return;
        const currentFrom = fromInput.value || "";
        const currentTo = toInput.value || "";
        group.querySelectorAll("[data-date-preset]").forEach((chip) => {
          const preset = chip.dataset.datePreset || "";
          if (preset === "clear") {
            chip.setAttribute("aria-pressed", "false");
            return;
          }
          const range = computeDateRange(preset);
          const active = Boolean(range && currentFrom === range.from && currentTo === range.to);
          chip.setAttribute("aria-pressed", String(active));
        });
      };

      if (group && !syncedGroups.has(group)) {
        syncedGroups.add(group);
        syncGroupPressed();
        if (group.dataset.uiDatePresetGroupReady !== "1") {
          group.dataset.uiDatePresetGroupReady = "1";
          fromInput?.addEventListener("input", syncGroupPressed);
          fromInput?.addEventListener("change", syncGroupPressed);
          toInput?.addEventListener("input", syncGroupPressed);
          toInput?.addEventListener("change", syncGroupPressed);
        }
      }

      btn.addEventListener("click", () => {
        const preset = btn.dataset.datePreset || "";
        const range = computeDateRange(preset);
        if (!range) return;
        const { fromInput: fIn, toInput: tIn } = resolveDateInputs(btn, group);
        if (fIn) {
          fIn.value = range.from;
          fIn.dispatchEvent(new Event("input", { bubbles: true }));
          fIn.dispatchEvent(new Event("change", { bubbles: true }));
        }
        if (tIn) {
          tIn.value = range.to;
          tIn.dispatchEvent(new Event("input", { bubbles: true }));
          tIn.dispatchEvent(new Event("change", { bubbles: true }));
        }
        syncGroupPressed();
      });
    });
  };

  const formatFileSize = (bytes) => {
    if (typeof window !== "undefined" && typeof window.TeamInfoCore?.formatBytes === "function") {
      return window.TeamInfoCore.formatBytes(bytes);
    }
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1048576) return `${(bytes / 1024).toFixed(1)} KB`;
    if (bytes < 1073741824) return `${(bytes / 1048576).toFixed(1)} MB`;
    return `${(bytes / 1073741824).toFixed(2)} GB`;
  };

  const initFilePickers = (root) => {
    if (!(root instanceof Document || root instanceof Element)) return;
    const pickers = [];
    if (root instanceof Element && root.matches("[data-file-picker]")) pickers.push(root);
    root.querySelectorAll("[data-file-picker]").forEach((el) => pickers.push(el));

    pickers.forEach((picker) => {
      // Collision guard: upload.html:48 already uses <label for="id_files" data-file-picker> for upload-queue.js
      if (picker.tagName === "LABEL" || picker.hasAttribute("for") || picker.closest("#upload-drop-zone")) return;
      if (picker.dataset.uiFilePickerReady === "1") return;
      const input = picker.querySelector('input[type="file"]');
      if (!input || input.id === "id_files" || input.id === "id_directory_files") return;

      picker.dataset.uiFilePickerReady = "1";
      const statusEl = picker.querySelector("[data-file-picker-status]");
      const clearBtn = picker.querySelector("[data-file-picker-clear]");
      const emptyText = statusEl?.dataset.emptyText || statusEl?.textContent?.trim() || "点击选择或拖放文件至此";

      const updateStatus = () => {
        const files = Array.from(input.files || []);
        const hasFile = files.length > 0;
        picker.classList.toggle("has-file", hasFile);
        if (statusEl) {
          if (!hasFile) {
            statusEl.textContent = emptyText;
          } else if (files.length === 1) {
            statusEl.textContent = `${files[0].name} · ${formatFileSize(files[0].size)}`;
          } else {
            const total = files.reduce((sum, f) => sum + f.size, 0);
            statusEl.textContent = `已选择 ${files.length} 个文件 · ${formatFileSize(total)}`;
          }
        }
        if (clearBtn) clearBtn.hidden = !hasFile;
      };

      input.addEventListener("change", updateStatus);
      clearBtn?.addEventListener("click", (event) => {
        event.preventDefault();
        event.stopPropagation();
        const shouldRestoreFocus = document.activeElement === clearBtn;
        input.value = "";
        input.dispatchEvent(new Event("change", { bubbles: true }));
        if (shouldRestoreFocus) {
          input.focus({ preventScroll: true });
        }
      });

      const isFileDrag = (event) => Array.from(event.dataTransfer?.types || []).includes("Files");
      let dragDepth = 0;
      picker.addEventListener("dragenter", (event) => {
        if (!isFileDrag(event)) return;
        event.preventDefault();
        dragDepth += 1;
        picker.classList.add("is-dragging");
      });
      picker.addEventListener("dragover", (event) => {
        if (!isFileDrag(event)) return;
        event.preventDefault();
        if (event.dataTransfer) event.dataTransfer.dropEffect = "copy";
      });
      picker.addEventListener("dragleave", () => {
        dragDepth = Math.max(0, dragDepth - 1);
        if (!dragDepth) picker.classList.remove("is-dragging");
      });
      picker.addEventListener("drop", (event) => {
        if (!isFileDrag(event)) return;
        event.preventDefault();
        dragDepth = 0;
        picker.classList.remove("is-dragging");
        const dropped = event.dataTransfer?.files;
        if (dropped?.length && typeof DataTransfer !== "undefined") {
          const dt = new DataTransfer();
          const list = input.multiple ? Array.from(dropped) : [dropped[0]];
          list.forEach((f) => dt.items.add(f));
          input.files = dt.files;
          input.dispatchEvent(new Event("change", { bubbles: true }));
        }
      });

      updateStatus();
    });
  };

  const initChecklistFilters = (root) => {
    if (!(root instanceof Document || root instanceof Element)) return;
    const fieldsets = [];
    if (root instanceof Element && root.matches("fieldset[data-checklist-filter]")) fieldsets.push(root);
    root.querySelectorAll("fieldset[data-checklist-filter]").forEach((el) => fieldsets.push(el));

    fieldsets.forEach((fieldset, idx) => {
      if (fieldset.dataset.uiChecklistFilterReady === "1") return;
      const checkboxes = Array.from(fieldset.querySelectorAll('input[type="checkbox"]'));
      if (!checkboxes.length) return;
      fieldset.dataset.uiChecklistFilterReady = "1";

      const items = checkboxes.map((box) => {
        const label = box.closest("label");
        const row = label?.parentElement && label.parentElement !== fieldset ? label.parentElement : label;
        return {
          row: row || box,
          text: (label?.textContent || box.value || "").trim().toLocaleLowerCase(),
        };
      });

      const bar = document.createElement("div");
      bar.className = "checklist-filter-bar";
      bar.dataset.jsOnly = "";
      const inputId = `checklist-filter-${fieldset.id || idx}-${Math.random().toString(36).slice(2, 7)}`;
      const labelText = fieldset.dataset.checklistLabel || "候选项";

      const srLabel = document.createElement("label");
      srLabel.className = "visually-hidden";
      srLabel.htmlFor = inputId;
      srLabel.textContent = `筛选${labelText}`;

      const searchInput = document.createElement("input");
      searchInput.id = inputId;
      searchInput.type = "search";
      searchInput.className = "checklist-filter-input";
      searchInput.placeholder = `搜索${labelText}…`;
      searchInput.autocomplete = "off";

      const countEl = document.createElement("span");
      countEl.className = "checklist-filter-count muted";
      countEl.setAttribute("role", "status");
      countEl.setAttribute("aria-live", "polite");

      bar.append(srLabel, searchInput, countEl);
      const legend = fieldset.querySelector(":scope > legend");
      if (legend) {
        legend.after(bar);
      } else {
        fieldset.prepend(bar);
      }

      const update = () => {
        const q = searchInput.value.trim().toLocaleLowerCase();
        let visibleCount = 0;
        items.forEach(({ row, text }) => {
          const matched = !q || text.includes(q);
          row.hidden = !matched;
          if (matched) visibleCount += 1;
        });
        countEl.textContent = q ? `匹配 ${visibleCount} / ${items.length} 项` : `共 ${items.length} 项`;
      };

      searchInput.addEventListener("input", update);
      searchInput.addEventListener("keydown", (event) => {
        if (event.isComposing || event.keyCode === 229) return;
        if (event.key === "Escape" && searchInput.value) {
          event.preventDefault();
          searchInput.value = "";
          update();
        }
      });
      update();
    });
  };

  const initOnboardingDismiss = (root) => {
    if (!(root instanceof Document || root instanceof Element)) return;
    const disclosures = [];
    if (root instanceof Element && root.matches("[data-onboarding-disclosure]")) disclosures.push(root);
    root.querySelectorAll("[data-onboarding-disclosure]").forEach((el) => disclosures.push(el));

    const isMobileOnboarding =
      typeof window !== "undefined" &&
      typeof window.matchMedia === "function" &&
      window.matchMedia("(max-width: 47.999rem)").matches;

    disclosures.forEach((disclosure) => {
      if (disclosure.dataset.uiOnboardingDisclosureReady === "1") return;
      disclosure.dataset.uiOnboardingDisclosureReady = "1";
      if (isMobileOnboarding && disclosure.dataset.userToggled !== "1") {
        disclosure.open = false;
      }
      disclosure.addEventListener("toggle", () => {
        if (disclosure.dataset.uiOnboardingInitDone === "1") {
          disclosure.dataset.userToggled = "1";
        }
      });
      disclosure.dataset.uiOnboardingInitDone = "1";
    });

    const forms = [];
    if (root instanceof Element && root.matches("[data-onboarding-dismiss-form]")) forms.push(root);
    root.querySelectorAll("[data-onboarding-dismiss-form]").forEach((el) => forms.push(el));

    forms.forEach((form) => {
      if (form.dataset.uiOnboardingReady === "1") return;
      form.dataset.uiOnboardingReady = "1";
      let busy = false;
      form.addEventListener("submit", async (event) => {
        if (busy) {
          event.preventDefault();
          return;
        }
        event.preventDefault();
        busy = true;
        const btn = form.querySelector("[data-onboarding-dismiss-btn], button[type='submit']");
        btn?.setAttribute("aria-busy", "true");
        try {
          const core = typeof window !== "undefined" ? window.TeamInfoCore : null;
          const csrf = core?.getCsrfToken?.() || "";
          const resp = await fetch(form.action, {
            method: "POST",
            headers: {
              Accept: "application/json",
              "X-Requested-With": "XMLHttpRequest",
              ...(csrf ? { "X-CSRFToken": csrf } : {}),
            },
            credentials: "same-origin",
            body: new FormData(form),
          });
          if (!resp.ok) throw new Error("onboarding dismiss failed");
          const card = form.closest("[data-onboarding-card]");
          card?.remove();
          core?.announce?.("已关闭快速上手卡");
          core?.showToast?.("已关闭快速上手指南", { level: "info" });
        } catch {
          form.submit();
        } finally {
          busy = false;
          btn?.removeAttribute("aria-busy");
        }
      });
    });
  };

  const enhanceAll = (root = document) => {
    if (!(root instanceof Document || root instanceof Element)) return;
    if (root instanceof HTMLSelectElement) {
      enhanceSelect(root);
    } else {
      root.querySelectorAll("select").forEach((select) => {
        if (!select.closest(".ui-select-wrap") && select.dataset.uiSelectReady !== "1") {
          enhanceSelect(select);
        }
      });
    }
    initAdvancedFilterBadges(root);
    initDatePresets(root);
    initFilePickers(root);
    initChecklistFilters(root);
    initOnboardingDismiss(root);
  };

  const init = (root = document) => {
    enhanceAll(root);
    if (initDone) return;
    initDone = true;

    const recordNativePointer = (event) => {
      const sel = event.target instanceof Element ? event.target.closest("select") : null;
      if (sel) {
        delete sel.dataset.uiLastChangeSource;
        delete sel.dataset.uiLastChangeAt;
        nativeSelectPointerMap.set(sel, Date.now());
      }
    };
    document.addEventListener("pointerdown", recordNativePointer, true);
    document.addEventListener("mousedown", recordNativePointer, true);
    document.addEventListener(
      "keydown",
      (event) => {
        if (["Tab", "Shift", "Control", "Alt", "Meta", "Escape"].includes(event.key)) return;
        const sel = event.target instanceof Element ? event.target.closest("select") : null;
        if (sel) {
          nativeSelectPointerMap.delete(sel);
          sel.dataset.uiLastChangeSource = "keyboard";
          sel.dataset.uiLastChangeAt = String(Date.now());
        }
      },
      true
    );

    if (document.body && typeof MutationObserver !== "undefined") {
      const enhanceSelector =
        "select, details.advanced-filters, details.advanced-filters-sub, [data-date-preset], [data-date-preset-group], [data-file-picker], fieldset[data-checklist-filter]";
      const pendingAdded = new Set();
      const pendingRemoved = new Set();
      let microtaskQueued = false;

      const flushMutations = () => {
        microtaskQueued = false;
        const addedNodes = Array.from(pendingAdded);
        const removedSelects = Array.from(pendingRemoved);
        pendingAdded.clear();
        pendingRemoved.clear();

        const addedSet = new Set(addedNodes);
        addedNodes.forEach((node) => {
          if (!(node instanceof Element) || !node.isConnected) return;
          if (node.closest(".ui-select-wrap, .ui-select-popover")) return;
          let parent = node.parentElement;
          while (parent) {
            if (addedSet.has(parent)) return;
            parent = parent.parentElement;
          }
          if (node.matches(enhanceSelector) || node.querySelector(enhanceSelector)) {
            enhanceAll(node);
          }
        });

        removedSelects.forEach((sel) => {
          if (!sel.isConnected) {
            selectDestroyMap.get(sel)?.();
          }
        });
      };

      mutationObserver = new MutationObserver((records) => {
        let hasWork = false;
        records.forEach((record) => {
          if (record.target instanceof Element && record.target.closest(".ui-select-wrap, .ui-select-popover")) {
            return;
          }
          record.addedNodes.forEach((node) => {
            if (node instanceof Element) {
              pendingAdded.add(node);
              hasWork = true;
            }
          });
          record.removedNodes.forEach((node) => {
            if (!(node instanceof Element)) return;
            if (node.matches('select[data-ui-anchor], select[data-ui-select-ready="1"]')) {
              pendingRemoved.add(node);
              hasWork = true;
            }
            node.querySelectorAll('select[data-ui-anchor], select[data-ui-select-ready="1"]').forEach((sel) => {
              pendingRemoved.add(sel);
              hasWork = true;
            });
          });
        });
        if (hasWork && !microtaskQueued) {
          microtaskQueued = true;
          queueMicrotask(flushMutations);
        }
      });
      mutationObserver.observe(document.body, { childList: true, subtree: true });
    }
  };

  window.TeamInfoUIControls = {
    init,
    enhanceSelect,
    refreshSelect,
    enhanceAll,
    updateAdvancedFilterCount,
    initOnboardingDismiss,
    getLastSelectChangeSource,
  };

  document.addEventListener("DOMContentLoaded", () => {
    init(document);
  });
})();
