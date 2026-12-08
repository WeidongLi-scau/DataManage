(() => {
  const fields = document.querySelectorAll("[data-tag-suggest-url]");
  if (!fields.length) return;

  function splitTagTokens(raw) {
    return String(raw || "")
      .replaceAll("，", ",")
      .split(",")
      .map((part) => part.trim());
  }

  function currentSelectedGroupId() {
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

  fields.forEach((fieldWrap) => {
    const suggestUrl = fieldWrap.dataset.tagSuggestUrl;
    const input = fieldWrap.querySelector('input[type="text"], input[type="search"]');
    if (!suggestUrl || !input) return;

    fieldWrap.classList.add("tag-suggest-host");
    const listId = `${input.id || "tags"}-suggest-list`;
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
    let timer = null;
    let activeIdx = -1;
    let currentItems = [];

    function closeList() {
      listEl.hidden = true;
      input.setAttribute("aria-expanded", "false");
      activeIdx = -1;
    }

    function applyTagChoice(tagName) {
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
      closeList();
      input.focus();
      input.dispatchEvent(new Event("input", { bubbles: true }));
    }

    function renderItems(items) {
      currentItems = items;
      activeIdx = -1;
      listEl.replaceChildren();
      if (!items.length) {
        closeList();
        return;
      }
      items.forEach((item, idx) => {
        const li = document.createElement("li");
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
      const parts = String(input.value || "").replaceAll("，", ",").split(",");
      const activeQuery = (parts[parts.length - 1] || "").trim();
      const existing = new Set(splitTagTokens(parts.slice(0, -1).join(",")).map((t) => t.toLowerCase()));

      if (controller) controller.abort();
      controller = new AbortController();

      const params = new URLSearchParams();
      if (activeQuery) params.set("q", activeQuery);
      params.set("limit", "12");
      const gid = currentSelectedGroupId();
      if (gid) params.set("group", gid);

      try {
        const resp = await fetch(`${suggestUrl}?${params.toString()}`, {
          headers: { Accept: "application/json" },
          credentials: "same-origin",
          signal: controller.signal,
        });
        if (!resp.ok) return;
        const data = await resp.json();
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
      });
    }

    input.addEventListener("input", () => {
      clearTimeout(timer);
      timer = setTimeout(fetchSuggestions, 140);
    });

    input.addEventListener("focus", () => {
      clearTimeout(timer);
      timer = setTimeout(fetchSuggestions, 60);
    });

    input.addEventListener("blur", () => {
      setTimeout(closeList, 140);
    });

    input.addEventListener("keydown", (event) => {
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
        closeList();
      }
    });
  });
})();
