(() => {
  const core = window.TeamInfoCore || {};
  const isImeEvent = core.isImeEvent || ((event) => Boolean(event?.isComposing || event?.keyCode === 229));

  function splitTagTokens(raw) {
    return String(raw || "")
      .replaceAll("，", ",")
      .split(",")
      .map((part) => part.trim());
  }

  function currentSelectedGroupId() {
    const searchGroup = document.getElementById("search-group");
    if (searchGroup && searchGroup.value) {
      return searchGroup.value;
    }
    const folderSelect = document.getElementById("upload-folder");
    if (folderSelect && folderSelect.value) {
      const opt = folderSelect.selectedOptions?.[0];
      const gid = opt?.dataset?.group;
      if (gid) return gid;
    }
    const checkedGroups = document.querySelectorAll('#upload-groups input[name="groups"]:checked');
    if (checkedGroups.length === 1) {
      return checkedGroups[0].value;
    }
    return "";
  }

  const initTagAutocomplete = (fieldWrap, idxSeed = 0) => {
    if (!(fieldWrap instanceof Element) || fieldWrap.dataset.tagSuggestReady === "1") return;
    const suggestUrl = fieldWrap.dataset.tagSuggestUrl;
    const input = fieldWrap.querySelector('input[type="text"], input[type="search"]');
    if (!suggestUrl || !input) return;
    fieldWrap.dataset.tagSuggestReady = "1";

    const isSingleMode = fieldWrap.dataset.tagSingle === "true";
    fieldWrap.classList.add("tag-suggest-host");
    const listId = `${input.id || `tags-${idxSeed}`}-suggest-list`;
    const listEl = document.createElement("ul");
    listEl.id = listId;
    listEl.className = "tag-suggest-dropdown";
    listEl.setAttribute("role", "listbox");
    listEl.setAttribute("aria-label", "标签建议");
    listEl.hidden = true;
    fieldWrap.appendChild(listEl);

    input.setAttribute("autocomplete", "off");
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-autocomplete", "list");
    input.setAttribute("aria-controls", listId);
    input.setAttribute("aria-expanded", "false");

    let controller = null;
    let fetchTimer;
    let blurTimer;
    let activeIdx = -1;
    let currentItems = [];
    let isComposing = false;
    let suppressNextFetch = false;

    function cancelLookup() {
      clearTimeout(fetchTimer);
      controller?.abort();
    }

    function closeList() {
      cancelLookup();
      listEl.hidden = true;
      input.setAttribute("aria-expanded", "false");
      input.removeAttribute("aria-activedescendant");
      activeIdx = -1;
    }

    function applyTagChoice(tagName) {
      if (isSingleMode) {
        input.value = tagName;
      } else {
        const normalizedVal = String(input.value || "").replaceAll("，", ",");
        const parts = normalizedVal.split(",");
        const prefixParts = parts
          .slice(0, -1)
          .map((p) => p.trim())
          .filter(Boolean);
        const seen = new Set(prefixParts.map((p) => p.toLowerCase()));
        if (!seen.has(tagName.toLowerCase())) {
          prefixParts.push(tagName);
        }
        input.value = `${prefixParts.join(", ")}, `;
      }
      closeList();
      suppressNextFetch = isSingleMode;
      input.focus();
      input.dispatchEvent(new Event("input", { bubbles: true }));
    }

    function renderItems(items) {
      currentItems = items;
      activeIdx = -1;
      input.removeAttribute("aria-activedescendant");
      listEl.replaceChildren();
      if (!items.length) {
        closeList();
        return;
      }
      items.forEach((item, idx) => {
        const li = document.createElement("li");
        li.id = `${listId}-opt-${idx}`;
        li.className = "tag-suggest-option";
        li.setAttribute("role", "option");
        li.setAttribute("aria-selected", "false");
        li.dataset.index = String(idx);

        const nameSpan = document.createElement("span");
        nameSpan.className = "tag-suggest-name";
        nameSpan.textContent = item.name;

        const countSpan = document.createElement("span");
        countSpan.className = "tag-suggest-count tabular";
        countSpan.textContent = `${item.count}`;

        li.append(nameSpan, countSpan);
        li.addEventListener("mousedown", (event) => {
          event.preventDefault();
          applyTagChoice(item.name);
        });
        listEl.appendChild(li);
      });
      listEl.hidden = false;
      input.setAttribute("aria-expanded", "true");
    }

    async function fetchSuggestions() {
      if (isComposing || document.activeElement !== input) return;
      let activeQuery = "";
      let existing = new Set();
      if (isSingleMode) {
        activeQuery = String(input.value || "").trim();
      } else {
        const parts = String(input.value || "").replaceAll("，", ",").split(",");
        activeQuery = (parts[parts.length - 1] || "").trim();
        existing = new Set(splitTagTokens(parts.slice(0, -1).join(",")).map((t) => t.toLowerCase()));
      }

      if (controller) controller.abort();
      controller = new AbortController();
      const { signal } = controller;

      const params = new URLSearchParams();
      if (activeQuery) params.set("q", activeQuery);
      params.set("limit", "12");
      const gid = currentSelectedGroupId();
      if (gid) params.set("group", gid);

      try {
        const resp = await fetch(`${suggestUrl}?${params.toString()}`, {
          headers: { Accept: "application/json" },
          credentials: "same-origin",
          signal,
        });
        if (!resp.ok) return;
        const data = await resp.json();
        if (signal.aborted || gid !== currentSelectedGroupId() || document.activeElement !== input) return;
        const filtered = (data.tags || []).filter((item) => !existing.has(String(item.name || "").toLowerCase()));
        renderItems(filtered.slice(0, 10));
      } catch (err) {
        if (err && err.name === "AbortError") return;
      }
    }

    function updateHighlight(nextIdx) {
      const options = listEl.querySelectorAll(".tag-suggest-option");
      if (!options.length) return;
      if (nextIdx < 0) nextIdx = options.length - 1;
      if (nextIdx >= options.length) nextIdx = 0;
      activeIdx = nextIdx;
      options.forEach((opt, i) => {
        const selected = i === activeIdx;
        opt.classList.toggle("is-active", selected);
        opt.setAttribute("aria-selected", selected ? "true" : "false");
        if (selected && opt.id) {
          input.setAttribute("aria-activedescendant", opt.id);
          opt.scrollIntoView({ block: "nearest" });
        }
      });
    }

    function scheduleLookup(delay = 140) {
      cancelLookup();
      fetchTimer = setTimeout(fetchSuggestions, delay);
    }

    input.addEventListener("compositionstart", () => {
      isComposing = true;
      cancelLookup();
    });

    input.addEventListener("compositionend", () => {
      isComposing = false;
      scheduleLookup();
    });

    input.addEventListener("input", (event) => {
      if (suppressNextFetch) {
        suppressNextFetch = false;
        return;
      }
      closeList();
      if (!isImeEvent(event) && !isComposing) scheduleLookup();
    });

    input.addEventListener("focus", () => {
      clearTimeout(blurTimer);
      scheduleLookup(60);
    });

    input.addEventListener("blur", () => {
      cancelLookup();
      blurTimer = setTimeout(closeList, 140);
    });

    input.addEventListener("keydown", (event) => {
      if (isImeEvent(event) || isComposing) return;
      if (event.key === "Escape") cancelLookup();
      if (listEl.hidden || !currentItems.length) return;
      if (event.key === "ArrowDown") {
        event.preventDefault();
        updateHighlight(activeIdx + 1);
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        updateHighlight(activeIdx - 1);
      } else if (event.key === "Enter" && activeIdx >= 0 && currentItems[activeIdx]) {
        event.preventDefault();
        applyTagChoice(currentItems[activeIdx].name);
      } else if (event.key === "Escape") {
        event.preventDefault();
        closeList();
      }
    });
  };

  document.querySelectorAll("[data-tag-suggest-url]").forEach((el, idx) => initTagAutocomplete(el, idx));

  // Irreversible Tag Merge / Rename Confirmation Preview (paired with #confirm-action-dialog)
  document.querySelectorAll("[data-tag-merge-form]").forEach((form) => {
    form.addEventListener("submit", (event) => {
      if (!(form instanceof HTMLFormElement)) return;
      if (form.dataset.confirmBypass === "1") return;
      const targetInput = form.querySelector('input[name="target_name"]');
      const targetName = targetInput instanceof HTMLInputElement ? targetInput.value.trim() : "";
      if (!targetName) {
        event.preventDefault();
        targetInput?.focus();
        return;
      }
      const sourceTag = form.dataset.sourceTag || "";
      const affectedCount = form.dataset.affectedCount || "0";
      form.dataset.confirmBody = `确认将标签「${sourceTag}」合并/重命名为「${targetName}」？此操作将影响 ${affectedCount} 份授权资料，原标签将被移除且不可自动撤销。`;
    });
  });
})();
